"""Generic front-desk PreDispatch fast-path (extracted 2026-04-23).

Previously this lived as a ~645-line nested ``async def
_maybe_run_frontdesk_dispatch_fastpath(agent_obj)`` inside
``build_node._run_browser_use`` (original lines 9553-10198).  It
violated our "functions should be small and focused" guideline and
tied several site-agnostic concerns (monitor lookup, tab discovery,
round-robin recipient selection, send_chat dispatch) to several
site-specific concerns (chat-thread scrape, msg-id dedup, dom-echo
fallback).

The site-specific concerns now live in
``hooks/external/<site>/pre_dispatch_enrich.py`` plugins (the
in-tree live-chat bundle carries the reference implementation).  This module owns **only** the generic skeleton and
discovers the plugin lazily by name from the ``preDispatch.site_plugin``
config field.

Design goals
------------

* Every function is short (< 120 LOC) and does one thing.
* All dependencies on ``build_node``-module-level state are injected
  via :class:`DispatchContext` so this module has zero core imports
  and can be unit-tested in isolation.
* The public entry-point is :func:`run`; :class:`DispatchConfig` and
  :class:`DispatchContext` are plain dataclasses.

Skip the extraction rationale? See Phase-4 refactor notes in the
project memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from utils.logger_helper import logger_helper as logger  # CN app logger is "eCan.cn"
from agent.ec_agents import agent_pool as _agent_pool

# ws050: system_message_filter reasons that signal a 转人工 handover (customer
# transferred to human + the site's auto-greeting/接入) and so should trigger our
# one-time ASCII-emoji acknowledgement. Excludes pure noise (已读/草稿/delivery).
_HANDOVER_ACK_REASONS = frozenset({
    "store_auto_greeting",
    "smart_cs_auto_greeting",
    "human_handover_notice",
    "store_assignment_notice",
    "transfer_to_human_label",
})


# ─── mt052D Day 1 — out-of-band (OOB) parallel dispatch foundation ─────
#
# Goal: when the LangGraph front-desk task is busy processing browser_event A
# and a new browser_event B arrives, dispatch B's customers in parallel
# IF none of them overlap with A's in-flight set.  See the multi-day plan
# in the mt052D commits.
#
# Day 1 (this commit) adds only the foundation — no behaviour change.  The
# entry point ``try_oob_dispatch`` is gated by env var ECAN_FRONTDESK_OOB_DISPATCH
# (default off) and currently only emits diagnostics about what WOULD fire.
# Day 2 wires it into the runner.py dequeue gate.  Day 3 enables in prod.

# Recipient picking (and its round-robin counter, dispatch_state["rr_index"])
# lives in agent/ec_agents/agent_pool.py, under its own lock (mt052D: the
# OOB parallel path must not race in-band dispatch on that counter).

# How long a front desk's discovered recipient pool is reused before it is
# looked up again (members added/stopped/disabled show up within this).
_POOL_REFRESH_S = float(os.environ.get("ECAN_POOL_REFRESH_S", "30") or 30)


def _atomic_rr_pick(dispatch_state: dict, n_recipients: int) -> int:
    """Atomically read-and-increment ``dispatch_state['rr_index']``.

    Returns the index into the recipient list this caller should use.
    The lock is global because the dispatch_state dict is per-agent and
    pre-mt052D there was no protection at all; a single global lock costs
    a single mutex hop per pick.  If profiling shows contention this
    becomes a per-agent lock later.
    """
    with _RR_LOCK:
        rr_idx = dispatch_state.get("rr_index", 0) % max(1, n_recipients)
        dispatch_state["rr_index"] = rr_idx + 1
        return rr_idx


# Per-customer in-flight tracking.  When OOB dispatch is enabled, a new
# browser_event can only be processed in parallel if NONE of its customers
# are already in-flight in another cycle.  Tracking lives at module scope
# because both the in-band (run()) and OOB paths need to read/write it.
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_CUSTOMERS: set[str] = set()


def acquire_customers(customers: set[str]) -> set[str]:
    """Atomically reserve a set of customers for dispatch.

    Returns the subset that was successfully acquired.  Customers already
    in-flight are skipped; the caller MUST release each acquired customer
    via ``release_customers`` once the dispatch completes (success or
    failure).
    """
    if not customers:
        return set()
    cust_strs = {str(c) for c in customers if c}
    with _INFLIGHT_LOCK:
        acquired = {c for c in cust_strs if c not in _INFLIGHT_CUSTOMERS}
        _INFLIGHT_CUSTOMERS.update(acquired)
    return acquired


def release_customers(customers: set[str]) -> None:
    """Release a set of customers acquired via ``acquire_customers``.

    Safe to call even when some customers weren't acquired by this caller
    — the set difference is computed under lock.
    """
    if not customers:
        return
    cust_strs = {str(c) for c in customers if c}
    with _INFLIGHT_LOCK:
        _INFLIGHT_CUSTOMERS.difference_update(cust_strs)


def get_inflight_customers() -> set[str]:
    """Snapshot of currently in-flight customers.  For diagnostics."""
    with _INFLIGHT_LOCK:
        return set(_INFLIGHT_CUSTOMERS)


# Module-level cache of the most recent dispatch invocation's
# (cfg, agent_obj, mainwin) tuple so the OOB path can synthesize a fresh
# DispatchContext without re-entering the LangGraph hook.  The ``state``
# dict is NOT cached — it's per-invocation and the OOB path builds its
# own fresh state from the new browser_event's snapshot body.
_OOB_DISPATCH_CACHE_LOCK = threading.Lock()
_OOB_DISPATCH_CACHE: dict[str, Any] = {}
# Several front desks in one process (one per store): each one's refs, by its
# agent id, so an OOB dispatch runs in the front desk whose queue it drains.
_OOB_DISPATCH_CACHE_BY_AGENT: dict[str, dict[str, Any]] = {}


def _agent_id_of(ctx: Any, agent_obj: Any) -> str:
    return str(getattr(ctx, "calling_agent_id", "") or
               getattr(getattr(agent_obj, "card", None), "id", "") or "")


def _cache_oob_dispatch_refs(
    *,
    cfg: Any,
    ctx: Any,
    agent_obj: Any,
) -> None:
    """Cache the references the OOB path needs to construct a fresh ctx.

    Called from run() at the start of each in-band invocation so the
    cache always reflects the most recent agent + config.  Storing the
    ctx as a whole works because DispatchContext is mostly composed of
    shared callables/dicts; only ``state`` and ``scope_key`` are
    invocation-specific and the OOB factory overrides them.

    mt052D-fix-1 (2026-05-29): also caches the front-desk's running
    asyncio loop.  The runner.py dequeue gate (which fires OOB) runs
    in a ThreadPoolExecutor thread that has no current event loop, so
    ``asyncio.get_event_loop()`` raised RuntimeError 100 % of the
    time in the 052D live test — every OOB attempt failed and logged
    a WARNING.  By caching the running loop here (from inside ``run()``
    which IS a coroutine) we can schedule the OOB coroutine onto it
    via ``run_coroutine_threadsafe`` from any thread.
    """
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    with _OOB_DISPATCH_CACHE_LOCK:
        _OOB_DISPATCH_CACHE["cfg"] = cfg
        _OOB_DISPATCH_CACHE["ctx"] = ctx
        _OOB_DISPATCH_CACHE["agent_obj"] = agent_obj
        _OOB_DISPATCH_CACHE["loop"] = running_loop
        _OOB_DISPATCH_CACHE["cached_at"] = time.monotonic()
        _aid = _agent_id_of(ctx, agent_obj)
        if _aid:
            _OOB_DISPATCH_CACHE_BY_AGENT[_aid] = dict(_OOB_DISPATCH_CACHE)


def _get_cached_oob_refs(agent_id: str = "") -> dict[str, Any] | None:
    """Return the cached refs or None if not yet populated. With several front
    desks cached, only *agent_id*'s -- never another front desk's."""
    with _OOB_DISPATCH_CACHE_LOCK:
        if "cfg" not in _OOB_DISPATCH_CACHE:
            return None
        if len(_OOB_DISPATCH_CACHE_BY_AGENT) > 1:
            refs = _OOB_DISPATCH_CACHE_BY_AGENT.get(str(agent_id or ""))
            return dict(refs) if refs else None
        return dict(_OOB_DISPATCH_CACHE)


def clear_oob_dispatch_cache() -> None:
    """Test helper — drop the cached refs.  Production code should not
    call this (the cache is overwritten on each run())."""
    with _OOB_DISPATCH_CACHE_LOCK:
        _OOB_DISPATCH_CACHE.clear()
        _OOB_DISPATCH_CACHE_BY_AGENT.clear()
    with _INFLIGHT_LOCK:
        _INFLIGHT_CUSTOMERS.clear()


def is_oob_enabled() -> bool:
    """Read the env var gate.  False (the default) keeps Day 1
    instrumentation-only behaviour."""
    raw = (os.getenv("ECAN_FRONTDESK_OOB_DISPATCH") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


# mt053H1 (2026-05-30): minimum eligible-customer count before OOB fires.
# Background: with OOB enabled on production where only 1-2 customers are
# active, the SPAWN trigger fires every ~1 s on ``task_busy_qd=1`` and each
# spawn attempts to scrape/open the customer's chat in a pool tab.  Under
# real live chat (not the emulator), the rapid chat-tab churn breaks the SPA's
# view of the conversation → ``Session not found in current conversations``
# cascade.  Customer trace 2026-05-30 13:09→13:32 (packet): 22 OOB spawns
# in 4.5 min with 2 customers active → turn-2 reply lost permanently,
# the site auto-closed the session at 13:32.  OOB's value comes from
# parallelizing a real backlog; at 1-2 customers in-band dispatch is
# already strictly better.  Default threshold = 3 so the behaviour matches
# the prior in-band-only path when load is low.
DEFAULT_OOB_MIN_CUSTOMERS: int = 3


def _oob_min_customers() -> int:
    raw = (os.getenv("ECAN_FRONTDESK_OOB_MIN_CUSTOMERS") or "").strip()
    if not raw:
        return DEFAULT_OOB_MIN_CUSTOMERS
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_OOB_MIN_CUSTOMERS
    return n if n >= 1 else DEFAULT_OOB_MIN_CUSTOMERS


def try_oob_dispatch(
    customers: set[str],
    *,
    reason: str = "",
    browser_event_items: list[dict] | None = None,
    agent_id: str = "",
) -> bool:
    """Attempt an out-of-band parallel dispatch for ``customers`` (in front
    desk *agent_id*'s context when several run).

    Returns True iff the OOB path acquired the customer set and spawned
    a dispatch task; False if the call was skipped (env disabled, no
    cache, all customers in-flight, no items match, or race lost).

    ``browser_event_items`` is the snapshot body's ``items`` list from
    the queued browser_event that triggered this attempt.  We filter
    it to the acquired customer set before dispatching so a third party
    arriving customer in the snapshot doesn't get double-dispatched by
    both the OOB and in-band paths.
    """
    if not customers:
        return False
    enabled = is_oob_enabled()
    refs = _get_cached_oob_refs(agent_id)
    inflight_now = get_inflight_customers()
    overlap = customers & inflight_now
    eligible = customers - overlap
    if not eligible:
        logger.debug(
            f"[mt052D] OOB dispatch SKIPPED: all customers in-flight "
            f"customers={customers} inflight={inflight_now} reason={reason!r}"
        )
        return False
    if refs is None:
        logger.info(
            f"[mt052D] OOB dispatch WOULD fire for {eligible!r} but cache "
            f"not yet populated (no in-band invocation has run); reason={reason!r}"
        )
        return False
    if not enabled:
        logger.info(
            f"[mt052D] OOB dispatch WOULD fire for {eligible!r} "
            f"(ECAN_FRONTDESK_OOB_DISPATCH disabled); inflight={inflight_now} "
            f"overlap={overlap} reason={reason!r}"
        )
        return False
    # mt053H1 (2026-05-30): require a minimum eligible-customer count so
    # OOB's chat-tab churn doesn't kick in for tiny backlogs where in-band
    # dispatch is strictly better.  See DEFAULT_OOB_MIN_CUSTOMERS docstring
    # for the customer trace that motivated this.
    _min_n = _oob_min_customers()
    if len(eligible) < _min_n:
        logger.info(
            f"[mt052D] OOB dispatch SKIPPED: only {len(eligible)} eligible "
            f"customer(s) < min {_min_n} (set ECAN_FRONTDESK_OOB_MIN_CUSTOMERS "
            f"lower to override); eligible={eligible!r} reason={reason!r}"
        )
        return False
    # When enabled, the Day 2 wiring will:
    #   acquire = acquire_customers(eligible)
    #   spawn an asyncio task that calls a synthetic dispatch
    #   release_customers(acquire) in the task's finally block
    # For Day 1 we acquire+release immediately so the locks are exercised
    # but no actual dispatch happens — this lets us run integration tests
    # without firing into the live agent.
    # Day 2: actually spawn the OOB dispatch task.  acquire_customers
    # gives us the customers we own for this cycle; the spawned task
    # releases them when it finishes (success or failure).
    acquired = acquire_customers(eligible)
    if not acquired:
        logger.debug(
            f"[mt052D] OOB acquire returned empty (race lost) for {eligible!r}"
        )
        return False
    items_to_dispatch = [
        i for i in (browser_event_items or [])
        if str(
            i.get("customer_id")
            or i.get("customer_name")
            or i.get("name")
            or ""
        ) in acquired
    ]
    if not items_to_dispatch:
        release_customers(acquired)
        logger.debug(
            f"[mt052D] OOB no items match acquired customers={acquired!r}"
        )
        return False
    # mt052D-fix-1 (2026-05-29): use the cached front-desk asyncio loop
    # from a worker thread instead of ``asyncio.get_event_loop()`` (which
    # raises RuntimeError in any thread without a current loop — i.e.,
    # the runner's ThreadPoolExecutor threads, which is where this code
    # actually runs in production).  ``run_coroutine_threadsafe`` is the
    # cross-thread schedule API.
    target_loop = refs.get("loop") if isinstance(refs, dict) else None
    if target_loop is None or getattr(target_loop, "is_closed", lambda: True)():
        release_customers(acquired)
        logger.debug(
            f"[mt052D] OOB skipped: no cached running loop "
            f"(target_loop={target_loop!r}); reason={reason!r}"
        )
        return False
    try:
        asyncio.run_coroutine_threadsafe(
            _run_oob_dispatch(
                items_to_dispatch, acquired, refs, reason=reason,
            ),
            target_loop,
        )
        logger.info(
            f"[mt052D] OOB dispatch SPAWNED for acquired={acquired!r} "
            f"reason={reason!r} (items={len(items_to_dispatch)})"
        )
        return True
    except Exception as _spawn_err:
        release_customers(acquired)
        logger.warning(
            f"[mt052D] OOB spawn failed for {acquired!r}: "
            f"{type(_spawn_err).__name__}: {_spawn_err}"
        )
        return False


async def _run_oob_dispatch(
    items: list[dict],
    acquired_customers: set[str],
    refs: dict[str, Any],
    *,
    reason: str = "",
) -> None:
    """Run an out-of-band dispatch for a non-overlapping customer set.

    Mirrors the in-band ``run()``'s per-item pipeline but works from
    the module-level cache instead of a fresh LangGraph state.  Always
    releases ``acquired_customers`` before returning.
    """
    cfg = refs.get("cfg")
    ctx = refs.get("ctx")
    agent_obj = refs.get("agent_obj")
    if cfg is None or ctx is None:
        release_customers(acquired_customers)
        logger.debug("[mt052D] OOB dispatch: refs missing cfg/ctx")
        return
    try:
        session = _fallback_session(agent_obj, ctx)
        if not session:
            logger.info(
                f"[mt052D] OOB dispatch skipped: no browser_session "
                f"for customers={acquired_customers!r}"
            )
            return
        dispatch_state = _resolve_dispatch_state(session, ctx, cfg)
        if not dispatch_state:
            logger.info(
                f"[mt052D] OOB dispatch skipped: no dispatch_state for "
                f"agent (in-band run hasn't populated it yet); "
                f"customers={acquired_customers!r}"
            )
            return
        service_agent_ids = list(dispatch_state.get("service_agents") or [])
        if not service_agent_ids:
            logger.info(
                f"[mt052D] OOB dispatch skipped: no service_agents in "
                f"dispatch_state for customers={acquired_customers!r}"
            )
            return
        sender_agent_id = str(ctx.calling_agent_id or "")
        enrich_fn = _load_enrich_plugin(cfg.site_plugin)
        # Reuse the in-band actionable parser so the OOB path applies
        # the same system-row + sidebar-filter logic.
        actionable = _extract_actionable_items(items, cfg)
        if not actionable:
            logger.debug(
                f"[mt052D] OOB dispatch: no actionable items after "
                f"extraction for customers={acquired_customers!r}"
            )
            return
        logger.info(
            f"[mt052D] OOB dispatch starting items={len(actionable)} "
            f"customers={acquired_customers!r} reason={reason!r}"
        )
        _t_start = time.monotonic()
        _results = await asyncio.gather(
            *(
                _dispatch_one_item(
                    item,
                    session=session,
                    ctx=ctx,
                    cfg=cfg,
                    dispatch_state=dispatch_state,
                    enrich_fn=enrich_fn,
                    sender_agent_id=sender_agent_id,
                    service_agent_ids=service_agent_ids,
                )
                for item in actionable
            ),
            return_exceptions=True,
        )
        dt_ms = int((time.monotonic() - _t_start) * 1000)
        n_ok = sum(
            1 for r in _results
            if isinstance(r, tuple) and r[1]  # assigned_row non-empty
        )
        n_err = sum(
            1 for r in _results if isinstance(r, BaseException)
        )
        logger.info(
            f"[mt052D] OOB dispatch finished items={len(actionable)} "
            f"ok={n_ok} err={n_err} dt_ms={dt_ms} "
            f"customers={acquired_customers!r}"
        )
    except Exception as _disp_err:
        logger.warning(
            f"[mt052D] OOB dispatch raised for customers="
            f"{acquired_customers!r}: "
            f"{type(_disp_err).__name__}: {_disp_err}"
        )
    finally:
        release_customers(acquired_customers)

_PROMPT_ACTIONABLE_ITEMS_KEY = "_ecan_predispatch_actionable_items"


def _live_chat_bridge():
    """Active live-chat bundle's runner bridge, or None (2026-08-02).

    Same convention as ``ec_tasks.runner._live_chat_bridge``: every
    site-specific capability this module used to lazy-import from the
    bundle now resolves through the ONE bridge object the bundle
    registers at import; a missing bridge degrades each guarded call
    site exactly like the old failed import did.
    """
    try:
        from agent.ec_skills import live_chat_dispatch
        return live_chat_dispatch.runner_bridge()
    except Exception:
        return None


def _live_chat_env(name):
    """Generic live-chat env read with legacy site-branded alias
    fallback (shared helper in live_chat_dispatch)."""
    try:
        from agent.ec_skills.live_chat_dispatch import live_chat_env
        return live_chat_env(name)
    except Exception:
        import os as _os
        return _os.getenv(name)

_PROMPT_ACTIONABLE_ITEMS_TS_KEY = "_ecan_predispatch_actionable_items_ts"
_PROMPT_ACTIONABLE_ITEMS_TTL_S = 10.0
_SITE_TYPING_LOCK_WAIT_S = 3.0
_SITE_TYPING_LOCK_POLL_S = 0.05
_TYPING_LOCK_ACTIVE_SENTINEL = "__typing_lock_active__"
# Self-rearm tunables (2026-05-11 fix for the "deferred customers never
# retried" gap).  When PreDispatch defers items because the typing-lock
# is held by an in-flight Q&A worker, the live-monitor never fires a
# re-trigger event (its ``emit_on=added`` rule with ``from_equals=customer``
# means our own outbound replies don't count, and the deferred customers'
# sidebar entries never change until they receive a new reply — which
# they're waiting on us for).  The reproduced 2026-05-11 12:00 run had
# 20 visible customers, 8 assigned, 11 deferred, 0 retried — only 8
# answers landed.  We schedule a single delayed asyncio.create_task
# that polls for typing-lock-stably-clear (queue drained), then re-runs
# ``run()`` on the same cfg/ctx so the deferred customers get a turn.
# Max-depth and ceiling caps protect against infinite rearm loops.
# 2026-05-19 reverted 30 → 12 along with the depth=1 revert in runner.py.
# The L2 bump was a follow-up to the depth=10 path that introduced
# starvation patterns under heavy queue contention; with depth=1
# restored, REARM rarely hits the cap.
_REARM_MAX_DEPTH = 12
_REARM_PER_ASSIGNED_S = 10.0    # rough per-customer typing+send time (observed ~8s)
_REARM_PER_DEFERRED_S = 3.0     # per-deferred proxy when assigned_count==0
_REARM_DRAIN_CEILING_S = 120.0  # absolute upper bound on a single rearm wait
_REARM_DRAIN_FLOOR_S = 20.0     # always wait at least this long before retry
_REARM_STABLE_CLEAR_S = 1.0     # typing-lock must be free this long → drained
_REARM_POLL_S = 0.3             # how often to poll typing-lock holder
_REARM_DEPTH_KEY = "_rearm_depth"
_REARM_TASK_KEY = "_rearm_task"
_REARM_CONTINUE_KEY = "_rearm_continue"
_REARM_LOOP: Any = None
_REARM_LOOP_THREAD: Any = None
_REARM_LOOP_LOCK = threading.Lock()

__all__ = [
    "DispatchConfig",
    "DispatchContext",
    "run",
]


# ─────────────────────────────── dataclasses ──────────────────────────────


@dataclass
class DispatchConfig:
    """Typed view of the ``inputs["preDispatch"]`` JSON blob.

    Build once per node invocation via :meth:`from_raw` then pass to
    :func:`run`.  Every field has a safe default so partial configs
    from the node editor still work.
    """

    enabled: bool = False
    source_monitor_label: str = ""
    require_url_path: str = ""
    allowed_statuses: set[str] = field(default_factory=lambda: {"ok", "empty", "no_match"})
    # item_fields — column-name aliases for the snapshot items.
    session_keys: list[str] = field(
        default_factory=lambda: ["session", "session_id", "customer_id"]
    )
    name_keys: list[str] = field(
        default_factory=lambda: ["customer_name", "name", "customer"]
    )
    chat_url_keys: list[str] = field(default_factory=lambda: ["chat_url"])
    chat_url_template: str = ""
    task_keywords: list[str] = field(default_factory=list)
    skill_keywords: list[str] = field(default_factory=list)
    flag_attr: str = "_ecan_frontdesk_dispatched_all"
    state_attr: str = "_ecan_frontdesk_dispatch_state"
    log_tag: str = "PreDispatch"
    fastpath_marker: str = "frontdesk_fastpath"
    history_prefix: str = "predispatch"
    assignment_extra_fields: list[str] = field(default_factory=list)
    site_plugin: str = ""  # "" → no enrichment; else the bundle's plugin name

    @classmethod
    def from_raw(cls, raw: dict | None) -> "DispatchConfig":
        """Parse the node-editor JSON blob into a typed config."""
        if not isinstance(raw, dict):
            return cls()
        item_fields = raw.get("item_fields") or {}
        if not isinstance(item_fields, dict):
            item_fields = {}
        recip = raw.get("recipient_filter") or {}
        if not isinstance(recip, dict):
            recip = {}
        extra_fields = raw.get("assignment_extra_fields") or []
        if not isinstance(extra_fields, list):
            extra_fields = []
        allowed = raw.get("allowed_statuses") or ["ok", "empty", "no_match"]
        return cls(
            enabled=bool(raw.get("enabled", False)),
            source_monitor_label=str(raw.get("source_monitor_label") or "").strip(),
            require_url_path=str(raw.get("require_url_path") or "").strip(),
            allowed_statuses={str(s).strip().lower() for s in allowed if str(s).strip()},
            session_keys=[str(k) for k in (item_fields.get("session_id") or ["session", "session_id", "customer_id"])],
            name_keys=[str(k) for k in (item_fields.get("customer_name") or ["customer_name", "name", "customer"])],
            chat_url_keys=[str(k) for k in (item_fields.get("chat_url") or ["chat_url"])],
            chat_url_template=str(raw.get("chat_url_template") or ""),
            task_keywords=[str(k).lower() for k in (recip.get("task_keywords") or []) if str(k).strip()],
            skill_keywords=[str(k).lower() for k in (recip.get("skill_keywords") or []) if str(k).strip()],
            flag_attr=str(raw.get("dispatched_flag_attr") or "_ecan_frontdesk_dispatched_all"),
            state_attr=str(raw.get("dispatch_state_attr") or "_ecan_frontdesk_dispatch_state"),
            log_tag=str(raw.get("log_tag") or "PreDispatch"),
            fastpath_marker=str(raw.get("result_marker_key") or "frontdesk_fastpath"),
            history_prefix=str(raw.get("history_prefix") or "predispatch"),
            assignment_extra_fields=[str(k) for k in extra_fields],
            site_plugin=str(raw.get("site_plugin") or "").strip(),
        )


@dataclass
class DispatchContext:
    """Injected dependencies + mutable module-level state from
    ``build_node``.  Passed to :func:`run` so this module has no
    core imports (avoids circular imports + makes unit testing easy).
    """

    # Runtime identifiers.
    state: dict
    calling_agent_id: str
    node_name: str
    mainwin: Any
    scope_key: str
    # Shared dicts owned by ``build_node`` module scope.
    cached_browser_sessions: dict  # scope_key → BrowserSession
    dispatch_state_by_agent: dict  # mutated
    customer_last_dispatched_msg_id: dict  # mutated on success
    auto_dispatch_last_agent_reply: dict  # read-only (populated by HOT-PATH-B)
    # Inflight lock helpers (live in build_node; injected to avoid circular import).
    is_dispatch_inflight: Callable[[str], float]
    mark_dispatch_inflight: Callable[[str], None]
    clear_dispatch_inflight: Callable[[str], None]
    inflight_ttl_s: float
    # Pure string helpers.
    normalize_dispatch_identity_key: Callable[[str], str]
    normalize_reply_text: Callable[[str], str]
    # str.format_map-compatible dict subclass that swallows missing keys.
    safe_format_dict: type
    # Optional site-specific hooks.  ``typing_holder_getter`` is
    # a zero-arg callable returning the current "who is currently
    # typing into the live chat" customer-key (set by HOT-PATH-B);
    # when set, the site's enrich plugin uses it to avoid stealing the
    # active chat session during a concurrent reply (see race-guard
    # documented under the bundle's ``typing_lock``).  ``None``
    # disables the guard (acceptable for sites without a typing lock).
    typing_holder_getter: Callable[[], str] | None = None


# ─────────────────────────────────── helpers ────────────────────────────────


class _RearmHandle:
    def __init__(self) -> None:
        self.future: Any = None
        self.task: Any = None

    def done(self) -> bool:
        fut = self.future
        return bool(fut is not None and fut.done())

    def cancel(self) -> bool:
        fut = self.future
        if fut is None:
            return False
        return bool(fut.cancel())

    def __await__(self):
        async def _wait():
            while self.future is None:
                await asyncio.sleep(0.01)
            return await asyncio.wrap_future(self.future)

        return _wait().__await__()


def _ensure_rearm_loop() -> Any:
    global _REARM_LOOP
    global _REARM_LOOP_THREAD
    with _REARM_LOOP_LOCK:
        if (
            _REARM_LOOP is not None
            and getattr(_REARM_LOOP, "is_running", lambda: False)()
            and _REARM_LOOP_THREAD is not None
            and getattr(_REARM_LOOP_THREAD, "is_alive", lambda: False)()
        ):
            return _REARM_LOOP

        ready = threading.Event()
        holder: dict[str, Any] = {}

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            holder["loop"] = loop
            ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        thread = threading.Thread(
            target=_thread_main,
            name="LiveChatPreDispatchRearm",
            daemon=True,
        )
        thread.start()
        if not ready.wait(timeout=2.0):
            raise RuntimeError("predispatch rearm loop did not start")
        _REARM_LOOP = holder["loop"]
        _REARM_LOOP_THREAD = thread
        return _REARM_LOOP


async def _detached_rearm_entry(
    handle: _RearmHandle,
    cfg: DispatchConfig,
    ctx: DispatchContext,
    agent_obj: Any,
    dispatch_state: dict,
    *,
    deferred_count: int,
    assigned_count: int,
) -> None:
    handle.task = asyncio.current_task()
    try:
        await _self_rearm_after_drain(
            cfg=cfg,
            ctx=ctx,
            agent_obj=agent_obj,
            dispatch_state=dispatch_state,
            deferred_count=deferred_count,
            assigned_count=assigned_count,
        )
    finally:
        if dispatch_state.get(_REARM_TASK_KEY) is handle:
            dispatch_state.pop(_REARM_TASK_KEY, None)
        handle.task = None


def _should_skip_for_event_type(state: dict, log_tag: str) -> bool:
    """PreDispatch is a customer-message fan-out; it must NOT run on
    agent-to-agent ``chat_message`` replies (those are HOT-PATH-B
    territory).  Running here would duplicate assignments because the
    resume scopes to a different cached browser session whose
    ``dispatch_state`` is empty.
    """
    try:
        evt = state.get("event_type") or state.get("event", {}).get("type") or ""
    except Exception:
        evt = ""
    if str(evt).strip().lower() == "chat_message":
        logger.info(
            f"[BrowserAutomation] {log_tag} skipped: event_type=chat_message "
            f"(agent-to-agent reply, handled by HOT-PATH-B; PreDispatch only "
            f"runs on customer browser_event)"
        )
        return True
    return False


def _event_type_from_state(state: dict) -> str:
    """Best-effort event type extraction across legacy/current state shapes."""
    if not isinstance(state, dict):
        return ""

    def _nested(obj: Any, *path: str) -> Any:
        cur = obj
        for key in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(key)
        return cur

    candidates = [
        state.get("event_type"),
        _nested(state, "event", "type"),
        _nested(state, "_event_envelope", "type"),
        _nested(state, "prompt_refs", "events", "event_type"),
        _nested(state, "prompt_refs", "events", "type"),
        _nested(state, "attributes", "browser_event", "event_type"),
        _nested(state, "attributes", "browser_event", "type"),
    ]
    for value in candidates:
        text = str(value or "").strip().lower()
        if text:
            return text
    return ""


def _is_browser_event_trigger(state: dict) -> bool:
    return _event_type_from_state(state) == "browser_event"


def _is_ws_frontier_event(state: dict) -> bool:
    """True when the triggering browser_event was detected by the WS observer
    (ws_observer.py stamps each item with ``source: "ws_frontier"`` and the
    normalized event with ``source_type == "ws_frontier"``). ws021 uses this to
    trust the WS-detected item over the live_monitor DOM snapshot, which can be
    frozen on a prior session under the dedicated detection tab.
    """
    if not isinstance(state, dict):
        return False
    be = state.get("browser_event") or (state.get("attributes") or {}).get("browser_event")
    if not isinstance(be, dict):
        return False
    if str(be.get("source") or "") == "ws_frontier":
        return True
    norm = be.get("normalized_event")
    if isinstance(norm, dict) and str(norm.get("source_type") or "") == "ws_frontier":
        return True
    body = be.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    return any(
        isinstance(it, dict) and str(it.get("source") or "") == "ws_frontier"
        for it in (items or [])
    )


def _ws_event_items(state: dict) -> list:
    """The WS-detected items from the PER-EVENT browser_event payload — isolated
    per pend_event resume. ws022 (Invariant 2): the shared
    ``_ecan_predispatch_actionable_items`` fallback that ws021 used can be
    overwritten by a CONCURRENT customer's turn on the single front-desk node, so
    A's PreDispatch reads B's (filtered-empty) result -> count=0 -> "no visible
    sessions" (39/60 turns in the 2026-06-07 1-to-6 run). The browser_event is the
    same per-event source ws020 already reads correctly in runner.py, so reading it
    here makes cross-customer contamination structurally impossible.
    """
    if not isinstance(state, dict):
        return []
    be = state.get("browser_event") or (state.get("attributes") or {}).get("browser_event")
    if not isinstance(be, dict):
        return []
    body = be.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    return [it for it in (items or []) if isinstance(it, dict)]


def _find_active_monitor(
    agent_obj, ctx: DispatchContext, cfg: DispatchConfig
) -> tuple[Any, dict, Any] | tuple[None, None, None]:
    """Locate an active ``EventMonitor`` whose label matches
    ``cfg.source_monitor_label`` on either the agent's live session or
    the cached session for this scope.  Returns
    ``(monitor_set, control_state, session)`` or ``(None, None, None)``.
    """
    browser_session = getattr(agent_obj, "browser_session", None)
    candidates = []
    for cand in (browser_session, ctx.cached_browser_sessions.get(ctx.scope_key)):
        if cand and cand not in candidates:
            candidates.append(cand)

    try:
        from agent.ec_skills.browser_use_extension.event_monitor_capability import (
            get_event_monitor_capability,
        )
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {cfg.log_tag} capability import failed: {exc}"
        )
        return None, None, None

    for cand in candidates:
        cap = get_event_monitor_capability(cand, create=False)
        monitor_set = cap.get_active_monitor_set() if cap else None
        if not monitor_set:
            continue
        for monitor in list(getattr(monitor_set, "monitors", []) or []):
            state = getattr(monitor, "state", None)
            mcfg = (state or {}).get("config") if isinstance(state, dict) else None
            if str(getattr(mcfg, "label", "") or "").strip() == cfg.source_monitor_label:
                return monitor_set, state, cand

    logger.info(
        f"[BrowserAutomation] {cfg.log_tag} skipped: no active monitor with "
        f"label={cfg.source_monitor_label!r} (scope={ctx.scope_key}, "
        f"candidates={len(candidates)})"
    )
    return None, None, None


def _validate_monitor_ready(control_state: dict, cfg: DispatchConfig) -> bool:
    """Check the monitor's last snapshot is in an allowed status AND
    (if required) on an allowed URL path.  Logs INFO and returns
    ``False`` when either check fails.
    """
    status = str(control_state.get("last_status") or "").strip().lower()
    current_url = str(control_state.get("last_current_url") or "").strip()
    if status not in cfg.allowed_statuses or (
        cfg.require_url_path and cfg.require_url_path not in current_url
    ):
        # Which set/tab and for how long: a set stuck in "starting" for minutes
        # means its DOM poll never ran (e.g. paused under a dead WS observer),
        # not a slow page — see "[EventMonitor] DOM poll paused" lines.
        _started = control_state.get("started_at") or control_state.get("last_check")
        _age = f"{time.time() - float(_started):.0f}s" if _started else "?"
        _tid = str(control_state.get("target_id") or "")
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} skipped: monitor not ready "
            f"(status={status}, current_url={current_url}, "
            f"require_path={cfg.require_url_path!r}, "
            f"set={control_state.get('monitor_set_id', '')}, target=…{_tid[-6:]}, "
            f"monitor_age={_age})"
        )
        return False
    return True


def _monitor_state_detail(control_state: dict | None, cfg: DispatchConfig) -> str:
    if not isinstance(control_state, dict):
        return "no control_state"
    status = str(control_state.get("last_status") or "").strip().lower()
    current_url = str(control_state.get("last_current_url") or "").strip()
    return (
        f"status={status}, current_url={current_url}, "
        f"require_path={cfg.require_url_path!r}"
    )


def _get_prompt_actionable_fallback(state: dict) -> tuple[bool, list[dict]]:
    """Return same-invocation actionable items computed by the prompt hook.

    The prompt-build hook runs before this late PreDispatch hook. During
    live-chat flood tests it can successfully compute actionable DOM rows, while
    the live monitor's control state is briefly ``starting`` by the time this
    hook asks for it. Use the prompt-hook rows as a short-lived fallback so
    transient monitor churn does not fall through into the slow browser-use
    LLM path.
    """
    if not isinstance(state, dict) or _PROMPT_ACTIONABLE_ITEMS_KEY not in state:
        return False, []
    raw_items = state.get(_PROMPT_ACTIONABLE_ITEMS_KEY)
    if not isinstance(raw_items, list):
        return False, []
    try:
        ts = float(state.get(_PROMPT_ACTIONABLE_ITEMS_TS_KEY) or 0.0)
    except Exception:
        ts = 0.0
    if ts <= 0.0 or (time.time() - ts) > _PROMPT_ACTIONABLE_ITEMS_TTL_S:
        return False, []
    return True, [dict(item) for item in raw_items if isinstance(item, dict)]


def _build_deferred_result(
    cfg: DispatchConfig,
    *,
    reason: str,
    detail: str = "",
    retry: bool = False,
) -> dict:
    payload = {
        "all_done": not retry,
        "work_done": False,
        "hot_path": True,
        "hot_path_type": "pre_dispatch_deferred",
        "reason": reason,
        "message": (
            f"{cfg.log_tag} deferred before LLM/browser-use fallback"
            + (f": {detail}" if detail else "")
        ),
    }
    if detail:
        payload["detail"] = detail
    if retry:
        payload["retry_pending"] = True
    return {
        "final": json.dumps(payload, ensure_ascii=False),
        "history": f"{cfg.history_prefix}:deferred:{reason}",
    }


def _current_typing_holder(ctx: DispatchContext) -> str:
    getter = getattr(ctx, "typing_holder_getter", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "").strip()
    except Exception as exc:
        logger.debug(
            f"[BrowserAutomation] typing-lock holder check failed: {exc}"
        )
        return ""


async def _wait_for_queue_drained(
    ctx: DispatchContext,
    cfg: DispatchConfig,
    *,
    deadline_s: float,
    stable_clear_s: float = _REARM_STABLE_CLEAR_S,
    poll_s: float = _REARM_POLL_S,
) -> bool:
    """Block until the typing-lock has been continuously free for
    ``stable_clear_s`` (queue drained) or until ``deadline_s`` elapses.

    Returns ``True`` when stably clear, ``False`` on deadline.  Used by
    the self-rearm task to know when it's safe to retry deferred
    customers without competing with an in-flight Q&A worker.
    """
    deadline = time.monotonic() + max(0.0, deadline_s)
    clear_since: float | None = None
    while time.monotonic() < deadline:
        holder = _current_typing_holder(ctx)
        now = time.monotonic()
        if holder:
            clear_since = None
        else:
            if clear_since is None:
                clear_since = now
            elif (now - clear_since) >= stable_clear_s:
                logger.info(
                    f"[BrowserAutomation] {cfg.log_tag} rearm: typing-lock "
                    f"stably clear for {stable_clear_s:.1f}s — queue drained"
                )
                return True
        await asyncio.sleep(poll_s)
    holder = _current_typing_holder(ctx)
    logger.info(
        f"[BrowserAutomation] {cfg.log_tag} rearm: drain wait expired after "
        f"{deadline_s:.1f}s (last holder={holder!r})"
    )
    return False


async def _self_rearm_after_drain(
    cfg: DispatchConfig,
    ctx: DispatchContext,
    agent_obj: Any,
    dispatch_state: dict,
    *,
    deferred_count: int,
    assigned_count: int,
) -> None:
    """Background coroutine that re-runs PreDispatch after the typing-lock
    queue drains, so customers deferred by ``typing_lock_active`` get a
    second chance without waiting for a customer-side message to wake
    up the live-monitor.

    Bounded by ``_REARM_MAX_DEPTH`` (per dispatch_state) so a chronic
    contention condition can't loop forever — each rearm increments the
    counter and bails out at the cap.  Successful rearms with no further
    deferrals reset the counter on the next normal run via
    :func:`_reset_rearm_depth_on_clean_run`.
    """
    try:
        while True:
            depth = int(dispatch_state.get(_REARM_DEPTH_KEY, 0)) + 1
            dispatch_state[_REARM_DEPTH_KEY] = depth
            if depth > _REARM_MAX_DEPTH:
                logger.warning(
                    f"[BrowserAutomation] {cfg.log_tag} rearm depth cap reached "
                    f"(depth={depth} max={_REARM_MAX_DEPTH}); leaving "
                    f"{deferred_count} deferred row(s) for the next live-monitor "
                    f"event to pick up"
                )
                return

            if assigned_count > 0:
                raw_estimate = float(assigned_count) * _REARM_PER_ASSIGNED_S
            else:
                raw_estimate = float(deferred_count) * _REARM_PER_DEFERRED_S
            drain_estimate_s = max(
                _REARM_DRAIN_FLOOR_S,
                min(_REARM_DRAIN_CEILING_S, raw_estimate),
            )
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} rearm scheduled: "
                f"depth={depth} deferred_count={deferred_count} "
                f"assigned_count={assigned_count} "
                f"drain_estimate_s={drain_estimate_s:.1f}"
            )
            dispatch_state.pop(_REARM_CONTINUE_KEY, None)
            await _wait_for_queue_drained(ctx, cfg, deadline_s=drain_estimate_s)
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} rearm: re-running "
                f"PreDispatch (depth={depth})"
            )
            await run(cfg, ctx, agent_obj)
            next_request = dispatch_state.pop(_REARM_CONTINUE_KEY, None)
            if not isinstance(next_request, dict):
                return
            deferred_count = int(next_request.get("deferred_count") or 0)
            assigned_count = int(next_request.get("assigned_count") or 0)
    except asyncio.CancelledError:
        # If the runner is shutting down our task gets cancelled — that's
        # the right behaviour, just exit quietly.
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} rearm cancelled (depth={depth})"
        )
        raise
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {cfg.log_tag} rearm depth={depth} "
            f"failed: {type(exc).__name__}: {exc}"
        )
    finally:
        # Clear the task reference so a later cycle can schedule again.
        if dispatch_state.get(_REARM_TASK_KEY) is asyncio.current_task():
            dispatch_state.pop(_REARM_TASK_KEY, None)
        dispatch_state.pop(_REARM_CONTINUE_KEY, None)


def _maybe_schedule_self_rearm(
    cfg: DispatchConfig,
    ctx: DispatchContext,
    agent_obj: Any,
    dispatch_state: dict,
    *,
    deferred_rows: list,
    assigned_rows: list,
) -> None:
    """Idempotently schedule a single in-flight rearm task per dispatch_state.

    Returns silently when there's nothing to do (no deferrals, or a
    rearm task is already running, or the depth cap is hit).

    Note: ``assigned_rows`` is allowed to be empty.  When a previous
    cycle's queue is still draining the typing-lock, the current cycle
    may produce 0 new assignments but still have deferred rows that
    need to be retried after the queue drains; loosened from the
    original ``deferred_rows AND assigned_rows`` condition because the
    2026-05-11 12:23:12 rearm chain broke exactly here (cycle had
    assigned=0 deferred=13, no rearm fired, 13 customers stuck).
    """
    if not deferred_rows:
        return
    # 2026-05-19 Fix C: gated behind tunable FRONTDESK_REARM_ENABLED
    # (per-node override → env ECAN_FRONTDESK_REARM_ENABLED →
    # DEFAULT_FRONTDESK_REARM_ENABLED = False).  v0.9.79 behaviour was
    # OFF — deferred customers wait for the next actual sidebar DOM
    # diff.  Commit 9299db8eb "fix flood test" added this REARM
    # mechanism to chase deferred rows by polling typing-lock until
    # it's stably clear, then re-running PreDispatch (up to 12 chained
    # levels).  Combined with B1 force-emit, this multiplied PreDispatch
    # firing rate under flood and contributed to the duplicate-dispatch
    # cascade documented in the 2026-05-19 customer log.
    try:
        _lc_tunables = _live_chat_bridge().tunables
        _state_for_tunables = getattr(ctx, "state", None) if ctx is not None else None
        _rearm_enabled = _lc_tunables.resolve_bool(
            "FRONTDESK_REARM_ENABLED",
            _lc_tunables.DEFAULT_FRONTDESK_REARM_ENABLED,
            _state_for_tunables,
        )
    except Exception:
        _rearm_enabled = False
    if not _rearm_enabled:
        logger.debug(
            f"[BrowserAutomation] {cfg.log_tag} rearm disabled by tunable — "
            f"leaving {len(deferred_rows)} deferred row(s) for the next "
            f"live-monitor event"
        )
        return
    existing = dispatch_state.get(_REARM_TASK_KEY)
    if existing is not None and not existing.done():
        current_handle = getattr(existing, "task", None)
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        if existing is current_task or (
            current_task is not None and current_handle is current_task
        ):
            dispatch_state[_REARM_CONTINUE_KEY] = {
                "deferred_count": len(deferred_rows),
                "assigned_count": len(assigned_rows),
            }
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} rearm chaining follow-up "
                f"for {len(deferred_rows)} deferred row(s)"
            )
            return
        else:
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} rearm already in flight; "
                f"skipping duplicate scheduling for {len(deferred_rows)} "
                f"deferred row(s)"
            )
            return
    if int(dispatch_state.get(_REARM_DEPTH_KEY, 0)) >= _REARM_MAX_DEPTH:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} rearm depth cap reached; "
            f"deferring {len(deferred_rows)} row(s) to the next live-monitor "
            f"event"
        )
        return
    try:
        loop = _ensure_rearm_loop()
        handle = _RearmHandle()
        future = asyncio.run_coroutine_threadsafe(
            _detached_rearm_entry(
                handle,
                cfg=cfg,
                ctx=ctx,
                agent_obj=agent_obj,
                dispatch_state=dispatch_state,
                deferred_count=len(deferred_rows),
                assigned_count=len(assigned_rows),
            ),
            loop,
        )
        handle.future = future
        dispatch_state[_REARM_TASK_KEY] = handle
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} rearm detached worker armed "
            f"for {len(deferred_rows)} deferred row(s)"
        )
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {cfg.log_tag} rearm scheduling failed: "
            f"{type(exc).__name__}: {exc}"
        )


def _reset_rearm_depth_on_clean_run(dispatch_state: dict) -> None:
    """Drop the rearm depth counter when a run completes without deferrals,
    so a subsequent contention event starts the depth counter from zero
    instead of inheriting the previous chain.
    """
    if dispatch_state.get(_REARM_DEPTH_KEY):
        dispatch_state[_REARM_DEPTH_KEY] = 0


async def _wait_for_typing_lock_clear(
    ctx: DispatchContext,
    cfg: DispatchConfig,
    *,
    wait_s: float = _SITE_TYPING_LOCK_WAIT_S,
) -> str:
    """Return empty when the chat page is safe to scrape; otherwise the holder.

    PreDispatch reads and clicks the same live-chat browser session used by
    response delivery.  If a reply is being typed, scraping sidebar rows
    would either steal focus or consume stale previews.  Wait briefly for
    normal sends, then defer so the loop can retry instead of marking the
    snapshot handled.
    """
    holder = _current_typing_holder(ctx)
    if not holder:
        return ""
    deadline = time.monotonic() + max(0.0, wait_s)
    while time.monotonic() < deadline:
        await asyncio.sleep(_SITE_TYPING_LOCK_POLL_S)
        holder = _current_typing_holder(ctx)
        if not holder:
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} resumed after "
                "typing lock cleared"
            )
            return ""
    logger.info(
        f"[BrowserAutomation] {cfg.log_tag} deferred: typing lock "
        f"held by {holder!r}; not scraping sidebar rows while a reply is "
        "being typed"
    )
    return holder


def _fallback_session(agent_obj, ctx: DispatchContext):
    session = getattr(agent_obj, "browser_session", None)
    if session:
        return session
    try:
        return ctx.cached_browser_sessions.get(ctx.scope_key)
    except Exception:
        return None


def _resolve_dispatch_state(
    session, ctx: DispatchContext, cfg: DispatchConfig
) -> dict:
    """Get-or-create the shared ``assigned_sessions`` / ``opened_tabs``
    state dict for this (agent, node).  Mirrored onto the session as
    an attribute so legacy attribute-based reads still work.
    """
    key = (str(ctx.calling_agent_id or ""), str(ctx.node_name or ""), cfg.state_attr)
    state = ctx.dispatch_state_by_agent.get(key)
    if not isinstance(state, dict):
        state = {"opened_tabs": {}, "assigned_sessions": {}}
        ctx.dispatch_state_by_agent[key] = state
    setattr(session, cfg.state_attr, state)
    return state


def _extract_actionable_items(
    raw_items: list, cfg: DispatchConfig
) -> list[dict]:
    """Parse the monitor snapshot rows into minimal dispatch entries.

    Items missing a resolvable ``session_id`` are dropped.  URLs are
    either picked from configured field names or rendered from the
    ``chat_url_template`` if none of the field names held a value.
    """
    def _pick_first(item: dict, keys: list[str]) -> str:
        for k in keys:
            v = item.get(k)
            if v is None:
                continue
            s = str(v).strip()
            if s:
                return s
        return ""

    actionable: list[dict] = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        try:
            first_system_row_match = (
                _live_chat_bridge().system_message_filter.first_system_row_match
            )
            system_reason = first_system_row_match(item)
            if system_reason:
                # ws050: a 转人工 handover / store-greeting / 接入 row means the
                # customer transferred to human and the site started its penalty
                # timer. Its auto-greeting does NOT count as our reply — send a
                # one-time ASCII emoji ack. Recorded here (customer in hand);
                # the placeholder sweeper drains + sends it (it has browser_session).
                if system_reason in _HANDOVER_ACK_REASONS:
                    try:
                        _note_handover_ack = (
                            _live_chat_bridge().placeholder_timer.note_handover_ack_needed
                        )
                        _ho_cust = str(
                            item.get("customer_name")
                            or item.get("customer_id")
                            or item.get("session_id")
                            or ""
                        ).strip()
                        if _ho_cust and not _ho_cust.startswith("card:"):
                            _note_handover_ack(_ho_cust)
                    except Exception as _ho_err:
                        logger.debug(
                            f"[BrowserAutomation] {cfg.log_tag} ws050 handover-ack "
                            f"note failed: {_ho_err}")
                pending_marker = any(
                    str(item.get(k) or "").strip()
                    for k in (
                        "pending_timer",
                        "unread_badge",
                        "unread",
                        "needs_action",
                    )
                )
                if not pending_marker:
                    logger.info(
                        f"[BrowserAutomation] {cfg.log_tag} filtered system row "
                        f"before dispatch reason={system_reason!r} "
                        f"customer={item.get('customer_name')!r} "
                        f"last_message={str(item.get('last_message') or '')[:80]!r}"
                    )
                    continue
                logger.info(
                    f"[BrowserAutomation] {cfg.log_tag} keeping pending "
                    f"system-looking row for thread enrichment "
                    f"reason={system_reason!r} customer={item.get('customer_name')!r}"
                )
                # 2026-05-25 mt040A: stamp the trigger reason on the item so
                # _scrape_and_override_last_message can detect "the only
                # reason we're dispatching is a system event, not a real
                # customer message" and defer.  Live trace 2026-05-25
                # 12:34:06 J14N9: store_auto_greeting kept-for-enrichment
                # triggered a dispatch on a pre-existing product card,
                # bot hallucinated 透气 answer (customer never asked),
                # that false reply then tripped mt017's HUMAN-INTERVENTION
                # for 2 min → customer ignored 7+ min.  Stamp is read by
                # enrich's mt040A defer check.
                item["_ecan_system_row_kept"] = system_reason
        except Exception as exc:
            logger.debug(
                f"[BrowserAutomation] {cfg.log_tag} system-row filter failed: {exc}"
            )
        session_id = _pick_first(item, cfg.session_keys)
        if not session_id:
            continue
        customer_name = _pick_first(item, cfg.name_keys)
        chat_url = _pick_first(item, cfg.chat_url_keys)
        if not chat_url and cfg.chat_url_template:
            try:
                from agent.ec_skills.build_node import _SafeFormatDict  # noqa: WPS433 — deferred to avoid top-level cycle
                chat_url = cfg.chat_url_template.format_map(_SafeFormatDict({
                    "session_id": session_id,
                    "customer_id": session_id,
                    "customer_name": customer_name,
                }))
            except Exception:
                chat_url = ""
        entry = {
            "customer_id": session_id,
            "session_id": session_id,
            "customer_name": customer_name,
            "chat_url": chat_url,
            # Preserve the original sidebar last_message for the enrich plugin's override.
            "last_message": str(item.get("last_message") or ""),
            # Preserve the live-monitor's ``identity_key`` (format:
            # ``<customer_name>|<last_message>``) so successful fastpath
            # dispatches can stamp ``_dispatched_identity_keys`` and the
            # later AUTO-DISPATCH filter in actionable_items.py can
            # recognise this customer as already-dispatched.  Without
            # this, the same customer message gets dispatched twice —
            # once via the fastpath here and once via the LLM-side
            # AUTO-DISPATCH inside ``_run_browser_use`` — causing
            # duplicate worker invocations and racing replies.
            "identity_key": str(item.get("identity_key") or ""),
        }
        for pending_key in (
            "pending_timer",
            "unread_badge",
            "unread",
            "needs_action",
        ):
            if pending_key in item:
                entry[pending_key] = item.get(pending_key)
        for extra_key in cfg.assignment_extra_fields:
            ek = str(extra_key)
            if ek and ek not in entry and ek in item:
                entry[ek] = item.get(ek)
        actionable.append(entry)
    return actionable


async def _open_tab_for_session(
    session,
    chat_url: str,
    session_id: str,
    opened_tabs: dict,
    log_tag: str,
) -> str:
    """Find a tab already pointed at *chat_url* or open a new one via
    CDP ``NavigateToUrlEvent``.  Returns the target id or ``""`` on
    failure.  Caches successful target ids in *opened_tabs* so repeated
    dispatches for the same session don't re-open.
    """
    cached = opened_tabs.get(session_id) or ""
    if cached:
        return cached

    sm = getattr(session, "session_manager", None)
    all_targets = sm.get_all_targets() if sm else {}

    def _find_target(url: str) -> str:
        for tid, tgt in (all_targets or {}).items():
            if getattr(tgt, "target_type", "") not in ("page", "tab"):
                continue
            if str(getattr(tgt, "url", "") or "").strip() == url:
                return str(tid or "")
        return ""

    tab_id = _find_target(chat_url) if chat_url else ""
    if tab_id:
        opened_tabs[session_id] = tab_id
        return tab_id
    if not chat_url:
        return ""

    try:
        if hasattr(session, "open_tab"):  # a StoreBrowser
            opened_tabs[session_id] = await session.open_tab(chat_url)
            return opened_tabs[session_id]
        from browser_use.browser.events import NavigateToUrlEvent
        await session.event_bus.dispatch(NavigateToUrlEvent(url=chat_url, new_tab=True))
        await asyncio.sleep(0.8)
        sm2 = getattr(session, "session_manager", None)
        all_targets2 = sm2.get_all_targets() if sm2 else {}
        for tid2, tgt2 in (all_targets2 or {}).items():
            if getattr(tgt2, "target_type", "") not in ("page", "tab"):
                continue
            if str(getattr(tgt2, "url", "") or "").strip().rstrip("/") == chat_url.rstrip("/"):
                tab_id = str(tid2)
                break
        if tab_id:
            opened_tabs[session_id] = tab_id
            logger.info(
                f"[BrowserAutomation] {log_tag} opened tab "
                f"tab_id=...{tab_id[-6:]} for session={session_id}"
            )
        return tab_id
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {log_tag} failed to open tab for "
            f"session={session_id}: {exc}"
        )
        return ""


# ── Listener-derived grouping ────────────────────────────────────────
# "Who is in my group?" is answered by the agents that DECLARED this sender
# on their pend_event node, not by a name convention. The declaration read
# here is the same context.senderId filter that decides whether a dispatch is
# accepted, so the group cannot drift from delivery.
#
# Why it matters: two stores on one machine both have 客服应答 tasks, so the
# keyword filter alone routes store A's customers to store B's agents —
# silently, with a wrong-store answer. Each store's Q&A tasks carry their own
# ``front_desk_agent_id`` (written at 快速生成 by cli/deploy/commands.py), so
# the listener sets are disjoint without any new concept.

def narrow_to_listeners(
    agents: list[dict], sender_agent_id: str, *, log_tag: str = "Dispatch"
) -> list[dict] | None:
    """Restrict a pool of agents to this sender's declared listeners.

    Public because both dispatch paths need it: this module's
    ``_resolve_recipient_agents``, and the site bundles, which build their own
    roster to inject into the front-desk prompt. Narrowing only one of them
    leaves the other free to dispatch across stores.

    Returns the narrowed pool, or ``None`` when strict mode is on and nobody
    is listening (the caller then aborts dispatch).

    Default is permissive: a skill whose pend_event nodes declare no sender
    keeps today's keyword-only behaviour, with a WARNING. Strict mode is what
    multi-store needs — it turns "nobody listening" into a hard stop rather
    than a broadcast — and is enabled once a deployment is validated.
    """
    if os.environ.get("ECAN_DISPATCH_USE_LISTENERS", "1") == "0":
        return agents
    strict = os.environ.get("ECAN_DISPATCH_LISTENERS_STRICT", "0") == "1"
    # Read the runner module out of sys.modules rather than importing it. This
    # module documents "no core imports (avoids circular imports)", and
    # ec_tasks.runner pulls in the whole agent stack. The check is also exactly
    # right: a TaskRunner cannot exist unless its module was imported, so an
    # absent module means there are no runners and nothing to narrow by.
    runner_mod = sys.modules.get("agent.ec_tasks.runner")
    if runner_mod is None:
        return agents
    try:
        listener_ids = set(runner_mod.find_my_listeners(sender_agent_id))
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {log_tag} listener lookup failed ({exc}); "
            f"falling back to recipient_filter"
        )
        return agents

    if not listener_ids:
        msg = (
            f"[BrowserAutomation] {log_tag} no agent has declared "
            f"{sender_agent_id[-8:]} as a permitted sender — the Q&A skills' "
            f"pend_event agentIds are unset, or their task_vars "
            f"front_desk_agent_id did not resolve"
        )
        if strict:
            logger.error(f"{msg}. Aborting dispatch (LISTENERS_STRICT=1).")
            return None
        logger.warning(f"{msg}. Falling back to recipient_filter.")
        return agents

    narrowed = [a for a in agents if a.get("id") in listener_ids]
    if not narrowed:
        msg = (
            f"[BrowserAutomation] {log_tag} {len(listener_ids)} listener(s) "
            f"declared {sender_agent_id[-8:]} but none is in the live pool "
            f"{[a.get('id', '')[-8:] for a in agents]}"
        )
        if strict:
            logger.error(f"{msg}. Aborting dispatch (LISTENERS_STRICT=1).")
            return None
        logger.warning(f"{msg}. Falling back to recipient_filter.")
        return agents

    if len(narrowed) != len(agents):
        logger.info(
            f"[BrowserAutomation] {log_tag} listener grouping narrowed pool "
            f"{len(agents)} -> {len(narrowed)}: {[a.get('id', '')[-8:] for a in narrowed]}"
        )
    return narrowed


def _resolve_recipient_agents(
    cfg: DispatchConfig,
    ctx: DispatchContext,
    sender_agent_id: str,
    dispatch_state: dict,
) -> list[str]:
    """Dynamic round-robin recipient discovery with per-dispatch_state
    caching.  Excludes the sender + disabled agents.  When a
    recipient_filter is configured, non-matching agents are excluded
    and an empty result aborts dispatch rather than silently falling
    back to "all live agents".
    """
    # Refreshed every _POOL_REFRESH_S: cached for good, a pool member added,
    # stopped or disabled after the first dispatch was never seen.
    cached = dispatch_state.get("service_agents")
    if cached and time.monotonic() - dispatch_state.get("service_agents_at", 0.0) < _POOL_REFRESH_S:
        return list(cached)

    try:
        from agent.mcp.server.chat_utils.chat_tools import list_chat_agents
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {cfg.log_tag} list_chat_agents import failed: {exc}"
        )
        return []

    all_agents = list_chat_agents(ctx.mainwin, {"exclude_self": sender_agent_id}).get("agents", [])

    def _is_live(a: dict) -> bool:
        s = str(a.get("status") or "").strip().lower()
        return bool(s) and s != "disabled"

    live = [a for a in all_agents if _is_live(a)]
    dropped = [a.get("id", "")[-8:] for a in all_agents if not _is_live(a)]
    if dropped:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} excluded {len(dropped)} "
            f"non-live agents from recipient pool: {dropped}"
        )

    listener_pool = narrow_to_listeners(live, sender_agent_id, log_tag=cfg.log_tag)
    if listener_pool is None:
        return []
    live = listener_pool

    def _matches(a: dict) -> bool:
        if cfg.task_keywords:
            tasks = [str(t).lower() for t in a.get("tasks", [])]
            if any(any(kw in t for t in tasks) for kw in cfg.task_keywords):
                return True
        if cfg.skill_keywords:
            skills = [str(s).lower() for s in a.get("skills", [])]
            if any(any(kw in s for s in skills) for kw in cfg.skill_keywords):
                return True
        return False

    has_filter = bool(cfg.task_keywords or cfg.skill_keywords)
    if has_filter:
        service = [a for a in live if _matches(a)]
        if not service:
            logger.warning(
                f"[BrowserAutomation] {cfg.log_tag} no live agents match "
                f"recipient_filter (task_keywords={cfg.task_keywords}, "
                f"skill_keywords={cfg.skill_keywords}); live_pool="
                f"{[a['id'][-8:] for a in live]}. Aborting dispatch — "
                f"configure recipient_filter to match an enabled agent's "
                f"task or skill."
            )
            return []
    else:
        service = list(live)

    ids = [a["id"] for a in service]
    changed = ids != cached
    try:
        _agent_pool.register_pool(
            sender_agent_id, ids, _agent_pool.settings_of(_agent_pool._default_lookup(sender_agent_id)))
    except Exception as exc:
        logger.debug(f"[BrowserAutomation] {cfg.log_tag} pool registration failed: {exc}")
    dispatch_state["service_agents"] = ids
    dispatch_state["service_agents_at"] = time.monotonic()
    dispatch_state.setdefault("rr_index", 0)
    if changed:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} discovered {len(service)} "
            f"recipient agents: {[a['id'][-8:] for a in service]}"
        )
    return ids


def _load_enrich_plugin(name: str) -> Callable | None:
    """Resolve a site-specific enrichment plugin by short name.

    Empty name → no plugin (pass-through).  Unknown name → logs WARN
    and returns ``None`` so dispatch proceeds without enrichment
    (preferable to hard-failing).
    """
    if not name:
        return None
    try:
        bridge = _live_chat_bridge()
        bridge_plugin_name = str(getattr(bridge, "site_plugin_name", "") or "")
    except Exception:
        bridge = None
        bridge_plugin_name = ""
    if bridge is not None and name == bridge_plugin_name:
        try:
            enrich_item = bridge.pre_dispatch_enrich.enrich_item
            logger.info(
                f"[BrowserAutomation] PreDispatch enrich plugin loaded: "
                f"{name}.pre_dispatch_enrich.enrich_item"
            )
            return enrich_item
        except Exception as exc:
            logger.warning(
                f"[BrowserAutomation] PreDispatch failed to load enrich "
                f"plugin {name!r}: {exc}"
            )
            return None
    logger.warning(
        f"[BrowserAutomation] PreDispatch unknown site_plugin={name!r}; "
        f"proceeding without enrichment"
    )
    return None


def _sender_store_id(ctx: "DispatchContext") -> str:
    """The front desk's own store, from its task variables in the run state."""
    try:
        from agent.ec_skills.prompt_variable_providers import resolve_store_id
        return str(resolve_store_id(getattr(ctx, "state", None)) or "").strip()
    except Exception:
        return ""


def _build_assignment_payload(item: dict, tab_id: str, cfg: DispatchConfig, store_id: str = "") -> dict:
    """Shape the JSON body of the ``send_chat`` dispatch call."""
    payload = {
        "customer_id": item["customer_id"],
        "session_id": item["session_id"],
        "chat_url": item.get("chat_url", ""),
    }
    # Which store this turn belongs to. A SHARED Q&A pool (one worker serving
    # several stores) answers from this store's knowledge only, so it comes from
    # the front desk's own task (*store_id*) first; the run scope is only a
    # fallback, because a dispatch from a timer or cold-start path may run
    # outside it (2026-11-18: an unscoped turn answered 抖音二号's buyer with the
    # other store's 家居服).
    _store = str(store_id or "").strip()
    if not _store:
        try:
            from utils.log_scope import get_scope
            _store = str((get_scope() or {}).get("store_id") or "").strip()
        except Exception:
            _store = ""
    if _store:
        payload["store_id"] = _store
    if tab_id:
        payload["tab_id"] = tab_id
    if item.get("customer_name"):
        payload["customer_name"] = item["customer_name"]
    # ── Fix C: Q&A-compatible payload ────────────────────────────────
    # Some recipients of this fastpath dispatch are Q&A workers (e.g.
    # ``飞鸽客户应答``) whose contract requires ``latest_message`` — the
    # customer's actual original message text — so the worker can answer
    # the customer's question.  Without it the worker falls back to a
    # generic "请详细描述一下" clarification template and the customer
    # never gets a real answer (the LLM-driven ``bu_send_chat`` path
    # provides this field correctly via Fix A in extension_tools_service,
    # but this fastpath bypasses ``bu_send_chat`` and so was missing it).
    #
    # ``item["last_message"]`` is populated by ``_parse_dispatch_items``
    # from the monitor snapshot's ``last_message`` field.  We only set
    # ``latest_message`` when the source value is non-empty so we don't
    # signal a Q&A dispatch with a blank value (which the worker prompt
    # treats as "missing").
    last_msg = str(item.get("last_message") or "").strip()
    if last_msg:
        payload["latest_message"] = last_msg
    source_msg_id = str(
        item.get("latest_message_msg_id")
        or item.get("source_customer_msg_id")
        or ""
    ).strip()
    if source_msg_id:
        payload["latest_message_msg_id"] = source_msg_id
    # ── Multimodal: customer-attached images ─────────────────────────
    # The hot-path scraper (the bundle's ``pre_dispatch_v2`` /
    # ``pre_dispatch_enrich``) populates ``item["last_message_attachments"]``
    # with a list of dicts ``{"kind": "image", "url": "...", "data_uri":
    # "data:image/...;base64,...", "alt": "..."}`` — ``data_uri`` present
    # on successful eager-fetch, ``fetch_error`` present on fallback.
    # We forward the list verbatim so the Q&A worker side can decide
    # how to surface it to its LLM (vision content parts when the model
    # supports vision; descriptive text-only fallback otherwise).
    atts = item.get("last_message_attachments")
    if isinstance(atts, list) and atts:
        raw_attachment_count = len(atts)
        # Defensive shallow copy + filter to JSON-serialisable dicts so
        # a malformed entry can't poison the send_chat envelope.
        cleaned: list[dict] = []
        try:
            compact_attachment = _live_chat_bridge().image_store.compact_attachment
        except Exception:
            compact_attachment = None
        for a in atts:
            if isinstance(a, dict) and (a.get("data_uri") or a.get("image_ref") or a.get("url")):
                cleaned.append(compact_attachment(a) if callable(compact_attachment) else dict(a))
        if cleaned:
            image_ref_count = sum(1 for a in cleaned if a.get("image_ref"))
            stripped_count = sum(1 for a in cleaned if a.get("data_uri_stripped"))
            total_bytes = sum(int(a.get("byte_len") or 0) for a in cleaned)
            logger.info(
                "[data-uri-mitigation] frontdesk_payload_attachments_compacted "
                "customer=%r raw_count=%d kept=%d image_refs=%d stripped=%d total_bytes=%d",
                item.get("customer_name") or item.get("customer_id") or item.get("session_id"),
                raw_attachment_count,
                len(cleaned),
                image_ref_count,
                stripped_count,
                total_bytes,
            )
            payload["latest_message_attachments"] = cleaned
    if getattr(_live_chat_bridge(), "follows_up_on_pictures", False):
        # Always present on such a site; {} says no earlier picture applies.
        from agent.ec_skills.turn_pictures import earlier_picture
        payload["earlier_picture"] = earlier_picture(
            _store, item["customer_id"], last_msg, payload.get("latest_message_attachments") or [],
            (item.get("product_context") or {}).get("goods_id") or "")
    for extra_key in cfg.assignment_extra_fields:
        ek = str(extra_key)
        if ek and ek in item and ek not in payload:
            payload[ek] = item.get(ek)
    # 2026-05-27 mt050J — forward prior customer message previews
    # (mt050E logic, originally only wired into actionable_items.py's
    # auto-dispatch).  The PreDispatch path (this file) is what
    # production actually runs — the auto-dispatch path almost never
    # fires.  Live trace 2026-05-27 showed ``customer_recent_messages``
    # NEVER appeared in any dispatch payload because mt050E was on the
    # wrong code path.
    try:
        _mt050j_ai = _live_chat_bridge().actionable_items
        _mt050j_get_recent = _mt050j_ai._get_recent_messages
        _mt050j_append_recent = _mt050j_ai._append_recent_message
        _mt050j_cust_id = str(
            payload.get("customer_id")
            or payload.get("customer_name")
            or ""
        ).strip()
        if _mt050j_cust_id:
            _mt050j_prior = _mt050j_get_recent(_mt050j_cust_id)
            if _mt050j_prior:
                payload["customer_recent_messages"] = _mt050j_prior
            # ws187: our own recent replies to THIS customer (oldest first) —
            # the Q&A LLM history is wiped every turn, so without this it never
            # knows what it already answered (consistency, "你刚说的…" follow-ups).
            try:
                _ws187_get_replies = (
                    _live_chat_bridge().actionable_items.get_recent_agent_replies
                )
                _ws187_replies = _ws187_get_replies(_mt050j_cust_id)
                if _ws187_replies:
                    payload["recent_agent_replies"] = _ws187_replies
            except Exception:
                pass
            # Append the CURRENT message preview so the NEXT dispatch
            # for this customer (whether via PreDispatch or auto-
            # dispatch) carries it in turn.  Done after the read so the
            # current turn's payload only carries PRIOR messages — no
            # duplication with ``latest_message``.
            _mt050j_text = str(
                payload.get("latest_message")
                or payload.get("last_message")
                or ""
            ).strip()
            if _mt050j_text:
                _mt050j_append_recent(_mt050j_cust_id, _mt050j_text)
    except Exception as _mt050j_err:
        logger.debug(
            f"[BrowserAutomation] mt050J recent-messages forward failed "
            f"(non-fatal): {_mt050j_err}"
        )
    add_promo_line(payload)
    add_profile_line(payload)
    return payload


def add_promo_line(payload: dict) -> None:
    """The store's current promotions ("[当前活动] 截至HH:MM：…", from the 运营
    agent's promotions refresh) at the end of customer_recent_messages, where
    the Q&A prompt reads it. Only the rarely used auto-dispatch path added it,
    so on this (production) path deal questions never saw the refreshed
    promotions and got generic, partly invented answers (2026-10-24 KEN)."""
    store_id = str(payload.get("store_id") or "").strip()
    if not store_id:
        return
    try:
        from knowledge.ks.service import get_service
        line = get_service().promo_line(store_id)
    except Exception:
        return
    if line:
        payload["customer_recent_messages"] = list(payload.get("customer_recent_messages") or []) + [line]


def profile_line_for(store_id, customer_id, text, customer_name="") -> str:
    """Read the buyer's message into their 用户画像 (who the item is for, age,
    size, budget...) and return the "[顾客画像] …" line for the Q&A turn, so a
    recommendation can use what was said turns ago; "" if nothing is known.
    A qa.eval test buyer ("eval-…") gets the line but no saved profile. Never raises."""
    store_id, customer_id = str(store_id or "").strip(), str(customer_id or "").strip()
    if not store_id or not customer_id:
        return ""
    try:
        from knowledge.ks.service import get_service
        return get_service().profile_line(store_id, customer_id, str(text or ""), str(customer_name or ""),
                                          save=not customer_id.startswith("eval-"))
    except Exception as e:
        logger.debug(f"[KS] buyer profile skipped: {e}")
        return ""


def add_profile_line(payload: dict) -> None:
    """The buyer's "[顾客画像] …" line after the turn's context (profile_line_for)."""
    line = profile_line_for(payload.get("store_id"), payload.get("customer_id"),
                            payload.get("latest_message"), payload.get("customer_name"))
    if line:
        payload["customer_recent_messages"] = list(payload.get("customer_recent_messages") or []) + [line]


async def _tab_for_item(session, chat_url: str, session_id: str, opened_tabs: dict, log_tag: str) -> str:
    """The tab a dispatched conversation is worked in. A site whose chat lives on
    ONE page (its bridge sets ``single_chat_page``) gets that page and never a new
    tab: on 拼多多 every extra chat tab logged the account in again and froze the
    store's page (2026-10-02 run: a new tab per dispatch, each kicking ours out)."""
    bridge = _live_chat_bridge()
    if bridge is not None and getattr(bridge, "single_chat_page", False):
        try:
            return str(await bridge.resolve_tab_target_id(session) or "")
        except Exception:
            return ""
    return await _open_tab_for_session(session, chat_url, session_id, opened_tabs, log_tag)


async def _dispatch_one_item(
    item: dict,
    *,
    session,
    ctx: DispatchContext,
    cfg: DispatchConfig,
    dispatch_state: dict,
    enrich_fn: Callable | None,
    sender_agent_id: str,
    service_agent_ids: list[str],
    dispatch_lock=None,
) -> tuple[str, str, str]:
    """Per-item pipeline: tab open → enrich → dedup → send_chat →
    bookkeeping.

    ws085: *dispatch_lock* (single-item WS path only) is the per-scope dispatch lock; it is
    RELEASED across the blocking forward send_chat and re-acquired before the post-send
    state write, so a ~10s synchronous QA round-trip no longer starves other customers.

    Returns ``(opened_row, assigned_row, failure_row)`` where each
    slot is either a descriptive string or ``""``.  The caller
    aggregates these into the final fastpath payload.
    """
    session_id = item["session_id"]
    chat_url = item.get("chat_url", "")
    log_tag = cfg.log_tag
    opened_tabs = dispatch_state.setdefault("opened_tabs", {})
    assigned_sessions = dispatch_state.setdefault("assigned_sessions", {})

    # Open tab first — instant, deterministic, costs no LLM tokens.
    tab_id = await _tab_for_item(session, chat_url, session_id, opened_tabs, log_tag)
    opened_row = session_id

    customer_key = ctx.normalize_dispatch_identity_key(
        item.get("customer_name") or item.get("customer_id") or session_id or ""
    )

    # Cross-scope dispatch-inflight guard (the single source of truth
    # for cross-agent dedup — per-dispatch_state.assigned_sessions is
    # not shared across scopes).
    #
    # IMPORTANT (race fix 2026-04-27): we **mark** inflight immediately
    # after passing the check, BEFORE the (slow) site-specific scrape
    # runs.  Previously the mark happened only after enrich + RR pick
    # (~500 ms-2 s later on the live site), leaving a wide window where
    # multiple parallel "新消息" events for the same customer all
    # passed the check, all did their scrape, and all dispatched —
    # resulting in 3 Q&A worker invocations within 4 s and the wrong
    # (oldest, stalest) reply being typed (observed live 2026-04-27
    # 10:33:01-05 for customer `sc`).
    #
    # Any early-return BELOW this point MUST release the lock — see
    # the explicit ``ctx.clear_dispatch_inflight(customer_key)`` calls
    # along each non-success path.
    try:
        inflight_age = ctx.is_dispatch_inflight(customer_key)
        if inflight_age > 0:
            current_text = str(
                item.get("last_message")
                or item.get("latest_message")
                or item.get("message")
                or ""
            )
            current_norm = ctx.normalize_reply_text(current_text) if current_text else ""
            assigned = assigned_sessions.get(session_id)
            prior_text = ""
            if isinstance(assigned, dict):
                prior_text = str(
                    assigned.get("latest_message")
                    or assigned.get("last_message")
                    or assigned.get("source_latest_message")
                    or ""
                )
            prior_norm = ctx.normalize_reply_text(prior_text) if prior_text else ""
            # Every photo reads "[图片]": a second one is told apart by its message id.
            _cur_id = str(item.get("latest_message_msg_id") or "")
            _new_picture = bool(
                enrich_fn is None and item.get("last_message_attachments") and _cur_id
                and isinstance(assigned, dict)
                and str(assigned.get("latest_message_msg_id") or "") not in ("", _cur_id)
            )
            # mt052K (2026-05-29): same idea as mt052I (pre-scrape branch)
            # applied to the inflight branch.  When the sidebar text is one
            # of our placeholder echoes, the customer's underlying question
            # is still unanswered — the four skip sites below would suppress
            # the legitimate re-dispatch (see 客户02/06/07 stuck-after-
            # stale-drop trace 2026-05-29 13:11→13:13 where every
            # ``PreDispatch mt052I pre-scrape ... override`` succeeded but
            # the very next call still hit ``inflight typed-text skip``
            # because the inflight branch had no symmetric override).
            # Compute once and reference at each skip site.
            try:
                _is_ph_text_inflight = (
                    _live_chat_bridge().dispatch_state.is_placeholder_text
                )
                _inflight_sidebar_is_placeholder = (
                    bool(current_text) and _is_ph_text_inflight(current_text)
                )
            except Exception:
                _inflight_sidebar_is_placeholder = False
            # 2026-05-19 Fix A: bot-reply DOM-echo guard for the inflight
            # supersede path.  Mirror of the same fix in
            # pre_dispatch_enrich._check_dom_echo_fallback (b).  Without
            # this, the sidebar last_message updating to OUR own reply
            # text (the site rendering the outbound bubble on the
            # customer's side) trips the "current_norm != prior_norm"
            # branch — supersede fires, inflight is cleared, and a
            # fresh duplicate dispatch goes out to a Q&A worker.  The
            # 2026-05-19 21:11 customer trace had packet "这件穿了会不
            # 会过敏" dispatched 5× via exactly this race.
            last_reply_norm = ""
            try:
                _last_reply_cache = ctx.auto_dispatch_last_agent_reply
            except Exception:
                _last_reply_cache = None
            if _last_reply_cache:
                last_reply_raw = str(
                    _last_reply_cache.get(customer_key, "") or ""
                )
                if last_reply_raw:
                    try:
                        last_reply_norm = ctx.normalize_reply_text(last_reply_raw)
                    except Exception:
                        last_reply_norm = ""
            if (
                last_reply_norm
                and current_norm
                and current_norm == last_reply_norm
            ):
                if _inflight_sidebar_is_placeholder:
                    logger.info(
                        f"[BrowserAutomation] {log_tag} mt052K inflight "
                        f"bot-reply-echo override session={session_id!r} "
                        f"cust={customer_key!r} — sidebar matches last reply "
                        f"but it's a PLACEHOLDER; allowing dispatch to continue "
                        f"(age={inflight_age:.1f}s)"
                    )
                    # Fall through.
                else:
                    logger.info(
                        f"[BrowserAutomation] {log_tag} inflight bot-reply-"
                        f"echo skip session={session_id!r} cust={customer_key!r} "
                        f"(sidebar text matches our last reply — DOM-echo, "
                        f"not a new customer turn; age={inflight_age:.1f}s, "
                        f"echo={current_text[:80]!r})"
                    )
                    return opened_row, "", ""
            # Multi-slot recent-reply ledger: also block supersede when
            # the sidebar echoes any of our recently-typed messages
            # (real reply OR placeholder).  Single-slot last_reply_norm
            # above misses placeholders typed after the real reply.
            try:
                _matches_recent_reply = (
                    _live_chat_bridge().dispatch_state.matches_recent_agent_reply
                )
            except Exception:
                _matches_recent_reply = None
            if (
                _matches_recent_reply is not None
                and current_text
                and _matches_recent_reply(customer_key, current_text)
            ):
                if _inflight_sidebar_is_placeholder:
                    logger.info(
                        f"[BrowserAutomation] {log_tag} mt052K inflight "
                        f"recent-echo override session={session_id!r} "
                        f"cust={customer_key!r} — sidebar matches a recent "
                        f"typed message but it's a PLACEHOLDER; allowing "
                        f"dispatch to continue (age={inflight_age:.1f}s)"
                    )
                    # Fall through.
                else:
                    logger.info(
                        f"[BrowserAutomation] {log_tag} inflight recent-echo "
                        f"skip session={session_id!r} cust={customer_key!r} "
                        f"(sidebar text matches a recent typed message — DOM-echo "
                        f"of real reply or placeholder; age={inflight_age:.1f}s, "
                        f"echo={current_text[:80]!r})"
                    )
                    return opened_row, "", ""
            # 2026-05-23 mt028: back-stop dom-echo guards with the no-TTL
            # typed-text set and the per-process baseline text from
            # mt021/mt028.  These catch the cases the TTL'd
            # recent_agent_replies ledger misses: process just
            # restarted (ledger empty) but yesterday's agent bubble
            # still in chat DOM.  Without these, the 2026-05-22 13:46
            # flood test cascaded 客户16/18/19 into 3-5 wasted dispatches
            # each because supersede fired on stale yesterday-text.
            if current_text:
                try:
                    _hi_dom = _live_chat_bridge().human_intervention
                    _baseline_txt = _hi_dom.get_baseline_text(customer_key)
                    if _baseline_txt and current_text.strip() == _baseline_txt.strip():
                        if _inflight_sidebar_is_placeholder:
                            logger.info(
                                f"[BrowserAutomation] {log_tag} mt052K inflight "
                                f"baseline-text override session={session_id!r} "
                                f"cust={customer_key!r} — baseline match is a "
                                f"PLACEHOLDER; allowing dispatch to continue"
                            )
                            # Fall through.
                        else:
                            logger.info(
                                f"[BrowserAutomation] {log_tag} inflight baseline-text "
                                f"skip session={session_id!r} cust={customer_key!r} "
                                f"(sidebar text matches mt028 pre-existing baseline; "
                                f"echo={current_text[:80]!r})"
                            )
                            return opened_row, "", ""
                    if _hi_dom.is_known_typed_text(customer_key, current_text):
                        if _inflight_sidebar_is_placeholder:
                            logger.info(
                                f"[BrowserAutomation] {log_tag} mt052K inflight "
                                f"typed-text override session={session_id!r} "
                                f"cust={customer_key!r} — known typed text is a "
                                f"PLACEHOLDER; allowing dispatch to continue "
                                f"(echo={current_text[:80]!r})"
                            )
                            # Fall through.
                        else:
                            logger.info(
                                f"[BrowserAutomation] {log_tag} inflight typed-text "
                                f"skip session={session_id!r} cust={customer_key!r} "
                                f"(sidebar text matches a bubble WE typed earlier; "
                                f"echo={current_text[:80]!r})"
                            )
                            return opened_row, "", ""
                except Exception:
                    pass
            if _new_picture:
                current_norm = f"{current_norm}|{_cur_id}"
            if assigned and current_norm and prior_norm and current_norm != prior_norm:
                logger.info(
                    f"[BrowserAutomation] {log_tag} inflight supersede "
                    f"session={session_id!r} cust={customer_key!r} "
                    f"(new sidebar text differs from prior assignment; "
                    f"age={inflight_age:.1f}s, current={current_text[:80]!r}, "
                    f"prior={prior_text[:80]!r})"
                )
                try:
                    ctx.clear_dispatch_inflight(customer_key)
                except Exception as clear_exc:
                    logger.debug(
                        f"[BrowserAutomation] {log_tag} inflight supersede "
                        f"clear failed for cust={customer_key!r}: {clear_exc}"
                    )
                # 2026-05-21 Fix A: cancel the orphaned placeholder timer
                # for the superseded turn.  Without this, the phantom
                # dispatch (e.g. PreDispatch mis-scraped an old agent
                # reply as a customer msg, dispatched it to Q&A which
                # never sends a useful reply) leaves its timer running.
                # That timer fires its full 3 placeholders AFTER the
                # real turn's own timer also fires its 3 → 6 placeholders
                # per customer (客户01-12 trace 01:02:35-01:03:18).  The
                # old src_msg_id lives in the assignment payload.
                try:
                    _prior_src_msg_id = ""
                    if isinstance(assigned, dict):
                        _prior_src_msg_id = str(
                            assigned.get("latest_message_msg_id") or ""
                        )
                    if _prior_src_msg_id:
                        _ph_timer_sup = _live_chat_bridge().placeholder_timer
                        if _ph_timer_sup.cancel(customer_key, _prior_src_msg_id):
                            logger.info(
                                f"[BrowserAutomation] {log_tag} inflight "
                                f"supersede cancelled orphan placeholder "
                                f"timer for cust={customer_key!r} "
                                f"old_src_msg_id={_prior_src_msg_id!r}"
                            )
                    # 2026-05-27 mt050K-(a) — also broad-cancel ALL
                    # active timers for the customer.  The targeted
                    # cancel above only handles the timer keyed on
                    # ``assigned.latest_message_msg_id``; if the prior
                    # turn was a different shape (card-turn template
                    # msg_id vs text-turn UUID), the targeted cancel
                    # misses it and the stale timer fires its
                    # placeholder for the wrong turn.  Live trace
                    # 2026-05-27 15:41:14: placeholder for the 15:40:58
                    # card turn fired 1 s after the 15:41:13 text-turn
                    # dispatch superseded it.  cancel_any_for_customer
                    # is idempotent + cheap, so we belt-and-braces
                    # broad-cancel here even when the targeted cancel
                    # already succeeded.
                    try:
                        _ph_timer_broad = _live_chat_bridge().placeholder_timer
                        _broad_cancelled = _ph_timer_broad.cancel_any_for_customer(
                            customer_key,
                        )
                        if _broad_cancelled:
                            logger.info(
                                f"[BrowserAutomation] {log_tag} mt050K "
                                f"broad-cancel removed {_broad_cancelled} "
                                f"placeholder timer(s) for cust="
                                f"{customer_key!r} on supersede"
                            )
                    except Exception as _ph_bcx:
                        logger.debug(
                            f"[BrowserAutomation] {log_tag} mt050K "
                            f"broad-cancel failed (non-fatal): {_ph_bcx}"
                        )
                except Exception as _ph_cx:
                    logger.debug(
                        f"[BrowserAutomation] {log_tag} supersede "
                        f"placeholder-cancel failed (non-fatal): {_ph_cx}"
                    )
                # mt050N-#1a (2026-05-27) — proactively clear the prior
                # turn's dedup ledger.  Background: when supersede fires,
                # the OLD turn's LLM is already in-flight (or its reply
                # is queued for delivery).  When that reply lands with
                # the now-stale source_msg_id, the JS source-guard
                # rejects it (stale_reply_source_msg_id) and direct-
                # delivery drops it.  mt046A's reactive clear at
                # runner.py only fires AFTER the drop is observed, but
                # by then the next EventMonitor tick has already
                # filtered the customer's earlier message out as
                # ``already_dispatched`` — the message is orphaned
                # forever (45 % of LLM outputs dropped silently per the
                # 2026-05-27 forensic).  Calling the clear NOW, at
                # supersede time, lets the next tick re-pick the old
                # turn for re-dispatch if its reply does drop.  Cost is
                # idempotent and cheap (prefix scan on a small dict).
                try:
                    _mt050n_clear = (
                        _live_chat_bridge().actionable_items
                        .clear_dispatched_identity_keys_for_customer
                    )
                    _cleared = _mt050n_clear(customer_key)
                    if _cleared:
                        logger.info(
                            f"[BrowserAutomation] {log_tag} mt050N-#1a "
                            f"proactively cleared {_cleared} identity_key "
                            f"entry(s) for cust={customer_key!r} on "
                            f"supersede so orphaned old turn can be "
                            f"re-dispatched if its reply drops"
                        )
                except Exception as _mt050n_exc:
                    logger.debug(
                        f"[BrowserAutomation] {log_tag} mt050N-#1a "
                        f"proactive clear failed (non-fatal): "
                        f"{_mt050n_exc}"
                    )
                # mt052O (2026-05-29): re-arm a placeholder timer for the
                # superseded customer.  Background: the mt050K broad-cancel
                # above pulls every timer for this customer because the
                # orphan timer for the OLD turn must die.  But the customer
                # is STILL waiting for an answer to whatever they just
                # typed.  When the re-dispatch we're about to attempt ends
                # up dedup-blocked (e.g. the site merged the new bubble into
                # the same msg_id as the prior bubble, so the thread-scrape
                # returns the OLD msg_id and PreDispatch's msg_id_dedup
                # short-circuits), no NEW placeholder ever gets armed and
                # the customer sees ~30-60 s of dead air before the real
                # reply finally lands.  客户11 trace 2026-05-29 14:12:49→
                # 14:13:33 was a 44 s silent stretch driven by exactly this.
                # Re-arm here using the new item's msg_id (or empty if not
                # yet resolved) — when re-dispatch succeeds, mt052F upgrades
                # the empty slot to the real msg_id; when re-dispatch is
                # dedup-blocked, the timer still fires and the customer
                # gets acknowledgment.
                try:
                    _lc_bridge_rearm = _live_chat_bridge()
                    _ph_timer_rearm = _lc_bridge_rearm.placeholder_timer
                    _mt052o_timeout = _lc_bridge_rearm.placeholder_timeout_s()
                    if _mt052o_timeout > 0:
                        _mt052o_new_msg_id = str(
                            item.get("latest_message_msg_id") or ""
                        )
                        _ph_timer_rearm.arm(
                            customer_key=str(customer_key),
                            source_msg_id=_mt052o_new_msg_id,
                            timeout_s=_mt052o_timeout,
                        )
                        logger.info(
                            f"[BrowserAutomation] {log_tag} mt052O re-armed "
                            f"placeholder timer for cust={customer_key!r} "
                            f"new_src_msg_id={_mt052o_new_msg_id!r} "
                            f"timeout={_mt052o_timeout}s after supersede "
                            f"broad-cancel (covers the case where re-dispatch "
                            f"is dedup-blocked so customer still gets ack)"
                        )
                except Exception as _mt052o_exc:
                    logger.debug(
                        f"[BrowserAutomation] {log_tag} mt052O re-arm "
                        f"failed (non-fatal): {_mt052o_exc}"
                    )
                # One reply per buyer turn: the new dispatch carries the earlier
                # message too and the earlier turn's reply is dropped at delivery
                # (拼多多 KEN 10-27: a replayed queue sent 3 messages to 3 Q&A tasks,
                # 3 replies, 3 charges). Sites with a thread re-scrape (enrich)
                # merge and guard stale replies themselves.
                _prior_id = str(assigned.get("latest_message_msg_id") or "") if isinstance(assigned, dict) else ""
                try:
                    from agent.ec_skills import live_chat_turns as _turns
                    _prior_open = not _turns.was_answered(customer_key, _prior_id)
                except Exception:
                    _turns, _prior_open = None, False
                if enrich_fn is None and prior_text.strip() and _prior_open:
                    _cur = str(item.get("last_message") or item.get("latest_message") or "").strip()
                    if prior_text.strip() not in _cur:
                        item["last_message"] = f"{prior_text.strip()}\n{_cur}".strip()
                    # Its pictures too: a photo then "这个有吗" is one question.
                    _prior_atts = assigned.get("latest_message_attachments") or []
                    if _prior_atts:
                        item["last_message_attachments"] = [
                            *_prior_atts, *(item.get("last_message_attachments") or [])]
                    _turns.mark_superseded(customer_key, _prior_id, prior_text)
                    logger.info(
                        f"[BrowserAutomation] {log_tag} inflight coalesce cust={customer_key!r}: "
                        f"the new turn carries the earlier message, whose own reply is dropped "
                        f"(merged={str(item.get('last_message') or '')[:80]!r})"
                    )
                assigned_sessions.pop(session_id, None)
            else:
                logger.info(
                    f"[BrowserAutomation] {log_tag} inflight skip "
                    f"session={session_id!r} cust={customer_key!r} "
                    f"(another dispatch is in flight, age={inflight_age:.1f}s, "
                    f"ttl={ctx.inflight_ttl_s}s)"
                )
                return opened_row, "", ""
    except Exception as exc:
        logger.debug(
            f"[BrowserAutomation] {log_tag} inflight check failed: {exc}"
        )

    # ── Mark inflight EARLY (closes the parallel-scrape race) ──
    _inflight_marked_early = False
    try:
        ctx.mark_dispatch_inflight(customer_key)
        _inflight_marked_early = True
        logger.debug(
            f"[BrowserAutomation] {log_tag} pre-acquired inflight lock "
            f"for cust={customer_key!r} BEFORE enrich/scrape "
            f"(prevents parallel-fire race)"
        )
    except Exception as exc:
        logger.debug(
            f"[BrowserAutomation] {log_tag} early mark_inflight failed "
            f"(non-fatal, fallback path remains): {exc}"
        )

    def _release_inflight_on_early_exit(reason: str) -> None:
        """Release the early-acquired inflight lock when we bail out
        BEFORE actually firing send_chat.  Without this, a skip during
        enrich (e.g. msg-id dedup, system-message filter) would leave
        the lock held for the full 30 s TTL and silently suppress this
        customer's NEXT genuine message."""
        if not _inflight_marked_early:
            return
        try:
            ctx.clear_dispatch_inflight(customer_key)
            logger.debug(
                f"[BrowserAutomation] {log_tag} released early inflight "
                f"lock for cust={customer_key!r} (reason={reason})"
            )
        except Exception as exc:
            logger.debug(
                f"[BrowserAutomation] {log_tag} early inflight release "
                f"failed: {exc}"
            )

    # Optional site-specific enrichment (ground-truth scrape + dedup).
    scraped_msg_id = ""
    if enrich_fn is not None:
        try:
            enrich = await enrich_fn(
                item=item,
                browser_session=session,
                customer_key=customer_key,
                session_id=session_id,
                log_tag=log_tag,
                assigned_sessions=assigned_sessions,
                customer_last_dispatched_msg_id=ctx.customer_last_dispatched_msg_id,
                auto_dispatch_last_agent_reply=ctx.auto_dispatch_last_agent_reply,
                normalize_reply_text=ctx.normalize_reply_text,
                typing_holder_getter=ctx.typing_holder_getter,
            )
        except Exception as exc:
            # Enrich raising is non-fatal but we MUST release the
            # early-inflight lock or this customer is stuck for 30 s.
            logger.warning(
                f"[BrowserAutomation] {log_tag} enrich_fn raised "
                f"({type(exc).__name__}: {exc!r}); releasing inflight "
                f"and continuing with sidebar-preview as last_message."
            )
            _release_inflight_on_early_exit(f"enrich_raised:{type(exc).__name__}")
            return opened_row, "", ""
        if not hasattr(enrich, "skip"):
            # ws007: belt-and-suspenders — an enrich plugin returning anything
            # other than an EnrichResult (e.g. a bare string from a skip path)
            # must NOT crash the whole item dispatch via `enrich.skip` and strand
            # the customer's turn. Treat it as "no enrichment", release the
            # inflight lock, and let the next cycle re-attempt.
            logger.warning(
                f"[BrowserAutomation] {log_tag} enrich_fn returned "
                f"{type(enrich).__name__} (expected EnrichResult) for "
                f"cust={customer_key!r}; proceeding without enrichment"
            )
            _release_inflight_on_early_exit("enrich_bad_return_type")
            return opened_row, "", ""
        if enrich.skip:
            skip_reason = enrich.skip_reason or "unspecified"
            _release_inflight_on_early_exit(f"enrich_skip:{skip_reason}")
            # mt052G (2026-05-29): when PreDispatch skips because the sidebar
            # text matches one of OUR own previously-typed bubbles (real reply
            # or placeholder echoing back via the sidebar's last_message), the
            # mt052C-armed placeholder timer for this customer is now orphaned —
            # there's no in-flight QA turn, so no cancel() will ever clear it,
            # and it ticks down to fire another placeholder.  客户13 trace
            # 2026-05-29 11:28:48→11:29:23: sidebar's last_message became our
            # own "人工服务正在回复中..." placeholder, dom-diff treated it as a
            # new added entry, mt052C armed, PreDispatch correctly typed_text-
            # skipped here, but the timer kept ticking → 11:29:08 placeholder
            # #1 fired → 11:29:23 #2 FINAL fired → both typed AFTER the real
            # reply was already in the chat.  Cancel the orphan timer so the
            # echo loop stops at the source.
            if skip_reason in {
                "dom_echo_pre_scrape",
                "recent_echo_pre_scrape",
                "baseline_text_pre_scrape",
                "typed_text_pre_scrape",
            }:
                try:
                    _ph_timer = _live_chat_bridge().placeholder_timer
                    _cancelled = _ph_timer.cancel_any_for_customer(customer_key)
                    if _cancelled:
                        logger.info(
                            f"[BrowserAutomation] {log_tag} mt052G cancelled "
                            f"{_cancelled} placeholder timer(s) for "
                            f"cust={customer_key!r} on enrich_skip="
                            f"{skip_reason!r} (sidebar echoes our own bubble; "
                            f"no real-reply turn will land to clear it)"
                        )
                except Exception as _ph_exc:
                    logger.debug(
                        f"[BrowserAutomation] {log_tag} mt052G placeholder "
                        f"timer cancel failed (non-fatal): {_ph_exc}"
                    )
            if skip_reason in {"typing_lock_active", "active_customer_mismatch"}:
                return "", "", _TYPING_LOCK_ACTIVE_SENTINEL
            return opened_row, "", ""
        scraped_msg_id = enrich.scraped_msg_id
        if scraped_msg_id:
            item["latest_message_msg_id"] = scraped_msg_id
        if enrich.should_clear_stale_assignment:
            assigned_sessions.pop(session_id, None)

    # Recipient pick: the least-loaded pool member, sticky on ties
    # (agent_pool.py; ECAN_POOL_PICK=0 = the old round-robin). Reserved
    # until send_chat returns, i.e. until the recipient has queued the turn.
    _prior = assigned_sessions.get(session_id)
    # After-sales turns (and every turn of a buyer with an open case) go to the
    # pool's 售后 agents; the rest to the others (aftersales_router.py).
    _pick_ids, _as_why = service_agent_ids, ""
    try:
        from agent.ec_agents import aftersales_router as _asr
        _pick_ids, _as_why = _asr.route(
            sender_agent_id, customer_key,
            str(item.get("last_message") or item.get("latest_message") or ""), service_agent_ids,
            has_media=bool(item.get("latest_message_attachments")))
    except Exception as _as_exc:
        logger.debug(f"[BrowserAutomation] {log_tag} after-sales routing skipped: {_as_exc}")
    recipient_agent_id = _agent_pool.pick(
        _pick_ids, dispatch_state,
        prefer_id=str((_prior or {}).get("recipient_agent_id") or "") if isinstance(_prior, dict) else "",
        pool_id=sender_agent_id,   # only this front desk's active members (6c)
    )
    if _as_why:
        logger.info(f"[aftersales] {log_tag} cust={customer_key!r} -> ...{recipient_agent_id[-8:]} ({_as_why})")
        if _as_why == "aftersales:new" and recipient_agent_id:
            _asr.claim(sender_agent_id, customer_key, recipient_agent_id,
                       str(item.get("last_message") or item.get("latest_message") or ""))

    assignment_payload = _build_assignment_payload(item, tab_id, cfg, store_id=_sender_store_id(ctx))
    if "store_id" not in assignment_payload:
        logger.info(f"[BrowserAutomation] {log_tag} dispatch for cust={customer_key!r} carries no store_id "
                       f"(front desk has no store variable and no run scope)")

    # Re-mark inflight just before send_chat — idempotent if already
    # held from the early acquire above; the timestamp refresh extends
    # the TTL so a slow QA worker doesn't free the lock prematurely.
    try:
        ctx.mark_dispatch_inflight(customer_key)
        logger.debug(
            f"[BrowserAutomation] {log_tag} acquired inflight lock for "
            f"cust={customer_key!r} (recipient=...{recipient_agent_id[-6:]})"
        )
    except Exception as exc:
        logger.debug(
            f"[BrowserAutomation] {log_tag} inflight acquire failed: {exc}"
        )

    try:
        from agent.mcp.server.chat_utils.chat_tools import send_chat
    except Exception as exc:
        logger.warning(
            f"[BrowserAutomation] {log_tag} send_chat import failed: {exc}"
        )
        _agent_pool.release(recipient_agent_id)
        try:
            ctx.clear_dispatch_inflight(customer_key)
        except Exception:
            pass
        return opened_row, "", f"{session_id}: send_chat import failed: {exc}"

    # 2026-05-23 mt027 (Tier 4): with parallelisation re-enabled in
    # ``_run_with_lock_held``, the synchronous ``send_chat`` call needs
    # to be offloaded to the thread-pool executor — otherwise the sync
    # blocking HTTP POST inside a2a_send_chat_message_sync (~400-1100
    # ms) would block the event loop and ALL N concurrent items would
    # still effectively serialise on this single call.
    _send_payload = {
        "sender_agent_id": sender_agent_id,
        "recipient_agent_id": recipient_agent_id,
        "chat_id": session_id,
        "message": json.dumps(assignment_payload, ensure_ascii=False),
        "message_type": "text",
        "async_send": False,
    }
    _t_send_start = time.monotonic()
    _send_loop = asyncio.get_running_loop()
    # ws085: DROP the per-scope dispatch lock across the blocking forward send_chat. With
    # async_send=False, sync_task_wait_in_line blocks for the ENTIRE QA round-trip (LLM +
    # reply, ~7-10s); holding the per-scope lock that long is what starved every other
    # customer's WS turn past its 15s wait -> pre_dispatch_busy drop (ws084). dispatch_inflight
    # (re-marked just above) already guards THIS customer against double-dispatch while
    # unlocked, so the lock is redundant here. Re-acquired in finally before the post-send
    # assigned_sessions write. Only set for single-item WS dispatch (_dispatch_lock).
    _lock_dropped = False
    if dispatch_lock is not None:
        try:
            if dispatch_lock.locked():
                dispatch_lock.release()
                _lock_dropped = True
                logger.debug(
                    f"[BrowserAutomation] {log_tag} ws085 released dispatch lock across "
                    f"send_chat cust={customer_key!r}")
        except RuntimeError:
            _lock_dropped = False
    try:
        send_result = await _send_loop.run_in_executor(
            None, send_chat, ctx.mainwin, _send_payload,
        )
    finally:
        _agent_pool.release(recipient_agent_id)
        if _lock_dropped:
            # ws175: THE cold-start freeze root cause (proven by the 2026-07-13
            # 09:43:34 STALL-DIAG live dump — innermost frame was THIS line).
            # This used to be a bare synchronous dispatch_lock.acquire() executed
            # ON the CDP-handler loop. When a sibling dispatch coroutine (same
            # loop; scan/WS-observer routed) grabbed the scope lock during our
            # unlocked send window, the re-acquire blocked the loop thread — and
            # the holder needs THAT loop to tick to ever finish and release:
            # self-deadlock, loop frozen until app restart (09:43:47->09:49+
            # heartbeat dark, scans dark, ws174 submit never started; identical
            # signature 2026-07-12 22:32). Intermittent because it needs the
            # burst interleaving — exactly the 3-customer cold-start tests.
            # Fix: run the blocking acquire on an executor thread so the loop
            # stays live; the holder then completes and releases in bounded
            # time. Semantics preserved: we always end up holding the lock, so
            # run()'s outer finally-release remains correct.
            def _ws175_reacquire_blocking() -> None:
                _waited = 0.0
                while not dispatch_lock.acquire(timeout=10.0):
                    _waited += 10.0
                    logger.warning(
                        f"[BrowserAutomation] {log_tag} ws175 post-send lock "
                        f"re-acquire still waiting {_waited:.0f}s "
                        f"cust={customer_key!r} (holder slow; loop stays live)"
                    )

            await _send_loop.run_in_executor(None, _ws175_reacquire_blocking)
    _send_ms = int((time.monotonic() - _t_send_start) * 1000)
    logger.debug(
        f"[LIVE-CHAT-FRONTDESK-TIMING] {log_tag} send_chat customer={customer_key!r} "
        f"dt_ms={_send_ms}"
    )
    if send_result.get("success"):
        assigned_sessions[session_id] = {
            "recipient_agent_id": recipient_agent_id,
            "message_id": str(send_result.get("message_id") or ""),
            "timestamp": int(send_result.get("timestamp") or 0),
            "latest_message": str(assignment_payload.get("latest_message") or ""),
            "last_message": str(assignment_payload.get("latest_message") or ""),
            "latest_message_msg_id": str(
                assignment_payload.get("latest_message_msg_id") or ""
            ),
            "latest_message_attachments": assignment_payload.get("latest_message_attachments") or [],
        }
        if scraped_msg_id:
            ctx.customer_last_dispatched_msg_id[customer_key] = scraped_msg_id
        # Phase 3.5 placeholder-timer guardrail: arm a per-turn timer
        # so a stand-by message ("您好，稍等一下哦~") is auto-typed if
        # the real reply hasn't been delivered within the configured
        # deadline.  Resets the site's red-flag clock without waiting for
        # the actual Q&A turn.  Disabled by default (tunable defaults
        # to timeout=0); operator opts in via
        # the bundle's placeholder-timeout tunable (e.g. =20).
        try:
            _lc_bridge_arm = _live_chat_bridge()
            _ph_timeout = _lc_bridge_arm.placeholder_timeout_s()
            if _ph_timeout > 0:
                _ph_timer_arm = _lc_bridge_arm.placeholder_timer
                _ph_timer_arm.arm(
                    customer_key=str(customer_key or ""),
                    source_msg_id=str(scraped_msg_id or ""),
                    timeout_s=_ph_timeout,
                )
        except Exception as _ph_arm_err:
            logger.debug(
                f"[BrowserAutomation] {log_tag} placeholder timer arm "
                f"failed (non-fatal): {_ph_arm_err}"
            )
        # ── Cross-path dedup: stamp the AUTO-DISPATCH identity-key
        #   table so the LLM-side AUTO-DISPATCH (in
        #   actionable_items.py) recognises this customer as already
        #   handled and skips its own dispatch.  Both paths share the
        #   same ``_dispatched_identity_keys`` dict; they were just
        #   never wired together.  Best-effort import — if
        #   actionable_items isn't loaded (no live-chat bundle) we silently
        #   no-op.
        try:
            _ident = str(item.get("identity_key") or "").strip()
            if _ident:
                _ai_identity_keys = (
                    _live_chat_bridge().actionable_items._dispatched_identity_keys
                )
                import time as _t
                _ai_identity_keys[_ident] = _t.time()
                logger.debug(
                    f"[BrowserAutomation] {log_tag} stamped AUTO-DISPATCH "
                    f"identity_key={_ident!r} so the LLM-side path skips "
                    f"this customer."
                )
        except Exception as _stamp_exc:
            logger.debug(
                f"[BrowserAutomation] {log_tag} cross-path identity-key "
                f"stamp failed (non-fatal): {_stamp_exc}"
            )
        assigned_row = (
            f"{session_id}->{recipient_agent_id[-6:]} "
            f"msg={str(send_result.get('message_id') or '')[:8]}"
        )
        # Grep-friendly per-customer state marker — one [LIVE-CHAT-CUSTOMER-STATE]
        # at every junction.  Search with:
        #   grep "LIVE-CHAT-CUSTOMER-STATE.*客户XX" runlogs/eCan.log
        logger.info(
            f"[LIVE-CHAT-CUSTOMER-STATE] cust={customer_key!r} "
            f"phase=dispatched recipient=...{recipient_agent_id[-6:]} "
            f"msg_id={str(send_result.get('message_id') or '')[:8]}"
        )
        return opened_row, assigned_row, ""

    # send_chat failed → release the inflight lock so this customer
    # isn't blocked for the full TTL on a no-op.
    try:
        ctx.clear_dispatch_inflight(customer_key)
    except Exception:
        pass
    return (
        opened_row,
        "",
        f"{session_id}: assignment failed: {send_result.get('error', 'unknown error')}",
    )


def _build_result_payload(
    cfg: DispatchConfig,
    actionable: list[dict],
    opened_rows: list[str],
    assigned_rows: list[str],
    failure_rows: list[str],
    deferred_rows: list[str] | None = None,
) -> dict:
    """Final result dict returned to the caller when dispatch ran
    (even partially).  Matches the shape of the legacy inline
    ``_maybe_run_frontdesk_dispatch_fastpath`` return.
    """
    deferred_rows = deferred_rows or []
    payload = {
        "all_done": not bool(deferred_rows),
        "work_result": {
            cfg.fastpath_marker: True,
            "visible_session_count": len(actionable),
            "opened_count": len(opened_rows),
            "assigned_count": len(assigned_rows),
            "last_action_succeeded": not bool(failure_rows or deferred_rows),
            "no_customers": False,
        },
        "opened_sessions": opened_rows,
        "assigned_sessions": assigned_rows,
        "failures": failure_rows,
        "message": (
            f"{cfg.log_tag} completed"
            if not failure_rows
            else f"{cfg.log_tag} completed with failures"
        ),
    }
    if deferred_rows:
        payload["work_done"] = False
        payload["hot_path"] = True
        payload["hot_path_type"] = "pre_dispatch_deferred"
        payload["reason"] = "site_focus_contention"
        payload["retry_pending"] = True
        payload["deferred_sessions"] = deferred_rows
        payload["work_result"]["deferred_count"] = len(deferred_rows)
        payload["message"] = (
            f"{cfg.log_tag} partially completed; "
            f"{len(deferred_rows)} row(s) deferred"
        )
    return payload


def _deferred_row_label(item: dict) -> str:
    return str(
        item.get("session_id")
        or item.get("customer_name")
        or item.get("customer_id")
        or _TYPING_LOCK_ACTIVE_SENTINEL
    )


# ───────────────────────────── orchestrator ───────────────────────────────


async def run(
    cfg: DispatchConfig, ctx: DispatchContext, agent_obj
) -> dict | None:
    """Run the front-desk PreDispatch fan-out fast-path.

    Returns ``None`` to signal the caller should fall through to the
    normal LLM-driven node path, or a ``{"final": ..., "history": ...}``
    dict when the fast-path owned the outcome.
    """
    # 2026-05-22 mt025: per-phase timing markers so a slow front-desk
    # run's bottleneck is visible without re-running the trace.  Grep
    # for ``[LIVE-CHAT-FRONTDESK-TIMING]`` to see entry → monitor lookup →
    # lock acquire → actionable extract → item dispatch.  The mystery
    # 1-2 s gaps in the 2026-05-22 08:14 trace (Pre-copy → first scrape)
    # were invisible before this; markers narrow future investigations.
    _t_run_start = time.monotonic()
    if not cfg.enabled:
        return None
    # mt052D Day 1: cache the refs needed by the OOB parallel path before
    # any early-return below.  The cache is overwritten on each in-band
    # run() so stale agent objects don't linger after a teardown.
    try:
        _cache_oob_dispatch_refs(cfg=cfg, ctx=ctx, agent_obj=agent_obj)
    except Exception:
        pass
    if not cfg.source_monitor_label:
        logger.warning(
            f"[BrowserAutomation] {cfg.log_tag} skipped: "
            f"preDispatch.source_monitor_label is required but missing"
        )
        return None
    if _should_skip_for_event_type(ctx.state, cfg.log_tag):
        return None
    is_browser_event = _is_browser_event_trigger(ctx.state)
    fallback_session = _fallback_session(agent_obj, ctx)
    if not fallback_session:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} skipped: no browser session on agent"
        )
        if is_browser_event:
            return _build_deferred_result(
                cfg,
                reason="no_browser_session",
                detail="no browser session available for browser_event",
            )
        return None

    try:
        monitor_set, control_state, session = _find_active_monitor(agent_obj, ctx, cfg)

        # ws021: when WS reader owns detection, the WS browser_event item is the
        # single source of truth for which customer said what. The live_monitor
        # snapshot (control_state["last_items"]) is preferred below when the monitor
        # is "ready" — but under the dedicated detection tab that snapshot can be
        # frozen on a PRIOR session (2026-06-07: it returned a stale `童趣科普|转人工`
        # instead of the live `packet|这件夏天穿会不会热` → system-filtered → "no
        # visible sessions" → dead silence on every message). So for a ws_frontier
        # trigger, dispatch from the prompt-hook actionable fallback (the WS item
        # that ws020 populated) and NEVER read last_items. Kill-switch:
        # ECAN_LIVE_CHAT_WS_TRUST_EVENT=0.
        _ws_trust = (
            (_live_chat_env("ECAN_LIVE_CHAT_WS_TRUST_EVENT") or "1") != "0"
            and is_browser_event
            and _is_ws_frontier_event(ctx.state)
        )
        if _ws_trust:
            # ws022 (Inv-2): read the WS item from the PER-EVENT browser_event,
            # not the shared _ecan_predispatch_actionable_items fallback (which a
            # concurrent customer's turn overwrites -> count=0). See _ws_event_items.
            raw_items = _ws_event_items(ctx.state)
            session = session or fallback_session
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} ws_frontier: dispatching from WS "
                f"event item (count={len(raw_items)}), ignoring stale live_monitor "
                f"snapshot, scope={ctx.scope_key}"
            )
        elif not monitor_set or not control_state:
            has_fallback, fallback_items = _get_prompt_actionable_fallback(ctx.state)
            if has_fallback and is_browser_event:
                session = session or fallback_session
                raw_items = fallback_items
                logger.info(
                    f"[BrowserAutomation] {cfg.log_tag} using prompt-hook "
                    f"actionable fallback: count={len(raw_items)} "
                    f"scope={ctx.scope_key}"
                )
            elif is_browser_event:
                return _build_deferred_result(
                    cfg,
                    reason="monitor_missing",
                    detail=(
                        f"no active monitor with label={cfg.source_monitor_label!r}"
                    ),
                )
            else:
                return None
        elif not _validate_monitor_ready(control_state, cfg):
            has_fallback, fallback_items = _get_prompt_actionable_fallback(ctx.state)
            if has_fallback and is_browser_event:
                session = session or fallback_session
                raw_items = fallback_items
                logger.info(
                    f"[BrowserAutomation] {cfg.log_tag} using prompt-hook "
                    f"actionable fallback while monitor not ready: "
                    f"count={len(raw_items)} {_monitor_state_detail(control_state, cfg)}"
                )
            elif is_browser_event:
                return _build_deferred_result(
                    cfg,
                    reason="monitor_not_ready",
                    detail=_monitor_state_detail(control_state, cfg),
                )
            else:
                return None
        else:
            raw_items = control_state.get("last_items") or []

        if not isinstance(raw_items, list):
            raw_items = []
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} candidate items: "
            f"count={len(raw_items)} scope={ctx.scope_key} "
            f"chosen_session_obj={id(session) if session else 'none'}"
        )

        dispatch_state = _resolve_dispatch_state(session, ctx, cfg)

        # ws084 (#2): label the contending customer so a busy-drop is TRACEABLE — the
        # default per-scope lock logs only cfg.log_tag, never WHO got starved, which is
        # why the 一对六 busy-drop of 瓦哒嘻哇 was invisible to a customer-name grep.
        _busy_cust = (
            str(raw_items[0].get("customer_name") or raw_items[0].get("customer_id") or "?")
            if raw_items else "?"
        )
        # Serialise concurrent fast-path invocations on the same dispatch_state.
        # ws084 (#3): the DEFAULT per-scope lock serialises ALL customers — a slow
        # invocation (the ~10s thread-scrape) starves every other customer's WS turn past
        # its 15s wait -> pre_dispatch_busy drop (the 一对六 root cause). Per-customer
        # locking (single-item WS path only) lets distinct customers dispatch concurrently
        # so one slow customer can't starve the others. The multi-item legacy path keeps
        # the scope lock (concurrent dispatch_state mutation across customers is unsafe
        # there). Default OFF — needs validation. ECAN_LIVE_CHAT_FRONTDESK_PER_CUSTOMER_LOCK=1.
        _per_cust_lock = (
            (_live_chat_env("ECAN_LIVE_CHAT_FRONTDESK_PER_CUSTOMER_LOCK") or "") == "1"
            and len(raw_items) == 1
            and _busy_cust not in ("", "?")
        )
        if _per_cust_lock:
            _locks = dispatch_state.setdefault("_locks", {})
            fp_lock = _locks.get(_busy_cust)
            if fp_lock is None:
                fp_lock = threading.Lock()
                _locks[_busy_cust] = fp_lock
        else:
            fp_lock = dispatch_state.get("_lock")
            if fp_lock is None:
                fp_lock = threading.Lock()
                dispatch_state["_lock"] = fp_lock
        lock_acquired = fp_lock.acquire(blocking=False)
        if not lock_acquired:
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} skipped: another "
                f"invocation already running; waiting briefly "
                f"(cust={_busy_cust!r}, lock={'per-cust' if _per_cust_lock else 'scope'})"
            )
            # Flood tests can legitimately overlap browser_event invocations:
            # one pass may spend several seconds thread-scraping many sessions
            # while the monitor queues a newer snapshot behind it.  Treat that
            # as backpressure, not as "handled"; wait long enough for the
            # in-flight pass to finish so the newer snapshot is still processed.
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                lock_acquired = fp_lock.acquire(blocking=False)
                if lock_acquired:
                    logger.info(
                        f"[BrowserAutomation] {cfg.log_tag} acquired lock "
                        f"after waiting for concurrent invocation"
                    )
                    break
        if not lock_acquired:
            logger.info(
                f"[BrowserAutomation] {cfg.log_tag} busy: concurrent "
                f"invocation still running; short-circuiting without "
                f"marking dispatch handled (cust={_busy_cust!r}) "
                f"— ws084 caller re-dispatches via legacy queue"
            )
            return {
                "final": json.dumps({
                    "all_done": True,
                    "work_done": False,
                    "hot_path": True,
                    "hot_path_type": "pre_dispatch_busy",
                    "message": f"{cfg.log_tag} busy: another invocation is running",
                }, ensure_ascii=False),
                "history": f"{cfg.history_prefix}:busy",
            }

        logger.info(
            f"[LIVE-CHAT-FRONTDESK-TIMING] {cfg.log_tag} phase=lock_acquired "
            f"dt_ms={int((time.monotonic() - _t_run_start) * 1000)} "
            f"raw_items={len(raw_items)}"
        )
        try:
            _result = await _run_with_lock_held(
                cfg, ctx, session, dispatch_state, raw_items, agent_obj, fp_lock=fp_lock,
            )
            logger.info(
                f"[LIVE-CHAT-FRONTDESK-TIMING] {cfg.log_tag} phase=run_complete "
                f"dt_ms={int((time.monotonic() - _t_run_start) * 1000)}"
            )
            return _result
        finally:
            if fp_lock.locked():
                try:
                    fp_lock.release()
                except Exception:
                    pass
    except Exception as exc:
        logger.warning(f"[BrowserAutomation] {cfg.log_tag} failed: {exc}")
        if _is_browser_event_trigger(ctx.state):
            return _build_deferred_result(
                cfg,
                reason="exception",
                detail=f"{type(exc).__name__}: {exc}",
            )
        return None


async def _run_with_lock_held(
    cfg: DispatchConfig,
    ctx: DispatchContext,
    session,
    dispatch_state: dict,
    raw_items: list,
    agent_obj,
    fp_lock=None,
) -> dict | None:
    """Body of :func:`run` executed while holding the per-dispatch_state
    lock.  Split into its own function so :func:`run` is a short
    readable orchestrator.
    """
    actionable = _extract_actionable_items(raw_items, cfg)
    if not actionable:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} completed: no visible sessions"
        )
        return {
            "final": json.dumps({
                "all_done": True,
                "work_result": {
                    cfg.fastpath_marker: True,
                    "visible_session_count": 0,
                    "opened_count": 0,
                    "assigned_count": 0,
                    "last_action_succeeded": True,
                    "no_customers": True,
                },
                "message": f"{cfg.log_tag}: no visible customer sessions.",
            }, ensure_ascii=False),
            "history": f"{cfg.history_prefix}:no_customers",
        }

    sender_agent_id = str(ctx.calling_agent_id or "").strip()
    if not sender_agent_id:
        logger.info(
            f"[BrowserAutomation] {cfg.log_tag} skipped: missing runtime "
            f"sender agent id"
        )
        return None

    service_agent_ids = _resolve_recipient_agents(cfg, ctx, sender_agent_id, dispatch_state)
    if not service_agent_ids:
        failure_rows = ["no recipient agents available"]
        return _build_result_payload(cfg, actionable, [], [], failure_rows)

    enrich_fn = _load_enrich_plugin(cfg.site_plugin)

    opened_rows: list[str] = []
    assigned_rows: list[str] = []
    failure_rows: list[str] = []
    deferred_rows: list[str] = []

    # 2026-05-23 mt027 (Tier 4): re-introduce parallel dispatch.
    # mt024 tried this and was reverted in mt025 because parallel
    # scrapes raced on sidebar focus.  The proper fix landed alongside
    # this commit: ``dom_assets.scrape_sequence_lock(browser_session)``
    # now serialises the click+verify+scrape sequence per browser
    # session, so concurrent ``_dispatch_one_item`` callers naturally
    # queue on the scrape phase but their A2A send_chat HTTP POSTs run
    # in parallel.  See ``dom_assets._scrape_locked_body`` for the
    # locked body and the bundle's scrape-lock log markers for observed
    # lock-wait times.
    #
    # send_chat is offloaded to the thread-pool executor inside
    # ``_dispatch_one_item`` (mt025 reintroduced for this commit) so
    # the sync HTTP call doesn't block the event loop during gather.
    _t_pp_start = time.monotonic()
    logger.info(
        f"[LIVE-CHAT-FRONTDESK-TIMING] {cfg.log_tag} phase=item_dispatch_start "
        f"items={len(actionable)} mode=parallel"
    )
    # ws085: let _dispatch_one_item DROP the per-scope lock across its blocking forward
    # send_chat (which waits the full QA round-trip ~7-10s — the ws084 root cause of other
    # customers busy-dropping). Safe ONLY for single-item dispatch (the WS hot path): with
    # one item there's no sibling _dispatch_one_item relying on the lock during the unlocked
    # window, and per-customer dispatch_inflight already guards double-dispatch. The
    # multi-item legacy path passes None (lock stays held). Kill-switch
    # ECAN_LIVE_CHAT_FRONTDESK_UNLOCK_SEND=0.
    _dispatch_lock = (
        fp_lock
        if (fp_lock is not None and len(actionable) == 1
            and (_live_chat_env("ECAN_LIVE_CHAT_FRONTDESK_UNLOCK_SEND") or "1") != "0")
        else None
    )
    _dispatch_results = await asyncio.gather(
        *(
            _dispatch_one_item(
                item,
                session=session,
                ctx=ctx,
                cfg=cfg,
                dispatch_state=dispatch_state,
                enrich_fn=enrich_fn,
                sender_agent_id=sender_agent_id,
                service_agent_ids=service_agent_ids,
                dispatch_lock=_dispatch_lock,
            )
            for item in actionable
        ),
        return_exceptions=True,
    )
    _items_total_ms = int((time.monotonic() - _t_pp_start) * 1000)
    logger.info(
        f"[LIVE-CHAT-FRONTDESK-TIMING] {cfg.log_tag} phase=item_dispatch_done "
        f"items={len(actionable)} dt_ms={_items_total_ms} "
        f"avg_per_item_ms={_items_total_ms // max(1, len(actionable))}"
    )
    for item, result in zip(actionable, _dispatch_results):
        if isinstance(result, BaseException):
            logger.warning(
                f"[BrowserAutomation] {cfg.log_tag} item dispatch raised "
                f"for session={item.get('session_id')!r}: "
                f"{type(result).__name__}: {result}"
            )
            failure_rows.append(
                f"{item.get('session_id', '?')}: dispatch raised "
                f"{type(result).__name__}: {result}"
            )
            continue
        opened, assigned, failure = result
        if opened:
            opened_rows.append(opened)
        if assigned:
            assigned_rows.append(assigned)
        if failure:
            if failure == _TYPING_LOCK_ACTIVE_SENTINEL:
                deferred_rows.append(_deferred_row_label(item))
            else:
                failure_rows.append(failure)

    if not opened_rows and not assigned_rows and not failure_rows:
        if deferred_rows:
            # All-deferred case: a previous cycle's queue is still
            # draining and every visible item is blocked on the
            # typing-lock.  Schedule a rearm so the deferred items
            # eventually get a turn — without this, the only consumer
            # of ``retry_pending=True`` is dead code and the chain
            # silently dies.
            _maybe_schedule_self_rearm(
                cfg,
                ctx,
                agent_obj,
                dispatch_state,
                deferred_rows=deferred_rows,
                assigned_rows=[],
            )
            return _build_deferred_result(
                cfg,
                reason="site_focus_contention",
                detail=f"{len(deferred_rows)} row(s) deferred",
                retry=True,
            )
        return None

    payload = _build_result_payload(
        cfg,
        actionable,
        opened_rows,
        assigned_rows,
        failure_rows,
        deferred_rows,
    )
    logger.info(
        f"[BrowserAutomation] {cfg.log_tag} completed: "
        f"visible={len(actionable)} opened={len(opened_rows)} "
        f"assigned={len(assigned_rows)} failures={len(failure_rows)} "
        f"deferred={len(deferred_rows)}"
    )
    # Self-rearm: when this cycle leaves behind any deferred rows,
    # schedule a single delayed background task that waits for the
    # in-flight queue to drain and then re-runs ``run()`` so the
    # deferred customers get a turn.  Loosened from the original
    # ``deferred_rows AND assigned_rows`` condition: when a previous
    # cycle's queue is still draining, the current cycle may produce 0
    # new assignments but still have deferred rows that need to be
    # retried — and that's exactly the case where the rearm chain
    # used to die.  Without this the live-monitor's ``emit_on=added``
    # rule (filter ``from_equals=customer``) never re-fires for our
    # own outbound replies, and the deferred customers stay stuck
    # until a brand-new customer message arrives.  Idempotent: a
    # duplicate call while a rearm is in flight is a no-op.  When the
    # run completes with zero deferrals we reset the depth counter so
    # a later contention event isn't penalised by an earlier chain.
    if deferred_rows:
        _maybe_schedule_self_rearm(
            cfg,
            ctx,
            agent_obj,
            dispatch_state,
            deferred_rows=deferred_rows,
            assigned_rows=assigned_rows,
        )
    else:
        _reset_rearm_depth_on_clean_run(dispatch_state)
    # Signal any concurrently-running LLM invocation to stop — it would
    # just duplicate work.
    assigned_sessions = dispatch_state.setdefault("assigned_sessions", {})
    if not deferred_rows and (assigned_rows or (not failure_rows and assigned_sessions)):
        setattr(session, cfg.flag_attr, True)
    return {
        "final": json.dumps(payload, ensure_ascii=False),
        "history": (
            f"{cfg.history_prefix}:deferred:site_focus_contention"
            if deferred_rows
            else cfg.history_prefix
        ),
    }
