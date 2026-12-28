"""Browser startup must leave the port usable when a waiter is cancelled."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.ec_skills.browser_node.session import BrowserSessionManager


def test_cancelled_waiter_does_not_take_the_startup_lock():
    manager = BrowserSessionManager(SimpleNamespace(browser_driver="native"))
    session = SimpleNamespace(id="test", start=AsyncMock())
    browser = SimpleNamespace(browser_session=session, cdp_port=9222)
    lock = threading.Lock()

    async def cancel_waiter():
        loop = asyncio.get_running_loop()
        attempted = asyncio.Event()

        def acquire(*args, **kwargs):
            loop.call_soon_threadsafe(attempted.set)
            return lock.acquire(*args, **kwargs)

        manager._start_locks[9222] = SimpleNamespace(acquire=acquire, release=lock.release)
        with lock:
            waiter = asyncio.create_task(manager._start_session_locked(browser, "node:test"))
            await asyncio.wait_for(attempted.wait(), timeout=2)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter

    # asyncio.run joins any executor threads before we check the lock.
    asyncio.run(cancel_waiter())
    assert not lock.locked()
    session.start.assert_not_awaited()


async def test_waiter_rechecks_session_after_acquiring_port():
    manager = BrowserSessionManager(SimpleNamespace(browser_driver="native"))
    session = SimpleNamespace(id="test", start=AsyncMock())
    browser = SimpleNamespace(browser_session=session, cdp_port=9222)
    lock = manager._start_locks[9222] = threading.Lock()

    with lock:
        waiter = asyncio.create_task(manager._start_session_locked(browser, "node:test"))
        await asyncio.sleep(0)
        assert not waiter.done()
        session._cdp_client_root = object()

    await asyncio.wait_for(waiter, timeout=2)
    session.start.assert_not_awaited()
    assert not lock.locked()
