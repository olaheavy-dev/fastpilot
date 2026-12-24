"""Stage 9, ``publish``; also the rollback and failure-report modes, and retention.

``run`` publishes the version the earlier stages built, in this order (Global Constraints, #34):

1. read ``index.json`` and its ETag, then choose the tag straight before the claim: ``next_tag(idx, today,
   taken=store.list_tags())``, so a folder a crashed run left moves this run to the next suffix;
2. write ``report.json`` (with that tag) and the two archives, then ``store.upload``: claim the folder, write each
   file create-only, read each back and compare its SHA-256. A ``VersionExists`` (a ``412``) fails the run as
   ``version exists`` and deletes nothing, because those objects may belong to another publisher;
3. only then write ``index.json``, conditional on the ETag read in step 1. A conflict fails the run
   (``index-conflict``); nothing is retried;
4. after the index write nothing can fail the run: the notice, the stale-question issues, closing the failure
   issue and retention are each tried on their own, and an error becomes a warning code in the manifest, the run
   summary and the notice, never "Corpus refresh failed";
5. retention: write ``index.json`` first (a version dropped from the list is never installed), delete the
   objects after. Keep the 3 newest ``published`` versions and the bootstrap; drop ``rolled-back`` versions
   older than 90 days (by the version's date); delete unlisted ``corpus/<tag>/`` folders whose ``.claim`` is
   older than 7 days (no ``.claim``: the oldest object's age), ``.claim`` last; delete ``runs/<run_id>/``
   older than 30 days. ``corpus/corpus-2026-05-14/`` is never touched.

``rollback`` marks one version ``rolled-back`` (a conditional index write) and touches no file. ``report_failure``
opens or updates one issue from fixed templates (stage name and reason codes only) and copies the manifests to
``runs/<run_id>/``. ``bootstrap`` publishes May's corpus as the first version (Task 4.1).

Before anything is written, publish refuses (and changes nothing) when the newest ``index.json`` entry already
has this run's snapshot hash (``already-published``: a rerun after the index write) or when the newest published
version is no longer the baseline check-changes pinned (``baseline-moved``). It also refuses a run whose
golden-health or decide manifest records ``bootstrap_baseline: true`` (``bootstrap-decision``): that flag is
local only, and a later ``--stage publish --publish`` on the same run must not get round the command line. The
freshness-probe results come from the evaluate manifest, so publish holds no model key and builds no retriever.

Without ``--publish`` the stage only writes ``<work_dir>/publish/report.json`` and reports what it would do.
Manifests hold ids, counts and codes only; never corpus text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.components.vector_names import index_settings, query_compat
from app.config import get_settings
from corpus import manifest as manifests
from corpus import previous as previous_module
from corpus.build import SUBFOLDERS, load_documents
from corpus.categorise import THREAD_SOURCES, categorise
from corpus.config import RefreshConfig
from corpus.issues import (
    GitHubIssues,
    failure_body,
    failure_title,
    notice_body,
    notice_title,
    rollback_body,
    rollback_title,
    stale_body,
    stale_title,
)
from corpus.manifest import STAGES, Manifest
from corpus.previous import PreviousCorpus
from corpus.refresh import StageContext, register_mode, register_stage
from corpus.schema import (
    INDEX_SETTINGS_FIELDS,
    SCHEMA_VERSION,
    TAG_RE,
    Index,
    MissingScore,
    Scores,
    Version,
    latest_published,
    next_seq,
    next_tag,
    parse_index,
)
from corpus.stages import decide
from corpus.stages.index import snapshot_name
from corpus.store import (
    CLAIM_NAME,
    CORPUS_PREFIX,
    CorpusStore,
    FakeStore,
    IndexConflict,
    StoreError,
    UploadMismatch,
    VersionExists,
    file_digest,
)
from evaluations import golden as golden_module
from evaluations.golden import Golden, sources_by_question

STAGE = "publish"
FAILURE_KEY = "monthly"
REPORT_NAME = "report.json"
SOURCES_NAME = "sources.tar.gz"
MANIFESTS_NAME = "manifests.tar.gz"
RUNS_PREFIX = "runs/"
Store = CorpusStore | FakeStore


def publish_dir(cfg: RefreshConfig) -> Path:
    return cfg.work_dir / "publish"


def open_write_store() -> CorpusStore:
    """The bucket with the read-and-write keys; only publish, bootstrap, rollback and the failure step use them."""
    names = ("R2_ENDPOINT", "R2_WRITE_ACCESS_KEY_ID", "R2_WRITE_SECRET_ACCESS_KEY")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"missing environment: {', '.join(missing)}")
    endpoint, key_id, secret = (os.environ[name] for name in names)
    return CorpusStore(endpoint, key_id, secret)


def open_read_store() -> CorpusStore:
    from corpus.stages.check_changes import open_store

    return open_store()


BOOTSTRAP_MARKED = ("golden-health", "decide")  # the stages that record ``bootstrap_baseline: true``


def _bootstrap_marked(cfg: RefreshConfig) -> bool:
    """True when this run's golden-health or decide manifest records ``bootstrap_baseline: true``."""
    for name in BOOTSTRAP_MARKED:
        try:
            found = manifests.read(name, cfg.work_dir)
        except ValueError:
            continue  # an unreadable manifest is refused elsewhere (missing-input)
        if found is not None and found.run_id == cfg.run_id and found.details.get("bootstrap_baseline") is True:
            return True
    return False


def _failed(stage: str, run_id: str, reason: str, **details: Any) -> Manifest:
    return Manifest(stage=stage, run_id=run_id, status="failed", details={"reason": reason, **details})


# --- the inputs -----------------------------------------------------------------------------------------------


def _read_inputs(cfg: RefreshConfig) -> dict[str, Manifest] | None:
    found: dict[str, Manifest] = {}
    for name in ("build", "index", "golden-health", "evaluate", "decide"):
        try:
            m = manifests.read(name, cfg.work_dir)
        except ValueError:
            return None
        if m is None or m.run_id != cfg.run_id:
            return None
        found[name] = m
    return found


def _duration(found: dict[str, Manifest]) -> float | None:
    try:
        starts = [datetime.fromisoformat(m.started) for m in found.values() if m.started]
        ends = [datetime.fromisoformat(m.finished) for m in found.values() if m.finished]
        return (max(ends) - min(starts)).total_seconds() if starts and ends else None
    except ValueError:
        return None


def _load_previous(store: Store, idx: Index, ref: dict[str, Any] | None) -> PreviousCorpus | None:
    """The pinned baseline (already checked to be the newest published version); only the notice's new-thread
    list needs it, so an unreadable one is ``None`` here (the gate already used it)."""
    version = previous_module.find_baseline(idx, ref) if ref is not None else None
    if version is None:
        return None
    try:
        return previous_module.load(store, version)
    except (previous_module.PreviousIncomplete, StoreError):
        return None


_NO_PROBES: dict[str, Any] = {"asked": 0, "found": 0, "results": []}


def _probes(found: dict[str, Manifest]) -> dict[str, Any]:
    """The probe results evaluate recorded (publish asks no probe itself: it holds no model key)."""
    recorded = found["evaluate"].details.get("probes")
    return recorded if isinstance(recorded, dict) else dict(_NO_PROBES)


def _tar(source: Path, target: Path, arcname: str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w:gz") as archive:
        if source.exists():
            archive.add(source, arcname=arcname)
    return target


def _report(
    *,
    tag: str,
    today: date,
    cfg: RefreshConfig,
    found: dict[str, Manifest],
    probes: dict[str, Any],
) -> dict[str, Any]:
    build, index, health, decided = found["build"], found["index"], found["golden-health"], found["decide"]
    d = decided.details
    return {
        "tag": tag,
        "date": today.isoformat(),
        "run_id": cfg.run_id,
        "chunks": index.counts["chunks"],
        "documents": build.counts.get("documents", 0),
        "counts": build.details["counts"],
        "category_counts": build.details["category_counts"],
        "template_ref": build.details["template_ref"],
        "recent_ids": [str(i) for i in build.details["recent_ids"]],
        "golden_sha256": d["golden_sha256"],
        "stale": d.get("stale", health.details.get("stale", [])),
        "index_settings": index.details["index_settings"],
        "scores": d["scores"],
        "backend_image": found["evaluate"].details["backend_image"],
        "means": d.get("means", {}),
        "baseline_means": d.get("baseline_means"),
        "probes": probes,
        "spent": d.get("spent", {}),
        "health_queries": [{"question": q.question, "file_path": q.file_path} for q in cfg.health_queries],
        "bootstrap": False,
    }


# --- publish --------------------------------------------------------------------------------------------------


def run(
    cfg: RefreshConfig,
    *,
    store: Store,
    gh: GitHubIssues | None,
    today: date | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> Manifest:
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    found = _read_inputs(cfg)
    if found is None:
        return _failed(STAGE, cfg.run_id, "missing-input")
    if found["decide"].status != "ok":
        return _failed(STAGE, cfg.run_id, "gate")
    if _bootstrap_marked(cfg):
        # a --bootstrap-baseline run is local only: the command line refuses it with --publish, and a later
        # ``--stage publish --publish`` on the same run must not get round that (fails before any claim or upload)
        return _failed(STAGE, cfg.run_id, "bootstrap-decision")
    try:
        ref = previous_module.pinned_baseline(cfg.work_dir, cfg.run_id)
    except previous_module.BaselineGone:
        return _failed(STAGE, cfg.run_id, "missing-input")
    index_details = found["index"].details
    work = cfg.work_dir
    snapshot = work / "index" / str(index_details["snapshot"])
    sha_file = snapshot.with_name(snapshot.name + ".sha256")
    size, digest = file_digest(snapshot)
    if digest != index_details["snapshot_sha256"]:
        return _failed(STAGE, cfg.run_id, "snapshot-changed")

    idx, etag = store.read_index()
    newest = max(idx.versions, key=lambda v: v.seq, default=None)
    if newest is not None and newest.snapshot_sha256 == digest:
        # a rerun after this snapshot's index write would list it twice (as ``.2``): refuse, change nothing
        return _failed(STAGE, cfg.run_id, "already-published", tag=newest.tag)
    latest = latest_published(idx)
    if (latest.seq if latest else None) != (ref["seq"] if ref else None):
        # the gate compared against the pinned baseline; a version published or rolled back since then means
        # this run's comparison is not against what the server would replace
        return _failed(STAGE, cfg.run_id, "baseline-moved")
    previous = _load_previous(store, idx, ref)
    probes = _probes(found)
    out = publish_dir(cfg)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        snapshot.name: snapshot,
        sha_file.name: sha_file,
        "documents.jsonl": work / "build" / "documents.jsonl",
        SOURCES_NAME: _tar(work / "fetched", out / SOURCES_NAME, "sources"),
        MANIFESTS_NAME: _tar(work / "manifests", out / MANIFESTS_NAME, "manifests"),
    }
    # the slow work is done: choose the tag straight before the claim (#34)
    tag = next_tag(idx, today, taken=store.list_tags())
    report = _report(tag=tag, today=today, cfg=cfg, found=found, probes=probes)
    report_path = out / REPORT_NAME
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    files[REPORT_NAME] = report_path
    counts = {"chunks": report["chunks"], "documents": report["documents"]}
    if dry_run:
        return Manifest(
            stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts,
            details={"tag": tag, "dry_run": True, "warnings": []},
        )  # fmt: skip

    if gh is None:
        raise ValueError("a real publish needs the issue client")
    try:
        store.upload(tag, files, run_id=cfg.run_id)
    except VersionExists:
        return _failed(STAGE, cfg.run_id, "version exists", tag=tag)  # deletes nothing: not ours
    except UploadMismatch:
        return _failed(STAGE, cfg.run_id, "upload-mismatch", tag=tag)
    except StoreError:
        return _failed(STAGE, cfg.run_id, "store-error", tag=tag)

    entry = Version(
        seq=next_seq(idx), tag=tag, date=today.isoformat(), status="published", chunks=report["chunks"],
        snapshot_sha256=digest, snapshot_bytes=size, index_settings=report["index_settings"],
        qdrant_version=report["index_settings"]["qdrant_version"], backend_image=report["backend_image"],
        bootstrap=False,
    )  # fmt: skip
    try:
        store.write_index(Index(idx.schema_version, [*idx.versions, entry]), if_match=etag)
    except IndexConflict:
        return _failed(STAGE, cfg.run_id, "index-conflict", tag=tag)
    except StoreError:
        return _failed(STAGE, cfg.run_id, "store-error", tag=tag)

    # --- published: from here on every problem is a warning ---
    warnings: list[str] = []
    new_threads = _new_threads(report["recent_ids"], previous)
    notice = _notice_poster(gh, tag, report, found, probes, new_threads)
    if not notice(warnings):
        warnings.append("notice-failed")
    _stale_issues(gh, report["stale"], warnings)
    _close_failure(gh, warnings)
    retention: dict[str, Any] = {}
    try:
        retention = retain(store, cfg, today=today, now=now)
    except Exception:  # noqa: BLE001 (the version is already published; the type stays out of every output)
        warnings.append("retention-failed")
        notice(warnings)  # tell the notice too (a failure to do so changes nothing)
    return Manifest(
        stage=STAGE, run_id=cfg.run_id, status="ok", counts=counts,
        details={"tag": tag, "seq": entry.seq, "dry_run": False, "warnings": warnings, "retention": retention},
    )  # fmt: skip


def _new_threads(recent_ids: list[str], previous: PreviousCorpus | None) -> list[str]:
    if previous is None:
        return []
    fresh = [i for i in recent_ids if i not in previous.recent_ids and i.isdigit()]
    return sorted(fresh, key=int)


def _notice_poster(
    gh: GitHubIssues,
    tag: str,
    report: dict[str, Any],
    found: dict[str, Manifest],
    probes: dict[str, Any],
    new_threads: list[str],
) -> Callable[[list[str]], bool]:
    """A function that (re)posts the notice with the warnings so far; ``False`` when GitHub refused."""
    duration = _duration(found)

    def post(warnings: list[str]) -> bool:
        body = notice_body(
            tag=tag, report=report, means=report["means"], baseline_means=report["baseline_means"],
            stale=report["stale"], probes=probes, new_threads=new_threads, spent=report["spent"],
            duration_seconds=duration, warnings=warnings,
            category_rebaseline=found["build"].details.get("category_rebaseline") is True,
        )  # fmt: skip
        try:
            gh.upsert("published", tag, notice_title(tag), body)
        except Exception:  # noqa: BLE001 (GitHub or the network failed; the version is published all the same)
            return False
        return True

    return post


def _stale_issues(gh: GitHubIssues, stale: list[dict[str, Any]], warnings: list[str]) -> None:
    """One issue per question; a bad item or a failed call is skipped on its own, with one warning code."""
    failed = False
    for item in stale:
        try:
            gh.upsert("stale", str(item["question_id"]), stale_title(item["question_id"]), stale_body(item))
        except Exception:  # noqa: BLE001
            failed = True
    if failed:
        warnings.append("stale-issues-failed")


def _close_failure(gh: GitHubIssues, warnings: list[str]) -> None:
    try:
        gh.close("failure", FAILURE_KEY)
    except Exception:  # noqa: BLE001
        warnings.append("failure-issue-close-failed")


# --- retention ------------------------------------------------------------------------------------------------


def _protected(version: Version, cfg: RefreshConfig) -> bool:
    return version.bootstrap or version.tag == cfg.bootstrap_tag


def _folders(objects: dict[str, datetime], depth_prefix: str) -> dict[str, list[tuple[str, datetime]]]:
    grouped: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
    for key, modified in objects.items():
        rest = key[len(depth_prefix) :]
        if "/" in rest:
            grouped[rest.split("/", 1)[0]].append((rest.split("/", 1)[1], modified))
    return grouped


def retain(store: Store, cfg: RefreshConfig, *, today: date, now: datetime) -> dict[str, Any]:
    """Apply retention. ``index.json`` is written first, objects are deleted after (a failed sweep is finished
    by the next run). Raises on any failure; the caller turns that into the ``retention-failed`` warning."""
    idx, etag = store.read_index()
    published = sorted(
        (v for v in idx.versions if v.status == "published" and not _protected(v, cfg)),
        key=lambda v: v.seq, reverse=True,
    )  # fmt: skip
    cutoff = today - timedelta(days=cfg.rolled_back_keep_days)
    dropped = published[cfg.keep_published :] + [
        v for v in idx.versions
        if v.status == "rolled-back" and not _protected(v, cfg) and date.fromisoformat(v.date) < cutoff
    ]  # fmt: skip
    dropped.sort(key=lambda v: v.seq)
    gone = {v.tag for v in dropped}
    if gone:
        store.write_index(replace(idx, versions=[v for v in idx.versions if v.tag not in gone]), if_match=etag)
    for version in dropped:
        store.delete_prefix(f"{CORPUS_PREFIX}{version.tag}/")
    listed = {v.tag for v in idx.versions} - gone

    swept = 0
    claim_age = timedelta(days=cfg.stale_claim_days)
    for name, items in sorted(_folders(store.list_objects(CORPUS_PREFIX), CORPUS_PREFIX).items()):
        if name in listed or name == cfg.bootstrap_tag or not TAG_RE.match(name):
            continue
        claims = [modified for rest, modified in items if rest == CLAIM_NAME]
        started = claims[0] if claims else min(modified for _, modified in items)
        if now - started > claim_age:
            store.delete_prefix(f"{CORPUS_PREFIX}{name}/")
            swept += 1

    runs = 0
    for run_id, items in sorted(_folders(store.list_objects(RUNS_PREFIX), RUNS_PREFIX).items()):
        if now - min(modified for _, modified in items) > timedelta(days=cfg.failed_runs_keep_days):
            store.delete_prefix(f"{RUNS_PREFIX}{run_id}/")
            runs += 1
    return {"versions_removed": [v.tag for v in dropped], "folders_swept": swept, "runs_deleted": runs}


# --- rollback -------------------------------------------------------------------------------------------------


def rollback(tag: str, *, store: Store, gh: GitHubIssues, run_id: str = "rollback") -> Manifest:
    """Mark ``tag`` ``rolled-back``. Files stay. Refuses a bad tag (before any call), an unknown tag, a version
    that is not ``published``, and the only ``published`` version."""
    if not TAG_RE.match(tag):
        return _failed("rollback", run_id, "bad-tag")
    idx, etag = store.read_index()
    target = next((v for v in idx.versions if v.tag == tag), None)
    if target is None:
        return _failed("rollback", run_id, "unknown-tag")
    if target.status != "published":
        return _failed("rollback", run_id, "not-published")
    if sum(v.status == "published" for v in idx.versions) <= 1:
        return _failed("rollback", run_id, "only-published-version")
    versions = [replace(v, status="rolled-back") if v.tag == tag else v for v in idx.versions]
    try:
        store.write_index(Index(idx.schema_version, versions), if_match=etag)
    except IndexConflict:
        return _failed("rollback", run_id, "index-conflict")
    warnings: list[str] = []
    try:
        gh.upsert("rollback", tag, rollback_title(tag), rollback_body(tag))
    except Exception:  # noqa: BLE001
        warnings.append("notice-failed")
    return Manifest(stage="rollback", run_id=run_id, status="ok", details={"tag": tag, "warnings": warnings})


# --- the bootstrap ---------------------------------------------------------------------------------------------


BOOTSTRAP = "bootstrap"
UNCATEGORISED = "uncategorised"


def _bootstrap_facts(path: Path) -> dict[str, Any] | None:
    """The ``--scores`` file (``evaluations/bootstrap_scores.json``), or ``None`` when a field is missing or odd."""
    try:
        facts = json.loads(path.read_text(encoding="utf-8"))
        Scores.from_dict(facts["scores"])
        whole = all(type(facts[name]) is int and facts[name] > 0 for name in ("chunks", "documents"))
        return facts if whole and isinstance(facts["snapshot_sha256"], str) else None
    except (ValueError, KeyError, TypeError):
        return None


def _settings_match(settings: Any) -> bool:
    """True when ``settings`` is a whole fingerprint that today's backend can query (provenance may differ)."""
    if not isinstance(settings, dict) or set(settings) != set(INDEX_SETTINGS_FIELDS):
        return False
    if any(type(settings[name]) is not kind for name, kind in INDEX_SETTINGS_FIELDS.items()):
        return False
    return query_compat(settings) == query_compat(index_settings(get_settings(), settings["qdrant_version"]))


def _same_documents(docs: list[Any], recorded: Path) -> bool:
    """True when ``docs`` are exactly the recorded documents, each text under its own source and id.

    May's ``documents.jsonl`` (``id``, ``content``, ``meta``) has no ``file_path``; the source and the source id,
    which ``file_path`` is built from, identify a document there.
    """

    def key(meta: dict[str, Any], digest: str) -> tuple[str, str, str]:
        return str(meta["source"]), str(meta["source_id"]).replace("\\", "/"), digest

    lines = [json.loads(x) for x in recorded.read_text(encoding="utf-8").splitlines() if x.strip()]
    expected = Counter(key(x["meta"], hashlib.sha256(x["content"].encode("utf-8")).hexdigest()) for x in lines)
    return expected == Counter(key(d.meta, d.meta["content_sha256"]) for d in docs)


def _tar_sources(sources_dir: Path, target: Path) -> Path:
    """The three processed source folders. Links are followed: May's ``fastapi-docs`` is a symbolic link, and an
    archive that held only the link would have no pages in it."""
    with tarfile.open(target, "w:gz", dereference=True) as archive:
        for name in SUBFOLDERS:
            archive.add(sources_dir / name, arcname=f"sources/{name}")
    return target


def _restores(archive_path: Path, docs: list[Any], scratch_root: Path) -> bool:
    """True when the archive, extracted safely, gives back exactly ``docs`` (paths and texts)."""

    def hashes(found: list[Any]) -> dict[str, str]:
        return {d.meta["file_path"]: d.meta["content_sha256"] for d in found}

    with tempfile.TemporaryDirectory(prefix="restore-", dir=scratch_root) as scratch:
        try:
            with tarfile.open(archive_path) as archive:
                archive.extractall(scratch, filter="data")
            restored = load_documents(Path(scratch) / "sources", require_all_sources=True)
        except (tarfile.TarError, FileNotFoundError, ValueError):
            return False
        return hashes(restored) == hashes(docs)


def bootstrap(
    cfg: RefreshConfig,
    *,
    snapshot: Path,
    documents: Path,
    sources_dir: Path,
    scores: Path,
    store: Store | None,
    golden: Golden,
    clean_partial: bool = False,
) -> Manifest:
    """Publish the corpus production already runs as the first version, ``cfg.bootstrap_tag`` (Task 4.1).

    Every input is checked and every file built before the bucket is touched; ``store=None`` stops there (a dry
    run). The sources archive is extracted and compared too, because the version is locked for good. ``scores`` is
    the facts file: the recorded scores, the snapshot's hash, the counts and the index settings. The scores are a
    record, not a yardstick: the chunker changed since May, so the first refresh rescores this snapshot itself.

    A category is written only where a rule places the page; the first refresh re-baselines the shares. Every
    thread counts as a recent one, so that refresh lists as new only threads May's corpus did not hold.
    """

    def failed(reason: str) -> Manifest:
        return _failed(BOOTSTRAP, cfg.run_id, reason, tag=cfg.bootstrap_tag)

    facts = _bootstrap_facts(scores)
    if facts is None:
        return failed("scores-incomplete")
    size, digest = file_digest(snapshot)
    if digest != facts["snapshot_sha256"]:
        return failed("snapshot-changed")
    if not _settings_match(facts["index_settings"]):
        return failed("settings-mismatch")
    recorded = Scores.from_dict(facts["scores"])
    cited = sources_by_question(golden)
    if recorded.golden_sha256 != golden.sha256:
        return failed("golden-mismatch")
    try:
        means = decide.figures(recorded, list(cited), decide.agent_ids(recorded))
    except (MissingScore, KeyError):
        return failed("scores-incomplete")
    docs = load_documents(sources_dir, require_all_sources=True)
    if len(docs) != facts["documents"] or not _same_documents(docs, documents):
        return failed("documents-mismatch")
    paths = {d.meta["file_path"] for d in docs}
    if len(paths) != len(docs):
        return failed("documents-mismatch")
    if any(p not in paths for sources in cited.values() for p in sources):
        return failed("golden-mismatch")

    # the files, under the names a refresh uses (evaluate downloads ``<collection>.snapshot``)
    out = cfg.work_dir / BOOTSTRAP
    out.mkdir(parents=True, exist_ok=True)
    name = snapshot_name(facts["index_settings"]["collection"])
    sha_file = out / f"{name}.sha256"
    sha_file.write_text(f"{digest}  {name}\n", encoding="utf-8")
    categories = [categorise(d.meta) for d in docs]
    documents_file = out / "documents.jsonl"
    with documents_file.open("w", encoding="utf-8") as handle:
        for doc, category in zip(docs, categories, strict=True):
            record = {k: doc.meta[k] for k in ("file_path", "source", "content_sha256", "title")}
            record["source_id"] = str(doc.meta["source_id"])
            handle.write(json.dumps(record | ({"category": category} if category else {})) + "\n")
    day = cfg.bootstrap_tag.removeprefix("corpus-")
    report = {
        "tag": cfg.bootstrap_tag,
        "date": day,
        "run_id": cfg.run_id,
        "chunks": facts["chunks"],
        "documents": len(docs),
        "counts": dict(sorted(Counter(str(d.meta["source"]) for d in docs).items())),
        "category_counts": dict(sorted(Counter(c or UNCATEGORISED for c in categories).items())),
        "template_ref": next(str(d.meta["repo_commit"]) for d in docs if d.meta["source"] == "template_repo"),
        "recent_ids": sorted((str(d.meta["source_id"]) for d in docs if d.meta["source"] in THREAD_SOURCES), key=int),
        "golden_sha256": golden.sha256,
        "stale": [],
        "index_settings": facts["index_settings"],
        "scores": recorded.to_dict(),
        "backend_image": recorded.backend_image,
        "means": means,
        "baseline_means": None,
        "probes": {**_NO_PROBES, "skipped": "no-changed-pages"},
        "spent": {},
        "health_queries": [{"question": q.question, "file_path": q.file_path} for q in cfg.health_queries],
        "bootstrap": True,
    }
    report_path = out / REPORT_NAME
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    counts = {"chunks": facts["chunks"], "documents": len(docs)}
    details = {"tag": cfg.bootstrap_tag, "seq": 1, "dry_run": store is None}
    files = {
        name: snapshot,
        sha_file.name: sha_file,
        documents_file.name: documents_file,
        SOURCES_NAME: _tar_sources(sources_dir, out / SOURCES_NAME),
        MANIFESTS_NAME: _tar(scores, out / MANIFESTS_NAME, "manifests/bootstrap-scores.json"),
        REPORT_NAME: report_path,
    }
    entry = Version(
        seq=1, tag=cfg.bootstrap_tag, date=day, status="published", chunks=facts["chunks"], snapshot_sha256=digest,
        snapshot_bytes=size, index_settings=facts["index_settings"],
        qdrant_version=facts["index_settings"]["qdrant_version"], backend_image=recorded.backend_image, bootstrap=True,
    )  # fmt: skip
    idx = Index(SCHEMA_VERSION, [entry])
    parse_index(idx.to_json())  # raises on an entry the readers would refuse
    if not _restores(files[SOURCES_NAME], docs, out):
        return failed("archive-incomplete")
    if store is None:
        return Manifest(stage=BOOTSTRAP, run_id=cfg.run_id, status="ok", counts=counts, details=details)
    try:
        listed, etag = store.read_index()
        if listed.versions:  # the bootstrap is the first version or nothing
            return failed("already-published")
        if clean_partial:
            etag = store.clean_partial_bootstrap()
        store.upload(cfg.bootstrap_tag, files, run_id=cfg.run_id)
        store.write_index(idx, if_match=etag)  # a conflict when another run cleaned the folder meanwhile
    except VersionExists:
        return failed("version exists")
    except UploadMismatch:
        return failed("upload-mismatch")
    except IndexConflict:
        return failed("index-conflict")
    except StoreError:
        return failed("store-error")
    return Manifest(stage=BOOTSTRAP, run_id=cfg.run_id, status="ok", counts=counts, details=details)


# --- the failure report ---------------------------------------------------------------------------------------


# The outcome of each workflow step that runs before the first stage, and the reason code when it failed.
STEPS_BEFORE = (("PREPARE_OUTCOME", "prepare-failed"), ("GOLDEN_OUTCOME", "golden-file-failed"))
# Publish failures that can come after the index write (a lost response hides a write that worked).
UNFINISHED_REASONS = frozenset({"not-finished", "store-error", "error"})


def _failure_facts(cfg: RefreshConfig) -> tuple[str | None, list[Any], str | None] | None:
    """``(stage, reason codes, error type)`` of the first stage that failed, or did not finish; the stage is
    ``None`` when a workflow step before the first stage stopped the run. ``None`` alone: nothing failed (a
    run cancelled in the seconds after it had published, or had ended ``no-change``)."""
    for variable, code in STEPS_BEFORE:
        outcome = os.environ.get(variable) or "success"
        if outcome != "success":
            return None, [code if outcome == "failure" else "not-finished"], None
    for stage in STAGES:
        try:
            found = manifests.read(stage, cfg.work_dir)
        except ValueError:
            return stage, ["bad-manifest"], None
        if found is None or found.run_id != cfg.run_id:
            return stage, ["not-finished"], None
        if found.status == "failed":
            reasons = [found.details.get("reason"), *list(found.details.get("reasons") or [])]
            return stage, reasons, found.details.get("error_type")
        if found.status == "no-change":
            break
    return None


def report_failure(cfg: RefreshConfig, *, store: Store | None, gh: GitHubIssues) -> Manifest:
    """Open or update the failure issue, and copy the manifests to the private bucket. Each is tried on its own."""
    facts = _failure_facts(cfg)
    if facts is None:
        return Manifest(stage="report-failure", run_id=cfg.run_id, status="ok", details={"nothing_failed": True})
    stage, reasons, error_type = facts
    body = failure_body(
        stage=stage, reasons=reasons, error_type=error_type, run_id=cfg.run_id, repo=gh.repo, stages=STAGES,
        publish_unfinished=stage == STAGE and any(r in UNFINISHED_REASONS for r in reasons if isinstance(r, str)),
    )
    warnings: list[str] = []
    opened = True
    try:
        gh.upsert("failure", FAILURE_KEY, failure_title(), body)
    except Exception:  # noqa: BLE001
        opened = False
    try:
        if store is None:
            raise RuntimeError("no write keys")
        archive = _tar(cfg.work_dir / "manifests", cfg.work_dir / "failure" / MANIFESTS_NAME, "manifests")
        store.write_run_file(cfg.run_id, MANIFESTS_NAME, archive)
    except Exception:  # noqa: BLE001
        warnings.append("manifests-not-uploaded")
    return Manifest(
        stage="report-failure", run_id=cfg.run_id, status="ok" if opened else "failed",
        details={"warnings": warnings, **({} if opened else {"reason": "error"})},
    )  # fmt: skip


# --- the adapters ---------------------------------------------------------------------------------------------


def stage(ctx: StageContext) -> Manifest:
    """The runner's entry. Without ``--publish`` only the read keys are used and nothing is written. Publish needs
    no model key and builds no retriever: the probe results come from the evaluate manifest."""
    cfg = ctx.cfg
    manifests.require_ok(STAGE, cfg.work_dir, cfg.run_id)
    if _bootstrap_marked(cfg):  # before any store is opened, so a machine without R2 keys gets the same reason
        return _failed(STAGE, cfg.run_id, "bootstrap-decision")
    if not ctx.publish:
        return run(cfg, store=open_read_store(), gh=None, dry_run=True)
    return run(cfg, store=open_write_store(), gh=GitHubIssues.from_env())


def rollback_mode(ctx: StageContext, args: argparse.Namespace) -> int:
    result = rollback(args.rollback, store=open_write_store(), gh=GitHubIssues.from_env(), run_id=ctx.cfg.run_id)
    print(f"stage=rollback status={result.status}")
    if result.status != "ok":
        print(f"rollback refused: {result.details['reason']}", file=sys.stderr)
        return 1
    return 0


def bootstrap_mode(ctx: StageContext, args: argparse.Namespace) -> int:
    """``--bootstrap``: a dry run (no keys, nothing uploaded) unless ``--publish`` is given too."""
    result = bootstrap(
        ctx.cfg, snapshot=args.snapshot, documents=args.documents, sources_dir=args.sources, scores=args.scores,
        store=open_write_store() if ctx.publish else None, golden=golden_module.load_with_env_full(),
        clean_partial=args.clean_partial,
    )  # fmt: skip
    print(f"stage={BOOTSTRAP} status={result.status}")
    if result.status != "ok":
        print(f"bootstrap refused: {result.details['reason']}", file=sys.stderr)
        return 1
    if result.details["dry_run"]:
        print("dry run: every check passed, nothing was uploaded (add --publish)")
    return 0


def report_failure_mode(ctx: StageContext, args: argparse.Namespace) -> int:
    try:
        store: CorpusStore | None = open_write_store()
    except RuntimeError:  # no write keys: the issue still opens
        store = None
    result = report_failure(ctx.cfg, store=store, gh=GitHubIssues.from_env())
    print(f"stage=report-failure status={result.status}")
    for warning in result.details.get("warnings", []):  # fixed codes, never an error's text
        print(f"warning={warning}")
    return 0 if result.status == "ok" else 1


register_stage(STAGE, stage)
register_mode("rollback", rollback_mode)
register_mode(BOOTSTRAP, bootstrap_mode)
register_mode("report-failure", report_failure_mode)
