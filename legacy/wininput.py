"""Synthetic keyboard/mouse input for the game window (Windows, SendInput).

Proven against the MythicLand client: it is an Unreal/DirectInput game and
reads keyboard *scan codes*, and GameGuard does not filter injected input here.
The one non-obvious requirement is that ``INPUT`` must be a full 40 bytes on
x64 (the union has to be able to hold a MOUSEINPUT), or SendInput rejects every
call with ERROR_INVALID_PARAMETER.

Only the game window may have focus when input is sent; the bot's control window
must not steal it mid-action. ``focus_game`` uses the AttachThreadInput trick so
a background caller can raise the game window first.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_KEYUP = 0x0002


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]


assert ctypes.sizeof(INPUT) == 40, ctypes.sizeof(INPUT)

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

# Set-1 scan codes.
SCAN = {
    "esc": 0x01, "enter": 0x1C, "space": 0x39, "tab": 0x0F,
    "lctrl": 0x1D, "lshift": 0x2A, "lalt": 0x38,
    "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06,
    "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A, "0": 0x0B,
    "a": 0x1E, "b": 0x30, "c": 0x2E, "d": 0x20, "e": 0x12, "f": 0x21,
    "g": 0x22, "h": 0x23, "i": 0x17, "j": 0x24, "k": 0x25, "l": 0x26,
    "m": 0x32, "n": 0x31, "o": 0x18, "p": 0x19, "q": 0x10, "r": 0x13,
    "s": 0x1F, "t": 0x14, "u": 0x16, "v": 0x2F, "w": 0x11, "x": 0x2D,
    "y": 0x15, "z": 0x2C,
    "f1": 0x3B, "f2": 0x3C, "f3": 0x3D, "f4": 0x3E, "f5": 0x3F, "f6": 0x40,
    "f7": 0x41, "f8": 0x42, "f9": 0x43, "f10": 0x44, "f11": 0x57, "f12": 0x58,
}
# Extended keys need the E0 prefix flag.
EXTENDED = {0x1D, 0x38, 0x35, 0x1C}  # rctrl/ralt handled by name below if added


def _evt(scan: int, up: bool) -> INPUT:
    flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
    return INPUT(type=INPUT_KEYBOARD, u=_UNION(ki=KEYBDINPUT(0, scan, flags, 0, None)))


def _send(evt: INPUT) -> None:
    user32.SendInput(1, ctypes.byref(evt), ctypes.sizeof(INPUT))


def tap(name: str, hold: float = 0.04) -> None:
    """Press and release one key by name (see SCAN)."""
    scan = SCAN[name]
    _send(_evt(scan, False))
    time.sleep(hold)
    _send(_evt(scan, True))


def chord(mod: str, name: str, hold: float = 0.04) -> None:
    """Modifier + key, e.g. chord('lctrl', 'a') for Ctrl+A (target nearest)."""
    m, k = SCAN[mod], SCAN[name]
    _send(_evt(m, False))
    time.sleep(0.02)
    _send(_evt(k, False))
    time.sleep(hold)
    _send(_evt(k, True))
    time.sleep(0.02)
    _send(_evt(m, True))


def type_text(text: str, per_key: float = 0.03) -> None:
    for ch in text.lower():
        if ch in SCAN:
            tap(ch, per_key)


# --- window focus ---------------------------------------------------------


def find_game_hwnd(pids: set[int]) -> int | None:
    target = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
            target.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return target[0] if target else None


def is_foreground(hwnd: int) -> bool:
    return user32.GetForegroundWindow() == hwnd


def focus_game(hwnd: int) -> None:
    fg = user32.GetForegroundWindow()
    cur = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None)
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    for tid in {fg_tid, tgt_tid}:
        user32.AttachThreadInput(cur, tid, True)
    user32.ShowWindow(hwnd, 9)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    for tid in {fg_tid, tgt_tid}:
        user32.AttachThreadInput(cur, tid, False)
