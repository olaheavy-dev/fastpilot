"""Streamlit AppTest smoke (plan §6).

Drives the real ``app.py`` with ``api_client`` monkeypatched — no backend, no network.
AppTest executes the Python, not a browser, so CSS/responsiveness stays on the manual
device checklist (we say so rather than pretend it's covered). Skipped if Streamlit
isn't installed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

_APP = str(Path(__file__).resolve().parent.parent / "frontend" / "app.py")


def _streamed(prompt, session_id, use_cache):
    """A canned SSE stream standing in for api_client.stream_query."""
    yield "session", {"session_id": "sess_test"}
    yield "cache_status", {"cache_hit": False}
    yield "classification", {"category": "HOW_TO"}
    yield (
        "context",
        {
            "rank": 1,
            "content": "OAuth2PasswordBearer ...",
            "metadata": {"file_path": "docs/security.md", "category": "docs"},
        },
    )
    yield "token", {"token": "To add JWT auth, use OAuth2PasswordBearer [1]."}
    yield "done", {"msg_id": "msg_1", "latency_ms": 1200.0, "query_type": "HOW_TO", "cache_hit": False}


@pytest.fixture
def at(monkeypatch):
    import api_client

    monkeypatch.setattr(api_client, "stream_query", _streamed)
    monkeypatch.setattr(api_client, "send_feedback", lambda *a, **k: True)
    return AppTest.from_file(_APP, default_timeout=30)


def test_welcome_renders_chips(at):
    at.run()
    assert not at.exception
    labels = [b.label for b in at.button]
    assert any("Add JWT auth" in lbl for lbl in labels)
    assert any("Write & run" in lbl for lbl in labels)


def test_chat_page_shows_the_opik_privacy_note(at):
    """Founder, 23 Nov 2026: Opik on for the public site, with a short privacy note under the Chat box."""
    at.run()
    text = " ".join(m.value for m in at.markdown)
    assert "Questions and answers are recorded with Opik to improve FastPilot." in text
    assert "Answers are AI-generated from the FastAPI corpus and may contain errors." in text  # unchanged
    # Founder, 28 Dec 2026 (#161): "General wording", the company is not named.
    assert "Questions are sent to an AI model provider to write the answer." in text


def test_sending_query_appends_user_and_assistant(at):
    at.run()
    at.chat_input[0].set_value("How do I add JWT auth?").run()
    roles = [m["role"] for m in at.session_state["messages"]]
    assert roles == ["user", "assistant"]
    assert "OAuth2PasswordBearer" in at.session_state["messages"][1]["content"]
    assert at.session_state["messages"][1]["metadata"]["query_type"] == "HOW_TO"


def _streamed_followup(prompt, session_id, use_cache):
    """A follow-up turn: the backend rewrote the query, so a `rewrite` event carries the
    standalone and `done` echoes it in metadata."""
    standalone = "Can a query parameter with a default value be an integer?"
    yield "session", {"session_id": "sess_test"}
    yield "rewrite", {"original": prompt, "standalone": standalone}
    yield "cache_status", {"cache_hit": False}
    yield "classification", {"category": "FACTUAL"}
    yield "token", {"token": "Yes — annotate the parameter as `int` [1]."}
    yield "done", {"msg_id": "m", "latency_ms": 900.0, "query_type": "FACTUAL", "standalone_query": standalone}


def test_rewrite_caption_shows_standalone_query(monkeypatch):
    """A follow-up shows the '↻ searched as: <standalone>' caption (the rewrite text)."""
    import api_client

    monkeypatch.setattr(api_client, "stream_query", _streamed_followup)
    monkeypatch.setattr(api_client, "send_feedback", lambda *a, **k: True)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.run()
    at.chat_input[0].set_value("can it be an integer?").run()
    msg = at.session_state["messages"][1]
    assert msg["metadata"]["standalone_query"] == "Can a query parameter with a default value be an integer?"
    assert any("searched as" in str(m.value) and "integer" in str(m.value) for m in at.markdown)


def _streamed_followup_with_sources(prompt, session_id, use_cache):
    """A follow-up that also retrieves sources, so the 'searched as' note and the
    Sources expander render together (the note sits just above the sources)."""
    standalone = "Can a query parameter with a default value be an integer?"
    yield "session", {"session_id": "s"}
    yield "rewrite", {"original": prompt, "standalone": standalone}
    yield "cache_status", {"cache_hit": False}
    yield "classification", {"category": "FACTUAL"}
    meta = {"title": "Tutorial › Query Params", "url": "https://fastapi.tiangolo.com/tutorial/query-params/"}
    yield "context", {"rank": 1, "score": 0.9, "content": "...", "metadata": meta}
    yield "token", {"token": "Yes [1]."}
    yield "done", {"msg_id": "m", "latency_ms": 900.0, "query_type": "FACTUAL"}


def test_rewrite_note_renders_above_sources(monkeypatch):
    """The 'searched as' caption and the Sources expander both render; the caption is
    persisted to metadata so it survives a history re-render even if `done` omits it."""
    import api_client

    monkeypatch.setattr(api_client, "stream_query", _streamed_followup_with_sources)
    monkeypatch.setattr(api_client, "send_feedback", lambda *a, **k: True)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.run()
    at.chat_input[0].set_value("can it be an integer?").run()
    # caption captured from the rewrite event (not the done event) and persisted:
    assert at.session_state["messages"][1]["metadata"]["standalone_query"].startswith("Can a query parameter")
    assert any("searched as" in str(m.value) for m in at.markdown)
    assert any("Sources" in str(e.label) for e in at.expander)


def _streamed_lowconf(prompt, session_id, use_cache):
    """An off-corpus query: the best reranked chunk scored below the floor, so `done`
    carries low_confidence (the rerank-confidence guard fired)."""
    yield "session", {"session_id": "s"}
    yield "cache_status", {"cache_hit": False}
    yield "classification", {"category": "FACTUAL"}
    yield "token", {"token": "Here is a possibly off-topic answer."}
    yield "done", {"msg_id": "m", "query_type": "FACTUAL", "low_confidence": True, "top_retrieval_score": 0.18}


def test_low_confidence_caution_renders(monkeypatch):
    """A low-confidence answer shows the 'may be outside the FastAPI docs' caution."""
    import api_client

    monkeypatch.setattr(api_client, "stream_query", _streamed_lowconf)
    monkeypatch.setattr(api_client, "send_feedback", lambda *a, **k: True)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.run()
    at.chat_input[0].set_value("what is the airspeed velocity of a swallow?").run()
    assert at.session_state["messages"][1]["metadata"]["low_confidence"] is True
    assert any("Low retrieval confidence" in str(m.value) for m in at.markdown)


def _chat(*events):
    """A chat stream that finds one source, then sends ``events``."""

    def stream(prompt, session_id, use_cache=True):
        yield "session", {"session_id": "s"}
        yield "context", {"rank": 1, "content": "...", "metadata": {"file_path": "docs/x.md"}}
        yield from events

    return stream


def _unreachable(*args, **kwargs):
    import requests

    raise requests.HTTPError("503 Server Error")


_ERROR = ("error", {"error": "402 RESOURCE_EXHAUSTED"})
_DONE_ERROR = ("done", {"error": True, "session_id": "s"})
_OPEN_CODE = "Try:\n\n```python\nfrom fa"


@pytest.mark.parametrize(
    ("name", "answer", "content"),
    [
        ("stream_query", _chat(_ERROR, _DONE_ERROR), ""),
        ("stream_query", _chat(_ERROR), ""),
        ("stream_query", _chat(("token", {"token": _OPEN_CODE}), _ERROR, _DONE_ERROR), _OPEN_CODE),
        ("stream_query", _chat(("done", {"msg_id": "m"})), ""),  # finished, with no text
        ("stream_query", _chat(("token", {"token": "Use a"})), "Use a"),  # cut off
        ("stream_query", _chat(), ""),
        ("stream_query", _unreachable, ""),
        ("send_query", _unreachable, ""),
        ("send_query", lambda *a: {"answer": "", "msg_id": "m"}, ""),
    ],
)
def test_a_failed_answer_says_so(monkeypatch, name, answer, content):
    """#160: the message was overwritten by the empty answer, so visitors saw sources and nothing else."""
    import api_client
    import styles

    monkeypatch.setattr(api_client, name, answer)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["use_streaming"] = name == "stream_query"
    at.run()
    at.chat_input[0].set_value("How do I return a 304?").run()
    assert not at.exception
    assert at.session_state["messages"][1]["content"] == content
    assert [e.value for e in at.error] == [styles.ANSWER_FAILED]  # its own element, outside any open code block
    assert "RESOURCE_EXHAUSTED" not in " ".join(str(m.value) for m in at.markdown)
    assert not at.get("button_group") and not at.get("feedback")  # nothing to rate


def test_a_good_answer_shows_no_failure_and_can_be_rated(at):
    at.run()
    at.chat_input[0].set_value("How do I add JWT auth?").run()
    assert not at.error
    assert at.get("button_group") or at.get("feedback")


def _agent(*events):
    def stream(task, session_id=None):
        yield "session", {"session_id": "s"}
        yield "agent_step", {"name": "plan", "status": "running"}
        yield from events

    return stream


@pytest.mark.parametrize(
    "stream",
    [
        _agent(_ERROR, _DONE_ERROR),
        _agent(("agent_step", {"name": "plan", "status": "error", "detail": "backend not ready"}), _DONE_ERROR),
        _agent(),  # cut off
        _unreachable,
    ],
)
def test_a_failed_agent_run_says_so_and_keeps_it(monkeypatch, stream):
    import api_client
    import styles

    monkeypatch.setattr(api_client, "stream_agent", stream)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "▶ Agent"
    at.session_state["agent_pending"] = "Write and run an endpoint"
    at.run()
    at.run()  # any later click redraws the page
    assert not at.exception
    assert [e.value for e in at.error] == [styles.ANSWER_FAILED]
    assert "RESOURCE_EXHAUSTED" not in " ".join(str(m.value) for m in at.markdown)
    assert all(step["status"] != "running" for step in at.session_state["agent_run"]["steps"])


def test_a_question_longer_than_the_backend_accepts_cannot_be_sent(at):
    import api_client

    from app.models import AgentRequest, QueryRequest

    for model, field in ((QueryRequest, "query"), (AgentRequest, "task")):
        limits = [m.max_length for m in model.model_fields[field].metadata if hasattr(m, "max_length")]
        assert limits == [api_client.MAX_INPUT_CHARS]
    at.run()
    assert at.chat_input[0].max_chars == api_client.MAX_INPUT_CHARS
    at.session_state["mode"] = "▶ Agent"
    at.run()
    assert at.chat_input[0].max_chars == api_client.MAX_INPUT_CHARS


def test_toggles_in_session_state(at):
    at.run()
    assert at.session_state["use_cache"] is True
    assert at.session_state["use_streaming"] is True


def test_no_in_app_theme_control(at):
    """The app follows the visitor's system theme (founder, 24 Nov 2026: "Follow the system only
    (Recommended)"); an in-app control could not switch Streamlit's own widgets."""
    at.run()
    # AppTest reports st.segmented_control as a "button_group" element.
    assert not [w for w in at.get("button_group") if getattr(w, "label", "") == "Theme"]
    assert "theme" not in at.session_state


def test_new_chat_resets(at):
    at.run()
    at.chat_input[0].set_value("first question").run()
    assert len(at.session_state["messages"]) == 2
    # New Chat button is the first button in the sidebar.
    next(b for b in at.button if "New Chat" in b.label).click().run()
    assert at.session_state["messages"] == []


def _agent_stream(task, session_id=None):
    yield "session", {"session_id": "s"}
    yield "agent_step", {"name": "plan", "status": "running"}
    yield "agent_step", {"name": "plan", "status": "done", "detail": "3 concepts"}
    yield "agent_step", {"name": "retrieve", "status": "running"}
    yield "context", {"rank": 1, "content": "ctx", "metadata": {"file_path": "docs/x.md"}}
    yield "agent_step", {"name": "retrieve", "status": "done", "detail": "1 sources"}
    yield "agent_step", {"name": "write", "status": "running", "detail": "attempt 1"}
    yield "code", {"attempt": 1, "content": "from fastapi import FastAPI"}
    yield "agent_step", {"name": "write", "status": "done", "detail": "attempt 1"}
    yield "agent_step", {"name": "run", "status": "running", "detail": "attempt 1"}
    yield "exec_result", {"attempt": 1, "exit_code": 0, "stdout": "status 200", "stderr": "", "duration_ms": 80}
    yield "agent_step", {"name": "run", "status": "done", "detail": "exit 0"}
    yield "token", {"token": "It validates input and returns 422 [1]."}
    yield "done", {"success": True, "attempts": 1, "msg_id": "msg_a", "session_id": "s"}


def test_agent_mode_runs_and_stores_run(monkeypatch):
    import api_client

    monkeypatch.setattr(api_client, "stream_agent", _agent_stream)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "▶ Agent"
    at.session_state["agent_pending"] = "Write and run an endpoint"
    at.run()
    assert not at.exception
    run = at.session_state["agent_run"]
    assert run["final"]["success"] is True
    assert run["code_attempts"][1].startswith("from fastapi")
    assert "validates input" in run["answer"]


def test_agent_and_playground_pages_show_the_opik_privacy_note(monkeypatch):
    """Founder, 23 Nov 2026: Agent and Playground text also goes to Opik, so both pages say so."""
    import playground_view

    monkeypatch.setattr(playground_view, "_HAS_MONACO", False)
    expected = {
        "▶ Agent": "Tasks and code are sent to an AI model provider to write the answer. "
        "Tasks, code and answers are recorded with Opik to improve FastPilot.",
        "⌨ Playground": "Fix with AI sends your code and error messages to an AI model provider. "
        "Code and error messages you send to Fix with AI are recorded with Opik to improve FastPilot.",
    }
    for mode, sentence in expected.items():
        at = AppTest.from_file(_APP, default_timeout=30)
        at.session_state["mode"] = mode
        at.run()
        assert not at.exception
        assert sentence in " ".join(m.value for m in at.markdown), mode


def test_playground_fallback_editor_runs(monkeypatch):
    import api_client
    import playground_view

    monkeypatch.setattr(playground_view, "_HAS_MONACO", False)  # force the text_area fallback (AC3.8)
    monkeypatch.setattr(
        api_client,
        "execute_code",
        lambda code, session_id="", **k: {
            "ok": True,
            "exit_code": 0,
            "stdout": "status 200",
            "stderr": "",
            "duration_ms": 40,
        },
    )
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "⌨ Playground"
    at.session_state["playground_code"] = "print('hi')"
    at.run()
    assert not at.exception
    next(b for b in at.button if b.label == "▶ Run").click().run()
    assert at.session_state["pg"]["result"]["stdout"] == "status 200"


def _playground(monkeypatch, **calls):
    import api_client
    import playground_view

    monkeypatch.setattr(playground_view, "_HAS_MONACO", False)
    for name, call in calls.items():
        monkeypatch.setattr(api_client, name, call)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "⌨ Playground"
    at.session_state["playground_code"] = "print('hi')"
    at.run()
    return at


def test_playground_run_that_cannot_reach_the_backend(monkeypatch):
    """#164: visitors were asked whether the API is running."""
    import styles

    at = _playground(monkeypatch, execute_code=_unreachable)
    next(b for b in at.button if b.label == "▶ Run").click().run()
    assert [w.value for w in at.warning] == [styles.RUN_FAILED]


@pytest.mark.parametrize("fix", [_unreachable, lambda *a: {"fixed_code": ""}])
def test_playground_fix_that_fails_says_so_after_the_redraw(monkeypatch, fix):
    """The old warning was drawn and wiped by the rerun straight after it, so visitors saw nothing."""
    import styles

    failed_run = {"ok": False, "exit_code": 1, "stdout": "", "stderr": "NameError", "duration_ms": 4}
    at = _playground(monkeypatch, execute_code=lambda *a: failed_run, fix_code=fix)
    next(b for b in at.button if b.label == "▶ Run").click().run()
    at.session_state["pg"]["fix_preview"] = "an older suggestion"
    next(b for b in at.button if "Fix with AI" in b.label).click().run()
    assert not at.exception
    assert [w.value for w in at.warning] == [styles.FIX_FAILED]
    assert not at.session_state["pg"]["fix_preview"]


def test_code_the_backend_refuses_for_its_size_is_not_called_our_fault(monkeypatch):
    import api_client
    import requests

    refused = requests.Response()
    refused.status_code = 422
    monkeypatch.setattr(api_client.requests, "post", lambda *a, **k: refused)
    at = _playground(monkeypatch)
    next(b for b in at.button if b.label == "▶ Run").click().run()
    assert [w.value for w in at.warning] == [api_client.CODE_SIZE]
    assert api_client.fix_code("", "e")["message"] == api_client.CODE_SIZE


def test_agent_says_when_only_the_explanation_failed(monkeypatch):
    import api_client
    import styles

    def stream(task, session_id=None):
        for event, data in _agent_stream(task):
            if event != "token":
                yield event, {**data, "explanation_failed": True} if event == "done" else data

    monkeypatch.setattr(api_client, "stream_agent", stream)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "▶ Agent"
    at.session_state["agent_pending"] = "Write and run an endpoint"
    at.run()
    assert not at.exception and not at.error
    assert [w.value for w in at.warning] == [styles.EXPLANATION_FAILED]


def test_playground_mode_hidden_when_disabled(monkeypatch):
    monkeypatch.setenv("PLAYGROUND_ENABLED", "false")
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "⌨ Playground"
    at.run()
    assert not at.exception
    assert at.session_state["mode"] == "💬 Chat"
    assert all("Playground" not in str(radio.value) for radio in at.radio)


def test_agent_send_to_playground_hidden_when_disabled(monkeypatch):
    import api_client

    monkeypatch.setenv("PLAYGROUND_ENABLED", "false")
    monkeypatch.setattr(api_client, "stream_agent", _agent_stream)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "▶ Agent"
    at.session_state["agent_pending"] = "Write and run an endpoint"
    at.run()
    assert not at.exception
    assert not any("Send to Playground" in b.label for b in at.button)


def test_agent_teaser_chip_switches_mode_without_crash(monkeypatch):
    """Regression: clicking a mode-switch chip must not write the widget-bound `mode`
    key after the radio is built (the StreamlitAPIException the visual suite caught)."""
    import api_client

    monkeypatch.setattr(api_client, "stream_agent", _agent_stream)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.run()
    next(b for b in at.button if "Write & run" in b.label).click().run()
    assert not at.exception  # the bug raised here
    assert at.session_state["mode"] == "▶ Agent"
    assert at.session_state["agent_run"]["final"]["success"] is True


def test_non_streaming_toggle_uses_send_query(monkeypatch):
    """use_streaming=False must route through /query (send_query), same render (AC2.2)."""
    import api_client

    called = {}

    def fake_send_query(query, session_id=None, use_cache=True, **_k):
        called["query"] = query
        return {
            "answer": "Use Depends() for dependency injection [1].",
            "contexts": [{"rank": 1, "content": "x", "metadata": {"file_path": "a.md"}}],
            "metadata": {"cache_hit": False, "query_type": "FACTUAL"},
            "session_id": "s",
            "msg_id": "m",
        }

    monkeypatch.setattr(api_client, "send_query", fake_send_query)
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["use_streaming"] = False
    at.run()
    at.chat_input[0].set_value("What does Depends do?").run()
    assert called["query"] == "What does Depends do?"
    assert "Depends" in at.session_state["messages"][1]["content"]


def test_playground_guard_warning_renders(monkeypatch):
    import api_client
    import playground_view

    monkeypatch.setattr(playground_view, "_HAS_MONACO", False)
    monkeypatch.setattr(
        api_client,
        "execute_code",
        lambda *a, **k: {"guard": "oversize", "stderr": "That's a lot of code — the sandbox takes up to 10 KB."},
    )
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "⌨ Playground"
    at.session_state["playground_code"] = "x" * 50
    at.run()
    next(b for b in at.button if b.label == "▶ Run").click().run()
    assert any("10 KB" in str(w.value) for w in at.warning)


def test_playground_fix_with_ai_shows_preview(monkeypatch):
    import api_client
    import playground_view

    monkeypatch.setattr(playground_view, "_HAS_MONACO", False)
    monkeypatch.setattr(
        api_client,
        "execute_code",
        lambda *a, **k: {"ok": False, "exit_code": 1, "stdout": "", "stderr": "SyntaxError", "duration_ms": 8},
    )
    monkeypatch.setattr(api_client, "fix_code", lambda *a, **k: {"fixed_code": "fixed = True", "guard": None})
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "⌨ Playground"
    at.session_state["playground_code"] = "broken("
    at.run()
    next(b for b in at.button if b.label == "▶ Run").click().run()
    next(b for b in at.button if "Fix with AI" in b.label).click().run()
    assert at.session_state["pg"]["fix_preview"] == "fixed = True"


def test_agent_mode_and_teaser_hidden_when_disabled(monkeypatch):
    monkeypatch.setenv("AGENT_ENABLED", "false")
    at = AppTest.from_file(_APP, default_timeout=30)
    at.session_state["mode"] = "▶ Agent"
    at.run()
    assert not at.exception
    assert at.session_state["mode"] == "💬 Chat"
    assert all("Agent" not in str(radio.value) for radio in at.radio)
    assert not any("Write & run" in b.label for b in at.button)
