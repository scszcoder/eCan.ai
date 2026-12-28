#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Support commands — bug report and feature request.

Same actions as the GUI's Help → Report Bug and Help → Feature Request.

When eCan is running, the app does the work (cli/base/app_client.py): it is
already signed in, WeChat accounts included. When it is not, the same code runs
in this process with the CLI's own login (``ECAN_CLI_AUTH_TOKEN``, set by the app
for its subprocesses, else the ``ecan auth login`` session).

A bug report packs the description, attachments, the selected skills + their
prompts and the whole runlogs folder. Its description goes through the same
server-side intake gate as the GUI: one the server can't act on comes back as
"incomplete" (exit 2, with the follow-up question on stderr) or "rejected"
(exit 3) and nothing is packaged or uploaded. An agent driving this should
answer the question and re-run with a fuller --description.
"""

import copy
import os
import sys
from pathlib import Path

import click

from ..base.context import get_context
from ..base.output import get_output

# The app is up but cannot serve yet (starting, or nobody is signed in).
_APP_NOT_READY = ("SYSTEM_NOT_READY", "MAIN_WINDOW_NOT_AVAILABLE")
_UPLOAD_TIMEOUT_S = 3600     # packaging plus a retried upload of the logs


@click.group()
def support():
    """Report a bug or request a feature."""


def _ask_app(method, params, timeout=90.0):
    """(True, result) from the running app, (False, None) when there is no app to ask."""
    from ..base.app_client import AppCallError, AppNotRunning, call
    try:
        return True, call(method, params, timeout=timeout)
    except AppNotRunning:
        return False, None
    except AppCallError as e:
        if e.code in _APP_NOT_READY:
            return False, None
        raise


def _use_cli_login():
    """Bridge the CLI session token into the env fallback the handlers read."""
    ctx = get_context()
    if not os.environ.get("ECAN_CLI_AUTH_TOKEN"):
        sess = ctx.session or {}
        tok = sess.get("token") or sess.get("access_token") or sess.get("accessToken")
        if tok:
            os.environ["ECAN_CLI_AUTH_TOKEN"] = str(tok)
    if ctx.username and not os.environ.get("ECAN_CLI_USER"):
        os.environ["ECAN_CLI_USER"] = str(ctx.username)


def _read_description(description, description_file, prompt):
    if description_file:
        description = Path(description_file).read_text(encoding='utf-8')
    if not description and sys.stdin.isatty():
        description = click.prompt(prompt)
    return (description or '').strip()


@support.command('bug-report')
@click.option('--description', '-d', default='',
              help='Problem description (saved to current_issues.md). Include the time it happened '
                   '(24-hour, e.g. 14:05) — the analyser windows the logs around it, and they rotate.')
@click.option('--description-file', '-D', 'description_file',
              type=click.Path(exists=True), help='Read the description from a UTF-8 file.')
@click.option('--attach', '-a', 'attachments', multiple=True,
              type=click.Path(exists=True), help='Attach a screenshot / recording (repeatable).')
@click.option('--skill', '-s', 'skill_ids', multiple=True, help='Skill id to include (repeatable).')
@click.option('--yes', '-y', is_flag=True, help='Skip the confirmation prompt.')
def bug_report(description, description_file, attachments, skill_ids, yes):
    """Report a bug: upload a description and the logs to support. WRITE command.

    Exit codes: 0 uploaded, 1 error, 2 description incomplete (see stderr for the
    follow-up question), 3 report rejected.
    """
    out = get_output()

    description = _read_description(description, description_file,
                                    "What went wrong, and when (24-hour time)")
    if not description:
        out.error("A problem description is required (use --description or --description-file).")
        raise SystemExit(1)

    # The app has its own working directory: send it full paths.
    attachments = [str(Path(a).resolve()) for a in attachments]
    skill_ids = list(skill_ids)

    if not yes:
        out.info(f"About to upload: description ({len(description)} chars), "
                 f"{len(attachments)} attachment(s), {len(skill_ids)} skill(s), "
                 f"and the full runlogs folder.")
        if not click.confirm("Proceed?", default=True):
            out.info("Cancelled.")
            return

    # Intake gate first. Nothing is packaged until it says ok.
    try:
        via_app, verdict = _ask_app("validate_bug_description",
                                    {"description": description, "skillIds": skill_ids})
        if not via_app:
            _use_cli_login()
            from gui.ipc.w2p_handlers.debug_log_handler import (
                local_description_issue, validate_bug_description)
            # Local pre-check first — no server round-trip for an obviously thin report.
            issue = local_description_issue(description)
            verdict = ({"status": "incomplete", "localIssue": issue} if issue
                       else validate_bug_description(description, skill_ids))
    except Exception as e:
        out.error(f"Description check failed: {e}")
        raise SystemExit(1)

    status = verdict.get("status") or "rejected"
    if status == "incomplete":
        out.error(verdict.get("question")
                  or "More detail needed: say what you were doing, what you expected, "
                     "and what actually happened.")
        raise SystemExit(2)
    if status not in ("ok", "offline"):          # offline: saved, uploads by itself later
        out.error(verdict.get("message") or "Report not accepted.")
        raise SystemExit(3)

    out.info("Packaging and uploading; this can take a few minutes...")
    grant = verdict.get("grant") or None
    try:
        if via_app:
            from ..base.app_client import call
            result = call("request_log_analysis",
                          {"skillIds": skill_ids, "description": description,
                           "attachments": attachments, "grant": grant},
                          timeout=_UPLOAD_TIMEOUT_S) or {}
            if result.get("status"):             # turned back after all (the grant had expired)
                raise RuntimeError(result.get("question") or result.get("message") or "not accepted")
            message = result.get("message")
        else:
            from gui.ipc.w2p_handlers.debug_log_handler import perform_log_analysis_upload
            message = perform_log_analysis_upload(skill_ids, description, attachments, grant)
    except Exception as e:
        out.error(f"Upload failed: {e}")
        raise SystemExit(1)
    # A report kept for a later upload is marked "[queued] " (debug_log_handler.QUEUED_MARK).
    out.success((message or "Debug package uploaded successfully.").replace("[queued] ", "", 1))


# The command's earlier name.
_upload = copy.copy(bug_report)
_upload.hidden = True
support.add_command(_upload, 'upload')


_FEATURE_ISSUES = {
    "title_required": "Name the feature in one line (--title).",
    "title_too_long": "The title is too long (at most 120 characters); put the rest in --description.",
    "detail_required": "Describe the feature in a bit more detail (--description or --description-file).",
    "detail_too_long": "The description is too long (at most 20000 characters).",
}


@support.command('feature-request')
@click.option('--title', '-t', default='', help='The feature in one line.')
@click.option('--description', '-d', default='', help='What it should do, and what you would use it for.')
@click.option('--description-file', '-D', 'description_file',
              type=click.Path(exists=True), help='Read the description from a UTF-8 file.')
@click.option('--importance', '-i', default='important', show_default=True,
              type=click.Choice(['must_have', 'important', 'nice_to_have']))
def feature_request(title, description, description_file, importance):
    """Request a feature. No logs or files are sent. WRITE command.

    Exit codes: 0 sent, 1 not sent, 2 the title or description needs work.
    """
    out = get_output()
    if not title and sys.stdin.isatty():
        title = click.prompt("Feature in one line")
    title = title.strip()
    description = _read_description(description, description_file, "Description")

    issue = None
    try:
        via_app, _ = _ask_app("submit_feature_request", {
            "title": title, "description": description, "importance": importance})
        if not via_app:
            _use_cli_login()
            from gui.ipc.w2p_handlers.feature_request_handler import (
                feature_request_issue, submit_feature_request)
            issue = feature_request_issue(title, description)
            if not issue:
                submit_feature_request(title, description, importance)
    except Exception as e:
        issue = str(e) if str(e) in _FEATURE_ISSUES else None
        if not issue:
            hint = " Start eCan and log in, then try again." if "ot logged in" in str(e) else ""
            out.error(f"Feature request not sent: {e}{hint}")
            raise SystemExit(1)
    if issue:
        out.error(_FEATURE_ISSUES[issue])
        raise SystemExit(2)
    out.success("Feature request sent. Thank you!")
