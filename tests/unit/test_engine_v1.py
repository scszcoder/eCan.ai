"""browser-use 1.x engine: what it refuses, how it runs its program, what the node gets back."""
import asyncio
import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent.ec_skills.browser_node import engine_v1

RUNNER = '''
import json, os, sys, time
job = json.load(open(sys.argv[1], encoding="utf-8"))
if job["task"] == "hang":
    open("started", "w").close()
    while os.read(0, 10): pass
    open("stopped", "w").close()
    sys.exit(1)
if job["task"] == "steps":
    for i in range(2): time.sleep(1); print("step", i, flush=True)
    time.sleep(1.5)
if job["task"] == "crash":
    print("boom"); sys.exit(3)
out = {"status": "completed", "success": True, "output": {"env": dict(os.environ), "job": job}, "partial": None,
       "error": None, "steps": 1, "seconds": 0.1, "usage": {}, "trace": [{"step": 1}]}
if job["task"] == "timeout":
    out.update(status="timeout", output=None, partial=["half"])
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"))
'''


def ctx(**over):
    base = dict(node_name="n", browser_type_setting="new chromium", browser_profile_id_setting="",
                user_data_dir_setting="", use_pc_chrome_setting=False, enable_stealth_setting=False,
                enable_platform_profile_setting=False, event_monitor_configs=[], node_allowed_actions=None,
                node_excluded_actions=None, privacy_strategy_setting="none", run_environment_setting="full_local",
                node_headless=True, node_use_vision=False, node_max_steps=5, node_timeout_seconds=None,
                node_model_name="m")
    return SimpleNamespace(**{**base, **over})


@pytest.fixture
def runner(tmp_path, monkeypatch):
    script = tmp_path / "runner.py"
    script.write_text(RUNNER, encoding="utf-8")
    monkeypatch.setattr(engine_v1, "RUNNER", script)
    monkeypatch.setattr(engine_v1, "_llm_env", lambda model: {"CRAWLER_LLM_KEY": "k"})
    monkeypatch.setattr(engine_v1.tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    monkeypatch.setenv("ECAN_BU1_PYTHON", sys.executable)
    return tmp_path


def test_plain_node_is_supported():
    engine_v1.check_supported(ctx())


@pytest.mark.parametrize("over", [
    {"browser_type_setting": "existing chrome"}, {"browser_profile_id_setting": "p1"}, {"user_data_dir_setting": "d"},
    {"use_pc_chrome_setting": True}, {"event_monitor_configs": ["m"]}, {"node_excluded_actions": ["click"]},
    {"privacy_strategy_setting": "mask"}, {"run_environment_setting": "full_cloud"},
])
def test_what_it_cannot_honour_is_refused(over):
    with pytest.raises(ValueError, match="does not support"):
        engine_v1.check_supported(ctx(**over))


async def test_result_shape_and_child_environment(runner, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "leak")
    monkeypatch.setenv("PYTHONPATH", "x")
    r = await engine_v1.run(ctx(), "查价格", {})
    final = json.loads(r["final"])
    assert r["done"] is True and r["trace"] == [{"step": 1}]
    assert final["job"]["task"] == "查价格" and final["job"]["max_steps"] == 5
    assert final["env"]["CRAWLER_LLM_KEY"] == "k"
    assert "SOME_API_KEY" not in final["env"] and "PYTHONPATH" not in final["env"]


async def test_unfinished_run_is_not_an_answer(runner):
    r = await engine_v1.run(ctx(), "timeout", {})
    assert r["done"] is False
    assert r["final"]["status"] == "failed" and r["final"]["partial"] == ["half"]


async def test_each_logged_step_counts_as_progress(runner, monkeypatch):
    from agent.ec_tasks import progress
    notes = []
    monkeypatch.setattr(progress, "note_task_progress", lambda *a: notes.append(1))
    await engine_v1.run(ctx(), "steps", {})
    assert len(notes) == 3  # start and two steps; the silent end adds none


async def test_crash_reports_the_log(runner):
    with pytest.raises(RuntimeError, match="boom"):
        await engine_v1.run(ctx(), "crash", {})


async def test_cancel_lets_the_runner_stop_itself(runner):
    cancel = threading.Event()
    job = asyncio.create_task(engine_v1.run_job({"task": "hang", "timeout": 60}, {}, cancel))
    for _ in range(100):
        if (runner / "started").exists():
            break
        await asyncio.sleep(0.1)
    cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    end = time.monotonic() + 10
    while not (runner / "stopped").exists() and time.monotonic() < end:
        await asyncio.sleep(0.1)
    assert (runner / "stopped").exists()


@pytest.mark.parametrize("token, used", [("login", "login"), ("", "saved")])  # intl, CN
def test_login_token_goes_before_a_saved_key(monkeypatch, token, used):
    from agent.cloud_api import endpoints
    from utils.env import secure_store as store
    monkeypatch.delenv("ECANAI_LLM_API_KEY", raising=False)
    monkeypatch.setattr(endpoints, "llm_proxy_base", lambda: "https://proxy/v1")
    monkeypatch.setattr(endpoints, "llm_proxy_session_token", lambda: token)
    monkeypatch.setattr(store.secure_store, "get", lambda *a, **k: "saved")
    assert engine_v1._llm_env("m")["CRAWLER_LLM_KEY"] == used


def test_the_installer_bundles_what_the_engine_starts():
    from pathlib import Path
    root = Path(engine_v1.__file__).resolve().parents[3]
    build = (root / "build_system" / "ecan_build.py").read_text(encoding="utf-8")
    assert engine_v1.BUNDLED_PYTHON.relative_to(root).as_posix() == "third_party/bu1_python/python.exe"
    assert '"_internal" / "third_party" / "bu1_python"' in build
    assert "crawler_v1" in json.loads((root / "build_system" / "build_config.json").read_text(encoding="utf-8"))[
        "build"]["data_files"]["directories"]
    wanted = [l for l in (root / "crawler_v1" / "requirements.txt").read_text().splitlines() if "==" in l]
    assert wanted and set(wanted) <= set((root / "crawler_v1" / "requirements.lock.txt").read_text().splitlines())
