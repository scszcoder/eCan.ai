"""The event monitor on browser-use 0.x's session and on eCan's own StoreBrowser: same page, same events
(docs/OWN_BROWSER_SESSION_PLAN.md, step 2). And 拼多多's page monitor when its websocket observer is not
running: on KEN 2026-12-24 it took our own replies for customer messages."""
import asyncio
import http.server
import json
import subprocess
import threading
import time

import pytest

from agent.ec_skills.browser_use_extension import event_monitor as em
from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import dom, runner_bridge, ws_observer
from agent.ec_skills.store_browser import StoreBrowser


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"kind":"order","id":"A-1001"}' if self.path == "/api" else b"<title>shop</title><div id=list></div>"
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if self.path == "/api" else "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{s.server_port}"
    s.shutdown()


@pytest.fixture
async def address(tmp_path, site):
    try:
        exe = fp.resolve_browser_path({})
    except Exception as e:
        pytest.skip(f"no Chromium here: {e}")
    port = fp._free_port()
    proc = subprocess.Popen([exe, f"--user-data-dir={tmp_path}", "--headless=new", f"--remote-debugging-port={port}",
                             "--no-first-run", f"http://{site}/shop"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        await until(lambda: fp._cdp_version(port), 30)
        yield f"http://127.0.0.1:{port}"
    finally:
        fp._browser_close(f"http://127.0.0.1:{port}")
        proc.wait(15)


@pytest.fixture(params=["browser-use 0.x", "StoreBrowser"])
async def session(request, address, site):
    if request.param == "StoreBrowser":
        s = StoreBrowser(address)
        stop = s.close
    else:
        from browser_use import BrowserSession
        s = BrowserSession(cdp_url=address, keep_alive=True)
        stop = s.stop
    await s.start()
    await until(lambda: any(site in t.url for t in s.session_manager.get_all_targets().values()))
    await loaded(s)
    yield s
    await stop()


@pytest.fixture
def events(monkeypatch):
    got = []
    monkeypatch.setattr(em, "_dispatch_to_runners", lambda label, event, **k: got.append(event))
    monkeypatch.setattr(em, "_live_chat_bridge", lambda: None)
    return got


async def until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while not (got := check()):
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)
    return got


async def js(session, expression):
    tab = await session.get_or_create_cdp_session(focus=False)
    await tab.cdp_client.send.Runtime.evaluate(params={"expression": expression}, session_id=tab.session_id)


async def loaded(session):
    deadline = time.monotonic() + 10
    while True:
        tab = await session.get_or_create_cdp_session(focus=False)
        r = await tab.cdp_client.send.Runtime.evaluate(
            params={"expression": "document.readyState === 'complete' && !!document.getElementById('list')"},
            session_id=tab.session_id)
        if r["result"].get("value"):
            return
        assert time.monotonic() < deadline, "the page did not load"
        await asyncio.sleep(0.05)


async def show(session, *rows):
    html = "".join(f"<p class=row><b>{name}</b><i>{text}</i></p>" for name, text in rows)
    await js(session, f"document.getElementById('list').innerHTML = `{html}`")


def rows_config(site, emit_on):
    return em.EventMonitorConfig(id="m", label="rows", source_type="dom_mutation", dom_check_interval_ms=100,
                                 cdp_filter_expr=json.dumps({
        "page_url_patterns": [site], "roots": ["#list"], "item_selector": ".row", "key_field": "name", "emit_on": emit_on,
        "identity": {"key_fields": ["name", "text"]},
        "fields": {"name": {"selector": "b"}, "text": {"selector": "i"}}}))


def seen(events):
    out = []
    for e in events:
        body = json.loads(e["params"]["body"])
        out.append(([i["name"] + ":" + i["text"] for i in body["added"]], body["removed_keys"], bool(body["reordered_keys"])))
    return out


async def test_rows_added_changed_and_removed(session, site, events):
    tabs = len(session.session_manager.get_all_targets())
    monitors = await em.start_monitors(session, [rows_config(site, "changed")])
    try:
        for rows in ([("An", "hi")], [("Bo", "hello"), ("An", "hi")], [("Bo", "hello"), ("An", "price?")], [("An", "price?")]):
            n = len(events)
            await show(session, *rows)
            await until(lambda: len(events) > n)
        await asyncio.sleep(0.5)
        assert seen(events) == [(["An:hi"], [], False), (["Bo:hello"], [], True),
                                (["An:price?"], ["An|hi"], True), ([], ["Bo|hello"], True)]
        assert len(session.session_manager.get_all_targets()) == tabs, "the monitor opened a tab"
    finally:
        await em.stop_monitors(monitors, session)


async def test_rows_reordered(session, site, events):
    await show(session, ("An", "hi"), ("Bo", "hello"))
    monitors = await em.start_monitors(session, [rows_config(site, "added_or_reordered")])
    try:
        await until(lambda: len(events) == 1)
        await show(session, ("Bo", "hello"), ("An", "hi"))
        await until(lambda: len(events) == 2)
        await asyncio.sleep(0.5)
        assert seen(events) == [(["An:hi", "Bo:hello"], [], False), ([], [], True)]
    finally:
        await em.stop_monitors(monitors, session)


async def test_a_response_the_page_fetched(session, site, events):
    cfg = em.EventMonitorConfig(id="h", label="orders", url_patterns=["/api"], content_filters=["order"])
    monitors = await em.start_monitors(session, [cfg])
    try:
        await js(session, "fetch('/api').then(r => r.text())")
        await until(lambda: events)
        assert [(e["sub_type"], "A-1001" in json.dumps(e)) for e in events] == [("orders", True)]
    finally:
        await em.stop_monitors(monitors, session)


async def test_monitor_goes_on_after_a_lost_connection(address, site, events):
    s = StoreBrowser(address)
    await s.start()
    await loaded(s)
    monitors = await em.start_monitors(s, [rows_config(site, "added")])
    try:
        await show(s, ("An", "hi"))
        await until(lambda: len(events) == 1)
        old = s.cdp_client
        await old.ws.close()
        await until(lambda: s.cdp_client not in (None, old))
        await show(s, ("An", "hi"), ("Bo", "hello"))
        await until(lambda: len(events) == 2)
        assert seen(events)[1][0] == ["Bo:hello"], "An must not be reported twice"
    finally:
        await em.stop_monitors(monitors, s)
        await s.close()


# -- 拼多多 without its websocket observer; rows and settings as on KEN --

def pdd_row(uid, text, group, timer=""):
    return (f'<div class="chat-item-box" data-random="{uid}-0-{group}"><span class="nickname-span">x***</span>'
            f'<span class="chat-message-content">{text}</span><span class="chat-unreply-over-time">{timer}</span></div>')


PDD = {"roots": [".chat-list-box"], "item_selector": ".chat-item-box[data-random]", "key_field": "customer_name",
       "emit_on": "added", "identity": {"key_fields": ["customer_name", "last_message"]},
       "fields": {"customer_name": {"source": "attr", "attr": "data-random", "split_before": "-"},
                  "customer_display_name": {"selector": ".nickname-span"},
                  "last_message": {"selector": ".chat-message-content"},
                  "pending_timer": {"selector": ".chat-unreply-over-time"}}}


async def test_pdd_page_monitor_passes_on_customers_only(address, site, events, monkeypatch):
    async def no_observer(*a, **k):
        return None
    monkeypatch.setattr(ws_observer, "start_ws_shadow_observer", no_observer)
    monkeypatch.setattr(em, "_live_chat_bridge", runner_bridge.get_bridge)
    s = StoreBrowser(address)
    await s.start()
    await loaded(s)

    async def page(*rows):
        await js(s, f"document.getElementById('list').className = 'chat-list-box'; "
                    f"document.getElementById('list').innerHTML = `{''.join(pdd_row(*r) for r in rows)}`")
    await page(("1", "好的，有需要随时找我～", "reply"))
    monitors = await em.start_monitors(s, [em.EventMonitorConfig(
        id="p", label="新消息", source_type="dom_mutation", dom_check_interval_ms=100,
        cdp_filter_expr=json.dumps({**PDD, "page_url_patterns": [site]}))])

    def messages():
        return [i["last_message"] for e in events for i in json.loads(e["params"]["body"])["added"]]
    try:
        await asyncio.sleep(2)
        assert messages() == [], "an old answered conversation"
        await page(("2", "可以退货吗", "unTimeout"), ("1", "好的，有需要随时找我～", "reply"))
        await until(lambda: messages() == ["可以退货吗"])
        for text in ("支持七天无理由退货", "亲亲，支持7天无理由退换货的商品", "机器人已暂停接待，>>点此【立即恢复接待】<<"):
            await page(("2", text, "reply"), ("1", "好的，有需要随时找我～", "reply"))
            await asyncio.sleep(1.8)
        assert messages() == ["可以退货吗"], "our reply, the platform's robot, its notice"
        # The page shows the new text first and moves the row out of 已回复 a moment later.
        await page(("2", "那运费呢", "reply"))
        await asyncio.sleep(0.5)
        await page(("2", "那运费呢", "unTimeout"))
        await until(lambda: messages() == ["可以退货吗", "那运费呢"])
        assert len(s.get_all_targets()) == 1, "a second chat page signs the first one out"
    finally:
        await em.stop_monitors(monitors, s)
        await s.close()


async def test_pdd_keeps_rows_when_the_page_cannot_be_read():
    async def nothing(js):
        return "[]"
    items = [{"customer_name": "2", "last_message": "在吗"}]
    assert await dom.drop_answered_rows(nothing, items) == items
