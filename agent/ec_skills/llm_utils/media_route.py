"""Where an LLM call that carries images / video goes, and on which model.

The llm-proxy's normal route (/api/llm-proxy) sits behind the CloudBase gateway,
which refuses request bodies above ~100 KB (HTTP 413 EXCEED_MAX_PAYLOAD_SIZE): a
buyer's photo of a damaged item (0.5-3 MB) never reached the model. The direct
web-function route (/api/llm-proxy-b) takes ~6 MB and serves the same
/v1/chat/completions (checked 2026-10-21: a 91 KB screenshot -> 413 on the
normal route, answered in 2.7 s on the direct one).

Media turns also switch to a vision model: the Q&A's fast text model does see a
small image, but a vision model reads detail (damage, labels) better.

Env: ECAN_MEDIA_MODEL (default qwen3-vl-plus), ECAN_MEDIA_LLM_URL (full base URL
override), ECAN_MEDIA_ROUTE=0 keeps the node's own host and model.
"""
from __future__ import annotations

import os
from typing import Tuple

from utils.logger_helper import logger_helper as logger

DEFAULT_MEDIA_MODEL = "qwen3-vl-plus"


# Bodies above this go to the direct route (the gateway refuses ~100 KB).
NORMAL_ROUTE_MAX_BYTES = 90 * 1024


def direct_route(host: str) -> str:
    """*host* on the direct web-function route (/api/llm-proxy-b); other hosts unchanged."""
    h = (host or "").rstrip("/")
    if "/api/llm-proxy/" in h + "/":
        h = (h + "/").replace("/api/llm-proxy/", "/api/llm-proxy-b/", 1).rstrip("/")
    return h


def proxy_media_endpoint(endpoint: str) -> str:
    """The llm-proxy *endpoint* (no ``/v1``) a media call built by
    ``create_lambda_proxy_langchain`` uses, which appends ``/v1`` itself. The same
    choice as ``media_route``, made on the proxy the user's token belongs to: a
    node's apiHost may name another host. An endpoint with no direct route
    (intl's Lambda URL) is unchanged."""
    if os.environ.get("ECAN_MEDIA_ROUTE", "1") == "0":
        return endpoint
    route = os.environ.get("ECAN_MEDIA_LLM_URL", "").strip() or direct_route(endpoint)
    return route.rstrip("/").removesuffix("/v1")


def _gateway_models():
    """``{model_id: capabilities}`` the eCanAI proxy serves (``GET /models``,
    cached), or None when it can't be asked."""
    try:
        from agent.ec_skills.media.proxy_media_client import ProxyMediaClient
        client = ProxyMediaClient.from_ecanai()
        try:
            return client.get_model_capabilities()
        finally:
            client.close()
    except Exception:
        return None


def _takes_images(caps: dict) -> bool:
    return "image" in ((caps or {}).get("input") or [])


def media_route(host: str, model: str) -> Tuple[str, str]:
    """(host, model) for an eCanAI call carrying media."""
    if os.environ.get("ECAN_MEDIA_ROUTE", "1") == "0":
        return host, model
    media_model = os.environ.get("ECAN_MEDIA_MODEL", "").strip()
    # Not every proxy serves the default vision model: on 2026-11-16 the intl one
    # answered "model `qwen3-vl-plus` does not exist" (404) for every image turn.
    # There a model it lists as taking images is used: the node's own, else the first.
    served = None if media_model else _gateway_models()
    media_model = media_model or DEFAULT_MEDIA_MODEL
    if served and media_model not in served:
        vision = [m for m, caps in served.items() if _takes_images(caps)]
        pick = model if model in vision else (vision[0] if vision else model)
        logger.warning(f"[media_route] proxy does not serve {media_model!r}; media turn "
                       f"goes to {pick!r} (image models served: {vision})")
        media_model = pick or media_model
    override = os.environ.get("ECAN_MEDIA_LLM_URL", "").strip()
    if override:
        return override, media_model
    return direct_route(host), media_model
