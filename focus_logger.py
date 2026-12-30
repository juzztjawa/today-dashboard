#!/usr/bin/env python3
"""focus-logger: record which window (and so which Chrome tab) has focus, all day.

Hyprland announces every focus change and every title change of the focused window on its
event socket (socket2). In Chrome the window title is the active tab's title, so the log is
real "looked at" time per app and per tab, not Chrome's "tab was open" time.

Log: ~/.local/share/today/activity/YYYY-MM-DD.jsonl, one JSON object per line:
  {"t": 1798287354.9, "e": "focus", "app": "google-chrome", "title": "…", "addr": "55d1…"}
                                         addr = Hyprland window address, no 0x (used by `jump`)
  {"t": …, "e": "hb"}                    heartbeat every 60 s (a gap = asleep / logger down)
  {"t": …, "e": "idle", "after": 120}    from hypridle: no input for `after` seconds
  {"t": …, "e": "active"}                from hypridle: input again
Nothing leaves the machine. Summaries: today_activity.py.

  focus-logger          run the daemon (systemd user unit focus-logger.service)
  focus-logger idle     append an idle marker  (hypridle on-timeout)
  focus-logger active   append an active marker (hypridle on-resume)
Added 2026-12-28.
"""
from __future__ import annotations

import glob
import json
import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "today/activity"
HEARTBEAT = 60      # seconds
IDLE_AFTER = 120    # must match the hypridle listener timeout


def day_file(t: float) -> Path:
    return LOG_DIR / f"{datetime.fromtimestamp(t):%Y-%m-%d}.jsonl"


def write(rec: dict) -> None:
    rec = {"t": round(rec.pop("t", time.time()), 2), **rec}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # O_APPEND: the daemon and hypridle's one-shot calls can write to the same file safely.
    with open(day_file(rec["t"]), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def socket_path() -> str | None:
    run = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if sig and os.path.exists(p := f"{run}/hypr/{sig}/.socket2.sock"):
        return p
    socks = glob.glob(f"{run}/hypr/*/.socket2.sock")     # systemd units don't get the signature
    return max(socks, key=os.path.getmtime) if socks else None


def current_window(sock2: str) -> tuple[str, str, str]:
    """(address, class, title) of the focused window, asked over the request socket."""
    try:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(2)
        s.connect(sock2.replace(".socket2.sock", ".socket.sock"))
        s.sendall(b"j/activewindow")
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
        s.close()
        w = json.loads(buf or b"{}")
        # socket2 events give addresses without the 0x prefix; hyprctl gives them with it.
        return w.get("address", "").removeprefix("0x"), w.get("class", ""), w.get("title", "")
    except Exception:
        return "", "", ""


def run() -> None:
    while True:
        path = socket_path()
        if not path:
            time.sleep(5)       # Hyprland not up yet
            continue
        try:
            listen(path)
        except OSError:
            pass
        time.sleep(3)           # Hyprland restarted: reconnect


def listen(path: str) -> None:
    s = socket.socket(socket.AF_UNIX)
    s.connect(path)
    s.settimeout(HEARTBEAT)
    addr, app, title = current_window(path)
    last = (app, title, addr)
    write({"e": "focus", "app": app, "title": title, "addr": addr})
    day = datetime.now().date()
    buf = b""
    while True:
        try:
            chunk = s.recv(65536)
            if not chunk:
                raise OSError("socket closed")
            buf += chunk
        except socket.timeout:
            pass
        # A new day starts a new file: restate the focused window at its top.
        if datetime.now().date() != day:
            day = datetime.now().date()
            write({"e": "focus", "app": last[0], "title": last[1], "addr": last[2]})
        lines, _, buf = buf.rpartition(b"\n")
        new = None
        cur = last
        for line in lines.decode("utf-8", "replace").splitlines():
            ev, _, data = line.partition(">>")
            # Hyprland sends activewindow (class, title) then activewindowv2 (address)
            if ev == "activewindowv2":
                addr = data.removeprefix("0x")
                cur = new = ("", "", "") if not data else (cur[0], cur[1], addr)   # "" = empty workspace
            elif ev == "activewindow":
                a, _, t = data.partition(",")
                cur = new = (a, t, cur[2])
            elif ev == "windowtitlev2":
                a, _, t = data.partition(",")
                if a.removeprefix("0x") == addr:   # title change of the focused window (tab switch)
                    cur = new = (cur[0], t, addr)
        if new is not None and new != last:
            last = new
            write({"e": "focus", "app": new[0], "title": new[1], "addr": new[2]})
        _maybe_heartbeat()


_last_hb = 0.0


def _maybe_heartbeat() -> None:
    global _last_hb
    now = time.time()
    if now - _last_hb >= HEARTBEAT:
        _last_hb = now
        write({"e": "hb"})


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "idle":
        write({"e": "idle", "after": IDLE_AFTER})
    elif cmd == "active":
        write({"e": "active"})
    elif cmd == "run":
        run()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
