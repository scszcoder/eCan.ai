"""eCan's own connection to a store's running browser: its tabs, and a channel to each of them.

The live chat code uses this where it used browser-use's BrowserSession, so the members it reads have
the same names here (docs/OWN_BROWSER_SESSION_PLAN.md). It only attaches: the browser is started and
closed elsewhere, and its profile is never touched.

Keep ONE object per front desk. Locks, caches and monitors are keyed by the object, so a second one for
the same browser would let two replies through. A lost connection is therefore restored in place.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Coroutine, Optional
from urllib.parse import urlsplit

import aiohttp
from cdp_use import CDPClient

from utils.logger_helper import logger_helper as logger

COMMAND_TIMEOUT_S = 10
MAX_MESSAGE_BYTES = 200 * 1024 * 1024
RECONNECT_DELAYS_S = (0.5, 1, 2, 5, 10)  # the last one repeats


@dataclass
class Tab:
    target_id: str
    url: str
    title: str
    target_type: str = "page"


@dataclass(frozen=True)
class TabSession:
    """Commands for one tab: cdp_client.send.X.y(..., session_id=session_id)."""
    cdp_client: CDPClient
    target_id: str
    session_id: str


class StoreBrowser:
    def __init__(self, address: str) -> None:
        """*address*: the browser's debugging address, http://host:port or its ws:// form."""
        self._http = f"http://{urlsplit(address).netloc}"
        self.port = urlsplit(address).port
        self.id = f"store_{self.port}_{id(self):x}"
        self.cdp_url = address            # the browser's ws:// address once connected
        self.agent_focus_target_id = ""   # the tab used when none is named
        self._cdp_client_root: Optional[CDPClient] = None  # None while not connected
        self._tabs: dict[str, Tab] = {}
        self._sessions: dict[str, TabSession] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None  # the connection lives on this loop
        self._connecting: Optional[asyncio.Lock] = None
        self._closed = True
        self._tasks: set[asyncio.Task] = set()

    # -- names the chat code knows from BrowserSession --

    @property
    def cdp_client(self) -> Optional[CDPClient]:
        return self._cdp_client_root

    @property
    def session_manager(self) -> Optional["StoreBrowser"]:
        """The list of tabs, or None while not connected."""
        return self if self._cdp_client_root else None

    @property
    def closed(self) -> bool:
        """Closed by us, or never started. A lost connection does not count: it comes back."""
        return self._closed

    async def wait_connected(self, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while self._cdp_client_root is None:
            if self._closed or asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    def get_all_targets(self) -> dict[str, Tab]:
        return dict(self._tabs)

    def get_target(self, target_id: str) -> Optional[Tab]:
        return self._tabs.get(target_id)

    async def get_current_page(self) -> None:
        """browser-use's page object has neither `url` nor `query_selector`, which is all the chat code
        asks of it, so its callers already work without one."""
        return None

    async def get_or_create_cdp_session(self, target_id: Optional[str] = None, focus: bool = True) -> TabSession:
        """The channel to a tab; callable from any event loop. *focus* makes it the tab used when none
        is named; it does not bring the tab to the front."""
        target_id = target_id or self.agent_focus_target_id
        for _ in range(20):  # a tab that just opened is attached a moment later
            if session := self._sessions.get(target_id):
                break
            await asyncio.sleep(0.1)
        else:
            raise ValueError(f"Tab {target_id!r} not found, or the browser is not connected")
        if focus:
            self.agent_focus_target_id = target_id
        return session

    # -- connection --

    async def start(self) -> None:
        """Connect; does nothing when connected."""
        if self._loop is None or not self._loop.is_running():
            self._loop, self._connecting = asyncio.get_running_loop(), asyncio.Lock()
        await self._on_own_loop(self._start())

    async def close(self) -> None:
        """Drop the connection. The browser and its tabs stay as they are."""
        self._closed = True
        if self._loop is not None and self._loop.is_running():
            await self._on_own_loop(self._disconnect())

    async def open_tab(self, url: str) -> str:
        """Open *url* in a new tab, behind the current one. Returns its target id."""
        return await self._on_own_loop(self._open_tab(url))

    async def navigate(self, target_id: str, url: str) -> None:
        """Load *url* in a tab that is open."""
        tab = await self.get_or_create_cdp_session(target_id, focus=False)
        await self._on_own_loop(self._send(tab.cdp_client, "Page.navigate", {"url": url}, tab.session_id))

    async def navigate_to(self, url: str, new_tab: bool = False) -> None:
        """Load *url* in the current tab, or in a new one that becomes the current tab."""
        if new_tab:
            await self.get_or_create_cdp_session(await self.open_tab(url))
        else:
            await self.navigate(self.agent_focus_target_id, url)

    async def get_current_page_url(self) -> str:
        tab = self._tabs.get(self.agent_focus_target_id)
        return tab.url if tab else ""

    async def _on_own_loop(self, work: Coroutine) -> Any:
        if asyncio.get_running_loop() is self._loop:
            return await work
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(work, self._loop))

    async def _start(self) -> None:
        self._closed = False
        await self._connect()

    async def _open_tab(self, url: str) -> str:
        if self._cdp_client_root is None:
            raise ConnectionError("The store's browser is not connected")
        made = await self._send(self._cdp_client_root, "Target.createTarget", {"url": url, "background": True})
        return (await self.get_or_create_cdp_session(made["targetId"], focus=False)).target_id

    async def _connect(self) -> None:
        async with self._connecting:
            if self._cdp_client_root or self._closed:
                return
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=COMMAND_TIMEOUT_S)) as http:
                async with http.get(f"{self._http}/json/version") as r:
                    self.cdp_url = (await r.json(content_type=None))["webSocketDebuggerUrl"]
            client = CDPClient(self.cdp_url, max_ws_frame_size=MAX_MESSAGE_BYTES)
            client.register.Target.targetCreated(lambda e, _: self._on_tab(client, e["targetInfo"]))
            client.register.Target.targetInfoChanged(lambda e, _: self._on_tab(client, e["targetInfo"]))
            client.register.Target.targetDestroyed(lambda e, _: self._on_tab_gone(e["targetId"]))
            client.register.Target.detachedFromTarget(lambda e, _: self._on_detached(client, e["sessionId"]))
            client.register.Page.javascriptDialogOpening(lambda e, sid: self._on_dialog(client, e, sid))
            self._tabs.clear()
            self._sessions.clear()
            try:
                await asyncio.wait_for(client.start(), COMMAND_TIMEOUT_S)
                # Tabs are attached one by one instead of with setAutoAttach, which would also give us
                # every frame and worker, and a say in when a new window may start.
                await self._send(client, "Target.setDiscoverTargets", {"discover": True, "filter": [{"type": "page"}]})
                tabs = (await self._send(client, "Target.getTargets", {"filter": [{"type": "page"}]}))["targetInfos"]
                await asyncio.gather(*(self._attach(client, t["targetId"]) for t in tabs))
            except BaseException:
                await client.stop()
                raise
            if self._closed:  # closed while connecting
                await client.stop()
                return
            if self.agent_focus_target_id not in self._tabs:
                self.agent_focus_target_id = next(iter(self._tabs), "")
            self._cdp_client_root = client
            client._message_handler_task.add_done_callback(lambda _: self._on_drop(client))
            logger.info(f"[store_browser] connected to {self._http}, {len(self._tabs)} tab(s)")

    async def _disconnect(self) -> None:
        async with self._connecting:
            client, self._cdp_client_root = self._cdp_client_root, None
            self._tabs.clear()
            self._sessions.clear()
            if client:
                await client.stop()

    async def _reconnect(self) -> None:
        tries = 0
        while not self._closed and not self._cdp_client_root:
            await asyncio.sleep(RECONNECT_DELAYS_S[min(tries, len(RECONNECT_DELAYS_S) - 1)])
            tries += 1
            try:
                await self._connect()
            except Exception as e:
                if tries == 1:
                    logger.warning(f"[store_browser] {self._http} does not answer, still trying: {e!r}")

    # -- events, on the connection's loop; they must not wait for a command --

    def _on_drop(self, client: CDPClient) -> None:
        if self._closed or client is not self._cdp_client_root:
            return
        logger.warning(f"[store_browser] lost the connection to {self._http}")
        self._cdp_client_root = None
        self._tabs.clear()
        self._sessions.clear()
        self._spawn(self._reconnect())

    def _on_tab(self, client: CDPClient, info: dict) -> None:
        tab = self._tabs.get(info["targetId"])
        if tab:
            tab.url, tab.title = info["url"], info["title"]
        elif info["type"] == "page":
            self._spawn(self._attach(client, info["targetId"]))
            self._tabs[info["targetId"]] = Tab(info["targetId"], info["url"], info["title"])

    def _on_tab_gone(self, target_id: str) -> None:
        self._tabs.pop(target_id, None)
        self._sessions.pop(target_id, None)
        if self.agent_focus_target_id == target_id:
            self.agent_focus_target_id = next(reversed(self._tabs), "")

    def _on_detached(self, client: CDPClient, session_id: str) -> None:
        """Our channel ended but the tab may live on."""
        for target_id, session in list(self._sessions.items()):
            if session.session_id == session_id:
                del self._sessions[target_id]
                if target_id in self._tabs:
                    self._spawn(self._attach(client, target_id))

    def _on_dialog(self, client: CDPClient, event: dict, session_id: Optional[str]) -> None:
        """An open alert or confirm box freezes its page. Same answers as browser-use 0.x."""
        accept = event.get("type") != "prompt"
        logger.info(f"[store_browser] page dialog {event.get('type')}: {str(event.get('message'))[:100]!r}, "
                    f"{'accepted' if accept else 'dismissed'}")
        self._spawn(self._quiet(client, "Page.handleJavaScriptDialog", {"accept": accept}, session_id))

    # -- helpers --

    def _spawn(self, work: Coroutine) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, client: CDPClient, method: str, params: dict, session_id: Optional[str] = None) -> dict:
        return await asyncio.wait_for(client.send_raw(method, params, session_id=session_id), COMMAND_TIMEOUT_S)

    async def _quiet(self, client: CDPClient, method: str, params: dict, session_id: Optional[str]) -> None:
        try:
            await self._send(client, method, params, session_id)
        except Exception as e:  # the tab closed, or another connection was first
            logger.debug(f"[store_browser] {method}: {e!r}")

    async def _attach(self, client: CDPClient, target_id: str) -> None:
        if target_id in self._sessions:
            return
        try:
            sid = (await self._send(client, "Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        except Exception as e:  # closed again already
            logger.debug(f"[store_browser] tab {target_id[-6:]} not attached: {e!r}")
            return
        self._sessions[target_id] = TabSession(client, target_id, sid)
        self._spawn(self._quiet(client, "Page.enable", {}, sid))  # dialog events; a busy page answers late
