#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=1.0"]
# ///
"""Bank statement importer for F5 Finance mode.

Flow:  import (parse a decrypted statement's text) → auto-tag known merchants → quiz the rest
       (one question per payee, not per row) → commit tagged rows into the vault note's ## Ledger.

Files (outside the vault, private: raw statements and payee ids stay here):
  ~/jawahar/finance/statements/   decrypted PDFs + pdftotext -layout output (*.txt)
  ~/jawahar/finance/staging.json  every parsed row: id, bank, date, amount, in/out, payee, category, status
  ~/jawahar/finance/rules.json    payee key → category (+ note); learnt from quiz answers, reused next month

Commands:
  fin_import.py import FILE.txt [--bank sbi|icici]   parse, dedupe (by id), auto-tag
  fin_import.py check FILE.txt                       parsed totals vs the statement's own summary
  fin_import.py quiz [N]                             next N untagged payee groups, numbered, with context
  fin_import.py answer KEY[#YYYY-MM-DD]=Category[:note] …         tag a group (KEY = payee key shown by quiz) and remember it
  fin_import.py status                               counts by status / category
  fin_import.py commit                               write tagged rows to the vault ledger (skips ones already there)
  fin_import.py suggest                              monthly averages per category → suggested budget caps

Category "Transfer" = money between his own accounts: never written to the ledger.
Category "Skip" = ignore the row (reversal, test payment …).
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

import personal_config as pc   # personal/profile.json: self_names, salary_payers

HOME = Path.home() / "jawahar/finance"
STAGING = HOME / "staging.json"
RULES = HOME / "rules.json"
SMALL = 200            # unknown payees below this go to Misc without a question
NOT_LEDGER = {"Transfer", "Skip"}

# Built-in merchant rules: substring of the lower-cased description/payee → category.
MERCHANTS = [
    (("swiggy", "zomato", "zepto", "blinkit", "bigbasket", "instamart", "dunzo", "eatsure", "dominos",
      "mcdonald", "kfc", "starbucks", "burger"), "Food"),
    (("uber", "rapido", "olacabs", "ola cabs", "irctc", "redbus", "cumta", "chennai metro", "cmrl", "metro rail",
      "namma yatri", "fastag", "petrol", "fuel", "hpcl", "bpcl", "indian oil", "makemytrip", "goibibo",
      "indigo", "air india", "akasa"), "Travel"),
    (("amazon", "flipkart", "myntra", "ajio", "meesho", "nykaa", "decathlon", "croma", "reliance digital"), "Shopping"),
    (("netflix", "spotify", "youtube", "google play", "apple.com", "apple services", "anthropic", "claude.ai",
      "openai", "chatgpt", "hotstar", "jiohotstar", "prime video", "microsoft", "github"), "Subscriptions"),
    (("airtel", "jio", "vodafone", "vi prepaid", "bsnl", "act fibernet", "tneb", "tangedco", "electricity",
      "bescom", "broadband"), "Bills"),
    (("steam", "playstation", "epic games", "xbox", "nintendo", "riot", "valve"), "Games"),
    (("groww", "zerodha", "iccl", "mutualf", "mutual fund", "kuvera", "coin by"), "Savings"),
    (("playstore", "googlep", "google play"), "Subscriptions"),
    (("atm cash",), "Cash"),
    (("apollo", "pharmacy", "medplus", "netmeds", "1mg", "pharmeasy", "hospital", "clinic", "cult.fit", "cultfit"),
     "Health"),
]


# ---------------------------------------------------------------- helpers
def amt(s: str) -> float:
    return float(s.replace(",", ""))


def load(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def save(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(p)


def row_id(bank: str, d: str, amount: float, direction: str, ref: str, desc: str) -> str:
    return hashlib.sha1(f"{bank}|{d}|{amount:.2f}|{direction}|{ref or desc}".encode()).hexdigest()[:12]


# ---------------------------------------------------------------- SBI (pdftotext -layout of the e-mailed statement)
SBI_DATE = re.compile(r"^\s*(\d{2}/\d{2}/\d{4})\s+(\d{2}/\d{2}/\d{4})\s+(.*)$")
SBI_TAIL = re.compile(r"\s+(\S+)\s+(-|[\d,]+\.\d{2})\s+(-|[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*$")
SBI_NOISE = re.compile(r"^\s*(\d{10,}\s+AT\s+\d+|JAFFERKHANPET|Page no\.|Balance\s*$)", re.I)
SBI_TYPE = re.compile(r"^\s*(WDL|DEP|CEMTEX|CSH|ATM|POS|NEFT|IMPS|RTGS|INT|CHQ|TFR)\b[A-Z ]*$")


def parse_sbi(text: str) -> list[dict]:
    lines = text.splitlines()
    rows: list[dict] = []
    cur = None
    for ln in lines:
        if "Statement Summary" in ln:
            break
        m = SBI_DATE.match(ln)
        if m:
            t = SBI_TAIL.search(m.group(3))
            if not t:
                cur = None
                continue
            desc = m.group(3)[:t.start()].strip()
            ref, dr, cr, bal = t.groups()
            out = dr != "-"
            cur = {"bank": "SBI", "date": datetime.strptime(m.group(1), "%d/%m/%Y").date().isoformat(),
                   "amount": amt(dr if out else cr), "dir": "out" if out else "in",
                   "balance": amt(bal), "ref": "" if ref == "-" else ref, "parts": [desc]}
            rows.append(cur)
            continue
        if cur is None or not ln.strip() or SBI_NOISE.match(ln) or SBI_TYPE.match(ln):
            continue
        if len(ln) - len(ln.lstrip()) < 20:     # header / summary text, not a wrapped description
            continue
        cur["parts"].append(ln.strip())
    for r in rows:
        r["desc"] = "".join(r.pop("parts"))      # pdftotext wraps mid-word: join without spaces
    return rows


def check_sbi(text: str, rows: list[dict]) -> str:
    m = re.search(r"([\d,]+\.\d{2})CR\s+(\d+)\s+(\d+)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})CR", text)
    dr = sum(r["amount"] for r in rows if r["dir"] == "out")
    cr = sum(r["amount"] for r in rows if r["dir"] == "in")
    nd, nc = sum(r["dir"] == "out" for r in rows), sum(r["dir"] == "in" for r in rows)
    got = f"parsed: {nd} debits ₹{dr:,.2f} · {nc} credits ₹{cr:,.2f}"
    if not m:
        return got + " (no summary found to compare)"
    exp = (int(m.group(2)), int(m.group(3)), amt(m.group(4)), amt(m.group(5)))
    ok = (nd, nc, round(dr, 2), round(cr, 2)) == exp
    return got + f"\nstatement: {exp[0]} debits ₹{exp[2]:,.2f} · {exp[1]} credits ₹{exp[3]:,.2f}\n" + \
        ("MATCH" if ok else "MISMATCH")


# ---------------------------------------------------------------- ICICI savings (pdftotext -layout of the e-mailed statement)
# One row = a date line (date, a middle slice of the particulars, amount, balance) with particulars wrapped
# ABOVE it (starting "UPI/…", "NFS/…") and BELOW it. Deposit vs withdrawal comes from the balance change.
IC_DATE = re.compile(r"^(\d{2}-\d{2}-\d{4})\s+(.*?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*$")
IC_BF = re.compile(r"^\d{2}-\d{2}-\d{4}\s+B/F\s+([\d,]+\.\d{2})")
IC_START = re.compile(r"^(UPI/|NFS/|MMT/|BIL/|NEFT|IMPS|ACH/|NACH|INF/|ATM|VPS/|IPS/|TOP/|EBA/|RTGS|CMS|VAT/|MAT/|POS)")
IC_NOISE = re.compile(r"^(Page \d+ of \d+|DATE\s+MODE|Statement of Transactions|ACCOUNT|TOTAL\b|Account Number|"
                      r"MR\.|Your Base Branch|Did you know)", re.I)


def parse_icici(text: str) -> list[dict]:
    rows: list[dict] = []
    lead: list[str] = []      # particulars seen above the next date line
    prev_bal = None
    cur = None
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("TOTAL") and rows:
            break
        m = IC_BF.match(s)
        if m:
            prev_bal = amt(m.group(1))
            continue
        m = IC_DATE.match(s)
        if m and prev_bal is not None:
            d, mid, a, bal = m.group(1), m.group(2), amt(m.group(3)), amt(m.group(4))
            direction = "in" if bal > prev_bal else "out"
            if abs(abs(bal - prev_bal) - a) > 0.011:
                print(f"  warn: {d} amount {a} vs balance change {bal - prev_bal:.2f}", file=sys.stderr)
            prev_bal = bal
            mid = re.sub(r"^(CMS TRANSACTION|NFS/CASH WDL|UPI)\s+", "", mid)
            cur = {"bank": "ICICI", "date": datetime.strptime(d, "%d-%m-%Y").date().isoformat(), "amount": a,
                   "dir": direction, "balance": bal, "ref": "", "parts": [*lead, mid]}
            ref = re.search(r"/(\d{9,})/", mid) or re.search(r"(CMS\d+)", mid)
            cur["ref"] = ref.group(1) if ref else ""
            rows.append(cur)
            lead = []
            continue
        if not s or IC_NOISE.match(s) or prev_bal is None:
            continue
        if IC_START.match(s) or lead:
            lead.append(s)
        elif cur is not None:
            cur["parts"].append(s)
    for r in rows:
        r["desc"] = "".join(r.pop("parts"))
    return rows


def check_icici(text: str, rows: list[dict]) -> str:
    ms = list(re.finditer(r"TOTAL\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*$", text, re.M))
    m = ms[-1] if ms else None   # the last TOTAL is the transactions table's (the first is the account summary)
    dep = sum(r["amount"] for r in rows if r["dir"] == "in")
    wd = sum(r["amount"] for r in rows if r["dir"] == "out")
    got = f"parsed: {sum(r['dir'] == 'in' for r in rows)} deposits ₹{dep:,.2f} · {sum(r['dir'] == 'out' for r in rows)} withdrawals ₹{wd:,.2f}"
    if not m:
        return got + " (no TOTAL line to compare)"
    exp = (amt(m.group(1)), amt(m.group(2)))
    return got + f"\nstatement: deposits ₹{exp[0]:,.2f} · withdrawals ₹{exp[1]:,.2f}\n" + \
        ("MATCH" if (round(dep, 2), round(wd, 2)) == exp else "MISMATCH")


# ---------------------------------------------------------------- payee + auto-tagging
def payee(desc: str) -> tuple[str, str]:
    """(key, display name). UPI: key = the VPA (stable), name = the name field. Else the cleaned description."""
    d = desc.strip()
    m = re.match(r"UPI/(?:DR|CR|ONRF|REV)/\d+/([^/]*)/([^/]*)/([^/]*)/", d + "/")
    if m:
        name, _bank, vpa = m.groups()
        key = vpa.lower() if "@" in vpa or "." in vpa or vpa else name.lower()
        return (key or name.lower()), name.strip()
    m = re.match(r"UPI/([^/]+)/(XX[^/]*)/", d)       # ICICI: UPI/<name>/<masked vpa>/<note>/<bank>…
    if m:
        name = m.group(1).strip()
        return name.lower(), name
    if d.startswith("NFS/CASH") or "CASH WDL" in d:
        return "atm cash", "ATM cash"
    m = re.search(r"CMS/\s*CMS\d+/(.+)", d)
    if m:
        return m.group(1).strip().lower(), m.group(1).strip()
    if ":Int.Pd:" in d:
        return "interest credit", "Interest"
    m = re.match(r"(NEFT|IMPS|RTGS)[*/-]?(?:[A-Z0-9]+[*/-])?(.+)", d)
    if m:
        name = re.split(r"[*/]", m.group(2))[0].strip()
        return name.lower(), name
    clean = re.sub(r"\d{6,}", "", d).strip(" /-*")
    return clean.lower()[:40], clean[:40]


def is_self(r: dict) -> bool:
    s = (r["desc"] + " " + r.get("name", "")).lower()
    pats = pc.get("self_names", [])   # personal/profile.json: how the bank prints your own name
    return bool(pats) and bool(re.search("|".join(pats), s))


def auto_tag(r: dict, rules: dict) -> tuple[str, str, str] | None:
    """(category, note, why) or None when it needs a question."""
    if r["key"] in rules:
        c = rules[r["key"]]
        return c["category"], c.get("note", r["name"]), "rule"
    if is_self(r):
        return "Transfer", "own account", "self"
    s = (r["desc"] + " " + r["key"]).lower()
    if r["dir"] == "in":
        for payer, note in pc.get("salary_payers", {}).items():   # personal/profile.json
            if payer.lower() in s:
                return "Salary", note, "salary"
        if "interest" in s:
            return "Other", "interest", "interest"
        if "refu" in s.split("/")[-1] or "/rev/" in s:
            return "Refund", r["name"], "refund"
        return None
    for words, cat in MERCHANTS:
        if any(w in s for w in words):
            return cat, r["name"], "merchant"
    if r["dir"] == "out" and r["amount"] < SMALL:
        return "Misc", r["name"], "small"
    return None


# ---------------------------------------------------------------- commands
def cmd_import(path: Path, bank: str) -> None:
    text = path.read_text()
    rows = {"sbi": parse_sbi, "icici": parse_icici}[bank](text)
    print((check_sbi if bank == "sbi" else check_icici)(text, rows))
    st = load(STAGING, {"rows": {}})
    rules = load(RULES, {})
    new = 0
    for r in rows:
        r["key"], r["name"] = payee(r["desc"])
        r["id"] = row_id(r["bank"], r["date"], r["amount"], r["dir"], r["ref"], r["desc"])
        if r["id"] in st["rows"]:
            continue
        tag = auto_tag(r, rules)
        r["category"], r["note"], r["why"] = tag if tag else ("", "", "")
        r["status"] = "tagged" if tag else "open"
        st["rows"][r["id"]] = r
        new += 1
    save(STAGING, st)
    print(f"{new} new rows staged ({len(rows) - new} already there)")
    cmd_status()


def groups(st: dict) -> list[dict]:
    g: dict[str, dict] = {}
    for r in st["rows"].values():
        if r["status"] != "open":
            continue
        k = f"{r['dir']}:{r['key']}"
        e = g.setdefault(k, {"key": k, "name": r["name"], "dir": r["dir"], "rows": []})
        e["rows"].append(r)
    return sorted(g.values(), key=lambda e: -sum(x["amount"] for x in e["rows"]))


def neighbours(st: dict, r: dict) -> str:
    """The rows just before / after it on the same account (memory cue)."""
    same = sorted((x for x in st["rows"].values() if x["bank"] == r["bank"]), key=lambda x: (x["date"], x["balance"]))
    i = next(i for i, x in enumerate(same) if x["id"] == r["id"])
    near = [same[j] for j in (i - 1, i + 1) if 0 <= j < len(same)]
    return "; ".join(f"{x['date'][5:]} {'+' if x['dir'] == 'in' else '-'}₹{x['amount']:,.0f} {x['name'] or x['desc'][:20]}"
                     + (f" [{x['category']}]" if x["category"] else "") for x in near)


def cmd_quiz(n: int) -> None:
    st = load(STAGING, {"rows": {}})
    gs = groups(st)
    if not gs:
        print("Nothing open: every row is tagged. Next: commit.")
        return
    print(f"{len(gs)} payee groups still open ({sum(len(g['rows']) for g in gs)} rows). Next {min(n, len(gs))}:\n")
    for g in gs[:n]:
        rs = sorted(g["rows"], key=lambda x: x["date"])
        tot = sum(x["amount"] for x in rs)
        print(f"[{g['key']}]  {'IN from' if g['dir'] == 'in' else 'OUT to'} {g['name'] or '?'}  ·  "
              f"{len(rs)}× · total ₹{tot:,.0f}")
        for x in rs[:4]:
            wd = date.fromisoformat(x["date"]).strftime("%a %d %b")
            print(f"    {wd}  ₹{x['amount']:,.2f}  ({x['bank']})  {x['desc'][:70]}")
            print(f"        around it: {neighbours(st, x)}")
        if len(rs) > 4:
            print(f"    … and {len(rs) - 4} more")
        print()


def cmd_answer(args: list[str]) -> None:
    st = load(STAGING, {"rows": {}})
    rules = load(RULES, {})
    for a in args:
        k, _, v = a.partition("=")
        cat, _, note = v.partition(":")
        if not k or not cat:
            print(f"skip '{a}': use KEY=Category[:note]")
            continue
        k, _, day = k.partition("#")        # KEY#YYYY-MM-DD = just that day's rows, no rule saved
        d, _, key = k.partition(":") if k.startswith(("in:", "out:")) else ("", "", k)
        hit = [r for r in st["rows"].values() if r["key"] == key and (not d or r["dir"] == d)
               and (not day or r["date"] == day)]
        if not hit:
            print(f"no rows for '{k}'")
            continue
        for r in hit:
            r["category"], r["note"], r["status"], r["why"] = cat, note or r["name"], "tagged", "answer"
            if r.get("committed"):
                r["committed"] = False   # re-tag of an already committed row: commit rewrites nothing, warn
                print(f"  note: {r['date']} ₹{r['amount']} was already in the ledger; fix that row by hand")
        if not day:
            rules[key] = {"category": cat, **({"note": note} if note else {})}
        print(f"{k}{'#' + day if day else ''}: {len(hit)} rows → {cat}" + (f" ({note})" if note else ""))
    save(STAGING, st)
    save(RULES, rules)


def cmd_status() -> None:
    st = load(STAGING, {"rows": {}})
    rows = list(st["rows"].values())
    by = defaultdict(lambda: [0, 0.0])
    for r in rows:
        k = f"{r['status']:<9} {r['category'] or '-':<14} {r['dir']}"
        by[k][0] += 1
        by[k][1] += r["amount"]
    for k in sorted(by):
        print(f"  {k:<32} {by[k][0]:>4} rows  ₹{by[k][1]:>12,.2f}")
    print(f"  open groups: {len(groups(st))}")


def cmd_commit() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import today_finance as fin
    st = load(STAGING, {"rows": {}})
    todo = sorted((r for r in st["rows"].values() if r["status"] == "tagged" and not r.get("committed")
                   and r["category"] not in NOT_LEDGER), key=lambda r: r["date"])
    book = fin.Book(fin.fin_file())
    n = 0
    for r in todo:
        book.add_txn(fin.Txn(-1, date.fromisoformat(r["date"]), r["dir"] == "in", r["amount"], r["category"],
                             f"{r['note']} · {r['bank']}"))
        r["committed"] = True
        n += 1
    for r in st["rows"].values():
        if r["status"] == "tagged" and r["category"] in NOT_LEDGER:
            r["committed"] = True
    save(STAGING, st)
    print(f"{n} rows written to {book.path.name}; {sum(r['status'] == 'open' for r in st['rows'].values())} still open")


def cmd_suggest() -> None:
    st = load(STAGING, {"rows": {}})
    rows = [r for r in st["rows"].values() if r["status"] == "tagged" and r["category"] not in NOT_LEDGER]
    months = sorted({r["date"][:7] for r in rows})
    if not months:
        print("nothing tagged yet")
        return
    by = defaultdict(lambda: defaultdict(float))
    for r in rows:
        if r["dir"] == "out":
            by[r["category"]][r["date"][:7]] += r["amount"]
    print("category       " + "  ".join(f"{m:>9}" for m in months) + "    average  suggested cap (avg + 10 %, rounded)")
    for c in sorted(by, key=lambda c: -sum(by[c].values())):
        vals = [by[c].get(m, 0.0) for m in months]
        avg = sum(vals) / len(months)
        cap = int(round(avg * 1.1 / 500 + 0.499) * 500) if avg else 0
        print(f"{c:<14} " + "  ".join(f"{v:>9,.0f}" for v in vals) + f"  {avg:>9,.0f}  {cap:>9,}")
    inc = defaultdict(float)
    for r in rows:
        if r["dir"] == "in":
            inc[r["date"][:7]] += r["amount"]
    print("income         " + "  ".join(f"{inc.get(m, 0):>9,.0f}" for m in months))


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "import":
        bank = rest[rest.index("--bank") + 1] if "--bank" in rest else ("sbi" if "sbi" in rest[0].lower() else "icici")
        cmd_import(Path(rest[0]).expanduser(), bank)
    elif cmd == "check":
        p = Path(rest[0]).expanduser()
        t = p.read_text()
        print(check_sbi(t, parse_sbi(t)) if "sbi" in p.name.lower() else check_icici(t, parse_icici(t)))
    elif cmd == "quiz":
        cmd_quiz(int(rest[0]) if rest else 10)
    elif cmd == "answer":
        cmd_answer(rest)
    elif cmd == "status":
        cmd_status()
    elif cmd == "commit":
        cmd_commit()
    elif cmd == "suggest":
        cmd_suggest()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
