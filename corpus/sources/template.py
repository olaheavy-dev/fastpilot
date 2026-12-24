"""The Full Stack FastAPI Template: clone at a pinned commit, then filter and lightly clean its files.

The caller passes the folders.

``clone_at_pinned_sha`` and ``write_overview`` need the network (git, and Gitingest for the one
overview document). ``preprocess`` is offline: it reads a clone and writes the kept files plus
``manifest.jsonl``.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_URL = "https://github.com/fastapi/full-stack-fastapi-template"
# Pinned once for reproducibility — do NOT track HEAD.
PINNED_SHA = "13652b51ea0acca7dfe243ac25e2bbdc066f3c4f"

# Exclude patterns (gitignore syntax) mirroring the corpus filtering in ``preprocess``, so the
# overview reflects the same backend-focused corpus rather than the whole repo.
GITINGEST_EXCLUDE = {
    # Subtrees with no FastAPI-coding signal (EXCLUDE_DIRS).
    "frontend/",
    "node_modules/",
    ".copier/",
    "hooks/",
    ".github/DISCUSSION_TEMPLATE/",
    ".github/ISSUE_TEMPLATE/",
    # Lockfiles + binary / asset files.
    "*.lock",
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.svg", "*.ico",
    "*.woff", "*.woff2", "*.ttf",
    # Repo-governance / GitHub-automation files (EXCLUDE_PATHS).
    ".github/dependabot.yml",
    ".github/FUNDING.yml",
    ".github/labeler.yml",
    ".github/workflows/add-to-project.yml",
    ".github/workflows/labeler.yml",
    ".github/workflows/latest-changes.yml",
    ".github/workflows/issue-manager.yml",
    ".github/workflows/smokeshow.yml",
    ".github/workflows/detect-conflicts.yml",
    ".github/workflows/pre-commit.yml",
    ".pre-commit-config.yaml",
    "copier.yml",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "scripts/add_latest_release_date.py",
    # Empty __init__.py package markers — matched by the "*.py" include but skipped from the
    # corpus by the empty-file filter. Listed by exact path for byte-exact parity with the
    # 57-file corpus (the clone is SHA-pinned).
    "backend/app/__init__.py",
    "backend/app/api/__init__.py",
    "backend/app/api/routes/__init__.py",
    "backend/app/core/__init__.py",
    "backend/tests/__init__.py",
    "backend/tests/api/__init__.py",
    "backend/tests/api/routes/__init__.py",
    "backend/tests/crud/__init__.py",
    "backend/tests/scripts/__init__.py",
    "backend/tests/utils/__init__.py",
}
# Include whitelist (gitignore syntax) matching INCLUDE_EXTENSIONS / INCLUDE_FILENAMES. gitingest
# checks excludes before includes, so the governance files above still drop even though they
# would match "*.yml".
GITINGEST_INCLUDE = {
    "*.py", "*.md", "*.toml", "*.yml", "*.yaml", "*.sh",
    "Dockerfile", "Makefile", ".env.example",
}
GITINGEST_MAX_FILE_SIZE = 100 * 1024  # 100 KB, matches the corpus cap

INCLUDE_EXTENSIONS = {".py", ".md", ".toml", ".yml", ".yaml", ".sh"}
INCLUDE_FILENAMES = {"Dockerfile", "Makefile", ".env.example"}

# Whole subtrees that never contribute to the code corpus.
EXCLUDE_DIRS = {
    "frontend", "node_modules", "dist", "build", "coverage",
    ".venv", "venv", "__pycache__", ".pytest_cache", ".git",
    ".ruff_cache", ".mypy_cache",
    # Repo / Copier-template machinery — no FastAPI-coding signal.
    ".copier", "hooks", "DISCUSSION_TEMPLATE", "ISSUE_TEMPLATE",
}
EXCLUDE_FILENAMES = {"uv.lock", "package-lock.json", "yarn.lock", "poetry.lock"}

# Repo-governance / GitHub-automation files: they describe how the template repo is maintained
# on GitHub, not how to write FastAPI code. Listed by exact path — the corpus is pinned to a fixed
# SHA, so this stays stable. (Deploy and test/CI workflows are deliberately NOT here — they are
# kept as ops context.)
EXCLUDE_PATHS = {
    ".github/dependabot.yml",
    ".github/FUNDING.yml",
    ".github/labeler.yml",
    ".github/workflows/add-to-project.yml",
    ".github/workflows/labeler.yml",
    ".github/workflows/latest-changes.yml",
    ".github/workflows/issue-manager.yml",
    ".github/workflows/smokeshow.yml",
    ".github/workflows/detect-conflicts.yml",
    ".github/workflows/pre-commit.yml",
    ".pre-commit-config.yaml",
    "copier.yml",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "scripts/add_latest_release_date.py",
}

MAX_FILE_SIZE = 100 * 1024  # 100 KB

LANGUAGE_BY_EXTENSION = {
    ".py": "python",
    ".md": "markdown",
    ".toml": "toml",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".sh": "shell",
}
LANGUAGE_BY_FILENAME = {
    "Dockerfile": "dockerfile",
    "Makefile": "makefile",
    ".env.example": "dotenv",
}

OVERVIEW_NAME = "_repo_overview.md"


# --- Which version of the template to use (shared by check-changes and fetch) ------------------------

TEMPLATE_REPO = "fastapi/full-stack-fastapi-template"
RELEASE_URL = f"https://api.github.com/repos/{TEMPLATE_REPO}/releases/latest"
TREE_URL = f"https://api.github.com/repos/{TEMPLATE_REPO}/git/trees/main"
TARBALL_URL = f"https://api.github.com/repos/{TEMPLATE_REPO}/tarball/"
MAIN_REF_PREFIX = "main:"


def latest_ref(get: Callable[[str], Any]) -> str:
    """The template version to use: the latest release tag, else ``main:<tree sha>``.

    ``get(url)`` returns a ``requests``-like response (``status_code``, ``json()``, ``raise_for_status()``) and
    must not raise on a 404. Only a missing release falls back to ``main``, and it is named by its **tree**
    SHA, so two refreshes see the same ref while the files are unchanged (a commit that touches no file, such
    as a revert pair, is not a change). Any other error raises.
    """
    response = get(RELEASE_URL)
    if response.status_code != 404:
        response.raise_for_status()
        tag = response.json().get("tag_name")
        if not isinstance(tag, str) or not tag:
            raise RuntimeError("the latest template release has no tag")
        return tag
    tree = get(TREE_URL)
    tree.raise_for_status()
    sha = tree.json().get("sha")
    if not isinstance(sha, str) or not sha:
        raise RuntimeError("the template's main branch has no tree sha")
    return MAIN_REF_PREFIX + sha


def tarball_ref(ref: str) -> str:
    """The git ref to download for a ``latest_ref`` value: the tag, or ``main``."""
    return "main" if ref.startswith(MAIN_REF_PREFIX) else ref


def extract_tarball(data: bytes, dest: Path) -> int:
    """Unpack a GitHub tarball into ``dest`` (without its top folder); return the number of files.

    Extraction uses ``tarfile``'s ``data`` filter only, which refuses absolute paths, links that leave the
    folder and special files. ``dest`` is emptied first.
    """
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="template-", dir=dest.parent) as scratch:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            archive.extractall(scratch, filter="data")
        entries = list(Path(scratch).iterdir())
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else Path(scratch)
        shutil.copytree(root, dest, symlinks=True)
    return sum(1 for path in dest.rglob("*") if path.is_file())


# --- Cloning (network) --------------------------------------------------------------------------


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def current_sha(repo_dir: Path) -> str | None:
    """The commit a clone is at, or None when there is no clone (or git cannot tell)."""
    if not (repo_dir / ".git").exists():
        return None
    try:
        return _git("rev-parse", "HEAD", cwd=repo_dir)
    except RuntimeError:
        return None


def clone_at_pinned_sha(clone_dir: Path, *, force: bool = False) -> None:
    """Clone the template into ``clone_dir`` at ``PINNED_SHA``; skip when it is already there."""
    existing = current_sha(clone_dir)
    if existing == PINNED_SHA and not force:
        print(f"Clone already at pinned SHA {PINNED_SHA[:12]} — skipping clone.")
        return

    if clone_dir.exists():
        # A lone .gitkeep placeholder counts as empty.
        leftovers = [e for e in clone_dir.iterdir() if e.name != ".gitkeep"]
        if not (force or existing is not None or not leftovers):
            raise FileExistsError(
                f"{clone_dir} contains unexpected content and is not a git clone. "
                "Inspect it, or pass force=True to replace it."
            )
        print(f"Removing existing {clone_dir} ...")
        shutil.rmtree(clone_dir)

    clone_dir.parent.mkdir(parents=True, exist_ok=True)
    print(f"Cloning {REPO_URL} ...")
    _git("clone", REPO_URL, str(clone_dir))
    _git("checkout", "--quiet", PINNED_SHA, cwd=clone_dir)
    print(f"Clone ready at {clone_dir} @ {PINNED_SHA[:12]}")


GITINGEST_RUNNER = Path(__file__).with_name("gitingest_run.py")
GITINGEST_TIMEOUT = 300  # seconds; the template takes a few
# All that Gitingest's process gets from ours. No token and no key: a local folder needs none, and Gitingest 0.3.1
# refuses GitHub's newer tokens when it finds one in GITHUB_TOKEN (the first refresh failed on that, #142).
GITINGEST_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "TIKTOKEN_CACHE_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
)  # fmt: skip


def _gitingest_env() -> dict[str, str]:
    return {name: os.environ[name] for name in GITINGEST_ENV if name in os.environ}


def _run_gitingest(request: dict[str, Any]) -> list[str]:
    """Gitingest's summary, tree and contents, from a process of its own (see ``gitingest_run``). Its output is
    dropped, and a failure is a ``RuntimeError`` named after the error's type."""
    with tempfile.TemporaryDirectory() as folder:
        answer = Path(folder) / "answer.json"
        subprocess.run(
            [sys.executable, "-I", str(GITINGEST_RUNNER), str(answer)],  # -I: only installed packages are imported
            input=json.dumps(request).encode(),
            env=_gitingest_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=GITINGEST_TIMEOUT,
        )
        found = json.loads(answer.read_text(encoding="utf-8")) if answer.exists() else {"error": "NoAnswer"}
    if "error" in found:  # the refresh records an exception's type only, so the type carries the child's error
        raise type(f"Gitingest{found['error']}", (RuntimeError,), {})("Gitingest failed")
    return found["result"]


def write_overview(clone_dir: Path, overview_path: Path, *, ref: str | None = None) -> None:
    """Write the single architecture-context document for the clone, via Gitingest.

    ``ref`` names the release or branch the files come from (the monthly refresh); without it the header
    names the pinned commit (the one-off local build).

    Gitingest is used ONLY for this one overview. The retrieval corpus for code is the raw
    repository files (see ``preprocess``).
    """
    print("Running Gitingest for the repo overview ...")
    summary, tree, content = _run_gitingest(
        {
            "source": str(clone_dir),
            "max_file_size": GITINGEST_MAX_FILE_SIZE,
            "include_patterns": sorted(GITINGEST_INCLUDE),
            "exclude_patterns": sorted(GITINGEST_EXCLUDE),
        }
    )

    overview_path.parent.mkdir(parents=True, exist_ok=True)
    source_line = f"> Release: `{ref}`\n" if ref else f"> Pinned commit: `{PINNED_SHA}`\n"
    header = (
        "# Full Stack FastAPI Template — Repository Overview\n\n"
        f"> Source: {REPO_URL}\n"
        f"{source_line}"
        "> Generated by `corpus/sources/template.py` via Gitingest.\n"
        "> Single architecture-context document; the retrieval corpus for code is\n"
        "> the raw repository files (see `preprocess`).\n\n"
    )
    body = (
        f"## Summary\n\n{summary}\n\n"
        f"## File Tree\n\n```\n{tree}\n```\n\n"
        f"## File Contents\n\n{content}\n"
    )
    overview_path.write_text(header + body, encoding="utf-8")
    print(f"Wrote {overview_path} ({overview_path.stat().st_size / 1024:.0f} KB)")


# --- Preprocessing (offline) --------------------------------------------------------------------


def repo_commit(clone_dir: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(clone_dir),
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def is_excluded(rel_path: Path) -> bool:
    if any(part in EXCLUDE_DIRS for part in rel_path.parts):
        return True
    if rel_path.name in EXCLUDE_FILENAMES:
        return True
    if rel_path.name.endswith(".lock"):
        return True
    return rel_path.as_posix() in EXCLUDE_PATHS


def clean_output_dir(out_dir: Path) -> None:
    """Remove previously written corpus files so a rebuild leaves no stale leftovers.

    Keeps the overview (written by ``write_overview``) and a ``.gitkeep`` placeholder;
    everything else under ``out_dir`` is regenerated by ``preprocess``.
    """
    if not out_dir.exists():
        return
    for entry in out_dir.iterdir():
        if entry.name in {OVERVIEW_NAME, ".gitkeep"}:
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def classify(path: Path) -> tuple[str, str] | None:
    """Return (file_type, language) when the file matches an include rule, else None."""
    if path.name in INCLUDE_FILENAMES:
        return path.name, LANGUAGE_BY_FILENAME.get(path.name, "text")
    if path.suffix in INCLUDE_EXTENSIONS:
        return path.suffix, LANGUAGE_BY_EXTENSION.get(path.suffix, "text")
    return None


def collect_files(clone_dir: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(clone_dir):
        # Prune excluded subtrees in place so os.walk never descends into them.
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if is_excluded(path.relative_to(clone_dir)):
                continue
            if classify(path) is None:
                continue
            files.append(path)
    return sorted(files)


def light_clean(text: str) -> str:
    """Strip trailing whitespace per line and collapse 3+ blank lines to 2.

    Both transforms preserve code semantics — they never touch leading indentation, comment
    text, or string contents on non-blank lines.
    """
    cleaned = "\n".join(line.rstrip() for line in text.splitlines())
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.rstrip("\n") + "\n"


def preprocess(clone_dir: Path, out_dir: Path, *, commit: str | None = None) -> list[Path]:
    """Filter and lightly clean the clone's files into ``out_dir``, with a ``manifest.jsonl``.

    Writes whole-file documents mirroring the source tree (no frontmatter: that would mutate
    code; metadata lives in ``corpus.build``). ``commit`` is recorded in the manifest; when None
    it is read from the clone with ``git rev-parse``. Returns the files written.
    """
    if commit is None:
        if not (clone_dir / ".git").exists():
            raise FileNotFoundError(f"clone not found at {clone_dir}; run clone_at_pinned_sha first")
        commit = repo_commit(clone_dir)
    elif not clone_dir.exists():
        raise FileNotFoundError(f"clone not found at {clone_dir}; run clone_at_pinned_sha first")

    files = collect_files(clone_dir)
    print(f"Matched {len(files)} files under {clone_dir}")

    clean_output_dir(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_records: list[dict[str, Any]] = []
    written: list[Path] = []
    skipped: list[tuple[str, str]] = []

    for path in files:
        rel = path.relative_to(clone_dir)
        classification = classify(path)
        assert classification is not None  # collect_files() already filtered
        file_type, language = classification

        size = path.stat().st_size
        if size > MAX_FILE_SIZE:
            skipped.append((rel.as_posix(), f"exceeds {MAX_FILE_SIZE} bytes ({size})"))
            continue

        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            skipped.append((rel.as_posix(), f"read error: {e}"))
            continue

        if not raw.strip():
            skipped.append((rel.as_posix(), "empty file"))
            continue

        # .md passes through unchanged; everything else gets light cleaning.
        content = raw if path.suffix == ".md" else light_clean(raw)

        out_path = out_dir / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
        written.append(out_path)

        manifest_records.append(
            {
                "path": rel.as_posix(),
                "file_type": file_type,
                "language": language,
                "size_bytes": len(content.encode("utf-8")),
                "line_count": content.count("\n"),
                "repo_commit": commit,
            }
        )

    manifest_path = out_dir / "manifest.jsonl"
    with manifest_path.open("w", encoding="utf-8") as f:
        for record in manifest_records:
            f.write(json.dumps(record) + "\n")

    print(f"Written:  {len(written)} files -> {out_dir}")
    print(f"Skipped:  {len(skipped)} files")
    for rel_name, reason in skipped:
        print(f"  {rel_name}: {reason}")
    print(f"Manifest: {manifest_path} ({len(manifest_records)} records), commit {commit}")
    return written
