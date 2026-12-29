#!/usr/bin/env python3
"""Log workouts into fitness.json from the command line: how the fitness Coach (Claude) updates the dashboard.

Goes through FitStore, so the file is written atomically in the dashboard's own format; the running dashboard
notices the change within a second and reloads (FitStore.reload_if_changed).

  fitlog.py show [DATE]                       plan ids + what's logged
  fitlog.py sets DATE EX 10 8 [--undone 12]   reps/seconds per set done (rest of the planned sets: not done)
  fitlog.py sets DATE EX none                 untick every set
  fitlog.py mode DATE EX plan|easier|skip
  fitlog.py feel DATE EX hard|right|easy|none
  fitlog.py note DATE EX "text"               ("" clears)
  fitlog.py move DATE warmup-hinge on|off
  fitlog.py routine DATE warmup|cooldown|posture on|off
  fitlog.py measure DATE [--weight 72.5] [--waist 84] [--note ...]

DATE: today, yesterday, YYYY-MM-DD, or -N (N days ago). EX: an exercise id from `show`, or part of its name.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import today_fitness as fit  # noqa: E402

DATA = Path(os.environ.get("FITLOG_DATA") or Path.home() / ".local" / "share" / "today" / "fitness.json")


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def parse_day(s: str) -> date:
    t = date.today()
    s = s.strip().lower()
    if s == "today":
        return t
    if s == "yesterday":
        return t - timedelta(days=1)
    if s.startswith("-") and s[1:].isdigit():
        return t - timedelta(days=int(s[1:]))
    try:
        d = date.fromisoformat(s)
    except ValueError:
        die(f"bad date {s!r}: use today, yesterday, -N or YYYY-MM-DD")
    if d > t:
        die("can't log a future day")
    return d


def find_ex(store: fit.FitStore, d: date, q: str) -> fit.Item:
    items = [i for i in store.plan(d) if i.kind == "ex"]
    if not items:
        die(f"{d} ({store.session_type(d)}) has no exercises in the plan")
    exact = [i for i in items if i.key == q]
    if exact:
        return exact[0]
    ql = q.lower().replace("_", " ")
    hits = [i for i in items if ql in i.name.lower() or ql in i.key.replace("_", " ")]
    if len(hits) == 1:
        return hits[0]
    opts = ", ".join(f"{i.key} ({i.name})" for i in items)
    die(f"{'ambiguous' if hits else 'no'} exercise {q!r} on {d}; options: {opts}")


def ex_rec(store: fit.FitStore, d: date, it: fit.Item) -> dict:
    store.ex_sets(d, it, create=True)   # creates the record and pads the planned sets
    return store.rec(d)["ex"][it.key]


def describe(store: fit.FitStore, d: date, it: fit.Item) -> str:
    unit = fit.EXERCISES[it.key]["unit"]
    sets = store.ex_sets(d, it)
    done = [str(s["val"]) for s in sets if s["done"]]
    e = (store.rec(d) or {}).get("ex", {}).get(it.key) or {}
    parts = [f"{it.key:<18} {it.name} · plan {it.dose}",
             f"    done: {', '.join(done) + ' ' + unit if done else '—'} ({len(done)}/{it.sets} sets)"]
    extra = [f"{k}: {e[k]}" for k in ("mode", "feel", "note") if e.get(k)]
    if extra:
        parts.append("    " + " · ".join(extra))
    return "\n".join(parts)


def show(store: fit.FitStore, d: date) -> None:
    t = store.session_type(d)
    done, planned = store.counts(d)
    print(f"{d} {d:%a} · {t} · week {store.week_of(d)} · {store.status(d)} ({done}/{planned} ticks)")
    groups: dict[str, list[fit.Item]] = {}
    for it in store.plan(d):
        if it.kind == "move":
            groups.setdefault(it.group, []).append(it)
        else:
            if groups:
                for g, moves in groups.items():
                    print(f"[{g}] " + "  ".join(f"{'✓' if store.move_done(d, m.key) else '·'} {m.key}"
                                                for m in moves))
                groups = {}
            print(describe(store, d, it))
    for g, moves in groups.items():
        print(f"[{g}] " + "  ".join(f"{'✓' if store.move_done(d, m.key) else '·'} {m.key}" for m in moves))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("show")
    p.add_argument("day", nargs="?", default="today")
    p = sub.add_parser("sets")
    p.add_argument("day")
    p.add_argument("ex")
    p.add_argument("vals", nargs="+", help="reps/seconds/minutes per completed set, or 'none'")
    p = sub.add_parser("mode")
    p.add_argument("day"), p.add_argument("ex"), p.add_argument("mode", choices=["plan", "easier", "skip"])
    p = sub.add_parser("feel")
    p.add_argument("day"), p.add_argument("ex"), p.add_argument("feel", choices=["hard", "right", "easy", "none"])
    p = sub.add_parser("note")
    p.add_argument("day"), p.add_argument("ex"), p.add_argument("text")
    p = sub.add_parser("move")
    p.add_argument("day"), p.add_argument("key"), p.add_argument("state", choices=["on", "off"])
    p = sub.add_parser("routine")
    p.add_argument("day"), p.add_argument("routine", choices=list(fit.ROUTINES)), p.add_argument(
        "state", choices=["on", "off"])
    p = sub.add_parser("measure")
    p.add_argument("day")
    p.add_argument("--weight", type=float)
    p.add_argument("--waist", type=float)
    p.add_argument("--note", default="")
    a = ap.parse_args()

    store = fit.FitStore(DATA)
    if store.warning:
        die(store.warning)
    d = parse_day(a.day)

    if a.cmd == "show":
        show(store, d)
        return

    if a.cmd in ("sets", "mode", "feel", "note"):
        it = find_ex(store, d, a.ex)
        e = ex_rec(store, d, it)
        if a.cmd == "sets":
            if [v.lower() for v in a.vals] == ["none"]:
                for s in e["sets"]:
                    s["done"] = False
            else:
                try:
                    vals = [int(float(v)) for v in a.vals]
                except ValueError:
                    die("set values must be numbers, e.g. 10 8")
                if any(v < 0 or v > 600 for v in vals):
                    die("a set value looks wrong")
                while len(e["sets"]) < len(vals):   # an extra set beyond the plan
                    e["sets"].append({"done": False, "val": it.target})
                for k, s in enumerate(e["sets"]):
                    if k < len(vals):
                        s["done"], s["val"] = True, vals[k]
                    else:
                        s["done"] = False
                        if s["val"] is None:
                            s["val"] = it.target
                if e.get("mode") == "skip":   # he did it after all
                    e["mode"] = ""
        elif a.cmd == "mode":
            e["mode"] = "" if a.mode == "plan" else a.mode
        elif a.cmd == "feel":
            e["feel"] = "" if a.feel == "none" else a.feel
        else:
            e["note"] = a.text.strip()
        store.save()
        print(describe(store, d, it))

    elif a.cmd in ("move", "routine"):
        moves = [i for i in store.plan(d) if i.kind == "move"]
        keys = ([m.key for m in moves if m.group == a.routine] if a.cmd == "routine"
                else [m.key for m in moves if m.key == a.key])
        if not keys:
            die(f"nothing matches on {d}; moves: {', '.join(m.key for m in moves) or 'none'}")
        r = store.rec(d, create=True)
        for k in keys:
            r["moves"][k] = a.state == "on"
        store.save()
        print(f"{d}: {'ticked' if a.state == 'on' else 'unticked'} {', '.join(keys)}")

    elif a.cmd == "measure":
        if a.weight is None and a.waist is None:
            die("give --weight, --waist or both")
        if a.weight is not None and not 25 <= a.weight <= 300:
            die("weight looks wrong (kg)")
        if a.waist is not None and not 40 <= a.waist <= 200:
            die("waist looks wrong (cm)")
        old = next((m for m in store.data["measurements"] if m.get("date") == d.isoformat()), None)
        entry = {"date": d.isoformat(),
                 "weight": a.weight if a.weight is not None else (old or {}).get("weight"),
                 "waist": a.waist if a.waist is not None else (old or {}).get("waist"),
                 "note": a.note or (old or {}).get("note", "")}
        if old:
            entry["id"] = old["id"]
        store.upsert_measurement(entry, old["id"] if old else None)
        print(f"{d}: weight {entry['weight']} kg · waist {entry['waist']} cm" + (f" · {entry['note']}"
                                                                                  if entry["note"] else ""))

    done, planned = store.counts(d)
    print(f"day status: {store.status(d)} ({done}/{planned})")


if __name__ == "__main__":
    main()
