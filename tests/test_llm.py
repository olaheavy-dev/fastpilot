"""app/llm.py: the model's name picks the company, its key and its Haystack generator."""

from types import SimpleNamespace

import pytest

from app import llm


def _settings(**keys):
    return SimpleNamespace(**{"google_api_key": "", "openai_api_key": "", **keys})


@pytest.mark.parametrize(
    ("model", "name"),
    [("gemini-3.8-flash", "GOOGLE_API_KEY"), ("gpt-6-luna", "OPENAI_API_KEY"), ("gpt-6.1-terra", "OPENAI_API_KEY")],
)
def test_the_model_name_picks_the_key(model, name):
    assert llm.key_name(model) == name


def test_a_model_uses_only_its_own_companys_key():
    settings = _settings(openai_api_key="o-key")
    assert llm.key_for("gpt-6-luna", settings) == "o-key"
    assert llm.key_for("gemini-3.8-flash", settings) == ""


def test_a_gpt_model_gets_the_openai_generator(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    generator = llm.make_chat_generator("gpt-6-luna")
    assert type(generator).__name__ == "OpenAIChatGenerator"
    assert generator.model == "gpt-6-luna"
    # A visitor waits at most 60 to 120 s: no SDK retry, and a timeout that leaves the backup model time to answer.
    assert generator.max_retries == 0
    assert generator.timeout == 30.0


def test_a_gemini_model_gets_the_google_generator(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
    generator = llm.make_chat_generator("gemini-3.8-flash")
    assert type(generator).__name__ == "GoogleGenAIChatGenerator"
