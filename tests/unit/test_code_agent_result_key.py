"""The skill editor tells generated code where a browser step's answer is in state.

etsy_phone_case_order_check, 2026-12-14: the guidance said a browser step inside a loop
stores its answer under "<loop id>:<node id>". The runtime always uses the plain node id
(build_node writes tool_result[node_name]), so the generated code read nothing and saved
an empty result although the browser step had read all 6 orders.
"""
import inspect

from agent.skill_editor import code_agent


def test_the_guidance_names_the_key_the_runtime_writes():
    source = inspect.getsource(code_agent)
    assert '<loop id>:<node id>' not in source
    assert 'state["tool_result"]["<node id>"]["final"]`, also\n  inside a loop' in source
