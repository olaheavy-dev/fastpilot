"""The corpus status folder in the production Compose file (corpus refresh Part 5).

The server's index updater writes ``status.json`` there. The backend reports it on ``/health``; the frontend serves
it to the internet, so the mounts must be read-only and hold exactly that one folder.
"""

from __future__ import annotations

import tomllib
from pathlib import Path, PurePosixPath

import pytest
import yaml

from app.config import Settings

ROOT = Path(__file__).resolve().parents[1]
STATUS_FOLDER = "/home/apps/fastpilot-prod/corpus-status"
TARGETS = {"backend": "/run/fastpilot/corpus", "frontend": "/srv/static/corpus"}


def _services(name: str) -> dict:
    return yaml.safe_load((ROOT / "deploy" / name).read_text(encoding="utf-8"))["services"]


def _binds(service: dict) -> list[dict]:
    return [v for v in service.get("volumes", []) if isinstance(v, dict)]


@pytest.mark.parametrize("name", TARGETS)
def test_status_folder_is_mounted_read_only(name: str) -> None:
    assert _binds(_services("docker-compose.prod.yml")[name]) == [
        {
            "type": "bind",
            "source": STATUS_FOLDER,
            "target": TARGETS[name],
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    ]


def test_no_other_service_sees_the_status_folder() -> None:
    services = _services("docker-compose.prod.yml")
    assert {name for name, service in services.items() if STATUS_FOLDER in str(service)} == set(TARGETS)


def test_backend_reads_status_from_its_mount() -> None:
    assert PurePosixPath(Settings.model_fields["corpus_status_path"].default) == (
        PurePosixPath(TARGETS["backend"]) / "status.json"
    )


def test_frontend_serves_its_mount() -> None:
    """Streamlit serves ``static/`` beside ``app.py``; the image keeps the app in its WORKDIR."""
    dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    workdir = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("WORKDIR ")][-1]
    assert PurePosixPath(TARGETS["frontend"]).parent == PurePosixPath(workdir) / "static"
    config = tomllib.loads((ROOT / "frontend" / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    assert config["server"]["enableStaticServing"] is True
    assert not (ROOT / "frontend" / "static" / "corpus").exists(), "the mount would hide it"


def test_local_stack_replaces_both_mounts() -> None:
    """Without this the Mac stack would look for the server's folder and refuse to start."""
    services = _services("docker-compose.local.yml")
    for name, target in TARGETS.items():
        assert [(b["source"], b["target"], b["read_only"]) for b in _binds(services[name])] == [
            ("./corpus-status", target, True)
        ]
