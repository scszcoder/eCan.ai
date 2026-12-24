"""After a navigation, let the page finish drawing before the agent looks at it.

A page that fetches its list after "load" shows an empty one first. browser-use 0.13.8
returns the moment "load" fires (its settings for a longer wait are no longer read), so the
agent saw 抖店's export records as 暂无记录, reloaded into the same moment, and exported
again and again (2026-12-25: 33-40 steps instead of 9). The list came 0.2-0.7 s after load.
"""
from __future__ import annotations

import asyncio

from utils.logger_helper import logger_helper as logger

QUIET_S = 1.0  # no change to the page for this long: it is drawn
MAX_S = 3.0    # a page that never stops changing

_SETTLED_JS = """new Promise(done => {
  let timer;
  const end = () => { watch.disconnect(); done(true); };
  const watch = new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(end, %d); });
  watch.observe(document, {childList: true, subtree: true, characterData: true});
  timer = setTimeout(end, %d);
  setTimeout(end, %d);
})""" % (QUIET_S * 1000, QUIET_S * 1000, MAX_S * 1000)

_installed = False


async def _settle(session, target_id: str) -> None:
    tab = await session.get_or_create_cdp_session(target_id, focus=False)
    await tab.cdp_client.send.Runtime.evaluate(
        params={"expression": _SETTLED_JS, "awaitPromise": True}, session_id=tab.session_id)


def install() -> bool:
    """Patch browser-use's navigation once. False when it has none to patch."""
    global _installed
    if _installed:
        return True
    try:
        from browser_use.browser.session import BrowserSession
        navigate = BrowserSession._navigate_and_wait
    except Exception as exc:
        logger.warning(f"[page-settle-patch] browser-use navigation not found: {exc}")
        return False

    async def _navigate_and_wait(self, url, target_id, *args, **kwargs):
        status = await navigate(self, url, target_id, *args, **kwargs)
        if str(url).startswith("http"):
            try:
                await asyncio.wait_for(_settle(self, target_id), MAX_S + 1)
            except Exception as exc:  # it navigated on, or hangs: the agent looks at what is there
                logger.debug(f"[page-settle-patch] {type(exc).__name__}: {exc}")
        return status

    BrowserSession._navigate_and_wait = _navigate_and_wait
    _installed = True
    return True
