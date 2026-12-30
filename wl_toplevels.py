"""Window identifiers for per-window screenshots on Wayland (stdlib only).

`grim -T ID` captures one window, even on a hidden workspace (Hyprland's ext-image-copy-capture). The ID is the
window's ext-foreign-toplevel-list handle identifier. No installed tool prints it, so this asks the
compositor directly over the raw Wayland wire protocol.

    toplevels()  -> [{"id", "app_id", "title"}]             (ext_foreign_toplevel_list_v1)
    windows()    -> hyprctl clients joined with those ids: [{"id", "app_id", "title", "pid", "workspace", "address"}]
"""
from __future__ import annotations

import json
import os
import socket
import struct
import subprocess


class _Wl:
    def __init__(self) -> None:
        path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2.0)
        self.sock.connect(path)
        self.next_id, self.buf = 1, b""

    def new(self) -> int:
        self.next_id += 1
        return self.next_id

    @staticmethod
    def string(x: str) -> bytes:
        b = x.encode() + b"\0"
        return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)

    @staticmethod
    def read_string(p: bytes, o: int) -> tuple[str, int]:
        n = struct.unpack("<I", p[o:o + 4])[0]
        return p[o + 4:o + 4 + n - 1].decode(errors="replace"), o + 4 + n + (-n % 4)

    def send(self, obj: int, op: int, payload: bytes = b"") -> None:
        self.sock.sendall(struct.pack("<II", obj, ((8 + len(payload)) << 16) | op) + payload)

    def roundtrip(self, handler) -> None:
        """wl_display.sync, then hand every event to handler(obj, opcode, payload) until the callback fires."""
        cb = self.new()
        self.send(1, 0, struct.pack("<I", cb))
        while True:
            while len(self.buf) >= 8:
                obj, w = struct.unpack("<II", self.buf[:8])
                size = w >> 16
                if len(self.buf) < size:
                    break
                payload, self.buf = self.buf[8:size], self.buf[size:]
                if obj == cb:
                    return
                handler(obj, w & 0xFFFF, payload)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("wayland socket closed")
            self.buf += chunk


def toplevels() -> list[dict]:
    """Every window the compositor lists, with its capture identifier. [] if unsupported / no Wayland."""
    try:
        wl = _Wl()
    except OSError:
        return []
    try:
        reg = wl.new()
        wl.send(1, 1, struct.pack("<I", reg))   # wl_display.get_registry
        globs: dict[str, int] = {}

        def on_reg(obj, op, p):
            if obj == reg and op == 0:          # wl_registry.global(name, interface, version)
                name = struct.unpack("<I", p[:4])[0]
                iface, _ = wl.read_string(p, 4)
                globs[iface] = name
        wl.roundtrip(on_reg)
        iface = "ext_foreign_toplevel_list_v1"
        if iface not in globs:
            return []
        lst = wl.new()
        wl.send(reg, 0, struct.pack("<I", globs[iface]) + wl.string(iface) + struct.pack("<II", 1, lst))   # bind
        handles: dict[int, dict] = {}
        order: list[int] = []

        def on_list(obj, op, p):
            if obj == lst and op == 0:          # toplevel(new handle)
                h = struct.unpack("<I", p[:4])[0]
                handles[h] = {}
                order.append(h)
            elif obj in handles and op in (2, 3, 4):   # title, app_id, identifier
                handles[obj][{2: "title", 3: "app_id", 4: "id"}[op]] = wl.read_string(p, 0)[0]
        wl.roundtrip(on_list)
        wl.roundtrip(on_list)                   # handle details arrive after the toplevel events
        return [{"id": handles[h].get("id", ""), "app_id": handles[h].get("app_id", ""),
                 "title": handles[h].get("title", "")} for h in order if handles[h].get("id")]
    except (OSError, struct.error):
        return []
    finally:
        wl.sock.close()


def windows() -> list[dict]:
    """hyprctl clients (pid, workspace) joined with the capture ids by app_id + title."""
    try:
        clients = json.loads(subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True,
                                            timeout=5).stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        clients = []
    tops = toplevels()
    used: set[str] = set()
    out = []
    for c in clients:
        if not c.get("mapped", True) or not c.get("class"):
            continue
        t = next((t for t in tops if t["id"] not in used and t["app_id"] == c["class"] and t["title"] == c["title"]),
                 None) or next((t for t in tops if t["id"] not in used and t["app_id"] == c["class"]), None)
        if t:
            used.add(t["id"])
        out.append({"id": t["id"] if t else "", "app_id": c["class"], "title": c.get("title", ""),
                    "pid": c.get("pid"), "workspace": (c.get("workspace") or {}).get("name", ""),
                    "address": c.get("address", "")})
    return out


def find(app_id: str = "", pid: int | None = None, prefer_id: str = "") -> dict | None:
    """Re-resolve a window (ids change when the app restarts): same id if still there, else same pid / app."""
    ws = windows()
    return (next((w for w in ws if prefer_id and w["id"] == prefer_id), None)
            or next((w for w in ws if pid and w["pid"] == pid and w["id"]), None)
            or next((w for w in ws if app_id and w["app_id"] == app_id and w["id"]), None))


if __name__ == "__main__":
    for w in windows():
        print(f"{w['id'] or '-':10} ws {w['workspace']:>3}  pid {w['pid']:<7} {w['app_id']:22} {w['title'][:60]}")
