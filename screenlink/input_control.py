"""Injects mouse/keyboard events coming from a receiver into the host OS.

Uses pynput (works on Windows, macOS and Linux/X11). Imported lazily so the host
still runs when pynput is missing or no input backend is available.
"""

from __future__ import annotations

import logging

from .capture import Monitor

log = logging.getLogger(__name__)

# Browser KeyboardEvent.key -> pynput Key attribute name
SPECIAL_KEYS = {
    "Enter": "enter", "Backspace": "backspace", "Tab": "tab", "Escape": "esc",
    "Delete": "delete", "Insert": "insert", "Home": "home", "End": "end",
    "PageUp": "page_up", "PageDown": "page_down", " ": "space",
    "ArrowUp": "up", "ArrowDown": "down", "ArrowLeft": "left", "ArrowRight": "right",
    "Shift": "shift", "Control": "ctrl", "Alt": "alt", "Meta": "cmd",
    "CapsLock": "caps_lock", **{f"F{i}": f"f{i}" for i in range(1, 13)},
}

BUTTONS = {0: "left", 1: "middle", 2: "right"}


class InputController:
    def __init__(self):
        from pynput import keyboard, mouse
        self._kb_mod = keyboard
        self._mouse_mod = mouse
        self.mouse = mouse.Controller()
        self.keyboard = keyboard.Controller()

    def cursor_position(self) -> tuple[int, int]:
        x, y = self.mouse.position
        return int(x), int(y)

    def _to_screen(self, monitor: Monitor, nx: float, ny: float) -> tuple[int, int]:
        nx = min(max(float(nx), 0.0), 1.0)
        ny = min(max(float(ny), 0.0), 1.0)
        return (monitor.left + round(nx * (monitor.width - 1)),
                monitor.top + round(ny * (monitor.height - 1)))

    def _key(self, name: str):
        special = SPECIAL_KEYS.get(name)
        if special:
            return getattr(self._kb_mod.Key, special)
        if len(name) == 1:
            return self._kb_mod.KeyCode.from_char(name)
        return None

    def handle(self, monitor: Monitor, ev: dict) -> None:
        kind = ev.get("kind")
        try:
            if kind == "move":
                self.mouse.position = self._to_screen(monitor, ev["x"], ev["y"])
            elif kind in ("down", "up"):
                self.mouse.position = self._to_screen(monitor, ev["x"], ev["y"])
                button = getattr(self._mouse_mod.Button, BUTTONS.get(ev.get("button", 0), "left"))
                (self.mouse.press if kind == "down" else self.mouse.release)(button)
            elif kind == "wheel":
                dy = -int(max(-10, min(10, round(float(ev.get("dy", 0)) / 100))))
                dx = int(max(-10, min(10, round(float(ev.get("dx", 0)) / 100))))
                if dx or dy:
                    self.mouse.scroll(dx, dy)
            elif kind == "text":
                text = str(ev.get("text", ""))[:2000]
                if text:
                    self.keyboard.type(text)
            elif kind in ("keydown", "keyup"):
                key = self._key(str(ev.get("key", "")))
                if key is not None:
                    (self.keyboard.press if kind == "keydown" else self.keyboard.release)(key)
        except Exception as exc:  # never let a bad event kill the stream
            log.debug("input event %r failed: %s", ev, exc)


def try_create() -> InputController | None:
    try:
        return InputController()
    except Exception as exc:
        log.warning("Input control unavailable (%s); receivers will be view-only.", exc)
        return None
