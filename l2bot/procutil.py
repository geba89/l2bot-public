"""Process lookup. Pure ctypes, no third-party imports.

SPLIT OUT OF tools/memkey.py. `open_frame()` needs exactly one thing to attach to the client --
"which pids are L2.exe" -- but memkey.py is the LOGIN-KEY HUNTER from the shelved memory-scan route,
and it imports pycryptodome and l2bot.crypt at module level. So starting the bot dragged in a
Blowfish library (which requirements.txt does not even declare) and a legacy module, purely to
enumerate processes: on a clean install that is an ImportError before the bot ever runs.

Keeping this here also means the active stack no longer reaches into tools/ (which needed a
sys.path hack to import) or into the shelved packet-proxy modules at all.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)

TH32CS_SNAPPROCESS = 0x2


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def find_pids(name: str = "L2.exe") -> list[int]:
    """Enumerate process ids by image name via the toolhelp snapshot."""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(entry)
    pids = []
    if k32.Process32First(snap, ctypes.byref(entry)):
        while True:
            if entry.szExeFile.decode(errors="ignore").lower() == name.lower():
                pids.append(entry.th32ProcessID)
            if not k32.Process32Next(snap, ctypes.byref(entry)):
                break
    k32.CloseHandle(snap)
    return pids
