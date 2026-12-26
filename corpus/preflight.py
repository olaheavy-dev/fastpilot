"""One tiny real request to everything the refresh pays for later, before it pays (#143).

The build stage runs this first, after the free stages, so a quiet month (``no-change``) still spends nothing. Without
it a bad Voyage key or a missing BM25 file showed only in ``index``, after about 480 paid Gemini calls.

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

# An upper estimate, not a limit: about 650 output tokens (thinking included) of gemini-3.8-flash at $7.50 per million.
# Charged before the request, like every Gemini call.
USD_PER_CHECK = 0.005
PROMPT = "Reply with the single word OK."


def _usable(key: str) -> bool:
    """False for an empty key, or one pasted with a space, a line break or a character no key has."""
    return bool(key) and key.isascii() and not any(c.isspace() for c in key)


def check_gemini(budget: Budget) -> str | None:
    """One question to each Gemini model the refresh uses; the reason code of the first that does not answer."""
    from google.genai import errors

    from corpus.categorise import gemini_call, with_retries

    s = get_settings()
    if not _usable(s.google_api_key):
        return "gemini-key-bad"
    for model in dict.fromkeys((s.categoriser_model, s.llm_model, s.llm_fallback_model, s.judge_model)):
        call = gemini_call(model)

        def charged(prompt: str, call: Callable[[str], str] = call) -> str:
            budget.charge(model_calls=1, usd=USD_PER_CHECK)
            return call(prompt)

        try:
            with_retries(charged)(PROMPT)
        except errors.APIError as error:
            # Google answers a key that is not valid with a 400 and this reason; other 400s are not about the key.
            if error.code in (401, 403) or (error.code == 400 and "API_KEY_INVALID" in str(error.details)):
                return "gemini-key-bad"
            # 402: the prepaid credit is used up. 429, still there after the retries: the monthly cap or a rate limit.
            return "gemini-credit-or-limit" if error.code in (402, 429) else "gemini-check-failed"
    return None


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
        (check_gemini, "gemini-check-failed"),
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
