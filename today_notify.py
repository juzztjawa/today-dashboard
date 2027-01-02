"""The one place that builds desktop notifications (stdlib only).

Every script here sends through send() (or argv(), when it has to wait for a button), so they all stay
short and look alike. The cards are drawn by ~/.config/quickshell/NotifCard.qml, which picks icon and colour
from the app name: Today, Recorder, Claude, Spotify, Screenshot, Clipboard.

Rules for the text: the title says what happened in 2-4 words, the body is one line that adds something
(a number, a name, the next step) or is left out. No file names, no how-to.
"""
from __future__ import annotations

import html
import shutil
import subprocess

TITLE_MAX, BODY_MAX = 48, 90   # the body fits two lines on a card


def clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip(" ,.;:·") + "…"


def argv(title: str, body: str = "", *, app: str = "Today", urgency: str = "normal", tag: str = "",
         ms: int | None = None, actions: dict[str, str] | None = None) -> list[str]:
    """The notify-send command. tag: a newer card with the same tag replaces the older one.
    actions {id: label}: buttons; notify-send then waits and prints the id that was clicked."""
    cmd = ["notify-send", "-a", app, "-u", urgency]
    if ms is not None:
        cmd += ["-t", str(ms)]
    if tag:
        cmd += ["-h", f"string:x-canonical-private-synchronous:{tag}"]
    if actions:
        cmd += ["-w", *(f"--action={k}={v}" for k, v in actions.items())]
    return [*cmd, "--", clip(title, TITLE_MAX), html.escape(clip(body, BODY_MAX), quote=False)]


def send(title: str, body: str = "", **kw) -> None:
    """Send and forget; never raises."""
    if shutil.which("notify-send"):
        try:
            subprocess.run(argv(title, body, **kw), capture_output=True, check=False, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
