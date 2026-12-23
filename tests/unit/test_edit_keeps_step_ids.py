"""An edit never renames the skill's existing steps.

etsy_after_sales, 2026-12-16: a prompt edit renamed etsy_buy_labels to
browser_automation_etsy_buy_labels; finish_labels.py and the report step read the
browser results by step id and would have found nothing.
"""
from agent.skill_editor import code_agent
from agent.skill_editor.schemas import Flowgram


def _flowgram():
    return Flowgram.model_validate({
        "nodes": [{"id": "start", "type": "start"},
                  {"id": "etsy_buy_labels", "type": "browser-automation", "data": {"title": "Etsy_buy_labels"}},
                  {"id": "end", "type": "end"}],
        "edges": [{"sourceNodeID": "start", "targetNodeID": "etsy_buy_labels"},
                  {"sourceNodeID": "etsy_buy_labels", "targetNodeID": "end"}]})


def test_an_edit_keeps_existing_step_ids():
    agent = code_agent.CodeAgent(llm=object())
    out = agent._apply_edit_diff(_flowgram(), {"modified_nodes": {"etsy_buy_labels": {"data": {"title": "Buy labels"}}}})

    assert out is not None
    assert "etsy_buy_labels" in [n.id for n in out.nodes]
    assert ("etsy_buy_labels", "end") in [(e.source, e.target) for e in out.edges]
    assert agent.validate_flowgram(out).valid
