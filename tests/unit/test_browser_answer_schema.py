"""A browser step's JSON answer reaches code nodes at the keys its prompt asked for.

hosonshop scan, 2026-12-12: the agent found 6 orders but the merge code recorded none,
because the generated prompt also imposed a {"success","summary","result"} envelope
(the keys landed under "result") and the answer had raw newlines inside strings.
"""
import json

from agent.ec_skills.build_node import _answer_as_dict
from agent.skill_editor import code_agent


SCAN_ANSWER = ('{"success":true,"summary":"找到 6 笔订单\n电话记为 null","result":{"new_orders":'
               '[{"order_id":"4271242826","buyer":"Carlie"}],"issues":[],"all_done":true}}')


def test_envelope_keys_are_lifted_and_newlines_tolerated():
    data = _answer_as_dict(SCAN_ANSWER)
    assert data["new_orders"][0]["order_id"] == "4271242826"
    assert data["all_done"] is True
    assert data["success"] is True and data["result"]["issues"] == []


def test_plain_answer_and_non_json_text():
    assert _answer_as_dict('Done. {"orders": [], "red_flags": []}') == {"orders": [], "red_flags": []}
    assert _answer_as_dict("no json here") is None
    assert _answer_as_dict({"already": "dict"}) is None


def _saved_rules(tmp_path, monkeypatch, user_prompt):
    monkeypatch.setattr(code_agent, "_get_my_prompts_dir", lambda: tmp_path)
    agent = object.__new__(code_agent.CodeAgent)
    config = {"systemPrompt": "sys", "prompt": user_prompt}
    agent._maybe_save_inline_prompt("browser_automation_scan", "browser_automation", config)
    doc = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf-8"))
    rules = [s for s in doc["sections"] if s["type"] == "rules"][0]["items"]
    examples = [s for s in doc["sections"] if s["type"] == "examples"]
    return " ".join(rules), examples


def test_task_with_its_own_json_gets_no_envelope(tmp_path, monkeypatch):
    rules, examples = _saved_rules(tmp_path, monkeypatch,
                                   '扫描订单。\n## 输出\n{"new_orders": [], "all_done": true}')
    assert '"summary"' not in rules and "top level" in rules
    assert examples == []


def test_task_without_a_schema_keeps_the_envelope(tmp_path, monkeypatch):
    rules, examples = _saved_rules(tmp_path, monkeypatch, "Open the orders page and list open returns.")
    assert '"summary"' in rules
    assert examples
