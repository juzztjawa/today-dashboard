# Today

A terminal dashboard that opens every morning and answers one question: *what do I do today?*

It reads a career plan kept in an Obsidian vault and tracks how much time actually went into it. It
fetches a daily news brief, and it runs real Claude Code sessions inside its own tabs. Over time it grew
four more modes: a home-workout tracker, a sessions manager for every Claude Code session on the machine,
an audio recorder with local transcription and speech coaching, and a budget / EMI tracker.

Built with [Textual](https://textual.textualize.io/), one `uv` script plus a module per mode, on Linux +
Hyprland.

## Modes

| Key | Mode | What it does |
|---|---|---|
| **F1** | Career | Today's plan (planner NOW / Next step, the dated plan, the weekly grid), a stats dashboard (active Claude Code time per area, a 30-day heat strip, focus timer), the plan tree, a Claude tab, a news brief plus newsletters, every TLDR story, saved news, a Lab tab (HF papers, GitHub trending, HF models), Help |
| **F2** | Fitness | 12-week home-workout programme: a daily checklist, exercise library, progress charts, nutrition, a Claude coach page; optional rep / form data from a phone pose-detection app (`fitform.py`) |
| **F3** | Sessions | Every Claude Code session: running now, open at the last shutdown, earlier. A chat preview; Enter focuses the window it runs in (or resumes it there, in VS Code, or in a new terminal). `n` gives a session your own name |
| **F4** | Audio | Default speaker / mic, Bluetooth; a meeting recorder (Me / Them on separate channels) and a speech-practice recorder. Transcripts are made locally with faster-whisper, and spoken drill answers are graded by a background Claude |
| **F5** | Finance | Monthly budget, ledger, EMI payoff and savings goals, all in one Markdown note; `fin_import.py` turns bank statements into ledger rows |

Every mode has its own Claude tab. That tab is a real `claude` process running in a pty, drawn with
`pyte`, and it keeps its conversation across restarts.

## Layout

```
today.py                 the app: career mode, mode switching, ClaudeTerm (Claude Code in a tab), news, Help
today_fitness.py         F2 · fitlog.py (CLI the coach uses to log sets) · fitform.py (phone pose data)
today_sessions.py        F3 · cc-sessions (session registry + systemd snapshot timer)
cc-idle                  reminders for Claude sessions you left idle (1h, 3h, 5h, 8h, 12h, 24h, then daily)
today_audio.py           F4 · today_drills.py, speech_drills.py, today_audio_settings.py, audio_settings.py
meetrec                  recorder CLI · meetrec_transcribe.py (faster-whisper) · meetrec_dictd.py (dictation daemon)
today_finance.py         F5 · fin_import.py (bank statement import + auto-tagging)
today_activity.py        focused time per app / tab, from focus_logger.py (Hyprland event socket)
mic-autopause            pauses Spotify while a mic is recording
today_reminders.py       dated reminders: a box in every mode until closed, one desktop notification (CLI: add / list / close)
today_notify.py          every desktop notification goes through send() here; the rules for short text are in it
today_crash.py           crash reports (~/.local/share/today/crashes/*.md), notifications; starts today_fixer.py:
                         a planner + an executor agent (Claude Agent SDK) that fix it in a local commit
today-launch             open / focus the dashboard window, side windows (one mode per window)
vscode-resume/           tiny VS Code extension: resumes a Claude session in that window's terminal
systemd/                 user units: cc-sessions snapshot timer, cc-idle timer, focus-logger, mic-autopause
personal_config.py       loads personal/ (gitignored), falling back to personal.example/
```

## Personal settings

Everything about the person using it lives in `personal/`, which is gitignored:
- `profile.json`: name, role, time areas, how the bank prints your own name (marks self-transfers), and
  salary payers
- `about.md`: the "about me" used for the news brief
- `fitness-coach.md`: the coach's profile of you
- `fitness-settings.md`: the profile summary on the fitness Settings page
- `grader-persona.md`: the speech grader's persona
- `finance-context.md`: background for the finance Claude tab

`personal.example/` has the same files with neutral values. A file missing from `personal/` falls back to
its example, so the app runs either way:

```sh
cp -r personal.example personal   # then edit
```

The `hooks/pre-commit` hook blocks commits that would publish `personal/`, a key or token, or code that
doesn't compile. Enable it once per clone with `git config core.hooksPath hooks`.

## Setup

Requirements: Linux, Python ≥ 3.11, [uv](https://docs.astral.sh/uv/),
[Claude Code](https://docs.anthropic.com/en/docs/claude-code) (`claude` on PATH), Alacritty, and an
Obsidian vault laid out as the planner expects (`Career/Planning/01-planner.md`,
`Career/Planning/02-master-timeline.md`, `Career/Handoffs/`). Optional: Hyprland (window focus, side
windows, focus logging), PipeWire + ffmpeg (F4), faster-whisper (local transcripts, GPU optional),
`pdftotext` (statement import), notify-send, wl-copy.

```sh
ln -s "$PWD/today.py" ~/.local/bin/today
ln -s "$PWD/today-launch" ~/.local/bin/today-launch
ln -s "$PWD/cc-sessions" ~/.local/bin/cc-sessions
ln -s "$PWD/cc-idle" ~/.local/bin/cc-idle          # needs jump (~/.local/bin/jump) too
ln -s "$PWD/meetrec" ~/.local/bin/meetrec
cp systemd/* ~/.config/systemd/user/ && systemctl --user daemon-reload
systemctl --user enable --now cc-sessions-snapshot.timer cc-idle.timer focus-logger.service

today            # the dashboard (uv installs textual + pyte on first run)
today --brief    # two plain lines for a shell greeting
```

Paths can be changed through environment variables: `TODAY_VAULT` (the vault), `TODAY_CLAUDE_DIR` (where
the career Claude tab runs), `TODAY_TERM_CMD` (replaces the `claude` command), `TODAY_NEWS_MODEL`,
`TODAY_NEWS_KEEP_DAYS`, `MEETREC_VAULT`, `FITCAM_SYNC`. App data goes to `~/.local/share/today/`.

Press `?` in the app for the full manual (the `HELP_MD` string in `today.py`).

## Privacy and cost

- The vault is read-only to the dashboard, except for the notes its own modes write (transcripts, finance)
  and the rows `queue_mail.py` appends to the system design reading queue.
- `today --fetch-news` and `today --weekly-review` start headless Claude runs, which are billed.
  The news run reads newsletters through a Gmail connector; its prompt allows only search and read.
- After each news run, `queue_mail.py` adds the newsletter posts Claude judged fit for system design (decided per email during the run) to the end of the
  vault reading queue (`Learning/System-Design/*engineering-blog-reading-list*.md`, rows marked `M ·`), never twice.
  It reads only the saved briefs, so it costs nothing; `today --queue-mail [--dry]` runs it by hand.
- Transcription runs locally. The optional drill voice (edge-tts) sends the card text to Microsoft; it is
  off by default.
- No telemetry. Nothing else leaves the machine.

## License

MIT, see [LICENSE](LICENSE).
