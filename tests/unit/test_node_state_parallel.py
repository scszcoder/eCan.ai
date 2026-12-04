"""Two branches that run in the same step both return the whole state; that failed
every scheduled tiktok_after_sales_daily run with "At key 'input': Can receive only
one value per step" (2026-12-01)."""
from langgraph.graph import END, START, StateGraph

from agent.ec_skill import NodeState


def _branch(name):
    def node(state):
        return {**state, "this_node": name}
    return node


def test_a_start_that_fans_out_to_two_branches_runs():
    g = StateGraph(NodeState)
    g.add_node("loop_a", _branch("loop_a"))
    g.add_node("loop_b", _branch("loop_b"))
    g.add_edge(START, "loop_a"); g.add_edge(START, "loop_b")
    g.add_edge("loop_a", END); g.add_edge("loop_b", END)
    out = g.compile().invoke({"input": "", "attributes": {}})
    assert out["input"] == "" and out["this_node"] in ("loop_a", "loop_b")


def test_one_write_per_step_still_replaces_the_value():
    g = StateGraph(NodeState)
    g.add_node("a", lambda s: {"input": "first"})
    g.add_node("b", lambda s: {"input": s["input"] + " then second"})
    g.add_edge(START, "a"); g.add_edge("a", "b"); g.add_edge("b", END)
    assert g.compile().invoke({"input": ""})["input"] == "first then second"


def test_a_key_never_written_stays_absent():
    g = StateGraph(NodeState)
    g.add_node("a", lambda s: {"input": "x" if "error" not in s else "error seen"})
    g.add_edge(START, "a"); g.add_edge("a", END)
    out = g.compile().invoke({"input": ""})
    assert out == {"input": "x"}
