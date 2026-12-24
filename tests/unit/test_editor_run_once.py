"""Skill-editor Run: runs the skill once, and says so when it could not start (2026-12-23)."""
import threading
from types import SimpleNamespace

import pytest

from agent.ec_tasks.runner import TaskRunner


@pytest.fixture
def dev(monkeypatch):
    """A runner whose submit finishes the run on another thread, the way _on_task_complete does."""
    r = TaskRunner.__new__(TaskRunner)
    task = SimpleNamespace(id="dev-1", name="dev", queue=None, metadata={}, is_cancelled=lambda: False)
    r.agent = SimpleNamespace(card=SimpleNamespace(name="tester"), tasks=[task])
    r._stop_event = threading.Event()
    r._task_states = {task.id: {"justStarted": True, "dev_auto_started": False}}
    runs = []
    monkeypatch.setattr(r, "_validate_task_for_execution", lambda t: True, raising=False)
    return SimpleNamespace(runner=r, task=task, runs=runs, patch=monkeypatch)


def loop(dev, on_submit):
    def submit(task, msg, trigger, state):
        dev.runs.append(trigger)
        on_submit()
    dev.patch.setattr(dev.runner, "_submit_task_execution", submit, raising=False)
    t = threading.Thread(target=dev.runner._launch_unified_run_impl, args=(dev.task, "dev"),
                         kwargs={"dev_init_state": {}, "dev_single_run": True}, daemon=True)
    t.start()
    t.join(8)
    ended = not t.is_alive()
    dev.runner._stop_event.set()
    t.join(3)
    return ended


@pytest.mark.parametrize("flag", [True, False])  # False: the completion failed before it set the flag
def test_a_finished_run_is_not_started_again(dev, flag):
    def finish():
        def done():
            dev.runner._dev_exit_requested = flag
            dev.runner._task_states.pop(dev.task.id)
        threading.Timer(0.7, done).start()
    assert loop(dev, finish)
    assert dev.runs == ["dev"]


def test_a_paused_run_keeps_its_loop_and_is_not_started_again(dev):
    def pause():
        dev.runner._task_states[dev.task.id]["justStarted"] = False
    assert not loop(dev, pause)
    assert dev.runs == ["dev"]


@pytest.mark.parametrize("agents, launch, code", [
    ([], None, "NOT_READY"),
    (["a"], {"success": False, "error": "no template"}, "RUN_SKILL_ERROR"),
    (["a"], {"success": True, "run_id": "r", "task_id": "t"}, None)])
def test_run_reports_whether_it_started(monkeypatch, agents, launch, code):
    from agent.ec_skills.dev_utils import skill_dev_utils
    from gui.ipc.w2p_handlers import skill_editor_handler as h
    monkeypatch.setattr(h, "get_handler_context", lambda *a: SimpleNamespace(main_window=SimpleNamespace(agents=agents)))
    monkeypatch.setattr(skill_dev_utils, "run_dev_skill", lambda *a: launch)
    r = h.handle_run_skill({"id": "1", "method": "run_skill"}, {"skill": {"skillName": "s"}})
    if code:
        assert r["status"] == "error" and r["error"]["code"] == code
    else:
        assert r["status"] == "success" and r["result"]["results"]["run_id"] == "r"
