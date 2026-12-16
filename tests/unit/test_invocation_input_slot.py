"""A browser prompt's {{current_invocation_input}} slot gets the items a code step left.

hosonshop previews, 2026-12-13: the slot stayed empty, the "missing data" note told the
agent to skip steps needing it, and it skipped all 5 orders it had been given.
"""
from agent.ec_skills.prompt_variable_providers import resolve_prompt_variables


def test_slot_gets_the_code_steps_items():
    state = {"attributes": {"current_invocation_input": "orders: [4271242826]"}}
    out = resolve_prompt_variables(variable_names=["current_invocation_input"], state=state, mainwin=None)
    assert out["current_invocation_input"] == "orders: [4271242826]"


def test_slot_is_empty_without_items():
    out = resolve_prompt_variables(variable_names=["current_invocation_input"], state={"attributes": {}}, mainwin=None)
    assert not out["current_invocation_input"]
