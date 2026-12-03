"""Read and write the host's text clipboard on Windows, macOS and Linux.

Only plain text is synced. Backends:
  Windows  the Win32 clipboard API, through ctypes (nothing to install)
  macOS    pbcopy / pbpaste (built in)
  Linux    wl-copy / wl-paste on Wayland, else xclip or xsel on X11
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

MAX_TEXT = 60_000  # characters; keeps a message under the WebSocket limit


class Clipboard:
    name = "none"

    def get(self) -> str | None:
        raise NotImplementedError

    def set(self, text: str) -> None:
        raise NotImplementedError


class MemoryClipboard(Clipboard):
    """In-process clipboard, for tests."""

    name = "memory"

    def __init__(self, text: str = ""):
        self.text = text

    def get(self) -> str | None:
        return self.text

    def set(self, text: str) -> None:
        self.text = text


class CommandClipboard(Clipboard):
    """Uses a pair of command-line tools (one to read, one to write)."""

    def __init__(self, name: str, get_cmd: list[str], set_cmd: list[str]):
        self.name = name
        self._get = get_cmd
        self._set = set_cmd

    def get(self) -> str | None:
        r = subprocess.run(self._get, capture_output=True, timeout=2)
        if r.returncode != 0:
            return None  # usually: the clipboard is empty or holds no text
        return r.stdout.decode("utf-8", "replace")

    def set(self, text: str) -> None:
        # xclip, xsel and wl-copy stay in the background to own the selection,
        # so don't keep pipes they could hold open.
        subprocess.run(self._set, input=text.encode("utf-8"), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=2, check=True)


class WindowsClipboard(Clipboard):
    name = "windows"
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ct = ctypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u32.SetClipboardData.restype = wintypes.HANDLE
        u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wintypes.HGLOBAL
        k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalLock.restype = wintypes.LPVOID
        k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k32.GlobalFree.restype = wintypes.HGLOBAL
        self._u32, self._k32 = u32, k32

    def _open(self) -> None:
        import time
        for _ in range(10):  # another app may hold the clipboard for a moment
            if self._u32.OpenClipboard(None):
                return
            time.sleep(0.02)
        raise OSError("clipboard is busy")

    def sequence(self) -> int:
        return self._u32.GetClipboardSequenceNumber()

    def get(self) -> str | None:
        self._open()
        try:
            handle = self._u32.GetClipboardData(self.CF_UNICODETEXT)
            if not handle:
                return None
            ptr = self._k32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return self._ct.wstring_at(ptr)
            finally:
                self._k32.GlobalUnlock(handle)
        finally:
            self._u32.CloseClipboard()

    def set(self, text: str) -> None:
        data = self._ct.create_unicode_buffer(text)
        size = self._ct.sizeof(data)
        handle = self._k32.GlobalAlloc(self.GMEM_MOVEABLE, size)
        if not handle:
            raise OSError("GlobalAlloc failed")
        ptr = self._k32.GlobalLock(handle)
        self._ct.memmove(ptr, data, size)
        self._k32.GlobalUnlock(handle)
        self._open()
        try:
            self._u32.EmptyClipboard()
            if not self._u32.SetClipboardData(self.CF_UNICODETEXT, handle):
                self._k32.GlobalFree(handle)
                raise OSError("SetClipboardData failed")
            # on success the system owns `handle`
        finally:
            self._u32.CloseClipboard()


def detect() -> Clipboard | None:
    """Return a working clipboard backend for this machine, or None."""
    if sys.platform == "win32":
        try:
            return WindowsClipboard()
        except (OSError, AttributeError):
            return None
    if sys.platform == "darwin":
        if shutil.which("pbcopy") and shutil.which("pbpaste"):
            return CommandClipboard("pbcopy", ["pbpaste"], ["pbcopy"])
        return None
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy") and shutil.which("wl-paste"):
        return CommandClipboard("wl-clipboard", ["wl-paste", "--no-newline", "--type", "text"],
                                ["wl-copy", "--type", "text/plain"])
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            return CommandClipboard("xclip", ["xclip", "-selection", "clipboard", "-o"],
                                    ["xclip", "-selection", "clipboard", "-i"])
        if shutil.which("xsel"):
            return CommandClipboard("xsel", ["xsel", "--clipboard", "--output"],
                                    ["xsel", "--clipboard", "--input"])
    return None


def install_hint() -> str:
    if sys.platform.startswith("linux"):
        if os.environ.get("WAYLAND_DISPLAY"):
            return "install wl-clipboard (e.g. sudo apt install wl-clipboard)"
        return "install xclip (e.g. sudo apt install xclip)"
    return "no clipboard access on this system"
