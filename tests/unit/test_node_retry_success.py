"""A node that fails once and then succeeds on retry is a success (agent/ec_skill.py node_builder).

2026-11-28: the Shopify finish_labels step failed once, its retry saved the report, and the
first attempt's error was still raised: the run ended without its email."""
import types

import pytest

from agent.ec_skill import node_builder


class _BP:
    def __getattr__(self, _):
        return lambda *a, **k: False


def _run(fails: int):
    calls = []

    def node(state, runtime=None, store=None):
        calls.append(1)
        if len(calls) <= fails:
            raise RuntimeError(f"attempt {len(calls)} failed")
        return {"done": True}

    wrapped = node_builder(node, "code_step", "a_skill", "owner", _BP(), default_retries=3, base_delay=0, jitter=0)
    runtime = types.SimpleNamespace(context={})
    return wrapped({"attributes": {}}, runtime=runtime, store=None), calls


def test_a_node_that_succeeds_on_retry_does_not_raise_the_first_error():
    result, calls = _run(fails=1)
    assert len(calls) == 2 and result is not None


def test_a_node_that_fails_every_attempt_still_raises():
    with pytest.raises(RuntimeError, match="attempt 3 failed"):
        _run(fails=3)
