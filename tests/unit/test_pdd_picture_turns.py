"""A 拼多多 buyer's picture reaches the model, and one that cannot be loaded is
said to be unreadable -- never guessed at. Driven from the socket frame, through
a real local download, the runner's queue and the front desk, to the model's
image part."""

import asyncio
import base64
import io
import ipaddress
import json
import queue
import sys
import time
import types

import aiohttp
import pytest
from aiohttp import web
from PIL import Image

from agent.ec_skills import live_chat_dispatch as lcd
from agent.ec_skills import live_chat_turns as turns
from agent.ec_skills import turn_pictures
from agent.ec_skills.browser_use_extension import event_monitor as em
from agent.ec_skills.browser_use_extension.hooks.external.feige_chat import image_fetch, image_store
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import dom, picture_guard, platform_notice, system_message_filter
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import runner_bridge as rb
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import ws_observer as wo
from agent.ec_skills.browser_use_extension.hooks.external.qianniu_chat import runner_bridge as qianniu_bridge
from agent.ec_skills.browser_node.multimodal import _resolve_attachment_data_uri as _browser_node_resolve
from agent.ec_skills.llm_utils.llm_utils import prep_multi_modal_content
from agent.ec_skills.node_runtime import frontdesk_dispatch as fd
from agent.ec_tasks import resume, runner
from knowledge.ks import agent_bridge, product_images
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


def picture_bytes(kind="PNG", colour=(200, 30, 30), **options):
    out = io.BytesIO()
    Image.new("RGB", (64, 48), colour).save(out, kind, **options)
    return out.getvalue()


@pytest.fixture
async def cdn(monkeypatch):
    """/pic/<n> answers after 50 ms (longer than nothing, shorter than the limit).
    Stands in for a server on the internet: its one address counts as public."""
    is_public = picture_guard.is_public
    monkeypatch.setattr(picture_guard, "is_public", lambda ip: ip == "127.0.0.1" or is_public(ip))

    async def pic(request):
        await asyncio.sleep(0.05)
        colour = (sum(request.match_info["n"].encode()) % 256, 0, 0)
        return web.Response(body=picture_bytes(colour=colour), content_type="image/png")

    async def redirect(request):
        raise web.HTTPFound(request.query["to"])

    async def slow(request):
        await asyncio.sleep(3)

    app = web.Application()
    app.router.add_get("/pic/{n}", pic)
    app.router.add_get("/slow", slow)
    app.router.add_get("/redirect", redirect)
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


# ── the reply must be a picture ──────────────────────────────────────────────

class Server:
    """Answers every request with one body; ``hits`` counts the requests."""

    def __init__(self):
        self.hits, self.body, self.content_type = 0, picture_bytes(), "image/png"

    async def answer(self, request):
        self.hits += 1
        return web.Response(body=self.body, content_type=self.content_type)

    async def start(self, address):
        app = web.Application()
        app.router.add_get("/{path:.*}", self.answer)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, address, 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self


@pytest.fixture
async def local():
    """Something on the merchant's own PC. It would hand out a perfectly good picture."""
    server = await Server().start("127.0.0.2")
    yield server
    await server.runner.cleanup()


@pytest.fixture
async def host(cdn):
    server = await Server().start("127.0.0.1")       # the address the cdn fixture lets through
    yield server
    await server.runner.cleanup()


def names_resolve_to(monkeypatch, *addresses):
    async def resolve(self, host, port=0, family=0):
        return [{"hostname": host, "host": a, "port": port, "family": 2, "proto": 0, "flags": 0} for a in addresses]
    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)


async def dispatched(url):
    state, sent = observer()
    state.on_frame(photo(url))
    await until(lambda: sent)
    [picture] = sent[0]["last_message_attachments"]
    return sent[0], picture


def assert_unreadable(item, picture):
    assert item["last_message"] == item["latest_message"] == wo.PICTURE_UNREADABLE
    assert picture["fetch_error"] and "image_ref" not in picture


NOT_PICTURES = {
    "web page": b"<!DOCTYPE html><html><body>expired</body></html>",
    "json": b'{"error": "expired"}',
    "svg": b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>',
    "png signature only": b"\x89PNG\r\n\x1a\n",
    "page behind a gif signature": b"GIF89a<html><body>expired</body></html>",
    "page behind a jpeg signature": b"\xff\xd8\xff<html><body>expired</body></html>",
    "sound in a riff": b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00",
    "half a jpeg": picture_bytes("JPEG")[:-40],
    "half a png": picture_bytes()[:80],
    "bmp, which the models do not take": picture_bytes("BMP"),
    "tiff, which the models do not take": picture_bytes("TIFF"),
}


@pytest.mark.parametrize("claimed", ["image/jpeg", "text/html"])
@pytest.mark.parametrize("body", NOT_PICTURES.values(), ids=NOT_PICTURES)
async def test_a_reply_that_is_not_a_picture_is_not_loaded_whatever_it_claims(host, body, claimed):
    host.body, host.content_type = body, claimed
    item, picture = await dispatched(f"http://127.0.0.1:{host.port}/x.jpeg")
    assert host.hits == 1
    assert_unreadable(item, picture)
    assert picture["fetch_error"] == "not_a_picture"


async def test_a_small_file_that_unpacks_to_a_huge_picture_is_not_loaded(host, monkeypatch):
    monkeypatch.setattr(picture_guard, "_MAX_DECODED_PIXELS", 64 * 48 - 1)
    assert_unreadable(*await dispatched(f"http://127.0.0.1:{host.port}/x.png"))


@pytest.mark.parametrize("claimed", ["image/heic", "application/octet-stream"])
@pytest.mark.parametrize("kind, options, mime", [
    ("JPEG", {}, "image/jpeg"),
    ("JPEG", {"progressive": True}, "image/jpeg"),
    ("MPO", {"save_all": True, "append_images": [Image.new("RGB", (8, 8))]}, "image/jpeg"),   # phone photo with depth
    ("PNG", {}, "image/png"),
    ("GIF", {}, "image/gif"),
    ("WEBP", {}, "image/webp"),
])
async def test_a_real_picture_loads_labelled_as_what_it_is(host, kind, options, mime, claimed):
    host.body, host.content_type = picture_bytes(kind, **options), claimed
    item, picture = await dispatched(f"http://127.0.0.1:{host.port}/x")
    assert item["last_message"] == "[图片]" and picture["mime_type"] == mime
    label, _, data = image_store.get_data_uri(picture["image_ref"]).partition(",")
    assert label == f"data:{mime};base64"
    assert base64.b64decode(data) == host.body         # the picture itself, not a re-encoded one


# ── the request must not reach the merchant's own PC or network ──────────────

@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.8.8.8", "0.0.0.0", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
    "198.18.0.5", "224.0.0.1", "239.1.1.1", "255.255.255.255", "::", "::1", "::127.0.0.1", "::ffff:127.0.0.1",
    "::ffff:192.168.1.1", "64:ff9b::192.168.1.1", "2002:c0a8:101::", "fe80::1", "fe80::1%3", "fec0::1", "fd00::1",
    "ff02::1", "2130706433", "localhost", ""])
def test_an_address_on_the_pc_or_its_network_is_not_public(address):
    assert not picture_guard.is_public(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "119.29.29.29", "2400:3200::1", "64:ff9b::808:808"])
def test_an_internet_address_is_public(address):
    assert picture_guard.is_public(address)


# 2130706434, 0x7f000002 and 127.2 are all ways to write 127.0.0.2.
@pytest.mark.parametrize("name", ["127.0.0.2", "2130706434", "0x7f000002", "127.2", "[::ffff:127.0.0.2]"])
async def test_a_link_straight_to_the_pc_is_not_requested(local, name):
    assert_unreadable(*await dispatched(f"http://{name}:{local.port}/x.png"))
    assert local.hits == 0


async def test_a_host_name_that_resolves_to_the_pc_is_not_requested(local, monkeypatch):
    names_resolve_to(monkeypatch, "127.0.0.2")
    assert_unreadable(*await dispatched(f"http://pictures.example:{local.port}/x.png"))
    assert local.hits == 0


@pytest.mark.parametrize("name", ["127.0.0.2", "pictures.example"])
async def test_a_redirect_to_the_pc_is_not_followed(cdn, local, monkeypatch, name):
    names_resolve_to(monkeypatch, "127.0.0.2")
    assert_unreadable(*await dispatched(f"{cdn}/redirect?to=http://{name}:{local.port}/x.png"))
    assert local.hits == 0


async def test_a_redirect_to_another_public_address_still_loads(cdn):
    item, picture = await dispatched(f"{cdn}/redirect?to={cdn}/pic/1")
    assert item["last_message"] == "[图片]" and picture["image_ref"]


async def test_a_picture_host_we_have_never_heard_of_still_loads(host, local, monkeypatch):
    # One of its addresses is no use; the public one is.
    names_resolve_to(monkeypatch, "127.0.0.2", "127.0.0.1")
    item, picture = await dispatched(f"http://new-picture-host.example:{host.port}/x.png")
    assert item["last_message"] == "[图片]" and picture["image_ref"]
    assert (host.hits, local.hits) == (1, 0)


@pytest.mark.parametrize("name, loads", [
    ("chat-img.pddugc.com", True),
    ("pictures.example", False),                       # the proxy would resolve it, perhaps to the LAN
    ("pddugc.com.pictures.example", False),
    ("notpddugc.com", False),
    ("127.0.0.2", False),                              # a bare fake address names no host at all
])
async def test_behind_a_fake_ip_proxy_only_pinduoduos_own_hosts_load(local, monkeypatch, name, loads):
    # 127.0.0.2 plays the fake address the proxy listens behind.
    monkeypatch.setattr(picture_guard, "_FAKE_IP", ipaddress.ip_network("127.0.0.2/32"))
    names_resolve_to(monkeypatch, "127.0.0.2")
    item, picture = await dispatched(f"http://{name}:{local.port}/x.png")
    assert local.hits == int(loads)
    if loads:
        assert item["last_message"] == "[图片]" and picture["image_ref"]
    else:
        assert_unreadable(item, picture)


async def test_a_pinduoduo_name_that_resolves_to_the_pc_is_still_refused(local, monkeypatch):
    names_resolve_to(monkeypatch, "127.0.0.2")         # not in the fake range
    assert_unreadable(*await dispatched(f"http://chat-img.pddugc.com:{local.port}/x.png"))
    assert local.hits == 0


async def test_feiges_own_downloads_are_unchanged(local):
    local.body, local.content_type = b"anything", "application/octet-stream"
    [picture] = await image_fetch.fetch_attachments(
        [{"kind": "image", "url": f"http://127.0.0.2:{local.port}/x"}], timeout_s=2)
    assert picture["image_ref"] and picture["mime_type"] == "image/jpeg"


# ── a platform notice in the sidebar ─────────────────────────────────────────

NOTICE = "消费者寻求商品推荐，机器人担心回答不好，已暂停接待，请人工及时跟进"


class Conversations(Page):
    """A page with several conversations; a real click on a row opens it."""

    def __init__(self, rows, threads, showing):
        super().__init__(rows, threads[showing])
        self.threads, self.opened = threads, []

    async def send_raw(self, method, params=None, session_id=None):
        js = (params or {}).get("expression", "")
        for uid in self.threads:
            if js == dom.row_point_js(uid):
                self.thread = self.threads[uid]
                self.opened.append(uid)
                return {"result": {"value": json.dumps({"ok": True, "x": 1, "y": 1})}}
        if js == dom.THREAD_JS or js == dom.LIST_SESSIONS_JS:
            return await super().send_raw(method, {"expression": js}, session_id)
        return {"result": {"value": "{}"}}


def notice_row(text=NOTICE):
    return {"uid": UID, "last_message": text, "waiting": True}


def said(who, content, msg_id):
    return {"msg_id": msg_id, "who": who, "text": content}


@pytest.fixture
def no_wait(monkeypatch):
    async def settle():
        return None
    monkeypatch.setattr(platform_notice, "_settle", settle)


@pytest.mark.parametrize("notice", [
    NOTICE, "消费者情绪激动，请人工客服尽快处理", "消费者发起了退款，请及时处理", "消费者催促您尽快回复", "机器人无法回答该问题，已停止接待"])
async def test_the_buyers_message_behind_a_notice_is_dispatched_not_the_notice(notice):
    state, sent = observer()
    page = Page([notice_row(notice)], {"uid": UID, "messages": [
        said("customer", "在吗", "m1"), said("agent", "在的", "m2"),
        said("customer", "有大码吗", "m3"), said("system", notice, "m4"), said("customer", notice, "m5")]})
    await wo._cold_start(page, "s", state)
    state.last_dispatch_at.clear()                          # long ago
    await wo._cold_start(page, "s", state)
    state.on_frame(text("有大码吗", "m3"))                   # and the socket's copy of it
    assert [(i["last_message"], i["msg_id"]) for i in sent] == [("有大码吗", "m3")]


async def test_a_question_the_socket_already_gave_is_not_asked_again_behind_a_notice():
    state, sent = observer()
    state.on_frame(text("有大码吗", "m3"))
    state.last_dispatch_at[UID] = 0.0
    page = Page([notice_row()], {"uid": UID, "messages": [said("customer", "有大码吗", "m3"),
                                                         said("system", NOTICE, "m4")]})
    await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == ["有大码吗"]


async def test_another_conversation_is_opened_to_read_it_but_never_during_a_reply(no_wait):
    state, sent = observer()
    page = Conversations([notice_row()], {
        UID: {"uid": UID, "messages": [said("customer", "有大码吗", "m3")]},
        OTHER["uid"]: {"uid": OTHER["uid"], "messages": [said("customer", "别人的话", "x1")]}}, OTHER["uid"])
    lock = platform_notice.get_lock()
    assert lock.try_acquire(OTHER["uid"], None)
    try:
        await wo._cold_start(page, "s", state)
        assert page.opened == [] and sent == []
    finally:
        lock.release(OTHER["uid"], None)
    await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == ["有大码吗"]
    assert not lock.holder(None)


async def test_a_buyer_whose_words_cannot_be_read_is_asked_once(no_wait):
    state, sent = observer()
    page = Page([notice_row()], {"uid": OTHER["uid"], "messages": [said("customer", "别人的话", "x1")]})
    for _ in range(6):
        await wo._cold_start(page, "s", state)
        state.last_dispatch_at.pop(UID, None)
    assert [i["last_message"] for i in sent] == [platform_notice.UNREAD_MESSAGE]


def two_conversations(**row):
    return Conversations([{**notice_row(), **row}], {
        UID: {"uid": UID, "messages": [said("customer", "有大码吗", "m3")]},
        OTHER["uid"]: {"uid": OTHER["uid"], "messages": [said("customer", "别人的话", "x1")]}}, OTHER["uid"])


async def test_a_reply_to_the_same_buyer_cannot_share_the_lock_of_a_notice_read(monkeypatch):
    # The lock is re-entrant per key: a reply holding it under the same key would
    # have been left unprotected when the read released it, and gone to whoever is
    # opened next.
    state, sent = observer()
    lock, tried = platform_notice.get_lock(), []

    async def a_reply_starts():
        tried.append(lock.try_acquire(UID, None))
    monkeypatch.setattr(platform_notice, "_settle", a_reply_starts)
    try:
        await wo._cold_start(two_conversations(), "s", state)
        assert tried == [False] and [i["last_message"] for i in sent] == ["有大码吗"]
        assert not lock.holder(None)
    finally:
        lock.release("", None)


async def test_a_reply_being_typed_to_the_same_buyer_keeps_its_lock(no_wait):
    state, sent = observer()
    lock, page = platform_notice.get_lock(), two_conversations()
    assert lock.try_acquire(UID, None)
    try:
        await wo._cold_start(page, "s", state)
        assert (page.opened, sent, lock.holder(None)) == ([], [], UID)
    finally:
        lock.release(UID, None)


async def test_a_page_that_hangs_gives_the_lock_back(no_wait, monkeypatch):
    async def hangs(*a, **k):
        await asyncio.sleep(30)
    monkeypatch.setattr(dom, "open_conversation", hangs)
    monkeypatch.setattr(platform_notice, "_READ_LIMIT_S", 0.05)
    state, sent = observer()
    await wo._cold_start(two_conversations(), "s", state)
    assert sent == [] and not platform_notice.get_lock().holder(None)


async def test_a_missed_message_is_still_read_after_the_page_was_busy(no_wait):
    state, sent = observer()
    state.last_dispatch_at[UID] = time.time() - 3600
    lock, page = platform_notice.get_lock(), two_conversations()
    assert lock.try_acquire(OTHER["uid"], None)
    try:
        for _ in range(5):
            await wo._cold_start(page, "s", state)
    finally:
        lock.release(OTHER["uid"], None)
    assert sent == []
    await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == ["有大码吗"]


@pytest.mark.parametrize("dispatched_s_ago, replied, asked", [
    (3600, False, True), (90, True, True), (90, False, False)])
async def test_an_unreadable_buyer_is_asked_unless_their_message_is_being_answered(
        no_wait, monkeypatch, dispatched_s_ago, replied, asked):
    state, sent = observer()
    at = state.last_dispatch_at[UID] = time.time() - dispatched_s_ago
    monkeypatch.setattr(wo, "_ECHOES", {UID: [("在的", at + 5 if replied else at - 5)]})
    page = Page([notice_row()], {"uid": OTHER["uid"], "messages": []})
    for _ in range(5):
        await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == [platform_notice.UNREAD_MESSAGE] * asked
    if not asked:                                           # not given up on either
        page.thread = {"uid": UID, "messages": [said("customer", "有大码吗", "m3")]}
        await wo._cold_start(page, "s", state)
        assert [i["last_message"] for i in sent] == ["有大码吗"]


async def test_the_same_notice_after_an_answer_stands_for_a_new_message():
    state, sent = observer()
    page = Page([notice_row()], {"uid": UID, "messages": [said("customer", "有大码吗", "m3")]})
    await wo._cold_start(page, "s", state)
    page.rows = [{"uid": UID, "last_message": "有的"}]       # answered
    await wo._cold_start(page, "s", state)
    state.last_dispatch_at[UID] = 0.0
    page.rows = [notice_row()]
    page.thread["messages"] += [said("agent", "有的", "m4"), said("customer", "多少钱", "m5")]
    await wo._cold_start(page, "s", state)
    assert [i["last_message"] for i in sent] == ["有大码吗", "多少钱"]


async def test_words_with_an_emoji_behind_a_notice_stay_words(cdn):
    state, sent = observer()
    page = Page([notice_row()], {"uid": UID, "messages": [
        {**said("customer", "有大码吗", "m3"), "image": cdn + "/pic/emoji"},
        {**said("customer", "", "m4"), "image": cdn + "/pic/1"}]})
    await wo._cold_start(page, "s", state)
    await until(lambda: len(sent) == 2)
    assert [i["last_message"] for i in sent] == ["有大码吗", "[图片]"]
    assert "last_message_attachments" not in sent[0] and sent[1]["last_message_attachments"][0]["image_ref"]


async def test_a_row_the_socket_answered_for_while_another_was_read_is_skipped(monkeypatch):
    state, sent = observer()

    async def socket_delivers():
        state.on_frame(text("还有货吗", "b1", buyer=OTHER))
    monkeypatch.setattr(platform_notice, "_settle", socket_delivers)
    page = two_conversations()
    page.rows.append({"uid": OTHER["uid"], "last_message": "还有货吗", "waiting": True})
    await wo._cold_start(page, "s", state)
    assert [(i["customer_id"], i["last_message"]) for i in sent] == [(OTHER["uid"], "还有货吗"), (UID, "有大码吗")]


@pytest.mark.parametrize("words", ["机器人无法识别该消息，请人工接待", "机器人根本不能解决问题，我要人工处理"])
async def test_words_that_may_be_a_notice_are_looked_up_in_the_conversation(words):
    for who, expected in (("system", "有大码吗"), ("customer", words)):
        state, sent = observer()
        page = Page([notice_row(words)], {"uid": UID, "messages": [
            said("customer", "有大码吗", "m3"), said(who, words, "m4")]})
        await wo._cold_start(page, "s", state)
        assert [i["last_message"] for i in sent][-1] == expected


def test_the_same_words_typed_by_a_buyer_reach_the_agent_from_the_socket():
    state, sent = observer()
    state.on_frame(text(NOTICE, "m1"))
    assert [i["last_message"] for i in sent] == [NOTICE]
    assert system_message_filter.first_system_row_match(sent[0]) is None
    assert system_message_filter.first_system_row_match({"last_message": NOTICE}) == "platform_notice"


@pytest.mark.parametrize("words", ["机器人别回了，请人工处理一下", "请人工尽快回复我", "是人工还是机器人", "消费者权益你们懂吗", "消费者协会见，请尽快处理",
                                   "有大码吗", ""])
def test_a_buyers_own_words_are_not_a_notice(words):
    assert not platform_notice.is_platform_notice(words)


# ── the messages after a picture ─────────────────────────────────────────────

@pytest.fixture
def desk(monkeypatch):
    turn_pictures._shown.clear()
    turn_pictures._recent.clear()
    yield FrontDesk(monkeypatch)
    turn_pictures._shown.clear()
    turn_pictures._recent.clear()


async def after_a_picture(desk, cdn, *frames, before=lambda: None):
    """The payloads of a turn with a picture, answered, and of the turns after it."""
    state, waiting = queued_observer()
    state.on_frame(photo(cdn + "/pic/1", "p1"))
    await until(lambda: state.stats["dispatched"] == 1)
    [item] = waiting.items()
    await desk.take(item)
    assert len(model_pictures(desk.payloads[0])) == 1        # the model step remembers it too
    turns.note_delivered([UID], "p1", "[图片]")
    before()
    for frame in frames:
        done = state.stats["dispatched"]
        state.on_frame(frame)
        await until(lambda: state.stats["dispatched"] > done)
        for item in waiting.items():
            await desk.take(item)
    return desk.payloads


def described(monkeypatch, words="蓝色条纹男士衬衫"):
    asked = []
    monkeypatch.setattr(product_images, "describe_bytes", lambda data, ask=None: asked.append(data) or words)
    return asked


def qa_state(payload):
    return {"input": json.dumps(payload, ensure_ascii=False), "attributes": {}}


async def test_a_follow_up_is_searched_and_answered_with_the_earlier_picture(cdn, desk, monkeypatch):
    asked = described(monkeypatch)
    first, follow_up = await after_a_picture(desk, cdn, text("给我父亲", "t1"))
    assert first["earlier_picture"] == {} and "latest_message_attachments" not in follow_up
    state = qa_state(follow_up)
    assert model_pictures(follow_up) == model_pictures(first)      # the model sees it again
    assert agent_bridge.scope_from_state(state)["image_desc"] == "蓝色条纹男士衬衫"
    assert "蓝色条纹男士衬衫" in agent_bridge.earlier_picture_note(state)
    assert len(asked) == 1                                  # looked at once in a turn
    said_, uri = agent_bridge._unwrap_turn_query(state["input"])
    assert said_ == "给我父亲" and uri.startswith("data:image/")


def card(goods_id="77"):
    return chat({"from": BUYER, "to": SHOP, "type": 0, "content": "https://x/goods", "msg_id": "g1",
                 "template_name": "user_goods_card",
                 "info": {"goods_info": {"goods_id": goods_id, "goods_name": "睡衣", "total_amount": 5990}}})


def assert_no_earlier_picture(payload, monkeypatch):
    described(monkeypatch)
    assert payload["earlier_picture"] == {}
    assert "image_desc" not in agent_bridge.scope_from_state(qa_state(payload))
    assert agent_bridge.earlier_picture_note(qa_state(payload)) == ""
    assert agent_bridge._unwrap_turn_query(json.dumps(payload))[1] == ""
    without = {k: v for k, v in payload.items() if k != "earlier_picture"}     # a query the model rewrote
    assert agent_bridge._unwrap_turn_query(json.dumps(without))[1] == ""


async def test_a_product_card_ends_the_pictures_topic(cdn, desk, monkeypatch):
    payloads = await after_a_picture(desk, cdn, card(), text("这个有大码吗", "t2"))
    for payload in payloads[1:]:
        assert_no_earlier_picture(payload, monkeypatch)


async def test_a_new_picture_replaces_the_old_one_even_when_it_cannot_be_loaded(cdn, desk, monkeypatch):
    payloads = await after_a_picture(desk, cdn, photo(cdn + "/nothing", "p2"), text("这个呢", "t2"))
    assert "无法加载" in payloads[1]["latest_message"]
    assert payloads[1]["earlier_picture"] == {}
    assert payloads[-1]["earlier_picture"] == {}


async def test_the_picture_is_forgotten_after_a_few_minutes(cdn, desk, monkeypatch):
    now = turn_pictures.time.time
    later = types.SimpleNamespace(time=lambda: now() + turn_pictures.FOLLOW_UP_S + 1)
    payloads = await after_a_picture(desk, cdn, text("什么时候发货", "t1"),
                                     before=lambda: monkeypatch.setattr(turn_pictures, "time", later))
    assert_no_earlier_picture(payloads[-1], monkeypatch)


async def test_another_buyer_never_gets_the_picture(cdn, desk, monkeypatch):
    payloads = await after_a_picture(desk, cdn, text("给我父亲", "t1", buyer=OTHER))
    assert payloads[-1]["customer_id"] == OTHER["uid"]
    assert_no_earlier_picture(payloads[-1], monkeypatch)


async def test_a_site_that_does_not_follow_up_on_pictures_is_unchanged(cdn, desk, monkeypatch):
    monkeypatch.setattr(rb.PddRunnerBridge, "follows_up_on_pictures", False)
    payloads = await after_a_picture(desk, cdn, text("给我父亲", "t1"))
    assert all("earlier_picture" not in p for p in payloads)
