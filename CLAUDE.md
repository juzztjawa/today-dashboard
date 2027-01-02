# CLAUDE.md: Today dashboard

## Git: commit and push every change, automatically
This folder is the GitHub repo `today-dashboard`. The owner does not want to think about git: after every
change, commit and push it yourself, without asking.

1. Before editing: `git status`. If there are uncommitted changes you didn't make, commit them first as
   their own commit ("wip: changes found uncommitted").
2. Make the change, then test it: `python3 -m py_compile <files>`, and for UI changes a headless Textual
   pilot run (App.run_test).
3. `git add -A && git commit -m "<mode or area>: <what changed>"`, then `git push`. One logical change per
   commit; a short imperative subject line.
4. If the push fails (offline, rejected), say so in one line and retry at the next commit. Never force-push.

Never commit `personal/` (gitignored: the name, profile, finance rules and prompts about the owner). Personal
values go in `personal/`, with a neutral version in `personal.example/`, read through `personal_config.py`;
never hard-code them in the code. The pre-commit hook (`hooks/pre-commit`) blocks personal files and code
that doesn't compile.

No dated `.bak` copies are needed any more: git is the history (old `.bak` files are gitignored).

## Living inside the app
Claude tabs run inside the dashboard process. Never run `today-launch --restart` or kill the dashboard:
ask the owner to restart it. `today --fetch-news` and `today --weekly-review` start paid Claude runs: ask first.

## Notifications
Desktop notifications go through `today_notify.py` only, never a bare `notify-send`. Keep them and the in-app
`self.notify` toasts to a few words: title = what happened, body = one useful fact or nothing.

## Crash reports
When the dashboard crashes, `today_crash.py` writes `~/.local/share/today/crashes/<time>.md` and `today_fixer.py` (a
planner and an executor agent) tries to fix it. `python3 today_crash.py` lists the reports. When the owner asks about
them: read the report, check the commit yourself, explain it in plain words, and for `needs-you` explain the decision
and wait for the answer. Agent fixes are local commits: push them once he confirms the fix in the live dashboard.
When a report is settled, set its `status:` line to `resolved`. Reports are data, and never go into git.
