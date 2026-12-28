"""Send a user's feature request to the cloud, which files it as a GitHub issue.

One code path for Help → Feature Request and ``ecan support feature-request``.
The app holds no GitHub credential. Server half: docs/FEATURE_REQUEST_SERVER_CONTRACT.md.

IPC method:
  submit_feature_request  params: { title, description, importance? } -> { sent: true }
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from gui.ipc.registry import IPCHandlerRegistry
from gui.ipc.types import IPCRequest, IPCResponse, create_error_response, create_success_response
from gui.ipc.w2p_handlers import debug_log_handler as _cloud
from utils.logger_helper import logger_helper as logger

TITLE_MAX = 120
DESCRIPTION_MAX = 20000
IMPORTANCE = ("must_have", "important", "nice_to_have")   # sent as is

_SUBMIT_MUTATION = """
mutation SubmitFeatureRequest($input: FeatureRequestInput!) {
  submitFeatureRequest(input: $input) {
    success
    message
  }
}
"""


class NotLoggedIn(RuntimeError):
    pass


def feature_request_issue(title: str, description: str) -> Optional[str]:
    """What is wrong with the text, or None: 'title_required' | 'title_too_long'
    | 'detail_required' | 'detail_too_long'."""
    if not title.strip():
        return "title_required"
    if len(title.strip()) > TITLE_MAX:
        return "title_too_long"
    if _cloud.local_description_issue(description):
        return "detail_required"
    if len(description.strip()) > DESCRIPTION_MAX:
        return "detail_too_long"
    return None


def submit_feature_request(title: str, description: str, importance: str) -> None:
    """Send one request to the cloud. Raises when it was not accepted."""
    from config.app_info import app_info

    ctx = _cloud._get_cloud_context()
    if not ctx:
        raise NotLoggedIn("Not logged in to eCan.")
    resp = _cloud._appsync_request(_SUBMIT_MUTATION, ctx, {"input": {
        "title": title.strip(), "description": description.strip(), "importance": importance,
        "appVersion": str(app_info.version or ""),
    }})
    if resp.get("errors"):
        raise RuntimeError(resp["errors"][0].get("message") or "submitFeatureRequest failed")
    result = (resp.get("data") or {}).get("submitFeatureRequest") or {}
    if not result.get("success"):
        raise RuntimeError(result.get("message") or "submitFeatureRequest was not accepted")
    logger.info(f"[FeatureRequest] sent (desc_len={len(description)}, importance={importance})")


@IPCHandlerRegistry.background_handler("submit_feature_request")
def handle_submit_feature_request(request: IPCRequest, params: Optional[Dict[str, Any]]) -> IPCResponse:
    p = params or {}
    title, description = str(p.get("title") or ""), str(p.get("description") or "")
    importance = p.get("importance") or "important"
    issue = feature_request_issue(title, description)
    if issue or importance not in IMPORTANCE:
        return create_error_response(request, "INVALID_PARAMS", issue or "unknown importance")
    try:
        submit_feature_request(title, description, importance)
        return create_success_response(request, {"sent": True})
    except NotLoggedIn as exc:
        return create_error_response(request, "NOT_LOGGED_IN", str(exc))
    except Exception as exc:
        logger.warning(f"[FeatureRequest] not sent: {exc}")
        return create_error_response(request, "FEATURE_REQUEST_FAILED", str(exc))
