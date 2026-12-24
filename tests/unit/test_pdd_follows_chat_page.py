"""KEN 2026-12-24: 拼多多 was signed out when the observer started, so it sat on the login page. The chat
page opened in another tab and was closed as a duplicate, the observer ended with its own tab, and for the
rest of the day the page monitor answered our own replies. Replayed here in a real Chromium against a
stand-in for the site."""
import asyncio
import http.server
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp
from agent.ec_skills.browser_use_extension.hooks.external.pdd_chat import dom, system_message_filter, ws_observer as wo, ws_session
from agent.ec_skills.store_browser import StoreBrowser

LOGIN = "http://{0}/login/?redirectUrl=http%3A%2F%2F{0}%2Fchat-merchant%2F"
CHAT = "http://{0}/chat-merchant/index.html"
ROW = """<div class="chat-item-box" data-random="{0}-0-{2}"><span class="nickname-span">x***</span>
<span class="chat-message-content">{1}</span></div>"""


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        chat = self.path.startswith("/chat-merchant")
        self.wfile.write((ROW.format("U1", "在吗", "unTimeout") + ROW.format("U2", "您好，在的", "replied")
                          if chat else "login").encode())

    def log_message(self, *a):
        pass


@pytest.fixture
async def browser(tmp_path, monkeypatch):
    try:
        exe = fp.resolve_browser_path({})
    except Exception as e:
        pytest.skip(f"no Chromium here: {e}")
    monkeypatch.setattr(wo, "LIST_CHECK_S", 0.3)
    monkeypatch.setattr(wo, "_report_status", lambda **k: None)
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{site.server_port}"
    monkeypatch.setattr(dom, "CHAT_URL_MARKER", f"{host}/chat-merchant")
    port = fp._free_port()
    proc = subprocess.Popen(
        [exe, f"--user-data-dir={tmp_path}", "--headless=new", f"--remote-debugging-port={port}", "--no-first-run",
         LOGIN.format(host)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await until(lambda: fp._cdp_version(port), 30)
    b = StoreBrowser(f"http://127.0.0.1:{port}")
    await b.start()
    await until(lambda: any("/login/" in t.url for t in b.get_all_targets().values()))
    b.chat_url = CHAT.format(host)
    yield b
    await b.close()
    fp._browser_close(f"http://127.0.0.1:{port}")
    proc.wait(15)
    site.shutdown()


async def until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while not (got := check()):
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)
    return got


async def show(browser, tid, uid, text, group):
    tab = await browser.get_or_create_cdp_session(tid, focus=False)
    await tab.cdp_client.send.Runtime.evaluate(
        params={"expression": f"document.body.innerHTML = `{ROW.format(uid, text, group)}`"}, session_id=tab.session_id)


async def test_observer_moves_from_the_login_page_to_the_chat_page(browser):
    got, login = [], browser.agent_focus_target_id
    shop = SimpleNamespace(cdp_url=browser.cdp_url)
    client = await wo.start_ws_shadow_observer(shop, login, "新消息", got.append)
    try:
        chat = await browser.open_tab(browser.chat_url)
        await until(lambda: got)
        assert [(i["customer_id"], i["last_message"]) for i in got] == [("U1", "在吗")], "only the waiting customer"
        await browser.cdp_client.send.Target.closeTarget(params={"targetId": login})
        await asyncio.sleep(1)
        assert list(browser.get_all_targets()) == [chat] and ws_session.is_dispatch_live(shop)

        await show(browser, chat, "U1", "您好，在的，请问有什么可以帮您？", "replied")   # our own answer
        await asyncio.sleep(1)
        await show(browser, chat, "U3", "可以退吗", "unTimeout")
        await until(lambda: len(got) > 1)
        await asyncio.sleep(0.7)
        assert [i["last_message"] for i in got] == ["在吗", "可以退吗"]
    finally:
        await wo.stop_ws_shadow_observer(client)
    assert not ws_session.is_dispatch_live(shop) and not wo._LIVE_BY_TAB


async def test_chat_tab_closed_and_opened_again(browser):
    got = []
    first = await browser.open_tab(browser.chat_url)
    shop = SimpleNamespace(cdp_url=browser.cdp_url)
    client = await wo.start_ws_shadow_observer(shop, first, "新消息", got.append)
    try:
        await browser.cdp_client.send.Target.closeTarget(params={"targetId": first})
        await asyncio.sleep(1)
        assert ws_session.is_dispatch_live(shop), "the page monitor must not take over"
        second = await browser.open_tab(browser.chat_url)
        await show(browser, second, "U4", "有货吗", "unTimeout")
        await until(lambda: any(i["customer_id"] == "U4" for i in got))
        assert [k[1] for k in wo._LIVE_BY_TAB] == [second]
    finally:
        await wo.stop_ws_shadow_observer(client)


def test_the_platforms_own_notice_is_no_customer_message():
    notice = "您接待过此消费者，为避免插嘴、抢答，机器人已暂停接待，>>点此【立即恢复接待】<<"
    assert system_message_filter.first_system_row_match({"last_message": notice}) == "robot_paused_notice"
