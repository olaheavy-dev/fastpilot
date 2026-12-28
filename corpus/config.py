"""``RefreshConfig``: every number the monthly refresh uses, in one frozen record.

Each default is the value written in the plan's Global Constraints; a stage reads its limits from here and
never keeps its own copy. Model names and the collection come from ``app.config.Settings`` (one source for
index settings), not from this record. The spend limits come from measured runs; each says how.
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
    # 483 categoriser calls (453 + 30 re-asks) + 122 per scoring with one ask per question (72 RAG: 12 x 2 answer
    # calls + about 12 x 4 judge calls; about 50 Agent). With 3 asks (#109, 8 Dec 2026) a scoring is about
    # 3 x 72 + 50 = 266, so the worst case is 483 + 4 x 266 = 1,547; the limit leaves about 150 calls for judge
    # retries and golden-health's judge (about 1 call per judged question). Re-measure on the first Part 3 run.
    max_model_calls: int = 1700  # model calls (categoriser, answers, judge)
    # Planned worst case at the charged prices (measured 28 Dec 2026: gpt-6-luna answers, claude-haiku-5-5 judges).
    # One 3-ask scoring: 36 answers x $0.0013 + 144 judge calls x $0.001 + 10 Agent tasks x $0.0035 = $0.23.
    # Four scorings $0.90, 150 judge retries $0.15, 483 categoriser calls $0.10, golden-health $0.10 (1,000,000
    # characters) = $1.25. Not in it: answers or Agent tasks asked twice, and golden-health or categoriser retries.
    # A normal refresh (two scorings) costs about $0.50.
    # The limit is still the founder's choice from the Gemini prices (26 Dec 2026: "$16 (Recommended)", worst case
    # $15.26 then). It is now far above the need; max_model_calls stops a runaway run first. Lowering it is the
    # founder's decision.
    max_spend_usd: float = 16.00  # all model calls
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
    dip_rag_max: float = 0.03  # block if worse by more than this on the average of the two side-by-side runs (#109)
    dip_agent_tasks: int = 2  # block only if this many or more tasks fewer on both runs
    # Asks per golden question, averaged: the answers vary as much as the judge (49% judge, 51% answers, measured
    # 8 Dec 2026); three asks catch a real 0.05 drop about 87% of the time with rule C (founder: "Ask 3").
    rag_asks: int = 3
    # Asks scored at the same time (founder, 9 Dec 2026: "Faster scoring generally", #118); each ask makes the same
    # calls as alone. Re-check against the measured run's 429 retries and wall time.
    rag_workers: int = 4

    # --- Server health queries (written into every report.json) ---
    health_queries: tuple[HealthQuery, ...] = HEALTH_QUERIES
    health_top_k: int = 10

    # --- Retention ---
    keep_published: int = 3
    rolled_back_keep_days: int = 90
    stale_claim_days: int = 7
    failed_runs_keep_days: int = 30
