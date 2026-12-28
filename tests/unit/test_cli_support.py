"""``ecan support``: the running app does the work; without one, this process does."""
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

import cli.base.app_client as app_client
import gui.ipc.w2p_handlers.debug_log_handler as dlh
import gui.ipc.w2p_handlers.feature_request_handler as frh
from cli.support.commands import _FEATURE_ISSUES, support

DETAIL = "Export the daily chat summary to an Excel file"
BUG = "Clicked send at 14:05 and the reply never appeared"
REQ = {"id": "1", "method": "m"}


@pytest.fixture
def app(monkeypatch):
    """A stand-in for the running app: ``answers[method]`` is a result or an exception."""
    calls, answers = [], {}

    def call(method, params=None, timeout=30.0):
        calls.append((method, params))
        answer = answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(app_client, "call", call)
    call.calls, call.answers = calls, answers
    return call


@pytest.fixture
def cloud(monkeypatch):
    """The direct path's cloud call; ``ctx`` None = not logged in."""
    state = {"ctx": {"owner": "u1", "token": "t"}, "sent": []}
    monkeypatch.setattr("cli.support.commands._use_cli_login", lambda: None)
    monkeypatch.setattr(dlh, "_get_cloud_context", lambda: state["ctx"])
    monkeypatch.setattr(dlh, "_appsync_request", lambda q, ctx, v=None: state["sent"].append(v["input"]) or {
        "data": {"submitFeatureRequest": {"success": True}}})
    return state


@pytest.fixture(autouse=True)
def fresh_output(monkeypatch):
    """The CLI keeps its first output stream; CliRunner closes it after each run."""
    monkeypatch.setattr("cli.base.output._global_output", None)


def run(*args):
    import cli.base.output as output
    output._global_output = None
    return CliRunner().invoke(support, list(args))


FEATURE = ("feature-request", "-t", "Excel export", "-d", DETAIL)


def test_feature_request_goes_through_the_running_app(app, cloud):
    app.answers["submit_feature_request"] = {"sent": True}
    r = run(*FEATURE, "-i", "must_have")
    assert r.exit_code == 0, r.output
    assert app.calls == [("submit_feature_request",
                          {"title": "Excel export", "description": DETAIL, "importance": "must_have"})]
    assert not cloud["sent"]


@pytest.mark.parametrize("no_app", [app_client.AppNotRunning("off"),
                                    app_client.AppCallError("SYSTEM_NOT_READY", "starting")])
def test_feature_request_without_an_app(app, cloud, no_app):
    app.answers["submit_feature_request"] = no_app
    assert run(*FEATURE).exit_code == 0
    assert cloud["sent"][0]["title"] == "Excel export"
    assert run("feature-request", "-t", "x", "-d", "short").exit_code == 2
    cloud["ctx"] = None
    r = run(*FEATURE)
    assert r.exit_code == 1 and "log in" in r.output
    assert len(cloud["sent"]) == 1


def test_an_app_refusal_is_not_sent_again_directly(app, cloud):
    app.answers["submit_feature_request"] = app_client.AppCallError("FEATURE_REQUEST_FAILED", "queue is down")
    r = run(*FEATURE)
    assert r.exit_code == 1 and "queue is down" in r.output and not cloud["sent"]
    app.answers["submit_feature_request"] = app_client.AppCallError("INVALID_PARAMS", "detail_required")
    assert run(*FEATURE).exit_code == 2


@pytest.mark.parametrize("name", ["bug-report", "upload"])
def test_bug_report_through_the_app(app, tmp_path, monkeypatch, name):
    (tmp_path / "shot.png").write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    app.answers.update(validate_bug_description={"status": "ok", "grant": {"zipKey": "k"}},
                       request_log_analysis={"message": "[queued] kept"})
    r = run(name, "-d", BUG, "-a", "shot.png", "-y")
    assert r.exit_code == 0 and "[queued]" not in r.output, r.output
    method, params = app.calls[1]
    assert method == "request_log_analysis" and params["grant"] == {"zipKey": "k"}
    # the app runs in another folder
    assert params["attachments"] == [str((tmp_path / "shot.png").resolve())]


@pytest.mark.parametrize("status,code", [("incomplete", 2), ("rejected", 3)])
def test_a_turned_back_bug_report_uploads_nothing(app, status, code):
    app.answers["validate_bug_description"] = {"status": status, "question": "What broke?", "message": "no"}
    assert run("bug-report", "-d", BUG, "-y").exit_code == code
    assert len(app.calls) == 1


def test_app_handlers_answer_in_the_ipc_shape(cloud, monkeypatch):
    """Both bug-report handlers used to raise TypeError on every call."""
    r = dlh.handle_validate_bug_description(REQ, {"description": "it broke"})
    assert r["status"] == "success" and r["result"]["localIssue"] == "too_short"
    monkeypatch.setattr(dlh, "perform_log_analysis_upload", lambda *a: "done")
    r = dlh.handle_request_log_analysis(REQ, {"description": BUG})      # no skills, as in the GUI
    assert r["result"] == {"message": "done"}

    def boom(*a):
        raise RuntimeError("disk full")
    monkeypatch.setattr(dlh, "perform_log_analysis_upload", boom)
    assert dlh.handle_request_log_analysis(REQ, {})["error"]["message"] == "disk full"

    ok = {"title": "Excel export", "description": DETAIL}
    assert frh.handle_submit_feature_request(REQ, ok)["result"] == {"sent": True}
    assert frh.handle_submit_feature_request(REQ, {**ok, "importance": "x"})["status"] == "error"
    cloud["ctx"] = None
    assert frh.handle_submit_feature_request(REQ, ok)["error"]["code"] == "NOT_LOGGED_IN"


def test_every_input_problem_has_a_cli_message():
    src = Path(frh.__file__).read_text(encoding="utf-8")
    assert set(re.findall(r'return "(\w+)"', src)) == set(_FEATURE_ISSUES)
    assert str(frh.TITLE_MAX) in _FEATURE_ISSUES["title_too_long"]
    assert str(frh.DESCRIPTION_MAX) in _FEATURE_ISSUES["detail_too_long"]
