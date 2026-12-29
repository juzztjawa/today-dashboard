"""Audio mode settings (F4 → Alt+4): which device / model Whisper uses, which Claude grades drills.

Stdlib only: read by the dashboard (today_audio_settings.py) and by the transcriber (meetrec_transcribe.py,
a uv script) alike. Stored in ~/.local/share/today/audio-settings.json; read at the start of every
transcription, so a change applies to the next one (a running one keeps its device).
An env var (MEETREC_DEVICE / MEETREC_MODEL / MEETREC_CPU_MODEL / MEETREC_GRADE_MODEL) still overrides, for tests.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

PATH = Path.home() / ".local/share/today/audio-settings.json"

# key: (label, env override, default, [(value, label, hint)])
SETTINGS = {
    "device": ("Whisper runs on", "MEETREC_DEVICE", "gpu", [
        ("gpu", "GPU", "GTX 1650, ≈ 1.1 GB VRAM only while a transcript is made; CUDA error → CPU"),
        ("cpu", "CPU", "keeps the GPU free for games; slower (6 threads, low priority)"),
    ]),
    "gpu_model": ("GPU model", "MEETREC_MODEL", "large-v3-turbo", [
        ("large-v3-turbo", "large-v3-turbo", "most accurate · ≈ 18 s per 70 s of audio"),
        ("medium.en", "medium.en", "English only · between the two"),
        ("small.en", "small.en", "least VRAM · ≈ 17 s per 70 s, less accurate"),
    ]),
    "cpu_model": ("CPU model", "MEETREC_CPU_MODEL", "small.en", [
        ("small.en", "small.en", "≈ 65 s per 70 s of audio"),
        ("medium.en", "medium.en", "more accurate · roughly 3x slower than small.en"),
        ("tiny.en", "tiny.en", "fastest · noticeably less accurate"),
    ]),
    "grade_model": ("Drill grader (Claude)", "MEETREC_GRADE_MODEL", "sonnet", [
        ("sonnet", "Sonnet", "default"),
        ("opus", "Opus", "sharpest feedback · slower, uses more of your usage"),
        ("haiku", "Haiku", "fastest · thinner feedback"),
    ]),
}


def load() -> dict:
    """The saved values (unknown keys / values dropped), defaults filled in. Env does not apply here."""
    try:
        raw = json.loads(PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    out = {}
    for key, (_, _, default, choices) in SETTINGS.items():
        v = raw.get(key) if isinstance(raw, dict) else None
        out[key] = v if v in {c[0] for c in choices} else default
    return out


def get(key: str) -> str:
    """What a transcription uses: env override, else the saved setting, else the default."""
    env = os.environ.get(SETTINGS[key][1])
    return env if env else load()[key]


def save(values: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: values[k] for k in SETTINGS if k in values}, indent=1) + "\n")
    tmp.replace(PATH)
