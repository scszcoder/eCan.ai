"""
Lambda Proxy LLM for browser-use — implements browser-use's BaseChatModel protocol.

Routes LLM calls through an AWS Lambda Function URL. The Lambda holds the real
API keys and does per-user token accounting. Supports streaming responses to
avoid Lambda's 30s synchronous timeout.

Usage:
    llm = ChatLambdaProxy(
        provider="openai",
        model="gpt-4o",
        user_id="user@example.com",
        lambda_endpoint="https://xxx.lambda-url.us-east-1.on.aws",
        auth_token="cognito-id-token",
    )
    agent = Agent(task="...", llm=llm)
"""

import json
import os
from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from browser_use.llm.base import BaseChatModel
from browser_use.llm.exceptions import ModelProviderError
from browser_use.llm.messages import BaseMessage
from browser_use.llm.views import ChatInvokeCompletion, ChatInvokeUsage
from browser_use.llm.openai.serializer import OpenAIMessageSerializer

# The app's file handler is bound to the "eCan"/"eCan.cn" logger tree, so a
# module-name logger here writes to nothing the user (or a customer log)
# ever sees — every [ChatLambdaProxy] diagnostic was silently discarded.
from utils.logger_helper import logger_helper as logger

T = TypeVar('T', bound=BaseModel)

# Default Lambda Function URL endpoint path
_CHAT_PATH = '/v1/chat/completions'


# Models that cannot serve `json_schema` / our `output_schema`, but DO serve
# native function calling. They get a forced `tool_choice`, which has the
# PROVIDER enforce the argument schema — the mechanism the API actually
# intends, rather than rendering the schema into the prompt and validating
# afterwards.
#
# Measured against the live CN proxy, 2026-09-17:
#   output_schema / response_format json_schema -> 400 "This response_format
#       type is unavailable now", even with thinking disabled
#   tools + forced tool_choice                  -> 400 "Thinking mode does not
#       support this tool_choice"
#   tools + forced tool_choice + thinking off   -> 200 with real tool_calls
#
# So the blocker was never tool support; it was that the proxy runs these
# models in thinking mode, which rejects a forced tool_choice. qwen (3.6/3.7/
# 3.8, all tiers) accepts output_schema and must NOT take this path.
_TOOL_CALLING_MODELS = ('deepseek',)

# Name for the synthetic function that carries the structured answer. Arbitrary
# but stable — it appears in the model's tool_calls and in our logs.
_STRUCTURED_TOOL_NAME = 'respond'

# Action sets already reported by the TOOL SCHEMA ISSUE diagnostic.
_SCHEMA_SETS_REPORTED: set = set()


def _needs_tool_calling(model: str) -> bool:
    """True when *model* must be driven with tools instead of a json schema."""
    name = str(model or '').lower()
    return any(marker in name for marker in _TOOL_CALLING_MODELS)


def _thinking_off_flag(model: str) -> bool:
    """True when *model* takes DashScope's ``enable_thinking`` switch (qwen)."""
    return 'qwen' in str(model or '').lower()


# Explicit prompt cache (DashScope ``cache_control``) on the system message.
# ECAN_LLM_EXPLICIT_CACHE=0 turns it off; a request the proxy or provider
# rejects for it turns it off for the rest of the process.
_explicit_cache_rejected = False


def _explicit_cache_on(model: str) -> bool:
    if _explicit_cache_rejected or os.environ.get('ECAN_LLM_EXPLICIT_CACHE', '1').strip() in ('0', 'false', 'off'):
        return False
    return 'qwen' in str(model or '').lower()


def _mark_system_cached(messages: list) -> bool:
    """Mark the leading system message for the provider's prompt cache.

    The system message (browser-use's prompt, our additions and, when pinned,
    the run's task) is the same on every step of a run, so it is the prefix
    worth caching. Returns True when a marker was added.
    """
    if not messages or not isinstance(messages[0], dict) or messages[0].get('role') != 'system':
        return False
    content = messages[0].get('content')
    if isinstance(content, str) and content:
        messages[0]['content'] = [{'type': 'text', 'text': content, 'cache_control': {'type': 'ephemeral'}}]
        return True
    return False


_PROMPT_SECTIONS = (('history', 'agent_history'), ('state', 'agent_state'), ('page', 'browser_state'))


def _prompt_sections(messages: list) -> str:
    """Characters per part of a browser step's prompt: the system message and the
    step message's history / agent state (incl. the task) / page (the DOM tree).
    The page is the part that grows; caching cannot help it, a smaller DOM can."""
    def _text(m):
        c = m.get('content') if isinstance(m, dict) else None
        if isinstance(c, list):
            return ''.join(p.get('text', '') for p in c if isinstance(p, dict))
        return c if isinstance(c, str) else ''
    texts = [(m.get('role'), _text(m)) for m in messages if isinstance(m, dict)]
    sizes = {'system': sum(len(t) for r, t in texts if r == 'system')}
    rest = ''.join(t for r, t in texts if r != 'system')
    for name, tag in _PROMPT_SECTIONS:
        start, end = rest.find(f'<{tag}>'), rest.find(f'</{tag}>')
        if 0 <= start < end:
            sizes[name] = end - start
    return ' '.join(f'{k}={v / 1000:.1f}K' for k, v in sizes.items())


def _rejects_cache_marker(response) -> bool:
    """A 400 that names the cache marker. Other 4xx (402 balance, 401, 413, 429)
    have nothing to do with it: KEN 2026-10-29 a 402 turned the cache off."""
    try:
        text = (response.text or '').lower()
    except Exception:
        text = ''
    return response.status_code == 400 and 'cache' in text


def _unmark_system_cached(messages: list) -> None:
    content = messages[0].get('content') if messages and isinstance(messages[0], dict) else None
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and 'cache_control' in content[0]:
        messages[0]['content'] = content[0].get('text', '')


def _summarize_validation_error(err: Exception, text: str) -> str:
    """A short, model-readable reason why *text* did not fit the output schema.

    The action list is a union of every registered action, so pydantic reports
    each action model's complaint (127 errors for one wrong argument name).
    Keep only the errors about the action(s) the model actually named, plus any
    non-action field errors.
    """
    errors = err.errors() if hasattr(err, 'errors') else None
    if not errors:
        return f"Your last output did not match the required JSON schema: {str(err)[:400]}"
    used: set[str] = set()
    item_keys: dict[int, set[str]] = {}
    try:
        for idx, item in enumerate(json.loads(text).get('action') or []):
            if isinstance(item, dict):
                used.update(item.keys())
                item_keys[idx] = set(item.keys())
    except Exception:
        pass
    lines: list[str] = []
    failing = {int(e['loc'][1]) for e in errors
               if len(e.get('loc', ())) > 1 and e['loc'][0] == 'action' and str(e['loc'][1]).isdigit()}
    unknown = set().union(*(item_keys[i] for i in failing if i in item_keys)) if failing & item_keys.keys() else set(used)
    for e in errors:
        loc = [str(p) for p in e.get('loc', ())]
        if loc == ['action'] and e.get('type') == 'missing':
            lines.append("action: Field required -- every reply needs an `action` list; "
                         "to finish, call the `done` action and put your result in its `text`")
        elif loc and loc[0] == 'action':
            # Only the failing item's own keys: a bad item 1 also draws
            # "navigate: Field required" from the navigate model, which
            # told the model its valid item 0 was broken too.
            keys = item_keys.get(int(loc[1])) if len(loc) > 1 and str(loc[1]).isdigit() else None
            hits = [k for k in (used if keys is None else keys) if k in loc]
            if not hits:
                continue
            key = hits[0]
            i = loc.index(key)
            if i == len(loc) - 1 and e.get('type') == 'extra_forbidden':
                continue  # another action's model rejecting this key
            unknown.discard(key)
            lines.append(f"{'.'.join(loc[i:])}: {e.get('msg')}")
        else:
            lines.append(f"{'.'.join(loc) or '(root)'}: {e.get('msg')}")
    lines = list(dict.fromkeys(lines))[:6]
    if unknown:
        lines.insert(0, f"unknown action(s): {', '.join(sorted(unknown))}")
    if not lines:
        lines = [f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg')}" for e in errors[:3]]
    return ("Your last output did not match the action schema, nothing was executed. "
            "Fix these and retry: " + "; ".join(lines))


_JSON_ONLY_ASK = ("Your reply above was reasoning only, with no JSON object, so no action ran. "
                  "Reply now with ONLY the JSON object the output schema asks for (put any "
                  "reasoning in its own fields), and nothing before or after it.")


def _repair_completion(text: str, output_format: type[T]) -> T | None:
    """Parse near-JSON (e.g. an unescaped quote inside a long code argument).

    Only for output the model finished: closing a cut-off string would silently
    drop the rest of a table the model was writing. The repaired object must
    still fit *output_format*, else None.
    """
    try:
        import json_repair
        obj = json_repair.loads(text)
        return output_format.model_validate(obj) if isinstance(obj, dict) else None
    except Exception:
        return None


@dataclass
class ChatLambdaProxy(BaseChatModel):
    """Browser-use compatible LLM that proxies calls through an AWS Lambda.

    Implements the browser_use.llm.base.BaseChatModel protocol:
      - model: str
      - provider: str (property)
      - name: str (property)
      - ainvoke(messages, output_format, **kwargs)
    """

    # --- Required by BaseChatModel protocol ---
    model: str = ''
    _verified_api_keys: bool = True

    # --- Proxy-specific fields ---
    provider_name: str = ''  # "openai", "anthropic", etc.
    user_id: str = ''
    lambda_endpoint: str = ''  # Lambda Function URL base (no trailing slash)
    auth_token: str = ''  # Cognito ID token
    timeout: float = 300.0  # generous timeout for streaming responses
    max_retries: int = 2

    # Optional: callback to refresh an expired auth token
    _token_refresh_fn: Any = field(default=None, repr=False)

    @property
    def provider(self) -> str:
        return self.provider_name or 'lambda-proxy'

    @property
    def name(self) -> str:
        return f"lambda-proxy/{self.provider_name}/{self.model}"

    @property
    def model_name(self) -> str:
        """Legacy support property."""
        return self.model

    def _get_auth_token(self) -> str:
        """Get the current auth token, refreshing if a callback is set."""
        if self._token_refresh_fn:
            try:
                fresh = self._token_refresh_fn()
                if fresh:
                    self.auth_token = fresh
            except Exception as e:
                logger.warning(f"[ChatLambdaProxy] Token refresh failed: {e}")
        return self.auth_token

    def _build_headers(self) -> dict:
        token = self._get_auth_token()
        headers = {
            'Content-Type': 'application/json',
            'X-User-Id': self.user_id,
        }
        if token:
            headers['Authorization'] = f'Bearer {token}'
        # ws197: per-request token attribution (agent/task/skill/vehicle) from the
        # active run scope. Read HERE, at request time, not off the (cached,
        # shared) LLM instance — concurrent runs would otherwise cross-attribute.
        try:
            from utils.log_scope import attribution_headers
            headers.update(attribution_headers())
        except Exception:
            pass
        return headers

    async def ainvoke(
        self,
        messages: list[BaseMessage],
        output_format: type[T] | None = None,
        **kwargs: Any,
    ) -> ChatInvokeCompletion[T] | ChatInvokeCompletion[str]:

        serialized_messages = OpenAIMessageSerializer.serialize_messages(messages)

        payload: dict[str, Any] = {
            'provider': self.provider_name,
            'model': self.model,
            'messages': serialized_messages,
            'user_id': self.user_id,
            'stream': False,
        }
        if self.provider_name.lower() == 'ecanai':
            # eCanAI is the proxy itself, not a model vendor: the US proxy answers 502
            # "Unknown provider: ecanai". Without the field it goes by the model name.
            del payload['provider']
        cache_marked = _explicit_cache_on(self.model) and _mark_system_cached(serialized_messages)
        if _thinking_off_flag(self.model):
            # The proxy runs qwen in thinking mode unless the caller says
            # otherwise and forwards this field to DashScope as is. Browser
            # agents put their reasoning in the JSON answer, so hidden
            # reasoning only added time: 20-75 s per step on KEN (10-27),
            # with ~80% of output tokens hidden reasoning (proxy measurement).
            payload['enable_thinking'] = False
        if output_format and _needs_tool_calling(self.model):
            # Native function calling: the provider validates the arguments
            # against the schema and hands them back in `tool_calls`. Forcing
            # tool_choice makes the answer structurally guaranteed rather than
            # merely requested, and keeps the schema OUT of the prompt — it
            # would otherwise ride in every step (~10KB with an action filter,
            # ~66KB without, against a ~100KB body cap).
            #
            # `thinking: disabled` is REQUIRED: a forced tool_choice is
            # rejected with "Thinking mode does not support this tool_choice"
            # otherwise. `reasoning_effort: "none"` works identically; this one
            # is sent because it is the explicit spelling.
            _schema = output_format.model_json_schema()
            payload['tools'] = [{
                'type': 'function',
                'function': {
                    'name': _STRUCTURED_TOOL_NAME,
                    'description': (
                        'Return the structured answer. Every field is required '
                        'unless the schema marks it optional.'
                    ),
                    'parameters': _schema,
                },
            }]
            payload['tool_choice'] = {
                'type': 'function',
                'function': {'name': _STRUCTURED_TOOL_NAME},
            }
            payload['thinking'] = {'type': 'disabled'}
            logger.info(
                f"[ChatLambdaProxy] native tool-calling for model={self.model}: "
                f"forced tool_choice={_STRUCTURED_TOOL_NAME}, thinking disabled "
                f"(schema stays out of the prompt)"
            )
        elif output_format:
            _schema = output_format.model_json_schema()
            payload['output_schema'] = _schema
            # Diagnostic: log action count so we can detect when tools vanish.
            try:
                _defs = _schema.get('$defs', _schema.get('definitions', {}))
                _action_names = [k for k in _defs if k.endswith('ActionModel')]
                _action_count = len(_action_names)
                _has_bu = any('BuSelectAgents' in n or 'bu_select' in n.lower() for n in _action_names)
                # The live-chat bundle's tool family is recognised by the
                # brand prefix of its send tool (resolved via the runner
                # bridge so this module stays site-agnostic).  No bundle
                # loaded -> empty marker -> counts as "missing", same as a
                # schema without the site's tools.
                _site_marker = ""
                try:
                    from agent.ec_skills import live_chat_dispatch as _lcd
                    _site_tool = str(_lcd.runner_bridge().send_message_tool_name or "")
                    _site_marker = (_site_tool.split("_", 1)[0] or "").lower()
                except Exception:
                    _site_marker = ""
                _has_site = bool(_site_marker) and any(
                    _site_marker in n.lower() for n in _action_names
                )
                # Nodes now carry only the tools their prompt names, so a set
                # without the chat tools is normal: say so once per set.
                _set_key = frozenset(_action_names)
                if (_action_count < 10 or not _has_bu or not _has_site) and _set_key not in _SCHEMA_SETS_REPORTED:
                    _SCHEMA_SETS_REPORTED.add(_set_key)
                    logger.warning(
                        f"[ChatLambdaProxy] TOOL SCHEMA ISSUE: {_action_count} ActionModels, "
                        f"has_bu={_has_bu}, has_site={_has_site}, "
                        f"output_format={output_format.__name__}, "
                        f"actions={_action_names}"
                    )
                else:
                    logger.debug(
                        f"[ChatLambdaProxy] Schema OK: {_action_count} ActionModels "
                        f"(bu={_has_bu}, site={_has_site})"
                    )
            except Exception as _diag_err:
                logger.debug(f"[ChatLambdaProxy] Schema diagnostic failed: {_diag_err}")

        url = self.lambda_endpoint.rstrip('/') + _CHAT_PATH
        headers = self._build_headers()
        # One line that answers "did the call even go out, and to where".
        # Payload BYTES, not just message count: CloudBase's gateway rejects an
        # oversized body with 413 EXCEED_MAX_PAYLOAD_SIZE before llm_proxy ever
        # runs, and "messages=2" says nothing about how close we are to that
        # ceiling. A real eBay Seller Hub page (3343 DOM nodes) tripped it on
        # 2026-09-16 while a 107-node splash page sailed through; without a
        # measurement there is no way to size domLimit except by guessing.
        try:
            _payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))
        except Exception:
            _payload_bytes = -1
        # A step with a page screenshot is far above the normal route's ~100 KB
        # gateway limit (2026-10-23 KEN: every 抖店商品导出 step -> 413
        # EXCEED_MAX_PAYLOAD_SIZE, export never ran). Same proxy, same model,
        # on the direct route.
        from agent.ec_skills.llm_utils.media_route import NORMAL_ROUTE_MAX_BYTES, direct_route
        if _payload_bytes > NORMAL_ROUTE_MAX_BYTES:
            url = direct_route(self.lambda_endpoint) + _CHAT_PATH
        logger.info(
            f"[ChatLambdaProxy] POST {url} provider={self.provider_name} model={self.model} "
            f"messages={len(serialized_messages)} payload={_payload_bytes / 1024:.1f}KB "
            f"structured={bool(output_format)} "
            f"timeout={self.timeout}s auth={'yes' if headers.get('Authorization') else 'NO'} "
            f"chars: {_prompt_sections(serialized_messages)}"
        )
        # Per-message breakdown when the body is big enough to matter. Capping
        # the DOM (domLimit 25000 -> 8000) did not move a 107KB payload by a
        # single byte on 2026-09-16, which means the clickable-element list was
        # never the bulk of it. Naming the actual offender beats guessing at
        # another knob.
        if _payload_bytes > 64 * 1024:
            try:
                # Schema first: on 2026-09-16 a 107KB body split as ~1KB of
                # messages and the rest output_schema (the browser-use action
                # model). structured=True was 107KB and 413'd; structured=False
                # was 1KB and passed, every single time. Capping the DOM moved
                # the number by zero bytes, because the DOM was never the bulk.
                _schema_kb = 0.0
                if payload.get('output_schema') is not None:
                    _schema_kb = len(json.dumps(
                        payload['output_schema'], ensure_ascii=False).encode('utf-8')) / 1024
                _msgs_kb = len(json.dumps(
                    serialized_messages, ensure_ascii=False).encode('utf-8')) / 1024
                logger.info(
                    f"[ChatLambdaProxy] payload split: output_schema={_schema_kb:.1f}KB "
                    f"messages={_msgs_kb:.1f}KB"
                )
                # Which actions actually cost the bytes. 56 ActionModels ->
                # 66.4KB means ~1.2KB each, so the question is which families
                # are attached that this node will never call.
                _sch = payload.get('output_schema') or {}
                _dd = _sch.get('$defs', _sch.get('definitions', {})) or {}
                _sizes = sorted(
                    ((len(json.dumps(v, ensure_ascii=False)), k) for k, v in _dd.items()),
                    reverse=True,
                )
                _top = ' '.join(f"{k}={n / 1024:.1f}KB" for n, k in _sizes[:12])
                logger.info(
                    f"[ChatLambdaProxy] schema defs={len(_dd)} "
                    f"total={sum(n for n, _ in _sizes) / 1024:.1f}KB top: {_top}"
                )
                _parts = []
                for _i, _m in enumerate(serialized_messages):
                    _c = _m.get('content') if isinstance(_m, dict) else None
                    if isinstance(_c, list):  # multimodal parts
                        _n = sum(len(json.dumps(_p, ensure_ascii=False)) for _p in _c)
                    else:
                        _n = len(_c or '') if isinstance(_c, str) else len(
                            json.dumps(_c, ensure_ascii=False))
                    _parts.append(
                        f"[{_i}]{(_m.get('role') if isinstance(_m, dict) else '?')}"
                        f"={_n / 1024:.1f}KB"
                    )
                logger.info(f"[ChatLambdaProxy] payload breakdown: {' '.join(_parts)}")
            except Exception as _bd_exc:
                logger.debug(f"[ChatLambdaProxy] breakdown failed: {_bd_exc}")

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return await self._do_request(url, headers, payload, output_format)
            # httpx has no TimeoutError — it is TimeoutException. Evaluating a
            # missing attribute in an except clause raises AttributeError AT
            # HANDLING TIME, which replaced the real error and skipped every
            # handler below, including the retry. That is why a failed call
            # produced no usable message and never retried.
            except httpx.TimeoutException as e:
                last_error = e
                logger.warning(
                    f"[ChatLambdaProxy] Timeout on attempt {attempt}/{self.max_retries}: "
                    f"type={type(e).__name__} str={str(e)!r} url={url} timeout={self.timeout}s",
                    exc_info=True,
                )
            except httpx.HTTPStatusError as e:
                if cache_marked and _rejects_cache_marker(e.response):
                    # The cache marker is the one thing this client added on its
                    # own: drop it for the rest of the process and resend as is.
                    global _explicit_cache_rejected
                    _explicit_cache_rejected, cache_marked = True, False
                    _unmark_system_cached(serialized_messages)
                    logger.warning(
                        f"[ChatLambdaProxy] explicit prompt cache rejected ({e.response.status_code}: "
                        f"{e.response.text[:200]!r}); turned off for this session, resending without it"
                    )
                    try:
                        return await self._do_request(url, headers, payload, output_format)
                    except httpx.HTTPStatusError as e2:
                        e = e2
                # Retry on 5xx, fail fast on 4xx
                if e.response.status_code >= 500 and attempt < self.max_retries:
                    last_error = e
                    logger.warning(
                        f"[ChatLambdaProxy] Server error {e.response.status_code} on attempt "
                        f"{attempt}/{self.max_retries}, retrying..."
                    )
                else:
                    from agent.ec_skills.llm_utils.proxy_errors import friendly_proxy_error_message
                    _friendly = friendly_proxy_error_message(e.response.text)
                    raise ModelProviderError(
                        message=_friendly or
                        f"Lambda proxy error {e.response.status_code}: {e.response.text[:500]}",
                        model=self.name,
                    ) from e
            except Exception as e:
                # str(e) is EMPTY for a bare TimeoutError / CancelledError /
                # ConnectError, and browser-use reports failures as
                # f'❌ Result failed N/M times: {str(error)}' — so the cause
                # vanished and six identical failures looked like silence
                # (2026-09-16: cost a full afternoon of bisecting providers).
                # Name the type, and log the frame before it is flattened.
                logger.error(
                    f"[ChatLambdaProxy] request failed on attempt {attempt}/{self.max_retries}: "
                    f"type={type(e).__name__} str={str(e)!r} url={url} "
                    f"provider={self.provider_name} model={self.model}",
                    exc_info=True,
                )
                raise ModelProviderError(
                    message=f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)",
                    model=self.name,
                ) from e

        raise ModelProviderError(
            message=(
                f"Lambda proxy failed after {self.max_retries} attempts: "
                f"{type(last_error).__name__}: {last_error}"
            ),
            model=self.name,
        )

    async def _do_request(
        self,
        url: str,
        headers: dict,
        payload: dict,
        output_format: type[T] | None,
        _json_only_retry: bool = False,
    ) -> ChatInvokeCompletion[T] | ChatInvokeCompletion[str]:
        """Execute a single HTTP request to the Lambda proxy."""
        # Shared TLS context: a bare AsyncClient() reloads the CA bundle from
        # disk on every LLM step, blocking the browser-use event loop.
        from utils.shared_ssl import get_shared_ssl_context
        async with httpx.AsyncClient(timeout=self.timeout, verify=get_shared_ssl_context()) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()

            data = response.json()
            # Log error responses for diagnostics
            if 'error' in data and 'choices' not in data:
                logger.error(
                    f"[ChatLambdaProxy] Error response from {url}: "
                    f"status={response.status_code}, body={response.text[:500]}"
                )

            # The Lambda returns OpenAI-compatible format:
            # { choices: [{ message: { content: "..." } }], usage: {...} }
            # OR a simplified format:
            # { completion: "...", usage: {...} }
            completion_text = self._extract_completion(data)

            # Parse structured output if requested
            completion: Any = completion_text
            if output_format and isinstance(completion_text, str):
                try:
                    completion = output_format.model_validate_json(completion_text)
                except Exception:
                    # Try parsing as dict first
                    try:
                        parsed = json.loads(completion_text)
                        completion = output_format.model_validate(parsed)
                    except Exception as e:
                        stop_reason = self._extract_stop_reason(data)
                        repaired = (_repair_completion(completion_text, output_format)
                                    if isinstance(e, json.JSONDecodeError) and stop_reason != 'length' else None)
                        if repaired is not None:
                            logger.warning(f"[ChatLambdaProxy] repaired malformed JSON output ({e})")
                            return ChatInvokeCompletion(
                                completion=repaired,
                                usage=self._extract_usage(data),
                                stop_reason=stop_reason,
                            )
                        if (isinstance(e, json.JSONDecodeError) and '{' not in completion_text
                                and stop_reason != 'length' and not _json_only_retry):
                            # Reasoning but no JSON answer at all (claude-opus-4-8 on
                            # escalation, KEN 11-01: five such replies in a row ended
                            # 拼多多 run 87). Its reasoning is done; ask for the answer
                            # in the same step rather than spend one of the run's
                            # few allowed failures on it.
                            logger.warning(f"[ChatLambdaProxy] reply had no JSON (len={len(completion_text)}); "
                                           f"asking {self.model} once more for the JSON only")
                            again = dict(payload, messages=list(payload['messages']) + [
                                {'role': 'assistant', 'content': completion_text},
                                {'role': 'user', 'content': _JSON_ONLY_ASK},
                            ])
                            return await self._do_request(url, headers, again, output_format,
                                                          _json_only_retry=True)
                        pos = getattr(e, 'pos', None)
                        near = completion_text[max(0, pos - 150):pos + 150] if isinstance(pos, int) else ''
                        logger.warning(
                            f"[ChatLambdaProxy] Failed to parse output as {output_format.__name__}: {e} "
                            f"(stop_reason={stop_reason}, len={len(completion_text)}) "
                            f"start={completion_text[:300]!r} near_error={near!r}"
                        )
                        # Raise, don't return the raw text: browser-use does
                        # `completion.action` on it and the model only ever saw
                        # "'str' object has no attribute 'action'", so it
                        # repeated the same bad call until the run died
                        # (2026-10-09: search_page{query} instead of {pattern}
                        # x6). This message is what the model sees next step.
                        raise ValueError(_summarize_validation_error(e, completion_text)) from e

            usage = self._extract_usage(data)
            _u = data.get('usage') or {}
            if _u:
                # Hidden reasoning shows only here; it is what made steps slow.
                _pd = _u.get('prompt_tokens_details') or {}
                logger.info(
                    f"[ChatLambdaProxy] usage model={self.model} in={_u.get('prompt_tokens')} "
                    f"out={_u.get('completion_tokens')} "
                    f"reasoning={(_u.get('completion_tokens_details') or {}).get('reasoning_tokens')} "
                    # prompt cache: tokens read from it / written to it (None = not reported)
                    f"cached={_pd.get('cached_tokens')} cache_new={_pd.get('cache_creation_input_tokens')}"
                )

            return ChatInvokeCompletion(
                completion=completion,
                usage=usage,
                stop_reason=self._extract_stop_reason(data),
            )

    @staticmethod
    def _extract_completion(data: dict) -> str:
        """Extract completion text from OpenAI-compatible or simplified response."""
        # Check for error response first
        if 'error' in data and 'choices' not in data and 'completion' not in data:
            error_detail = data['error']
            if isinstance(error_detail, dict):
                error_msg = error_detail.get('message', str(error_detail))
            else:
                error_msg = str(error_detail)
            logger.error(f"[ChatLambdaProxy] Lambda proxy returned error: {error_msg}")
            from agent.ec_skills.llm_utils.proxy_errors import friendly_proxy_error_message
            _friendly = friendly_proxy_error_message(str(error_detail))
            raise ValueError(_friendly or f"Lambda proxy error: {error_msg}")
        # OpenAI format
        choices = data.get('choices')
        if choices and isinstance(choices, list) and len(choices) > 0:
            message = choices[0].get('message', {})
            # Native tool-calling path: the structured answer arrives as the
            # forced function's `arguments` (a JSON string), and `content` is
            # empty. Return the arguments so the caller's
            # ``output_format.model_validate_json`` sees the object it expects
            # — same downstream handling, different carrier.
            _tool_calls = message.get('tool_calls')
            if isinstance(_tool_calls, list) and _tool_calls:
                _fn = (_tool_calls[0] or {}).get('function') or {}
                _args = _fn.get('arguments')
                if isinstance(_args, str) and _args.strip():
                    return _args
                if isinstance(_args, dict):
                    return json.dumps(_args, ensure_ascii=False)
                logger.warning(
                    f"[ChatLambdaProxy] tool_call present but carried no usable "
                    f"arguments (keys={list(_fn.keys())}); falling back to content"
                )
            return message.get('content', '')
        # Simplified format
        if 'completion' in data:
            return data['completion']
        raise ValueError(f"Unexpected response format: {list(data.keys())}")

    @staticmethod
    def _extract_usage(data: dict) -> ChatInvokeUsage | None:
        """Extract usage from OpenAI-compatible or simplified response."""
        usage_data = data.get('usage')
        if not usage_data:
            return None
        return ChatInvokeUsage(
            prompt_tokens=usage_data.get('prompt_tokens', 0),
            prompt_cached_tokens=(usage_data.get('prompt_tokens_details') or {}).get('cached_tokens'),
            prompt_cache_creation_tokens=(usage_data.get('prompt_tokens_details') or {}).get('cache_creation_input_tokens'),
            prompt_image_tokens=None,
            completion_tokens=usage_data.get('completion_tokens', 0),
            total_tokens=usage_data.get('total_tokens', 0),
        )

    @staticmethod
    def _extract_stop_reason(data: dict) -> str:
        """Extract stop reason from response."""
        choices = data.get('choices')
        if choices and isinstance(choices, list) and len(choices) > 0:
            return choices[0].get('finish_reason', 'stop')
        return data.get('stop_reason', 'stop')
