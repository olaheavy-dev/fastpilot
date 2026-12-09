"""Stage 7, ``evaluate``: score the new index (and, when needed, the previous one) through the published images.

Scores come from the backend image, not from this process: ``BackendPair`` starts one backend container per
collection (and the ``--network none`` runner), so the new and previous corpora are never scored by the same
cached pipeline, and model-written code never runs where a secret is. For each collection the stage asks the
valid golden questions through ``/query`` and the Agent tasks through ``/agent/stream``, and records the
per-question scores (``Scores``; the Agent tasks are ``agent:<id>`` entries).

The previous version's snapshot is downloaded, checked against its recorded SHA-256, restored into Qdrant as
``<collection>_prev`` and scored by its own backend **before** ``decide`` when any of these hold, so a change
in the yardstick never passes for a change in quality:

* the settings migration (the previous index settings differ only in provenance: ``chunker_version``,
  ``qdrant_version`` or ``fastembed_version``; founder, 6 Dec 2026: "Split the list"): the baseline is rebased,
  that is, rescored with the same judge and model, never trusted from the old report. A difference in a
  query-compatibility field (``vector_names.QUERY_COMPAT_FIELDS``) fails closed (``settings-migration``;
  runbook in ``wiki/corpus-refresh.md``);
* the judge model, FastPilot's model, the fallback or the rerank model differs from the recorded scores, or the
  golden set's hash does;
* the new corpus dips against the previous report's scores (reason ``dip``; #109, founder 8 Dec 2026: "Rescore on a
  dip"): the gate averages both side-by-side pairs, so the first pair must be scored the same day too;
* a valid question (or Agent task) has no score in the previous ``report.json``: a stale question that is
  valid again (#35), or a bootstrap report without Agent scores.

When the new corpus scores below the baseline on any compared figure, both are scored once more side by side
here (the backends are up) and recorded; ``decide`` reads that second run. Errors, and so manifests, hold ids,
field names and reason codes only: never question, answer or document text.

The stage also asks the **freshness probes** (report only, never a gate): one question per new or changed docs
page (at most five), through the app's own embedders and hybrid retriever over the new collection in the job's
Qdrant, checking whether the page comes back in the top 10. Evaluate holds what that needs (the Voyage key, the
job's Qdrant and the previous corpus), so publish needs no model key and builds no retriever; the results go to
publish through ``details["probes"]`` (``file_path`` and ranks only, or ``skipped`` with the reason).

``details``: ``probes``, ``scores`` (the new ``Scores`` as a dict), ``baseline_scores`` (the ``Scores`` the comparison
uses, rescored or the previous report's, or ``None`` with no previous corpus), ``rescored_previous``,
``rescore_reasons``, ``rerun`` (``{"new", "current"}`` or ``None``), ``rag_asks`` (asks per golden question,
#109), ``rag_workers`` (asks scored at once, #118), ``valid_ids``, ``stale`` and
``golden_sha256`` (passed on for ``report.json``), ``settings_migration``, ``backend_image``; on a failure
``reason``: ``settings-migration``, ``backend-fingerprint-mismatch``, ``backend-not-ready``,
``collection-mismatch``, ``evaluation-contaminated``, ``previous-snapshot-mismatch`` or the
unsafe-Qdrant-target reason. ``BudgetExceeded`` is not caught; the runner turns it into reason ``budget``.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.components.vector_names import query_compat
from app.config import get_settings
from corpus import manifest as manifests
from corpus import probes as probes_module
from corpus.backends import BackendMismatch, BackendPair
from corpus.budget import Budget, BudgetExceeded
from corpus.config import RefreshConfig
from corpus.manifest import Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_stage
from corpus.schema import MissingScore, Scores
from corpus.stages import build as build_stage
from corpus.stages import decide as decide_stage
from corpus.stages import index as index_stage
from corpus.stages.check_changes import open_store
from corpus.store import CORPUS_PREFIX, CorpusStore, FakeStore, file_digest
from evaluations import golden as golden_module
from evaluations import run_agent, run_rag
from evaluations.golden import Golden
from evaluations.run_rag import CollectionMismatch, EvaluationContaminated

STAGE = "evaluate"
AGENT_TASKS_PATH = Path(__file__).resolve().parents[2] / "evaluations" / "agent_tasks.json"
IMAGE_REPOSITORY = "ghcr.io/olaheavy-dev/fastpilot-{}:sha-{}"
BACKEND_IMAGE_VARIABLE = "CORPUS_BACKEND_IMAGE"
RUNNER_IMAGE_VARIABLE = "CORPUS_RUNNER_IMAGE"


class SnapshotMismatch(RuntimeError):
    """The previous snapshot downloaded from the bucket does not match its recorded SHA-256."""


def _failed(cfg: RefreshConfig, reason: str, **details: Any) -> Manifest:
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="failed", details={"reason": reason, **details})


def _scores(backend_image: str, golden: Golden, rag: run_rag.RagResult, agent: run_agent.AgentResult) -> Scores:
    s = get_settings()
    per: dict[str, dict] = {qid: score.to_dict() for qid, score in rag.per_question.items()}
    for task_id, task in agent.per_task.items():
        per[f"{decide_stage.AGENT_PREFIX}{task_id}"] = {
            "success": 1.0 if task.success else 0.0,
            "first_attempt": 1.0 if task.first_attempt_ok else 0.0,
        }
    return Scores(
        model=s.llm_model,
        fallback_model=s.llm_fallback_model,
        judge_model=s.judge_model,
        voyage_embed_model=s.voyage_embed_model,
        rerank_model=s.voyage_rerank_model,
        backend_image=backend_image,
        golden_sha256=golden.sha256,
        per_question=per,
    )


def rescore_reasons(
    previous: PreviousCorpus, golden: Golden, valid_ids: list[str], task_ids: list[str], *, migration: bool
) -> list[str]:
    """Why the previous snapshot must be rescored before the comparison (empty: its recorded scores are fair)."""
    s, recorded = get_settings(), previous.scores
    reasons = []
    if migration:
        reasons.append("settings-migration")
    if recorded.judge_model != s.judge_model:
        reasons.append("judge-model")
    if (recorded.model, recorded.fallback_model) != (s.llm_model, s.llm_fallback_model):
        reasons.append("model")
    if recorded.rerank_model != s.voyage_rerank_model:
        reasons.append("rerank-model")
    if recorded.golden_sha256 != golden.sha256 or previous.golden_sha256 != golden.sha256:
        reasons.append("golden")
    try:  # the two kinds of entry have different metrics, so each is averaged on its own
        recorded.mean(valid_ids)
        recorded.mean(task_ids)
    except MissingScore:
        reasons.append("missing-score")
    return reasons


class _Previous:
    """The previous snapshot restored into Qdrant as the ``_prev`` collection, at most once, removed afterwards."""

    def __init__(self, cfg: RefreshConfig, previous: PreviousCorpus, backends: Any, store: Any, qdrant: Any):
        self.cfg, self.previous, self.backends, self.store, self.qdrant = cfg, previous, backends, store, qdrant
        self.collection = backends.collection("prev")
        self.restored = False

    def ensure(self) -> None:
        if self.restored:
            return
        version = self.previous.version
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        name = index_stage.snapshot_name(self.backends.fingerprint["collection"])
        with tempfile.TemporaryDirectory(prefix="previous-snapshot-", dir=self.cfg.work_dir) as scratch:
            path = self.store.download(f"{CORPUS_PREFIX}{version.tag}/{name}", Path(scratch) / name)
            if file_digest(path)[1] != version.snapshot_sha256:
                raise SnapshotMismatch(f"the snapshot of {version.tag} does not match its recorded hash")
            self.qdrant.restore(self.collection, path)
        self.restored = True

    def drop(self) -> None:
        if self.restored:
            try:
                self.qdrant.delete_collection(self.collection)
            except Exception:  # noqa: BLE001 (cleanup must not hide the result or the error)
                pass


def run(
    cfg: RefreshConfig,
    *,
    valid_ids: list[str],
    previous: PreviousCorpus | None,
    backends: BackendPair,
    store: CorpusStore | FakeStore,
    budget: Budget,
    golden: Golden,
    agent_tasks: list[dict],
    qdrant: Any,
    stale: list[dict[str, Any]] | None = None,
    rag_run: Callable[..., run_rag.RagResult] = run_rag.run,
    agent_run: Callable[..., run_agent.AgentResult] = run_agent.run,
    pages: list[dict[str, str]] | None = None,
    retrieve: Callable[[str], list[str]] | None = None,
) -> Manifest:
    """Score, rescore the previous snapshot when needed, record the side-by-side rerun of a dip, then ask the
    freshness probes (``pages``: the changed docs pages; ``retrieve``: over the new collection) for the report."""
    judge_model = get_settings().judge_model
    migration = False
    if previous is not None and previous.index_settings != backends.fingerprint:
        if query_compat(previous.index_settings) != query_compat(backends.fingerprint):
            return _failed(cfg, "settings-migration")  # a query-compatibility field differs: fail closed
        migration = index_stage.settings_migration(previous, backends.fingerprint)  # provenance only
    old = _Previous(cfg, previous, backends, store, qdrant) if previous is not None else None

    def score(which: str) -> Scores:
        if which == "prev":
            old.ensure()
        url = backends.url(which)
        rag = rag_run(
            golden, valid_ids=valid_ids, base_url=url, judge_model=judge_model, budget=budget, asks=cfg.rag_asks,
            workers=cfg.rag_workers,
        )
        if rag.collection != backends.collection(which):
            raise CollectionMismatch(f"the {which} backend answered from another collection")
        agent = agent_run(agent_tasks, base_url=url, budget=budget)
        return _scores(backends.backend_image, golden, rag, agent)

    task_ids = [f"{decide_stage.AGENT_PREFIX}{t['id']}" for t in agent_tasks]
    try:
        with backends:
            new = score("new")
            baseline = previous.scores if previous is not None else None
            reasons: list[str] = []
            if previous is not None:
                reasons = rescore_reasons(previous, golden, valid_ids, task_ids, migration=migration)
                if reasons:
                    baseline = score("prev")
            if previous is not None and not reasons and decide_stage.is_dip(new, baseline, valid_ids):
                # The gate averages both pairs (rule C), so a dip against last month's recorded score is first
                # checked against the live corpus scored the same day (#109, founder 8 Dec 2026: "Rescore on a dip").
                reasons = ["dip"]
                baseline = score("prev")
            rerun = None
            if baseline is not None and decide_stage.is_dip(new, baseline, valid_ids):
                rerun = {"new": score("new").to_dict(), "current": score("prev").to_dict()}
    except BackendMismatch as error:
        reason = "backend-fingerprint-mismatch" if error.kind == "fingerprint" else "backend-not-ready"
        return _failed(cfg, reason, fields=error.fields)
    except CollectionMismatch:
        return _failed(cfg, "collection-mismatch")
    except EvaluationContaminated as error:
        return _failed(cfg, "evaluation-contaminated", where=str(error))
    except SnapshotMismatch:
        return _failed(cfg, "previous-snapshot-mismatch")
    finally:
        if old is not None:
            old.drop()

    probes = run_probes(pages or [], retrieve)
    details = {
        "probes": probes,
        "scores": new.to_dict(),
        "baseline_scores": baseline.to_dict() if baseline is not None else None,
        "rescored_previous": bool(reasons),
        "rescore_reasons": reasons,
        "rerun": rerun,
        "rag_asks": cfg.rag_asks,
        "rag_workers": cfg.rag_workers,
        "valid_ids": list(valid_ids),
        "stale": list(stale or []),
        "golden_sha256": golden.sha256,
        "settings_migration": migration,
        "backend_image": backends.backend_image,
    }
    counts = {
        "questions": len(valid_ids),
        "agent_tasks": len(agent_tasks),
        "rescored": int(bool(reasons)),
        "reruns": int(rerun is not None),
    }
    return Manifest(stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts, details=details)


# --- the freshness probes (report only) ---


def documents(cfg: RefreshConfig) -> list[dict[str, Any]]:
    """The build's ``documents.jsonl`` lines (no text: ids, hashes, titles, categories)."""
    path = build_stage.documents_path(cfg)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def changed_pages(docs: list[dict[str, Any]], previous: PreviousCorpus | None) -> list[dict[str, str]]:
    """New or changed documentation pages (the probes' subjects): ``file_path`` and ``title``, in memory only."""
    if previous is None:
        return []
    return [
        {"file_path": d["file_path"], "title": str(d.get("title") or "")}
        for d in docs
        if d.get("source") == "official_docs" and previous.doc_hashes.get(d["file_path"]) != d.get("content_sha256")
    ]


def run_probes(pages: list[dict[str, str]], retrieve: Callable[[str], list[str]] | None) -> dict[str, Any]:
    """Probe results (report only): ``file_path`` and ranks. ``skipped`` says why nothing was asked.

    A probe never fails the stage, except by crossing the budget: ``BudgetExceeded`` is the run's one budget error
    (ruling R1) and passes through.
    """
    empty: dict[str, Any] = {"asked": 0, "found": 0, "results": []}
    asked = probes_module.make_probes(pages)
    if not asked:
        return {**empty, "skipped": "no-changed-pages"}
    if retrieve is None:
        return {**empty, "skipped": "no-retriever"}
    try:
        return probes_module.score(asked, retrieve)
    except BudgetExceeded:
        raise
    except Exception:  # noqa: BLE001 (the type is not even recorded)
        return {**empty, "skipped": "error"}


def make_retriever(url: str, api_key: str, budget: Any) -> Callable[[str], list[str]]:
    """A retrieve function over the new collection in the job's own Qdrant, from the app's own components.

    Embedders are built on the first question (so a missing key becomes a probe error, not a failed stage).
    The Voyage tokens are estimated at 4 characters each and charged to the run's budget.
    """
    from app.components.qdrant_hybrid_retriever import QdrantHybridRetriever
    from corpus.probes import TOP_N

    settings = get_settings()
    parts: dict[str, Any] = {}

    def retrieve(question: str) -> list[str]:
        if not parts:
            from haystack_integrations.components.embedders.fastembed import FastembedSparseTextEmbedder
            from haystack_integrations.components.embedders.voyage_embedders import VoyageTextEmbedder

            parts["dense"] = VoyageTextEmbedder(
                model=settings.voyage_embed_model, output_dimension=settings.voyage_dimension
            )
            parts["sparse"] = FastembedSparseTextEmbedder(model=settings.sparse_model)
            parts["sparse"].warm_up()
            parts["retriever"] = QdrantHybridRetriever(url, api_key, settings.qdrant_collection, top_k=TOP_N)
        budget.charge(embed_tokens=len(question) // 4 + 1)
        dense = parts["dense"].run(text=question)["embedding"]
        sparse = parts["sparse"].run(text=question)["sparse_embedding"]
        found = parts["retriever"].run(query_embedding=dense, query_sparse_embedding=sparse)["documents"]
        return [str(d.meta.get("file_path", "")) for d in found]

    return retrieve


# --- the adapter ---


def image_names() -> tuple[str, str]:
    """The backend and runner image names: from the environment, else ``sha-<first 7 of $GITHUB_SHA>``."""
    backend, runner = os.environ.get(BACKEND_IMAGE_VARIABLE), os.environ.get(RUNNER_IMAGE_VARIABLE)
    if backend and runner:
        return backend, runner
    sha = os.environ.get("GITHUB_SHA", "")[:7]
    if not sha:
        raise RuntimeError(f"set {BACKEND_IMAGE_VARIABLE} and {RUNNER_IMAGE_VARIABLE} (or GITHUB_SHA)")
    return backend or IMAGE_REPOSITORY.format("backend", sha), runner or IMAGE_REPOSITORY.format("runner", sha)


def _models() -> dict[str, str]:
    """The models the backends are told to use; the scores record the same ones."""
    s = get_settings()
    return {
        "LLM_MODEL": s.llm_model,
        "LLM_FALLBACK_MODEL": s.llm_fallback_model,
        "VOYAGE_RERANK_MODEL": s.voyage_rerank_model,
    }


def load_previous(store: CorpusStore | FakeStore, cfg: RefreshConfig) -> PreviousCorpus | None:
    """The baseline check-changes pinned for this run (``None`` when nothing was published)."""
    from corpus.previous import load_baseline

    return load_baseline(store, cfg.work_dir, cfg.run_id)


def load_golden() -> Golden:
    return golden_module.load_with_env_full()


def load_agent_tasks() -> list[dict]:
    return json.loads(AGENT_TASKS_PATH.read_text(encoding="utf-8"))


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry: the valid ids and stale list from golden-health, the fingerprint from index.

    The Qdrant target is the index stage's (``CORPUS_QDRANT_URL``, same safety rules). Containers get nothing
    from this process's environment but what ``BackendPair`` allowlists.
    """
    cfg = ctx.cfg
    manifests.require_ok(STAGE, cfg.work_dir, cfg.run_id)
    health = manifests.read("golden-health", cfg.work_dir)
    indexed = manifests.read("index", cfg.work_dir)
    if health is None or indexed is None:
        raise RuntimeError("evaluate needs the golden-health and index manifests of this run")
    url = os.environ.get(index_stage.TARGET_URL_VARIABLE, "")
    key = os.environ.get(index_stage.TARGET_KEY_VARIABLE, "")
    problem = index_stage.target_problem(url, allow_remote=os.environ.get(index_stage.ALLOW_REMOTE_VARIABLE) == "1")
    if problem:
        return _failed(cfg, index_stage.REASON_TARGET, problem=problem)
    problem = index_stage.key_problem(key)
    if problem:  # before any container starts: the backend would refuse to build its pipeline (503 on /query)
        return _failed(cfg, index_stage.REASON_KEY, problem=problem)
    backend_image, runner_image = image_names()
    store = open_store()
    previous = load_previous(store, cfg)
    backends = BackendPair(
        backend_image=backend_image,
        runner_image=runner_image,
        fingerprint=indexed.details["index_settings"],
        qdrant_url=url,
        qdrant_api_key=key,
        models=_models(),
    )
    return run(
        cfg,
        valid_ids=list(health.details["valid"]),
        previous=previous,
        backends=backends,
        store=store,
        budget=ctx.budget,
        golden=load_golden(),
        agent_tasks=load_agent_tasks(),
        qdrant=index_stage.QdrantHttp(url, key),
        stale=list(health.details.get("stale", [])),
        pages=changed_pages(documents(cfg), previous),
        retrieve=make_retriever(url, key, ctx.budget),
    )


register_stage(STAGE, stage)
