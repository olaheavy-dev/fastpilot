"""The film's recorder (tools/demo/film_take.py). Hermetic: no browser, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.demo.film_take import Attempt, build_film, missing_parts, pick_edit, real_error
from tools.demo.narrate import scenes, text_hash

ANSWER = Path("tools/demo/film/live-answer.md").read_text()
FILM = Path("tools/demo/film.md")


def test_saved_answer_has_all_three_parts():
    assert missing_parts(ANSWER) == []


def test_a_lost_source_is_named():
    assert missing_parts(ANSWER.replace("Request Body Limits", "Middleware")) == ["Request Body Limits"]


def test_a_source_with_another_number_is_named():
    prose, sources = ANSWER.split("Sources (10)")
    sources = sources.replace("[5]", "[99]").replace("[3]", "[5]").replace("[99]", "[3]")
    assert missing_parts(prose + "Sources (10)" + sources) == ["Discussion #8209 as source [5]"]


def test_a_claim_that_cites_another_source_is_named():
    prose, sources = ANSWER.split("Sources (10)")
    assert missing_parts(prose.replace("[5]", "[4]") + "Sources (10)" + sources) == ["copyfileobj citing [5]"]


def test_a_failed_first_try_is_used_as_it_is():
    first = Attempt("x", 1, "NameError")
    assert real_error(first, "good", "a", "b") is first


def test_a_good_first_try_gets_a_real_error_from_a_broken_copy():
    got = real_error(None, "limit = 1\nprint(limit)\n", "limit = 1", "limt = 1")
    assert got.exit_code == 1 and "NameError" in got.stderr


def test_breaking_a_line_that_is_not_there_stops():
    with pytest.raises(SystemExit, match="not in the code"):
        real_error(None, "a = 1", "b = 2", "c")


def test_a_break_that_does_not_fail_stops():
    with pytest.raises(SystemExit, match="still runs"):
        real_error(None, "a = 1\n", "a = 1", "a = 2")


def test_the_edit_changes_the_limit_and_the_result():
    code = "MAX_BYTES = 1024\nprint('limit', MAX_BYTES)\n"
    old, new = pick_edit(code)
    assert old == "MAX_BYTES = 1024" and new != old and new.startswith("MAX_BYTES = ")


def test_code_without_a_limit_line_stops():
    with pytest.raises(SystemExit, match="no limit line"):
        pick_edit("print(1)\n")


def _durations(script: Path) -> dict:
    return {
        name: {"seconds": 1.0, "text_sha": text_hash(s.text), "sentences": [{"text": "x", "from": 0.0, "to": 1.0}]}
        for name, s in scenes(script).items()
    }


def test_film_json_joins_the_voice_the_agent_and_the_take(tmp_path):
    durations = tmp_path / "durations.json"
    durations.write_text(json.dumps(_durations(FILM)))
    take = {"video": "playground.webm", "sent": 0.0, "edited": 1.0, "ran": 2.0, "end": 3.0}
    film = build_film(FILM, durations, {"code": "a", "stdout": "", "exit_code": 0}, Attempt("b", 1, "E"), take, "now")
    assert film["scenes"][0]["audio"] == "01-question.wav" and len(film["scenes"]) == 8
    assert film["agent"]["failed"] == {"code": "b", "exit_code": 1, "stderr": "E"}
    assert film["take"] == take


def test_film_json_refuses_a_line_that_changed_since_it_was_read(tmp_path):
    durations = _durations(FILM)
    durations["02-places"]["text_sha"] = "old"
    path = tmp_path / "durations.json"
    path.write_text(json.dumps(durations))
    with pytest.raises(SystemExit, match="02-places"):
        build_film(FILM, path, {}, Attempt("b", 1, "E"), {}, "now")


def test_a_cached_answer_is_not_a_check():
    assert missing_parts("⚡ cache hit\n" + ANSWER) == ["a fresh answer (this one came from the cache)"]
