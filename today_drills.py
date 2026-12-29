"""Drills tab of audio mode (F4 → Alt+2): every speaking drill as a card on a grid; pick one, press p,
answer out loud, press p. The answer is transcribed locally and graded by a background Claude
(meetrec_transcribe.py → grade()), and the grade comes back into the panel on the right.

Cards come from speech_drills.py; recording / transcription / grading from meetrec. Scores:
vault Personal/Speech/practice-scores.jsonl (delivery) and drill-scores.jsonl (Claude's grades).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from rich.console import Group
from rich.markdown import Markdown as RichMarkdown
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

import today_audio as au

mr, sd = au.mr, au.sd
COLS = 3
KIND_STYLE = {"interview": "#bb9af7", "client": "#7aa2f7", "update": "#e0af68"}
FILTERS = [("all", "All"), ("interview", "Interview"), ("client", "Client · listen + play back"),
           ("update", "Client · explain")]
HELP_LINE = ("click / arrows pick a card · p record / stop · [ ] or click: older / newer attempt · f filter · "
             "b brief · a voice · r grade again · o note · g ask Claude · F1 / Esc back")


def short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


class DrillCard(Static, can_focus=True):
    # on the card itself: the scroll container around the grid would otherwise eat the arrow keys
    BINDINGS = [Binding("up", "move(-3)", show=False), Binding("k", "move(-3)", show=False),
                Binding("down", "move(3)", show=False), Binding("j", "move(3)", show=False),
                Binding("left", "move(-1)", show=False), Binding("right", "move(1)", show=False)]

    def action_move(self, step: int) -> None:
        dv = next((a for a in self.ancestors if isinstance(a, DrillView)), None)
        if dv is not None:
            dv.action_move(step)

    def __init__(self, card: dict) -> None:
        super().__init__(id=f"dc-{card['id']}")
        self.card = card

    def on_click(self) -> None:
        self.focus()

    def on_focus(self) -> None:
        dv = next((a for a in self.ancestors if isinstance(a, DrillView)), None)
        if dv is not None:
            dv.select(self.card)


class FilterChip(Static):
    def __init__(self, key: str, label: str) -> None:
        super().__init__(id=f"df-{key}")
        self.key, self.label = key, label

    def on_click(self) -> None:
        dv = next((a for a in self.ancestors if isinstance(a, DrillView)), None)
        if dv is not None:
            dv.set_filter(self.key)


class DrillView(Vertical):
    BINDINGS = [
        Binding("p", "record", show=False),
        Binding("space", "record", show=False),
        Binding("f", "next_filter", show=False),
        Binding("b", "toggle_brief", show=False),
        Binding("a", "replay", show=False),
        Binding("r", "regrade", show=False),
        Binding("o", "open_note", show=False),
        Binding("g", "discuss", show=False),
        Binding("left_square_bracket", "attempt(1)", show=False),
        Binding("right_square_bracket", "attempt(-1)", show=False),
        Binding("escape", "app.toggle_audio", show=False),
    ]
    DEFAULT_CSS = """
    DrillView { height: 1fr; }
    #dr-top { height: 1; background: $boost; padding: 0 2; }
    #dr-status { width: 1fr; }
    #dr-help { height: 1; padding: 0 2; color: $text-muted; }
    #dr-filters { height: 1; padding: 0 2; }
    FilterChip { width: auto; padding: 0 1; margin: 0 1 0 0; color: $text-muted; }
    FilterChip.-on { background: $accent 30%; color: $text; text-style: bold; }
    #dr-body { height: 1fr; padding: 0 1; }
    #dr-left { width: 3fr; height: 1fr; }
    #dr-grid { grid-size: 3; grid-gutter: 0 1; grid-rows: 9; height: auto; }
    DrillCard { height: 9; border: round $primary-darken-1; padding: 0 1; }
    DrillCard:hover { border: round $primary; }
    DrillCard:focus { border: heavy $accent; background: $boost; }
    DrillCard.-selected { border: heavy $accent; }
    #dr-attempts { height: auto; max-height: 9; border: none; background: transparent; padding: 0; margin: 1 0; }
    #dr-attempts:focus { background: $boost; }
    #dr-right { width: 2fr; height: 1fr; margin: 0 0 0 1; border: round $accent; border-title-color: $accent;
                padding: 0 1; }
    """

    def __init__(self, id: str = "drills") -> None:
        super().__init__(id=id)
        self.filter = "all"
        self.card: dict | None = None
        self.show_brief = True
        self._player = None
        self.recs: list[dict] = []
        self.grades: list[dict] = []
        self.counts: dict[str, int] = {}
        self._sig = None
        self.sel_file: str | None = None   # the attempt shown in the panel (None = the newest)

    def compose(self):
        with Horizontal(id="dr-top"):
            yield Static(id="dr-status")
        yield Static(HELP_LINE, id="dr-help")
        with Horizontal(id="dr-filters"):
            for key, label in FILTERS:
                yield FilterChip(key, label)
        with Horizontal(id="dr-body"):
            with VerticalScroll(id="dr-left"):
                with Grid(id="dr-grid"):
                    for c in (sd.CARDS if sd else []):
                        yield DrillCard(c)
            with VerticalScroll(id="dr-right"):
                yield Static(id="dr-detail")
                yield OptionList(id="dr-attempts")
                yield Static(id="dr-feedback")

    def on_mount(self) -> None:
        self.query_one("#dr-right").border_title = "Drill"
        self._paint_filters()
        self.set_interval(0.5, self._tick)
        self.set_interval(2, self._tick_load)
        if sd is None or mr is None:
            self.query_one("#dr-status", Static).update("speech_drills.py / meetrec not found")

    # ---------------------------------------------------------------- show / data
    def _shown(self) -> bool:
        return bool(getattr(self.app, "aud_mode", False)) and self.display

    def activate(self) -> None:
        """Called when this tab is shown: refresh and focus the selected card (else the first)."""
        self.load()
        cards = self._visible()
        target = next((w for w in cards if self.card and w.card["id"] == self.card["id"]), None) or \
            (cards[0] if cards else None)
        if target is not None:
            self.call_after_refresh(target.focus)

    def _tick_load(self) -> None:
        if self._shown():
            self.load()

    @work(thread=True, exclusive=True, group="drill-load")
    def load(self) -> None:
        recs = [r for r in (mr.recordings(120) if mr else []) if r.get("drill")]
        grades = []
        try:
            grades = [json.loads(l) for l in au.GRADE_LOG.read_text().splitlines() if l.strip()]
        except (OSError, ValueError):
            pass
        counts = sd.counts(au.PRACTICE_LOG) if sd else {}
        self.app.call_from_thread(self._apply, recs, grades, counts)

    def _apply(self, recs, grades, counts) -> None:
        sig = (json.dumps(recs, sort_keys=True, default=str), len(grades), json.dumps(counts))
        if sig == self._sig:
            return
        self._sig = sig
        self.recs, self.grades, self.counts = recs, grades, counts
        for w in self.query(DrillCard):
            w.update(self._card_text(w.card))
        self._render_detail()
        self._render_status()

    def _grades_for(self, cid: str) -> list[dict]:
        by_note: dict[str, dict] = {}
        for g in self.grades:   # a re-grade replaces the earlier grade of the same note
            if g.get("drill") == cid:
                by_note[g.get("note", "")] = g
        return list(by_note.values())

    def _latest(self, cid: str) -> dict | None:
        return next((r for r in self.recs if r["drill"]["id"] == cid), None)   # recordings() is newest first

    def _attempts(self, cid: str) -> list[dict]:
        return [r for r in self.recs if r["drill"]["id"] == cid]

    def _selected(self) -> dict | None:
        rs = self._attempts(self.card["id"]) if self.card else []
        return next((r for r in rs if r["file"] == self.sel_file), rs[0] if rs else None)

    @staticmethod
    def _stories(rs: list[dict]) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for r in rs:
            g = r.get("grade") or {}
            if g.get("story") and g["story"] != "same brief":
                out.setdefault(g["story"], []).append(g.get("overall") or 0)
        return out

    # ---------------------------------------------------------------- cards
    def _card_text(self, c: dict) -> Text:
        t = Text(sd.KIND_LABEL[c["kind"]].upper(), style=f"bold {KIND_STYLE[c['kind']]}")
        t.append(f"\n{c['title']}\n", style="bold")
        t.append(short(c.get("brief") and f"{c['speaker']}: “{c['brief']}”" or c["ask"], 105), style="dim")
        att = self._attempts(c["id"])
        gs = [r["grade"] for r in reversed(att) if r.get("grade")] or self._grades_for(c["id"])   # oldest first
        n = max(self.counts.get(c["id"], 0), len(att))
        t.append("\n")
        if gs:
            best = max((g.get("overall") or 0) for g in gs)
            last = gs[-1].get("overall")
            ns = len(self._stories(self._attempts(c["id"])))
            t.append(f"★ last {last} · best {best} · {n} tr{'y' if n == 1 else 'ies'}" +
                     (f" · {ns} stor{'y' if ns == 1 else 'ies'}" if ns else ""), style="bold #e0af68")
        elif n:
            t.append(f"{n} tr{'y' if n == 1 else 'ies'} · not graded", style="#e0af68")
        else:
            t.append("new", style="#9ece6a")
        r = self._latest(c["id"])
        st = self._state(r)
        if st:
            t.append(f"  {st[0]}", style=st[1])
        return t

    @staticmethod
    def _state(r: dict | None) -> tuple[str, str] | None:
        if not r:
            return None
        s, g = r.get("status"), r.get("grade_status")
        if s == "recording":
            return "● recording", "bold #f7768e"
        if s in ("queued", "transcribing"):
            p = r.get("progress")
            return (f"⏳ transcribing {int(p * 100)}%" if p else "⏳ transcribing"), "#e0af68"
        if s == "error":
            return "✗ transcription failed", "#f7768e"
        if g in ("queued", "grading"):
            return "🤖 Claude grading…", "#7aa2f7"
        if g == "error":
            return "✗ grading failed (r)", "#f7768e"
        return None

    def _visible(self) -> list[DrillCard]:
        return [w for w in self.query(DrillCard) if w.display]

    def set_filter(self, key: str) -> None:
        self.filter = key
        for w in self.query(DrillCard):
            w.display = key == "all" or w.card["kind"] == key
        self._paint_filters()
        vis = self._visible()
        if vis and (not self.card or not any(w.card["id"] == self.card["id"] for w in vis)):
            vis[0].focus()

    def _paint_filters(self) -> None:
        for chip in self.query(FilterChip):
            n = len(sd.CARDS) if chip.key == "all" else sum(c["kind"] == chip.key for c in sd.CARDS)
            chip.update(f"{chip.label} ({n})")
            chip.set_class(chip.key == self.filter, "-on")

    def action_next_filter(self) -> None:
        keys = [k for k, _ in FILTERS]
        self.set_filter(keys[(keys.index(self.filter) + 1) % len(keys)])

    def action_move(self, step: int) -> None:
        vis = self._visible()
        if not vis:
            return
        cur = next((i for i, w in enumerate(vis) if w.has_focus), None)
        i = 0 if cur is None else max(0, min(len(vis) - 1, cur + step))
        vis[i].focus()
        vis[i].scroll_visible()

    def select(self, card: dict) -> None:
        if self.card and self.card["id"] == card["id"]:
            return
        if self._recording_this():
            return   # don't switch cards in the middle of an answer
        self._stop_voice()
        self.card = card
        self.sel_file = None
        self._att_sig = None
        self.show_brief = not sd.voice_on()
        for w in self.query(DrillCard):
            w.set_class(w.card["id"] == card["id"], "-selected")
        self._render_detail()
        self.query_one("#dr-right").scroll_home(animate=False)
        if card.get("brief"):
            self.action_replay()

    # ---------------------------------------------------------------- detail
    def _recording_this(self) -> bool:
        r = self._latest(self.card["id"]) if self.card else None
        return bool(r and r.get("status") == "recording")

    def _tick(self) -> None:
        if not self._shown() or mr is None:
            return
        st = mr.status()
        if st["recording"] or getattr(self, "_was_rec", False):
            self._render_detail(st)
            self._render_status(st)
        self._was_rec = st["recording"]

    def _render_status(self, st: dict | None = None) -> None:
        st = st or (mr.status() if mr else {"recording": False})
        t = Text()
        if st["recording"]:
            t.append(f"● REC {mr.fmt_dur(st['elapsed'])}  {st['mode']}", style="bold #f7768e")
        else:
            done = sum(1 for c in sd.CARDS if self._grades_for(c["id"]))
            t.append(f"{len(sd.CARDS)} drills · {done} graded at least once", style="bold")
        dev = mr.devices() if mr and not st["recording"] else None
        mic = next((m["desc"] for m in dev["mics"] if m["default"]), "?") if dev else st.get("mic_desc", "?")
        t.append(f"    🎙 {mic}", style="dim")
        t.append("    voice on" if sd.voice_on() else "    voice off (read the cards)", style="dim")
        self.query_one("#dr-status", Static).update(t)

    def _render_detail(self, st: dict | None = None) -> None:
        box = self.query_one("#dr-detail", Static)
        c = self.card
        if c is None:
            box.update(Text("Pick a card on the left (click or arrows), then press p and answer out loud.",
                            style="dim"))
            return
        parts: list = []
        h = Text(sd.KIND_LABEL[c["kind"]].upper(), style=f"bold {KIND_STYLE[c['kind']]}")
        h.append(f"   aim ~{c['seconds']} s\n", style="dim")
        h.append(c["title"], style="bold")
        parts.append(h)
        if c.get("brief"):
            b = Text(f"\n{c['speaker']}:\n", style="#7aa2f7")
            if self.show_brief:
                b.append(f"“{c['brief']}”", style="italic")
            else:
                b.append("(hidden: listen · a = play again · b = show the text)", style="dim")
            parts.append(b)
        parts.append(Text(f"\n{c['ask']}", style="bold"))
        cov = Text("\nCover, in order:\n", style="dim")
        for x in c["cover"]:
            head, _, rest = x.partition(":")
            cov.append(f"  • {head}", style="bold")
            cov.append(f":{rest}\n" if rest else "\n", style="dim")
        parts.append(cov)

        stories = self._stories(self._attempts(c["id"]))
        if stories:
            t = Text("\nStories you've told: ", style="dim")
            t.append(" · ".join(f"{k} ({len(v)}×, best {max(v)})" for k, v in stories.items()), style="#bb9af7")
            if c["kind"] == "interview":
                t.append("\nReplay one to beat its score, or tell a new one.", style="dim")
            parts.append(t)
        box.update(Group(*parts))
        self._fill_attempts()

        fbox = self.query_one("#dr-feedback", Static)
        st = st or (mr.status() if mr else {"recording": False})
        r = self._latest(c["id"])
        if st["recording"] and r and r.get("status") == "recording":
            rec = Text("● REC ", style="bold #f7768e")
            rec.append(mr.fmt_dur(st["elapsed"]), style="bold")
            rec.append(f" / ~{c['seconds']} s   p = stop\n", style="dim")
            rec.append("Me ").append_text(au.level_bar(st["level_me"]))
            rec.append("\nHeadline first. Pause between ideas instead of saying uh.", style="#e0af68")
            fbox.update(rec)
        elif st["recording"]:
            fbox.update(Text(f"● Another recording is running ({st['mode']}). Stop it first.", style="#f7768e"))
        else:
            fbox.update(self._attempt(self._selected()))

    def _fill_attempts(self) -> None:
        ol = self.query_one("#dr-attempts", OptionList)
        rs = self._attempts(self.card["id"]) if self.card else []
        sig = [(r["file"], r.get("status"), r.get("grade_status"), (r.get("grade") or {}).get("overall")) for r in rs]
        if sig == getattr(self, "_att_sig", None):
            return
        self._att_sig = sig
        ol.clear_options()
        ol.display = bool(rs)
        if not rs:
            return
        for k, r in enumerate(rs):
            t = Text(f"{time.strftime('%a %d %b %H:%M', time.localtime(r['start']))}  "
                     f"{mr.fmt_dur(r.get('duration', 0)) if r.get('duration') else '':>6}  ")
            g = r.get("grade") or {}
            st = self._state(r)
            if g.get("overall") is not None:
                t.append(f"★ {g['overall']}/10  ", style="bold #e0af68")
            elif st:
                t.append(f"{st[0]}  ", style=st[1])
            if g.get("story") and g["story"] != "same brief":
                t.append(g["story"], style="#bb9af7")
            if k == 0:
                t.append("  (latest)", style="dim")
            ol.add_option(Option(t, id=r["file"]))
        ids = [r["file"] for r in rs]
        ol.highlighted = ids.index(self.sel_file) if self.sel_file in ids else 0

    def on_option_list_option_highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        if ev.option_list.id == "dr-attempts" and ev.option is not None:
            if ev.option.id != self.sel_file:
                self.sel_file = ev.option.id
                self.query_one("#dr-feedback", Static).update(self._attempt(self._selected()))

    def action_attempt(self, step: int) -> None:
        ol = self.query_one("#dr-attempts", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min(ol.option_count - 1, (ol.highlighted or 0) + step))

    def _attempt(self, r: dict | None) -> Group | Text:
        if r is None:
            t = Text("p", style="bold #9ece6a")
            t.append(" start answering", style="bold")
            t.append("   (the grade shows up here about a minute after you stop)", style="dim")
            return t
        g = r.get("grade") or {}
        head = Text(f"Attempt {time.strftime('%a %d %b %H:%M', time.localtime(r['start']))} · "
                    f"{mr.fmt_dur(r.get('duration', 0))}", style="bold")
        if g.get("story") and g["story"] != "same brief":
            head.append(f" · story: {g['story']}", style="bold #bb9af7")
        st = self._state(r)
        if st:
            head.append(f"   {st[0]}", style=st[1])
        if r.get("score"):
            s = r["score"]
            head.append(f"\n{s['wpm_speaking']} wpm speaking · {s['fillers_per_min']} fillers/min · "
                        f"{s.get('short_pauses_per_min', '?')} short pauses/min · {s['long_pauses']} long pauses",
                        style="dim")
        if r.get("grade_error"):
            head.append(f"\n{r['grade_error']}", style="#f7768e")
        head.append("\np", style="bold #9ece6a")
        head.append(" try again   ", style="bold")
        head.append("o", style="bold #7aa2f7")
        head.append(" full note   ")
        head.append("g", style="bold #7aa2f7")
        head.append(" ask Claude about it   ")
        head.append("r", style="bold #7aa2f7")
        head.append(" grade again\n")
        fb = self._feedback(r)
        return Group(head, RichMarkdown(fb)) if fb else head

    @staticmethod
    def _feedback(r: dict) -> str:
        try:
            text = Path(r["note"]).read_text()
        except (KeyError, OSError):
            return ""
        m = re.search(r"## Feedback\n\n(.*?)\n## Transcript", text, re.S)
        fb = m.group(1).strip() if m else ""
        return "" if fb.startswith("_Not graded yet") else fb

    # ---------------------------------------------------------------- actions
    def action_record(self) -> None:
        if mr is None or self.card is None:
            return
        st = mr.status()
        try:
            if st["recording"]:
                if st["mode"] != "practice":
                    self.notify("A meeting is recording: stop it in the Audio tab first.", severity="warning")
                    return
                m = mr.stop()
                self.notify("Stopped. Transcribing, then Claude grades it." if m["status"] == "queued"
                            else "Too short to keep.", timeout=4)
            else:
                self._stop_voice()
                mr.start(drill=self.card)
                self.sel_file = None   # show the new attempt
                self.notify("● Answer now. p = stop", timeout=3)
        except RuntimeError as e:
            self.notify(str(e), severity="error")
        self._sig = None
        self.load()
        self._render_detail()

    def action_toggle_brief(self) -> None:
        if self.card and self.card.get("brief"):
            self.show_brief = not self.show_brief
            self._render_detail()

    def _stop_voice(self) -> None:
        if self._player and self._player.poll() is None:
            self._player.terminate()
        self._player = None

    @work(thread=True, exclusive=True, group="drill-voice")
    def action_replay(self) -> None:
        if not self.card or not sd.voice_on():
            return
        self.app.call_from_thread(self._stop_voice)
        try:
            self._player = sd.say(self.card)
        except Exception as e:
            self.app.call_from_thread(self.notify, f"voice: {e}", severity="error", timeout=8)

    def _last(self) -> dict | None:
        r = self._selected()
        if not r or not r.get("note"):
            self.notify("No transcribed attempt of this card yet.", severity="warning")
            return None
        return r

    def action_regrade(self) -> None:
        r = self._last()
        if r and r.get("grade_status") not in ("queued", "grading"):
            mr.main(["grade", r["file"]])
            self.notify("Claude is grading it again…", timeout=3)
            self._sig = None
            self.load()

    def action_open_note(self) -> None:
        r = self._last()
        if r and not au.open_in_obsidian(Path(r["note"])):
            subprocess.Popen(["xdg-open", r["note"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def action_discuss(self) -> None:
        """Hand the attempt to the interactive Claude tab, to ask follow-ups about the grade."""
        r = self._last()
        if not r:
            return
        pages = self.app.query_one("#aud-wrap")
        pages.show_index(pages.pages.index(pages.term.id))
        self.app.query_one("#dev-aud").type_text(
            f"Let's go over my drill attempt: {r['note']} . Read it (the Feedback section has the grade) and "
            "tell me the one thing to change first.", submit=True)
