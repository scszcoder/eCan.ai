"""A chat front desk on eCan's own session (docs/OWN_BROWSER_SESSION_PLAN.md, step 3): one session per front
desk through reconnects and restarts, and no browser-use Agent."""
import asyncio
import http.server
import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from agent.ec_skills import live_chat_dispatch
from agent.ec_skills.browser_node import build_helpers as bh, own_session
from agent.ec_skills.browser_node.runner import BrowserRunSession
from agent.ec_skills.browser_use_extension import event_monitor as em
from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp

SITE = "test_chat"


class Shop(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<title>chat</title><div id=list></div>")

    def log_message(self, *a):
        pass


async def until(check, seconds=15):
    deadline = time.monotonic() + seconds
    while not (got := check()):
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)
    return got


class Chrome:
    """Stands in for the store profile's browser: start it, kill it, start it again on another port."""
    def __init__(self, folder):
        self.folder, self.proc, self.port, self.asked, self.stale = folder, None, 0, 0, 0

    async def start(self):
        self.port = fp._free_port()
        self.proc = subprocess.Popen(
            [fp.resolve_browser_path({}), f"--user-data-dir={self.folder}", "--headless=new",
             f"--remote-debugging-port={self.port}", "--no-first-run", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        await until(lambda: fp._cdp_version(self.port), 30)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            fp._browser_close(f"http://127.0.0.1:{self.port}")
            self.proc.wait(15)

    def acquire_browser(self, **kw):
        self.asked += 1
        assert kw["connect_browser_session"] is False
        return SimpleNamespace(id="rec1", status="in_use", cdp_port=self.stale or self.port, webdriver=None,
                               browser_session=None)

    def forget_browser(self, record_id):
        self.stale = 0


@pytest.fixture
async def desk(tmp_path, monkeypatch):
    try:
        fp.resolve_browser_path({})
    except Exception as e:
        pytest.skip(f"no Chromium here: {e}")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/chat"
    chrome, events, handed = Chrome(tmp_path), [], []
    await chrome.start()
    monkeypatch.setenv(own_session.SETTING, SITE)
    monkeypatch.setattr(em, "_dispatch_to_runners", lambda label, event, **k: events.append(event))
    monkeypatch.setattr(em, "_live_chat_bridge", lambda: None)
    monkeypatch.setattr(own_session, "_sessions", {})
    monkeypatch.setattr(bh, "cached_browser_sessions", {})
    token = live_chat_dispatch.set_active_site(SITE)

    async def hook(agent, state, inputs, ctx):
        if (state.get("attributes") or {}).get("handle"):
            handed.append(agent.browser_session)
            return {"result": "handled"}

    rows = json.dumps({"page_url_patterns": [url.split("//")[1]], "roots": ["#list"], "item_selector": ".row",
                       "key_field": "name", "emit_on": "added", "identity": {"key_fields": ["name", "text"]},
                       "fields": {"name": {"selector": "b"}, "text": {"selector": "i"}}})
    ctx = SimpleNamespace(
        event_monitor_configs=[em.EventMonitorConfig(id="m", label="rows", source_type="dom_mutation",
                                                     dom_check_interval_ms=100, cdp_filter_expr=rows)],
        browser_driver_setting="native", run_environment_setting="full_local", browser_type_setting="fingerprint",
        browser_profile_id_setting="shop-a", node_profile="", cdp_port_setting="", downloads_path=None,
        node_name=f"desk-{server.server_port}", skill_name="", owner="", inputs={}, node_keep_browser_alive=True,
        before_browser_use_run_hooks=[hook])
    mainwin = SimpleNamespace(browser_manager=chrome, getWebDriverPath=lambda: "")

    def turn(evt="browser_event", **attributes):
        state = {"prompt_refs": {"store_url": url}, "attributes": attributes}
        node = BrowserRunSession(ctx=ctx, task="", mainwin=mainwin, state=state, calling_agent_id="agent-1")
        return own_session.run(node, f"node:{ctx.node_name}", evt)

    async def show(session, *rows_):
        assert session.port == chrome.port
        html = "".join(f"<p class=row><b>{n}</b><i>{t}</i></p>" for n, t in rows_)
        async def put():
            tab = await session.get_or_create_cdp_session(focus=False)
            r = await tab.cdp_client.send.Runtime.evaluate(params={"returnByValue": True, "expression":
                f"(() => {{ const l = document.getElementById('list'); if (l) l.innerHTML = `{html}`; return !!l }})()"},
                session_id=tab.session_id)
            return r["result"].get("value")
        deadline = time.monotonic() + 15
        while not await put():
            assert time.monotonic() < deadline, "the store page did not load"
            await asyncio.sleep(0.1)

    def seen():
        return [i["text"] for e in events for i in json.loads(e["params"]["body"])["added"]]

    d = SimpleNamespace(turn=turn, show=show, seen=seen, chrome=chrome, handed=handed, ctx=ctx, url=url)
    try:
        yield d
    finally:
        for s in list(own_session._sessions.values()):
            await own_session.drop(s)
        live_chat_dispatch.reset_active_site(token)
        chrome.stop()
        server.shutdown()


def only(desk):
    (session,) = own_session._sessions.values()
    assert session.port == desk.chrome.port, "connected to a browser that is not this store's"
    return session


async def test_front_desk_opens_the_store_page_and_hears_customers(desk):
    first = await desk.turn(evt=None)
    assert first["result"]["llm_result"]["hot_path_type"] == "first_invocation_skip"
    session = only(desk)
    await until(lambda: [t.url for t in session.get_all_targets().values()] == [desk.url])
    await desk.show(session, ("An", "hi"))
    await until(lambda: desk.seen() == ["hi"])
    assert await desk.turn(handle=True) == {"result": "handled"}
    assert desk.handed == [session] and only(desk) is session and desk.chrome.asked == 1
    assert bh.session_owned_by(session, "agent-1") and list(bh.cached_browser_sessions.values()) == [session]
    idle = await desk.turn()
    assert idle["result"]["llm_result"]["hot_path_type"] == "front_desk_idle"


async def test_same_session_after_a_dropped_connection_and_a_cache_eviction(desk):
    await desk.turn(evt=None)
    session = only(desk)
    await desk.show(session, ("An", "hi"))
    await until(lambda: desk.seen() == ["hi"])
    bh.cached_browser_sessions.clear()
    await session.cdp_client.ws.close()
    await desk.turn(handle=True)
    assert desk.handed == [session] and only(desk) is session
    await desk.show(session, ("An", "hi"), ("Bo", "price?"))
    await until(lambda: desk.seen() == ["hi", "price?"])


async def test_browser_restarted_on_another_port(desk):
    await desk.turn(evt=None)
    old = only(desk)
    await asyncio.to_thread(desk.chrome.stop)
    desk.chrome.stale = old.port  # the manager has not noticed
    await desk.chrome.start()
    own_session.RECONNECT_WAIT_S, wait = 1, own_session.RECONNECT_WAIT_S
    try:
        await desk.turn(handle=True)
    finally:
        own_session.RECONNECT_WAIT_S = wait
    new = only(desk)
    assert new is not old and old.closed and desk.handed == [new]
    await desk.show(new, ("An", "again"))
    await until(lambda: desk.seen() == ["again"])
    assert len(em._active_monitor_sets) == 1, "the old browser's monitors still run"


def test_off_by_default_and_per_platform(monkeypatch):
    ctx = SimpleNamespace(event_monitor_configs=[1], browser_driver_setting="native", run_environment_setting="full_local")
    token = live_chat_dispatch.set_active_site("feige_chat")
    try:
        monkeypatch.delenv(own_session.SETTING, raising=False)
        assert not own_session.wanted(ctx)
        monkeypatch.setenv(own_session.SETTING, "pdd_chat")
        assert not own_session.wanted(ctx)
        monkeypatch.setenv(own_session.SETTING, "pdd_chat, feige_chat")
        assert own_session.wanted(ctx)
        ctx.event_monitor_configs = []
        assert not own_session.wanted(ctx), "only a front desk"
    finally:
        live_chat_dispatch.reset_active_site(token)
