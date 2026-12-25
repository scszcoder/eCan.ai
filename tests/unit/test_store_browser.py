"""StoreBrowser and browser-use 0.x's session, side by side on a real Chromium: what the chat code asks
of a session must come out the same."""
import asyncio
import subprocess
import threading
import time

import pytest

from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp
from agent.ec_skills.browser_use_extension.extension_tools_service import _safe_handler_loop
from agent.ec_skills.store_browser import StoreBrowser

PAGE = "data:text/html,<title>{0}</title><p>{0}</p>"


@pytest.fixture(scope="module")
def address(tmp_path_factory):
    try:
        exe = fp.resolve_browser_path({})
    except Exception as e:
        pytest.skip(f"no Chromium here: {e}")
    port = fp._free_port()
    proc = subprocess.Popen([exe, f"--user-data-dir={tmp_path_factory.mktemp('chrome')}", "--headless=new",
                             f"--remote-debugging-port={port}", "--no-first-run", "--disable-popup-blocking", PAGE.format("first")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while not fp._cdp_version(port):
        if time.monotonic() > deadline or proc.poll() is not None:
            proc.kill()
            pytest.skip("Chromium did not start")
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    fp._browser_close(f"http://127.0.0.1:{port}")
    proc.wait(15)


@pytest.fixture(params=["browser-use 0.x", "StoreBrowser"])
async def session(request, address):
    if request.param == "StoreBrowser":
        s = StoreBrowser(address)
        stop = s.close
    else:
        from browser_use import BrowserSession
        s = BrowserSession(cdp_url=address, keep_alive=True)
        stop = s.stop
    await s.start()
    yield s
    await stop()
    assert fp._cdp_version(int(address.rsplit(":", 1)[1])), "closing the session closed the store's browser"


@pytest.fixture
async def own(address):
    s = StoreBrowser(address)
    await s.start()
    yield s
    await s.close()


async def until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while not (got := check()):
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)
    return got


async def js(session, expression, target_id=None, focus=True):
    tab = await session.get_or_create_cdp_session(target_id=target_id, focus=focus)
    r = await asyncio.wait_for(tab.cdp_client.send.Runtime.evaluate(
        params={"expression": expression, "returnByValue": True}, session_id=tab.session_id), 10)
    return r["result"].get("value")


async def new_tab(session, name):
    """Opened by the page's side of things, not through the session."""
    made = await session.cdp_client.send.Target.createTarget(params={"url": PAGE.format(name)})
    tid = made["targetId"]
    await until(lambda: name in str(getattr(session.session_manager.get_target(tid), "url", "")))
    return tid


async def close_tab(session, tid):
    await session.cdp_client.send.Target.closeTarget(params={"targetId": tid})
    await until(lambda: tid not in session.session_manager.get_all_targets())


async def test_tabs_are_listed_with_their_address(session):
    assert session.cdp_url.startswith("ws://") and session._cdp_client_root is session.cdp_client
    tid = await new_tab(session, "listed")
    tab = session.session_manager.get_all_targets()[tid]
    assert tab.target_type == "page" and "listed" in tab.url
    channel = await session.get_or_create_cdp_session(tid, focus=False)
    await channel.cdp_client.send.Page.navigate(params={"url": PAGE.format("moved")}, session_id=channel.session_id)
    await until(lambda: "moved" in session.session_manager.get_target(tid).url)
    await close_tab(session, tid)


async def test_focus_moves_only_when_asked(session):
    before = session.agent_focus_target_id
    tid = await new_tab(session, "other")
    assert await js(session, "document.title", tid, focus=False) == "other"
    assert session.agent_focus_target_id == before
    assert await js(session, "document.title", tid) == "other"
    assert session.agent_focus_target_id == tid and await js(session, "document.title") == "other"
    await close_tab(session, tid)
    await until(lambda: session.agent_focus_target_id not in (tid, None, ""))
    assert await js(session, "1 + 1") == 2


async def test_going_to_an_address_as_the_listing_tools_do(own):
    session = own
    before = session.agent_focus_target_id
    await session.navigate_to(PAGE.format("opened"), new_tab=True)
    assert session.agent_focus_target_id != before
    assert "opened" in await session.get_current_page_url()
    async with asyncio.timeout(10):
        while await js(session, "document.title") != "opened":
            await asyncio.sleep(0.05)
    await session.navigate_to(PAGE.format("again"))
    await until(lambda: "again" in session.session_manager.get_target(session.agent_focus_target_id).url)
    await close_tab(session, session.agent_focus_target_id)


async def test_unknown_tab_is_an_error(session):
    with pytest.raises(ValueError):
        await session.get_or_create_cdp_session(target_id="nope", focus=False)


async def test_a_dialog_does_not_freeze_the_page(session):
    tid = await new_tab(session, "dialog")
    await asyncio.sleep(0.5)
    assert await js(session, "[confirm('go?'), prompt('name?')]", tid, focus=False) == [True, None]
    await close_tab(session, tid)


async def test_a_lost_connection_comes_back_on_the_same_object(session):
    tid = await new_tab(session, "kept")
    await js(session, "window.mark = 7", tid)
    old = session._cdp_client_root
    old.ws.transport.abort()
    await until(lambda: session._cdp_client_root not in (None, old) and session.session_manager
                and tid in session.session_manager.get_all_targets(), 20)
    assert await js(session, "window.mark", tid) == 7
    await close_tab(session, tid)


async def test_page_object_gives_the_chat_code_nothing(session):
    """Why StoreBrowser.get_current_page may return None."""
    page = await session.get_current_page()
    assert not hasattr(page, "url") and not hasattr(page, "query_selector")


async def test_front_desk_opens_a_customer_tab(session):
    from agent.ec_skills.node_runtime.frontdesk_dispatch import _open_tab_for_session
    opened, url = {}, "data:text/html,customer"
    tid = await _open_tab_for_session(session, url, "c1", opened, "test")
    assert tid and session.session_manager.get_target(tid).url == url
    assert await _open_tab_for_session(session, url, "c1", opened, "test") == tid
    await close_tab(session, tid)


async def test_open_tab_leaves_the_focus_alone(own):
    before = own.agent_focus_target_id
    tid = await own.open_tab(PAGE.format("quiet"))
    assert own.agent_focus_target_id == before and own.get_target(tid)
    await close_tab(own, tid)


async def test_a_page_that_opens_a_window_goes_on(own):
    tid = await own.open_tab(PAGE.format("opener"))
    tabs = set(own.get_all_targets())
    assert await js(own, "!!window.open('about:blank')", tid, focus=False) is True
    popup = (await until(lambda: set(own.get_all_targets()) - tabs)).pop()
    assert await js(own, "document.title", tid, focus=False) == "opener"
    await close_tab(own, popup)
    await close_tab(own, tid)


async def test_use_from_another_event_loop(own):
    """Replies are delivered from a loop of their own."""
    client, got = own.cdp_client, {}

    async def deliver():
        await own.start()
        tid = await own.open_tab(PAGE.format("elsewhere"))
        tab = await own.get_or_create_cdp_session(tid, focus=False)
        r = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(tab.cdp_client.send.Runtime.evaluate(
            params={"expression": "6 * 7"}, session_id=tab.session_id), _safe_handler_loop(tab.cdp_client)))
        got.update(tid=tid, value=r["result"]["value"])
    t = threading.Thread(target=lambda: asyncio.run(deliver()))
    t.start()
    await until(lambda: not t.is_alive(), 20)
    assert got["value"] == 42 and own.cdp_client is client
    await close_tab(own, got["tid"])


async def test_starting_twice_at_once_makes_one_connection(address):
    s = StoreBrowser(address)
    await asyncio.gather(s.start(), s.start())
    first = s.cdp_client
    await s.start()
    assert s.cdp_client is first
    await s.close()
    assert s.cdp_client is None and s.session_manager is None
    await asyncio.sleep(1)
    assert s.cdp_client is None, "it reconnected after close"
    await s.start()
    assert await js(s, "2 + 2") == 4
    await s.close()


async def test_no_browser_is_an_error():
    s = StoreBrowser(f"http://127.0.0.1:{fp._free_port()}")
    with pytest.raises(Exception):
        await s.start()
    assert s.session_manager is None
