"""Give the windowed (no console) Windows exe the terminal it was started from.

The packaged app has no console, so Python starts with stdin/stdout/stderr set
to None and ``eCan.exe cli ...`` would print nothing. Streams that the caller
redirected to a pipe or file already work and are left alone.
"""
from __future__ import annotations

import os
import sys


def attach_parent_console() -> None:
    if sys.platform != "win32" or None not in (sys.stdin, sys.stdout, sys.stderr):
        return
    import ctypes
    attached = ctypes.windll.kernel32.AttachConsole(-1)   # -1: the parent's console
    for name, device, mode in (("stdin", "CONIN$", "r"), ("stdout", "CONOUT$", "w"), ("stderr", "CONOUT$", "w")):
        if getattr(sys, name) is None:
            try:
                stream = open(device if attached else os.devnull, mode, encoding="utf-8", errors="replace",
                              buffering=1)
            except OSError:
                stream = open(os.devnull, mode, encoding="utf-8")
            setattr(sys, name, stream)
