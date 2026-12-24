"""A browser owned by one skill run, for browser nodes that take turns in it.

A node whose browser is "shared" gets the run's browser: the first such node starts it, later
ones find its tabs and logins, whichever engine they use (browser-use 0.x or 1.x), and it is
closed when the run ends. It has folders of its own, never a store's or fingerprint profile's:
the 1.x agent writes and runs its own code and could reach any login in the browser it is given.
"""
from __future__ import annotations

import atexit
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from utils.logger_helper import logger_helper as logger

SHARED = "shared"
START_TIMEOUT_S = 30
CLOSE_TIMEOUT_S = 10
_MAX_FOLDERS = 8


@dataclass
class _Browser:
    folder: int
    proc: Any
    url: str
    user: str = ""  # the node working in it now


_lock = threading.Lock()          # guards the two below
_open: dict[str, _Browser] = {}   # task id -> its browser
_folders: set[int] = set()        # profile folders with a browser of this process


def check_supported(ctx: Any) -> None:
    """Refuse node settings that would put a login or a watcher into the shared browser."""
    bad = [name for name, on in {
        "browser profile": ctx.browser_profile_id_setting,
        "user data folder": ctx.user_data_dir_setting,
        "PC Chrome": ctx.use_pc_chrome_setting,
        "stealth": ctx.enable_stealth_setting,
        "platform profile": ctx.enable_platform_profile_setting,
        "event monitors": ctx.event_monitor_configs,
        f"run environment '{ctx.run_environment_setting}'": ctx.run_environment_setting != "full_local",
    }.items() if on]
    if bad:
        raise ValueError(f"The shared browser does not support: {', '.join(bad)}.")


@contextmanager
def turn(node: str, headless: bool) -> Iterator[str]:
    """The CDP address of this run's browser, for one node at a time."""
    from utils.log_scope import get_scope

    task_id = str(get_scope().get("task_id") or "")
    if not task_id:
        raise RuntimeError("The shared browser needs a running task")
    with _lock:
        b = _open.get(task_id)
        if b and b.user:
            raise RuntimeError(f"Node '{b.user}' is using the shared browser; nodes that share it must run one after another")
        if b and b.proc.poll() is not None:
            logger.warning("[shared_browser] the run's browser is gone, starting it again")
            _folders.discard(b.folder)
            b = None
        if b is None:
            b = _open[task_id] = _start(headless)
        b.user = node
    try:
        yield b.url
    finally:
        b.user = ""


def _start(headless: bool) -> _Browser:
    """Start Chromium on the first folder nobody uses. Folders are kept and reused, never deleted."""
    from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp
    from utils.user_path_helper import ensure_user_data_dir

    exe = fp.resolve_browser_path({})
    for folder in range(1, _MAX_FOLDERS + 1):
        if folder in _folders:
            continue
        port = fp._free_port()
        data_dir = ensure_user_data_dir(subdir=os.path.join("browser_profiles", f"shared-{folder}"))
        proc = subprocess.Popen(
            [exe, f"--user-data-dir={data_dir}", f"--remote-debugging-port={port}", "--no-first-run",
             "--no-default-browser-check", *(["--headless=new"] if headless else []), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, startupinfo=fp._visible_window_startupinfo(headless))
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline and proc.poll() is None:
            if fp._cdp_version(port):
                _folders.add(folder)
                logger.info(f"[shared_browser] started {proc.pid} on port {port}, folder shared-{folder}")
                return _Browser(folder, proc, f"http://127.0.0.1:{port}")
            time.sleep(0.2)
        if proc.poll() != 0:  # 0: a browser left from an earlier eCan has this folder, try the next
            proc.kill()
            raise RuntimeError(f"The shared browser did not start (exit code {proc.poll()})")
    raise RuntimeError("No free folder for a shared browser")


def close(task_id: Any) -> None:
    """End of a run: close its browser, if it had one, without making the caller wait."""
    with _lock:
        b = _open.pop(str(task_id), None)
    if b:
        threading.Thread(target=_close, args=(b,), name="shared_browser-close", daemon=True).start()


def _close(b: _Browser) -> None:
    from agent.ec_skills.browser_use_extension.fingerprint.fingerprint_browser import _browser_close

    _browser_close(b.url)
    try:
        b.proc.wait(CLOSE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.warning(f"[shared_browser] {b.proc.pid} did not close in {CLOSE_TIMEOUT_S}s, ending it")
        b.proc.kill()
        b.proc.wait()
    with _lock:
        _folders.discard(b.folder)
    logger.info(f"[shared_browser] closed {b.proc.pid}")


@atexit.register
def _close_all() -> None:
    for b in list(_open.values()):
        b.proc.terminate()
