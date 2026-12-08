"""``corpus.store``: conditional ``index.json`` writes and create-only version files (#34).

``FakeStore`` tests cover the rules; botocore ``Stubber`` tests on the real ``CorpusStore`` prove the condition
goes on the wire where R2 checks it (``PutObject`` and ``CompleteMultipartUpload``) and that a ``412`` becomes
``VersionExists``. No network: the stubbed client never sends a request.
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from corpus.schema import Index, parse_index
from corpus.store import CorpusStore, FakeStore, IndexConflict, StoreError, UploadMismatch, VersionExists

FIXTURE = Path(__file__).parent / "fixtures" / "index_v1.json"
BUCKET = "fastpilot-corpus"
TAG = "corpus-2026-12-02"


def _files(tmp_path: Path, **contents: bytes) -> dict[str, Path]:
    files = {}
    for name, data in contents.items():
        path = tmp_path / ".".join(name.rsplit("_", 1))  # report_json -> report.json
        path.write_bytes(data)
        files[path.name] = path
    return files


# --- FakeStore: the rules ------------------------------------------------------------------------------


def test_read_index_when_missing_is_empty_with_no_etag():
    idx, etag = FakeStore().read_index()
    assert idx == Index(schema_version=1, versions=[]) and etag is None


def test_write_index_conflict_raises():
    store = FakeStore()
    store.write_index(parse_index(FIXTURE.read_bytes()), if_match=None)
    idx, etag = store.read_index()
    # Another writer (a rollback, say) changes index.json between our read and our write.
    theirs = Index(schema_version=1, versions=idx.versions[:1])
    store.write_index(theirs, if_match=etag)
    before = store.objects["corpus/index.json"]
    with pytest.raises(IndexConflict):
        store.write_index(Index(schema_version=1, versions=idx.versions[:2]), if_match=etag)
    assert store.objects["corpus/index.json"] == before
    # "Does not exist yet" is a condition too: a create-only write over an existing index fails.
    with pytest.raises(IndexConflict):
        store.write_index(idx, if_match=None)
    assert store.read_index()[0] == theirs


def test_upload_writes_claim_then_files(tmp_path: Path):
    store = FakeStore()
    files = _files(tmp_path, report_json=b'{"a": 1}', documents_jsonl=b"{}\n")
    store.upload(TAG, files, run_id="run-1")
    assert store.objects[f"corpus/{TAG}/.claim"] == b"run-1"
    assert store.objects[f"corpus/{TAG}/report.json"] == b'{"a": 1}'
    assert store.list_tags() == {TAG}


def test_upload_never_overwrites_an_existing_file(tmp_path: Path):
    store = FakeStore()
    store.put(f"corpus/{TAG}/report.json", b"another publisher's report")
    files = _files(tmp_path, report_json=b"ours", documents_jsonl=b"ours too")
    with pytest.raises(VersionExists):
        store.upload(TAG, files, run_id="run-1")
    assert store.objects[f"corpus/{TAG}/report.json"] == b"another publisher's report"
    assert store.deleted == []


def test_upload_fails_at_the_claim_when_another_publisher_holds_the_folder(tmp_path: Path):
    store = FakeStore()
    store.put(f"corpus/{TAG}/.claim", b"run-0")
    with pytest.raises(VersionExists):
        store.upload(TAG, _files(tmp_path, report_json=b"ours"), run_id="run-1")
    assert store.objects == {f"corpus/{TAG}/.claim": b"run-0"} and store.deleted == []


@pytest.mark.parametrize("tag, name", [("corpus-2026-12-2", "report.json"), (TAG, "../x"), (TAG, ".claim"), (TAG, "")])
def test_upload_refuses_bad_tags_and_names(tmp_path: Path, tag: str, name: str):
    path = tmp_path / "f"
    path.write_bytes(b"x")
    with pytest.raises(ValueError):
        FakeStore().upload(tag, {name: path}, run_id="run-1")


def test_upload_refuses_an_unsafe_run_id(tmp_path: Path):
    with pytest.raises(ValueError):
        FakeStore().upload(TAG, _files(tmp_path, report_json=b"x"), run_id="")


def test_list_tags_ignores_names_that_are_not_tags():
    store = FakeStore()
    for key in (f"corpus/{TAG}/.claim", "corpus/corpus-2026-12-02.2/report.json", "corpus/tmp/x", "corpus/index.json"):
        store.put(key, b"x")
    assert store.list_tags() == {TAG, "corpus-2026-12-02.2"}


def test_download_and_delete_prefix(tmp_path: Path):
    store = FakeStore()
    for name in (".claim", "report.json", "documents.jsonl"):
        store.put(f"corpus/{TAG}/{name}", name.encode())
    store.put("corpus/corpus-2026-12-03/report.json", b"keep")
    dest = store.download(f"corpus/{TAG}/report.json", tmp_path / "out" / "report.json")
    assert dest.read_bytes() == b"report.json"
    store.delete_prefix(f"corpus/{TAG}/")
    assert store.deleted[-1] == f"corpus/{TAG}/.claim"  # the claim goes last, so a half sweep is finished later
    assert set(store.objects) == {"corpus/corpus-2026-12-03/report.json"}
    with pytest.raises(StoreError):
        store.download("corpus/missing", tmp_path / "missing")


@pytest.mark.parametrize(
    "prefix", ["", "corpus/", "corpus/corpus-2026-05-14/", "corpus/corpus-2026-05-14/x/", "runs/x"]
)
def test_delete_prefix_refuses_the_bootstrap_and_wide_prefixes(prefix: str):
    store = FakeStore()
    store.put("corpus/corpus-2026-05-14/report.json", b"bootstrap")
    with pytest.raises(ValueError):
        store.delete_prefix(prefix)
    assert store.deleted == []


# --- CorpusStore on a stubbed boto3 client ---------------------------------------------------------------


@pytest.fixture
def real() -> tuple[CorpusStore, Stubber]:
    store = CorpusStore("https://account.eu.r2.cloudflarestorage.com", "key-id", "secret", part_size=8)
    with Stubber(store.client) as stub:
        yield store, stub
        stub.assert_no_pending_responses()


def _body(data: bytes) -> StreamingBody:
    return StreamingBody(io.BytesIO(data), len(data))


def _expect_readback(stub: Stubber, key: str, data: bytes) -> None:
    stub.add_response("get_object", {"Body": _body(data), "ContentLength": len(data)}, {"Bucket": BUCKET, "Key": key})


def _put(key: str) -> dict:
    return {"Bucket": BUCKET, "Key": key, "Body": ANY, "IfNoneMatch": "*"}


def test_put_object_sends_if_none_match(tmp_path: Path, real):
    store, stub = real
    files = _files(tmp_path, report_json=b"report")
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    stub.add_response("put_object", {"ETag": '"r"'}, _put(f"corpus/{TAG}/report.json"))
    _expect_readback(stub, f"corpus/{TAG}/report.json", b"report")
    store.upload(TAG, files, run_id="run-1")


def test_put_object_412_becomes_version_exists_and_deletes_nothing(tmp_path: Path, real):
    store, stub = real
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    stub.add_client_error(
        "put_object", "PreconditionFailed", http_status_code=412, expected_params=_put(f"corpus/{TAG}/report.json")
    )
    _expect_readback(stub, f"corpus/{TAG}/report.json", b"another publisher's report")
    with pytest.raises(VersionExists):
        store.upload(TAG, _files(tmp_path, report_json=b"report"), run_id="run-1")
    # Any further call (a delete, an abort) would fail the stubber: nothing else was sent.


def test_claim_412_becomes_version_exists(tmp_path: Path, real):
    store, stub = real
    stub.add_client_error(
        "put_object", "PreconditionFailed", http_status_code=412, expected_params=_put(f"corpus/{TAG}/.claim")
    )
    _expect_readback(stub, f"corpus/{TAG}/.claim", b"run-0")  # another run's claim
    with pytest.raises(VersionExists):
        store.upload(TAG, _files(tmp_path, report_json=b"report"), run_id="run-1")


def _multipart(stub: Stubber, key: str, data: bytes, part_size: int) -> list[dict]:
    stub.add_response("create_multipart_upload", {"UploadId": "u1"}, {"Bucket": BUCKET, "Key": key})
    parts = []
    for number, _ in enumerate(range(0, len(data), part_size), start=1):
        etag = f'"p{number}"'
        stub.add_response(
            "upload_part",
            {"ETag": etag},
            {"Bucket": BUCKET, "Key": key, "UploadId": "u1", "PartNumber": number, "Body": ANY},
        )
        parts.append({"ETag": etag, "PartNumber": number})
    return parts


def test_multipart_upload_sends_if_none_match_on_complete(tmp_path: Path, real):
    store, stub = real
    data = b"0123456789"  # over part_size=8: two parts
    key = f"corpus/{TAG}/rag_accelerator_capstone_final.snapshot"
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    parts = _multipart(stub, key, data, 8)
    complete = {
        "Bucket": BUCKET,
        "Key": key,
        "UploadId": "u1",
        "MultipartUpload": {"Parts": parts},
        "IfNoneMatch": "*",
    }
    stub.add_response("complete_multipart_upload", {"ETag": '"m"'}, complete)
    _expect_readback(stub, key, data)
    store.upload(TAG, _files(tmp_path, rag_accelerator_capstone_final_snapshot=data), run_id="run-1")

    # The same upload when the key appeared meanwhile: R2 answers 412 at completion (and aborts the upload).
    stub.add_response("put_object", {"ETag": '"c"'}, _put("corpus/corpus-2026-12-03/.claim"))
    key = "corpus/corpus-2026-12-03/rag_accelerator_capstone_final.snapshot"
    parts = _multipart(stub, key, data, 8)
    stub.add_client_error(
        "complete_multipart_upload",
        "PreconditionFailed",
        http_status_code=412,
        expected_params={**complete, "Key": key, "MultipartUpload": {"Parts": parts}},
    )
    _expect_readback(stub, key, b"another publisher's snapshot")
    with pytest.raises(VersionExists):
        store.upload(
            "corpus-2026-12-03", _files(tmp_path, rag_accelerator_capstone_final_snapshot=data), run_id="run-1"
        )


def test_multipart_part_failure_aborts_its_own_upload(tmp_path: Path, real):
    store, stub = real
    key = f"corpus/{TAG}/big.bin"
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    stub.add_response("create_multipart_upload", {"UploadId": "u1"}, {"Bucket": BUCKET, "Key": key})
    stub.add_client_error("upload_part", "InternalError", http_status_code=500)
    stub.add_response("abort_multipart_upload", {}, {"Bucket": BUCKET, "Key": key, "UploadId": "u1"})
    with pytest.raises(StoreError):
        store.upload(TAG, _files(tmp_path, big_bin=b"0123456789"), run_id="run-1")


def test_readback_mismatch_fails(tmp_path: Path, real):
    store, stub = real
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    stub.add_response("put_object", {"ETag": '"r"'}, _put(f"corpus/{TAG}/report.json"))
    _expect_readback(stub, f"corpus/{TAG}/report.json", b"tampered")
    with pytest.raises(UploadMismatch):
        store.upload(TAG, _files(tmp_path, report_json=b"report"), run_id="run-1")


def test_real_read_and_write_index(real):
    store, stub = real
    raw = FIXTURE.read_bytes()
    stub.add_response(
        "get_object", {"Body": _body(raw), "ETag": '"e1"'}, {"Bucket": BUCKET, "Key": "corpus/index.json"}
    )
    idx, etag = store.read_index()
    assert etag == '"e1"' and len(idx.versions) == 3

    written = {"Bucket": BUCKET, "Key": "corpus/index.json", "Body": ANY, "ContentType": "application/json"}
    stub.add_response("put_object", {"ETag": '"e2"'}, {**written, "IfMatch": '"e1"'})
    store.write_index(idx, if_match='"e1"')
    stub.add_client_error(
        "put_object", "PreconditionFailed", http_status_code=412, expected_params={**written, "IfMatch": '"e1"'}
    )
    stub.add_response("get_object", {"Body": _body(b"{}")}, {"Bucket": BUCKET, "Key": "corpus/index.json"})
    with pytest.raises(IndexConflict):
        store.write_index(idx, if_match='"e1"')
    stub.add_client_error(
        "put_object",
        "ConditionalRequestConflict",
        http_status_code=409,
        expected_params={**written, "IfNoneMatch": "*"},
    )
    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
    with pytest.raises(IndexConflict):
        store.write_index(idx, if_match=None)

    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
    assert store.read_index() == (Index(schema_version=1, versions=[]), None)
    stub.add_client_error("get_object", "AccessDenied", http_status_code=403)
    with pytest.raises(StoreError):
        store.read_index()


class _Capture:
    """Matches any parameter value and keeps it, so a test can look at the body that was sent."""

    def __init__(self) -> None:
        self.value: object = None

    def __eq__(self, other: object) -> bool:
        self.value = other
        return True

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)


def test_real_write_index_body_is_the_canonical_json(real):
    store, stub = real
    idx = parse_index(FIXTURE.read_bytes())
    body = _Capture()
    stub.add_response(
        "put_object",
        {"ETag": '"e"'},
        {
            "Bucket": BUCKET,
            "Key": "corpus/index.json",
            "Body": body,
            "ContentType": "application/json",
            "IfNoneMatch": "*",
        },
    )
    store.write_index(idx, if_match=None)
    assert isinstance(body.value, bytes) and parse_index(body.value) == idx


def test_real_list_tags_download_and_delete(tmp_path: Path, real):
    store, stub = real
    stub.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": f"corpus/{TAG}/"}, {"Prefix": "corpus/scratch/"}], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "corpus/", "Delimiter": "/"},
    )
    assert store.list_tags() == {TAG}

    stub.add_response("get_object", {"Body": _body(b"data")}, {"Bucket": BUCKET, "Key": f"corpus/{TAG}/report.json"})
    assert store.download(f"corpus/{TAG}/report.json", tmp_path / "d" / "r.json").read_bytes() == b"data"

    stub.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": f"corpus/{TAG}/.claim"}, {"Key": f"corpus/{TAG}/report.json"}], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": f"corpus/{TAG}/"},
    )
    stub.add_response(
        "delete_objects",
        {"Deleted": [{"Key": f"corpus/{TAG}/report.json"}]},
        {"Bucket": BUCKET, "Delete": {"Objects": [{"Key": f"corpus/{TAG}/report.json"}], "Quiet": True}},
    )
    stub.add_response(
        "delete_objects",
        {"Deleted": [{"Key": f"corpus/{TAG}/.claim"}]},
        {"Bucket": BUCKET, "Delete": {"Objects": [{"Key": f"corpus/{TAG}/.claim"}], "Quiet": True}},
    )
    store.delete_prefix(f"corpus/{TAG}/")

    stub.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "runs/r1/fetch.json"}], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "runs/r1/"},
    )
    stub.add_response(
        "delete_objects",
        {"Errors": [{"Key": "runs/r1/fetch.json", "Code": "AccessDenied"}]},
        {"Bucket": BUCKET, "Delete": {"Objects": [{"Key": "runs/r1/fetch.json"}], "Quiet": True}},
    )
    with pytest.raises(StoreError):
        store.delete_prefix("runs/r1/")


def test_file_sha256_helper_matches_hashlib(tmp_path: Path):
    from corpus.store import file_digest

    path = tmp_path / "f"
    path.write_bytes(b"abc" * 1000)
    assert file_digest(path) == (3000, hashlib.sha256(b"abc" * 1000).hexdigest())


# --- A lost response, then the SDK's retry meets our own object: success, not a conflict -----------------


def _precondition(stub: Stubber, operation: str, params: dict) -> None:
    stub.add_client_error(operation, "PreconditionFailed", http_status_code=412, expected_params=params)


def test_retry_412_on_our_own_index_write_is_success(real):
    store, stub = real
    idx = parse_index(FIXTURE.read_bytes())
    written = {"Bucket": BUCKET, "Key": "corpus/index.json", "Body": ANY, "ContentType": "application/json"}
    _precondition(stub, "put_object", {**written, "IfMatch": '"e1"'})
    stub.add_response("get_object", {"Body": _body(idx.to_json())}, {"Bucket": BUCKET, "Key": "corpus/index.json"})
    store.write_index(idx, if_match='"e1"')  # no IndexConflict: the bucket holds exactly what we sent


def test_retry_412_on_our_own_claim_and_files_is_success(tmp_path: Path, real):
    store, stub = real
    data = b"0123456789"  # multipart (part_size=8)
    snapshot = f"corpus/{TAG}/rag_accelerator_capstone_final.snapshot"
    _precondition(stub, "put_object", _put(f"corpus/{TAG}/.claim"))
    _expect_readback(stub, f"corpus/{TAG}/.claim", b"run-1")  # our claim landed
    # Files go in name order: the snapshot, then report.json.
    parts = _multipart(stub, snapshot, data, 8)
    _precondition(
        stub,
        "complete_multipart_upload",
        {"Bucket": BUCKET, "Key": snapshot, "UploadId": "u1", "MultipartUpload": {"Parts": parts}, "IfNoneMatch": "*"},
    )
    _expect_readback(stub, snapshot, data)  # our multipart object landed
    _precondition(stub, "put_object", _put(f"corpus/{TAG}/report.json"))
    _expect_readback(stub, f"corpus/{TAG}/report.json", b"report")  # our file landed
    files = _files(tmp_path, report_json=b"report", rag_accelerator_capstone_final_snapshot=data)
    store.upload(TAG, files, run_id="run-1")


def test_fake_store_treats_identical_existing_objects_as_our_own_write(tmp_path: Path):
    store = FakeStore()
    store.put(f"corpus/{TAG}/.claim", b"run-1")
    store.put(f"corpus/{TAG}/report.json", b"report")
    store.upload(TAG, _files(tmp_path, report_json=b"report", documents_jsonl=b"{}"), run_id="run-1")
    assert store.objects[f"corpus/{TAG}/documents.jsonl"] == b"{}" and store.deleted == []

    idx = parse_index(FIXTURE.read_bytes())
    store.write_index(idx, if_match=None)
    store.write_index(idx, if_match='"stale"')  # same bytes already there: success
    with pytest.raises(IndexConflict):
        store.write_index(Index(schema_version=1, versions=idx.versions[:1]), if_match='"stale"')


# --- Task 2.6b: object ages, run files, and a lost reply to CompleteMultipartUpload ---------------------------


def test_list_objects_reports_each_key_with_its_last_modified():
    from datetime import datetime, timezone

    store = FakeStore()
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store.put("runs/r1/a", b"x", modified=old)
    store.put("runs/r2/b", b"y")
    store.put("corpus/index.json", b"z")
    found = store.list_objects("runs/")
    assert set(found) == {"runs/r1/a", "runs/r2/b"} and found["runs/r1/a"] == old


def test_write_run_file_is_create_only_and_idempotent(tmp_path: Path):
    store = FakeStore()
    first = tmp_path / "m.tar.gz"
    first.write_bytes(b"one")
    store.write_run_file("run-1", "m.tar.gz", first)
    first.write_bytes(b"two")
    store.write_run_file("run-1", "m.tar.gz", first)  # already there: left alone, no error
    assert store.objects["runs/run-1/m.tar.gz"] == b"one"
    with pytest.raises(ValueError):
        store.write_run_file("../x", "m.tar.gz", first)


def test_real_list_objects_and_run_file(real, tmp_path: Path):
    from datetime import datetime, timezone

    store, stub = real
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stub.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "runs/r1/a", "LastModified": when}], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "runs/"},
    )
    assert store.list_objects("runs/") == {"runs/r1/a": when}
    path = tmp_path / "m.tar.gz"
    path.write_bytes(b"data")
    stub.add_response(
        "put_object", {"ETag": '"a"'}, {"Bucket": BUCKET, "Key": "runs/r1/m.tar.gz", "Body": ANY, "IfNoneMatch": "*"}
    )
    store.write_run_file("r1", "m.tar.gz", path)


def test_a_lost_reply_to_complete_multipart_upload_is_our_own_write(tmp_path: Path, real):
    """The SDK retries CompleteMultipartUpload; the retry gets NoSuchUpload. Our bytes are there: success."""
    store, stub = real
    data = b"0123456789ABCDEF"
    key = f"corpus/{TAG}/big.bin"
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    parts = _multipart(stub, key, data, 8)
    stub.add_client_error(
        "complete_multipart_upload",
        "NoSuchUpload",
        http_status_code=404,
        expected_params={
            "Bucket": BUCKET,
            "Key": key,
            "UploadId": "u1",
            "MultipartUpload": {"Parts": parts},
            "IfNoneMatch": "*",
        },
    )
    _expect_readback(stub, key, data)  # the check that the object is ours
    _expect_readback(stub, key, data)  # the usual read-back after every upload
    store.upload(TAG, _files(tmp_path, big_bin=data), run_id="run-1")


def test_no_such_upload_with_no_object_there_still_fails(tmp_path: Path, real):
    store, stub = real
    data = b"0123456789ABCDEF"
    key = f"corpus/{TAG}/big.bin"
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    parts = _multipart(stub, key, data, 8)
    stub.add_client_error(
        "complete_multipart_upload",
        "NoSuchUpload",
        http_status_code=404,
        expected_params={
            "Bucket": BUCKET,
            "Key": key,
            "UploadId": "u1",
            "MultipartUpload": {"Parts": parts},
            "IfNoneMatch": "*",
        },
    )
    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
    stub.add_response("abort_multipart_upload", {}, {"Bucket": BUCKET, "Key": key, "UploadId": "u1"})
    with pytest.raises(StoreError):
        store.upload(TAG, _files(tmp_path, big_bin=data), run_id="run-1")


def test_no_such_upload_with_a_different_object_there_still_fails(tmp_path: Path, real):
    store, stub = real
    data = b"0123456789ABCDEF"
    key = f"corpus/{TAG}/big.bin"
    stub.add_response("put_object", {"ETag": '"c"'}, _put(f"corpus/{TAG}/.claim"))
    parts = _multipart(stub, key, data, 8)
    stub.add_client_error(
        "complete_multipart_upload",
        "NoSuchUpload",
        http_status_code=404,
        expected_params={
            "Bucket": BUCKET,
            "Key": key,
            "UploadId": "u1",
            "MultipartUpload": {"Parts": parts},
            "IfNoneMatch": "*",
        },
    )
    _expect_readback(stub, key, b"another publisher's bigger object!")  # a different size and SHA-256
    stub.add_response("abort_multipart_upload", {}, {"Bucket": BUCKET, "Key": key, "UploadId": "u1"})
    with pytest.raises(StoreError):
        store.upload(TAG, _files(tmp_path, big_bin=data), run_id="run-1")
