"""Help → Feature Request: the user describes a feature they would like to see.

The text goes to the cloud (``submitFeatureRequest``), which files it as a
GitHub issue; the app holds no GitHub credential. Unlike Report Bug nothing
else is sent: no logs, no skills. Server half: docs/FEATURE_REQUEST_SERVER_CONTRACT.md.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QRadioButton, QTextEdit, QVBoxLayout,
)

from gui.ipc.w2p_handlers.feature_request_handler import (
    DESCRIPTION_MAX, IMPORTANCE, TITLE_MAX, NotLoggedIn, feature_request_issue, submit_feature_request,
)
from gui.messages import get_message as _t
from utils.logger_helper import logger_helper as logger


class _SubmitWorker(QThread):
    done = Signal(object)   # None, or the exception

    def __init__(self, *args):
        super().__init__()
        self._args = args

    def run(self):
        try:
            submit_feature_request(*self._args)
            self.done.emit(None)
        except Exception as exc:
            logger.warning(f"[FeatureRequest] not sent: {exc}")
            self.done.emit(exc)


class FeatureRequestDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: _SubmitWorker | None = None
        self.setWindowTitle(_t("feature_request").rstrip(". "))
        self.setMinimumSize(520, 460)
        self.setWindowFlags(Qt.Dialog | Qt.WindowCloseButtonHint)
        self._setup_ui()
        self.setStyleSheet(_STYLE)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(10)

        intro = QLabel(_t("fr_desc"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        layout.addWidget(self._section_label("fr_title_label"))
        self._title_edit = QLineEdit()
        self._title_edit.setMaxLength(TITLE_MAX)
        self._title_edit.setPlaceholderText(_t("fr_title_placeholder"))
        layout.addWidget(self._title_edit)

        layout.addWidget(self._section_label("fr_detail_label"))
        self._detail_edit = QTextEdit()
        self._detail_edit.setAcceptRichText(False)
        self._detail_edit.setPlaceholderText(_t("fr_detail_placeholder"))
        layout.addWidget(self._detail_edit, stretch=1)

        layout.addWidget(self._section_label("fr_importance_label"))
        row = QHBoxLayout()
        row.setSpacing(16)
        self._importance_group = QButtonGroup(self)
        for i, code in enumerate(IMPORTANCE):
            rb = QRadioButton(_t(f"fr_importance_{code}"))
            rb.setChecked(code == "important")
            self._importance_group.addButton(rb, i)
            row.addWidget(rb)
        row.addStretch()
        layout.addLayout(row)

        self._note = QLabel("")
        self._note.setObjectName("note")
        self._note.setWordWrap(True)
        self._note.hide()
        layout.addWidget(self._note)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setFixedHeight(6)
        self._progress.hide()
        layout.addWidget(self._progress)

        buttons = QHBoxLayout()
        buttons.addStretch()
        self._submit_btn = QPushButton(_t("fr_submit"))
        self._submit_btn.setObjectName("primaryBtn")
        self._submit_btn.clicked.connect(self._on_submit)
        self._cancel_btn = QPushButton(_t("rla_cancel"))
        self._cancel_btn.clicked.connect(self.reject)
        for btn in (self._submit_btn, self._cancel_btn):
            btn.setFixedSize(110, 32)
            buttons.addWidget(btn)
        layout.addLayout(buttons)

    @staticmethod
    def _section_label(key: str) -> QLabel:
        label = QLabel(_t(key))
        label.setObjectName("sectionLabel")
        return label

    def _show_note(self, text: str):
        self._note.setText(text)
        self._note.show()

    def _set_busy(self, busy: bool):
        for w in (self._title_edit, self._detail_edit, self._submit_btn, self._cancel_btn):
            w.setEnabled(not busy)
        self._progress.setVisible(busy)

    def _on_submit(self):
        title = self._title_edit.text().strip()
        detail = self._detail_edit.toPlainText().strip()
        issue = feature_request_issue(title, detail)
        if issue:
            self._show_note(_t(f"fr_{issue}", n=DESCRIPTION_MAX))
            (self._title_edit if issue.startswith("title") else self._detail_edit).setFocus()
            return
        self._note.hide()
        self._set_busy(True)
        self._worker = _SubmitWorker(title, detail, IMPORTANCE[self._importance_group.checkedId()])
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_done(self, error):
        self._worker.wait()   # it has emitted its result; never drop a live QThread
        self._set_busy(False)
        if error is None:
            QMessageBox.information(self, _t("fr_sent_title"), _t("fr_sent_msg"))
            self.accept()
            return
        # The text stays in the form, so the user can simply submit again.
        self._show_note(_t("fr_login_required") if isinstance(error, NotLoggedIn)
                        else _t("fr_failed_msg", error=str(error)))

    def reject(self):
        # Also reached by Esc and the window's X: destroying a running QThread crashes Qt.
        if self._worker and self._worker.isRunning():
            return
        super().reject()


# Same look as the Report Bug dialog.
_STYLE = """
QDialog { background-color: #1e2936; }
QLabel, QRadioButton { color: #e6edf3; font-size: 13px; }
QRadioButton::indicator {
    width: 12px; height: 12px; border: 1px solid #8b949e; border-radius: 7px; background-color: #161b22;
}
QRadioButton::indicator:checked { background-color: #1f6feb; border-color: #e6edf3; }
QLabel#sectionLabel { font-weight: 600; }
QLabel#note {
    color: #e3b341; font-size: 12px; background-color: #2b2213;
    border: 1px solid #5c4813; border-radius: 6px; padding: 8px;
}
QLineEdit, QTextEdit {
    background-color: #161b22; color: #e6edf3; border: 1px solid #30363d;
    border-radius: 6px; font-size: 13px; padding: 6px;
}
QPushButton {
    background-color: #21262d; color: #c9d1d9; border: 1px solid #30363d;
    border-radius: 6px; font-size: 13px;
}
QPushButton:hover { background-color: #30363d; }
QPushButton#primaryBtn { background-color: #238636; color: white; border: none; font-weight: 600; }
QPushButton#primaryBtn:hover { background-color: #2ea043; }
QPushButton:disabled, QPushButton#primaryBtn:disabled { background-color: #3d4448; color: #6e7681; }
QProgressBar { background-color: #21262d; border: none; border-radius: 3px; }
QProgressBar::chunk { background-color: #1f6feb; border-radius: 3px; }
"""
