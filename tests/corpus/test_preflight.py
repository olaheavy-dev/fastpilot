"""``corpus.preflight``: one tiny request per key and file, before the refresh spends money. No network here."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors
from voyageai.error import AuthenticationError, RateLimitError

from app.config import get_settings
from corpus import categorise, manifest, preflight, refresh
from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.issues import KNOWN_REASONS, failure_body
from corpus.manifest import STAGES, Manifest
from corpus.stages import build as build_stage
from corpus.stages import check_changes
from evaluations.instruments import eval_common

SECRET = "SECRET-IN-AN-ERROR"


class World:
    """Fakes for Gemini, Voyage and FastEmbed; set an ``*_error`` to make one fail."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.voyage: list[tuple] = []
        self.gemini_error: Exception | None = None
        self.embed_error: Exception | None = None
        self.rerank_error: Exception | None = None
        self.bm25_error: Exception | None = None
        self.loaded: list[str] = []

    def gemini_call(self, model: str):
        def call(prompt: str) -> str:
            self.asked.append(model)
            if self.gemini_error:
                raise self.gemini_error
            return ""  # any answer will do, an empty one too

        return call

    def embed(self, texts, *, model, output_dimension):
        self.voyage.append(("embed", model, output_dimension))
        if self.embed_error:
            raise self.embed_error
        return SimpleNamespace(total_tokens=3)

    def rerank(self, *, query, documents, model):
        self.voyage.append(("rerank", model))
        if self.rerank_error:
            raise self.rerank_error


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    import haystack_integrations.components.embedders.fastembed as fastembed

    w = World()

    class Bm25:
        def __init__(self, model: str) -> None:
            self.model = model

        def warm_up(self) -> None:
            if w.bm25_error:
                raise w.bm25_error
            w.loaded.append(self.model)

    monkeypatch.setattr(categorise, "gemini_call", w.gemini_call)
    monkeypatch.setattr(categorise.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(eval_common, "voyage_client", lambda key: w)
    monkeypatch.setattr(fastembed, "FastembedSparseDocumentEmbedder", Bm25)
    settings = get_settings().model_copy(update={"google_api_key": "g-key", "voyage_api_key": "v-key"})
    monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    return w


@pytest.fixture
def budget(tmp_path: Path) -> Budget:
    return Budget(RefreshConfig(work_dir=tmp_path, run_id="run-1"))


def _gemini(code: int, reason: str = "OTHER") -> errors.APIError:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return errors.APIError(code, {"error": {"code": code, "message": SECRET, "status": "X", "details": details}})


def test_an_invalid_gemini_key(world: World, budget: Budget):
    """The shape Google really sends for a made-up key (tried 26 Dec 2026)."""
    world.gemini_error = _gemini(400, "API_KEY_INVALID")
    assert preflight.problems(budget) == ["gemini-key-bad"]


def test_every_model_and_file_is_tried_once_and_charged(world: World, budget: Budget):
    s = get_settings()
    assert preflight.problems(budget) == []
    models = {s.categoriser_model, s.llm_model, s.llm_fallback_model, s.judge_model}
    assert sorted(world.asked) == sorted(models)
    assert world.voyage == [
        ("embed", s.voyage_embed_model, s.voyage_dimension),
        ("rerank", s.voyage_rerank_model),
    ]
    assert world.loaded == [s.sparse_model]
    spent = budget.spent()
    assert spent["model_calls"] == len(models) and spent["embed_tokens"] == 3
    assert 0 < spent["usd"] <= 0.02


@pytest.mark.parametrize(
    ("code", "reason", "asks"),
    [
        (400, "gemini-check-failed", 1),  # a refused request, not a refused key
        (401, "gemini-key-bad", 1),
        (403, "gemini-key-bad", 1),
        (402, "gemini-credit-or-limit", 1),
        (429, "gemini-credit-or-limit", 4),  # asked again first: it may be a per-minute limit
        (404, "gemini-check-failed", 1),
        (503, "gemini-check-failed", 4),
    ],
)
def test_gemini_errors(world: World, budget: Budget, code: int, reason: str, asks: int):
    world.gemini_error = _gemini(code)
    assert preflight.problems(budget) == [reason]
    assert len(world.asked) == asks and budget.spent()["model_calls"] == asks


def test_a_gemini_network_error_has_its_own_code(world: World, budget: Budget):
    world.gemini_error = httpx.ConnectError(SECRET)
    assert preflight.problems(budget) == ["gemini-check-failed"]


@pytest.mark.parametrize("step", ["embed_error", "rerank_error"])
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (AuthenticationError(SECRET), "voyage-key-bad"),
        (RateLimitError(SECRET), "voyage-limit"),
        (RuntimeError(SECRET), "voyage-check-failed"),
    ],
)
def test_voyage_errors(world: World, budget: Budget, step: str, error: Exception, reason: str):
    setattr(world, step, error)
    assert preflight.problems(budget) == [reason]


@pytest.mark.parametrize("key", ["", " ", "key\n", " key", "k ey", "k\u2011ey"])
def test_a_badly_pasted_key_is_refused_without_a_request(world: World, budget: Budget, monkeypatch, key: str):
    settings = get_settings().model_copy(update={"google_api_key": key, "voyage_api_key": key})
    monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    assert preflight.problems(budget) == ["gemini-key-bad", "voyage-key-bad"]
    assert world.asked == [] and world.voyage == []


def test_one_run_names_every_problem(world: World, budget: Budget):
    world.gemini_error, world.embed_error = _gemini(402), AuthenticationError(SECRET)
    world.bm25_error = OSError(SECRET)
    assert preflight.problems(budget) == ["gemini-credit-or-limit", "voyage-key-bad", "bm25-files-failed"]


def test_a_crossed_spend_limit_is_still_a_budget_failure(world: World, tmp_path: Path):
    with pytest.raises(BudgetExceeded):
        preflight.problems(Budget(RefreshConfig(work_dir=tmp_path, run_id="run-1", max_model_calls=0)))


def test_the_build_stage_stops_before_the_categoriser(world: World, tmp_path: Path, monkeypatch, capsys):
    """The real stage: the manifest and the public issue name the problems, and nothing is categorised."""
    import corpus.previous as previous

    monkeypatch.setattr(check_changes, "open_store", lambda: None)
    monkeypatch.setattr(previous, "load_baseline", lambda *args: None)
    monkeypatch.setattr(build_stage, "run", lambda *args, **kw: pytest.fail("the build started"))
    cfg = RefreshConfig(work_dir=tmp_path, run_id="run-1")
    for name in STAGES[: STAGES.index("build")]:
        manifest.write(Manifest(name, cfg.run_id, "ok"), tmp_path)
    world.gemini_error, world.bm25_error = _gemini(402), OSError(SECRET)

    found = refresh._run_stage("build", refresh.StageContext(cfg=cfg, budget=Budget(cfg)))

    assert found.status == "failed" and found.details["reason"] == "preflight"
    assert found.details["reasons"] == ["gemini-credit-or-limit", "bm25-files-failed"]
    assert found.details["spent"]["model_calls"] == 1
    body = failure_body(
        stage="build", reasons=["preflight", *found.details["reasons"]], error_type=None, run_id="1-1", repo="o/r",
        stages=STAGES,
    )
    assert "- gemini-credit-or-limit\n- bm25-files-failed" in body and "unknown" not in body
    out = capsys.readouterr()
    assert "preflight: gemini-credit-or-limit, bm25-files-failed" in out.err
    assert SECRET not in out.out + out.err + str(found.details)


def test_every_code_is_known_to_the_failure_issue():
    codes = {
        "preflight", "gemini-key-bad", "gemini-credit-or-limit", "gemini-check-failed", "voyage-key-bad",
        "voyage-limit", "voyage-check-failed", "bm25-files-failed",
    }
    assert codes <= KNOWN_REASONS
