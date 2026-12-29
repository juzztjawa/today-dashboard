#!/usr/bin/env python3
"""today_activity: what a day actually looked like, from local logs only.

Sources
  - focus log   ~/.local/share/today/activity/YYYY-MM-DD.jsonl (focus_logger.py): real focused
                time per app and per window title; in a browser the title is the active tab.
  - Chrome      ~/.config/google-chrome/*/History (copied, never opened in place): URLs for the
                tab titles, plus every page visited that day.
  - Claude Code ~/.claude/projects/*/*.jsonl: sessions with activity that day, title, prompts.

  today_activity.py [YYYY-MM-DD] [--md | --json | --box]     default: today, --md

Distraction patterns live in ~/.config/today/activity.json ({"distraction": ["regex", …]});
the defaults below are used when it is missing. Added 2026-12-28 for the log-day skill and the
Today dashboard's Activity box.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

LOG_DIR = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "today/activity"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "today/activity.json"
CHROME_DIRS = [Path("~/.config/google-chrome").expanduser(),
               Path("~/.config/BraveSoftware/Brave-Browser").expanduser()]
CLAUDE_PROJECTS = Path("~/.claude/projects").expanduser()
MAX_GAP = 90    # s; a longer gap between log lines (heartbeat = 60 s) means asleep or logger down

DEFAULT_DISTRACTION = [
    r"youtube\.com|YouTube", r"reddit\.com|Reddit", r"instagram", r"twitter\.com|x\.com/|/ X$",
    r"facebook", r"netflix", r"primevideo|Prime Video", r"hotstar", r"jiocinema", r"twitch",
    r"9gag", r"anime|crunchyroll", r"cricbuzz|espncricinfo",
]
BROWSERS = {"google-chrome", "chromium", "brave-browser", "firefox", "zen", "vivaldi-stable"}
APP_NAMES = {
    "google-chrome": "Chrome", "brave-browser": "Brave", "firefox": "Firefox", "Alacritty": "Terminal",
    "kitty": "Terminal", "foot": "Terminal", "Code": "VS Code", "md.obsidian.Obsidian": "Obsidian",
    "today-dashboard": "Today dashboard", "today-cc-resume": "Claude (dashboard tab)",
    "Spotify": "Spotify", "": "(desktop)",
}
TITLE_SUFFIX = re.compile(r"\s+[-–—]\s+(Google Chrome|Brave|Chromium|Mozilla Firefox|Visual Studio Code)"
                          r"(\s+[-–—].*)?$|\s+-\s+Obsidian [\d.]+$")


def app_name(cls: str) -> str:
    return APP_NAMES.get(cls, cls)


def clean_title(cls: str, title: str) -> str:
    return TITLE_SUFFIX.sub("", title).strip() or title


def distraction_res() -> list[re.Pattern]:
    pats = DEFAULT_DISTRACTION
    try:
        pats = json.loads(CONFIG.read_text()).get("distraction", pats)
    except Exception:
        pass
    return [re.compile(p, re.I) for p in pats]


# ---------------------------------------------------------------- focus log
def load_events(day: date) -> list[dict]:
    f = LOG_DIR / f"{day:%Y-%m-%d}.jsonl"
    out = []
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return sorted(out, key=lambda r: r.get("t", 0))


def focus_totals(day: date) -> dict:
    """Seconds of real attention per (app class, title), with idle time cut out."""
    ev = load_events(day)
    if not ev:
        return {"logged": False}
    now = time.time()
    end_of_day = datetime.combine(day + timedelta(days=1), datetime.min.time()).timestamp()
    # 1. idle intervals: hypridle fires `after` seconds into the idleness, so start that much earlier.
    idle, start = [], None
    for r in ev:
        if r.get("e") == "idle" and start is None:
            start = r["t"] - r.get("after", 0)
        elif r.get("e") == "active" and start is not None:
            idle.append((start, r["t"]))
            start = None
    if start is not None:
        idle.append((start, min(now, end_of_day)))
    # 2. focus segments, each running to the next log line (capped: a gap = asleep / logger down).
    cur, segs = ("", ""), []
    for i, r in enumerate(ev):
        if r.get("e") == "focus":
            cur = (r.get("app", ""), r.get("title", ""))
        nxt = ev[i + 1]["t"] if i + 1 < len(ev) else min(now, end_of_day)
        a, b = r["t"], min(nxt, r["t"] + MAX_GAP)
        if b > a:
            segs.append((a, b, cur))
    totals: dict[tuple, float] = defaultdict(float)
    idle_s = 0.0
    for a, b, key in segs:
        cut = sum(max(0.0, min(b, y) - max(a, x)) for x, y in idle)
        idle_s += cut
        totals[key] += (b - a) - cut
    first = next((r["t"] for r in ev), None)
    return {"logged": True, "totals": dict(totals), "idle_s": idle_s, "first": first, "last": ev[-1]["t"],
            "active_s": sum(totals.values())}


# ---------------------------------------------------------------- Chrome history
def chrome_visits(day: date) -> list[dict]:
    """Every page visited that day in every Chrome/Brave profile: title, url, visits, profile."""
    epoch = lambda d: int((datetime.combine(d, datetime.min.time()).timestamp() + 11644473600) * 1e6)
    lo, hi = epoch(day), epoch(day + timedelta(days=1))
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        for root in CHROME_DIRS:
            for hist in sorted(root.glob("*/History")):
                prof = hist.parent.name
                if prof == "System Profile":
                    continue
                dst = Path(tmp) / f"{root.name}-{prof}.db"
                try:
                    shutil.copy2(hist, dst)
                    for ext in ("-wal",):
                        if (w := hist.with_name("History" + ext)).exists():
                            shutil.copy2(w, dst.with_name(dst.name + ext))
                    con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
                    rows = con.execute(
                        "select u.title, u.url, count(*), min(v.visit_time) from visits v "
                        "join urls u on u.id = v.url where v.visit_time >= ? and v.visit_time < ? "
                        "group by u.id order by min(v.visit_time)", (lo, hi)).fetchall()
                    con.close()
                except Exception:
                    continue
                for title, url, n, first in rows:
                    url = real_url(url)
                    if not url:
                        continue
                    t = first / 1e6 - 11644473600
                    out.append({"title": title or "", "url": url, "visits": n, "profile": prof,
                                "browser": root.name, "first": datetime.fromtimestamp(t).strftime("%H:%M")})
    seen, uniq = set(), []          # one row per page title (or URL when untitled)
    for v in sorted(out, key=lambda v: v["first"]):
        k = v["title"].strip() or v["url"]
        if k not in seen:
            seen.add(k)
            uniq.append(v)
    return uniq


def real_url(url: str) -> str:
    """Tab suspenders park tabs at chrome-extension://…/park.html?url=<real>; unwrap those, drop other
    extension/internal pages."""
    if url.startswith("chrome-extension://"):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        return q.get("url", [""])[0]
    return "" if url.startswith(("chrome://", "about:", "devtools://")) else url


# ---------------------------------------------------------------- Claude Code sessions
def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def claude_sessions(day: date) -> list[dict]:
    lo = datetime.combine(day, datetime.min.time()).timestamp()
    hi = lo + 86400
    out = []
    if not CLAUDE_PROJECTS.is_dir():
        return out
    for f in CLAUDE_PROJECTS.glob("*/*.jsonl"):
        try:
            if f.stat().st_mtime < lo:
                continue
        except OSError:
            continue
        title, cwd, prompts, ts = "", "", [], []
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"ai-title"' in line or '"custom-title"' in line:
                try:
                    d = json.loads(line)
                    title = d.get("customTitle") or d.get("aiTitle") or title
                except ValueError:
                    pass
                continue
            if '"type":"user"' not in line.replace(" ", ""):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("isMeta") or d.get("isSidechain"):
                continue
            try:
                t = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError):
                continue
            if not lo <= t < hi:
                continue
            txt = _text(d.get("message", {}).get("content")).strip()
            # drop harness-injected blocks (<system-reminder>, command caveats) and tool results
            txt = re.sub(r"<(system-reminder|local-command-[a-z]+|command-[a-z]+)>.*?</\1>", "", txt,
                         flags=re.S).strip()
            if not txt:
                continue
            cwd = d.get("cwd", cwd)
            ts.append(t)
            prompts.append(txt)
        if prompts:
            out.append({"id": f.stem, "title": title or prompts[0][:70], "cwd": cwd,
                        "start": datetime.fromtimestamp(min(ts)).strftime("%H:%M"),
                        "end": datetime.fromtimestamp(max(ts)).strftime("%H:%M"),
                        "prompts": len(prompts), "first_prompt": prompts[0][:300],
                        "last_prompt": prompts[-1][:300], "file": str(f)})
    return sorted(out, key=lambda s: s["start"])


# ---------------------------------------------------------------- summary
def summarize(day: date) -> dict:
    ft = focus_totals(day)
    visits = chrome_visits(day)
    by_title = {}
    for v in visits:
        by_title.setdefault(v["title"].strip(), v["url"])
    dis = distraction_res()
    apps: dict[str, float] = defaultdict(float)
    tabs, other = [], []
    lost = 0.0
    for (cls, title), s in (ft.get("totals") or {}).items():
        if s < 1:
            continue
        apps[app_name(cls)] += s
        t = clean_title(cls, title)
        url = by_title.get(t, "") if cls in BROWSERS else ""
        is_dis = any(p.search(f"{t} {url}") for p in dis)
        if is_dis:
            lost += s
        row = {"app": app_name(cls), "title": t, "url": url, "s": round(s), "distraction": is_dis}
        (tabs if cls in BROWSERS else other).append(row)
    tabs.sort(key=lambda r: -r["s"])
    other.sort(key=lambda r: -r["s"])
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%H:%M") if t else None
    return {
        "date": day.isoformat(), "logged": ft.get("logged", False),
        "active_s": round(ft.get("active_s", 0)), "idle_s": round(ft.get("idle_s", 0)),
        "distraction_s": round(lost), "first": fmt(ft.get("first")), "last": fmt(ft.get("last")),
        "apps": sorted(((a, round(s)) for a, s in apps.items()), key=lambda x: -x[1]),
        "tabs": tabs, "windows": other, "chrome_visits": visits, "claude_sessions": claude_sessions(day),
    }


def hm(s: float) -> str:
    m = int(s // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def to_md(S: dict, top: int = 15) -> str:
    L = [f"# Activity {S['date']}", ""]
    if S["logged"]:
        L += [f"- Active (focused, not idle): **{hm(S['active_s'])}** · idle/away {hm(S['idle_s'])} · "
              f"first {S['first']} · last {S['last']}",
              f"- Distraction: **{hm(S['distraction_s'])}**", "", "## Apps", ""]
        L += [f"- {a}: {hm(s)}" for a, s in S["apps"] if s >= 60]
        L += ["", f"## Browser tabs by focused time (top {top})", ""]
        for r in S["tabs"][:top]:
            flag = " ⚠" if r["distraction"] else ""
            L.append(f"- {hm(r['s'])}{flag} · {r['title']}" + (f" · <{r['url'][:120]}>" if r["url"] else ""))
        L += ["", "## Other windows (top 10)", ""]
        L += [f"- {hm(r['s'])} · {r['app']} · {r['title']}" for r in S["windows"][:10] if r["s"] >= 60]
    else:
        L += ["_No focus log for this day (focus-logger was not running). Browser and Claude data only._"]
    L += ["", f"## Claude Code sessions ({len(S['claude_sessions'])})", ""]
    for c in S["claude_sessions"]:
        L.append(f"- {c['start']}–{c['end']} · **{c['title']}** · {c['prompts']} prompts · `{c['cwd']}`")
    L += ["", f"## Pages visited ({len(S['chrome_visits'])}, Chrome history, first visit time)", ""]
    for v in S["chrome_visits"][:200]:
        L.append(f"- {v['first']} · {v['title'][:90] or v['url'][:90]}")
    return "\n".join(L)


def box_md(day: date | None = None) -> str:
    """Compact text for the Today dashboard's Activity box."""
    day = day or date.today()
    try:
        ft = focus_totals(day)
    except Exception as e:      # never break the dashboard
        return f"_Activity log unreadable: {e}_"
    if not ft.get("logged"):
        return ("_No focus log yet today. Is the logger running? `systemctl --user status focus-logger`_\n\n"
                "_Say **log my day** to Claude at night for the full log._")
    dis = distraction_res()
    apps: dict[str, float] = defaultdict(float)
    tabs: dict[str, float] = defaultdict(float)
    lost = 0.0
    for (cls, title), s in ft["totals"].items():
        apps[app_name(cls)] += s
        t = clean_title(cls, title)
        if any(p.search(t) for p in dis):
            lost += s
        if cls in BROWSERS:
            tabs[t] += s
    top_apps = " · ".join(f"{a} {hm(s)}" for a, s in sorted(apps.items(), key=lambda x: -x[1])[:5] if s >= 60)
    L = [f"**{hm(ft['active_s'])} focused** · idle {hm(ft['idle_s'])} · distraction **{hm(lost)}**", "",
         top_apps or "_under a minute so far_", ""]
    for t, s in sorted(tabs.items(), key=lambda x: -x[1])[:5]:
        if s >= 60:
            warn = "⚠ " if any(p.search(t) for p in dis) else ""
            L.append(f"- {hm(s)} · {warn}{t[:70]}")
    L += ["", "_Say **log my day** to Claude at night: full log + ticks for what you finished._"]
    return "\n".join(L)


def main() -> None:
    args = sys.argv[1:]
    day = next((date.fromisoformat(a) for a in args if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), date.today())
    if "--json" in args:
        S = summarize(day)
        S["apps"] = [list(x) for x in S["apps"]]
        print(json.dumps(S, ensure_ascii=False, indent=1))
    elif "--box" in args:
        print(box_md(day))
    else:
        print(to_md(summarize(day)))


if __name__ == "__main__":
    main()
