"""Settings tab of audio mode (F4 → Alt+4): Whisper device (CPU / GPU), the model for each, and which
Claude grades drills. Values live in audio_settings.py (~/.local/share/today/audio-settings.json) and are
read by meetrec_transcribe.py at the start of each run, so a change applies to the next transcription.
"""
from __future__ import annotations

import os
import subprocess

from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

import audio_settings as st

HELP_LINE = "↑↓ pick a setting · ←→ / Enter / click change it (saved at once) · F1 / Esc back"


class Choice(Static):
    def __init__(self, key: str, value: str, label: str) -> None:
        super().__init__(label, id=f"as-{key}-{value.replace('.', '_')}")
        self.key, self.value = key, value

    def on_click(self) -> None:
        sv = next((a for a in self.ancestors if isinstance(a, SettingsView)), None)
        if sv is not None:
            sv.choose(self.key, self.value)
            self.parent.parent.focus()


class SettingRow(Vertical, can_focus=True):
    BINDINGS = [Binding("left", "step(-1)", show=False), Binding("h", "step(-1)", show=False),
                Binding("right", "step(1)", show=False), Binding("l", "step(1)", show=False),
                Binding("enter", "step(1)", show=False), Binding("space", "step(1)", show=False),
                Binding("up", "move(-1)", show=False), Binding("k", "move(-1)", show=False),
                Binding("down", "move(1)", show=False), Binding("j", "move(1)", show=False)]

    def __init__(self, key: str) -> None:
        super().__init__(id=f"as-row-{key}")
        self.key = key

    def compose(self):
        label, _, _, choices = st.SETTINGS[self.key]
        yield Static(Text(label, style="bold"), classes="as-label")
        with Horizontal(classes="as-choices"):
            for value, text, _ in choices:
                yield Choice(self.key, value, text)
        yield Static(classes="as-hint")

    def _view(self) -> "SettingsView | None":
        return next((a for a in self.ancestors if isinstance(a, SettingsView)), None)

    def action_step(self, step: int) -> None:
        sv = self._view()
        if sv is not None:
            values = [c[0] for c in st.SETTINGS[self.key][3]]
            sv.choose(self.key, values[(values.index(sv.values[self.key]) + step) % len(values)])

    def action_move(self, step: int) -> None:
        rows = list(self.parent.query(SettingRow))
        rows[max(0, min(rows.index(self) + step, len(rows) - 1))].focus()


class SettingsView(Vertical):
    BINDINGS = [Binding("escape", "app.toggle_audio", show=False)]
    DEFAULT_CSS = """
    SettingsView { height: 1fr; }
    #as-top { height: 1; background: $boost; padding: 0 2; }
    #as-help { height: 1; padding: 0 2; color: $text-muted; }
    #as-body { height: 1fr; padding: 1 2; }
    SettingRow { height: auto; max-width: 100; border: round $primary-darken-2; padding: 0 1; margin: 0 0 1 0; }
    SettingRow:focus-within, SettingRow:focus { border: heavy $accent; background: $boost; }
    SettingRow.-idle { opacity: 60%; }
    .as-choices { height: 1; }
    Choice { width: auto; padding: 0 1; margin: 0 1 0 0; color: $text-muted; }
    Choice:hover { background: $primary 20%; }
    Choice.-on { background: $accent 35%; color: $text; text-style: bold; }
    .as-hint { color: $text-muted; }
    #as-gpu { height: auto; max-width: 100; border: round $secondary; padding: 0 1; }
    """

    def __init__(self, id: str = "aud-settings") -> None:
        super().__init__(id=id)
        self.values = st.load()

    def compose(self):
        yield Static(id="as-top")
        yield Static(HELP_LINE, id="as-help")
        with VerticalScroll(id="as-body"):
            for key in st.SETTINGS:
                yield SettingRow(key)
            yield Static(id="as-gpu")

    def on_mount(self) -> None:
        self.query_one("#as-gpu").border_title = "GPU right now"
        self._paint()
        self.set_interval(3, self._poll_gpu)

    def activate(self) -> None:
        """Called when this tab is shown: re-read the file (it may have been edited) and focus the first row."""
        self.values = st.load()
        self._paint()
        self._poll_gpu()
        rows = list(self.query(SettingRow))
        if rows and not any(r.has_focus for r in rows):
            self.call_after_refresh(rows[0].focus)

    def choose(self, key: str, value: str) -> None:
        if self.values.get(key) == value:
            return
        self.values[key] = value
        try:
            st.save(self.values)
            self._saved = f"Saved: {st.SETTINGS[key][0]} = {value}. Applies to the next transcription."
        except OSError as e:
            self._saved = f"Could not save: {e}"
        self._paint()

    _saved = ""

    def _paint(self) -> None:
        dev = self.values["device"]
        top = Text.assemble(("Settings", "bold"), "  ·  Whisper on ",
                            ("GPU" if dev == "gpu" else "CPU", "bold #9ece6a" if dev == "cpu" else "bold #e0af68"))
        if self._saved:
            top.append(f"  ·  {self._saved}", style="#7aa2f7")
        self.query_one("#as-top", Static).update(top)
        for key, (_, env, _, choices) in st.SETTINGS.items():
            row = self.query_one(f"#as-row-{key}", SettingRow)
            for c in row.query(Choice):
                c.set_class(c.value == self.values[key], "-on")
            hint = next(h for v, _, h in choices if v == self.values[key])
            if os.environ.get(env):
                hint += f"  ⚠ overridden by ${env}={os.environ[env]}"
            if key == "gpu_model" and dev == "cpu" or key == "cpu_model" and dev == "gpu":
                hint += "  (not used now: Whisper is on the " + ("CPU)" if dev == "cpu" else "GPU; CPU only if CUDA fails)")
            row.query_one(".as-hint", Static).update(hint)
            row.set_class(key == "gpu_model" and dev == "cpu", "-idle")

    def _shown(self) -> bool:
        return bool(getattr(self.app, "aud_mode", False)) and self.display

    def _poll_gpu(self) -> None:
        if self._shown():
            self._gpu()

    @work(thread=True, exclusive=True, group="as-gpu")
    def _gpu(self) -> None:
        try:
            q = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
            used, total, util, temp = [x.strip() for x in q.stdout.strip().splitlines()[0].split(",")]
            p = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
            apps = [ln.split(",") for ln in p.stdout.strip().splitlines() if ln.strip()]
            t = Text.assemble(f"{used} / {total} MiB · {util}% busy · {temp} °C\n",
                              ("Compute programs: ", "bold"))
            if apps:
                t.append(", ".join(f"{os.path.basename(a[1].strip())} ({a[2].strip()} MiB)" for a in apps if len(a) >= 3))
                if any("python" in a[1] for a in apps):
                    t.append("\n(a python process is probably a transcription in progress)", style="dim")
            else:
                t.append("none", style="#9ece6a")
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            t = Text(f"nvidia-smi unavailable ({type(e).__name__})", style="dim")
        self.app.call_from_thread(self.query_one("#as-gpu", Static).update, t)
