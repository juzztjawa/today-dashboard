"""Personal settings, kept out of git.

Everything about the person using the dashboard lives in personal/ next to this file: the name the
Claude tabs use, the "about me" for the news brief, the fitness coach's profile, the speech grader's
persona, finance context, the names that mark a self-transfer, the employer that marks a salary
credit, and the time areas. .gitignore keeps personal/ out of the repo.

personal.example/ holds the same files with neutral values. To set it up: cp -r personal.example personal,
then edit. Any file missing from personal/ falls back to its example, so the dashboard always runs.
"""
from __future__ import annotations

import json
from functools import cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
PERSONAL = HERE / "personal"
EXAMPLE = HERE / "personal.example"


def _path(name: str) -> Path:
    p = PERSONAL / name
    return p if p.exists() else EXAMPLE / name


@cache
def text(name: str) -> str:
    """The contents of personal/<name> (or its example), stripped; '' if neither exists."""
    try:
        return _path(name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@cache
def profile() -> dict:
    try:
        return json.loads(_path("profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get(key: str, default=None):
    return profile().get(key, default)


NAME: str = get("name", "the user")
