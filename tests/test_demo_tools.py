"""The demo-video tools (tools/demo/, #20). Hermetic: no model, no browser, no network."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

import pytest

from tools.demo.manifest import build_manifest
from tools.demo.narrate import Scene, scenes, sentence_times, text_hash
from tools.demo.walkthrough import (
    ACTIONS,
    ANSWER_DONE,
    FOLLOWUP_DONE,
    Marker,
    check_actions,
    context_options,
    grey_padded_times,
    hold_for,
    is_grey_strip,
    load_durations,
    open_painted,
    parse_args,
    run_scene,
    take_stem,
)

SCRIPT = """# FastPilot demo narration

Intro text that is not a scene.

## 01-open (footage)
FastPilot answers FastAPI questions from the official docs.

## 04-retrieval (explainer)
It searches two ways, then reranks. <!-- source: wiki/component-architecture.md -->

Then it answers with citations.
"""


FULL = """## 01-open (footage)
Open.

## 04-retrieval (explainer)
How it searches.

## 05-agent (footage)
Agent.
"""

def _write(tmp_path: Path, text: str = SCRIPT) -> Path:
    path = tmp_path / "script.md"
    path.write_text(text)
    return path


def test_scenes_parse_headings_in_order(tmp_path):
    found = scenes(_write(tmp_path))
    assert list(found) == ["01-open", "04-retrieval"]
    assert found["01-open"] == Scene(text="FastPilot answers FastAPI questions from the official docs.", kind="footage")
    assert found["04-retrieval"].kind == "explainer"


def test_scenes_strip_source_comments(tmp_path):
    text = scenes(_write(tmp_path))["04-retrieval"].text
    assert "source:" not in text and "<!--" not in text
    assert text == "It searches two ways, then reranks.\n\nThen it answers with citations."


def test_scenes_refuse_an_empty_scene(tmp_path):
    with pytest.raises(ValueError, match="01-open"):
        scenes(_write(tmp_path, "## 01-open (footage)\n## 02-ask (footage)\nLine two.\n"))


def test_scenes_refuse_duplicates(tmp_path):
    with pytest.raises(ValueError, match="01-open"):
        scenes(_write(tmp_path, "## 01-open (footage)\nA.\n\n## 01-open (footage)\nB.\n"))


def test_scenes_refuse_an_unclosed_comment(tmp_path):
    with pytest.raises(ValueError, match="01-open"):
        scenes(_write(tmp_path, "## 01-open (footage)\nSaid. <!-- source: never closed\n"))


def test_scene_caption_override(tmp_path):
    text = "## 08-close (footage)\nAt fastpilot dot dev. <!-- caption: At fastpilot.dev. -->\n"
    scene = scenes(_write(tmp_path, text))["08-close"]
    assert scene.text == "At fastpilot dot dev." and scene.caption == "At fastpilot.dev."


def test_scene_kind_required(tmp_path):
    with pytest.raises(ValueError, match="02-ask"):
        scenes(_write(tmp_path, "## 02-ask\nA line.\n"))


# --- walkthrough.py: recorded to the narration ------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeLocator:
    def __init__(self, clock: FakeClock, delay: float) -> None:
        self.clock, self.delay = clock, delay
        self.first = self

    def wait_for(self, **_: object) -> None:
        self.clock.now += self.delay


class FakePage:
    def __init__(self, clock: FakeClock, delay: float = 0.0) -> None:
        self.clock, self.delay, self.calls = clock, delay, []

    def locator(self, selector: str) -> FakeLocator:
        self.calls.append(selector)
        return FakeLocator(self.clock, self.delay)


def _durations(tmp_path: Path, script: Path, values: dict, stale: tuple[str, ...] = ()) -> Path:
    """durations.json as narrate.py writes it: seconds plus a hash of the text that was read."""
    texts = scenes(script)
    data = {
        name: {"seconds": sec, "text_sha": text_hash("old words" if name in stale else texts[name].text)}
        for name, sec in values.items()
    }
    path = tmp_path / "durations.json"
    path.write_text(json.dumps(data))
    return path


def test_refuses_without_durations(tmp_path):
    script = _write(tmp_path)
    with pytest.raises(SystemExit, match="durations.json"):
        load_durations(tmp_path / "durations.json", script)


def test_refuses_stale_durations(tmp_path):
    """A line edited after the narration was rendered is named; file times don't matter."""
    script = _write(tmp_path)
    path = _durations(tmp_path, script, {"01-open": 3.0, "04-retrieval": 9.8}, stale=("04-retrieval",))
    with pytest.raises(SystemExit, match="04-retrieval"):
        load_durations(path, script)


def test_durations_ignore_file_times(tmp_path):
    script = _write(tmp_path)
    path = _durations(tmp_path, script, {"01-open": 3.0, "04-retrieval": 9.8})
    t = script.stat().st_mtime - 60
    os.utime(path, (t, t))  # e.g. a git checkout touched script.md
    assert load_durations(path, script) == {"01-open": 3.0, "04-retrieval": 9.8}


def test_refuses_durations_missing_a_scene(tmp_path):
    script = _write(tmp_path)
    path = _durations(tmp_path, script, {"01-open": 3.0})
    with pytest.raises(SystemExit, match="04-retrieval"):
        load_durations(path, script)


def test_hold_counts_the_wait_into_the_line():
    """The voice starts with the scene: hold only for what is left of the line once it's done."""
    clock = FakeClock()
    hold_for(FakePage(clock, delay=2.0), "text=exit 0", 3.0, started=0.0, clock=clock)
    assert clock.now == pytest.approx(3.0)


def test_hold_waits_for_done_even_past_the_line():
    clock = FakeClock()
    hold_for(FakePage(clock, delay=5.0), "text=exit 0", 3.0, started=0.0, clock=clock)
    assert clock.now == pytest.approx(5.0)


def test_explainer_scenes_only_marked(tmp_path):
    clock = FakeClock()
    page = FakePage(clock)
    log = tmp_path / "w.log"
    marker = Marker(log, clock=clock)
    run_scene(page, "04-retrieval", Scene("x", "explainer"), 9.8, marker, actions={}, clock=clock)
    assert page.calls == []
    assert log.read_text() == "0.00 scene 04-retrieval\n"
    assert clock.now == pytest.approx(0.5)


def test_footage_scene_marks_done_then_holds(tmp_path):
    clock = FakeClock()
    page = FakePage(clock, delay=1.0)
    log = tmp_path / "w.log"
    marker = Marker(log, clock=clock)
    actions = {"01-open": lambda p: "text=Ready"}
    run_scene(page, "01-open", Scene("x", "footage"), 3.0, marker, actions=actions, clock=clock)
    assert page.calls == ["text=Ready"]
    assert log.read_text() == "0.00 scene 01-open\n1.00 done 01-open\n"
    assert clock.now == pytest.approx(3.0)


def test_marker_writes_the_url_first(tmp_path):
    Marker(tmp_path / "w.log", clock=FakeClock(), url="http://localhost:8501")
    assert (tmp_path / "w.log").read_text() == "# url http://localhost:8501\n"


def test_each_take_gets_its_own_files():
    assert take_stem(dt.datetime(2026, 11, 27, 19, 5, 33)) == "walkthrough-2026-11-27-190533"


def test_actions_match_footage_scenes(tmp_path):
    script = scenes(_write(tmp_path, FULL))
    check_actions(script, {"01-open": None, "05-agent": None})  # fine
    with pytest.raises(SystemExit, match="05-agent"):
        check_actions(script, {"01-open": None})
    with pytest.raises(SystemExit, match="03-sources"):
        check_actions(script, {"01-open": None, "05-agent": None, "03-sources": None})


def test_answer_counts_as_done_only_when_sources_appear():
    """Citations render while the answer streams; the Sources expander only after it ends."""
    pattern = re.compile(ANSWER_DONE.removeprefix("text=/").removesuffix("/"))
    assert pattern.search("Sources (8)") and not pattern.search("[1]")


# --- manifest.py: what the Remotion edit (part B) reads ---------------------------------------

LENGTHS = {"01-open": 3.1, "04-retrieval": 9.8, "05-agent": 7.2}


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "walkthrough-2026-11-27.log"
    path.write_text(text)
    return path


def _video(tmp_path: Path) -> Path:
    path = tmp_path / "walkthrough-2026-11-27.webm"
    path.write_bytes(b"")
    return path


def test_manifest_orders_by_script(tmp_path):
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n20.00 scene end\n")
    m = build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)
    assert [s["name"] for s in m["scenes"]] == ["01-open", "04-retrieval", "05-agent"]
    first, explainer, agent = m["scenes"]
    assert (first["start"], first["end"]) == (0.30, 4.00)
    assert (explainer["start"], explainer["end"]) == (None, None)
    assert (agent["start"], agent["end"]) == (4.50, 20.00)
    assert first["audio"] == "01-open.wav" and first["seconds"] == 3.1 and first["text"] == "Open."
    assert m["video"] == "walkthrough-2026-11-27.webm" and m["recorded"] == "2026-11-27"


def test_manifest_rejects_missing_scene(tmp_path):
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n9.00 scene end\n")
    with pytest.raises(ValueError, match="05-agent"):
        build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)


def test_explainer_scenes_have_no_footage(tmp_path):
    """Explainers are marked (the mark ends the footage before them) but get no footage window."""
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n20.00 scene end\n")
    explainer = build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)["scenes"][1]
    assert explainer["kind"] == "explainer" and explainer["start"] is None and explainer["end"] is None


def test_manifest_rejects_unknown_mark(tmp_path):
    marks = "0.30 scene 01-open\n2.00 scene 99-extra\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n20.00 scene end\n"
    log = _log(tmp_path, marks)
    with pytest.raises(ValueError, match="99-extra"):
        build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)


def test_manifest_needs_an_end_mark(tmp_path):
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n")
    with pytest.raises(ValueError, match="end"):
        build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)


def test_marker_end_closes_the_last_scene(tmp_path):
    clock = FakeClock()
    marker = Marker(tmp_path / "w.log", clock=clock)
    clock.sleep(2.5)
    marker.mark("end")
    assert (tmp_path / "w.log").read_text() == "2.50 scene end\n"


def test_manifest_marks_ai_narration(tmp_path):
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n20.00 scene end\n")
    m = build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), LENGTHS)
    assert m["version"] == 1 and m["narration"] == "ai-generated"


def test_manifest_carries_done_url_and_caption(tmp_path):
    marks = ("# url http://localhost:8501\n0.30 scene 01-open\n2.10 done 01-open\n4.00 scene 04-retrieval\n"
             "4.50 scene 05-agent\n19.00 done 05-agent\n20.00 scene end\n")
    full = FULL.replace("Agent.", "Agent. <!-- caption: The agent. -->")
    m = build_manifest(_log(tmp_path, marks), _video(tmp_path), _write(tmp_path, full), LENGTHS)
    first, explainer, agent = m["scenes"]
    assert m["url"] == "http://localhost:8501"
    assert first["done"] == 2.10 and explainer["done"] is None and agent["done"] == 19.00
    assert first["caption"] == "Open." and agent["caption"] == "The agent."


def test_manifest_names_a_scene_missing_from_durations(tmp_path):
    log = _log(tmp_path, "0.30 scene 01-open\n4.00 scene 04-retrieval\n4.50 scene 05-agent\n20.00 scene end\n")
    with pytest.raises(ValueError, match="05-agent"):
        build_manifest(log, _video(tmp_path), _write(tmp_path, FULL), {"01-open": 3.1, "04-retrieval": 9.8})


def test_followup_waits_for_the_searched_as_note():
    """The rewritten question ("searched as") shows above the sources once the answer is complete."""
    assert FOLLOWUP_DONE == ".fp-rewrite-note"


def test_the_approved_script_and_the_recorder_agree():
    check_actions(scenes(Path(__file__).resolve().parents[1] / "tools" / "demo" / "script.md"), ACTIONS)


APPROVED = Path(__file__).resolve().parents[1] / "tools" / "demo" / "script.md"


def test_corpus_and_quality_scenes_sit_where_the_founder_placed_them():
    """28 Nov 2026: 04b between 04 and 05, 05b between 05 and 06; the existing names are not renumbered."""
    found = scenes(APPROVED)
    names = list(found)
    assert names.index("04-followup") + 1 == names.index("04b-corpus") == names.index("05-retrieval") - 1
    assert names.index("05-retrieval") + 1 == names.index("05b-quality") == names.index("06-agent") - 1
    assert found["04b-corpus"].kind == found["05b-quality"].kind == "explainer"


def test_corpus_and_quality_lines_are_the_approved_words():
    found = scenes(APPROVED)
    assert found["04b-corpus"].text == (
        "The answers come from four sources: the official FastAPI docs, the full-stack template, and real GitHub "
        "issues and discussions. That's 514 documents, split into about 4,200 searchable chunks."
    )
    assert found["05b-quality"].text == (
        "We test it on a fixed set of FastAPI questions. On those, about 95 percent of the claims in its answers are "
        "backed by its sources."
    )


def test_corpus_and_quality_scenes_cite_their_sources():
    raw = APPROVED.read_text()
    corpus = raw.split("## 04b-corpus")[1].split("## 05-retrieval")[0]
    quality = raw.split("## 05b-quality")[1].split("## 06-agent")[0]
    assert "<!-- source:" in corpus and "docs/scoping.md" in corpus
    assert "<!-- source:" in quality and "docs/evaluation-strategy.md" in quality


def test_recording_is_dark_by_default_and_light_on_request():
    assert parse_args([]).light is False
    assert parse_args(["--light"]).light is True
    size = {"width": 1600, "height": 1000}
    assert context_options(size, Path("raw"), light=False)["color_scheme"] == "dark"
    assert context_options(size, Path("raw"), light=True)["color_scheme"] == "light"


def test_video_is_the_viewport_size_at_scale_one():
    """The frame must not be rescaled: Playwright pads (grey) or crops frames that differ from the video size."""
    size = {"width": 1600, "height": 1000}
    options = context_options(size, Path("raw"))
    assert options["viewport"] == options["record_video_size"] == size
    assert options["device_scale_factor"] == 1


GREY, DARK = (128, 128, 128), (11, 18, 34)


def _frames(monkeypatch, right, bottom):
    """Synthetic frames: right/bottom map a time to that edge's 16 pixels."""
    monkeypatch.setattr(
        "tools.demo.walkthrough._strip_pixels",
        lambda video, at, edge: [(right if edge == "right" else bottom)(at)] * 16,
    )


def test_pad_check_flags_grey_on_the_right_only(monkeypatch):
    _frames(monkeypatch, right=lambda at: GREY if at > 5 else DARK, bottom=lambda at: DARK)
    assert grey_padded_times(Path("v.webm"), [1.0, 10.0, 20.0]) == [10.0, 20.0]


def test_pad_check_flags_grey_at_the_bottom_only(monkeypatch):
    _frames(monkeypatch, right=lambda at: DARK, bottom=lambda at: (127, 129, 128) if at > 5 else DARK)
    assert grey_padded_times(Path("v.webm"), [1.0, 10.0]) == [10.0]


def test_pad_check_passes_a_clean_take(monkeypatch):
    _frames(monkeypatch, right=lambda at: DARK, bottom=lambda at: (250, 250, 248))
    assert grey_padded_times(Path("v.webm"), [1.0, 10.0, 90.0]) == []


def test_no_frame_is_not_grey():
    assert not is_grey_strip([])


def test_seven_of_sixteen_grey_samples_is_clean_and_eight_is_padding():
    grey = [GREY] * 7 + [DARK] * 9
    assert not is_grey_strip(grey)
    assert is_grey_strip([GREY] * 8 + [DARK] * 8)


def test_the_page_paints_before_the_first_scene_mark(tmp_path):
    """open_painted loads, waits for the page to show, settles; only then may a scene mark be written."""
    calls = []

    class Locator:
        first = property(lambda self: self)

        def wait_for(self, state, timeout):
            calls.append(("wait_for", state))

    class Page:
        def goto(self, url):
            calls.append(("goto", url))

        def locator(self, selector):
            calls.append(("locator", selector))
            return Locator()

        def wait_for_timeout(self, ms):
            calls.append(("settle", ms))

    log = tmp_path / "w.log"
    marker = Marker(log, clock=FakeClock())
    open_painted(Page(), "http://x")
    assert [c[0] for c in calls] == ["goto", "locator", "wait_for", "settle"]
    assert calls[1][1] == "text=Learn FastAPI by building." and calls[3][1] > 0
    assert log.read_text() == ""  # no scene has started yet
    marker.mark("01-open")
    assert log.read_text().endswith("scene 01-open\n")


# --- The 3D film (tools/demo/film.md) ----------------------------------------------------------


def test_sentence_times_leave_the_pause_between():
    got = sentence_times([2.0, 1.5], ["One.", "Two."], pause=0.45)
    assert got == [{"text": "One.", "from": 0.0, "to": 2.0}, {"text": "Two.", "from": 2.45, "to": 3.95}]


def test_film_script_has_eight_scenes_and_names_no_model():
    film = scenes(Path("tools/demo/film.md"))
    assert list(film) == [
        "01-question",
        "02-places",
        "03-library",
        "04-answer",
        "05-agent",
        "06-sealed",
        "07-playground",
        "08-close",
    ]
    words = " ".join(s.text for s in film.values()).lower()
    assert not re.search(r"gemini|claude|gpt|openai|exact words|1 passed", words)
