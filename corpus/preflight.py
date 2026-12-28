"""One tiny real request to everything the refresh pays for later, before it pays (#143).

The build stage runs this first, after the free stages, so a quiet month (``no-change``) still spends nothing. Without
it a bad Voyage key or a missing BM25 file showed only in ``index``, after about 480 paid model calls.

A free look-up of the model would find a bad key but not an empty prepaid credit or a reached spend cap, so each check
asks for a real answer; together they cost less than one cent. They cannot tell how much credit is left: a credit that
runs out halfway still stops the run there.

Every check runs even when an earlier one failed, so one run names every problem. Only reason codes come out of here,
never an error's text (it could quote a key).
"""

from __future__ import annotations

from collections.abc import Callable

from app.config import get_settings
from corpus.budget import Budget, BudgetExceeded

# An upper estimate, not a limit: 1,000 output tokens (thinking included) at $0.50 per million, the price of both
# gpt-6-luna and claude-haiku-5-5 (28 Dec 2026). Charged before the request, like every model call.
USD_PER_CHECK = 0.0005
PROMPT = "Reply with the single word OK."
JUDGE_PROMPT = 'Return JSON: {"ok": true}'
JUDGE_SCHEMA = {
    "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False,
}


def _usable(key: str) -> bool:
    """False for an empty key, or one pasted with a space, a line break or a character no key has."""
    return bool(key) and key.isascii() and not any(c.isspace() for c in key)


def _check_models(budget: Budget, company: str, prefix: str, limit_codes: tuple[int, ...]) -> str | None:
    """One question to each of the company's models the refresh uses; the reason code of the first that fails."""
    from app.llm import key_for, status_code
    from corpus.categorise import model_call, with_retries

    s = get_settings()
    used = dict.fromkeys((s.categoriser_model, s.llm_model, s.llm_fallback_model, s.judge_model))
    for model in (m for m in used if m.startswith(prefix)):
        if not _usable(key_for(model, s)):
            return f"{company}-key-bad"
        call = model_call(model)

        def charged(prompt: str, call: Callable[[str], str] = call) -> str:
            budget.charge(model_calls=1, usd=USD_PER_CHECK)
            return call(prompt)

        try:
            with_retries(charged)(PROMPT)
        except BudgetExceeded:
            raise
        except Exception as error:  # noqa: BLE001 (only the code: the text may quote a key)
            code = status_code(error)
            if code in (401, 403):
                return f"{company}-key-bad"
            return f"{company}-credit-or-limit" if code in limit_codes else f"{company}-check-failed"
    return None


def check_openai(budget: Budget) -> str | None:
    """429, still there after the retries: no credit left, a spend limit reached, or a rate limit
    (https://developers.openai.com/api/docs/guides/error-codes)."""
    return _check_models(budget, "openai", "gpt-", (402, 429))


def check_claude(budget: Budget) -> str | None:
    """402: billing. 429: the monthly cap or a rate limit. 400: Anthropic answers so when a spend limit the founder
    set is reached, and this request has nothing else to refuse (https://platform.claude.com/docs/en/api/rate-limits)."""
    return _check_models(budget, "claude", "claude-", (400, 402, 429)) or _check_judge(budget)


def _check_judge(budget: Budget) -> str | None:
    """The judge once more, the way the scoring asks it: with a schema and an effort, which a plain request does not
    try. A 400 is then about the request itself, because the plain one just went through."""
    from app.llm import is_claude, status_code
    from corpus.categorise import with_retries
    from evaluations.instruments import eval_common

    model = get_settings().judge_model
    if not is_claude(model):
        return None  # check_model_names reports it

    def ask(prompt: str) -> str:
        charge = lambda: budget.charge(model_calls=1, usd=USD_PER_CHECK)  # noqa: E731
        return str(eval_common.call_judge_json(prompt, model, JUDGE_SCHEMA, max_retries=1, on_attempt=charge))

    try:
        with_retries(ask)(JUDGE_PROMPT)
    except BudgetExceeded:
        raise
    except Exception as error:  # noqa: BLE001 (only the code: the text may quote a key)
        return "claude-credit-or-limit" if status_code(error) in (402, 429) else "claude-check-failed"
    return None


def check_model_names(budget: Budget) -> str | None:
    """Every model must be of a company the code knows, and the judge a Claude model (``eval_common``)."""
    from app.llm import is_claude, is_openai

    s = get_settings()
    names = (s.categoriser_model, s.llm_model, s.llm_fallback_model, s.judge_model)
    known = all(is_openai(name) or is_claude(name) for name in names)
    return None if known and is_claude(s.judge_model) else "model-name-unknown"


def check_voyage(budget: Budget) -> str | None:
    """One embedding and one rerank, with the models the index and the scoring use."""
    from voyageai.error import AuthenticationError, RateLimitError

    from evaluations.instruments.eval_common import voyage_client

    s = get_settings()
    if not _usable(s.voyage_api_key):
        return "voyage-key-bad"
    try:
        client = voyage_client(s.voyage_api_key)
        embedded = client.embed(["OK"], model=s.voyage_embed_model, output_dimension=s.voyage_dimension)
        budget.charge(embed_tokens=int(embedded.total_tokens))
        client.rerank(query="OK", documents=["OK"], model=s.voyage_rerank_model)
    except AuthenticationError:
        return "voyage-key-bad"
    except RateLimitError:
        return "voyage-limit"
    return None


def check_bm25(budget: Budget) -> str | None:
    """Load the BM25 files from Hugging Face. ``index`` runs in the same process and uses the loaded copy."""
    from haystack_integrations.components.embedders.fastembed import FastembedSparseDocumentEmbedder

    FastembedSparseDocumentEmbedder(model=get_settings().sparse_model).warm_up()
    return None


def problems(budget: Budget) -> list[str]:
    """The reason codes of the checks that failed; empty when the refresh can start spending."""
    found = []
    for check, otherwise in (
        (check_model_names, "model-name-unknown"),
        (check_openai, "openai-check-failed"),
        (check_claude, "claude-check-failed"),
        (check_voyage, "voyage-check-failed"),
        (check_bm25, "bm25-files-failed"),
    ):
        try:
            code = check(budget)
        except BudgetExceeded:
            raise
        except Exception:  # noqa: BLE001 (only the code: the text may quote a key)
            code = otherwise
        if code:
            found.append(code)
    return found
