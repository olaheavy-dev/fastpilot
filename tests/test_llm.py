"""app/llm.py: the model's name picks the company, its key and its Haystack generator."""

from types import SimpleNamespace

import httpx
import pytest

from app import llm


def _settings(**keys):
    return SimpleNamespace(**{"anthropic_api_key": "", "openai_api_key": "", **keys})


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("claude-haiku-5-5", "ANTHROPIC_API_KEY"),
        ("gpt-6-luna", "OPENAI_API_KEY"),
        ("gpt-6.1-terra", "OPENAI_API_KEY"),
    ],
)
def test_the_model_name_picks_the_key(model, name):
    assert llm.key_name(model) == name


def test_a_model_uses_only_its_own_companys_key():
    settings = _settings(openai_api_key="o-key")
    assert llm.key_for("gpt-6-luna", settings) == "o-key"
    assert llm.key_for("claude-haiku-5-5", settings) == ""


def test_a_model_of_no_known_company_has_no_key_and_no_generator():
    """An old ``LLM_MODEL=gemini-...`` left in a settings file: the app starts, degraded, and says why."""
    assert llm.key_for("gemini-3.8-flash", _settings(openai_api_key="o", anthropic_api_key="a")) == ""
    assert "gemini-3.8-flash" in llm.key_name("gemini-3.8-flash")
    with pytest.raises(ValueError, match="gemini-3.8-flash"):
        llm.make_chat_generator("gemini-3.8-flash")


def test_a_gpt_model_gets_the_openai_generator(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    generator = llm.make_chat_generator("gpt-6-luna")
    assert type(generator).__name__ == "OpenAIChatGenerator"
    assert generator.model == "gpt-6-luna"
    # A visitor waits at most 60 to 120 s: no SDK retry, and a timeout that leaves the backup model time to answer.
    assert generator.max_retries == 0
    assert generator.timeout == 30.0


def test_a_claude_model_gets_the_anthropic_generator(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    generator = llm.make_chat_generator("claude-haiku-5-5")
    assert type(generator).__name__ == "AnthropicChatGenerator"
    assert generator.model == "claude-haiku-5-5"
    assert generator.client.max_retries == generator.async_client.max_retries == 0
    assert generator.client.timeout == generator.async_client.timeout == 30.0
    # Thinking counts towards max_tokens (the integration's default is 1,024), and Haiku 5.5 takes no sampling settings.
    assert generator.generation_kwargs["max_tokens"] == 16_000
    assert not {"temperature", "top_p", "top_k"} & set(generator.generation_kwargs)


@pytest.mark.parametrize("model", ["gpt-6-luna", "claude-haiku-5-5"])
def test_the_refresh_can_ask_for_more_time(monkeypatch, model):
    monkeypatch.setenv(llm.key_name(model), "key")
    assert llm.make_chat_generator(model, timeout=180.0).client.timeout == 180.0


def test_claude_settings_are_added_to_the_token_limit(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    generator = llm.make_chat_generator("claude-haiku-5-5", generation_kwargs={"output_config": {"effort": "low"}})
    assert generator.generation_kwargs == {"max_tokens": 16_000, "output_config": {"effort": "low"}}


# --- a reply that is not an answer -----------------------------------------------------------------------


def _result(text, finish_reason="stop"):
    return {"replies": [SimpleNamespace(text=text, meta={"finish_reason": finish_reason})]}


def test_the_replys_text_comes_back():
    assert llm.reply_text(_result("an answer")) == "an answer"


@pytest.mark.parametrize("text", ["", "  \n", None])
def test_an_empty_reply_is_a_failure(text):
    with pytest.raises(RuntimeError, match="empty"):
        llm.reply_text(_result(text))


def test_a_refusal_is_a_failure_even_with_some_text():
    """Claude's ``stop_reason: refusal`` arrives as ``content_filter`` (anthropic-haystack), like OpenAI's filter."""
    with pytest.raises(RuntimeError, match="declined"):
        llm.reply_text(_result("I started to", "content_filter"))


# --- errors, whichever company ---------------------------------------------------------------------------


def status_errors(code):
    import anthropic
    import httpx2
    import openai

    return [
        sdk.APIStatusError("m", response=http.Response(code, request=http.Request("POST", "https://x")), body=None)
        for sdk, http in ((openai, httpx), (anthropic, httpx2))
    ]


@pytest.mark.parametrize("error", status_errors(429))
def test_the_http_status_of_either_companys_error(error):
    assert llm.status_code(error) == 429
    assert not llm.is_connection_error(error)


def test_connection_failures_of_either_company():
    import anthropic
    import httpx2
    import openai

    assert llm.is_connection_error(openai.APITimeoutError(request=httpx.Request("POST", "https://x")))
    assert llm.is_connection_error(anthropic.APITimeoutError(request=httpx2.Request("POST", "https://x")))
    assert not llm.is_connection_error(ValueError("a bug")) and llm.status_code(ValueError("a bug")) is None


@pytest.mark.parametrize("model", ["gpt-6-luna", "claude-haiku-5-5"])
def test_a_request_really_leaves_for_each_company(monkeypatch, model):
    """The real integration and SDK, up to the network. anthropic-haystack 5.17 with the anthropic SDK 2.x fails before
    any request, on every message (28 Dec 2026), and a faked generator cannot show that."""
    from haystack.dataclasses import ChatMessage

    from tests.conftest import count_requests

    monkeypatch.setenv(llm.key_name(model), "key")
    sent = count_requests(monkeypatch, status=503)
    messages = [ChatMessage.from_system("s"), ChatMessage.from_user("u")]
    with pytest.raises(Exception) as caught:
        llm.make_chat_generator(model).run(messages=messages)
    assert llm.status_code(caught.value) == 503 and len(sent) == 1


def test_a_cut_off_reply_is_a_failure():
    """``max_tokens`` arrives as ``length``: half an answer must not be shown, kept or scored as a whole one."""
    with pytest.raises(llm.NoAnswer, match="cut off"):
        llm.reply_text(_result("The first half of", "length"))


def _claude_events(text, stop_reason):
    """One streamed Claude reply, as the API sends it (server-sent events)."""
    import json

    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": usage}
    events = [{"type": "message_start", "message": message}]
    if text:
        events += [
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
        ]
    events += [
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": usage},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


@pytest.mark.parametrize(
    ("text", "stop_reason", "failure"),
    [
        ("an answer", "end_turn", None),
        ("", "refusal", "declined"),
        ("I started to", "refusal", "declined"),
        ("The first half of", "max_tokens", "cut off"),
    ],
)
def test_a_streamed_claude_reply_through_the_real_integration(monkeypatch, text, stop_reason, failure):
    import httpx2
    from haystack.dataclasses import ChatMessage

    def handle(self, request):
        body = _claude_events(text, stop_reason)
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle)
    seen = []
    result = llm.make_chat_generator("claude-haiku-5-5").run(
        messages=[ChatMessage.from_user("u")], streaming_callback=lambda chunk: seen.append(chunk.content)
    )
    assert "".join(seen) == text
    if failure is None:
        assert llm.reply_text(result) == text
    else:
        with pytest.raises(llm.NoAnswer, match=failure):
            llm.reply_text(result)
