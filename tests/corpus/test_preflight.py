"""``corpus.preflight``: one tiny request per key and file, before the refresh spends money. No network here."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from voyageai.error import AuthenticationError, RateLimitError

from app.config import Settings, get_settings
from corpus import categorise, manifest, preflight, refresh
from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.issues import KNOWN_REASONS, failure_body
from corpus.manifest import STAGES, Manifest
from corpus.stages import build as build_stage
from corpus.stages import check_changes
from evaluations.instruments import eval_common
from tests.conftest import api_error

SECRET = "SECRET-IN-AN-ERROR"


class World:
    """Fakes for OpenAI, Claude, Voyage and FastEmbed; set an ``*_error`` to make one fail."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.judged: list[str] = []
        self.judge_error: Exception | None = None
        self.voyage: list[tuple] = []
        self.openai_error: Exception | None = None
        self.claude_error: Exception | None = None
        self.embed_error: Exception | None = None
        self.rerank_error: Exception | None = None
        self.bm25_error: Exception | None = None
        self.loaded: list[str] = []

    def model_call(self, model: str):
        def call(prompt: str) -> str:
            self.asked.append(model)
            if error := self.claude_error if model.startswith("claude-") else self.openai_error:
                raise error
            return ""  # any answer will do, an empty one too

        return call

    def call_judge_json(self, prompt: str, model: str, schema: dict, max_retries: int, on_attempt):
        assert max_retries == 1 and schema["type"] == "object"
        on_attempt()
        self.judged.append(model)
        if self.judge_error:
            raise self.judge_error
        return {"ok": True}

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

    monkeypatch.setattr(categorise, "model_call", w.model_call)
    monkeypatch.setattr(eval_common, "call_judge_json", w.call_judge_json)
    monkeypatch.setattr(categorise.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(eval_common, "voyage_client", lambda key: w)
    monkeypatch.setattr(fastembed, "FastembedSparseDocumentEmbedder", Bm25)
    keys = {"openai_api_key": "o-key", "anthropic_api_key": "a-key", "voyage_api_key": "v-key"}
    # The code's own model names: a developer's .env may still name another one.
    names = ("llm_model", "llm_fallback_model", "categoriser_model", "judge_model")
    defaults = {name: Settings.model_fields[name].default for name in names}
    settings = get_settings().model_copy(update=keys | defaults)
    monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    return w


@pytest.fixture
def budget(tmp_path: Path) -> Budget:
    return Budget(RefreshConfig(work_dir=tmp_path, run_id="run-1"))


def test_every_model_and_file_is_tried_once_and_charged(world: World, budget: Budget):
    s = preflight.get_settings()
    assert preflight.problems(budget) == []
    models = {s.categoriser_model, s.llm_model, s.llm_fallback_model, s.judge_model}
    assert sorted(world.asked) == sorted(models)
    assert world.voyage == [
        ("embed", s.voyage_embed_model, s.voyage_dimension),
        ("rerank", s.voyage_rerank_model),
    ]
    assert world.loaded == [s.sparse_model]
    assert world.judged == [s.judge_model]  # and once more the way the scoring asks: with a schema
    spent = budget.spent()
    assert spent["model_calls"] == len(models) + 1 and spent["embed_tokens"] == 3
    assert 0 < spent["usd"] <= 0.01


COMMON = [
    (401, "key-bad", 1),
    (403, "key-bad", 1),
    (402, "credit-or-limit", 1),
    (429, "credit-or-limit", 4),  # asked again first: it may be a per-minute limit
    (404, "check-failed", 1),
    (503, "check-failed", 4),
]


@pytest.mark.parametrize(
    ("company", "code", "reason", "asks"),
    [
        *[(company, *case) for company in ("openai", "claude") for case in COMMON],
        ("openai", 400, "check-failed", 1),
        # Anthropic answers 400 when a spend limit the founder set is reached; nothing else is wrong with "Reply OK".
        ("claude", 400, "credit-or-limit", 1),
        ("claude", 529, "check-failed", 4),
    ],
)
def test_model_errors(world: World, budget: Budget, company: str, code: int, reason: str, asks: int):
    setattr(world, f"{company}_error", api_error(code, company))
    assert preflight.problems(budget) == [f"{company}-{reason}"]
    failed = [m for m in world.asked if m.startswith("claude-") == (company == "claude")]
    assert len(failed) == asks and len(world.asked) == asks + 1
    assert budget.spent()["model_calls"] == len(world.asked) + len(world.judged)
    assert len(world.judged) == (company == "openai")  # not asked when Claude already failed


@pytest.mark.parametrize(
    ("code", "reason", "asks"),
    [(400, "check-failed", 1), (429, "credit-or-limit", 4), (529, "check-failed", 4)],
)
def test_a_judge_that_refuses_the_schema_request_stops_the_run(world: World, budget: Budget, code, reason, asks):
    """400 here is not a spend limit: the plain request just before it went through."""
    world.judge_error = api_error(code, "claude")
    assert preflight.problems(budget) == [f"claude-{reason}"]
    assert len(world.judged) == asks


@pytest.mark.parametrize("company", ["openai", "claude"])
def test_any_other_error_has_its_companys_own_code(world: World, budget: Budget, company: str):
    setattr(world, f"{company}_error", OSError(SECRET))
    assert preflight.problems(budget) == [f"{company}-check-failed"]


@pytest.mark.parametrize(
    "changed",
    [{"llm_model": "gemini-3.8-flash"}, {"llm_fallback_model": "typo"}, {"judge_model": "gpt-6-luna"}],
)
def test_a_model_the_refresh_cannot_use_stops_it_before_any_spend(world: World, budget: Budget, monkeypatch, changed):
    settings = preflight.get_settings().model_copy(update=changed)
    monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    assert "model-name-unknown" in preflight.problems(budget)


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
    names = ("openai_api_key", "anthropic_api_key", "voyage_api_key")
    settings = preflight.get_settings().model_copy(update=dict.fromkeys(names, key))
    monkeypatch.setattr(preflight, "get_settings", lambda: settings)
    assert preflight.problems(budget) == ["openai-key-bad", "claude-key-bad", "voyage-key-bad"]
    assert world.asked == [] and world.voyage == []


def test_one_run_names_every_problem(world: World, budget: Budget):
    world.openai_error, world.embed_error = api_error(402), AuthenticationError(SECRET)
    world.claude_error = api_error(401, "claude")
    world.bm25_error = OSError(SECRET)
    assert preflight.problems(budget) == [
        "openai-credit-or-limit", "claude-key-bad", "voyage-key-bad", "bm25-files-failed",
    ]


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
    world.claude_error, world.bm25_error = api_error(402, "claude"), OSError(SECRET)

    found = refresh._run_stage("build", refresh.StageContext(cfg=cfg, budget=Budget(cfg)))

    assert found.status == "failed" and found.details["reason"] == "preflight"
    assert found.details["reasons"] == ["claude-credit-or-limit", "bm25-files-failed"]
    assert found.details["spent"]["model_calls"] == 2
    body = failure_body(
        stage="build", reasons=["preflight", *found.details["reasons"]], error_type=None, run_id="1-1", repo="o/r",
        stages=STAGES,
    )
    assert "- claude-credit-or-limit\n- bm25-files-failed" in body and "unknown" not in body
    out = capsys.readouterr()
    assert "preflight: claude-credit-or-limit, bm25-files-failed" in out.err
    assert SECRET not in out.out + out.err + str(found.details)


def test_every_code_is_known_to_the_failure_issue():
    codes = {
        "preflight", "model-name-unknown", "voyage-key-bad", "voyage-limit", "voyage-check-failed", "bm25-files-failed",
        *(f"{c}-{r}" for c in ("openai", "claude") for r in ("key-bad", "credit-or-limit", "check-failed")),
    }
    assert codes <= KNOWN_REASONS
