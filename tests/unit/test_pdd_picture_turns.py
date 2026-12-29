"""A 拼多多 buyer's picture reaches the model, and one that cannot be loaded is
said to be unreadable -- never guessed at. Driven from the socket frame, through
a real local download, the runner's queue and the front desk, to the model's
image part."""

import asyncio
import json
import queue
import sys
import types

import pytest
from aiohttp import web

from agent.ec_skills import live_chat_dispatch as lcd
from agent.ec_skills import live_chat_turns as turns
from agent.ec_skills.browser_use_extension import event_monitor as em
from agent.ec_skills.browser_use_extension.hooks.external.feige_chat import image_store
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import dom
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import runner_bridge as rb
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import ws_observer as wo
from agent.ec_skills.browser_use_extension.hooks.external.qianniu_chat import runner_bridge as qianniu_bridge
from agent.ec_skills.browser_node.multimodal import _resolve_attachment_data_uri as _browser_node_resolve
from agent.ec_skills.llm_utils.llm_utils import prep_multi_modal_content
from agent.ec_skills.node_runtime import frontdesk_dispatch as fd
from agent.ec_tasks import resume, runner
from tests.test_pdd_ws_protocol import BUYER, SHOP, chat

UID = BUYER["uid"]
OTHER = {"role": "user", "uid": "1000000000002"}


@pytest.fixture(autouse=True)
def pdd_site(monkeypatch):
    saved = dict(lcd._BRIDGES)
    lcd._BRIDGES.clear()
    lcd.register_runner_bridge(rb.get_bridge(), "pdd_chat")
    image_store.clear_for_tests()
    turns.reset()
    monkeypatch.setattr(wo, "PICTURE_TIMEOUT_S", 0.5)
    yield
    lcd._BRIDGES.clear()
    lcd._BRIDGES.update(saved)


@pytest.fixture
async def cdn():
    """/pic/<n> answers after 50 ms (longer than nothing, shorter than the limit)."""
    async def pic(request):
        await asyncio.sleep(0.05)
        return web.Response(body=b"\x89PNG\r\n\x1a\n" + request.match_info["n"].encode(), content_type="image/png")

    async def slow(request):
        await asyncio.sleep(3)

    app = web.Application()
    app.router.add_get("/pic/{n}", pic)
    app.router.add_get("/slow", slow)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]
    await runner.cleanup()


def photo(url, msg_id="p1", buyer=BUYER):
    return chat({"from": buyer, "to": SHOP, "type": 1, "content": url, "msg_id": msg_id, "info": {"image_url": url}})


def text(content, msg_id="t1", buyer=BUYER):
    return chat({"from": buyer, "to": SHOP, "type": 0, "content": content, "msg_id": msg_id})


def observer():
    sent = []
    # The platform JSON-encodes each item into the browser event.
    return wo._State(lambda item: sent.append(json.loads(json.dumps(item))), "x"), sent


async def until(cond, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


class RunnerQueue:
    """The front-desk task's queue, filled by the runner's own enqueue step. The
    task is busy: nothing is taken off until ``items`` is called."""

    def __init__(self):
        self.runner = runner.TaskRunner.__new__(runner.TaskRunner)
        self.runner.agent = types.SimpleNamespace(card=types.SimpleNamespace(name="front", id="front"))
        self.task = types.SimpleNamespace(name="front desk", id="t", queue=queue.Queue(), status=None)
        self.runner._resolve_event_routing = lambda *a: (self.task, None)
        self.runner._ensure_task_execution_alive = lambda *a: None

    def put(self, item, detection="ws_frontier"):
        # The event event_monitor's _ws_dispatch_fn builds around an item.
        params = {"body": json.dumps({"items": [item], "key_field": "identity_key"}), "detection": detection}
        self.runner.sync_task_wait_in_line("browser_event", {
            "type": "browser_event", "sub_type": "new_message", "params": params,
            "event": em._build_normalized_browser_event(
                monitor_id="m", label="new_message", source_type=detection, params_obj=params),
        }, source="event_monitor")

    def items(self):
        """What the front desk is handed, event by event."""
        out = []
        while not self.task.queue.empty():
            event = runner._priority_dequeue(self.task.queue, timeout=0.1)
            state = {"browser_event": {"body": resume._parse_browser_event_body(event)}}
            out += fd._extract_actionable_items(fd._ws_event_items(state), CONFIG)
        return out


def queued_observer():
    waiting = RunnerQueue()
    return wo._State(waiting.put, "x"), waiting


# As the bundle's README tells a front-desk skill to configure it.
CONFIG = fd.DispatchConfig(site_plugin="pdd_chat", assignment_extra_fields=[
    "latest_message_msg_id", "last_message_attachments", "customer_display_name", "product_context", "message_kind"])


class FrontDesk:
    """The real per-item dispatch, with the hand-off to the Q&A agent recorded."""

    def __init__(self, monkeypatch):
        self.payloads, self.inflight, self.state = [], set(), {}

        def send_chat(mainwin, payload):
            self.payloads.append(json.loads(payload["message"]))
            return {"success": True, "message_id": "x"}
        monkeypatch.setitem(sys.modules, "agent.mcp.server.chat_utils.chat_tools",
                            types.SimpleNamespace(send_chat=send_chat))

        async def tab(*a, **k):
            return "TAB"
        monkeypatch.setattr(fd, "_tab_for_item", tab)
        self.ctx = types.SimpleNamespace(
            state={}, mainwin=None, inflight_ttl_s=30.0,
            normalize_dispatch_identity_key=str, normalize_reply_text=lambda t: "".join(t.split()),
            is_dispatch_inflight=lambda k: 1.0 if k in self.inflight else 0.0,
            mark_dispatch_inflight=self.inflight.add, clear_dispatch_inflight=self.inflight.discard,
            auto_dispatch_last_agent_reply={}, customer_last_dispatched_msg_id={}, typing_holder_getter=None)

    async def take(self, item):
        return await fd._dispatch_one_item(
            item, session=None, ctx=self.ctx, cfg=CONFIG,
            dispatch_state=self.state, enrich_fn=None, sender_agent_id="front", service_agent_ids=["qa-agent"])


def model_pictures(payload):
    content = prep_multi_modal_content({"input": json.dumps(payload, ensure_ascii=False)}) or []
    return [p["image_url"]["url"] for p in content if p["type"] == "image_url"]


async def test_a_buyer_picture_becomes_an_image_part_for_the_model(cdn, monkeypatch):
    state, sent = observer()
    state.on_frame(photo(cdn + "/pic/1"))
    await until(lambda: sent)
    assert sent[0]["last_message"] == "[图片]"
    assert "base64" not in json.dumps(sent)            # events carry a reference, not the picture
    desk = FrontDesk(monkeypatch)
    await desk.take(sent[0])
    [uri] = model_pictures(desk.payloads[0])
    assert uri.startswith("data:image/png;base64,")


@pytest.mark.parametrize("sites", ["qianniu_chat,pdd_chat", "pdd_chat,qianniu_chat", "other_chat,pdd_chat", ""])
async def test_the_picture_resolves_whichever_site_is_listed_first(cdn, monkeypatch, sites):
    # The answering step has no active site; 千牛's bridge has no image store.
    monkeypatch.setenv("ECAN_LIVE_CHAT_SITE", sites)
    lcd.register_runner_bridge(qianniu_bridge.get_bridge(), "qianniu_chat")
    state, sent = observer()
    state.on_frame(photo(cdn + "/pic/1"))
    await until(lambda: sent)
    desk = FrontDesk(monkeypatch)
    token = lcd.set_active_site("pdd_chat")                # the front desk's node has one
    try:
        await desk.take(sent[0])
    finally:
        lcd.reset_active_site(token)
    [uri] = model_pictures(desk.payloads[0])
    assert uri.startswith("data:image/png;base64,")
    [ref] = desk.payloads[0]["latest_message_attachments"]
    assert _browser_node_resolve(ref) == uri


@pytest.mark.parametrize("path", ["/missing", "/slow"])
async def test_a_picture_that_does_not_load_is_said_to_be_unreadable(cdn, path):
    state, sent = observer()
    state.on_frame(photo(cdn + path))
    await until(lambda: sent)
    assert sent[0]["last_message"] == sent[0]["latest_message"] == wo.PICTURE_UNREADABLE
    assert sent[0]["last_message_attachments"][0]["fetch_error"] in ("http_404", "timeout")
    assert state.held == {}


async def test_a_buyers_messages_stay_in_order_and_do_not_hold_up_another_buyer(cdn):
    state, sent = observer()
    state.on_frame(photo(cdn + "/pic/1"))
    state.on_frame(text("这个有吗"))
    state.on_frame(text("在吗", "t2", OTHER))
    assert [i["last_message"] for i in sent] == ["在吗"]     # at once; the frame handler did not wait
    await until(lambda: len(sent) == 3)
    assert [i["last_message"] for i in sent[1:]] == ["[图片]", "这个有吗"]
    state.on_frame(text("还在吗", "t3"))
    assert sent[-1]["last_message"] == "还在吗"               # nothing held any more: no detour


async def test_stopping_the_observer_dispatches_what_it_still_holds(cdn):
    state, sent = observer()
    state.on_frame(photo(cdn + "/slow"))
    state.on_frame(text("这个有吗"))
    await asyncio.sleep(0.05)

    async def stop():
        pass
    client = types.SimpleNamespace(stop=stop)
    setattr(client, wo._HANDLE_ATTR, state)
    await wo.stop_ws_shadow_observer(client)
    assert [i["last_message"] for i in sent] == [wo.PICTURE_UNREADABLE, "这个有吗"]
    await asyncio.sleep(0.6)
    assert len(sent) == 2                                   # the late download sends nothing again


async def test_messages_released_together_all_survive_the_runner_queue(cdn):
    state, waiting = queued_observer()
    state.on_frame(photo(cdn + "/pic/1", "p1"))
    state.on_frame(photo(cdn + "/pic/2", "p2"))
    state.on_frame(text("这个有吗", "t1"))
    state.on_frame(text("要两件", "t2"))
    state.on_frame(photo(cdn + "/pic/3", "p3", OTHER))
    await until(lambda: state.stats["dispatched"] == 5)
    items = waiting.items()
    assert [i["latest_message_msg_id"] for i in items if i["customer_id"] == UID] == ["p1", "p2", "t1", "t2"]
    assert [i["latest_message_msg_id"] for i in items if i["customer_id"] == OTHER["uid"]] == ["p3"]


async def test_stopping_loses_no_buyer_in_the_runner_queue(cdn):
    state, waiting = queued_observer()
    state.on_frame(photo(cdn + "/slow", "p1"))
    state.on_frame(text("这个有吗", "t1"))
    state.on_frame(photo(cdn + "/slow", "p2", OTHER))
    state.release_now()
    assert [i["latest_message_msg_id"] for i in waiting.items()] == ["p1", "t1", "p2"]


@pytest.mark.parametrize("words_promoted", ["x", json.dumps({"customer_name": "b", "response_text": "r"})])
def test_a_promoted_chat_message_does_not_reorder_a_buyers_messages(words_promoted):
    waiting = RunnerQueue()
    q = waiting.task.queue
    for n, words in enumerate(["要两件", "不要了"]):
        waiting.put({"customer_id": UID, "last_message": words, "latest_message_msg_id": f"t{n}", "single_message": True})
    chat_message = {"human_text": words_promoted}
    runner._tag_queue_event_type(chat_message, "chat_message")
    q.put(chat_message)
    assert runner._priority_dequeue(q, timeout=0.1) is chat_message
    assert [i["last_message"] for i in waiting.items()] == ["要两件", "不要了"]


def test_a_page_snapshot_still_replaces_an_older_one_in_the_queue():
    waiting = RunnerQueue()
    message = {"customer_id": UID, "last_message": "在吗", "latest_message_msg_id": "t1", "single_message": True}
    waiting.put({"customer_id": UID, "last_message": "old"}, "dom")
    waiting.put(message)
    waiting.put({"customer_id": UID, "last_message": "older"}, "dom")
    waiting.put({"customer_id": UID, "last_message": "newest"}, "dom")
    assert [i["last_message"] for i in waiting.items()] == ["在吗", "newest"]


async def test_a_photo_then_a_question_is_one_turn_that_still_has_the_photo(cdn, monkeypatch):
    state, waiting = queued_observer()
    state.on_frame(photo(cdn + "/pic/1"))
    state.on_frame(text("这个有吗"))
    await until(lambda: state.stats["dispatched"] == 2)
    desk = FrontDesk(monkeypatch)
    for item in waiting.items():
        await desk.take(item)
    merged = desk.payloads[-1]
    assert merged["latest_message"] == "[图片]\n这个有吗"
    assert len(model_pictures(merged)) == 1
    assert turns.skip_reason([UID], "p1") == "superseded_by_newer_turn"


async def test_a_second_photo_while_the_first_is_being_answered_is_not_skipped(cdn, monkeypatch):
    state, waiting = queued_observer()
    state.on_frame(photo(cdn + "/pic/1", "p1"))
    state.on_frame(photo(cdn + "/pic/2", "p2"))
    await until(lambda: state.stats["dispatched"] == 2)
    items = waiting.items()
    desk = FrontDesk(monkeypatch)
    for item in items:
        await desk.take(dict(item))
    assert len(set(model_pictures(desk.payloads[-1]))) == 2
    handed_over = len(desk.payloads)
    await desk.take(items[1])                               # the same photo again is still one turn
    assert len(desk.payloads) == handed_over == 2


class Page:
    def __init__(self, rows, thread):
        self.rows, self.thread = rows, thread

    async def send_raw(self, method, params=None, session_id=None):
        value = self.thread if params["expression"] == dom.THREAD_JS else self.rows
        return {"result": {"value": json.dumps(value)}}


ROW = {"uid": UID, "last_message": "[图片]", "waiting": True}


async def test_the_list_check_reads_the_picture_from_the_open_thread(cdn):
    state, sent = observer()
    page = Page([ROW], {"uid": UID, "messages": [
        {"msg_id": "p0", "who": "customer", "image": cdn + "/pic/old"},
        {"msg_id": "p1", "who": "customer", "image": cdn + "/pic/1"}]})
    await wo._cold_start(page, "s", state)
    await wo._cold_start(page, "s", state)                  # a check during the download
    state.on_frame(photo(cdn + "/pic/1", "p1"))             # and the socket's copy of it
    await until(lambda: sent)
    await asyncio.sleep(0.1)
    [item] = sent
    assert item["last_message_attachments"][0]["image_ref"]
    assert item["last_message_attachments"][0]["url"].endswith("/pic/1")


async def test_the_list_check_says_so_when_another_conversation_is_open(cdn):
    state, sent = observer()
    page = Page([ROW], {"uid": OTHER["uid"], "messages": [
        {"msg_id": "p9", "who": "customer", "image": cdn + "/pic/9"}]})
    await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == [wo.PICTURE_UNREADABLE]
    assert "last_message_attachments" not in sent[0]        # never another buyer's picture
