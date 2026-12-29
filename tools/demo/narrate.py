"""Render the demo's narration (tools/demo/script.md), one WAV per scene, in an AI voice.

Adapted from Foresight's tools/demo/narrate.py (same author) for FastPilot's showcase video (#20):
each scene heading carries its kind, `(footage)` or `(explainer)`, and `<!-- source: … -->`
comments (where a number comes from) are never read aloud.

Uses Chatterbox (Resemble AI, MIT licence) locally: on Apple Silicon it runs on the GPU (MPS), and
the text never leaves the machine. By default it reads in Chatterbox's built-in voice (the founder's
choice, 28 Nov 2026); `--voice` clones a reference recording instead, which also stays on the machine.
Every output carries Resemble's inaudible Perth watermark, so it can be identified as generated. See docs/demo-video.md.

    python -m tools.demo.narrate                              # every scene, built-in voice
    python -m tools.demo.narrate --only 02-ask 05-agent       # some scenes again
    python -m tools.demo.narrate --voice reference.wav        # a cloned voice instead

It also writes out/audio/durations.json: each scene's length and a hash of its words. The
walkthrough and the manifest read it, and refuse a scene whose words changed since it was rendered:
render the narration before recording. See docs/demo-video.md.

Run it in the demo environment (tools/demo/requirements.txt), not the app's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal, NamedTuple

HERE = Path(__file__).resolve().parent
# Chatterbox's own defaults, used for the built-in voice (founder's choice, 28 Nov 2026: "Built-in voice").
# For a cloned voice, a lower --cfg (e.g. 0.1) follows the recording more closely; 0.0 crashes in
# chatterbox-tts 0.1.7. Foresight's "calmer" 0.4/0.3 gave the founder's clone the wrong accent.
EXAGGERATION, CFG_WEIGHT = 0.5, 0.5
PAUSE_SECONDS = 0.45  # between paragraphs within a scene


class Scene(NamedTuple):
    text: str  # what is read aloud
    kind: Literal["footage", "explainer"]
    caption: str | None = None  # what is shown, when it differs (e.g. a web address)


_HEADING = re.compile(r"^## (\S+)([^\n]*)$", re.M)
_KIND = re.compile(r"\((footage|explainer)\)")
_CAPTION = re.compile(r"<!--\s*caption:\s*(.*?)\s*-->", re.S)
_COMMENT = re.compile(r"[ \t]*<!--.*?-->", re.S)


def text_hash(text: str) -> str:
    """Identifies the words a WAV was rendered from, so stale narration can be named."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def scenes(script: Path) -> dict[str, Scene]:
    """`## <name> (footage|explainer)` headings to their narration, in script order.

    Refuses a heading without a kind, an empty scene, a repeated name and an unclosed comment, so
    no scene vanishes and no comment is read aloud.
    """
    source = script.read_text()
    headings = list(_HEADING.finditer(source))
    found: dict[str, Scene] = {}
    for i, match in enumerate(headings):
        name, rest = match.group(1), match.group(2)
        body = source[match.end() : headings[i + 1].start() if i + 1 < len(headings) else len(source)]
        kind = _KIND.search(rest)
        if not kind:
            raise ValueError(f"scene {name}: the heading needs (footage) or (explainer)")
        if name in found:
            raise ValueError(f"scene {name} appears twice")
        caption = _CAPTION.search(body)
        text = _COMMENT.sub("", body).strip()
        if "<!--" in text or "-->" in text:
            raise ValueError(f"scene {name}: a comment is not closed, so it would be read aloud")
        if not text:
            raise ValueError(f"scene {name} has no narration")
        found[name] = Scene(text=text, kind=kind.group(1), caption=caption.group(1) if caption else None)
    return found


def paragraphs(text: str) -> list[str]:
    return [p.strip() for p in text.split("\n\n") if p.strip()]


def sentence_times(lengths: list[float], texts: list[str], pause: float = PAUSE_SECONDS) -> list[dict[str, Any]]:
    """When each paragraph is spoken, in seconds from the scene's start (the film's captions use it)."""
    times: list[dict[str, Any]] = []
    start = 0.0
    for text, length in zip(texts, lengths, strict=True):
        times.append({"text": text, "from": round(start, 2), "to": round(start + length, 2)})
        start += length + pause
    return times


def load_model() -> Any:
    import torch
    from chatterbox.tts import ChatterboxTTS

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    # The checkpoints were saved on CUDA: map them onto whatever this machine has.
    original = torch.load
    torch.load = lambda *a, **k: original(*a, **{**k, "map_location": torch.device(device)})
    try:
        return ChatterboxTTS.from_pretrained(device=device)
    finally:
        torch.load = original


def render(
    model: Any, text: str, voice: Path | None, out: Path, exaggeration: float, cfg: float
) -> tuple[float, list[float]]:
    """Writes the WAV. Returns its length and the length of each paragraph, in seconds."""
    import torch
    import torchaudio

    pause = torch.zeros(1, int(model.sr * PAUSE_SECONDS))
    parts: list[Any] = []
    lengths: list[float] = []
    for paragraph in paragraphs(text):
        # No voice: Chatterbox reads in its built-in voice.
        prompt = {"audio_prompt_path": str(voice)} if voice else {}
        wav = model.generate(paragraph, exaggeration=exaggeration, cfg_weight=cfg, **prompt)
        parts += [pause, wav.cpu()] if parts else [wav.cpu()]
        lengths.append(float(wav.shape[1] / model.sr))
    audio = torch.cat(parts, dim=1)
    torchaudio.save(str(out), audio, model.sr)
    return float(audio.shape[1] / model.sr), lengths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--voice", type=Path, help="recording (10–20 s) to clone; default: the built-in voice")
    parser.add_argument("--script", type=Path, default=HERE / "script.md")
    parser.add_argument("--out", type=Path, default=HERE / "out" / "audio")
    parser.add_argument("--only", nargs="*", help="scene names to render again (default: all)")
    parser.add_argument("--exaggeration", type=float, default=EXAGGERATION)
    parser.add_argument("--cfg", type=float, default=CFG_WEIGHT)
    args = parser.parse_args()

    todo = scenes(args.script)
    if args.only:
        unknown = set(args.only) - set(todo)
        if unknown:
            parser.error(f"no such scene: {', '.join(sorted(unknown))}")
        todo = {name: todo[name] for name in args.only}
    args.out.mkdir(parents=True, exist_ok=True)
    # Each scene's length, read by the walkthrough so it holds every scene for its line (the video
    # is recorded to the narration, not the other way round).
    lengths_file = args.out / "durations.json"
    lengths = json.loads(lengths_file.read_text()) if lengths_file.exists() else {}
    model = load_model()
    for name, scene in todo.items():
        seconds, spoken = render(model, scene.text, args.voice, args.out / f"{name}.wav", args.exaggeration,
                                 args.cfg)  # fmt: skip
        lengths[name] = {
            "seconds": round(seconds, 2),
            "text_sha": text_hash(scene.text),
            "sentences": sentence_times(spoken, paragraphs(scene.text)),
        }
        lengths_file.write_text(json.dumps(lengths, indent=2, sort_keys=True) + "\n")
        print(f"{name}: {seconds:.1f}s", flush=True)


if __name__ == "__main__":
    main()
