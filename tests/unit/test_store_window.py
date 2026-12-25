"""store_window.py: 1.x in a store's browser sees only its own windows and cannot touch the login."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from agent.ec_skills.browser_node import engine_v1, store_window
from agent.ec_skills.browser_node.store_window import Targets


@pytest.fixture
def targets():
    t = Targets()
    t.own.add("mine")
    return t


@pytest.mark.parametrize("msg", [
    {"method": "Browser.close"},
    {"method": "Browser.close", "sessionId": "s"},
    {"method": "Storage.getCookies"},
    {"method": "Storage.clearDataForOrigin", "sessionId": "s"},
    {"method": "Network.getAllCookies", "sessionId": "s"},
    {"method": "Network.clearBrowserCookies", "sessionId": "s"},
    {"method": "Target.attachToTarget", "params": {"targetId": "chat"}},
    {"method": "Target.closeTarget", "params": {"targetId": "chat"}, "sessionId": "s"},
    {"method": "Target.activateTarget", "params": {"targetId": "chat"}},
    {"method": "Target.setAutoAttach"},
    {"method": "Target.attachToBrowserTarget"},
    {"method": "Something.new"}])
def test_refused(targets, msg):
    assert targets.refusal(msg)


@pytest.mark.parametrize("msg", [
    {"method": "Target.attachToTarget", "params": {"targetId": "mine"}},
    {"method": "Target.createTarget"},
    {"method": "Page.navigate", "sessionId": "s"},
    {"method": "Runtime.evaluate", "sessionId": "s"},
    {"method": "Target.setAutoAttach", "sessionId": "s"}])
def test_allowed(targets, msg):
    assert not targets.refusal(msg)


def test_popups_and_frames_of_ours_are_ours(targets):
    assert targets.owns({"targetId": "popup", "openerId": "mine"})
    assert targets.owns({"targetId": "frame", "parentFrameId": "popup"})
    assert not targets.owns({"targetId": "other", "openerId": "chat"})


class FakeBrowser:
    """Enough of Chrome's debugging address: a chat tab, and tabs that can be created and closed."""

    def __init__(self):
        self.pages, self.got = {"chat": {"targetId": "chat", "type": "page", "url": "https://chat"}}, []

    async def version(self, request):
        return web.json_response({"webSocketDebuggerUrl": f"ws://{request.host}/ws"})

    async def socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for raw in ws:
            m = json.loads(raw.data)
            self.got.append(m)
            p, result = m.get("params") or {}, {}
            if m["method"] == "Target.createTarget":
                info = {"targetId": f"t{len(self.got)}", "type": "page", "url": p["url"]}
                self.pages[info["targetId"]] = info
                await ws.send_json({"method": "Target.targetCreated", "params": {"targetInfo": info}})
                result = {"targetId": info["targetId"]}
            elif m["method"] == "Target.getTargets":
                result = {"targetInfos": list(self.pages.values())}
            elif m["method"] == "Target.closeTarget":
                del self.pages[p["targetId"]]
            await ws.send_json({"id": m["id"], "result": result})
        return ws


@asynccontextmanager
async def fake_browser():
    b, app = FakeBrowser(), web.Application()
    app.add_routes([web.get("/json/version", b.version), web.get("/ws", b.socket)])
    server = web.AppRunner(app, shutdown_timeout=1)
    await server.setup()
    await web.TCPSite(server, "127.0.0.1", 0).start()
    b.url = f"http://127.0.0.1:{server.addresses[0][1]}"
    try:
        yield b
    finally:
        await server.cleanup()


async def test_only_its_own_window_is_seen_and_it_is_closed_again():
    async with fake_browser() as b, aiohttp.ClientSession() as http:
        async with store_window.open_window(b.url) as url:
            async with http.get(url + "/json/version") as r:
                address = (await r.json())["webSocketDebuggerUrl"]
            async with http.ws_connect(address) as ws:
                async def ask(i, method, **params):
                    await ws.send_json({"id": i, "method": method, "params": params})
                    seen = []
                    while True:
                        m = await ws.receive_json(timeout=5)
                        seen.append(m)
                        if m.get("id") == i:
                            return m, seen

                assert (await ask(1, "Target.getTargets"))[0]["result"]["targetInfos"] == []
                assert "error" in (await ask(2, "Target.closeTarget", targetId="chat"))[0]
                assert "error" in (await ask(3, "Browser.close"))[0]
                made, seen = await ask(4, "Target.createTarget", url="about:blank", background=True)
                assert [m.get("method") for m in seen] == ["Target.targetCreated", None]
                mine = made["result"]["targetId"]
                infos = (await ask(5, "Target.getTargets"))[0]["result"]["targetInfos"]
                assert [i["targetId"] for i in infos] == [mine]
        assert list(b.pages) == ["chat"]
        sent = [m for m in b.got if m["method"] == "Target.createTarget"]
        assert sent[0]["params"]["newWindow"] is True
        assert "Browser.close" not in [m["method"] for m in b.got]


async def test_the_last_tab_of_the_store_browser_is_left_open():
    async with fake_browser() as b, aiohttp.ClientSession() as http:
        async with store_window.open_window(b.url) as url:
            async with http.get(url + "/json/version") as r:
                address = (await r.json())["webSocketDebuggerUrl"]
            async with http.ws_connect(address) as ws:
                await ws.send_json({"id": 1, "method": "Target.createTarget", "params": {}})
                while (await ws.receive_json(timeout=5)).get("id") != 1:
                    pass
                del b.pages["chat"]
        assert len(b.pages) == 1


def store_ctx(**over):
    return SimpleNamespace(**{**dict(
        node_name="n", skill_name="s", owner="", browser_type_setting="fingerprint", browser_profile_id_setting="p1",
        node_headless=False, node_use_vision=False, node_max_steps=5, node_timeout_seconds=None, node_model_name="m",
        node_allowed_actions=None, node_excluded_actions=None, node_allow_changes=False), **over})


async def test_the_node_works_through_the_filter_with_the_rules_for_a_store(monkeypatch):
    from agent.ec_skills.browser_node import build_helpers, own_session
    jobs, released = [], []

    async def run_job(job, llm, cancel=None):
        jobs.append(job)
        return {"status": "completed", "output": "ok", "partial": None, "error": None, "steps": 1, "seconds": 1,
                "usage": {}, "trace": [], "workspace": ""}

    async def release(session):
        released.append(session)

    monkeypatch.setattr(engine_v1, "run_job", run_job)
    monkeypatch.setattr(engine_v1, "_llm_env", lambda model: {})
    monkeypatch.setattr(own_session, "release", release)
    async with fake_browser() as b:
        async def acquired(mainwin, **kw):
            return SimpleNamespace(port=int(b.url.rsplit(":", 1)[1]))
        monkeypatch.setattr(build_helpers, "get_or_create_browser_session", acquired)
        assert (await engine_v1.run(store_ctx(), "find the order", {}))["done"]
        assert jobs[0]["cdp_url"] != b.url and "tools" not in jobs[0] and len(released) == 1
        assert jobs[0]["task"] == engine_v1.STORE_RULES + "find the order"
        await engine_v1.run(store_ctx(node_allow_changes=True), "list the product", {})
        assert jobs[1]["task"] == engine_v1.CHANGE_RULES + "list the product"
        with pytest.raises(ValueError, match="needs a browser profile"):
            await engine_v1.run(store_ctx(browser_profile_id_setting=""), "x", {})
