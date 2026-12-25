"""A chat front desk on eCan's own browser session, without browser-use
(docs/OWN_BROWSER_SESSION_PLAN.md, steps 3 and 4).

``ECAN_OWN_BROWSER_SESSION`` names the platforms that use it, e.g. ``feige_chat,pdd_chat``. Off when empty.
A front desk only watches its store's chat page and hands messages on, so it needs the session, the event
monitors and the platform's hooks. No browser-use Agent is built, and no AI works on the page.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import Any, Optional

from agent.ec_skills.browser_node import build_helpers as _bh
from agent.ec_skills.store_browser import StoreBrowser
from utils.logger_helper import logger_helper as logger

SETTING = "ECAN_OWN_BROWSER_SESSION"
RECONNECT_WAIT_S = 8.0

# One StoreBrowser per front desk: locks, caches and monitors are keyed by the object. The session cache
# evicts entries, so it cannot be the place that guarantees this.
_sessions: dict[str, StoreBrowser] = {}
_locks: dict[str, asyncio.Lock] = {}


def wanted(ctx: Any) -> bool:
    """Whether this node is a front desk of a platform switched to the own session."""
    from agent.ec_skills.live_chat_dispatch import active_site
    sites = {s.strip() for s in os.environ.get(SETTING, "").split(",") if s.strip()}
    return bool(sites and active_site() in sites and ctx.event_monitor_configs
                and ctx.browser_driver_setting == "native"
                and ctx.run_environment_setting in ("", "full_local"))


async def cached(scope: str) -> Optional[StoreBrowser]:
    """The scope's session if it is connected, or is again within a few seconds."""
    session = _sessions.get(scope)
    if session is None or session.closed or getattr(session, "_ecan_force_recreate", False):
        return None
    return session if await session.wait_connected(RECONNECT_WAIT_S) else None


async def attach(scope: str, port: int, record_id: str = "") -> StoreBrowser:
    """The scope's session on the browser at *port*: the one it has, unless the browser moved."""
    if not port:
        raise RuntimeError("The store's browser has no debugging port.")
    lock = _locks.setdefault(f"{scope}|{id(asyncio.get_running_loop())}", asyncio.Lock())
    async with lock:
        old = _sessions.get(scope)
        if old is not None and not old.closed and not getattr(old, "_ecan_force_recreate", False) and old.port == port:
            await old.start()
            session = old
        else:
            if old is not None:
                await drop(old)
            session = StoreBrowser(f"http://127.0.0.1:{port}")
            await session.start()
            _sessions[scope] = session
        session._ecan_browser_scope_key = scope
        session._ecan_browser_record_id = record_id
        _bh.cached_browser_sessions[scope] = session
        return session


async def drop(session: StoreBrowser) -> None:
    """Stop what runs on a session that is being replaced, then disconnect it. The browser is not touched."""
    from agent.ec_skills.browser_use_extension.event_monitor_capability import get_event_monitor_capability
    try:
        capability = get_event_monitor_capability(session, create=False)
        if capability:
            await capability.stop()
    except Exception as e:
        logger.warning(f"[own_session] stopping the old monitors failed: {e!r}")
    await session.close()


async def release(session: StoreBrowser) -> None:
    """End a session nobody will come back to."""
    scope = session._ecan_browser_scope_key
    _sessions.pop(scope, None)
    _bh.cached_browser_sessions.pop(scope, None)
    for key in [k for k in _locks if k.startswith(f"{scope}|")]:
        del _locks[key]
    await session.close()


async def show_store_page(session: StoreBrowser, state: Optional[dict]) -> None:
    """A front desk's browser that has only a blank tab opens the store's chat page in it."""
    from agent.ec_skills.browser_node import runner as _r
    url, tabs = _r.extract_store_url(state), session.get_all_targets()
    if not tabs:
        raise RuntimeError("The store's browser has no open tab.")
    focus = tabs.get(session.agent_focus_target_id) or next(iter(tabs.values()))
    if url and focus.url in _r._BLANK_TAB_URLS:
        there = next((t for t in tabs.values() if _r._same_site(t.url, url)), None)
        if there:
            focus = there
        elif owner := _r._another_browser_owns_live_chat(session, state):
            logger.error(f"[own_session] not opening {url}: {owner} already runs this store's chat")
        else:
            await session.navigate(focus.target_id, url)
            logger.info(f"[own_session] opened {url} in the blank tab")
    session.agent_focus_target_id = focus.target_id
    await _r.keep_tab_awake(session)


async def run(node_run: Any, scope: str, evt_type: Optional[str]) -> dict:
    """One turn of a front desk. *node_run* is the BrowserRunSession."""
    desk = await set_up(node_run, scope)
    early, _ = await node_run._handle_pre_dispatch(
        agent=desk, llm=None, evt_type=evt_type, browser_scope_key=scope)
    if early is not None:
        return early
    # Nothing for the hooks to do. browser-use's AI used to start here, on the chat page.
    logger.info(f"[own_session] nothing to hand on, back to waiting (event={evt_type or 'none'}, scope={scope})")
    node_run.state["result"] = {"llm_result": {"all_done": False, "work_done": False, "hot_path": True,
                                               "hot_path_type": "front_desk_idle"}}
    return node_run.state


async def set_up(node_run: Any, scope: str) -> SimpleNamespace:
    """Session, store page, event monitors and watchdog. Returns the object the hooks get as the agent."""
    ctx = node_run.ctx
    session = await _bh.get_or_create_browser_session(
        node_run.mainwin, state=node_run.state, calling_agent_id=node_run.calling_agent_id, ctx=ctx)
    if not isinstance(session, StoreBrowser):
        raise RuntimeError("The front desk did not get its store's browser.")
    await show_store_page(session, node_run.state)
    _bh.last_known_focus_target_ids[scope] = session.agent_focus_target_id
    desk = SimpleNamespace(browser_session=session, _ecan_skill_name=ctx.skill_name,
                           _ecan_node_id=ctx.node_name, _ecan_owner=ctx.owner)
    await node_run._start_monitoring(agent=desk, browser_scope_key=scope)
    return desk
