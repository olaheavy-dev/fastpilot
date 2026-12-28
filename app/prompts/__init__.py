"""Centralized prompt management — re-exports templates + Opik registry."""

from app.prompts.registry import fetch_prompt, register_prompts
from app.prompts.templates import (
    AGENT_CODE_PROMPT,
    AGENT_EXPLAIN_PROMPT,
    AGENT_FIX_PROMPT,
    AGENT_PLAN_PROMPT,
    CLASSIFICATION_PROMPT,
    DEFAULT_QUERY_TYPE,
    OPENAI_ANSWER_NOTE,
    QUERY_TYPES,
    REWRITE_SYSTEM_PROMPT,
    TEMPLATES,
)

__all__ = [
    "TEMPLATES",
    "QUERY_TYPES",
    "DEFAULT_QUERY_TYPE",
    "CLASSIFICATION_PROMPT",
    "OPENAI_ANSWER_NOTE",
    "REWRITE_SYSTEM_PROMPT",
    "AGENT_PLAN_PROMPT",
    "AGENT_CODE_PROMPT",
    "AGENT_FIX_PROMPT",
    "AGENT_EXPLAIN_PROMPT",
    "register_prompts",
    "fetch_prompt",
]
