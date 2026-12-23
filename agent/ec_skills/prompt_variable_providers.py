"""
Prompt Variable Providers — Data-driven variable resolution for prompt templates.

This module implements a cascading resolution chain for {{var_name}} placeholders
in prompt templates. Variables are resolved in priority order:

  1. state["prompt_refs"][var]              — explicit (code node set it)
  2. prompt["variables"][var]               — prompt-level declaration
  3. skill.mapping_rules["prompt_variables"][var] — skill-level mapping
  4. BUILTIN_PROVIDERS[var]                 — built-in providers
  5. ""                                     — fallback empty string

Prompt-level variable declarations support multiple source types:
  - "builtin"    : delegates to a named built-in provider
  - "static"     : literal string value
  - "state_path" : dot-path into the node state dict
  - "code"       : Python expression evaluated with state in scope
  - "api"        : HTTP GET/POST to a URL (result is the response body)

Customers can extend the system by:
  - Adding "variables" to their prompt JSON (no code needed)
  - Adding "prompt_variables" to their skill's mapping_rules
  - Setting state["prompt_refs"] from a preceding code node
  - Registering custom providers via register_provider()
"""

import json
import re
import time
from datetime import datetime, timezone

def _extract_inner_json(text: str) -> dict:
    """Extract and parse JSON from text that may be wrapped in markdown code blocks.
    
    Handles formats like:
    - ```json\n{...}\n```
    - ```\n{...}\n```
    - Just raw JSON string
    - JSON-escaped text like "```json\n{\"key\": ...}\n```" (double-encoded)
    """
    if not text:
        return None
    
    # Step 1: If text looks like a JSON string with escaped content (double-encoded),
    # unescape it first by parsing as JSON
    if text.startswith('"') and text.endswith('"'):
        try:
            unescaped = json.loads(text)
            if isinstance(unescaped, str):
                text = unescaped
        except (json.JSONDecodeError, Exception):
            pass
    
    # Step 2: Try to find JSON inside markdown code blocks
    patterns = [
        r'```json\s*\n(.*?)\n```',  # ```json\n{...}\n```
        r'```\s*\n(.*?)\n```',      # ```\n{...}\n```
        r'```(.*?)```',                 # ```{...}```
    ]
    
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            json_str = match.group(1).strip()
            try:
                return json.loads(json_str)
            except json.JSONDecodeError:
                pass
    
    # Step 3: Try parsing the whole text as JSON (in case it's already clean)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


from typing import Any, Callable, Dict, List, Optional

from utils.logger_helper import logger_helper as logger


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _search_nested(data: Any, target_key: str, max_depth: int = 4) -> Any:
    """Search for `target_key` in a nested dict up to max_depth levels.

    Used when a prompt variable {{product_name}} needs to resolve from a deeply
    nested payload like {"product_profile": {"platforms": [...], "product_name": "foo"}}.
    Only descends into dict-valued keys to avoid iterating over long lists.
    """
    if max_depth <= 0 or not isinstance(data, dict):
        return None
    if target_key in data:
        return data.get(target_key)
    for k, v in data.items():
        if isinstance(v, dict):
            result = _search_nested(v, target_key, max_depth - 1)
            if result is not None:
                return result
    return None


# ---------------------------------------------------------------------------
# Type alias for a provider function
# Signature: (state: dict, mainwin: Any) -> str
# ---------------------------------------------------------------------------
ProviderFn = Callable[[dict, Any], str]

# ---------------------------------------------------------------------------
# Built-in provider registry
# ---------------------------------------------------------------------------
_BUILTIN_PROVIDERS: Dict[str, ProviderFn] = {}


def register_provider(name: str, fn: ProviderFn) -> None:
    """Register a named variable provider function.

    Args:
        name: Variable name this provider handles (e.g. "skills_schema").
        fn:   Callable(state, mainwin) -> str
    """
    _BUILTIN_PROVIDERS[name] = fn
    logger.debug(f"[prompt_var] Registered provider: {name}")


def get_provider(name: str) -> Optional[ProviderFn]:
    """Look up a registered provider by name."""
    return _BUILTIN_PROVIDERS.get(name)


def list_providers() -> List[str]:
    """Return names of all registered providers."""
    return list(_BUILTIN_PROVIDERS.keys())


# ---------------------------------------------------------------------------
# Built-in providers
# ---------------------------------------------------------------------------

def _provide_skills_schema(state: dict, mainwin: Any) -> str:
    """Return JSON summary of all agent skills."""
    try:
        from agent.mcp.server.skill_schemas import get_skill_schemas_summary
        summaries = get_skill_schemas_summary(mainwin)
        if summaries:
            result = json.dumps(summaries, indent=2, ensure_ascii=False)
            logger.debug(f"[prompt_var] skills_schema: {len(summaries)} summaries, {len(result)} chars")
            return result
        return "No skills available."
    except Exception as e:
        logger.warning(f"[prompt_var] skills_schema provider failed: {e}")
        return "Skills schema unavailable."


def _provide_tools_schema(state: dict, mainwin: Any) -> str:
    """Return compact JSON summary of all MCP tool schemas for LLM decision-making.

    Outputs only name, description (XML tags stripped), and parameter names.
    Full inputSchema is NOT included — it is fetched separately at tool-call time.
    This reduces prompt size from ~172K to ~38K chars (~78% reduction).
    """
    try:
        # 1) GUI context — main-window registry
        all_schemas = getattr(mainwin, "mcp_tools_schemas", None) or []

        # 2) Cloud / no-GUI fallback — server-side tool_schemas registry
        if not all_schemas:
            try:
                from agent.mcp.server.tool_schemas import get_tool_schemas
                all_schemas = get_tool_schemas() or []
            except Exception as fallback_err:
                logger.warning(f"[prompt_var] tools_schema cloud fallback failed: {fallback_err}")

        if not all_schemas:
            return "No tools available."

        logger.debug(f"[prompt_var] tools_schema: building compact summary for {len(all_schemas)} tools")

        result = []
        for schema in all_schemas:
            name = getattr(schema, "name", "") if not isinstance(schema, dict) else schema.get("name", "")
            desc = getattr(schema, "description", "") if not isinstance(schema, dict) else schema.get("description", "")
            inp_schema = getattr(schema, "inputSchema", {}) if not isinstance(schema, dict) else schema.get("inputSchema", {})

            # Strip XML category/sub-category tags, keep human-readable text
            clean_desc = re.sub(r"<[^>]+>", " ", desc).strip()
            clean_desc = re.sub(r"\s{2,}", " ", clean_desc)

            # Extract parameter names from inputSchema
            props = (inp_schema or {}).get("properties", {})
            inner = props.get("input", {})
            if isinstance(inner, dict) and inner.get("properties"):
                params = list(inner["properties"].keys())
            else:
                params = [p for p in props if p != "input"]

            entry = {"name": name, "description": clean_desc}
            if params:
                entry["params"] = params
            result.append(entry)

        return json.dumps(result, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"[prompt_var] tools_schema provider failed: {e}")
        return "Tools schema unavailable."


def _provide_current_time(state: dict, mainwin: Any) -> str:
    """Return current UTC time in ISO format."""
    return datetime.now(timezone.utc).isoformat()


def _provide_current_time_local(state: dict, mainwin: Any) -> str:
    """Return current local time in ISO format."""
    return datetime.now().isoformat()


def _provide_agent_name(state: dict, mainwin: Any) -> str:
    """Return the current agent's name."""
    try:
        from agent.agent_service import get_agent_by_id
        agent_id = ""
        messages = state.get("messages", [])
        if messages and isinstance(messages[0], str):
            agent_id = messages[0]
        if agent_id:
            agent = get_agent_by_id(agent_id)
            if agent and hasattr(agent, "card"):
                return getattr(agent.card, "name", "Agent")
        return "Agent"
    except Exception:
        return "Agent"


def _provide_agent_id(state: dict, mainwin: Any) -> str:
    """Return the current agent's ID."""
    attrs = state.get("attributes", {})
    if isinstance(attrs, dict):
        agent_id = attrs.get("agent_id")
        if isinstance(agent_id, str) and agent_id.strip():
            return agent_id.strip()
    messages = state.get("messages", [])
    if messages and isinstance(messages[0], str):
        return messages[0]
    return ""


def _provide_chat_id(state: dict, mainwin: Any) -> str:
    """Return the current chat ID."""
    attrs = state.get("attributes", {})
    if isinstance(attrs, dict):
        return str(attrs.get("chat_id", ""))
    return ""


def _provide_task_id(state: dict, mainwin: Any) -> str:
    """Return the current task ID."""
    attrs = state.get("attributes", {})
    if isinstance(attrs, dict):
        return str(attrs.get("task_id", ""))
    return ""


def _provide_human_input(state: dict, mainwin: Any) -> str:
    """Return the latest human input text (user's original message).

    Priority:
    1. state["input"] - direct input field (user's original query)
    2. state["attributes"]["params"]["message"]["parts"][0]["text"] - TaskSendParams format
    3. state["attributes"]["metadata"]["params"]["content"] - alternative params format
    4. state["attributes"]["params"]["content"] - direct content field
    5. Last non-LLM plain string message in state["messages"]
    """
    # 1) Direct input field (user's original query)
    inp = state.get("input", "")
    if isinstance(inp, str) and inp.strip():
        logger.debug(f"[human_input provider] found in state['input']: '{inp[:100]}...'")
        return inp.strip()

    # 2) From attributes.params (TaskSendParams or dict)
    attrs = state.get("attributes", {}) or {}
    if isinstance(attrs, dict):
        tparams = attrs.get("params")

        # 2a) TaskSendParams / dict: message.parts[0].text
        if isinstance(tparams, dict):
            try:
                parts = (((tparams.get("message") or {}).get("parts") or []))
                if parts and isinstance(parts, list):
                    part0 = parts[0]
                    text_val = part0.get("text") if isinstance(part0, dict) else None
                    if isinstance(text_val, str) and text_val.strip():
                        logger.debug(f"[human_input provider] found in params.message.parts[0].text: '{text_val[:100]}...'")
                        return text_val.strip()
            except Exception:
                pass

            # 2b) metadata.params.content
            try:
                meta2 = (tparams.get("metadata") or {})
                inner_params = (meta2.get("params") or {})
                content = inner_params.get("content")
                if isinstance(content, str) and content.strip():
                    logger.debug(f"[human_input provider] found in params.metadata.params.content: '{content[:100]}...'")
                    return content.strip()
            except Exception:
                pass

            # 2c) direct content field
            content = tparams.get("content")
            if isinstance(content, str) and content.strip():
                logger.debug(f"[human_input provider] found in params.content: '{content[:100]}...'")
                return content.strip()

    # 3) From messages - find last non-LLM plain string message (user input)
    messages = state.get("messages", [])
    for m in reversed(messages):
        if isinstance(m, str) and m.strip() and not m.startswith("llm:"):
            # This is a user message
            logger.debug(f"[human_input provider] found in messages (last non-LLM): '{m[:100]}...'")
            return m.strip()

    logger.debug(f"[human_input provider] NOT FOUND: input='{inp}', messages_len={len(messages)}")
    return ""


def _provide_step_count(state: dict, mainwin: Any) -> str:
    """Return the current step count."""
    return str(state.get("n_steps", 0))


def _provide_max_steps(state: dict, mainwin: Any) -> str:
    """Return the max steps limit."""
    return str(state.get("max_steps", 300))


# ---------------------------------------------------------------------------
# store_id — which shop this run serves.
#
# A store belongs to the TASK, not to the agent: one agent is a skill/task
# holder that can be pointed at a different shop by a different task, and two
# tasks can serve two shops through the same shared skill.  So store identity
# rides the ordinary per-task variable path — declare ``store_id`` in the
# skill's need_inputs (the skill editor's variable panel does this from a
# prompt's {{store_id}}), fill it in on the Tasks page's 任务变量 section, and
# apply_task_vars seeds it into ``prompt_refs`` at run start.
#
# Left unset it falls back to the deployed store URL (Fast Deploy seeds
# ``store_url``/``store_urls`` via task_vars for exactly one shop), and failing
# that to "" — which every consumer reads as "the account-wide default".
# ---------------------------------------------------------------------------
STORE_ID_VAR = "store_id"


def store_id_from_url(url: Any) -> str:
    """Stable, comparable id from a store URL: ``host/first-path-segment``.

    Lowercased and scheme/``www.``-stripped so the same shop typed two ways
    lands on one id.  Returns "" for anything that isn't an http(s) URL.
    """
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return ""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(text)
    except Exception:
        return ""
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    segment = (parsed.path or "").strip("/").split("/")[0]
    return f"{host}/{segment}" if segment else host


def resolve_store_id(refs: Any) -> str:
    """Resolve the store id from a ``prompt_refs``-shaped mapping.

    Accepts the run state or the refs/task_vars dict itself, so the task runner
    (which has ``metadata['task_vars']`` before the state exists) and the
    prompt cascade (which has the state) can share one answer.
    """
    if not isinstance(refs, dict):
        return ""
    state = refs
    refs = refs.get("prompt_refs") if isinstance(refs.get("prompt_refs"), dict) else refs
    explicit = str(refs.get(STORE_ID_VAR) or "").strip()
    if explicit:
        return explicit
    url = refs.get("store_url")
    if not url:
        urls = refs.get("store_urls")
        if isinstance(urls, (list, tuple)) and urls:
            url = urls[0]
    return store_id_from_url(url) or _dispatched_store_id(state)


def _dispatched_store_id(state: dict) -> str:
    """The store of the turn a front desk dispatched (``store_id`` in the
    dispatch JSON in ``state["input"]``, frontdesk_dispatch._build_assignment_payload).
    Only used when the task itself names no store: a Q&A agent shared by
    several stores' front desks answers each turn for the store that asked.
    Top-level key of the JSON our dispatcher builds -- the buyer's text is a
    string inside it and can't set it."""
    raw = state.get("input") if isinstance(state, dict) else None
    if isinstance(raw, list) and raw:
        raw = raw[-1]
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str) and raw.lstrip().startswith("{"):
        try:
            import json
            payload = json.loads(raw)
        except ValueError:
            return ""
    else:
        return ""
    if not isinstance(payload, dict) or "customer_id" not in payload:
        return ""
    return str(payload.get("store_id") or "").strip()


def _provide_store_id(state: dict, mainwin: Any) -> str:
    """Built-in fallback for {{store_id}} — tier 4 of the cascade.

    Tier 1 (``prompt_refs``) already answers when the task set the variable;
    this only runs when it did not, so it derives the id from the store URL.
    """
    return resolve_store_id(state)


def _provide_current_invocation_input(state: dict, mainwin: Any) -> str:
    """{{current_invocation_input}}: the items a code step left for this browser step
    (attributes.current_invocation_input, or the run's input). The runner also appends it;
    without this the slot stayed empty and the "missing data" note told the agent to skip
    every order it had been given (hosonshop previews, 2026-12-13)."""
    from agent.ec_skills.browser_node.build_helpers import extract_runtime_invocation_input
    return extract_runtime_invocation_input(state)


# Register all built-in providers
register_provider("skills_schema", _provide_skills_schema)
register_provider("tools_schema", _provide_tools_schema)
register_provider("current_time", _provide_current_time)
register_provider("current_time_local", _provide_current_time_local)
register_provider("agent_name", _provide_agent_name)
register_provider("agent_id", _provide_agent_id)
register_provider("chat_id", _provide_chat_id)
register_provider("task_id", _provide_task_id)
register_provider("human_input", _provide_human_input)
register_provider("step_count", _provide_step_count)
register_provider("max_steps", _provide_max_steps)
register_provider("store_id", _provide_store_id)
register_provider("current_invocation_input", _provide_current_invocation_input)

# ---------------------------------------------------------------------------
# Reserved variable names — toolset/skillset names must not clash with these
# ---------------------------------------------------------------------------
# Includes built-in providers AND zero-config implicit variable names.
RESERVED_VARIABLE_NAMES: frozenset = frozenset({
    # Built-in providers
    "skills_schema", "tools_schema", "current_time", "current_time_local",
    "agent_name", "agent_id", "chat_id", "task_id", "human_input",
    "step_count", "max_steps",
    # Implicit zero-config variables from upstream node outputs
    "previous_node_output", "latest_output", "previous_node_id",
    "upstream_outputs", "upstream_node_ids", "search_keyword",
})


# ---------------------------------------------------------------------------
# Variable declaration resolver (for prompt-level and skill-level declarations)
# ---------------------------------------------------------------------------

def _resolve_state_path(state: dict, path: str) -> str:
    """Resolve a dot-separated path into the state dict.

    Example: "attributes.customer_name" → state["attributes"]["customer_name"]
    """
    current = state
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif hasattr(current, part):
            current = getattr(current, part)
        else:
            return ""
        if current is None:
            return ""
    if isinstance(current, (dict, list)):
        return json.dumps(current, indent=2, ensure_ascii=False)
    return str(current)


def _resolve_variable_declaration(
    decl: dict, state: dict, mainwin: Any
) -> Optional[str]:
    """Resolve a single variable declaration to its string value.

    Declaration format:
        {"source": "builtin",    "key": "skills_schema"}
        {"source": "static",     "value": "My eBay Store"}
        {"source": "state_path", "path": "result.llm_result.order_count"}
        {"source": "code",       "code": "len(state.get('history', []))"}
        {"source": "api",        "url": "https://...", "method": "GET"}

    Returns:
        Resolved string value, or None if resolution fails.
    """
    if not isinstance(decl, dict):
        # Simple string value — treat as static
        return str(decl) if decl is not None else None

    source = str(decl.get("source", "")).strip().lower()

    if source == "builtin":
        key = decl.get("key") or decl.get("builtin_key") or ""
        provider = get_provider(key)
        if provider:
            try:
                return provider(state, mainwin)
            except Exception as e:
                logger.warning(f"[prompt_var] builtin provider '{key}' failed: {e}")
                return None
        else:
            logger.warning(f"[prompt_var] Unknown builtin provider: '{key}'")
            return None

    elif source == "static":
        val = decl.get("value", "")
        return str(val) if val is not None else ""

    elif source == "state_path":
        path = decl.get("path", "")
        if path:
            return _resolve_state_path(state, path)
        return None

    elif source == "code":
        code_str = decl.get("code", "")
        if code_str:
            try:
                # Provide state and mainwin in the eval scope
                result = eval(code_str, {"__builtins__": {}}, {
                    "state": state,
                    "mainwin": mainwin,
                    "json": json,
                    "time": time,
                    "len": len,
                    "str": str,
                    "int": int,
                    "float": float,
                    "list": list,
                    "dict": dict,
                    "bool": bool,
                    "isinstance": isinstance,
                    "getattr": getattr,
                    "hasattr": hasattr,
                })
                if isinstance(result, (dict, list)):
                    return json.dumps(result, indent=2, ensure_ascii=False)
                return str(result)
            except Exception as e:
                logger.warning(f"[prompt_var] code eval failed: {e}")
                return None
        return None

    elif source == "api":
        url = decl.get("url", "")
        method = str(decl.get("method", "GET")).upper()
        if url:
            try:
                import httpx
                with httpx.Client(timeout=10.0) as client:
                    if method == "POST":
                        body = decl.get("body", {})
                        headers = decl.get("headers", {})
                        resp = client.post(url, json=body, headers=headers)
                    else:
                        headers = decl.get("headers", {})
                        resp = client.get(url, headers=headers)
                    resp.raise_for_status()
                    return resp.text
            except Exception as e:
                logger.warning(f"[prompt_var] API call to '{url}' failed: {e}")
                return None
        return None

    else:
        # Unknown source type — treat value as static if present
        val = decl.get("value")
        if val is not None:
            return str(val)
        logger.warning(f"[prompt_var] Unknown variable source type: '{source}'")
        return None


# ---------------------------------------------------------------------------
# Cascading resolution chain
# ---------------------------------------------------------------------------

def resolve_prompt_variables(
    variable_names: List[str],
    state: dict,
    mainwin: Any,
    prompt_variables: Optional[Dict[str, Any]] = None,
    skill_prompt_variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Resolve a list of variable names using the cascading resolution chain.

    Resolution priority (first match wins):
      1. state["prompt_refs"][var]                — explicit inputsValues written by build_node
      1.5 implicit from previous node tool_result — zero-config upstream variable passing
      2. prompt_variables[var]                    — prompt-level declaration
      3. skill_prompt_variables[var]              — skill-level mapping
      4. BUILTIN_PROVIDERS[var]                   — built-in provider
      5. ""                                       — fallback empty

    Args:
        variable_names:         List of variable names found in the prompt template.
        state:                  Current node state dict.
        mainwin:                Main window / app context object.
        prompt_variables:       Variable declarations from the prompt JSON's "variables" field.
        skill_prompt_variables: Variable declarations from skill.mapping_rules["prompt_variables"].

    Returns:
        Dict mapping variable name → resolved string value.
    """
    prompt_refs = state.get("prompt_refs", {}) or {}
    prompt_variables = prompt_variables or {}
    skill_prompt_variables = skill_prompt_variables or {}

    def _ordered_tool_result_items(st: dict) -> List[tuple[str, Any]]:
        """Return tool_result items in a stable recency-aware order."""
        tr = st.get("tool_result", {}) if isinstance(st, dict) else {}
        if not isinstance(tr, dict) or not tr:
            return []

        # Start with insertion order from dict (Py3.7+).
        ordered_keys = list(tr.keys())

        # If node timings exist, reorder by completion recency.
        try:
            attrs = st.get("attributes", {}) if isinstance(st, dict) else {}
            timings = attrs.get("__node_timings__", []) if isinstance(attrs, dict) else []
            if isinstance(timings, list) and timings:
                seen = set()
                timeline = []
                for rec in timings:
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("status") != "completed":
                        continue
                    node = rec.get("node")
                    if isinstance(node, str) and node in tr:
                        timeline.append(node)
                # Keep latest occurrence of each node, preserving recency.
                recency_desc = []
                for node in reversed(timeline):
                    if node in seen:
                        continue
                    seen.add(node)
                    recency_desc.append(node)
                if recency_desc:
                    ordered_keys = list(reversed(recency_desc))
                    # Append any keys that did not appear in timings.
                    for k in tr.keys():
                        if k not in seen:
                            ordered_keys.append(k)
        except Exception:
            pass

        return [(k, tr.get(k)) for k in ordered_keys]

    def _implicit_var_from_tool_result(var: str, st: dict) -> Any:
        """Zero-config variable resolution from previous node outputs.

        Supports:
        - previous_node_output / latest_output: latest completed node output
        - upstream_outputs: all previous outputs keyed by node id
        - upstream_node_ids: ordered node id list
        - arbitrary business fields (e.g. product_keyword, brand, model):
          first checks latest output top-level key, then falls back to other
          previous outputs by recency.
        - node_id variables: when var matches an upstream node id, return
          the entire node output (enabling {{node_name}} as a full-context alias).
        - tool_result.xxx: access specific field from state["tool_result"]
          e.g. {{tool_result.pend_research_result.recommended_price}}
        """
        # Handle tool_result.xxx format for accessing specific fields
        if var.startswith("tool_result."):
            parts = var.split(".", 2)  # ["tool_result", "node_name", "field"]
            if len(parts) >= 2:
                node_name = parts[1]
                tr = st.get("tool_result", {}) if isinstance(st, dict) else {}
                if isinstance(tr, dict) and node_name in tr:
                    node_output = tr[node_name]
                    if len(parts) == 3:
                        # Get specific field: {{tool_result.pend_research_result.recommended_price}}
                        field = parts[2]
                        if isinstance(node_output, dict):
                            return node_output.get(field)
                    else:
                        # Return the whole node output: {{tool_result.pend_research_result}}
                        return node_output
            return None

        items = _ordered_tool_result_items(st)
        if not items:
            return None

        def _try_parse_json_text(text: Any) -> Any:
            if not isinstance(text, str):
                return None
            s = text.strip()
            if not s:
                return None
            if not (s.startswith("{") or s.startswith("[")):
                return None
            try:
                return json.loads(s)
            except Exception:
                return None

        def _candidate_dicts(output: Any) -> List[dict]:
            """Collect possible business-payload dicts from a node output.

            Returns an ordered list of candidate dicts (outermost first), so callers
            can check top-level keys before falling back to nested ones.
            """
            out: List[dict] = []
            if not isinstance(output, dict):
                parsed = _try_parse_json_text(output)
                if isinstance(parsed, dict):
                    out.append(parsed)
                return out

            # Always include the raw output as the first candidate.
            out.append(output)

            # Common wrappers that may carry JSON-encoded business payload.
            for key in ("final", "result", "extracted_content", "content", "data"):
                val = output.get(key)
                if val is None:
                    continue
                parsed = _try_parse_json_text(val)
                if isinstance(parsed, dict) and parsed not in out:
                    out.append(parsed)

            # Handle "message" field containing business data.
            # This covers cases where the LLM output is:
            #   {"message": "plain text for user"}  → keep as-is
            #   {"message": "```json\n{...}\n```"}  → extract inner JSON
            #   {"message": "{...}"}              → parse as JSON
            msg_val = output.get("message")
            if isinstance(msg_val, str) and msg_val.strip():
                msg_stripped = msg_val.strip()
                # Check for fenced code blocks first
                if msg_stripped.startswith("```"):
                    # Strip markdown fences: ```json\n...\n```
                    fence_match = re.match(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```$", msg_stripped, re.DOTALL)
                    if fence_match:
                        inner_text = fence_match.group(1).strip()
                        parsed = _try_parse_json_text(inner_text)
                        if isinstance(parsed, dict) and parsed not in out:
                            out.append(parsed)
                else:
                    # Try plain JSON object string
                    parsed = _try_parse_json_text(msg_stripped)
                    if isinstance(parsed, dict) and parsed not in out:
                        out.append(parsed)

            return out

        def _extract_done_result_from_browser_use(output: Any) -> Optional[dict]:
            """Extract the done() JSON result from browser-use node output.
            
            Browser-use nodes store the done() action result differently from LLM nodes.
            The done() JSON is usually in nlp_annotation field or as part of result field.
            We need to extract just this clean JSON, not the full history with all actions.
            """
            if not isinstance(output, dict):
                return None
            
            # Check for nlp_annotation which often contains the done() result
            nlp = output.get("nlp_annotation")
            if isinstance(nlp, dict):
                result_data = nlp.get("result_data") or nlp.get("result") or nlp.get("content")
                if isinstance(result_data, dict):
                    # Check if this looks like a business JSON (has stage, platform, etc.)
                    if "stage" in result_data or "result" in result_data:
                        return result_data
            
            # Check for result field at top level
            result = output.get("result")
            if isinstance(result, dict):
                if "stage" in result or "success" in result:
                    return result
            
            # Check for message field containing clean JSON (not the full history)
            msg = output.get("message")
            if isinstance(msg, str) and msg.strip():
                # Only extract if message doesn't look like full history
                # Full history contains "actions", "all_model_outputs", "find_elements"
                if "all_model_outputs" not in msg and "find_elements" not in msg:
                    inner = _extract_inner_json(msg)
                    if inner and isinstance(inner, dict):
                        if "stage" in inner or "result" in inner:
                            return inner
            
            return None

        def _compose_search_keyword(payload: dict) -> str:
            """Resolve explicit search keyword from upstream output only."""
            if not isinstance(payload, dict):
                return ""
            direct = payload.get("search_keyword") or payload.get("product_keyword")
            if isinstance(direct, str) and direct.strip():
                return direct.strip()
            return ""

        upstream_map = {k: v for k, v in items}
        upstream_ids = [k for k, _ in items]

        if var in ("previous_node_output", "latest_output"):
            # Return the innermost business payload from the most recent node output.
            # tool_result values are already unwrapped (no llm_result wrapper).
            # First try state["result"]["tool_result"] (LLM nodes), then fallback to tool_result.
            candidates = _candidate_dicts(items[-1][1] if items else None)
            return candidates[-1] if candidates else (items[-1][1] if items else None)
        if var == "previous_node_id":
            # Return most recent node ID from tool_result
            if items:
                return items[-1][0]
            return None
        if var == "upstream_outputs":
            return upstream_map
        if var == "upstream_node_ids":
            return upstream_ids
        if var == "search_keyword":
            # Prefer latest upstream payload; then fallback by recency.
            for d in _candidate_dicts(items[-1][1] if items else None):
                kw = _compose_search_keyword(d)
                if kw:
                    return kw
            for _, output in reversed(items):
                for d in _candidate_dicts(output):
                    kw = _compose_search_keyword(d)
                    if kw:
                        return kw

        # --- Node-ID variable resolution (NEW) ---
        # When var matches an upstream node id, return the entire node output.
        # This enables {{node_name}} to inject the full node context into prompts.
        # e.g. {{llm_planner}} returns the complete planner node output.
        # Check both tool_result (MCP/code nodes) and state["result"] (LLM nodes).
        if var in upstream_map:
            node_output = upstream_map[var]
            if isinstance(node_output, dict):
                # Check if this is a browser-use node output (has full action history)
                msg = node_output.get("message")
                if isinstance(msg, str) and msg.strip():
                    # For browser-use nodes with full history, extract only done() result
                    if "all_model_outputs" in msg or "find_elements" in msg:
                        done_result = _extract_done_result_from_browser_use(node_output)
                        if done_result:
                            logger.info(f"[prompt_var] Extracted done() result from browser-use node '{var}'")
                            return done_result
                    else:
                        # Try to parse JSON from message field (handles both fenced and plain JSON)
                        candidates = _candidate_dicts(node_output)
                        if len(candidates) > 1:
                            # Return the innermost business payload (last candidate)
                            return candidates[-1]
                return node_output
            return str(node_output) if node_output is not None else None

        # Check for nested paths like product_profile.platforms.
        # This handles the common pattern where LLM output has nested structure:
        # {"product_profile": {"platforms": [...], "product_name": ...}}
        # NOTE: _search_nested is now defined at module level for clarity.

        # Prefer direct top-level business keys from latest node output.
        for d in _candidate_dicts(items[-1][1] if items else None):
            # First try top-level key
            if var in d:
                val = d.get(var)
                if val is not None:
                    # Only return top-level value if it's a scalar or deliberate full-object
                    if not isinstance(val, dict):
                        return val
                    # If top-level value is a dict, search nested
                    nested_val = _search_nested(val, var)
                    if nested_val is not None:
                        return nested_val
                    # Return the dict as-is (it's a deliberate object reference)
                    return val

        # Fallback: search older outputs by recency (latest -> oldest).
        for _, output in reversed(items):
            for d in _candidate_dicts(output):
                if var in d:
                    val = d.get(var)
                    if val is not None:
                        if not isinstance(val, dict):
                            return val
                        nested_val = _search_nested(val, var)
                        if nested_val is not None:
                            return nested_val
                        return val
        return None

    def _ref_val_to_str(val: Any) -> str:
        if isinstance(val, (dict, list)):
            return json.dumps(val, indent=2, ensure_ascii=False)
        if val is None:
            return ""
        return str(val)

    resolved = {}
    for var in variable_names:
        # DEBUG: Special logging for 'input' variable to help debug accumulation issues
        if var == "input":
            logger.debug(
                f"[prompt_var] resolving 'input': "
                f"state.input='{str(state.get('input', ''))[:100]}...' "
                f"state.messages[4]='{str(state.get('messages', ['N/A'])[4] if len(state.get('messages', [])) > 4 else 'N/A')[:100]}...' "
                f"state.events_count={len(state.get('events', []))}"
            )

        # 0. Handle dotted paths like {{result.llm_result.xxx}} or {{info_collector.product_name}}
        # Extract nested values from state directly
        if '.' in var:
            parts = var.split('.')
            current = state
            found = True
            for part in parts:
                if isinstance(current, dict):
                    current = current.get(part)
                else:
                    found = False
                    break
            if found and current is not None:
                resolved[var] = _ref_val_to_str(current)
                logger.debug(f"[prompt_var] '{var}' resolved from dotted path: {str(current)[:50]}...")
                continue

            # Fallback: if dotted path not found in state directly,
            # try treating first part as an upstream node ID and resolve via _implicit_var_from_tool_result.
            # This handles templates like {{info_collector.product_name}} where info_collector is a node ID.
            if len(parts) >= 2:
                node_id = parts[0]
                # Check if this node_id exists in tool_result or state["result"]
                node_output = _implicit_var_from_tool_result(node_id, state)
                if node_output is not None:
                    # Now navigate from the node output
                    current = node_output
                    found = True
                    for part in parts[1:]:  # Skip the first part (node_id)
                        if isinstance(current, dict):
                            current = current.get(part)
                        elif hasattr(current, part):
                            current = getattr(current, part)
                        else:
                            found = False
                            break
                    if found and current is not None:
                        resolved[var] = _ref_val_to_str(current)
                        logger.debug(f"[prompt_var] '{var}' resolved from upstream '{node_id}': {str(current)[:50]}...")
                        continue

        # 1. Explicit from state["prompt_refs"] (written by build_node from inputsValues)
        if var in prompt_refs:
            resolved[var] = _ref_val_to_str(prompt_refs[var])
            if var == "input":
                logger.debug(f"[prompt_var] 'input' resolved from prompt_refs: '{str(prompt_refs[var])[:100]}...'")
            continue

        # 1.2 Direct state key: {{input}} → state["input"] (the current invocation input).
        # This must take priority over implicit tool_result lookups which may return
        # stale condition-node outputs like {"all_done": false, "work_done": false}.
        if var == "input":
            _direct_input = state.get("input")
            if isinstance(_direct_input, str) and _direct_input.strip():
                resolved[var] = _direct_input
                logger.debug(f"[prompt_var] 'input' resolved from state['input']: '{_direct_input[:100]}...'")
                continue

        # 1.2b Same priority fix for {{human_input}} - must also use state["input"]
        # This fixes the bug where human_input gets polluted by upstream node outputs
        # like {"all_done": false, "work_done": false} from condition nodes.
        if var == "human_input":
            _direct_input = state.get("input")
            if isinstance(_direct_input, str) and _direct_input.strip():
                resolved[var] = _direct_input
                logger.debug(f"[prompt_var] 'human_input' resolved from state['input']: '{_direct_input[:100]}...'")
                continue
            # Fallback to attributes params if state["input"] is empty
            attrs = state.get("attributes", {}) or {}
            if isinstance(attrs, dict):
                tparams = attrs.get("params")
                if isinstance(tparams, dict):
                    # Try params.content
                    content = tparams.get("content")
                    if isinstance(content, str) and content.strip():
                        resolved[var] = content.strip()
                        logger.debug(f"[prompt_var] 'human_input' resolved from params.content: '{content[:100]}...'")
                        continue
                    # Try params.message.parts[0].text
                    try:
                        parts = (tparams.get("message") or {}).get("parts") or []
                        if parts and isinstance(parts, list) and isinstance(parts[0], dict):
                            text_val = parts[0].get("text")
                            if isinstance(text_val, str) and text_val.strip():
                                resolved[var] = text_val.strip()
                                logger.debug(f"[prompt_var] 'human_input' resolved from params.message.parts[0].text")
                                continue
                    except Exception:
                        pass
            # Fallback: last non-LLM message in state["messages"].
            # NOTE: ``break`` (not ``continue``) is required so the inner loop
            # stops at the first hit. Otherwise the ``resolved[var] = ""`` line
            # below would unconditionally overwrite the value we just found.
            messages = state.get("messages", [])
            _found = False
            for m in reversed(messages):
                if isinstance(m, str) and m.strip() and not m.startswith("llm:"):
                    resolved[var] = m.strip()
                    logger.debug(f"[prompt_var] 'human_input' resolved from messages: '{m[:100]}...'")
                    _found = True
                    break
            if not _found:
                # Nothing found anywhere — set empty to avoid an unresolved variable.
                resolved[var] = ""
            continue

        # 1.3 Special case: {{result}} → state["result"] (the LLM node output)
        # This is needed for templates like {{result.llm_result.xxx}}
        if var == "result":
            _direct_result = state.get("result")
            if isinstance(_direct_result, dict):
                resolved[var] = json.dumps(_direct_result, indent=2, ensure_ascii=False)
                logger.debug(f"[prompt_var] 'result' resolved from state['result']")
                continue

        if var == "llm_result":
            direct_result = state.get("result") if isinstance(state, dict) else None
            llm_out = direct_result.get("llm_result") if isinstance(direct_result, dict) else None
            if isinstance(llm_out, dict):
                resolved[var] = _ref_val_to_str(llm_out)
                logger.debug("[prompt_var] 'llm_result' resolved from state['result']['llm_result']")
                continue

        provider = get_provider(var)
        if provider:
            try:
                val = provider(state, mainwin)
                if val is not None:
                    resolved[var] = val
                    if var == "input":
                        logger.debug(f"[prompt_var] 'input' resolved from builtin provider: '{str(val)[:100]}...'")
                    continue
            except Exception as e:
                logger.warning(f"[prompt_var] builtin provider '{var}' failed: {e}")

        # 1.5 Implicit zero-config variables from previous node outputs.
        # This lowers prompt authoring cost:
        # - {{product_keyword}} can come directly from upstream JSON output.
        # - {{upstream_outputs}} is available for multi-incoming-edge scenarios.
        implicit_val = _implicit_var_from_tool_result(var, state)
        if implicit_val is not None:
            resolved[var] = _ref_val_to_str(implicit_val)
            if var == "input":
                logger.debug(f"[prompt_var] 'input' resolved from implicit: '{str(implicit_val)[:100]}...'")
            continue

        # 2. Prompt-level variable declaration
        if var in prompt_variables:
            val = _resolve_variable_declaration(prompt_variables[var], state, mainwin)
            if val is not None:
                resolved[var] = val
                if var == "input":
                    logger.debug(f"[prompt_var] 'input' resolved from prompt_variables: '{str(val)[:100]}...'")
                continue

        # 3. Skill-level variable declaration
        if var in skill_prompt_variables:
            val = _resolve_variable_declaration(skill_prompt_variables[var], state, mainwin)
            if val is not None:
                resolved[var] = val
                if var == "input":
                    logger.debug(f"[prompt_var] 'input' resolved from skill_prompt_variables: '{str(val)[:100]}...'")
                continue

        # 5. Fallback
        resolved[var] = ""
        if var == "input":
            logger.debug("[prompt_var] 'input' fell back to empty string")

    logger.debug(f"[prompt_var] Resolved {len(resolved)} variables: {list(resolved.keys())}")
    return resolved
