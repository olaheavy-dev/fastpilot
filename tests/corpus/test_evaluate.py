"""The evaluate stage (Task 2.6a): runners, backend containers, rescoring and the recorded manifest.

Everything is synthetic and hermetic: the backend HTTP calls, the judge, the docker CLI, Qdrant and the bucket
are fakes. No corpus text, no model call, no docker.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import random
import threading
import time
from pathlib import Path

import pytest

from app.components.vector_names import index_settings
from app.config import get_settings
from corpus import manifest as manifests
from corpus import refresh
from corpus.backends import BackendMismatch, BackendPair
from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext
from corpus.schema import Scores, Version
from corpus.stages import evaluate
from corpus.store import FakeStore
from evaluations import run_agent, run_rag
from evaluations.golden import Golden
from evaluations.run_agent import AgentResult, TaskResult
from evaluations.run_rag import EvaluationContaminated, QScore, RagResult

IDS = [f"q{n}" for n in range(1, 13)]
TASKS = [{"id": f"t{n}", "task": f"task {n}"} for n in range(1, 11)]
SETTINGS = get_settings()
FINGERPRINT = index_settings(SETTINGS, "1.18.3")
SNAPSHOT = b"snapshot-bytes"


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path, run_id="run-1")


def golden(sha: str = "g" * 64) -> Golden:
    questions = [{"id": q, "question": f"question {q}", "sources": []} for q in IDS]
    return Golden(questions, sha, {q: f"reference {q}" for q in IDS})


def scores_for(ids=IDS, *, judge="gemini-3.8-flash", sha="g" * 64, faith=0.95, cov=0.95, agent_ok=10) -> Scores:
    per = {q: {"faithfulness": faith, "coverage": cov, "completeness": 0.5} for q in ids}
    for n, task in enumerate(TASKS):
        per[f"agent:{task['id']}"] = {"success": 1.0 if n < agent_ok else 0.0, "first_attempt": 1.0}
    return Scores(
        SETTINGS.llm_model, SETTINGS.llm_fallback_model, judge, SETTINGS.voyage_embed_model,
        SETTINGS.voyage_rerank_model, "ghcr.io/x/backend:sha-0000000", sha, per,
    )


def previous_corpus(*, scores=None, settings=None, sha="g" * 64) -> PreviousCorpus:
    snapshot_sha = __import__("hashlib").sha256(SNAPSHOT).hexdigest()
    version = Version(
        seq=1, tag="corpus-2026-11-01", date="2026-11-01", status="published", chunks=100, snapshot_sha256=snapshot_sha,
        snapshot_bytes=len(SNAPSHOT), index_settings=dict(settings or FINGERPRINT), qdrant_version="1.18.3",
        backend_image="ghcr.io/x/backend:sha-0000000", bootstrap=False,
    )
    return PreviousCorpus(
        version=version, counts={}, category_counts={}, doc_hashes={}, template_ref="v1", recent_ids=frozenset(),
        scores=scores or scores_for(), golden_sha256=sha, index_settings=dict(settings or FINGERPRINT),
    )


def store_with_snapshot() -> FakeStore:
    store = FakeStore()
    store.put("corpus/corpus-2026-11-01/rag_accelerator_capstone_final.snapshot", SNAPSHOT)
    return store


class FakeBackends:
    """Stands in for ``BackendPair``: two URLs, one per collection, and a record of use."""

    backend_image = "ghcr.io/x/backend:sha-abc1234"

    def __init__(self, fingerprint=None):
        self.fingerprint = fingerprint or FINGERPRINT
        self.events: list[str] = []

    def __enter__(self):
        self.events.append("enter")
        return self

    def __exit__(self, *exc):
        self.events.append("exit")

    def url(self, which):
        self.events.append(f"url:{which}")
        return f"http://{which}"

    def collection(self, which):
        return self.fingerprint["collection"] + ("_prev" if which == "prev" else "")


class FakeQdrant:
    def __init__(self):
        self.restored: list[tuple[str, bytes]] = []
        self.deleted: list[str] = []

    def restore(self, collection: str, path: Path) -> None:
        self.restored.append((collection, path.read_bytes()))

    def delete_collection(self, collection: str) -> None:
        self.deleted.append(collection)


class World:
    """Fake runners. ``plan[which]`` is a list of (faith, cov, agent_ok), one per scoring of that backend."""

    def __init__(self, plan):
        self.plan = {k: list(v) for k, v in plan.items()}
        self.calls: list[str] = []
        self.asks: list[int] = []
        self.workers: list[int] = []
        self.collection_override: dict[str, str] = {}

    def rag(self, g, *, valid_ids, base_url, judge_model, budget, asks=1, workers=1):
        which = base_url.removeprefix("http://")
        self.calls.append(which)
        self.asks.append(asks)
        self.workers.append(workers)
        faith, cov, self.agent_ok = self.plan[which].pop(0)
        suffix = "_prev" if which == "prev" else ""
        collection = self.collection_override.get(which, FINGERPRINT["collection"] + suffix)
        return RagResult({q: QScore(faith, cov, 0.5) for q in valid_ids}, collection)

    def agent(self, tasks, *, base_url, budget):
        ok = self.agent_ok
        return AgentResult({t["id"]: TaskResult(n < ok, True, 1) for n, t in enumerate(tasks)})


def run(cfg, world, *, previous, valid_ids=IDS, backends=None, qdrant=None, store=None, budget=None, g=None):
    backends = backends or FakeBackends()
    qdrant = qdrant or FakeQdrant()
    manifest = evaluate.run(
        cfg, valid_ids=valid_ids, previous=previous, backends=backends, store=store or store_with_snapshot(),
        budget=budget or Budget(cfg), golden=g or golden(), agent_tasks=TASKS, qdrant=qdrant,
        rag_run=world.rag, agent_run=world.agent, stale=[{"question_id": "q13", "reason": "source removed"}],
    )
    return manifest, backends, qdrant


# --- recorded scores, no rescoring --------------------------------------------------------------------------


def test_scores_the_new_collection_and_records_what_publish_needs(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, backends, qdrant = run(cfg, world, previous=previous_corpus())
    assert manifest.status == "ok"
    d = manifest.details
    scores = Scores.from_dict(d["scores"])
    assert scores.golden_sha256 == "g" * 64 and scores.backend_image == FakeBackends.backend_image
    assert scores.judge_model == SETTINGS.judge_model and scores.model == SETTINGS.llm_model
    assert set(scores.per_question) == set(IDS) | {f"agent:{t['id']}" for t in TASKS}
    assert d["valid_ids"] == IDS and d["golden_sha256"] == "g" * 64
    assert d["stale"] == [{"question_id": "q13", "reason": "source removed"}]
    assert d["rescored_previous"] is False and d["rerun"] is None
    assert Scores.from_dict(d["baseline_scores"]) == scores_for()
    assert world.calls == ["new"] and qdrant.restored == []  # nothing needed the previous snapshot
    assert backends.events[0] == "enter" and backends.events[-1] == "exit"
    json.dumps(manifest.details)


def test_a_dip_scores_both_corpora_once_more(cfg):
    """A dip against last month's recorded score first rescores the live corpus the same day, so both compared pairs
    are side by side (#109, founder 8 Dec 2026: "Rescore on a dip"); a dip that stays gets the rerun pair."""
    world = World({"new": [(0.90, 0.95, 10), (0.90, 0.95, 10)], "prev": [(0.96, 0.95, 10), (0.96, 0.95, 10)]})
    manifest, _, qdrant = run(cfg, world, previous=previous_corpus(scores=scores_for(faith=0.96)))
    d = manifest.details
    assert world.calls == ["new", "prev", "new", "prev"]  # new, the live corpus fresh, then the rerun of both
    assert d["rescored_previous"] is True and d["rescore_reasons"] == ["dip"]
    assert Scores.from_dict(d["baseline_scores"]).backend_image == FakeBackends.backend_image  # the fresh one
    assert Scores.from_dict(d["rerun"]["new"]).mean(IDS)["faithfulness"] == pytest.approx(0.90)
    assert Scores.from_dict(d["rerun"]["current"]).mean(IDS)["faithfulness"] == pytest.approx(0.96)
    assert qdrant.restored[0][0] == "rag_accelerator_capstone_final_prev" and len(qdrant.restored) == 1
    assert qdrant.deleted == ["rag_accelerator_capstone_final_prev"]  # cleaned up afterwards


def test_a_dip_that_goes_away_on_the_fresh_rescore_needs_no_rerun(cfg):
    world = World({"new": [(0.90, 0.95, 10)], "prev": [(0.90, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=previous_corpus(scores=scores_for(faith=0.96)))
    d = manifest.details
    assert world.calls == ["new", "prev"] and d["rerun"] is None
    assert d["rescore_reasons"] == ["dip"]


def test_a_dip_after_a_rescore_for_another_reason_rescores_no_more(cfg):
    world = World({"new": [(0.90, 0.95, 10), (0.90, 0.95, 10)], "prev": [(0.96, 0.95, 10), (0.96, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=previous_corpus(scores=scores_for(judge="gemini-2.5-flash")))
    assert world.calls == ["new", "prev", "new", "prev"]  # 4 scorings at most, as before
    assert "dip" not in manifest.details["rescore_reasons"]


# --- rescoring the previous snapshot first ------------------------------------------------------------------


def test_judge_model_or_golden_change_rescores_previous_first(cfg):
    for previous, g in (
        (previous_corpus(scores=scores_for(judge="gemini-2.5-flash")), golden()),
        (previous_corpus(), golden(sha="h" * 64)),
    ):
        world = World({"new": [(0.95, 0.95, 10)], "prev": [(0.95, 0.95, 10)]})
        manifest, _, qdrant = run(cfg, world, previous=previous, g=g)
        assert manifest.details["rescored_previous"] is True
        assert world.calls == ["new", "prev"]
        assert qdrant.restored == [("rag_accelerator_capstone_final_prev", SNAPSHOT)]
        baseline = Scores.from_dict(manifest.details["baseline_scores"])
        assert baseline.judge_model == SETTINGS.judge_model  # the baseline is the rescored one
        assert baseline.golden_sha256 == g.sha256


def test_returning_question_without_baseline_rescores_previous_first(cfg):
    """#35: the previous release scored 11 questions (q7 was stale); q7 is valid again, so it is rescored over 12."""
    eleven = [q for q in IDS if q != "q7"]
    world = World({"new": [(0.95, 0.95, 10)], "prev": [(0.95, 0.95, 10)]})
    manifest, _, qdrant = run(cfg, world, previous=previous_corpus(scores=scores_for(ids=eleven)))
    assert manifest.details["rescored_previous"] is True and len(qdrant.restored) == 1
    baseline = Scores.from_dict(manifest.details["baseline_scores"])
    assert set(IDS) <= set(baseline.per_question)  # twelve on both sides
    assert baseline.mean(IDS) and Scores.from_dict(manifest.details["scores"]).mean(IDS)


def test_a_previous_snapshot_that_fails_its_hash_fails_the_stage(cfg):
    store = FakeStore()
    store.put("corpus/corpus-2026-11-01/rag_accelerator_capstone_final.snapshot", b"other bytes")
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=previous_corpus(scores=scores_for(judge="x")), store=store)
    assert manifest.status == "failed" and manifest.details["reason"] == "previous-snapshot-mismatch"


# --- settings migration ---------------------------------------------------------------------------------------


def test_settings_migration_fails_closed(cfg):
    other = {**FINGERPRINT, "voyage_embed_model": "voyage-3"}
    world = World({"new": []})
    backends = FakeBackends()
    manifest, _, qdrant = run(cfg, world, previous=previous_corpus(settings=other), backends=backends)
    assert manifest.status == "failed" and manifest.details["reason"] == "settings-migration"
    assert world.calls == [] and backends.events == [] and qdrant.restored == []


def test_a_chunker_only_difference_rebases_the_baseline(cfg):
    """The first refresh after the bootstrap: chunker "1" to "2". The baseline is rescored, not trusted."""
    old = {**FINGERPRINT, "chunker_version": "1"}
    assert old != FINGERPRINT
    world = World({"new": [(0.95, 0.95, 10)], "prev": [(0.95, 0.95, 10)]})
    manifest, _, qdrant = run(cfg, world, previous=previous_corpus(settings=old))
    assert manifest.status == "ok"
    assert manifest.details["settings_migration"] is True and manifest.details["rescored_previous"] is True
    assert len(qdrant.restored) == 1


@pytest.mark.parametrize("field", ["qdrant_version", "fastembed_version"])
def test_a_provenance_only_difference_takes_the_migration_path(cfg, field):
    """I3: provenance (Qdrant, FastEmbed, chunker versions) never blocks; the baseline is rescored instead."""
    world = World({"new": [(0.95, 0.95, 10)], "prev": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=previous_corpus(settings={**FINGERPRINT, field: "0.0.1"}))
    assert manifest.status == "ok" and manifest.details["settings_migration"] is True
    assert "settings-migration" in manifest.details["rescore_reasons"]


@pytest.mark.parametrize("field", ["collection", "voyage_dimension", "sparse_model", "dense", "sparse"])
def test_a_query_compatibility_difference_still_fails_closed(cfg, field):
    world = World({"new": []})
    other = {**FINGERPRINT, field: 1 if field == "voyage_dimension" else "other"}
    manifest, _, _ = run(cfg, world, previous=previous_corpus(settings=other))
    assert manifest.status == "failed" and manifest.details["reason"] == "settings-migration"


def test_a_backend_differing_only_in_provenance_is_accepted():
    docker = FakeDocker()
    older = {**FINGERPRINT, "qdrant_version": "1.17.0", "fastembed_version": "0.6.0", "chunker_version": "1"}
    with pair(docker, health=lambda url: {"index_settings": {**older, "collection": COLLECTIONS[url]}}) as backends:
        assert backends.url("new") and backends.url("prev")


# --- no baseline ----------------------------------------------------------------------------------------------


def test_without_a_previous_corpus_only_the_new_one_is_scored(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=None)
    assert manifest.status == "ok" and manifest.details["baseline_scores"] is None


# --- budget and contamination ------------------------------------------------------------------------------------


def test_budget_stops_evaluation(cfg):
    spent = RefreshConfig(work_dir=cfg.work_dir, run_id="run-1", max_model_calls=5)
    budget = Budget(spent)

    def greedy(g, *, valid_ids, base_url, judge_model, budget, asks=1, workers=1):
        budget.charge(model_calls=6)

    world = World({"new": []})
    world.rag = greedy
    backends = FakeBackends()
    with pytest.raises(BudgetExceeded):
        run(cfg, world, previous=previous_corpus(), backends=backends, budget=budget)
    assert backends.events[-1] == "exit"  # the containers are stopped on the way out


def test_contamination_fails_the_run_with_a_reason(cfg):
    def contaminated(g, *, valid_ids, base_url, judge_model, budget, asks=1, workers=1):
        raise EvaluationContaminated("q3")

    world = World({"new": []})
    world.rag = contaminated
    manifest, backends, _ = run(cfg, world, previous=previous_corpus())
    assert manifest.status == "failed" and manifest.details["reason"] == "evaluation-contaminated"
    assert "exit" in backends.events


def test_a_collection_mismatch_fails_the_run(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    world.collection_override["new"] = "rag_accelerator_capstone_final_prev"
    manifest, _, _ = run(cfg, world, previous=previous_corpus())
    assert manifest.status == "failed" and manifest.details["reason"] == "collection-mismatch"


# --- the runners over a fake backend --------------------------------------------------------------------------


class Backend:
    """A fake ``/query``: answers from its collection; ``bad`` lists per-question flags for the first ask."""

    def __init__(self, collection: str, bad: dict | None = None, always: bool = False):
        self.collection, self.bad, self.always = collection, dict(bad or {}), always
        self.asked: list[str] = []

    def __call__(self, url: str, payload: dict) -> dict:
        self.asked.append(payload["query"])
        meta = {"collection": self.collection, "cache_hit": False}
        contexts = [{"content": f"context of {self.collection}"}]
        flags = self.bad.get(payload["query"])
        if flags is not None:
            if not self.always:
                self.bad.pop(payload["query"])
            if flags == "empty":
                contexts = []
            else:
                meta[flags] = True
        return {"answer": f"answer {self.collection}", "contexts": contexts, "metadata": meta}


def rag_kwargs(backend, calls):
    def judge(question, answer, reference, contexts):
        calls.append(answer)
        return {"faithfulness": 1.0, "completeness": 0.8}

    return {"post": lambda url, payload: backends[url](url, payload), "judge": judge, "coverage": lambda r, c: 0.9}


backends: dict = {}


def test_each_collection_scored_by_its_own_backend(cfg):
    backends.clear()
    backends["http://new/query"] = Backend("rag_accelerator_capstone_final")
    backends["http://prev/query"] = Backend("rag_accelerator_capstone_final_prev")
    judged: list[str] = []
    kwargs = rag_kwargs(None, judged)
    rag = functools.partial(run_rag.run, **kwargs)
    new = rag(golden(), valid_ids=IDS, base_url="http://new", judge_model="j", budget=Budget(cfg))
    prev = rag(golden(), valid_ids=IDS, base_url="http://prev", judge_model="j", budget=Budget(cfg))
    assert new.collection == "rag_accelerator_capstone_final" and prev.collection.endswith("_prev")
    assert len(backends["http://new/query"].asked) == 12 == len(backends["http://prev/query"].asked)
    assert new.per_question["q1"] == QScore(1.0, 0.9, 0.8)
    # through the stage: a backend that answers from the other collection fails the run
    backends["http://new/query"] = Backend("rag_accelerator_capstone_final_prev")
    world = World({})
    world.rag = lambda g, **kw: rag(g, **kw)
    world.agent = lambda tasks, **kw: AgentResult({})
    manifest, _, _ = run(cfg, world, previous=previous_corpus())
    assert manifest.status == "failed" and manifest.details["reason"] == "collection-mismatch"


@pytest.mark.parametrize("workers", [1, 4])
@pytest.mark.parametrize("flag", ["rate_limited", "refused", "fallback_used", "cache_hit", "empty"])
def test_contaminated_answers_never_scored(cfg, flag, workers):
    backends.clear()
    backends["http://new/query"] = Backend("c", bad={"question q2": flag})
    judged: list[str] = []
    rag = functools.partial(run_rag.run, **rag_kwargs(None, judged), workers=workers)
    result = rag(golden(), valid_ids=IDS, base_url="http://new", judge_model="j", budget=Budget(cfg))
    assert backends["http://new/query"].asked.count("question q2") == 2  # asked once more, then scored
    assert len(judged) == 12 and result.per_question["q2"].faithfulness == 1.0

    backends["http://new/query"] = Backend("c", bad={"question q2": flag}, always=True)
    judged.clear()
    with pytest.raises(EvaluationContaminated) as error:
        rag(golden(), valid_ids=IDS, base_url="http://new", judge_model="j", budget=Budget(cfg))
    assert backends["http://new/query"].asked.count("question q2") == 2  # never a third try
    assert "question" not in str(error.value) and "q2" in str(error.value)  # an id only, never text
    if workers == 1:
        assert len(judged) == 1  # q1 was scored before; the contaminated q2 never reached the judge


def test_the_rag_run_needs_the_private_reference_answers(cfg):
    public = Golden(golden().questions, "g")
    with pytest.raises(RuntimeError, match="private"):
        run_rag.run(public, valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), post=lambda *a: {})


def test_rag_run_charges_the_budget(cfg):
    backends.clear()
    backends["http://new/query"] = Backend("c")
    budget = Budget(cfg)
    run_rag.run(golden(), valid_ids=IDS[:2], base_url="http://new", judge_model="j", budget=budget,
                **rag_kwargs(None, []))
    assert budget.spent()["model_calls"] == 2 * run_rag.ANSWER_CALLS  # the injected judge sends no request
    assert budget.spent()["usd"] > 0


def sse(*events: tuple[str, dict]) -> list[str]:
    lines: list[str] = []
    for name, data in events:
        lines += [f"event: {name}", f"data: {json.dumps(data)}", ""]
    return lines


def test_agent_run_reads_the_stream_per_task(cfg):
    streams = {
        "task 1": sse(("exec_result", {"exit_code": 1}), ("exec_result", {"exit_code": 0}),
                      ("done", {"success": True, "attempts": 2})),
        "task 2": sse(("exec_result", {"exit_code": 1}), ("done", {"success": False, "attempts": 3})),
    }
    budget = Budget(cfg)
    result = run_agent.run(
        TASKS[:2], base_url="http://new", budget=budget,
        post_stream=lambda url, payload: iter(streams[payload["task"]]),
    )
    assert result.per_task["t1"] == TaskResult(success=True, first_attempt_ok=False, attempts=2)
    assert result.per_task["t2"].success is False
    assert budget.spent()["model_calls"] > 0


def test_agent_run_asks_a_rate_limited_task_once_more_then_fails(cfg):
    limited = sse(("done", {"success": False, "rate_limited": True}))
    good = sse(("exec_result", {"exit_code": 0}), ("done", {"success": True, "attempts": 1}))
    answers = [limited, good]
    result = run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=lambda u, p: iter(answers.pop(0)))
    assert result.per_task["t1"].success is True
    with pytest.raises(EvaluationContaminated):
        run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=lambda u, p: iter(limited))


# --- BackendPair -------------------------------------------------------------------------------------------------


class FakeDocker:
    def __init__(self):
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, args: list[str], env: dict[str, str]) -> str:
        self.calls.append((list(args), dict(env)))
        return ""

    def runs(self, image_part: str):
        return [(a, e) for a, e in self.calls if a[0] == "run" and any(image_part in x for x in a)]


def env_names(args: list[str]) -> list[str]:
    return [args[i + 1].split("=", 1)[0] for i, a in enumerate(args) if a == "-e"]


def pair(docker, *, health=None, environ=None, fingerprint=None, **kw):
    fingerprint = fingerprint or FINGERPRINT
    health = health or (lambda url: {"index_settings": {**fingerprint, "collection": COLLECTIONS[url]}})
    return BackendPair(
        backend_image="ghcr.io/x/backend:sha-abc1234", runner_image="ghcr.io/x/runner:sha-abc1234",
        fingerprint=fingerprint, qdrant_url="http://localhost:6333", qdrant_api_key="qdrant-secret",
        environ=environ if environ is not None else {}, docker=docker, health=health, sleep=lambda s: None, **kw,
    )


COLLECTIONS = {
    "http://127.0.0.1:18080": "rag_accelerator_capstone_final",
    "http://127.0.0.1:18081": "rag_accelerator_capstone_final_prev",
}


def test_backend_containers_get_no_github_or_r2_secrets():
    secrets = {
        "GITHUB_TOKEN": "ghs-secret", "R2_ENDPOINT": "https://r2-secret", "R2_WRITE_SECRET_ACCESS_KEY": "r2-secret",
        "R2_READ_SECRET_ACCESS_KEY": "r2-read-secret", "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GOOGLE_API_KEY": "google-key", "VOYAGE_API_KEY": "voyage-key", "SOMETHING_ELSE": "other",
    }
    docker = FakeDocker()
    with pair(docker, environ=secrets) as backends:
        backends.url("new")
        backends.url("prev")
    runner = docker.runs("/runner:")
    assert len(runner) == 1
    runner_args, runner_env = runner[0]
    assert "--network" in runner_args and runner_args[runner_args.index("--network") + 1] == "none"
    assert all(name.startswith(("EXECUTOR_", "RUNNER_")) for name in env_names(runner_args))
    assert not any(value in " ".join(runner_args) for value in secrets.values())
    assert set(runner_env) <= {"PATH"}  # nothing from the process reaches the runner
    backend_runs = docker.runs("/backend:")
    assert len(backend_runs) == 2
    for args, env in backend_runs:
        names = set(env_names(args))
        assert names <= set(BackendPair.ALLOWED_ENV)
        assert not names & {"GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "SOMETHING_ELSE"}
        assert not any(name.startswith("R2_") for name in names)
        assert {"GOOGLE_API_KEY", "VOYAGE_API_KEY", "QDRANT_API_KEY"} <= names
        joined = " ".join(args)
        assert "google-key" not in joined and "voyage-key" not in joined and "qdrant-secret" not in joined
        assert env["GOOGLE_API_KEY"] == "google-key"  # the value travels in the docker client's own environment
        assert "GITHUB_TOKEN" not in env
        assert "EXECUTOR_MODE=runner" in args and "ALLOW_LOCAL_EXECUTOR=false" in args
        for fixed in ("CHAT_RATE_PER_DAY=0", "AGENT_RATE_PER_MIN=0", "AGENT_RATE_PER_DAY=0", "DOGFOOD_ENABLED=false",
                      "OPIK_API_KEY="):
            assert fixed in args


def test_each_backend_is_assigned_its_own_collection():
    docker = FakeDocker()
    with pair(docker) as backends:
        assert backends.url("new") == "http://127.0.0.1:18080"
        assert backends.url("prev") == "http://127.0.0.1:18081"
        assert backends.url("prev") == "http://127.0.0.1:18081"  # started once
    (new, _), (prev, _) = docker.runs("/backend:")
    assert "QDRANT_COLLECTION=rag_accelerator_capstone_final" in new
    assert "QDRANT_COLLECTION=rag_accelerator_capstone_final_prev" in prev
    assert "QDRANT_URL=http://host.docker.internal:6333" in new  # a local Qdrant is reached from the container


def test_containers_are_removed_when_the_block_ends_or_fails():
    docker = FakeDocker()
    with pytest.raises(ValueError):
        with pair(docker) as backends:
            backends.url("new")
            raise ValueError
    assert any(a[:2] == ["rm", "-f"] for a, _ in docker.calls)
    assert any(a[:2] == ["volume", "rm"] for a, _ in docker.calls)


def test_baseline_backend_passes_with_its_own_collection():
    docker = FakeDocker()
    with pair(docker) as backends:
        assert backends.url("prev")  # reports the `_prev` collection and the rest of the fingerprint: accepted


def test_backend_with_wrong_collection_refused():
    docker = FakeDocker()
    same = {"index_settings": {**FINGERPRINT, "collection": "rag_accelerator_capstone_final"}}
    wrong = {url: same for url in COLLECTIONS}
    with pair(docker, health=lambda url: wrong[url]) as backends:
        assert backends.url("new")  # right for the new backend
        with pytest.raises(BackendMismatch, match="collection"):
            backends.url("prev")  # the previous-snapshot backend still points at the new collection


def test_backend_fingerprint_mismatch_fails(cfg):
    different = {**FINGERPRINT, "voyage_embed_model": "voyage-3"}
    docker = FakeDocker()
    backends = pair(docker, health=lambda url: {"index_settings": {**different, "collection": COLLECTIONS[url]}})
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=previous_corpus(), backends=backends)
    assert manifest.status == "failed" and manifest.details["reason"] == "backend-fingerprint-mismatch"
    assert manifest.details["fields"] == ["voyage_embed_model"]  # names only, never values
    assert world.calls == []  # failed before scoring
    assert any(a[:2] == ["rm", "-f"] for a, _ in docker.calls)


def test_a_backend_that_never_answers_fails():
    def down(url):
        raise OSError("connection refused")

    with pytest.raises(BackendMismatch, match="not ready"):
        with pair(FakeDocker(), health=down, start_timeout_s=0) as backends:
            backends.url("new")


# --- the adapter ----------------------------------------------------------------------------------------------------


def test_stage_is_registered_by_name():
    assert refresh._STAGE_FUNCS["evaluate"] is evaluate.stage


def write_upstream(cfg, valid=IDS, stale=()):
    for stage in manifests.STAGES[: manifests.STAGES.index("evaluate")]:
        details = {}
        if stage == "golden-health":
            details = {"valid": list(valid), "stale": list(stale), "golden_changed": False}
        if stage == "index":
            details = {"index_settings": FINGERPRINT}
        manifests.write(Manifest(stage=stage, run_id=cfg.run_id, status="ok", details=details), cfg.work_dir)


def write_documents(cfg, lines):
    path = evaluate.build_stage.documents_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def test_adapter_wires_the_inputs_from_the_earlier_manifests(cfg, monkeypatch):
    write_upstream(cfg, stale=[{"question_id": "q13", "reason": "source removed"}])
    a, b = "official_docs::a/index.md", "official_docs::b/index.md"
    changed = {"file_path": a, "source": "official_docs", "content_sha256": "new", "title": "A"}
    same = {"file_path": b, "source": "official_docs", "content_sha256": "b", "title": "B"}
    write_documents(cfg, [changed, same])
    prev = previous_corpus()
    prev = PreviousCorpus(**{**prev.__dict__, "doc_hashes": {a: "old", b: "b"}})
    seen = {}

    def fake_run(cfg_, **kw):
        seen.update(kw)
        return Manifest(stage="evaluate", run_id=cfg_.run_id, status="ok")

    monkeypatch.setattr(evaluate, "run", fake_run)
    monkeypatch.setattr(evaluate, "open_store", lambda: FakeStore())
    monkeypatch.setattr(evaluate, "load_previous", lambda store, cfg_: prev)
    monkeypatch.setattr(evaluate, "make_retriever", lambda url, key, budget: ("retriever", url, key))
    monkeypatch.setattr(evaluate, "load_golden", lambda: golden())
    monkeypatch.setenv("CORPUS_QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("CORPUS_QDRANT_API_KEY", "k")
    monkeypatch.setenv("CORPUS_BACKEND_IMAGE", "ghcr.io/x/backend:sha-abc1234")
    monkeypatch.setenv("CORPUS_RUNNER_IMAGE", "ghcr.io/x/runner:sha-abc1234")
    assert evaluate.stage(StageContext(cfg=cfg, budget=Budget(cfg))).status == "ok"
    assert seen["valid_ids"] == IDS and seen["stale"][0]["question_id"] == "q13"
    assert isinstance(seen["backends"], BackendPair) and seen["backends"].fingerprint == FINGERPRINT
    assert [t["id"] for t in seen["agent_tasks"]][:1] == ["path_param"]
    assert seen["previous"] is prev
    # the probes: only the changed docs page, and a retriever over the job's own Qdrant
    assert seen["pages"] == [{"file_path": "official_docs::a/index.md", "title": "A"}]
    assert seen["retrieve"] == ("retriever", "http://localhost:6333", "k")


def test_adapter_refuses_an_unsafe_qdrant_target(cfg, monkeypatch):
    write_upstream(cfg)
    monkeypatch.setattr(evaluate, "open_store", lambda: FakeStore())
    monkeypatch.setattr(evaluate, "load_previous", lambda store, cfg_: None)
    monkeypatch.setattr(evaluate, "load_golden", lambda: golden())
    monkeypatch.setenv("CORPUS_QDRANT_URL", "https://cluster.example.com")
    monkeypatch.delenv("CORPUS_ALLOW_REMOTE_QDRANT", raising=False)
    m = evaluate.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reason"] == "unsafe qdrant target"
    assert "example.com" not in json.dumps(m.details)


def test_a_missing_qdrant_key_fails_before_any_container(cfg, monkeypatch):
    write_upstream(cfg)
    monkeypatch.setattr(evaluate, "open_store", lambda: FakeStore())
    monkeypatch.setattr(evaluate, "load_previous", lambda store, cfg_: None)
    monkeypatch.setattr(evaluate, "load_golden", lambda: golden())
    monkeypatch.setattr(evaluate, "BackendPair", lambda **kw: pytest.fail("no container may start"))
    monkeypatch.setenv("CORPUS_QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("CORPUS_QDRANT_API_KEY", "")
    m = evaluate.stage(StageContext(cfg=cfg, budget=Budget(cfg)))
    assert m.status == "failed" and m.details["reason"] == "qdrant-key-missing"


def test_images_come_from_the_workflow_commit_when_not_named(monkeypatch):
    monkeypatch.delenv("CORPUS_BACKEND_IMAGE", raising=False)
    monkeypatch.delenv("CORPUS_RUNNER_IMAGE", raising=False)
    monkeypatch.setenv("GITHUB_SHA", "abcdef0123456789")
    assert evaluate.image_names() == (
        "ghcr.io/olaheavy-dev/fastpilot-backend:sha-abcdef0", "ghcr.io/olaheavy-dev/fastpilot-runner:sha-abcdef0",
    )
    monkeypatch.delenv("GITHUB_SHA")
    with pytest.raises(RuntimeError, match="CORPUS_BACKEND_IMAGE"):
        evaluate.image_names()


def test_real_qdrant_restore_uploads_the_snapshot_file(tmp_path):
    from corpus.stages.index import QdrantHttp

    class Session:
        def __init__(self):
            self.calls = []

        def post(self, url, **kw):
            self.calls.append(("post", url, kw["params"], kw["files"]["snapshot"][0], kw["headers"]))
            return type("R", (), {"raise_for_status": lambda self: None})()

        def delete(self, url, **kw):
            self.calls.append(("delete", url))
            return type("R", (), {"raise_for_status": lambda self: None})()

    snapshot = tmp_path / "x.snapshot"
    snapshot.write_bytes(b"s")
    session = Session()
    qdrant = QdrantHttp("http://q:6333/", "key", session)
    qdrant.restore("c_prev", snapshot)
    qdrant.delete_collection("c_prev")
    url = "http://q:6333/collections/c_prev/snapshots/upload"
    assert session.calls[0][:3] == ("post", url, {"priority": "snapshot", "wait": "true"})
    assert session.calls[0][4] == {"api-key": "key"}
    assert session.calls[1] == ("delete", "http://q:6333/collections/c_prev")


def test_a_5xx_answer_is_asked_once_more_then_contaminates(cfg):
    import requests

    backend = Backend("c")
    failures = {"question q2": 1}

    def post(url, payload):
        if failures.get(payload["query"], 0) > 0:
            failures[payload["query"]] -= 1
            raise requests.HTTPError("503")
        return backend(url, payload)

    kwargs = {**rag_kwargs(None, []), "post": post}
    result = run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), **kwargs)
    assert result.per_question["q2"].faithfulness == 1.0
    failures["question q2"] = 2
    with pytest.raises(EvaluationContaminated):
        run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), **kwargs)


@pytest.mark.parametrize(
    "bad",
    [
        sse(("done", {"success": False, "error": True})),
        sse(("done", {"success": False, "refused": True})),
        sse(("token", {"token": "partial"})),  # the stream ends with no verdict
        [],
    ],
)
def test_bad_agent_results_are_asked_once_more_then_contaminate(cfg, bad):
    good = sse(("exec_result", {"exit_code": 0}), ("done", {"success": True, "attempts": 1}))
    answers = [bad, good]
    result = run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=lambda u, p: iter(answers.pop(0)))
    assert result.per_task["t1"].success is True and answers == []
    calls = []

    def always_bad(u, p):
        calls.append(1)
        return iter(bad)

    with pytest.raises(EvaluationContaminated):
        run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=always_bad)
    assert len(calls) == 2  # never a third try


def test_backends_get_no_redis_and_the_runner_gets_the_queue_wait():
    docker = FakeDocker()
    environ = {"REDIS_HOST": "r", "REDIS_PASSWORD": "redis-secret", "GOOGLE_API_KEY": "g"}
    with pair(docker, environ=environ) as backends:
        backends.url("new")
    (runner_args, _), = docker.runs("/runner:")
    assert "RUNNER_QUEUE_WAIT_S=8" in runner_args
    for args, env in docker.runs("/backend:"):
        assert not any(name.startswith("REDIS_") for name in env_names(args))
        assert "REDIS_PASSWORD" not in env


def test_backends_are_told_which_models_to_use_and_the_scores_record_the_same():
    docker = FakeDocker()
    models = evaluate._models()
    with pair(docker, models=models) as backends:
        backends.url("new")
    ((args, _),) = docker.runs("/backend:")
    for name, value in models.items():
        assert f"{name}={value}" in args
    assert models["LLM_MODEL"] == get_settings().llm_model  # what _scores records


# --- the freshness probes (moved here from publish, I4) -----------------------------------------------------------


PAGES = [
    {"file_path": "official_docs::tutorial/new-a/index.md", "title": "New A"},
    {"file_path": "official_docs::tutorial/new-b/index.md", "title": "New B"},
]


def test_probes_are_recorded_for_publish(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest = evaluate.run(
        cfg, valid_ids=IDS, previous=None, backends=FakeBackends(), store=FakeStore(), budget=Budget(cfg),
        golden=golden(), agent_tasks=TASKS, qdrant=FakeQdrant(), rag_run=world.rag, agent_run=world.agent,
        pages=PAGES, retrieve=lambda q: ["official_docs::tutorial/new-a/index.md"],
    )  # fmt: skip
    probes = manifest.details["probes"]
    assert probes["asked"] == 2 and probes["found"] == 1
    assert "New A" not in json.dumps(manifest.details)  # file_path and ranks only, never a title or a question


def test_probes_say_why_they_did_not_run():
    assert evaluate.run_probes([], lambda q: [])["skipped"] == "no-changed-pages"
    assert evaluate.run_probes(PAGES, None)["skipped"] == "no-retriever"

    def broken(question: str) -> list[str]:
        raise RuntimeError("MARKER-LEAK embedder down")

    result = evaluate.run_probes(PAGES, broken)
    assert result["skipped"] == "error" and "MARKER-LEAK" not in json.dumps(result)


def test_a_probe_that_crosses_the_budget_fails_the_stage(cfg):
    """R1: ``BudgetExceeded`` is the run's one budget error; a probe never swallows it."""

    def spender(question: str) -> list[str]:
        raise BudgetExceeded("embed tokens")

    with pytest.raises(BudgetExceeded):
        evaluate.run_probes(PAGES, spender)


def test_changed_pages_are_new_or_changed_docs_only():
    prev = previous_corpus()
    prev = PreviousCorpus(**{**prev.__dict__, "doc_hashes": {"official_docs::a": "1", "official_docs::b": "2"}})
    docs = [
        {"file_path": "official_docs::a", "source": "official_docs", "content_sha256": "1", "title": "A"},
        {"file_path": "official_docs::b", "source": "official_docs", "content_sha256": "x", "title": "B"},
        {"file_path": "official_docs::c", "source": "official_docs", "content_sha256": "3", "title": "C"},
        {"file_path": "github_issue::1", "source": "github_issue", "content_sha256": "9", "title": "T"},
    ]
    assert [p["file_path"] for p in evaluate.changed_pages(docs, prev)] == ["official_docs::b", "official_docs::c"]
    assert evaluate.changed_pages(docs, None) == []


def test_make_retriever_embeds_searches_and_charges_the_budget(monkeypatch):
    from haystack_integrations.components.embedders import fastembed, voyage_embedders

    import app.components.qdrant_hybrid_retriever as hybrid

    class Dense:
        def __init__(self, **kw): ...
        def run(self, text):
            return {"embedding": [0.1]}

    class Sparse:
        def __init__(self, **kw): ...
        def warm_up(self): ...
        def run(self, text):
            return {"sparse_embedding": "s"}

    class Retriever:
        def __init__(self, url, key, collection, top_k): ...
        def run(self, query_embedding, query_sparse_embedding):
            doc = type("D", (), {"meta": {"file_path": "official_docs::a"}})()
            return {"documents": [doc]}

    monkeypatch.setattr(voyage_embedders, "VoyageTextEmbedder", Dense)
    monkeypatch.setattr(fastembed, "FastembedSparseTextEmbedder", Sparse)
    monkeypatch.setattr(hybrid, "QdrantHybridRetriever", Retriever)
    budget = Budget(RefreshConfig(work_dir=Path("."), run_id="r"))
    retrieve = evaluate.make_retriever("http://q", "", budget)
    assert retrieve("a question of some length") == ["official_docs::a"]
    assert budget.spent()["embed_tokens"] > 0


def test_a_judge_or_backend_error_keeps_the_calls_already_made_in_the_spend(cfg):
    """Codex round 2, PR #105: any exception leaves every call sent in the budget, the failing one included."""
    backends.clear()
    backends["http://new/query"] = Backend("c")
    budget = Budget(cfg)
    judged: list[str] = []
    kwargs = rag_kwargs(None, judged)
    good_judge = kwargs["judge"]

    def judge(question, answer, reference, contexts):
        if judged:
            judged.append(answer)
            raise RuntimeError("judge down")
        return good_judge(question, answer, reference, contexts)

    kwargs["judge"] = judge
    with pytest.raises(RuntimeError, match="judge down"):
        run_rag.run(golden(), valid_ids=IDS[:2], base_url="http://new", judge_model="j", budget=budget, **kwargs)
    assert budget.spent()["model_calls"] == 2 * run_rag.ANSWER_CALLS  # both answers asked; the fake judge is free

    def broken_post(url, payload):
        raise ValueError("not JSON")  # not a requests error, so it is not read as an empty answer

    budget = Budget(cfg)
    with pytest.raises(ValueError):
        run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://new", judge_model="j", budget=budget,
                    **{**rag_kwargs(None, []), "post": broken_post})
    assert budget.spent()["model_calls"] == run_rag.ANSWER_CALLS


# --- the judge is charged per API attempt, retries included (Codex round 3, PR #105) ---


def _gemini_that_fails_json_once(monkeypatch) -> list[str]:
    """A fake Gemini behind ``call_gemini_json``: every prompt's first reply is not JSON, the second is."""
    import sys
    import types as pytypes
    from types import SimpleNamespace

    from evaluations.instruments import decomposed_judge
    from evaluations.instruments import eval_common as ec

    sent: list[str] = []
    seen: set[str] = set()
    reply = json.dumps({"claims": ["c"], "verifications": [{"verdict": "supported"}], "criteria": ["x"],
                        "checks": [{"satisfied": True}]})

    class Generator:
        def __init__(self, model, generation_kwargs, **kwargs):
            pass

        def run(self, messages):
            prompt = messages[0].text
            sent.append(prompt)
            if prompt not in seen:
                seen.add(prompt)
                return {"replies": [SimpleNamespace(text="not json at all {")]}
            return {"replies": [SimpleNamespace(text=reply)]}

    module = pytypes.ModuleType("haystack_integrations.components.generators.google_genai")
    module.GoogleGenAIChatGenerator = Generator
    monkeypatch.setitem(sys.modules, "haystack_integrations.components.generators.google_genai", module)
    monkeypatch.setattr(ec.time, "sleep", lambda s: None)
    monkeypatch.setattr(decomposed_judge.time, "sleep", lambda s: None)
    monkeypatch.setattr(ec, "repair_json", lambda text: text)  # keep the bad reply bad
    return sent


def test_each_judge_attempt_is_charged_retries_included(cfg, monkeypatch):
    sent = _gemini_that_fails_json_once(monkeypatch)
    backends.clear()
    backends["http://new/query"] = Backend("c")
    budget = Budget(cfg)
    kwargs = {k: v for k, v in rag_kwargs(None, []).items() if k != "judge"}  # the real judge, a fake Gemini
    run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://new", judge_model="m", budget=budget, **kwargs)
    assert len(sent) == 8  # four judge operations, each answered on its second attempt
    assert budget.spent()["model_calls"] == run_rag.ANSWER_CALLS + 8
    assert budget.spent()["usd"] == pytest.approx(run_rag.USD_PER_ANSWER + 8 * run_rag.USD_PER_JUDGE_CALL)


def test_an_answer_that_fails_is_charged_too(cfg):
    """The request may have been billed, so its dollars are charged before it is sent."""

    def down(url: str, payload: dict) -> dict:
        raise run_rag.requests.ConnectionError("dropped")

    budget = Budget(cfg)
    kwargs = {k: v for k, v in rag_kwargs(None, []).items() if k != "post"}
    with pytest.raises(run_rag.EvaluationContaminated):
        run_rag.run(
            golden(), valid_ids=IDS[:1], base_url="http://new", judge_model="m", budget=budget, post=down, **kwargs
        )
    assert budget.spent()["usd"] == pytest.approx(2 * run_rag.USD_PER_ANSWER)


def test_an_agent_task_asked_twice_is_charged_twice(cfg):
    replies = iter([{"rate_limited": True}, {"success": True, "attempts": 1}])

    def stream(url: str, payload: dict) -> list[str]:
        return ["event: done", f"data: {json.dumps(next(replies))}"]

    budget = Budget(cfg)
    run_agent.run([{"id": "t", "task": "x"}], base_url="http://new", budget=budget, post_stream=stream)
    assert budget.spent()["usd"] == pytest.approx(2 * run_agent.USD_PER_AGENT_TASK)


def test_judge_retries_that_cross_the_limit_stop_before_the_next_attempt(tmp_path, monkeypatch):
    sent = _gemini_that_fails_json_once(monkeypatch)
    backends.clear()
    backends["http://new/query"] = Backend("c")
    small = RefreshConfig(work_dir=tmp_path, run_id="run-1", max_model_calls=run_rag.ANSWER_CALLS + 5)
    budget = Budget(small)
    kwargs = {k: v for k, v in rag_kwargs(None, []).items() if k != "judge"}
    with pytest.raises(BudgetExceeded):
        run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://new", judge_model="m", budget=budget, **kwargs)
    assert len(sent) == 5  # the sixth attempt, which would pass the limit, was never sent


def test_a_judge_request_that_keeps_failing_is_charged_for_every_attempt(cfg, monkeypatch):
    """The real judge, Gemini down: each of ``call_gemini_json``'s four attempts was sent, so each is charged."""
    import sys
    import types as pytypes

    from evaluations.instruments import eval_common as ec

    sent: list[int] = []

    class Down:
        def __init__(self, model, generation_kwargs, **kwargs):
            pass

        def run(self, messages):
            sent.append(1)
            raise RuntimeError("gemini down")

    module = pytypes.ModuleType("haystack_integrations.components.generators.google_genai")
    module.GoogleGenAIChatGenerator = Down
    monkeypatch.setitem(sys.modules, "haystack_integrations.components.generators.google_genai", module)
    monkeypatch.setattr(ec.time, "sleep", lambda s: None)
    backends.clear()
    backends["http://new/query"] = Backend("c")
    budget = Budget(cfg)
    kwargs = {k: v for k, v in rag_kwargs(None, []).items() if k != "judge"}
    with pytest.raises(RuntimeError, match="gemini down"):
        run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://new", judge_model="m", budget=budget, **kwargs)
    assert len(sent) == 4 and budget.spent()["model_calls"] == run_rag.ANSWER_CALLS + 4


# --- several asks per question (#109) ------------------------------------------------------------------------------


def test_rag_asks_average_per_question(cfg):
    backend = Backend("c")
    scores = iter([0.9, 0.6, 0.9])

    def judge(question, answer, reference, contexts):
        return {"faithfulness": next(scores), "completeness": 0.8}

    result = run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://x", judge_model="j", budget=Budget(cfg),
                         post=backend, judge=judge, coverage=lambda r, c: 0.9, asks=3)
    assert result.per_question[IDS[0]].faithfulness == pytest.approx(0.8)
    assert len(result.per_ask[IDS[0]]) == 3
    assert backend.asked == [f"question {IDS[0]}"] * 3


def test_rag_asks_default_is_one(cfg):
    backend = Backend("c")
    kwargs = {**rag_kwargs(None, []), "post": backend}
    run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), **kwargs)
    assert len(backend.asked) == len(IDS)


def test_rag_asks_retry_each_ask_once(cfg):
    q = f"question {IDS[0]}"
    answers = []

    class SecondAskFallsBack(Backend):
        def __call__(self, url, payload):
            body = super().__call__(url, payload)
            if len(self.asked) == 2:  # the second ask uses the fallback model once
                body["metadata"]["fallback_used"] = True
            return body

    backend = SecondAskFallsBack("c")
    kwargs = {**rag_kwargs(None, answers), "post": backend}
    result = run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://x", judge_model="j", budget=Budget(cfg),
                         asks=3, **kwargs)
    assert backend.asked == [q] * 4 and len(answers) == 3 and len(result.per_ask[IDS[0]]) == 3


def test_rag_asks_an_ask_that_fails_twice_contaminates(cfg):
    class SecondAskAlwaysFallsBack(Backend):
        def __call__(self, url, payload):
            body = super().__call__(url, payload)
            if len(self.asked) >= 2:
                body["metadata"]["fallback_used"] = True
            return body

    kwargs = {**rag_kwargs(None, []), "post": SecondAskAlwaysFallsBack("c")}
    with pytest.raises(EvaluationContaminated):
        run_rag.run(golden(), valid_ids=IDS[:1], base_url="http://x", judge_model="j", budget=Budget(cfg),
                    asks=3, **kwargs)


def test_rag_asks_charge_each_ask(tmp_path):
    small = RefreshConfig(work_dir=tmp_path, run_id="run-1", max_model_calls=3 * run_rag.ANSWER_CALLS)
    backend = Backend("c")
    kwargs = {**rag_kwargs(None, []), "post": backend}
    with pytest.raises(BudgetExceeded):
        run_rag.run(golden(), valid_ids=IDS[:2], base_url="http://x", judge_model="j", budget=Budget(small),
                    asks=3, **kwargs)
    assert len(backend.asked) == 3  # the fourth ask was never sent


def test_rag_asks_rejects_zero(cfg):
    with pytest.raises(ValueError):
        run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg),
                    asks=0, **rag_kwargs(None, []))


def test_evaluate_passes_rag_asks(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=None)
    assert world.asks == [3] and manifest.details["rag_asks"] == 3


# --- several asks at once (#118) -------------------------------------------------------------------------------------


class SlowJudge:
    """A judge whose scores depend on the question and the ask; it sleeps a little so threads interleave."""

    def __init__(self, stop_after: int | None = None, sleep: float = 0.0):
        self.lock = threading.Lock()
        self.inside = self.peak = self.calls = 0
        self.stop_after, self.sleep = stop_after, sleep
        self.per_question: dict[str, int] = {}

    def __call__(self, question, answer, reference, contexts):
        with self.lock:
            self.calls += 1
            if self.stop_after is not None and self.calls >= self.stop_after:
                raise BudgetExceeded("spend limit crossed: model_calls")
            n = self.per_question.get(question, 0)
            self.per_question[question] = n + 1
            self.inside += 1
            self.peak = max(self.peak, self.inside)
        time.sleep(self.sleep if self.sleep else random.uniform(0, 0.02))
        with self.lock:
            self.inside -= 1
        q = int(question.removeprefix("question q"))
        return {"faithfulness": round(q / 20 + n / 100, 3), "completeness": 0.5}


def parallel_kwargs(judge, backend=None):
    backend = backend or Backend("c")
    return {"post": backend, "judge": judge, "coverage": lambda r, c: 0.9}


def test_parallel_run_matches_the_serial_run(cfg):
    def scored(workers: int) -> RagResult:
        backend = Backend("c", bad={"question q2": "cache_hit"})  # one bad first answer: asked once more
        return run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg),
                           asks=3, workers=workers, **parallel_kwargs(SlowJudge(), backend))

    serial, parallel = scored(1), scored(4)
    assert parallel.per_question == serial.per_question
    assert parallel.per_ask == serial.per_ask  # each question's asks in ask order
    assert list(parallel.per_question) == IDS  # valid_ids order
    assert parallel.collection == serial.collection == "c"


def test_asks_really_run_at_the_same_time(cfg):
    judge = SlowJudge(sleep=0.05)
    run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), asks=3,
                workers=4, **parallel_kwargs(judge))
    assert judge.peak == 4


def test_a_stop_starts_no_new_ask(cfg):
    backend = Backend("c")
    judge = SlowJudge(stop_after=3, sleep=0.05)
    with pytest.raises(BudgetExceeded):
        run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg), asks=3,
                    workers=4, **parallel_kwargs(judge, backend))
    assert len(backend.asked) <= 4  # only the asks already running when the judge tripped


def test_a_budget_stop_records_only_what_was_charged_in_flight(cfg):
    """Review P1: after a stop, no queued ask may start and charge the budget (it once recorded 88 of a 10 limit)."""
    budget = Budget(dataclasses.replace(cfg, max_model_calls=10))
    backend = Backend("c")

    def slow_post(url, payload):  # a real backend takes seconds: the other workers are still waiting on it
        time.sleep(0.05)
        return backend(url, payload)

    def judge(question, answer, reference, contexts):
        budget.charge(model_calls=4)  # like the real judge: charged before each request
        return {"faithfulness": 1.0, "completeness": 1.0}

    with pytest.raises(BudgetExceeded):
        run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=budget, asks=3,
                    workers=4, post=slow_post, judge=judge, coverage=lambda r, c: 0.9)
    assert len(backend.asked) <= 4
    # at most the 4 asks in flight: an answer (2) and a judge charge (4) each
    assert budget.spent()["model_calls"] <= 4 * (run_rag.ANSWER_CALLS + 4)


def test_workers_must_be_at_least_one(cfg):
    with pytest.raises(ValueError, match="workers"):
        run_rag.run(golden(), valid_ids=IDS, base_url="http://x", judge_model="j", budget=Budget(cfg),
                    workers=0, **rag_kwargs(None, []))


def test_default_coverage_gives_each_thread_its_own_client(monkeypatch):
    from evaluations.instruments import eval_common, semantic_metrics

    made: list[object] = []  # every client stays alive here, so no two can share an id
    seen: list[object] = []
    monkeypatch.setattr(eval_common, "voyage_client", lambda: made.append(object()) or made[-1])
    monkeypatch.setattr(semantic_metrics, "greedy_match_fraction",
                        lambda client, sentences, contexts, threshold: (seen.append(client) or 1.0, []))
    coverage = run_rag._default_coverage()
    threads = [threading.Thread(target=coverage, args=("A sentence.", ["c"])) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    coverage("A sentence.", ["c"])
    coverage("A sentence.", ["c"])
    assert len({id(c) for c in seen[:3]}) == 3  # three threads, three clients
    assert seen[3] is seen[4]  # one thread keeps its client


def test_evaluate_passes_rag_workers(cfg):
    world = World({"new": [(0.95, 0.95, 10)]})
    manifest, _, _ = run(cfg, world, previous=None)
    assert cfg.rag_workers == 4
    assert world.workers == [4] and manifest.details["rag_workers"] == 4


# --- a request error on /agent/stream (#114) ------------------------------------------------------------------------


def _good_stream():
    return iter(sse(("exec_result", {"exit_code": 0}), ("done", {"success": True, "attempts": 1})))


def test_agent_request_error_is_asked_once_more_then_contaminates(cfg):
    import requests

    calls = []

    def once_down(u, p):
        calls.append(1)
        if len(calls) == 1:
            raise requests.HTTPError("503")
        return _good_stream()

    result = run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=once_down)
    assert result.per_task["t1"].success is True and len(calls) == 2

    calls.clear()

    def always_down(u, p):
        calls.append(1)
        raise requests.HTTPError("503")

    with pytest.raises(EvaluationContaminated, match="t1"):
        run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=always_down)
    assert len(calls) == 2  # never a third try


def test_agent_stream_that_breaks_midway_is_asked_once_more(cfg):
    import requests

    def breaks():
        yield "event: exec_result"
        raise requests.exceptions.ChunkedEncodingError("connection dropped")

    streams = [breaks(), _good_stream()]
    result = run_agent.run(TASKS[:1], base_url="u", budget=Budget(cfg), post_stream=lambda u, p: streams.pop(0))
    assert result.per_task["t1"].success is True and streams == []
