"""bubus runs every EventBus's events under one process-wide lock. After a restart on
2026-12-04 TikTok's session start hung in a TabCreatedEvent handler waiting on its browser,
and Shopify's start on a healthy browser timed out behind it. A start that is given up on
must let go of its bus so other stores' starts can run."""
import asyncio

import pytest
from bubus import BaseEvent, EventBus

from agent.ec_skills.browser_node import build_helpers as bh


class PingEvent(BaseEvent):
    pass


class _FakeCDP:
    def __init__(self, pending):
        self.pending = pending
        self.stopped = False

    async def stop(self):
        self.stopped = True
        if not self.pending.done():
            self.pending.set_exception(ConnectionError("Client is stopping"))


class _Session:
    def __init__(self, bus, cdp):
        self.event_bus = bus
        self._cdp_client_root = cdp


async def _stuck_bus_and_healthy_bus():
    never = asyncio.get_running_loop().create_future()

    async def hang(_event):
        await never

    stuck = EventBus(name="StuckStore")
    stuck.on(PingEvent, hang)
    healthy = EventBus(name="HealthyStore")
    ran = asyncio.Event()

    async def answer(_event):
        ran.set()

    healthy.on(PingEvent, answer)
    stuck.dispatch(PingEvent())
    await asyncio.sleep(0.05)
    healthy.dispatch(PingEvent())
    return stuck, healthy, ran, never


def test_a_hung_bus_blocks_another_stores_bus():
    asyncio.run(_hung_bus_blocks())


async def _hung_bus_blocks():
    stuck, healthy, ran, never = await _stuck_bus_and_healthy_bus()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ran.wait(), 0.5)
    never.cancel()
    await stuck.stop(timeout=0, clear=True)
    await healthy.stop(timeout=0, clear=True)


def test_giving_up_on_a_start_frees_the_other_stores():
    asyncio.run(_giving_up_frees())


async def _giving_up_frees():
    stuck, healthy, ran, never = await _stuck_bus_and_healthy_bus()
    cdp = _FakeCDP(never)
    start = asyncio.create_task(asyncio.sleep(3600))

    await bh.release_unstarted_session(_Session(stuck, cdp), start)

    await asyncio.wait_for(ran.wait(), 2)
    assert cdp.stopped
    await asyncio.sleep(0)
    assert start.cancelled()
    await healthy.stop(timeout=0, clear=True)
