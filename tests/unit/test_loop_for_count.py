"""A loopFor loop runs its body loopCountExpr times.

order_hosonshop_v4_6, 2026-12-13: every loop was loopFor/"1" with no loopWhileExpr; the
converted check fell back to a flag nothing sets, so no loop body ever ran.
"""
from agent.ec_skills.flowgram2langgraph import _safe_eval_expr
from agent.ec_skills.flowgram2langgraph_v2 import _v2_convert_loops


def _check_expr(loop_data):
    loop = {"id": "loop_a", "type": "loop", "data": loop_data,
            "blocks": [{"id": "bs", "type": "block-start"}, {"id": "body", "type": "code"},
                       {"id": "be", "type": "block-end"}],
            "edges": [{"sourceNodeID": "bs", "targetNodeID": "body"},
                      {"sourceNodeID": "body", "targetNodeID": "be"}]}
    wf = {"nodes": [{"id": "pre", "type": "code"}, loop, {"id": "post", "type": "code"}],
          "edges": [{"sourceNodeID": "pre", "targetNodeID": "loop_a"},
                    {"sourceNodeID": "loop_a", "targetNodeID": "post"}]}
    out = _v2_convert_loops(wf)
    check = next(n for n in out["nodes"] if n["id"] == "check_loop_a_condition")
    return check["data"]["conditions"][0]["value"].get("expr")


def _passes(expr, iteration):
    return _safe_eval_expr(expr, {"attributes": {"loop_iterations": {"loop_a": iteration}}})


def test_loop_for_runs_its_count():
    expr = _check_expr({"loopMode": "loopFor", "loopCountExpr": "1", "loopWhileExpr": ""})
    assert _passes(expr, 0) and not _passes(expr, 1)


def test_loop_while_expression_is_kept():
    assert _check_expr({"loopMode": "loopWhile", "loopWhileExpr": "state['more']"}) == "state['more']"
