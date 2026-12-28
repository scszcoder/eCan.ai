"""Help → Feature Request: what is sent, and that a failure never loses the text."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

import gui.dialogs.feature_request_dialog as frd
import gui.ipc.w2p_handlers.debug_log_handler as dlh
from gui.messages import MenuMessages

DETAIL = "Export the daily chat summary to an Excel file"


@pytest.fixture
def cloud(monkeypatch):
    """Logged in, with a settable cloud answer; records the variables sent."""
    state = {"resp": {"data": {"submitFeatureRequest": {"success": True}}}, "sent": [], "delay": 0}

    def fake(query, ctx, variables):
        time.sleep(state["delay"])
        assert "submitFeatureRequest" in query
        state["sent"].append(variables["input"])
        return state["resp"]

    monkeypatch.setattr(dlh, "_get_cloud_context", lambda: {"owner": "u1", "token": "t"})
    monkeypatch.setattr(dlh, "_appsync_request", fake)
    return state


@pytest.fixture
def dialog(monkeypatch):
    app = QApplication.instance() or QApplication([])
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: shown.append(a[2]))
    dlg = frd.FeatureRequestDialog()
    dlg.shown = shown
    dlg.show()

    def submit(title="Excel export", detail=DETAIL):
        dlg._title_edit.setText(title)
        dlg._detail_edit.setPlainText(detail)
        dlg._submit_btn.click()

    def finish():
        deadline = time.time() + 5
        while dlg._progress.isVisible() and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert not dlg._progress.isVisible()

    dlg.submit, dlg.finish = submit, finish
    yield dlg
    if dlg._worker:
        dlg._worker.wait(5000)
    dlg.deleteLater()


def test_submit_sends_the_form_and_closes(dialog, cloud):
    dialog.submit()
    dialog.finish()
    sent = cloud["sent"][0]
    assert (sent["title"], sent["description"], sent["importance"]) == ("Excel export", DETAIL, "important")
    assert set(sent) == {"title", "description", "importance", "appVersion"}
    assert dialog.shown and dialog.result() == frd.QDialog.Accepted


@pytest.mark.parametrize("title,detail", [("", DETAIL), ("Excel", ""), ("Excel", "export"),
                                          ("Excel", "x" * (frd.DESCRIPTION_MAX + 1))])
def test_unusable_input_never_reaches_the_cloud(dialog, cloud, title, detail):
    dialog.submit(title, detail)
    assert not cloud["sent"] and dialog._worker is None and dialog._note.isVisible()


@pytest.mark.parametrize("resp", [
    {"errors": [{"message": "Cannot query field 'submitFeatureRequest'"}]},   # not deployed yet
    {"data": {"submitFeatureRequest": {"success": False, "message": "queue is down"}}},
    {"data": {"submitFeatureRequest": None}},
])
def test_a_failure_says_so_and_keeps_the_text(dialog, cloud, resp):
    cloud["resp"] = resp
    dialog.submit()
    dialog.finish()
    assert dialog.isVisible() and dialog._note.isVisible() and not dialog.shown
    assert dialog._detail_edit.toPlainText() == DETAIL and dialog._submit_btn.isEnabled()


def test_logged_out_asks_for_a_login(dialog, cloud, monkeypatch):
    monkeypatch.setattr(dlh, "_get_cloud_context", lambda: None)
    dialog.submit()
    dialog.finish()
    assert dialog._note.text() == frd._t("fr_login_required")


def test_cannot_be_closed_while_sending(dialog, cloud):
    cloud["delay"] = 0.3
    dialog.submit()
    dialog.reject()
    dialog.close()
    assert dialog.isVisible()
    dialog.finish()
    assert dialog.shown


def test_strings_exist_in_every_language():
    keys = {lang: {k for k in m if k.startswith("fr_") or k == "feature_request"}
            for lang, m in MenuMessages.MESSAGES.items()}
    assert len(set(map(frozenset, keys.values()))) == 1 and keys["zh-CN"]
    assert MenuMessages.MESSAGES["zh-CN"]["feature_request"].startswith("新功能请求")
    assert MenuMessages.MESSAGES["en-US"]["feature_request"].startswith("Feature Request")
