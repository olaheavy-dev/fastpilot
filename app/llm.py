"""Which company answers: the model's name picks the provider, its key and its Haystack chat generator.

``gpt-…`` models are OpenAI's; every other name is Google's. So ``LLM_MODEL`` and ``LLM_FALLBACK_MODEL`` alone
switch company, and the two may differ: a backup from another company keeps answering when one company's credit
runs out (26 Dec 2026, #161). The integrations are imported lazily, like the rest of the pipeline.
"""

from __future__ import annotations

from typing import Any

# The SDK's own retries would hold a visitor for a long time before our backup model is tried.
OPENAI_MAX_RETRIES = 1
OPENAI_TIMEOUT_SECONDS = 60.0


def _is_openai(model: str) -> bool:
    return model.startswith("gpt-")


def key_name(model: str) -> str:
    """The environment variable that holds the key for ``model``."""
    return "OPENAI_API_KEY" if _is_openai(model) else "GOOGLE_API_KEY"


def key_for(model: str, settings: Any) -> str:
    """The key for ``model`` from the settings; empty when it is not set."""
    return getattr(settings, key_name(model).lower())


def make_chat_generator(model: str) -> Any:
    """A Haystack chat generator for ``model``. It reads its key from the environment."""
    if _is_openai(model):
        from haystack.components.generators.chat import OpenAIChatGenerator

        return OpenAIChatGenerator(model=model, max_retries=OPENAI_MAX_RETRIES, timeout=OPENAI_TIMEOUT_SECONDS)
    from haystack_integrations.components.generators.google_genai import GoogleGenAIChatGenerator

    return GoogleGenAIChatGenerator(model=model)
