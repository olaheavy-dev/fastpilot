"""Playground mode UI (Phase 3, D11) — edit and run FastAPI code in the same sandbox.

Monaco editor via ``streamlit-monaco`` with an automatic ``st.text_area`` fallback
(AC3.8 — the feature survives the component breaking). Run → ``/execute``; failures
offer Fix-with-AI (``/fix``) and a hand-off to Chat. Guard responses (oversize, rate
limit, denylist, disabled) render as friendly warnings, never raw errors.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import api_client
import requests
import streamlit as st
import styles

try:
    from streamlit_monaco import st_monaco

    _HAS_MONACO = True
except Exception:  # noqa: BLE001 - any import failure → text_area fallback
    _HAS_MONACO = False

PRESETS = {
    "Hello endpoint": (
        "from fastapi import FastAPI\n"
        "from fastapi.testclient import TestClient\n\n"
        "app = FastAPI()\n\n"
        "@app.get('/')\n"
        "def root():\n"
        "    return {'message': 'hello'}\n\n"
        "client = TestClient(app)\n"
        "r = client.get('/')\n"
        "print(r.status_code, r.json())\n"
        "assert r.status_code == 200\n"
    ),
    "Pydantic validation": (
        "from fastapi import FastAPI\n"
        "from fastapi.testclient import TestClient\n"
        "from pydantic import BaseModel, Field\n\n"
        "class User(BaseModel):\n"
        "    name: str\n"
        "    age: int = Field(gt=0)\n\n"
        "app = FastAPI()\n\n"
        "@app.post('/users')\n"
        "def create(user: User):\n"
        "    return user\n\n"
        "client = TestClient(app)\n"
        "print('valid:', client.post('/users', json={'name': 'Ada', 'age': 36}).status_code)\n"
        "print('invalid:', client.post('/users', json={'name': 'Ada', 'age': -1}).status_code)\n"
        "assert client.post('/users', json={'name': 'Ada', 'age': -1}).status_code == 422\n"
    ),
    "Depends example": (
        "from fastapi import FastAPI, Depends\n"
        "from fastapi.testclient import TestClient\n\n"
        "def pagination(skip: int = 0, limit: int = 10):\n"
        "    return {'skip': skip, 'limit': limit}\n\n"
        "app = FastAPI()\n\n"
        "@app.get('/items')\n"
        "def items(p: dict = Depends(pagination)):\n"
        "    return p\n\n"
        "client = TestClient(app)\n"
        "r = client.get('/items?skip=5')\n"
        "print(r.status_code, r.json())\n"
        "assert r.json()['skip'] == 5\n"
    ),
}


# `run_code` and `fix_for` are presses still to be acted on: the code to run, and the failed result to fix.
_NOTHING_YET = {
    "result": None,
    "fix_notice": "",
    "fix_preview": None,
    "waiting": None,
    "run_code": None,
    "fix_for": None,
}


def _monaco_theme() -> str:
    """Editor colour theme for the visitor's current theme. streamlit-monaco's "streamlit" theme
    copies only the background and text colours and always keeps Monaco's light syntax colours
    (base "vs"), which are unreadable on a dark page; dark mode therefore uses Monaco's "vs-dark".
    Streamlit infers the theme from the page; it can be briefly wrong on first load (Streamlit
    issue #11920), and the next rerun corrects it."""
    try:
        return "vs-dark" if st.context.theme.type == "dark" else "streamlit"
    except Exception:  # noqa: BLE001 - st.context may be absent (e.g. AppTest)
        return "streamlit"


def _editor(value: str) -> str:
    if _HAS_MONACO:
        try:
            return st_monaco(value=value, height="340px", language="python", theme=_monaco_theme()) or value
        except Exception:  # noqa: BLE001 - render failure → fallback editor, feature intact
            pass
    code = st.text_area("Code", value=value, height=340, key="pg_textarea", label_visibility="collapsed")
    st.caption("Plain editor (the Monaco component is unavailable here).")
    return code


@contextmanager
def _waiting(pg: dict) -> Iterator[None]:
    """Marks a slow call. The editor can send a message while we wait (it does when it is rebuilt with
    new code), and Streamlit then starts a second run beside this one. That run drew the page without
    the answer, so the answer never showed. Now it waits for this call and draws what it wrote to `pg`."""
    pg["waiting"] = done = threading.Event()
    try:
        yield
    finally:
        if pg["waiting"] is done:
            pg["waiting"] = None
        done.set()


# The buttons below act in callbacks, which Streamlit calls before the page is drawn again. So a press made
# while we wait counts, and it means what was on screen when the visitor pressed, not what arrived since.


def _ask_for_fix(pg: dict, failed: dict) -> None:
    if not pg["waiting"]:  # one paid call at a time
        pg["fix_for"] = failed


def _apply(pg: dict, fixed_code: str) -> None:
    st.session_state.playground_code = fixed_code
    pg["fix_preview"] = pg["result"] = None


def _dismiss(pg: dict) -> None:
    pg["fix_preview"] = None


def _ask_in_chat(stderr: str) -> None:
    st.session_state.pending_mode = "💬 Chat"
    st.session_state.pending = (
        f"I got this error running FastAPI code:\n\n{stderr[:500]}\n\nWhat's going wrong and how do I fix it?"
    )


def _execute(pg: dict, code: str, session_id: str) -> None:
    with _waiting(pg):
        pg["run_code"] = pg["fix_for"] = None
        pg["fix_preview"], pg["fix_notice"] = None, ""
        try:
            pg["result"] = api_client.execute_code(code, session_id)
        except requests.RequestException:
            pg["result"] = {"guard": "backend", "stderr": styles.RUN_FAILED}


def _fix(pg: dict, code: str, session_id: str) -> None:
    with _waiting(pg):
        failed, pg["fix_for"] = pg["fix_for"], None
        notice, preview = "", None
        try:
            fix = api_client.fix_code(code, failed.get("stderr", ""), session_id)
            if fix.get("guard"):  # rate-limited or disabled: say so, show no preview
                notice = fix.get("message") or "Fix with AI isn't available now."
            else:
                preview = fix.get("fixed_code")
                notice = "" if preview else styles.FIX_FAILED  # the model can answer with nothing
        except requests.RequestException:
            notice = styles.FIX_FAILED
        if pg["result"] is failed:  # not when the visitor applied an earlier suggestion meanwhile
            pg["fix_notice"], pg["fix_preview"] = notice, preview


def _render_guard(result: dict) -> None:
    guard = result.get("guard")
    if guard == "disabled":
        st.warning("The Playground is turned off on the server right now.")
    else:
        st.warning(result.get("stderr", "That run hit a sandbox limit."))


def render() -> None:
    st.markdown(
        '<div class="fp-hero"><div class="fp-wordmark">⚡ FastPilot · Playground</div></div>', unsafe_allow_html=True
    )

    # One dict, fetched before any slow call, so the runs described in _waiting share it.
    pg = st.session_state.setdefault("pg", dict(_NOTHING_YET))

    default = st.session_state.get("playground_code") or next(iter(PRESETS.values()))
    preset = st.selectbox("Start from", ["— current —", *PRESETS.keys()], index=0)
    if preset != "— current —":
        default = PRESETS[preset]
        st.session_state.playground_code = default

    code = _editor(default)
    if st.button("▶ Run", type="primary"):
        pg["run_code"] = code  # kept, because the editor can replace this run while it waits below

    if waiting := pg["waiting"]:  # an earlier run's call is still out: see _waiting
        with st.spinner("Working…"):
            waiting.wait(timeout=65)  # the calls give up after 60 seconds of silence

    if pg["run_code"] is not None:
        st.session_state.playground_code = pg["run_code"]
        session_id = st.session_state.session_id
        with st.spinner("Running…"):
            _execute(pg, pg["run_code"], session_id)
    elif pg["fix_for"]:
        session_id = st.session_state.session_id
        with st.spinner("Looking for a fix…"):
            _fix(pg, code, session_id)

    result = pg["result"]
    if result:
        if result.get("guard"):
            _render_guard(result)
        else:
            st.markdown(
                styles.terminal_html(
                    result.get("stdout", ""),
                    result.get("stderr", ""),
                    result.get("exit_code", -1),
                    result.get("duration_ms", 0),
                ),
                unsafe_allow_html=True,
            )
            if result.get("exit_code", 0) != 0:
                cols = st.columns(2)
                cols[0].button("✨ Fix with AI", on_click=_ask_for_fix, args=(pg, result))
                cols[1].button(
                    "Ask FastPilot about this error", on_click=_ask_in_chat, args=(result.get("stderr", ""),)
                )

    notice = pg["fix_notice"]
    if notice:
        st.warning(notice)
    preview = pg["fix_preview"]
    if preview:
        st.markdown("**Suggested fix** — a preview; your editor is untouched until you apply.")
        diff = styles.diff_html(st.session_state.get("playground_code", ""), preview)
        if diff:
            st.markdown(diff, unsafe_allow_html=True)
        with st.expander("Full fixed code", expanded=not diff):
            st.code(preview, language="python")
        a, d = st.columns(2)
        a.button("Apply", type="primary", on_click=_apply, args=(pg, preview))
        d.button("Dismiss", on_click=_dismiss, args=(pg,))

    st.markdown(
        # Privacy note (founder, 23 Nov 2026: "Add to Agent + Playground lines").
        '<div class="fp-disclaimer">Code runs in an isolated sandbox — 15s limit, no network. '
        "Fix with AI sends your code and error messages to an AI model provider. "
        "Code and error messages you send to Fix with AI are recorded with Opik to improve FastPilot.</div>",
        unsafe_allow_html=True,
    )
