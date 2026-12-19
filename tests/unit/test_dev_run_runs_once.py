"""A dev run runs its skill once.

2026-12-17: every dev run ran twice. The run's completion clears the task's state and
asks the loop to exit, but the loop's idle passes `continue` past its exit check, so the
next pass saw a fresh task and kicked the skill off again (a second refund would have
been a real one).
"""
import threading
import time
from queue import Queue
from types import SimpleNamespace

from a2a.types import TaskState

from agent.ec_tasks.runner import TaskRunner


class _Runner:
    _launch_unified_run_impl = TaskRunner._launch_unified_run_impl
    _get_next_work_item = TaskRunner._get_next_work_item
    _check_pending_timeout = TaskRunner._check_pending_timeout

    def __init__(self, task):
        self._stop_event = threading.Event()
        self._task_states = {}
        self.agent = SimpleNamespace(card=SimpleNamespace(name="Tester"), tasks=[task])
        self.submitted = []

    def _validate_task_for_execution(self, task):
        return True

    def _submit_task_execution(self, task, msg, trigger, dev_init_state):
        self.submitted.append(msg)

        def finish():                    # the run completes in the background, as a real one does
            time.sleep(1.5)
            self._task_states.pop(task.id, None)
            self._dev_exit_requested = True
        threading.Thread(target=finish, daemon=True).start()


def test_a_dev_run_is_submitted_once():
    cancel = threading.Event()
    task = SimpleNamespace(id="dev1", name="dev:run task", queue=Queue(), future=None,
                           status=SimpleNamespace(state=TaskState.completed),
                           cancellation_event=cancel, pause_event=threading.Event(),
                           is_cancelled=cancel.is_set)
    r = _Runner(task)
    loop = threading.Thread(target=r._launch_unified_run_impl, args=(task, "dev"),
                            kwargs={"dev_init_state": {}, "dev_single_run": True}, daemon=True)
    loop.start()
    loop.join(timeout=10)
    r._stop_event.set()
    assert not loop.is_alive(), "the dev loop did not exit after its run"
    assert len(r.submitted) == 1, f"the dev skill was submitted {len(r.submitted)} times"
