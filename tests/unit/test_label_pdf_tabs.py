"""Which browser tabs may hold a shipping-label PDF (agent/ec_skills/label_utils/pdf_tabs.py)."""
from agent.ec_skills.label_utils.pdf_tabs import is_candidate


def test_label_tabs_are_candidates_and_the_store_admin_is_not():
    assert is_candidate("blob:https://admin.shopify.com/6b1f-label")            # print view's blob
    assert is_candidate("https://cdn.shopify.com/s/files/labels/1001-F1.pdf?sig=x")
    assert is_candidate("https://admin.shopify.com/store/shop1/labels/1001.pdf")
    assert not is_candidate("https://admin.shopify.com/store/shop1/orders/1234567890")
    assert not is_candidate("https://www.etsy.com/your/orders/sold")
    for u in ("", "about:blank", "chrome://newtab/", "chrome-extension://abc/index.html"):
        assert not is_candidate(u)


def test_each_store_s_own_site_is_skipped():
    hosts = ("www.ebay.com",)
    assert not is_candidate("https://www.ebay.com/sh/ord/?filter=status:AWAITING_SHIPMENT", hosts)
    assert is_candidate("https://www.ebay.com/ship/lbl/print/label-1001.pdf", hosts)    # a PDF still counts
    assert not is_candidate("https://sellercentral.amazon.com/orders-v3/mfn/unshipped", ("sellercentral.amazon.com",))


def test_only_shopify_s_label_print_page_is_closed_on_the_admin():
    from agent.ec_skills.label_utils.pdf_tabs import is_label_print_page
    assert is_label_print_page("https://admin.shopify.com/store/shop1/shipping_labels?kind=fulfillment&order=1")
    assert not is_label_print_page("https://admin.shopify.com/store/shop1/orders/1234567890")
    assert not is_label_print_page("https://admin.shopify.com/store/shop1/orders/1/labels/new?shipping_labels=1")
    assert not is_label_print_page("https://www.ebay.com/shipping_labels/1")


def test_the_print_page_is_closed_after_the_label_pdf_is_saved_but_never_the_last_tab(monkeypatch, tmp_path):
    import base64, io, json, sys, types
    from agent.ec_skills.label_utils import pdf_tabs
    print_page = "https://admin.shopify.com/store/shop1/shipping_labels?kind=fulfillment&order=1"
    tabs = [{"id": "a", "type": "page", "url": "https://admin.shopify.com/store/shop1/orders/1"},
            {"id": "p", "type": "page", "url": print_page},
            {"id": "b", "type": "page", "url": "blob:https://admin.shopify.com/label-1",
             "webSocketDebuggerUrl": "ws://x"}]
    closed = []

    def urlopen(url, timeout=0):
        if url.endswith("/json/list"):
            return io.StringIO(json.dumps(tabs))
        closed.append(url.rsplit("/", 1)[-1])
        return io.StringIO("")

    class WS:
        def send(self, _): pass
        def recv(self):
            v = json.dumps({"type": "application/pdf", "b64": base64.b64encode(b"%PDF-1.4").decode()})
            return json.dumps({"id": 1, "result": {"result": {"value": v}}})
        def close(self): pass

    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(create_connection=lambda *a, **k: WS()))
    monkeypatch.setattr(pdf_tabs, "_port_for", lambda _: 9222)
    monkeypatch.setattr(pdf_tabs.urllib.request, "urlopen", urlopen)
    assert len(pdf_tabs.save_pdf_tabs("p1", str(tmp_path), skip_hosts=("admin.shopify.com",))) == 1
    assert closed == ["b", "p"]                      # the PDF tab, then the print page; orders tab stays

    tabs[:] = [{"id": "p", "type": "page", "url": print_page}]
    closed.clear()
    pdf_tabs.save_pdf_tabs("p1", str(tmp_path), skip_hosts=("admin.shopify.com",))
    assert closed == []                              # the only tab: closing it would close the window
