"""Which company answers: the model's name picks the provider, its key and its Haystack chat generator.

``gpt-…`` models are OpenAI's and ``claude-…`` models are Anthropic's; no other name is known. So ``LLM_MODEL`` and
``LLM_FALLBACK_MODEL`` alone switch company, and the two differ on purpose: a backup from another company keeps
answering when one company's credit runs out (26 Dec 2026, #161). The integrations are imported lazily, like the rest
of the pipeline.
"""

from __future__ import annotations

from typing import Any

# The page gives up after 60 to 120 s, so the backup model must get its turn well before that. No SDK retry (it would
# also obey a Retry-After of up to a minute), and 30 s of silence is a failure: the slowest of 188 Luna calls took 16 s.
MAX_RETRIES = 0
TIMEOUT_SECONDS = 30.0
# Claude's own thinking counts towards this limit, and the integration's default (1,024) would cut answers off. Far
# above any real answer, and below the point where the SDK insists on streaming.
# https://platform.claude.com/docs/en/models/haiku-5-5/migration-guide
CLAUDE_MAX_TOKENS = 16_000

_KEYS = {"gpt-": "OPENAI_API_KEY", "claude-": "ANTHROPIC_API_KEY"}


def is_openai(model: str) -> bool:
    return model.startswith("gpt-")


def is_claude(model: str) -> bool:
    return model.startswith("claude-")


def key_name(model: str) -> str:
    """The environment variable that holds the key for ``model``; for an unknown name, what is wrong instead."""
    found = (name for prefix, name in _KEYS.items() if model.startswith(prefix))
    return next(found, f"a gpt-... or claude-... model name (not {model!r})")


def key_for(model: str, settings: Any) -> str:
    """The key for ``model`` from the settings; empty when it is not set or the model is of no known company."""
    return getattr(settings, key_name(model).lower(), "")


def make_chat_generator(
    model: str, *, timeout: float = TIMEOUT_SECONDS, generation_kwargs: dict[str, Any] | None = None
) -> Any:
    """A Haystack chat generator for ``model``: one ``run`` is one request. It reads its key from the environment."""
    options = {"model": model, "max_retries": MAX_RETRIES, "timeout": timeout}
    if is_openai(model):
        from haystack.components.generators.chat import OpenAIChatGenerator

        return OpenAIChatGenerator(**options, generation_kwargs=generation_kwargs)
    if is_claude(model):
        from haystack_integrations.components.generators.anthropic import AnthropicChatGenerator

        # No temperature, top_p or top_k: Haiku 5.5 refuses them.
        return AnthropicChatGenerator(
            **options, generation_kwargs={"max_tokens": CLAUDE_MAX_TOKENS, **(generation_kwargs or {})}
        )
    raise ValueError(f"no company is known for the model {model!r}: use a gpt-... or claude-... name")


class NoAnswer(RuntimeError):
    """The model replied, but not with a whole answer: declined, cut off or empty."""


def reply_text(result: dict[str, Any]) -> str:
    """The reply's text. A declined, cut-off or empty reply is a failure, not an answer.

    The first two are a normal HTTP 200 and may hold the start of an answer. Both integrations report a refusal
    as ``content_filter`` and a reached token limit as ``length`` (https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons).
    """
    reply = result["replies"][0]
    finish_reason = (getattr(reply, "meta", None) or {}).get("finish_reason")
    if finish_reason == "content_filter":
        raise NoAnswer("the model declined to answer")
    if finish_reason == "length":
        raise NoAnswer("the model's answer was cut off")
    if not (reply.text or "").strip():
        raise NoAnswer("the model returned an empty answer")
    return reply.text


def status_code(error: BaseException) -> int | None:
    """The HTTP status of either company's API error, or ``None``."""
    code = getattr(error, "status_code", None)
    return code if isinstance(code, int) else None


def is_connection_error(error: BaseException) -> bool:
    """True when either company's SDK got no answer: a dropped connection or a timeout."""
    import anthropic
    import openai

    return isinstance(error, (openai.APIConnectionError, anthropic.APIConnectionError))
