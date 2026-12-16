"""Let the model see what a text field currently holds.

Chrome reports a field's current value as the accessibility node's top-level
``value``; browser-use only copies the node's ``properties`` (0.12.x), so a field
filled by a script, such as an Element-UI select's read-only input, showed only
its placeholder. On hosonshop 来图定制 (2026-12-14) the 电商平台 box held 其他平台
while the model saw 请选择电商平台 and clicked the same option ten times.

The value is added as a ``valuetext`` property, which the serializer already shows
as the field's ``value`` (and leaves out for password fields). The page is never
touched; only browser-use's copy of the accessibility node.
"""
from __future__ import annotations

from utils.logger_helper import logger_helper as logger

_installed = False


def install() -> bool:
    """Patch browser-use's DomService once. False when it is not importable."""
    global _installed
    if _installed:
        return True
    try:
        from browser_use.dom.service import DomService
        from browser_use.dom.views import EnhancedAXProperty
    except Exception as exc:
        logger.warning(f"[field-value-patch] browser-use DOM service not importable: {exc}")
        return False
    original = DomService._build_enhanced_ax_node

    def _build_enhanced_ax_node(self, ax_node):
        node = original(self, ax_node)
        try:
            value = ((ax_node.get("value") or {}).get("value"))
            value = str(value).strip() if value is not None else ""
            props = node.properties or []
            if value and not any(p.name in ("value", "valuetext") for p in props):
                node.properties = props + [EnhancedAXProperty(name="valuetext", value=value)]
        except Exception as exc:          # never break DOM extraction
            logger.debug(f"[field-value-patch] skipped: {exc}")
        return node

    DomService._build_enhanced_ax_node = _build_enhanced_ax_node
    _installed = True
    logger.info("[field-value-patch] text fields show their current value to the model")
    return True
