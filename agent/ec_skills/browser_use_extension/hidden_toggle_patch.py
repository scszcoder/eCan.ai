"""Let the model see checkboxes and radio buttons that a page draws itself.

Many sites hide the real <input type=checkbox|radio> with opacity:0 and paint their
own box over it. browser-use counts any opacity:0 element as hidden (0.12.x makes an
exception only for file inputs), so the model never saw such a box or whether it was
checked. On Shopify's refund form (2026-12-18) "Send notification once refund is
finalized" was checked, but the model could not see it and stopped a refund the
owner had asked for.

Such an input is judged as if it were opaque; every other visibility rule (display,
visibility, size, viewport, parent frames) still applies. The page is never touched.
"""
from __future__ import annotations

from utils.logger_helper import logger_helper as logger

_TOGGLE_TYPES = ("checkbox", "radio")
_installed = False


def _is_transparent_toggle(node) -> bool:
    attrs = getattr(node, "attributes", None) or {}
    if (getattr(node, "tag_name", "") or "").lower() != "input" or attrs.get("type", "").lower() not in _TOGGLE_TYPES:
        return False
    styles = getattr(getattr(node, "snapshot_node", None), "computed_styles", None) or {}
    try:
        return float(styles.get("opacity", "1")) <= 0
    except (TypeError, ValueError):
        return False


def install() -> bool:
    """Patch browser-use's DomService once. False when it is not importable."""
    global _installed
    if _installed:
        return True
    try:
        from browser_use.dom.service import DomService
    except Exception as exc:
        logger.warning(f"[hidden-toggle-patch] browser-use DOM service not importable: {exc}")
        return False
    original = DomService.is_element_visible_according_to_all_parents.__func__

    def is_element_visible_according_to_all_parents(cls, node, html_frames, viewport_threshold=1000):
        if not _is_transparent_toggle(node):
            return original(cls, node, html_frames, viewport_threshold)
        styles = node.snapshot_node.computed_styles
        opacity = styles.get("opacity")
        styles["opacity"] = "1"
        try:
            return original(cls, node, html_frames, viewport_threshold)
        finally:
            styles["opacity"] = opacity

    DomService.is_element_visible_according_to_all_parents = classmethod(is_element_visible_according_to_all_parents)
    _installed = True
    logger.info("[hidden-toggle-patch] self-drawn checkboxes and radios are shown to the model")
    return True
