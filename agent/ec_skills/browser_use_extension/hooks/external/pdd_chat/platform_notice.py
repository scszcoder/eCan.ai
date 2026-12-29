"""Pinduoduo's own notices about a conversation, which the sidebar shows as its last message.

"The buyer asks for a recommendation, the robot has stopped, please have a person
follow up": written by the platform for the shop. On the socket such a notice has
its own message type; the sidebar gives only its text, in place of the buyer's
unanswered message. Only text read off the page is judged here, never a socket
message: a buyer may really type words like these.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from typing import Any, Dict, List, Optional

from utils.logger_helper import logger_helper as logger

from . import dom
from .typing_lock import get_lock

# Speaks ABOUT the buyer (消费者…) and to the staff, or says the robot has stopped.
_NOTICE_RE = re.compile(
    r"^\s*(?:\[[^\]]*\]\s*)?消费者(?!协会|权益|保护|维权|投诉|热线).{0,80}?(?:机器人|人工(?:客服)?.{0,6}(?:跟进|接待|处理|介入|回复)|暂停接待"
    r"|催促您|(?:及时|尽快)(?:跟进|接待|回复)|请.{0,6}?(?:及时|尽快|立即).{0,4}?(?:处理|查看|联系|介入))"
    r"|机器人.{0,40}?(?:已|自动)(?:暂停|停止|结束|退出)(?:接待|服务|回复)"
    r"|已(?:暂停|停止)(?:机器人|自动)?接待.{0,20}?人工", re.S)
# Could be a notice or a buyer's complaint about the robot: worth a look at the
# conversation, which tells them apart, but not enough to drop a message.
_MAYBE_NOTICE_RE = re.compile(r"机器人.{0,12}?(?:无法|未能|没能|不能|担心|不确定|暂停|停止).{0,60}?(?:人工|跟进|接待|处理)", re.S)
READ_TRIES = 3
_READ_LIMIT_S = 10.0        # shorter than a reply's own wait for the typing lock (12 s)
_WITH_AGENT_S = 300.0       # a message dispatched this recently, not replied to yet, is being answered
_lock_keys = itertools.count(1)
_MAX_MESSAGES = 5
# When the buyer's words cannot be read: an answer that asks, instead of none.
UNREAD_MESSAGE = "[客户有一条未回复的消息，但内容暂时无法读取，请礼貌地请客户再说一下问题]"


def is_platform_notice(text: Any) -> bool:
    return bool(_NOTICE_RE.search(str(text or "")))


def may_be_platform_notice(text: Any) -> bool:
    """For the sidebar only: read the conversation before taking this as the buyer's words."""
    return is_platform_notice(text) or bool(_MAYBE_NOTICE_RE.search(str(text or "")))


class _PageBusy(Exception):
    """A reply is being typed: not a failed read, just not now."""


def _unanswered(thread: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The buyer's messages since the shop's last reply, oldest first; None when
    the conversation shows no messages (not loaded yet)."""
    if not thread.get("messages"):
        return None
    out: List[Dict[str, Any]] = []
    for m in reversed(thread.get("messages") or []):
        if m.get("who") == "agent":
            break
        if m.get("who") == "customer" and not is_platform_notice(m.get("text")):
            out.append(m)
    return out[:_MAX_MESSAGES][::-1]


async def unanswered_messages(client, sid: str, uid: str, session: Any = None) -> Optional[List[Dict[str, Any]]]:
    """What *uid* wrote that has no reply yet, read from their conversation; None
    when it could not be read. Another conversation is switched away from only
    under the typing lock; raises ``_PageBusy`` while a reply is being typed."""
    async def evaluate(js: str) -> Any:
        r = await client.send_raw("Runtime.evaluate", {"expression": js, "returnByValue": True}, session_id=sid)
        return (r.get("result") or {}).get("value")

    async def cdp(method: str, params: Dict[str, Any]) -> Any:
        return await client.send_raw(method, params, session_id=sid)

    async def open_and_read() -> Optional[List[Dict[str, Any]]]:
        opened = await dom.open_conversation(evaluate, uid, cdp, settle=_settle)
        if not opened.get("ok"):
            logger.warning(f"[PDD-WS] conversation behind a platform notice not opened: {opened.get('error')}")
            return None
        thread = json.loads(await evaluate(dom.THREAD_JS) or "{}")
        return _unanswered(thread) if thread.get("uid") == uid else None

    try:
        thread = json.loads(await evaluate(dom.THREAD_JS) or "{}")
        if thread.get("uid") == uid:
            return _unanswered(thread)
        # The lock is re-entrant per key and a reply takes it under the buyer's uid:
        # a key of our own, or our release would free it under a reply being typed.
        lock, key = get_lock(), f"notice:{next(_lock_keys)}:{uid}"
        if not lock.try_acquire(key, session):
            raise _PageBusy
        try:
            return await asyncio.wait_for(open_and_read(), _READ_LIMIT_S)
        finally:
            lock.release(key, session)
    except _PageBusy:
        raise
    except Exception as exc:
        logger.warning(f"[PDD-WS] conversation behind a platform notice not read uid={uid}: "
                       f"{type(exc).__name__}: {exc}")
        return None


async def _settle() -> None:
    await asyncio.sleep(0.3)


def forget_answered(state: Any, rows: List[Dict[str, Any]], pending: List[Dict[str, Any]]) -> None:
    """A dealt-with notice whose row is there and waits no longer is over: the same
    words there later stand for a new message."""
    waiting = {row["uid"] for row in pending}
    for uid in {row["uid"] for row in rows} - waiting:
        notice = state.notices_done.pop(uid, None)
        if notice is not None and state.last_text.get(uid) == notice:
            del state.last_text[uid]


def _with_the_agent(state: Any, uid: str) -> bool:
    """The last message the socket gave us for *uid* is recent and has no reply yet,
    so what the notice hides is most likely that one."""
    from .ws_observer import _ECHOES
    at = state.last_dispatch_at.get(uid, 0.0)
    return time.time() - at < _WITH_AGENT_S and not any(sent >= at for _, sent in _ECHOES.get(uid, []))


async def dispatch_behind_notice(client, sid: str, state: Any, row: Dict[str, Any]) -> None:
    """The sidebar shows a platform notice for *row*: hand on the buyer's own
    unanswered messages instead (those the socket already gave are skipped by id)."""
    uid, notice = row["uid"], row.get("last_message") or ""
    dispatched_at = state.last_dispatch_at.get(uid)
    try:
        messages = await unanswered_messages(client, sid, uid, getattr(state, "shop", None))
    except _PageBusy:
        return                                           # the next list check tries again
    if messages is None:
        if uid in state.held or state.last_dispatch_at.get(uid) != dispatched_at:
            return                                       # the socket delivered one while we tried
        tries = state.notice_tries[uid] = state.notice_tries.get(uid, 0) + 1
        if tries < READ_TRIES or _with_the_agent(state, uid):
            return                                       # the next list check tries again
        logger.warning(f"[PDD-WS] message behind a platform notice unreadable after {tries} tries "
                       f"uid={uid}: asking the buyer to repeat it")
        messages = [{"text": UNREAD_MESSAGE, "msg_id": f"cold:{UNREAD_MESSAGE}:{time.time():.0f}"}]
    state.notice_tries.pop(uid, None)
    logger.info(f"[PDD-WS] sidebar shows a platform notice uid={uid}: "
                f"{len(messages)} unanswered buyer message(s) behind it")
    for m in messages:
        text = f"[商品卡片] {m['card']}" if m.get("card") else m.get("text") or ""
        # A picture message has no words of its own; an image among words is an emoji.
        picture = m.get("image") if text.strip() in ("", "[图片]") else ""
        state.on_event({
            "conversation_id": uid, "customer_name": row.get("name") or "", "from_customer": True,
            "kind": "image" if picture else "text", "image_url": picture or "",
            "text": text, "msg_id": m.get("msg_id") or f"cold:{text}", "needs_reply": True})
    state.last_text[uid] = state.notices_done[uid] = notice   # dealt with: the next check leaves it alone
