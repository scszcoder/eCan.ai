from typing import Any, Dict, List
import copy
import json
from typing import  Annotated
from pydantic import BaseModel, Field, ConfigDict, model_validator
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.channels.last_value import LastValue
from typing import List, Any, Annotated, Literal
import uuid
from langmem.short_term import RunningSummary


from dataclasses import dataclass
from langgraph.graph.state import CompiledStateGraph
from langgraph.graph.message import MessagesState, BaseMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from agent.checkpointing import build_checkpointer
#from sqlalchemy.testing.suite.test_reflection import metadata
from langgraph.runtime import Runtime
from langgraph.store.base import BaseStore

from typing_extensions import TypedDict
from agent.mcp.server.tool_schemas import tool_schemas
from a2a.types import AgentSkill
import json
import time
import random

import operator
from utils.logger_helper import logger_helper as logger, get_traceback
from langgraph.types import interrupt
from langgraph.errors import GraphInterrupt
from utils.logger_helper import logger_helper as logger, get_traceback
from agent.ec_tasks.resume import build_node_transfer_patch
from agent.ec_tasks.pending_events import resolve_async_operation
from queue import Empty
# ---------------------------------------------------------------------------
# ── 1.  Typed State for LangGraph ───────────────────────────────────────────
# ---------------------------------------------------------------------------
class State(TypedDict):
    """Top‑level LangGraph state object."""
    messages: Annotated[list[Any], "add_messages"]
    mcp_client: "MultiServerMCPClient"
    retries: int
    resolved: bool
    input: str

DEFAULT_MAPPING_RULE = {
  "developing": {
    "mappings": [
      {
        "from": ["event.data.qa_form_to_agent", "event.data.qa_form"],
        "to": [
          {"target": "state.attributes.forms.qa_form"},
          {"target": "resume.qa_form_to_agent"}
        ],
        "on_conflict": "merge_deep"
      },
      {
        "from": ["event.data.notification_to_agent", "event.data.notification"],
        "to": [
          {"target": "state.attributes.notifications.latest"},
          {"target": "resume.notification_to_agent"}
        ],
        "on_conflict": "merge_deep"
      },
      {
        "from": ["event.data.human_text"],
        "to": [
          {"target": "state.attributes.human.last_message"},
          {"target": "resume.human_text"}
        ],
        "transform": "to_string",
        "on_conflict": "overwrite"
      },
      {
        "from": ["event.data.params.metadata.i_tag", "event.data.metadata.i_tag"],
        "to": [
          { "target": "event.tag" }
        ],
        "on_conflict": "overwrite"
      },
      {
        "from": ["event.tag"],
        "to": [
          {"target": "state.attributes.cloud_task_id"}
        ],
        "on_conflict": "overwrite"
      },
      {
        "from": ["event.data.metadata"],
        "to": [
          {"target": "state.attributes.debug.last_event_metadata"}
        ],
        "on_conflict": "overwrite"
      }
    ],
    "options": {
      "strict": False,
      "default_on_missing": None,
      "apply_order": "top_down"
    }
  },
  "released": {
    "mappings": [
      {
        "from": ["event.data.qa_form_to_agent", "event.data.qa_form"],
        "to": [
          {"target": "state.attributes.forms.qa_form"},
          {"target": "resume.qa_form_to_agent"}
        ],
        "on_conflict": "merge_deep"
      },
      {
        "from": ["event.data.notification_to_agent", "event.data.notification"],
        "to": [
          {"target": "state.attributes.notifications.latest"},
          {"target": "resume.notification_to_agent"}
        ],
        "on_conflict": "merge_deep"
      },
      {
        "from": ["event.data.human_text"],
        "to": [
          {"target": "state.attributes.human.last_message"},
          {"target": "resume.human_text"}
        ],
        "transform": "to_string",
        "on_conflict": "overwrite"
      },
      {
        "from": ["event.data.params.metadata.i_tag", "event.data.metadata.i_tag"],
        "to": [
          { "target": "event.tag" }
        ],
        "on_conflict": "overwrite"
      },
      {
        "from": ["event.tag"],
        "to": [
          {"target": "state.attributes.cloud_task_id"}
        ],
        "on_conflict": "overwrite"
      }
    ],
    "options": {
      "strict": True,
      "default_on_missing": None,
      "apply_order": "top_down"
    }
  },
  "node_transfers": {},
  "event_data_mapping": {}
}


def _generate_stable_id(name: str, source: str) -> str:
    """Generate a stable ID for code skills based on name, or random UUID for ui skills.
    
    Code-generated skills use 'code-skill-' prefix for easy identification.
    """
    if source == "code":
        # Use uuid5 with a namespace to generate deterministic ID from name
        namespace = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")  # UUID namespace for names
        uuid_part = str(uuid.uuid5(namespace, f"code:{name}"))
        return f"code-skill-{uuid_part}"  # Add prefix to identify code-generated skills
    return str(uuid.uuid4())


class EC_Skill(AgentSkill):
    """Holds a compiled LangGraph runnable and metadata."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    askid: str = ""  # Changed to str to support UUID format cloud IDs
    cloud_id: str = ""  # Cloud UUID for cross-reference
    work_flow: StateGraph = StateGraph(State)        # {"app_name": "app_context", ....} "ecbot" being the internal rpa runs.
    diagram: dict = {}
    runnable: CompiledStateGraph = None
    mcp_client: MultiServerMCPClient = None
    owner: str = ""
    name: str = "generic"
    description: str = "to do and not to do"
    config: dict = {}
    ui_info: dict = {"text": "skill", "icon": ""}
    objectives: List[str] = []
    need_inputs: List[dict] = []
    version: str = "0.0.0"
    level: str = "entry"
    path: str = ""
    run_mode: str = "released"      # has to be either "development" or "released"
    source: str = "ui"              # "code" for code-based, "example" for example skills, "ui" for UI-created
    # Optional: per-skill mapping rules for resume/state mapping DSL
    mapping_rules: dict | None = DEFAULT_MAPPING_RULE

    tags: List[str] | None = None
    examples: List[str] | None = None
    inputModes: List[str] | None = None
    outputModes: List[str] | None = None

    apps: Any = None
    limitations: Any = None
    price: int = 0
    price_model: str = ""
    public: bool = False
    rentable: bool = False

    # Cloud execution settings
    run_in_cloud: bool = False
    hybrid_cloud_mode: bool = False
    local_helper_skill_id: str | None = None
    local_helper_machine: str | None = None

    # Original author of this skill (email).  When the runner is not the
    # author, prompt resolution must query DynamoDB under *skill_owner*
    # instead of the runner identity so the correct prompts are loaded.
    skill_owner: str = ""
    # Skill status: active / inactive / deleted
    status: str = "active"

    # ------------------------------------------------------------------
    # Placement declarations (Path 1.5, Phase 0.3)
    #
    # Declarative only — nothing reads these yet.  They are what a cloud
    # scheduler will place work with, and what turns hybrid from a mode into
    # a per-step placement outcome.  ``long_running`` is how a skill declares
    # it can never be checkpointed mid-run (e.g. a web-crawling research
    # agent).  Defaults are permissive so every existing definition keeps
    # today's behaviour.
    #
    # These deliberately do NOT derive from the older placement flags
    # (run_in_cloud / hybrid_cloud_mode / task_type).  Two sources of truth
    # reconciled by guesswork is how contracts drift; reconciling them is a
    # deliberate decision for whoever wires the scheduler.
    # ------------------------------------------------------------------
    residency: Literal["local", "cloud", "any"] = "any"
    lifetime: Literal["turn", "conversation", "long_running"] = "conversation"
    requires: List[str] = []

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @model_validator(mode='after')
    def _ensure_stable_id(self):
        """Automatically generate/regenerate stable ID based on name and source.
        
        This is the ONLY place where ID generation happens:
        - code skills: deterministic ID from name (code-skill-{uuid5})
        - ui skills: random UUID (only if not already set)
        
        This validator runs:
        1. After initial object creation
        2. After any field update via model_validate()
        """
        # Always regenerate ID for code skills to ensure consistency
        if self.source == "code":
            self.id = _generate_stable_id(self.name, self.source)
        # For ui skills, only generate if ID is not set or is default
        elif not self.id or self.id == str(uuid.uuid4()):
            # Keep existing ID for ui skills unless it's a default UUID
            pass
        return self
    
    def get_config(self):
        return self.config

    def get_ui_info(self):
        return self.ui_info

    def set_runnable(self, compiled_graph):
        self.runnable = compiled_graph

    def get_runnable(self):
        return self.runnable

    def set_work_flow(self, wf):
        self.work_flow = wf
        # Phase 0.2: the saver is chosen by agent.checkpointing, never named
        # here. Desktop keeps the in-memory saver; a cloud pod gets a durable
        # one so a conversation outlives the pod serving it.
        checkpointer = build_checkpointer()
        self.runnable = wf.compile(checkpointer=checkpointer)

    def get_work_flow(self):
        return self.work_flow

    def loadFromFile(self, sk_json_file):
        with open(sk_json_file, "r") as skjsf:
            sk_js = json.load(skjsf)
            self.set_ui_info(sk_js["ui_info"])

    def getWorkFlowJSON(self):
        flowJS = self.work_flow
        flowJS = {}
        return flowJS

    def to_dict(self):
        return {
            "id": self.id,
            "work_flow": self.getWorkFlowJSON(),
            "owner": self.owner,
            "name": self.name,
            "description": self.description,
            "config": self.config,
            "ui_info": self.ui_info,
            "objectives": self.objectives,
            "need_inputs": self.need_inputs,
            "version": self.version,
            "level": self.level,
            "path": self.path,
            "source": self.source,  # 'code' or 'ui'
            "tags": self.tags,
            "examples": self.examples,
            "inputModes": self.inputModes,
            "outputModes": self.outputModes,
            "apps": self.apps,
            "limitations": self.limitations,
            "price": self.price,
            "price_model": self.price_model,
            "public": self.public,
            "rentable": self.rentable,
            "run_in_cloud": self.run_in_cloud,
            "hybrid_cloud_mode": self.hybrid_cloud_mode,
            "local_helper_skill_id": self.local_helper_skill_id,
            "local_helper_machine": self.local_helper_machine,
            "skill_owner": self.skill_owner,
            "cloud_id": self.cloud_id,
            "run_mode": getattr(self, 'run_mode', 'released'),
            "run_environment": getattr(self, 'run_environment', 'local'),
            "mapping_rules": getattr(self, 'mapping_rules', {}),
            "diagram": getattr(self, 'diagram', None),
            "status": getattr(self, 'status', 'active'),
            "residency": getattr(self, 'residency', 'any'),
            "lifetime": getattr(self, 'lifetime', 'conversation'),
            "requires": getattr(self, 'requires', []),
            "category": getattr(self, 'category', 'general'),
            "rating": getattr(self, 'rating', None),
            "usageCount": getattr(self, 'usageCount', 0),
            "lastUsed": getattr(self, 'lastUsed', None),
            "createdAt": getattr(self, 'createdAt', None),
            "updatedAt": getattr(self, 'updatedAt', None),
            "extra_data": getattr(self, 'extra_data', None),
        }


@dataclass
class SkillDTO:
    name: str
    description: str
    config: Dict[str, Any]

@dataclass
class LoadedSkill:
    dto: SkillDTO
    work_flow: StateGraph


class BaseState(MessagesState):
    messages: Annotated[List[BaseMessage], operator.add]
    my_list: List[int]
    is_last_step: bool

# def _bind_to_system_message(state):
#     print(state) # Problem here
#     return "system prompt"


# Goal for graph
class Goal(TypedDict):
    name: str
    description: str
    value_type: str
    min_val: str
    max_val: str
    formula: str
    lut: dict
    score: float
    weight: float
    sub_goals: List[dict]

class FileAttachment(TypedDict):
    name: str
    type: str
    url: str
    data: bytes


class LastWriteWins(LastValue):
    """A state key that keeps the last value written in a step.

    Every node returns the whole state, so two branches that run in the same step
    (a start that fans out to two loops) both write every key, and LangGraph's
    default LastValue raised "Can receive only one value per step" and failed the
    run: tiktok_after_sales_daily, every scheduled run (2026-12-01). One write per
    step behaves exactly like LastValue.
    """

    def __eq__(self, value: object) -> bool:
        return isinstance(value, LastWriteWins)

    def update(self, values) -> bool:
        if not values:
            return False
        self.value = values[-1]
        return True


# State for LangGraph
class NodeState(TypedDict):
    input: Annotated[str, LastWriteWins]
    attachments: Annotated[List[FileAttachment], LastWriteWins]
    prompts: Annotated[List[dict], LastWriteWins]
    prompt_refs: Annotated[dict, LastWriteWins]
    history: Annotated[List[Any], LastWriteWins]              #raw history
    summary: Annotated[RunningSummary | None, LastWriteWins]
    messages: Annotated[List[Any], LastWriteWins]
    threads: Annotated[List[dict], LastWriteWins]
    events: Annotated[List[dict], LastWriteWins]
    this_node: Annotated[str, LastWriteWins]
    attributes: Annotated[dict, LastWriteWins]
    result: Annotated[dict, LastWriteWins]
    tool_calls: Annotated[List[dict], LastWriteWins]
    tool_result: Annotated[dict, LastWriteWins]
    http_response: Annotated[dict, LastWriteWins]
    cli_input: Annotated[dict, LastWriteWins]
    cli_results: Annotated[dict, LastWriteWins]
    error: Annotated[str, LastWriteWins]
    retries: Annotated[int, LastWriteWins]
    condition: Annotated[bool, LastWriteWins]
    private: Annotated[bool, LastWriteWins]
    condition_vars: Annotated[dict, LastWriteWins]
    loop_end_vars: Annotated[dict, LastWriteWins]
    case: Annotated[str, LastWriteWins]
    goals: Annotated[List[Goal], LastWriteWins]
    next_action: Annotated[str, LastWriteWins]
    breakpoint: Annotated[bool, LastWriteWins]
    py_script: Annotated[str, LastWriteWins]
    ts_script: Annotated[str, LastWriteWins]
    shell_script: Annotated[str, LastWriteWins]
    task_start_time: Annotated[str, LastWriteWins]
    max_steps: Annotated[int, LastWriteWins]
    n_steps: Annotated[int, LastWriteWins]
    node_start_time: Annotated[str, LastWriteWins]
    metadata: Annotated[dict, LastWriteWins]


class ToT_Context(TypedDict):
    max_depth: int
    threshold: float
    k: int
    beam_size: int


class WorkFlowContext(TypedDict, total=False):
    id: str
    topic: str
    summary: str
    msg_thread_id: str
    tot_context: dict
    app_context: dict
    this_node: dict


def node_wrapper(fn, node_name, skill_name, owner):
    def wrapped(state, *, runtime: Runtime[WorkFlowContext], store: BaseStore, **kwargs):
        # Inject node name into context or config
        runtime.context["this_node"] = {"name": node_name, "skill_name": skill_name, "owner": owner}
        return _call_node_fn(fn, state, runtime, store)
    return wrapped


def _call_node_fn(node_fn, state, runtime, store):
    """Call node_fn with runtime/store kwargs if supported, else state-only.
    
    User-defined code nodes (build_basic_node) only accept state,
    while LangGraph-aware nodes accept runtime/store kwargs.
    """
    try:
        return node_fn(state, runtime=runtime, store=store)
    except TypeError as te:
        if "unexpected keyword argument" in str(te):
            return node_fn(state)
        raise


def node_builder(node_fn, node_name, skill_name, owner, bp_manager, default_retries=3, base_delay=1, jitter=0.5):
    """
    A higher-order function that wraps a node's callable to add common functionality
    like retries, breakpoint handling, and context injection.
    """

    def wrapper(state: dict, *, runtime: Runtime[WorkFlowContext], store: BaseStore, **kwargs) -> dict:
        """This inner function is what gets executed by LangGraph for each node.
        It contains the retry logic and handles processing the return value.
        """ 
        # Execute the node function first
        # Safely get and cast the retry value to an integer

        # Safely get and cast the retry value to an integer
        try:
            retries = int(state.get("retry", default_retries))
        except (ValueError, TypeError):
            retries = default_retries
        attempts = 0
        last_exc = None
        result = None
        import threading, traceback as _tb
        _thr = threading.current_thread().name
        _wrapper_id = id(wrapper)
        _caller = ''.join(_tb.format_stack()[-4:-1]).replace('\n', ' | ')
        logger.info(f"[node_builder] ENTERING node={node_name}, skill={skill_name}, thread={_thr}, wrapper_id={_wrapper_id}, caller={_caller[-500:]}")
        runtime.context["this_node"] = {"name": node_name, "skill_name": skill_name, "owner": owner}
        from agent.ec_tasks.progress import note_task_progress
        note_task_progress()

        node_t0 = time.perf_counter()

        def _record_node_timing(st: dict, status: str, duration_s: float) -> None:
            try:
                if not isinstance(st, dict):
                    return
                attrs = st.get("attributes")
                if not isinstance(attrs, dict):
                    attrs = {}
                    st["attributes"] = attrs
                timings = attrs.get("__node_timings__")
                if not isinstance(timings, list):
                    timings = []
                    attrs["__node_timings__"] = timings
                timings.append({
                    "node": str(node_name),
                    "skill": str(skill_name),
                    "status": str(status),
                    "duration_ms": int(max(duration_s, 0.0) * 1000),
                    "ts_ms": int(time.time() * 1000),
                })
                logger.debug(
                    f"[PERF][NODE] skill={skill_name} node={node_name} status={status} duration={duration_s:.3f}s"
                )
            except Exception:
                pass
        # Ensure attributes dict exists before use
        try:
            node_rules_map = None
            attrs = state.get("attributes") if isinstance(state, dict) else None
            if isinstance(attrs, dict):
                node_rules_map = attrs.get("node_transfer_rules")
            if node_rules_map is None and isinstance(state, dict):
                node_rules_map = state.get("node_transfer_rules")

            rules_for_node = None
            if isinstance(node_rules_map, dict):
                if node_name in node_rules_map and isinstance(node_rules_map[node_name], dict):
                    rules_for_node = node_rules_map[node_name]
                elif "mappings" in node_rules_map:
                    # Treat as mapping spec for this node
                    rules_for_node = node_rules_map

            if isinstance(rules_for_node, dict) and rules_for_node.get("mappings"):
                patch = build_node_transfer_patch(node_name, state, {node_name: rules_for_node})

                def _deep_merge(a: dict, b: dict) -> dict:
                    out = dict(a)
                    for k, v in b.items():
                        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
                            out[k] = _deep_merge(out[k], v)
                        else:
                            out[k] = v
                    return out

                if isinstance(patch, dict) and patch:
                    # Deep-merge common sections (prompt_refs: node transfers must not wipe inputsValues-injected keys)
                    for sec in ("attributes", "metadata", "tool_input", "prompt_refs"):
                        if sec in patch:
                            base = state.get(sec) if isinstance(state.get(sec), dict) else {}
                            state[sec] = _deep_merge(base, patch[sec])
                    # Handle other keys conservatively
                    for k, v in patch.items():
                        if k in ("attributes", "metadata", "tool_input", "prompt_refs"):
                            continue
                        if k == "messages" and isinstance(v, list):
                            if isinstance(state.get("messages"), list):
                                state["messages"].extend(v)
                            else:
                                state["messages"] = list(v)
                        else:
                            state[k] = v
                logger.debug(f"[node_builder] applied node transfer mapping for {node_name}")
        except Exception as _e:
            err_msg = get_traceback(_e, "ErrorNodeBuilderWrapper")
            logger.debug(f"[node_builder] node transfer mapping skipped/failed at {node_name}: {err_msg}")

        # Utility: produce a JSON/checkpoint safe view of state (whitelist fields, avoid cycles)
        def _prune_result(res: Any) -> Any:
            # if isinstance(res, dict):
            #     forbidden = {
            #         "input","attachments","prompts","history","messages","threads","metadata",
            #         "attributes","result","tool_input","tool_result","error","retries","condition","case","goals"
            #     }
            #     # keep only non-forbidden keys from result
            #     return {k: _prune_result(v) for k, v in res.items() if k not in forbidden}
            # elif isinstance(res, list):
            #     return [_prune_result(v) for v in res]
            # else:
            #     return res
            return res

        def _safe_state_view(st: dict) -> dict:
            whitelist = [
                "input","attachments","prompts","history","messages","threads","metadata",
                "attributes","result","tool_input","tool_result","error","retries","condition","case","goals"
            ]
            out = {}
            for k in whitelist:
                v = st.get(k)
                # Prevent obvious self refs and heavy objects
                if k == "result" and v is st:
                    v = {}
                if k == "result":
                    # Always prune result to prevent nesting/recursion
                    out[k] = _prune_result(v)
                elif isinstance(v, dict):
                    # shallow copy and drop recursive 'result' if points back
                    vd = dict(v)
                    if vd.get("result") is st:
                        vd.pop("result", None)
                    out[k] = vd
                elif isinstance(v, (list, tuple, str, int, float, bool)) or v is None:
                    out[k] = copy.deepcopy(v)
                else:
                    # drop unsupported types
                    out[k] = None
            # Final JSON check; if fails, degrade fields
            try:
                json.dumps(out, ensure_ascii=False, default=str)
            except Exception:
                # best-effort: stringify any non-serializable remnants
                def _stringify(o):
                    try:
                        json.dumps(o)
                        return o
                    except Exception:
                        return str(o)
                out = {k: _stringify(v) for k, v in out.items()}
            return out

        def _notify_node_status(status_label: str, st: dict) -> None:
            """Best-effort IPC notification for this node's runtime status.

            Uses the same channel as the existing 'running' status updates,
            but also emits per-node 'completed' and 'failed' events so the
            frontend can render accurate node-level indicators.
            
            In cloud mode, uses cloud logger instead of IPC to avoid PySide6 dependency.
            """
            try:
                from agent.cloud_worker.cloud_logger import is_cloud_mode, send_skill_editor_log
                import time as time_mod
                
                # Get canonical run_id from runtime context/state
                run_id = ""
                try:
                    context_run_id = runtime.context.get("run_id")
                    context_id = runtime.context.get("id")
                    run_id = (context_run_id or context_id or "")
                except Exception:
                    pass
                if not run_id and isinstance(st, dict):
                    attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
                    md = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
                    run_id = (
                        attrs.get("chat_id")
                        or attrs.get("run_id")
                        or attrs.get("passive_run_id")
                        or md.get("run_id")
                        or md.get("passive_run_id")
                        or ""
                    )
                if not run_id:
                    run_id = "0123456789"
                
                if is_cloud_mode():
                    # Cloud mode: use cloud logger (publishes to AppSync or just logs)
                    send_skill_editor_log(
                        level="info",
                        message=f"[node_status] node={node_name} status={status_label} run_id={run_id}",
                        node_id=node_name,
                    )
                    logger.debug(f"[node_builder] sent cloud log for node={node_name}, status={status_label}")
                else:
                    # Desktop mode: use IPC
                    from gui.ipc.api import IPCAPI
                    ipc = IPCAPI.get_instance()
                    logger.debug(f"[node_builder] node={node_name} status={status_label} run_id={run_id}")
                    ipc.update_run_stat(
                        agent_task_id=run_id,
                        current_node=node_name,
                        status=status_label,
                        langgraph_state=st,
                        timestamp=int(time_mod.time() * 1000)
                    )
                
                # Emit to TaskProgressBus for nested task visibility
                try:
                    lineage = runtime.context.get("lineage") if hasattr(runtime, "context") else None
                    if isinstance(lineage, dict) and lineage.get("correlation_id"):
                        from agent.ec_tasks.task_progress_bus import TaskProgressBus, TaskProgressEvent
                        evt_type = "node_started" if status_label == "running" else f"node_{status_label}"
                        TaskProgressBus.get_instance().emit(TaskProgressEvent(
                            correlation_id=lineage["correlation_id"],
                            run_id=run_id,
                            parent_run_id=lineage.get("parent_run_id", ""),
                            task_id=runtime.context.get("task_id", ""),
                            task_name=runtime.context.get("task_name", ""),
                            depth=lineage.get("depth", 0),
                            event_type=evt_type,
                            node_name=node_name,
                            node_status=status_label,
                            timestamp=int(time_mod.time() * 1000),
                        ))
                except Exception:
                    pass

                # For "running" we keep a tiny delay to ensure the frontend
                # sees the node enter the running state before completion.
                if status_label == "running":
                    time_mod.sleep(0.05)
            except Exception as ex:
                import traceback
                logger.error(f"[node_builder] Failed to send {status_label} status for {node_name}: {ex}")
                logger.error(f"[node_builder] Traceback: {traceback.format_exc()}")
                pass

        # Step-once: pause at the very next node regardless of configured breakpoints
        try:
            step_once = False
            try:
                step_once = bool(runtime.context.get("step_once"))
            except Exception:
                step_once = False

            # Collect debug context for tracing
            try:
                origin = runtime.context.get("step_from")
            except Exception:
                origin = None
            try:
                skip_list_dbg = runtime.context.get("skip_bp_once", [])
            except Exception:
                skip_list_dbg = []
            logger.debug(f"[step-once] node={node_name}, origin={origin}, step_once={step_once}, skip_bp_once={skip_list_dbg}")

            if step_once:
                origin = runtime.context.get("step_from")
                # Pause at the next node (not the origin which was just skipped)
                if (not origin) or (origin != node_name):
                    logger.info(f"Step-once: pausing at {node_name} before execution.")
                    try:
                        runtime.context["step_once"] = False  # clear so it only pauses once
                    except Exception:
                        pass
                    interrupt({"paused_at": node_name, "i_tag": node_name, "state": _safe_state_view(state)})
        except GraphInterrupt:
            # Re-raise GraphInterrupt so the workflow actually pauses
            raise
        except Exception as _e:
            err_msg = get_traceback(_e, "ErrorNodeBuilderWrapper")
            logger.debug(f"[node_builder] step-once check failed at {node_name}: {err_msg}")

        # Check for breakpoints BEFORE executing the node
        # This ensures we pause before any node code runs
        if bp_manager and bp_manager.has_breakpoint(node_name):
            logger.debug(f"[breakpoint] Configured breakpoint present for node={node_name}")
            # sanitize potential self-referential result before any interrupt
            try:
                if state.get("result") is state:
                    logger.warning(f"Detected self-referential state.result at {node_name}; clearing to avoid recursion")
                    state["result"] = {}
                elif isinstance(state.get("result"), dict) and state["result"].get("result") is state:
                    logger.warning(f"Detected nested self-reference in state.result at {node_name}; trimming")
                    state["result"].pop("result", None)
            except Exception as e:
                err_msg = get_traceback(e, "ErrorNodeBuilderWrapper")
                logger.error(f"Error sanitizing state.result at {node_name}: {err_msg}")
                pass
            # Support one-shot skip using runtime.context (controlled by the task loop)
            skip_list = []
            try:
                skip_list = runtime.context.get("skip_bp_once", [])
            except Exception as e:
                err_msg = get_traceback(e, "ErrorNodeBuilderWrapper")
                logger.error(f"Error build skip list at {node_name}: {err_msg}")
                skip_list = []

            logger.debug(f"[breakpoint] skip-once list before at node={node_name}: {skip_list}")
            if isinstance(skip_list, (list, tuple)) and node_name in skip_list:
                logger.info(f"[breakpoint] Skip-once: skipping breakpoint at {node_name} per runtime.context")
                # remove it so it only skips once
                try:
                    if isinstance(skip_list, list):
                        skip_list.remove(node_name)
                        logger.debug(f"[breakpoint] skip-once list after at node={node_name}: {runtime.context.get('skip_bp_once')}")
                        runtime.context["skip_bp_once"] = skip_list
                except Exception:
                    pass
            else:
                # Check if step_once is active and this is the origin - if so, skip breakpoint
                step_once_active = runtime.context.get("step_once", False)
                step_origin = runtime.context.get("step_from", "")
                if step_once_active and step_origin == node_name:
                    logger.info(f"[breakpoint] Step-once: skipping breakpoint at origin node {node_name}")
                else:
                    # Fallback: state-based resume flag (kept for compatibility with older flows)
                    resuming_from = state.get("_resuming_from")
                    logger.debug(f"[breakpoint] check for node={node_name}, _resuming_from={resuming_from}")
                    if resuming_from == node_name:
                        logger.info(f"[breakpoint] Skipping breakpoint at {node_name} - resuming from this node (state flag)")
                        state.pop("_resuming_from", None)
                    else:
                        logger.info(f"[breakpoint] HIT at node={node_name}. Pausing before execution.")
                        interrupt({"paused_at": node_name, "i_tag": node_name, "state": _safe_state_view(state)})

        # ============================================================
        # Process pending async events from task queue before node runs
        # ============================================================
        try:
            task = None
            try:
                task = runtime.context.get('task') or runtime.context.get('managed_task')
            except Exception:
                pass
            if task is None:
                task = state.get('_managed_task')
            
            if task and hasattr(task, 'queue') and task.queue:
                # Non-blocking drain of callback/timeout events
                events_processed = 0
                while events_processed < 10:  # Limit to prevent infinite loop
                    try:
                        event = task.queue.get_nowait()
                        event_type = event.get("type", "")
                        
                        if event_type == "async_callback":
                            corr_id = event.get("correlation_id")
                            result = event.get("result")
                            error = event.get("error")
                            logger.info(f"[NODE_QUEUE] Processing callback {corr_id} before node {node_name}")
                            resolve_async_operation(task, corr_id, result=result, error=error)
                            events_processed += 1
                            
                        elif event_type == "async_timeout":
                            corr_id = event.get("correlation_id")
                            logger.warning(f"[NODE_QUEUE] Processing timeout {corr_id} before node {node_name}")
                            resolve_async_operation(task, corr_id, error="timeout")
                            events_processed += 1
                            
                        else:
                            # Put non-async events back for the main loop
                            task.queue.put(event)
                            break
                            
                    except Empty:
                        break
                    except Exception as eq:
                        logger.debug(f"[NODE_QUEUE] Error processing queue: {eq}")
                        break
                        
                if events_processed > 0:
                    logger.info(f"[NODE_QUEUE] Processed {events_processed} async events before node {node_name}")
        except Exception as qe:
            logger.debug(f"[NODE_QUEUE] Queue check skipped: {qe}")

        # Clear stale error from a previous node so the terminal-status check
        # below only reacts to errors produced by THIS node.
        try:
            if isinstance(state, dict) and state.get("error"):
                state["error"] = ""
        except Exception:
            pass

        # Send running status to frontend before executing node
        # This must be OUTSIDE the retry loop and AFTER breakpoint checks
        _notify_node_status("running", state)

        # Execute the node function with retry logic
        while attempts < retries:
            try:
                # Add node context to the state, which is mutable
                if "attributes" not in state or not isinstance(state.get("attributes"), dict):
                    state["attributes"] = {}
                state["attributes"]["__this_node__"] = {"name": node_name, "skill_name": skill_name, "owner": owner}
                
                # DEBUG: Log state context for code nodes to help debug input accumulation issues
                if "code" in node_name.lower() or "accumulate" in node_name.lower() or "_accumulate" in str(getattr(node_fn, "__name__", "")):
                    try:
                        import json as _json
                        _events = state.get("events", [])
                        _input = state.get("input", "")
                        _attrs = state.get("attributes", {})
                        _acc = _attrs.get("_accumulated_input") if isinstance(_attrs, dict) else None
                        _human = _attrs.get("human_text") if isinstance(_attrs, dict) else None
                        _query = _attrs.get("query") if isinstance(_attrs, dict) else None
                        _inv = _attrs.get("current_invocation_input") if isinstance(_attrs, dict) else None
                        logger.debug(
                            f"[CODE_NODE_DEBUG] node={node_name} "
                            f"events_count={len(_events)} "
                            f"input_len={len(str(_input))} "
                            f"input_preview='{str(_input)[:100]}...' "
                            f"has_human_text={bool(_human)} "
                            f"has_query={bool(_query)} "
                            f"has_invocation={bool(_inv)} "
                            f"prev_accumulated={_acc}"
                        )
                        if _events:
                            _last_event = _events[-1] if _events else {}
                            _event_data = _last_event.get("data", {}) if isinstance(_last_event, dict) else {}
                            logger.debug(
                                f"[CODE_NODE_DEBUG] last_event keys={list(_last_event.keys()) if isinstance(_last_event, dict) else '?'}, "
                                f"event_data keys={list(_event_data.keys()) if isinstance(_event_data, dict) else '?'}"
                            )
                    except Exception as _dbg_err:
                        logger.debug(f"[CODE_NODE_DEBUG] failed to log state: {_dbg_err}")
                
                # Execute the actual node function
                result = _call_node_fn(node_fn, state, runtime, store)
                # A retry that succeeds clears the earlier attempt's error; it was still raised
                # after the run's report had been saved, and the run ended without its email (2026-11-28).
                last_exc = None
                break  # success - exit retry loop
                
            except Exception as e:
                # Do not treat intended graph interrupt as an error: no retry, no warning
                if isinstance(e, GraphInterrupt):
                    try:
                        _record_node_timing(state, "interrupt", time.perf_counter() - node_t0)
                    except Exception:
                        pass
                    raise e

                _err_text = str(e or "")
                non_retryable = "[NON_RETRYABLE]" in _err_text

                attempts += 1
                if non_retryable:
                    # Stop retry loop immediately for deterministic failures.
                    attempts = retries
                last_exc = e
                error_type = type(e).__name__
                error_msg = _err_text.replace("[NON_RETRYABLE]", "").strip() or _err_text
                logger.warning(f"[{node_name}] failed (attempt {attempts}/{retries}): {error_type}: {error_msg}")
                import traceback
                logger.debug(f"[{node_name}] Traceback: {traceback.format_exc()}")
                if attempts < retries and not non_retryable:
                    delay = base_delay * (2 ** (attempts - 1)) + random.uniform(0, jitter)
                    time.sleep(delay)

        if last_exc:
            # Node ultimately failed after exhausting retries; report a
            # per-node failed status so the UI can render it accurately.
            try:
                if isinstance(state, dict) and not state.get("error"):
                    try:
                        state["error"] = str(last_exc)
                    except Exception:
                        pass
                _notify_node_status("failed", state)
                _record_node_timing(state, "failed", time.perf_counter() - node_t0)
                
                # Record consecutive failure for guardrail tracking
                try:
                    task = None
                    try:
                        task = runtime.context.get('task') or runtime.context.get('managed_task')
                    except Exception:
                        pass
                    if task is None:
                        task = state.get('_managed_task')
                    if task and hasattr(task, 'record_failure'):
                        failure_count = task.record_failure()
                        logger.warning(f"[GUARDRAIL] Node {node_name} failed. Consecutive failures: {failure_count}/{task.max_failures}")
                except Exception as fe:
                    logger.debug(f"[GUARDRAIL] Failed to record failure: {fe}")
            except Exception:
                pass
            raise last_exc

        # Process the result to ensure it's a valid dictionary for state update
        # if isinstance(result, list):
        #     # Handle cases where debugging injects an Interrupt object
        #     dict_result = next((item for item in result if isinstance(item, dict)), None)
        #     state["result"] = _prune_result(dict_result or {})
        # elif isinstance(result, dict):
        #     state["result"] = _prune_result(result)
        # else:
        #     # If the result is not a dict (e.g., None), return an empty dict to prevent errors
        #     state["result"] = result

        # Final sanitation to avoid self-referential recursion in checkpoints
        try:
            if state.get("result") is state:
                logger.warning(f"Detected self-referential state.result after exec at {node_name}; clearing")
                state["result"] = {}
            elif isinstance(state.get("result"), dict) and state["result"].get("result") is state:
                logger.warning(f"Detected nested self-reference in state.result after exec at {node_name}; trimming")
                state["result"].pop("result", None)
            # ensure pruned
            state["result"] = _prune_result(state.get("result", {}))
        except Exception:
            pass

        # Log each node's output for debugging / traceability.
        try:
            tr = state.get("tool_result", {})
            node_out = tr.get(node_name) if isinstance(tr, dict) else None
            import json as _json
            out_str = _json.dumps(node_out, ensure_ascii=False, indent=None) if node_out else "(empty)"
            if len(out_str) > 2000:
                out_str = out_str[:2000] + "…(truncated)"
            logger.debug(f"[NODE_OUTPUT] ✅ {node_name} => {out_str}")
        except Exception:
            pass

        node_terminal_status = "completed"
        try:
            task_obj = None
            try:
                task_obj = runtime.context.get("task") or runtime.context.get("managed_task")
            except Exception:
                task_obj = None
            if task_obj is None and isinstance(state, dict):
                task_obj = state.get("_managed_task")
            if task_obj is not None:
                if getattr(task_obj, "is_cancelled", lambda: False)():
                    node_terminal_status = "cancelled"
            if node_terminal_status == "completed":
                # Only evaluate terminal hints from CURRENT node payload.
                current_node_result = None
                try:
                    tr = state.get("tool_result")
                    if isinstance(tr, dict):
                        current_node_result = tr.get(node_name)
                except Exception:
                    current_node_result = None

                fallback_result = None
                try:
                    sr = state.get("result")
                    if isinstance(sr, dict) and ("status" in sr or "reason" in sr):
                        fallback_result = sr
                except Exception:
                    fallback_result = None

                def _extract_status_hint(payload):
                    try:
                        if isinstance(payload, dict):
                            s = str(payload.get("status") or "").strip().lower()
                            if s:
                                return s
                            # Parse common text carriers only (avoid scanning history blobs)
                            for key in ("result", "final", "extracted_content", "content", "text"):
                                v = payload.get(key)
                                if not isinstance(v, str) or not v.strip():
                                    continue
                                vv = v.strip()
                                try:
                                    import json as _json
                                    parsed = _json.loads(vv)
                                    if isinstance(parsed, dict):
                                        ps = str(parsed.get("status") or "").strip().lower()
                                        if ps:
                                            return ps
                                except Exception:
                                    pass
                                if "blocked(reason=" in vv.lower():
                                    return "blocked"
                        elif isinstance(payload, str):
                            vv = payload.strip()
                            if "blocked(reason=" in vv.lower():
                                return "blocked"
                        return ""
                    except Exception:
                        return ""

                _hint = _extract_status_hint(current_node_result) or _extract_status_hint(fallback_result)
                if _hint == "blocked":
                    node_terminal_status = "blocked"
                elif _hint in ("skipped", "success", "completed"):
                    node_terminal_status = "completed"
            if node_terminal_status == "completed":
                # Only use errors scoped to THIS node:
                # 1) state["error"] (already cleared before this node ran, so any value here
                #    was written by this node itself during execution)
                # 2) tool_result[node_name]["error"] — explicit error field from browser nodes
                err_txt = str(state.get("error") or "").lower()
                node_tool_err_txt = ""
                try:
                    tr = state.get("tool_result")
                    if isinstance(tr, dict):
                        current_node_tool_result = tr.get(node_name)
                        if isinstance(current_node_tool_result, dict):
                            node_tool_err_txt = str(current_node_tool_result.get("error") or "").lower()
                except Exception:
                    node_tool_err_txt = ""

                merged_err_txt = (err_txt + " " + node_tool_err_txt).strip()
                if merged_err_txt:
                    if "timeout" in merged_err_txt or "timed out" in merged_err_txt:
                        node_terminal_status = "timeout"
                    else:
                        node_terminal_status = "failed"
        except Exception:
            node_terminal_status = "completed"

        # Keep UI-facing statuses stable; map diagnostic terminals to failed.
        ui_terminal_status = "failed" if node_terminal_status in ("blocked", "timeout") else node_terminal_status
        if node_terminal_status in ("blocked", "timeout"):
            logger.error(f"[FAIL_REASON] reason={node_terminal_status} scope=node_complete node={node_name}")
        _notify_node_status(ui_terminal_status, state)

        # Reset consecutive failure counter only on true completion.
        try:
            task = None
            try:
                task = runtime.context.get('task') or runtime.context.get('managed_task')
            except Exception:
                pass
            if task is None:
                task = state.get('_managed_task')
            if node_terminal_status == "completed" and task and hasattr(task, 'reset_failures'):
                task.reset_failures()
        except Exception:
            pass

        try:
            _record_node_timing(state, node_terminal_status, time.perf_counter() - node_t0)
        except Exception:
            pass

        # Truncate screenshot data in state for logging
        try:
            from agent.ec_skills.browser_use_extension.passive_utils import truncate_screenshot_for_logging
            log_state = truncate_screenshot_for_logging(state)
            # Further truncate if still too long (limit to 1000 chars)
            log_state_str = str(log_state)
            if len(log_state_str) > 1000:
                log_state_str = log_state_str[:1000] + "..."
            logger.debug(f"[node_builder]returning state... {log_state_str}")
        except Exception:
            log_state_str = str(state)[:1000] + "..." if len(str(state)) > 1000 else str(state)
            logger.debug(f"[node_builder]returning state... {log_state_str}")
        return state
    # The node_builder itself returns the wrapper function
    return wrapper

def is_json_parsable(s):
    try:
        json.loads(s)
        return True
    except (ValueError, TypeError):
        return False