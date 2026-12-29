#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["faster-whisper>=1.1", "nvidia-cublas-cu12", "nvidia-cudnn-cu12>=9,<10"]
# ///
"""Transcribe one meetrec recording locally (faster-whisper on the GPU, CPU fallback) and write a vault note.

Run by `meetrec stop` as a systemd user unit; by hand: `meetrec transcribe FILE`.

meeting:  channel 0 = Me (mic), channel 1 = Them (speaker monitor), transcribed separately and
          merged by time. A "Me" line that repeats an overlapping "Them" line is the speaker
          leaking into your mic (echo) and is dropped.
practice: mic only, verbatim-ish (a filler-laden prompt keeps "um/uh", which Whisper otherwise
          drops), word timestamps → words per minute, filler words, long pauses. Scores are
          appended to vault Personal/Speech/practice-scores.jsonl for the trend in the dashboard.

GPU: the GTX 1650 runs large-v3-turbo with int8_float16 (≈ 18 s per 70 s of audio, 1.1 GB VRAM; float16 is
3x slower on this card, no tensor cores). faster-whisper (CTranslate2) needs CUDA 12 cuBLAS + cuDNN 9; the system
has CUDA 13, so the CUDA 12 libraries come from the nvidia-* wheels above and are preloaded by path (cuda_libs()).
No GPU / CUDA error → CPU small.en int8 (≈ 65 s per 70 s).

Device, models and the grading Claude come from the Settings tab (F4 → Alt+4, audio_settings.py,
~/.local/share/today/audio-settings.json), read at the start of each run. Env overrides them for tests:
MEETREC_DEVICE (gpu | cpu; cuda = GPU with no CPU fallback), MEETREC_MODEL (GPU model), MEETREC_CPU_MODEL,
MEETREC_GRADE_MODEL. MEETREC_VAULT (default the Obsidian vault).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import shutil
import sys
import tempfile
import time
import traceback
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

import personal_config as pc   # personal/grader-persona.md

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_settings  # noqa: E402  (next to this script; stdlib only)

RATE = 16000
GPU_MODEL = audio_settings.get("gpu_model")
CPU_MODEL = audio_settings.get("cpu_model")
DEVICE = audio_settings.get("device")   # gpu (fallback to CPU) | cpu | cuda (env only: no fallback)
MODEL = CPU_MODEL if DEVICE == "cpu" else GPU_MODEL   # what model() actually loaded; set by model()
ENGINE = "CPU int8" if DEVICE == "cpu" else "GPU int8_float16"
VAULT = Path(os.environ.get("MEETREC_VAULT", Path.home() / "Documents/Obsidian Vault"))
SPEECH_DIR = VAULT / "Personal/Speech"   # everything speech in one folder; F4's Claude tab runs here
MEET_DIR = SPEECH_DIR / "Meetings"
PRACTICE_DIR = SPEECH_DIR / "Practice"
DRILL_DIR = SPEECH_DIR / "Drills"
GRADE_LOG = SPEECH_DIR / "drill-scores.jsonl"
GRADE_MODEL = audio_settings.get("grade_model")
PRACTICE_LOG = Path(os.environ.get("MEETREC_PRACTICE_LOG", SPEECH_DIR / "practice-scores.jsonl"))

# Whisper writes what it thinks you meant. Showing it fillers in the prompt makes it keep them.
FILLER_PROMPT = "Umm, so, uh, I was, like, you know, thinking, hmm, I mean, basically, uh, yeah."
HESITATION = re.compile(r"^(u+m+|u+h+m*|e+r+m*|a+h+|h+m+|m+h*m+|e+h+|uh-huh)$")
CRUTCH_WORDS = {"basically", "actually", "literally", "like", "right"}
PAUSE = 1.5       # seconds of silence between words that counts as a pause
LONG_PARA = 3.0   # a pause this long starts a new paragraph in the practice transcript
BREATH = 0.4      # 0.4 s up to PAUSE: a short pause between ideas (the good kind)


# ---------------------------------------------------------------- io
def meta_path(audio: Path) -> Path:
    return audio.with_suffix(".json")


def load_meta(audio: Path) -> dict:
    try:
        return json.loads(meta_path(audio).read_text())
    except (OSError, ValueError):
        return {"file": str(audio), "mode": "practice" if "practice" in audio.stem else "meeting",
                "start": audio.stat().st_mtime}


def save_meta(audio: Path, meta: dict) -> None:
    p = meta_path(audio)
    tmp = p.with_suffix(f".json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(p)


def channel(audio: Path, ch: int) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-af", f"pan=mono|c0=c{ch}",
                          "-f", "f32le", "-ar", str(RATE), "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def channels(audio: Path) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                          "-of", "csv=p=0", str(audio)], capture_output=True, text=True).stdout.strip()
    return int(out or 1)


def ts(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def mmss(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 60}:{s % 60:02d}"


def notify(title: str, body: str, urgency: str = "normal") -> None:
    subprocess.run(["notify-send", "-a", "meetrec", "-u", urgency, title, body], capture_output=True, check=False)


def frontmatter(**kv) -> str:
    lines = ["---"]
    for k, v in kv.items():
        if isinstance(v, bool):
            lines.append(f"{k}: {str(v).lower()}")
        elif isinstance(v, list):
            lines.append(f"{k}: [{', '.join(v)}]")
        else:
            lines.append(f'{k}: "{v}"' if k in ("title", "summary", "session_id") else f"{k}: {v}")
    return "\n".join(lines + ["---", ""])


def unique(path: Path) -> Path:
    n, p = 2, path
    while p.exists():
        p = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return p


# ---------------------------------------------------------------- whisper
class Progress:
    """Writes meta['progress'] (0..1) every few seconds so the dashboard / Waybar can show it."""

    def __init__(self, audio: Path, meta: dict, total: float):
        self.audio, self.meta, self.total, self.t = audio, meta, max(total, 1.0), 0.0

    def __call__(self, done: float) -> None:
        if time.time() - self.t > 4:
            self.t = time.time()
            self.meta["progress"] = round(min(done / self.total, 0.99), 3)
            save_meta(self.audio, self.meta)


def cuda_libs() -> bool:
    """Load the CUDA 12 cuBLAS / cuDNN 9 from the nvidia-* wheels by full path, so CTranslate2 finds them by name."""
    import ctypes, glob, importlib.util
    ok = False
    for pkg, pats in (("nvidia.cublas", ("libcublasLt.so.12", "libcublas.so.12")), ("nvidia.cudnn", ("libcudnn*.so.9",))):
        spec = importlib.util.find_spec(pkg)
        for d in (spec.submodule_search_locations if spec else []):
            for pat in pats:
                for f in sorted(glob.glob(os.path.join(d, "lib", pat))):
                    ctypes.CDLL(f, mode=ctypes.RTLD_GLOBAL)
                    ok = True
    return ok


_model = None


def model():
    """The GPU model if the device setting is gpu and CUDA works, else the CPU model. Loaded once per run."""
    global _model, MODEL, ENGINE
    if _model is not None:
        return _model
    from faster_whisper import WhisperModel
    if DEVICE != "cpu":
        try:
            if not cuda_libs():
                raise RuntimeError("CUDA 12 libraries not found")
            _model = WhisperModel(GPU_MODEL, device="cuda", compute_type="int8_float16")
            MODEL, ENGINE = GPU_MODEL, "GPU int8_float16"
            return _model
        except Exception as e:
            if DEVICE == "cuda":
                raise
            print(f"GPU unavailable ({type(e).__name__}: {e}); using CPU", file=sys.stderr)
    _model = WhisperModel(CPU_MODEL, device="cpu", compute_type="int8", cpu_threads=min(6, os.cpu_count() or 4))
    MODEL, ENGINE = CPU_MODEL, "CPU int8"
    return _model


def rms_db(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9)) if len(x) else -120.0


# ---------------------------------------------------------------- meeting
def meeting(audio: Path, meta: dict) -> Path:
    n = channels(audio)
    tracks = [("Me", channel(audio, 0))] + ([("Them", channel(audio, 1))] if n > 1 else [])
    total = sum(len(a) for _, a in tracks) / RATE
    prog, done, m = Progress(audio, meta, total), 0.0, model()
    segs: list[dict] = []
    for who, a in tracks:
        if rms_db(a) < -70:   # silent channel (nobody spoke / nothing played): skip the work
            done += len(a) / RATE
            continue
        it, _ = m.transcribe(a, language="en", beam_size=5, vad_filter=True, condition_on_previous_text=False)
        for s in it:
            t = s.text.strip()
            if t:
                segs.append({"who": who, "start": s.start, "end": s.end, "text": t})
            prog(done + s.end)
        done += len(a) / RATE

    them = [s for s in segs if s["who"] == "Them"]
    dropped = 0
    kept = []
    for s in segs:
        if s["who"] == "Me" and any(o["start"] < s["end"] and o["end"] > s["start"] and
                                    SequenceMatcher(None, s["text"].lower(), o["text"].lower()).ratio() >= 0.55
                                    for o in them):
            dropped += 1   # the speaker leaking into the mic
            continue
        kept.append(s)
    kept.sort(key=lambda s: s["start"])
    paras: list[dict] = []
    for s in kept:   # same speaker, under 2 s apart → one paragraph
        if paras and paras[-1]["who"] == s["who"] and s["start"] - paras[-1]["end"] < 2.0:
            paras[-1]["text"] += " " + s["text"]
            paras[-1]["end"] = s["end"]
        else:
            paras.append(dict(s))

    start = datetime.fromtimestamp(meta["start"])
    dur = meta.get("duration") or total / max(len(tracks), 1)
    title = meta.get("title") or f"Meeting {start:%Y-%m-%d %H:%M}"
    slug = re.sub(r"[^a-z0-9]+", "-", (meta.get("title") or "meeting").lower()).strip("-")[:40] or "meeting"
    MEET_DIR.mkdir(parents=True, exist_ok=True)
    note = unique(MEET_DIR / f"{start:%Y-%m-%d}--{slug}-{start:%H%M}.md")
    me_words = sum(len(p["text"].split()) for p in paras if p["who"] == "Me")
    them_words = sum(len(p["text"].split()) for p in paras if p["who"] == "Them")
    body = [frontmatter(title=title, date=f"{start:%Y-%m-%d}", source="manual", session_id="", project="personal",
                        tags=["personal", "meeting", "transcript"],
                        summary=f"Local transcript of a {mmss(dur)} meeting recorded with meetrec "
                                f"(Me = mic, Them = speaker).",
                        refer=True, links=[]),
            f"# {title}", "",
            f"{start:%a %d %b %Y, %H:%M} · {mmss(dur)} long · recorded and transcribed locally with meetrec", "",
            "| | |", "|---|---|",
            f"| Me (mic) | {meta.get('mic_desc', '?')} |",
            f"| Them (speaker) | {meta.get('speaker_desc') or '—'} |",
            f"| Words | Me {me_words} · Them {them_words} |",
            f"| Audio | `{audio}` |",
            f"| Model | faster-whisper `{MODEL}`, {ENGINE} |"]
    if dropped:
        body.append(f"| Echo lines dropped | {dropped} (speaker sound picked up by the mic) |")
    if meta.get("note_err"):
        body.append(f"| Note | {meta['note_err']} |")
    body += ["", "## Transcript", ""]
    if not paras:
        body.append("_(no speech found)_")
    for p in paras:
        body.append(f"**[{ts(p['start'])}] {p['who']}:** {p['text']}")
        body.append("")
    note.write_text("\n".join(body))
    meta["words"] = {"me": me_words, "them": them_words}
    return note


# ---------------------------------------------------------------- practice
def _norm(w: str) -> str:
    return re.sub(r"[^a-z'-]", "", w.lower())


def score(words: list[dict], duration: float) -> dict:
    """words: [{w, start, end}] → counts. Hesitations (um/uh) and crutches (basically, you know)
    are counted separately; 'like' and 'right' count only next to a comma (approximate)."""
    toks = [_norm(w["w"]) for w in words]
    flags = [None] * len(words)
    for i, (w, t) in enumerate(zip(words, toks)):
        raw = w["w"].strip()
        if HESITATION.match(t):
            flags[i] = "hes"
        elif t in ("basically", "actually", "literally"):
            flags[i] = "crutch"
        elif t in ("like", "right") and (raw.endswith(",") or (i and words[i - 1]["w"].strip().endswith(","))):
            flags[i] = "crutch"
    for i in range(len(toks) - 1):
        pair = (toks[i], toks[i + 1])
        prev = toks[i - 1] if i else ""
        if pair == ("you", "know") and prev not in ("do", "did", "does", "don't", "if"):
            flags[i] = flags[i + 1] = "crutch"
        elif pair in (("i", "mean"), ("kind", "of"), ("sort", "of")):
            flags[i] = flags[i + 1] = "crutch"
    counts: dict[str, int] = {}
    for i, f in enumerate(flags):
        if f == "hes":
            counts[toks[i]] = counts.get(toks[i], 0) + 1
    i = 0
    while i < len(flags):   # count phrases once
        if flags[i] == "crutch":
            j = i + 1 if (i + 1 < len(flags) and flags[i + 1] == "crutch" and
                          (toks[i], toks[i + 1]) in (("you", "know"), ("i", "mean"), ("kind", "of"),
                                                     ("sort", "of"))) else i
            key = " ".join(toks[i:j + 1])
            counts[key] = counts.get(key, 0) + 1
            i = j + 1
        else:
            i += 1
    gaps = [(words[i + 1]["start"] - words[i]["end"], words[i]["end"]) for i in range(len(words) - 1)]
    pauses = [g for g in gaps if g[0] >= PAUSE]
    breaths = sum(1 for g, _ in gaps if BREATH <= g < PAUSE)
    speech = (words[-1]["end"] - words[0]["start"] - sum(g for g, _ in pauses)) if words else 0.0
    real = sum(1 for f in flags if f != "hes")
    hes = sum(1 for f in flags if f == "hes")
    crutch = sum(v for k, v in counts.items() if not HESITATION.match(k.replace(" ", "")))
    mins = max(duration / 60, 1e-6)
    return {"flags": flags, "counts": counts, "pauses": pauses, "duration": duration, "words": real,
            "wpm": round(real / mins), "wpm_speaking": round(real / max(speech / 60, 1e-6)) if speech > 0 else 0,
            "hesitations": hes, "crutches": crutch, "fillers_per_min": round((hes + crutch) / mins, 1),
            "long_pauses": len(pauses), "longest_pause": round(max((g for g, _ in pauses), default=0.0), 1),
            "short_pauses_per_min": round(breaths / mins, 1)}


def practice(audio: Path, meta: dict) -> Path:
    a = channel(audio, 0)
    duration = len(a) / RATE
    prog = Progress(audio, meta, duration)
    it, _ = model().transcribe(a, language="en", beam_size=5, word_timestamps=True, vad_filter=False,
                               initial_prompt=FILLER_PROMPT, condition_on_previous_text=False)
    words = []
    for s in it:
        for w in s.words or []:
            if w.word.strip():
                words.append({"w": w.word.strip(), "start": w.start, "end": w.end})
        prog(s.end)
    sc = score(words, duration)

    prev = None
    try:
        lines = PRACTICE_LOG.read_text().splitlines()
        prev = json.loads(lines[-1]) if lines else None
    except (OSError, ValueError):
        pass

    # transcript: fillers ==highlighted==, pauses marked, long pauses start a paragraph
    out, line = [], []
    for i, w in enumerate(words):
        tok = f"=={w['w']}==" if sc["flags"][i] else w["w"]
        line.append(tok)
        if i + 1 < len(words):
            gap = words[i + 1]["start"] - w["end"]
            if gap >= LONG_PARA:
                out.append(" ".join(line) + f" *(⏸ {gap:.1f}s)*")
                line = []
            elif gap >= PAUSE:
                line.append(f"*(⏸ {gap:.1f}s)*")
    if line:
        out.append(" ".join(line))

    start = datetime.fromtimestamp(meta["start"])
    drill = meta.get("drill")
    title = meta.get("title") or f"Speech practice {start:%Y-%m-%d %H:%M}"
    folder = DRILL_DIR if drill else PRACTICE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    note = unique(folder / (f"{start:%Y-%m-%d}--drill-{drill['id']}-{start:%H%M}.md" if drill else
                            f"{start:%Y-%m-%d}--speech-practice-{start:%H%M}.md"))

    def delta(key: str, better_low: bool) -> str:
        if not prev or key not in prev:
            return ""
        d = sc[key] - prev[key]
        if not d:
            return " (=)"
        good = (d < 0) == better_low
        return f" ({'+' if d > 0 else ''}{d:g} {'✓' if good else '✗'})"

    top = sorted(sc["counts"].items(), key=lambda kv: -kv[1])
    body = [frontmatter(title=title, date=f"{start:%Y-%m-%d}", source="manual", session_id="", project="personal",
                        tags=["personal", "speech-practice", "communication"] + (["speech-drill"] if drill else []),
                        summary=f"Speech practice, {mmss(duration)} long: {sc['wpm']} wpm, "
                                f"{sc['fillers_per_min']} fillers/min, {sc['long_pauses']} long pauses.",
                        refer=True, links=[]),
            f"# {title}", "",
            f"{start:%a %d %b %Y, %H:%M} · {mmss(duration)} long · mic: {meta.get('mic_desc', '?')}", "",
            "| Score | This time | vs last |", "|---|---|---|",
            f"| Words per minute (overall) | {sc['wpm']} | {delta('wpm', False).strip(' ()') or '—'} |",
            f"| Words per minute (while speaking) | {sc['wpm_speaking']} | "
            f"{delta('wpm_speaking', False).strip(' ()') or '—'} |",
            f"| Fillers per minute | {sc['fillers_per_min']} | {delta('fillers_per_min', True).strip(' ()') or '—'} |",
            f"| um / uh (hesitations) | {sc['hesitations']} | {delta('hesitations', True).strip(' ()') or '—'} |",
            f"| Crutch words | {sc['crutches']} | {delta('crutches', True).strip(' ()') or '—'} |",
            f"| Pauses ≥ {PAUSE:g}s | {sc['long_pauses']} (longest {sc['longest_pause']}s) | "
            f"{delta('long_pauses', True).strip(' ()') or '—'} |",
            f"| Short pauses per min (0.4–1.5 s, between ideas) | {sc['short_pauses_per_min']} | "
            f"{delta('short_pauses_per_min', False).strip(' ()') or '—'} |", "",
            "Conversational English is usually 130–160 wpm while speaking. Under ~2 fillers a minute sounds fluent.",
            "Counts are approximate: Whisper still drops some fillers, and *like* / *right* count only next to a comma.",
            ""]
    if top:
        body += ["**Fillers:** " + " · ".join(f"{k} ×{v}" for k, v in top), ""]
    if drill:
        body += [f"## The {'brief' if drill.get('brief') else 'question'}", ""]
        if drill.get("brief"):
            body += [f"**{drill['speaker']}** said:", "", f"> {drill['brief']}", "",
                     "**Points to catch:**", *(f"- [ ] {p}" for p in drill["points"]), ""]
        body += [f"**Task:** {drill['ask']}", "", "**A full answer covers:**",
                 *(f"- [ ] {c}" for c in drill["cover"]), "",
                 "## Feedback", "", "_Not graded yet: press **g** on this recording in F4 (the Claude tab grades it)._",
                 ""]
    body += ["## Transcript", "", *(p + "\n" for p in out or ["_(no speech found)_"]),
             f"_Audio: `{audio}` · model faster-whisper `{MODEL}` ({ENGINE})_"]
    note.write_text("\n".join(body))

    row = {k: sc[k] for k in ("duration", "words", "wpm", "wpm_speaking", "hesitations", "crutches",
                              "fillers_per_min", "long_pauses", "longest_pause")}
    row.update({"date": f"{start:%Y-%m-%d %H:%M}", "start": meta["start"], "file": str(audio), "note": str(note),
                "counts": sc["counts"], "short_pauses_per_min": sc["short_pauses_per_min"]})
    if drill:
        row.update(drill=drill["id"], kind=drill["kind"])
    PRACTICE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with PRACTICE_LOG.open("a") as f:
        f.write(json.dumps(row) + "\n")
    meta["score"] = {k: row[k] for k in ("wpm", "wpm_speaking", "fillers_per_min", "hesitations", "crutches",
                                         "long_pauses", "short_pauses_per_min")}
    return note


# ---------------------------------------------------------------- grading (drills): a background Claude
GRADER = pc.text("grader-persona.md") + """ Grade what they SAID: the transcript is from Whisper; ==word== \
marks a filler and *(⏸ 1.6s)* a pause. Be specific and honest, not generous. Never invent achievements or \
facts they didn't mention.

Output Markdown only, exactly these parts in this order, no preamble:

| Skill | /10 | Why (one line) |
|---|---|---|
rows: Structure, Coverage, Clarity, Grammar, Vocabulary, Delivery, **Overall**

(client playback cards only) **Points caught:** one `- [x]` / `- [ ]` line per point to catch; for a wrong \
fact write ✗ and the correct fact.
**What landed:** 1–2 lines.
**Top 3 fixes:** numbered; each quotes their words → a better way to say it → why it matters to the listener.
**Grammar & word choice:** up to 5 bullets, "their words" → better.
**Say it like this:** a model answer in their voice, spoken style, about the card's target length, using only \
details they gave (neutral placeholders otherwise), with " / " where they should pause.
**Next attempt, focus on:** one thing.

Then one last line, alone:
SCORES {"structure": n, "coverage": n, "clarity": n, "grammar": n, "vocabulary": n, "delivery": n, "overall": n, "focus": "<8 words max>", "story": "<the example they used, 2-5 words>"}

Scoring: structure = the card's shape, in order, headline first. coverage = the checklist (client playback: \
points caught; wrong facts count against). clarity = one idea per sentence, no run-ons, followable first \
time. delivery = from the numbers: 130–160 wpm while speaking, under 2 fillers/min, about 6+ short pauses \
per minute between ideas, few long pauses mid-sentence. overall = your judgment, not an average.

Replays: they answer the same card many times, often with a DIFFERENT story or example (e.g. three different \
bugs for "hardest bug"). "story" names the example they used this time in 2-5 words ("rotated-scan OCR bug", \
"Bedrock timeout at peak"). If it is the same story as an earlier attempt, reuse that label exactly, and say \
in "What landed" what improved or didn't since that attempt. A different story is never a fault: compare \
only with attempts of the same story. For client cards the scenario is fixed: story = "same brief"."""

SECTION = re.compile(r"(## Feedback\n\n)(.*?)(\n## Transcript)", re.S)


def grade(note: Path, meta: dict) -> dict:
    """Ask a background `claude -p` (no tools) to grade the attempt; put the feedback in the note and a
    row in drill-scores.jsonl. Returns the scores row. Raises on failure."""
    exe = os.environ.get("MEETREC_CLAUDE") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    if not Path(exe).exists():
        raise RuntimeError("claude not found (set MEETREC_CLAUDE)")
    drill, text = meta["drill"], note.read_text()
    transcript = text.split("## Transcript", 1)[1].rsplit("_Audio:", 1)[0].strip() if "## Transcript" in text else ""
    if not transcript or "no speech found" in transcript:
        raise RuntimeError("no speech in the recording")
    prev = []
    try:
        prev = [r for r in map(json.loads, GRADE_LOG.read_text().splitlines())
                if r.get("drill") == drill["id"] and r.get("note") != str(note)][-8:]
    except (OSError, ValueError):
        pass
    s = meta.get("score", {})
    card = [f"Card ({drill['kind']}): {drill['title']}. Target length about {drill.get('seconds', 90)} s."]
    if drill.get("brief"):
        card += [f"The client ({drill['speaker']}) said:", drill["brief"], "Points to catch:",
                 *(f"- {x}" for x in drill["points"])]
    card += [f"Task: {drill['ask']}", "A full answer covers, in this order:", *(f"- {x}" for x in drill["cover"])]
    prompt = "\n".join(card + [
        "", f"Delivery numbers: {meta.get('duration', 0):.0f} s long, {s.get('wpm_speaking', '?')} wpm while "
            f"speaking, {s.get('fillers_per_min', '?')} fillers/min, {s.get('short_pauses_per_min', '?')} short "
            f"pauses/min, {s.get('long_pauses', '?')} pauses ≥ 1.5 s.",
        *(["Earlier attempts of this card:", *(f"- {r['date']}: story '{r.get('story') or '?'}', overall "
                                                f"{r.get('overall')}, focus was '{r.get('focus', '')}'" for r in prev)]
          if prev else []),
        "", "Transcript:", transcript])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_"))}
    r = subprocess.run([exe, "-p", "--model", GRADE_MODEL, "--tools", "", "--no-session-persistence",
                        "--strict-mcp-config", "--append-system-prompt", GRADER],
                       input=prompt, capture_output=True, text=True, timeout=300, env=env, cwd=tempfile.gettempdir())
    out = r.stdout.strip()
    lines = out.splitlines()
    idx = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip().startswith("SCORES")), None)
    if r.returncode or idx is None:
        raise RuntimeError(f"claude exit {r.returncode}: {(r.stderr or out).strip()[-300:]}")
    scores = json.loads(lines[idx].strip()[len("SCORES"):].strip())
    feedback = "\n".join(lines[:idx]).strip()
    stamp = f"\n\n_Graded {datetime.now():%Y-%m-%d %H:%M} by a background Claude ({GRADE_MODEL}). " \
            "Discuss it: F4 → Claude tab._\n"
    new, n = SECTION.subn(lambda m: m.group(1) + feedback + stamp + m.group(3), text, count=1)
    if not n:
        new = text + "\n## Feedback\n\n" + feedback + stamp
    note.write_text(new)
    row = {"date": f"{datetime.now():%Y-%m-%d %H:%M}", "note": str(note), "drill": drill["id"], "kind": drill["kind"],
           **{k: scores.get(k) for k in ("structure", "coverage", "clarity", "grammar", "vocabulary", "delivery",
                                         "overall", "focus", "story")}, "model": GRADE_MODEL}
    GRADE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with GRADE_LOG.open("a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def run_grade(audio: Path, meta: dict) -> None:
    meta.update(grade_status="grading")
    meta.pop("grade_error", None)
    save_meta(audio, meta)
    try:
        row = grade(Path(meta["note"]), meta)
    except Exception as e:
        meta.update(grade_status="error", grade_error=f"{type(e).__name__}: {e}"[:400])
        save_meta(audio, meta)
        notify("Drill grading failed", meta["grade_error"], "normal")
        return
    meta.update(grade_status="done", grade=row)
    save_meta(audio, meta)
    notify(f"★ {row.get('overall')}/10 · {meta['drill']['title']}", f"next: {row.get('focus', '')}")


# ---------------------------------------------------------------- dictation
# SUPER+Z → /transcript. Normally streamed by meetrec_dictd.py (model kept warm, pieces transcribed at pauses
# while he talks); this file's main() is the one-shot fallback. Both end in finish_dictation().
DICTATE_VOCAB = "Claude Code, Hyprland, Textual, meetrec, Whisper, Obsidian vault, dashboard, workspace, Python, Bedrock, RAG."
DICT_LOG = SPEECH_DIR / "dictation-scores.jsonl"   # separate from practice-scores: thinking aloud ≠ performing
STAT_KEYS = ("words", "wpm", "wpm_speaking", "hesitations", "crutches", "fillers_per_min", "long_pauses",
             "longest_pause", "short_pauses_per_min")


# Two passes, because one can't do both (tested 2026-12-26 on a 59 s clip): the filler prompt that keeps um/uh
# makes Whisper verbatim and hurts the words ("speech practice" → "pitch practice", an invented last sentence).
def dictate_text(a: np.ndarray, context: str = "") -> str:
    """The words Claude reads: beam 5, vocab prompt + the previous piece's last words (consistent across cuts)."""
    it, _ = model().transcribe(a, language="en", beam_size=5, vad_filter=True,
                               initial_prompt=" ".join(x for x in (DICTATE_VOCAB, context) if x),
                               condition_on_previous_text=False)
    return " ".join(t for t in (seg.text.strip() for seg in it) if t)


def dictate_words(a: np.ndarray, offset: float = 0.0) -> list[dict]:
    """Stats only: verbatim (filler prompt), word timings, beam 1 (cheap; exact words don't matter here)."""
    it, _ = model().transcribe(a, language="en", beam_size=1, word_timestamps=True, vad_filter=False,
                               initial_prompt=FILLER_PROMPT, condition_on_previous_text=False,
                               hallucination_silence_threshold=2.0)
    return [{"w": w.word.strip(), "start": w.start + offset, "end": w.end + offset}
            for seg in it for w in (seg.words or []) if w.word.strip()]


def clean_text(words: list[dict]) -> str:
    """The message for Claude: hesitations (um/uh) removed, everything else as said."""
    t = " ".join(w["w"] for w in words if not HESITATION.match(_norm(w["w"])))
    t = re.sub(r"\s+([,.?!])", r"\1", t)
    t = re.sub(r"([,.?!])[,]+", r"\1", t).lstrip(" ,")
    t = re.sub(r"([.?!]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)   # "Uh, so" → "So"
    return t[:1].upper() + t[1:]


def finish_dictation(audio: Path, meta: dict, words: list[dict], duration: float, t_end: float,
                     engine: str = "", text: str | None = None) -> dict:
    """Text + stats into the recording's json, a row in dictation-scores.jsonl, clipboard, notification.
    text: from dictate_text(); words (verbatim pass) give the stats and text_raw."""
    words = sorted(words, key=lambda w: w["start"])
    text = (clean_text([{"w": x} for x in text.split()]) if text is not None else clean_text(words)).strip()
    sc = score(words, duration) if words else None
    stats = {k: sc[k] for k in STAT_KEYS} | {"counts": sc["counts"]} if sc else {}
    latency = round(time.time() - t_end, 1)
    meta.update(status="done", text=text, text_raw=" ".join(w["w"] for w in words), score=stats,
                model=engine or f"{MODEL} ({ENGINE})", transcribed_in=latency)
    for k in ("progress", "error"):
        meta.pop(k, None)
    save_meta(audio, meta)
    if text and shutil.which("wl-copy"):
        try:   # wl-copy forks a daemon that serves the clipboard: don't hold its pipes or wait for it
            subprocess.Popen(["wl-copy", "--", text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass
    if stats:
        row = {"date": f"{datetime.fromtimestamp(meta['start']):%Y-%m-%d %H:%M}", "file": str(meta_path(audio)),
               "duration": round(duration, 1), "latency": latency} | {k: stats[k] for k in STAT_KEYS}
        try:
            with DICT_LOG.open("a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass
    head = (f"{stats['wpm_speaking']} wpm · {stats['fillers_per_min']} fillers/min · ready in {latency:g} s\n"
            if stats else "")
    notify("✓ Dictation ready (copied)", head + ((text[:160] + ("…" if len(text) > 160 else "")) or "(no speech found)"))
    return meta


# ---------------------------------------------------------------- main
def main() -> int:
    audio = Path(sys.argv[1]).expanduser().resolve()
    meta = load_meta(audio)
    if "--grade" in sys.argv[2:]:   # re-grade only (transcript already there)
        run_grade(audio, meta)
        return 0 if meta.get("grade_status") == "done" else 1
    meta.update(status="transcribing", progress=0.0, model=MODEL)
    meta.pop("error", None)
    save_meta(audio, meta)
    t0 = time.time()
    if meta.get("mode") == "dictate":   # fallback: the streaming daemon (meetrec_dictd.py) wasn't there
        try:
            a = channel(audio, 0)
            speech = rms_db(a) > -70
            text, words = (dictate_text(a), dictate_words(a)) if speech else ("", [])
            meta = finish_dictation(audio, meta, words, len(a) / RATE, meta.get("end") or t0, text=text)
        except Exception as e:
            meta.update(status="error", error=f"{type(e).__name__}: {e}")
            save_meta(audio, meta)
            traceback.print_exc()
            notify("Dictation failed", meta["error"], "critical")
            return 1
        print(meta["text"])
        return 0
    try:
        note = practice(audio, meta) if meta.get("mode") == "practice" else meeting(audio, meta)
    except Exception as e:
        meta.update(status="error", error=f"{type(e).__name__}: {e}")
        meta.pop("progress", None)
        save_meta(audio, meta)
        traceback.print_exc()
        notify("Transcription failed", meta["error"], "critical")
        return 1
    meta.update(status="done", note=str(note), transcribed_in=round(time.time() - t0), model=f"{MODEL} ({ENGINE})")
    meta.pop("progress", None)
    save_meta(audio, meta)
    extra = ""
    if meta.get("score"):
        s = meta["score"]
        extra = f"\n{s['wpm']} wpm · {s['fillers_per_min']} fillers/min · {s['long_pauses']} long pauses"
    notify("✓ Transcript ready", f"{note.name}{extra}" + ("\nClaude is grading it…" if meta.get("drill") else ""))
    print(note)
    if meta.get("drill") and not os.environ.get("MEETREC_NO_GRADE"):
        run_grade(audio, meta)
    return 0


if __name__ == "__main__":
    sys.exit(main())
