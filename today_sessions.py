"""Sessions mode (F3) for the Today dashboard: every Claude Code session, running or closed.

No data of its own: it loads ~/.local/bin/cc-sessions as a module and uses its view() / messages().
cc-sessions keeps the record (systemd timer `cc-sessions-snapshot` every 20 s →
~/.local/share/cc-sessions/{snapshot,closed}.json); this file only shows it, refreshing every 3 s while visible.

Left, three sections, each grouped by folder (folders and sessions newest first):
  ● Running now · ⏻ Open at last shutdown (cc-sessions shutdown.json) · ○ Earlier (last 14 days; a = all).
Right: the highlighted session's chat.
Running rows show where they live: "ws N" (a window on Hyprland workspace N) or "here · <mode → tab>" (a Claude
tab inside this dashboard). Enter = jump there (switches workspace, or mode + tab in here); closed = resume it in
the dashboard Claude tab it was last open in, in VS Code / Cursor if it ran in their terminal (tagged on the row;
extension in vscode-resume/), else in a new Alacritty window, on the Hyprland workspace it last ran on
(cc-sessions records "ws"). R R = resume the shutdown set (each window on its own workspace, focus stays).
Shutdown sessions resumed and closed again stay in their section, marked "closed again" (R R skips them).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.markdown import Markdown as RichMarkdown
from rich.rule import Rule
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

import today_crash

CC_PATH = Path.home() / ".local/bin/cc-sessions"
SHOW_LAST = 120          # chat entries rendered per session (older ones are summarised in one line)
# Sessions that ran in an editor's terminal reopen there (extension: vscode-resume/, picks these files up)
EDITORS = {"vscode": ("code", "VS Code"), "cursor": ("cursor", "Cursor")}
EDITOR_REQ = Path.home() / ".cache/today/vscode-resume"
AUTO_REFRESH = 3         # seconds, only while sessions mode is visible (a refresh costs ~10 ms)
PRELOAD_AFTER = 4        # seconds after launch: load once in the background, so the first F3 is instant
EARLIER_DAYS = 14        # "Earlier" shows this many days unless `a` is pressed

# Your own session names, shared with `jump` (SUPER+S, ~/jawahar/Projects/jump): {sessionId: name}
NAMES = Path.home() / ".local/share/jump/names.json"
_names_cache: tuple[float, dict] = (0.0, {})


def load_names() -> dict[str, str]:
    global _names_cache
    try:
        m = NAMES.stat().st_mtime
    except OSError:
        return {}
    if m != _names_cache[0]:
        try:
            _names_cache = (m, json.loads(NAMES.read_text()))
        except (OSError, ValueError):
            return _names_cache[1]
    return _names_cache[1]


def save_name(sid: str, name: str) -> None:
    names = dict(load_names())
    if name:
        names[sid] = name
    else:
        names.pop(sid, None)
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    tmp = NAMES.with_suffix(".tmp")
    tmp.write_text(json.dumps(names, indent=1, ensure_ascii=False))
    tmp.replace(NAMES)


class NameScreen(ModalScreen):
    """n in F3: type a name for the highlighted session (empty = drop the name). Esc cancels."""
    DEFAULT_CSS = """
    NameScreen { align: center middle; }
    #name-box { width: 70; height: auto; border: round $accent; background: $panel; padding: 0 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, title: str, current: str) -> None:
        super().__init__()
        self.title_, self.current = title, current

    def compose(self):
        with Vertical(id="name-box"):
            yield Static(Text.assemble(("Name this session", "bold"), "  ", (self.title_, "dim")))
            yield Input(value=self.current, placeholder="e.g. fiverr  (empty = drop the name)")
            yield Static(Text("Enter save · Esc cancel · SUPER+S finds it by this name", style="dim"))

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        ev.stop()
        self.dismiss(ev.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


HELP_LINE = ("Enter focus / resume · n name it · R resume all from last shutdown · a all/recent · y copy cmd · "
             "r refresh · Ctrl+D/U scroll chat · Alt+2 Claude · F1 / Esc back · F2 fitness")


def load_cc():
    """Import the cc-sessions script (no .py suffix) as a module, or None if it is missing."""
    if not CC_PATH.exists():
        return None
    loader = importlib.machinery.SourceFileLoader("cc_sessions", str(CC_PATH))
    spec = importlib.util.spec_from_loader("cc_sessions", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cc = load_cc()


def live_count() -> int:
    try:
        return len(cc.live_sessions()) if cc else 0
    except Exception:
        return 0


def short_cwd(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p.startswith(home) else p


def local_time(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%d %b %H:%M")
    except ValueError:
        return ""


def lua_str(s: str) -> str:
    """s as a Lua long-bracket string literal ([==[...]==]), safe for any content."""
    n = 0
    while f"]{'=' * n}]" in s:
        n += 1
    return f"[{'=' * n}[{s}]{'=' * n}]"


def spawn_on_ws(argv: list[str], ws: str, follow: bool) -> bool:
    """Start argv through Hyprland so its window opens on workspace `ws` (follow=False: stay where you are)."""
    cmd = " ".join(cc.shq(a) for a in argv)
    rule = ws if follow else f"{ws} silent"
    try:
        r = subprocess.run(["hyprctl", "dispatch", f"hl.dsp.exec_cmd({lua_str(cmd)}, {{ workspace = {lua_str(rule)} }})"],
                           capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and r.stdout.strip() == "ok"


def hypr_clients() -> list[dict]:
    try:
        return json.loads(subprocess.run(["hyprctl", "clients", "-j"], capture_output=True,
                                         text=True, timeout=3).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def locate(pid: int | None, terms: dict[int, str], clients: list[dict]) -> dict | None:
    """Where process `pid` runs, walking up its parents: one of this dashboard's Claude tabs
    ({"tab": ClaudeTerm id}) or a Hyprland window ({"win": pid, "cls", "ws"}). None if not found."""
    if not pid:
        return None
    wins = {c.get("pid"): c for c in clients}
    p = pid
    for _ in range(12):
        if p in terms:
            return {"tab": terms[p]}
        if p in wins:
            c = wins[p]
            return {"win": p, "cls": c.get("class", ""), "ws": str((c.get("workspace") or {}).get("name", "?"))}
        try:
            p = int(Path(f"/proc/{p}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if p <= 1:
            return None
    return None


class ModeLabel(Static):
    """Clickable '⇄ Sessions' label: same as F3."""

    def on_click(self) -> None:
        self.app.action_toggle_sessions()


class SessionList(OptionList):
    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False),
                Binding("g", "first", show=False), Binding("G", "last", show=False)]


class SessionsView(Vertical):
    """The whole sessions mode: top line, list, chat preview."""
    BINDINGS = [
        Binding("r", "refresh", show=False),
        Binding("R", "resume_all", show=False),
        Binding("a", "toggle_all", show=False),
        Binding("y", "copy", show=False),
        Binding("n", "name", show=False),
        Binding("ctrl+d", "chat_scroll(1)", show=False),
        Binding("ctrl+u", "chat_scroll(-1)", show=False),
        Binding("escape", "app.toggle_sessions", show=False),
    ]
    DEFAULT_CSS = """
    SessionsView { height: 1fr; }
    #sess-top { height: 1; background: $boost; padding: 0 2; }
    #sess-status { width: 1fr; }
    #sess-mode { width: auto; color: $accent; text-style: bold; }
    #sess-help { height: 1; padding: 0 2; color: $text-muted; }
    #sess-body { height: 1fr; padding: 0 1; }
    #sess-list { width: 2fr; height: 1fr; border: round $primary-darken-1; border-title-color: $accent; }
    #sess-list:focus { border: round $accent; }
    /* Dark blue bar, not the purple accent: your own names (purple), "restored" and "ws N" stay readable. */
    #sess-list > .option-list--option-highlighted { background: #2f4270; color: #e0e6ff; text-style: bold; }
    #sess-list:focus > .option-list--option-highlighted { background: #3a5290; }
    #sess-side { width: 3fr; height: 1fr; border: round $primary-darken-1; border-title-color: $accent;
                 padding: 0 1; margin: 0 0 0 1; }
    """

    def __init__(self, id: str = "sess") -> None:
        super().__init__(id=id)
        self.rows: dict[str, dict] = {}
        self.taken_at = 0
        self._launched: dict[str, float] = {}   # sessionId -> time we opened a resume window
        self._shown: str | None = None
        self.shutdown: dict | None = None
        self.show_all = False
        self._confirm_all = 0.0                 # time of the first R press
        self.where: dict[str, dict] = {}        # sessionId -> locate() result, running sessions only
        self.also: dict[str, list[str]] = {}    # sessionId -> workspaces of its other windows

    def compose(self):
        with Horizontal(id="sess-top"):
            yield Static(id="sess-status")
            yield ModeLabel("⇄ Career  F1", id="sess-mode")
        yield Static(HELP_LINE, id="sess-help")
        with Horizontal(id="sess-body"):
            yield SessionList(id="sess-list")
            with VerticalScroll(id="sess-side"):
                yield Static(id="sess-chat")

    def on_mount(self) -> None:
        self.query_one("#sess-list").border_title = "Sessions"
        self.query_one("#sess-side").border_title = "Conversation"
        self.set_interval(AUTO_REFRESH, self._auto)
        if cc is None:
            self.query_one("#sess-status", Static).update(f"cc-sessions not found at {CC_PATH}")
            return
        self.query_one("#sess-list", SessionList).add_option(
            Option(Text("  loading sessions…", style="dim italic"), disabled=True))
        self.set_timer(PRELOAD_AFTER, self.action_refresh)

    # ---------------------------------------------------------------- show / refresh
    def activate(self) -> None:
        """Called by the app when F3 shows this view."""
        self.action_refresh()
        self.call_after_refresh(self.query_one("#sess-list").focus)

    def _auto(self) -> None:
        if getattr(self.app, "sess_mode", False) and self.display:
            self.action_refresh()

    def action_refresh(self) -> None:
        if cc is not None:
            self.load()

    @work(thread=True, exclusive=True, group="sess-load")
    def load(self) -> None:
        try:
            cc.snapshot()
            taken, rows = cc.view()
            shut = cc.last_shutdown()
        except Exception as e:   # a bad transcript must not kill the dashboard
            self.app.call_from_thread(self.notify, f"cc-sessions failed: {e}", severity="error")
            if not self.app.is_headless:
                today_crash.handle(e, "sessions mode: loading the list", handled=True)
            return
        clients = hypr_clients() if any(r["running"] for r in rows) else []
        self.app.call_from_thread(self._apply, taken, rows, shut, clients)

    def _sections(self, rows: list[dict]) -> tuple[list[dict], list[dict], list[dict], int]:
        """running / still-closed-since-shutdown / earlier (+ how many earlier are hidden)."""
        down = {s["sessionId"] for s in (self.shutdown or {}).get("sessions", [])}
        running = [r for r in rows if r["running"]]
        # Resumed and closed again since then stays here too, marked "closed again" (not counted to resume).
        restore = [r for r in rows if not r["running"] and r["sessionId"] in down]
        keep = {r["sessionId"] for r in restore}
        rest = [r for r in rows if not r["running"] and r["sessionId"] not in keep]
        cutoff = time.time() - EARLIER_DAYS * 86400
        earlier = rest if self.show_all else [r for r in rest if r["active"] >= cutoff]
        return running, restore, earlier, len(rest) - len(earlier)

    def _terms(self) -> dict[int, str]:
        f = getattr(self.app, "claude_terms", None)
        return f() if f else {}

    def _place(self, sid: str) -> str:
        """'ws 6' / 'here · Fitness → Coach' for a running session, '' if unknown."""
        w = self.where.get(sid)
        if not w:
            return ""
        if "tab" in w:
            return "here · " + getattr(self.app, "TERM_PLACES", {}).get(w["tab"], "a Claude tab")
        if w["cls"] == "today-dashboard":
            return "here · dashboard"
        side = {"today-career": "F1", "today-fit": "F2", "today-sess": "F3", "today-aud": "F4"}.get(w["cls"])
        return f"{side} window · ws {w['ws']}" if side else f"ws {w['ws']}"

    def _apply(self, taken: int, rows: list[dict], shut: dict | None = None, clients: list | None = None) -> None:
        self.taken_at = taken
        self.shutdown = shut
        self.rows = {r["sessionId"]: r for r in rows}
        terms = self._terms()
        self.where = {r["sessionId"]: w for r in rows if r["running"]
                      and (w := locate(r.get("pid"), terms, clients or [])) is not None}
        # The same session open in a second window: shown on its row, two Claudes on one transcript clash.
        self.also = {r["sessionId"]: [w["ws"] if w and "ws" in w else "?" for w in
                                      (locate(p, terms, clients or []) for p in r["alsoPids"])]
                     for r in rows if r["running"] and r.get("alsoPids")}
        ol = self.query_one("#sess-list", SessionList)
        keep = ol.highlighted_option.id if ol.highlighted_option is not None else None
        running, restore, earlier, hidden = self._sections(rows)
        down = {s["sessionId"] for s in (shut or {}).get("sessions", [])}

        when = datetime.fromtimestamp(shut["at"]).strftime("%a %d %b %H:%M") if shut else ""
        resumed = sum(r["sessionId"] in down for r in running)
        pending = sum(r.get("reason") != "exit" for r in restore)
        again = (f" · {resumed} running again" if resumed else "") + \
            (f" · {len(restore) - pending} closed again" if len(restore) > pending else "")
        if not shut:
            shut_note = "none recorded yet (fills in at your next shutdown)"
        elif pending:
            shut_note = f"{when} · {pending} to resume{again} · R R = resume all"
        else:
            shut_note = f"{when} · all handled ✓{again}"
        span = "all" if self.show_all else f"last {EARLIER_DAYS} days"
        sections = [
            (Text(f"● Running now ({len(running)})", style="bold #9ece6a"), running, "nothing running"),
            (Text(f"⏻ Open at last shutdown · {shut_note}", style="bold #e0af68"), restore, ""),
            (Text(f"○ Earlier · {span}" + (f" · {hidden} older hidden (a)" if hidden else ""), style="bold #7aa2f7"),
             earlier, "nothing in this range"),
        ]
        opts: list[Option] = []
        for i, (head, items, empty) in enumerate(sections):
            if i:
                opts.append(Option(Text(""), disabled=True))
            opts.append(Option(head, disabled=True))
            if not items:
                if empty:
                    opts.append(Option(Text(f"    {empty}", style="dim italic"), disabled=True))
                continue
            groups: dict[str, list[dict]] = {}
            for r in items:
                groups.setdefault(r["cwd"], []).append(r)
            # Folders by their newest session: an old folder never sits above a newer one.
            for cwd in sorted(groups, key=lambda c: -max(r["active"] for r in groups[c])):
                opts.append(Option(Text("  " + short_cwd(cwd), style="bold dim"), disabled=True))
                for r in sorted(groups[cwd], key=lambda r: -r["active"]):
                    opts.append(Option(self._row_text(r, r["sessionId"] in down), id=r["sessionId"]))
        # Auto refresh runs every few seconds: rebuild only when something shown changed
        # (a rebuild resets the scroll position and re-renders the chat preview).
        sig = [(str(o.prompt), o.id) for o in opts]
        if sig == getattr(self, "_sig", None):
            self._status(len(running), len(restore), len(earlier))
            return
        self._sig = sig
        y = ol.scroll_y
        ol.clear_options()
        ol.add_options(opts)
        ids = [o.id for o in opts]
        if keep is not None and keep in ids:   # headers / placeholder have id None
            ol.highlighted = ids.index(keep)
            # "12s ago" ticks on busy sessions rebuild the list often: keep the view where it was
            self.call_after_refresh(lambda: ol.scroll_to(y=y, animate=False))
        elif opts:
            ol.highlighted = next((i for i, o in enumerate(opts) if not o.disabled), None)
        self._status(len(running), len(restore), len(earlier))

    def _row_text(self, r: dict, from_shutdown: bool = False) -> Text:
        t = Text("    ")
        if r["running"]:
            t.append("● ", style="bold #9ece6a")
        elif from_shutdown and r.get("reason") != "exit":
            t.append("⏻ ", style="bold #e0af68")
        else:
            t.append("○ ", style="dim")
        title = r.get("title") or r.get("name") or r["desc"]["first"] or "(untitled)"
        own = load_names().get(r["sessionId"])
        if own:   # your name (n / jump name) first, Claude's title after it
            t.append(cc.clip(own, 30), style="bold #bb9af7")
            t.append("  " + cc.clip(title, 40), style="dim")
        else:
            t.append(cc.clip(title, 56))
        t.append(f"  {cc.ago(r['active'])} · {r['desc']['turns']} turns", style="dim")
        if r["running"] and from_shutdown:
            t.append(" · restored", style="dim #e0af68")
        elif from_shutdown and r.get("reason") == "exit":
            t.append(" · closed again", style="dim")
        if from_shutdown and not r["running"] and r.get("ws") and r.get("host") not in EDITORS:
            t.append(f" · ws {r['ws']}", style="dim #7dcfff")
        if r.get("host") in EDITORS:
            t.append(f" · {EDITORS[r['host']][1]}", style="#bb9af7")
        place = self._place(r["sessionId"]) if r["running"] else ""
        if place:
            t.append(f"  {place}", style="bold #e0af68" if place.startswith("here") else "bold #7dcfff")
        if r["running"] and self.also.get(r["sessionId"]):
            t.append(f" · also open on ws {', '.join(self.also[r['sessionId']])}", style="bold #f7768e")
        return t

    def _status(self, run: int, restore: int, earlier: int) -> None:
        s = Text()
        s.append("Claude Code sessions", style="bold")
        s.append(f"  ·  {run} running · {restore} from last shutdown · {earlier} earlier", style="dim")
        s.append(f"  ·  snapshot {cc.ago(self.taken_at)}", style="dim")
        self.query_one("#sess-status", Static).update(s)

    def action_toggle_all(self) -> None:
        self.show_all = not self.show_all
        self.action_refresh()

    # ---------------------------------------------------------------- preview
    def on_option_list_option_highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        ev.stop()
        sid = ev.option.id
        if sid and sid != self._shown and sid in self.rows:
            self._shown = sid
            self.preview(self.rows[sid])

    @work(thread=True, exclusive=True, group="sess-preview")
    def preview(self, r: dict) -> None:
        msgs = cc.messages(r["cwd"], r["sessionId"])
        own = load_names().get(r["sessionId"])
        head = Text(r.get("title") or r["desc"]["first"] or "(untitled)", style="bold")
        if own:
            head = Text.assemble((own, "bold #bb9af7"), "  ", head)
        parts = [head,
                 Text(f"{short_cwd(r['cwd'])} · {r['sessionId'][:8]} · "
                      f"{('running · ' + (self._place(r['sessionId']) or 'window not found')) if r['running'] else 'closed'}"
                      f" · {r['desc']['turns']} turns · "
                      f"{r['desc']['tools']} tool calls", style="dim")]
        if len(msgs) > SHOW_LAST:
            parts.append(Text(f"… {len(msgs) - SHOW_LAST} earlier entries not shown", style="dim italic"))
        tools: list[str] = []

        def flush():
            if tools:
                names = ", ".join(dict.fromkeys(t for t in tools if t))
                parts.append(Text(f"  ⚙ {len(tools)} tool step{'s' * (len(tools) > 1)}"
                                  f"{' · ' + cc.clip(names, 70) if names else ''}", style="dim"))
                tools.clear()

        for m in msgs[-SHOW_LAST:]:
            if m["kind"] == "tool":
                tools.append(m["text"])
            elif m["kind"] == "result":
                tools.append("")
            else:
                flush()
                who = "You" if m["role"] == "user" else "Claude"
                parts.append(Rule(f"{who} · {local_time(m['ts'])}", align="left",
                                  style="#7aa2f7" if who == "You" else "#9ece6a"))
                text = m["text"] if len(m["text"]) < 12000 else m["text"][:12000] + "\n…"
                parts.append(Text(text) if who == "You" else RichMarkdown(text))
        flush()
        self.app.call_from_thread(self._show_chat, r["sessionId"], Group(*parts))

    def _show_chat(self, sid: str, body) -> None:
        if sid != self._shown:
            return   # the cursor moved on while this was rendering
        self.query_one("#sess-chat", Static).update(body)
        self.query_one("#sess-side", VerticalScroll).scroll_end(animate=False)

    def action_chat_scroll(self, step: int) -> None:
        side = self.query_one("#sess-side", VerticalScroll)
        side.scroll_relative(y=step * max(1, side.scrollable_content_region.height // 2), animate=False)

    # ---------------------------------------------------------------- actions
    def _current(self) -> dict | None:
        o = self.query_one("#sess-list", SessionList).highlighted_option
        return self.rows.get(o.id) if o is not None and o.id else None

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        ev.stop()
        r = self.rows.get(ev.option.id or "")
        if r is not None:
            self.open_session(r)

    def open_session(self, r: dict) -> None:
        """Running: focus the window / dashboard tab it lives in. Closed: resume it (see _launch)."""
        title = cc.clip(r.get("title") or r["desc"]["first"] or r["sessionId"][:8], 40)
        if r["running"]:
            w = locate(r.get("pid"), self._terms(), hypr_clients())   # fresh: it may have moved
            if w is None:
                self.notify("It is running, but its window was not found.", severity="warning")
                return
            self.where[r["sessionId"]] = w
            if "tab" in w and hasattr(self.app, "goto_term"):
                self.app.goto_term(w["tab"])
                self.notify(f"{self._place(r['sessionId'])}: {title}")
                return
            subprocess.run(["hyprctl", "dispatch", f'hl.dsp.focus({{ window = "pid:{w["win"]}" }})'],
                           capture_output=True, check=False)
            self.notify(f"Workspace {w['ws']} · {w['cls']}: {title}")
            return
        err = self._launch(r, title)
        if err:
            self.notify(err, severity="warning" if err.startswith("Already") else "error")
            return
        where = (EDITORS[r["host"]][1] if r.get("host") in EDITORS
                 else f"new window on ws {r['ws']}" if r.get("ws") else "new window")
        self.notify(f"Resuming in {where}: {title}")
        self.set_timer(2, self.action_refresh)

    def _launch(self, r: dict, title: str, follow: bool = True) -> str | None:
        """Resume a closed session: in its dashboard Claude tab if it was last open there (and that tab
        is free), else `claude --resume` in a new Alacritty window on the workspace it last ran on
        (follow=False: open it there without switching). Returns an error or None."""
        if time.time() - self._launched.get(r["sessionId"], 0) < 20:
            return "Already opening that session…"
        owner = getattr(self.app, "term_owning", lambda _: None)(r["sessionId"])
        if owner and owner not in self._terms().values():
            self._launched[r["sessionId"]] = time.time()
            self.app.resume_in_term(owner, r["sessionId"])
            return None
        if r.get("host") in EDITORS and shutil.which(EDITORS[r["host"]][0]) and Path(r["cwd"]).is_dir():
            # The editor window for that folder (opened or focused by `code <cwd>`) claims the request
            # and opens a terminal running `claude --resume`.
            EDITOR_REQ.mkdir(parents=True, exist_ok=True)
            for old in EDITOR_REQ.glob("*.json"):   # never claimed (window closed / folder moved)
                if time.time() - old.stat().st_mtime > 300:
                    old.unlink(missing_ok=True)
            tmp = EDITOR_REQ / f".{r['sessionId']}.tmp"
            tmp.write_text(json.dumps({"sid": r["sessionId"], "cwd": r["cwd"], "title": title, "at": time.time()}))
            tmp.replace(EDITOR_REQ / f"{r['sessionId']}.json")
            subprocess.Popen([EDITORS[r["host"]][0], r["cwd"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._launched[r["sessionId"]] = time.time()
            return None
        missing = [b for b in ("alacritty", "claude") if not shutil.which(b)]
        if missing:
            return f"not on PATH: {', '.join(missing)}"
        if not Path(r["cwd"]).is_dir():
            return f"Folder is gone: {r['cwd']}"
        argv = ["alacritty", "--class", "today-cc-resume", "--title", f"Claude · {title}",
                "--working-directory", r["cwd"], "-e", "claude", "--resume", r["sessionId"]]
        if not (r.get("ws") and spawn_on_ws(argv, r["ws"], follow)):
            subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._launched[r["sessionId"]] = time.time()
        return None

    def action_resume_all(self) -> None:
        """R twice within 4 s: resume every session from the last shutdown that is still closed."""
        _, restore, _, _ = self._sections(list(self.rows.values()))
        restore = [r for r in restore if r.get("reason") != "exit"]   # not the ones closed again
        if not restore:
            self.notify("Nothing from the last shutdown left to resume.")
            return
        if time.time() - self._confirm_all > 4:
            self._confirm_all = time.time()
            self.notify(f"Press R again to open {len(restore)} window{'s' * (len(restore) > 1)}.")
            return
        self._confirm_all = 0.0
        errors = []
        for r in restore:
            title = cc.clip(r.get("title") or r["desc"]["first"] or r["sessionId"][:8], 40)
            err = self._launch(r, title, follow=False)
            if err:
                errors.append(f"{title}: {err}")
        opened = len(restore) - len(errors)
        self.notify(f"Resuming {opened} session{'s' * (opened != 1)}"
                    + (f" · {len(errors)} skipped: " + "; ".join(errors) if errors else ""),
                    severity="warning" if errors else "information")
        self.set_timer(2, self.action_refresh)

    def action_name(self) -> None:
        """n: give the highlighted session your own name (shared with jump / SUPER+S)."""
        r = self._current()
        if r is None:
            return
        sid = r["sessionId"]
        title = cc.clip(r.get("title") or r["desc"]["first"] or sid[:8], 50)

        def done(name: str | None) -> None:
            if name is None:
                return
            save_name(sid, name)
            self.notify(f"Named: {name}" if name else "Name dropped.")
            self.action_refresh()
            self.preview(r)      # redraw the preview header too

        self.app.push_screen(NameScreen(title, load_names().get(sid, "")), done)

    def action_copy(self) -> None:
        r = self._current()
        if r is None:
            return
        if shutil.which("wl-copy"):
            subprocess.run(["wl-copy"], input=r["resume"], text=True, check=False)
            self.notify("Resume command copied.")
        else:
            self.notify(r["resume"])
