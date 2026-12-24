"""The agent's first look after a navigation must show a list the page fetches after "load"."""
import http.server
import threading
import time

import pytest

from agent.ec_skills.browser_use_extension import page_settle_patch as ps
from agent.ec_skills.browser_use_extension.fingerprint import fingerprint_browser as fp

PAGE = """<meta charset=utf8><a href=/x>top</a><div id=t>暂无记录</div><script>
addEventListener('load', () => fetch('/api').then(() => { t.textContent = '下载报表' }));
if (location.pathname == '/busy') setInterval(() => t.append('.'), 100)</script>"""


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api":
            time.sleep(0.7)          # the slowest seen on the customer's PC
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE.encode())

    def log_message(self, *a):
        pass


async def test_first_look_shows_the_list_and_a_busy_page_does_not_hold_the_agent():
    try:
        exe = fp.resolve_browser_path({})
    except Exception as e:
        pytest.skip(f"no Chromium here: {e}")
    from browser_use.browser.events import NavigateToUrlEvent
    from browser_use.browser.profile import BrowserProfile
    from browser_use.browser.session import BrowserSession
    assert ps.install() and ps.install()
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    s = BrowserSession(browser_profile=BrowserProfile(headless=True, executable_path=exe, user_data_dir=None,
                                                      enable_default_extensions=False))
    await s.start()
    try:
        for path in ("records", "records?again", "busy"):
            t0 = time.monotonic()
            await s.event_bus.dispatch(NavigateToUrlEvent(url=f"http://127.0.0.1:{site.server_port}/{path}", new_tab=False))
            tab = await s.get_or_create_cdp_session()
            r = await tab.cdp_client.send.Runtime.evaluate(params={"expression": "t.textContent"}, session_id=tab.session_id)
            assert "下载报表" in r["result"]["value"], path
            assert time.monotonic() - t0 < 14  # 0.12 may first wait 8 s for a load event it missed
    finally:
        await s.kill()
        site.shutdown()
