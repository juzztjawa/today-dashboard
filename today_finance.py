"""Finance mode (F5) for the Today dashboard: monthly budget, expense / income log, EMI payoff, savings goals.

All data lives in ONE vault note, so it is editable in Obsidian and readable by any Claude session:
  Personal/Finance/*budget-and-finances*.md (newest match), sections (keep the headings, the code reads them):
    ## Budget   | Category | Monthly cap | Notes |
    ## EMIs     | EMI | Total | Monthly | Months left | Outstanding | Due day | Notes |
    ## Goals    | Goal | Target | Saved | Notes |
    ## Ledger   | Date | In/Out | Amount | Category | Note |
  Amounts accept 12000, ₹12,000, 12k, 1.2L. ⬜ or empty = not set yet. Start a row's last column with `done` to retire it.

Ledger rows with side effects (applied when added in the dashboard, undone when deleted there):
  category EMI,     note starts with an EMI name  → that EMI: Months left − 1, Outstanding − amount
  category Savings, note starts with a goal name  → that goal: Saved + amount
Hand edits in Obsidian change only what you edit.

Pages: Money (Alt+1, this month at a glance) · Ledger (Alt+2, the month's rows by category) · Claude (Alt+3).
Quick add (a): "250 food lunch" · "+52000 salary" · "y 120 travel auto" (y = yesterday, or 12-26 / 2026-12-26 first).
"""
from __future__ import annotations

import os
import re
import subprocess
import urllib.parse
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

import personal_config as pc   # personal/finance-context.md

VAULT = Path(os.environ.get("TODAY_VAULT", "~/Documents/Obsidian Vault")).expanduser()
FIN_DIR = VAULT / "Personal/Finance"
HEADS = {
    "Budget": ["Category", "Monthly cap", "Notes"],
    "EMIs": ["EMI", "Total", "Monthly", "Months left", "Outstanding", "Due day", "Notes"],
    "Goals": ["Goal", "Target", "Saved", "Notes"],
    "Ledger": ["Date", "In/Out", "Amount", "Category", "Note"],
    "Plan": [],            # | Item | Jan 2027 | Feb 2027 | … | — month columns come from its header row; "+" = income
}
SPECIAL = ("EMI", "Savings")          # out-categories that are not "spending"
INCOME_CATS = ("Salary", "Gig", "Refund", "Other")
GREEN, YELLOW, RED, DIM = "#9ece6a", "#e0af68", "#f7768e", "dim"
HELP_LINE = ("a add · p pay EMI · s save to goal · [ ] month · o open in Obsidian · r re-read · "
             "Tab next box · Alt+2 Ledger (x x delete) · Alt+3 Claude · F1 / Esc back")


def fin_file() -> Path | None:
    files = sorted(FIN_DIR.glob("*budget-and-finances*.md"))
    return files[-1] if files else None


# ---------------------------------------------------------------- parsing
def money(s: str) -> float | None:
    """'₹12,000' / '12k' / '1.2L' / '+500' → number; ⬜, '', '-' → None."""
    s = (s or "").strip().lower().replace("₹", "").replace(",", "").replace("rs.", "").replace("rs", "").strip()
    s = s.lstrip("+")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(k|l|lakh|lakhs)?", s)
    if not m:
        return None
    v = float(m.group(1))
    return v * {"k": 1e3, "l": 1e5, "lakh": 1e5, "lakhs": 1e5}.get(m.group(2) or "", 1)


def inr(v: float | None, sign: bool = False) -> str:
    """Indian grouping: 1234567 → ₹12,34,567."""
    if v is None:
        return "⬜"
    neg, n = v < 0, int(round(abs(v)))
    s = str(n)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        s = f"{_group2(head)},{tail}"
    return ("-" if neg else ("+" if sign and v > 0 else "")) + "₹" + s


def _group2(head: str) -> str:
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_sep(line: str) -> bool:
    return bool(re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", line.strip()))


def _start(note: str) -> tuple[int, int] | None:
    """EMI notes may say 'starts 2027-01': before that month the row is not due/overdue."""
    m = re.search(r"\bstarts\s+(\d{4})-(\d{1,2})\b", note, re.I)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _retired(row: list[str]) -> bool:
    return bool(row) and bool(re.match(r"\s*(done\b|✓|\[x\])", row[-1], re.I))   # only a note that STARTS with done / ✓ / [x]


@dataclass
class Row:
    line: int            # 0-based line number in the file
    cells: list[str]


@dataclass
class Txn:
    line: int
    day: date
    inflow: bool
    amount: float
    category: str
    note: str


class Book:
    """The parsed finance note. Re-read whenever the file changes; every write goes through this class."""

    def __init__(self, path: Path | None):
        self.path = path
        self.lines: list[str] = []
        self.tables: dict[str, list[Row]] = {k: [] for k in HEADS}
        self.mtime = 0.0
        self.load()

    # ---- read
    def load(self) -> None:
        self.tables = {k: [] for k in HEADS}
        self.plan_cols: list[str] = []
        if self.path is None or not self.path.exists():
            self.lines, self.mtime = [], 0.0
            return
        self.mtime = self.path.stat().st_mtime
        self.lines = self.path.read_text(encoding="utf-8").splitlines()
        cur = None
        header_seen = False
        for i, ln in enumerate(self.lines):
            m = re.match(r"^##\s+(.+?)\s*$", ln)
            if m:
                cur = m.group(1) if m.group(1) in HEADS else None
                header_seen = False
                continue
            if cur is None or not ln.strip().startswith("|"):
                continue
            if _is_sep(ln):
                continue
            if not header_seen:          # the column-name row
                header_seen = True
                if cur == "Plan":
                    self.plan_cols = _cells(ln)
                continue
            cells = _cells(ln)
            if any(cells):
                cells += [""] * (len(HEADS[cur]) - len(cells))
                self.tables[cur].append(Row(i, cells))

    def changed(self) -> bool:
        p = self.path or fin_file()
        if p != self.path:
            self.path = p
            return True
        try:
            return p is not None and p.stat().st_mtime != self.mtime
        except OSError:
            return False

    @property
    def budget(self) -> list[tuple[str, float | None, Row]]:
        return [(r.cells[0], money(r.cells[1]), r) for r in self.tables["Budget"]
                if r.cells[0] and not _retired(r.cells)]

    @property
    def emis(self) -> list[dict]:
        out = []
        for r in self.tables["EMIs"]:
            c = r.cells
            if not c[0] or _retired(c):
                continue
            left = money(c[3])
            due = money(c[5])
            out.append({"name": c[0], "total": money(c[1]), "monthly": money(c[2]),
                        "left": None if left is None else int(left), "outstanding": money(c[4]),
                        "due": None if due is None else int(due), "row": r,
                        "start": _start(c[6])})
        return out

    @property
    def goals(self) -> list[dict]:
        return [{"name": r.cells[0], "target": money(r.cells[1]), "saved": money(r.cells[2]) or 0.0,
                 "notes": r.cells[3], "row": r}
                for r in self.tables["Goals"] if r.cells[0] and not _retired(r.cells)]

    @property
    def txns(self) -> list[Txn]:
        out = []
        for r in self.tables["Ledger"]:
            c = r.cells
            try:
                d = date.fromisoformat(c[0])
            except ValueError:
                continue
            amt = money(c[2])
            if amt is None:
                continue
            out.append(Txn(r.line, d, c[1].strip().lower().startswith("in"), amt, c[3] or "Misc", c[4]))
        return out

    def month(self, y: int, m: int) -> list[Txn]:
        return [t for t in self.txns if t.day.year == y and t.day.month == m]

    def categories(self) -> list[str]:
        seen = [b[0] for b in self.budget] + list(SPECIAL) + list(INCOME_CATS)
        seen += [t.category for t in self.txns]
        return list(dict.fromkeys(seen))

    # ---- write (atomic: temp file + rename, then re-read)
    def _save(self) -> None:
        if self.path is None:
            raise RuntimeError("no finance note")
        tmp = self.path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.load()

    def _set_cell(self, row: Row, col: int, value: str) -> None:
        row.cells[col] = value
        self.lines[row.line] = "| " + " | ".join(row.cells) + " |"

    def _section_end(self, name: str) -> int:
        """Index to insert a new row at: after the last table line of section `name`."""
        start = next((i for i, ln in enumerate(self.lines) if re.match(rf"^##\s+{re.escape(name)}\s*$", ln)), None)
        if start is None:   # missing section: add it at the end
            self.lines += ["", f"## {name}", "", "| " + " | ".join(HEADS[name]) + " |",
                           "|" + "|".join("---" for _ in HEADS[name]) + "|"]
            return len(self.lines)
        last = start
        for i in range(start + 1, len(self.lines)):
            if self.lines[i].startswith("## "):
                break
            if self.lines[i].strip().startswith("|"):
                last = i
        return last + 1

    def add_txn(self, t: Txn) -> str:
        """Append a ledger row and apply its EMI / goal side effect. Returns a short summary."""
        self.load()
        effect = self._effect(t, +1)
        row = [t.day.isoformat(), "In" if t.inflow else "Out", inr(t.amount).lstrip("₹"), t.category,
               t.note.replace("|", "/")]
        self.lines.insert(self._section_end("Ledger"), "| " + " | ".join(row) + " |")
        self._save()
        return effect

    def delete_txn(self, line: int) -> str:
        self.load()
        t = next((x for x in self.txns if x.line == line), None)
        if t is None:
            return ""
        effect = self._effect(t, -1)    # edits other lines only; line numbers stay valid
        del self.lines[line]
        self._save()
        return effect

    def _effect(self, t: Txn, sign: int) -> str:
        if t.inflow:
            return ""
        note = t.note.lower()
        if t.category.lower() == "emi":
            e = next((e for e in self.emis if note.startswith(e["name"].lower())), None)
            if e is None:
                return ""
            if e["left"] is not None:
                self._set_cell(e["row"], 3, str(max(0, e["left"] - sign)))
            if e["outstanding"] is not None:
                self._set_cell(e["row"], 4, inr(max(0.0, e["outstanding"] - sign * t.amount)).lstrip("₹"))
            return f"{e['name']}: {'paid' if sign > 0 else 'payment undone'}"
        if t.category.lower() == "savings":
            g = next((g for g in self.goals if note.startswith(g["name"].lower())), None)
            if g is None:
                return ""
            self._set_cell(g["row"], 2, inr(max(0.0, g["saved"] + sign * t.amount)).lstrip("₹"))
            return f"{g['name']}: {'+' if sign > 0 else '−'}{inr(t.amount)}"
        return ""


# ---------------------------------------------------------------- quick-add parsing
def parse_entry(text: str, cats: list[str], today: date | None = None) -> Txn | str:
    """'250 food lunch' / '+52000 salary' / 'y 120 travel auto' / '12-26 400 food dinner' → Txn, or an error string."""
    today = today or date.today()
    toks = text.strip().split()
    if not toks:
        return "type: amount category note"
    day = today
    first = toks[0].lower()
    if first in ("y", "yesterday"):
        day, toks = today - timedelta(days=1), toks[1:]
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", first):
        try:
            day, toks = date.fromisoformat(first), toks[1:]
        except ValueError:
            return f"bad date {first}"
    elif re.fullmatch(r"\d{1,2}-\d{1,2}", first) and len(toks) > 1 and money(toks[1]) is not None:
        mo, dd = map(int, first.split("-"))
        try:
            day = date(today.year, mo, dd)
            if day > today:
                day = date(today.year - 1, mo, dd)
            toks = toks[1:]
        except ValueError:
            return f"bad date {first}"
    if not toks:
        return "amount missing"
    inflow = toks[0].startswith("+")
    amt = money(toks[0])
    if amt is None or amt <= 0:
        return f"'{toks[0]}' is not an amount"
    if len(toks) < 2:
        return "category missing (e.g. food)"
    cat = match_category(toks[1], cats, inflow)
    return Txn(-1, day, inflow, amt, cat, " ".join(toks[2:]))


def match_category(word: str, cats: list[str], inflow: bool = False) -> str:
    w = word.lower()
    exact = [c for c in cats if c.lower() == w]
    if exact:
        return exact[0]
    pref = [c for c in cats if c.lower().startswith(w)]
    if inflow:
        pref = [c for c in pref if c in INCOME_CATS] or pref
    return pref[0] if len(pref) >= 1 else word.capitalize()


# ---------------------------------------------------------------- numbers for a month
def summary(book: Book, y: int, m: int) -> dict:
    txns = book.month(y, m)
    out = [t for t in txns if not t.inflow]
    spent_by: dict[str, float] = {}
    for t in out:
        spent_by[t.category] = spent_by.get(t.category, 0) + t.amount
    special = {s.lower() for s in SPECIAL}
    spend = sum(v for k, v in spent_by.items() if k.lower() not in special)
    caps = [(c, cap) for c, cap, _ in book.budget]
    capped = [(c, cap) for c, cap in caps if cap is not None]      # a 0 cap counts: "spend nothing here"
    cap_total = sum(cap for _, cap in capped)
    budgeted_spend = sum(spent_by.get(c, 0) for c, _ in capped)
    return {
        "in": sum(t.amount for t in txns if t.inflow),
        "spend": spend,
        "emi": sum(v for k, v in spent_by.items() if k.lower() == "emi"),
        "saved": sum(v for k, v in spent_by.items() if k.lower() == "savings"),
        "out": sum(t.amount for t in out),
        "by": spent_by,
        "cap_total": cap_total,
        "left": cap_total - budgeted_spend if capped else None,
        "txns": txns,
    }


def plan(book: Book) -> dict | None:
    """The ## Plan table: per month, income ("+" amounts), each outgoing item, left over, and the running total."""
    cols = book.plan_cols[1:]
    if not cols or not book.tables["Plan"]:
        return None
    items = []
    for r in book.tables["Plan"]:
        if not r.cells[0]:
            continue
        vals = []
        for c in (r.cells[1:] + [""] * len(cols))[:len(cols)]:
            v = money(c)
            vals.append(0.0 if v is None else (v if c.strip().startswith("+") else -v))
        items.append((r.cells[0], vals))
    left = [sum(v[i] for _, v in items) for i in range(len(cols))]
    run, total = [], 0.0
    for x in left:
        total += x
        run.append(total)
    return {"cols": cols, "items": items, "left": left, "running": run}


def bar(frac: float, width: int, color: str) -> Text:
    frac = max(0.0, frac)
    n = min(width, int(round(min(frac, 1.0) * width)))
    t = Text("█" * n, style=color)
    t.append("░" * (width - n), style=DIM)
    return t


def spend_color(frac: float, month_frac: float) -> str:
    """Green while spending runs at or below the month's pace, yellow a bit ahead, red over the cap."""
    if frac >= 1:
        return RED
    return YELLOW if frac > month_frac + 0.1 else GREEN


def topbar_label(book: Book, today: date | None = None) -> str:
    """Career top-bar text: budget left this month (or just the key if nothing is set up)."""
    today = today or date.today()
    if book.path is None:
        return "⇄ Finance  F5"
    s = summary(book, today.year, today.month)
    if s["left"] is None:
        return f"⇄ Finance F5 · spent {inr(s['spend'])}"
    if s["left"] < 0:
        return f"⇄ Finance F5 · {inr(-s['left'])} over"
    return f"⇄ Finance F5 · {inr(s['left'])} left"


def open_in_obsidian(path: Path) -> None:
    rel = path.relative_to(VAULT).with_suffix("")
    uri = "obsidian://open?" + urllib.parse.urlencode({"vault": VAULT.name, "file": str(rel)},
                                                      quote_via=urllib.parse.quote)
    subprocess.Popen(["xdg-open", uri], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- widgets
class ModeLabel(Static):
    """Clickable '⇄ Finance' label: same as F5."""

    def on_click(self) -> None:
        self.app.action_toggle_finance()


class FinList(OptionList):
    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]


class EntryModal(ModalScreen):
    """One line: amount category note. A live preview says how it will be read. Esc cancels."""
    BINDINGS = [Binding("escape", "cancel", show=False)]
    DEFAULT_CSS = """
    EntryModal { align: center middle; }
    #fe-box { width: 76; height: auto; border: round $accent; background: $panel; padding: 1 2; }
    #fe-title { margin-bottom: 1; text-style: bold; }
    #fe-preview { margin-top: 1; height: 2; }
    #fe-cats, #fe-hint { color: $text-muted; margin-top: 1; }
    """

    def __init__(self, title: str, cats: list[str], value: str = "", hint: str = "") -> None:
        super().__init__()
        self.heading, self.cats, self.value, self.hint = title, cats, value, hint

    def compose(self):
        with Vertical(id="fe-box"):
            yield Static(self.heading, id="fe-title")
            yield Input(value=self.value, placeholder="250 food lunch  ·  +52000 salary  ·  y 120 travel auto")
            yield Static(id="fe-preview")
            yield Static("Categories: " + " · ".join(self.cats[:18]), id="fe-cats")
            yield Static(self.hint or "y = yesterday, or 12-26 first · + = income · Enter save · Esc cancel",
                         id="fe-hint")

    def on_mount(self) -> None:
        inp = self.query_one(Input)
        inp.focus()
        inp.cursor_position = len(inp.value)
        self._preview(inp.value)

    def _preview(self, text: str) -> Txn | str:
        r = parse_entry(text, self.cats)
        w = self.query_one("#fe-preview", Static)
        if isinstance(r, str):
            w.update(Text(r, style=DIM if not text.strip() else YELLOW))
        else:
            t = Text("→ ")
            t.append("IN " if r.inflow else "OUT ", style=GREEN if r.inflow else RED)
            t.append(inr(r.amount), style="bold")
            t.append(f" · {r.category}")
            if r.category not in self.cats:
                t.append(" (new category, not in Budget)", style=YELLOW)
            if r.note:
                t.append(f" · {r.note}", style=DIM)
            t.append(f" · {'today' if r.day == date.today() else r.day.strftime('%a %d %b')}", style=DIM)
            w.update(t)
        return r

    def on_input_changed(self, ev: Input.Changed) -> None:
        self._preview(ev.value)

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        ev.stop()
        r = self._preview(ev.value)
        if isinstance(r, str):
            self.app.bell()
        else:
            self.dismiss(r)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _FinPage(Vertical):
    """Shared by both pages: the Book, the shown month, add / delete / month keys, file watching."""
    BINDINGS = [
        Binding("a", "add", show=False),
        Binding("plus", "add('+')", show=False),
        Binding("left_square_bracket", "month(-1)", show=False),
        Binding("right_square_bracket", "month(1)", show=False),
        Binding("o", "open_note", show=False),
        Binding("r", "refresh", show=False),
        Binding("escape", "app.toggle_finance", show=False),
    ]
    book: Book   # the module-level BOOK, shared by both pages

    def __init__(self, id: str) -> None:
        super().__init__(id=id)
        self.book = BOOK
        t = date.today()
        self.ym = (t.year, t.month)

    def _shown(self) -> bool:
        return bool(getattr(self.app, "fin_mode", False)) and self.display

    def on_mount(self) -> None:
        self.set_interval(3, self._watch)

    def _watch(self) -> None:
        if self._shown() and self.book.changed():
            self.book.load()
            self.render_all()

    def activate(self) -> None:
        if self.book.changed():
            self.book.load()
        self.render_all()
        self.focus_first()

    def focus_first(self) -> None:
        pass

    def render_all(self) -> None:
        pass

    def action_refresh(self) -> None:
        self.book.load()
        self.render_all()

    def action_month(self, step: int) -> None:
        y, m = self.ym
        m += step
        y, m = (y - 1, 12) if m < 1 else (y + 1, 1) if m > 12 else (y, m)
        t = date.today()
        if (y, m) > (t.year, t.month):
            self.app.bell()
            return
        self.ym = (y, m)
        self.render_all()

    def action_open_note(self) -> None:
        if self.book.path:
            open_in_obsidian(self.book.path)

    def _need_note(self) -> bool:
        if self.book.path is None:
            self.notify(f"No *budget-and-finances*.md in {FIN_DIR}", severity="error")
            return True
        return False

    def action_add(self, prefix: str = "", title: str = "Add income / expense", hint: str = "") -> None:
        if self._need_note():
            return

        def done(t: Txn | None) -> None:
            if t is None:
                return
            try:
                eff = self.book.add_txn(t)
            except Exception as e:   # never lose the typed line silently
                self.notify(f"not saved: {e}", severity="error")
                return
            self.notify(f"{'IN' if t.inflow else 'OUT'} {inr(t.amount)} · {t.category}" + (f" · {eff}" if eff else ""),
                        timeout=3)
            self.ym = (t.day.year, t.day.month)
            self.app.refresh_finance()

        self.app.push_screen(EntryModal(title, self.book.categories(), prefix, hint), done)


class FinanceView(_FinPage):
    """Alt+1: this month at a glance: totals, budget bars, EMIs, goals, daily spend, recent rows."""
    BINDINGS = [
        Binding("p", "pay", show=False),
        Binding("s", "save_goal", show=False),
    ]
    DEFAULT_CSS = """
    FinanceView { height: 1fr; }
    #fin-top { height: 1; background: $boost; padding: 0 2; }
    #fin-status { width: 1fr; }
    #fin-mode { width: auto; color: $accent; text-style: bold; }
    #fin-help { height: 1; padding: 0 2; color: $text-muted; }
    #fin-body { height: 1fr; padding: 0 1; }
    #fin-left, #fin-right { width: 1fr; height: 1fr; }
    #fin-right { margin: 0 0 0 1; }
    .fin-box { height: auto; border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; }
    FinList { height: auto; max-height: 12; border: round $primary-darken-1; border-title-color: $accent; }
    FinList:focus { border: round $accent; }
    #fin-budget-wrap { height: 1fr; }
    #fin-recent-wrap { height: 1fr; }
    """

    def compose(self):
        with Horizontal(id="fin-top"):
            yield Static(id="fin-status")
            yield ModeLabel("⇄ Career  F1", id="fin-mode")
        yield Static(HELP_LINE, id="fin-help")
        with Horizontal(id="fin-body"):
            with Vertical(id="fin-left"):
                yield Static(id="fin-month", classes="fin-box")
                yield Static(id="fin-plan", classes="fin-box")
                with VerticalScroll(id="fin-budget-wrap", classes="fin-box"):
                    yield Static(id="fin-budget")
            with Vertical(id="fin-right"):
                yield FinList(id="fin-emis")
                yield FinList(id="fin-goals")
                with VerticalScroll(id="fin-recent-wrap", classes="fin-box"):
                    yield Static(id="fin-recent")

    def on_mount(self) -> None:
        super().on_mount()
        for sel, t in {"#fin-month": "This month", "#fin-plan": "Plan · per month (edit ## Plan in the note)", "#fin-budget-wrap": "Budget · spent / cap",
                       "#fin-emis": "EMIs · p = paid this month", "#fin-goals": "Goals · s = add savings",
                       "#fin-recent-wrap": "Recent"}.items():
            self.query_one(sel).border_title = t
        self.render_all()

    def focus_first(self) -> None:
        self.call_after_refresh(self.query_one("#fin-emis").focus)

    # ---- render
    def render_plan(self) -> None:
        w = self.query_one("#fin-plan", Static)
        pl = plan(self.book)
        if pl is None:
            w.update(Text("No ## Plan table in the note yet.", style=DIM))
            return
        today = date.today()
        cur = today.strftime("%b %Y").lower()
        cw = 9
        t = Text()
        t.append(f"{'':<22}", style=DIM)
        for c in pl["cols"]:
            t.append(f"{c[:3]:>{cw}}", style="bold reverse" if c.strip().lower() == cur else "bold")
        t.append("\n")
        for name, vals in pl["items"]:
            t.append(f"{name[:21]:<22}", style=GREEN if any(v > 0 for v in vals) else "")
            for v in vals:
                t.append(f"{(f'{v:+,.0f}' if v else '·'):>{cw}}", style=GREEN if v > 0 else (DIM if not v else ""))
            t.append("\n")
        t.append("─" * (22 + cw * len(pl["cols"])) + "\n", style=DIM)
        for label, row in (("Left over", pl["left"]), ("Running total", pl["running"])):
            t.append(f"{label:<22}", style="bold")
            for v in row:
                t.append(f"{v:>{cw},.0f}", style="bold " + (GREEN if v >= 0 else RED))
            t.append("\n")
        t.rstrip()
        w.update(t)

    def render_all(self) -> None:
        self.render_plan()
        b, (y, m) = self.book, self.ym
        today = date.today()
        s = summary(b, y, m)
        days = monthrange(y, m)[1]
        current = (y, m) == (today.year, today.month)
        month_frac = today.day / days if current else 1.0
        label = date(y, m, 1).strftime("%B %Y")

        st = Text(f"Finance · {label}", style="bold")
        if not current:
            st.append("  (past month · ] = newer)", style=YELLOW)
        if b.path is None:
            st.append("  ·  no note yet: create Personal/Finance/YYYY-MM-DD--budget-and-finances.md", style=RED)
        else:
            st.append(f"  ·  {b.path.name}", style=DIM)
        self.query_one("#fin-status", Static).update(st)

        # this month
        t = Text()
        t.append("In       ", style=DIM)
        t.append(f"{inr(s['in']):>12}\n", style=GREEN)
        t.append("Spent    ", style=DIM)
        t.append(f"{inr(s['spend']):>12}", style="bold")
        if s["cap_total"]:
            t.append(f"  of {inr(s['cap_total'])} budget", style=DIM)
        t.append("\nEMIs     ", style=DIM)
        t.append(f"{inr(s['emi']):>12}\n")
        t.append("Saved    ", style=DIM)
        t.append(f"{inr(s['saved']):>12}\n")
        net = s["in"] - s["out"]
        t.append("Net      ", style=DIM)
        t.append(f"{inr(net, sign=True):>12}", style=GREEN if net >= 0 else RED)
        if s["left"] is not None and current:
            dl = days - today.day + 1
            t.append(f"\n\nBudget left {inr(s['left'])}", style="bold " + (GREEN if s["left"] >= 0 else RED))
            if s["left"] > 0:
                t.append(f" · {inr(s['left'] / dl)}/day for {dl} days", style=DIM)
        # daily spend sparkline
        daily = [0.0] * days
        for x in s["txns"]:
            if not x.inflow and x.category.lower() not in ("emi", "savings"):
                daily[x.day.day - 1] += x.amount
        top = max(daily) or 1
        blocks = " ▁▂▃▄▅▆▇█"
        t.append("\n\nDaily spend  ", style=DIM)
        for i, v in enumerate(daily):
            ch = blocks[min(8, int(round(v / top * 8)))] if v else "·"
            t.append(ch, style=(RED if v == top and v else "#7aa2f7") if (not current or i < today.day) else DIM)
        self.query_one("#fin-month", Static).update(t)

        # budget bars
        bt = Text()
        if not b.budget:
            bt.append("No ## Budget table rows yet. Add categories and caps in the note (o).", style=DIM)
        width = 22
        for cat, cap, _ in b.budget:
            spent = s["by"].get(cat, 0.0)
            bt.append(f"{cat[:14]:<14} ")
            if cap is not None:
                frac = spent / cap if cap else (1.0 if spent else 0.0)
                bt.append_text(bar(frac, width, spend_color(frac, month_frac)))
                bt.append(f" {inr(spent)} / {inr(cap)}", style=RED if frac >= 1 else "")
            else:
                bt.append("·" * width, style=DIM)
                bt.append(f" {inr(spent)} / no cap", style=DIM)
            bt.append("\n")
        extra = [(c, v) for c, v in s["by"].items()
                 if c not in {x[0] for x in b.budget} and c.lower() not in ("emi", "savings")]
        if extra:
            bt.append("\nNot in Budget: ", style=YELLOW)
            bt.append(" · ".join(f"{c} {inr(v)}" for c, v in sorted(extra, key=lambda x: -x[1])))
        if current:
            bt.append(f"\n\nMonth {int(month_frac * 100)}% gone. Green = on pace, yellow = ahead of pace, red = over.",
                      style=DIM)
        self.query_one("#fin-budget", Static).update(bt)

        # EMIs
        self.emi_rows = b.emis
        opts = []
        tot = sum(e["total"] or 0 for e in self.emi_rows)
        outst = sum(e["outstanding"] or 0 for e in self.emi_rows)
        for e in self.emi_rows:
            paid = next((x for x in b.month(today.year, today.month) if not x.inflow and x.category.lower() == "emi"
                         and x.note.lower().startswith(e["name"].lower())), None)
            r = Text(f"{e['name'][:18]:<18} ", style="bold")
            r.append(f"{inr(e['monthly'])}/mo  ")
            r.append(f"{'⬜' if e['left'] is None else e['left']} left  ", style=DIM)
            r.append(f"owe {inr(e['outstanding'])}  ")
            if paid:
                r.append(f"✓ paid {paid.day.strftime('%d %b')}", style=GREEN)
            elif e["start"] and (today.year, today.month) < e["start"]:
                r.append(f"starts {date(*e['start'], min(e['due'] or 1, 28)).strftime('%d %b %Y')}", style=DIM)
            elif e["due"]:
                dd = min(e["due"], monthrange(today.year, today.month)[1]) - today.day
                r.append("overdue" if dd < 0 else "due today" if dd == 0 else f"due in {dd} d",
                         style=RED if dd <= 0 else YELLOW if dd <= 3 else DIM)
            if e["total"] and e["outstanding"] is not None:
                r.append("\n" + " " * 19)
                r.append_text(bar(1 - e["outstanding"] / e["total"], 30, GREEN))
                r.append(f" {int((1 - e['outstanding'] / e['total']) * 100)}% paid off", style=DIM)
            opts.append(Option(r))
        el = self.query_one("#fin-emis", FinList)
        el.border_title = (f"EMIs · {inr(outst)} left of {inr(tot)} · p = paid this month" if tot
                           else "EMIs · p = paid this month")
        self._fill(el, opts, "No ## EMIs rows yet (o opens the note)")

        # goals
        self.goal_rows = b.goals
        gopts = []
        for g in self.goal_rows:
            r = Text(f"{g['name'][:18]:<18} ", style="bold")
            if g["target"]:
                frac = g["saved"] / g["target"]
                r.append_text(bar(frac, 20, GREEN if frac >= 1 else "#7aa2f7"))
                r.append(f" {inr(g['saved'])} / {inr(g['target'])}")
            else:
                r.append(f"{inr(g['saved'])} saved · no target yet", style=DIM)
            gopts.append(Option(r))
        self._fill(self.query_one("#fin-goals", FinList), gopts, "No ## Goals rows yet")

        # recent
        rt = Text()
        rows = sorted(b.month(y, m), key=lambda x: (x.day, x.line), reverse=True)[:12]
        if not rows:
            rt.append("Nothing logged this month. a = add (\"250 food lunch\").", style=DIM)
        for x in rows:
            rt.append(x.day.strftime("%d %b  "), style=DIM)
            rt.append(f"{('+' if x.inflow else '-') + inr(x.amount):>11}  ", style=GREEN if x.inflow else "")
            rt.append(f"{x.category[:12]:<12} ")
            rt.append(f"{x.note[:40]}\n", style=DIM)
        self.query_one("#fin-recent", Static).update(rt)

    def _fill(self, ol: FinList, opts: list[Option], empty: str) -> None:
        hi = ol.highlighted
        ol.clear_options()
        ol.add_options(opts or [Option(Text(empty, style="dim italic"), disabled=True)])
        if opts:
            ol.highlighted = min(hi or 0, len(opts) - 1)

    # ---- actions
    def action_pay(self) -> None:
        """p: log this month's payment of the highlighted EMI (pre-filled; edit the amount if it differs)."""
        if self._need_note() or not getattr(self, "emi_rows", None):
            return
        ol = self.query_one("#fin-emis", FinList)
        e = self.emi_rows[ol.highlighted or 0]
        amt = int(e["monthly"]) if e["monthly"] else ""
        self.action_add(f"{amt} EMI {e['name']}", title=f"Pay EMI: {e['name']}",
                        hint="Enter logs it and lowers Months left / Outstanding · Esc cancel")

    def action_save_goal(self) -> None:
        """s: move money into the highlighted goal (a Savings row; the goal's Saved goes up)."""
        if self._need_note() or not getattr(self, "goal_rows", None):
            return
        g = self.goal_rows[self.query_one("#fin-goals", FinList).highlighted or 0]
        self.action_add(f" Savings {g['name']}", title=f"Save towards: {g['name']}",
                        hint="Type the amount first, e.g. 2000 Savings Bike · Enter save · Esc cancel")

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        ev.stop()
        if ev.option_list.id == "fin-emis":
            self.action_pay()
        elif ev.option_list.id == "fin-goals":
            self.action_save_goal()


class LedgerView(_FinPage):
    """Alt+2: the month's rows. Left: categories with totals (Enter filters) + the last 6 months. Right: rows."""
    BINDINGS = [Binding("x", "delete", show=False)]
    DEFAULT_CSS = """
    LedgerView { height: 1fr; }
    #led-top { height: 1; background: $boost; padding: 0 2; }
    #led-help { height: 1; padding: 0 2; color: $text-muted; }
    #led-body { height: 1fr; padding: 0 1; }
    #led-left { width: 46; height: 1fr; }
    #led-cats { height: 1fr; max-height: 100%; }
    #led-hist { height: auto; border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; }
    #led-rows { width: 1fr; height: 1fr; max-height: 100%; margin: 0 0 0 1; }
    """

    def __init__(self, id: str) -> None:
        super().__init__(id=id)
        self.filter: str | None = None
        self.cat_names: list[str | None] = []
        self.row_txns: list[Txn] = []
        self._armed: int | None = None   # x twice on the same row deletes it

    def compose(self):
        yield Static(id="led-top")
        yield Static("a add · x x delete row (EMI / Savings rows undo their effect) · Enter on a category = filter · "
                     "[ ] month · o open note · Alt+1 Money · Alt+3 Claude · F1 / Esc back", id="led-help")
        with Horizontal(id="led-body"):
            with Vertical(id="led-left"):
                yield FinList(id="led-cats")
                yield Static(id="led-hist")
            yield FinList(id="led-rows")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one("#led-cats").border_title = "Categories · Enter = filter"
        self.query_one("#led-hist").border_title = "Last 6 months · in / out"
        self.render_all()

    def focus_first(self) -> None:
        self.call_after_refresh(self.query_one("#led-rows").focus)

    def render_all(self) -> None:
        b, (y, m) = self.book, self.ym
        s = summary(b, y, m)
        top = Text(f"Ledger · {date(y, m, 1).strftime('%B %Y')}", style="bold")
        top.append(f"  ·  in {inr(s['in'])} · out {inr(s['out'])} · {len(s['txns'])} rows", style=DIM)
        if self.filter:
            top.append(f"  ·  filter: {self.filter} (Enter on All clears)", style=YELLOW)
        self.query_one("#led-top", Static).update(top)

        totals: dict[str, float] = {}
        for x in s["txns"]:
            k = ("+ " if x.inflow else "") + x.category
            totals[k] = totals.get(k, 0) + x.amount
        self.cat_names = [None, *sorted(totals, key=lambda k: -totals[k])]
        copts = [Option(Text(("● " if self.filter is None else "  ") + f"All{'':<16}{inr(s['in'] + s['out']):>12}"))]
        for k in self.cat_names[1:]:
            t = Text(("● " if self.filter == k else "  ") + f"{k[:18]:<19}")
            t.append(f"{inr(totals[k]):>12}", style=GREEN if k.startswith("+ ") else "")
            copts.append(Option(t))
        cl = self.query_one("#led-cats", FinList)
        hi = cl.highlighted
        cl.clear_options()
        cl.add_options(copts)
        cl.highlighted = min(hi or 0, len(copts) - 1)

        h = Text()
        for i in range(5, -1, -1):
            yy, mm = y, m - i
            while mm < 1:
                yy, mm = yy - 1, mm + 12
            sm = summary(b, yy, mm)
            h.append(f"{date(yy, mm, 1).strftime('%b %y')}  ", style="bold" if i == 0 else DIM)
            h.append(f"{inr(sm['in']):>11}", style=GREEN)
            h.append(f"{inr(sm['out']):>11}\n")
        self.query_one("#led-hist", Static).update(h)

        rows = sorted(s["txns"], key=lambda x: (x.day, x.line), reverse=True)
        if self.filter:
            rows = [x for x in rows if (("+ " if x.inflow else "") + x.category) == self.filter]
        self.row_txns = rows
        ropts = []
        for x in rows:
            t = Text(x.day.strftime("%a %d %b  "), style=DIM)
            t.append(f"{('+' if x.inflow else '-') + inr(x.amount):>12}  ", style=GREEN if x.inflow else "bold")
            t.append(f"{x.category[:14]:<14} ")
            t.append(x.note[:60], style=DIM)
            ropts.append(Option(t))
        rl = self.query_one("#led-rows", FinList)
        rl.border_title = f"Rows · {len(rows)}"
        hi = rl.highlighted
        rl.clear_options()
        rl.add_options(ropts or [Option(Text("No rows. a = add", style="dim italic"), disabled=True)])
        if ropts:
            rl.highlighted = min(hi or 0, len(ropts) - 1)
        self._armed = None

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        ev.stop()
        if ev.option_list.id == "led-cats":
            k = self.cat_names[ev.option_index]
            self.filter = None if k == self.filter else k
            self.render_all()

    def action_delete(self) -> None:
        rl = self.query_one("#led-rows", FinList)
        if not self.row_txns or rl.highlighted is None:
            return
        x = self.row_txns[rl.highlighted]
        if self._armed != x.line:
            self._armed = x.line
            self.notify(f"x again deletes: {x.day:%d %b} {inr(x.amount)} {x.category} {x.note}", timeout=3)
            return
        try:
            eff = self.book.delete_txn(x.line)
        except Exception as e:
            self.notify(f"not deleted: {e}", severity="error")
            return
        self.notify("deleted" + (f" · {eff}" if eff else ""), timeout=3)
        self.app.refresh_finance()


BOOK = Book(fin_file())


def fin_context() -> str:
    """Extra background for F5's Claude tab (runs in Personal/Finance)."""
    return (f"\nYou run in his finance folder (vault Personal/Finance). The data is one note, "
            f"{fin_file().name if fin_file() else '*budget-and-finances*.md'}, with the tables ## Budget, ## EMIs, "
            "## Goals and ## Ledger described at the top of today_finance.py. Keep the headings and column order "
            "(the dashboard parses them); amounts are plain numbers or ₹ with Indian commas. When he asks about "
            "his money, read the ledger and give concrete numbers: where it went, pace vs budget, when the EMIs "
            "end. " + pc.text("finance-context.md") + " The dashboard code is added with --add-dir.\n")
