"""``publish``, ``rollback``, retention and the failure report (Task 2.6b). Fakes only: no network, no real thread text.

``FakeStore`` is the bucket; ``FakeSession`` is a GitHub REST stand-in behind the real ``GitHubIssues``, so the
issue templates, labels and hidden markers are exercised as they will run.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import requests

from corpus import manifest as manifests
from corpus import previous as previous_module
from corpus.config import BOOTSTRAP_TAG, RefreshConfig
from corpus.issues import GitHubIssues
from corpus.manifest import Manifest
from corpus.schema import Index, Scores, Version, parse_index
from corpus.stages import publish
from corpus.store import INDEX_KEY, FakeStore, StoreError

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 6)
TAG = "corpus-2026-12-06"
SNAPSHOT = b"snapshot-bytes"
SETTINGS = {
    "collection": "rag_accelerator_capstone_final",
    "voyage_embed_model": "voyage-4-lite",
    "voyage_dimension": 2048,
    "sparse_model": "Qdrant/bm25",
    "fastembed_version": "0.7.1",
    "dense": "text-dense",
    "sparse": "text-sparse",
    "chunker_version": "2",
    "qdrant_version": "1.18.3",
}
STALE = [{"question_id": "Q7", "reason": "source removed", "sources": ["github_issue::9000007"]}]
DOCS = [
    {"file_path": "official_docs::tutorial/new-a/index.md", "source": "official_docs", "title": "New A"},
    {"file_path": "official_docs::tutorial/new-b/index.md", "source": "official_docs", "title": "New B"},
    {"file_path": "github_issue::9000003", "source": "github_issue", "title": "A thread"},
]
RECENT = ["9000001", "9000002", "9000003"]


def scores(sha: str = "g" * 64) -> dict[str, Any]:
    per = {"Q1": {"faithfulness": 0.95, "coverage": 0.95, "completeness": 0.5}}
    per |= {f"agent:t{n}": {"success": 1.0, "first_attempt": 1.0} for n in range(1, 11)}
    return Scores("m", "fm", "j", "voyage-4-lite", "rerank-2.5", "ghcr.io/x/backend:sha-abc1234", sha, per).to_dict()


@pytest.fixture
def cfg(tmp_path: Path) -> RefreshConfig:
    return RefreshConfig(work_dir=tmp_path / "work", run_id="run-1")


NO_PROBES = {"asked": 0, "found": 0, "results": [], "skipped": "no-retriever"}


def seed(
    cfg: RefreshConfig,
    *,
    decide: str = "ok",
    docs: list[dict] | None = None,
    probes: dict | None = None,
    baseline: dict | None = None,
    **details: Any,
) -> None:
    """The files and manifests the earlier stages leave in ``work_dir`` for an ok run (``pin`` sets the baseline)."""
    work = cfg.work_dir
    (work / "build").mkdir(parents=True, exist_ok=True)
    lines = []
    for doc in docs or DOCS:
        lines.append(
            json.dumps(
                {
                    **doc,
                    "source_id": "x",
                    "content_sha256": hashlib.sha256(doc["file_path"].encode()).hexdigest(),
                    "category": "tutorial",
                }
            )
        )
    (work / "build" / "documents.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (work / "index").mkdir(exist_ok=True)
    (work / "index" / "rag_accelerator_capstone_final.snapshot").write_bytes(SNAPSHOT)
    digest = hashlib.sha256(SNAPSHOT).hexdigest()
    (work / "index" / "rag_accelerator_capstone_final.snapshot.sha256").write_text(f"{digest}  x\n", encoding="utf-8")
    (work / "fetched" / "github").mkdir(parents=True, exist_ok=True)
    (work / "fetched" / "github" / "1.json").write_text("{}", encoding="utf-8")
    spent = {"model_calls": 120, "usd": 1.25, "embed_tokens": 900_000}
    build = Manifest(
        "build",
        cfg.run_id,
        "ok",
        {"documents": len(docs or DOCS)},
        {
            "counts": {"official_docs": 2, "github_issue": 1},
            "category_counts": {"tutorial": 3},
            "template_ref": "v0.9.0",
            "recent_ids": RECENT,
        },
        started="2026-12-06T10:00:00+00:00",
    )
    index = Manifest(
        "index",
        cfg.run_id,
        "ok",
        {"chunks": 3300, "snapshot_bytes": len(SNAPSHOT)},
        {
            "index_settings": SETTINGS,
            "snapshot": "rag_accelerator_capstone_final.snapshot",
            "snapshot_sha256": digest,
        },
    )
    health = Manifest("golden-health", cfg.run_id, "ok", {}, {"valid": ["Q1"], "stale": STALE})
    evaluate = Manifest(
        "evaluate", cfg.run_id, "ok", {},
        {"backend_image": "ghcr.io/x/backend:sha-abc1234", "probes": probes if probes is not None else NO_PROBES},
    )  # fmt: skip
    d = {
        "reasons": [] if decide == "ok" else ["floor-faithfulness"],
        "scores": scores(),
        "baseline_scores": scores(),
        "valid_ids": ["Q1"],
        "stale": STALE,
        "golden_sha256": "g" * 64,
        "rerun": None,
        "spent": spent,
        "means": {"faithfulness": 0.95, "coverage": 0.95, "agent_success": 1.0},
        "baseline_means": {"faithfulness": 0.94, "coverage": 0.96, "agent_success": 1.0},
        **details,
    }
    decided = Manifest("decide", cfg.run_id, decide, {}, d, finished="2026-12-06T11:00:00+00:00")
    earlier = [Manifest("check-changes", cfg.run_id, "ok", {}, {"baseline": baseline})]
    earlier += [Manifest(n, cfg.run_id, "ok") for n in ("fetch", "validate")]
    for m in (*earlier, build, index, health, evaluate, decided):
        manifests.write(m, work)


def version(seq: int, tag: str, *, status: str = "published", bootstrap: bool = False, **kw: Any) -> Version:
    base = parse_index((FIXTURES / "index_v1.json").read_bytes()).versions[0]
    return replace(
        base, seq=seq, tag=tag, date=tag.removeprefix("corpus-")[:10], status=status, bootstrap=bootstrap, **kw
    )


def make_store(*versions: Version, store: FakeStore | None = None) -> FakeStore:
    """A bucket whose ``index.json`` lists ``versions``, each with its report, documents and snapshot objects."""
    store = store or FakeStore(clock=lambda: NOW)
    report = (FIXTURES / "bootstrap_report.json").read_bytes()
    docs = (FIXTURES / "bootstrap_documents.jsonl").read_bytes()
    for v in versions:
        store.put(f"corpus/{v.tag}/report.json", report, modified=NOW - timedelta(days=60))
        store.put(f"corpus/{v.tag}/documents.jsonl", docs, modified=NOW - timedelta(days=60))
        store.put(f"corpus/{v.tag}/.claim", b"old-run", modified=NOW - timedelta(days=60))
    if versions:
        store.write_index(Index(schema_version=1, versions=list(versions)), if_match=store.read_index()[1])
    return store


class Response:
    def __init__(self, payload: Any, status: int = 200):
        self._payload, self.status_code = payload, status

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"MARKER-LEAK status {self.status_code}")


class FakeSession:
    """The GitHub REST calls ``GitHubIssues`` makes: list (by label, state, page), create, update."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.comments: list[tuple[int, str]] = []
        self.runs: list[str] = []  # when each workflow run was created

    def get(self, url: str, params: dict | None = None, headers: dict | None = None, timeout: float = 0) -> Response:
        params = params or {}
        self.calls.append(("GET", url))
        if url.endswith("/actions/workflows/corpus-refresh.yml/runs"):
            assert params["branch"] == "main" and params["created"].startswith(">=")
            return Response({"total_count": sum(r >= params["created"][2:] for r in self.runs)})
        found = [i for i in self.issues if params["labels"] in i["labels"] and i["state"] == params["state"]]
        per, page = int(params.get("per_page", 30)), int(params.get("page", 1))
        return Response(
            [dict(i, labels=[{"name": n} for n in i["labels"]]) for i in found[(page - 1) * per : page * per]]
        )

    def post(self, url: str, json: dict | None = None, headers: dict | None = None, timeout: float = 0) -> Response:
        self.calls.append(("POST", url))
        if url.endswith("/comments"):
            self.comments.append((int(url.split("/")[-2]), (json or {})["body"]))
            return Response({"id": 1}, 201)
        issue = {"number": len(self.issues) + 1, "state": "open", **(json or {})}
        self.issues.append(issue)
        return Response({"number": issue["number"]}, 201)

    def patch(self, url: str, json: dict | None = None, headers: dict | None = None, timeout: float = 0) -> Response:
        self.calls.append(("PATCH", url))
        number = int(url.rsplit("/", 1)[1])
        next(i for i in self.issues if i["number"] == number).update(json or {})
        return Response({"number": number})


class BrokenSession(FakeSession):
    def post(self, *a: Any, **k: Any) -> Response:
        raise requests.ConnectionError("MARKER-LEAK connection reset")


def github(session: FakeSession | None = None) -> GitHubIssues:
    return GitHubIssues("olaheavy-dev/fastpilot", "token-not-printed", session=session or FakeSession())


def bodies(session: FakeSession) -> list[str]:
    return [i["title"] + "\n" + i["body"] for i in session.issues]


def kinds(session: FakeSession, kind: str) -> list[dict]:
    return [i for i in session.issues if f"<!-- corpus-refresh:{kind}:" in i["body"]]


def pin(cfg: RefreshConfig, store: FakeStore) -> None:
    """Pin the store's newest published version as this run's baseline, as check-changes would have."""
    from corpus.previous import baseline_ref
    from corpus.schema import latest_published

    found = manifests.read("check-changes", cfg.work_dir)
    baseline = baseline_ref(latest_published(store.read_index()[0]))
    manifests.write(replace(found, details={**found.details, "baseline": baseline}), cfg.work_dir)


def run(cfg, store, gh, *, pinned: bool = True, **kw):
    """``publish.run`` with the store's newest published version pinned (``pinned=False``: as seeded)."""
    kw.setdefault("today", TODAY)
    kw.setdefault("now", NOW)
    if pinned:
        pin(cfg, store)
    return publish.run(cfg, store=store, gh=gh, **kw)


def index_of(store: FakeStore) -> Index:
    return store.read_index()[0]


# --- publishing ------------------------------------------------------------------------------------------------


def test_publish_uploads_six_files_then_lists_the_version_and_opens_notice(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg)
    found = {"file_path": "official_docs::tutorial/new-a/index.md", "found": True, "rank": 1}
    missed = {"file_path": "official_docs::tutorial/new-b/index.md", "found": False, "rank": None}
    seed(cfg, probes={"asked": 2, "found": 1, "results": [found, missed]})  # what evaluate recorded
    result = run(cfg, store, github(session))
    assert result.status == "ok" and result.details["tag"] == TAG and result.details["seq"] == 2
    names = {k.rsplit("/", 1)[1] for k in store.objects if k.startswith(f"corpus/{TAG}/")}
    assert names == {
        ".claim",
        "rag_accelerator_capstone_final.snapshot",
        "rag_accelerator_capstone_final.snapshot.sha256",
        "documents.jsonl",
        "sources.tar.gz",
        "manifests.tar.gz",
        "report.json",
    }
    assert store.objects[f"corpus/{TAG}/.claim"] == b"run-1"
    entry = index_of(store).versions[-1]
    assert (entry.tag, entry.seq, entry.status, entry.date, entry.chunks, entry.bootstrap) == (
        TAG,
        2,
        "published",
        "2026-12-06",
        3300,
        False,
    )
    assert entry.snapshot_sha256 == hashlib.sha256(SNAPSHOT).hexdigest() and entry.snapshot_bytes == len(SNAPSHOT)
    assert entry.qdrant_version == "1.18.3" and entry.backend_image == "ghcr.io/x/backend:sha-abc1234"
    (notice,) = kinds(session, "published")
    assert notice["title"] == f"Corpus refresh: {TAG} published" and notice["labels"] == ["corpus-refresh"]
    body = notice["body"]
    assert "within a day" in body and "corpus-rollback.yml" in body
    assert "0.950" in body and "0.940" in body  # scores against the baseline
    assert "Q7" in body and "source removed" in body  # the stale question
    assert "found 1 of 2" in body  # probe results, from the evaluate manifest
    assert "official_docs: 2" in body and "github_issue: 1" in body
    assert "https://github.com/fastapi/fastapi/issues/9000003" in body and "9000001" not in body  # new threads only
    assert "$1.25" in body and "120 model calls" in body and "1 hour" in body  # cost and duration
    assert "A thread" not in body and "New A" not in body  # no titles


def test_index_written_only_after_uploads_verified(cfg):
    class Tampering(FakeStore):
        def _put_file_new(self, key: str, path: Path) -> None:
            super()._put_file_new(key, path)
            if key.endswith("report.json"):
                self.objects[key] = b"tampered"

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), store=Tampering(clock=lambda: NOW))
    before, session = store.objects[INDEX_KEY], FakeSession()
    seed(cfg)
    result = run(cfg, store, github(session))
    assert result.status == "failed" and result.details["reason"] == "upload-mismatch"
    assert store.objects[INDEX_KEY] == before and store.deleted == [] and session.issues == []


def test_index_write_conflict_fails_without_writing(cfg):
    other = b""

    class Racing(FakeStore):
        def _put_file_new(self, key: str, path: Path) -> None:
            nonlocal other
            super()._put_file_new(key, path)
            if not other:  # another writer replaces index.json while this run is uploading
                idx = parse_index(self.objects[INDEX_KEY])
                other = Index(1, [*idx.versions, version(2, "corpus-2026-12-05")]).to_json()
                self.put(INDEX_KEY, other)

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), store=Racing(clock=lambda: NOW))
    session = FakeSession()
    seed(cfg)
    result = run(cfg, store, github(session))
    assert result.status == "failed" and result.details["reason"] == "index-conflict"
    assert store.objects[INDEX_KEY] == other and session.issues == [] and store.deleted == []


def test_rerun_after_partial_publish_takes_next_suffix(cfg):
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    store.put(f"corpus/{TAG}/.claim", b"crashed-run")
    store.put(f"corpus/{TAG}/report.json", b"half")
    seed(cfg)
    result = run(cfg, store, github())
    assert result.status == "ok" and result.details["tag"] == f"{TAG}.2"
    assert [v.tag for v in index_of(store).versions] == [BOOTSTRAP_TAG, f"{TAG}.2"]  # the leftover is not listed
    assert store.objects[f"corpus/{TAG}/report.json"] == b"half" and store.deleted == []
    report = json.loads(store.objects[f"corpus/{TAG}.2/report.json"])
    assert report["tag"] == f"{TAG}.2"


def test_two_publishers_interleaving_uploads_never_overwrite(cfg, tmp_path, monkeypatch):
    cfg_b = RefreshConfig(work_dir=tmp_path / "work-b", run_id="run-b")
    seed(cfg)
    seed(cfg_b)
    session_b = FakeSession()
    outcome: dict[str, Manifest] = {}

    class Interleaving(FakeStore):
        def _put_file_new(self, key: str, path: Path) -> None:
            super()._put_file_new(key, path)
            if key.endswith("documents.jsonl") and "b" not in outcome:
                outcome["b"] = Manifest("x", "x", "ok")  # guard against recursion
                outcome["b"] = run(cfg_b, self, github(session_b))

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), store=Interleaving(clock=lambda: NOW))
    # B chose the same tag before A claimed it (the window between choosing and claiming)
    from corpus import schema

    real = schema.next_tag
    calls = []

    def fake_next_tag(idx, today, *, taken):
        calls.append(taken)
        return TAG if len(calls) <= 2 else real(idx, today, taken=taken)

    monkeypatch.setattr(publish, "next_tag", fake_next_tag)
    result_a = run(cfg, store, github())
    assert result_a.status == "ok" and result_a.details["tag"] == TAG
    assert outcome["b"].status == "failed" and outcome["b"].details["reason"] == "version exists"
    assert store.deleted == [] and session_b.issues == []
    assert store.objects[f"corpus/{TAG}/.claim"] == b"run-1"
    report = json.loads(store.objects[f"corpus/{TAG}/report.json"])
    assert report["tag"] == TAG
    entry = index_of(store).versions[-1]
    assert entry.tag == TAG and entry.snapshot_sha256 == hashlib.sha256(SNAPSHOT).hexdigest()
    assert len([v for v in index_of(store).versions if v.tag == TAG]) == 1


def test_failed_decision_publishes_nothing(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    before = dict(store.objects)
    seed(cfg, decide="failed")
    result = run(cfg, store, github(session))
    assert result.status == "failed" and result.details["reason"] == "gate"
    assert store.objects == before and session.issues == []


def test_publish_without_the_flag_only_reports(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    before = dict(store.objects)
    seed(cfg)
    result = run(cfg, store, None, dry_run=True)
    assert result.status == "ok" and result.details["dry_run"] is True and result.details["tag"] == TAG
    assert store.objects == before and session.issues == []
    assert json.loads((cfg.work_dir / "publish" / "report.json").read_text())["tag"] == TAG


def test_report_json_round_trips_through_previous_load(cfg):
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    seed(cfg)
    assert run(cfg, store, github()).status == "ok"
    published = index_of(store).versions[-1]
    loaded = previous_module.load(store, published)
    assert loaded.counts == {"official_docs": 2, "github_issue": 1}
    assert loaded.category_counts == {"tutorial": 3} and loaded.template_ref == "v0.9.0"
    assert loaded.recent_ids == frozenset(RECENT)
    assert loaded.scores == Scores.from_dict(scores()) and loaded.golden_sha256 == "g" * 64
    assert loaded.index_settings == SETTINGS and loaded.stale == STALE
    assert set(loaded.doc_hashes) == {d["file_path"] for d in DOCS}
    report = json.loads(store.objects[f"corpus/{TAG}/report.json"])
    assert report["health_queries"] and report["chunks"] == 3300 and report["documents"] == 3
    assert report["backend_image"] == "ghcr.io/x/backend:sha-abc1234" and report["tag"] == TAG


def test_a_success_closes_the_open_failure_issue(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    gh = github(session)
    gh.upsert("failure", "monthly", "Corpus refresh failed", "old body")
    seed(cfg)
    assert run(cfg, store, gh).status == "ok"
    assert kinds(session, "failure")[0]["state"] == "closed"


def test_stale_question_opens_one_issue_per_question(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    gh = github(session)
    seed(cfg)
    run(cfg, store, gh)
    (issue,) = kinds(session, "stale")
    assert "Q7" in issue["title"] and "source removed" in issue["body"] and "github_issue::9000007" in issue["body"]
    # next month: the same question, still stale (updated, not duplicated), and a second one
    more = [*STALE, {"question_id": "Q9", "reason": "answer no longer supported", "sources": ["official_docs::a"]}]
    seed(cfg, stale=more)
    store.delete_prefix(f"corpus/{TAG}/")
    store.write_index(Index(1, [version(1, BOOTSTRAP_TAG, bootstrap=True)]), if_match=store.read_index()[1])
    run(cfg, store, gh)
    stale = kinds(session, "stale")
    assert sorted(i["title"] for i in stale) == sorted(f"Golden question {q} is stale" for q in ("Q7", "Q9"))
    assert len(stale) == 2


# --- warnings after the index write ----------------------------------------------------------------------------


def test_notice_or_retention_error_after_index_write_is_a_warning(cfg):
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    seed(cfg)
    result = run(cfg, store, github(BrokenSession()))
    assert result.status == "ok" and result.details["tag"] == TAG
    assert "notice-failed" in result.details["warnings"]
    assert index_of(store).versions[-1].tag == TAG  # published all the same
    assert "MARKER-LEAK" not in json.dumps(result.details)

    class BrokenDelete(FakeStore):
        def _delete_keys(self, keys: list[str]) -> None:
            raise StoreError("MARKER-LEAK delete failed")

    old = [version(n, f"corpus-2026-0{n}-01") for n in range(2, 8)]
    store2 = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), *old, store=BrokenDelete(clock=lambda: NOW))
    cfg2 = replace(cfg, work_dir=cfg.work_dir / "two")
    seed(cfg2)
    session = FakeSession()
    result2 = run(cfg2, store2, github(session))
    assert result2.status == "ok" and "retention-failed" in result2.details["warnings"]
    (notice,) = kinds(session, "published")
    assert "retention-failed" in notice["body"] and "failed" not in notice["title"]
    assert "MARKER-LEAK" not in json.dumps(result2.details)


# --- retention -------------------------------------------------------------------------------------------------


class Ordered(FakeStore):
    def __init__(self, clock):
        super().__init__(clock=clock)
        self.events: list[str] = []

    def _put_bytes(self, key, body, *, if_match, content_type=None):
        super()._put_bytes(key, body, if_match=if_match, content_type=content_type)
        if key == INDEX_KEY:
            self.events.append("index")

    def _delete_keys(self, keys):
        self.events.append("delete")
        super()._delete_keys(keys)


def test_retention_keeps_three_newest_and_bootstrap(cfg):
    boot = version(1, BOOTSTRAP_TAG, bootstrap=True)
    published = [version(n, f"corpus-2026-0{n}-01") for n in range(2, 7)]  # seq 2..6
    old_rolled = version(7, "corpus-2026-08-01", status="rolled-back")
    new_rolled = version(8, "corpus-2026-12-01", status="rolled-back")
    store = make_store(boot, *published, old_rolled, new_rolled, store=Ordered(lambda: NOW))
    store.put("corpus/corpus-2026-10-01/.claim", b"x", modified=NOW - timedelta(days=8))  # unlisted, stale claim
    store.put("corpus/corpus-2026-10-01/report.json", b"x", modified=NOW - timedelta(days=8))
    store.put("corpus/corpus-2026-10-02/.claim", b"x", modified=NOW - timedelta(days=1))  # unlisted, young claim
    store.put("corpus/corpus-2026-10-03/report.json", b"x", modified=NOW - timedelta(days=9))  # no claim, old
    store.put("corpus/corpus-2026-10-04/report.json", b"x", modified=NOW - timedelta(days=2))  # no claim, young
    store.put("runs/old-run/manifests.tar.gz", b"x", modified=NOW - timedelta(days=40))
    store.put("runs/new-run/manifests.tar.gz", b"x", modified=NOW - timedelta(days=5))
    seed(cfg)
    result = run(cfg, store, github())
    assert result.status == "ok" and result.details["warnings"] == []
    idx = index_of(store)
    listed = {v.tag for v in idx.versions}
    # newest three published (not counting the bootstrap), the bootstrap, the recent rollback, and the new one
    assert listed == {BOOTSTRAP_TAG, "corpus-2026-06-01", "corpus-2026-05-01", TAG, "corpus-2026-12-01"}
    assert store.events.index("delete") > max(i for i, e in enumerate(store.events) if e == "index")
    gone = {k.split("/")[1] for k in store.deleted if k.startswith("corpus/")}
    assert gone == {
        "corpus-2026-02-01",
        "corpus-2026-03-01",
        "corpus-2026-04-01",
        "corpus-2026-08-01",
        "corpus-2026-10-01",
        "corpus-2026-10-03",
    }
    for folder in gone:
        deleted_here = [k for k in store.deleted if k.startswith(f"corpus/{folder}/")]
        assert deleted_here[-1].endswith("/.claim") or ".claim" not in "".join(deleted_here)
    assert (
        "corpus/corpus-2026-10-02/.claim" in store.objects and "corpus/corpus-2026-10-04/report.json" in store.objects
    )
    assert f"corpus/{BOOTSTRAP_TAG}/report.json" in store.objects
    assert "runs/old-run/manifests.tar.gz" not in store.objects and "runs/new-run/manifests.tar.gz" in store.objects
    assert result.details["retention"]["versions_removed"] == [
        "corpus-2026-02-01",
        "corpus-2026-03-01",
        "corpus-2026-04-01",
        "corpus-2026-08-01",
    ]


def test_retention_never_touches_the_bootstrap_folder_even_unlisted(cfg):
    store = make_store(version(1, "corpus-2026-11-01"))
    store.put(f"corpus/{BOOTSTRAP_TAG}/.claim", b"x", modified=NOW - timedelta(days=200))
    store.put(f"corpus/{BOOTSTRAP_TAG}/report.json", b"x", modified=NOW - timedelta(days=200))
    seed(cfg)
    assert run(cfg, store, github()).status == "ok"
    assert f"corpus/{BOOTSTRAP_TAG}/.claim" in store.objects and f"corpus/{BOOTSTRAP_TAG}/report.json" in store.objects
    assert not any(k.startswith(f"corpus/{BOOTSTRAP_TAG}/") for k in store.deleted)


# --- rollback --------------------------------------------------------------------------------------------------


def test_rollback_marks_rolled_back_only(cfg):
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), version(2, "corpus-2026-11-01"))
    objects = {k for k in store.objects if k != INDEX_KEY}
    session = FakeSession()
    result = publish.rollback("corpus-2026-11-01", store=store, gh=github(session), run_id="r1")
    assert result.status == "ok"
    statuses = {v.tag: v.status for v in index_of(store).versions}
    assert statuses == {BOOTSTRAP_TAG: "published", "corpus-2026-11-01": "rolled-back"}
    assert {k for k in store.objects if k != INDEX_KEY} == objects and store.deleted == []
    (notice,) = kinds(session, "rollback")
    assert "corpus-2026-11-01" in notice["title"]


def test_rollback_refuses_the_only_published_version():
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), version(2, "corpus-2026-11-01", status="rolled-back"))
    before = store.objects[INDEX_KEY]
    result = publish.rollback(BOOTSTRAP_TAG, store=store, gh=github(), run_id="r1")
    assert result.status == "failed" and result.details["reason"] == "only-published-version"
    assert store.objects[INDEX_KEY] == before


@pytest.mark.parametrize("tag", ["corpus-2026-12-02; rm -rf /", "../corpus-2026-12-02", "corpus-2026-1-2", ""])
def test_rollback_refuses_bad_tag(tag):
    class Exploding(FakeStore):
        def _get_bytes(self, key):
            raise AssertionError("a bad tag must be refused before any call")

    result = publish.rollback(tag, store=Exploding(), gh=github(), run_id="r1")
    assert result.status == "failed" and result.details["reason"] == "bad-tag"


def test_rollback_refuses_an_unknown_or_already_rolled_back_tag():
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), version(2, "corpus-2026-11-01", status="rolled-back"))
    assert (
        publish.rollback("corpus-2026-09-09", store=store, gh=github(), run_id="r").details["reason"] == "unknown-tag"
    )
    again = publish.rollback("corpus-2026-11-01", store=store, gh=github(), run_id="r")
    assert again.status == "failed" and again.details["reason"] == "not-published"


def test_rollback_index_conflict_fails():
    class Racing(FakeStore):
        def _put_bytes(self, key, body, *, if_match, content_type=None):
            if key == INDEX_KEY and getattr(self, "armed", False):
                self.armed = False
                self.put(INDEX_KEY, b"{}")
            super()._put_bytes(key, body, if_match=if_match, content_type=content_type)

    store = make_store(
        version(1, BOOTSTRAP_TAG, bootstrap=True), version(2, "corpus-2026-11-01"), store=Racing(clock=lambda: NOW)
    )
    store.armed = True
    result = publish.rollback("corpus-2026-11-01", store=store, gh=github(), run_id="r")
    assert result.status == "failed" and result.details["reason"] == "index-conflict"


# --- the failure report ----------------------------------------------------------------------------------------


def failed_run(cfg: RefreshConfig, **details: Any) -> None:
    manifests.write(Manifest("check-changes", cfg.run_id, "ok"), cfg.work_dir)
    manifests.write(Manifest("fetch", cfg.run_id, "failed", {}, details), cfg.work_dir)


def test_failure_issue_is_fixed_template(cfg):
    store, session = FakeStore(clock=lambda: NOW), FakeSession()
    failed_run(cfg, reason="MARKER-LEAK thread text", error_type="Boom", message="MARKER-LEAK thread text")
    result = publish.report_failure(cfg, store=store, gh=github(session))
    assert result.status == "ok"
    (issue,) = kinds(session, "failure")
    assert "fetch" in issue["body"] and "unknown" in issue["body"] and "Boom" in issue["body"]
    assert "MARKER-LEAK" not in issue["title"] + issue["body"]
    assert f"runs/{cfg.run_id}/manifests.tar.gz" in store.objects  # the manifests go to the private bucket
    # a known reason code is shown, and a second report updates the same issue
    failed_run(cfg, reason="budget")
    publish.report_failure(cfg, store=store, gh=github(session))
    (issue,) = kinds(session, "failure")
    assert "budget" in issue["body"] and len(session.issues) == 1


def test_failure_report_names_the_stage_that_did_not_finish(cfg):
    session = FakeSession()
    manifests.write(Manifest("check-changes", cfg.run_id, "ok"), cfg.work_dir)
    manifests.write(Manifest("fetch", cfg.run_id, "ok"), cfg.work_dir)
    publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    (issue,) = kinds(session, "failure")
    assert "validate" in issue["body"] and "not-finished" in issue["body"]


def test_failure_report_shows_decide_reason_codes(cfg):
    session = FakeSession()
    for stage in ("check-changes", "fetch", "validate", "build", "index", "golden-health", "evaluate"):
        manifests.write(Manifest(stage, cfg.run_id, "ok"), cfg.work_dir)
    manifests.write(
        Manifest("decide", cfg.run_id, "failed", {}, {"reason": "gate", "reasons": ["floor-faithfulness", "x y z"]}),
        cfg.work_dir,
    )
    publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    body = kinds(session, "failure")[0]["body"]
    assert "floor-faithfulness" in body and "x y z" not in body


@pytest.mark.parametrize("last, status", [("publish", "ok"), ("check-changes", "no-change")])
def test_a_run_cancelled_after_it_finished_opens_no_failure_issue(cfg, last, status):
    """A cancel in the seconds after a stage run ended still runs the report step: nothing failed."""
    session = FakeSession()
    for stage in manifests.STAGES[: manifests.STAGES.index(last)]:
        manifests.write(Manifest(stage, cfg.run_id, "ok"), cfg.work_dir)
    manifests.write(Manifest(last, cfg.run_id, status), cfg.work_dir)
    result = publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    assert result.status == "ok" and result.details["nothing_failed"] is True
    assert session.issues == []


def _all_ok_until_publish(cfg: RefreshConfig) -> None:
    for stage in manifests.STAGES[:-1]:
        manifests.write(Manifest(stage, cfg.run_id, "ok"), cfg.work_dir)


@pytest.mark.parametrize("reason", [None, "store-error", "error"])
def test_unfinished_publish_does_not_claim_nothing_was_published(cfg, reason):
    session = FakeSession()
    _all_ok_until_publish(cfg)
    if reason:  # a lost response can hide an index write that worked
        manifests.write(Manifest("publish", cfg.run_id, "failed", {}, {"reason": reason}), cfg.work_dir)
    publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    body = kinds(session, "failure")[0]["body"]
    assert "Nothing was published" not in body
    assert (
        "Publish did not finish, so the version may already be listed. "
        "Check `corpus/index.json` before you run it again."
    ) in body


@pytest.mark.parametrize("stage, reason", [("fetch", "error"), ("publish", "index-conflict")])
def test_a_failure_before_the_index_write_says_nothing_was_published(cfg, stage, reason):
    session = FakeSession()
    _all_ok_until_publish(cfg)
    manifests.write(Manifest(stage, cfg.run_id, "failed", {}, {"reason": reason}), cfg.work_dir)
    publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    body = kinds(session, "failure")[0]["body"]
    assert "Nothing was published." in body
    assert "closed by the next published refresh" in body  # a no-change month does not close it


@pytest.mark.parametrize(
    "variable, outcome, code",
    [
        ("PREPARE_OUTCOME", "failure", "prepare-failed"),
        ("GOLDEN_OUTCOME", "failure", "golden-file-failed"),
        ("PREPARE_OUTCOME", "cancelled", "not-finished"),
    ],
)
def test_failure_before_the_first_stage_names_the_step(cfg, monkeypatch, variable, outcome, code):
    monkeypatch.setenv("PREPARE_OUTCOME", "success")
    monkeypatch.setenv("GOLDEN_OUTCOME", "success")
    monkeypatch.setenv(variable, outcome)
    session = FakeSession()
    publish.report_failure(cfg, store=FakeStore(), gh=github(session))
    body = kinds(session, "failure")[0]["body"]
    assert "stopped before the first stage" in body and f"- {code}" in body
    assert "check-changes" not in body


# --- GitHubIssues ------------------------------------------------------------------------------------------------


def test_github_issues_finds_its_own_by_label_and_marker():
    session = FakeSession()
    session.issues.append(
        {"number": 1, "state": "open", "title": "mine?", "body": "no marker", "labels": ["corpus-refresh"]}
    )
    session.issues.append(
        {"number": 2, "state": "open", "title": "other", "body": "<!-- corpus-refresh:stale:Q1 -->", "labels": ["bug"]}
    )
    gh = github(session)
    number = gh.upsert("stale", "Q1", "T", "body")
    assert number == 3  # neither of the others is ours
    assert gh.upsert("stale", "Q1", "T2", "body2") == 3
    assert session.issues[2]["title"] == "T2" and session.issues[2]["body"].strip().endswith(
        "<!-- corpus-refresh:stale:Q1 -->"
    )
    assert gh.close("stale", "Q1") is True and gh.close("stale", "nope") is False


def test_github_issues_refuses_a_kind_or_key_that_could_break_the_marker():
    gh = github()
    with pytest.raises(ValueError):
        gh.upsert("stale", "Q1 --> <script>", "T", "b")
    with pytest.raises(ValueError):
        gh.upsert("Bad Kind", "Q1", "T", "b")


def test_github_issues_pages_through_the_list():
    session = FakeSession()
    for n in range(120):
        session.issues.append(
            {
                "number": n + 1,
                "state": "open",
                "title": "t",
                "body": f"<!-- corpus-refresh:stale:K{n} -->",
                "labels": ["corpus-refresh"],
            }
        )
    gh = github(session)
    assert gh.upsert("stale", "K119", "t", "b") == 120


def test_github_issues_from_environment(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        GitHubIssues.from_env()
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "olaheavy-dev/fastpilot")
    assert GitHubIssues.from_env().repo == "olaheavy-dev/fastpilot"


def test_open_write_store_needs_the_write_secrets(monkeypatch):
    for name in ("R2_ENDPOINT", "R2_WRITE_ACCESS_KEY_ID", "R2_WRITE_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="R2_WRITE_ACCESS_KEY_ID"):
        publish.open_write_store()


# --- the stage and the modes -----------------------------------------------------------------------------------


def test_stage_and_modes_are_registered_by_name():
    from corpus import refresh

    assert refresh._STAGE_FUNCS["publish"] is publish.stage
    assert refresh._MODE_FUNCS["rollback"] is publish.rollback_mode
    assert refresh._MODE_FUNCS["report-failure"] is publish.report_failure_mode


def test_publish_stage_without_the_flag_makes_no_write(cfg, monkeypatch):
    from corpus.refresh import StageContext

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    before = dict(store.objects)
    monkeypatch.setattr(publish, "open_read_store", lambda: store)
    monkeypatch.setattr(publish, "open_write_store", lambda: (_ for _ in ()).throw(AssertionError("no write keys")))
    seed(cfg)
    pin(cfg, store)
    result = publish.stage(StageContext(cfg=cfg, budget=None, publish=False))  # type: ignore[arg-type]
    assert result.status == "ok" and result.details["dry_run"] is True and store.objects == before


def test_publish_stage_with_the_flag_publishes(cfg, monkeypatch):
    from corpus.refresh import StageContext

    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    monkeypatch.setattr(publish, "open_write_store", lambda: store)
    monkeypatch.setattr(GitHubIssues, "from_env", classmethod(lambda cls: github(session)))
    seed(cfg)
    pin(cfg, store)
    result = publish.stage(StageContext(cfg=cfg, budget=None, publish=True))  # type: ignore[arg-type]
    assert result.status == "ok" and result.details["dry_run"] is False
    assert index_of(store).versions[-1].tag == result.details["tag"]


def test_rollback_mode_exit_codes(cfg, monkeypatch, capsys):
    import argparse

    from corpus.refresh import StageContext

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True), version(2, "corpus-2026-11-01"))
    monkeypatch.setattr(publish, "open_write_store", lambda: store)
    monkeypatch.setattr(GitHubIssues, "from_env", classmethod(lambda cls: github()))
    ctx = StageContext(cfg=cfg, budget=None)  # type: ignore[arg-type]
    assert publish.rollback_mode(ctx, argparse.Namespace(rollback="corpus-2026-11-01")) == 0
    assert publish.rollback_mode(ctx, argparse.Namespace(rollback="corpus-2026-11-01")) == 1
    out = capsys.readouterr()
    assert "stage=rollback status=ok" in out.out and "not-published" in out.err


def test_report_failure_mode_survives_a_broken_bucket(cfg, monkeypatch, capsys):
    import argparse

    from corpus.refresh import StageContext

    class Down(FakeStore):
        def _put_file_new(self, key, path):
            raise StoreError("MARKER-LEAK down")

    session = FakeSession()
    failed_run(cfg, reason="budget")
    monkeypatch.setattr(publish, "open_write_store", lambda: Down())
    monkeypatch.setattr(GitHubIssues, "from_env", classmethod(lambda cls: github(session)))
    ctx = StageContext(cfg=cfg, budget=None)  # type: ignore[arg-type]
    assert publish.report_failure_mode(ctx, argparse.Namespace()) == 0
    assert len(kinds(session, "failure")) == 1  # the issue still opens
    out = capsys.readouterr()
    assert "MARKER-LEAK" not in out.out + out.err
    assert "warning=manifests-not-uploaded" in out.out  # the only sign that the write keys do not work


# --- the run summary -------------------------------------------------------------------------------------------


def test_no_change_writes_run_summary_only(tmp_path, monkeypatch):
    from corpus import refresh

    monkeypatch.setattr(refresh, "_STAGE_FUNCS", {})
    seen: list[str] = []

    def stage(ctx):
        seen.append("ran")
        return Manifest("check-changes", ctx.cfg.run_id, "no-change", {"docs_changed": 0}, {"reason": "nothing new"})

    refresh.register_stage("check-changes", stage)
    for name in manifests.STAGES[1:]:
        refresh.register_stage(name, lambda ctx: (_ for _ in ()).throw(AssertionError("nothing runs after no-change")))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(GitHubIssues, "from_env", classmethod(lambda cls: (_ for _ in ()).throw(AssertionError)))
    monkeypatch.setattr(publish, "open_write_store", lambda: (_ for _ in ()).throw(AssertionError))
    code = refresh.main(["--work-dir", str(tmp_path / "w"), "--run-id", "run-9", "--until", "publish"])
    assert code == 0 and seen == ["ran"]
    text = summary.read_text()
    assert "check-changes" in text and "no-change" in text and "docs_changed" in text


def test_run_summary_lists_warnings_and_spend(cfg):
    from corpus import summary

    seed(cfg)
    manifests.write(
        Manifest("publish", cfg.run_id, "ok", {}, {"warnings": ["notice-failed"], "tag": TAG}), cfg.work_dir
    )
    text = summary.render(cfg.work_dir)
    assert "notice-failed" in text and "1.25" in text and TAG in text


# --- fix round 1 ---------------------------------------------------------------------------------------------


def test_notice_says_why_probes_did_not_run(cfg):
    """The probes ran in evaluate; the notice shows its reason code, never an error's text."""
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg)  # evaluate recorded "no-retriever"
    run(cfg, store, github(session))
    assert "not run (no retriever)" in kinds(session, "published")[0]["body"]

    cfg2 = replace(cfg, work_dir=cfg.work_dir / "two")
    store2, session2 = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg2, probes={"asked": 0, "found": 0, "results": [], "skipped": "error"})
    assert run(cfg2, store2, github(session2)).status == "ok"
    assert "not run (error)" in kinds(session2, "published")[0]["body"]


def test_publish_needs_no_model_key_and_builds_no_retriever(cfg, monkeypatch):
    """I4: the probes moved to evaluate; publish holds no Voyage or model key and asks no probe itself."""
    import inspect

    from corpus.refresh import StageContext

    assert "retrieve" not in inspect.signature(publish.run).parameters
    assert not hasattr(publish, "make_retriever") and not hasattr(publish, "_run_probes")
    for name in ("VOYAGE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    monkeypatch.setattr(publish, "open_write_store", lambda: store)
    monkeypatch.setattr(GitHubIssues, "from_env", classmethod(lambda cls: github(session)))
    seed(cfg)
    pin(cfg, store)
    assert publish.stage(StageContext(cfg=cfg, budget=None, publish=True)).status == "ok"  # type: ignore[arg-type]


def test_publish_refuses_when_the_baseline_moved(cfg):
    """I2: the gate compared against the pinned version; a version published since then stops the publish."""
    boot = version(1, BOOTSTRAP_TAG, bootstrap=True)
    store = make_store(boot)
    from corpus.previous import baseline_ref

    seed(cfg, baseline=baseline_ref(boot))
    newer = version(2, "corpus-2026-12-01")
    store.write_index(Index(1, [boot, newer]), if_match=store.read_index()[1])
    before = dict(store.objects)
    result = run(cfg, store, github(), pinned=False)
    assert result.status == "failed" and result.details["reason"] == "baseline-moved"
    assert store.objects == before
    # rolled back since: the newest published is no longer the pinned one either
    store.write_index(Index(1, [replace(boot, status="rolled-back"), newer]), if_match=store.read_index()[1])
    assert run(cfg, store, github(), pinned=False).details["reason"] == "baseline-moved"


def test_publish_with_no_baseline_needs_nothing_published(cfg):
    seed(cfg, baseline=None)
    empty = FakeStore(clock=lambda: NOW)
    assert run(cfg, empty, github(), pinned=False).status == "ok"  # nothing published, nothing pinned: fine
    cfg2 = replace(cfg, work_dir=cfg.work_dir / "two")
    seed(cfg2, baseline=None)
    published = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    assert run(cfg2, published, github(), pinned=False).details["reason"] == "baseline-moved"


def test_publish_needs_the_pinned_baseline(cfg):
    seed(cfg)
    found = manifests.read("check-changes", cfg.work_dir)
    manifests.write(replace(found, details={}), cfg.work_dir)  # a check-changes manifest that pins nothing
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    assert run(cfg, store, github(), pinned=False).details["reason"] == "missing-input"


def test_a_rerun_after_the_index_write_is_refused(cfg):
    """M-g: the newest entry already holds this snapshot; a rerun must not list it a second time as ``.2``."""
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg)
    first = run(cfg, store, github(session))
    assert first.status == "ok"
    seed(cfg)  # the same run's files, as a rerun of the publish step would find them
    before = dict(store.objects)
    found = manifests.read("check-changes", cfg.work_dir)
    from corpus.previous import baseline_ref

    pinned = baseline_ref(version(1, BOOTSTRAP_TAG, bootstrap=True))
    manifests.write(replace(found, details={"baseline": pinned}), cfg.work_dir)
    again = run(cfg, store, github(session), pinned=False)
    assert again.status == "failed" and again.details["reason"] == "already-published"
    assert again.details["tag"] == TAG and store.objects == before
    assert [v.tag for v in index_of(store).versions] == [BOOTSTRAP_TAG, TAG]


def test_the_tag_is_chosen_after_the_slow_work_and_just_before_the_claim(cfg, monkeypatch):
    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    seed(cfg)
    events: list[str] = []
    for name in ("_load_previous", "_tar"):
        real = getattr(publish, name)
        monkeypatch.setattr(publish, name, lambda *a, _r=real, _n=name, **k: (events.append(_n), _r(*a, **k))[1])
    real_tag = publish.next_tag
    monkeypatch.setattr(publish, "next_tag", lambda *a, **k: (events.append("next_tag"), real_tag(*a, **k))[1])
    real_upload = store.upload
    store.upload = lambda *a, **k: (events.append("upload"), real_upload(*a, **k))[1]
    assert run(cfg, store, github()).status == "ok"
    assert events[-2:] == ["next_tag", "upload"] and events.count("_tar") == 2


def test_one_bad_question_id_does_not_stop_the_other_stale_issues(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    bad = {"question_id": "Q 1 --> <b>", "reason": "source removed", "sources": []}
    good = {"question_id": "Q9", "reason": "source removed", "sources": []}
    seed(cfg, stale=[bad, good])
    result = run(cfg, store, github(session))
    assert result.status == "ok" and "stale-issues-failed" in result.details["warnings"]
    assert [i["title"] for i in kinds(session, "stale")] == ["Golden question Q9 is stale"]


def test_run_summary_survives_odd_manifests(tmp_path):
    from corpus import refresh, summary

    for stage, details, counts in (
        ("check-changes", {"warnings": None, "spent": {"usd": None, "model_calls": "x"}}, {"a": 1}),
        ("fetch", {"warnings": "notice-failed"}, ["not", "a", "dict"]),
        ("validate", {"warnings": [1, None, "retention-failed"], "spent": {"usd": 1.0}}, {"n": True}),
    ):
        manifests.write(Manifest(stage, "r", "ok", counts, details), tmp_path)
    text = summary.render(tmp_path)
    assert "retention-failed" in text and "Spend: not recorded" in text
    # a summary that cannot be built never changes the exit code of a run
    import corpus.summary as module

    def boom(path):
        raise ValueError("MARKER-LEAK")

    module.write, original = boom, module.write
    try:
        refresh._summarise(RefreshConfig(work_dir=tmp_path, run_id="r"))
    finally:
        module.write = original


def test_every_warning_code_publish_records_is_known():
    """M-h: a warning publish records but ``WARNING_CODES`` lacks would be dropped from every output."""
    import re

    from corpus.issues import WARNING_CODES

    source = Path(publish.__file__).read_text(encoding="utf-8")
    recorded = set(re.findall(r'warnings\.append\("([a-z-]+)"\)', source))
    assert "manifests-not-uploaded" in recorded and recorded <= WARNING_CODES


def test_the_notice_says_when_the_category_shares_were_rebaselined(cfg):
    """C1: the first refresh after the bootstrap (or a settings migration) re-baselines the shares, and says so."""
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg)
    build = manifests.read("build", cfg.work_dir)
    manifests.write(replace(build, details={**build.details, "category_rebaseline": True}), cfg.work_dir)
    assert run(cfg, store, github(session)).status == "ok"
    (notice,) = kinds(session, "published")
    assert "Category shares re-baselined" in notice["body"]


def test_no_rebaseline_line_on_an_ordinary_run(cfg):
    store, session = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True)), FakeSession()
    seed(cfg)
    assert run(cfg, store, github(session)).status == "ok"
    assert "re-baselined" not in kinds(session, "published")[0]["body"]


def test_bootstrap_report_fixture_is_real_shaped(cfg):
    """M-c: the bootstrap fixture has the keys publish writes, per-source counts and categories the build uses."""
    from corpus.build import PRIORITY
    from corpus.categorise import CATEGORIES

    store = make_store(version(1, BOOTSTRAP_TAG, bootstrap=True))
    seed(cfg)
    assert run(cfg, store, github()).status == "ok"
    written = json.loads(store.objects[f"corpus/{TAG}/report.json"])
    fixture = json.loads((FIXTURES / "bootstrap_report.json").read_text())
    assert set(fixture) == set(written)
    assert set(fixture["counts"]) == set(PRIORITY) and set(fixture["category_counts"]) <= set(CATEGORIES)
    assert sum(fixture["counts"].values()) == sum(fixture["category_counts"].values()) == fixture["documents"]
    assert fixture["bootstrap"] is True
    documents = (FIXTURES / "bootstrap_documents.jsonl").read_text().splitlines()
    assert {json.loads(line)["source"] for line in documents} == set(PRIORITY)
