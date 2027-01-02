"""Audio mode (F4) for the Today dashboard: pick speaker / mic, connect Bluetooth, record meetings
and speech practice.

No logic of its own: it loads `meetrec` (next to this file, also ~/.local/bin/meetrec) as a module.
Recording runs in a detached ffmpeg, so it keeps going when the dashboard closes; Waybar and
SUPER+SHIFT+R drive the same recorder.

Left:  Speaker (default sink) · Microphone (default source; Claude Code /voice records from it) ·
       Bluetooth (paired devices, Enter = connect / disconnect).
Right: Recorder (status, live Me / Them levels) · Recordings (Enter = open the note) ·
       details of the highlighted recording + the speech-practice trend.
w = listener mode ("watch"): pick a source (a media player + its window), then only what the speaker plays is recorded and
transcribed at each pause, in video time, with a frame every 30 s (meetrec_listend.py). f flags "didn't catch".
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import urllib.parse
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

import today_crash

HERE = Path(__file__).resolve().parent
VAULT = Path.home() / "Documents/Obsidian Vault"
PRACTICE_LOG = VAULT / "Personal/Speech/practice-scores.jsonl"
GRADE_LOG = VAULT / "Personal/Speech/drill-scores.jsonl"   # one row per graded drill, written by the Claude tab
HELP_LINE = ("Enter set default / connect / open note · Space meeting · p practice · w listen · f flag · "
             "t re-transcribe · v pavucontrol · Tab next list · Alt+2 Drills · Alt+3 Claude · F1 / Esc back")


def load_drills():
    try:
        spec = importlib.util.spec_from_file_location("speech_drills", HERE / "speech_drills.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def load_meetrec():
    p = HERE / "meetrec"
    if not p.exists():
        return None
    loader = importlib.machinery.SourceFileLoader("meetrec", str(p))
    spec = importlib.util.spec_from_loader("meetrec", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


mr = load_meetrec()
try:
    import audio_settings   # next to this file (the dashboard's folder is on sys.path)
except ImportError:
    audio_settings = None
sd = load_drills()


def rec_label() -> str:
    """Top-bar text in career mode: shows a running recording so it is never forgotten."""
    if mr is None:
        return "⇄ Audio  F4"
    try:
        st = mr.status()
    except Exception:
        return "⇄ Audio  F4"
    if st["recording"]:
        return f"● REC {mr.fmt_dur(st['elapsed'])} · F4"
    return "⇄ Audio  F4"


def level_bar(db: float | None, width: int = 28) -> Text:
    if db is None:
        return Text("·" * width, style="dim")
    frac = max(0.0, min(1.0, (db + 60) / 60))   # -60 dBFS = empty, 0 = full
    n = int(frac * width)
    color = "#9ece6a" if db < -12 else "#e0af68" if db < -3 else "#f7768e"
    t = Text("█" * n, style=color)
    t.append("░" * (width - n), style="dim")
    t.append(f" {db:5.0f} dB" if db > -100 else "   silent", style="dim")
    return t


def open_in_obsidian(path: Path) -> bool:
    try:
        rel = path.relative_to(VAULT).with_suffix("")
    except ValueError:
        return False
    uri = "obsidian://open?" + urllib.parse.urlencode({"vault": VAULT.name, "file": str(rel)},
                                                      quote_via=urllib.parse.quote)
    subprocess.Popen(["xdg-open", uri], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


class SourcePicker(ModalScreen):
    """Listener mode: what to follow. A media player gives video timestamps + rewind detection; its window
    gives the frames. Esc cancels."""
    BINDINGS = [Binding("escape", "cancel", show=False), Binding("j", "down", show=False),
                Binding("k", "up", show=False)]
    DEFAULT_CSS = """
    SourcePicker { align: center middle; }
    #src-box { width: 100; height: auto; max-height: 85%; border: round $accent; background: $panel; padding: 1 2; }
    #src-hint { color: $text-muted; margin-top: 1; }
    #src-box OptionList { height: auto; max-height: 18; margin-top: 1; }
    """

    def __init__(self, sources: list[dict]) -> None:
        super().__init__()
        self.sources = sources + [{"player": None, "title": "", "window": None, "speaker_only": True}]

    @staticmethod
    def row(s: dict) -> Text:
        if s.get("speaker_only"):
            t = Text("   Speaker only", style="bold")
            t.append("  no player, no frames: listening-time stamps, replays found by text", style="dim")
            return t
        w = s.get("window")
        if s.get("player"):
            playing = s.get("status") == "Playing"
            t = Text("▶  " if playing else "⏸  ", style="bold #9ece6a" if playing else "#e0af68")
            t.append((s.get("title") or "?")[:52], style="bold")
            if s.get("pos") is not None:
                t.append(f"  {mr.fmt_dur(s['pos'])}" + (f"/{mr.fmt_dur(s['length'])}" if s.get("length") else ""),
                         style="dim")
            t.append(f"  · {s['player'].split('.')[0]}", style="#7aa2f7")
            t.append(f"  · window ws {w['workspace']}" if w else "  · no window: no frames", style="dim")
            return t
        t = Text("▢  ", style="dim")
        t.append(f"{w['app_id']}: {w['title'][:50]}")
        t.append(f"  · ws {w['workspace']} · frames only, no player", style="dim")
        return t

    def compose(self):
        with Vertical(id="src-box"):
            yield Static(Text("👂 Listener mode: what are you listening to?", style="bold"))
            yield Static(Text("Records only what the speaker plays (no mic). Transcribed each time you pause, "
                              "in video time; rewinds are listed as parts you replayed; a frame of the window "
                              "every 30 s.", style="dim"))
            ign = ", ".join(audio_settings.listen_ignore()) if audio_settings else ""
            yield Static(Text(f"Never recorded: {ign or 'nothing'} (your music keeps playing; change with "
                              "`meetrec listen-ignore app,app`). The app you pick is always recorded.", style="dim"))
            yield OptionList(*[self.row(s) for s in self.sources], id="src-list")
            yield Static("Enter start · Esc cancel · while listening: f flag (didn't catch) · w stop", id="src-hint")

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        ol.highlighted = 0
        ol.focus()

    def action_down(self) -> None:
        self.query_one(OptionList).action_cursor_down()

    def action_up(self) -> None:
        self.query_one(OptionList).action_cursor_up()

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        ev.stop()
        self.dismiss(self.sources[ev.option_index])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ModeLabel(Static):
    """Clickable '⇄ Audio' label: same as F4."""

    def on_click(self) -> None:
        self.app.action_toggle_audio()


class AudioList(OptionList):
    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]


class AudioView(Vertical):
    BINDINGS = [
        Binding("space", "record(False)", show=False),
        Binding("p", "record(True)", show=False),
        Binding("w", "listen", show=False),
        Binding("f", "flag", show=False),
        Binding("t", "retranscribe", show=False),
        Binding("v", "pavucontrol", show=False),
        Binding("r", "refresh", show=False),
        Binding("o", "open_note", show=False),
        Binding("g", "grade", show=False),
        Binding("escape", "app.toggle_audio", show=False),
    ]
    DEFAULT_CSS = """
    AudioView { height: 1fr; }
    #aud-top { height: 1; background: $boost; padding: 0 2; }
    #aud-status { width: 1fr; }
    #aud-mode { width: auto; color: $accent; text-style: bold; }
    #aud-help { height: 1; padding: 0 2; color: $text-muted; }
    #aud-body { height: 1fr; padding: 0 1; }
    #aud-left, #aud-right { width: 1fr; height: 1fr; }
    #aud-right { margin: 0 0 0 1; }
    AudioList { height: auto; max-height: 12; border: round $primary-darken-1; border-title-color: $accent; }
    AudioList:focus { border: round $accent; }
    #aud-bt { height: 1fr; max-height: 100%; }
    #aud-rec { height: auto; border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; }
    #aud-list { height: 1fr; max-height: 100%; }
    #aud-detail-wrap { height: 1fr; border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; }
    """

    def __init__(self, id: str = "aud") -> None:
        super().__init__(id=id)
        self.dev: dict = {}
        self.bt: list[dict] = []
        self.recs: list[dict] = []
        self._bt_busy: set[str] = set()
        self.grades: dict[str, dict] = {}       # note path -> grade row (drill-scores.jsonl)

    def compose(self):
        with Horizontal(id="aud-top"):
            yield Static(id="aud-status")
            yield ModeLabel("⇄ Career  F1", id="aud-mode")
        yield Static(HELP_LINE, id="aud-help")
        with Horizontal(id="aud-body"):
            with Vertical(id="aud-left"):
                yield AudioList(id="aud-spk")
                yield AudioList(id="aud-mic")
                yield AudioList(id="aud-bt")
            with Vertical(id="aud-right"):
                yield Static(id="aud-rec")
                yield AudioList(id="aud-list")
                with VerticalScroll(id="aud-detail-wrap"):
                    yield Static(id="aud-detail")

    def on_mount(self) -> None:
        titles = {"#aud-spk": "Speaker (output)", "#aud-mic": "Microphone (input) · Claude /voice uses this",
                  "#aud-bt": "Bluetooth (paired)", "#aud-rec": "Recorder", "#aud-list": "Recordings",
                  "#aud-detail-wrap": "Details · speech-practice trend"}
        for sel, t in titles.items():
            self.query_one(sel).border_title = t
        self.set_interval(0.5, self._tick_rec)
        self.set_interval(3, self._tick_dev)
        if mr is None:
            self.query_one("#aud-status", Static).update(f"meetrec not found in {HERE}")

    # ---------------------------------------------------------------- show / refresh
    def activate(self) -> None:
        self.action_refresh()
        self.call_after_refresh(self.query_one("#aud-mic").focus)

    def _shown(self) -> bool:   # its mode is open and this tab (not the Claude tab) is showing
        return bool(getattr(self.app, "aud_mode", False)) and self.display

    def _tick_rec(self) -> None:
        if self._shown() and mr is not None:
            self._render_rec()

    def _tick_dev(self) -> None:
        if self._shown() and mr is not None:
            self.load()

    def action_refresh(self) -> None:
        if mr is not None:
            self.load(bt=True)
            self._render_rec()

    @work(thread=True, exclusive=True, group="aud-load")
    def load(self, bt: bool = False) -> None:
        try:
            dev = mr.devices()
            bts = mr.bt_devices()
            recs = mr.recordings(40)
        except Exception as e:
            self.app.call_from_thread(self.notify, f"audio: {e}", severity="error")
            if not self.app.is_headless:
                today_crash.handle(e, "audio mode: loading devices and recordings", handled=True)
            return
        self.app.call_from_thread(self._apply, dev, bts, recs)

    def _apply(self, dev: dict, bts: list[dict] | None, recs: list[dict]) -> None:
        bt_changed = bts is not None and bts != self.bt
        if bts is not None:
            self.bt = bts
        if dev != self.dev:
            self.dev = dev
            self._fill("#aud-spk", [self._sink_row(s) for s in dev["sinks"]])
            self._fill("#aud-mic", [self._mic_row(m) for m in dev["mics"]])
        if bt_changed or not self.query_one("#aud-bt", AudioList).option_count:
            self._fill("#aud-bt", [self._bt_row(b) for b in self.bt] or
                       [Option(Text("no paired devices (pair once with bluetoothctl)", style="dim italic"),
                               disabled=True)])
        grades = self._load_grades()
        if recs != self.recs or grades != self.grades or not self.query_one("#aud-list", AudioList).option_count:
            self.grades = grades
            self.recs = recs
            self._fill("#aud-list", [self._rec_row(r) for r in recs] or
                       [Option(Text("nothing recorded yet · Space = meeting, p = practice", style="dim italic"),
                               disabled=True)])
            self._render_detail()
        self._render_status()

    def _fill(self, sel: str, opts: list[Option]) -> None:
        ol = self.query_one(sel, AudioList)
        keep = ol.highlighted_option.id if ol.highlighted_option is not None else None
        ol.clear_options()
        ol.add_options(opts)
        ids = [o.id for o in opts]
        if keep in ids:
            ol.highlighted = ids.index(keep)
        elif opts and ol.highlighted is None:
            first = next((i for i, o in enumerate(opts) if not o.disabled), None)
            ol.highlighted = first

    # ---------------------------------------------------------------- rows
    @staticmethod
    def _sink_row(s: dict) -> Option:
        t = Text("● " if s["default"] else "  ", style="bold #9ece6a")
        t.append(s["desc"], style="bold" if s["default"] else "")
        if s["bluetooth"]:
            t.append("  · Bluetooth", style="#7aa2f7")
        if "aloop" in s["name"]:
            t.append("  (virtual loopback)", style="dim")
        return Option(t, id=s["name"])

    @staticmethod
    def _mic_row(m: dict) -> Option:
        t = Text("● " if m["default"] else "  ", style="bold #9ece6a")
        t.append(m["desc"], style="bold" if m["default"] else "")
        if m["bluetooth"]:
            t.append("  · Bluetooth", style="#7aa2f7")
            if m["is_output_device"]:
                t.append("  ⚠ your current speaker: using its mic drops it to call quality", style="#f7768e")
            else:
                t.append("  (switches to headset mode while in use)", style="dim")
        if "loopback" in m["name"].lower() or "aloop" in m["name"]:
            t.append("  (virtual loopback)", style="dim")
        return Option(t, id=m["name"])

    def _bt_row(self, b: dict) -> Option:
        half = b["connected"] and not b.get("audio", True)
        mark, style = ("◐ ", "bold #e0af68") if half else ("● ", "bold #9ece6a") if b["connected"] else ("○ ", "dim")
        t = Text(mark, style=style)
        t.append(b["name"], style="bold" if b["connected"] else "")
        if b["mac"] in self._bt_busy:
            t.append("  · working…", style="#e0af68")
        elif half:
            t.append("  · connected but no audio · Enter to reconnect", style="#e0af68")
        elif b["connected"]:
            t.append("  · connected · Enter to disconnect", style="dim")
        else:
            t.append("  · Enter to connect", style="dim")
        return Option(t, id=b["mac"])

    def _rec_row(self, r: dict) -> Option:
        when = datetime.fromtimestamp(r["start"]).strftime("%a %d %b %H:%M")
        icon = "🎙" if r.get("mode") == "practice" else "👂" if r.get("mode") == "listen" else "●"
        t = Text(f"{icon} {when}  ", style="bold" if r.get("status") == "recording" else "")
        t.append(f"{'drill' if r.get('drill') else r.get('mode', '?'):8} ", style="#bb9af7" if r.get("drill") else "#7aa2f7")
        t.append(f"{mr.fmt_dur(r.get('duration', 0)) if r.get('duration') else '':>7}  ", style="dim")
        st = r.get("status", "?")
        if st == "done":
            t.append("✓ transcript", style="#9ece6a")
            g = self.grades.get(r.get("note", ""))
            if r.get("drill"):
                t.append(f"  ★ {g.get('overall', '?')}/10" if g else "",
                         style="bold #e0af68" if g else "dim")
            if r.get("score"):
                s = r["score"]
                t.append(f"  {s['wpm']} wpm · {s['fillers_per_min']} fillers/min", style="dim")
        elif st == "transcribing":
            p = r.get("progress")
            t.append(f"⏳ transcribing {int(p * 100)}%" if p else "⏳ transcribing (loading model)",
                     style="#e0af68")
        elif st == "queued":
            t.append("⏳ queued", style="#e0af68")
        elif st == "recording":
            t.append("● listening" if r.get("mode") == "listen" else "● recording", style="bold #f7768e")
        elif st == "error":
            t.append("✗ failed (t = retry)", style="#f7768e")
        else:
            t.append(st, style="dim")
        if r.get("title"):
            t.append(f"  {r['title']}", style="italic")
        return Option(t, id=r["file"])

    # ---------------------------------------------------------------- render
    def _render_status(self) -> None:
        d = self.dev
        spk = next((s["desc"] for s in d.get("sinks", []) if s["default"]), "?")
        mic = next((m["desc"] for m in d.get("mics", []) if m["default"]), "?")
        t = Text("🔈 ", style="bold")
        t.append(spk, style="bold")
        t.append("    🎙 ", style="bold")
        t.append(mic, style="bold")
        self.query_one("#aud-status", Static).update(t)

    def _render_rec(self) -> None:
        try:
            st = mr.status()
        except Exception as e:
            self.query_one("#aud-rec", Static).update(Text(f"recorder error: {e}", style="#f7768e"))
            return
        if st["recording"]:
            head = Text("● REC ", style="bold #f7768e")
            head.append(mr.fmt_dur(st["elapsed"]), style="bold")
            head.append(f"   {st['mode']}", style="#7aa2f7")
            head.append("   w = stop · f = flag" if st["mode"] == "listen" else "   Space / p = stop", style="dim")
            if st["mode"] == "listen":
                lines = [head, *self._listen_lines(st)]
                self.query_one("#aud-rec", Static).update(Group(*lines))
                self.query_one("#aud-rec").border_title = "Recorder · listening"
                return
            lines = [head, Text(""), Text("Me   ", style="bold") + level_bar(st["level_me"]),
                     Text(f"     {st['mic_desc']}", style="dim")]
            if st["mode"] == "meeting":
                lines += [Text("Them ", style="bold") + level_bar(st["level_them"]),
                          Text(f"     {st['speaker_desc']}", style="dim")]

            self.query_one("#aud-rec", Static).update(Group(*lines))
            self.query_one("#aud-rec").border_title = "Recorder · recording"
            return
        d = self.dev
        spk = next((s["desc"] for s in d.get("sinks", []) if s["default"]), "?")
        mic_row = next((m for m in d.get("mics", []) if m["default"]), None)
        t = Text("○ Idle\n\n", style="bold")
        t.append("Space", style="bold #7aa2f7")
        t.append("  meeting: Me = ")
        t.append(mic_row["desc"] if mic_row else "?", style="bold")
        t.append(", Them = ")
        t.append(spk, style="bold")
        t.append("\n")
        t.append("p    ", style="bold #7aa2f7")
        t.append("  speech practice: mic only, scored for pace / fillers / pauses\n")
        t.append("w    ", style="bold #7aa2f7")
        t.append("  listen: a video / podcast (speaker only), transcribed at each pause, frames every 30 s\n")
        t.append("Alt+2", style="bold #bb9af7")
        t.append(" Drills: interview / client cards, answer out loud, Claude grades it\n")
        t.append("Transcripts are made locally after you stop (faster-whisper), then land in the vault.",
                 style="dim")
        if mic_row and mic_row.get("is_output_device"):
            t.append("\n⚠ The mic is your speaker's own mic: recording will drop the speaker to call quality.",
                     style="#f7768e")
        self.query_one("#aud-rec", Static).update(t)
        self.query_one("#aud-rec").border_title = "Recorder"

    @staticmethod
    def _listen_lines(st: dict) -> list:
        lv = st.get("live") or {}
        out = [Text("")]
        t = Text("     ")
        if not lv:
            t.append("starting the session (≈ 5–20 s)…", style="#e0af68")
            return out + [t, Text("Them ", style="bold") + level_bar(st.get("level_them"))]
        playing = lv.get("status") == "Playing"
        t = Text("▶ " if playing else "⏸ " if lv.get("status") in ("Paused", "Stopped") else "? ",
                 style="bold #9ece6a" if playing else "#e0af68")
        t.append((lv.get("title") or "speaker")[:60], style="bold")
        if lv.get("pos") is not None:
            t.append(f"  {mr.fmt_dur(lv['pos'])}" + (f" / {mr.fmt_dur(lv['length'])}" if lv.get("length") else ""))
        if lv.get("rate") and abs(lv["rate"] - 1) > 0.1:
            t.append(f"  ({lv['rate']:.2g}x)", style="dim")
        out.append(t)
        out.append(Text("Them ", style="bold") + level_bar(st.get("level_them")))
        s = Text(f"{lv.get('words', 0)} words · {lv.get('rewinds', 0)} replayed · {lv.get('flags', 0)} flagged · "
                 f"{lv.get('frames', 0)} frames", style="#9ece6a")
        if lv.get("stopping"):
            s.append("   finishing the transcript…", style="#e0af68")
        elif lv.get("busy"):
            s.append("   transcribing…", style="#e0af68")
        elif not lv.get("ready"):
            s.append("   loading Whisper…", style="dim")
        elif lv.get("pending", 0) > 3:
            s.append(f"   {int(lv['pending'])} s waiting for a pause", style="dim")
        out.append(s)
        out.append(Text(f"note: {Path(lv.get('note', '')).name}  (o opens it; it fills in at each pause)", style="dim"))
        if not lv.get("window"):
            out.append(Text("no window: no frames", style="dim"))
        return out

    def _render_detail(self) -> None:
        ol = self.query_one("#aud-list", AudioList)
        cur = ol.highlighted_option.id if ol.highlighted_option is not None else None
        r = next((x for x in self.recs if x["file"] == cur), None)
        parts: list = []
        if r:
            t = Text(f"{Path(r['file']).name}\n", style="bold")
            t.append(f"mic: {r.get('mic_desc', '?')}\n", style="dim")
            if r.get("speaker_desc"):
                t.append(f"speaker: {r['speaker_desc']}\n", style="dim")
            if r.get("note"):
                t.append(f"note: {Path(r['note']).name}  (Enter / o opens it)\n", style="#9ece6a")
            if r.get("mode") == "listen":
                src = r.get("source") or {}
                lst = r.get("listen") or {}
                t.append(f"listened to: {src.get('player') or 'speaker only'}"
                         f"{' · window ' + src['window']['app_id'] if src.get('window') else ''}\n", style="dim")
                if lst:
                    t.append(f"{(r.get('words') or {}).get('them', 0)} words · {len(lst.get('rewinds', []))} rewinds · "
                             f"{len(lst.get('flags', []))} flagged · {len(lst.get('frames', []))} frames\n")
                t.append("ask about it in the Claude tab (Alt+3)\n", style="dim")
            elif r.get("words"):
                t.append(f"words: Me {r['words']['me']} · Them {r['words']['them']}\n")
            if r.get("score"):
                s = r["score"]
                t.append(f"{s['wpm']} wpm overall · {s['wpm_speaking']} while speaking · "
                         f"{s['fillers_per_min']} fillers/min · um/uh {s['hesitations']} · "
                         f"crutches {s['crutches']} · long pauses {s['long_pauses']}" +
                         (f" · short pauses {s['short_pauses_per_min']}/min" if "short_pauses_per_min" in s else "") +
                         "\n")
            if r.get("drill"):
                dr = r["drill"]
                t.append(f"drill: {dr['title']} ({dr['kind']})\n", style="#bb9af7")
                g = self.grades.get(r.get("note", ""))
                if g:
                    t.append("  ".join(f"{k} {g[k]}" for k in ("structure", "coverage", "clarity", "grammar",
                                                                "vocabulary", "delivery") if k in g) + "\n",
                             style="bold #e0af68")
                    if g.get("focus"):
                        t.append(f"next time: {g['focus']}\n", style="#e0af68")
                else:
                    t.append(f"not graded yet ({r.get('grade_status', 'pending')}) · see the Drills tab\n", style="dim")
            if r.get("error"):
                t.append(f"error: {r['error']}\n", style="#f7768e")
            if r.get("note_err"):
                t.append(f"{r['note_err']}\n", style="#e0af68")
            if r.get("transcribed_in"):
                t.append(f"transcribed in {r['transcribed_in']} s\n", style="dim")
            parts.append(t)
        parts.append(self._trend())
        self.query_one("#aud-detail", Static).update(Group(*parts))

    @staticmethod
    def _trend() -> Text:
        try:
            rows = [json.loads(l) for l in PRACTICE_LOG.read_text().splitlines() if l.strip()][-8:]
        except (OSError, ValueError):
            rows = []
        t = Text("\nSpeech practice", style="bold #7aa2f7")
        if not rows:
            t.append("\nno sessions yet. Press p, talk for 2–3 minutes (explain a project, answer an interview "
                     "question), press p again.", style="dim")
            return t
        t.append("   (aim: 130–160 wpm while speaking, under 2 fillers/min)\n", style="dim")
        t.append(f"{'when':<17}{'wpm':>5}{'speak':>7}{'fill/min':>10}{'um/uh':>7}{'pauses':>8}\n", style="dim")
        for r in rows:
            fpm = r["fillers_per_min"]
            t.append(f"{r['date']:<17}{r['wpm']:>5}{r['wpm_speaking']:>7}")
            t.append(f"{fpm:>10}", style="#9ece6a" if fpm < 2 else "#e0af68" if fpm < 5 else "#f7768e")
            t.append(f"{r['hesitations']:>7}{r['long_pauses']:>8}\n")
        return t

    # ---------------------------------------------------------------- events / actions
    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "aud-list":
            self._render_detail()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        oid, lid = event.option.id, event.option_list.id
        if oid is None or mr is None:
            return
        if lid in ("aud-spk", "aud-mic"):
            kind = "sink" if lid == "aud-spk" else "source"
            if mr.set_default(kind, oid):
                self.notify(f"Default {'speaker' if kind == 'sink' else 'mic'}: "
                            f"{event.option.prompt.plain.strip(' ●').split('  ')[0]}")
            else:
                self.notify("pactl failed", severity="error")
            self.load()
        elif lid == "aud-bt":
            b = next((x for x in self.bt if x["mac"] == oid), None)
            if oid in self._bt_busy:
                return
            # what the row shows decides: ● = disconnect, ◐ / ○ = (re)connect
            self.bt_toggle(oid, "disconnect" if b and b["connected"] and b.get("audio") else "connect")
        elif lid == "aud-list":
            self.action_open_note()

    @work(thread=True, group="aud-bt")
    def bt_toggle(self, mac: str, want: str) -> None:
        self._bt_busy.add(mac)
        self.app.call_from_thread(self._fill, "#aud-bt", [self._bt_row(b) for b in self.bt])
        name = next((b["name"] for b in self.bt if b["mac"] == mac), mac)
        self.app.call_from_thread(self.notify, f"{name}: {'connecting' if want == 'connect' else 'disconnecting'}…",
                                  timeout=3)
        try:
            ok, msg = mr.bt_toggle(mac, want)
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        finally:
            self._bt_busy.discard(mac)
        self.app.call_from_thread(self.notify, f"{name}: {msg}", title="Bluetooth",
                                  severity="information" if ok else "error", timeout=5 if ok else 15)
        self.bt = []   # force a repaint with the new state
        self.load(bt=True)

    def action_record(self, practice: bool) -> None:
        if mr is None:
            return
        try:
            st = mr.status()
            if st["recording"]:
                m = mr.stop()
                self.notify(f"Stopped ({mr.fmt_dur(m.get('duration', 0))}). " +
                            ("Transcribing in the background." if m["status"] == "queued" else "Too short to keep."))
            else:
                m = mr.start(practice)
                self.notify(f"● Recording {m['mode']}")
        except RuntimeError as e:
            self.notify(str(e), severity="error")
        self._render_rec()
        self.load()

    def action_listen(self) -> None:
        if mr is None:
            return
        st = mr.status()
        if st["recording"] and st["mode"] != "listen":
            self.notify(f"A {st['mode']} recording is running: stop it first.", severity="warning")
            return
        if st["recording"]:
            m = mr.stop()
            self.notify(f"Listener stopped ({mr.fmt_dur(m.get('duration', 0))}). Finishing the transcript…")
            self._render_rec()
            self.load()
            return
        self._pick_source()

    @work(thread=True, exclusive=True, group="aud-src")
    def _pick_source(self) -> None:
        try:
            srcs = mr.sources()
        except Exception as e:
            self.app.call_from_thread(self.notify, f"sources: {e}", severity="error")
            if not self.app.is_headless:
                today_crash.handle(e, "audio mode: listing sources", handled=True)
            return
        self.app.call_from_thread(self.app.push_screen, SourcePicker(srcs), self._start_listen)

    def _start_listen(self, src: dict | None) -> None:
        if not src:
            return
        try:
            m = mr.start(listen=src)
            paused = mr.quiet_music(src)
        except RuntimeError as e:
            self.notify(str(e), severity="error")
            return
        self.notify(f"👂 Listening: {m.get('title') or 'speaker'}" + (" · Spotify paused" if paused else ""))
        self._render_rec()
        self.load()

    def action_flag(self) -> None:
        if mr is not None:
            r = mr.flag()
            self.notify("⚑ flagged: the last 15 s" if r == "flagged" else "flag works while listening (w)",
                        severity="information" if r == "flagged" else "warning")

    # ---------------------------------------------------------------- drills
    @staticmethod
    def _load_grades() -> dict[str, dict]:
        out: dict[str, dict] = {}
        try:
            for line in GRADE_LOG.read_text().splitlines():
                if line.strip():
                    row = json.loads(line)
                    out[row.get("note", "")] = row
        except (OSError, ValueError):
            pass
        return out

    def action_grade(self) -> None:
        r = self._selected_rec()
        if not r or not r.get("note"):
            self.notify("Pick a recording with a transcript (Recordings list) first.", severity="warning")
            return
        what = "drill attempt" if r.get("drill") else "speech practice (no card: skip coverage)"
        prompt = (f"Grade this {what}: {r['note']} . Follow 'Grading a drill' in CLAUDE.md.")
        pages = self.app.query_one("#aud-wrap")
        pages.show_index(pages.pages.index(pages.term.id))
        self.app.query_one("#dev-aud").type_text(prompt, submit=True)

    def _selected_rec(self) -> dict | None:
        ol = self.query_one("#aud-list", AudioList)
        cur = ol.highlighted_option.id if ol.highlighted_option is not None else None
        return next((x for x in self.recs if x["file"] == cur), None)

    def action_open_note(self) -> None:
        r = self._selected_rec()
        if not r or not r.get("note"):
            self.notify("no transcript yet for this one", severity="warning")
            return
        if not open_in_obsidian(Path(r["note"])):
            subprocess.Popen(["xdg-open", r["note"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def action_retranscribe(self) -> None:
        r = self._selected_rec()
        if not r or r.get("status") in ("recording", "queued", "transcribing"):
            return
        mr.main(["transcribe", r["file"]])
        self.notify("queued for transcription")
        self.load()

    def action_pavucontrol(self) -> None:
        subprocess.Popen(["pavucontrol"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
