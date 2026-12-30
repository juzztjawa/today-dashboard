#!/usr/bin/env python3
"""Add system design posts from the newsletters in Gmail to the system design reading queue.

The daily news brief (today --fetch-news) already reads Gmail and keeps every brief in
~/.local/share/today/news-archive/. This picks the system design posts out of those briefs:
every item in the "System design" box, plus Medium picks and other newsletters whose title or
teaser is about system design, architecture, scaling or how a real system works. Each new post
becomes a row at the end of the `## Queue` table in
Learning/System-Design/*engineering-blog-reading-list*.md, with "M ·" in front of the write-up.

That table is the one queue: the dashboard's Post of the day reads it, and so does the LevelUp
phone app. Rows already in the table (same link or same title) are never added twice, and ticks
and takeaways you write are never touched. Safe to run any number of times.

    python3 queue_mail.py          # add new posts
    python3 queue_mail.py --dry    # show what would be added
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

VAULT = Path(os.environ.get("TODAY_VAULT", "~/Documents/Obsidian Vault")).expanduser()
SYSDESIGN = VAULT / "Learning/System-Design"
DATA = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "today"

# A Medium or other-newsletter post counts when its TITLE hits one of these (teasers are too loose).
# Everything in the brief's "System design" box counts already.
TOPIC = re.compile(
    r"system design|distributed|scal(e|es|ing|able|ability)\b|million (users|notifications)|"
    r"\bkafka\b|\bredis\b|postgres|mysql|dynamodb|cassandra|database schema|pick a database|"
    r"\bsql\b|cach(e|es|ing)\b|microservice|load balanc|message queue|pub/?sub|event[- ]driven|"
    r"shard|replicat|consisten|consensus|\braft\b|rate limit|idempoten|back-?pressure|"
    r"api gateway|design(ing)? (an? )?apis?\b|apis? design|protocols|\bgrpc\b|websocket|\bcdn\b|"
    r"key-value|unique ids?|job scheduler|inference .*at scale|under the hood|"
    r"outage|postmortem|backend (engineer|developer|engineering)|trade-?offs",
    re.I)
# Promotional mail, news roundups and people stories that only look technical.
SKIP = re.compile(r"last call|% off|discount|\bsale\b|webinar|giveaway|black friday|frontend|"
                  r"\bcareer\b|salary|layoff|productivity|pentest|\b(his|her)\b|posted new|"
                  r"and more\s*$|rundown|techpresso|full course|monthly update", re.I)


def norm(title: str) -> str:
    """Comparable title: no '(#212)'-style issue tags, no punctuation, first 48 characters."""
    t = re.sub(r"\((?:#|sd\s*#|system design\s*#)[^)]*\)?", " ", title, flags=re.I)
    t = re.sub(r"\(system design newsle.*$", " ", t, flags=re.I)
    t = re.sub(r"[^a-z0-9 ]+", " ", t.lower())
    return re.sub(r"\s+", " ", t).strip()[:48]


def web_url(u: str) -> str:
    return "" if not u or "mail.google.com" in u else u


def briefs() -> list[tuple[str, dict]]:
    """(date, brief data) for every archived brief, oldest first, plus today's news.json."""
    out = []
    files = sorted((DATA / "news-archive").glob("*.json")) + [DATA / "news.json"]
    for f in files:
        try:
            rec = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        day = (rec.get("generated") or "")[:10]
        if rec.get("data"):
            out.append((day, rec["data"]))
    return out


def candidates() -> list[dict]:
    seen: dict[str, dict] = {}
    for day, data in briefs():
        for box in ("sysdesign", "medium", "letters"):
            for it in data.get(box) or []:
                title = (it.get("title") or "").strip()
                if not title or SKIP.search(title):
                    continue
                if box != "sysdesign" and not TOPIC.search(title):
                    continue
                key = norm(title)
                url = it.get("url") or ""
                if key in seen:
                    old = seen[key]
                    if not web_url(old["url"]) and web_url(url):
                        old["url"] = url  # a later brief found the real link
                    continue
                seen[key] = {"title": title, "url": url, "source": (it.get("source") or "").strip(),
                             "summary": (it.get("summary") or "").strip(), "day": day, "box": box}
    # a post seen under several titles shares its link: keep the first
    by_url: dict[str, dict] = {}
    out = []
    for c in seen.values():
        u = c["url"]
        if u and "medium.com/search" not in u:
            if u in by_url:
                continue
            by_url[u] = c
        out.append(c)
    return out


def cell(s: str) -> str:
    return re.sub(r"\s+", " ", s).replace("|", "\\|").strip()


def look_for(c: dict) -> str:
    s = re.sub(r"^teaser:\s*", "", c["summary"], flags=re.I)
    s = re.sub(r"\s*\d+ min read\.?\s*$", "", s)
    if len(s) > 220:
        s = s[:217].rsplit(" ", 1)[0] + "…"
    return cell(s)


def row(n: int, c: dict) -> str:
    title = cell(c["title"]).replace("[", "(").replace("]", ")")
    q = cell(c["title"]) if c["title"].rstrip().endswith("?") else ""
    day = datetime.strptime(c["day"], "%Y-%m-%d").strftime("%-d %b") if c["day"] else ""
    src = cell(c["source"]) or ("Medium" if c["box"] == "medium" else "newsletter")
    return (f"| {n} | [ ] | {q} | M · [{title}]({c['url']}) | {look_for(c)} | "
            f"From your inbox: {src}, {day} | |")


def main(argv: list[str]) -> int:
    files = sorted(SYSDESIGN.glob("*engineering-blog-reading-list*.md"))
    if not files:
        print("no *engineering-blog-reading-list*.md in", SYSDESIGN)
        return 1
    f = files[-1]
    lines = f.read_text().splitlines()
    try:
        q0 = next(i for i, l in enumerate(lines) if l.startswith("## Queue"))
    except StopIteration:
        print("no ## Queue section in", f.name)
        return 1
    rows = [i for i in range(q0 + 1, len(lines))
            if re.match(r"^\| \d+ \|", lines[i]) and not any(l.startswith("## ") for l in lines[q0 + 1:i])]
    if not rows:
        print("the Queue table has no numbered rows")
        return 1
    have_urls, have_titles = set(), set()
    for i in rows:
        for t, u in re.findall(r"\[([^\]]+)\]\(([^)\s]+)\)", lines[i]):
            have_urls.add(u)
            have_titles.add(norm(t))
    last_n = max(int(re.match(r"^\| (\d+) \|", lines[i]).group(1)) for i in rows)
    new = [c for c in candidates() if c["url"] not in have_urls and norm(c["title"]) not in have_titles]
    add = [row(last_n + k + 1, c) for k, c in enumerate(new)]
    for r in add:
        print(("would add " if "--dry" in argv else "added ") + r[:150])
    if add and "--dry" not in argv:
        at = rows[-1] + 1
        lines[at:at] = add
        f.write_text("\n".join(lines) + "\n")
    print(f"{len(add)} new post(s) from the inbox; queue now {last_n + len(add)} rows ({f.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
