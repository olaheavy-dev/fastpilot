"""``RefreshConfig``: every number the monthly refresh uses, in one frozen record.

Each default is the value written in the plan's Global Constraints; a stage reads its limits from here and
never keeps its own copy. Model names and the collection come from ``app.config.Settings`` (one source for
index settings), not from this record. The spend-limit defaults are placeholders until Task 2.6 Step 5
measures a real run and sets them to twice the measured figures.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Shared with corpus.store (one source): the private bucket and the bootstrap version retention never deletes.
BUCKET = "fastpilot-corpus"
BOOTSTRAP_TAG = "corpus-2026-05-14"


@dataclass(frozen=True)
class HealthQuery:
    """A fixed question the server asks after installing a version; ``file_path`` must be in the top 10."""

    question: str
    file_path: str


HEALTH_QUERIES: tuple[HealthQuery, ...] = (
    HealthQuery(
        "How do I create a first FastAPI application and run it?",
        "official_docs::tutorial/first-steps/index.md",
    ),
    HealthQuery(
        "How do I use OAuth2 with JWT tokens and password hashing in FastAPI?",
        "official_docs::tutorial/security/oauth2-jwt/index.md",
    ),
    HealthQuery(
        "How do I accept WebSocket connections in FastAPI?",
        "official_docs::advanced/websockets/index.md",
    ),
)


@dataclass(frozen=True)
class RefreshConfig:
    work_dir: Path
    run_id: str

    # --- Storage (private Cloudflare R2) ---
    bucket: str = BUCKET
    bootstrap_tag: str = BOOTSTRAP_TAG  # never deleted by retention, locked in R2 (Task 4.2)

    # --- Spend limits: crossing any one fails the run as "budget" ---
    # Limits from the measured cold run of 7 Dec 2026 (founder: "Worst case + one retry"):
    # 483 categoriser calls (453 + 30 re-asks) + 122 per scoring; worst case 483 + 4 x 122 = 971.
    # 122 assumes no judge retries and excludes golden-health's judge (about 1 call per judged question); retries
    # are now charged per request, so the headroom is about 29 calls. Re-measure on the first Part 3 run.
    max_model_calls: int = 1000  # Gemini calls (categoriser, answers, judge)
    max_spend_usd: float = 5.00  # Gemini
    # One index pass is 1,926,351 Voyage tokens. An index retry counts the earlier pass (R8 carry-forward), so
    # two passes are about 3.85M.
    max_embed_tokens: int = 4_500_000  # Voyage

    # --- Thread targets ---
    issues_all_time: int = 100
    issues_recent: int = 100
    discussions_all_time: int = 50
    discussions_recent: int = 50
    recent_window_days: int = 365

    # --- Change threshold (check-changes) ---
    min_docs_changed: int = 5
    min_threads_entered: int = 20
    max_days_since_last: int = 90

    # --- Validate bounds ---
    docs_tolerance: float = 0.15
    template_min_files: int = 40
    issues_expected: int = 200
    discussions_expected: int = 100
    threads_tolerance: float = 0.10
    chunk_tolerance: float = 0.25
    max_chunks: int = 6000
    max_snapshot_mb: int = 200
    general_max_share: float = 0.06  # founder, 7 Dec 2026: "Raise the cap to 6%"
    category_shift_max: float = 0.20  # relative change of each category's share

    # --- Docs mirror caps ---
    max_page_mb: int = 2
    max_site_mb: int = 200

    # --- Golden health and the gate ---
    golden_total: int = 12
    golden_valid_min: int = 10
    # Founder, 7 Dec 2026: "Floor 0.80, issue for noise (Recommended)". May's corpus under the same judge scored
    # 0.906 (24 Nov), 0.900 (5 Dec) and 0.853 (7 Dec): the old 0.90 floor sat inside that noise. See issue #109.
    min_faithfulness: float = 0.80
    min_coverage: float = 0.90
    min_agent_success: float = 0.80
    dip_rag_max: float = 0.03  # block only if worse by more than this on both side-by-side runs
    dip_agent_tasks: int = 2  # block only if this many or more tasks fewer on both runs

    # --- Server health queries (written into every report.json) ---
    health_queries: tuple[HealthQuery, ...] = HEALTH_QUERIES
    health_top_k: int = 10

    # --- Retention ---
    keep_published: int = 3
    rolled_back_keep_days: int = 90
    stale_claim_days: int = 7
    failed_runs_keep_days: int = 30
