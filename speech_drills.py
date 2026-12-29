"""Speaking drills for audio mode (F4): interview answers, client playbacks and client updates.

A drill = a card (question or scenario) → you answer out loud (recorded like speech practice) →
local Whisper transcript + delivery scores → g = the F4 Claude tab grades structure, coverage,
clarity, grammar and vocabulary and writes a better version into the note.

Kinds
  interview  behavioural / technical questions. Shape: STAR + what you learnt.
  client     a client explains what they want (the `brief`); you play back your understanding.
             This is the listening drill: with the voice on, you hear it instead of reading it.
  update     you explain a situation to a client. Shape: headline → situation → problem → approach → ask.

The card is copied into the recording's metadata, so the transcriber needs nothing from here.
"""
from __future__ import annotations

import json
import random
import shutil
import subprocess
from pathlib import Path

SHAPES = {
    "interview": ["Headline: answer the question in one sentence first",
                  "Situation: the project, your role, why it mattered (2 sentences max)",
                  "Task: what you were responsible for",
                  "Action: what YOU did, step by step, and why you chose it",
                  "Result: the outcome, with a number if you have one",
                  "Learning: what you'd do differently / what it taught you"],
    "explain": ["Headline: what it is in one plain sentence",
                "Why it exists: who uses it, what problem it solves",
                "How it works: 3 parts, in order, no jargon without a one-line definition",
                "One trade-off you chose and why",
                "Result or metric",
                "Check: 'does that make sense / want me to go deeper on any part?'"],
    "client": ["Headline: 'So what I'm hearing is…' in one sentence",
               "Their goal: why they want it",
               "Each requirement, in their words",
               "Constraints: dates, volumes, systems, budget",
               "Open questions you need answered before starting",
               "Next step and who owns it"],
    "update": ["Headline: the bottom line first, in one sentence",
               "Situation: what they need to know to follow you",
               "Problem: what went wrong or what's at stake, plainly",
               "Approach / options: what you'll do (or the choices, with trade-offs)",
               "Recommendation: which one and why",
               "Ask: what you need from them, by when"],
}

KIND_LABEL = {"interview": "Interview", "client": "Client · listen + play back", "update": "Client · explain"}

CARDS: list[dict] = [
    # ---------------------------------------------------------------- interview: behavioural
    {"id": "iv-blocker", "kind": "interview", "title": "A project blocker",
     "ask": "Tell me about a time a project you were working on hit a real blocker. What was it, and what did you do?"},
    {"id": "iv-debug", "kind": "interview", "title": "Hardest bug",
     "ask": "Walk me through the hardest bug or production issue you've debugged. How did you find the root cause?"},
    {"id": "iv-ambiguous", "kind": "interview", "title": "Unclear requirements",
     "ask": "Tell me about a time the requirements were vague or kept changing. How did you handle it?"},
    {"id": "iv-disagree", "kind": "interview", "title": "Disagreeing",
     "ask": "Describe a time you disagreed with a teammate, a lead or a client about a technical decision. What happened?"},
    {"id": "iv-failure", "kind": "interview", "title": "A failure",
     "ask": "Tell me about something that didn't go well, a mistake you made. What did you learn from it?"},
    {"id": "iv-deadline", "kind": "interview", "title": "Tight deadline",
     "ask": "Give me an example of delivering under a tight deadline. What did you cut, and how did you decide?"},
    {"id": "iv-quality", "kind": "interview", "title": "Model quality wasn't good enough",
     "ask": "Tell me about a time an ML or LLM system you built wasn't accurate enough. How did you measure it and improve it?"},
    {"id": "iv-customer", "kind": "interview", "title": "Working with a customer",
     "ask": "Tell me about a time you worked directly with a customer or stakeholder to figure out what they actually needed."},
    {"id": "iv-why-fde", "kind": "interview", "title": "Why this role",
     "ask": "Why do you want a forward deployed or customer-facing engineering role, and what makes you good at it?"},
    {"id": "iv-intro", "kind": "interview", "title": "Tell me about yourself",
     "ask": "Tell me about yourself. Keep it to about ninety seconds.",
     "cover": ["Now: role, what you build, one concrete thing you're proud of",
               "Before: education, how you got into AI / ML",
               "Proof: one result with a number",
               "Next: why this role, what you want to do",
               "Stop on time (about 90 seconds); no life story"]},
    # ---------------------------------------------------------------- interview: technical explain
    {"id": "ex-pipeline", "kind": "interview", "title": "Explain your pipeline", "shape": "explain",
     "ask": "Explain a document-extraction or LLM pipeline you've built, end to end, to someone who isn't an ML engineer."},
    {"id": "ex-rag", "kind": "interview", "title": "Explain RAG", "shape": "explain",
     "ask": "Explain retrieval-augmented generation to a product manager. When would you use it, and when wouldn't you?"},
    {"id": "ex-eval", "kind": "interview", "title": "How you evaluate", "shape": "explain",
     "ask": "How do you know an LLM-based system is working well? Explain how you'd evaluate one before shipping it."},
    {"id": "ex-design", "kind": "interview", "title": "Design on the spot", "shape": "explain",
     "ask": "A customer wants to process ten thousand scanned invoices a day and pull out vendor, total and due date. "
            "How would you design that? Talk me through it."},

    # ---------------------------------------------------------------- client: listen and play back
    {"id": "cl-invoices", "kind": "client", "title": "Invoice extraction kickoff",
     "speaker": "Mike, operations lead at a logistics company",
     "brief": "Okay so, uh, thanks for hopping on. So basically right now we've got, like, four people whose whole job "
              "is keying invoices into our ERP, and it's, y'know, it's slow and they make mistakes. We get maybe "
              "twelve hundred a day, mostly PDFs from email, but a good chunk are scans, some are pretty rough. What "
              "we're looking for is something that pulls out the vendor, invoice number, line items, totals, and "
              "drops it into NetSuite. Now, the line items are kinda the tricky part, 'cause every vendor does it "
              "differently. We don't need it to be perfect, but anything it's not sure about, somebody's gotta review "
              "it. And, uh, our fiscal year closes end of March, so we'd really like this running before then.",
     "points": ["about 1,200 invoices a day", "four people key them in by hand today: slow, error-prone",
                "mostly emailed PDFs, a good share are rough scans",
                "fields: vendor, invoice number, line items, totals", "output goes into NetSuite (their ERP)",
                "line items are the hard part: every vendor's layout differs",
                "low-confidence results must go to a human review step", "deadline: running before end of March"]},
    {"id": "cl-chatbot", "kind": "client", "title": "Support chatbot ask",
     "speaker": "Sarah, head of customer support at a SaaS company",
     "brief": "So the thing is, our support team's drowning. We're getting, I wanna say, three thousand tickets a "
              "week, and honestly like half of 'em are the same ten questions. Password resets, billing dates, how "
              "do I export my data, that kinda stuff. Leadership saw a demo of some AI chatbot and now they want one "
              "yesterday. My worry is, I don't want it making stuff up. If it tells a customer the wrong refund "
              "policy, that's on me. Our help center's got about two hundred articles, they're mostly up to date. "
              "And it's gotta hand off to a human, like, cleanly, with the conversation attached, in Zendesk. Can "
              "we get something in front of leadership in like six weeks?",
     "points": ["about 3,000 tickets a week", "roughly half are ~10 repeated questions (password, billing, export)",
                "leadership wants an AI chatbot, under pressure", "main fear: wrong answers (e.g. refund policy)",
                "source of truth: ~200 help-center articles, mostly current",
                "clean hand-off to a human in Zendesk with the conversation attached",
                "wants something to show leadership in ~6 weeks"]},
    {"id": "cl-dashboard", "kind": "client", "title": "Reporting that doesn't match",
     "speaker": "Dave, finance director at a retail chain",
     "brief": "Alright, so, here's our problem. We've got sales data coming from three places, the POS system in the "
              "stores, Shopify for online, and then wholesale, which is, uh, honestly it's spreadsheets. Every Monday "
              "my analyst spends the whole day stitching it together, and the numbers never quite match what the "
              "store managers report. I want one dashboard I can trust, updated daily, by store and by channel. "
              "We're on Google Cloud already, so I'd rather not bring in another vendor. And look, I'm not technical, "
              "so whatever you build, my team's gotta be able to maintain it without calling you every week.",
     "points": ["three sources: store POS, Shopify (online), wholesale spreadsheets",
                "an analyst spends every Monday stitching data together",
                "numbers don't match store managers' reports",
                "wants one trusted dashboard, updated daily, by store and by channel",
                "already on Google Cloud; prefers no new vendor",
                "his team must maintain it without the vendor; he isn't technical"]},
    {"id": "cl-migration", "kind": "client", "title": "Moving off a legacy model",
     "speaker": "Priya, engineering manager at an insurance company",
     "brief": "So, quick background. We've got a claims-classification model that a contractor built, gosh, three "
              "years ago? It's a scikit-learn thing running on a single EC2 box, nobody really owns it, and accuracy's "
              "been sliding. Last quarter it was down to like seventy-eight percent from ninety. We're kinda "
              "wondering whether an LLM could do this better, but compliance is gonna ask how it makes decisions, "
              "and we can't send claim data outside our AWS account. Budget-wise we're not huge. What I need from "
              "you is basically a recommendation: fix the old model, or replace it, and what that'd take.",
     "points": ["claims-classification model built by a contractor ~3 years ago",
                "scikit-learn on a single EC2 box, no owner", "accuracy fell from ~90% to ~78% last quarter",
                "considering an LLM instead", "compliance needs explainability",
                "claim data can't leave their AWS account", "small budget",
                "what she wants: a recommendation (fix vs replace) and what each takes"]},
    {"id": "cl-scope", "kind": "client", "title": "Scope creep on a call",
     "speaker": "Tom, product owner at a healthcare startup",
     "brief": "Hey, so, couple things. The summarization feature you guys shipped, the doctors love it, so, nice work. "
              "But now they're asking, can it also pull out the medications and dosages and, like, flag interactions? "
              "And I kinda told them yes, which, sorry. Also, the hospital we're piloting with needs everything to "
              "stay HIPAA compliant, so whatever we add has to go through the same review. Oh, and the pilot review "
              "meeting got moved up two weeks, to the fifteenth. Can we at least show the medication part by then?",
     "points": ["doctors like the shipped summarization feature",
                "new ask: extract medications + dosages and flag drug interactions",
                "Tom already promised it to the doctors", "must stay HIPAA compliant; same review process",
                "pilot review moved up two weeks, to the 15th",
                "asks: can the medication extraction be shown by then (interactions not promised)"]},

    # ---------------------------------------------------------------- client: explain an update
    {"id": "up-delay", "kind": "update", "title": "We'll miss the date",
     "ask": "Your extraction pipeline will be three days late: the client's sample documents turned out to be "
            "rotated, low-resolution scans, and accuracy on them is 70%, not the 95% you saw on clean PDFs. Explain "
            "this to the client's project manager and propose what happens next."},
    {"id": "up-tradeoff", "kind": "update", "title": "Accuracy vs cost",
     "ask": "The client wants higher accuracy. Switching to a larger model raises accuracy from 91% to 96% but "
            "triples the cost per document and doubles latency. Explain the trade-off to the client and recommend "
            "an option."},
    {"id": "up-bug", "kind": "update", "title": "A bug reached production",
     "ask": "Yesterday a bug in your pipeline sent 40 invoices to the client's ERP with the wrong totals. It's fixed "
            "now and the 40 are corrected. Explain what happened, what you did, and what changes so it doesn't "
            "happen again."},
    {"id": "up-no", "kind": "update", "title": "Saying no (for now)",
     "ask": "The client asks to add a new document type, purchase orders, this sprint. Doing it now would push the "
            "invoice launch by two weeks. Explain why you recommend launching invoices first and doing purchase "
            "orders next."},
    {"id": "up-understanding", "kind": "update", "title": "Our understanding",
     "ask": "After a requirements call, send-off at the end of the meeting: summarise back to the client your "
            "understanding of what they want built, what's in and out of scope for phase one, and what you need "
            "from them this week. (Use a project you know, or the invoice-extraction scenario.)"},
]

for c in CARDS:
    c.setdefault("cover", SHAPES[c.get("shape", c["kind"])])
    if c["kind"] == "client":
        c.setdefault("ask", f"{c['speaker']} just explained what they need. Play back your understanding: "
                            "headline, their goal, each requirement, constraints, your open questions, next step.")
    c.setdefault("seconds", 90 if c["kind"] != "interview" else 120)

KINDS = ["all", "interview", "client", "update"]


def by_id(cid: str) -> dict | None:
    return next((c for c in CARDS if c["id"] == cid), None)


def counts(log: Path) -> dict[str, int]:
    """How many times each card was attempted (from practice-scores.jsonl)."""
    n: dict[str, int] = {}
    try:
        for line in log.read_text().splitlines():
            d = json.loads(line).get("drill")
            if d:
                n[d] = n.get(d, 0) + 1
    except (OSError, ValueError):
        pass
    return n


def deal(kind: str, log: Path, skip: str | None = None) -> dict:
    """A card of this kind ('all' = any), least practised first, random among ties."""
    pool = [c for c in CARDS if (kind == "all" or c["kind"] == kind) and c["id"] != skip] or CARDS
    n = counts(log)
    low = min(n.get(c["id"], 0) for c in pool)
    return dict(random.choice([c for c in pool if n.get(c["id"], 0) == low]))


# ---------------------------------------------------------------- voice (optional, off by default)
# The listening part needs natural North American voices. edge-tts (Microsoft's free online neural voices)
# sends the card's text to Microsoft, so it is OFF until he turns it on: echo edge > VOICE_SETTING.
VOICE_SETTING = Path.home() / ".local/share/today/speech-voice"
VOICES = ["en-US-AndrewNeural", "en-US-AvaNeural", "en-US-BrianNeural", "en-US-EmmaNeural",
          "en-CA-LiamNeural", "en-CA-ClaraNeural"]
CACHE = Path.home() / ".cache/today/drill-voice"


def voice_on() -> bool:
    try:
        return VOICE_SETTING.read_text().strip() == "edge"
    except OSError:
        return False


def say(card: dict) -> subprocess.Popen | None:
    """Speak the card (the client's brief, else the question) in a US / Canadian voice; returns the player."""
    if not voice_on():
        return None
    text = card.get("brief") or card["ask"]
    voice = VOICES[sum(map(ord, card["id"])) % len(VOICES)]   # same card, same voice
    CACHE.mkdir(parents=True, exist_ok=True)
    mp3 = CACHE / f"{card['id']}-{voice}.mp3"
    player = shutil.which("mpv") or shutil.which("ffplay")
    if not player:
        raise RuntimeError("no mpv / ffplay to play the voice")
    if not mp3.exists():
        r = subprocess.run(["uvx", "--quiet", "edge-tts", "--voice", voice, "--text", text,
                            "--write-media", str(mp3)], capture_output=True, text=True, timeout=90)
        if r.returncode or not mp3.exists():
            mp3.unlink(missing_ok=True)
            raise RuntimeError(f"edge-tts failed: {(r.stderr or r.stdout).strip()[-200:]}")
    args = [player, "--no-video", "--really-quiet", str(mp3)] if player.endswith("mpv") else \
        [player, "-nodisp", "-autoexit", "-loglevel", "quiet", str(mp3)]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
