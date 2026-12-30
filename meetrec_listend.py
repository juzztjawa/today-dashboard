#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["faster-whisper>=1.1", "nvidia-cublas-cu12", "nvidia-cudnn-cu12>=9,<10"]
# ///
"""meetrec listener mode: one session process per listening recording (`meetrec listen`, F4 → l).

ffmpeg records only what the speaker plays (the default sink's monitor, no mic) and writes a raw copy
(s16le, 16 kHz mono) to $XDG_RUNTIME_DIR/meetrec/listen.pcm. This process follows that file and, once a second,
asks the chosen media player (MPRIS via playerctl) for its status, position and title. That timeline maps every
second of recorded audio to a position in the video, which gives:

- timestamps in video time ([4:10] = 4:10 into the video), not recording time;
- rewinds: the position jumps back → the range is listed under "Parts you replayed" (he replays what he didn't
  follow), and the audio heard again is not transcribed twice (≥ 60 % of a segment's video range already
  covered = a replay, dropped). Without a player it falls back to text similarity with recent lines;
- audio while the player is paused is ignored (notification sounds etc.).

Transcription runs whenever playback pauses (and every CHUNK_MAX s of new audio otherwise), with the model kept
loaded for the session, so the note fills in while he watches. Frames: the source window is captured every
FRAME_EVERY s while playing, and on pause / rewind / flag (`grim -T <window id>`, works on hidden workspaces;
identical frames are skipped). `meetrec flag` (SUPER+X) marks the last FLAG_BACK s as "didn't catch".

Output: vault Personal/Speech/Listening/YYYY-MM-DD--<title>-HHMM.md, frames in Listening/attachments/<recording>/,
the timeline in ~/.local/share/today/recordings/<recording>.timeline.jsonl (re-transcribe: --oneshot FILE).
Live state for the dashboard: $XDG_RUNTIME_DIR/meetrec/listen.json. Logs: journalctl --user -u 'meetrec-listen-*'.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import meetrec_transcribe as mt  # noqa: E402
import wl_toplevels  # noqa: E402


def _load_meetrec():
    loader = importlib.machinery.SourceFileLoader("meetrec", str(HERE / "meetrec"))
    spec = importlib.util.spec_from_loader("meetrec", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


mr = _load_meetrec()

RATE = 16000
BPS = RATE * 2                    # bytes per second of s16le mono
POLL = 1.0                        # player poll interval (s)
FRAME_EVERY = float(os.environ.get("MEETREC_FRAME_EVERY", 30))
CHUNK_MAX = 120.0                 # transcribe at least this often (s of new audio) even with no pause
FLAG_BACK = 15.0                  # a flag marks this many seconds back
DEBUG = bool(os.environ.get("MEETREC_LISTEN_DEBUG"))   # log every phrase: KEEP / drop (replay) / skip (paused)
REPLAY_COVER = 0.6                # share of a segment's video range already heard → it is a replay
LISTEN_DIR = mt.SPEECH_DIR / "Listening"
ATTACH = LISTEN_DIR / "attachments"


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def clean_title(t: str) -> str:
    return re.sub(r"\.(mp4|webm|mkv|mov|mp3|m4a|wav|ogg)$", "", (t or "").strip(), flags=re.I)


def mmss(sec: float | None) -> str:
    if sec is None:
        return "?"
    s = int(max(sec, 0))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def overlap(a0: float, a1: float, ivs: list[list[float]]) -> float:
    return sum(max(0.0, min(a1, b1) - max(a0, b0)) for b0, b1 in ivs)


def add_interval(ivs: list[list[float]], a0: float, a1: float) -> None:
    ivs.append([a0, a1])
    ivs.sort()
    merged = [ivs[0]]
    for b0, b1 in ivs[1:]:
        if b0 <= merged[-1][1] + 0.5:
            merged[-1][1] = max(merged[-1][1], b1)
        else:
            merged.append([b0, b1])
    ivs[:] = merged


class Session:
    def __init__(self, flac: Path, meta: dict):
        self.flac, self.meta = flac, meta
        src = meta.get("source") or {}
        self.player: str | None = src.get("player")
        self.win: dict | None = src.get("window") or None
        self.default_title = clean_title(meta.get("title") or "")
        self.lock = threading.RLock()
        self.timeline: list[dict] = []    # {t (audio s), wall, status, pos, title}
        self.frames: list[dict] = []      # {t, pos, title, file (vault-relative), why}
        self.flags: list[dict] = []       # {t, pos, title}
        self.rewinds: list[dict] = []     # {t, title, back_to, was}
        self.segs: list[dict] = []        # kept: {t0, t1, title, p0, p1, text}
        self.replayed: list[dict] = []    # dropped as heard-again
        self.covered: dict[str, list[list[float]]] = {}
        self.context: dict[str, str] = {}
        self.audio = bytearray()          # s16le from self.buf_start (s)
        self.buf_start = 0.0
        self.audio_len = 0.0
        self.done = 0.0                   # audio transcribed up to here (s)
        self.rate = 1.0                   # playback speed estimate (1.5x courses)
        self.busy = False
        self.ready = False
        self.last_hash = ""
        self.last_frame_t = -1e9
        self.last_resolve = 0.0
        self.misses = 0
        self.gpu_s = 0.0
        start = datetime.fromtimestamp(meta["start"])
        self.start = start
        self.stem = flac.stem
        self.frame_dir = ATTACH / self.stem
        if meta.get("note"):
            self.note = Path(meta["note"])
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", (self.default_title or "listening").lower()).strip("-")[:40] or "listening"
            LISTEN_DIR.mkdir(parents=True, exist_ok=True)
            self.note = mt.unique(LISTEN_DIR / f"{start:%Y-%m-%d}--{slug}-{start:%H%M}.md")
        self.tl_file = flac.with_suffix(".timeline.jsonl")

    # ------------------------------------------------------------ timeline
    def sample(self, t: float, wall: float) -> dict | None:
        """None = skip this poll: playerctl can time out under disk load, so the player counts as gone only
        after 3 misses in a row."""
        st = mr.player_state(self.player) if self.player else None
        if self.player and st is None:
            self.misses += 1
            if self.misses < 3:
                return None
            return {"t": t, "wall": wall, "status": "Gone", "pos": None, "title": ""}
        self.misses = 0
        if st is None:
            return {"t": t, "wall": wall, "status": "Playing", "pos": None, "title": self.default_title}
        return {"t": t, "wall": wall, "status": st["status"], "pos": st["pos"], "title": clean_title(st["title"]),
                "length": st.get("length")}

    def add_sample(self, s: dict) -> list[str]:
        """Append a timeline sample; returns events: pause / rewind / play."""
        ev = []
        with self.lock:
            prev = self.timeline[-1] if self.timeline else None
            self.timeline.append(s)
        try:
            with self.tl_file.open("a") as f:
                f.write(json.dumps({k: round(v, 3) if isinstance(v, float) else v for k, v in s.items()}) + "\n")
        except OSError:
            pass
        if not prev:
            return ev
        if prev["status"] == "Playing" and s["status"] != "Playing":
            ev.append("pause")
        if prev["status"] != "Playing" and s["status"] == "Playing":
            ev.append("play")
        if s["pos"] is not None and prev["pos"] is not None and s["title"] == prev["title"]:
            dt = max(s["t"] - prev["t"], 0.0)
            dpos = s["pos"] - prev["pos"]
            was = prev["pos"] + (dt * self.rate if prev["status"] == "Playing" else 0.0)
            if dpos < -1.5:
                with self.lock:
                    self.rewinds.append({"t": s["t"], "title": s["title"], "back_to": s["pos"],
                                         "was": round(was, 2)})
                ev.append("rewind")
                log(f"rewind {mmss(was)} → {mmss(s['pos'])}")
            elif prev["status"] == s["status"] == "Playing" and dt > 0.5 and 0 < dpos <= 4 * dt:
                self.rate = 0.8 * self.rate + 0.2 * (dpos / dt)
        return ev

    def at(self, t: float) -> dict:
        """Audio time → {title, pos (video s or None), playing}."""
        with self.lock:
            tl = self.timeline
            if not tl:
                return {"title": self.default_title, "pos": None, "playing": True}
            lo, hi = 0, len(tl) - 1
            if t < tl[0]["t"]:
                i = 0
            else:
                while lo < hi:             # last sample with s.t ≤ t
                    mid = (lo + hi + 1) // 2
                    if tl[mid]["t"] <= t:
                        lo = mid
                    else:
                        hi = mid - 1
                i = lo
            s = tl[i]
            n = tl[i + 1] if i + 1 < len(tl) else None
        playing = s["status"] == "Playing" or (s["status"] == "Gone" and not self.player)
        if s["pos"] is None:
            return {"title": s["title"] or self.default_title, "pos": None, "playing": playing}
        title = s["title"] or self.default_title
        # a jump (rewind / seek / next video) between these two polls: the audio after the halfway point (where
        # cut_points() cuts) belongs to the new position, counted back from the next poll
        if n and n["pos"] is not None and n["t"] > s["t"]:
            dt = n["t"] - s["t"]
            dpos = n["pos"] - s["pos"]
            jumped = n["title"] != s["title"] or dpos < -1.5 or dpos > dt * max(self.rate, 1.0) * 1.5 + 3
            if jumped and t >= s["t"] + dt / 2:   # >=: the cut instant starts the new side
                n_play = n["status"] == "Playing"
                return {"title": n["title"] or self.default_title, "playing": n_play,
                        "pos": max(n["pos"] - (n["t"] - t) * self.rate, 0.0) if n_play else n["pos"]}
        # a play / pause inside a gap between polls (the first gap can be 20 s): place it from the positions
        if (n and n["pos"] is not None and n["title"] == s["title"] and n["t"] > s["t"]
                and 0 <= n["pos"] - s["pos"] <= (n["t"] - s["t"]) * 3 + 0.5):
            moved = (n["pos"] - s["pos"]) / max(self.rate, 0.1)
            if not playing and n["status"] == "Playing":      # started at n.t - moved
                t_play = n["t"] - moved
                return {"title": title, "pos": s["pos"] + max(t - t_play, 0) * self.rate, "playing": t >= t_play}
            if playing and n["status"] != "Playing":          # stopped at s.t + moved
                t_stop = s["t"] + moved
                return {"title": title, "pos": min(s["pos"] + (t - s["t"]) * self.rate, n["pos"]),
                        "playing": t <= t_stop}
        pos = s["pos"]
        if playing:
            dt = t - s["t"]
            if (n and n["pos"] is not None and n["title"] == s["title"] and n["status"] == "Playing"
                    and n["t"] > s["t"] and 0 <= n["pos"] - s["pos"] <= 3 * (n["t"] - s["t"]) + 0.5):
                pos = s["pos"] + (n["pos"] - s["pos"]) * dt / (n["t"] - s["t"])
            else:
                pos = s["pos"] + dt * self.rate
        return {"title": s["title"] or self.default_title, "pos": pos, "playing": playing}

    def pos_near(self, t: float, within: float = 6.0) -> tuple[str, float | None]:
        """at(t), but if the player didn't answer then, the nearest sample that has a position."""
        w = self.at(t)
        if w["pos"] is not None:
            return w["title"], w["pos"]
        with self.lock:
            near = [x for x in self.timeline if x["pos"] is not None and abs(x["t"] - t) <= within]
        if not near:
            return w["title"], None
        x = min(near, key=lambda x: abs(x["t"] - t))
        return x["title"], x["pos"] + (t - x["t"] if x["status"] == "Playing" else 0.0)

    def t_for_wall(self, wall: float) -> float:
        with self.lock:
            if not self.timeline:
                return self.audio_len
            s = min(self.timeline, key=lambda x: abs(x["wall"] - wall))
        return max(0.0, s["t"] + (wall - s["wall"]))

    # ------------------------------------------------------------ frames
    def capture(self, why: str) -> None:
        if not self.win or not self.win.get("id") or not shutil.which("grim"):
            return
        t = self.audio_len
        where = self.at(t)
        tmp = Path(tempfile.gettempdir()) / f"listen-{os.getpid()}.jpg"
        r = subprocess.run(["grim", "-T", self.win["id"], "-t", "jpeg", "-q", "75", str(tmp)],
                           capture_output=True, text=True, timeout=15)
        if r.returncode or not tmp.exists():
            if time.time() - self.last_resolve > 60:   # the app restarted → new id; find it again
                self.last_resolve = time.time()
                w = wl_toplevels.find(self.win.get("app_id", ""), self.win.get("pid"), self.win.get("id", ""))
                if w and w["id"] != self.win.get("id"):
                    log(f"window id {self.win.get('id')} → {w['id']}")
                    self.win = w
            return
        data = tmp.read_bytes()
        h = hashlib.sha1(data).hexdigest()
        self.last_frame_t = t
        if h == self.last_hash and why == "timer":
            tmp.unlink(missing_ok=True)
            return
        self.last_hash = h
        self.frame_dir.mkdir(parents=True, exist_ok=True)
        label = (mmss(where["pos"]) if where["pos"] is not None else "t" + mmss(t)).replace(":", "m") + "s"
        out = mt.unique(self.frame_dir / f"{label}-{why}.jpg")
        shutil.move(str(tmp), out)
        with self.lock:
            self.frames.append({"t": round(t, 2), "pos": where["pos"], "title": where["title"],
                                "file": str(out.relative_to(mt.VAULT)), "why": why})

    # ------------------------------------------------------------ transcription
    def cut_points(self, start: float, end: float) -> list[float]:
        """Audio times in (start, end) where playback jumped (rewind, seek, another video). The audio is continuous
        across a jump, so Whisper would happily return one segment holding the original and the replay; cutting
        there keeps every segment on one side of it. The jump is between two polls: cut halfway."""
        cuts = []
        with self.lock:
            tl = [x for x in self.timeline if start - 2 <= x["t"] <= end + 2]
        for p, x in zip(tl, tl[1:]):
            if p["pos"] is None or x["pos"] is None:
                continue
            dt = max(x["t"] - p["t"], 0.0)
            dpos = x["pos"] - p["pos"]
            jumped = x["title"] != p["title"] or dpos < -1.5 or dpos > dt * max(self.rate, 1.0) * 1.5 + 3
            c = p["t"] + dt / 2
            if jumped and start + 0.3 < c < end - 0.3:
                cuts.append(c)
        return sorted(cuts)

    def transcribe_upto(self, end: float, safe_end: bool) -> None:
        """Transcribe audio [done, end), in pieces split at every jump in playback. safe_end: the audio really ends
        there (pause / stop), so the last segment is complete; otherwise a segment touching the edge waits for the
        next chunk."""
        for c in self.cut_points(self.done, end):
            self._transcribe_piece(c, True)
        self._transcribe_piece(end, safe_end)

    def _transcribe_piece(self, end: float, safe_end: bool) -> None:
        with self.lock:
            a0 = int((self.done - self.buf_start) * BPS) // 2 * 2
            a1 = int((end - self.buf_start) * BPS) // 2 * 2
            raw = bytes(self.audio[max(a0, 0):max(a1, 0)])
        if len(raw) < BPS // 2:   # under half a second: nothing to do yet
            if safe_end:
                self.done = max(self.done, end)
            return
        a = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
        dur = len(a) / RATE
        base = self.done
        if mt.rms_db(a) < -65:   # silence (paused / nothing playing)
            segs = []
        else:
            title_now = self.at(base)["title"]
            t = time.time()
            it, _ = mt.model().transcribe(a, language="en", beam_size=5, vad_filter=True, word_timestamps=True,
                                          condition_on_previous_text=False,
                                          initial_prompt=self.context.get(title_now) or None)
            segs = [s for s in it if s.text.strip()]
            self.gpu_s += time.time() - t
            log(f"chunk {mmss(base)}–{mmss(base + dur)} ({dur:.0f} s): {len(segs)} segments in {time.time() - t:.1f} s")
        new_done = end if safe_end else base + dur   # exact: byte rounding would start the next piece just before a cut
        if segs and not safe_end and segs[-1].end > dur - 1.0 and base + segs[-1].start > base + 1.0:
            new_done = base + segs[-1].start   # cut mid-sentence: redo it with the next chunk
            segs = segs[:-1]
        for sg in segs:
            for t0, t1, text in self.phrases(sg):
                self.add_segment(base + t0, base + t1, text)
        with self.lock:
            self.done = new_done
            cut = int((self.done - self.buf_start) * BPS) // 2 * 2
            if cut > 0:
                del self.audio[:cut]
                self.buf_start += cut / BPS

    @staticmethod
    def phrases(seg) -> list[tuple[float, float, str]]:
        """A Whisper segment can run for a minute; replays are found per phrase instead (sentence end, a gap
        ≥ 0.6 s, or 16 words), using the word timestamps."""
        words = [w for w in (seg.words or []) if w.word.strip()]
        if not words:
            return [(seg.start, seg.end, seg.text.strip())]
        out, cur = [], []
        for i, w in enumerate(words):
            cur.append(w)
            nxt = words[i + 1] if i + 1 < len(words) else None
            if (nxt is None or w.word.strip()[-1:] in ".?!" or nxt.start - w.end >= 0.6 or len(cur) >= 16):
                out.append((cur[0].start, cur[-1].end, "".join(x.word for x in cur).strip()))
                cur = []
        return out

    def add_segment(self, t0: float, t1: float, text: str) -> None:
        if not DEBUG:
            return self._add_segment(t0, t1, text)
        n0, n1 = len(self.segs), len(self.replayed)
        self._add_segment(t0, t1, text)
        d = "KEEP" if len(self.segs) > n0 else "drop" if len(self.replayed) > n1 else "skip"
        p0, p1 = self.at(t0)["pos"], self.at(t1)["pos"]
        log(f"{d} t {t0:7.1f}-{t1:7.1f} pos {p0 if p0 is None else round(p0, 1)}-{p1 if p1 is None else round(p1, 1)} "
            f"| {text[:80]}")

    def _add_segment(self, t0: float, t1: float, text: str) -> None:
        w0, w1, wm = self.at(t0), self.at(t1), self.at((t0 + t1) / 2)
        # sound while the player was paused is not the video; but the player also reports short "Paused" blips
        # (buffering, a quick pause), so drop a phrase only if no part of it was playing
        if self.player and not any(self.at(t0 + (t1 - t0) * k / 4)["playing"] for k in range(5)):
            return
        title = wm["title"] or self.default_title
        seg = {"t0": round(t0, 2), "t1": round(t1, 2), "title": title, "text": text,
               "p0": None if w0["pos"] is None else round(w0["pos"], 2),
               "p1": None if w1["pos"] is None else round(w1["pos"], 2)}
        with self.lock:
            if seg["p0"] is not None and seg["p1"] is not None and seg["p1"] < seg["p0"] - 1:
                # the segment spans a rewind (poll lag): keep it only if it isn't text already heard nearby
                low = text.lower()
                if any(SequenceMatcher(None, low, o["text"].lower()).ratio() >= 0.6 for o in self.segs
                       if o["title"] == title and o["p0"] is not None and abs(o["p0"] - seg["p1"]) < 40):
                    self.replayed.append(seg)
                    return
                seg["p1"] = round(seg["p0"] + (t1 - t0) * self.rate, 2)
            if seg["p0"] is not None and seg["p1"] is not None:
                p0, p1 = seg["p0"], max(seg["p1"], seg["p0"] + 0.3)
                ivs = self.covered.setdefault(title, [])
                if ivs and overlap(p0, p1, ivs) / (p1 - p0) >= REPLAY_COVER:
                    self.replayed.append(seg)
                    return
                add_interval(ivs, p0, p1)
            else:   # no player position: text similarity with recent lines
                low = text.lower()
                if len(low.split()) >= 4 and any(SequenceMatcher(None, low, o["text"].lower()).ratio() >= 0.8
                                                 for o in self.segs[-30:]):
                    self.replayed.append(seg)
                    return
            low = text.lower()
            if len(low.split()) >= 4 and any(SequenceMatcher(None, low, o["text"].lower()).ratio() >= 0.9
                                             for o in self.segs[-4:] if o["title"] == title):
                self.replayed.append(seg)   # the same phrase again right away (a replay the timeline missed)
                return
            self.segs.append(seg)
            words = " ".join(x["text"] for x in self.segs if x["title"] == title).split()
            self.context[title] = " ".join(words[-30:])

    # ------------------------------------------------------------ note
    def _text_in(self, title: str, a: float, b: float) -> str:
        hit = [s for s in self.segs if s["title"] == title and s["p0"] is not None
               and s["p1"] is not None and s["p0"] < b and s["p1"] > a]
        return " ".join(s["text"] for s in sorted(hit, key=lambda s: s["p0"]))

    def _frame_near(self, title: str, pos: float | None) -> dict | None:
        fr = [f for f in self.frames if f["title"] == title and f["pos"] is not None and pos is not None]
        return min(fr, key=lambda f: abs(f["pos"] - pos)) if fr else None

    @staticmethod
    def embed(f: dict, width: int = 480) -> str:
        return f"![[{f['file']}|{width}]]"

    def replay_ranges(self) -> list[dict]:
        """Rewinds merged per title: overlapping ranges count as one spot replayed n times."""
        out: list[dict] = []
        for r in sorted(self.rewinds, key=lambda r: (r["title"], r["back_to"])):
            a, b = r["back_to"], max(r["was"], r["back_to"] + 1)
            if out and out[-1]["title"] == r["title"] and a <= out[-1]["to"] + 2:
                out[-1]["to"] = max(out[-1]["to"], b)
                out[-1]["n"] += 1
            else:
                out.append({"title": r["title"], "from": a, "to": b, "n": 1})
        return out

    def render(self, final: bool = False) -> str:
        with self.lock:
            segs = list(self.segs)
            titles = []
            for x in [s["title"] for s in segs] + [s["title"] for s in self.timeline if s.get("title")]:
                if x and x not in titles:
                    titles.append(x)
            titles = titles or [self.default_title or "Listening"]
            reps = self.replay_ranges()
            flags = list(self.flags)
            frames = list(self.frames)
        main = titles[0]
        has_pos = any(s["p0"] is not None for s in segs) or any(s.get("pos") is not None for s in self.timeline)
        length = next((s.get("length") for s in reversed(self.timeline) if s.get("length")), None)
        words = sum(len(s["text"].split()) for s in segs)
        covered = sum(b - a for ivs in self.covered.values() for a, b in ivs)
        src = self.meta.get("source") or {}
        win = src.get("window") or {}
        status = "done" if final else "live: fills in each time you pause"
        body = [mt.frontmatter(title=main, date=f"{self.start:%Y-%m-%d}", source="manual", session_id="",
                               project="personal", tags=["personal", "listening", "transcript"],
                               summary=f"Listener-mode transcript of '{main}' (what the speaker played), "
                                       f"{len(reps)} replayed spots, {len(flags)} flagged.",
                               refer=True, links=[]),
                f"# {main}", "",
                f"{self.start:%a %d %b %Y, %H:%M} · listened {mmss(self.audio_len)} · {status}", "",
                "| | |", "|---|---|",
                f"| Source | {('player `' + src['player'] + '`') if src.get('player') else 'no media player (text dedup)'}"
                f"{(' · window ' + win.get('app_id', '?')) if win else ' · no frames'} |",
                f"| Timestamps | {'video time (position in the video)' if has_pos else 'listening time (since start)'} |"]
        if has_pos:
            body.append(f"| Covered | {mmss(covered)} of the video" + (f" ({mmss(length)} long)" if length else "") + " |")
        body += [f"| Replayed · flagged · frames | {len(reps)} · {len(flags)} · {len(frames)} |",
                 f"| Words | {words} |",
                 f"| Audio | `{self.flac}` |",
                 f"| Model | faster-whisper `{mt.MODEL}`, {mt.ENGINE} |", "",
                 "Ask about it in F4 → Claude tab: \"explain the replayed parts\", \"what did he mean at 4:10?\", "
                 "\"summarise this\".", ""]
        if reps:
            body += ["## Parts you replayed", "",
                     "_You rewound here: probably the parts that were hard to follow._", ""]
            for r in reps:
                body.append(f"- **{mmss(r['from'])} → {mmss(r['to'])}**" + (f" · replayed ×{r['n']}" if r["n"] > 1 else "")
                            + (f" · _{r['title']}_" if len(titles) > 1 else ""))
                txt = self._text_in(r["title"], r["from"], r["to"])
                body.append(f"  > {txt}" if txt else "  > _(not transcribed yet)_")
                f = self._frame_near(r["title"], r["from"])
                if f and f["pos"] is not None and abs(f["pos"] - r["from"]) <= 45:
                    body.append(f"  {self.embed(f, 360)}")
            body.append("")
        if flags:
            body += ["## Flagged: didn't catch", ""]
            for fl in flags:
                if fl["pos"] is not None:
                    a = max(fl["pos"] - FLAG_BACK, 0)
                    body.append(f"- **{mmss(a)} → {mmss(fl['pos'])}**")
                    txt = self._text_in(fl["title"], a, fl["pos"])
                else:
                    body.append(f"- **at {mmss(fl['t'])}** (listening time)")
                    txt = " ".join(s["text"] for s in segs if s["t1"] > fl["t"] - FLAG_BACK and s["t0"] < fl["t"])
                body.append(f"  > {txt}" if txt else "  > _(not transcribed yet)_")
            body.append("")
        body += ["## Transcript", ""]
        if not segs:
            body.append("_(nothing transcribed yet: it fills in each time you pause)_" if not final
                        else "_(no speech found)_")
        rep_ivs = {r["title"]: [] for r in reps}
        for r in reps:
            rep_ivs[r["title"]].append([r["from"], r["to"]])
        flag_ivs: dict[str, list] = {}
        for fl in flags:
            if fl["pos"] is not None:
                flag_ivs.setdefault(fl["title"], []).append([max(fl["pos"] - FLAG_BACK, 0), fl["pos"]])
        for title in titles:
            ts = sorted([s for s in segs if s["title"] == title],
                        key=lambda s: s["p0"] if s["p0"] is not None else s["t0"])
            fs = sorted([f for f in frames if f["title"] == title],
                        key=lambda f: f["pos"] if f["pos"] is not None else f["t"])
            if not ts and not fs:
                continue
            if len(titles) > 1:
                body += [f"### {title}", ""]
            key = lambda x, p="p0", t="t0": x[p] if x.get(p) is not None else x[t]
            items = [("s", key(s), s) for s in ts] + [("f", key(f, "pos", "t"), f) for f in fs]
            items.sort(key=lambda x: (x[1], x[0] == "s"))
            para: list[dict] = []

            def flush():
                if not para:
                    return
                a = key(para[0])
                b = para[-1]["p1"] if para[-1]["p1"] is not None else para[-1]["t1"]
                marks = ""
                if overlap(a, b, rep_ivs.get(title, [])) > 0:
                    marks += " ↺"
                if overlap(a, b, flag_ivs.get(title, [])) > 0:
                    marks += " ⚑"
                body.append(f"**[{mmss(a)}]**{marks} " + " ".join(s["text"] for s in para))
                body.append("")
                para.clear()
            for kind, k, x in items:
                if kind == "f":
                    flush()
                    body += [self.embed(x), ""]
                    continue
                if para and (k - key(para[-1]) > 6 or k - key(para[0]) > 45):
                    flush()
                para.append(x)
            flush()
        if self.replayed:
            body += [f"_{len(self.replayed)} line(s) heard again after a rewind were not repeated above._", ""]
        body.append("_↺ = you replayed this part · ⚑ = you flagged it. Frames: "
                    f"`Listening/attachments/{self.stem}/`._")
        return "\n".join(body)

    def write_note(self, final: bool = False) -> None:
        try:
            self.note.parent.mkdir(parents=True, exist_ok=True)
            self.note.write_text(self.render(final))
        except Exception:
            traceback.print_exc()

    def live(self, extra: dict | None = None) -> None:
        last = self.timeline[-1] if self.timeline else {}
        d = {"pid": os.getpid(), "file": str(self.flac), "note": str(self.note), "player": self.player,
             "window": (self.win or {}).get("id"), "status": last.get("status"), "pos": last.get("pos"),
             "length": last.get("length"), "title": last.get("title") or self.default_title,
             "frames": len(self.frames), "flags": len(self.flags), "rewinds": len(self.replay_ranges()),
             "words": sum(len(s["text"].split()) for s in self.segs),
             "pending": round(max(self.audio_len - self.done, 0), 1), "busy": self.busy, "ready": self.ready,
             "rate": round(self.rate, 2)} | (extra or {})
        try:
            tmp = mr.LISTEN_LIVE.with_suffix(".tmp")
            tmp.write_text(json.dumps(d))
            tmp.replace(mr.LISTEN_LIVE)
        except OSError:
            pass

    def finish_meta(self, t_end: float) -> None:
        for _ in range(50):   # let `meetrec stop` write its part (duration, status) first, or it overwrites ours
            if mt.load_meta(self.flac).get("status") != "recording":
                break
            time.sleep(0.2)
        meta = mt.load_meta(self.flac)
        meta.update(status="done", note=str(self.note), transcribed_in=round(time.time() - t_end, 1),
                    model=f"{mt.MODEL} ({mt.ENGINE})",
                    words={"them": sum(len(s["text"].split()) for s in self.segs), "me": 0},
                    listen={"frames": self.frames, "flags": self.flags, "rewinds": self.rewinds,
                            "replayed_lines": len(self.replayed), "gpu_seconds": round(self.gpu_s, 1),
                            "titles": sorted({s["title"] for s in self.segs})})
        for k in ("progress", "error"):
            meta.pop(k, None)
        mt.save_meta(self.flac, meta)
        self.meta = meta


# ---------------------------------------------------------------- live session
def run_live(flac: Path) -> int:
    meta = mt.load_meta(flac)
    s = Session(flac, meta)
    meta["note"] = str(s.note)
    mt.save_meta(flac, meta)
    try:   # meetrec wrote the first sample when the recording started (this process starts 5-20 s later)
        s.timeline = [json.loads(l) for l in s.tl_file.read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        s.timeline = []
    pcm = Path(json.loads(mr.STATE.read_text()).get("pcm") or mr.LISTEN_PCM) if mr.STATE.exists() else mr.LISTEN_PCM
    log(f"listening: {flac.name} player={s.player} window={(s.win or {}).get('id')} → {s.note}")
    s.write_note()

    want = threading.Event()
    stop_all = threading.Event()
    final_done = threading.Event()
    req = {"end": 0.0, "safe": False, "final": False}

    def worker():
        t = time.time()
        try:
            mt.model()
            list(mt.model().transcribe(np.zeros(RATE, np.float32), language="en", beam_size=5,
                                       condition_on_previous_text=False)[0])
            log(f"model {mt.MODEL} ({mt.ENGINE}) ready in {time.time() - t:.1f} s")
        except Exception as e:
            log(f"model failed: {e}")
        s.ready = True
        while True:
            want.wait(1.0)
            if not want.is_set():
                if stop_all.is_set():
                    return
                continue
            want.clear()
            end, safe, final = req["end"], req["safe"], req["final"]
            s.busy = True
            try:
                s.transcribe_upto(end, safe)
            except Exception:
                traceback.print_exc()
            s.busy = False
            s.write_note(final=final)
            if final:
                final_done.set()
                return

    th = threading.Thread(target=worker, daemon=True)
    th.start()

    def trigger(end: float, safe: bool, final: bool = False):
        req.update(end=end, safe=safe, final=final)
        want.set()

    pos_bytes, flags_seen, last_growth, t_stop = 0, 0, time.time(), None
    while True:
        try:
            with pcm.open("rb") as f:
                f.seek(pos_bytes)
                raw = f.read()
        except FileNotFoundError:
            raw = b""
        raw = raw[: len(raw) // 2 * 2]
        if raw:
            pos_bytes += len(raw)
            with s.lock:
                s.audio += raw
            s.audio_len = pos_bytes / BPS
            last_growth = time.time()
        st = mr._state()
        recording = bool(st and st.get("file") == str(flac))
        if recording and not mr._alive(st["pid"], st["file"]):
            mr.status()   # ffmpeg died: let meetrec close the recording (it sees this process alive)
            recording = False
        if not recording:
            t_stop = t_stop or time.time()
            if time.time() - last_growth > 0.6 or time.time() - t_stop > 5:
                break
            time.sleep(0.2)
            continue
        smp = s.sample(s.audio_len, time.time())
        ev = s.add_sample(smp) if smp else []
        cur = s.timeline[-1] if s.timeline else {"status": "Playing"}
        # flags (SUPER+X / meetrec flag)
        try:
            lines = mr.LISTEN_FLAGS.read_text().split()
        except OSError:
            lines = []
        for w in lines[flags_seen:]:
            try:
                t = s.t_for_wall(float(w))
            except ValueError:
                continue
            title, pos = s.pos_near(t)
            with s.lock:
                s.flags.append({"t": round(t, 2), "pos": pos, "title": title})
            s.capture("flag")
            ev.append("flag")
        flags_seen = len(lines)
        if "pause" in ev or "rewind" in ev:
            s.capture("pause" if "pause" in ev else "rewind")
        elif (cur["status"] == "Playing" or not s.player) and s.audio_len - s.last_frame_t >= FRAME_EVERY:
            s.capture("timer")
        pending = s.audio_len - s.done
        if not s.busy and (("pause" in ev and pending >= 1.5) or pending >= CHUNK_MAX):
            trigger(s.audio_len, "pause" in ev)
        if ev and not s.busy:
            s.write_note()
        s.live()
        time.sleep(POLL)

    # recording stopped: the rest, then the final note
    t_end = time.time()
    s.live({"stopping": True})
    while s.busy:
        time.sleep(0.2)
    trigger(s.audio_len, True, final=True)
    while not final_done.wait(1.0):
        s.live({"stopping": True})
        if not th.is_alive():
            break
    stop_all.set()
    s.write_note(final=True)
    s.finish_meta(t_end)
    pcm.unlink(missing_ok=True)
    mr.LISTEN_LIVE.unlink(missing_ok=True)
    reps, words = len(s.replay_ranges()), sum(len(x["text"].split()) for x in s.segs)
    log(f"done: {words} words, {len(s.frames)} frames, {reps} replayed, {len(s.flags)} flagged, "
        f"ready {time.time() - t_end:.1f} s after stop")
    mt.notify("✓ Listening transcript ready", f"{s.note.name}\n{words} words · {reps} replayed · {len(s.flags)} flagged"
              f" · {len(s.frames)} frames\nAsk about it: F4 → Claude tab")
    return 0


# ---------------------------------------------------------------- one-shot (re-transcribe from the FLAC)
def run_oneshot(flac: Path) -> int:
    meta = mt.load_meta(flac)
    meta.update(status="transcribing", progress=0.0)
    mt.save_meta(flac, meta)
    t0 = time.time()
    try:
        s = Session(flac, meta)
        lst = meta.get("listen") or {}
        s.frames, s.flags, s.rewinds = lst.get("frames", []), lst.get("flags", []), lst.get("rewinds", [])
        try:
            s.timeline = [json.loads(l) for l in s.tl_file.read_text().splitlines() if l.strip()]
        except OSError:
            s.timeline = []
        steps = sorted((x["pos"] - p["pos"]) / (x["t"] - p["t"]) for p, x in zip(s.timeline, s.timeline[1:])
                       if p["status"] == x["status"] == "Playing" and p["pos"] is not None and x["pos"] is not None
                       and p["title"] == x["title"] and x["t"] - p["t"] > 0.5
                       and 0 < x["pos"] - p["pos"] <= 4 * (x["t"] - p["t"]))
        s.rate = steps[len(steps) // 2] if steps else 1.0   # playback speed (he watches at 1.25-1.5x)
        a = mt.channel(flac, 0)
        s.audio = bytearray((np.clip(a, -1, 1) * 32767).astype("<i2").tobytes())
        s.audio_len = len(a) / RATE
        stops = sorted({x["t"] for p, x in zip(s.timeline, s.timeline[1:])
                        if p["status"] == "Playing" and x["status"] != "Playing"})
        prog = mt.Progress(flac, meta, s.audio_len)
        while s.done < s.audio_len - 0.5:
            nxt = next((t for t in stops if t > s.done + 1), None)
            end = min(nxt if nxt is not None else s.audio_len, s.done + CHUNK_MAX, s.audio_len)
            before = s.done
            s.transcribe_upto(end, safe_end=end in (nxt, s.audio_len))
            if s.done <= before:   # no progress (edge segment held back twice): take it as is
                s.transcribe_upto(end, True)
                s.done = max(s.done, end)
            prog(s.done)
        s.write_note(final=True)
        s.finish_meta(t0)
    except Exception as e:
        meta.update(status="error", error=f"{type(e).__name__}: {e}")
        meta.pop("progress", None)
        mt.save_meta(flac, meta)
        traceback.print_exc()
        mt.notify("Listening transcript failed", meta["error"], "critical")
        return 1
    mt.notify("✓ Listening transcript ready", Path(s.note).name)
    print(s.note)
    return 0


def main() -> int:
    flac = Path(sys.argv[1]).expanduser().resolve()
    if "--oneshot" in sys.argv[2:]:
        return run_oneshot(flac)
    try:
        return run_live(flac)
    except Exception as e:
        traceback.print_exc()
        meta = mt.load_meta(flac)
        if meta.get("status") != "done":
            meta.update(status="error", error=f"listener session: {type(e).__name__}: {e}")
            mt.save_meta(flac, meta)
        mt.notify("Listener mode failed", str(e), "critical")
        return 1


if __name__ == "__main__":
    sys.exit(main())
