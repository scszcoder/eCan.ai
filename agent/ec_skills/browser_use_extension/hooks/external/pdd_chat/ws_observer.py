"""Titan WebSocket observer: every Pinduoduo customer message, dispatched as it arrives.

The platform starts it from the DOM-mutation event monitor exactly as it
starts Feige's (``bridge.ws_observer.start_ws_shadow_observer``). It attaches
its own CDP client to the chat tab, decodes titan pushes (``ws_protocol``),
and hands each buyer message that needs a reply to ``dispatch_fn`` in the
item shape the front-desk pipeline reads.

Identity is the buyer **uid**, not the nickname: Pinduoduo masks nicknames
(``S*******n``) and two customers can share one. The masked name travels as
``customer_display_name``.

Gate: ``ECAN_PDD_WS_DISPATCH`` (default on). Off, it returns None and the DOM
monitor dispatches alone.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from utils.logger_helper import logger_helper as logger

from . import dom, picture_guard, platform_notice, ws_protocol, ws_session

CHAT_URL = "https://mms.pinduoduo.com/chat-merchant/index.html"
_SEEN_MAX = 2000
_HANDLE_ATTR = "_ecan_pdd_ws_state"


RESCAN_DELAY_S = 1.5   # let the page render a push before reading its list
# Safety-net read of the conversation list (the backstop): ECAN_PDD_BACKSTOP_S, default 10.
# The same loop keeps the chat session ours, so it is never switched off (min 2 s).
LIST_CHECK_S = max(2.0, float(os.environ.get("ECAN_PDD_BACKSTOP_S", "") or 10.0))
RECLAIM_COOLDOWN_S = 120.0  # at most one reload to win the session back per this long
RECLAIM_WAIT_S = 20.0      # how long a reload may take before the list is read again
RECENT_DISPATCH_S = 60.0   # the list check leaves a conversation alone this long after a dispatch
PICTURE_TIMEOUT_S = 5.0    # a chat picture took 1.6 s to download; image_fetch's 0.3 s default is too short
PICTURE_PREVIEW = "[图片]"
# What the agent reads when the picture could not be loaded, so it does not guess.
PICTURE_UNREADABLE = "[客户发来1张图片，但图片暂时无法加载，请让客户描述图片内容]"

# Our own replies as the server pushes them back (role mall_cs): uid -> [(text, at)].
# The surest delivery proof there is -- the probe's 20-reply run had exactly one
# echo per reply, including two the thread check wrongly called missing.
_ECHOES: Dict[str, List[Tuple[str, float]]] = {}
_ECHO_KEEP_S = 300.0
# mt055 (memory): hard cap on distinct uids tracked in _ECHOES. Per-uid lists
# are TTL'd and capped at 20, but the dict itself only ever grows (one key per
# customer uid, no eviction) — a long-running shop accumulates every customer
# it ever answered. Enforce this cap on every write.
_ECHO_UID_CAP: int = 2000


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def record_echo(uid: str, text: str) -> None:
    now = time.time()
    kept = [(t, at) for t, at in _ECHOES.get(uid, []) if now - at < _ECHO_KEEP_S]
    kept.append((_norm(text), now))
    _ECHOES[uid] = kept[-20:]
    # A live store with a buyer uid: bring its goods into the knowledge base (12 h throttle).
    from knowledge.ks.store_images import maybe_sync
    maybe_sync()
    # mt055 (memory): cap the number of distinct uids tracked. When at
    # cap, drop the uids whose newest echo is oldest (LRU).
    if len(_ECHOES) >= _ECHO_UID_CAP:
        _by_newest = sorted(
            _ECHOES.items(),
            key=lambda kv: max((at for _, at in kv[1]), default=0.0),
        )
        for k, _v in _by_newest[: max(0, len(_by_newest) - _ECHO_UID_CAP + 1)]:
            _ECHOES.pop(k, None)


def echoed_since(uid: str, text: str, since: float) -> bool:
    """Whether the server pushed back *text* to *uid* at or after *since*."""
    want = _norm(text)
    return any(t == want and at >= since for t, at in _ECHOES.get(uid, []))


def dispatch_enabled() -> bool:
    return os.environ.get("ECAN_PDD_WS_DISPATCH", "1") != "0"


def _render_text(ev: Dict[str, Any]) -> str:
    """What the agent reads as the customer's message."""
    kind = ev.get("kind")
    if kind == ws_protocol.KIND_IMAGE:
        return PICTURE_PREVIEW
    if kind == ws_protocol.KIND_GOODS_CARD:
        g = ev.get("goods") or {}
        price = f" ¥{g['price']}" if g.get("price") not in (None, "") else ""
        return f"[商品卡片] {g.get('name', '')}{price} (商品ID {g.get('goods_id', '')})".strip()
    if kind == ws_protocol.KIND_REMIND:
        return "[消费者催促回复] " + (ev.get("text") or "")
    return ev.get("text") or ""


async def _load_picture(url: str) -> List[Dict[str, Any]]:
    """The buyer's picture as the attachment the front desk hands on: an
    ``image_ref`` the model step resolves, or a ``fetch_error``. Never raises."""
    entry = {"kind": "image", "url": url, "alt": "customer image"}
    try:
        from ..feige_chat.image_fetch import fetch_image_to_data_uri
        from ..feige_chat.image_store import compact_attachment
        data_uri, error = await fetch_image_to_data_uri(
            url.strip(), timeout_s=PICTURE_TIMEOUT_S, connector=picture_guard.public_only_connector())
        if data_uri:
            data_uri = await asyncio.to_thread(picture_guard.verified_picture, data_uri)
        if not data_uri:
            return [{**entry, "fetch_error": error or "not_a_picture"}]
        return [compact_attachment({**entry, "data_uri": data_uri})]
    except Exception as exc:
        return [{**entry, "fetch_error": f"{type(exc).__name__}: {exc}"}]


class _State:
    def __init__(self, dispatch_fn: Callable[[dict], Any], label: str):
        self.dispatch_fn = dispatch_fn
        self.label = label
        self.seen: "OrderedDict[str, float]" = OrderedDict()
        self.product: Dict[str, Dict[str, Any]] = {}     # uid -> last goods the buyer came from
        self.stats = {"frames": 0, "pushes": 0, "undecodable": 0, "messages": 0, "dispatched": 0}
        self._stats_at = time.time()
        self.last_text: Dict[str, str] = {}              # uid -> last text dispatched for it
        self.last_dispatch_at: Dict[str, float] = {}     # uid -> when it was last dispatched
        self.rescan: Optional[Callable[[], Any]] = None   # DOM re-scan, set once attached
        self._rescan_task: Optional[asyncio.Task] = None
        self.last_frame_at = 0.0
        self.watch_task: Optional[asyncio.Task] = None
        self.kicked_since = 0.0
        self.last_reclaim_at = 0.0
        self.last_list: Dict[str, int] = {}               # the last list check: rows / waiting / dispatched
        self.cdp_url = ""
        self.target_id = ""                               # the tab we read, and our session on it
        self.sid = ""
        self.no_chat_page = False
        # uid -> its messages held behind a picture download, oldest first: (event, item, download)
        self.held: Dict[str, Deque[Tuple[dict, dict, Optional[asyncio.Task]]]] = {}
        self._release_tasks: Set[asyncio.Task] = set()    # strong refs, or the loop may drop them
        self.notice_tries: Dict[str, int] = {}            # uid -> failed reads behind a platform notice
        self.notices_done: Dict[str, str] = {}            # uid -> the notice dealt with, while it still waits

    def first_time(self, key: str) -> bool:
        if not key or key in self.seen:
            return False
        self.seen[key] = time.time()
        while len(self.seen) > _SEEN_MAX:
            self.seen.popitem(last=False)
        return True

    def item_for(self, ev: Dict[str, Any]) -> Dict[str, Any]:
        uid = ev["conversation_id"]
        text = _render_text(ev)
        item = {
            "customer_name": uid, "name": uid, "session_id": uid, "customer_id": uid,
            "talk_id": uid,
            "customer_display_name": ev.get("customer_name") or "",
            "last_message": text, "latest_message": text,
            "msg_id": ev.get("msg_id") or "", "latest_message_msg_id": ev.get("msg_id") or "",
            "identity_key": f"{uid}|{ev.get('msg_id') or text}",
            "unread_badge": "1",
            "source": "ws_frontier",
            "single_message": True,   # not a snapshot: the runner queue must keep every one
            "chat_url": CHAT_URL,
            "message_kind": ev.get("kind") or "",
        }
        goods = ev.get("goods") or self.product.get(uid)
        if goods:
            item["product_context"] = goods
        return item

    def on_event(self, ev: Dict[str, Any]) -> None:
        """Every chat message is logged with what became of it, so a customer
        message that gets no reply can be traced to the step that dropped it."""
        self.stats["messages"] += 1
        uid = ev.get("conversation_id") or ""
        if ev.get("goods") and ev.get("from_customer"):
            self.product[uid] = ev["goods"]          # context for the next question
        seen = (f"[PDD-WS] msg uid={uid} msg={ev.get('msg_id')} role={ev.get('sender_role') or '-'} "
                f"type={ev.get('msg_type')} tpl={ev.get('template') or '-'} kind={ev.get('kind')} "
                f"text={(_render_text(ev) or '')[:40]!r}")
        if not uid:
            logger.info(f"{seen} -> skip: no conversation id")
            return
        if not ev.get("from_customer") and ev.get("sender_role") == "mall_cs" and ev.get("text"):
            record_echo(uid, ev["text"])
        if not ev.get("needs_reply"):
            reason = ("not from the customer" if not ev.get("from_customer")
                      else f"kind {ev.get('kind')} needs no reply")
            logger.info(f"{seen} -> skip: {reason}")
            return
        if not self.first_time(f"{uid}|{ev.get('msg_id')}"):
            logger.info(f"{seen} -> skip: already dispatched")
            return
        item = self.item_for(ev)
        url = ev.get("image_url") if ev.get("kind") == ws_protocol.KIND_IMAGE else ""
        if not url and uid not in self.held:
            self._dispatch(ev, item)
            return
        # The model needs the picture itself, not its address. Download it off the
        # frame handler; this buyer's later messages wait behind it, others do not.
        loop = asyncio.get_running_loop()
        entry = (ev, item, loop.create_task(_load_picture(url)) if url else None)
        if uid in self.held:
            self.held[uid].append(entry)
            return
        self.held[uid] = deque([entry])
        task = loop.create_task(self._release_in_order(uid))
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)

    async def _release_in_order(self, uid: str) -> None:
        queue = self.held[uid]
        while queue:
            download = queue[0][2]
            if download is not None:
                await asyncio.wait([download])
            if queue:                                # else release_now() sent it meanwhile
                self._dispatch(*queue.popleft())
        if self.held.get(uid) is queue:
            del self.held[uid]

    def release_now(self) -> None:
        """Dispatch everything still held, without waiting for downloads: these
        messages are marked seen, so nothing else would answer them."""
        for uid in list(self.held):
            queue = self.held.pop(uid)
            while queue:
                self._dispatch(*queue.popleft())

    def _dispatch(self, ev: Dict[str, Any], item: Dict[str, Any],
                  download: Optional[asyncio.Task] = None) -> None:
        uid = item["customer_id"]
        if ev.get("kind") == ws_protocol.KIND_IMAGE:
            done = download is not None and download.done() and not download.cancelled()
            pictures = download.result() if done else []
            if pictures:
                item["last_message_attachments"] = pictures
            if not any(p.get("image_ref") for p in pictures):
                item["last_message"] = item["latest_message"] = PICTURE_UNREADABLE
                reason = pictures[0].get("fetch_error") if pictures else "no picture address or not downloaded in time"
                logger.warning(f"[PDD-WS] picture not readable uid={uid} msg={ev.get('msg_id')}: {reason}")
        try:
            self.dispatch_fn(item)
            self.stats["dispatched"] += 1
            self.last_text[uid] = _render_text(ev)   # as the sidebar shows it, for the list check
            self.last_dispatch_at[uid] = time.time()
            logger.info(f"[PDD-WS] dispatched {ev.get('kind')} uid={uid} msg={ev.get('msg_id')} "
                        f"text={item['last_message'][:40]!r}")
        except Exception as exc:
            logger.warning(f"[PDD-WS] dispatch failed uid={uid}: {exc}")

    def on_frame(self, payload: Any) -> None:
        self.stats["frames"] += 1
        self.last_frame_at = time.time()
        pushes = ws_protocol.decode_frames(payload)
        if not pushes:
            raw = ws_protocol._as_bytes(payload)
            if ws_protocol.GZIP_MAGIC in raw:
                # A compressed push we could not read may hold customer messages.
                self.stats["undecodable"] += 1
                logger.warning(f"[PDD-WS] undecodable gzip frame len={len(raw)} "
                               f"b64={base64.b64encode(raw[:2048]).decode()}")
                self.request_rescan()
            self._log_stats()
            return
        for push in pushes:
            self.stats["pushes"] += 1
            events = list(ws_protocol.chat_events(push))
            if not events:
                logger.info(f"[PDD-WS] push without chat items: push_type={push.get('push_type')} "
                            f"response={push.get('response')} keys={sorted(push)[:8]}")
            for ev in events:
                self.on_event(ev)
        self._log_stats()

    def request_rescan(self) -> None:
        """A push we could not read may be a customer message (2026-10-01 14:54:25:
        "具体打几折？" arrived in an undecodable frame and was never answered). Read the
        conversation list instead, once the page has rendered the push."""
        if self.rescan is None or (self._rescan_task and not self._rescan_task.done()):
            return
        try:
            self._rescan_task = asyncio.get_running_loop().create_task(self._rescan_soon())
        except RuntimeError:
            pass

    async def _rescan_soon(self) -> None:
        await asyncio.sleep(RESCAN_DELAY_S)
        await self.rescan()

    def _log_stats(self) -> None:
        if time.time() - self._stats_at >= 60:
            self._stats_at = time.time()
            logger.info(f"[PDD-WS] stats {self.stats}")


async def _open_thread_picture(client, sid: str, uid: str) -> Dict[str, Any]:
    """*uid*'s newest message if it is a picture and the page has that conversation
    open, else {}. Never opens a conversation: a reply may be being typed in another."""
    try:
        thread = json.loads(await _eval(client, sid, dom.THREAD_JS) or "{}")
        if thread.get("uid") != uid:
            return {}
        newest = [m for m in thread.get("messages") or [] if m.get("who") == "customer"][-1]
        return newest if newest.get("image") else {}
    except Exception as exc:
        logger.debug(f"[PDD-WS] open thread not read for uid={uid}: {exc}")
        return {}


async def _cold_start(client, sid: str, state: _State, reason: str = "cold start") -> bool:
    """Conversations already waiting when we attached: dispatch each once.

    The socket only reports what happens after we attach, and a live observer
    silences the DOM monitor, so without this a customer waiting at start-up
    is never answered.
    """
    try:
        r = await client.send_raw("Runtime.evaluate", {"expression": dom.LIST_SESSIONS_JS,
                                                       "returnByValue": True}, session_id=sid)
        rows = json.loads((r.get("result") or {}).get("value") or "[]")
    except Exception as exc:
        logger.warning(f"[PDD-WS] {reason} scan failed: {exc}")
        return False
    # A conversation dispatched moments ago is being answered: its sidebar preview
    # can differ from the text the socket gave (a goods card), so skip it by time.
    recent = time.time() - RECENT_DISPATCH_S
    pending = [row for row in rows if row.get("waiting") or row.get("group") == "unTimeout"]
    platform_notice.forget_answered(state, rows, pending)
    waiting = [row for row in pending
               if row["uid"] not in state.held
               and state.last_text.get(row["uid"]) != (row.get("last_message") or "")
               and state.last_dispatch_at.get(row["uid"], 0) < recent]
    state.last_list = {"rows": len(rows), "waiting": len(pending), "dispatched": len(waiting)}
    for row in waiting:
        if row["uid"] in state.held or state.last_dispatch_at.get(row["uid"], 0) >= recent:
            continue                                 # the socket delivered it while we read another row
        if platform_notice.may_be_platform_notice(row.get("last_message")):
            await platform_notice.dispatch_behind_notice(client, sid, state, row)
            continue
        ev = {
            "conversation_id": row["uid"], "customer_name": row.get("name") or "",
            "from_customer": True, "kind": ws_protocol.KIND_TEXT,
            "text": row.get("last_message") or "", "msg_id": f"cold:{row.get('last_message') or ''}",
            "needs_reply": True,
        }
        if ev["text"].strip() == PICTURE_PREVIEW:
            picture = await _open_thread_picture(client, sid, row["uid"])
            if row["uid"] in state.held or state.last_dispatch_at.get(row["uid"], 0) >= recent:
                continue                             # the socket delivered it while we read the page
            ev.update(kind=ws_protocol.KIND_IMAGE, image_url=picture.get("image") or "",
                      msg_id=picture.get("msg_id") or ev["msg_id"])
        state.on_event(ev)
    if waiting:
        logger.info(f"[PDD-WS] {reason}: {len(waiting)} conversation(s) waiting")
    return True


async def _eval(client, sid: str, js: str) -> Any:
    r = await client.send_raw("Runtime.evaluate", {"expression": js, "returnByValue": True}, session_id=sid)
    return (r.get("result") or {}).get("value")


async def _follow_chat_page(client, state: _State, reattach: bool = False) -> bool:
    """Keep reading the store's chat page when it moves to another tab.

    An observer that started on the login page stayed there: the chat page then opened in a
    new tab, was closed as a duplicate, and the observer ended for good with its own tab.
    The page monitor, which cannot tell who wrote a message, then answered our own replies
    all day (2026-12-24). False: the browser cannot be reached any more.
    """
    try:
        infos = (await client.send_raw("Target.getTargets", {})).get("targetInfos") or []
        chat = [str(i.get("targetId")) for i in infos
                if i.get("type") == "page" and dom.is_chat_url(i.get("url") or "")]
        if not chat:
            if not state.no_chat_page:
                logger.warning("[PDD-WS] no 拼多多 chat page is open (signed out?); waiting for one")
            state.no_chat_page = True
            return True
        state.no_chat_page = False
        if state.target_id in chat and not reattach:
            return True
        target_id = state.target_id if state.target_id in chat else chat[0]
        sid = (await client.send_raw("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        await client.send_raw("Network.enable", {}, session_id=sid)
    except Exception as exc:
        logger.warning(f"[PDD-WS] could not look for the chat page: {exc}")
        return False
    _LIVE_BY_TAB.pop((state.cdp_url, state.target_id), None)
    previous = _LIVE_BY_TAB.pop((state.cdp_url, target_id), None)
    if previous is not None and previous is not client:
        await stop_ws_shadow_observer(previous)
    logger.info(f"[PDD-WS] now reading the chat page on tab {target_id[-6:]} (was {state.target_id[-6:]})")
    state.target_id, state.sid = target_id, sid
    _LIVE_BY_TAB[(state.cdp_url, target_id)] = client
    return True


async def _ensure_single_session(client, sid: str, target_id: str, state: _State) -> None:
    """Exactly one PDD chat page, ours, holding the session.

    Every other chat tab in this browser is closed (a second tab logs the account
    in again and kicks ours out); if ours shows "账户在别处登录" it is reloaded, which
    takes the session back -- at most once per RECLAIM_COOLDOWN_S so two owners
    cannot reload each other forever.
    """
    try:
        infos = (await client.send_raw("Target.getTargets", {})).get("targetInfos") or []
    except Exception as exc:
        logger.debug(f"[PDD-WS] tab survey failed: {exc}")
        infos = []
    ours = next((i for i in infos if str(i.get("targetId") or "") == target_id), {})
    if not dom.is_chat_url(ours.get("url") or ""):
        return                       # ours is no chat page: never close the one that is
    for info in infos:
        tid = str(info.get("targetId") or "")
        if info.get("type") == "page" and tid != target_id and dom.is_chat_url(info.get("url") or ""):
            try:
                await client.send_raw("Target.closeTarget", {"targetId": tid})
                logger.warning(f"[PDD-WS] closed extra PDD chat tab ...{tid[-6:]} "
                               f"(one chat session per account; ours is ...{target_id[-6:]})")
            except Exception as exc:
                logger.warning(f"[PDD-WS] could not close extra chat tab ...{tid[-6:]}: {exc}")
    try:
        kicked = dom.is_kicked(await _eval(client, sid, dom.KICKED_JS))
    except Exception:
        return
    if not kicked:
        if state.kicked_since:
            logger.info("[PDD-WS] chat session is ours again")
            _report_status(chat_session="ok")
        state.kicked_since = 0.0
        return
    if not state.kicked_since:
        state.kicked_since = time.time()
        logger.error("[PDD-WS] chat page logged in elsewhere (账户在别处登录): no messages reach "
                     "this store until the session is taken back")
        _report_status(chat_session="logged_in_elsewhere")
    if time.time() - state.last_reclaim_at < RECLAIM_COOLDOWN_S:
        return
    state.last_reclaim_at = time.time()
    logger.warning("[PDD-WS] reloading the chat page to take the session back")
    try:
        await client.send_raw("Page.reload", {"ignoreCache": False}, session_id=sid)
    except Exception as exc:
        logger.warning(f"[PDD-WS] reload failed: {exc}")
        return
    deadline = time.time() + RECLAIM_WAIT_S
    while time.time() < deadline:
        await asyncio.sleep(1.0)
        try:
            rows = json.loads(await _eval(client, sid, dom.LIST_SESSIONS_JS) or "[]")
        except Exception:
            continue
        if rows:
            break


def _report_status(**fields: Any) -> None:
    try:
        from utils import agent_status
        agent_status.report(None, **fields)
    except Exception:
        pass


async def _watch_list(client, sid: str, state: _State, session: Any, target_id: str = "") -> None:
    """Read the conversation list every LIST_CHECK_S, whatever the socket does.

    While the observer is live the page's DOM monitor stands down, so a socket that
    stops carrying pushes left the store blind (2026-10-02 run: attached while the
    page was still loading, never got a frame; a goods card and a follow-up went
    unanswered). A waiting conversation is dispatched from here instead. If the chat page
    moves to another tab, so does the observer; if the browser is gone, the observer stops
    claiming dispatch and the DOM monitor resumes.
    """
    state.target_id, state.sid = target_id, sid
    last_stats = time.time()
    watch_started = time.time()
    zero_frame_warned = False
    while True:
        await asyncio.sleep(LIST_CHECK_S)
        ok = not state.target_id or await _follow_chat_page(client, state)
        if ok and state.no_chat_page:
            continue
        if ok and state.target_id:
            await _ensure_single_session(client, state.sid, state.target_id, state)
        if ok and not await _cold_start(client, state.sid, state, reason="list check"):
            ok = bool(state.target_id) and await _follow_chat_page(client, state, reattach=True)
        if not ok:
            ws_session.set_dispatch_live(False, session)
            logger.warning("[PDD-WS] list check failed; page monitor takes over detection")
            return
        if time.time() - last_stats >= 60:
            last_stats = time.time()
            idle = f"{time.time() - state.last_frame_at:.0f}s" if state.last_frame_at else "never"
            # The backstop's own result rides on this line: it is silent otherwise, so a
            # quiet store read as "nothing re-checks the list" (2026-10-23).
            logger.info(f"[PDD-WS] stats {state.stats} last frame {idle} ago; list check every "
                        f"{LIST_CHECK_S:.0f}s: {state.last_list}")
        # An observer that never gets a frame still claims dispatch, so the page
        # monitor stays paused and its readiness is frozen at "starting" (customer
        # 2026-10-17: observers that replaced a working one sat at frames=0 for 20
        # min while every reply fell back to slow LLM browser runs). Say it once.
        age = time.time() - watch_started
        if not zero_frame_warned and state.stats.get("frames", 0) == 0 and age >= 120:
            zero_frame_warned = True
            logger.warning(
                f"[PDD-WS] observer on tab …{str(state.target_id)[-6:]} has received 0 socket "
                f"frames in {age:.0f}s but still claims dispatch — page monitor stays "
                f"paused (readiness frozen); label={state.label!r}"
            )


# One observer per chat tab: (cdp_url, target_id) -> its client. A monitor restart
# that did not stop the previous observer left two of them on one tab, and every
# customer message was dispatched -- and answered -- twice (customer run 99v,
# 2026-10-05). Starting one now replaces whatever was there.
_LIVE_BY_TAB: dict = {}


async def start_ws_shadow_observer(session: Any, target_id: str, label: str = "",
                                   dispatch_fn: Optional[Callable[[dict], Any]] = None) -> Any:
    """Attach to the chat tab and dispatch from the titan socket. Returns the handle, or None."""
    if not dispatch_enabled() or dispatch_fn is None:
        return None
    cdp_url = getattr(session, "cdp_url", None) or getattr(getattr(session, "browser_profile", None), "cdp_url", None)
    if not cdp_url:
        logger.warning("[PDD-WS] no cdp_url on the session; observer not started")
        return None
    tab_key = (str(cdp_url), str(target_id))
    previous = _LIVE_BY_TAB.pop(tab_key, None)
    if previous is not None:
        logger.info(f"[PDD-WS] replacing the observer already on tab {str(target_id)[-6:]} (one per tab)")
        try:
            await stop_ws_shadow_observer(previous)
        except Exception as exc:
            logger.warning(f"[PDD-WS] stopping the previous observer failed: {exc}")
    try:
        from cdp_use import CDPClient
        from agent.ec_skills.browser_use_extension.site_probe import browser_ws_url
        client = CDPClient(url=browser_ws_url(cdp_url))
        await client.start()
        sid = (await client.send_raw("Target.attachToTarget",
                                     {"targetId": target_id, "flatten": True})).get("sessionId")
        if not sid:
            await client.stop()
            return None
        state = _State(dispatch_fn, label)
        state.cdp_url, state.target_id, state.sid = str(cdp_url), str(target_id), sid
        setattr(client, _HANDLE_ATTR, state)

        def _on_frame(params, session_id=None):
            if session_id != state.sid:
                return
            try:
                state.on_frame((params.get("response") or {}).get("payloadData", ""))
                from agent.ec_skills.browser_use_extension.store_page import note_signed_in
                note_signed_in(cdp_url=cdp_url, proof="拼多多 chat socket")   # once per browser
            except Exception as exc:
                logger.warning(f"[PDD-WS] frame skipped: {exc}")

        client._event_registry.register("Network.webSocketFrameReceived", _on_frame)

        def _on_socket(event: str):
            def handler(params, session_id=None):
                if session_id == state.sid:
                    logger.info(f"[PDD-WS] socket {event}: {str(params.get('url') or params.get('requestId'))[:120]}")
            return handler
        client._event_registry.register("Network.webSocketCreated", _on_socket("opened"))
        client._event_registry.register("Network.webSocketClosed", _on_socket("closed"))
        await client.send_raw("Network.enable", {}, session_id=sid)
        state.shop = session
        ws_session.set_dispatch_live(True, session)
        logger.info(
            f"[PDD-WS] observer live on tab {target_id[-6:]} label={label!r} "
            f"session={id(session):x} replaced_previous={previous is not None}"
        )
        state.rescan = lambda: _cold_start(client, state.sid, state, reason="rescan after undecodable push")
        _LIVE_BY_TAB[tab_key] = client
        await _follow_chat_page(client, state)
        await _ensure_single_session(client, state.sid, state.target_id, state)
        await _cold_start(client, state.sid, state)
        state.watch_task = asyncio.get_running_loop().create_task(
            _watch_list(client, state.sid, state, session, state.target_id))
        return client
    except Exception as exc:
        logger.warning(f"[PDD-WS] observer failed to start: {exc}")
        return None


async def stop_ws_shadow_observer(client: Any) -> None:
    if client is None:
        return
    current = False
    for _key, _live in list(_LIVE_BY_TAB.items()):
        if _live is client:
            _LIVE_BY_TAB.pop(_key, None)
            current = True
    state = getattr(client, _HANDLE_ATTR, None)
    # A replaced observer is no longer its tab's live one: clearing the flag then
    # would switch WS dispatch off under the observer that replaced it.
    if current:
        ws_session.set_dispatch_live(False, getattr(state, "shop", None))
    if state is not None and state.watch_task:
        state.watch_task.cancel()
    if state is not None:
        state.release_now()
    try:
        await client.stop()
    except Exception:
        pass
    if state is not None:
        logger.info(f"[PDD-WS] observer stopped: {state.stats}")
