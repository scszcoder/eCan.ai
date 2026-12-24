"""A Python of its own for browser-use 1.x, whose packages conflict with eCan's.

A copy of the interpreter that runs the build, plus crawler_v1's packages. Windows only.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

_SKIP = shutil.ignore_patterns("site-packages", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip",
                               "lib2to3", "__pycache__", "_test*.pyd", "_tkinter.pyd", "tcl*.dll", "tk*.dll")


def build(dest: Path, requirements: Path) -> None:
    base = Path(sys.base_prefix)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for f in [*base.glob("python*.exe"), *base.glob("*.dll"), base / "LICENSE.txt"]:
        shutil.copy2(f, dest)
    for folder in ("Lib", "DLLs"):
        shutil.copytree(base / folder, dest / folder, ignore=_SKIP)
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-deps",
                    "--only-binary=:all:", "--target", str(dest / "Lib" / "site-packages"), "-r", str(requirements)],
                   check=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    subprocess.run([str(dest / "python.exe"), "-c",
                    "import sys, browser_use, jsonschema, win32api; from pydantic_ai import StructuredDict; "
                    "assert sys.prefix == sys.argv[1], sys.prefix", str(dest)],
                   check=True, env={**env, "ANONYMIZED_TELEMETRY": "false"}, timeout=180)
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / 1e6
    print(f"[BU1] OK: browser-use 1.x Python bundled at {dest} ({size:.0f} MB)")
