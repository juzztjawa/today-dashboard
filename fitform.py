#!/usr/bin/env python3
"""Fit Cam bridge: phone pose data <-> the fitness dashboard. Pure Python, no numpy, no MediaPipe.

The phone app (the separate fitcam project) runs ML Kit pose detection on the camera stream itself and
writes one small file per set into the Syncthing folder:

  jawa-cloud/fitness/plan.json                       laptop -> phone: the next two weeks of the plan
  jawa-cloud/fitness/inbox/<date>/<ex>_s<n>_<hhmmss>.json.gz    phone -> laptop: landmarks of one set
  jawa-cloud/fitness/inbox/<date>/<same stem>_a.jpg / _b.jpg    0-2 tiny frames (turn point of rep 1 / last rep)
  jawa-cloud/fitness/feedback/<date>.json            laptop -> phone: the analysis, shown in the app
  jawa-cloud/fitness/inbox/<date>/ticks.json         phone -> laptop: taps on the phone (sets ticked, reps,
                                                     feel, easier/skip, notes, warm-up / cool-down ticks)

plan.json (v2) carries the whole day for the phone: every exercise and move in order, with its how-to
(steps, mistakes, easier / harder, links), what is logged so far, and `applied`: per day, the id of the last
phone tick the laptop has applied. ticks.json is an append-only list of ops written only by the phone; the
laptop applies the ones newer than its ledger (form/ticks-applied.json) through FitStore, so a tick on the
phone and one on the laptop end up in the same fitness.json. Last write wins.

The laptop analyses each set (reps, tempo, range of motion, slowdown, exercise-specific form checks), logs
the set into fitness.json through FitStore, and keeps a small permanent summary in
~/.local/share/today/form/<date>.json. Raw landmark files, frames and feedback older than RETAIN_DAYS are
deleted from the sync folder (Syncthing removes them from the phone too).

  fitform.py sync            export the plan, analyse new sets, clean old data (what the dashboard runs)
  fitform.py show [DATE]     print the analysis of a day (default today), for the Coach
  fitform.py redo [DATE]     re-analyse a day's sets that are still in the inbox (doesn't re-log)
  fitform.py frames [DATE]   list the frame files of a day (paths, for looking at them)
"""
from __future__ import annotations

import gzip
import json
import math
import os
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import today_fitness as fit  # noqa: E402

SYNC = Path(os.environ.get("FITCAM_SYNC") or Path.home() / "jawahar" / "jawa-cloud" / "fitness")
FORM = Path(os.environ.get("FITCAM_FORM") or Path.home() / ".local" / "share" / "today" / "form")
DATA = Path(os.environ.get("FITLOG_DATA") or Path.home() / ".local" / "share" / "today" / "fitness.json")
RETAIN_DAYS = 30
PLAN_DAYS_BACK, PLAN_DAYS_AHEAD = 2, 13
MIN_CONF = 0.5
BAND = 0.05      # a phase starts/ends within 5% of the range from its end point

# ---------------------------------------------------------------- per-exercise analysis spec
# sig: what moves in a rep.
#   ("angle", a, b, c, side)  joint angle at b (pixel space); side: auto = the side with the larger range
#                             (two-arm moves seen from the side), min/max/mean = both sides combined,
#                             each = one arm at a time: reps found on each side separately and added up
#   ("heel",)                 heel lifted above the toes, in shin lengths (calf raise)
#   ("shoulder_up",)          shoulders above the wrists, in upper-arm lengths (scapular push-up)
#   ("line",)                 hold: shoulder-hip-ankle straightness (side plank)
# away: what moving away from the start position is: "ecc" (lowering, e.g. squat down) or "con" (lifting).
# view: the camera position the phone asks for. checks: extra form checks, see CHECKS.
_E = lambda sig, away, view, checks=(), minr=25.0: dict(sig=sig, away=away, view=view, checks=list(checks),
                                                        minr=minr)
ELBOW, KNEE, HIP = ("shoulder", "elbow", "wrist"), ("hip", "knee", "ankle"), ("shoulder", "hip", "knee")
SPEC = {
    "pushup": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["body_line", "head_line", "depth_elbow"]),
    "incline_pushup": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["body_line", "head_line", "depth_elbow"]),
    "floor_press": _E(("angle", *ELBOW, "auto"), "ecc", "side"),
    "cg_floor_press": _E(("angle", *ELBOW, "auto"), "ecc", "side"),
    "lying_triceps": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["upper_arm_still"]),
    "row": _E(("angle", *ELBOW, "each"), "con", "side", ["torso_still"]),
    "bent_row": _E(("angle", *ELBOW, "auto"), "con", "side", ["torso_still", "head_line"]),
    "curl": _E(("angle", *ELBOW, "min"), "con", "side", ["elbow_drift", "torso_swing"]),
    "hammer_curl": _E(("angle", *ELBOW, "min"), "con", "side", ["elbow_drift", "torso_swing"]),
    "lateral_raise": _E(("angle", "hip", "shoulder", "elbow", "mean"), "con", "front",
                        ["raise_height", "shrug", "symmetry", "torso_swing"]),
    "goblet_squat": _E(("angle", *KNEE, "auto"), "ecc", "side", ["squat_depth", "torso_lean", "heel_lift",
                                                                  "knees_in"]),
    "slow_squat": _E(("angle", *KNEE, "auto"), "ecc", "side", ["squat_depth", "torso_lean", "heel_lift",
                                                                "knees_in"]),
    "reverse_lunge": _E(("angle", *KNEE, "min"), "ecc", "side", ["squat_depth", "torso_lean"]),
    "split_squat": _E(("angle", *KNEE, "min"), "ecc", "side", ["squat_depth", "torso_lean"]),
    "rdl": _E(("angle", *HIP, "auto"), "ecc", "side", ["hinge_depth", "knee_soft", "head_line"]),
    "sl_rdl": _E(("angle", *HIP, "min"), "ecc", "side", ["hinge_depth", "head_line"]),
    "glute_bridge": _E(("angle", *HIP, "auto"), "con", "side", ["hip_lockout"], minr=15),
    "ham_walkout": _E(("angle", *KNEE, "auto"), "ecc", "side", [], minr=20),
    "calf_raise": _E(("heel",), "con", "side", [], minr=0.08),
    "dead_bug": _E(("angle", *HIP, "max"), "con", "side", [], minr=20),
    "bird_dog": _E(("angle", *HIP, "max"), "con", "side", ["torso_still"], minr=20),
    "snow_angel": _E(("angle", "hip", "shoulder", "elbow", "max"), "con", "front", [], minr=30),
    "scap_pushup": _E(("shoulder_up",), "con", "side", ["body_line"], minr=0.06),
    "side_plank": _E(("line",), "hold", "front", []),
    # plan v2 (2026-12-13): same signals as their closest v1 relatives
    "pike_pushup": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["head_line"]),
    "decline_pushup": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["body_line", "head_line", "depth_elbow"]),
    "cg_pushup": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["body_line", "head_line", "depth_elbow"]),
    "chest_row": _E(("angle", *ELBOW, "auto"), "con", "side", ["head_line"]),
    "seated_press": _E(("angle", *ELBOW, "mean"), "con", "front", ["shrug", "symmetry"]),
    "incline_curl": _E(("angle", *ELBOW, "min"), "con", "side", ["elbow_drift"]),
    "band_curl": _E(("angle", *ELBOW, "min"), "con", "side", ["elbow_drift", "torso_swing"]),
    "oh_triceps": _E(("angle", *ELBOW, "auto"), "ecc", "side", ["upper_arm_still"]),
    "band_pushdown": _E(("angle", *ELBOW, "auto"), "con", "side", ["upper_arm_still"]),
    "hip_thrust": _E(("angle", *HIP, "auto"), "con", "side", ["hip_lockout"], minr=15),
    "plank": _E(("line",), "hold", "side", []),
    "posture": _E(("line",), "hold", "side", []),
}
EACH_HINT = (" One arm at a time: when you switch arms, tap Pause, turn round (or move the phone) so the "
             "working arm is on the phone's side, then Resume. The far arm is hidden behind your body.")
VIEW_HINT = {"side": "Side view: phone upright at hip height, 2–3 m away, whole body in frame.",
             "front": "Front view: phone upright at hip height, 2–3 m away, whole body in frame."}
POSTURE_ITEM = {"id": "posture", "name": "Posture check (stand side-on, 10 s)", "unit": "sec", "sets": 1,
                "target": 10, "dose": "1 × 10 s, relaxed normal standing",
                "cues": ["Stand side-on to the camera the way you normally stand: don't correct it.",
                         "Arms relaxed, look straight ahead.", "Do it at the same time of day each week."]}


# ---------------------------------------------------------------- small math
def _pct(xs: list[float], p: float) -> float:
    s = sorted(xs)
    if not s:
        return float("nan")
    k = (len(s) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _med(xs: list[float]) -> float:
    return _pct(xs, 0.5)


def _angle(a, b, c) -> float | None:
    if a is None or b is None or c is None:
        return None
    v1, v2 = (a[0] - b[0], a[1] - b[1]), (c[0] - b[0], c[1] - b[1])
    n = math.hypot(*v1) * math.hypot(*v2)
    if n == 0:
        return None
    return math.degrees(math.acos(max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / n))))


def _from_vertical(top, bottom) -> float | None:
    """Angle (deg) of the segment bottom->top from straight up."""
    if top is None or bottom is None:
        return None
    dx, dy = top[0] - bottom[0], bottom[1] - top[1]
    if dx == 0 and dy == 0:
        return None
    return abs(math.degrees(math.atan2(dx, dy)))


def _dist(a, b) -> float | None:
    return None if a is None or b is None else math.hypot(a[0] - b[0], a[1] - b[1])


class Pose:
    """One set's landmarks. pt(i, 'left_knee') -> (x, y) in upright pixels, or None if not confident."""

    def __init__(self, rec: dict) -> None:
        self.names = rec["names"]
        self.idx = {n: i for i, n in enumerate(self.names)}
        self.t: list[float] = []
        self.rows: list[list[int]] = []
        for fr in rec.get("f") or []:
            self.t.append(fr[0] / 1000.0)
            self.rows.append(fr[1:])
        t0 = self.t[0] if self.t else 0.0
        self.t = [x - t0 for x in self.t]
        self.n = len(self.t)

    def pt(self, i: int, name: str, conf: float = MIN_CONF):
        j = self.idx.get(name)
        if j is None:
            return None
        r = self.rows[i]
        x, y, c = r[3 * j], r[3 * j + 1], r[3 * j + 2]
        return (x, y) if c >= conf * 100 else None

    def conf(self, name: str) -> float:
        j = self.idx.get(name)
        if j is None or not self.n:
            return 0.0
        return sum(r[3 * j + 2] for r in self.rows) / (100.0 * self.n)

    def series(self, fn) -> list[float | None]:
        return [fn(i) for i in range(self.n)]


def _fill(xs: list[float | None]) -> list[float] | None:
    """Linear interpolation over gaps; None if under half the frames are usable."""
    ok = [i for i, v in enumerate(xs) if v is not None]
    if len(ok) < max(8, len(xs) // 2):
        return None
    out = list(xs)
    for i in range(ok[0]):
        out[i] = xs[ok[0]]
    for i in range(ok[-1] + 1, len(xs)):
        out[i] = xs[ok[-1]]
    for a, b in zip(ok, ok[1:]):
        for i in range(a + 1, b):
            out[i] = xs[a] + (xs[b] - xs[a]) * (i - a) / (b - a)
    return out  # type: ignore[return-value]


def _smooth(t: list[float], xs: list[float], win: float = 0.12) -> list[float]:
    out, n, lo, hi, s = [], len(xs), 0, 0, 0.0
    for i in range(n):
        while hi < n and t[hi] <= t[i] + win:
            s += xs[hi]
            hi += 1
        while t[lo] < t[i] - win:
            s -= xs[lo]
            lo += 1
        out.append(s / (hi - lo))
    return out


# ---------------------------------------------------------------- signals
def _side_angle(p: Pose, a: str, b: str, c: str, side: str) -> tuple[list[float] | None, str]:
    per = {}
    for s in ("left", "right"):
        per[s] = _fill(p.series(lambda i, s=s: _angle(p.pt(i, f"{s}_{a}"), p.pt(i, f"{s}_{b}"),
                                                      p.pt(i, f"{s}_{c}"))))
    have = {s: v for s, v in per.items() if v}
    if not have:
        return None, ""
    if side == "auto" or len(have) == 1:
        s = max(have, key=lambda k: _pct(have[k], 0.95) - _pct(have[k], 0.05))
        return have[s], s
    L, R = have["left"], have["right"]
    f = {"min": min, "max": max, "mean": lambda x, y: (x + y) / 2}[side]
    return [f(x, y) for x, y in zip(L, R)], "both"


def signal(p: Pose, sig: tuple) -> tuple[list[float] | None, str]:
    kind = sig[0]
    if kind == "angle":
        return _side_angle(p, *sig[1:])
    if kind == "heel":
        def h(i):
            vals = []
            for s in ("left", "right"):
                heel, toe, knee, ank = (p.pt(i, f"{s}_heel"), p.pt(i, f"{s}_foot_index"), p.pt(i, f"{s}_knee"),
                                        p.pt(i, f"{s}_ankle"))
                shin = _dist(knee, ank)
                if heel and toe and shin:
                    vals.append((toe[1] - heel[1]) / shin)
            return max(vals) if vals else None
        return _fill(p.series(h)), "both"
    if kind == "shoulder_up":
        def u(i):
            vals = []
            for s in ("left", "right"):
                sh, wr, el = p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_wrist"), p.pt(i, f"{s}_elbow")
                ua = _dist(sh, el)
                if sh and wr and ua:
                    vals.append((wr[1] - sh[1]) / ua)
            return max(vals) if vals else None
        return _fill(p.series(u)), "both"
    if kind == "line":
        return _side_angle(p, "shoulder", "hip", "ankle", "auto")
    return None, ""


def find_reps(t: list[float], x: list[float], minr: float) -> tuple[list[dict], dict]:
    """Hysteresis rep finder. A rep: leave the start position, reach the far side, come back."""
    if len(x) < 10:
        return [], {}
    lo, hi = _pct(x, 0.03), _pct(x, 0.97)
    rng = hi - lo
    if rng < minr:
        return [], {"range": rng}
    head = [v for v, tt in zip(x, t) if tt <= t[0] + 0.6]
    start_high = abs(_med(head) - hi) < abs(_med(head) - lo)
    # normalise to 0 = start side, 1 = far side
    u = [(hi - v) / rng if start_high else (v - lo) / rng for v in x]
    reps, state, i0, n = [], "start", 0, len(u)
    for i, v in enumerate(u):
        if state == "start" and v > 0.65:
            state = "far"
        elif state == "far" and v < 0.35:
            reps.append((i0, i))
            state, i0 = "start", i
        if state == "start" and v <= u[i0]:
            i0 = i   # latest start-side extreme before the next rep
    out = []
    for a, b in reps:
        # extend b to the start-side extreme after the return
        while b + 1 < n and u[b + 1] <= u[b]:
            b += 1
        seg = range(a, b + 1)
        k = max(seg, key=lambda i: u[i])   # turn point
        peak = u[k]
        near_s = lambda i: u[i] <= u[a] + BAND * (peak - u[a])
        near_f = lambda i: u[i] >= peak - BAND * (peak - u[a])
        leave = max(i for i in range(a, k + 1) if near_s(i))
        arrive = min(i for i in range(leave, k + 1) if near_f(i))
        turn_end = max(i for i in range(k, b + 1) if near_f(i))
        back = min((i for i in range(turn_end, b + 1) if u[i] <= u[b] + BAND * (peak - u[b])), default=b)
        out.append({"t0": round(t[a], 2), "turn_t": round(t[k], 2), "t1": round(t[b], 2),
                    "away_s": round(t[arrive] - t[leave], 2), "pause_s": round(t[turn_end] - t[arrive], 2),
                    "back_s": round(t[back] - t[turn_end], 2),
                    "start_val": round(x[a], 1), "turn_val": round(x[k], 1), "rom": round(abs(x[k] - x[a]), 1),
                    "i_turn": k})
    return out, {"range": round(rng, 2), "start_high": start_high}


# ---------------------------------------------------------------- form checks
def _at(idx: list[int], s: list[float | None]) -> list[float]:
    return [s[i] for i in idx if s[i] is not None]


def _best_side(p: Pose, names: tuple[str, ...]) -> str:
    return max(("left", "right"), key=lambda s: sum(p.conf(f"{s}_{n}") for n in names))


def _check(p: Pose, name: str, reps: list[dict], sigv: list[float] | None) -> dict | None:
    turns = [r["i_turn"] for r in reps]
    every = list(range(p.n))
    if name in ("body_line", "head_line"):
        if name == "body_line":
            s = _best_side(p, ("shoulder", "hip", "ankle"))
            a = p.series(lambda i: _angle(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip"), p.pt(i, f"{s}_ankle")))
            sag = p.series(lambda i: _sag(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip"), p.pt(i, f"{s}_ankle")))
            v = _at(turns or every, a)
            if not v:
                return None
            m = _med(v)
            sv = [x for x in _at(turns or every, sag)]
            way = "hips sagging" if sv and _med(sv) > 0 else "hips piking up"
            ok = m >= 160
            return {"name": "Body line (shoulder-hip-ankle)", "value": f"{m:.0f}°", "ok": ok,
                    "say": "straight" if ok else f"{way} at the bottom: brace the stomach, squeeze the glutes"}
        s = _best_side(p, ("ear", "shoulder", "hip"))
        a = p.series(lambda i: _angle(p.pt(i, f"{s}_ear"), p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip")))
        v = _at(turns or every, a)
        if not v:
            return None
        m = _med(v)
        ok = m >= 150
        return {"name": "Head in line with the back", "value": f"{m:.0f}°", "ok": ok,
                "say": "neck long, in line" if ok else "head dropping / poking forward: keep the neck long, "
                                                       "look at the floor a little ahead"}
    if name == "depth_elbow" and reps:
        v = [r["turn_val"] for r in reps]
        m = _med(v)
        ok = m <= 100
        return {"name": "Push-up depth (elbow angle at the bottom)", "value": f"{m:.0f}°", "ok": ok,
                "say": "full depth" if ok else "half reps: lower until the elbows reach ~90°"}
    if name == "squat_depth" and reps:
        m = _med([r["turn_val"] for r in reps])
        ok = m <= 110
        return {"name": "Depth (knee angle at the bottom)", "value": f"{m:.0f}°", "ok": ok,
                "say": "good depth" if ok else "shallow: sit lower (thighs toward parallel) if it's pain-free"}
    if name == "hinge_depth" and reps:
        s = _best_side(p, ("shoulder", "hip"))
        tv = _at(turns, p.series(lambda i: _from_vertical(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip"))))
        if not tv:
            return None
        m = _med(tv)
        ok = 45 <= m <= 100
        return {"name": "Hinge (torso from vertical at the bottom)", "value": f"{m:.0f}°", "ok": ok,
                "say": "good hinge" if ok else ("barely hinging: push the hips back further, dumbbells close to "
                                                "the legs" if m < 45 else "very deep: stop where the hamstrings "
                                                                          "say stop, back flat")}
    if name == "torso_lean" and reps:
        s = _best_side(p, ("shoulder", "hip"))
        tv = _at(turns, p.series(lambda i: _from_vertical(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip"))))
        if not tv:
            return None
        m = _med(tv)
        ok = m <= 50
        return {"name": "Torso lean at the bottom", "value": f"{m:.0f}°", "ok": ok,
                "say": "chest up" if ok else "leaning far forward: chest up, sit between the heels"}
    if name == "knee_soft":
        s = _best_side(p, ("hip", "knee", "ankle"))
        v = _at(turns or every, p.series(lambda i: _angle(p.pt(i, f"{s}_hip"), p.pt(i, f"{s}_knee"),
                                                          p.pt(i, f"{s}_ankle"))))
        if not v:
            return None
        m = _med(v)
        ok = m >= 135
        return {"name": "Knees soft, not squatting", "value": f"{m:.0f}°", "ok": ok,
                "say": "hinge, not squat" if ok else "knees bending a lot: it's turning into a squat; push the "
                                                     "hips back, knees only slightly bent"}
    if name == "heel_lift":
        sig, _ = signal(p, ("heel",))
        if not sig or not reps:
            return None
        base = _med(sig[: max(3, len(sig) // 10)])
        m = max(sig[r["i_turn"]] - base for r in reps)
        ok = m < 0.12
        return {"name": "Heels down", "value": f"{m:.2f}", "ok": ok,
                "say": "heels planted" if ok else "heels lifting at the bottom: weight through mid-foot/heels"}
    if name == "knees_in":
        if not reps or not _front(p):
            return None
        ratio = []
        for i in turns:
            lk, rk, la, ra = (p.pt(i, "left_knee"), p.pt(i, "right_knee"), p.pt(i, "left_ankle"),
                              p.pt(i, "right_ankle"))
            if lk and rk and la and ra and abs(la[0] - ra[0]) > 5:
                ratio.append(abs(lk[0] - rk[0]) / abs(la[0] - ra[0]))
        if len(ratio) < max(2, len(turns) // 2):
            return None   # side view: can't judge
        m = _med(ratio)
        ok = m >= 0.85
        return {"name": "Knees vs feet (front view)", "value": f"{m:.2f}", "ok": ok,
                "say": "knees track over the toes" if ok else "knees caving in: push them out over the toes"}
    if name in ("torso_still", "torso_swing"):
        s = _best_side(p, ("shoulder", "hip"))
        v = [x for x in p.series(lambda i: _from_vertical(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip")))
             if x is not None]
        if len(v) < 10:
            return None
        r = _pct(v, 0.95) - _pct(v, 0.05)
        ok = r <= 15
        return {"name": "Torso still", "value": f"{r:.0f}° range", "ok": ok,
                "say": "stable" if ok else "torso swinging: the weight is moving you; slow down, brace"}
    if name == "elbow_drift":
        vals = []
        for s in ("left", "right"):
            v = [x for x in p.series(lambda i, s=s: _from_vertical(p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_elbow")))
                 if x is not None]
            if len(v) > 10:
                vals.append(_pct(v, 0.95) - _pct(v, 0.05))
        if not vals:
            return None
        m = min(vals)
        ok = m <= 25
        return {"name": "Elbows pinned", "value": f"{m:.0f}° drift", "ok": ok,
                "say": "elbows still" if ok else "elbows swinging forward: pin them to your sides"}
    if name == "upper_arm_still":
        s = _best_side(p, ("shoulder", "elbow"))
        v = [x for x in p.series(lambda i: _from_vertical(p.pt(i, f"{s}_elbow"), p.pt(i, f"{s}_shoulder")))
             if x is not None]
        if len(v) < 10:
            return None
        r = _pct(v, 0.95) - _pct(v, 0.05)
        ok = r <= 20
        return {"name": "Upper arms still", "value": f"{r:.0f}° range", "ok": ok,
                "say": "only the elbows bend" if ok else "upper arms moving: keep them pointing up, bend only at "
                                                         "the elbows"}
    if name == "raise_height" and reps:
        m = _med([r["turn_val"] for r in reps])
        ok = 70 <= m <= 100
        return {"name": "Raise height (arm from the body)", "value": f"{m:.0f}°", "ok": ok,
                "say": "to shoulder height" if ok else ("short of shoulder height" if m < 70
                                                        else "above shoulder height: stop at shoulder level")}
    if name == "shrug":
        if not reps:
            return None
        def gap(i):
            vals = []
            for s in ("left", "right"):
                e, sh = p.pt(i, f"{s}_ear"), p.pt(i, f"{s}_shoulder")
                if e and sh:
                    vals.append(sh[1] - e[1])
            w = _dist(p.pt(i, "left_shoulder"), p.pt(i, "right_shoulder"))
            return (sum(vals) / len(vals)) / w if vals and w else None
        g = p.series(gap)
        base = [g[i] for i in range(min(p.n, 15)) if g[i] is not None]
        top = _at(turns, g)
        if not base or not top:
            return None
        drop = 1 - _med(top) / _med(base)
        ok = drop <= 0.2
        return {"name": "Shoulders down (no shrug)", "value": f"{drop * 100:.0f}% closer", "ok": ok,
                "say": "shoulders down" if ok else "shrugging at the top: shoulders away from the ears"}
    if name == "symmetry":
        if not _front(p):
            return None
        l = p.series(lambda i: _angle(p.pt(i, "left_hip"), p.pt(i, "left_shoulder"), p.pt(i, "left_elbow")))
        r = p.series(lambda i: _angle(p.pt(i, "right_hip"), p.pt(i, "right_shoulder"), p.pt(i, "right_elbow")))
        d = [abs(a - b) for a, b in zip(_at(turns, l), _at(turns, r))] if reps else []
        if not d:
            return None
        m = _med(d)
        ok = m <= 15
        return {"name": "Left vs right", "value": f"{m:.0f}° apart", "ok": ok,
                "say": "even" if ok else "one arm lower: match the sides"}
    if name == "hip_lockout" and reps:
        m = _med([r["turn_val"] for r in reps])
        ok = m >= 160
        return {"name": "Hips at the top (shoulder-hip-knee)", "value": f"{m:.0f}°", "ok": ok,
                "say": "full lockout" if ok else "not reaching full hip extension: squeeze the glutes at the "
                                                 "top (ribs down, don't arch)"}
    return None


def _front(p: Pose) -> bool:
    """Facing the camera (or back to it): shoulders wide in the image compared with the torso length."""
    r = []
    for i in range(0, p.n, max(1, p.n // 40)):
        ls, rs, lh = p.pt(i, "left_shoulder"), p.pt(i, "right_shoulder"), p.pt(i, "left_hip")
        torso = _dist(ls, lh)
        if ls and rs and torso:
            r.append(abs(ls[0] - rs[0]) / torso)
    return bool(r) and _med(r) > 0.45


def _sag(sh, hip, ank) -> float | None:
    """>0 if the hip is below the shoulder-ankle line (image y grows downward)."""
    if not (sh and hip and ank) or ank[0] == sh[0]:
        return None
    ly = sh[1] + (ank[1] - sh[1]) * (hip[0] - sh[0]) / (ank[0] - sh[0])
    return hip[1] - ly


# ---------------------------------------------------------------- one set
def analyse(rec: dict) -> dict:
    ex = rec.get("ex", "")
    spec = SPEC.get(ex)
    p = Pose(rec)
    out: dict = {"ex": ex, "set": rec.get("set"), "val": rec.get("val"), "reps_counted": rec.get("reps_counted"),
                 "feel": rec.get("feel", ""), "mode": rec.get("mode", ""), "note": rec.get("note", ""),
                 "view": rec.get("view", ""), "frames_n": p.n, "dur_s": round(p.t[-1], 1) if p.n else 0,
                 "rest_before_s": rec.get("rest_before_s"), "started": rec.get("started"),
                 "fps": round(p.n / p.t[-1], 1) if p.n > 1 and p.t[-1] > 0 else 0, "checks": [], "flags": []}
    if not spec or p.n < 10:
        out["flags"].append("too little pose data to analyse" if spec else "no analysis for this exercise")
        return out
    body = [n for n in ("left_shoulder", "right_shoulder", "left_hip", "right_hip") if p.conf(n) >= 0.5]
    if len(body) < 2:
        out["flags"].append("body mostly out of frame / not detected: step back, whole body in view")
        return out
    if ex == "posture":
        out.update(posture(p))
        return out
    if rec.get("pauses"):
        out["paused_s"] = round(sum(max(0, b - a) for a, b in rec["pauses"]) / 1000, 1)
    if spec["sig"][0] == "angle" and spec["sig"][4] == "each":
        return _analyse_each(p, spec, out)
    raw, side = signal(p, spec["sig"])
    if not raw:
        out["flags"].append("the moving joints weren't tracked well: check framing and light")
        return out
    sm = _smooth(p.t, raw)
    out["side"] = side
    if spec["away"] == "hold":
        good = [p.t[i + 1] - p.t[i] for i in range(p.n - 1) if sm[i] >= 160]
        out["hold_s"] = round(sum(good), 1)
        out["line_med"] = round(_med(sm), 0)
        late = sm[int(len(sm) * 0.7):]
        out["line_late"] = round(_med(late), 0) if late else None
        ok = out["line_med"] >= 160
        out["checks"].append({"name": "Body line (shoulder-hip-ankle)", "value": f"{out['line_med']:.0f}°",
                              "ok": ok, "say": "straight" if ok else "hips dropping: lift them"})
        if out["line_late"] and out["line_late"] < out["line_med"] - 8:
            out["flags"].append(f"hips sank in the last part of the hold ({out['line_late']:.0f}°)")
        return out
    reps, info = find_reps(p.t, sm, spec["minr"])
    out["reps"] = [{k: v for k, v in r.items() if k != "i_turn"} for r in reps]
    out["reps_seen"] = len(reps)
    out["range"] = info.get("range")
    if reps:
        ecc_away = spec["away"] == "ecc"
        ecc = [r["away_s"] if ecc_away else r["back_s"] for r in reps]
        con = [r["back_s"] if ecc_away else r["away_s"] for r in reps]
        out["ecc_s"], out["con_s"] = round(_med(ecc), 2), round(_med(con), 2)
        out["pause_s"] = round(_med([r["pause_s"] for r in reps]), 2)
        roms = [r["rom"] for r in reps]
        if len(reps) >= 4:
            first, last = sum(roms[:2]) / 2, sum(roms[-2:]) / 2
            out["rom_drop_pct"] = round(100 * (first - last) / first, 0) if first else 0
            fastest = min(con[:2]) or 0.01
            out["slowdown"] = round(sum(con[-2:]) / 2 / fastest, 2)
        out["checks"] = [c for c in (_check(p, n, reps, sm) for n in spec["checks"]) if c]
    else:
        out["flags"].append("no clear reps found (movement too small for the camera, or tracking lost)")
    return out


def _rep_stats(out: dict, reps: list[dict], away: str) -> None:
    ecc_away = away == "ecc"
    ecc = [r["away_s"] if ecc_away else r["back_s"] for r in reps]
    con = [r["back_s"] if ecc_away else r["away_s"] for r in reps]
    out["ecc_s"], out["con_s"] = round(_med(ecc), 2), round(_med(con), 2)
    out["pause_s"] = round(_med([r["pause_s"] for r in reps]), 2)
    roms = [r["rom"] for r in reps]
    if len(reps) >= 4:
        first, last = sum(roms[:2]) / 2, sum(roms[-2:]) / 2
        out["rom_drop_pct"] = round(100 * (first - last) / first, 0) if first else 0
        fastest = min(con[:2]) or 0.01
        out["slowdown"] = round(sum(con[-2:]) / 2 / fastest, 2)


def _analyse_each(p: Pose, spec: dict, out: dict) -> dict:
    """One arm at a time: find reps on the left and right arm separately, then add them up. Tempo and
    fatigue come from the side with more reps; form checks run on that side's reps."""
    a, b, c = spec["sig"][1:4]
    sides = {}
    for s in ("left", "right"):
        raw = _fill(p.series(lambda i, s=s: _angle(p.pt(i, f"{s}_{a}"), p.pt(i, f"{s}_{b}"), p.pt(i, f"{s}_{c}"))))
        if not raw:
            continue
        sm = _smooth(p.t, raw)
        reps, info = find_reps(p.t, sm, spec["minr"])
        sides[s] = (reps, info, sm)
    # the resting arm jitters (and twitches while you switch): keep only reps with at least half the range
    # of a typical working rep
    ref = max((_med([r["rom"] for r in v[0]]) for v in sides.values() if v[0]), default=0)
    sides = {s: ([r for r in v[0] if r["rom"] >= 0.5 * ref], v[1], v[2]) for s, v in sides.items()}
    if not sides:
        out["flags"].append("the moving joints weren't tracked well: check framing and light")
        return out
    by = {s: len(v[0]) for s, v in sides.items()}
    out["reps_by_side"] = {"left": by.get("left", 0), "right": by.get("right", 0)}
    out["reps_seen"] = sum(by.values())
    main = max(sides, key=lambda s: (by[s], sides[s][1].get("range") or 0))
    reps, info, sm = sides[main]
    out["side"] = "each"
    out["range"] = info.get("range")
    allr = sorted((r for v in sides.values() for r in v[0]), key=lambda r: r["t0"])
    out["reps"] = [{k: v for k, v in r.items() if k != "i_turn"} for r in allr]
    if not reps:
        out["flags"].append("no clear reps found (movement too small for the camera, or tracking lost)")
        return out
    _rep_stats(out, reps, spec["away"])
    out["checks"] = [c for c in (_check(p, n, reps, sm) for n in spec["checks"]) if c]
    lo, hi = sorted(by.get(s, 0) for s in ("left", "right"))
    if hi >= 4 and lo < hi / 2:
        weak = "left" if by.get("left", 0) < by.get("right", 0) else "right"
        out["flags"].append(f"the {weak} arm got only {lo} reps on camera: if you did both arms, that arm was "
                            "hidden behind your body; turn round (or move the phone) when you switch arms")
    return out


def posture(p: Pose) -> dict:
    """Standing side-on: head and shoulder position. Proxies, not clinical angles: watch the trend only."""
    s = _best_side(p, ("ear", "shoulder", "hip"))
    nose_x = [q[0] for q in (p.pt(i, "nose") for i in range(p.n)) if q]
    ear_x = [q[0] for q in (p.pt(i, f"{s}_ear") for i in range(p.n)) if q]
    facing = 1 if nose_x and ear_x and _med(nose_x) > _med(ear_x) else -1   # +1: facing right in the image
    head, ear_off, sh_off = [], [], []
    for i in range(p.n):
        e, sh, hp = p.pt(i, f"{s}_ear"), p.pt(i, f"{s}_shoulder"), p.pt(i, f"{s}_hip")
        if not (e and sh and hp):
            continue
        torso = _dist(sh, hp)
        dx = (e[0] - sh[0]) * facing
        head.append(math.degrees(math.atan2(sh[1] - e[1], abs(dx) if dx > 0 else 1e-6)) if dx > 0 else 90.0)
        ear_off.append(100 * dx / torso)
        sh_off.append(100 * (sh[0] - hp[0]) * facing / torso)
    if len(head) < 10:
        return {"flags": ["ear / shoulder / hip not visible: stand side-on, whole body in frame"]}
    h = round(_med(head), 1)
    return {"posture": {"head_angle": h, "ear_ahead_pct": round(_med(ear_off), 1),
                        "shoulder_ahead_pct": round(_med(sh_off), 1)},
            "checks": [{"name": "Head angle (shoulder→ear vs horizontal)", "value": f"{h:.0f}°", "ok": h >= 50,
                        "say": "higher = head more upright; a rough proxy for forward head posture, compare "
                               "week to week, same setup"}]}


# ---------------------------------------------------------------- text for the dashboard / Coach / phone
def tempo_target(week: int) -> float:
    return 1.0 if week <= 2 else 2.0 if week <= 4 else 3.0


def set_lines(s: dict, week: int) -> list[str]:
    """Human summary of one analysed set."""
    unit = (fit.EXERCISES.get(s["ex"]) or {}).get("unit", "reps")
    head = f"Set {s.get('set')}: "
    if s.get("posture"):
        q = s["posture"]
        return [f"Posture: head angle {q['head_angle']:.0f}° · ear {q['ear_ahead_pct']:+.0f}% of torso ahead of "
                f"the shoulder · shoulder {q['shoulder_ahead_pct']:+.0f}% ahead of the hip"] + \
               [f"  ! {f}" for f in s.get("flags", [])]
    if "hold_s" in s:
        head += f"held {s.get('val') or '?'} s (good line {s['hold_s']:.0f} s)"
    else:
        val = s.get("val")
        head += f"{val if val is not None else '?'} {unit_word(unit)} logged"
        if s.get("reps_by_side"):
            rb = s["reps_by_side"]
            head += f", camera saw left {rb['left']} · right {rb['right']}"
        elif s.get("reps_seen") is not None:
            head += f", camera saw {s['reps_seen']}"
            if unit != "reps":
                head += " (both sides)"
    bits = []
    if s.get("ecc_s") is not None:
        tgt = tempo_target(week)
        bits.append(f"lowering {s['ecc_s']:.1f} s (target ~{tgt:.0f} s)" if s["ecc_s"] < tgt - 0.5
                    else f"lowering {s['ecc_s']:.1f} s ✓")
        bits.append(f"lifting {s['con_s']:.1f} s")
        if s.get("pause_s", 0) >= 0.4:
            bits.append(f"pause {s['pause_s']:.1f} s")
    if s.get("slowdown"):
        sd = s["slowdown"]
        bits.append(f"last reps {sd:.1f}× slower" + (" (near failure)" if sd >= 1.6 else
                                                      " (lots left: likely 4+ in reserve)" if sd < 1.15 else ""))
    if s.get("rom_drop_pct") and s["rom_drop_pct"] >= 15:
        bits.append(f"range shrank {s['rom_drop_pct']:.0f}% by the end")
    if s.get("rest_before_s"):
        bits.append(f"rest {s['rest_before_s']} s")
    if s.get("paused_s"):
        bits.append(f"paused {s['paused_s']:.0f} s")
    lines = [head + (" · " + " · ".join(bits) if bits else "")]
    for c in s.get("checks", []):
        lines.append(f"  {'✓' if c['ok'] else '✗'} {c['name']}: {c['value']} – {c['say']}")
    lines += [f"  ! {f}" for f in s.get("flags", [])]
    if s.get("feel"):
        lines.append(f"  felt: {s['feel']}" + (f" · note: {s['note']}" if s.get("note") else ""))
    return lines


def unit_word(unit: str) -> str:
    return {"reps": "reps", "reps/side": "reps/side", "reps/arm": "reps/arm", "reps/leg": "reps/leg",
            "sec": "s", "sec/side": "s/side"}.get(unit, unit)


def day_text(store: fit.FitStore, d: date) -> str:
    summ = load_summary(d)
    if not summ:
        return f"{d}: no phone data."
    week = max(1, store.week_of(d))
    out = [f"{d} · {fit.SESSION_TITLE.get(store.session_type(d), '')} · week {week} · from Fit Cam"]
    by_ex: dict[str, list[dict]] = {}
    for s in summ["sets"].values():
        by_ex.setdefault(s["ex"], []).append(s)
    order = [i.key for i in store.plan(d)] + ["posture"]
    for ex in sorted(by_ex, key=lambda e: order.index(e) if e in order else 99):
        name = POSTURE_ITEM["name"] if ex == "posture" else fit.EXERCISES.get(ex, {}).get("name", ex)
        out.append(f"\n{name}")
        for s in sorted(by_ex[ex], key=lambda s: s.get("set") or 0):
            out += ["  " + ln for ln in set_lines(s, week)]
            fr = [f for f in s.get("frames", []) if (SYNC / "inbox" / d.isoformat() / f).exists()]
            if fr:
                out.append("    frames: " + ", ".join(str(SYNC / "inbox" / d.isoformat() / f) for f in fr))
    return "\n".join(out)


# ---------------------------------------------------------------- files
def load_summary(d: date) -> dict:
    f = FORM / f"{d.isoformat()}.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, obj, only_if_changed: bool = False) -> bool:
    txt = json.dumps(obj, indent=1, ensure_ascii=False)
    if only_if_changed:
        try:
            if path.read_text() == txt:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(txt)
    tmp.replace(path)
    return True


def _ex_info(eid: str) -> dict:
    ex = fit.EXERCISES[eid]
    yt, gt, gu = fit.links_for(eid)
    return {"name": ex["name"], "muscles": ex["muscles"], "equip": ex["equip"], "unit": ex["unit"],
            "steps": ex["steps"], "mistakes": ex["mistakes"], "breathing": ex["breathing"],
            "easier": ex["easier"], "harder": ex["harder"], "rest": ex.get("rest", ""),
            "warmset": ex.get("warmset", ""), "yt": yt, "guide": [gt, gu]}


def _move_info(mid: str) -> dict:
    m = fit.MOVES[mid]
    yt, gt, gu = fit.links_for(f"move:{mid}")
    return {"name": m["name"], "steps": m["steps"], "cues": m["cues"], "easier": m["easier"], "yt": yt,
            "guide": [gt, gu]}


def export_plan(store: fit.FitStore, today: date | None = None) -> bool:
    """Write plan.json for the phone (only when it changed, so Syncthing stays quiet)."""
    if not SYNC.parent.is_dir():
        return False
    today = today or date.today()
    applied = _ticks_ledger()
    days, lib_ex, lib_mv, lib_rt = [], {}, {}, {}
    for k in range(-PLAN_DAYS_BACK, PLAN_DAYS_AHEAD + 1):
        d = today + timedelta(days=k)
        plan = store.plan(d)
        if not plan:
            continue
        st = store.session_type(d)
        w = max(1, store.week_of(d))
        r = store.rec(d) or {}
        rows = []
        for it in plan:
            if it.kind == "move":
                lib_mv.setdefault(it.ref, _move_info(it.ref))
                if it.group not in lib_rt:
                    yt, gt, gu = fit.links_for(f"@{it.group}")
                    lib_rt[it.group] = {"title": fit.ROUTINES[it.group][0],
                                        "intro": fit.ROUTINE_INTRO.get(it.group, ""), "yt": yt, "guide": [gt, gu]}
                rows.append({"kind": "move", "id": it.key, "ref": it.ref, "group": it.group, "name": it.name,
                             "dose": it.dose, "ticked": store.move_done(d, it.key), "done": []})
                continue
            ex = fit.EXERCISES[it.key]
            lib_ex.setdefault(it.key, _ex_info(it.key))
            e = (r.get("ex") or {}).get(it.key) or {}
            sets = [{"done": bool(x.get("done")), "val": x.get("val")} for x in store.ex_sets(d, it)]
            row = {"kind": "ex", "id": it.key, "name": it.name, "unit": ex["unit"], "sets": it.sets,
                   "target": it.target, "dose": it.dose, "rest": ex.get("rest", ""),
                   "done": [x["val"] if x["done"] else None for x in sets], "logged": sets,
                   "mode": e.get("mode", ""), "feel": e.get("feel", ""), "note": e.get("note", ""),
                   "cues": ex["mistakes"][:3], "cam": it.key in SPEC}
            if it.key in SPEC:
                sp = SPEC[it.key]
                each = sp["sig"][0] == "angle" and sp["sig"][4] == "each"
                row.update(view=sp["view"], view_hint=VIEW_HINT[sp["view"]] + (EACH_HINT if each else ""),
                           hold=sp["away"] == "hold",
                           sig=list(sp["sig"]), minr=sp["minr"])
            else:
                row.update(view="", view_hint="", hold=ex["unit"].startswith("sec"), sig=[], minr=25.0)
            rows.append(row)
        clk = r.get("clock") or {}
        days.append({"date": d.isoformat(), "type": st, "title": fit.SESSION_TITLE.get(st, st), "week": w,
                     "phase": fit.phase(w)[0], "tempo": fit.tempo_note(w), "time": fit.session_time(st, d),
                     "clock": {"acc": int(clk.get("acc", 0)), "since": clk.get("since")}, "items": rows})
    plan = {"v": 2, "rest_sec": int(store.profile.get("rest_sec") or 75), "days": days,
            "applied": {d["date"]: applied.get(d["date"], 0) for d in days},
            "library": {"ex": lib_ex, "moves": lib_mv, "routines": lib_rt},
            "extras": [{**POSTURE_ITEM, "kind": "ex", "view": "side", "view_hint": VIEW_HINT["side"], "hold": True,
                        "sig": list(SPEC["posture"]["sig"]), "minr": 0, "done": [], "logged": [], "rest": "",
                        "mode": "", "cam": True}]}
    return _write_json(SYNC / "plan.json", plan, only_if_changed=True)


# ---------------------------------------------------------------- ticks from the phone
TICKS_LEDGER = FORM / "ticks-applied.json"


def _ticks_ledger() -> dict:
    try:
        return {k: int(v) for k, v in json.loads(TICKS_LEDGER.read_text()).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _apply_op(store: fit.FitStore, d: date, op: dict) -> str | None:
    """Apply one phone op through FitStore. Returns a short description, or None if it didn't apply."""
    kind = op.get("op")
    if kind == "clock":   # workout stopwatch: start / pause at the phone's time
        at = op.get("at")
        if d != date.today() or not isinstance(at, (int, float)):
            return None
        c = store.rec(d, create=True).setdefault("clock", {"acc": 0, "since": None})
        if op.get("run") and not c.get("since"):
            c["since"] = float(at)
        elif not op.get("run") and c.get("since"):
            c["acc"] = int(c.get("acc", 0) + max(0, at - c["since"]))
            c["since"] = None
        else:
            return None
        return "workout clock " + ("started" if op.get("run") else "paused")
    items = store.plan(d)
    if kind == "move":
        if not any(i.kind == "move" and i.key == op.get("key") for i in items):
            return None
        store.rec(d, create=True)["moves"][op["key"]] = bool(op.get("done"))
        return f"{'✓' if op.get('done') else '·'} {op['key']}"
    it = next((i for i in items if i.kind == "ex" and i.key == op.get("ex")), None)
    if it is None:
        return None
    store.ex_sets(d, it, create=True)
    e = store.rec(d)["ex"][it.key]
    if kind == "set":
        n = op.get("n")
        if not isinstance(n, int) or not 1 <= n <= 20:
            return None
        while len(e["sets"]) < n:
            e["sets"].append({"done": False, "val": it.target})
        val = op.get("val")
        if isinstance(val, (int, float)) and 0 <= val <= 600:
            e["sets"][n - 1]["val"] = int(val)
        e["sets"][n - 1]["done"] = bool(op.get("done"))
        if op.get("done") and e.get("mode") == "skip":
            e["mode"] = ""
        return f"{it.key} set {n} {'✓ ' + str(e['sets'][n - 1]['val']) if op.get('done') else 'unticked'}"
    v = op.get("v", "")
    if kind == "feel" and v in fit.FEELS:
        e["feel"] = v
    elif kind == "mode" and v in fit.MODES:
        e["mode"] = v
    elif kind == "note" and isinstance(v, str):
        e["note"] = v.strip()[:500]
    else:
        return None
    return f"{it.key} {kind} {v or '—'}"


def ingest_ticks(store: fit.FitStore) -> list[str]:
    """Apply new ops from every inbox/<date>/ticks.json (future days are ignored). Saves the store if needed."""
    inbox = SYNC / "inbox"
    if not inbox.is_dir():
        return []
    ledger = _ticks_ledger()
    done_any, msgs = False, []
    for f in sorted(inbox.glob("????-??-??/ticks.json")):
        try:
            d = date.fromisoformat(f.parent.name)
            ops = json.loads(f.read_text()).get("ops") or []
        except (OSError, ValueError, AttributeError):
            continue   # still arriving: next time
        if d > date.today():
            continue
        last = ledger.get(d.isoformat(), 0)
        new = sorted((o for o in ops if isinstance(o, dict) and isinstance(o.get("id"), int) and o["id"] > last),
                     key=lambda o: o["id"])
        if not new:
            continue
        applied = [m for m in (_apply_op(store, d, o) for o in new) if m]
        ledger[d.isoformat()] = new[-1]["id"]
        done_any = True
        if applied:
            msgs.append(f"{d:%a}: " + ", ".join(applied[:4]) + (" …" if len(applied) > 4 else ""))
    if done_any:
        store.save()
        _write_json(TICKS_LEDGER, ledger)
        export_plan(store)   # tell the phone at once that they're in
    return msgs


SETUP_TEXT = f"""\
Fit Cam: the phone app records each set with on-phone pose detection (ML Kit) and drops a small file
(pose points + at most 2 tiny photos, no video) into {SYNC}/inbox/ through Syncthing.
This page analyses new sets every 10 s while the dashboard is open, logs the reps / feel into the workout,
and sends the analysis back to the phone (Feedback screen). Everything raw is deleted after {RETAIN_DAYS} days.

Setup:
  1. Install the APK on the phone (it's in jawa-cloud/fitness/).
  2. Open Fit Cam → Settings: set the phone path of jawa-cloud, tap "All files access", then "Save & test".
  3. Phone upright at hip height, 2–3 m away, whole body in frame. Side view unless the app says front.

Ask the Coach (Alt+3) "how was today's session?" — it reads this analysis and can look at the photos."""


def inbox_signature() -> tuple:
    """Cheap change detector: the day folders and their mtimes (a new file changes its folder's mtime)."""
    inbox = SYNC / "inbox"
    try:
        return tuple(sorted((p.name, p.stat().st_mtime_ns) for p in inbox.iterdir() if p.is_dir()))
    except OSError:
        return ()


def days_with_data() -> list[tuple[date, dict]]:
    out = []
    for f in sorted(FORM.glob("????-??-??.json"), reverse=True):
        try:
            out.append((date.fromisoformat(f.stem), json.loads(f.read_text())))
        except (OSError, ValueError):
            continue
    return out


def _set_files(day_dir: Path) -> list[Path]:   # set recordings only (not ticks.json)
    return sorted(f for f in day_dir.glob("*.json.gz") if not f.name.startswith("."))


def ingest(store: fit.FitStore, log: bool = True, only: date | None = None) -> list[str]:
    """Analyse new set files. Returns short messages (one per new set). Saves store if it logged anything."""
    inbox = SYNC / "inbox"
    if not inbox.is_dir():
        return []
    ledger_f = FORM / "processed.json"
    try:
        ledger = json.loads(ledger_f.read_text())
    except (OSError, ValueError):
        ledger = {}
    msgs, logged, touched = ([] if only else ingest_ticks(store)), False, set()
    for day_dir in sorted(p for p in inbox.iterdir() if p.is_dir()):
        try:
            d = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if only and d != only:
            continue
        for f in _set_files(day_dir):
            key = f"{day_dir.name}/{f.name}"
            st = f.stat()
            if only is None and ledger.get(key) == st.st_mtime_ns:
                continue
            try:
                rec = json.loads(gzip.decompress(f.read_bytes()))
            except (OSError, ValueError, EOFError):
                continue   # still arriving / broken: try again next time
            res = analyse(rec)
            res["file"] = f.name
            res["frames"] = rec.get("frames") or []
            res["session"] = rec.get("session", "")
            summ = load_summary(d) or {"date": d.isoformat(), "sets": {}}
            skey = f"{res['ex']}_s{res.get('set')}"
            old = summ["sets"].get(skey)
            if old and old.get("file", "") > f.name and only is None:
                ledger[key] = st.st_mtime_ns   # an older retake arrived late: keep the newer one
                continue
            summ["sets"][skey] = res
            _write_json(FORM / f"{d.isoformat()}.json", summ)
            first_time = key not in ledger
            ledger[key] = st.st_mtime_ns
            touched.add(d)
            if log and first_time and _log_set(store, d, rec):
                logged = True
            name = POSTURE_ITEM["name"] if res["ex"] == "posture" else fit.EXERCISES.get(res["ex"], {}).get(
                "name", res["ex"])
            bad = [c["name"] for c in res.get("checks", []) if not c["ok"]] + res.get("flags", [])
            msgs.append(f"{name} set {res.get('set')}: " + ("form flags: " + "; ".join(bad) if bad else "looks good"))
    if logged:
        store.save()
    if ledger:
        _write_json(ledger_f, ledger)
    for d in touched:
        write_feedback(store, d)
    return msgs


def _log_set(store: fit.FitStore, d: date, rec: dict) -> bool:
    ex, n, val = rec.get("ex"), rec.get("set"), rec.get("val")
    if ex == "posture" or not isinstance(n, int) or n < 1:
        return False
    it = next((i for i in store.plan(d) if i.kind == "ex" and i.key == ex), None)
    if it is None:
        return False
    store.ex_sets(d, it, create=True)
    e = store.rec(d)["ex"][it.key]
    while len(e["sets"]) < n:
        e["sets"].append({"done": False, "val": it.target})
    if val is not None:
        e["sets"][n - 1] = {"done": True, "val": int(val)}
    if rec.get("feel") in ("hard", "right", "easy"):
        e["feel"] = rec["feel"]
    if rec.get("mode") in ("easier", "skip"):
        e["mode"] = rec["mode"]
    if rec.get("note"):
        e["note"] = (e.get("note", "") + " · " if e.get("note") else "") + rec["note"]
    return True


def write_feedback(store: fit.FitStore, d: date) -> None:
    summ = load_summary(d)
    if not summ:
        return
    week = max(1, store.week_of(d))
    rows = []
    for key, s in sorted(summ["sets"].items(), key=lambda kv: kv[1].get("started") or ""):
        name = POSTURE_ITEM["name"] if s["ex"] == "posture" else fit.EXERCISES.get(s["ex"], {}).get("name", s["ex"])
        rows.append({"key": key, "ex": s["ex"], "name": name, "set": s.get("set"),
                     "ok": all(c["ok"] for c in s.get("checks", [])) and not s.get("flags"),
                     "lines": set_lines(s, week)})
    _write_json(SYNC / "feedback" / f"{d.isoformat()}.json",
                {"date": d.isoformat(), "generated": datetime.now().isoformat(timespec="seconds"), "sets": rows},
                only_if_changed=True)


def clean(today: date | None = None) -> int:
    """Delete raw set files, frames and feedback older than RETAIN_DAYS. Summaries stay."""
    cut = (today or date.today()) - timedelta(days=RETAIN_DAYS)
    n = 0
    for sub in ("inbox", "feedback"):
        base = SYNC / sub
        if not base.is_dir():
            continue
        for p in base.iterdir():
            stem = p.name.removesuffix(".json")
            try:
                d = date.fromisoformat(stem)
            except ValueError:
                continue
            if d < cut:
                shutil.rmtree(p) if p.is_dir() else p.unlink()
                n += 1
    ledger_f = FORM / "processed.json"
    try:
        ledger = json.loads(ledger_f.read_text())
        keep = {k: v for k, v in ledger.items() if k[:10] >= cut.isoformat()}
        if len(keep) != len(ledger):
            _write_json(ledger_f, keep)
    except (OSError, ValueError):
        pass
    return n


def sync(store: fit.FitStore) -> list[str]:
    """Everything the dashboard does on its timer: plan out, new sets in, old data gone."""
    if not SYNC.parent.is_dir():
        return []
    SYNC.mkdir(exist_ok=True)
    msgs = ingest(store)
    export_plan(store)
    clean()
    return msgs


def _day(s: str) -> date:
    t = date.today()
    if s in ("today", ""):
        return t
    if s == "yesterday":
        return t - timedelta(days=1)
    if s.startswith("-") and s[1:].isdigit():
        return t - timedelta(days=int(s[1:]))
    return date.fromisoformat(s)


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "show"
    d = _day(argv[2]) if len(argv) > 2 else date.today()
    store = fit.FitStore(DATA)
    if cmd == "sync":
        for m in sync(store):
            print(m)
        print("plan exported, inbox processed, old data cleaned.")
    elif cmd == "show":
        print(day_text(store, d))
    elif cmd == "redo":
        msgs = ingest(store, log=False, only=d)
        print("\n".join(msgs) or "nothing in the inbox for that day.")
    elif cmd == "frames":
        dd = SYNC / "inbox" / d.isoformat()
        for f in sorted(dd.glob("*.jpg")) if dd.is_dir() else []:
            print(f)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
