"""Help → About eCan says which build is running, in either UI language."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

import gui.messages as messages
from gui.dialogs.about_dialog import AboutDialog


@pytest.mark.parametrize("lang", ["zh-CN", "en-US"])
@pytest.mark.parametrize("app_id,mark,site,publisher", [
    ("intl", "US", "https://www.ecan.ai", "eCan.AI Inc."),
    ("cn", "CN", "https://www.fastprecisiontech.com", "eCan.AI Team")])
def test_about_shows_the_edition(monkeypatch, app_id, mark, site, publisher, lang):
    app = QApplication.instance() or QApplication([])
    menu = messages.MenuMessages()
    menu.current_lang = lang
    monkeypatch.setattr(messages, "_menu_messages", menu)
    monkeypatch.setenv("ECAN_APP_ID", app_id)
    dlg = AboutDialog(version="1.2.3")
    assert mark in dlg.findChild(QLabel, "editionLabel").text()
    assert f'href="{site}"' in dlg.findChild(QLabel, "linkLabel").text()
    assert dlg.findChild(QLabel, "publisherLabel").text() == publisher
