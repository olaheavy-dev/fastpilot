"""The private Cloudflare R2 bucket ``fastpilot-corpus``: ``index.json`` and the version folders.

Two write rules keep two publishers (the workflow and a local ``--publish`` run, or a refresh and a
rollback) from losing each other's work (Global Constraints, #34):

- ``index.json`` is replaced in one write, conditional on the ETag read (``If-Match``), or
  ``If-None-Match: *`` when it does not exist yet. A failed condition raises ``IndexConflict``; nothing is
  retried.
- Version files are **create-only**. ``upload`` first claims ``corpus/<tag>/`` by writing ``.claim`` (holding
  the ``run_id``) with ``If-None-Match: *``, then writes every file with ``If-None-Match: *`` too. A ``412``
  raises ``VersionExists`` and the upload deletes nothing, because those objects may be another publisher's.

R2 checks the condition on ``PutObject`` and on ``CompleteMultipartUpload``; a condition sent only on
``CreateMultipartUpload`` is checked when the upload starts, not at completion, so it gives no create-only
guarantee (https://developers.cloudflare.com/r2/api/s3/conditional-operations/). That is why ``CorpusStore``
calls ``put_object`` and the multipart calls itself, never boto3's managed ``upload_file``.

After each file is written it is read back and its size and SHA-256 compared with the local file.

``FakeStore`` keeps objects in memory and shares every rule above (the rules live in ``_Store``), so stage
tests exercise the same conflict behaviour without a network.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

from corpus.config import BOOTSTRAP_TAG, BUCKET
from corpus.schema import SCHEMA_VERSION, TAG_RE, Index, parse_index

INDEX_KEY = "corpus/index.json"
CORPUS_PREFIX = "corpus/"
CLAIM_NAME = ".claim"
BOOTSTRAP_PREFIX = f"{CORPUS_PREFIX}{BOOTSTRAP_TAG}/"  # deleted only by clean_partial_bootstrap, before it is listed
DEFAULT_BUCKET = BUCKET
DEFAULT_PART_SIZE = 64 * 1024 * 1024  # R2 needs equal parts of at least 5 MiB (except the last)
_READ_CHUNK = 1024 * 1024
_FILE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*\Z")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class StoreError(RuntimeError):
    """A bucket call failed."""


class IndexConflict(StoreError):
    """``index.json`` changed since it was read (or appeared when it was expected to be missing)."""


class VersionExists(StoreError):
    """An object under ``corpus/<tag>/`` already exists. Nothing was overwritten or deleted."""


class UploadMismatch(StoreError):
    """A file read back from the bucket differs in size or SHA-256 from the local file."""


class _NotFound(StoreError):
    pass


class _NoSuchUpload(StoreError):
    pass


class _PreconditionFailed(StoreError):
    pass


def file_digest(path: Path) -> tuple[int, str]:
    """Size and SHA-256 (hex) of a local file, read in chunks."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _check_delete_prefix(prefix: str) -> None:
    # A prefix ends with "/" so "corpus/corpus-2026-12-02/" never also matches "corpus-2026-12-02.2/".
    if not prefix.endswith("/") or prefix.count("/") < 2:
        raise ValueError(f"refusing to delete under {prefix!r}: give one folder, ending with '/'")
    if prefix.startswith(BOOTSTRAP_PREFIX) or BOOTSTRAP_PREFIX.startswith(prefix):
        raise ValueError("refusing to delete the bootstrap version")


class _Store:
    """The rules, written once over five primitives that ``CorpusStore`` and ``FakeStore`` provide."""

    # --- primitives -------------------------------------------------------------------------------------

    def _get_bytes(self, key: str) -> tuple[bytes, str]:  # raises _NotFound
        raise NotImplementedError

    def _put_bytes(self, key: str, body: bytes, *, if_match: str | None, content_type: str | None = None) -> None:
        """Conditional write: ``If-Match: if_match``, or ``If-None-Match: *`` when ``if_match`` is None."""
        raise NotImplementedError

    def _put_file_new(self, key: str, path: Path) -> None:  # create-only; raises _PreconditionFailed
        raise NotImplementedError

    def _stream(self, key: str) -> Iterator[bytes]:  # raises _NotFound
        raise NotImplementedError

    def _list_folders(self, prefix: str) -> set[str]:
        raise NotImplementedError

    def _list_keys(self, prefix: str) -> list[str]:
        raise NotImplementedError

    def _list_objects(self, prefix: str) -> dict[str, datetime]:
        """Every key under ``prefix`` with its ``LastModified`` (timezone-aware, UTC)."""
        raise NotImplementedError

    def _delete_keys(self, keys: list[str]) -> None:
        raise NotImplementedError

    # --- the public interface ---------------------------------------------------------------------------

    def read_index(self) -> tuple[Index, str | None]:
        """``index.json`` and its ETag; an empty index and ``None`` when it does not exist yet."""
        try:
            body, etag = self._get_bytes(INDEX_KEY)
        except _NotFound:
            return Index(schema_version=SCHEMA_VERSION, versions=[]), None
        return parse_index(body), etag

    def write_index(self, idx: Index, *, if_match: str | None) -> None:
        """Replace ``index.json`` if it is still the version read (``if_match``), else raise ``IndexConflict``.

        ``if_match=None`` means "it does not exist yet" and is sent as ``If-None-Match: *``.
        """
        body = idx.to_json()
        parse_index(body)  # never write an index the readers would refuse
        try:
            self._put_bytes(INDEX_KEY, body, if_match=if_match, content_type="application/json")
        except _PreconditionFailed:
            if self._holds_bytes(INDEX_KEY, body):
                return  # our own write landed and the SDK's retry hit its condition
            raise IndexConflict("index.json changed since it was read; nothing was written") from None

    def list_tags(self) -> set[str]:
        """The tags with a ``corpus/<tag>/`` folder; other folder names are ignored."""
        return {name for name in self._list_folders(CORPUS_PREFIX) if TAG_RE.match(name)}

    def upload(self, tag: str, files: dict[str, Path], *, run_id: str) -> None:
        """Claim ``corpus/<tag>/``, then write each file create-only and check it by reading it back."""
        if not TAG_RE.match(tag):
            raise ValueError(f"not a corpus tag: {tag!r}")
        if not RUN_ID_RE.match(run_id):
            raise ValueError("run_id must be letters, digits, '.', '_' or '-'")
        for name in files:
            if name == CLAIM_NAME or not _FILE_NAME_RE.match(name):
                raise ValueError(f"not a plain file name: {name!r}")
        folder = f"{CORPUS_PREFIX}{tag}/"
        try:
            self._put_bytes(folder + CLAIM_NAME, run_id.encode(), if_match=None)
        except _PreconditionFailed:
            if self._holds_bytes(folder + CLAIM_NAME, run_id.encode()):
                pass  # our own claim landed and the SDK's retry hit its condition
            else:
                raise VersionExists(f"{tag} is already claimed by another publisher") from None
        for name, path in sorted(files.items()):
            key = folder + name
            try:
                self._put_file_new(key, Path(path))
            except _PreconditionFailed:
                if self._remote_digest(key) != file_digest(Path(path)):
                    raise VersionExists(f"{key} already exists; nothing was overwritten or deleted") from None
                continue  # our own write landed and the SDK's retry hit its condition (already read back)
            self._verify(key, Path(path))

    def list_objects(self, prefix: str) -> dict[str, datetime]:
        """Every key under ``prefix`` and when it was last modified (retention reads the ages)."""
        return self._list_objects(prefix)

    def write_run_file(self, run_id: str, name: str, path: Path) -> None:
        """Write ``runs/<run_id>/<name>`` create-only; a file already there is left alone (a repeated report)."""
        if not RUN_ID_RE.match(run_id) or not _FILE_NAME_RE.match(name):
            raise ValueError("not a run id and file name")
        key = f"runs/{run_id}/{name}"
        try:
            self._put_file_new(key, Path(path))
        except _PreconditionFailed:
            pass

    def download(self, key: str, dest: Path) -> Path:
        """Stream ``key`` to ``dest`` (through a temporary file, so a failed download leaves nothing)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        try:
            with open(tmp, "wb") as handle:
                for chunk in self._stream(key):
                    handle.write(chunk)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        return dest

    def delete_prefix(self, prefix: str) -> None:
        """Delete every object under one folder, ``.claim`` last, never the bootstrap version.

        ``.claim`` goes last so a sweep that stops halfway leaves the folder looking claimed, and the next
        retention sweep finishes it.
        """
        _check_delete_prefix(prefix)
        keys = self._list_keys(prefix)
        claims = [k for k in keys if k.endswith("/" + CLAIM_NAME)]
        rest = [k for k in keys if k not in claims]
        if rest:
            self._delete_keys(rest)
        if claims:
            self._delete_keys(claims)

    def clean_partial_bootstrap(self) -> str:
        """Delete a half-uploaded bootstrap folder: the one exception to "never the bootstrap version" (#34).

        Its tag is fixed, so a retry cannot move to ``.2``. Refuses as soon as ``index.json`` lists a version. After
        Task 4.2's bucket lock R2 itself refuses the delete.

        ``index.json`` is the lock between two runs. Before deleting, this writes an empty index, on the condition
        that nobody changed it since it was read; an upload under way then fails its own index write and can never
        list a folder whose files are gone. Each clean adds a newline, so its ETag is always a new one. Returns that
        ETag, for this run's index write. A ``412`` is always a conflict here: another clean's bytes may be the same.
        """
        idx, etag = self.read_index()
        if idx.versions:
            raise ValueError("refusing to delete the bootstrap version: index.json lists a version")
        body = idx.to_json() if etag is None else self._get_bytes(INDEX_KEY)[0] + b"\n"
        try:
            self._put_bytes(INDEX_KEY, body, if_match=etag, content_type="application/json")
        except _PreconditionFailed:
            raise IndexConflict("index.json changed since it was read; nothing was deleted") from None
        written, mine = self._get_bytes(INDEX_KEY)
        if written != body:
            raise IndexConflict("another run took over; nothing was deleted")
        keys = self._list_keys(BOOTSTRAP_PREFIX)
        claim = BOOTSTRAP_PREFIX + CLAIM_NAME
        for group in ([k for k in keys if k != claim], [k for k in keys if k == claim]):  # ``.claim`` last
            if group:
                self._delete_keys(group)
        return mine

    # A conditional write whose response was lost is retried by the SDK (``max_attempts``); the retry then
    # meets its own object and gets a 412. Before reporting a conflict, read the key: if it holds exactly what
    # this writer sent, the write succeeded. Anything else is still a conflict.

    def _holds_bytes(self, key: str, expected: bytes) -> bool:
        try:
            body, _ = self._get_bytes(key)
        except _NotFound:
            return False
        return body == expected

    def _remote_digest(self, key: str) -> tuple[int, str] | None:
        digest = hashlib.sha256()
        size = 0
        try:
            for chunk in self._stream(key):
                digest.update(chunk)
                size += len(chunk)
        except _NotFound:
            return None
        return size, digest.hexdigest()

    def _verify(self, key: str, path: Path) -> None:
        if self._remote_digest(key) != file_digest(path):
            raise UploadMismatch(f"{key}: the bucket copy differs from the local file")


class CorpusStore(_Store):
    """The real bucket, through boto3's S3 client pointed at the R2 endpoint.

    ``endpoint`` is ``https://<account_id>.<jurisdiction>.r2.cloudflarestorage.com`` for a jurisdiction
    bucket (``eu`` here; https://developers.cloudflare.com/r2/reference/data-location/).
    """

    def __init__(
        self,
        endpoint: str,
        key_id: str,
        secret: str,
        *,
        bucket: str = DEFAULT_BUCKET,
        part_size: int = DEFAULT_PART_SIZE,
    ):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.part_size = part_size
        # Checksums only where S3 requires them: R2 does not take every default checksum newer botocore sends.
        config = Config(
            region_name="auto",
            retries={"mode": "standard", "max_attempts": 3},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            config=config,
        )

    @staticmethod
    def _error(error: Any) -> tuple[str, int]:
        response = getattr(error, "response", {}) or {}
        code = str(response.get("Error", {}).get("Code", ""))
        status = int(response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return code, status

    def _call(self, operation: str, **params: Any) -> Any:
        """Call the client; turn a failed condition and a missing key into this module's errors."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return getattr(self.client, operation)(**params)
        except ClientError as error:
            code, status = self._error(error)
            if status == 412 or code == "PreconditionFailed" or code == "ConditionalRequestConflict":
                raise _PreconditionFailed(f"{operation}: precondition failed") from None
            if code == "NoSuchUpload":
                raise _NoSuchUpload(f"{operation}: no such upload") from None
            if status == 404 or code in ("NoSuchKey", "NotFound"):
                raise _NotFound(f"{operation}: not found") from None
            raise StoreError(f"{operation} failed: {code or status}") from error
        except BotoCoreError as error:
            raise StoreError(f"{operation} failed: {type(error).__name__}") from error

    def _condition(self, if_match: str | None) -> dict[str, str]:
        return {"IfNoneMatch": "*"} if if_match is None else {"IfMatch": if_match}

    def _get_bytes(self, key: str) -> tuple[bytes, str]:
        response = self._call("get_object", Bucket=self.bucket, Key=key)
        return response["Body"].read(), response.get("ETag", "")

    def _put_bytes(self, key: str, body: bytes, *, if_match: str | None, content_type: str | None = None) -> None:
        extra = {"ContentType": content_type} if content_type else {}
        self._call("put_object", Bucket=self.bucket, Key=key, Body=body, **extra, **self._condition(if_match))

    def _put_file_new(self, key: str, path: Path) -> None:
        if path.stat().st_size <= self.part_size:
            with open(path, "rb") as handle:
                self._call("put_object", Bucket=self.bucket, Key=key, Body=handle, IfNoneMatch="*")
            return
        self._multipart_new(key, path)

    def _multipart_new(self, key: str, path: Path) -> None:
        """A multipart upload whose ``CompleteMultipartUpload`` carries ``If-None-Match: *``.

        On a failed condition R2 aborts the upload itself. On any other failure this aborts its own
        unfinished upload (it never touches a committed object) and re-raises.
        """
        upload_id = self._call("create_multipart_upload", Bucket=self.bucket, Key=key)["UploadId"]
        try:
            parts = []
            with open(path, "rb") as handle:
                for number, chunk in enumerate(_chunks(handle, self.part_size), start=1):
                    response = self._call(
                        "upload_part", Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=chunk
                    )
                    parts.append({"ETag": response["ETag"], "PartNumber": number})
            self._call(
                "complete_multipart_upload",
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                IfNoneMatch="*",
            )
        except _PreconditionFailed:
            raise
        except _NoSuchUpload:
            # The reply to CompleteMultipartUpload was lost and the SDK's retry found the upload finished. It is our
            # own write only if the object holds exactly this file; anything else stays a failure.
            if self._remote_digest(key) == file_digest(path):
                return
            self._abort(key, upload_id)
            raise
        except Exception:  # a failed part, a file read error, an interrupt between parts
            self._abort(key, upload_id)
            raise

    def _abort(self, key: str, upload_id: str) -> None:
        try:
            self._call("abort_multipart_upload", Bucket=self.bucket, Key=key, UploadId=upload_id)
        except StoreError:
            pass  # R2's default lifecycle rule aborts unfinished uploads after 7 days anyway

    def _stream(self, key: str) -> Iterator[bytes]:
        response = self._call("get_object", Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            yield from body.iter_chunks(_READ_CHUNK)
        finally:
            body.close()

    def _pages(self, **params: Any) -> Iterator[dict]:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            yield from self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, **params)
        except (ClientError, BotoCoreError) as error:
            raise StoreError(f"list_objects_v2 failed: {type(error).__name__}") from error

    def _list_folders(self, prefix: str) -> set[str]:
        folders = set()
        for page in self._pages(Prefix=prefix, Delimiter="/"):
            for entry in page.get("CommonPrefixes", []):
                folders.add(entry["Prefix"][len(prefix) :].rstrip("/"))
        return folders

    def _list_keys(self, prefix: str) -> list[str]:
        return [entry["Key"] for page in self._pages(Prefix=prefix) for entry in page.get("Contents", [])]

    def _list_objects(self, prefix: str) -> dict[str, datetime]:
        return {
            entry["Key"]: _utc(entry["LastModified"])
            for page in self._pages(Prefix=prefix)
            for entry in page.get("Contents", [])
        }

    def _delete_keys(self, keys: list[str]) -> None:
        for start in range(0, len(keys), 1000):  # DeleteObjects takes at most 1,000 keys
            batch = [{"Key": key} for key in keys[start : start + 1000]]
            response = self._call("delete_objects", Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True})
            if response.get("Errors"):
                raise StoreError(f"delete_objects failed for {len(response['Errors'])} objects")


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _chunks(handle: BinaryIO, size: int) -> Iterator[bytes]:
    return iter(lambda: handle.read(size), b"")


class FakeStore(_Store):
    """An in-memory bucket with the same rules as ``CorpusStore``, for tests.

    ``objects`` maps key to bytes; ``deleted`` lists every key deleted, in order; ``put`` seeds an object
    without conditions (another publisher's file, say).
    """

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._writes = 0
        self._etags: dict[str, str] = {}
        self._modified: dict[str, datetime] = {}

    def put(self, key: str, body: bytes, *, modified: datetime | None = None) -> None:
        self._writes += 1
        self.objects[key] = body
        self._modified[key] = modified or self.clock()
        self._etags[key] = f'"{self._writes}-{hashlib.sha256(body).hexdigest()[:16]}"'

    def _get_bytes(self, key: str) -> tuple[bytes, str]:
        if key not in self.objects:
            raise _NotFound(key)
        return self.objects[key], self._etags[key]

    def _put_bytes(self, key: str, body: bytes, *, if_match: str | None, content_type: str | None = None) -> None:
        current = self._etags.get(key)
        if (if_match is None and current is not None) or (if_match is not None and current != if_match):
            raise _PreconditionFailed(key)
        self.put(key, body)

    def _put_file_new(self, key: str, path: Path) -> None:
        self._put_bytes(key, path.read_bytes(), if_match=None)

    def _stream(self, key: str) -> Iterator[bytes]:
        body, _ = self._get_bytes(key)
        yield body

    def _list_folders(self, prefix: str) -> set[str]:
        rests = [key[len(prefix) :] for key in self.objects if key.startswith(prefix)]
        return {rest.split("/", 1)[0] for rest in rests if "/" in rest}

    def _list_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))

    def _list_objects(self, prefix: str) -> dict[str, datetime]:
        return {key: self._modified[key] for key in sorted(self.objects) if key.startswith(prefix)}

    def _delete_keys(self, keys: list[str]) -> None:
        for key in keys:
            self.objects.pop(key, None)
            self._modified.pop(key, None)
            self._etags.pop(key, None)
            self.deleted.append(key)
