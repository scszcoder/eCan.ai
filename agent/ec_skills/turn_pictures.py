"""The picture a buyer sent in their current turn, by customer id, for a few
minutes -- so steps that only see the turn's text can still use it.

The answering LLM node sees the photo (prep_multi_modal_content builds the
image part), but the knowledge search behind rag_query gets a query a node
wrote from the turn text, base64 stripped (2026-10-24 KEN: 4/4 photo turns
searched without the photo). The node remembers the picture here when it
builds the image part; the search asks for the buyer's recent picture.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Tuple

KEEP_S = 600.0
MAX_BUYERS = 200
_lock = threading.Lock()
_recent: Dict[str, Tuple[float, str]] = {}

# A follow-up ("给我父亲") within this long of a picture is still about it.
FOLLOW_UP_S = 300.0
_CARD_PREFIX = "[商品"
# (store, buyer) -> (when, the picture's attachment entry, the product they came from)
_shown: Dict[Tuple[str, str], Tuple[float, Dict[str, Any], str]] = {}


def earlier_picture(store_id: str, customer_id: str, text: str, attachments: List[Dict[str, Any]],
                    goods_id: str = "") -> Dict[str, Any]:
    """Called once per dispatched turn, in order: the picture this buyer sent in an
    earlier turn that this one may still be about, or {}. A new picture (readable or
    not), a product card or another product starts a new topic and ends the old one."""
    key = (str(store_id or ""), str(customer_id or "").strip())
    if not key[1]:
        return {}
    now, goods_id = time.time(), str(goods_id or "")
    pictures = [a for a in attachments or [] if isinstance(a, dict) and a.get("kind") == "image"]
    with _lock:
        for old in [k for k, v in _shown.items() if now - v[0] > FOLLOW_UP_S]:
            del _shown[old]
        # A card in the newest line wins over a picture merged in from before it.
        newest = str(text or "").strip().rsplit("\n", 1)[-1]
        card = newest.startswith(_CARD_PREFIX) or "goods_id=" in newest
        if pictures or card or "无法加载" in str(text or ""):
            _shown.pop(key, None)
            _recent.pop(key[1], None)
            usable = [a for a in pictures if a.get("image_ref")]
            if usable and not card and pictures[-1] is usable[-1]:
                _shown[key] = (now, {"kind": "image", "image_ref": usable[-1]["image_ref"]}, goods_id)
            return {}
        _, picture, seen_goods = _shown.get(key) or (0, {}, "")
        if picture and goods_id and goods_id != seen_goods:
            del _shown[key]
            picture = {}
        if not picture:
            _recent.pop(key[1], None)       # so the search does not bring it back either
        return dict(picture)


def remember(customer_id: str, data_uri: str) -> None:
    cid = str(customer_id or "").strip()
    if not cid or not str(data_uri or "").startswith("data:image/"):
        return
    with _lock:
        _recent[cid] = (time.time(), data_uri)
        if len(_recent) > MAX_BUYERS:
            for old in sorted(_recent, key=lambda k: _recent[k][0])[:len(_recent) - MAX_BUYERS]:
                _recent.pop(old, None)


def recent(customer_id: str, max_age_s: float = KEEP_S) -> str:
    """The buyer's picture from the last *max_age_s* seconds, or ""."""
    cid = str(customer_id or "").strip()
    with _lock:
        hit = _recent.get(cid)
    if not hit or time.time() - hit[0] > max_age_s:
        return ""
    return hit[1]
