"""Dated reminders: a bar at the top of every mode that stays until you close it.

A reminder has a due date, a title and a body. From its due date on, RemindersBar shows it under the
status line in every mode (F1–F5) until you click its "✕ close" (or focus it and press Enter). The first
time a dashboard sees it due, it also sends one desktop notification.

The list lives outside the repo, in ~/.local/share/today/reminders.json (it can hold personal notes).

CLI:
    today_reminders.py add 2027-01-30 "Title" "Body, several lines allowed"
    today_reminders.py list          # every reminder, closed ones too
    today_reminders.py close ID      # same as clicking close
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

FILE = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "today/reminders.json"


@contextmanager
def _locked():
    """Hold an exclusive lock while reading and writing: the main and side windows share the file."""
    FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(FILE.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def load() -> list[dict]:
    try:
        data = json.loads(FILE.read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save(items: list[dict]) -> None:
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(FILE)


def add(due: date, title: str, body: str = "") -> str:
    rid = uuid.uuid4().hex[:8]
    with _locked():
        items = load()
        items.append({"id": rid, "due": due.isoformat(), "title": title, "body": body,
                      "created": datetime.now().isoformat(timespec="seconds"),
                      "closed": None, "notified": None})
        _save(items)
    return rid


def due(today: date | None = None) -> list[dict]:
    """Open reminders whose due date has come, oldest first."""
    today_s = (today or date.today()).isoformat()
    return sorted((r for r in load() if not r.get("closed") and r.get("due", "9999") <= today_s),
                  key=lambda r: r["due"])


def close(rid: str) -> bool:
    with _locked():
        items = load()
        hit = next((r for r in items if r.get("id") == rid and not r.get("closed")), None)
        if hit:
            hit["closed"] = datetime.now().isoformat(timespec="seconds")
            _save(items)
    return hit is not None


def notify_new(today: date | None = None) -> list[dict]:
    """Send one desktop notification per due reminder not notified yet; returns those reminders."""
    sent = []
    with _locked():
        items = load()
        today_s = (today or date.today()).isoformat()
        for r in items:
            if r.get("closed") or r.get("notified") or r.get("due", "9999") > today_s:
                continue
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "-a", "Today", "-u", "critical", f"⏰ {r['title']}",
                                "Open the dashboard: the reminder stays there until you close it."],
                               timeout=5, check=False)
            r["notified"] = datetime.now().isoformat(timespec="seconds")
            sent.append(r)
        if sent:
            _save(items)
    return sent


# ---------------------------------------------------------------- Textual widget
try:
    from rich.text import Text
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical
    from textual.widgets import Static

    class CloseButton(Static, can_focus=True):
        """'✕ close' on one reminder: click it, or focus it and press Enter."""
        BINDINGS = [Binding("enter", "press", show=False)]

        def __init__(self, rid: str) -> None:
            super().__init__("✕ close", classes="rem-close")
            self.rid = rid

        def on_click(self) -> None:
            self.action_press()

        def action_press(self) -> None:
            close(self.rid)
            bar = next((a for a in self.ancestors if isinstance(a, RemindersBar)), None)
            if bar:
                bar.reload()

    class RemindersBar(Vertical):
        """Every due, open reminder; hidden when there are none. Re-reads the file every CHECK seconds."""
        CHECK = 30
        DEFAULT_CSS = """
        RemindersBar { height: auto; display: none; }
        RemindersBar.-on { display: block; }
        RemindersBar .rem { height: auto; border: round $warning; border-title-color: $warning;
                            margin: 0 1; padding: 0 1; background: $boost; }
        RemindersBar .rem-text { width: 1fr; height: auto; }
        RemindersBar .rem-close { width: auto; height: 1; padding: 0 1; color: $warning; text-style: bold; }
        RemindersBar .rem-close:hover, RemindersBar .rem-close:focus { background: $warning; color: $background; }
        """

        def __init__(self, notify: bool = True, **kw) -> None:
            super().__init__(**kw)
            self.notify_due = notify      # only the main window sends desktop notifications
            self._shown: list[str] = []

        def on_mount(self) -> None:
            self.reload()
            self.set_interval(self.CHECK, self.reload)

        def reload(self) -> None:
            if self.notify_due:
                try:
                    notify_new()
                except (OSError, subprocess.SubprocessError):
                    pass
            items = due()
            ids = [r["id"] for r in items]
            self.set_class(bool(items), "-on")
            if ids == self._shown:
                return
            self._shown = ids
            self.remove_children()
            for r in items:
                body = Text()
                body.append(r["title"], style="bold")
                if r.get("body"):
                    body.append("\n" + r["body"])
                row = Horizontal(Static(body, classes="rem-text"), CloseButton(r["id"]), classes="rem")
                row.border_title = f"⏰ Reminder · due {r['due']}"
                self.mount(row)
except ImportError:   # CLI use without textual installed
    pass


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] == "add":
        rid = add(date.fromisoformat(argv[1]), argv[2], argv[3] if len(argv) > 3 else "")
        print(f"added {rid}, due {argv[1]}")
        return 0
    if argv[:1] == ["list"]:
        for r in load():
            state = f"closed {r['closed']}" if r.get("closed") else "open"
            print(f"{r['id']}  due {r['due']}  {state:26}  {r['title']}")
        return 0
    if len(argv) == 2 and argv[0] == "close":
        ok = close(argv[1])
        print("closed" if ok else "no open reminder with that id")
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
