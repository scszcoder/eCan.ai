"""One window of a store's running browser, for a node on the browser-use 1.x engine.

1.x, given a browser, takes its only tab, brings its own tab to the front, and lets the agent
send any command. In a store's browser that is the chat page and the store's login. So 1.x gets
the address of this filter instead: it sees only windows it opens (and what those open), and
commands that reach other tabs, close the browser, or read or clear its logins are refused.
The browser must already be running; it is never started or closed from here.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import aiohttp
from aiohttp import web

from utils.logger_helper import logger_helper as logger

# Without a session a command goes to the whole browser: only these.
_BROWSER = {"Browser.getVersion", "Target.getTargets", "Target.setDiscoverTargets", "Target.getBrowserContexts",
            "Target.detachFromTarget"}
# These name a tab: only one of ours.
_OWN_TARGET = {"Target.getTargetInfo", "Target.attachToTarget", "Target.activateTarget", "Target.closeTarget",
               "Browser.getWindowForTarget"}
# On our own tab, everything but these: logins and storage belong to the whole browser.
_DENIED = {"Network.getAllCookies", "Network.getCookies", "Network.setCookie", "Network.setCookies",
           "Network.deleteCookies", "Network.clearBrowserCookies", "Network.clearBrowserCache",
           "Page.setDownloadBehavior", "DOMStorage.clear", "IndexedDB.deleteDatabase", "IndexedDB.clearObjectStore",
           "CacheStorage.deleteCache", "ServiceWorker.unregister", "ServiceWorker.stopAllWorkers"}
_DENIED_DOMAINS = {"Browser", "Storage", "SystemInfo", "Tracing"}


class Targets:
    """Which of the browser's tabs, frames and workers belong to the 1.x agent, and the one it is on."""

    def __init__(self, whole_browser: bool = False) -> None:
        """*whole_browser*: nothing is hidden or refused, for a browser without logins that matter."""
        self.whole_browser = whole_browser
        self.own: set[str] = set()
        self.used: dict[str, None] = {}  # attached targets, the last one commanded at the end

    def owns(self, info: dict) -> bool:
        """*info*: a CDP TargetInfo. What our tabs opened, or frames inside them, is ours too."""
        if self.whole_browser or info.get("targetId") in self.own:
            return True
        if info.get("openerId") in self.own or info.get("parentFrameId") in self.own:
            self.own.add(info["targetId"])
            return True
        return False

    def refusal(self, msg: dict) -> str:
        """Why *msg* from 1.x may not reach the browser, or ""."""
        if self.whole_browser:
            return ""
        method, params, session = msg.get("method", ""), msg.get("params") or {}, msg.get("sessionId")
        if method in _BROWSER or method == "Target.createTarget":
            return ""
        if method in _OWN_TARGET:
            target = params.get("targetId")
            if target in self.own or (session and not target):
                return ""
            return f"{method}: not one of your tabs"
        if not session or method in _DENIED or method.split(".")[0] in _DENIED_DOMAINS:
            return f"{method} is not allowed in a store's browser"
        return ""


async def _command(ws: Any, method: str, **params: Any) -> dict:
    await ws.send_json({"id": 1, "method": method, "params": params})
    while True:
        m = json.loads((await ws.receive(timeout=20)).data)
        if m.get("id") == 1:
            if "error" in m:
                raise RuntimeError(f"{method}: {m['error'].get('message')}")
            return m["result"]


async def _relay(client: Any, browser: Any, targets: Targets) -> None:
    """Pass messages both ways until either side closes."""
    asked: dict[int, str] = {}     # id -> method, for the answers that are filtered
    unseen: dict[str, dict] = {}   # tabs reported before we knew they were ours
    attaching: dict[int, str] = {}  # id -> the target being attached
    sessions: dict[str, str] = {}   # session -> its target

    async def outgoing() -> None:
        async for raw in client:
            msg = json.loads(raw.data)
            method = msg.get("method", "")
            if why := targets.refusal(msg):
                logger.info(f"[store_window] refused {method}")
                await client.send_json({"id": msg.get("id"), "error": {"code": -32000, "message": why},
                                        **({"sessionId": msg["sessionId"]} if msg.get("sessionId") else {})})
                continue
            if method == "Target.attachToTarget" and not msg.get("sessionId"):
                attaching[msg["id"]] = (msg.get("params") or {}).get("targetId", "")
            elif target := sessions.get(msg.get("sessionId")):
                targets.used.pop(target, None)
                targets.used[target] = None
            if method == "Target.createTarget" and not targets.whole_browser:  # never a tab beside the chat page
                msg["params"] = {"url": (msg.get("params") or {}).get("url", "about:blank"), "newWindow": True}
            if method in ("Target.createTarget", "Target.getTargets"):
                asked[msg["id"]] = method
            await browser.send_json(msg)

    async def incoming() -> None:
        async for raw in browser:
            msg = json.loads(raw.data)
            method = msg.get("method", "")
            if method in ("Target.targetCreated", "Target.targetInfoChanged"):
                info = msg["params"]["targetInfo"]
                if not targets.owns(info):
                    unseen[info["targetId"]] = info
                    continue
            elif method in ("Target.targetDestroyed", "Target.targetCrashed"):
                unseen.pop(msg["params"]["targetId"], None)
                if msg["params"]["targetId"] not in targets.own:
                    continue
            elif (asker := asked.pop(msg.get("id"), None)) and "result" in msg:
                if asker == "Target.getTargets":
                    infos = msg["result"]["targetInfos"]
                    msg["result"]["targetInfos"] = [i for i in infos if targets.owns(i)]
                else:
                    target = msg["result"]["targetId"]
                    targets.own.add(target)
                    if info := unseen.pop(target, None):
                        await client.send_json({"method": "Target.targetCreated", "params": {"targetInfo": info}})
            elif (attached := attaching.pop(msg.get("id"), None)) and "result" in msg:
                sessions[msg["result"]["sessionId"]] = attached
            await client.send_json(msg)

    tasks = [asyncio.create_task(outgoing()), asyncio.create_task(incoming())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if (e := t.exception()) and not isinstance(e, ConnectionError):
                logger.warning(f"[store_window] connection ended: {e!r}")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def open_window(browser_url: str, targets: Targets | None = None) -> AsyncIterator[str]:
    """The address 1.x may work at in the browser at *browser_url*. Its windows are closed at the end."""
    targets = targets or Targets()
    path = f"/devtools/browser/{secrets.token_hex(16)}"
    async with aiohttp.ClientSession() as http:
        async with http.get(f"{browser_url}/json/version", timeout=aiohttp.ClientTimeout(total=5)) as r:
            version = await r.json(content_type=None)
        address = version["webSocketDebuggerUrl"]
        async with http.ws_connect(address, max_msg_size=0) as control:
            async def on_version(request: web.Request) -> web.Response:
                return web.json_response({**version, "webSocketDebuggerUrl": f"ws://{request.host}{path}"})

            async def on_socket(request: web.Request) -> web.WebSocketResponse:
                client = web.WebSocketResponse(max_msg_size=0)
                await client.prepare(request)
                async with http.ws_connect(address, max_msg_size=0) as browser:
                    await _relay(client, browser, targets)
                await client.close()
                return client

            app = web.Application()
            app.add_routes([web.get("/json/version", on_version), web.get(path, on_socket)])
            server = web.AppRunner(app, shutdown_timeout=2)
            await server.setup()
            try:
                site = web.TCPSite(server, "127.0.0.1", 0)
                await site.start()
                logger.info(f"[store_window] open for {browser_url}")
                yield f"http://127.0.0.1:{server.addresses[0][1]}"
            finally:
                await server.cleanup()
                if not targets.whole_browser:
                    await _close_ours(control, targets)


async def _close_ours(control: Any, targets: Targets) -> None:
    try:
        pages = [t for t in (await _command(control, "Target.getTargets"))["targetInfos"] if t["type"] == "page"]
        ours = [t["targetId"] for t in pages if targets.owns(t)]
        if len(ours) == len(pages):  # closing the last tab would end the store's browser
            ours = ours[1:]
        for target in ours:
            await _command(control, "Target.closeTarget", targetId=target)
        logger.info(f"[store_window] closed {len(ours)} tab(s)")
    except Exception as e:
        logger.warning(f"[store_window] could not close the agent's windows: {e!r}")
