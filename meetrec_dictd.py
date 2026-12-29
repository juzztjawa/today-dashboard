#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["faster-whisper>=1.1", "nvidia-cublas-cu12", "nvidia-cudnn-cu12>=9,<10"]
# ///
"""meetrec dictation daemon: streaming transcription for SUPER+Z dictations.

Started by `meetrec dictate` (systemd user unit meetrec-dictd) when a dictation begins, so the model
loads and warms up while he talks (cold load ≈ 21 s + ≈ 8 s of CUDA warm-up on the GTX 1650). It stays
loaded until IDLE seconds after the last dictation, then exits and frees the VRAM.

While recording, ffmpeg writes a raw copy of the mic (s16le, 16 kHz mono) to $XDG_RUNTIME_DIR/meetrec/
dictate.pcm. This daemon follows that file, finds pauses with a frame-energy VAD, and transcribes the audio
up to each pause in the background. When `meetrec` sends "end", only the last piece is left, so the text
is ready seconds after he stops instead of a full pass over the recording.

Cutting rule (never mid-word): a piece ends inside a silence of ≥ CUT_PAUSE s, and only once it holds
≥ MIN_PIECE s of audio; past MAX_PIECE s a shorter silence (≥ MIN_CUT_PAUSE) is accepted. No silence at all →
it keeps growing (Whisper handles long input itself). The cut lands 0.25 s into the silence, so both pieces
keep a little quiet at the edge. Each piece is prompted with the previous piece's last words.

Socket ($XDG_RUNTIME_DIR/meetrec/dictd.sock, one JSON line each way):
  {"cmd": "ping"}                                        → {"ok": true, "ready": bool}
  {"cmd": "end", "file": FLAC, "pcm": PCM, "duration": s} → {"ok": true}   (finishes in the background)
  {"cmd": "cancel", "file": FLAC}                        → {"ok": true}
Logs (per-piece timings, real-time factor): journalctl --user -u meetrec-dictd
"""
from __future__ import annotations

import json
import os
import queue
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meetrec_transcribe as mt  # noqa: E402

RUN = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "meetrec"
SOCK = RUN / "dictd.sock"
STATE = RUN / "state.json"
RATE = 16000
FRAME = 480              # 30 ms VAD frames
IDLE = float(os.environ.get("MEETREC_DICTD_IDLE", 300))
MIN_PIECE = 6.0          # s of audio before a cut is considered
MAX_PIECE = 25.0         # past this, accept a shorter pause
CUT_PAUSE = 0.6          # s of silence that is a safe cut point
MIN_CUT_PAUSE = 0.3
CUT_INTO = 0.25          # cut this far into the silence
ABANDON = 20.0           # recording gone and no "end" for this long → drop the session


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


class Session:
    def __init__(self, flac: str, pcm: str):
        self.flac, self.pcm = Path(flac), Path(pcm)
        self.ended = threading.Event()
        self.cancelled = False
        self.duration = 0.0
        self.t_end = 0.0
        self.words: list[dict] = []
        self.texts: list[str] = []
        self.context = ""
        self.pieces = 0
        self.gpu_s = 0.0


jobs: "queue.Queue[tuple]" = queue.Queue()   # one GPU worker: pieces run in order, context flows forward
sessions: dict[str, Session] = {}
lock = threading.Lock()
ready = threading.Event()
last_active = time.time()


def touch() -> None:
    global last_active
    last_active = time.time()


# ---------------------------------------------------------------- GPU worker
def worker() -> None:
    t = time.time()
    mt.model()
    t_load = time.time() - t
    t = time.time()
    list(mt.model().transcribe(np.zeros(RATE, np.float32), language="en", beam_size=5,
                               condition_on_previous_text=False)[0])   # CUDA kernels / cuDNN init
    log(f"model {mt.MODEL} ({mt.ENGINE}) loaded in {t_load:.1f} s, warmed up in {time.time() - t:.1f} s")
    ready.set()
    while True:
        kind, s, *rest = jobs.get()
        try:
            if s.cancelled:
                continue
            if kind == "piece":
                a, offset = rest
                t = time.time()
                text = mt.dictate_text(a, s.context)
                t_text = time.time() - t
                w = mt.dictate_words(a, offset)
                dt = time.time() - t
                if text:
                    s.texts.append(text)
                    s.context = " ".join(" ".join(s.texts).split()[-30:])
                s.words += w
                s.pieces += 1
                s.gpu_s += dt
                log(f"{s.flac.name} piece {s.pieces}: {len(a) / RATE:.1f} s audio at {offset:.1f} s → "
                    f"text {t_text:.2f} s + stats {dt - t_text:.2f} s (RTF {dt / max(len(a) / RATE, 0.1):.2f})")
            elif kind == "finish":
                meta = mt.load_meta(s.flac)
                meta.update(pieces=s.pieces, gpu_seconds=round(s.gpu_s, 2))
                mt.finish_dictation(s.flac, meta, s.words, s.duration, s.t_end, f"{mt.MODEL} ({mt.ENGINE}, streamed)",
                                    text=" ".join(s.texts))
                log(f"{s.flac.name} done: {s.pieces} pieces, {len(s.words)} words, "
                    f"ready {time.time() - s.t_end:.1f} s after stop")
        except Exception as e:   # one bad piece must not kill the daemon
            log(f"{kind} failed: {type(e).__name__}: {e}")
            if kind == "finish":
                meta = mt.load_meta(s.flac)
                meta.update(status="error", error=f"{type(e).__name__}: {e}")
                mt.save_meta(s.flac, meta)
                mt.notify("Dictation failed", meta["error"], "critical")
        finally:
            if kind == "finish" or s.cancelled:
                s.pcm.unlink(missing_ok=True)
                with lock:
                    sessions.pop(str(s.flac), None)
            touch()


# ---------------------------------------------------------------- follower (VAD + cutting)
def frame_db(x: np.ndarray) -> np.ndarray:
    n = len(x) // FRAME
    f = x[: n * FRAME].reshape(n, FRAME)
    return 20 * np.log10(np.sqrt(np.mean(f ** 2, axis=1)) + 1e-9)


def find_cut(db: np.ndarray, thr: float) -> int | None:
    """Frame index to cut at (inside a silence), or None. db: frames of the not-yet-sent audio."""
    sec = FRAME / RATE
    n = len(db)
    if n * sec < MIN_PIECE:
        return None
    silent = db < thr
    runs, i = [], 0
    while i < n:
        if silent[i]:
            j = i
            while j < n and silent[j]:
                j += 1
            runs.append((i, j))
            i = j
        else:
            i += 1
    min_start = int(MIN_PIECE / sec)
    ok = [(a, b) for a, b in runs if a >= min_start and (b - a) * sec >= CUT_PAUSE]
    if not ok and n * sec >= MAX_PIECE:
        ok = [(a, b) for a, b in runs if a >= min_start and (b - a) * sec >= MIN_CUT_PAUSE]
        ok = sorted(ok, key=lambda r: r[1] - r[0])[-1:]   # the longest of the short ones
    if not ok:
        return None
    a, b = ok[-1]
    return min(a + int(CUT_INTO / sec), b)


def has_speech(db: np.ndarray, thr: float) -> bool:
    return int(np.sum(db >= thr)) >= 10   # ≥ 0.3 s above the speech threshold


def follow(s: Session) -> None:
    """Read the growing raw PCM, cut at pauses, queue pieces; on end, queue the rest and the finish."""
    pos, buf, start = 0, np.zeros(0, np.float32), 0     # start: absolute sample of buf[0]
    all_db: list[float] = []
    gone_since = None
    while True:
        if s.cancelled:
            jobs.put(("cancel", s))
            return
        try:
            with s.pcm.open("rb") as f:
                f.seek(pos)
                raw = f.read()
        except FileNotFoundError:
            raw = b""
        raw = raw[: len(raw) // 2 * 2]
        pos += len(raw)
        if raw:
            buf = np.concatenate([buf, np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0])
            touch()
        ended = s.ended.is_set() and not raw
        if len(buf) >= FRAME:
            db = frame_db(buf)
            hist = np.concatenate([np.asarray(all_db, np.float32), db]) if all_db else db
            floor = float(np.percentile(hist, 15))
            thr = max(floor + 10.0, -60.0)
            cut = find_cut(db, thr)
            if cut is not None:
                n = cut * FRAME
                piece, pdb = buf[:n], db[:cut]
                if has_speech(pdb, thr):
                    jobs.put(("piece", s, piece.copy(), start / RATE))
                all_db.extend(pdb.tolist())
                all_db = all_db[-4000:]          # ≈ 2 min of history for the noise floor
                buf, start = buf[n:], start + n
                continue
        if ended:
            if len(buf):
                db = frame_db(buf) if len(buf) >= FRAME else np.zeros(0)
                hist = np.concatenate([np.asarray(all_db, np.float32), db]) if all_db else db
                thr = max(float(np.percentile(hist, 15)) + 10.0, -60.0) if len(hist) else -60.0
                if len(db) and has_speech(db, thr):
                    jobs.put(("piece", s, buf.copy(), start / RATE))
            s.duration = s.duration or (start + len(buf)) / RATE
            jobs.put(("finish", s))
            return
        recording = False
        try:
            st = json.loads(STATE.read_text())
            recording = st.get("file") == str(s.flac)
        except (OSError, ValueError):
            pass
        if not recording and not s.ended.is_set():
            gone_since = gone_since or time.time()
            if time.time() - gone_since > ABANDON:
                log(f"{s.flac.name}: recording gone and no end, dropped")
                s.cancelled = True
                continue
        time.sleep(0.15)


def session_for(flac: str, pcm: str) -> Session:
    with lock:
        s = sessions.get(flac)
        if s is None:
            s = sessions[flac] = Session(flac, pcm)
            threading.Thread(target=follow, args=(s,), daemon=True).start()
            log(f"following {Path(flac).name}")
        return s


# ---------------------------------------------------------------- socket + watcher
def handle(conn: socket.socket) -> None:
    with conn:
        conn.settimeout(5)
        try:
            msg = json.loads(conn.makefile().readline() or "{}")
        except (OSError, ValueError):
            return
        cmd, reply = msg.get("cmd"), {"ok": True}
        if cmd == "ping":
            reply["ready"] = ready.is_set()
        elif cmd == "end":
            s = session_for(msg["file"], msg["pcm"])
            s.duration = float(msg.get("duration") or 0)
            s.t_end = time.time()
            s.ended.set()
        elif cmd == "cancel":
            with lock:
                s = sessions.get(msg.get("file", ""))
            if s:
                s.cancelled = True
        else:
            reply = {"ok": False, "error": f"unknown cmd {cmd!r}"}
        touch()
        try:
            conn.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass


def serve(srv: socket.socket) -> None:
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    probe = socket.socket(socket.AF_UNIX)
    try:
        probe.connect(str(SOCK))
        log("already running")
        return 0
    except OSError:
        SOCK.unlink(missing_ok=True)
    finally:
        probe.close()
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(SOCK))
    srv.listen(8)
    threading.Thread(target=serve, args=(srv,), daemon=True).start()   # listen first, load the model after
    threading.Thread(target=worker, daemon=True).start()
    log(f"listening on {SOCK} (idle exit after {IDLE:.0f} s)")
    try:
        while True:   # pick up dictations that start while we run (or the one that started us)
            try:
                st = json.loads(STATE.read_text())
                if st.get("mode") == "dictate" and st.get("pcm"):
                    session_for(st["file"], st["pcm"])
                    touch()
            except (OSError, ValueError):
                pass
            with lock:
                busy = bool(sessions)
            if not busy and jobs.empty() and time.time() - last_active > IDLE:
                log("idle, exiting (frees the GPU)")
                return 0
            time.sleep(0.2)
    finally:
        srv.close()
        SOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
