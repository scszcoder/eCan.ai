"""eCan's own tools for an agent on the browser-use 1.x engine.

1.x runs in another process and gives a tool only the arguments the model passes, while many of our
tools work on a browser tab. So the run gets proxies of them: each call comes back here over HTTP and
runs with eCan's session, on the tab the agent used last.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import re
import secrets
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional

from aiohttp import web

from agent.ec_skills.browser_use_extension.browser_actions import Action, custom_controller
from utils.logger_helper import logger_helper as logger

DESCRIPTION_LIMIT = 1024  # of a tool in OpenAI's API
NEW_TAB_WAIT_S = 0.3


def needs_browser(action: Action) -> bool:
    return "browser_session" in inspect.signature(action.function).parameters


def choose(task: str, allowed: Optional[list], excluded: Optional[list]) -> dict[str, Action]:
    """The tools a node gets: those it allows, else those its task names, minus the excluded ones.

    Tools that take an element index are left out: the index is browser-use 0.x's numbering. 1.x clicks,
    selects and uploads in its own Python.
    """
    from agent.ec_skills.browser_use_extension import extension_tools_service  # noqa: F401 -- declares the tools

    everything = {n: a for n, a in custom_controller.actions.items() if "index" not in a.param_model.model_fields}
    if allowed:
        names = set(allowed)
    else:
        names = {n for n in everything if re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", task or "")}
    return {n: a for n, a in everything.items() if n in names - set(excluded or [])}


@asynccontextmanager
async def serve(tools: dict[str, Action], session: Any = None,
                current_tab: Callable[[], str] = lambda: "",
                is_mine: Callable[[str], bool] = lambda tab: True) -> AsyncIterator[dict]:
    """The part of the 1.x job that names *tools* and where to call them.
    *session*: a StoreBrowser; *is_mine*: whether a tab is one the agent may use."""
    if not tools:
        yield {}
        return
    path, context, one_at_a_time = f"/{secrets.token_hex(16)}", contextvars.copy_context(), asyncio.Lock()

    async def run(action: Action, args: dict) -> str:
        given, before = {}, set(session.get_all_targets()) if session else set()
        if needs_browser(action):
            if not (tab := current_tab()):
                return "Error: open a page first; this tool works on the tab you are on."
            session.agent_focus_target_id = tab
            given["browser_session"] = session
        result = await action.function(params=action.param_model(**args), **given)
        if isinstance(result, str):
            text = result
        else:
            text = f"Error: {result.error}" if result.error else str(result.extracted_content or "done")
        if given:
            await asyncio.sleep(NEW_TAB_WAIT_S)
            for tab in set(session.get_all_targets()) - before:
                if is_mine(tab):  # both models tried on 2026-12-25 lost steps looking for it
                    text += f"\nThis opened a new tab: switch_tab('{tab}') to work in it."
        return text

    async def on_call(request: web.Request) -> web.Response:
        action = tools.get(request.match_info["name"])
        if action is None:
            raise web.HTTPNotFound()
        args = await request.json()
        async with one_at_a_time:  # they share the session's tab
            try:
                text = await asyncio.create_task(run(action, args), context=context)
            except Exception as e:
                logger.warning(f"[agent_tools] {action.name} failed: {e!r}")
                text = f"Error: {e}"
        logger.info(f"[agent_tools] {action.name} -> {len(text)} chars{', error' if text.startswith('Error') else ''}")
        return web.json_response({"text": text})

    app = web.Application()
    app.add_routes([web.post(path + "/{name}", on_call)])
    server = web.AppRunner(app, shutdown_timeout=2)
    await server.setup()
    try:
        await web.TCPSite(server, "127.0.0.1", 0).start()
        logger.info(f"[agent_tools] serving {sorted(tools)}")
        yield {"tools_url": f"http://127.0.0.1:{server.addresses[0][1]}{path}",
               "tools": [{"name": n, "description": a.description[:DESCRIPTION_LIMIT],
                          "schema": a.param_model.model_json_schema()} for n, a in tools.items()]}
    finally:
        await server.cleanup()
