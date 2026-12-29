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
import types

import aiohttp
import pytest
from aiohttp import web
from PIL import Image

from agent.ec_skills import live_chat_dispatch as lcd
from agent.ec_skills import live_chat_turns as turns
from agent.ec_skills.browser_use_extension import event_monitor as em
from agent.ec_skills.browser_use_extension.hooks.external.feige_chat import image_fetch, image_store
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import dom, picture_guard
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
