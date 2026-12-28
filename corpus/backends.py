"""``BackendPair``: the published backend and runner images, driven with the ``docker`` CLI, for evaluation.

One backend container per collection (the new index, and the previous snapshot restored as
``<collection>_prev``), so the two corpora are never scored by the same cached pipeline, plus one runner
container with ``--network none`` that both backends use over a shared socket volume (the production layout).

Secrets (Global Constraints). Model-written code only ever runs in the runner, which gets **no** secret: its
environment holds the sandbox limits and nothing else. A backend container's environment is built from an
explicit allowlist (``ALLOWED_ENV``), never copied from this process: the OpenAI, Anthropic, Voyage, Qdrant and Redis
keys it needs, the fixed evaluation switches, and nothing else, so no GitHub or R2 value can reach a
container. Secret values are passed as ``-e NAME`` and travel in the docker client's own environment, never on
the command line (where ``ps`` would show them).

The images are parameters (``sha-<7>`` of the workflow commit, or built locally from the branch commit for the
local run, ruling R5); the only dependency is the ``docker`` binary, run through an injectable function so
tests never need docker. Each backend's ``/health.index_settings`` must match the index stage's fingerprint in
the query-compatibility fields (``vector_names.QUERY_COMPAT_FIELDS``; provenance never blocks), with
``collection`` equal to the collection that backend was assigned.
"""

from __future__ import annotations

import os
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlparse, urlunparse

import requests

from app.components.vector_names import query_compat

BACKEND_PORT = 8000
SOCKET_DIR = "/run/fastpilot"
HEALTH_TIMEOUT_SECONDS = 10
POLL_SECONDS = 2
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
HOST_FROM_CONTAINER = "host.docker.internal"
# What the docker client itself needs to find the daemon; never a secret.
DOCKER_CLIENT_ENV = (
    "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
)

RUNNER_ENV = {
    "EXECUTOR_WALL_TIMEOUT_S": "15", "EXECUTOR_CPU_SECONDS": "10", "EXECUTOR_MEM_MB": "256", "RUNNER_SLOTS": "2",
    "RUNNER_QUEUE_WAIT_S": "8",
}
BACKEND_FIXED_ENV = {
    "EXECUTOR_MODE": "runner",
    "ALLOW_LOCAL_EXECUTOR": "false",
    "CHAT_RATE_PER_DAY": "0",
    "AGENT_RATE_PER_MIN": "0",
    "AGENT_RATE_PER_DAY": "0",
    "DOGFOOD_ENABLED": "false",
    "OPIK_API_KEY": "",
    "EXECUTOR_WALL_TIMEOUT_S": "15",
    "EXECUTOR_CPU_SECONDS": "10",
    "EXECUTOR_MEM_MB": "256",
}
# No Redis settings reach a backend: both would share one cache. Without Redis the semantic cache is a no-op and the
# conversation memory is in-process (both degrade, never crash), and run_rag sends use_cache false anyway.
SECRET_FROM_PROCESS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "VOYAGE_API_KEY")
MODEL_ENV = ("LLM_MODEL", "LLM_FALLBACK_MODEL", "VOYAGE_RERANK_MODEL")

Docker = Callable[[list[str], dict[str, str]], str]
Health = Callable[[str], dict]


class BackendMismatch(RuntimeError):
    """A backend is not ready, or reports settings other than the index stage's. Names fields, never values."""

    def __init__(self, message: str, fields: list[str] | None = None, kind: str = "fingerprint"):
        super().__init__(message)
        self.fields = fields or []
        self.kind = kind


def run_docker(args: list[str], env: dict[str, str]) -> str:  # pragma: no cover (the docker CLI; faked in tests)
    done = subprocess.run(["docker", *args], env=env, capture_output=True, text=True, check=True, timeout=300)
    return done.stdout


def http_health(url: str) -> dict:  # pragma: no cover (a real backend; faked in tests)
    response = requests.get(f"{url}/health", timeout=HEALTH_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def _container_view(url: str) -> str:
    """The Qdrant URL as the container sees it: the host's localhost is ``host.docker.internal`` there."""
    parts = urlparse(url)
    if (parts.hostname or "").lower() not in LOCAL_HOSTS:
        return url
    netloc = HOST_FROM_CONTAINER + (f":{parts.port}" if parts.port else "")
    return urlunparse(parts._replace(netloc=netloc))


class BackendPair:
    """A context manager: the runner starts on entry, each backend on its first ``url(which)``."""

    ALLOWED_ENV = frozenset(
        {
            *BACKEND_FIXED_ENV, *SECRET_FROM_PROCESS, *MODEL_ENV,
            "QDRANT_URL", "QDRANT_API_KEY", "QDRANT_COLLECTION",
        }
    )
    PORTS = {"new": 0, "prev": 1}
    SUFFIX = {"new": "", "prev": "_prev"}

    def __init__(
        self,
        *,
        backend_image: str,
        runner_image: str,
        fingerprint: dict[str, Any],
        qdrant_url: str,
        qdrant_api_key: str = "",
        environ: Mapping[str, str] | None = None,
        docker: Docker | None = None,
        health: Health | None = None,
        sleep: Callable[[float], None] = time.sleep,
        base_port: int = 18080,
        start_timeout_s: int = 180,
        models: Mapping[str, str] | None = None,
    ):
        # The models the backends must use (``LLM_MODEL`` and so on), so the recorded scores name what answered.
        self._models = {k: v for k, v in (models or {}).items() if k in MODEL_ENV}
        self.backend_image = backend_image
        self.runner_image = runner_image
        self.fingerprint = dict(fingerprint)
        self._qdrant_url = _container_view(qdrant_url)
        self._qdrant_key = qdrant_api_key
        self._environ = dict(os.environ if environ is None else environ)
        self._docker = docker or run_docker
        self._health = health or http_health
        self._sleep = sleep
        self._base_port = base_port
        self._timeout = start_timeout_s
        self._name = f"fp-eval-{uuid.uuid4().hex[:8]}"
        self._started: dict[str, str] = {}  # which -> url
        self._containers: list[str] = []
        self._volume = ""

    # --- naming ---

    def collection(self, which: str) -> str:
        return self.fingerprint["collection"] + self.SUFFIX[which]

    # --- docker ---

    def _client_env(self) -> dict[str, str]:
        return {name: self._environ[name] for name in DOCKER_CLIENT_ENV if name in self._environ}

    def _run(self, args: list[str], env: dict[str, str] | None = None) -> None:
        self._docker(args, self._client_env() if env is None else env)

    def _runner_args(self) -> list[str]:
        args = [
            "run", "-d", "--name", f"{self._name}-runner", "--network", "none", "--read-only", "--init",
            "--cap-drop", "ALL", "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "CHOWN",
            "--cap-add", "KILL", "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:size=64m,mode=1777",
            "--tmpfs", "/dev/shm:size=8m,mode=1777", "-v", f"{self._volume}:{SOCKET_DIR}", "--memory", "768m",
            "--pids-limit", "128",
        ]
        for name, value in RUNNER_ENV.items():
            args += ["-e", f"{name}={value}"]
        return [*args, self.runner_image]

    def _backend_env(self, which: str) -> tuple[list[str], dict[str, str]]:
        """``-e`` arguments and the docker client's environment (carrying the secret values) for one backend."""
        args: list[str] = []
        env = self._client_env()
        plain = {**BACKEND_FIXED_ENV, "QDRANT_URL": self._qdrant_url, "QDRANT_COLLECTION": self.collection(which)}
        for name, value in plain.items():
            args += ["-e", f"{name}={value}"]
        secrets = {name: self._environ[name] for name in SECRET_FROM_PROCESS if self._environ.get(name)}
        if self._qdrant_key:
            secrets["QDRANT_API_KEY"] = self._qdrant_key
        for name, value in secrets.items():
            args += ["-e", name]
            env[name] = value
        for name, value in self._models.items():
            args += ["-e", f"{name}={value}"]
        return args, env

    def __enter__(self) -> BackendPair:
        self._volume = f"{self._name}-sock"
        try:
            self._run(["volume", "create", self._volume])
            self._run(self._runner_args())
            self._containers.append(f"{self._name}-runner")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        for container in reversed(self._containers):
            self._swallow(["rm", "-f", container])
        if self._volume:
            self._swallow(["volume", "rm", "-f", self._volume])
        self._containers, self._started, self._volume = [], {}, ""

    def _swallow(self, args: list[str]) -> None:
        try:
            self._run(args)
        except Exception:  # noqa: BLE001 (cleanup must not hide the error that ended the block)
            pass

    # --- the backends ---

    def url(self, which: str) -> str:
        """The base URL of the backend for ``which`` (``new`` or ``prev``), started and checked on first use."""
        if which not in self.PORTS:
            raise ValueError(f"unknown backend {which!r}")
        if which not in self._started:
            port = self._base_port + self.PORTS[which]
            env_args, env = self._backend_env(which)
            name = f"{self._name}-{which}"
            args = [
                "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:{BACKEND_PORT}",
                "-v", f"{self._volume}:{SOCKET_DIR}",
                "--add-host", f"{HOST_FROM_CONTAINER}:host-gateway", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--memory", "1g", "--pids-limit", "256", *env_args,
                self.backend_image,
            ]
            self._run(args, env)
            self._containers.append(name)
            url = f"http://127.0.0.1:{port}"
            self._check(which, url)
            self._started[which] = url
        return self._started[which]

    def _check(self, which: str, url: str) -> None:
        waited = 0
        while True:
            try:
                reported = self._health(url)
                break
            except Exception:  # noqa: BLE001 (not up yet)
                if waited >= self._timeout:
                    raise BackendMismatch(f"the {which} backend is not ready", kind="not-ready") from None
                self._sleep(POLL_SECONDS)
                waited += POLL_SECONDS
        # Only the query-compatibility fields must match (provenance never blocks); ``collection`` must be the
        # collection this backend was assigned.
        got = query_compat(reported.get("index_settings") or {})
        want = query_compat({**self.fingerprint, "collection": self.collection(which)})
        differing = sorted(name for name in want if got[name] != want[name])
        if differing:
            raise BackendMismatch(f"the {which} backend's index settings differ in: {', '.join(differing)}", differing)
