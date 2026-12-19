"""A checkbox the page draws itself reaches the DOM the model sees.

Shopify refund form, 2026-12-18: the real <input type=checkbox> of "Send notification once
refund is finalized" has opacity 0 under Shopify's own box. browser-use counted it hidden,
so the model never saw that it was checked and stopped a refund the owner had asked for.
"""
from types import SimpleNamespace

from agent.ec_skills.browser_use_extension import hidden_toggle_patch


def _node(tag="input", type_="checkbox", opacity="0", display="block"):
    styles = {"opacity": opacity, "display": display, "visibility": "visible"}
    return SimpleNamespace(tag_name=tag, attributes={"type": type_},
                           snapshot_node=SimpleNamespace(computed_styles=styles,
                                                         bounds=SimpleNamespace(x=10, y=10, width=14, height=14)))


def _visible(node):
    from browser_use.dom.service import DomService
    hidden_toggle_patch.install()
    return DomService.is_element_visible_according_to_all_parents(node, [], viewport_threshold=None)


def test_a_transparent_checkbox_is_visible():
    node = _node()
    assert _visible(node)
    assert node.snapshot_node.computed_styles["opacity"] == "0"       # the snapshot is left as it was


def test_a_transparent_radio_is_visible():
    assert _visible(_node(type_="radio"))


def test_other_transparent_elements_stay_hidden():
    assert not _visible(_node(type_="text"))
    assert not _visible(_node(tag="div", type_=""))


def test_a_checkbox_hidden_otherwise_stays_hidden():
    assert not _visible(_node(display="none"))
