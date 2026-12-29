"""Shared helpers for the evaluation instruments.

Environment set-up, readers for question and context records, a sentence splitter, thin wrappers around the
Voyage reranker, and the judge call: Claude with structured outputs, retried and repaired.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_RESULTS_DIR = REPO_ROOT / "evaluations" / "eval_results"


def load_environment(*, require: list[str] | None = None) -> None:
    """Load ``.env`` and check the required keys are set."""
    try:
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env")
    except ModuleNotFoundError:
        pass
    missing = [k for k in (require or []) if not os.getenv(k)]
    if missing:
        raise SystemExit(f"Missing required environment variable(s): {', '.join(missing)}")


def question_text(record: dict[str, Any]) -> str:
    return record.get("user_input") or record.get("question", "")


def context_strings(contexts: list[Any]) -> list[str]:
    """Normalise a contexts list (dicts or plain strings) to content strings."""
    if not contexts:
        return []
    if isinstance(contexts[0], dict):
        return [c.get("content", "") for c in contexts]
    return list(contexts)


_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`])")


def split_sentences(text: str) -> list[str]:
    """Deterministic sentence splitter (no nltk dependency).

    Fenced code blocks are kept whole (one unit) so attribution treats a code example as a single claim
    rather than shredding it line by line. Prose is split on sentence punctuation followed by whitespace and
    a capital or backtick; list items and headings are split on newlines. Fragments shorter than 15
    characters (bullets, stray punctuation) are dropped.
    """
    if not text:
        return []
    units: list[str] = []
    last = 0
    for m in _FENCE_RE.finditer(text):
        units.extend(_split_prose(text[last : m.start()]))
        units.append(m.group(0).strip())
        last = m.end()
    units.extend(_split_prose(text[last:]))
    return [u for u in (s.strip() for s in units) if len(u) >= 15]


def _split_prose(prose: str) -> list[str]:
    out: list[str] = []
    for line in prose.split("\n"):
        line = line.strip()
        if not line:
            continue
        out.extend(_SENT_RE.split(line))
    return out


# -- Voyage reranker ---------------------------------------------------------
# Total tries per Voyage request. voyageai 0.6.0 passes ``max_retries`` to ``stop_after_attempt``, so it counts
# attempts, not retries. It retries a 429, a 502/503/504 or a timeout (not a 500 or a connection error), waiting
# 31 to 35 s in all between attempts (backoff 1, 2, 4, 8, 16 s plus jitter). Without it one brief 503 during
# coverage scoring failed the whole evaluate stage (#121).
VOYAGE_ATTEMPTS = 6
# Seconds per request. A timeout is retried, so the library's 600 s default would let one hung rerank hold the
# stage about an hour; a coverage rerank normally answers in a second or two. Worst case per call: about 3.5 min.
VOYAGE_TIMEOUT_S = 30


def voyage_client(api_key: str | None = None):
    import voyageai

    key = api_key or os.getenv("VOYAGE_API_KEY")
    return voyageai.Client(api_key=key, max_retries=VOYAGE_ATTEMPTS, timeout=VOYAGE_TIMEOUT_S)


def rerank_scores(client, query: str, documents: list[str], model: str = "rerank-2.5") -> list[float]:
    """Return Voyage relevance scores in the original document order."""
    if not documents:
        return []
    reranking = client.rerank(query=query, documents=documents, model=model, top_k=None)
    scores = [0.0] * len(documents)
    for res in reranking.results:
        scores[res.index] = float(res.relevance_score)
    return scores


def best_match_score(client, query: str, documents: list[str], model: str = "rerank-2.5") -> tuple[float, int]:
    """Best (score, index) of any document for the query; ``(0.0, -1)`` if none."""
    if not documents:
        return 0.0, -1
    reranking = client.rerank(query=query, documents=documents, model=model, top_k=1)
    if reranking.results:
        r = reranking.results[0]
        return float(r.relevance_score), int(r.index)
    return 0.0, -1


# -- JSON repair --------------------------------------------------------------
def repair_json(text: str) -> str:
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    start = text.find("{")
    if start > 0:
        text = text[start:]
    end = text.rfind("}")
    if end >= 0 and end < len(text) - 1:
        text = text[: end + 1]
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    return text


def _parse_json(text: str) -> dict[str, Any]:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(repair_json(text))


# -- The judge (Claude, structured outputs) -----------------------------------
JUDGE_TIMEOUT_SECONDS = 180.0  # without it a stalled request would wait for ever and never be asked again
JUDGE_EFFORT = "medium"  # the setting the judge was tested with (28 Dec 2026)
LIMITED_WAIT_SECONDS = 30.0


def call_judge_json(
    prompt: str,
    model: str,
    schema: dict[str, Any],
    max_retries: int = 4,
    on_attempt: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Ask the judge once and return its JSON, which follows ``schema`` (a JSON Schema for an object).

    Structured outputs make the reply match the schema, so broken JSON is rare: 0 of 288 calls against 8 of 290
    without them (https://platform.claude.com/docs/en/build-with-claude/structured-outputs). A cut-off reply, a
    refusal or an API error is asked again, up to ``max_retries`` requests in all.

    ``on_attempt`` runs before every request, retries included (the refresh charges its budget there, so a
    retry is counted like any other call). An exception it raises stops at once: no request, no retry. The
    generator is built without SDK retries, so each attempt here is exactly one request.
    """
    from haystack.dataclasses import ChatMessage

    from app.llm import is_claude, make_chat_generator, reply_text, status_code

    if not is_claude(model):
        raise ValueError(f"the judge must be a Claude model, not {model!r}")
    output = {"effort": JUDGE_EFFORT, "format": {"type": "json_schema", "schema": schema}}
    generator = make_chat_generator(model, timeout=JUDGE_TIMEOUT_SECONDS, generation_kwargs={"output_config": output})

    for attempt in range(max_retries):
        if on_attempt is not None:
            on_attempt()  # outside the try: a budget stop is never mistaken for a retryable error
        try:
            return _parse_json(reply_text(generator.run(messages=[ChatMessage.from_user(prompt)])))
        except Exception as exc:  # noqa: BLE001
            if attempt == max_retries - 1:
                raise
            limited = status_code(exc) in (429, 529)  # a rate limit or an overload: give it time to pass
            wait = LIMITED_WAIT_SECONDS if limited else 2 if isinstance(exc, json.JSONDecodeError) else 5
            # The type only: the refresh runs in a public log, and a provider's message may quote what was sent.
            print(f"    [judge] error ({type(exc).__name__}), retry {attempt + 1}/{max_retries} in {wait:.0f}s")
            time.sleep(wait)
    raise RuntimeError("unreachable")


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"[ok] wrote {path}")
