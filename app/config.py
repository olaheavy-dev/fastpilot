"""Application settings (pydantic-settings).

Reads from environment variables (Railway injects these in production) with a
fallback to a local ``.env`` for development. All secret fields default to ``""``
so the app *imports* cleanly without credentials — CI stays hermetic, and the
verify scripts (``scripts/01_verify_environment.py``) are what assert real keys
are present before anything talks to a live service.

Env var names are UPPERCASE (e.g. ``QDRANT_URL``); pydantic maps them to the
lowercase fields below because ``case_sensitive=False``.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

# app/config.py -> app -> repo root
_APP_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _APP_DIR.parent

# The repo-root .env carries the dev keys (Qdrant/OpenAI/Anthropic/Voyage…). Optional —
# a missing file is ignored and os.environ wins (Railway sets vars directly).
_ENV_FILES = (_REPO_ROOT / ".env",)


class Settings(BaseSettings):
    # --- Application ---
    app_name: str = "FastPilot"
    debug: bool = False
    cors_origins: str = "*"  # comma-separated; Phase 1 narrows to the frontend origin
    playground_enabled: bool = True  # D11 kill switch
    agent_enabled: bool = True  # kill switch for the Agent (it runs generated code too)
    dogfood_enabled: bool = True  # write the real-usage log (plan §11.2); off in tests

    # --- Qdrant Cloud (D1) ---
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_collection: str = "rag_accelerator_capstone_final"
    # Written by the server's index updater (read-only bind mount); /health reports the tag and time from it.
    corpus_status_path: str = "/run/fastpilot/corpus/status.json"

    # --- LLM: the model's name picks the company (app/llm.py): gpt-… is OpenAI, claude-… Anthropic (D5/D8) ---
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    # Founder, 28 Dec 2026: "Luna, with fuller answers" and "Claude as the backup". Two companies on purpose: one
    # company's empty credit or outage does not stop the answers. The router and the query rewriter use the main
    # model only and degrade instead (#31).
    llm_model: str = "gpt-6-luna"
    llm_fallback_model: str = "claude-haiku-5-5"
    # The corpus refresh asks this model to file each GitHub thread under one category (founder, 5 Dec 2026:
    # "AI categorises threads"). A small model is enough for a one-word answer.
    categoriser_model: str = "gpt-6-luna"
    # The model that judges answers in the evaluation (faithfulness, completeness). It is a setting so a
    # score always records which judge produced it (`JUDGE_MODEL`). Founder, 28 Dec 2026: "use claude as judge",
    # so the judge is not the company that writes the answers. It must be a Claude model (eval_common).
    judge_model: str = "claude-haiku-5-5"

    # --- Retrieval models (D1) ---
    voyage_api_key: str = ""
    voyage_embed_model: str = "voyage-4-lite"
    voyage_dimension: int = 2048
    voyage_rerank_model: str = "rerank-2.5"
    sparse_model: str = "Qdrant/bm25"
    dense_prefetch: int = 100
    sparse_prefetch: int = 100
    rerank_input: int = 50  # RRF output handed to the reranker
    rerank_top_k: int = 10  # final contexts to the LLM
    # Retrieval-confidence guard (a latency-free slice of CRAG's "know when retrieval is weak"):
    # if the best reranked chunk scores below this floor, flag low_confidence so the UI can warn
    # the answer may be outside the FastAPI corpus. Conservative — in-domain top scores run ~0.5–0.85.
    retrieval_confidence_min: float = 0.3

    # --- Redis Cloud (D4): memory + semantic cache ---
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str = ""
    redis_username: str = "default"
    redis_ssl: bool = True  # Redis Cloud public TLS endpoint; false for local redis-test

    # --- Semantic cache ---
    cache_distance_threshold: float = 0.16  # Phase-4 calibrated (10_cache_threshold_experiment): safety-optimal
    # — 4/6 paraphrases hit, 0/6 near-misses (margin 0.068 below the closest near-miss). The bands overlap,
    # so AC4.2's strict 100%/0% is unachievable; we pick for zero wrong-answer serving. Was 0.06 (too tight).
    cache_ttl: int = 86_400  # 24h

    # --- Conversation memory ---
    conversation_window_size: int = 10
    conversation_session_ttl: int = 86_400

    # --- Code executor / Playground (D6/D11) ---
    executor_wall_timeout_s: int = 15
    executor_cpu_seconds: int = 10
    executor_mem_mb: int = 512
    executor_mode: Literal["local", "runner"] = "local"  # in-process subprocess or sidecar
    runner_socket: str = "/run/fastpilot/runner.sock"
    runner_max_in_flight: int = 3  # runner slots + 1: more calls than this get "busy" at once
    # Fail closed: with mode "local" and this False, the Playground and Agent are switched off.
    allow_local_executor: bool = True
    playground_max_code_bytes: int = 10_240  # 10KB
    agent_budget_s: int = 90  # total wall budget for an agent run before honest-failure

    # --- Rate limits per visitor address (issue #12); 0 switches a limit off ---
    # Shared secret the frontend sends with the visitor's address. Empty: the forwarded
    # address is ignored and every visitor counts as the frontend's own address.
    frontend_proxy_key: str = ""
    chat_rate_per_day: int = 15
    agent_rate_per_min: int = 2
    agent_rate_per_day: int = 5
    playground_rate_per_min: int = 3  # /execute and /fix share these two
    playground_rate_per_day: int = 30

    # --- Opik observability (D8) ---
    opik_api_key: str = ""
    opik_workspace: str = "default"
    opik_project_name: str = "fastpilot"

    # --- Logging ---
    log_level: str = "INFO"

    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings.

    Also loads the ``.env`` files into ``os.environ`` (without overriding values
    already set — Railway wins). Pydantic reading ``env_file`` does *not* populate
    ``os.environ``, but the Haystack components (Voyage/FastEmbed/OpenAI/Anthropic generators,
    ``voyageai.Client()``) read their keys straight from ``os.environ`` — so we
    mirror the keys there, exactly as the week-3/week-4 cloud scripts do.
    """
    for env_file in _ENV_FILES:
        if env_file.exists():
            load_dotenv(env_file, override=False)
    # Opik's connection monitor pings `is-alive/ping` every 10 s per client, traffic or not; with
    # two clients (ours and @track's) that was about 15,850 pings a day (#62). After any failed
    # send or ping, Opik holds every trace locally until the next successful ping, and loses them
    # if the backend stops first; 60 s keeps that wait to a minute at about 2,880 pings a day
    # (founder, 26 Nov 2026: "Every 60 seconds (Recommended)"). Set here, after the .env files,
    # so a value there or in the environment wins; Opik reads it when a client is created, which
    # is after configure_opik() at start-up.
    os.environ.setdefault("OPIK_CONNECTION_MONITOR_PING_INTERVAL", "60")
    return Settings()
