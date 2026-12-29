"""Fitness mode for the Today dashboard (F2 toggles it).

A 12-week home muscle-building / recomposition programme for an adjustable bench, two
3 kg spin-lock dumbbells (~6 kg with all plates on one handle), a wall pull-up station (since 2026-12-14:
a pull-up variation leads every session, optional grease-the-groove on rest days) and bodyweight. Three
full-body sessions A → B → C in rotation over 4 training days, Tue · Thu (35–45 min) · Sat · Sun (45–55 min:
+ an arm/core block,
WEEKEND_EXTRA). A missed day is never skipped, the next training day does it (x on the Workout page switches a
day's session). Optional: posture (Mon), walks (Wed, Fri). 4 days since 2026-12-13 (his call: weekends a bit
longer than weekdays, not full days, since he works on personal stuff then too). Plan v2 (2026-12-13) replaced the old Upper/Lower split, which was
leg-heavy (≈24 leg sets vs 2 shoulder sets a week) and dropped whole muscle groups when a day was missed. A live workout checklist (warm-up, every set
ticks on its own, reps/seconds/minutes, how hard it felt, skip / easier version, notes, rest timer),
an exercise library by muscle group with how-to text and YouTube + written-guide links (o / O), a
4-phase 12-week progression with "ready to progress" and "time for heavier dumbbells" flags, weekly
weight/waist tracking with charts, and nutrition guidance.

Everything is stored in one JSON file (FitStore). Imported by today.py only when the TUI starts.
Content is plain data at the top of this file: edit the dicts to change exercises or the plan.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from rich import box
from rich.console import Group
from rich.markdown import Markdown as RichMarkdown
from rich.table import Table
from rich.text import Text
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import ContentSwitcher, Input, Markdown, OptionList, Static, Tab, Tabs
from textual.widgets.option_list import Option

import personal_config as pc   # personal/fitness-coach.md: the coach's profile of the user

# ================================================================ content
SL = "https://www.strengthlog.com/"
ACE = "https://www.acefitness.org/resources/everyone/exercise-library/"
NHS_WALK = "https://www.nhs.uk/live-well/exercise/walking-for-health/"
NHS_FLEX = "https://www.nhs.uk/live-well/exercise/flexibility-exercises/"
NHS_EAT = "https://www.nhs.uk/live-well/eat-well/"
NIN_GUIDE = "https://www.nin.res.in/dietaryguidelines/"
NHS_STRENGTH = "https://www.nhs.uk/live-well/exercise/strength-exercises/"
NHS_ACTIVITY = "https://www.nhs.uk/live-well/exercise/physical-activity-guidelines-for-adults-aged-19-to-64/"
NHS_NECK = "https://www.nhs.uk/conditions/neck-pain/"

PROGRAM_WEEKS = 12
# weekday -> session. "T" = a training slot: it gets the next full-body session in the rotation (A → B → C),
# so a missed day is never skipped, only moved to the next training day. Never doubled up.
WEEKDAY_SESSION = {0: "MOB", 1: "T", 2: "WALK", 3: "T", 4: "WALK", 5: "T", 6: "T"}
WEEKEND_DAYS = {5, 6}               # Sat / Sun training days add WEEKEND_EXTRA (a bit longer, not a full day)
ROTATION = ["A", "B", "C"]
OPTIONAL = {"MOB", "WALK", "CORE"}  # never counted as missed, not part of weekly completion
PLAN_VERSION = "abc-2026-12-13"     # profile.plan: on first load the programme restarts at week 1 (see _normalize)
PLAN_RESTART = "2026-12-07"         # ... with this Monday as week 1 (so 13 Dec, the first A/B/C day, is week 1)
SESSION_TITLE = {"A": "Full body A", "B": "Full body B", "C": "Full body C", "CORE": "Core + posture (optional)",
                 "MOB": "Rest + optional mobility", "WALK": "Rest + optional walk",
                 "REST": "Rest day", "PRE": "Program not started"}
SESSION_SHORT = {"A": "A", "B": "B", "C": "C", "CORE": "Core", "MOB": "Mob", "WALK": "Walk",
                 "REST": "Rest", "PRE": "–"}
SESSION_TIME = {"A": "35–45 min", "B": "35–45 min", "C": "35–45 min", "CORE": "8–10 min",
                "MOB": "5–8 min", "WALK": "15–25 min"}
WEEKEND_TIME = "45–55 min"          # A / B / C on Sat or Sun, with the extra block
SESSION_FOCUS = {"A": "Chin-ups, chest + back (horizontal push/pull), shoulders, squat, hip thrust, arms, "
                      "hanging abs",
                 "B": "Pull-ups + negatives, shoulders (overhead), chest, single-leg, hamstrings, arms, plank",
                 "C": "Neutral-grip pull-ups, shoulders + posture (rear-delt fly, Y-T), chest, lunges, arms, "
                      "obliques",
                 "CORE": "Abs, spinal stability, neck and shoulder posture",
                 "MOB": "Neck, shoulder blades, spine, hips, hamstrings + optional chin-up practice (GTG)",
                 "WALK": "Easy cardio + posture routine + optional chin-up practice (GTG)"}
# 4 training days (Tue, Thu, Sat, Sun) rotating A → B → C. Weekday = the base session; Sat / Sun add the
# arm (+ core) block below. v2.1 (14 Dec): a vertical pull leads every session (A chin-ups, B pull-ups +
# negatives, C neutral grip); the rows went to 2 sets to pay for it. Back is now the biggest muscle group.
SESSION_EX = {
    "A": ["chinup", "pushup", "row", "pike_pushup", "goblet_squat", "hip_thrust", "knee_raise"],
    "B": ["pullup", "neg_pullup", "chest_row", "decline_pushup", "seated_press", "split_squat", "rdl", "plank"],
    "C": ["neutral_pullup", "cg_pushup", "rear_fly", "lateral_raise", "yt_raise", "reverse_lunge", "sl_rdl",
          "side_plank"],
    "CORE": ["dead_bug", "bird_dog"],
    "WALK": ["brisk_walk"],
}
WEEKEND_EXTRA = {   # inserted before the cool-down when A / B / C falls on Sat or Sun
    "A": ["incline_curl", "lying_triceps"],
    "B": ["hammer_curl", "oh_triceps"],
    "C": ["conc_curl", "kickback", "hollow_hold"],
}


def session_time(t: str, d: date) -> str:
    return WEEKEND_TIME if t in WEEKEND_EXTRA and d.weekday() in WEEKEND_DAYS else SESSION_TIME.get(t, "")


# Short movements done as one tick each (warm-up, cool-down, posture routine). Every one has its
# own how-to and links. guide=None -> O opens a web search for it.
def _mv(name, steps, cues, easier, yt, guide=None):
    return dict(name=name, steps=steps, cues=cues, easier=easier, yt=yt, guide=guide)


MOVES = {
    # ---- warm-up
    "pullapart": _mv("Band pull-apart",
                     ["Stand tall, the band held in front of the chest with straight arms, hands shoulder-width.",
                      "Pull the band apart by moving the hands out to the sides until it touches the chest.",
                      "Squeeze the shoulder blades together for 1 s, then return slowly."],
                     ["Ribs down: don't arch the back.", "Shoulders down, away from the ears.",
                      "Neck long; don't poke the chin forward."],
                     "Hands wider on the band (less tension), or a smaller range.", "band pull apart form",
                     ("StrengthLog: Band pull-apart", SL + "band-pull-apart/")),
    "march": _mv("March in place",
                 ["Stand tall, feet hip-width apart.", "Lift one knee toward hip height, swing the opposite arm.",
                  "Alternate legs at a steady, comfortable rhythm, landing softly."],
                 ["Don't lean back.", "Breathe easily; this is a warm-up, not a sprint."],
                 "Lower knees, or hold a wall for balance.", "march in place warm up"),
    "arms": _mv("Arm circles",
                ["Stand tall with the arms straight out to the sides at shoulder height.",
                 "Make small circles forward, getting gradually bigger.", "Then the same backward."],
                ["Keep the shoulders down, away from the ears.", "Smooth circles, no flinging.",
                 "Stay below any range that pinches the shoulder."],
                "One arm at a time, or smaller circles.", "arm circles warm up"),
    "hinge": _mv("Hip hinge (bodyweight good morning)",
                 ["Hands on hips or crossed on the chest, knees soft.",
                  "Push the hips back; the torso tilts forward with a flat back until you feel the hamstrings.",
                  "Squeeze the glutes to stand tall."],
                 ["The back stays flat; the knees barely bend.",
                  "This rehearses the Romanian deadlift: hips go back, not down."],
                 "Smaller range; hands on the thighs, sliding down to the knees.",
                 "bodyweight good morning exercise form"),
    "bwsquat": _mv("Bodyweight squat",
                   ["Feet shoulder-width apart, toes turned out slightly.", "Sit down and back over 2 s, heels on "
                    "the floor, chest up.", "Stand up over 2 s. Start shallow and go a little deeper each rep."],
                   ["Knees follow the toes.", "Comfortable depth only."], "Hold a door frame; half depth.",
                   "bodyweight squat beginner", ("NHS: Strength exercises (mini squats)", NHS_STRENGTH)),
    "scap": _mv("Shoulder-blade squeezes",
                ["Stand or sit tall, arms relaxed by your sides (or elbows bent at 90°).",
                 "Gently draw the shoulder blades back and slightly down, as if tucking them into your back "
                 "pockets. Hold 2 s.", "Relax fully, then repeat."],
                ["No shrugging toward the ears.", "Don't arch the lower back or push the chin forward.",
                 "Gentle: about half your maximum squeeze."],
                "Smaller squeeze, seated with back support.", "scapular retraction exercise"),
    "chintuck": _mv("Gentle chin tuck",
                    ["Sit or stand tall, looking straight ahead (or lie on your back, head on the floor).",
                     "Glide the head straight back, as if making a double chin. Keep your eyes level; don't nod.",
                     "Hold 3–5 s, feeling a mild stretch at the base of the skull, then relax."],
                    ["Small movement: the head slides back, it doesn't tilt down.",
                     "Never force it or push into pain, tingling or dizziness. Stop and get it checked if any of "
                     "those happen."],
                    "Lie on your back and just press the back of the head gently into a folded towel.",
                    "chin tuck exercise physiotherapy", ("NHS: Neck pain (exercises and advice)", NHS_NECK)),
    "wallslide": _mv("Wall slide",
                     ["Stand with your back against a wall, feet a step forward, knees soft.",
                      "Lower back gently flat, head near the wall without forcing it back.",
                      "Arms in a 'W' (elbows bent, forearms against or near the wall).",
                      "Slide the arms up the wall toward a 'Y', only as far as you can without pain or the lower "
                      "back arching, then slide back down, squeezing the shoulder blades down."],
                     ["Ribs down; don't arch to get higher.", "Shoulders away from the ears.",
                      "Range comes with time: never force it."],
                     "Do it facing the wall with forearms on it, sliding up; or lie on the floor (floor angels).",
                     "wall slides exercise shoulder mobility"),
    # ---- cool-down + posture
    "walkabout": _mv("Easy walk around",
                     ["Walk slowly around the room, shoulders loose, breathing slowing down.",
                      "Shake out the arms and legs."],
                     ["Let the heart rate come down before you stretch."], "Stand and breathe slowly.",
                     "cool down after workout walking"),
    "catcow": _mv("Cat-cow",
                  ["On hands and knees: hands under shoulders, knees under hips.",
                   "Breathe in: let the belly drop, lift the chest and tailbone (cow).",
                   "Breathe out: round the back up, tuck the chin and tailbone (cat)."],
                  ["Move through the whole spine, slowly.", "No forcing at the ends; keep the neck relaxed."],
                  "Do it seated on a chair, hands on the knees.", "cat cow stretch how to"),
    "openbook": _mv("Open book (upper-back rotation)",
                    ["Lie on your side, hips and knees bent at 90°, arms straight out in front, palms together.",
                     "Lift the top arm and rotate it open to the other side, following it with your eyes.",
                     "Stop at a comfortable stretch through the chest and upper back, then return."],
                    ["Knees stay together and on the floor.", "Breathe out as you open.",
                     "Pillow under the head keeps the neck neutral."],
                    "Smaller rotation.", "open book stretch thoracic rotation"),
    "hamstretch": _mv("Gentle hamstring stretch",
                      ["Lie on your back with one knee bent, foot flat. Loop a towel around the other foot.",
                       "Raise that leg, knee slightly bent, until you feel a mild stretch behind the thigh. Hold, "
                       "breathing slowly. (Or: heel on a low step, flat back, hinge forward from the hips.)"],
                      ["Mild tension only: no forced toe-touching and no bouncing.",
                       "Don't round the back to get further; the hips do the moving.",
                       "Tingling down the leg means ease off."],
                      "Bend the knee more, or lower the leg.", "lying hamstring stretch with towel",
                      ("NHS: Flexibility exercises", NHS_FLEX)),
    "hipflexor": _mv("Hip flexor stretch",
                     ["Kneel on one knee (cushion under it), the other foot flat in front.",
                      "Tuck the pelvis by squeezing the glute of the kneeling side.",
                      "Shift the hips gently forward until you feel the front of that hip. Hold."],
                     ["No arching of the lower back; the movement is small.",
                      "Hours of sitting shorten this area: daily, gentle beats occasional and hard."],
                     "Do it standing in a split stance, holding a wall.", "half kneeling hip flexor stretch"),
    "chest": _mv("Doorway chest stretch",
                 ["Forearm on a door frame, elbow at or just below shoulder height.",
                  "Step forward through the doorway until you feel a stretch across the chest. Hold, then switch."],
                 ["Gentle: never push into shoulder pain or tingling in the hand.", "Chin level, don't poke forward."],
                 "Elbow lower, smaller step.", "doorway chest stretch"),
    # ---- pull-up station (added 2026-12-14)
    "scappull": _mv("Scapular pull-up (on the bar)",
                    ["Hang from the pull-up bar, hands shoulder-width, arms straight.",
                     "Without bending the elbows, pull the shoulder blades down and slightly back: the body rises "
                     "2–5 cm. Hold 1 s.",
                     "Relax back to a full hang under control."],
                    ["Elbows stay straight; it's a small movement.", "Shoulders pull away from the ears.",
                     "Stop if the shoulder pinches."],
                    "Feet on a sturdy chair taking some of the weight, or just a 10 s hang.",
                    "scapular pull up form", ("StrengthLog: Pull-up", SL + "pull-up/")),
    "deadhang": _mv("Dead hang",
                    ["Hang from the bar with a shoulder-width overhand grip, arms straight, feet off the floor "
                     "(bend the knees if the bar is low).",
                     "Let the body lengthen, shoulders active (not jammed into the ears), and breathe slowly.",
                     "Step down onto a stool or chair, don't drop."],
                    ["Gentle: stop at any shoulder pinch or tingling in the hands.",
                     "Build the time slowly; grip gives out first, which is normal."],
                    "Feet on a chair taking part of the weight.", "dead hang benefits form",
                    ("StrengthLog: Pull-up", SL + "pull-up/")),
}

# Routines = groups of MOVES, each move ticked once. (title, [(move id, dose)])
ROUTINES = {
    "warmup": ("Warm-up · 5–6 min", [("march", "60 s"), ("arms", "30 s (15 s forward, 15 s back)"),
                                     ("hinge", "10 reps"), ("bwsquat", "10 reps"), ("scap", "10 reps"),
                                     ("chintuck", "8 gentle reps"), ("wallslide", "8 reps"),
                                     ("scappull", "6 reps")]),
    "cooldown": ("Cool-down · 5–6 min", [("walkabout", "60 s"), ("deadhang", "2 × 20–40 s"),
                                         ("catcow", "8 slow reps"),
                                         ("hamstretch", "25 s per leg"), ("hipflexor", "25 s per side"),
                                         ("openbook", "6 per side"), ("chest", "20–30 s per side")]),
    "posture": ("Daily posture & mobility · 5–8 min", [("chintuck", "2 × 8"), ("wallslide", "2 × 10"),
                                                       ("catcow", "1 × 10"), ("hamstretch", "25 s each leg"),
                                                       ("hipflexor", "25 s each side")]),
}
ROUTINE_INTRO = {
    "warmup": "Before every strength workout. It warms you up, wakes up the shoulder blades and neck muscles "
              "(this covers the daily posture moves on training days) and rehearses the hinge and squat. It "
              "should feel easy. Then do 1 lighter warm-up set of your first exercise.",
    "cooldown": "After every strength workout: let the heart rate settle, then gentle stretches for the hips, "
                "hamstrings, upper back and chest (the areas long sitting tightens). Mild tension, never pain; "
                "no bouncing.",
    "posture": "For the long sitting days (neck, rounded shoulders, tight hips and hamstrings). Optional on rest "
               "days; on training days the warm-up and cool-down already contain it. Small, gentle, controlled. "
               "Never force a neck movement or do chin tucks through pain.",
}
# Order of a session: "@routine" or an exercise id.
SESSION_FLOW = {
    "A": ["@warmup", *SESSION_EX["A"], "@cooldown"],
    "B": ["@warmup", *SESSION_EX["B"], "@cooldown"],
    "C": ["@warmup", *SESSION_EX["C"], "@cooldown"],
    "CORE": [*SESSION_EX["CORE"], "@posture"],
    "MOB": ["gtg", "@posture"],
    "WALK": ["brisk_walk", "gtg", "@posture"],
}
COACH_DIR = Path.home() / "jawahar" / "fitness"   # the Coach page's Claude runs here (own CLAUDE.md, own sessions)

FEELS = ["", "hard", "right", "easy"]
FEEL_STYLE = {"hard": "bold #f7768e", "right": "bold #9ece6a", "easy": "bold #7dcfff", "": "dim"}
MODES = ["", "easier", "skip"]      # per exercise per day: as planned / did the easier version / skipped
REP_UNITS = {"reps", "reps/side", "reps/arm", "reps/leg"}
TIME_UNITS = {"sec", "sec/side"}


def _ex(name, muscles, equip, unit, lo, hi, sets, cap, step, steps, mistakes, breathing, easier, harder,
        guide, yt, rest="60–90 s between sets", warmset="", fixed=False):
    """lo–hi = the prescribed range, sets = prescribed working sets, cap = when it's too easy to add reps.
    fixed=True: always the prescribed sets, also in weeks 1–2 and with 'Hold at 2 sets' (low-rep pull-up work,
    where many short sets is the point)."""
    return dict(name=name, muscles=muscles, equip=equip, unit=unit, lo=lo, hi=hi, sets=sets, cap=cap,
                step=step, steps=steps, mistakes=mistakes, breathing=breathing, easier=easier,
                harder=harder, guide=guide, yt=yt, rest=rest, warmset=warmset, fixed=fixed)


CHAIR = "Wooden chair, checked for wobble and pushed against a wall"   # old plan; only in alternatives now
DB2, DB1 = "Two 3 kg dumbbells", "One 3 kg dumbbell"
DB6 = "One handle with all the plates (~6 kg), collars spun tight"
BENCH = "Adjustable bench (ladder pin fully seated, pushed down before you get on)"
BAND = "Resistance band with handles, anchored low in a closed door or round a heavy furniture leg"
BAND_HI = ("Resistance band with handles, anchored at face height or a little above (a side D-ring of the pull-up "
           "station, a door anchor or a solid post)")
PULL = ("Wall pull-up station, in pull-up mode (hooks locked, no wobble); jump up or step off the stool to grab "
        "the bar")
PULL_N = "Wall pull-up station: the two hanging handles (palms facing each other)"

EXERCISES = {
    # ------------------------------------------------------------ exercises (plan v1 groups; see SESSION_EX for v2)
    "pushup": _ex(
        "Push-up (or incline push-up)", "Chest, shoulders, triceps", "Floor, or a wall / kitchen counter",
        "reps", 8, 15, 3, 20, 1,
        ["Pick the level where you can do at least 8 clean reps: wall → kitchen counter → floor on knees → "
         "floor on toes. Use a fixed surface, never a loose chair.",
         "Hands slightly wider than the shoulders, fingers forward.",
         "Body straight from head to heels (or knees): squeeze the glutes, brace the stomach.",
         "Lower the chest between the hands, elbows about 45° from the body.",
         "Push the floor away to straight arms; let the shoulder blades spread a little at the top."],
        ["Hips sagging or piking up.", "Elbows flared straight out to the sides.",
         "Head poking forward to reach the floor (a forward-head habit: keep the neck long).",
         "Half reps."],
        "Breathe in going down, out pushing up. Stop each set with 1–3 clean reps left in you.",
        "Go one level higher (counter or wall). If the shoulder pinches, tuck the elbows more and shorten the "
        "range; if the wrists ache, grip the dumbbell handles on the floor (only if they can't roll).",
        ["3 s lowering + a 1 s pause just above the floor.",
         "Next level down: counter → floor on knees → floor on toes.",
         "Feet on the flat bench (decline push-up).",
         "Archer push-ups (shift the weight to one arm), on an incline first."],
        ("StrengthLog: Push-up", SL + "push-up/"), "push up proper form beginner progression",
        warmset="1 easy set of 5 on the wall or counter first."),
    "row": _ex(
        "One-arm Bench Row", "Lats, rhomboids, biceps", f"{DB6} + {BENCH.lower()}",
        "reps/arm", 12, 15, 2, 20, 1,   # 3 -> 2 sets on 14 Dec: chin-ups took over the pulling volume in A
        ["Flat bench. Put the same-side knee and hand on the bench, the other foot on the floor out to the side.",
         "Hinge to a flat back, about 45° or lower; neck long, eyes on the floor slightly ahead.",
         "Let the dumbbell hang straight below the shoulder.",
         "Pull the elbow back toward your hip, squeezing the shoulder blade back. Pause 1 s.",
         "Lower over 2–3 s until the arm is straight. Finish all reps, then switch arms."],
        ["Twisting the torso open to swing the weight up.", "Shrugging the shoulder up toward the ear.",
         "Rounding the back.", "Looking forward and cranking the neck up."],
        "Breathe out as you pull, in as you lower. Think 'elbow to back pocket', not 'hand to chest'.",
        "3 kg instead of 6 kg, or a smaller range. Lower back complains: chest-supported row (face down on the "
        "incline) instead.",
        ["2 s squeeze at the top + 3 s lowering.",
         "1½ reps: pull all the way, lower halfway, pull again, lower fully.",
         "Both dumbbells together in the working hand (6 kg), only if the grip is secure.",
         "Heavier dumbbells: rows are usually the first exercise to outgrow 3 kg."],
        ("StrengthLog: Dumbbell row", SL + "dumbbell-row/"), "one arm dumbbell row bench",
        warmset="1 easy set of 8 with a 1 s squeeze to find the shoulder blade."),
    "floor_press": _ex(
        "Dumbbell Floor Press", "Chest, triceps", f"{DB2}, floor or mat", "reps", 12, 20, 3, 25, 1,
        ["Lie on your back on the floor (mat or carpet), knees bent, feet flat.",
         "Hold a dumbbell in each hand, upper arms on the floor at about 45° from your body, forearms vertical.",
         "Press both dumbbells up over your chest until the arms are straight (don't snap the elbows).",
         "Lower slowly until the upper arms touch the floor lightly. Pause 1 s, then press again."],
        ["Elbows flared out to 90°: keep them at about 45°.", "Bouncing the elbows off the floor.",
         "Arching the lower back off the floor.", "Dumbbells drifting back toward the face."],
        "Breathe in as you lower, out as you press. Shoulder blades gently back and down into the floor.",
        "Tuck the elbows closer (about 30°) or turn the palms to face each other if the shoulders feel "
        "pinchy. Shorten the range.",
        ["3 s lowering + a 2 s pause on the floor on every rep.",
         "Single-arm floor press: the other hand on your stomach; your core has to stop you rolling.",
         "1½ reps: lower, press halfway, lower, press all the way.",
         "Pair it with harder push-up levels; 3 kg runs out fast here."],
        ("StrengthLog: Dumbbell floor press", SL + "dumbbell-floor-press/"), "dumbbell floor press form"),
    "lateral_raise": _ex(
        "Dumbbell Lateral Raise", "Side deltoids", DB2, "reps", 15, 20, 3, 25, 1,
        ["Stand tall with the dumbbells at your sides, elbows slightly bent, leaning forward a little.",
         "Raise the arms out to the sides, leading with the elbows, to shoulder height (no higher).",
         "Pause for 1 s at the top.", "Lower over 3 s."],
        ["Shrugging the shoulders up.", "Swinging the body to throw the weights up.",
         "Raising above shoulder height into a pinch.", "Bending the elbows more and more."],
        "Breathe out as you raise, in as you lower. Push the dumbbells out to the walls, not up to the ceiling.",
        "No weight at all (slow, controlled raises), or one arm at a time. Raise slightly in front of the body "
        "(about 30° forward) if the shoulders pinch; shorten the range.",
        ["3 s lowering + a 2 s hold at the top.", "1½ reps: up, halfway down, up, all the way down.",
         "Lean-away single-arm raise: hold a door frame and lean away from it."],
        ("StrengthLog: Dumbbell lateral raise", SL + "dumbbell-lateral-raise/"), "dumbbell lateral raise form",
        rest="45–60 s"),
    "curl": _ex(
        "Dumbbell Bicep Curl", "Biceps", DB2, "reps", 12, 20, 2, 25, 1,
        ["Stand tall, dumbbells at your sides, palms facing forward.", "Keep the elbows pinned to your sides.",
         "Curl the dumbbells up without swinging, then squeeze the biceps.",
         "Lower over 3 s until the arms are fully straight."],
        ["Swinging the torso to lift the weight.", "Elbows drifting forward.", "Half reps.",
         "Letting the weight drop."],
        "Breathe out as you curl, in as you lower. Only the forearm moves: the elbow is a fixed hinge.",
        "Alternate arms, or sit on the chair. If the wrists ache, use a hammer grip.",
        ["3 s lowering + a 2 s pause halfway up.", "1½ reps.",
         "Single-arm curl holding both dumbbells (6 kg), only if the grip is secure."],
        ("StrengthLog: Dumbbell curl", SL + "dumbbell-curl/"), "dumbbell bicep curl form beginner",
        rest="45–60 s"),
    "lying_triceps": _ex(
        "Lying Dumbbell Triceps Extension", "Triceps", f"{DB2} + flat bench (or the floor)", "reps", 12, 15, 2, 20,
        1,
        ["Lie on your back on the flat bench, feet on the floor. A dumbbell in each hand, arms straight above "
         "the shoulders, palms facing each other.",
         "Keep the upper arms still and pointing up.",
         "Bend the elbows to lower the dumbbells slowly beside your head (toward the ears).",
         "Straighten the arms to lift them back up and squeeze the triceps."],
        ["Upper arms swinging back and forth (it turns into a press).", "Elbows flaring wide.",
         "Lowering fast toward your head: control it.", "Arching the back."],
        "Breathe in as you lower, out as you extend. Comfortable range: stop where the elbows feel fine.",
        "Shorter range; one arm at a time with the other hand supporting the working elbow.",
        ["3 s lowering + a pause in the stretch.", "Both dumbbells held together in two hands (6 kg).",
         "Close-grip push-ups (incline first)."],
        ("ACE exercise library (search: lying triceps extension)", ACE), "lying dumbbell triceps extension floor",
        rest="45–60 s"),
    # ------------------------------------------------------------ legs
    "goblet_squat": _ex(
        "Goblet Squat", "Quads, glutes", DB6, "reps", 12, 15, 3, 25, 1,
        ["Hold the loaded handle vertically against your chest with both hands, elbows pointing down.",
         "Feet about shoulder-width, toes turned out slightly.",
         "Sit down between the hips: chest up, heels down, knees out over the toes.",
         "Go as deep as you can with heels flat and a neutral back (thighs about parallel is plenty).",
         "Push the floor away to stand; squeeze the glutes at the top."],
        ["Heels lifting.", "Knees caving inward.", "Lower back rounding at the bottom: stop a bit higher.",
         "Dropping fast and bouncing out of the bottom."],
        "Breathe in and brace on the way down, out as you stand. Controlled depth beats deep and sloppy.",
        "Box squat: sit lightly onto the flat bench and stand back up. Or 3 kg, or no weight.",
        ["3 s lowering + a 2 s pause at the bottom.",
         "1½ reps: down, halfway up, down again, all the way up.",
         "Both dumbbells at the chest (6 kg).",
         "Move the load to single-leg work (split squats) when 3 kg feels like nothing."],
        ("StrengthLog: Goblet squat", SL + "goblet-squat/"), "dumbbell goblet squat form beginner",
        warmset="The warm-up squats count; add 5 slow reps with the dumbbell if you like."),
    "reverse_lunge": _ex(
        "Reverse Lunge", "Quads, glutes", f"{DB2} (or one, with a hand on the wall)", "reps/leg",
        10, 12, 3, 15, 1,
        ["Stand tall with a dumbbell in each hand (or one dumbbell, the other hand on a wall for balance).",
         "Step one foot back about two feet, landing on the ball of the foot.",
         "Lower until both knees are about 90°; the back knee hovers above the floor.",
         "Weight in the front heel, torso upright.",
         "Push through the front foot to step back up. All reps on one leg, then switch."],
        ["Front knee collapsing inward.", "Stepping back too short, so the front knee shoots forward.",
         "Slamming the back knee into the floor.", "Pulling yourself up on the wall: it's for balance only."],
        "Breathe in on the way down, out as you push up. Hips square, like headlights pointing forward.",
        "Shorter range, or a static split squat (stay in the split stance, just go up and down).",
        ["Both dumbbells in hand + 3 s lowering and a 1 s pause at the bottom.",
         "Deficit reverse lunge: front foot on a thick book or the bottom stair.",
         "Free-standing with both dumbbells."],
        ("StrengthLog: Lunge (reverse lunge variation)", SL + "lunge/"), "dumbbell reverse lunge form"),
    "rdl": _ex(
        "Dumbbell Romanian Deadlift", "Hamstrings, glutes", DB2, "reps", 12, 15, 3, 20, 1,
        ["Feet hip-width, dumbbells in front of the thighs, knees soft.",
         "Push the hips back, as if closing a car door with your butt. Dumbbells slide down close to the legs.",
         "Back flat, neck in line with the spine (eyes on the floor a metre ahead).",
         "Lower until you feel a strong hamstring stretch (often around the knees or upper shin; with tight "
         "hamstrings that's normal, don't chase depth).",
         "Drive the hips forward to stand and squeeze the glutes."],
        ["Rounding the back to reach lower.", "Bending the knees until it becomes a squat.",
         "Dumbbells drifting away from the legs.", "Leaning back at the top."],
        "Breathe in and brace before lowering, out as you stand. Hips move, knees barely change.",
        "Lower only to just above the knees. Practise the hinge with a broomstick along the spine.",
        ["3 s lowering + a 1 s pause at the bottom.",
         "B-stance RDL: one foot slightly back on its toes, most of the weight on the front leg.",
         "Single-leg RDL (see Sunday)."],
        ("StrengthLog: Dumbbell Romanian deadlift", SL + "dumbbell-romanian-deadlift/"),
        "dumbbell romanian deadlift form beginner",
        warmset="The warm-up hip hinges count; do 5 more with the dumbbells if the back feels stiff."),
    "glute_bridge": _ex(
        "Glute Bridge", "Glutes, hamstrings", f"{DB2} (optional), floor or mat", "reps", 15, 20, 3, 25, 1,
        ["Lie on your back, knees bent, feet flat and hip-width apart, heels a hand's length from the glutes.",
         "Optional: rest both dumbbells on the hip bones.",
         "Tuck the pelvis slightly, then push through the heels and lift until shoulders, hips and knees line up.",
         "Squeeze the glutes 1–2 s at the top.", "Lower slowly."],
        ["Over-arching the lower back at the top: stop when the body is straight.",
         "Pushing through the toes.", "Knees falling in or out.", "Rushing the reps."],
        "Breathe out as you lift, in as you lower. Ribs down: the glutes do it, not the lower back.",
        "Lift only halfway. If the hamstrings cramp, bring the feet closer.",
        ["Both dumbbells on the hips + a 3 s squeeze at the top.",
         "Single-leg glute bridge.", "Feet raised on the bed edge.",
         "Single-leg hip thrust with the shoulders on the sofa."],
        ("StrengthLog: Glute bridge", SL + "glute-bridge/"), "glute bridge proper form", rest="45–60 s"),
    "calf_raise": _ex(
        "Standing Calf Raise", "Calves", f"{CHAIR} or a wall, for balance", "reps", 20, 20, 3, 25, 1,
        ["Stand tall, feet hip-width, fingertips on the chair or wall for balance.",
         "Rise onto the balls of the feet as high as you can.",
         "Pause 1–2 s at the top.", "Lower slowly until the heels touch the floor."],
        ["Bouncing quickly.", "Rolling onto the outside of the feet.", "Bending the knees to cheat."],
        "Breathe normally. Big toe and second toe press down; heels rise straight up.",
        "Smaller range, or both hands on the chair.",
        ["Heels off the edge of a stair (hold the rail) for more range.",
         "Single-leg calf raise, holding the chair.", "Single-leg with a dumbbell in the free hand."],
        ("ACE exercise library (search: calf raise)", ACE), "standing calf raise proper form", rest="30–45 s"),
    "dead_bug": _ex(
        "Dead Bug", "Core stability (deep abs)", "Floor or mat", "reps/side", 10, 10, 2, 12, 1,
        ["Lie on your back, arms pointing at the ceiling, hips and knees bent at 90° (tabletop).",
         "Press the lower back gently into the floor.",
         "Slowly reach one arm overhead and straighten the opposite leg, hovering it above the floor.",
         "Return, then switch sides. One rep per side."],
        ["Lower back arching off the floor.", "Moving fast.", "Holding your breath.",
         "Moving the same-side arm and leg."],
        "Breathe out slowly as you reach, in as you return. If the back lifts, shorten the reach.",
        "Legs only (heel taps to the floor, knee bent), arms resting.",
        ["3 s reach + a 2 s pause at full extension.", "Hold one 3 kg dumbbell in both hands, arms up.",
         "Straight arms and legs the whole time."],
        ("StrengthLog: Dead bug", SL + "dead-bug/"), "dead bug exercise form beginner", rest="30–45 s"),
    # ------------------------------------------------------------ more upper body
    "bent_row": _ex(
        "Bent-over Dumbbell Row", "Lats, rhomboids, upper back", DB2, "reps", 15, 20, 3, 25, 1,
        ["Feet hip-width, a dumbbell in each hand, knees soft.",
         "Hinge forward to about 45° (or lower) with a flat back; arms hang under the shoulders.",
         "Neutral neck: eyes on the floor, a little ahead of your feet. Don't look forward.",
         "Pull both elbows back toward the hips, squeezing the shoulder blades together. Pause 1 s.",
         "Lower over 2–3 s."],
        ["Standing up more and more as the set goes on.", "Shrugging toward the ears.",
         "Jerking the weights with the lower back.", "Craning the neck up."],
        "Breathe out as you pull, in as you lower. The torso stays still; only the arms and shoulder blades move.",
        "Chair-supported single-arm row (Tuesday's version) if the lower back tires.",
        ["2 s squeeze + 3 s lowering.", "Pause rows: 3 s hold at the top.",
         "Single-arm row holding both dumbbells (6 kg).", "Heavier dumbbells."],
        ("StrengthLog: Dumbbell row (bent-over variation)", SL + "dumbbell-row/"),
        "bent over dumbbell row form neutral neck",
        warmset="1 easy set of 8 with a long pause at the top."),
    "incline_pushup": _ex(
        "Incline Push-up", "Chest, shoulders, triceps", "A wall or kitchen counter (fixed, not a chair)", "reps",
        10, 15, 3, 20, 1,
        ["Hands on a fixed surface (wall or kitchen counter), slightly wider than the shoulders. Not an "
         "unsecured chair.",
         "Walk the feet back until the body is straight from head to heels.",
         "Lower the chest toward the edge, elbows about 45° from the body.", "Push back to straight arms."],
        ["Hips sagging or piking.", "Elbows flared straight out.", "Half reps.", "Head poking forward."],
        "Breathe in going down, out pushing up. Glutes squeezed, stomach braced: one plank.",
        "Higher surface (the wall is the easiest).",
        ["Lower surface: counter → stairs → floor.", "3 s lowering + a pause near the edge.",
         "Floor push-ups (knees first)."],
        ("StrengthLog: Incline push-up", SL + "incline-push-up/"), "incline push up form counter"),
    "snow_angel": _ex(
        "Prone Reverse Snow Angel", "Rear deltoids, upper back", "Floor or mat, folded towel under the forehead",
        "reps", 10, 12, 2, 15, 1,
        ["Lie face down, forehead resting on a folded towel (neck neutral, not lifted).",
         "Arms by your sides, palms down, hovering just off the floor.",
         "Squeeze the shoulder blades back and down, then sweep the arms out to the sides and overhead in a "
         "wide arc, only as far as is comfortable.",
         "Sweep back down to your sides. Slow and controlled the whole way."],
        ["Lifting the head or chest high (it strains the neck and lower back).",
         "Shrugging the shoulders up.", "Rushing the arc.", "Forcing the overhead part into a pinch."],
        "Breathe steadily. Think 'shoulders away from the ears' the whole time.",
        "Smaller arc (stop at shoulder level), or just hold 'Y' and 'T' positions for 3 s each.",
        ["2 s pause at the top and bottom of every arc.", "Thumbs pointing up.",
         "Hold a light water bottle or a 3 kg dumbbell in each hand only once 12 smooth reps are easy."],
        ("ACE exercise library (search: prone snow angel)", ACE), "prone reverse snow angel exercise",
        rest="45–60 s"),
    "hammer_curl": _ex(
        "Dumbbell Hammer Curl", "Biceps, brachialis, forearms", DB2, "reps", 12, 15, 3, 20, 1,
        ["Stand tall, dumbbells at your sides, palms facing each other.",
         "Elbows close to the torso.", "Curl up without swinging, keeping the palms facing each other.",
         "Lower over 3 s."],
        ["Swinging.", "Elbows drifting forward or out.", "Half reps."],
        "Breathe out as you curl, in as you lower.",
        "Alternate arms or sit on the chair.",
        ["3 s lowering + a pause halfway.", "Cross-body hammer curls.",
         "Single-arm with both dumbbells (6 kg) if the grip is secure."],
        ("StrengthLog: Hammer curl", SL + "hammer-curl/"), "dumbbell hammer curl form", rest="45–60 s"),
    "cg_floor_press": _ex(
        "Close-grip Dumbbell Floor Press", "Chest, triceps", f"{DB2}, floor or mat", "reps", 12, 15, 2, 20, 1,
        ["Lie on your back, knees bent. Hold the dumbbells together over the chest, palms facing each other.",
         "Lower them to the chest with the elbows close to the body (not flared).",
         "Upper arms touch the floor lightly. Press back up, keeping the dumbbells together."],
        ["Elbows flaring out.", "Bouncing off the floor.", "Losing the dumbbell contact."],
        "Breathe in as you lower, out as you press. Squeeze the dumbbells together for extra chest work.",
        "Smaller range or a little wider grip.",
        ["3 s lowering + 2 s pause on the floor.", "Single-arm close-grip press.",
         "Close-grip push-ups on an incline."],
        ("ACE exercise library (search: close grip press)", ACE), "close grip dumbbell floor press",
        rest="45–60 s"),
    "scap_pushup": _ex(
        "Scapular Push-up", "Serratus anterior, shoulder-blade control", "Wall, counter or floor", "reps",
        10, 12, 2, 15, 1,
        ["Get into a push-up position on the wall, counter, or floor (knees or toes).",
         "Keep the elbows straight the whole time.",
         "Let the chest sink slightly so the shoulder blades move together (no elbow bend).",
         "Push the floor away so the shoulder blades spread apart and the upper back rounds slightly.",
         "Small movement, slow and controlled."],
        ["Bending the elbows (it becomes a push-up).", "Sagging hips.", "Forcing the range.",
         "Dropping the head."],
        "Breathe out as you push away. The only thing moving is the shoulder blades.",
        "On the wall, with a smaller range.",
        ["Lower incline (counter → floor on knees → floor on toes).", "2 s hold in the pushed-away position.",
         "From a forearm plank."],
        ("ACE exercise library (search: scapular push-up)", ACE), "scapular push up form", rest="45–60 s"),
    # ------------------------------------------------------------ single-leg + core
    "split_squat": _ex(
        "Bulgarian Split Squat", "Quads, glutes", f"{BENCH}; dumbbells optional", "reps/leg", 8, 12, 3, 15, 1,
        ["Stand a big step in front of the flat bench, facing away, and put the top of the rear foot on it.",
         "Front foot flat, far enough forward that the front shin stays roughly vertical at the bottom.",
         "Lower straight down until the back knee hovers just above the floor.",
         "Push through the front heel to rise. All reps on one leg, then switch."],
        ["Front heel lifting.", "Knee caving inward.", "Front foot too close (knee shoots far past the toes).",
         "Bouncing off the bottom.", "Stepping up onto the bench end: only the rear foot rests on it."],
        "Breathe in on the way down, out as you rise. Torso tall; a slight lean forward works the glutes more.",
        "Both feet on the floor (static split squat), a hand on the wall. Or a shorter range.",
        ["3 kg in each hand.", "6 kg goblet (loaded handle at the chest).", "3 s lowering + 1 s pause.",
         "1½ reps."],
        ("StrengthLog: Bulgarian split squat", SL + "bulgarian-split-squat/"), "bulgarian split squat bench form",
        warmset="1 easy set of 5 per leg, bodyweight."),
    "sl_rdl": _ex(
        "Single-leg Romanian Deadlift", "Hamstrings, glutes, balance",
        f"{DB6} (opposite hand) + a wall", "reps/leg", 10, 12, 2, 15, 1,
        ["Stand side-on to a wall with the fingertips of the nearer hand on it. Shift your weight onto the leg "
         "farther from the wall; the loaded handle hangs from the hand on that side.",
         "Soft knee on the standing leg. Hinge at the hip: torso tilts forward as the free leg reaches back, "
         "in a straight line with the body.",
         "Hips stay square to the floor (don't let the free hip open up).",
         "Lower until you feel the standing hamstring stretch, then drive the hip forward to stand."],
        ["Rounding the back.", "The free hip twisting open.", "Locking the standing knee straight.",
         "Going lower than the hamstrings allow."],
        "Breathe in as you hinge, out as you stand. Start with no dumbbell until the balance is steady.",
        "Kickstand (B-stance) RDL: the back foot's toes stay on the floor for balance.",
        ["Dumbbell in the hand opposite the standing leg.", "3 s lowering + a pause at the bottom.",
         "Free-standing, then a dumbbell in each hand."],
        ("ACE exercise library (search: single leg deadlift)", ACE), "single leg romanian deadlift supported"),
    "slow_squat": _ex(
        "Slow-tempo Bodyweight Squat", "Quads, glutes", "Bodyweight", "reps", 12, 12, 2, 15, 1,
        ["Feet shoulder-width, arms forward or hands at the chest.",
         "Lower over about 3 s (count it), heels down, chest up.",
         "Pause 1 s at your comfortable bottom position.", "Stand up in 1–2 s."],
        ["Rushing the lowering.", "Heels lifting.", "Knees caving."],
        "Breathe in as you lower, out as you stand. Slow reps make bodyweight hard.",
        "Shallower range; touch the chair with your glutes at the bottom.",
        ["4–5 s lowering + a 3 s pause.", "Hold a dumbbell at the chest.", "1½ reps."],
        ("StrengthLog: Air squat", SL + "air-squat/"), "tempo bodyweight squat 3 second"),
    "ham_walkout": _ex(
        "Hamstring Walkout", "Hamstrings, glutes", "Floor or mat", "reps", 6, 8, 2, 10, 1,
        ["Lie on your back and lift into a glute bridge.",
         "Holding the hips up, walk the heels out in small steps until the legs are almost straight "
         "(only as far as you can keep the hips up).",
         "Walk the heels back in, still holding the bridge. That's one rep."],
        ["Hips dropping as the heels walk out.", "Big steps (they cramp the hamstrings).",
         "Arching the lower back."],
        "Breathe steadily. Small steps, glutes tight, ribs down.",
        "Walk out only halfway, or lower the hips between reps. If a hamstring cramps, stop and stretch it.",
        ["Walk out further.", "Slower steps.", "Single-leg hold at the far point (advanced)."],
        ("Web: hamstring walkout how-to", "https://duckduckgo.com/?q=hamstring+walkout+exercise+how+to"),
        "hamstring walkout exercise glute bridge", rest="60 s"),
    "side_plank": _ex(
        "Side Plank", "Obliques, core", "Floor or mat", "sec/side", 20, 30, 2, 45, 5,
        ["Lie on your side, elbow under the shoulder, forearm on the floor.",
         "Knees bent (easier) or legs straight and stacked.",
         "Lift the hips so the body is straight from head to knees (or feet). Hold.",
         "Switch sides."],
        ["Hips sagging.", "Rolling forward or back.", "Shrugging the shoulder up to the ear."],
        "Breathe slowly through the hold. Stop when the hips start to sag.",
        "Bent-knee side plank, or a side plank against the wall standing.",
        ["Straight legs.", "Top leg lifted.", "Slow hip dips (10 per side).",
         "Don't go past 45 s: make it harder instead."],
        ("StrengthLog: Side plank", SL + "side-plank/"), "side plank beginner bent knee", rest="30–45 s"),
    "bird_dog": _ex(
        "Bird Dog", "Core, spinal stabilisers, glutes", "Floor or mat", "reps/side", 10, 10, 2, 12, 1,
        ["On hands and knees: hands under shoulders, knees under hips, back flat, neck neutral.",
         "Slowly reach one arm forward and the opposite leg back until both are level with the body.",
         "Pause 2 s without the hips tilting.", "Return and switch sides. One rep per side."],
        ["Arching the back or lifting the leg too high.", "Hips rotating.", "Rushing.",
         "Lifting the head to look forward."],
        "Breathe out as you reach. Imagine a glass of water balanced on your lower back.",
        "Move only the leg, or only the arm.",
        ["3 s hold at full reach.", "Elbow-to-knee crunch under the body between reps.",
         "Hold a 3 kg dumbbell in the reaching hand."],
        ("ACE exercise library (search: bird dog)", ACE), "bird dog exercise form", rest="30–45 s"),
    # ------------------------------------------------------------ plan v2 (bench + bands), 2026-12-13
    "pike_pushup": _ex(
        "Pike Push-up", "Shoulders (front and side), triceps, upper chest", "Floor (later: feet on the bench)",
        "reps", 6, 10, 3, 12, 1,
        ["Start in a push-up position, then walk the feet in and lift the hips high: an upside-down V.",
         "Hands slightly wider than the shoulders, head between the arms, looking at your feet.",
         "Bend the elbows to lower the top of the head toward the floor, a little in front of the hands.",
         "Press back up to straight arms, pushing the floor away."],
        ["Hips dropping (it turns into a normal push-up).", "Elbows flared straight out.",
         "Crashing the head into the floor: lower slowly.", "Cranking the neck to look forward."],
        "Breathe in on the way down, out as you press. Neck long, no pain: shoulder pinch = shorten the range.",
        "Hands on the bench (incline pike), or a smaller range.",
        ["Feet on the flat bench (elevated pike).", "3 s lowering + 1 s pause just above the floor.",
         "Deficit: hands on two books."],
        ("ACE exercise library (search: pike push-up)", ACE), "pike push up form beginner"),
    "hip_thrust": _ex(
        "Hip Thrust (shoulders on the bench)", "Glutes, hamstrings", f"{DB6} on the hips + {BENCH.lower()}",
        "reps", 12, 15, 3, 25, 1,
        ["Sit on the floor with your upper back (bottom of the shoulder blades) against the side of the flat "
         "bench. Put the bench against a wall so it can't slide.",
         "Feet flat, hip-width, knees bent. The loaded handle on the hip crease, held with both hands.",
         "Drive through the heels and lift the hips until the body is flat from shoulders to knees.",
         "Chin tucked, ribs down; squeeze the glutes for 1–2 s at the top, then lower slowly."],
        ["Arching the lower back at the top instead of finishing with the glutes.", "Feet too far out "
         "(hamstrings cramp) or too close (quads take over).", "Head thrown back.", "Bench sliding."],
        "Breathe out as you lift, in as you lower. Shins vertical at the top.",
        "Glute bridge on the floor.",
        ["2 s pause at the top.", "Single-leg hip thrust.", "3 s lowering + 1½ reps."],
        ("StrengthLog: Hip thrust", SL + "hip-thrust/"), "dumbbell hip thrust bench form", rest="60 s"),
    "incline_curl": _ex(
        "Incline Dumbbell Curl", "Biceps (long head)", f"{DB2} + bench at 45–60°", "reps", 12, 15, 2, 20, 1,
        ["Set the bench to 45–60° and sit back against it, arms hanging straight down behind the body line.",
         "Palms forward. Curl both dumbbells up without the elbows moving forward.",
         "Squeeze at the top, then lower over 3 s to fully straight arms: feel the stretch."],
        ["Elbows swinging forward.", "Shoulders rolling forward off the bench.", "Half reps."],
        "Breathe out as you curl, in as you lower. The stretch at the bottom is the point of this curl.",
        "Bench more upright (60–75°), or alternate arms.",
        ["3 s lowering + 1 s pause at the bottom.", "1½ reps.", "Single arm with the 6 kg handle."],
        ("StrengthLog: Incline dumbbell curl", SL + "incline-dumbbell-curl/"), "incline dumbbell curl form",
        rest="45–60 s"),
    "reverse_crunch": _ex(
        "Reverse Crunch (on the bench)", "Lower abs, deep core", "Flat bench (or the floor)", "reps", 10, 15, 3, 20,
        1,
        ["Lie on your back on the flat bench and hold its edges behind your head.",
         "Knees bent at 90°, thighs vertical.",
         "Curl the hips up off the bench, bringing the knees toward the chest: the lower back rolls up.",
         "Lower over 3 s until the hips touch down, without letting the back arch."],
        ["Swinging the legs for momentum.", "Arching the lower back on the way down.",
         "Pulling with the neck."],
        "Breathe out as you curl up, in as you lower. Small and slow beats big and fast.",
        "On the floor, smaller range.",
        ["Legs straighter.", "2 s pause at the top.", "Slow 5 s lowering."],
        ("ACE exercise library (search: reverse crunch)", ACE), "reverse crunch on bench form", rest="45 s"),
    "chest_row": _ex(
        "Chest-supported Row (incline)", "Upper back, lats, rear delts", f"{DB2} + bench at 30–45°", "reps", 12, 15,
        2, 20, 1,   # 4 -> 2 sets on 14 Dec: pull-ups + negatives lead session B
        ["Set the bench to 30–45° and lie face down on it, chest on the pad, feet on the floor.",
         "Dumbbells hanging straight down, palms facing each other.",
         "Row both elbows back toward the hips; squeeze the shoulder blades for 2 s at the top.",
         "Lower over 2–3 s to straight arms."],
        ["Lifting the chest off the pad.", "Shrugging.", "Neck craned up to look forward: look at the floor."],
        "Breathe out as you row. Because the chest is supported, the lower back rests: good for your back history.",
        "Smaller range, or one arm at a time.",
        ["3 s squeeze at the top.", "1½ reps.", "Single-arm with the 6 kg handle."],
        ("StrengthLog: Chest-supported dumbbell row", SL + "chest-supported-dumbbell-row/"),
        "chest supported incline dumbbell row form"),
    "decline_pushup": _ex(
        "Decline Push-up (feet on the bench)", "Upper chest, front shoulders, triceps", "Flat bench + floor", "reps",
        6, 12, 3, 15, 1,
        ["Feet on the flat bench, hands on the floor slightly wider than the shoulders.",
         "Body straight from head to heels: glutes and stomach tight.",
         "Lower the chest to the floor, elbows about 45° from the body.",
         "Push back up to straight arms."],
        ["Hips sagging.", "Head dropping first.", "Elbows flared out."],
        "Breathe in going down, out pushing up. Stop each set with 1–3 clean reps left.",
        "Regular push-up on the floor.",
        ["3 s lowering + pause.", "Feet higher.", "Close-grip decline."],
        ("StrengthLog: Decline push-up", SL + "decline-push-up/"), "decline push up form"),
    "seated_press": _ex(
        "Seated Dumbbell Shoulder Press", "Shoulders (front and side), triceps", f"{DB2} + bench upright (80–90°)",
        "reps", 15, 20, 3, 25, 1,
        ["Sit on the bench set upright, back against the pad, feet flat.",
         "Dumbbells at shoulder height, palms forward or slightly turned in, elbows a little in front of the body.",
         "Press up until the arms are straight above the shoulders.", "Lower over 3 s to shoulder height."],
        ["Arching the lower back off the pad.", "Shrugging the shoulders to the ears.",
         "Pressing through pain: a pinch means a smaller range or palms facing each other."],
        "Breathe out as you press, in as you lower. Pain-free range only (your shoulder/neck history).",
        "Palms facing each other, smaller range, or one arm at a time.",
        ["3 s lowering + 1 s pause at the bottom.", "Single arm with the 6 kg handle.", "Standing press."],
        ("StrengthLog: Seated dumbbell shoulder press", SL + "seated-dumbbell-shoulder-press/"),
        "seated dumbbell shoulder press form beginner"),
    "oh_triceps": _ex(
        "Overhead Triceps Extension", "Triceps (long head)", f"{DB6} in both hands + bench upright", "reps", 12, 15,
        2, 20, 1,
        ["Sit on the upright bench. Hold the loaded handle with both hands above your head, arms straight.",
         "Keep the upper arms close to the head and still.",
         "Lower the weight behind your head by bending the elbows, until you feel the stretch.",
         "Straighten the arms to lift it back up."],
        ["Elbows flaring out wide.", "Arching the back.", "Moving the upper arms (it turns into a press)."],
        "Breathe in as you lower, out as you extend. Neck or shoulder complains: do the lying version instead.",
        "Lying triceps extension, or 3 kg in one hand.",
        ["3 s lowering + pause in the stretch.", "Single arm.", "1½ reps."],
        ("ACE exercise library (search: overhead triceps extension)", ACE),
        "seated overhead dumbbell triceps extension form", rest="45–60 s"),
    "plank": _ex(
        "Plank", "Abs, deep core", "Floor or mat", "sec", 30, 45, 3, 60, 5,
        ["Forearms on the floor, elbows under the shoulders, legs straight, on your toes.",
         "Body straight from head to heels: squeeze the glutes, ribs down, push the floor away.",
         "Hold, breathing slowly."],
        ["Hips sagging or piking up.", "Holding your breath.", "Head hanging."],
        "Breathe slowly through the hold. Stop when the hips start to sag.",
        "Knees on the floor, or hands on the bench.",
        ["Squeeze everything hard (RKC plank) for 20 s.", "Lift one foot.", "Body saw (rock forward and back).",
         "Past 60 s: make it harder, don't hold longer."],
        ("StrengthLog: Plank", SL + "plank/"), "plank form beginner", rest="45 s"),
    "cg_pushup": _ex(
        "Close-grip Push-up", "Triceps, chest, front shoulders", "Floor (or hands on the bench)", "reps", 8, 12, 3,
        15, 1,
        ["Hands under the shoulders (not wider), fingers forward.",
         "Body straight from head to heels.",
         "Lower with the elbows brushing the sides of the body.", "Push back to straight arms."],
        ["Elbows flaring.", "Hips sagging.", "Hands so close the wrists hurt."],
        "Breathe in going down, out pushing up.",
        "Hands on the bench (incline), or on the knees.",
        ["Feet on the bench.", "3 s lowering + pause.", "1½ reps."],
        ("StrengthLog: Close-grip push-up", SL + "close-grip-push-up/"), "close grip push up form"),
    "face_pull": _ex(
        "Band Face Pull", "Rear delts, upper back, rotator cuff (posture)", BAND_HI, "reps", 15, 20, 3, 25, 1,
        ["Anchor the band at face height. Hold the handles, palms down, step back until the band is taut.",
         "Pull toward your face, elbows high and wide, hands ending beside the ears.",
         "At the end, rotate the hands back (like a double-biceps pose) and squeeze the shoulder blades 1 s.",
         "Return slowly."],
        ["Leaning back to pull.", "Elbows dropping low (it turns into a row).", "Shrugging."],
        "Breathe out as you pull. One of the best moves for rounded shoulders.",
        "Step closer to the anchor (less tension).",
        ["Step farther back or wrap the band once.", "3 s hold at the end.", "2 s slower return."],
        ("StrengthLog: Face pull", SL + "face-pull/"), "resistance band face pull form", rest="45 s"),
    # 27 Dec: no bands at home. Face pull -> rear-delt fly, band curl -> concentration curl, band pushdown ->
    # kickback (band ids kept above for the Library / old logs, out of every session).
    "rear_fly": _ex(
        "Chest-supported Rear-delt Fly (incline)", "Rear delts, upper back (posture)",
        f"{DB2} + bench at 30–45°", "reps", 12, 15, 3, 20, 1,
        ["Lie face down on the incline bench, chest on the pad, feet on the floor. Dumbbells hanging straight "
         "down, palms facing each other, elbows slightly bent and locked there.",
         "Sweep the arms out to the sides until they're level with the body (a T), leading with the elbows.",
         "At the top, squeeze the backs of the shoulders and the shoulder blades together for 1 s.",
         "Lower over 2–3 s."],
        ["Bending the elbows more as you lift (it becomes a row).", "Lifting the chest off the pad.", "Shrugging.",
         "Craning the neck up: look at the floor."],
        "Breathe out as you raise. You should feel it at the back of the shoulders, not the neck. One of the best "
        "moves for rounded shoulders.",
        "Bodyweight only, or one arm at a time.",
        ["3 s lowering + 2 s hold at the top.", "Thumbs turned up at the top (external rotation).",
         "1½ reps."],
        ("StrengthLog: Dumbbell rear delt fly", SL + "dumbbell-rear-delt-fly/"),
        "chest supported incline rear delt fly dumbbell", rest="45 s"),
    "yt_raise": _ex(
        "Prone Y-T Raise (incline)", "Lower traps, rear delts (posture)", "Bench at 30–45°, bodyweight first",
        "reps", 8, 10, 2, 12, 1,
        ["Lie face down on the incline bench, arms hanging, thumbs up.",
         "Y: raise straight arms forward and up in a Y shape to ear height. Pause 1 s, lower.",
         "T: raise straight arms out to the sides in a T. Pause 1 s, lower.",
         "One Y + one T = 1 rep."],
        ["Lifting the chest off the pad.", "Shrugging.", "Swinging."],
        "Breathe out as you lift. Small and controlled; the weight is your arms.",
        "Only the T, or bend the elbows.",
        ["Light weight (1–2 plates per hand).", "2 s pause at the top.", "Add a W (elbows bent, squeeze back)."],
        ("ACE exercise library (search: prone Y raise)", ACE), "prone incline Y T raise"),
    "band_curl": _ex(
        "Band Curl", "Biceps", BAND, "reps", 15, 20, 2, 25, 1,
        ["Stand on the middle of the band (or anchor it low), a handle in each hand, palms forward.",
         "Elbows pinned to the sides. Curl up and squeeze.", "Lower slowly against the band."],
        ["Elbows drifting forward.", "Swinging the torso."],
        "Breathe out as you curl. The band gets harder near the top: squeeze there.",
        "Wider stance on the band (less tension), or one arm at a time.",
        ["Narrower stance or wrap the band once.", "3 s lowering.", "Finish with partial reps at the top."],
        ("ACE exercise library (search: biceps curl band)", ACE), "resistance band bicep curl form",
        rest="30–45 s"),
    "band_pushdown": _ex(
        "Band Triceps Pushdown", "Triceps", BAND_HI, "reps", 15, 20, 2, 25, 1,
        ["Anchor the band high (top of a closed door). Hold the handles, elbows at the sides, bent at 90°.",
         "Push the hands down until the arms are straight; squeeze the triceps 1 s.",
         "Let the hands come back up to 90° slowly."],
        ["Elbows drifting forward and back.", "Leaning over the hands to push with bodyweight."],
        "Breathe out as you push. Only the forearms move.",
        "Step closer to the anchor.",
        ["Step back or wrap the band.", "3 s return.", "Single arm."],
        ("StrengthLog: Triceps pushdown", SL + "tricep-pushdown/"), "resistance band tricep pushdown",
        rest="30–45 s"),
    "conc_curl": _ex(
        "Seated Concentration Curl", "Biceps", f"{DB6} + flat bench (sit on it)", "reps", 10, 15, 2, 20, 1,
        ["Sit on the end of the flat bench, feet wide. Hold the 6 kg handle in one hand, the back of that upper "
         "arm braced against the inside of the same thigh.",
         "Curl up toward the shoulder, turning the little finger up a touch; squeeze 1 s.",
         "Lower over 3 s to a straight arm. All reps on one arm, then the other."],
        ["Swinging from the shoulder or the torso.", "Stopping short of a straight arm.", "Rushing the lowering."],
        "Breathe out as you curl. The thigh pins the elbow, so the biceps does all of it.",
        "3 kg (half the plates).",
        ["3 s lowering + pause at the bottom.", "1½ reps.", "Finish with 5 slow partial reps at the top."],
        ("StrengthLog: Concentration curl", SL + "concentration-curl/"), "seated concentration curl form",
        rest="30–45 s (between arms is enough)"),
    "kickback": _ex(
        "Bench-supported Triceps Kickback", "Triceps", f"{DB1} (or {DB6.lower()}) + flat bench", "reps",
        12, 15, 2, 20, 1,
        ["One knee and the same hand on the flat bench, back flat, the other foot on the floor.",
         "Dumbbell in the free hand, upper arm pulled up level with the back and pinned to the side.",
         "Straighten the elbow until the arm is fully straight behind you; squeeze the triceps 1 s.",
         "Bend back to 90° slowly. Only the forearm moves. All reps on one arm, then the other."],
        ["Upper arm dropping as you tire (it becomes a swing).", "Rounding the back.", "Half lockout."],
        "Breathe out as you straighten. The squeeze at full lockout is the point.",
        "Smaller range, or 3 kg if you started at 6.",
        ["6 kg handle.", "3 s return + 2 s hold at lockout.", "Finish with 10 partial reps at lockout."],
        ("StrengthLog: Dumbbell triceps kickback", SL + "dumbbell-triceps-kickback/"),
        "bench supported dumbbell triceps kickback", rest="30–45 s (between arms is enough)"),
    "hollow_hold": _ex(
        "Hollow Hold", "Abs, deep core", "Floor or mat", "sec", 20, 30, 2, 45, 5,
        ["Lie on your back, arms by the sides (easier) or overhead (harder).",
         "Press the lower back flat into the floor.",
         "Lift the shoulders and the legs a little off the floor: a shallow banana shape. Hold."],
        ["The lower back lifting off the floor: bend the knees or raise the legs higher.",
         "Straining the neck: chin slightly tucked, eyes on the knees."],
        "Breathe shallow and steady; keep the lower back glued down the whole time.",
        "Knees bent (tuck hold), or one leg straight.",
        ["Arms overhead.", "Legs lower.", "Hollow rocks."],
        ("ACE exercise library (search: hollow hold)", ACE), "hollow body hold beginner progression",
        rest="30–45 s"),
    # ------------------------------------------------------------ pull-up station (v2.1, 2026-12-14)
    # Start point 14 Dec: chin-up max 3, pull-up max 1, wide / close grips 0. fixed=True: full sets from week 1.
    "chinup": _ex(
        "Chin-up (palms toward you)", "Lats, biceps, mid back, grip", PULL, "reps", 2, 5, 4, 8, 1,
        ["Grab the bar shoulder-width, palms facing you. Start from a dead hang, arms straight, feet off the "
         "floor (bend the knees if needed).",
         "Pull the shoulder blades down first, then pull the elbows down toward your ribs.",
         "Chin clears the bar. Pause 1 s.",
         "Lower over 2–3 s all the way to straight arms. That's 1 rep.",
         "Stop each set with 1 clean rep left. Rest 2 min between sets."],
        ["Kipping or swinging the legs for momentum (also hard on the wall hooks).",
         "Half reps: not reaching straight arms at the bottom.",
         "Craning the neck to get the chin over: pull the chest up instead.",
         "Dropping fast on the way down."],
        "Breathe out as you pull, in as you lower. Think 'elbows to back pockets'.",
        "Can't get the target? Do what you can with good form, then finish the set's reps as 5 s negatives "
        "(mark it 'easier').",
        ["Reach 4 × 8: 3 s lowering on every rep.", "Pause 2 s at the top.",
         "Add load: a backpack with books or a dumbbell held between the feet.",
         "Move more of your pull-up work to the pull-up and neutral grips."],
        ("StrengthLog: Chin-up", SL + "chin-up/"), "chin up proper form beginner", rest="2 min between sets",
        warmset="The warm-up's scapular pull-ups are your warm-up set.", fixed=True),
    "pullup": _ex(
        "Pull-up (overhand, shoulder width)", "Lats, upper back, biceps, grip", PULL, "reps", 1, 4, 4, 6, 1,
        ["Grab the bar a little wider than the shoulders, palms facing away. Dead hang, arms straight.",
         "Pull the shoulder blades down, then drive the elbows down and back.",
         "Chin over the bar, pause 1 s, then lower over 2–3 s to straight arms.",
         "At 1 rep max, every set is a single: 4 good singles with 2 min rest is the work.",
         "Your weakest grip, so it comes first in session B while you're fresh."],
        ["Kipping or swinging (also hard on the wall hooks).", "Shrugging the shoulders up to the ears.",
         "Half reps.", "Grinding a rep you can't finish: lower slowly instead."],
        "Breathe out as you pull. Squeeze the bar hard: a tight grip makes the pull stronger.",
        "No rep today: make the set a 5 s negative instead (mark it 'easier').",
        ["Reach 4 × 6: 3 s lowering.", "Pause 2 s with the chin over the bar.", "Wider grip.",
         "Add load (backpack)."],
        ("StrengthLog: Pull-up", SL + "pull-up/"), "pull up proper form beginner", rest="2 min between sets",
        fixed=True),
    "neg_pullup": _ex(
        "Pull-up negative (5 s lowering)", "Lats, upper back, biceps (lowering strength)", PULL, "reps", 3, 5, 2, 6,
        1,
        ["Step off the stool or jump so your chin starts over the bar, overhand grip.",
         "Lower as slowly as you can, aiming for 5 s, all the way to straight arms.",
         "Put your feet back down (stool or floor) and reset. That's 1 rep."],
        ["Dropping the last third quickly: control the whole way down.",
         "Jumping so hard you yank on the bar (hooks).", "Shrugging at the bottom."],
        "Breathe steadily; don't hold your breath through the whole lowering.",
        "3 s lowering, or fewer reps.",
        ["8 s lowering.", "Pause 2 s at the top, in the middle and at 90°.",
         "When pull-ups reach 3 × 3, drop this and add a pull-up set."],
        ("StrengthLog: Pull-up", SL + "pull-up/"), "negative pull ups how to", rest="90 s between sets"),
    "neutral_pullup": _ex(
        "Neutral-grip pull-up (hanging handles)", "Lats, upper back, biceps, brachialis", PULL_N, "reps", 1, 5, 3,
        8, 1,
        ["Hold the two hanging handles, palms facing each other. Dead hang, arms straight.",
         "Shoulder blades down, then pull the elbows down by your sides.",
         "Chin above the handles, pause 1 s, lower over 2–3 s to straight arms.",
         "First session: see how many you can do. Usually between your chin-up and pull-up."],
        ["Kipping or swinging.", "Elbows flaring wide.", "Half reps."],
        "Breathe out as you pull. Easiest grip on the shoulders and elbows of the three.",
        "Can't do 1 yet: 3 × 3 negatives on the handles (5 s lowering), marked 'easier'.",
        ["Reach 3 × 8: 3 s lowering.", "Pause 2 s at the top.", "Add load (backpack)."],
        ("StrengthLog: Pull-up", SL + "pull-up/"), "neutral grip pull up form", rest="2 min between sets",
        fixed=True),
    "knee_raise": _ex(
        "Hanging Knee Raise (from the bar)", "Lower abs, hip flexors, grip", PULL, "reps", 6, 12, 3, 15, 1,
        ["Hang from the bar, overhand grip, arms straight, shoulders pulled down a little.",
         "Without swinging, bring the knees up to hip height or higher, curling the hips up at the top.",
         "Lower over 2–3 s to a still hang before the next rep."],
        ["Swinging: stop the swing at the bottom before the next rep.", "Just lifting the thighs without curling "
         "the hips.", "Letting the shoulders go loose up to the ears."],
        "Breathe out as the knees come up. Grip giving out first is normal; it builds grip for pull-ups too.",
        "Smaller range (knees to 90°), or the reverse crunch on the bench.",
        ["Knees to chest.", "2 s pause at the top.", "Straighter legs (hanging leg raise)."],
        ("StrengthLog: Hanging knee raise", SL + "hanging-knee-raise/"), "hanging knee raise form", rest="60 s"),
    "gtg": _ex(
        "Grease the groove: chin-ups (optional)", "Lats, biceps: pull-up skill practice", PULL, "reps", 1, 3, 5, 5,
        1,
        ["Spread the sets through the day, at least 15 min apart (e.g. every time you pass the bar).",
         "Each set: about half your max, easy and perfect. Never close to failure.",
         "Tick each set when you do it. Any number of sets counts; this day is optional.",
         "When your pull-up max reaches 4, do pull-ups instead of chin-ups here."],
        ["Going to failure (that's training, not practice).", "Sloppy reps.",
         "Doing it when the elbows ache: skip it and rest."],
        "Relaxed breathing; it should feel easy.",
        "Fewer sets, or a 10–20 s dead hang instead.",
        ["More sets in the day (up to 8).", "Switch to pull-ups once the max is 4+."],
        ("StrengthLog: Chin-up", SL + "chin-up/"), "grease the groove pull ups", rest="15+ min between sets",
        fixed=True),
    # ------------------------------------------------------------ Wed / Fri: optional cardio
    "brisk_walk": _ex(
        "Brisk Walking", "Heart and lungs, legs", "Shoes, water", "min", 15, 20, 1, 30, 5,
        ["Walk at a pace where you can talk but not sing.", "Stand tall, look ahead, arms swinging naturally.",
         "Short, quick steps rather than long, over-reaching ones.",
         "Outdoors, around the house, or on a terrace; split it into 2 × 10 min if needed."],
        ["A slow stroll (it should feel purposeful).", "Slouching over a phone (bad for the neck too).",
         "Walking in the midday heat without water."],
        "Breathing a bit faster but under control. In hot weather: early morning or evening, carry water.",
        "Two 10-minute walks, or easy walks after meals. Any walking counts.",
        ["Add stairs or slopes.", "Intervals: 2 min fast, 1 min normal.",
         "Keep it easy enough that it doesn't tire you for the next strength day."],
        ("NHS: Walking for health", NHS_WALK), "brisk walking technique for fitness", rest="no rest needed"),
}

# Library: (title, [exercise ids or "@routine"]). An exercise can sit under several muscles.
LIBRARY_GROUPS = [
    ("Routines (warm-up and cool-down every strength day)", ["@warmup", "@cooldown"]),
    ("Mobility and posture (daily, 5–8 min)", ["@posture"]),
    ("Chest", ["pushup", "decline_pushup", "cg_pushup", "incline_pushup", "floor_press", "cg_floor_press"]),
    ("Pull-up station (pull-ups first in every session)",
     ["chinup", "pullup", "neg_pullup", "neutral_pullup", "knee_raise", "gtg"]),
    ("Back", ["chinup", "pullup", "neutral_pullup", "row", "chest_row", "rear_fly", "bent_row", "snow_angel"]),
    ("Shoulders", ["pike_pushup", "seated_press", "lateral_raise", "rear_fly", "yt_raise", "snow_angel",
                   "scap_pushup"]),
    ("Biceps", ["chinup", "incline_curl", "hammer_curl", "conc_curl", "curl"]),
    ("Triceps", ["lying_triceps", "oh_triceps", "kickback", "cg_pushup", "cg_floor_press"]),
    ("Quadriceps", ["goblet_squat", "split_squat", "reverse_lunge", "slow_squat"]),
    ("Hamstrings", ["rdl", "sl_rdl", "ham_walkout"]),
    ("Glutes", ["hip_thrust", "glute_bridge", "rdl", "reverse_lunge", "split_squat", "sl_rdl"]),
    ("Calves", ["calf_raise"]),
    ("Core", ["knee_raise", "plank", "reverse_crunch", "hollow_hold", "side_plank", "dead_bug", "bird_dog"]),
    ("Cardio (Wed / Fri, optional)", ["brisk_walk"]),
]

# 12 weeks in 4 phases: (first week, last week, title, body)
PHASES = [
    (1, 2, "Technique and adaptation",
     "2 working sets of everything. Use the low end of each rep range and stop every set with about 3 clean "
     "reps left. Learn the movements (o opens a video), log reps and how each felt, and notice how the neck "
     "and shoulders feel during and the day after. No sets to failure."),
    (3, 4, "Foundation",
     "Full prescribed sets (3 on the main lifts). Reps move to the middle of each range, lowering over 2 s. "
     "Keep every session; 1–3 reps in reserve. Still sore after 2 days or form slipping? Turn on 'Hold at 2 "
     "sets' in Settings for a week."),
    (5, 8, "Muscle development",
     "Overload without heavier weights: lower every rep over 3 s and pause 1 s at the hardest point. Weeks 5–6 "
     "middle of the range, weeks 7–8 the top. Move exercises marked ⬆ to their next harder version (Library → "
     "'When it gets too easy'). Recovering well? Turn on 'Extra set' in Settings (3rd set on 2-set exercises)."),
    (9, 12, "Progression",
     "Top of the ranges with slow tempo, and harder variations wherever ⬆ shows. When a variation change "
     "drops your reps, start again at the low end of the range. Compare reps and variations with weeks 1–2, "
     "and the waist trend and photos with week 1. Several dumbbell exercises ⬆ at once means 3 kg is done: "
     "time for more plates on the spin-lock handles."),
]
PHASE_AFTER = ("Next block",
               "12 weeks done. Reassess: which exercises still progress with 3–6 kg? More plates for the spin-lock "
               "handles (e.g. 2 × 2.5 kg + 4 × 1.25 kg → ~8–10 kg each) let rows, RDLs, squats, hip thrusts and "
               "presses keep growing. Run weeks 9–12 again with the heavier load or harder variations.")


def phase(w: int) -> tuple[str, str, str]:
    """(label like 'Phase 2 · weeks 3–4', title, body) for program week w."""
    for i, (a, b, title, body) in enumerate(PHASES, 1):
        if a <= w <= b:
            return f"Phase {i} · weeks {a}–{b}", title, body
    if w < 1:
        return "Not started", "Before you start", "Read the Library and check the bench pin is seated."
    return f"After week {PROGRAM_WEEKS}", *PHASE_AFTER


SAFETY_MD = """\
## Safety first

- **Sharp, stabbing, burning or joint pain means stop.** Muscle burn and effort are normal; sharp pain is \
not. Use the exercise's easier version (**s** marks it) or skip it today.
- **Neck:** chin tucks and shoulder-blade work are small and gentle. No aggressive neck stretching, no \
forcing. Neck discomfort that persists or gets worse, or any pain, numbness, pins and needles or weakness \
down an arm, needs a doctor or physiotherapist.
- **Shoulders:** no painful overhead work. Raise only to shoulder height and shorten any range that pinches.
- **Back:** hinge with a flat back; if the old back discomfort returns, shorten the range and swap rows to \
the chest-supported row (face down on the incline bench). Pain lasting more than a few days: get it assessed.
- **Hamstrings:** no forced toe-touching or bouncing. Tingling down the leg = ease off.
- **The bench:** check the ladder pin is fully seated at every angle and push down on the pad before you \
get on. Flat floor, nothing under the feet. **Never step up onto its end** (it can tip); in Bulgarian split \
squats only the rear foot rests on it. Against a wall for hip thrusts. No spotter: stop pressing sets with \
2–3 reps left.
- **Pull-up station:** it hangs on 4 wall hooks. Before the first sessions, pull it hard in every \
direction: any wobble, or cracks round the bolts, means stop. Make sure the frame is locked on the hooks; \
until you're sure, grab the bar softly, never yank up on it, and **never kip or swing**. The stool is only \
for reaching the bar: step off it before you hang, step back onto it (or land softly, knees bent) to get \
down. Rated 120 kg. **Elbow or forearm ache** that lasts into the next day: drop the optional grease-the-\
groove sets first, then cut one pull-up set.
- **Dizziness, chest pain, unusual breathlessness, or feeling faint:** stop, sit down, and get it checked.
- **Heat:** train in the cooler part of the day and drink water.
- **No guarantees.** Muscle and body composition change over months and depend on food, sleep and \
consistency, not on any single week.
"""

NUTRITION_MD = """\
# Nutrition: fuel muscle, don't starve it

## The goal is recomposition, not weight loss
You're building muscle and slowly improving body composition, not chasing a lower number. **No calorie \
deficit is prescribed.** Eating around maintenance with plenty of protein lets you build muscle and get \
leaner around the waist at the same time. **Ab exercises don't burn belly fat in particular.** Fat comes \
off the whole body, in an order your genetics decide. The core work makes the muscles stronger, and the \
waist changes come from overall food, training and sleep.

## The habits that matter most
1. **Protein at every major meal** (breakfast, lunch, dinner), and a protein snack if you can.
2. **Carbohydrates for training:** rice, idli, dosa, oats, potatoes. Don't cut them; have a carb meal \
1–3 hours before training.
3. **Fruit and vegetables daily:** half the plate vegetables at lunch and dinner, 1–2 fruits.
4. **Healthy fats:** a handful of peanuts or nuts, seeds (flax, sesame, pumpkin).
5. **Water:** roughly 2.5–3.5 L a day in hot weather, more on training days. Pale-yellow urine is a good sign.
6. **Sleep 7–9 hours.** Muscle is built during recovery; short sleep stalls progress and raises appetite.

## Familiar foods: rough protein and energy per serving
| Food | Typical serving | Protein | Energy |
|---|---|---|---|
| Eggs | 1 whole egg | ~6 g | ~70–80 kcal |
| Chicken breast | 100 g cooked | ~30 g | ~165 kcal |
| Fish (e.g. seer, rohu) | 100 g cooked | ~20–22 g | ~110–150 kcal |
| Paneer | 100 g | ~18 g | ~260–320 kcal |
| Curd | 1 cup (~200 g) | ~6–8 g | ~120–140 kcal |
| Milk | 1 glass (250 ml) | ~8 g | ~150 kcal (toned less) |
| Dal | 1 katori (~150 g cooked) | ~7–9 g | ~120–180 kcal |
| Peanuts | small handful (30 g) | ~7 g | ~170 kcal |
| Rice | 1 cup cooked (~150 g) | ~4 g | ~200 kcal |
| Idli | 2 pieces | ~4 g | ~120–150 kcal |
| Plain dosa | 1 medium | ~3–4 g | ~120–170 kcal (more with oil or ghee) |
| Oats | 40 g dry | ~5 g | ~150 kcal |
| Potato | 1 medium boiled | ~3 g | ~110 kcal |

*Approximate values; they vary with recipe, oil and portion. Use them to compare foods, not to count \
every gram.*

## An easy day
- **Breakfast:** 3–4 idli or 2 dosa + sambar + 2–3 eggs (or oats with milk and peanuts).
- **Lunch:** rice + dal or sambar + chicken/fish/paneer + a big serving of vegetables + curd.
- **Pre-workout (if training 2–3 h later):** banana + a glass of milk, or curd rice.
- **Snack:** fruit + curd, roasted chana, sundal, or 2 eggs.
- **Dinner:** like lunch, or chapati/dosa + paneer/chicken/egg curry + vegetables.

## What to watch
- Long sitting days make it easy to under-eat protein and over-eat snacks. Fried snacks, sweets and sugary \
drinks are fine sometimes, not daily.
- Oil and ghee are healthy in moderation but very calorie-dense (1 tbsp ≈ 120 kcal).
"""

PLAN_SESSION = "5841df1d-b46b-411d-bd3a-7429b1edbe93"   # Claude Code session (F3 dev tab) where plan v2 was agreed
PLAN_WHY_MD = """\
# Why this plan (v2, agreed 13 Dec 2026)

## What went wrong with v1
- **Fixed weekdays + "a missed session is not moved".** Week 2: Tue (Upper A) and Sat (Upper B) were missed, \
so the two days you did train were both leg days. Chest, back and arms got nothing that week.
- **Leg-heavy:** ~24 leg sets a week vs back 8, side delts **2**, no overhead press at all; core only on leg days.
- **It ignored the equipment** bought on 6 Dec (bench, bands, spin-lock handles): still "3 kg + a chair".

## What we decided
1. **Consistency first.** Getting sessions done matters more than load right now. No new weights until the \
habit holds. Restarted at **week 1** (7 Dec): 2 sets per exercise.
2. **Full body, A → B → C in rotation over 4 days: Tue · Thu · Sat · Sun.** Each session = one push, one \
pull, shoulders, legs, core. Weekdays 30–40 min; **Sat / Sun 40–50 min** with an arm (+ core) block \
(WEEKEND_EXTRA). Weekends are a bit longer but not full days: he works on personal stuff then too. \
(First built as Tue · Thu · Sat with Sun optional; changed the same day at his request.)
3. **A missed day is never skipped and never doubled:** the next training day does that session. **x** on \
this page switches a day's session, so any day can be a training day.
4. **Use the bench and bands:** bench rows, chest-supported rows, hip thrusts, Bulgarian split squats, \
decline / pike push-ups, incline curls, seated press, face pulls, band arms. (27 Dec: he has **no bands**: \
face pulls → chest-supported rear-delt fly, band curl → concentration curl, band pushdown → kickback, band \
pull-apart dropped from the warm-up.) All plates on one handle = ~6 kg.
5. **Optional days stay optional:** Mon posture, Wed / Fri walk.

## Weekly sets (week 3 on, all three sessions)
| Muscle | v1 | v2 |
|---|---|---|
| Chest | 11 | ~9 |
| Back | 8 | ~10 + face pulls |
| Shoulders | 2 side + 2 rear | ~11 (pike, press, lateral, Y-T, face pull) |
| Biceps / triceps | 5 / 4 | 6 / 6 |
| Legs | ~24 | ~17 |
| Core | 6, leg days only | ~10, every session |
With only 2 sessions in a week, every muscle is still trained twice.

## Why it's sound
- Training each muscle **twice a week** beats once (Schoenfeld 2016 meta-analysis; a 2019 review found the \
gap small). Full body vs split: **equal** when weekly sets match (2021 trial), so pick what you'll stick to.
- **Light loads still build muscle** if sets end close to failure (Schoenfeld 2017; Lasevicius 2022): slow \
lowering, pauses, 1–3 reps in reserve.
- Later: more plates for the spin-lock handles (2 × 2.5 + 4 × 1.25 kg → ~8–10 kg each) once 3–6 kg stops \
being hard. Barbell rod: weight still unknown.

## Sources
- [Schoenfeld 2016: frequency meta-analysis](https://pubmed.ncbi.nlm.nih.gov/27102172/)
- [Schoenfeld 2019: frequency review](https://pubmed.ncbi.nlm.nih.gov/30236847/)
- [2021 trial: split vs full body](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8372753/)
- [Schoenfeld 2017: low vs high loads](https://pubmed.ncbi.nlm.nih.gov/28834797/)
- [Lasevicius 2022: effort matters with low loads](https://pubmed.ncbi.nlm.nih.gov/31895290/)

## v2.1: pull-up station (agreed 14 Dec 2026)
New equipment: a Hashtag Fitness 3-in-1 wall station (pull-up bar with wide-grip ends, 2 hanging neutral \
handles, D-rings), hung in **pull-up mode** near the ceiling. Dip / captain's-chair mode needs the frame \
re-hung on the hooks turned 90°, and at this height those handles would be out of reach, so: **no dips, no \
captain's chair**. He likes pull-ups and wants **a lot of them**.
- **Start point:** chin-up max 3, pull-up (overhand) max 1, wide / close grips 0, neutral not yet tried.
- **A vertical pull leads every session:** A chin-ups 4 × 2→4→5, B pull-ups 4 × 1→3→4 (singles at first) \
+ 2 × 5 s negatives, C neutral grip 3 × 1→3→5. `fixed=True`: full sets from week 1 (the 2-set rule for weeks \
1–2 doesn't apply to low-rep pull work; with max 3, more short sets is how the volume comes).
- **Paid for by the rows:** bench row 3 → 2 sets, chest-supported row 4 → 2. Sessions ~5 min longer \
(35–45 min, weekends 45–55).
- **Grease the groove (his choice):** optional chin-up sets at ~half max, spread through Mon / Wed / Fri, \
never near failure. Optional like the rest of those days. First thing to drop if elbows ache.
- **Hanging knee raise** replaced the reverse crunch in A. Warm-up gained scapular pull-ups, cool-down a \
dead hang.
- Not added to the phone form check (fitform SPEC); the new exercises just aren't sent to the phone.

## Where this was decided
Claude Code session `5841df1d-b46b-411d-bd3a-7429b1edbe93` (F3 → Claude tab, 13 Dec), \
summarised in the vault: *Conversations/Claude Code/2026-11-17--today-dashboard-fitness-mode.md* \
(Follow-up 2026-12-13). Context for Claude only (Coach context points here); not shown in the UI.
"""

HELP_MD = """\
# Fitness mode: keys

**F2** switches between Fitness and Career, from anywhere (also in the Claude tab). Click **⇄** in the top \
line to do the same. **F1** always goes back to Career; **F3** goes to Claude Code sessions.

| Key | What it does |
|---|---|
| **Alt+1–8** / click a page | Overview, Workout, Coach, Calendar, Library, Progress, Nutrition, Form (Settings: click it or h / l; Help: ?) |
| **h** / **l**, **Alt+Tab** | Previous / next page |
| **↑ ↓** / **j k** | Move in a list or scroll the page |
| **Overview / Calendar** | ↑↓ ←→ move between cards and days; **Enter** or a click opens it (a day opens its checklist) |
| **Workout:** **Enter** / **Space** / click | Tick a set or a move. On a title row: tick its next set / move |
| **Workout:** **+** / **-** | Change the reps / seconds / minutes you actually did for that set |
| **Workout:** **d** | How it felt: hard → right → easy (two 'easy' sessions in a row = ⬆ ready to progress) |
| **Workout:** **s** | Substitute / skip: as planned → did the easier version → skipped (not counted) |
| **Workout:** **n** | Note on the exercise for that day (discomfort, which variation, recovery) |
| **Workout:** **[** / **]** | Previous / next day (log a day you forgot to tick) |
| **Workout:** **x** | Switch the day's session: A / B / C / the day's default (train on a rest day, or do a different one) |
| **t** | Start / stop the rest timer (it also starts by itself when you tick a set; change that in Settings) |
| **w** / **W W** | Start / pause today's workout stopwatch · reset it (press W twice). It starts on your first tick, stops when the workout is complete, and is saved with the day |
| **c** / **C** | Countdown: on a plank / hold / stretch row it counts down that row's seconds; elsewhere (or **C**) it asks how long (45, 1:30, 2m). **c** again stops it |
| **o** / **O** | Open the exercise's YouTube search / written guide in the browser |
| **a** | Ask the Coach (Alt+3) about the selected exercise: it opens with a question started for you |
| **Coach page** | A Claude session that knows your plan, logs and measurements. Every key goes to it; Alt+1–9 / F2 leave |
| **Alt+3** | Coach: besides coaching, it can change or extend these fitness pages in place |
| **Form** (Alt+8) | Sets recorded with the Fit Cam phone app: reps the camera saw, lowering / lifting time, slowdown, form checks. New sets are analysed and logged by themselves |
| **Progress:** **n** · **Enter** · **x x** | Add a weekly entry · edit the selected entry · delete it (press x twice) |
| **Settings:** **Enter** | Edit or toggle the selected setting |

**Plan:** full-body **A → B → C** in rotation on Tue · Thu (30–40 min) · Sat · Sun (40–50 min, with an \
arm/core block). Missed one? The next training day \
does it (nothing is skipped, nothing is doubled). **x** on the Workout page switches that day's session \
(the rotation's next one → the others → back), e.g. to train on a Wednesday.

Data: `~/.local/share/today/fitness.json` (one file, written on every change).
"""


def fmt_clock(secs: int) -> str:
    secs = max(0, int(secs))
    h, rem = divmod(secs, 3600)
    return f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60}:{rem % 60:02d}"


def parse_duration(txt: str) -> int | None:
    """'45' / '45s' → 45 s, '1:30' → 90 s, '2m' → 120 s. None if it can't be read."""
    t = txt.strip().lower().replace(" ", "")
    try:
        if ":" in t:
            m, s = t.split(":", 1)
            return int(m) * 60 + int(s)
        if t.endswith("m") or t.endswith("min"):
            return int(float(t.rstrip("min").rstrip("m")) * 60)
        return int(t.rstrip("sec").rstrip("s"))
    except ValueError:
        return None


def yt_url(query: str) -> str:
    return "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query)


def unit_label(unit: str, n: int | None = None) -> str:
    return {"reps": "reps", "reps/side": "/side", "reps/arm": "/arm", "reps/leg": "/leg", "sec": "s",
            "sec/side": "s/side", "min": "min", "routine": ""}[unit]


def target(ex: dict, week: int) -> int | None:
    """Planned reps / seconds / minutes for this program week: weeks 1–2 low end, 3–6 middle, 7+ top."""
    lo, hi, unit = ex["lo"], ex["hi"], ex["unit"]
    if unit == "routine":
        return None
    if unit == "min":
        return min(hi, lo + 5 * max(0, week - 1))
    if week <= 2:
        return lo
    if week <= 6:
        return (lo + hi + 1) // 2
    return hi


def tempo_note(week: int) -> str:
    if week <= 2:
        return "Smooth and controlled; stop with ~3 clean reps left."
    if week <= 4:
        return "Lower over 2 s, lift with control; 1–3 reps in reserve."
    return "Lower over 3 s, pause 1 s at the hardest point, lift with control; 1–3 reps in reserve."


def fmt_dose(ex: dict, sets: int, val: int | None) -> str:
    if ex["unit"] == "routine":
        return "1 routine, ~6–8 min"
    u = ex["unit"]
    if u == "min":
        return f"{val} min"
    if u in TIME_UNITS:
        return f"{sets} × {val} {unit_label(u)}"
    return f"{sets} × {val}{'' if u == 'reps' else ' ' + unit_label(u)}"


# ================================================================ storage + logic
PROFILE_DEFAULTS = {"age": None, "height_cm": None, "sex": "", "start": None, "hold_two_sets": False,
                    "extra_set": False, "rest_sec": 75, "auto_rest": True}
ROUTINE_YT = {"warmup": "5 minute warm up before home strength workout",
              "cooldown": "5 minute cool down stretch after strength workout",
              "posture": "posture routine forward head rounded shoulders gentle"}
ROUTINE_GUIDE = {"warmup": ("NHS: physical activity guidelines for adults", NHS_ACTIVITY),
                 "cooldown": ("NHS: Flexibility exercises", NHS_FLEX),
                 "posture": ("NHS: Neck pain (exercises and advice)", NHS_NECK)}


@dataclass
class Item:
    key: str          # exercise id, or "<routine>-<move id>" for a single-tick move
    kind: str         # "ex" | "move"
    name: str
    sets: int
    target: int | None
    dose: str
    ref: str = ""     # exercise id or move id
    group: str = ""   # routine key, for moves

    @property
    def eid(self) -> str:
        return self.ref if self.kind == "ex" else f"move:{self.ref}"


def links_for(eid: str) -> tuple[str, str, str]:
    """(YouTube url, guide title, guide url) for an exercise id, "move:<id>" or "@<routine>"."""
    if eid.startswith("@"):
        g = eid[1:]
        return yt_url(ROUTINE_YT[g]), *ROUTINE_GUIDE[g]
    if eid.startswith("move:"):
        m = MOVES[eid[5:]]
        guide = m["guide"] or (f"Web search: how to do {m['name'].lower()}",
                               "https://duckduckgo.com/?q=" + urllib.parse.quote_plus(f"how to do {m['name']} exercise"))
        return yt_url(m["yt"]), *guide
    ex = EXERCISES[eid]
    return yt_url(ex["yt"]), *ex["guide"]


def eid_name(eid: str) -> str:
    if eid.startswith("@"):
        return ROUTINES[eid[1:]][0].split(" · ")[0]
    if eid.startswith("move:"):
        return MOVES[eid[5:]]["name"]
    return EXERCISES[eid]["name"]


def _succ(t: str) -> str:
    return ROTATION[(ROTATION.index(t) + 1) % len(ROTATION)]


def flow_names(t: str) -> list[str]:
    return [ROUTINES[s[1:]][0].split(" · ")[0] if s.startswith("@") else EXERCISES[s]["name"]
            for s in SESSION_FLOW.get(t, [])]


class FitStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.warning = ""
        self.data = self._load()
        self.mtime = self._disk_mtime()   # the file version self.data matches (see reload_if_changed)

    def _disk_mtime(self) -> int:
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return 0

    def reload_if_changed(self) -> bool:
        """Pick up writes made outside the dashboard (the Coach logs through fitlog.py). True if reloaded."""
        m = self._disk_mtime()
        if not m or m == self.mtime:
            return False
        self.mtime = m
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return False   # broken file: keep what's in memory and leave the file alone
        self.data = self._normalize(d)
        return True

    def _load(self) -> dict:
        d: dict = {}
        if self.path.exists():
            try:
                d = json.loads(self.path.read_text())
            except (OSError, ValueError):
                # Never overwrite a file we can't read: keep a copy, start fresh.
                bak = self.path.with_name(f"{self.path.name}.unreadable-{datetime.now():%Y%m%d-%H%M%S}")
                try:
                    self.path.rename(bak)
                    self.warning = f"fitness.json was unreadable; kept as {bak.name}, started fresh."
                except OSError:
                    self.warning = "fitness.json is unreadable; changes are not being saved."
                    self.path = self.path.with_name("fitness.recovered.json")
                d = {}
        return self._normalize(d)

    @staticmethod
    def _normalize(d: dict) -> dict:
        d.setdefault("version", 1)
        prof = d.setdefault("profile", {})
        for k, v in PROFILE_DEFAULTS.items():
            prof.setdefault(k, v)
        prof.setdefault("created", date.today().isoformat())   # days before this aren't "missed"
        if not prof.get("start"):
            t = date.today()
            prof["start"] = (t - timedelta(days=t.weekday())).isoformat()   # Monday of this week
        d.setdefault("sessions", {})
        d.setdefault("measurements", [])
        for r in d["sessions"].values():   # v1 kept warm-up ticks under "warm": {id: bool}
            moves = r.setdefault("moves", {})
            for k, v in (r.pop("warm", None) or {}).items():
                moves.setdefault(f"warmup-{k}", v)
            r.setdefault("ex", {})
            if r.get("type") and r["type"] not in SESSION_FLOW:
                r.pop("type")   # a session type from an older plan: the day follows today's schedule
        if prof.get("plan") != PLAN_VERSION:
            # Plan v2 (A/B/C rotation, bench): almost nothing was logged under the old plan, so restart at week 1.
            prof["plan"] = PLAN_VERSION
            if (prof.get("start") or "") < PLAN_RESTART:
                prof["start"] = PLAN_RESTART
        return d

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        disk = self._disk_mtime()
        if disk and self.mtime and disk != self.mtime:
            # Written by someone else since we last read it (and not reloaded yet): keep a copy, never lose it.
            try:
                self.path.with_name(f"{self.path.name}.overwritten-{datetime.now():%Y%m%d-%H%M%S}").write_bytes(
                    self.path.read_bytes())
            except OSError:
                pass
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False))
        tmp.replace(self.path)
        self.mtime = self._disk_mtime()

    # ---------------------------------------------------------------- program
    @property
    def profile(self) -> dict:
        return self.data["profile"]

    def start(self) -> date:
        try:
            return date.fromisoformat(self.profile["start"])
        except (TypeError, ValueError):
            return date.today()

    def week_of(self, d: date) -> int:
        return (d - self.start()).days // 7 + 1

    def session_type(self, d: date) -> str:
        rec = self.data["sessions"].get(d.isoformat())
        if rec and rec.get("type") in SESSION_FLOW:
            return rec["type"]
        if self.week_of(d) < 1:
            return "PRE"
        slot = WEEKDAY_SESSION[d.weekday()]
        if slot != "T":
            return slot
        today = date.today()
        if d <= today:
            return self.rotation_next(d)
        # Future training day: today's (if still to do), then every training slot in between, takes one step.
        cur = self.rotation_next(today + timedelta(days=1))
        tt = self.session_type(today)
        if tt in ROTATION and not self.trained(today):
            cur = _succ(tt)
        for i in range(1, (d - today).days):
            dd = today + timedelta(days=i)
            r = self.data["sessions"].get(dd.isoformat())
            if r and r.get("type") in ROTATION:
                cur = _succ(r["type"])
            elif WEEKDAY_SESSION[dd.weekday()] == "T" and not (r and r.get("type") in SESSION_FLOW):
                cur = _succ(cur)
        return cur

    def trained(self, d: date) -> bool:
        """At least one exercise set ticked that day (warm-up ticks alone don't count)."""
        r = self.data["sessions"].get(d.isoformat()) or {}
        return any(x.get("done") for e in (r.get("ex") or {}).values() for x in e.get("sets", []))

    def rotation_next(self, d: date) -> str:
        """The A/B/C session after the last one actually trained before d ("A" if none)."""
        last = None
        for day in sorted(self.data["sessions"]):
            if day >= d.isoformat():
                break
            r = self.data["sessions"][day]
            if r.get("type") in ROTATION and self.trained(date.fromisoformat(day)):
                last = r["type"]
        return _succ(last) if last else ROTATION[0]

    def switch_session(self, d: date) -> str:
        """x on the Workout page: the day's session → the rotation's next one → the others → back."""
        cur = self.session_type(d)
        default = WEEKDAY_SESSION[d.weekday()] if self.week_of(d) >= 1 else "PRE"
        nxt = self.rotation_next(d)
        opts = list(dict.fromkeys(([default] if default in SESSION_FLOW else []) +
                                  [nxt, _succ(nxt), _succ(_succ(nxt))]))
        new = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0]
        self.rec(d, create=True)["type"] = new
        self.save()
        return new

    def planned_sets(self, ex: dict, week: int) -> int:
        """Weeks 1–2: 2 sets. Week 3+: the prescribed sets. Weeks 5+ with 'extra set': 2-set exercises get 3."""
        n = ex["sets"]
        if ex["unit"] == "min" or ex.get("fixed"):
            return n
        if week <= 2 or self.profile.get("hold_two_sets"):
            return min(2, n)
        if week >= 5 and n == 2 and self.profile.get("extra_set"):
            return 3
        return n

    def ex_mode(self, d: date, eid: str) -> str:
        r = self.rec(d)
        return ((r or {}).get("ex", {}).get(eid) or {}).get("mode", "")

    def ex_note(self, d: date, eid: str) -> str:
        r = self.rec(d)
        return ((r or {}).get("ex", {}).get(eid) or {}).get("note", "")

    def cycle_mode(self, d: date, eid: str) -> str:
        e = self.rec(d, create=True)["ex"].setdefault(eid, {"sets": [], "feel": ""})
        e["mode"] = MODES[(MODES.index(e.get("mode", "")) + 1) % len(MODES)]
        self.save()
        return e["mode"]

    def set_note(self, d: date, eid: str, note: str) -> None:
        e = self.rec(d, create=True)["ex"].setdefault(eid, {"sets": [], "feel": ""})
        e["note"] = note
        self.save()

    def next_workout(self, after: date) -> date | None:
        """The next strength session after `after` (optional days don't count)."""
        for i in range(1, 8):
            d = after + timedelta(days=i)
            if self.session_type(d) in SESSION_FLOW and self.session_type(d) not in OPTIONAL:
                return d
        return None

    def plan(self, d: date) -> list[Item]:
        t = self.session_type(d)
        flow = SESSION_FLOW.get(t)
        if not flow:
            return []
        if t in WEEKEND_EXTRA and d.weekday() in WEEKEND_DAYS:
            flow = flow[:-1] + WEEKEND_EXTRA[t] + flow[-1:]   # extra block, then the cool-down
        w = max(1, self.week_of(d))
        items = []
        for step in flow:
            if step.startswith("@"):
                g = step[1:]
                items += [Item(f"{g}-{mid}", "move", MOVES[mid]["name"], 1, None, dose, mid, g)
                          for mid, dose in ROUTINES[g][1]]
            else:
                ex = EXERCISES[step]
                n, val = self.planned_sets(ex, w), target(ex, w)
                items.append(Item(step, "ex", ex["name"], n, val, fmt_dose(ex, n, val), step))
        return items

    # ---------------------------------------------------------------- session records
    def rec(self, d: date, create: bool = False) -> dict | None:
        key = d.isoformat()
        r = self.data["sessions"].get(key)
        if r is None and create:
            r = self.data["sessions"][key] = {"type": self.session_type(d), "moves": {}, "ex": {}}
        elif r is not None and create and r.get("type") not in SESSION_FLOW:
            r["type"] = self.session_type(d)   # pin it, so the rotation knows what was trained
        return r

    def ex_sets(self, d: date, item: Item, create: bool = False) -> list[dict]:
        r = self.rec(d, create)
        e = None
        if r is not None:
            e = r["ex"].setdefault(item.key, {"sets": [], "feel": ""}) if create else r["ex"].get(item.key)
        if e is None:
            return [{"done": False, "val": item.target} for _ in range(item.sets)]
        while len(e["sets"]) < item.sets:
            e["sets"].append({"done": False, "val": item.target})
        return e["sets"]

    def feel(self, d: date, eid: str) -> str:
        r = self.rec(d)
        return ((r or {}).get("ex", {}).get(eid) or {}).get("feel", "")

    def move_done(self, d: date, key: str) -> bool:
        return bool(((self.rec(d) or {}).get("moves") or {}).get(key))

    def toggle_move(self, d: date, key: str) -> bool:
        r = self.rec(d, create=True)
        r["moves"][key] = not r["moves"].get(key)
        self.save()
        return r["moves"][key]

    # ---------------------------------------------------------------- workout stopwatch (per day, persisted)
    def clock(self, d: date) -> int:
        """Seconds on the day's workout stopwatch. Only today's clock can be running."""
        c = (self.rec(d) or {}).get("clock") or {}
        since = c.get("since") if d == date.today() else None
        return int(c.get("acc", 0) + (time.time() - since if since else 0))

    def clock_running(self, d: date) -> bool:
        return d == date.today() and bool(((self.rec(d) or {}).get("clock") or {}).get("since"))

    def clock_toggle(self, d: date) -> bool:
        """Start / pause; returns True if now running."""
        c = self.rec(d, create=True).setdefault("clock", {"acc": 0, "since": None})
        if c.get("since"):
            c["acc"] = int(c.get("acc", 0) + time.time() - c["since"])
            c["since"] = None
        else:
            c["since"] = time.time()
        self.save()
        return bool(c["since"])

    def clock_reset(self, d: date) -> None:
        r = self.rec(d)
        if r and r.pop("clock", None) is not None:
            self.save()

    def toggle_set(self, d: date, item: Item, i: int) -> bool:
        s = self.ex_sets(d, item, create=True)[i]
        s["done"] = not s["done"]
        if s["val"] is None:
            s["val"] = item.target
        self.save()
        return s["done"]

    def adjust(self, d: date, item: Item, i: int | None, delta: int) -> None:
        ex = EXERCISES[item.key]
        sets = self.ex_sets(d, item, create=True)
        for k in (range(item.sets) if i is None else [i]):
            v = sets[k]["val"] if sets[k]["val"] is not None else item.target or 0
            sets[k]["val"] = max(0, v + delta * ex["step"])
        self.save()

    def cycle_feel(self, d: date, eid: str) -> str:
        r = self.rec(d, create=True)
        e = r["ex"].setdefault(eid, {"sets": [], "feel": ""})
        e["feel"] = FEELS[(FEELS.index(e.get("feel", "")) + 1) % len(FEELS)]
        self.save()
        return e["feel"]

    def counts(self, d: date) -> tuple[int, int]:
        done = planned = 0
        for it in self.plan(d):
            if it.kind == "move":
                planned += 1
                done += self.move_done(d, it.key)
            elif self.ex_mode(d, it.key) != "skip":   # a skipped exercise isn't counted either way
                planned += it.sets
                done += sum(1 for s in self.ex_sets(d, it)[:it.sets] if s["done"])
        return done, planned

    def status(self, d: date) -> str:
        t = self.session_type(d)
        if t == "REST":
            return "rest"
        if t == "PRE":
            return "pre"
        done, planned = self.counts(d)
        if planned and done >= planned:
            return "done"
        if done:
            return "partial"
        if t in OPTIONAL:
            return "optional"
        if d > date.today():
            return "future"
        if d < date.today():
            return "missed" if d.isoformat() >= self.profile.get("created", "") else "before"
        return "todo"

    # ---------------------------------------------------------------- history + stats
    def history(self, eid: str) -> list[tuple[str, list[dict], str]]:
        out = []
        for day, r in sorted(self.data["sessions"].items(), reverse=True):
            e = (r.get("ex") or {}).get(eid)
            if e and any(s.get("done") for s in e.get("sets", [])):
                out.append((day, [s for s in e["sets"] if s.get("done")], e.get("feel", "")))
        return out

    def notes(self, eid: str) -> dict[str, str]:
        """{date: note} for an exercise, including days where nothing was ticked."""
        return {day: e["note"] for day, r in self.data["sessions"].items()
                if (e := (r.get("ex") or {}).get(eid)) and e.get("note")}

    def modes(self, eid: str) -> dict[str, str]:
        return {day: e["mode"] for day, r in self.data["sessions"].items()
                if (e := (r.get("ex") or {}).get(eid)) and e.get("mode")}

    def move_history(self, mid: str) -> list[str]:
        return [day for day, r in sorted(self.data["sessions"].items(), reverse=True)
                if any(v and k.endswith(f"-{mid}") for k, v in (r.get("moves") or {}).items())]

    def ready(self, eid: str) -> str | None:
        """Why this exercise is ready for its next progression, or None."""
        ex = EXERCISES.get(eid)
        if ex is None or ex["unit"] == "min":
            return None
        h = self.history(eid)
        if len(h) >= 2 and h[0][2] == h[1][2] == "easy":
            return "felt easy two sessions in a row"
        if h and all((s.get("val") or 0) >= ex["cap"] for s in h[0][1]):
            return (f"reached the cap ({ex['cap']}{' s' if ex['unit'] in TIME_UNITS else ' reps'}): make it harder, "
                    "don't add more reps")
        return None

    def needs_heavier(self) -> list[str]:
        """Dumbbell exercises flagged ready to progress; several at once means 3 kg has become too light."""
        return [eid for eid, ex in EXERCISES.items() if "dumbbell" in ex["equip"].lower() and self.ready(eid)]

    def week_days(self, week: int) -> list[date]:
        s = self.start() + timedelta(days=7 * (week - 1))
        return [s + timedelta(days=i) for i in range(7)]

    def week_summary(self, week: int) -> dict:
        today = date.today()
        out = dict(sessions=0, complete=0, partial=0, done=0, planned=0, done_to_date=0, planned_to_date=0,
                   minutes=0)
        for d in self.week_days(week):
            r = self.rec(d) or {}
            for eid, e in (r.get("ex") or {}).items():
                if EXERCISES.get(eid, {}).get("unit") == "min":
                    out["minutes"] += sum((s.get("val") or 0) for s in e.get("sets", []) if s.get("done"))
            t = self.session_type(d)
            if t not in SESSION_FLOW or t in OPTIONAL:   # optional days never lower the completion rate
                continue
            out["sessions"] += 1
            done, planned = self.counts(d)
            out["done"] += done
            out["planned"] += planned
            if d <= today:
                out["done_to_date"] += done
                out["planned_to_date"] += planned
            st = self.status(d)
            out["complete"] += st == "done"
            out["partial"] += st == "partial"
        return out

    def totals(self) -> tuple[int, int]:
        """Strength workouts complete / partial (optional days aren't counted)."""
        complete = partial = 0
        for day in self.data["sessions"]:
            d = date.fromisoformat(day)
            if self.session_type(d) in OPTIONAL:
                continue
            st = self.status(d)
            complete += st == "done"
            partial += st == "partial"
        return complete, partial

    def rate_last_weeks(self, n: int = 4) -> float | None:
        cur = self.week_of(date.today())
        done = planned = 0
        for w in range(max(1, cur - n + 1), cur + 1):
            s = self.week_summary(w)
            done += s["done_to_date"]
            planned += s["planned_to_date"]
        return done / planned if planned else None

    # ---------------------------------------------------------------- measurements
    def measurements(self) -> list[dict]:
        return sorted(self.data["measurements"], key=lambda m: m["date"])

    def latest_weight(self) -> float | None:
        ws = [m["weight"] for m in self.measurements() if m.get("weight")]
        return ws[-1] if ws else None

    def upsert_measurement(self, entry: dict, old_id: str | None = None) -> None:
        ms = self.data["measurements"]
        if old_id:
            ms[:] = [m for m in ms if m.get("id") != old_id]
        entry.setdefault("id", f"m{int(time.time() * 1000)}")
        ms.append(entry)
        self.save()

    def delete_measurement(self, mid: str) -> None:
        self.data["measurements"] = [m for m in self.data["measurements"] if m.get("id") != mid]
        self.save()


# ================================================================ rendering helpers
BAR8 = " ▁▂▃▄▅▆▇█"
STATUS_GLYPH = {"done": ("✓", "bold #9ece6a"), "partial": ("◐", "bold #e0af68"), "todo": ("●", "bold #7aa2f7"),
                "missed": ("✗", "#f7768e"), "future": ("·", "dim"), "before": (" ", "dim"), "rest": ("–", "dim"),
                "pre": (" ", "dim"), "optional": ("○", "dim")}


def pbar(frac: float, width: int = 20) -> str:
    cells = round(max(0.0, min(1.0, frac)) * width)
    return "█" * cells + "░" * (width - cells)


def sparkline(vals: list[float]) -> str:
    """Total volume per session, oldest → newest (one character each)."""
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    return "".join(BAR8[1 + round((v - lo) / (hi - lo) * 7)] if hi > lo else BAR8[4] for v in vals)


def column_chart(points: list[tuple[str, float]], unit: str, height: int = 7) -> Text:
    """Vertical bar chart, one column per entry (last 12), y axis from just below min to just above max."""
    pts = points[-12:]
    t = Text()
    if not pts:
        return t
    vals = [v for _, v in pts]
    lo, hi = min(vals), max(vals)
    pad = max(0.5, (hi - lo) * 0.2)
    lo, hi = lo - pad, hi + pad
    col = 7
    for r in range(height - 1, -1, -1):
        label = f"{hi:6.1f} " if r == height - 1 else (f"{lo:6.1f} " if r == 0 else "       ")
        t.append(label, style="dim")
        t.append("│", style="dim")
        for _, v in pts:
            eighths = round((v - lo) / (hi - lo) * height * 8)
            fill = max(0, min(8, eighths - r * 8))
            t.append(f"  {BAR8[fill] * 3}  ", style="#7dcfff")
        t.append("\n")
    t.append("       └" + "─" * (col * len(pts)) + "\n", style="dim")
    t.append("        " + "".join(f"{d:^{col}}" for d, _ in pts) + "\n", style="dim")
    t.append("        " + "".join(f"{v:^{col}.1f}" for _, v in pts) + f"  {unit}\n")
    return t


def _links_md(eid: str) -> str:
    yt, gt, gu = links_for(eid)
    return f"## Links\n- ▶ **o** YouTube: {yt}\n- 📖 **O** {gt}: {gu}"


def routine_md(g: str) -> str:
    title, moves = ROUTINES[g]
    rows = "\n".join(f"{i}. **{MOVES[m]['name']}**, {dose}" for i, (m, dose) in enumerate(moves, 1))
    return (f"# {title}\n\n{ROUTINE_INTRO[g]}\n\n{rows}\n\nSelect a move (↓) for its own step-by-step guide "
            f"and links. Enter on this title row ticks the next move.\n\n" + _links_md(f"@{g}"))


def move_md(store: FitStore, mid: str) -> str:
    m = MOVES[mid]
    used = [(ROUTINES[g][0], dose) for g, (_, moves) in ROUTINES.items() for x, dose in moves if x == mid]
    lines = [f"# {m['name']}", "  \n".join(f"**{t.split(' · ')[0]}:** {dose}" for t, dose in used)]
    lines.append("*Watch it once before you start: **o** opens YouTube, **O** a written guide.*")
    lines.append("## How to do it\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(m["steps"], 1)))
    lines.append("## Watch for\n" + "\n".join(f"- {c}" for c in m["cues"]))
    lines.append("## Easier version\n" + m["easier"] + "\n\nSharp pain = stop this move for today.")
    lines.append(_links_md(f"move:{mid}"))
    h = store.move_history(mid)[:6]
    lines.append("## Your history\n" + (", ".join(h) if h else "_Not ticked yet._"))
    return "\n\n".join(lines)


def exercise_md(store: FitStore, eid: str, d: date | None = None) -> str:
    if eid.startswith("@"):
        return routine_md(eid[1:])
    if eid.startswith("move:"):
        return move_md(store, eid[5:])
    ex = EXERCISES[eid]
    d = d or date.today()
    w = max(1, store.week_of(d))
    n, val = store.planned_sets(ex, w), target(ex, w)
    days = [SESSION_TITLE[t] for t, ids in SESSION_EX.items() if eid in ids] + \
        [f"{SESSION_TITLE[t]} (Sat / Sun)" for t, ids in WEEKEND_EXTRA.items() if eid in ids]
    rng = f"{ex['lo']}–{ex['hi']}" if ex["lo"] != ex["hi"] else f"{ex['lo']}"
    lines = [f"# {ex['name']}",
             f"**Targets:** {ex['muscles']}  \n**Equipment:** {ex['equip']}  \n"
             f"**Programme:** {ex['sets']} × {rng} {unit_label(ex['unit'])}"
             f"{' · ' + ', '.join(days) if days else ''}  \n"
             f"**This week (week {w}):** {fmt_dose(ex, n, val)}  \n**Rest:** {ex['rest']}"]
    if ex.get("fixed"):   # low-rep pull-up work: the weekly "reps left" rule doesn't fit a max of 1–3
        lines.append("**Tempo (pull-ups):** Pause 1 s at the top, lower over 2–3 s to straight arms. Stop each set "
                     "with about 1 clean rep left; a rep you can't finish becomes a slow negative.")
    elif ex["unit"] != "min":
        lines.append(f"**Tempo ({phase(w)[0].lower()}):** {tempo_note(w)}")
    if ex["warmset"]:
        lines.append(f"**Warm-up set:** {ex['warmset']}")
    mode, note = store.ex_mode(d, eid), store.ex_note(d, eid)
    if mode:
        lines.append(f"**{d:%a %d %b}:** {'skipped (not counted)' if mode == 'skip' else 'did the easier version'}"
                     " · **s** changes it")
    if note:
        lines.append(f"**Note ({d:%d %b}):** {note}")
    why = store.ready(eid)
    if why:
        lines.append(f"**⬆ Ready to progress** ({why}): next step → *{ex['harder'][0]}*")
        if "dumbbell" in ex["equip"].lower() and w >= 9:
            lines.append("*3 kg is running out for this one: adjustable dumbbells are the next step.*")
    lines.append("*Watch it once before your first set: **o** opens YouTube, **O** a written guide. "
                 "**a** asks the Coach.*")
    lines.append("## How to do it\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(ex["steps"], 1)))
    lines.append("## Common mistakes\n" + "\n".join(f"- {m}" for m in ex["mistakes"]))
    lines.append("## Breathing and technique\n" + ex["breathing"])
    lines.append("## Uncomfortable? Use this instead\n" + ex["easier"] +
                 "\n\nSharp pain = stop that exercise for today.")
    lines.append("## When it gets too easy\nIt's too easy when every set feels *easy* (or you could do 4+ more "
                 "clean reps) two sessions in a row. Then move one step down this list instead of adding "
                 "endless reps:\n\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(ex["harder"], 1)))
    lines.append(_links_md(eid))
    h = {day: (sets, feel) for day, sets, feel in store.history(eid)}
    notes, modes = store.notes(eid), store.modes(eid)
    days_logged = sorted(set(h) | set(notes) | set(modes), reverse=True)[:8]
    if days_logged:
        rows = []
        for day in days_logged:
            sets, feel = h.get(day, ([], ""))
            done = f"{', '.join(str(s.get('val', '')) for s in sets)} {unit_label(ex['unit'])}" if sets else "–"
            m = {"skip": "skipped", "easier": "easier"}.get(modes.get(day, ""), "")
            rows.append(f"| {day} | {done} | {feel or '–'} | {m or '–'} | {notes.get(day, '') or '–'} |")
        lines.append("## Your history\n| Date | Sets done | Felt | Version | Note |\n|---|---|---|---|---|\n"
                     + "\n".join(rows))
    else:
        lines.append("## Your history\n_No sets logged yet._")
    return "\n\n".join(lines)


# ---------------------------------------------------------------- overview pieces (cards)
def overview_head(store: FitStore) -> Text:
    today = date.today()
    w = store.week_of(today)
    h = Text()
    h.append(f"{today:%A %d %B}", style="bold")
    h.append(f"   ·   week {w} of {PROGRAM_WEEKS} · {phase(w)[0].split(' · ')[0]}: {phase(w)[1]}" if w >= 1
             else "   ·   program not started", style="dim")
    h.append("   ·   ↑↓ move between cards, ←→ between days, Enter or click opens", style="dim italic")
    if store.warning:
        h.append(f"\n⚠ {store.warning}", style="bold #e0af68")
    return h


def today_card(store: FitStore) -> Text:
    today = date.today()
    t = store.session_type(today)
    c = Text()
    c.append(SESSION_TITLE[t], style="bold #7dcfff")
    if t in SESSION_FLOW:
        c.append(f"  ·  {session_time(t, today)}  ·  {SESSION_FOCUS[t]}", style="dim")
        c.append("\n")
        done, planned = store.counts(today)
        c.append(f"{pbar(done / planned if planned else 0, 30)}  {done}/{planned} done\n")
        c.append(" · ".join(flow_names(t)) + "\n", style="dim")
        if t in OPTIONAL:
            c.append("Optional: recovery day. Do it if you feel like it; it never counts as missed.\n", style="dim")
        c.append("Enter / click → " + ("start the workout" if not done else "open the checklist"), style="italic")
    elif t == "PRE":
        c.append(f"\nStarts {store.start():%A %d %B}. Change the start date in Settings.", style="dim")
    else:
        c.append("\nRest. Walk if you like, sleep well, eat enough protein.", style="dim")
    nxt = store.next_workout(today)
    if nxt:
        c.append(f"\nNext workout: {SESSION_TITLE[store.session_type(nxt)]}, {nxt:%A %d %b}", style="bold")
    return c


def day_chip(store: FitStore, d: date, with_date: bool) -> Text:
    g, style = STATUS_GLYPH[store.status(d)]
    label = f"{d:%d}" if with_date else f"{d:%a}"
    return Text(f"{label} {SESSION_SHORT[store.session_type(d)]} {g}", style=style)


def week_text(store: FitStore) -> Text:
    w = store.week_of(date.today())
    s = store.week_summary(max(1, w))
    pct = s["done"] / s["planned"] if s["planned"] else 0
    t = Text(f"{pbar(pct, 30)}  {round(pct * 100)}% of this week's strength plan · "
             f"{s['complete']} of {s['sessions']} workouts complete")
    if s["partial"]:
        t.append(f", {s['partial']} partial")
    if s["minutes"]:
        t.append(f" · {s['minutes']} min walking")
    t.append("\nFull body A → B → C in rotation on Tue · Thu (30–40 min) · Sat · Sun (40–50 min, + arm/core block); "
             "a missed one moves to the next training day   ·   Mon posture, Wed/Fri walk: optional", style="dim")
    return t


def weigh_card(store: FitStore) -> Text:
    complete, partial = store.totals()
    rate = store.rate_last_weeks()
    t = Text()
    t.append(f"{complete} workouts complete · {partial} partial")
    if rate is not None:
        t.append(f" · completion rate (last 4 weeks): {round(rate * 100)}%")
    ms = store.measurements()
    if ms:
        last = ms[-1]
        bits = ([f"{last['weight']:.1f} kg"] if last.get("weight") else []) + \
               ([f"waist {last['waist']:.1f} cm"] if last.get("waist") else [])
        t.append(f"\nLatest: {' · '.join(bits)}  ({last['date']})")
        due = (date.today() - date.fromisoformat(last["date"])).days >= 7
        t.append("\nEnter / click → " + ("add this week's weigh-in" if due else "open Progress"),
                 style="bold #e0af68" if due else "italic")
    else:
        t.append("\nNo weight/waist yet. Enter / click → add your first entry", style="bold #e0af68")
    return t


def coach_card() -> Text:
    t = Text("Questions about form, soreness, food, swapping an exercise, or how your week went?\n")
    t.append("Enter / click → talk to the Coach (Alt+3). On any exercise, a asks about that exercise.",
             style="italic")
    return t


def focus_text(store: FitStore) -> Text:
    w = store.week_of(date.today())
    label, title, body = phase(w)
    t = Text()
    t.append(f"Week {max(w, 1)} of {PROGRAM_WEEKS} · {label}: {title}\n", style="bold #bb9af7")
    t.append(body)
    return t


def ready_card(store: FitStore) -> Text | None:
    ready = [(eid, why) for eid in EXERCISES if (why := store.ready(eid))]
    if not ready:
        return None
    t = Text()
    for eid, why in ready:
        t.append(f"{EXERCISES[eid]['name']}: ", style="bold")
        t.append(f"{EXERCISES[eid]['harder'][0]}  ")
        t.append(f"({why})\n", style="dim")
    heavy = store.needs_heavier()
    if len(heavy) >= 3 or (heavy and store.week_of(date.today()) >= 9):
        t.append("Equipment: ", style="bold #e0af68")
        t.append(f"{len(heavy)} dumbbell exercise{'s are' if len(heavy) > 1 else ' is'} past what 3 kg can "
                 "challenge. Adjustable dumbbells (a pair going up to ~10–12 kg each) are the upgrade that keeps "
                 "rows, RDLs, squats and presses growing.\n")
    t.append("Enter / click → open it in the Library", style="italic")
    return t


def calendar_notes(store: FitStore) -> Group:
    cur = store.week_of(date.today())
    legend = Text("✓ complete   ◐ partial   ● today, not started   ✗ missed   · planned   ○ optional\n"
                  "←→ day · ↑↓ week · Enter or click opens that day's checklist (tick past days there too)",
                  style="dim")
    sched = Text()
    sched.append("\nWeekly pattern\n", style="bold")
    for t, day in (("MOB", "Mon"), ("T", "Tue"), ("WALK", "Wed"), ("T", "Thu"), ("WALK", "Fri"),
                   ("W", "Sat"), ("W", "Sun")):
        if t == "T":
            sched.append(f"{day}  {'Training: next of A → B → C':<34} {SESSION_TIME['A']}\n", style="bold #7dcfff")
        elif t == "W":
            sched.append(f"{day}  {'Training: next of A → B → C + extra':<34} {WEEKEND_TIME}\n", style="bold #e0af68")
        else:
            sched.append(f"{day}  {SESSION_TITLE[t]:<34} {SESSION_TIME[t]:<10} {SESSION_FOCUS[t]}\n", style="dim")
    for t in ROTATION:
        sched.append(f"  {SESSION_TITLE[t]} · {SESSION_FOCUS[t]} · Sat/Sun extra: "
                     f"{', '.join(EXERCISES[e]['name'] for e in WEEKEND_EXTRA[t])}\n", style="")
    sched.append("Four training days: three full-body sessions in rotation, each hitting push, pull, shoulders, legs "
                 "and core. Weekends add an arm (+ core) block: longer than a weekday, still leaving the day for "
                 "your own work. Missed a day? The next training day does that session: nothing is skipped and "
                 "nothing is doubled. x on the Workout page switches a day's session.\n", style="dim")
    sched.append("Short on time? Rest 60 s and pair the arm exercises back-to-back.\n", style="dim")
    prog = Text()
    prog.append(f"\n{PROGRAM_WEEKS}-week progression\n", style="bold")
    for i, (a, b, title, body) in enumerate(PHASES, 1):
        now = a <= cur <= b
        prog.append(f"Phase {i} · weeks {a}–{b}: {title}. ", style="bold #bb9af7" if now else "bold")
        prog.append(body + "\n", style="" if now else "dim")
    prog.append(f"After week {PROGRAM_WEEKS}: {PHASE_AFTER[1]}\n", style="dim")
    prog.append("\nWith 3–6 kg dumbbells, overload comes from: slower lowering, pauses, one-leg / one-arm "
                "versions, harder bodyweight variations, more reps up to a cap, and extra sets when recovery "
                "allows. Past the cap, change the exercise, not the rep count.", style="italic")
    return Group(legend, sched, prog)


def ask_prefix(store: FitStore, eid: str | None, d: date) -> str:
    """The question started for the Coach when a is pressed on an exercise."""
    if not eid:
        return ""
    name = eid_name(eid)
    bits = []
    if eid in EXERCISES:
        it = next((i for i in store.plan(d) if i.key == eid), None)
        if it:
            sets = store.ex_sets(d, it)
            done = [str(s["val"]) for s in sets[:it.sets] if s["done"]]
            bits.append(f"plan {it.dose}")
            bits.append(f"{d:%a %d %b} done: {', '.join(done) if done else 'nothing yet'}")
            if store.feel(d, eid):
                bits.append(f"felt {store.feel(d, eid)}")
    ctx = f" ({'; '.join(bits)})" if bits else ""
    return f"About {name}{ctx}: "


def coach_context(data_file: Path) -> str:
    return f"""\
You are the fitness coach on the "Coach" page of {pc.NAME}'s Today dashboard (fitness mode, F2), not a normal terminal.

{pc.text("fitness-coach.md")}

The plan and every exercise's content: {Path(__file__).resolve()} (SESSION_FLOW, EXERCISES, MOVES, ROUTINES, \
PHASES, NUTRITION_MD). His logs, profile and weekly weight/waist: {data_file} (sessions: date -> type, \
moves {{routine-move: bool}}, ex {{id: {{sets: [{{done, val}}], feel, mode: ''|easier|skip, note}}}}; measurements). \
Read them when a question depends on his progress; the file is live. Week 1 starts on profile.start.

How to coach: short, direct, practical, and challenging enough to build muscle (don't water it down). Form \
cues, what he should feel and where, easier and harder options that work with his bench, pull-up station, 3–6 kg \
dumbbells and bodyweight, how to fit sessions into the time he has. Use his logged data when it matters.

Safety: never encourage training through sharp pain; give the easier alternative. No aggressive neck \
stretching, forced toe-touching or painful overhead work (overhead press / pike push-ups: pain-free range \
only). Bench: pin seated, never step up onto its end, no spotter so 2–3 reps in reserve on presses. Red flags (chest pain, \
dizziness, fainting, numbness or tingling down an arm, neck pain that persists or worsens, joint pain lasting \
days) → stop and see a doctor or physiotherapist. Don't diagnose. No calorie deficit by default; calorie \
numbers only from his own entered measurements, as estimates. Ab work doesn't spot-reduce belly fat. Don't \
promise results; a single weigh-in proves nothing.

Rules from living inside the app:
- Log for him when he tells you what he did (sets and reps, skipped/easier, how it felt, notes, warm-up or \
cool-down ticks, weigh-ins): use `python3 {Path(__file__).resolve().with_name('fitlog.py')}` (run it with -h; \
`show today` first to see the plan's ids and what's already logged). The dashboard picks the change up within a \
second. Never hand-edit fitness.json. Log only what he said; if the reps are unclear, ask once. Confirm what you \
logged in one line.
- Edit today_fitness.py only when he asks; then commit and `git push` it yourself (the folder is a git repo, see its CLAUDE.md; never commit personal/). He loads changes with \
`today-launch --restart` (he runs it); this page reopens this conversation afterwards.
- Your process dies with the dashboard window: never restart, kill or quit the dashboard.
- Phone data (Fit Cam app, on-phone pose detection, synced to the FITCAM_SYNC folder): \
`python3 {Path(__file__).resolve().with_name('fitform.py')} show [DATE]` prints each recorded set's reps the camera saw, \
lowering / lifting time, slowdown (≥1.6× ≈ near failure, <1.15× ≈ lots in reserve), range loss and form checks, \
plus paths of up to 2 small frames per set: open them with Read to look at his position. Sets are logged into \
fitness.json automatically. Angles are 2-D estimates from one camera: treat them as cues, not measurements.
- Plan v2 was decided with him in Claude Code session {PLAN_SESSION} (13 Dec 2026; transcript \
~/.claude/projects/<this folder's project>/{PLAN_SESSION}.jsonl, summary in the vault note \
Conversations/Claude Code/2026-11-17--today-dashboard-fitness-mode.md). The decision record is PLAN_WHY_MD in \
today_fitness.py (not shown in the UI: read it before changing the plan). Treat it as agreed: don't move back to a split or \
fixed weekdays, or raise the volume, unless he asks.
- This session is only about fitness: skip the career planner announcement, the career rules and vault \
session notes unless he asks."""


def progress(store: FitStore) -> Group:
    parts: list = []
    ms = store.measurements()
    t = Text()
    t.append("Body measurements (weekly)\n", style="bold")
    if not ms:
        t.append("No entries yet. Press n (in the list on the right) to add weight and waist.\n"
                 "Weigh in once a week: same day, in the morning, after the toilet, before eating.\n"
                 "Waist: tape at the level of the navel, relaxed, after breathing out.\n", style="dim")
        parts.append(t)
    else:
        parts.append(t)
        wts = [(datetime.fromisoformat(m["date"]).strftime("%d/%m"), m["weight"]) for m in ms if m.get("weight")]
        wai = [(datetime.fromisoformat(m["date"]).strftime("%d/%m"), m["waist"]) for m in ms if m.get("waist")]
        for label, pts, unit in (("Weight", wts, "kg"), ("Waist", wai, "cm")):
            if not pts:
                continue
            ch = Text()
            ch.append(f"{label}", style="bold #7dcfff")
            if len(pts) >= 2:
                delta = pts[-1][1] - pts[0][1]
                ch.append(f"   {pts[-1][1]:.1f} {unit}, {delta:+.1f} {unit} since {pts[0][0]}", style="")
            ch.append("\n")
            ch.append(column_chart(pts, unit))
            parts.append(ch)
        parts.append(Text(
            "How to read this: weight moves 1–2 kg from day to day with water, salt and food, so a single "
            "number proves nothing, neither fat gain nor fat loss. Look at the trend over 3–4 weeks. When "
            "building muscle, a steady or slowly rising weight with a steady or falling waist is a good sign. "
            "Strength, photos and how clothes fit add the context.\n", style="italic dim"))
    parts.append(Text("Optional: take front / side / back photos once a month, same light and time of day "
                      "(note it in the weekly entry).\n", style="dim"))

    complete, partial = store.totals()
    rate = store.rate_last_weeks()
    s = Text()
    s.append("\nWorkouts\n", style="bold")
    s.append(f"{complete} complete · {partial} partial")
    if rate is not None:
        s.append(f" · completion rate, last 4 weeks: {round(rate * 100)}%")
    s.append("\n")
    parts.append(s)

    cur = store.week_of(date.today())
    comp = []
    for w in range(max(1, cur - 11), cur + 1):
        x = store.week_summary(w)
        if x["planned_to_date"]:
            comp.append((f"W{w}", 100 * x["done_to_date"] / x["planned_to_date"]))
    if comp:
        ch = Text()
        ch.append("Strength-plan completion per week", style="bold #7dcfff")
        ch.append("   (sets and moves done ÷ planned, to date)\n", style="dim")
        ch.append(column_chart(comp, "%", height=5))
        parts.append(ch)

    wk = Table(title="Weekly activity", title_justify="left", title_style="bold", box=box.SIMPLE_HEAD,
               show_edge=False, pad_edge=False)
    for c, j in (("Week", "left"), ("Workouts", "right"), ("Sets & items", "right"), ("Completion", "right"),
                 ("Walking", "right")):
        wk.add_column(c, justify=j)
    for w in range(max(1, cur - 7), cur + 1):
        x = store.week_summary(w)
        days = store.week_days(w)
        pct = x["done_to_date"] / x["planned_to_date"] if x["planned_to_date"] else 0
        wk.add_row(f"W{w} ({days[0]:%d %b})", f"{x['complete']}/{x['sessions']}" +
                   (f" (+{x['partial']} partial)" if x["partial"] else ""),
                   f"{x['done']}/{x['planned']}", f"{round(pct * 100)}%", f"{x['minutes']} min")
    parts.append(wk)

    perf = Table(title="\nExercise performance", title_justify="left", title_style="bold", box=box.SIMPLE_HEAD,
                 show_edge=False, pad_edge=False)
    for c in ("Exercise", "Sessions", "Last", "Best set", "Trend", "Felt (last 2)", "Status"):
        perf.add_column(c)
    any_rows = False
    for eid, ex in EXERCISES.items():
        if ex["unit"] == "routine":
            continue
        h = store.history(eid)
        if not h:
            continue
        any_rows = True
        u = unit_label(ex["unit"])
        last_day, last_sets, _ = h[0]
        best = max((s.get("val") or 0) for _, sets, _ in h for s in sets)
        why = store.ready(eid)
        perf.add_row(ex["name"], str(len(h)),
                     f"{last_day[5:]}: {', '.join(str(s.get('val')) for s in last_sets)} {u}",
                     f"{best} {u}", Text(sparkline([sum((s.get("val") or 0) for s in sets)
                                                    for _, sets, _ in reversed(h[:10])]), style="#7dcfff"),
                     " / ".join(f or "–" for _, _, f in h[:2]),
                     Text("⬆ ready" if why else "keep going", style="bold #9ece6a" if why else "dim"))
    if any_rows:
        parts.append(perf)
    else:
        parts.append(Text("\nExercise performance: nothing logged yet. Tick sets on the Workout page.", style="dim"))
    return Group(*parts)


def nutrition(store: FitStore) -> RichMarkdown:
    p = store.profile
    wt = store.latest_weight()
    extra = ["## Your numbers"]
    if wt:
        extra.append(f"- **Protein:** about **{round(wt * 1.6)}–{round(wt * 2.0)} g a day** (1.6–2.0 g per kg at "
                     f"{wt:.1f} kg, the range that supports muscle gain), spread over 3–4 meals, ~25–40 g each. "
                     "Example: 3 eggs (~18 g) + 150 g chicken (~45 g) + dal, curd and milk (~25 g) + the rest of "
                     "the day's food.")
    else:
        extra.append("- **Protein:** about 1.6–2.0 g per kg of body weight a day for muscle gain. Add a weight "
                     "entry (Progress, n) and this turns into grams.")
    age, h, sex = p.get("age"), p.get("height_cm"), p.get("sex")
    if wt and age and h and sex in ("male", "female"):
        bmr = 10 * wt + 6.25 * h - 5 * age + (5 if sex == "male" else -161)
        lo_m, hi_m = bmr * 1.375, bmr * 1.55
        extra.append(f"- **Estimated maintenance:** roughly **{round(lo_m, -1):.0f}–{round(hi_m, -1):.0f} kcal/day** "
                     f"(Mifflin-St Jeor estimate ≈ {bmr:.0f} kcal at rest × a light-to-moderate activity factor). "
                     "It's an estimate that can be off by 10–15%.")
        extra.append("- **Recomposition:** eat around that maintenance range with the protein above; no deficit. "
                     "Check the 3–4 week trend: weight and waist both flat and strength stalling → add ~150–250 "
                     "kcal a day (an extra egg + a banana, or a glass of milk + peanuts). Waist rising steadily → "
                     "back toward maintenance. Always hungry or tired → eat more, not less.")
    else:
        extra.append("- **Calories:** enter age, height and sex in Settings and your weight (and waist) on "
                     "Progress to see an estimated maintenance range. Until then there's no calorie target, just "
                     "the habits below.")
    extra.append(f"- Further reading (**O** / **o** open them): ICMR-NIN Dietary Guidelines for Indians ({NIN_GUIDE}) · "
                 f"NHS Eat well ({NHS_EAT})")
    title, rest = NUTRITION_MD.split("\n", 1)
    return RichMarkdown(title + "\n\n" + "\n".join(extra) + "\n" + rest)


def open_url(url: str) -> None:
    subprocess.Popen(["xdg-open", url], start_new_session=True, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


# ================================================================ widgets
PAGES = [("overview", "Overview"), ("workout", "Workout"), ("coach", "Coach"), ("calendar", "Calendar"),
         ("library", "Library"), ("progress", "Progress"), ("nutrition", "Nutrition"), ("form", "Form"),
         ("settings", "Settings"), ("help", "Help")]


def _view(w) -> "FitnessView":
    return next(a for a in w.ancestors_with_self if isinstance(a, FitnessView))


class ModeLabel(Static):
    """Clickable '⇄' label in the top line: same as F2."""

    def on_click(self) -> None:
        self.app.action_toggle_mode()


class FormModal(ModalScreen):
    """A small form: one Input per field. Enter moves to the next field / saves on the last. Esc cancels.
    `check(values) -> error or None` validates before closing."""
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    FormModal { align: center middle; }
    #fm { width: 64; height: auto; border: round $accent; background: $panel; padding: 1 2; }
    #fm .fm-label { color: $text-muted; margin-top: 1; }
    #fm-err { color: $error; height: auto; margin-top: 1; }
    #fm-hint { color: $text-muted; margin-top: 1; }
    """

    def __init__(self, title: str, fields: list[tuple[str, str, str, str]], check=None) -> None:
        super().__init__()
        self.title_text, self.fields, self.check = title, fields, check

    def compose(self):
        with Vertical(id="fm"):
            yield Static(Text(self.title_text, style="bold"))
            for key, label, value, placeholder in self.fields:
                yield Static(label, classes="fm-label")
                yield Input(value=value, placeholder=placeholder, id=f"fm-{key}")
            yield Static("", id="fm-err")
            yield Static("Enter: next field / save · Esc: cancel", id="fm-hint")

    def on_mount(self) -> None:
        self.query(Input).first().focus()

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        ev.stop()
        inputs = list(self.query(Input))
        i = inputs.index(ev.input)
        if i < len(inputs) - 1:
            inputs[i + 1].focus()
            return
        values = {k: self.query_one(f"#fm-{k}", Input).value.strip() for k, *_ in self.fields}
        err = self.check(values) if self.check else None
        if err:
            self.query_one("#fm-err", Static).update(err)
            return
        self.dismiss(values)

    def action_cancel(self) -> None:
        self.dismiss(None)


class FitList(OptionList):
    """OptionList that remembers a row object per option (self.rows[i])."""

    def __init__(self, id: str) -> None:
        super().__init__(id=id, classes="fit-list")
        self.rows: list[dict] = []

    def set_rows(self, rows: list[tuple[Text, dict | None]], keep: int | None = None) -> None:
        old = self.highlighted if keep is None else keep
        self.clear_options()
        self.rows = [r or {} for _, r in rows]
        self.add_options([Option(p, disabled=r is None) for p, r in rows])
        if self.rows:
            idx = min(old if old is not None else 0, len(self.rows) - 1)
            if self.rows[idx] == {}:   # a header: move to the next selectable row
                nxt = [i for i in range(idx, len(self.rows)) if self.rows[i]]
                idx = nxt[0] if nxt else idx
            self.highlighted = idx

    def row(self) -> dict:
        i = self.highlighted
        return self.rows[i] if i is not None and 0 <= i < len(self.rows) else {}


class WorkoutList(FitList):
    BINDINGS = [Binding("space", "toggle", "Tick", show=False),
                Binding("plus,equals_sign", "adjust(1)", "+", show=False),
                Binding("minus,underscore", "adjust(-1)", "-", show=False),
                Binding("d", "feel", "Feel", show=False),
                Binding("s", "mode", "Easier / skip", show=False),
                Binding("n", "note", "Note", show=False),
                Binding("x", "switch", "Switch session", show=False)]

    def action_switch(self) -> None:
        _view(self).workout_switch()

    def action_mode(self) -> None:
        _view(self).workout_mode()

    def action_note(self) -> None:
        _view(self).workout_note()

    def action_toggle(self) -> None:
        _view(self).workout_toggle()

    def action_adjust(self, delta: int) -> None:
        _view(self).workout_adjust(delta)

    def action_feel(self) -> None:
        _view(self).workout_feel()


class MeasureList(FitList):
    BINDINGS = [Binding("n", "add", "Add entry", show=False),
                Binding("x", "delete", "Delete", show=False)]

    def action_add(self) -> None:
        _view(self).measure_edit(None)

    def action_delete(self) -> None:
        _view(self).measure_delete()


class FitCard(Static, can_focus=True):
    """A bordered, focusable card on the Overview page: Enter or a click runs its action."""
    BINDINGS = [Binding("enter,space", "activate", show=False),
                Binding("down,j", "move(1)", show=False), Binding("up,k", "move(-1)", show=False)]

    def __init__(self, title: str, id: str) -> None:
        super().__init__(id=id, classes="fit-card")
        self.border_title = title

    def on_click(self) -> None:
        self.focus()
        self.action_activate()

    def action_activate(self) -> None:
        _view(self).card_action(self.id)

    def action_move(self, step: int) -> None:
        _view(self).overview_move(self, step)


class DayChip(Static, can_focus=True):
    """One day (Overview week strip or Calendar grid). Enter or a click opens it on the Workout page."""
    BINDINGS = [Binding("enter,space", "activate", show=False),
                Binding("left,h", "step(-1)", show=False), Binding("right,l", "step(1)", show=False),
                Binding("up,k", "vstep(-1)", show=False), Binding("down,j", "vstep(1)", show=False)]

    def __init__(self, day: date, grid: bool, id: str | None = None) -> None:
        super().__init__(id=id, classes="day-chip" + (" grid-chip" if grid else " week-chip"))
        self.day, self.grid = day, grid

    def on_click(self) -> None:
        self.focus()
        self.action_activate()

    def action_activate(self) -> None:
        _view(self).open_day(self.day)

    def action_step(self, n: int) -> None:
        _view(self).chip_move(self, n)

    def action_vstep(self, n: int) -> None:
        v = _view(self)
        v.chip_move(self, 7 * n) if self.grid else v.overview_move(self, n)


class FitnessView(Vertical):
    """The whole fitness mode: top line, page bar, pages."""
    BINDINGS = [
        Binding("h", "cycle(-1)", show=False), Binding("l", "cycle(1)", show=False),
        Binding("j", "scroll(1)", show=False), Binding("k", "scroll(-1)", show=False),
        Binding("ctrl+d", "scroll(10)", show=False), Binding("ctrl+u", "scroll(-10)", show=False),
        Binding("g", "scroll_edge(0)", show=False), Binding("G", "scroll_edge(1)", show=False),
        Binding("left_square_bracket", "day(-1)", show=False),
        Binding("right_square_bracket", "day(1)", show=False),
        Binding("o", "open_link(0)", show=False), Binding("O", "open_link(1)", show=False),
        Binding("a", "ask", show=False),
        Binding("t", "rest", show=False), Binding("r", "render_all", show=False),
        Binding("w", "stopwatch", show=False), Binding("W", "stopwatch_reset", show=False),
        Binding("c", "countdown(0)", show=False), Binding("C", "countdown(1)", show=False),
        Binding("question_mark", "page('help')", show=False),
        Binding("escape", "noop", show=False),
    ]
    DEFAULT_CSS = """
    FitnessView { height: 1fr; }
    #fit-top { height: 1; background: $boost; padding: 0 2; }
    #fit-status { width: 1fr; }
    #fit-mode { width: auto; color: $accent; text-style: bold; }
    #fit-tabs { height: 2; }
    #fit-pages { height: 1fr; }
    .fit-page { height: 1fr; padding: 0 1; }
    .fit-scroll { padding: 1 2; }
    .fit-list { width: 1fr; height: 1fr; border: round $primary-darken-1; border-title-color: $accent; }
    .fit-list:focus { border: round $accent; }
    .fit-side { width: 1fr; height: 1fr; border: round $primary-darken-1; border-title-color: $accent;
                padding: 0 1; }
    .fit-card { border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; height: auto;
                margin: 0 0 1 0; }
    .fit-card:hover { background: $boost; }
    .fit-card:focus { border: round $accent; background: $boost; }
    .day-chip { height: 1; padding: 0 1; }
    .day-chip:hover { background: $boost; }
    .day-chip:focus { background: $accent; color: $background; text-style: bold; }
    .week-chip { width: auto; margin: 0 1 0 0; }
    #fo-week { border: round $primary-darken-1; border-title-color: $accent; padding: 0 1; height: auto;
               margin: 0 0 1 0; }
    #fo-chips { height: 1; }
    #fo-head, #fo-focus { margin: 0 0 1 0; }
    #fc-grid { grid-size: 9; grid-columns: 10 14 14 14 14 14 14 14 6; grid-rows: 1; height: auto;
               margin: 0 0 1 0; }
    .fc-head { text-style: bold; padding: 0 1; }
    #fw-left { width: 1fr; height: 1fr; }
    #fw-head { height: auto; padding: 0 1; }
    #fp-list { width: 52; }
    #fs-list { width: 64; }
    #ff-list { width: 44; }
    #fit-coach { padding: 0; }
    #coach-term { height: 1fr; width: 1fr; }
    """

    def __init__(self, path: Path, id: str = "fit", coach=None) -> None:
        super().__init__(id=id)
        self.store = FitStore(path)
        self.coach = coach
        self.day_offset = 0
        self.rest_end: float | None = None
        self.cd_end: float | None = None      # countdown timer (holds, stretches, custom)
        self.cd_label = ""
        self._pending_clock_reset = False
        self._pending_delete: str | None = None
        self._cal_weeks: tuple[int, int] | None = None
        self._wday: date | None = None
        self._fc_next = 0.0            # Fit Cam: next inbox check / plan export (see _fitcam_tick)
        self._fc_plan_next = 0.0
        self._fc_sig: tuple | None = None
        self._fc_err = ""

    # ---------------------------------------------------------------- layout
    def compose(self):
        with Horizontal(id="fit-top"):
            yield Static(id="fit-status")
            yield ModeLabel("⇄ Career  F1", id="fit-mode")
        yield Tabs(*[Tab(label, id=f"ft-{key}") for key, label in PAGES], id="fit-tabs")
        with ContentSwitcher(initial="fit-overview", id="fit-pages"):
            with VerticalScroll(id="fit-overview", classes="fit-page fit-scroll"):
                yield Static(id="fo-head")
                yield FitCard("Today", "fo-today")
                with Vertical(id="fo-week"):
                    with Horizontal(id="fo-chips"):
                        for i in range(7):
                            yield DayChip(date.today(), grid=False, id=f"fo-day{i}")
                    yield Static(id="fo-weeksum")
                yield FitCard("Progress & weigh-in", "fo-weigh")
                yield FitCard("Coach", "fo-coach")
                yield Static(id="fo-focus")
                yield FitCard("⬆ Ready to progress", "fo-ready")
                yield Static(RichMarkdown(SAFETY_MD), id="fo-safety")
            with Horizontal(id="fit-workout", classes="fit-page"):
                with Vertical(id="fw-left"):
                    yield Static(id="fw-head")
                    yield WorkoutList("fw-list")
                with VerticalScroll(id="fw-side", classes="fit-side"):
                    yield Markdown(id="fw-detail")
            with VerticalScroll(id="fit-calendar", classes="fit-page fit-scroll"):
                yield Grid(id="fc-grid")
                yield Static(id="fc-notes")
            with Horizontal(id="fit-library", classes="fit-page"):
                yield FitList("fl-list")
                with VerticalScroll(id="fl-side", classes="fit-side"):
                    yield Markdown(id="fl-detail")
            with Horizontal(id="fit-progress", classes="fit-page"):
                with VerticalScroll(id="fp-side", classes="fit-side fit-scroll"):
                    yield Static(id="fp-body")
                yield MeasureList("fp-list")
            with VerticalScroll(id="fit-nutrition", classes="fit-page fit-scroll"):
                yield Static(id="fn-body")
            with Vertical(id="fit-coach", classes="fit-page"):
                if self.coach is not None:
                    yield self.coach
                else:
                    yield Static("The Coach needs the dashboard's Claude terminal.", id="coach-missing")
            with Horizontal(id="fit-form", classes="fit-page"):
                yield FitList("ff-list")
                with VerticalScroll(id="ff-side", classes="fit-side fit-scroll"):
                    yield Static(id="ff-body")
            with Horizontal(id="fit-settings", classes="fit-page"):
                yield FitList("fs-list")
                with VerticalScroll(id="fs-side", classes="fit-side fit-scroll"):
                    yield Static(id="fs-body")
            with VerticalScroll(id="fit-help", classes="fit-page fit-scroll"):
                yield Static(RichMarkdown(HELP_MD + "\n" + SAFETY_MD))

    def on_mount(self) -> None:
        for sel, title in (("#fw-list", "Checklist"), ("#fl-list", "Exercises"), ("#fp-list", "Weekly entries"),
                           ("#fs-list", "Settings"), ("#fw-side", "How to"), ("#fl-side", "How to"),
                           ("#fp-side", "Progress"), ("#fo-week", "This week"),
                           ("#ff-list", "Phone sets (Fit Cam)"), ("#ff-side", "Form analysis")):
            self.query_one(sel).border_title = title
        self.set_interval(1, self._tick)
        self.render_all()

    # ---------------------------------------------------------------- pages
    @property
    def page(self) -> str:
        return (self.query_one("#fit-pages", ContentSwitcher).current or "fit-overview")[4:]

    def action_page(self, key: str) -> None:
        self.query_one("#fit-tabs", Tabs).active = f"ft-{key}"

    def show_index(self, i: int) -> None:
        self.action_page(PAGES[max(0, min(i, len(PAGES) - 1))][0])

    def action_cycle(self, step: int) -> None:
        keys = [k for k, _ in PAGES]
        self.action_page(keys[(keys.index(self.page) + step) % len(keys)])

    def on_tabs_tab_activated(self, ev: Tabs.TabActivated) -> None:
        ev.stop()
        if ev.tabs.id != "fit-tabs" or ev.tab is None:
            return
        key = ev.tab.id[3:]
        self.query_one("#fit-pages", ContentSwitcher).current = f"fit-{key}"
        self.render_page(key)
        self.focus_page()
        if key == "coach" and self.coach is not None and self.display:
            self.call_after_refresh(self.coach.start)   # after layout, so it starts at the real size

    def focus_page(self) -> None:
        if not self.display:   # mounted hidden at startup: don't steal focus from the career tabs
            return
        if self.page == "calendar":
            self.call_after_refresh(self._focus_cal_day, self.day)
            return
        target = {"workout": "#fw-list", "library": "#fl-list", "progress": "#fp-list", "settings": "#fs-list",
                  "overview": "#fo-today", "coach": "#coach-term", "form": "#ff-list"}.get(self.page, f"#fit-{self.page}")
        w = next(iter(self.query(target)), None) or self.query_one(f"#fit-{self.page}")
        self.call_after_refresh(w.focus)

    def render_all(self) -> None:
        for key, _ in PAGES:
            self.render_page(key)

    def action_render_all(self) -> None:
        self.render_all()
        self.app.notify("Fitness: refreshed.")

    def render_page(self, key: str) -> None:
        self._status()
        if key == "overview":
            self._render_overview()
        elif key == "workout":
            self._render_workout()
        elif key == "calendar":
            self._render_calendar()
        elif key == "library":
            self._render_library()
        elif key == "progress":
            self._render_progress()
        elif key == "nutrition":
            self.query_one("#fn-body", Static).update(nutrition(self.store))
        elif key == "settings":
            self._render_settings()
        elif key == "form":
            self._render_form()

    # ---------------------------------------------------------------- overview page
    def _render_overview(self) -> None:
        s, today = self.store, date.today()
        self.query_one("#fo-head", Static).update(overview_head(s))
        self.query_one("#fo-today", FitCard).update(today_card(s))
        self.query_one("#fo-today", FitCard).border_title = f"Today · {today:%a %d %b}"
        days = s.week_days(max(1, s.week_of(today)))
        for i, d in enumerate(days):
            chip = self.query_one(f"#fo-day{i}", DayChip)
            chip.day = d
            t = day_chip(s, d, with_date=False)
            if d == today:
                t.stylize("underline")
            chip.update(t)
        self.query_one("#fo-weeksum", Static).update(week_text(s))
        self.query_one("#fo-weigh", FitCard).update(weigh_card(s))
        self.query_one("#fo-coach", FitCard).update(coach_card())
        self.query_one("#fo-focus", Static).update(focus_text(s))
        ready = ready_card(s)
        card = self.query_one("#fo-ready", FitCard)
        card.display = ready is not None
        if ready is not None:
            card.update(ready)

    def overview_move(self, w, step: int) -> None:
        order = ["#fo-today", "@chips", "#fo-weigh", "#fo-coach", "#fo-ready"]
        cur = "@chips" if isinstance(w, DayChip) else f"#{w.id}"
        i = order.index(cur) + step
        while 0 <= i < len(order):
            sel = order[i]
            if sel == "@chips":
                today = date.today()
                chips = list(self.query(".week-chip").results(DayChip))
                next((c for c in chips if c.day == today), chips[0]).focus()
                return
            target = self.query_one(sel)
            if target.display:
                target.focus()
                return
            i += step

    def card_action(self, cid: str) -> None:
        if cid == "fo-today":
            self.open_day(date.today())
        elif cid == "fo-weigh":
            ms = self.store.measurements()
            self.action_page("progress")
            if not ms or (date.today() - date.fromisoformat(ms[-1]["date"])).days >= 7:
                self.call_after_refresh(self.measure_edit, None)
        elif cid == "fo-coach":
            self.action_page("coach")
        elif cid == "fo-ready":
            first = next((eid for eid in EXERCISES if self.store.ready(eid)), None)
            self.action_page("library")
            if first:
                self.call_after_refresh(self._library_select, first)

    def open_day(self, d: date) -> None:
        self.day_offset = (d - date.today()).days
        if self.page == "workout":
            self._render_workout()
        else:
            self.action_page("workout")

    # ---------------------------------------------------------------- calendar page
    def _cal_range(self) -> tuple[int, int]:
        cur = self.store.week_of(date.today())
        return max(1, cur - 7), max(PROGRAM_WEEKS if cur <= PROGRAM_WEEKS else 0, cur + 1)

    def _render_calendar(self) -> None:
        s, today = self.store, date.today()
        grid = self.query_one("#fc-grid", Grid)
        rng = self._cal_range()
        if rng != self._cal_weeks:   # (re)build the cells; afterwards only their text changes
            self._cal_weeks = rng
            grid.remove_children()
            cells = [Static("Week", classes="fc-head")] + \
                    [Static(Text(n, style="bold #e0af68") if "★" in n else n, classes="fc-head")
                     for n in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat ★", "Sun ★")] + \
                    [Static("Done", classes="fc-head")]
            for w in range(rng[0], rng[1] + 1):
                days = s.week_days(w)
                cells.append(Static(Text(f"W{w} {days[0]:%b}", style="bold"), classes="fc-head",
                                    id=f"fc-wk{w}"))
                cells += [DayChip(d, grid=True, id=f"fc-{d.isoformat()}") for d in days]
                cells.append(Static("", id=f"fc-pct{w}"))
            grid.mount_all(cells)
            self.call_after_refresh(self._render_calendar)
            return
        for w in range(rng[0], rng[1] + 1):
            days = s.week_days(w)
            for d in days:
                t = day_chip(s, d, with_date=True)
                if d == today:
                    t.stylize("underline")
                self.query_one(f"#fc-{d.isoformat()}", DayChip).update(t)
            x = s.week_summary(w)
            pct = f"{round(100 * x['done'] / x['planned'])}%" if x["planned"] and days[0] <= today else ""
            self.query_one(f"#fc-pct{w}", Static).update(pct)
        self.query_one("#fc-notes", Static).update(calendar_notes(s))

    def _focus_cal_day(self, d: date) -> None:
        hit = next(iter(self.query(f"#fc-{d.isoformat()}")), None)
        if hit is None:
            hit = next(iter(self.query(f"#fc-{date.today().isoformat()}")), None)
        if hit is not None:
            hit.focus()
            hit.scroll_visible(animate=False)

    def chip_move(self, chip: DayChip, n: int) -> None:
        d = chip.day + timedelta(days=n)
        if chip.grid:
            self._focus_cal_day(d) if next(iter(self.query(f"#fc-{d.isoformat()}")), None) else None
        else:
            chips = list(self.query(".week-chip").results(DayChip))
            i = chips.index(chip) + n
            if 0 <= i < len(chips):
                chips[i].focus()

    # ---------------------------------------------------------------- top line + rest timer
    def summary(self) -> str:
        """One line for the career top bar: today's session and progress."""
        d = date.today()
        t = self.store.session_type(d)
        if t not in SESSION_FLOW:
            return SESSION_TITLE[t]
        done, planned = self.store.counts(d)
        return f"{SESSION_TITLE[t]} {done}/{planned}" + (" ✓" if planned and done >= planned else "")

    def _status(self) -> None:
        s = Text()
        s.append("FITNESS", style="bold #9ece6a")
        d = date.today()
        s.append(f"  ·  {d:%a %d %b}  ·  week {self.store.week_of(d)}/{PROGRAM_WEEKS}  ·  today: {self.summary()}",
                 style="dim")
        s.append(self._timers_text(d))
        self.query_one("#fit-status", Static).update(s)

    def _timers_text(self, d: date, hints: bool = False) -> Text:
        """Stopwatch, countdown and rest timer as one line fragment."""
        t = Text()
        secs = self.store.clock(d)
        if secs or self.store.clock_running(d):
            run = self.store.clock_running(d)
            t.append(f"  ·  ⏲ workout {fmt_clock(secs)}", style="bold #9ece6a" if run else "bold #e0af68")
            if not run and d == date.today():
                t.append(" ⏸ paused (w resumes)", style="bold #e0af68")
        if self.cd_end:
            t.append(f"  ·  ⌛ {self.cd_label} {fmt_clock(self.cd_end - time.time() + 0.999)}",
                     style="bold #7dcfff")
            if hints:
                t.append(" (c stops)", style="dim")
        if self.rest_end:
            t.append(f"  ·  ⏱ rest {fmt_clock(self.rest_end - time.time())}", style="bold #e0af68")
            if hints:
                t.append(" (t stops)", style="dim")
        return t

    def _tick(self) -> None:
        if self.store.reload_if_changed():   # the Coach logged something (fitlog.py)
            self.render_all()
            if self.display:
                self.app.notify("Fitness: log updated by the Coach.", timeout=3)
        self._fitcam_tick()
        now = time.time()
        if self.rest_end and now >= self.rest_end:
            self.rest_end = None
            self.app.bell()
            self.app.notify("Rest over: next set.", timeout=4)
        if self.cd_end and now >= self.cd_end:
            self.cd_end = None
            self.app.bell()
            self.app.notify(f"Time! {self.cd_label} done. (Per side? Press c again for the other side.)",
                            timeout=5)
        if self.display:
            self._status()
            if self.page == "workout" and (self.rest_end is not None or self.cd_end is not None
                                           or self.store.clock_running(self.day)):
                self._workout_head()

    # ---------------------------------------------------------------- stopwatch + countdown
    def action_stopwatch(self) -> None:
        d = date.today()
        run = self.store.clock_toggle(d)
        self.app.notify(f"Workout stopwatch {'running' if run else 'paused at ' + fmt_clock(self.store.clock(d))}."
                        + ("" if run else " w resumes · W W resets."), timeout=3)
        self._status()
        self._workout_head()

    def action_stopwatch_reset(self) -> None:
        d = date.today()
        if not self.store.clock(d) and not self.store.clock_running(d):
            return
        if not self._pending_clock_reset:
            self._pending_clock_reset = True
            self.app.notify("Press W again to reset today's workout stopwatch.", timeout=3)
            self.set_timer(3, lambda: setattr(self, "_pending_clock_reset", False))
            return
        self._pending_clock_reset = False
        self.store.clock_reset(d)
        self.app.notify("Workout stopwatch reset.", timeout=2)
        self._status()
        self._workout_head()

    def _selected_hold(self) -> tuple[int, str] | None:
        """(seconds, label) for the selected workout row, if it is a timed hold / stretch."""
        if self.page != "workout":
            return None
        r = self.query_one("#fw-list", WorkoutList).row()
        kind, eid = r.get("kind"), r.get("eid", "")
        if kind in ("set", "exhead") and EXERCISES[eid]["unit"] in TIME_UNITS:
            it = r["item"]
            sets = self.store.ex_sets(self.day, it)
            i = r["i"] if kind == "set" else next((j for j in range(it.sets) if not sets[j]["done"]), 0)
            secs = sets[i]["val"] if sets[i]["val"] is not None else it.target
            return (int(secs), EXERCISES[eid]["name"]) if secs else None
        if kind == "move":
            dose = next((x.dose for x in self.store.plan(self.day) if x.key == r["key"]), "")
            m = re.search(r"(\d+)\s*s\b", dose)
            if m:
                return int(m.group(1)), MOVES[eid[5:]]["name"]
        return None

    def _start_countdown(self, secs: int, label: str) -> None:
        self.cd_end, self.cd_label = time.time() + secs, label
        self._status()
        self._workout_head()

    def action_countdown(self, custom: int) -> None:
        if self.cd_end and not custom:
            self.cd_end = None
            self.app.notify("Countdown stopped.", timeout=2)
            self._status()
            self._workout_head()
            return
        hold = None if custom else self._selected_hold()
        if hold:
            self._start_countdown(*hold)
            return

        def done(v: dict | None) -> None:
            if v is None:
                return
            self._start_countdown(parse_duration(v["dur"]), "timer")

        def check(v: dict) -> str | None:
            n = parse_duration(v["dur"])
            return None if n and 0 < n <= 3 * 3600 else "Try 45, 90s, 1:30 or 2m."

        self.app.push_screen(FormModal("Countdown timer", [
            ("dur", "How long? (seconds, m:ss, or minutes like 2m)", "", "e.g. 45, 1:30, 2m")], check), done)

    def action_rest(self) -> None:
        if self.rest_end:
            self.rest_end = None
            self.app.notify("Rest timer stopped.")
        else:
            self.rest_end = time.time() + int(self.store.profile.get("rest_sec") or 75)
        self._status()
        self._workout_head()

    # ---------------------------------------------------------------- workout page
    @property
    def day(self) -> date:
        return date.today() + timedelta(days=self.day_offset)

    def action_day(self, step: int) -> None:
        if self.page == "workout":
            self.day_offset += step
            self._render_workout()

    def _workout_head(self) -> None:
        d, s = self.day, self.store
        t = s.session_type(d)
        h = Text()
        rel = {0: "today", -1: "yesterday", 1: "tomorrow"}.get(self.day_offset, f"{self.day_offset:+d} days")
        h.append(f"{d:%A %d %b} ({rel})", style="bold")
        h.append(f"  ·  week {max(1, s.week_of(d))}  ·  ", style="dim")
        h.append(SESSION_TITLE[t], style="bold #7dcfff")
        if t in SESSION_FLOW:
            done, planned = s.counts(d)
            h.append(f"\n{pbar(done / planned if planned else 0, 24)} {done}/{planned}")
        if t in SESSION_FLOW:
            h.append(f"  ·  {session_time(t, d)}  ·  {phase(max(1, s.week_of(d)))[1]}", style="dim")
        timers = self._timers_text(d, hints=True)
        if timers:
            h.append("\n")
            h.append_text(timers[5:])   # drop the leading "  ·  "
        elif self.day_offset == 0:
            h.append("\n⏲ w starts the workout stopwatch (it also starts on your first tick)", style="dim")
        h.append("\n[ ] day · x switch session · Enter/Space tick · +/- reps · d feel · s easier/skip · n note · t rest · "
                 "w pause/resume workout clock (W W reset) · c countdown (C custom) · o video · O guide · a ask coach", style="dim")
        self.query_one("#fw-head", Static).update(h)

    def _render_workout(self, keep: int | None = None) -> None:
        if keep is None and self._wday != self.day:
            keep = 0   # another day: start at the top
        self._wday = self.day
        self._workout_head()
        d, s = self.day, self.store
        t = s.session_type(d)
        rows: list[tuple[Text, dict | None]] = []
        if t == "REST":
            rows.append((Text("Rest day. Recovery is where the progress happens.", style="dim"), None))
        elif t == "PRE":
            rows.append((Text(f"The program starts {s.start():%d %b}. Change it in Settings.", style="dim"), None))
        elif t in OPTIONAL:
            rows.append((Text("Optional recovery day: never counted as missed. Want to train today instead? "
                              "x switches to the next full-body session.", style="dim italic"), None))
        group = None
        for it in s.plan(d):
            if it.kind == "move":
                if it.group != group:
                    if group is not None:
                        rows.append((Text(""), None))
                    group = it.group
                    title = ROUTINES[group][0]
                    moves = [x for x in s.plan(d) if x.group == group]
                    ndone = sum(s.move_done(d, x.key) for x in moves)
                    p = Text(title.upper(), style="bold #bb9af7")
                    p.append(f"  ·  {ndone}/{len(moves)}", style="bold #9ece6a" if ndone == len(moves) else "dim")
                    rows.append((p, {"kind": "routine", "group": group, "eid": f"@{group}"}))
                done = s.move_done(d, it.key)
                p = Text("  ")
                p.append("[✓] " if done else "[ ] ", style="bold #9ece6a" if done else "")
                p.append(it.name, style="dim" if done else "")
                p.append(f"  ·  {it.dose}", style="dim")
                rows.append((p, {"kind": "move", "key": it.key, "eid": it.eid, "group": it.group}))
                continue
            if group is not None:
                rows.append((Text(""), None))
                group = None
            ex = EXERCISES[it.key]
            sets = s.ex_sets(d, it)
            ndone = sum(1 for x in sets[:it.sets] if x["done"])
            feel, mode, note = s.feel(d, it.key), s.ex_mode(d, it.key), s.ex_note(d, it.key)
            p = Text()
            p.append(ex["name"], style="dim strike" if mode == "skip" else "bold")
            p.append(f"  {it.dose}", style="dim" if mode == "skip" else "#7dcfff")
            p.append(f"  ·  {ex['muscles']}", style="dim")
            if mode == "skip":
                p.append("  · skipped", style="bold #e0af68")
            else:
                p.append(f"  ·  {ndone}/{it.sets}", style="bold #9ece6a" if ndone >= it.sets else "")
            if mode == "easier":
                p.append("  · easier version", style="bold #e0af68")
            if feel:
                p.append(f"  · felt {feel}", style=FEEL_STYLE[feel])
            if s.ready(it.key):
                p.append("  ⬆ ready", style="bold #9ece6a")
            if note:
                p.append(f"\n    ✎ {note}", style="italic dim")
            rows.append((p, {"kind": "exhead", "item": it, "eid": it.key}))
            if mode == "skip":
                rows.append((Text(""), None))
                continue
            for i in range(it.sets):
                x = sets[i]
                q = Text("    ")
                q.append("[✓] " if x["done"] else "[ ] ", style="bold #9ece6a" if x["done"] else "")
                q.append("Walk" if ex["unit"] == "min" else f"Set {i + 1}")
                val = x["val"] if x["val"] is not None else it.target
                q.append(f"   {val} {unit_label(ex['unit'])}", style="bold" if x["done"] else "dim")
                if x["done"] and it.target and val != it.target:
                    q.append(f"  (plan {it.target})", style="dim")
                rows.append((q, {"kind": "set", "item": it, "i": i, "eid": it.key}))
            rows.append((Text(""), None))
        self.query_one("#fw-list", WorkoutList).set_rows(rows, keep)
        self._workout_detail()

    def _workout_detail(self) -> None:
        eid = self.query_one("#fw-list", WorkoutList).row().get("eid")
        if eid:
            self.query_one("#fw-detail", Markdown).update(exercise_md(self.store, eid, self.day))
        else:
            self.query_one("#fw-detail", Markdown).update("_Rest day: nothing to do._")

    def on_option_list_option_highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        lid = ev.option_list.id
        if lid == "fw-list":
            self._workout_detail()
        elif lid == "fl-list":
            eid = self.query_one("#fl-list", FitList).row().get("eid")
            if eid:
                self.query_one("#fl-detail", Markdown).update(exercise_md(self.store, eid))
        elif lid == "fs-list":
            self._settings_side()
        elif lid == "fp-list":
            self._pending_delete = None
        elif lid == "ff-list":
            self._form_side()

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        ev.stop()
        lid = ev.option_list.id
        if lid == "fw-list":
            self.workout_toggle()
        elif lid == "fp-list":
            self.measure_edit(self.query_one("#fp-list", MeasureList).row().get("m"))
        elif lid == "fs-list":
            self.settings_edit()

    def workout_toggle(self) -> None:
        r, d, s = self.query_one("#fw-list", WorkoutList).row(), self.day, self.store
        kind = r.get("kind")
        now_done, is_set = False, False
        if kind == "move":
            now_done = s.toggle_move(d, r["key"])
        elif kind == "routine":
            nxt = next((x for x in s.plan(d) if x.group == r["group"] and not s.move_done(d, x.key)), None)
            if nxt is None:
                self.app.notify("All done in this part.")
                return
            now_done = s.toggle_move(d, nxt.key)
        elif kind == "set":
            now_done, is_set = s.toggle_set(d, r["item"], r["i"]), True
        elif kind == "exhead":
            sets = s.ex_sets(d, r["item"])
            nxt = next((i for i in range(r["item"].sets) if not sets[i]["done"]), None)
            if nxt is None:
                self.app.notify("All sets done. Press d to say how it felt.")
                return
            now_done, is_set = s.toggle_set(d, r["item"], nxt), True
        else:
            return
        if now_done and is_set and s.profile.get("auto_rest", True) \
                and EXERCISES[r["eid"]]["unit"] != "min" and self.day_offset == 0:
            self.rest_end = time.time() + int(s.profile.get("rest_sec") or 75)
        if now_done and self.day_offset == 0 and not s.clock(d) and not s.clock_running(d):
            s.clock_toggle(d)   # first tick of the day starts the workout stopwatch
            self.app.notify("Workout stopwatch started (w pauses).", timeout=2)
        self._render_workout()
        done, planned = s.counts(d)
        if planned and done == planned and now_done:
            took = ""
            if self.day_offset == 0 and s.clock_running(d):
                s.clock_toggle(d)   # stop the clock with the last tick
                took = f" Time: {fmt_clock(s.clock(d))}."
                self._workout_head()
            self.app.notify(f"Workout complete.{took} Nice work. Press d on each exercise to log how it felt.",
                            timeout=6)
        self._render_overview()

    def workout_switch(self) -> None:
        t = self.store.switch_session(self.day)
        self._render_workout(keep=0)
        self._render_overview()
        self.app.notify(f"{self.day:%a %d %b}: {SESSION_TITLE[t]} (x again switches)", timeout=3)

    def workout_adjust(self, delta: int) -> None:
        r = self.query_one("#fw-list", WorkoutList).row()
        if r.get("kind") == "set":
            self.store.adjust(self.day, r["item"], r["i"], delta)
        elif r.get("kind") == "exhead":
            self.store.adjust(self.day, r["item"], None, delta)
        else:
            return
        self._render_workout()

    def workout_mode(self) -> None:
        r = self.query_one("#fw-list", WorkoutList).row()
        if r.get("kind") not in ("set", "exhead"):
            return
        m = self.store.cycle_mode(self.day, r["eid"])
        name = EXERCISES[r["eid"]]["name"]
        self.app.notify({"": f"{name}: as planned", "easier": f"{name}: easier version (see the How-to panel)",
                         "skip": f"{name}: skipped today, not counted"}[m], timeout=3)
        self._render_workout()
        self._render_overview()

    def workout_note(self) -> None:
        r = self.query_one("#fw-list", WorkoutList).row()
        if r.get("kind") not in ("set", "exhead"):
            return
        eid, d = r["eid"], self.day

        def done(v: dict | None) -> None:
            if v is None:
                return
            self.store.set_note(d, eid, v["note"])
            self._render_workout()

        self.app.push_screen(FormModal(
            f"Note: {EXERCISES[eid]['name']} · {d:%a %d %b}",
            [("note", "Discomfort, which variation, how recovery felt… (empty clears it)",
              self.store.ex_note(d, eid), "e.g. left shoulder pinched above 80°, used neutral grip")]), done)

    def workout_feel(self) -> None:
        r = self.query_one("#fw-list", WorkoutList).row()
        if r.get("kind") not in ("set", "exhead"):
            return
        f = self.store.cycle_feel(self.day, r["eid"])
        self.app.notify(f"{EXERCISES[r['eid']]['name']}: felt {f or '(cleared)'}", timeout=2)
        self._render_workout()

    # ---------------------------------------------------------------- library page
    # ---------------------------------------------------------------- Fit Cam (phone pose data)
    def _fitcam_tick(self) -> None:
        """Every 10 s: analyse new sets from the phone (Syncthing inbox). Every 60 s: refresh plan.json for
        the phone and delete phone data older than 30 days. All of it is in fitform.py."""
        now = time.time()
        if now < self._fc_next:
            return
        self._fc_next = now + 10
        try:
            import fitform
            if not fitform.SYNC.parent.is_dir():
                return
            msgs: list[str] = []
            sig = fitform.inbox_signature()
            if sig != self._fc_sig:
                msgs = fitform.ingest(self.store)
                self._fc_sig = sig
            if now >= self._fc_plan_next:
                self._fc_plan_next = now + 60
                fitform.SYNC.mkdir(exist_ok=True)
                fitform.export_plan(self.store)
                fitform.clean()
            self._fc_err = ""
        except Exception as e:   # never let the phone bridge break the dashboard
            if str(e) != self._fc_err:
                self._fc_err = str(e)
                self.app.notify(f"Fit Cam sync failed: {e}", severity="warning", timeout=6)
            return
        if msgs:
            self.render_all()
            if self.display:
                self.app.notify("Fit Cam: " + " · ".join(msgs[:3]) + (" …" if len(msgs) > 3 else ""), timeout=8)

    def _render_form(self) -> None:
        import fitform
        rows: list[tuple[Text, dict | None]] = []
        for d, summ in fitform.days_with_data():
            sets = list(summ.get("sets", {}).values())
            bad = sum(1 for x in sets if x.get("flags") or any(not c["ok"] for c in x.get("checks", [])))
            t = Text(f"{d:%a %d %b}  ")
            t.append(f"{SESSION_SHORT.get(self.store.session_type(d), ''):<7}", style="dim")
            t.append(f"{len(sets):>2} sets")
            if bad:
                t.append(f"  {bad} to check", style="bold #e0af68")
            else:
                t.append("  ✓", style="bold #9ece6a")
            rows.append((t, {"d": d.isoformat()}))
        if not rows:
            rows = [(Text("No phone data yet.", style="dim"), None)]
        self.query_one("#ff-list", FitList).set_rows(rows)
        self._form_side()

    def _form_side(self) -> None:
        import fitform
        d = self.query_one("#ff-list", FitList).row().get("d")
        body = Text(fitform.day_text(self.store, date.fromisoformat(d))) if d else Text(fitform.SETUP_TEXT)
        self.query_one("#ff-body", Static).update(body)

    def _render_library(self) -> None:
        rows: list[tuple[Text, dict | None]] = []
        for title, ids in LIBRARY_GROUPS:
            rows.append((Text(title.upper(), style="bold #bb9af7"), None))
            for eid in ids:
                if eid.startswith("@"):
                    g = eid[1:]
                    rows.append((Text(f"  {ROUTINES[g][0]}", style="bold"), {"eid": eid}))
                    for mid, dose in ROUTINES[g][1]:
                        p = Text(f"    {MOVES[mid]['name']}")
                        p.append(f"  ·  {dose}", style="dim")
                        rows.append((p, {"eid": f"move:{mid}"}))
                    continue
                ex = EXERCISES[eid]
                p = Text(f"  {ex['name']}")
                p.append(f"  ·  {ex['muscles']}", style="dim")
                if self.store.ready(eid):
                    p.append("  ⬆", style="bold #9ece6a")
                rows.append((p, {"eid": eid}))
            rows.append((Text(""), None))
        lst = self.query_one("#fl-list", FitList)
        lst.set_rows(rows)
        eid = lst.row().get("eid")
        if eid:
            self.query_one("#fl-detail", Markdown).update(exercise_md(self.store, eid))

    def _library_select(self, eid: str) -> None:
        lst = self.query_one("#fl-list", FitList)
        i = next((i for i, r in enumerate(lst.rows) if r.get("eid") == eid), None)
        if i is not None:
            lst.highlighted = i

    def _selected_eid(self) -> str | None:
        if self.page == "workout":
            return self.query_one("#fw-list", WorkoutList).row().get("eid")
        if self.page == "library":
            return self.query_one("#fl-list", FitList).row().get("eid")
        return None

    def action_open_link(self, which: int) -> None:
        if self.page == "nutrition":
            open_url(NIN_GUIDE if which else NHS_EAT)
            return
        eid = self._selected_eid()
        if not eid:
            return
        yt, title, guide = links_for(eid)
        open_url(guide if which else yt)
        self.app.notify(f"Opening {'guide' if which else 'YouTube'}: {eid_name(eid)}", timeout=2)

    # ---------------------------------------------------------------- coach
    def action_ask(self) -> None:
        if self.coach is None:
            return
        prefix = ask_prefix(self.store, self._selected_eid(), self.day if self.page == "workout" else date.today())
        self.action_page("coach")
        if prefix:
            self.coach.type_text(prefix)

    # ---------------------------------------------------------------- progress page
    def _render_progress(self) -> None:
        self.query_one("#fp-body", Static).update(progress(self.store))
        rows: list[tuple[Text, dict | None]] = [(Text("+ Add this week's entry  (n)", style="bold"), {"m": None})]
        for m in reversed(self.store.measurements()):
            p = Text(f"{m['date']}  ")
            p.append(f"{m['weight']:.1f} kg" if m.get("weight") else "   – kg", style="bold")
            p.append(f"  ·  waist {m['waist']:.1f} cm" if m.get("waist") else "  ·  waist –")
            if m.get("note"):
                p.append(f"\n   {m['note']}", style="dim")
            rows.append((p, {"m": m}))
        self.query_one("#fp-list", MeasureList).set_rows(rows)

    def measure_edit(self, m: dict | None) -> None:
        def num(v: str, lo: float, hi: float, name: str) -> str | None:
            if not v:
                return None
            try:
                x = float(v)
            except ValueError:
                return f"{name}: type a number, e.g. 72.5"
            return None if lo <= x <= hi else f"{name}: {x} looks wrong (expected {lo}–{hi})"

        def check(v: dict) -> str | None:
            try:
                d = date.fromisoformat(v["date"])
            except ValueError:
                return "Date: use YYYY-MM-DD"
            if d > date.today():
                return "Date: can't be in the future"
            if not v["weight"] and not v["waist"]:
                return "Enter a weight, a waist, or both"
            return num(v["weight"], 25, 300, "Weight") or num(v["waist"], 40, 200, "Waist")

        def done(v: dict | None) -> None:
            if not v:
                return
            entry = {"date": v["date"], "weight": float(v["weight"]) if v["weight"] else None,
                     "waist": float(v["waist"]) if v["waist"] else None, "note": v["note"]}
            if m:
                entry["id"] = m["id"]
            self.store.upsert_measurement(entry, m["id"] if m else None)
            self.render_all()
            self.app.notify("Saved.", timeout=2)

        m = m or {}
        self.app.push_screen(FormModal(
            "Edit entry" if m else "Weekly weigh-in",
            [("date", "Date (YYYY-MM-DD)", m.get("date") or date.today().isoformat(), ""),
             ("weight", "Weight (kg)", f"{m['weight']}" if m.get("weight") else "", "e.g. 72.5"),
             ("waist", "Waist at the navel (cm)", f"{m['waist']}" if m.get("waist") else "", "e.g. 84"),
             ("note", "Note (optional)", m.get("note", ""), "sleep, travel, how you feel…")],
            check), done)

    def measure_delete(self) -> None:
        m = self.query_one("#fp-list", MeasureList).row().get("m")
        if not m:
            return
        if self._pending_delete != m["id"]:
            self._pending_delete = m["id"]
            self.app.notify(f"Press x again to delete the {m['date']} entry.", timeout=4)
            return
        self._pending_delete = None
        self.store.delete_measurement(m["id"])
        self.render_all()
        self.app.notify("Deleted.", timeout=2)

    # ---------------------------------------------------------------- settings page
    SETTINGS = [
        ("age", "Age", "years; used only for the calorie estimate"),
        ("height_cm", "Height", "cm; used only for the calorie estimate"),
        ("sex", "Sex (for the calorie formula)", "male / female / blank; the estimate formula differs by sex"),
        ("start", "Program start (a Monday)", "week 1 begins here; the 12-week phases count from it"),
        ("hold_two_sets", "Hold at 2 sets", "turn on for a week if you are still sore after 2 days, the form "
                                            "isn't solid yet, or the neck/shoulders are grumbling"),
        ("extra_set", "Extra set (weeks 5–12)", "adds a 3rd set to the 2-set exercises when recovery is good: "
                                                "sleeping well, soreness gone within 2 days, reps still rising"),
        ("rest_sec", "Rest between sets", "seconds; the plan says 60–90 on the main lifts, 45–60 on smaller ones"),
        ("auto_rest", "Start the rest timer when a set is ticked", "on / off"),
    ]

    def _render_settings(self) -> None:
        p = self.store.profile
        rows = []
        for key, label, _ in self.SETTINGS:
            v = p.get(key)
            if isinstance(v, bool):
                shown = "on" if v else "off"
            elif key == "rest_sec":
                shown = f"{v} s"
            elif key == "height_cm":
                shown = f"{v} cm" if v else "not set"
            else:
                shown = str(v) if v not in (None, "") else "not set"
            t = Text(f"{label}: ")
            t.append(shown, style="bold" if v not in (None, "") else "dim italic")
            rows.append((t, {"key": key}))
        rows.append((Text(""), None))
        rows.append((Text(f"Data file: {self.store.path}", style="dim"), None))
        self.query_one("#fs-list", FitList).set_rows(rows)
        self._settings_side()

    def _settings_side(self) -> None:
        key = self.query_one("#fs-list", FitList).row().get("key")
        info = next((x for x in self.SETTINGS if x[0] == key), None)
        body = Text()
        body.append("Your profile\n", style="bold")
        body.append(pc.text("fitness-settings.md") + "\n"   # personal/ (gitignored): the profile summary
                    "Weight and waist live on the Progress page (one entry a week, past entries editable).\n\n",
                    style="dim")
        if info:
            body.append(f"{info[1]}\n", style="bold #7dcfff")
            how = " (toggles)." if isinstance(self.store.profile.get(key), bool) else \
                (" (cycles male → female → blank)." if key == "sex" else ".")
            body.append(info[2] + "\n\nEnter or click edits it" + how)
        self.query_one("#fs-body", Static).update(body)

    def settings_edit(self) -> None:
        key = self.query_one("#fs-list", FitList).row().get("key")
        if not key:
            return
        p = self.store.profile
        if isinstance(p.get(key), bool):
            p[key] = not p[key]
            self._settings_saved()
            return
        if key == "sex":
            order = ["", "male", "female"]
            p["sex"] = order[(order.index(p.get("sex") or "") + 1) % 3]
            self._settings_saved()
            return
        label = next(x[1] for x in self.SETTINGS if x[0] == key)

        def check(v: dict) -> str | None:
            x = v["v"]
            if key == "start":
                try:
                    d = date.fromisoformat(x)
                except ValueError:
                    return "Use YYYY-MM-DD"
                return None if d.weekday() == 0 else "Pick a Monday so the weekly plan lines up"
            if key in ("age", "height_cm", "rest_sec") and x:
                if not x.isdigit():
                    return "Whole number, please"
                lo, hi = {"age": (14, 100), "height_cm": (120, 230), "rest_sec": (30, 300)}[key]
                if not lo <= int(x) <= hi:
                    return f"Expected {lo}–{hi}"
            return None

        def done(v: dict | None) -> None:
            if v is None:
                return
            x = v["v"]
            p[key] = x if key == "start" else (int(x) if x else (75 if key == "rest_sec" else None))
            self._settings_saved()

        cur = p.get(key)
        self.app.push_screen(FormModal(label, [("v", label, "" if cur is None else str(cur), "")], check), done)

    def _settings_saved(self) -> None:
        self.store.save()
        self._cal_weeks = None   # the start date may have moved the calendar
        self.render_all()
        self.app.notify("Settings saved.", timeout=2)

    # ---------------------------------------------------------------- scrolling
    def _scroller(self):
        f = self.app.focused
        if isinstance(f, OptionList) and self in f.ancestors:
            return f
        page = self.query_one(f"#fit-{self.page}")
        if isinstance(page, VerticalScroll):
            return page
        side = {"workout": "#fw-side", "library": "#fl-side", "progress": "#fp-side",
                "settings": "#fs-side"}.get(self.page)
        return self.query_one(side) if side else None

    def action_scroll(self, n: int) -> None:
        t = self._scroller()
        if isinstance(t, OptionList):
            for _ in range(abs(n) if abs(n) < 10 else 5):
                (t.action_cursor_down if n > 0 else t.action_cursor_up)()
        elif t is not None:
            t.scroll_relative(y=3 * n if abs(n) < 10 else n, animate=False)

    def action_scroll_edge(self, end: int) -> None:
        t = self._scroller()
        if isinstance(t, OptionList):
            (t.action_last if end else t.action_first)()
        elif t is not None:
            (t.scroll_end if end else t.scroll_home)(animate=False)

    def action_noop(self) -> None:
        pass
