"""The real browser-use 1.x runner in a real Chromium with a store's chat page, its model scripted:
it opens its own window, a page opens another one, and an eCan tool works on the tab it is on."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from agent.ec_skills.browser_node import build_helpers, engine_v1, own_session
from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp

PYTHON = os.environ.get("ECAN_BU1_PYTHON") or str(engine_v1.BUNDLED_PYTHON)
if not Path(PYTHON).is_file() and sys.platform == "win32":
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            PYTHON = winreg.QueryValueEx(k, "ECAN_BU1_PYTHON")[0]
    except OSError:
        pass
pytestmark = pytest.mark.skipif(not Path(PYTHON).is_file(), reason="no browser-use 1.x here")

PAGE = """<title>orders</title><button onclick="window.open('/records');document.title='asked'">查看导出记录</button>"""


class Model:
    """An OpenAI-compatible server that plays the turns it was given."""

    def __init__(self, site):
        self.requests = []
        self.turns = [("python", {"code": f"new_tab({site!r}); print(page_info()['title'])"}),
                      ("click_text", {"text": "查看导出记录"}),
                      ("python", {"code": "import time; time.sleep(1); print(js('document.title'), "
                                          "sorted(t['title'] for t in list_tabs()))"})]

    async def chat(self, request):
        body = await request.json()
        self.requests.append(body)
        n = len([m for m in body["messages"] if m["role"] == "assistant"])
        if n < len(self.turns):
            name, args = self.turns[n]
            tool = next(t["function"] for t in body["tools"] if t["function"]["name"] == name)
            if name == "python":
                args = {next(iter(tool["parameters"]["properties"])): args["code"]}
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        else:
            message = {"role": "assistant", "content": "finished"}
        choice = {"index": 0, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}
        head = {"id": "x", "created": 1, "model": "m"}
        if not body.get("stream"):
            return web.json_response({**head, "object": "chat.completion", "choices": [{**choice, "message": message}],
                                      "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        for i, c in enumerate(message.get("tool_calls") or []):
            c["index"] = i
        r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await r.prepare(request)
        for part in ({**choice, "delta": message, "finish_reason": None}, {**choice, "delta": {}}):
            await r.write(f"data: {json.dumps({**head, 'object': 'chat.completion.chunk', 'choices': [part]})}\n\n".encode())
        await r.write(b"data: [DONE]\n\n")
        return r


async def test_a_run_in_a_store_browser(tmp_path, monkeypatch):
    async def page(request):
        return web.Response(text="<title>records</title>" if request.path == "/records" else PAGE,
                            content_type="text/html", charset="utf-8")

    app = web.Application()
    server = web.AppRunner(app)
    model = Model("")
    app.add_routes([web.post("/v1/chat/completions", model.chat), web.get("/{x:.*}", page)])
    await server.setup()
    await web.TCPSite(server, "127.0.0.1", 0).start()
    site = f"http://127.0.0.1:{server.addresses[0][1]}"
    model.__init__(site + "/orders")
    port = fp._free_port()
    chrome = subprocess.Popen(
        [fp.resolve_browser_path({}), f"--user-data-dir={tmp_path / 'chrome'}", "--headless=new",
         f"--remote-debugging-port={port}", "--no-first-run", "data:text/html,<title>chat</title>"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not fp._cdp_version(port):
            assert time.monotonic() < deadline
            time.sleep(0.1)

        async def acquired(mainwin, **kw):
            return await own_session.attach("1.x:test", port)
        monkeypatch.setattr(build_helpers, "get_or_create_browser_session", acquired)
        monkeypatch.setenv("ECAN_BU1_PYTHON", PYTHON)
        monkeypatch.setattr(engine_v1, "_llm_env", lambda m: {
            "CRAWLER_LLM_BASE": site + "/v1", "CRAWLER_LLM_KEY": "k", "CRAWLER_LLM_MODEL": "m"})
        ctx = SimpleNamespace(
            node_name="n", skill_name="s", owner="", browser_type_setting="fingerprint", browser_profile_id_setting="p",
            node_headless=True, node_use_vision=False, node_max_steps=8, node_timeout_seconds=60, node_model_name="m",
            node_allowed_actions=None, node_excluded_actions=None, node_allow_changes=False)
        r = await engine_v1.run(ctx, "open the orders, use click_text on 查看导出记录", {})
        said = [str(m["content"]) for m in model.requests[-1]["messages"] if m["role"] == "tool"]
        assert r["done"] and r["final"] == "finished", (r, said)
        assert "orders" in said[0] and "opened a new tab" in said[1] and "Error" not in said[1], said
        assert "asked" in said[2] and "records" in said[2] and "chat" not in said[2], said
        assert "1.x:test" not in own_session._sessions
        import aiohttp
        async with aiohttp.ClientSession() as http, http.get(f"http://127.0.0.1:{port}/json/list") as left:
            assert [t["title"] for t in await left.json(content_type=None) if t["type"] == "page"] == ["chat"]
    finally:
        fp._browser_close(f"http://127.0.0.1:{port}")
        chrome.wait(15)
        await server.cleanup()
