"""The skill run's shared browser: one per run, one node at a time, closed when the run ends."""
from types import SimpleNamespace

import pytest

from agent.ec_skills.browser_node import engine_v1, shared_browser as sb
from utils import log_scope


@pytest.fixture
def run(monkeypatch):
    started = []

    def start(headless):
        proc = SimpleNamespace(pid=len(started) + 1, code=None, poll=lambda: proc.code)
        started.append(sb._Browser(len(started) + 1, proc, f"http://127.0.0.1:{len(started) + 1}"))
        return started[-1]
    monkeypatch.setattr(sb, "_open", {})
    monkeypatch.setattr(sb, "_start", start)
    monkeypatch.setattr(log_scope, "get_scope", lambda: {"task_id": "t1"})
    return started


def test_nodes_of_a_run_get_the_same_browser_in_turn(run):
    with sb.turn("a", False) as first:
        with pytest.raises(RuntimeError, match="'a' is using"):
            with sb.turn("b", False):
                pass
    with sb.turn("b", False) as second:
        assert second == first and len(run) == 1


def test_another_run_gets_its_own_and_a_dead_one_is_replaced(run, monkeypatch):
    with sb.turn("a", False) as first:
        monkeypatch.setattr(log_scope, "get_scope", lambda: {"task_id": "t2"})
        with sb.turn("a", False) as other:
            assert other != first
    run[1].proc.code = 0
    with sb.turn("a", False) as again:
        assert again not in (first, other)


def test_the_end_of_a_run_closes_only_its_browser(run, monkeypatch):
    closed = []
    monkeypatch.setattr(sb, "_close", closed.append)
    with sb.turn("a", False):
        pass
    sb.close("other")
    assert "t1" in sb._open
    sb.close("t1")
    for t in sb.threading.enumerate():
        if t.name == "shared_browser-close":
            t.join(5)
    assert closed == run and not sb._open


@pytest.mark.parametrize("over", [{"browser_profile_id_setting": "ebay_0"}, {"use_pc_chrome_setting": True},
                                  {"event_monitor_configs": [{}]}, {"run_environment_setting": "full_cloud"}])
def test_logins_and_monitors_stay_out(over):
    from tests.unit.test_engine_v1 import ctx
    sb.check_supported(ctx(browser_type_setting="shared"))
    engine_v1.check_supported(ctx(browser_type_setting="shared"))
    with pytest.raises(ValueError, match="does not support"):
        sb.check_supported(ctx(browser_type_setting="shared", **over))
