"""crawler_v1/run.py: an answer that does not match the job's schema is an error."""
import importlib.util
import sys
from pathlib import Path
from unittest import mock

import pytest

SCHEMA = {
    "type": "object",
    "properties": {"books": {"type": "array", "items": {"type": "object"}}},
    "required": ["books"],
}


@pytest.fixture
def run(monkeypatch):
    # browser-use 1.0 lives in the crawler's own environment, not in eCan's.
    monkeypatch.setitem(sys.modules, "browser_use", mock.MagicMock())
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "false")
    path = Path(__file__).parents[2] / "crawler_v1" / "run.py"
    spec = importlib.util.spec_from_file_location("crawler_v1_run", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def result(output, status="completed"):
    return {"status": status, "success": None, "output": output, "partial": None, "error": None}


def test_tool_call_text_is_not_an_answer(run):
    wrong = {"python": "goto_url('https://example.com')"}
    checked = run.check_answer(result(wrong), SCHEMA)
    assert checked["status"] == "error"
    assert checked["success"] is False
    assert checked["output"] is None
    assert checked["partial"] == wrong
    assert "books" in checked["error"]


@pytest.mark.parametrize("answer,schema", [({"books": []}, SCHEMA), ("plain text", None)])
def test_good_answers_pass_unchanged(run, answer, schema):
    assert run.check_answer(result(answer), schema) == result(answer)


def test_other_failures_are_left_alone(run):
    failed = {**result(None, status="error"), "error": "timeout"}
    assert run.check_answer(failed, SCHEMA) == failed
