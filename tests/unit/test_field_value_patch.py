"""A text field's current value reaches the DOM the model sees.

hosonshop 来图定制, 2026-12-14: the 电商平台 box (a read-only Element-UI select input)
held 其他平台, but Chrome reports that as the accessibility node's top-level `value`,
which browser-use never reads. The model saw only the placeholder 请选择电商平台,
believed its choice had failed, and clicked the same option ten times.
"""
from agent.ec_skills.browser_use_extension import field_value_patch


def _ax(value=None, props=()):
    node = {"nodeId": "1", "ignored": False, "role": {"value": "textbox"},
            "name": {"value": "请选择电商平台"},
            "properties": [{"name": n, "value": {"value": v}} for n, v in props]}
    if value is not None:
        node["value"] = {"type": "string", "value": value}
    return node


def _values(ax_node):
    from browser_use.dom.service import DomService
    field_value_patch.install()
    built = DomService._build_enhanced_ax_node(object.__new__(DomService), ax_node)
    return [(p.name, p.value) for p in built.properties or [] if p.name in ("value", "valuetext")]


def test_the_current_value_is_kept():
    assert _values(_ax("其他平台", [("readonly", True)])) == [("valuetext", "其他平台")]


def test_an_empty_field_adds_nothing():
    assert _values(_ax("", [("readonly", True)])) == []
    assert _values(_ax(None)) == []


def test_an_existing_valuetext_wins():
    assert _values(_ax("3", [("valuetext", "3 of 5")])) == [("valuetext", "3 of 5")]
