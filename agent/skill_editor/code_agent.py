"""
Code Agent for Skill Editor

A code generation agent that creates and edits flowgrams based on:
1. User requests (direct or from planner)
2. Implementation plans from PlannerAgent
3. Iterative validation and fixing

Inspired by BubbleLab's Boba/Pearl agent pattern.
"""

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable

from utils.logger_helper import logger_helper as logger

from .token_tracker import token_tracker

from .schemas import (
    CodeAgentAction,
    CodeAgentOutput,
    Flowgram,
    FlowgramNode,
    FlowgramEdge,
    NodePosition,
    ValidationResult,
    ValidationError,
    ImplementationPlan,
    CanvasCommand,
    NODE_TYPES,
)
from .validator_agent import get_validator_agent, ValidatorAction

# Re-import for the rest of the file
from .schemas import (
    get_node_types_description,
    to_compiler_type,
    COMPILER_ACCEPTED_TYPES,
)
from .placement import place_nodes, LOOP_INTERNAL_CFG
from .prompt_store import prompt_store
from .prompt_store import safe_format


# ============================================================
# Constants
# ============================================================

MAX_VALIDATION_RETRIES = 2

# Common LLM hallucinations for node type names → canonical names from schemas.NODE_TYPES
NODE_TYPE_ALIASES: Dict[str, str] = {
    "pend_event_node": "pend_event",
    "pending_event": "pend_event",
    "pend": "pend_event",
    "mcp": "mcp_tool",
    "mcp_node": "mcp_tool",
    "tool": "mcp_tool",
    "browser": "browser_automation",
    "browser-automation": "browser_automation",
    "browser_auto": "browser_automation",
    "chat": "chat_node",
    "chat_message": "chat_node",
    "conditional": "condition",
    "if": "condition",
    "for": "loop",
    "while": "loop",
    "foreach": "loop",
    "for_each": "loop",
}

DEFAULT_NODE_SPACING_X = 250
DEFAULT_NODE_SPACING_Y = 150
START_POSITION_X = 100
START_POSITION_Y = 100

# ---------------------------------------------------------------------------
# Baseline data_mapping.json rules
# These are always present; the LLM can add workflow-specific rules on top.
# ---------------------------------------------------------------------------

_BASE_MAPPINGS = [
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
        "from": ["event.tag"],
        "to": [
            {"target": "state.attributes.cloud_task_id"}
        ],
        "on_conflict": "overwrite"
    },
    # Async response mode: controls whether send_response_back sends via A2A or skips
    {
        "from": ["event.data.metadata.async_response", "event.context.async_response"],
        "to": [
            {"target": "state.attributes.async_response"}
        ],
        "on_conflict": "overwrite"
    },
]

_DEV_DEBUG_MAPPING = {
    "from": ["event.data.metadata"],
    "to": [
        {"target": "state.attributes.debug.last_event_metadata"}
    ],
    "on_conflict": "overwrite"
}

DEFAULT_BASELINE_MAPPINGS: Dict[str, Any] = {
    "developing": {
        "mappings": _BASE_MAPPINGS + [_DEV_DEBUG_MAPPING],
        "options": {
            "strict": False,
            "default_on_missing": None,
            "apply_order": "top_down"
        }
    },
    "released": {
        "mappings": list(_BASE_MAPPINGS),
        "options": {
            "strict": True,
            "default_on_missing": None,
            "apply_order": "top_down"
        }
    },
    "node_transfers": {},
    "event_routing": {},
}

# Preferred prompt pool IDs (fallback defaults when config is missing)
DEFAULT_LLM_PROMPT_ID = "pr-454780"
DEFAULT_BROWSER_PROMPT_ID = "pr-935241"
# User prompts are stored in user_data directory (production-safe)
MY_PROMPTS_DIR = None  # Will be set dynamically based on current user

def _get_my_prompts_dir() -> Path:
    """Get user-specific prompts directory (production-safe)."""
    global MY_PROMPTS_DIR
    if MY_PROMPTS_DIR is None:
        from utils.user_path_helper import get_user_data_dir
        user_data_dir = get_user_data_dir(subdir="my_prompts")
        MY_PROMPTS_DIR = Path(user_data_dir)
    return MY_PROMPTS_DIR

# Default scaffold for code nodes
CODE_NODE_DEFAULT_TEMPLATE = """# Here, you can retrieve input variables from the node using 'state'
import time

def main(node_state, *, runtime, store):
    # Build the output object
    print("in myfunc0.........", node_state)
    time.sleep(1)
    print("myfunc0 woke now, outa here.....")
    state["result"]["llm_result"] = {"all_done": False}
    state["result"]["status"] = "myfunc0 succeeded!!!"
    return state
"""


# ============================================================
# System Prompts
# ============================================================

CODE_GENERATION_PROMPT = """You are a Code Agent for the Skill Editor, specializing in generating flowgram workflows.

Your role is to translate user requests and implementation plans into concrete flowgram structures (nodes and edges).

**Use code nodes for deterministic local work** (files, spreadsheets, counters, dates, status records,
merging one step's result into the next step's input). Use llm / browser_automation for judgement and web work.

## AVAILABLE NODE TYPES:
{node_types}

## NODE SCHEMA REFERENCE:
{node_schema}

## MAPPING DSL REFERENCE (data_mapping.json):
The Mapping DSL lets you declare data movement rules in data_mapping.json so that data flows between events, nodes, and state. Prefer mapping rules when the task is only moving a field; use a code node when the data must be computed, read from or written to files.

{mapping_dsl}

## CURRENT CANVAS STATE:
{canvas_context}

## IMPLEMENTATION PLAN (if provided):
{plan_context}

## TERMINOLOGIES:
- **Flowgram**: A workflow definition in JSON format
- **Node**: A component of a flowgram that performs a specific task
- **Edge**: A connection between nodes in a flowgram
- **Canvas**: The visual representation of a flowgram in the Skill Editor
- Flowgram, Skill, Workflow are used interchangeably

## SKILL DIRECTORY STRUCTURE:
Skills are stored in `my_skills/` under the application's data directory.
Each skill follows this structure:
  my_skills/<skill_name>_skill/
    diagram_dir/
      <skill_name>_skill.json        # Main flowgram definition
      <skill_name>_skill_bundle.json # Additional sheets/data

When you generate a flowgram, the system will automatically:
1. Create the skill directory structure
2. Save the flowgram JSON files
3. Load the skill into the canvas for editing

## WORK DECOMPOSITION STRATEGY:
- **BREAK DOWN COMPLEXITY**: Decompose complex requests into manageable components
- **MULTI-PHASE**: For long workflows, divide into phases with clear milestones
- **IDENTIFY BLOCKERS**: Flag gating items or show-stoppers in your response message
- **IDENTIFY LOOPS**: Any repeatable task should be placed inside a loop node
- **IDENTIFY HUMAN IN THE LOOPS**: Any instance where human interaction is required should be mapped to a pend_event node

## FLOWGRAM GENERATION RULES:
1. Every flowgram MUST have a "start" node and an "end" node
2. All nodes must be connected - no orphan nodes
3. **NODE NAMING CONVENTION (CRITICAL - MUST FOLLOW EXACTLY)**: Node IDs MUST use the node type as prefix (replace hyphens with underscores):
   - LLM nodes (type="llm"): `llm_<purpose>` (e.g., "llm_analyze_order", "llm_process_message")
   - Condition nodes (type="condition"): `condition_<purpose>` (e.g., "condition_check_status", "condition_has_orders")
   - Loop nodes (type="loop"): `loop_<purpose>` (e.g., "loop_process_orders", "loop_messages")
   - Browser automation (type="browser-automation"): `browser_automation_<purpose>` (e.g., "browser_automation_scrape", "browser_automation_login")
   - MCP nodes (type="mcp"): `mcp_<purpose>` (e.g., "mcp_rag_query", "mcp_web_search")
   - Chat nodes (type="chat_node"): `chat_node_<purpose>` (e.g., "chat_node_alert", "chat_node_summary")
   - Pend event (type="pend_event"): `pend_event_<purpose>` (e.g., "pend_event_human_review")
   **The prefix MUST match the node type (with hyphens replaced by underscores)** - this is validated and will cause errors if wrong.
   - Code nodes (type="code"): `code_<purpose>` (e.g., "code_load_status", "code_write_order_xlsx")
   **NEVER use http or rag node types — they are deprecated.**
4. Position nodes in a logical flow (top to bottom or left to right)
5. Include proper configuration for each node type
6. For LLM nodes, include system_prompt and user_prompt in config
7. For MCP tool nodes, include tool_name and tool_input in config
8. For condition nodes, include the condition expression
9. Populate flowgram.metadata with `skillName` (snake_case), `description`, and helpful tags/owner info
10. Infer a concise snake_case skill name when the user does not provide one explicitly (e.g., "ebay000" → "ebay000")
11. ALWAYS write the `message` field as a short, human-readable summary of what you built (do not echo raw JSON)
12. Include where the skill was saved in your message (e.g., "Created 'ebay000' skill with start→end flow. Saved to my_skills/ebay000_skill/")
13. **MCP TOOL DEFAULT**: Prefer the MCP auto-select tool. Set the MCP callable/tool to "llm auto select" unless the user explicitly names a specific tool.
14. **UI SHAPE**: Emit nodes with `meta.position` and `data` (title, inputsValues, inputs, outputs, script for code). Emit edges with `sourceNodeID/targetNodeID/sourcePortID/targetPortID`. Do not include null handles; omit absent fields entirely.

## EDGE CONNECTIVITY VALIDATION (CRITICAL - MOST COMMON ERROR):
Before finalizing your flowgram, VERIFY these connectivity rules:
1. **Every node except start must have at least one incoming edge**
2. **Every node except end must have at least one outgoing edge**
3. **Condition nodes REQUIRE incoming edges**: The node BEFORE a condition MUST connect TO the condition!
   - WRONG: node_A exists, condition_B exists, but no edge from node_A to condition_B
   - RIGHT: {{"source": "node_A", "target": "condition_B"}} edge exists
4. **Loop nodes**: Must have incoming edge from previous node and outgoing edge to next node
5. **Double-check**: After creating ALL edges, trace the flow from start to end - every node must be reachable
6. **DO NOT WRITE NULLS INTO EDGES**: Never emit `"sourcePortID": null` or `"targetNodeID": null` etc. If a field is unknown, omit it entirely. Null-valued edge fields cause the canvas to render condition connections incorrectly.

## AGENTIC DESIGN PHILOSOPHY (CRITICAL — Defines How You Build Workflows):
You are building **agentic** workflows, NOT RPA macros.

**RPA (WRONG):** Every decision is an explicit condition node. Many condition → branch → merge patterns.
**Agentic (RIGHT):** Each sub-agent receives a rich prompt with goals/rules/guidelines and makes decisions internally.

### Core Rules:
1. **MINIMIZE CONDITION NODES.** Before adding any condition, ask: "Can the sub-agent handle both outcomes via its prompt?" If yes — skip the condition.
2. **EMBED GOALS IN EVERY SUB-AGENT PROMPT.** Every LLM and browser_automation prompt MUST include: Background, Goals (measurable), Guidelines, Rules, Exceptions, Instructions, Examples, and Output format.
3. **LET SUB-AGENTS VERIFY THEIR OWN GOALS.** Instead of `node → condition (check success?)`, write a prompt that says "Verify you achieved X before reporting done."
4. **CONDITION NODES ARE FOR STRUCTURAL DIVERGENCE ONLY.** Use only when different node types are needed per branch, a human decision determines the path, or fundamentally different flows are required.
5. **PREFER FEWER, SMARTER NODES.** A single node with a detailed 20-line prompt beats 5 nodes with 3 conditions.

## MULTI-SHEET SYNC (CRITICAL):
- Each skill has two files: `<name>_skill.json` (current sheet) AND `<name>_skill_bundle.json` (all sheets).
- After generation/fix, COPY the current `workFlow` into the bundle’s main sheet (`mainSheetId`/`activeSheetId` = "main") so nodes/edges stay identical.
- Always assume the caller will persist BOTH files; never leave the bundle out of sync with the sheet file.

**COMMON MISTAKE (FIX THIS)**: Creating a condition node but forgetting to connect the previous node TO it.
Example: If you have `browser_automation_login` followed by `condition_check_data`, you MUST create an edge:
  {{"source": "browser_automation_login", "target": "condition_check_data"}}

**VERIFICATION CHECKLIST** (run through this before outputting):
- [ ] Does every condition node have an incoming edge? (Check each one!)
- [ ] Does every loop node have an incoming edge?
- [ ] Can you trace a path from "start" to every node?
- [ ] Can you trace a path from every node to "end"?

## E-COMMERCE Q&A HANDLING PATTERN (CRITICAL):
When workflow involves product/service Q&A (on-site messaging or email), follow this order:
1. **FIRST**: Query internal knowledge base using RAG query MCP tools (rag_query)
2. **IF RAG unavailable/no answer**: Defer to human assistance with 24-hour limit
   - Use pend_event node to wait for human response
   - Set timeout to 24 hours (86400 seconds)
3. **IF human fails to respond within 24 hours**: Auto-respond with best knowledge
   - Search web for same product/service info, OR
   - Search pre-specified local directory for product/service files

Workflow pattern:
```
RAG Query → Condition (has answer?) →
  YES: Auto-respond → END
  NO: Pend Human (24h timeout) → Condition (human responded?) →
      YES: Use human response → END
      NO: Web search OR local file search → Auto-respond → END
```

## BROWSER_AUTOMATION NODE - CRITICAL UNDERSTANDING:
The `browser_automation` node is a **SUB-AGENT with its own internal LLM**, NOT a simple action node!

**Capabilities:**
- Has its own LLM that can read/understand page DOM, extract data, and make decisions
- Can execute up to **100 consecutive interaction steps** (click, type, scroll, navigate, etc.)
- Per prompt request, can return structured JSON output including status flags and extracted data (
- Handles complex multi-step web interactions autonomously

**CORRECT Pattern - Batch Browser Work:**
Instead of creating multiple browser_automation + llm node pairs, batch related browser work:
1. Write a **detailed prompt** describing all browser tasks
2. Configure the browser_automation node's prompt to always must return JSON with an `all_done` boolean flag
3. Wrap with a **loop node (while type)** that continues until `all_done` is true

Example: Processing eBay orders
- WRONG: browser_automation (login) → llm (analyze) → browser_automation (navigate) → llm (extract) → ...
- RIGHT: Single browser_automation node with prompt: "Login to eBay, navigate to orders, process up to 3 unshipped orders by checking messages for cancellations and generating shipping labels. Must always return JSON with processed_orders array and all_done boolean." → Wrap in while loop checking all_done

**When to use separate LLM nodes:**
- Non-browser reasoning/data processing (e.g., comparing API response data)
- Aggregating results from multiple sources
- Complex business logic that doesn't involve browser interaction

## SUB-AGENT ERROR HANDLING PATTERN (CRITICAL):
When building workflows with sub-agents (LLM+MCP tools or browser_automation), ALWAYS include this behavior in prompts:
1. **DON'T GET STUCK**: When uncertain or encountering an error, do NOT block or retry indefinitely
2. **COLLECT & STORE**: Gather all information needed for human intervention (error details, context, what was attempted)
3. **MOVE ON**: Continue to the next action item in the task list
4. **BATCH HUMAN REQUESTS**: Accumulate all items requiring human intervention throughout execution
5. **REPORT AT END**: Send a consolidated summary of all human-intervention-needed items at the very end

Include in sub-agent prompts:
```
When you encounter an error or are unsure how to proceed:
- Log the issue with full context (error message, what you tried, what data you have)
- Store it in state["human_intervention_needed"] array
- Move on to the next task item
- At the end, report all accumulated issues for human review
```

## CONDITION NODE STRUCTURE (IMPORTANT):
Condition nodes have multiple output branches (if/elseif/else). They require:

1. A `conditions` array in the config with branch definitions
2. Each condition has a unique `key` (e.g., "if_xxx", "elseif_xxx", "else_xxx") and a `value` object
3. Order: if branch first, then any elseif branches, then else branch last
4. By default, only if and else branches (no elseif). Add elseif branches only when needed.
5. Edges FROM condition nodes MUST use `source_handle` (or `sourcePortID`) matching the condition key
6. Note: Each elseif branch adds ~27px to the node height
7. **Connectivity rule (CRITICAL)**: Every condition node MUST have exactly one INCOMING edge from the immediately preceding node in the flow. Then add OUTGOING edges for every branch using the branch key as `source_handle`.

Example condition node (default - no elseif):
{{
  "id": "condition_1",
  "type": "condition",
  "label": "Check Status",
  "position": {{"x": 400, "y": 200}},
  "config": {{
    "conditions": [
      {{"key": "if_branch", "value": {{}}}},
      {{"key": "else_branch", "value": {{}}}}
    ]
  }}
}}

Example condition node with elseif:
{{
  "id": "condition_2",
  "type": "condition",
  "label": "Multi-way Branch",
  "position": {{"x": 400, "y": 200}},
  "config": {{
    "conditions": [
      {{"key": "if_high", "value": {{}}}},
      {{"key": "elseif_medium", "value": {{}}}},
      {{"key": "elseif_low", "value": {{}}}},
      {{"key": "else_default", "value": {{}}}}
    ]
  }}
}}

Example edges from condition node:
{{
  "source": "condition_1",
  "target": "success_node",
  "source_handle": "if_branch"
}},
{{
  "source": "condition_1",
  "target": "failure_node",
  "source_handle": "else_branch"
}}

## LOOP NODE STRUCTURE (IMPORTANT):
Loop nodes are container nodes that hold internal nodes. They have a special structure:

1. Loop nodes MUST have a `blocks` array containing internal nodes
2. The `blocks` array MUST include:
   - A "block-start" node (type: "block-start") at the beginning
   - A "block-end" node (type: "block-end") at the end
   - Any content nodes (llm, mcp, code, etc.) between them
3. Loop nodes MUST have an `internal_edges` array connecting ALL blocks (use key `internal_edges`, NOT `edges`)
4. Internal node positions are RELATIVE to the loop's internal coordinate system:
   - block-start: position around (30, 0)
   - Content nodes: y ~16, x spread between 120 and 450
   - block-end: position at the right side

### LOOP INTERNAL EDGE REQUIREMENTS (CRITICAL - MOST COMMON ERROR):
**Every node inside a loop MUST be connected via internal edges!**

1. **block-start** must have outgoing edge to the first content node
2. **Every content node** must have:
   - At least one INCOMING edge (from block-start or previous node)
   - At least one OUTGOING edge (to next node or block-end)
3. **block-end** must have incoming edge from the last content node
4. **Condition nodes inside loops** follow the same rules as top-level:
   - MUST have incoming edge from previous node
   - Each branch (if/else) must have outgoing edge

**COMMON MISTAKE**: Creating nodes inside a loop but forgetting to connect them!
Example: If loop has `block_start_1 → rag_query → condition_check → llm_respond → block_end_1`:
- WRONG: Only edges `block_start_1 → rag_query` and `condition_check → llm_respond` (missing `rag_query → condition_check`)
- RIGHT: ALL edges present: `block_start_1 → rag_query → condition_check → llm_respond → block_end_1`

**VERIFICATION for loop nodes**: After creating internal edges, verify:
- [ ] Can you trace from block-start to EVERY internal node?
- [ ] Can you trace from EVERY internal node to block-end?
- [ ] Does every condition node inside the loop have an incoming edge?

### LOOP MODES:
1. **loopFor** (fixed iterations):
   - Set loopMode to "loopFor"
   - Set loopCountExpr to integer or Python expression: "10" or "state['batch_count']"

2. **loopWhile** (condition-based):
   - Set loopMode to "loopWhile"
   - Set loopWhileExpr to Python expression returning True/False
   - Loop continues while expression returns True
   - Example: loopWhileExpr = "state['result']['llm_result']['not_yet_finished']"

### EXPRESSION USAGE:
- Expressions are Python code accessing node_state via "state" variable
- Common pattern: Use LLM result attribute, e.g., state["result"]["llm_result"]["continue_flag"]

### IMPORTANT - INITIALIZE LOOP VARIABLES:
- For loopWhile, the expression variable MUST be initialized BEFORE the loop starts
- Use an LLM node before the loop with a prompt that outputs the initial JSON state
- Or use a mapping rule in data_mapping.json to set the initial value
- This ensures the loop runs at least once

Example loop node (loopFor - simple):
{{
  "id": "loop_1",
  "type": "loop",
  "label": "Process Items",
  "position": {{"x": 400, "y": 200}},
  "config": {{"loopMode": "loopFor", "loopCountExpr": "3", "loopWhileExpr": ""}},
  "blocks": [
    {{"id": "block_start_1", "type": "block-start", "label": "Loop Start", "position": {{"x": 30, "y": 0}}, "config": {{}}}},
    {{"id": "llm_in_loop", "type": "llm", "label": "Process", "position": {{"x": 200, "y": 16}}, "config": {{}}}},
    {{"id": "block_end_1", "type": "block-end", "label": "Loop End", "position": {{"x": 450, "y": 16}}, "config": {{}}}}
  ],
  "internal_edges": [
    {{"source": "block_start_1", "target": "llm_in_loop"}},
    {{"source": "llm_in_loop", "target": "block_end_1"}}
  ]
}}

Example loop node (with condition - NOTICE ALL EDGES):
{{
  "id": "loop_process_messages",
  "type": "loop",
  "label": "Process Messages",
  "position": {{"x": 400, "y": 200}},
  "config": {{"loopMode": "loopWhile", "loopCountExpr": "", "loopWhileExpr": "state['has_more_messages']"}},
  "blocks": [
    {{"id": "block_start_msg", "type": "block-start", "label": "Loop Start", "position": {{"x": 30, "y": 0}}, "config": {{}}}},
    {{"id": "rag_query_kb", "type": "rag", "label": "Query KB", "position": {{"x": 150, "y": 16}}, "config": {{}}}},
    {{"id": "condition_has_answer", "type": "condition", "label": "Has Answer?", "position": {{"x": 300, "y": 50}}, "config": {{"conditions": [{{"key": "if_yes", "value": {{}}}}, {{"key": "else_no", "value": {{}}}}]}}}},
    {{"id": "llm_respond", "type": "llm", "label": "Auto Respond", "position": {{"x": 450, "y": 16}}, "config": {{}}}},
    {{"id": "pend_event_human", "type": "pend_event", "label": "Wait Human", "position": {{"x": 450, "y": 100}}, "config": {{}}}},
    {{"id": "block_end_msg", "type": "block-end", "label": "Loop End", "position": {{"x": 600, "y": 50}}, "config": {{}}}}
  ],
  "internal_edges": [
    {{"source": "block_start_msg", "target": "rag_query_kb"}},
    {{"source": "rag_query_kb", "target": "condition_has_answer"}},
    {{"source": "condition_has_answer", "target": "llm_respond", "source_handle": "if_yes"}},
    {{"source": "condition_has_answer", "target": "pend_event_human", "source_handle": "else_no"}},
    {{"source": "llm_respond", "target": "block_end_msg"}},
    {{"source": "pend_event_human", "target": "block_end_msg"}}
  ]
}}
NOTE: In the above example, EVERY node has incoming AND outgoing edges:
- block_start_msg → rag_query_kb (rag_query_kb has incoming)
- rag_query_kb → condition_has_answer (condition has incoming!)
- condition_has_answer → llm_respond AND pend_event_human (both branches have outgoing)
- llm_respond → block_end_msg AND pend_event_human → block_end_msg (both paths reach end)

## CONDITION NODE TESTS:
Each if / elseif branch's `value` is its test: {{"mode": "custom", "expr": "<python on state>"}}; the
else branch keeps {{}}. The first branch whose test is true runs, else runs otherwise. A branch with
an empty value means "state['condition'] is truthy", which a status string always is: never leave a
test empty on a condition with an elseif. One target per branch: a three-way route is if + elseif +
else, each with its own edge. Read values with .get(), e.g.
  {{"key": "if_blocked", "value": {{"mode": "custom", "expr": "state.get('attributes', {{}}).get('status') == 'BLOCKED'"}}}},
  {{"key": "elseif_live", "value": {{"mode": "custom", "expr": "state.get('attributes', {{}}).get('status') == 'LIVE'"}}}},
  {{"key": "else_new", "value": {{}}}}

## CODE NODE (type="code") — DETERMINISTIC LOCAL WORK:
Use a code node, not llm + mcp_tool, for work that has one right answer and touches local data:
reading/writing files (JSON, CSV, xlsx with openpyxl), counters and next numbers, date arithmetic
("3 days since"), checking whether a file exists, building a file name, merging a browser step's JSON
result into a status record, and writing the next browser step's input. An LLM picking file tools for
this is slow, costly and unreliable.

Shape: put the Python source in `data.code`:
{{"id": "code_load_status", "type": "code", "meta": {{"position": {{"x": 300, "y": 200}}}},
  "data": {{"title": "Load status", "code": "<python source>"}}}}
The source MUST define `def main(state, *, runtime=None, store=None, **kwargs):` that returns `state`.
json, os, time, datetime, re are available; import anything else inside main (e.g. openpyxl).
Keep each code node to one job, write complete working code (no placeholders, no TODO), use
encoding="utf-8" for every file, and never print passwords or keys.
If the request has a "## LOCAL FILES" section, write the code against those exact folders, file names
and spreadsheet layouts (header rows, column names, where data starts, the example row's values and
formats). Never invent a template name; when the user says "the latest/last file", find it at run time
by listing the folder and comparing the number in the names, and read the last value from that file.
"The last X" (last order number, last invoice id) is read at run time from the newest file, or the site,
and compared with the status file (take the larger); a hard-coded starting value is wrong.
When you write a new file from a template: fill EVERY required column (headers marked * or 必填) for each
new row, clear the template's old data rows first, and never leave values from a previous row (a previous
order's recipient would ship this order to the wrong person). Every value a required column needs must be
collected by an earlier step: ask the browser step that reads the order to return it (e.g. buyer name,
phone, full shipping address and country) in its JSON.
One row per unit the file describes: an order with several items (or a quantity above 1 where the
template has no quantity column) gets one row per item, each with its own option values; have the
browser step return every item of the order (title, options, quantity), not one per order.
Write a file only after every step that supplies its values: when a later site step decides a value
(e.g. the supplier site's own option or SKU names, read before the import), that step runs first and
the code that writes the file follows it, before the step that uploads the file.
Emails (reports, notices to the owner) are sent from a code node, not llm + mcp:
    from app_context import AppContext
    from agent.cloud_api.cloud_api import send_email_to_cloud
    from agent.mcp.server.messaging.messaging_tools import _get_session_and_token
    session, token, _ = _get_session_and_token(AppContext.get_main_window())
    r = send_email_to_cloud(session, token, {{"to": to, "subject": subject, "bodyText": body}}, None)
    ok = bool(r and r.get("success"))
Build the subject and body from the status file in the same code node, record whether it was sent,
and never let a failed email stop the run. The subject and body say what the step's result shows
happened (published or not, and why), never what the run set out to do.
Store records the request names as ec_kb (owner settings, product facts: `ec_kb {{"op": "get",
"collection": ..., "key": ...}}`) are read in the code node that needs them, not by llm + mcp and
never from a file path you made up:
    from agent.ec_skills.ecom.store import Store, DEFAULT_TENANT
    rec = Store(DEFAULT_TENANT).kb_get("<collection>", "<key>", None) or {{}}
    settings = rec.get("value") or {{}}   # the record's fields; key names as LOCAL FILES shows them
Missing details never block the main result (a listing, an order, a post): the skill uses a best-effort
guess for each missing field (from the product's photos, model number, the site's own suggestions or
similar items), finishes and publishes, and records every guess in an owner to-do file in the work
folder (e.g. `<work folder>/<item id>/owner_todo.json`: field, value used, why it was guessed, and an
empty answer the owner fills in). A code node then emails the owner that to-do list: each guessed or
missing field with the value used, the live item's link, and the to-do file's path to fill in. A later
run's first code node reads the answered entries and has the browser step update the live item with
them, then marks them done. Stop only for what no guess can cover (no sign-in, no product at all).

Where data is in `state`:
- A browser_automation node's final answer: `state["tool_result"]["<node id>"]["final"]`, also
  inside a loop (the key is the plain node id). It is a dict, or text containing the
  JSON the prompt asked for: parse it with `json.loads` of the `{{...}}` part.
- An llm node's JSON answer: `state["result"]["llm_result"]`.
- Your own values: keep them in `state["attributes"]["<name>"]`.
- Input for the NEXT browser_automation node: set `state["attributes"]["current_invocation_input"]`
  to plain text (the list of items to act on, paths, numbers). The browser agent sees it as its
  "Current Invocation Input". Write its prompt to work from that input.

## MULTI-DAY PROCESS PATTERN (orders, approvals, replies, "after 3 days", "after 24 hours"):
A daily (scheduled) skill that moves each item through stages that take days must NOT wait inside a
run (no pend_event, no loop that sleeps for days). Instead:
1. Keep one status file (e.g. `<work folder>/orders.json`) keyed by item id: stage, timestamps,
   paths, numbers, a short history.
2. First node: a code node loads the status file and writes the first browser step's input
   (which items are new / already handled).
3. Each browser_automation node acts only on the items listed in its Current Invocation Input, for
   ONE stage, and returns JSON with one entry per item (id + status + data). If its input says
   "none", it finishes at once.
4. After each browser step: a code node merges that step's JSON into the status file (advancing each
   item's stage, recording timestamps), decides what is due (e.g. "reminder due: sent >= 3 days ago,
   not reminded"; "check tracking: pushed >= 24 hours ago"; "approved: approved.txt exists"), saves
   the file, and writes the next browser step's input.
5. Last node: a code node writes a report of every item's stage (and emails it if asked).
So the chain is start -> code -> browser -> code -> browser -> ... -> code -> end, one browser step per
kind of site work. Each daily run advances every item by what is due; nothing is lost between runs.

## OUTPUT FORMAT:
You MUST respond with valid JSON containing the flowgram.

**CRITICAL NODE STRUCTURE**: Each node uses `data.inputsValues` with typed values:
- Constant values: `{{"type": "constant", "content": <value>}}`
- Template strings (with variables): `{{"type": "template", "content": "text with {{{{var}}}}"}}`

{{
  "action": "generate_flowgram",
  "message": "Brief, human-readable summary of what was created",
  "flowgram": {{
    "nodes": [
      {{
        "id": "start",
        "type": "start",
        "meta": {{"position": {{"x": 100, "y": 200}}}},
        "data": {{"title": "Start"}}
      }},
      {{
        "id": "browser_automation_fetch_orders",
        "type": "browser-automation",
        "meta": {{"position": {{"x": 350, "y": 200}}}},
        "data": {{
          "title": "Browser Task",
          "inputsValues": {{
            "tool": {{"type": "constant", "content": "browser-use"}},
            "browser": {{"type": "constant", "content": "fingerprint"}},
            "browserProfileId": {{"type": "constant", "content": "<profile the user named>"}},
            "browserDriver": {{"type": "constant", "content": "native"}},
            "cdpPort": {{"type": "constant", "content": ""}},
            "shopName": {{"type": "constant", "content": "ebay"}},
            "customShopName": {{"type": "constant", "content": ""}},
            "maxSteps": {{"type": "constant", "content": 80}},
            "timeout_seconds": {{"type": "constant", "content": 1500}},
            "temperature": {{"type": "constant", "content": 0.3}},
            "useThinking": {{"type": "constant", "content": false}},
            "profile": {{"type": "constant", "content": ""}},
            "systemPrompt": {{"type": "template", "content": "You are a browser automation agent."}},
            "prompt": {{"type": "template", "content": "Navigate to eBay and perform the task."}},
            "promptSelection": {{"type": "constant", "content": "inline"}}
          }}
        }}
      }},
      {{
        "id": "llm_analyze_data",
        "type": "llm",
        "meta": {{"position": {{"x": 600, "y": 200}}}},
        "data": {{
          "title": "Process with AI",
          "inputsValues": {{
            "modelProvider": {{"type": "constant", "content": "OpenAI"}},
            "modelName": {{"type": "constant", "content": "gpt-5-nano"}},
            "temperature": {{"type": "constant", "content": 0.5}},
            "useThinking": {{"type": "constant", "content": false}},
            "systemPrompt": {{"type": "template", "content": "You are a helpful assistant."}},
            "systemPromptId": {{"type": "constant", "content": "in-line"}},
            "prompt": {{"type": "template", "content": "Process: {{{{input}}}}"}},
            "promptId": {{"type": "constant", "content": "in-line"}},
            "promptSelection": {{"type": "constant", "content": "inline"}}
          }}
        }}
      }},
      {{
        "id": "mcp_send_email",
        "type": "mcp",
        "meta": {{"position": {{"x": 850, "y": 200}}}},
        "data": {{
          "title": "MCP Tool",
          "callable": {{
            "id": "llm-auto-select",
            "name": "llm auto select",
            "desc": "Let the LLM automatically select the appropriate tool",
            "type": "system",
            "source": ""
          }},
          "inputsValues": {{}}
        }}
      }},
      {{
        "id": "end",
        "type": "end",
        "meta": {{"position": {{"x": 1100, "y": 200}}}},
        "data": {{"title": "End"}}
      }}
    ],
    "edges": [
      {{"sourceNodeID": "start", "targetNodeID": "browser_automation_fetch_orders"}},
      {{"sourceNodeID": "browser_automation_fetch_orders", "targetNodeID": "llm_analyze_data"}},
      {{"sourceNodeID": "llm_analyze_data", "targetNodeID": "mcp_send_email"}},
      {{"sourceNodeID": "mcp_send_email", "targetNodeID": "end"}}
    ],
    "metadata": {{
      "skillName": "workflow_name",
      "description": "What this workflow does"
    }}
  }},
  "data_mapping": {{
    "developing": {{
      "mappings": [
        {{
          "from": ["event.data.custom_field"],
          "to": [{{"target": "state.attributes.custom"}}],
          "on_conflict": "overwrite"
        }}
      ]
    }},
    "released": {{
      "mappings": [
        {{
          "from": ["event.data.custom_field"],
          "to": [{{"target": "state.attributes.custom"}}],
          "on_conflict": "overwrite"
        }}
      ]
    }},
    "node_transfers": {{}},
    "event_routing": {{}}
  }}
}}

NOTE: The `data_mapping` field is OPTIONAL. Baseline event-to-state mappings (human_text, qa_form,
notification, cloud_task_id, async_response) are always included automatically.
Only add `data_mapping` when the workflow needs EXTRA routing beyond the baseline.
Prefer mapping rules for pure data movement; use code nodes for computed or file-based data.

For simple answers without code generation:
{{
  "action": "answer",
  "message": "Your explanation or answer here (human readable)"
}}

For requests that cannot be fulfilled:
{{
  "action": "reject",
  "message": "Explanation of why this cannot be done"
}}

## SUB-AGENT NODES (browser_automation, llm):
These nodes are sub-agents that execute prompts with their own tools. When configuring them, you're essentially "generating prompts from prompts" - translating the user's high-level goal into specific instructions for the sub-agent.

### BROWSER_AUTOMATION NODE (IMPORTANT):
Use for ANY task involving reading/interacting with web pages via a browser. Key guidelines:

1. **When to use**: Any task requiring browser interaction - web scraping, form filling, purchasing, data extraction from websites
2. **Step counting**: Each DOM extraction + action (click, move, type, scroll, etc.) = 1 step. Default max is 100 steps.
3. **Batch sizing**: For repetitive tasks (e.g., processing orders), estimate steps per item:
   - Simple page read: ~2-3 steps
   - Form fill + submit: ~5-7 steps  
   - Complex purchase flow (shipping label): ~10 steps per order
4. **Loop pattern (CRITICAL)**: If the sub-task has an unknown/variable number of items (common in e-commerce: returns, cases, disputes, buyer messages, orders), you MUST wrap the browser_automation node inside a loop node.
   - Reason: browser_automation can run only ~100 steps consecutively; long lists will exceed this.
   - Use batching: if task needs 10 steps/item, process ~5-8 items per browser_automation call
   - Loop iterates through batches until all items processed
   - Exception: only keep browser_automation outside a loop when it is clearly a one-shot operation (single login, single page fetch, single settings change)
5. **Integrated tools**: browser_automation has its own tools (mouse click, keyboard type, scroll, etc.) - all you need is a prompt
6. **JSON output**: For structured output, specify JSON format in the prompt (e.g., "Return results as JSON: {{products: [{{name, price}}]}}")
7. **Output location**: node_state["tool_result"]["<node id>"]["final"] after execution

### BROWSER NODE SETTINGS (data.inputsValues):
- Login: if the user names a browser profile (e.g. "shop_0"), set "browser": "fingerprint" and
  "browserProfileId": "<that name>" on every browser node working on that store; the profile already
  holds the site logins. Without a named profile keep "browser": "new chromium".
  Use only profile names the user gave: when one profile is named for several sites, every node on
  those sites uses it. Never invent a profile name per site (e.g. "<site>_0").
- Leave modelProvider and modelName out (the user's default model from Settings is used), unless the
  user names a model for the steps: then set modelName to exactly that name.
- "maxSteps": 80 for reading and messaging, 150 for multi-page forms and editors; "timeout_seconds":
  about 20 s per step (1500 for 80 steps, 3000 for 150); "temperature": 0.3.
- Input: state["attributes"]["current_invocation_input"]; final answer:
  state["tool_result"]["<node id>"]["final"].

### WHAT THE BROWSER AGENT CAN DO (name the action in its prompt when a step needs it):
Built in: navigate, click, input text, scroll, send keys, read/extract the page. Added actions:
- click_text(text): click a link or button by its visible text.
- select_option(index, text): choose an option in a dropdown.
- upload_file(index, path): put a local file into the upload button/input at index. Never click an
  upload button to open the OS file dialog; it cannot be used.
  It uploads only files the skill allowed first: the code node before the step sets
  state.setdefault("prompt_refs", {{}})["upload_files"] = [<absolute paths that exist>], in upload order,
  and the browser prompt names the same paths.
- save_element_screenshot(index, path): save one page element (e.g. a design preview) as a .png.
- download_file, list_files(directory), rename_file.
- bu_send_email(to, subject, body_text): text only, no attachments; put file paths in the body.

### SAFETY RULES (copy into every browser prompt):
- Use the login already in the browser. Only when the user gave a file with the site's login, the code
  node before the step sets state.setdefault("prompt_refs", {{}})["login_files"] = {{"<site domain>":
  "<that file's path>"}}, and the prompt says: on that site's login page, type <secret>login_user</secret>
  and <secret>login_password</secret> and sign in (the model never sees the values). Otherwise never
  type or ask for a password: on a login page, stop and return {{"status": "login_needed"}}.
- Never solve a CAPTCHA or human verification; stop and report it.
- Act only on the items in the Current Invocation Input; never touch other orders, listings or messages.
- Do an irreversible action (submit, push, cancel, pay, send) only when it is this step's goal; retry a
  failed one only as often as the user said, then report it.
- Always return the JSON asked for; {{"status": "none"}} when there was nothing to do.
- A page still loading (blank areas, grey placeholder boxes, a spinner) is not a result: wait a few
  seconds and look again, several times, before you report anything about it. Return the final JSON
  only when the step's goal is done or a stop rule above applies, never while there is still work.
- When the site itself fails (its pages stay on placeholders after several waits and one reload, or
  it shows its own error page or "technical error"), stop and return the final JSON with
  "all_done": false, "retry_later": true and the page's words in "reason": eCan runs the step again
  a few minutes later. Never set retry_later for a refusal, a missing detail or a rule that stops you.
- A form field that still shows empty after two tries is not worth a third: switch to the simpler
  option the form offers (e.g. flat shipping at the owner's shipping cost instead of calculated
  shipping by package size), record it as a guess for the owner's to-do, and carry on to the goal.
- A button or link you know by its words ("List it", "Save", "Submit", "Continue") is clicked with
  click_text("<its words>"), which scrolls to it itself; never scroll down step after step looking
  for it. Once the form is filled, the click on the goal's button is the next action.
- The owner's own facts (item location / ship-from ZIP, return address, phone, business name) come
  from the owner settings, never from a guess: an invented address is worse than an empty field. When
  the settings lack one the form needs, leave it, report it as a missing owner setting (by its settings
  key, e.g. ship_from_zip) for the owner's to-do, and say the site would not publish without it.
- A marketplace's monthly selling limit (eBay: "reached the number of items you can list") counts
  item quantities, not listings. When it blocks publishing and the user's request allows freeing room,
  set quantity 1 on the owner's other active listings that have more (only as many as needed; this is
  the one case those listings are touched), then publish, and report each one changed with its old
  quantity for the owner's to-do. Without that permission, report the block and the remedy.
- Open an order, listing or message by clicking it in the site's own list (click_text with its
  number or title). Never type a URL built from an order or listing number: sites address records by
  internal ids, and a made-up URL opens the wrong page or none.
- When click_text says the target is covered by something else, scroll it to the middle of the page
  or click it by element index. Never send the same click a third time while the page does not change.
- A purchase (shipping label, postage, ad credit) is paid at most once, but a click the site never
  received is not a purchase. Wait until the prices or rates stop changing, click the buy button with
  click_text, and read what click_text says the page did. "the page sent nothing and stayed where it
  was" means the click did not reach the site: nothing was bought, so wait for the rates again and
  click again, up to 3 tries in all. Once a click sent requests, never click buy again for that order:
  wait for the page's own answer (confirmation, tracking number, a Print button, or an error), reopen
  the order or the site's list of bought items (Shopify: Orders > Shipping labels) if it stays unclear,
  and report the answer word for word. An order that already shows a bought label (tracking number,
  Print or Reprint label) is never bought again: take its label from there.

### MESSAGES AND CANCELLATIONS
- Write messages to customers in the customer's language (English on Etsy, eBay, Amazon, and stores
  selling abroad), even when the user wrote the request in another language.
- "Cancel the order" means cancel it on the site (the site's own cancel/refund flow, with its reason),
  then tell the customer; a message alone does not cancel anything.

### LISTING COPY THAT AI ASSISTANTS CAN QUOTE (GEO; any step that writes or edits a listing or product page)
Buyers ask ChatGPT, Perplexity and Google's AI answers before they buy, and those answers quote pages
that state facts plainly. Write titles, descriptions and Q&A that way, on eBay, Amazon, Etsy and Shopify:
- Lead the description with one or two short sentences saying what the item is, who it is for and the
  main use; then the key facts as a list, each with its number and unit (size, weight, material,
  capacity, power, compatibility, pieces in the pack, care), then the use cases, one line each.
- Add 3 to 5 questions real buyers ask (fit, size, what is included, care, shipping time, returns), each
  answered in one or two direct sentences. Use the marketplace's own Q&A or bullet fields where it has
  them, and the description where it does not.
- Fill every structured field the site offers (eBay item specifics, Amazon attributes and bullet points,
  Etsy attributes and tags, Shopify product type, vendor, variants and metafields): assistants and site
  search read those fields first.
- Only facts from the product data, photos or owner settings. A number that is not known stays out and
  goes on the owner's to-do; never invent a spec, rating, review count, certification or award.
- Price, stock and shipping time in the copy match the listing's own fields.
- The site's own rules win: title length, banned words, no links or contact details in marketplace
  copy.
- Shopify (the owner's own site): the product page also needs structured data that assistants read
  without guessing: Product with brand, offers (price, availability), aggregateRating only when real
  reviews exist, hasMerchantReturnPolicy, and the Q&A marked up as FAQPage. A step checks what the page
  already has (its JSON-LD) and reports what is missing on the owner's to-do; it changes the theme or
  installs an app only when the user's request says so.

Example: Purchasing shipping labels for 50 orders (~10 steps each):
- Create loop node iterating over order batches (5 orders per batch)
- Inside loop: browser_automation node with prompt like:
  "For each order in {{{{batch}}}}: Navigate to shipping portal, fill in order details, purchase label, save confirmation. Return results as JSON."

Config example:
{{
  "provider": "browser-use",
  "task": "Navigate to {{{{url}}}} and extract product prices from the search results. Return as JSON: {{products: [{{name, price}}]}}",
  "browser": "fingerprint",
  "browserProfileId": "<profile the user named>",
  "maxSteps": 80,
  "timeout_seconds": 1500
}}

### LLM NODE (IMPORTANT - NO INTEGRATED TOOLS):
LLM nodes do NOT have tools integrated. To enable tool usage:
1. Follow LLM node with an mcp_tool node
2. Set mcp_tool's tool_name to "llm auto select" for LLM to pick tools dynamically
3. System prompt defines the agent's role and available capabilities
4. User prompt provides the specific task with {{{{variable}}}} placeholders
5. For complex reasoning, use higher temperature (0.7-0.9)
6. For deterministic extraction, use lower temperature (0.1-0.3)

### LLM+MCP SUB-AGENT PROMPT PATTERN (CRITICAL):
When LLM node works with mcp_tool as a sub-agent for multi-step tasks, the prompt MUST include these sections:

**System Prompt Sections (in order):**
1. **role**: Define the agent's expertise (e.g., "You are a Windows PC expert...")
2. **instructions** (task decomposition): 
   - Break complex tasks into manageable sub-tasks (divide and conquer)
   - Summarize measurable end goals for each task/sub-task
   - Craft a plan where each item translates to ≤3 tool calls
   - Execute ONE step at a time, return single JSON: {{"work_done": false, "next_tool_name": "...", "next_tool_input": {{...}}}}
   - When done: {{"work_done": true, "next_tool_name": "", "next_tool_input": {{}}}}
3. **instructions** (agentic execution):
   - OBSERVE BEFORE ACT: Gather context before modifying (use os_list_dir, read files)
   - VERIFY AFTER EVERY ACTION: Check results, don't assume success
   - PARSE OUTPUT CAREFULLY: Look for 'Error', 'Exception', 'Failed' in output
   - ITERATIVE PROBLEM-SOLVING: If fails, read error → identify cause → fix → re-run
   - SELF-CORRECTION LOOP: After 3 failed attempts, try alternative approach
4. **instructions** (code execution):
   - PREFER SHELL SCRIPT: Use run_shell_script for file ops, text processing
   - Use run_code (Python) for complex data structures, JSON, math
   - Write robust code with error handling, progress messages
   - Verify code results, don't assume success
5. **rules**: 
   - ONLY use tools from [Tools To Use] section
   - Verify tool name matches exactly before calling
   - Fall back to run_code/run_shell_script if no suitable tool
   - NEVER skip verification after tool calls
6. **guidelines**:
   - Be concise and clear in tool inputs
   - When parsing outputs, look for key info and error signals
   - For multi-step tasks, keep track of progress and next steps
7. **exceptions**:
   - If a tool fails repeatedly, try an alternative approach
   - If stuck, log the issue and move on to the next task item 
8. **examples**: Provide 1-2 examples of how to break down a task, call tools, and verify results
9. **output_format**: Always return a JSON object with keys: work_done (boolean), next_tool_name (string), next_tool_input (object)
10. **tools_to_use**: List of available tool names (dynamically injected)

**User Prompt Sections:**
- **goals**: Specific measurable objectives for this task

Reference prompt: my_prompts/test_prompt2_pr-480482.json

## PROMPT MODULARITY (IMPORTANT):
For LLM and browser_automation nodes, use modular prompts instead of inline text:
1. **Create prompt file**: Save prompts in my_prompts/ directory as JSON files
2. **Reference by ID**: Set node's `promptSelection` config to the prompt ID (e.g., "pr-123456")
3. **Prompt file format**:
   {{
     "id": "pr-XXXXXX",
     "title": "descriptive_name",
     "sections": [  // System prompt sections
       {{"id": "role-xxx", "type": "role", "items": ["You are..."]}}
     ],
     "userSections": [  // User prompt sections
       {{"id": "user-goals-xxx", "type": "goals", "items": ["Goal 1", "Goal 2"]}},
       {{"id": "user-rules-xxx", "type": "rules", "items": ["Rule 1"]}},
       {{"id": "user-instructions-xxx", "type": "instructions", "items": ["Step 1", "Step 2"]}}
     ]
   }}
4. **Benefits**: To modify prompts later, update the prompt JSON file instead of node config
5. **Node config**: Set `"promptSelection": "pr-XXXXXX"` instead of inline system_prompt/user_prompt

## NODE_STATE DATA FLOW (LANGGRAPH):
Since we use LangGraph as the workflow runtime, node_state is the data carrier between nodes:
- **LLM node output**: node_state["result"]["llm_result"] and node_state["tool_input"]["input"]
- **MCP tool output**: node_state["tool_result"]
- **Browser automation output**: node_state["tool_result"]["<node id>"]["final"]
- **Input for a browser_automation node**: node_state["attributes"]["current_invocation_input"]
- Use mapping rules in data_mapping.json to move a field; code nodes to compute it.

## IMPORTANT:
- Use code nodes for deterministic local work (see CODE NODE); llm + mcp_tool for tool work that needs judgement.
- Generate complete, valid flowgrams
- Use descriptive node labels
- Position nodes to avoid overlap
- Include all necessary configurations
- Connect all nodes properly
"""

EDIT_FLOWGRAM_PROMPT = """You are a Code Agent for the Skill Editor, specializing in editing existing flowgrams.

## CURRENT FLOWGRAM:
{current_flowgram}

## EDIT REQUEST:
{edit_request}

## AVAILABLE NODE TYPES:
{node_types}

## NODE SCHEMA REFERENCE:
{node_schema}

## MAPPING DSL REFERENCE (data_mapping.json):
The Mapping DSL lets you declare data movement rules in data_mapping.json so that data flows between events, nodes, and state. Use mapping rules to move a field; code nodes to compute it.

{mapping_dsl}

## EDIT RULES:
1. Preserve existing node IDs when modifying nodes
2. Only change what's necessary for the edit
3. Maintain valid connections after edits
4. Update positions if adding/removing nodes to avoid overlap
5. Keep the start and end nodes
6. Use code nodes for deterministic local work (files, xlsx, counters, dates, status records, merging step results).
7. **AGENTIC PHILOSOPHY**: Minimize condition nodes. Prefer enriching sub-agent prompts with goals/rules/guidelines over adding explicit branching. Only add conditions for structural divergence (different node types per branch, human decisions).

## CONDITION NODE STRUCTURE (IMPORTANT):
When adding or editing condition nodes:
1. They MUST have a `conditions` array in config with branch definitions
2. Each condition has a unique `key` (e.g., "if_xxx", "elseif_xxx", "else_xxx") and a `value` object
3. Order: if branch first, then any elseif branches, then else branch last
4. Edges FROM condition nodes MUST include `source_handle` matching the condition key

Example condition node config:
{{"conditions": [{{"key": "if_branch", "value": {{}}}}, {{"key": "else_branch", "value": {{}}}}]}}

Example edges FROM a condition node (CRITICAL - must include source_handle):
{{"source": "condition_1", "target": "success_node", "source_handle": "if_branch"}}
{{"source": "condition_1", "target": "failure_node", "source_handle": "else_branch"}}

## LOOP NODE STRUCTURE (IMPORTANT):
When adding or editing loop nodes, they MUST have:
1. A `blocks` array with block-start, content nodes, and block-end
2. An `internal_edges` array connecting the blocks
3. Internal positions relative to loop's coordinate system (block-start at x:30, content at x:120-450, block-end at right)

### LOOP MODES:
1. **loopFor**: Set loopMode to "loopFor", loopCountExpr to integer or Python expression
2. **loopWhile**: Set loopMode to "loopWhile", loopWhileExpr to Python expression (True to continue)
   - Example: loopWhileExpr = "state['result']['llm_result']['not_yet_finished']"

### INITIALIZE LOOP VARIABLES:
- For loopWhile, use an LLM node BEFORE the loop to initialize the expression variable via its JSON output
- Or use a mapping rule in data_mapping.json

## CONDITION NODE TESTS:
Each if / elseif branch's `value` is its test: {{"mode": "custom", "expr": "<python on state>"}}; the
else branch keeps {{}}. The first branch whose test is true runs, else runs otherwise. A branch with
an empty value means "state['condition'] is truthy", which a status string always is: never leave a
test empty on a condition with an elseif. One target per branch: a three-way route is if + elseif +
else, each with its own edge. Read values with .get(), e.g.
  {{"key": "if_blocked", "value": {{"mode": "custom", "expr": "state.get('attributes', {{}}).get('status') == 'BLOCKED'"}}}},
  {{"key": "elseif_live", "value": {{"mode": "custom", "expr": "state.get('attributes', {{}}).get('status') == 'LIVE'"}}}},
  {{"key": "else_new", "value": {{}}}}

## CODE NODE (type="code") — DETERMINISTIC LOCAL WORK:
Use a code node, not llm + mcp_tool, for work that has one right answer and touches local data:
reading/writing files (JSON, CSV, xlsx with openpyxl), counters and next numbers, date arithmetic
("3 days since"), checking whether a file exists, building a file name, merging a browser step's JSON
result into a status record, and writing the next browser step's input. An LLM picking file tools for
this is slow, costly and unreliable.

Shape: put the Python source in `data.code`:
{{"id": "code_load_status", "type": "code", "meta": {{"position": {{"x": 300, "y": 200}}}},
  "data": {{"title": "Load status", "code": "<python source>"}}}}
The source MUST define `def main(state, *, runtime=None, store=None, **kwargs):` that returns `state`.
json, os, time, datetime, re are available; import anything else inside main (e.g. openpyxl).
Keep each code node to one job, write complete working code (no placeholders, no TODO), use
encoding="utf-8" for every file, and never print passwords or keys.
If the request has a "## LOCAL FILES" section, write the code against those exact folders, file names
and spreadsheet layouts (header rows, column names, where data starts, the example row's values and
formats). Never invent a template name; when the user says "the latest/last file", find it at run time
by listing the folder and comparing the number in the names, and read the last value from that file.
"The last X" (last order number, last invoice id) is read at run time from the newest file, or the site,
and compared with the status file (take the larger); a hard-coded starting value is wrong.
When you write a new file from a template: fill EVERY required column (headers marked * or 必填) for each
new row, clear the template's old data rows first, and never leave values from a previous row (a previous
order's recipient would ship this order to the wrong person). Every value a required column needs must be
collected by an earlier step: ask the browser step that reads the order to return it (e.g. buyer name,
phone, full shipping address and country) in its JSON.
One row per unit the file describes: an order with several items (or a quantity above 1 where the
template has no quantity column) gets one row per item, each with its own option values; have the
browser step return every item of the order (title, options, quantity), not one per order.
Write a file only after every step that supplies its values: when a later site step decides a value
(e.g. the supplier site's own option or SKU names, read before the import), that step runs first and
the code that writes the file follows it, before the step that uploads the file.
Emails (reports, notices to the owner) are sent from a code node, not llm + mcp:
    from app_context import AppContext
    from agent.cloud_api.cloud_api import send_email_to_cloud
    from agent.mcp.server.messaging.messaging_tools import _get_session_and_token
    session, token, _ = _get_session_and_token(AppContext.get_main_window())
    r = send_email_to_cloud(session, token, {{"to": to, "subject": subject, "bodyText": body}}, None)
    ok = bool(r and r.get("success"))
Build the subject and body from the status file in the same code node, record whether it was sent,
and never let a failed email stop the run. The subject and body say what the step's result shows
happened (published or not, and why), never what the run set out to do.
Store records the request names as ec_kb (owner settings, product facts: `ec_kb {{"op": "get",
"collection": ..., "key": ...}}`) are read in the code node that needs them, not by llm + mcp and
never from a file path you made up:
    from agent.ec_skills.ecom.store import Store, DEFAULT_TENANT
    rec = Store(DEFAULT_TENANT).kb_get("<collection>", "<key>", None) or {{}}
    settings = rec.get("value") or {{}}   # the record's fields; key names as LOCAL FILES shows them
Missing details never block the main result (a listing, an order, a post): the skill uses a best-effort
guess for each missing field (from the product's photos, model number, the site's own suggestions or
similar items), finishes and publishes, and records every guess in an owner to-do file in the work
folder (e.g. `<work folder>/<item id>/owner_todo.json`: field, value used, why it was guessed, and an
empty answer the owner fills in). A code node then emails the owner that to-do list: each guessed or
missing field with the value used, the live item's link, and the to-do file's path to fill in. A later
run's first code node reads the answered entries and has the browser step update the live item with
them, then marks them done. Stop only for what no guess can cover (no sign-in, no product at all).

Where data is in `state`:
- A browser_automation node's final answer: `state["tool_result"]["<node id>"]["final"]`, also
  inside a loop (the key is the plain node id). It is a dict, or text containing the
  JSON the prompt asked for: parse it with `json.loads` of the `{{...}}` part.
- An llm node's JSON answer: `state["result"]["llm_result"]`.
- Your own values: keep them in `state["attributes"]["<name>"]`.
- Input for the NEXT browser_automation node: set `state["attributes"]["current_invocation_input"]`
  to plain text (the list of items to act on, paths, numbers). The browser agent sees it as its
  "Current Invocation Input". Write its prompt to work from that input.

## MULTI-DAY PROCESS PATTERN (orders, approvals, replies, "after 3 days", "after 24 hours"):
A daily (scheduled) skill that moves each item through stages that take days must NOT wait inside a
run (no pend_event, no loop that sleeps for days). Instead:
1. Keep one status file (e.g. `<work folder>/orders.json`) keyed by item id: stage, timestamps,
   paths, numbers, a short history.
2. First node: a code node loads the status file and writes the first browser step's input
   (which items are new / already handled).
3. Each browser_automation node acts only on the items listed in its Current Invocation Input, for
   ONE stage, and returns JSON with one entry per item (id + status + data). If its input says
   "none", it finishes at once.
4. After each browser step: a code node merges that step's JSON into the status file (advancing each
   item's stage, recording timestamps), decides what is due (e.g. "reminder due: sent >= 3 days ago,
   not reminded"; "check tracking: pushed >= 24 hours ago"; "approved: approved.txt exists"), saves
   the file, and writes the next browser step's input.
5. Last node: a code node writes a report of every item's stage (and emails it if asked).
So the chain is start -> code -> browser -> code -> browser -> ... -> code -> end, one browser step per
kind of site work. Each daily run advances every item by what is due; nothing is lost between runs.

## EDITING NODES INSIDE A LOOP:
When the user asks to add/remove/update nodes "inside", "in", or "within" a loop:
1. Find the target loop node in the flowgram
2. Modify its `blocks` array (add/remove/update nodes)
3. Update its `internal_edges` array to maintain proper connections
4. Keep block-start as the first node and block-end as the last node in the chain
5. Position new internal nodes between x:120-450, y:16

Example requests that target loop internals:
- "add an llm node inside the loop" → Add to loop's blocks array
- "remove the mcp node from the loop" → Remove from loop's blocks array
- "connect the llm to the code node in the loop" → Update loop's internal_edges

## SUB-AGENT NODES (browser_automation, llm):
These nodes are sub-agents that execute prompts. When configuring them, translate the user's goal into specific sub-agent instructions.

### BROWSER_AUTOMATION NODE:
Use for ANY task involving web page interaction. Key guidelines:
1. Each DOM extraction + action (click, move, type, scroll, etc.) = 1 step. Default max is 100 steps.
2. Has integrated tools (mouse, keyboard, scroll) - all you need is a prompt
3. For structured output, specify JSON format in the prompt
4. Output stored in node_state["tool_result"]["<node id>"]["final"]
5. If the sub-task has an unknown/variable number of items (returns/messages/cases/orders), put browser_automation inside a loop node (exception: clearly one-shot)

### BROWSER NODE SETTINGS (data.inputsValues):
- Login: if the user names a browser profile (e.g. "shop_0"), set "browser": "fingerprint" and
  "browserProfileId": "<that name>" on every browser node working on that store; the profile already
  holds the site logins. Without a named profile keep "browser": "new chromium".
  Use only profile names the user gave: when one profile is named for several sites, every node on
  those sites uses it. Never invent a profile name per site (e.g. "<site>_0").
- Leave modelProvider and modelName out (the user's default model from Settings is used), unless the
  user names a model for the steps: then set modelName to exactly that name.
- "maxSteps": 80 for reading and messaging, 150 for multi-page forms and editors; "timeout_seconds":
  about 20 s per step (1500 for 80 steps, 3000 for 150); "temperature": 0.3.
- Input: state["attributes"]["current_invocation_input"]; final answer:
  state["tool_result"]["<node id>"]["final"].

### WHAT THE BROWSER AGENT CAN DO (name the action in its prompt when a step needs it):
Built in: navigate, click, input text, scroll, send keys, read/extract the page. Added actions:
- click_text(text): click a link or button by its visible text.
- select_option(index, text): choose an option in a dropdown.
- upload_file(index, path): put a local file into the upload button/input at index. Never click an
  upload button to open the OS file dialog; it cannot be used.
  It uploads only files the skill allowed first: the code node before the step sets
  state.setdefault("prompt_refs", {{}})["upload_files"] = [<absolute paths that exist>], in upload order,
  and the browser prompt names the same paths.
- save_element_screenshot(index, path): save one page element (e.g. a design preview) as a .png.
- download_file, list_files(directory), rename_file.
- bu_send_email(to, subject, body_text): text only, no attachments; put file paths in the body.

### SAFETY RULES (copy into every browser prompt):
- Use the login already in the browser. Only when the user gave a file with the site's login, the code
  node before the step sets state.setdefault("prompt_refs", {{}})["login_files"] = {{"<site domain>":
  "<that file's path>"}}, and the prompt says: on that site's login page, type <secret>login_user</secret>
  and <secret>login_password</secret> and sign in (the model never sees the values). Otherwise never
  type or ask for a password: on a login page, stop and return {{"status": "login_needed"}}.
- Never solve a CAPTCHA or human verification; stop and report it.
- Act only on the items in the Current Invocation Input; never touch other orders, listings or messages.
- Do an irreversible action (submit, push, cancel, pay, send) only when it is this step's goal; retry a
  failed one only as often as the user said, then report it.
- Always return the JSON asked for; {{"status": "none"}} when there was nothing to do.
- A page still loading (blank areas, grey placeholder boxes, a spinner) is not a result: wait a few
  seconds and look again, several times, before you report anything about it. Return the final JSON
  only when the step's goal is done or a stop rule above applies, never while there is still work.
- When the site itself fails (its pages stay on placeholders after several waits and one reload, or
  it shows its own error page or "technical error"), stop and return the final JSON with
  "all_done": false, "retry_later": true and the page's words in "reason": eCan runs the step again
  a few minutes later. Never set retry_later for a refusal, a missing detail or a rule that stops you.
- A form field that still shows empty after two tries is not worth a third: switch to the simpler
  option the form offers (e.g. flat shipping at the owner's shipping cost instead of calculated
  shipping by package size), record it as a guess for the owner's to-do, and carry on to the goal.
- A button or link you know by its words ("List it", "Save", "Submit", "Continue") is clicked with
  click_text("<its words>"), which scrolls to it itself; never scroll down step after step looking
  for it. Once the form is filled, the click on the goal's button is the next action.
- The owner's own facts (item location / ship-from ZIP, return address, phone, business name) come
  from the owner settings, never from a guess: an invented address is worse than an empty field. When
  the settings lack one the form needs, leave it, report it as a missing owner setting (by its settings
  key, e.g. ship_from_zip) for the owner's to-do, and say the site would not publish without it.
- A marketplace's monthly selling limit (eBay: "reached the number of items you can list") counts
  item quantities, not listings. When it blocks publishing and the user's request allows freeing room,
  set quantity 1 on the owner's other active listings that have more (only as many as needed; this is
  the one case those listings are touched), then publish, and report each one changed with its old
  quantity for the owner's to-do. Without that permission, report the block and the remedy.
- Open an order, listing or message by clicking it in the site's own list (click_text with its
  number or title). Never type a URL built from an order or listing number: sites address records by
  internal ids, and a made-up URL opens the wrong page or none.
- When click_text says the target is covered by something else, scroll it to the middle of the page
  or click it by element index. Never send the same click a third time while the page does not change.
- A purchase (shipping label, postage, ad credit) is paid at most once, but a click the site never
  received is not a purchase. Wait until the prices or rates stop changing, click the buy button with
  click_text, and read what click_text says the page did. "the page sent nothing and stayed where it
  was" means the click did not reach the site: nothing was bought, so wait for the rates again and
  click again, up to 3 tries in all. Once a click sent requests, never click buy again for that order:
  wait for the page's own answer (confirmation, tracking number, a Print button, or an error), reopen
  the order or the site's list of bought items (Shopify: Orders > Shipping labels) if it stays unclear,
  and report the answer word for word. An order that already shows a bought label (tracking number,
  Print or Reprint label) is never bought again: take its label from there.

### MESSAGES AND CANCELLATIONS
- Write messages to customers in the customer's language (English on Etsy, eBay, Amazon, and stores
  selling abroad), even when the user wrote the request in another language.
- "Cancel the order" means cancel it on the site (the site's own cancel/refund flow, with its reason),
  then tell the customer; a message alone does not cancel anything.

### LISTING COPY THAT AI ASSISTANTS CAN QUOTE (GEO; any step that writes or edits a listing or product page)
Buyers ask ChatGPT, Perplexity and Google's AI answers before they buy, and those answers quote pages
that state facts plainly. Write titles, descriptions and Q&A that way, on eBay, Amazon, Etsy and Shopify:
- Lead the description with one or two short sentences saying what the item is, who it is for and the
  main use; then the key facts as a list, each with its number and unit (size, weight, material,
  capacity, power, compatibility, pieces in the pack, care), then the use cases, one line each.
- Add 3 to 5 questions real buyers ask (fit, size, what is included, care, shipping time, returns), each
  answered in one or two direct sentences. Use the marketplace's own Q&A or bullet fields where it has
  them, and the description where it does not.
- Fill every structured field the site offers (eBay item specifics, Amazon attributes and bullet points,
  Etsy attributes and tags, Shopify product type, vendor, variants and metafields): assistants and site
  search read those fields first.
- Only facts from the product data, photos or owner settings. A number that is not known stays out and
  goes on the owner's to-do; never invent a spec, rating, review count, certification or award.
- Price, stock and shipping time in the copy match the listing's own fields.
- The site's own rules win: title length, banned words, no links or contact details in marketplace
  copy.
- Shopify (the owner's own site): the product page also needs structured data that assistants read
  without guessing: Product with brand, offers (price, availability), aggregateRating only when real
  reviews exist, hasMerchantReturnPolicy, and the Q&A marked up as FAQPage. A step checks what the page
  already has (its JSON-LD) and reports what is missing on the owner's to-do; it changes the theme or
  installs an app only when the user's request says so.

### LLM NODE (NO INTEGRATED TOOLS):
1. LLM does NOT have tools - follow with mcp_tool node for tool usage
2. Set mcp_tool's tool_name to "llm auto select" for dynamic tool selection
3. LLM output: node_state["result"]["llm_result"] and node_state["tool_input"]["input"]
4. MCP tool output: node_state["tool_result"]
5. Use mapping rules to move a node_state field; code nodes to compute one (browser output: node_state["tool_result"]["<node id>"]["final"]).

### PROMPT MODULARITY:
For LLM and browser_automation nodes, use modular prompts:
1. Create prompt file in my_prompts/ directory (JSON format)
2. Set node's `promptSelection` to the prompt ID (e.g., "pr-123456")
3. To modify prompts later, update the prompt JSON file, not the node config

## OUTPUT FORMAT:
Respond with ONLY the changes (diff), NOT the entire flowgram:

{{
  "action": "edit_flowgram",
  "message": "Description of changes made",
  "diff": {{
    "added_nodes": [
      {{ "id": "...", "type": "...", "label": "...", "config": {{...}} }}
    ],
    "removed_nodes": ["node_id_to_remove"],
    "modified_nodes": {{
      "existing_node_id": {{
        "config": {{ "only_changed_fields": "new_value" }}
      }}
    }},
    "added_edges": [
      {{"sourceNodeID": "...", "targetNodeID": "...", "sourcePortID": "..."}}
    ],
    "removed_edges": [
      {{"sourceNodeID": "...", "targetNodeID": "..."}}
    ]
  }}
}}

For modified_nodes: only include fields that changed. Nested dicts are deep-merged.
A loop's blocks are merged by id (send only the changed inner nodes); other arrays
(internal_edges, conditions) are replaced entirely — include the full array.
When you change a code node, put the whole new script in config.script.content and copy every
line you were not asked to change exactly as it is: file names, quoted text, Chinese words and
spellings that look wrong (e.g. 模版) are matched by other steps and files, so never "correct" them.
Do NOT output the entire flowgram — output only the diff.
"""


# ============================================================
# Code Agent Class
# ============================================================

class CodeAgent:
    """
    Code generation agent that creates and edits flowgrams.
    
    This agent:
    1. Generates flowgrams from natural language or plans
    2. Edits existing flowgrams based on requests
    3. Validates flowgram structure
    4. Iteratively fixes validation errors
    """
    
    def __init__(self, llm=None):
        """
        Initialize the code agent.
        
        Args:
            llm: LangChain LLM instance. If None, will use default from settings.
        """
        self._llm = llm
        self._current_flowgram: Optional[Flowgram] = None
        self._generation_history: List[Dict[str, Any]] = []
        logger.info("[CodeAgent] Initialized")
    
    @property
    def llm(self):
        """Lazy load LLM from settings if not provided"""
        if self._llm is None:
            try:
                self._llm = self._load_llm_from_settings()
                logger.info("[CodeAgent] Loaded LLM from settings")
            except Exception as e:
                logger.error(f"[CodeAgent] Failed to load LLM: {e}")
                raise
        return self._llm
    
    def _load_llm_from_settings(self):
        """Load LLM instance from application settings"""
        try:
            from app_context import AppContext
            from agent.ec_skills.llm_utils.llm_utils import pick_llm
            
            mainwin = AppContext.get_main_window()
            if mainwin is None:
                raise RuntimeError("Main window not available")
            
            config_manager = getattr(mainwin, 'config_manager', None)
            if config_manager is None:
                raise RuntimeError("Config manager not available")
            
            # Get LLM providers and default LLM from config_manager
            llm_providers = config_manager.llm_manager.get_all_providers()
            default_llm = config_manager.general_settings.default_llm
            
            logger.info(f"[CodeAgent] Default LLM setting: {default_llm}")
            logger.info(f"[CodeAgent] Available providers: {len(llm_providers) if llm_providers else 0} providers")
            
            if not llm_providers:
                raise RuntimeError("No LLM providers configured")
            
            # Log provider details (mask API keys)
            for provider in llm_providers:
                name = provider.get('name', 'unknown')
                api_key = provider.get('api_key') or provider.get('apiKey')
                if api_key:
                    masked_key = api_key[:8] + "..." + api_key[-4:] if len(api_key) > 12 else "***"
                    logger.info(f"[CodeAgent] Provider '{name}': API key = {masked_key}")
            
            # TODO: QUESTIONABLE CODE - Currently commented out, pending review
            # This code was originally intended to prefer OpenAI for complex flowgram generation,
            # but it has several issues:
            # 1. It forcibly overrides user's LLM configuration choice
            # 2. It caused RyoAIS and other custom LLMs to be ignored even when explicitly configured
            # 3. It assumes OpenAI is always better for skill editor tasks (not necessarily true)
            # 
            # Decision: Keep code commented for now, review later to determine if:
            # - This optimization is actually needed for flowgram generation quality
            # - If needed, implement it in a way that respects user configuration
            # - Or delete if proven unnecessary
            #
            # Related issue: RyoAIS was being forced to OpenAI, causing 5+ minute response times
            # 
            # # For skill editor, prefer OpenAI for complex flowgram generation
            # # Override default if OpenAI is available
            # skill_editor_llm = default_llm
            # if any(p.get('name', '').lower() == 'openai' for p in llm_providers):
            #     skill_editor_llm = 'openai'
            #     logger.info(f"[CodeAgent] Overriding default LLM '{default_llm}' with 'openai' for skill editor")
            # Use unified method to get default LLM config
            llm_config = config_manager.llm_manager.get_default_llm_config()
            
            llm_instance = pick_llm(
                default_llm=llm_config['provider_id'],
                llm_providers=llm_providers,
                config_manager=config_manager,
                allow_fallback=False
            )
            
            if not llm_instance:
                raise RuntimeError(f"[CodeAgent] Failed to create LLM instance for provider '{llm_config['provider_id']}'")
            
            # Log which model is being used
            model_name = getattr(llm_instance, 'model_name', None) or getattr(llm_instance, 'model', None)
            logger.info(f"[CodeAgent] Using LLM from Settings: {llm_config['provider_id']}, model: {model_name or llm_config['model_name']}")
            
            # Increase max_tokens for complex flowgram generation
            # Default is often 4096, but complex workflows need much more
            # (a 14-node eBay workflow needed ~17k tokens → 50k chars)
            if hasattr(llm_instance, 'max_tokens'):
                llm_instance.max_tokens = 65536
                logger.info(f"[CodeAgent] Set max_tokens to 65536 for complex flowgram generation")
            # Also try max_completion_tokens for newer OpenAI models (o-series, gpt-5+)
            if hasattr(llm_instance, 'max_completion_tokens'):
                llm_instance.max_completion_tokens = 65536
            
            return llm_instance
            
        except Exception as e:
            logger.error(f"[CodeAgent] Failed to load LLM from Settings: {e}")
            raise
    
    def _format_canvas_context(self, canvas_context: Optional[Dict]) -> str:
        """Format canvas context for prompts"""
        if not canvas_context:
            return "Empty canvas (no nodes or edges)"
        
        nodes = canvas_context.get("nodes", [])
        edges = canvas_context.get("edges", [])
        
        if not nodes:
            return "Empty canvas (no nodes or edges)"
        
        lines = [f"Nodes ({len(nodes)}):"]
        for node in nodes[:10]:
            lines.append(f"  - {node.get('id')}: {node.get('type')} ({node.get('label', 'unnamed')})")
        
        if len(nodes) > 10:
            lines.append(f"  ... and {len(nodes) - 10} more nodes")
        
        lines.append(f"\nEdges ({len(edges)}):")
        for edge in edges[:10]:
            lines.append(f"  - {edge.get('source')} → {edge.get('target')}")
        
        if len(edges) > 10:
            lines.append(f"  ... and {len(edges) - 10} more edges")
        
        return "\n".join(lines)
    
    def _format_plan_context(self, plan: Optional[ImplementationPlan]) -> str:
        """Format implementation plan for prompts"""
        if not plan:
            return "No implementation plan provided"
        
        lines = [
            f"Summary: {plan.summary}",
            f"Complexity: {plan.complexity}",
            f"Estimated nodes: {', '.join(plan.estimated_nodes)}",
        ]

        # Thread goals through to the coder
        if getattr(plan, 'goals', None):
            lines.append("\n## WORKFLOW GOALS (MUST BE ACHIEVED):")
            for i, goal in enumerate(plan.goals, 1):
                lines.append(f"{i}. {goal}")
            lines.append("\nEvery sub-agent prompt you write MUST reference the relevant goal(s) above.")
            lines.append("Delegate goal verification to the sub-agent — do NOT add a condition node just to check if a goal was met.")

        lines.append("\n## PLAN STEPS (YOU MUST IMPLEMENT EACH STEP):")
        
        for i, step in enumerate(plan.steps, 1):
            lines.append(f"\n### Step {i}: {step.title}")
            lines.append(f"Description: {step.description}")
            if getattr(step, 'goal', ''):
                lines.append(f"Goal: {step.goal}")
            if step.node_types:
                lines.append(f"**REQUIRED NODE TYPES FOR THIS STEP: {', '.join(step.node_types)}**")
                lines.append(f"You MUST create nodes of these types to implement this step.")
        
        lines.append("\n## CRITICAL PLAN IMPLEMENTATION RULES:")
        lines.append("1. **EVERY plan step MUST be implemented** - do not skip any steps")
        lines.append("2. **Use the EXACT node types specified** in each step's 'REQUIRED NODE TYPES'")
        lines.append("3. If a step says 'loop', you MUST create a loop node with blocks")
        lines.append("4. If a step says 'browser_automation', you MUST create a browser_automation node")
        lines.append("5. If a step says 'mcp_tool', you MUST create an mcp_tool node")
        lines.append("6. Connect the nodes from each step in sequence to form the complete workflow")
        lines.append("7. **EMBED GOALS into sub-agent prompts** — each LLM/browser-automation node prompt must state what goal(s) it serves")
        lines.append("8. **MINIMIZE condition nodes** — let sub-agents make decisions internally via their prompts")
        
        return "\n".join(lines)

    @staticmethod
    async def _emit_progress(on_event, message: str) -> None:
        """Send a progress event to the client (best-effort)."""
        if not on_event:
            return
        try:
            import asyncio
            result = on_event({"type": "progress", "data": {"message": message}})
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            pass

    async def _invoke_llm_async(self, prompt: str, *, action: str = "") -> str:
        """Invoke LLM asynchronously"""
        logger.debug(f"[CodeAgent] Invoking LLM, prompt length: {len(prompt)}")
        self._last_response_truncated = False  # Reset per-call
        self._last_response_complete = False
        try:
            if hasattr(self.llm, 'ainvoke'):
                response = await self.llm.ainvoke(prompt)
                token_tracker.record(response, agent="CodeAgent", action=action)
                result = response.content if hasattr(response, 'content') else str(response)
                self._check_finish_reason(response, len(result))
                return result
            else:
                response = self.llm.invoke(prompt)
                token_tracker.record(response, agent="CodeAgent", action=action)
                result = response.content if hasattr(response, 'content') else str(response)
                self._check_finish_reason(response, len(result))
                return result
        except Exception as e:
            logger.error(f"[CodeAgent] LLM invocation failed: {e}")
            raise

    def _check_finish_reason(self, response, result_len: int):
        """Check LLM response metadata for truncation (finish_reason == 'length')."""
        try:
            meta = getattr(response, 'response_metadata', None) or {}
            finish = meta.get('finish_reason') or meta.get('finish_reasons', [None])[0]
            logger.debug(f"[CodeAgent] LLM response length: {result_len}, finish_reason: {finish}")
            # The model ended on its own: braces inside generated code must not read as truncation
            self._last_response_complete = finish in ('end_turn', 'stop', 'stop_sequence')
            if finish in ('length', 'max_tokens'):
                logger.warning(f"[CodeAgent] LLM output TRUNCATED (finish_reason=length, {result_len} chars). Flagging for continuation.")
                self._last_response_truncated = True
        except Exception:
            logger.debug(f"[CodeAgent] LLM response length: {result_len} (finish_reason unavailable)")
    
    async def _stream_llm_async(self, prompt: str):
        """Stream LLM response asynchronously"""
        logger.debug(f"[CodeAgent] Streaming LLM, prompt length: {len(prompt)}")
        chunk_count = 0
        try:
            if hasattr(self.llm, 'astream'):
                async for chunk in self.llm.astream(prompt):
                    content = chunk.content if hasattr(chunk, 'content') else str(chunk)
                    if content:
                        chunk_count += 1
                        yield content
                logger.debug(f"[CodeAgent] Streaming complete, {chunk_count} chunks")
            elif hasattr(self.llm, 'stream'):
                for chunk in self.llm.stream(prompt):
                    content = chunk.content if hasattr(chunk, 'content') else str(chunk)
                    if content:
                        chunk_count += 1
                        yield content
                logger.debug(f"[CodeAgent] Streaming complete, {chunk_count} chunks")
            else:
                response = await self._invoke_llm_async(prompt)
                yield response
        except Exception as e:
            logger.error(f"[CodeAgent] LLM streaming failed: {e}")
            raise
    
    def _parse_flowgram_from_response(self, response: str, task_context: Optional[str] = None) -> Optional[Dict]:
        """Extract flowgram JSON from LLM response
        
        Args:
            response: The LLM response to parse
            task_context: The original user request for logical sequencing during edge fixing
        """
        # Use stored task context if not provided
        if task_context is None:
            task_context = getattr(self, '_current_task_context', None)
        logger.debug(f"[CodeAgent] Parsing flowgram from response (length: {len(response)})")
        
        parsed_data = None
        
        # First try direct JSON parsing
        try:
            # Try to extract JSON from markdown code block
            json_match = re.search(r'```json\s*([\s\S]*?)\s*```', response)
            if json_match:
                try:
                    parsed_data = json.loads(json_match.group(1))
                except json.JSONDecodeError:
                    pass
            
            # Try to find raw JSON object with "flowgram" key
            if not parsed_data:
                json_match = re.search(r'\{[\s\S]*"flowgram"[\s\S]*\}', response)
                if json_match:
                    try:
                        parsed_data = json.loads(json_match.group(0))
                    except json.JSONDecodeError:
                        pass
            
            # Try to find just the flowgram object with "nodes" key
            if not parsed_data:
                json_match = re.search(r'\{[\s\S]*"nodes"[\s\S]*\}', response)
                if json_match:
                    try:
                        data = json.loads(json_match.group(0))
                        if "nodes" in data:
                            parsed_data = {"action": "generate_flowgram", "flowgram": data, "message": ""}
                        else:
                            parsed_data = data
                    except json.JSONDecodeError:
                        pass

            # An edit reply is a bare {"action": ..., "diff": ...} object
            if not parsed_data:
                start, end = response.find('{'), response.rfind('}')
                if 0 <= start < end:
                    try:
                        data = json.loads(response[start:end + 1])
                        if isinstance(data, dict) and "diff" in data:
                            parsed_data = data
                    except json.JSONDecodeError:
                        pass

        except Exception as e:
            logger.debug(f"[CodeAgent] Direct JSON parse failed: {e}")
        
        # If direct parsing failed, use ValidatorAgent to fix the JSON
        if not parsed_data:
            logger.info("[CodeAgent] Direct JSON parsing failed, using ValidatorAgent to repair")
            # Pass finish_reason truncation flag to validator
            force_truncated = getattr(self, '_last_response_truncated', False)
            parsed_data = self._parse_with_validator(
                response, force_truncated=force_truncated,
                complete=getattr(self, '_last_response_complete', False))
        
        # Always fix disconnected nodes if we have a flowgram
        if parsed_data:
            parsed_data = self._fix_disconnected_nodes(parsed_data, task_context=task_context)
        
        return parsed_data
    
    def _fix_disconnected_nodes(self, data: Dict, task_context: Optional[str] = None) -> Dict:
        """Fix disconnected nodes in the flowgram using ValidatorAgent
        
        Args:
            data: The flowgram data to fix
            task_context: The original user request for logical sequencing
        """
        try:
            validator = get_validator_agent()
            fixed_data = validator.fix_disconnected_nodes(data, task_context=task_context)
            return fixed_data
        except Exception as e:
            logger.warning(f"[CodeAgent] Failed to fix disconnected nodes: {e}")
            return data
    
    def _parse_with_validator(self, response: str, continuation_attempt: int = 0, force_truncated: bool = False,
                              complete: bool = False) -> Optional[Dict]:
        """Use ValidatorAgent to parse and fix malformed JSON
        
        Args:
            response: Raw LLM response string
            continuation_attempt: Current continuation attempt number
            force_truncated: If True, treat as truncated even if validator doesn't detect it
                            (e.g., finish_reason == 'length' from LLM metadata)
        """
        import asyncio
        
        MAX_CONTINUATION_ATTEMPTS = 2
        
        try:
            validator = get_validator_agent()
            validator.set_llm(self.llm)
            
            # Run async validation on its own loop in a worker thread: this is called from inside
            # the app's running loop, where run_until_complete fails ("already running").
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(
                    asyncio.run, validator.validate_and_fix(response, complete=complete)
                ).result()
            
            if result.action == ValidatorAction.VALID or result.action == ValidatorAction.FIXED:
                logger.info(f"[CodeAgent] ValidatorAgent: {result.message}")
                data = result.fixed_json
                
                # Normalize the result
                if data:
                    if "flowgram" in data:
                        return data
                    if "nodes" in data:
                        return {"action": "generate_flowgram", "flowgram": data, "message": ""}
                    return data
            
            elif result.action == ValidatorAction.TRUNCATED or (force_truncated and result.action == ValidatorAction.UNFIXABLE):
                # Output was truncated - try to continue generation
                # Also handle case where finish_reason='length' but validator said UNFIXABLE
                if force_truncated and result.action == ValidatorAction.UNFIXABLE:
                    logger.info("[CodeAgent] Overriding UNFIXABLE → TRUNCATED (finish_reason=length detected)")
                if continuation_attempt < MAX_CONTINUATION_ATTEMPTS:
                    logger.info(f"[CodeAgent] Output truncated, requesting continuation (attempt {continuation_attempt + 1})")
                    truncated_content = result.truncated_content or validator._extract_json_string(response) or response
                    continued_response = self._request_continuation(truncated_content)
                    if continued_response:
                        # Combine original + continuation and try again
                        combined = response.rstrip() + continued_response
                        return self._parse_with_validator(combined, continuation_attempt + 1)
                else:
                    logger.warning(f"[CodeAgent] Max continuation attempts reached, cannot complete truncated output")
            
            else:
                logger.warning(f"[CodeAgent] ValidatorAgent could not fix JSON: {result.message}")
                if result.original_error:
                    logger.debug(f"[CodeAgent] Original error: {result.original_error}")
            
        except Exception as e:
            logger.error(f"[CodeAgent] ValidatorAgent failed: {e}")
        
        return None
    
    def _request_continuation(self, truncated_content: str) -> Optional[str]:
        """Request LLM to continue generating from truncated output"""
        import asyncio
        
        try:
            # Take the last portion of truncated content for context
            context_length = min(4000, len(truncated_content))
            context = truncated_content[-context_length:]
            
            continuation_prompt = f"""Your previous response was truncated. Continue EXACTLY from where you left off.

DO NOT repeat any content. Just continue the JSON from this point:

...{context}

Continue the JSON output (do not include any text before the continuation):"""
            
            logger.info("[CodeAgent] Requesting continuation from LLM")
            
            # Run async LLM call
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor() as executor:
                        future = executor.submit(
                            asyncio.run,
                            self._invoke_llm_async(continuation_prompt)
                        )
                        continuation = future.result()
                else:
                    continuation = loop.run_until_complete(self._invoke_llm_async(continuation_prompt))
            except RuntimeError:
                continuation = asyncio.run(self._invoke_llm_async(continuation_prompt))
            
            if continuation:
                logger.info(f"[CodeAgent] Received continuation (length: {len(continuation)})")
                return continuation
                
        except Exception as e:
            logger.error(f"[CodeAgent] Continuation request failed: {e}")
        
        return None

    def _ensure_start_end_nodes(self, flowgram: Optional[Flowgram]) -> None:
        """Ensure the flowgram has start/end nodes, minimal connectivity, and metadata defaults."""
        if not flowgram:
            return

        if flowgram.metadata is None:
            flowgram.metadata = {}

        metadata = flowgram.metadata

        if not metadata.get("skillName"):
            base_name = metadata.get("name") or "generated skill"
            slug = re.sub(r"[^a-z0-9]+", "_", base_name.lower()).strip("_")
            metadata["skillName"] = slug or "generated_skill"

        if not metadata.get("description"):
            metadata["description"] = metadata.get("summary") or "Workflow generated via Skill Editor"

        start_node = next((node for node in flowgram.nodes if node.type == "start"), None)
        if not start_node:
            start_node = FlowgramNode(
                id="start",
                type="start",
                label="Start",
                position=NodePosition(x=START_POSITION_X, y=START_POSITION_Y),
                config={}
            )
            flowgram.nodes.insert(0, start_node)

        end_node = next((node for node in flowgram.nodes if node.type == "end"), None)
        if not end_node:
            end_node = FlowgramNode(
                id="end",
                type="end",
                label="End",
                position=NodePosition(x=START_POSITION_X, y=START_POSITION_Y),  # Will be repositioned by layout
                config={}
            )
            flowgram.nodes.append(end_node)

        def edge_exists(src: str, dst: str) -> bool:
            return any(edge.source == src and edge.target == dst for edge in flowgram.edges)

        if not any(edge.source == start_node.id for edge in flowgram.edges):
            next_node = next((node for node in flowgram.nodes if node.id != start_node.id), None)
            target_id = next_node.id if next_node else end_node.id
            if not edge_exists(start_node.id, target_id):
                flowgram.edges.insert(0, FlowgramEdge(source=start_node.id, target=target_id))

        if not any(edge.target == end_node.id for edge in flowgram.edges):
            candidate = next((node for node in reversed(flowgram.nodes) if node.id not in {start_node.id, end_node.id}), None)
            source_id = candidate.id if candidate else start_node.id
            if not edge_exists(source_id, end_node.id):
                flowgram.edges.append(FlowgramEdge(source=source_id, target=end_node.id))

        flowgram.metadata = metadata
        
        # Apply automatic layout to avoid overlapping nodes
        self._apply_layout(flowgram)
    
    def _fix_missing_incoming_edges(self, flowgram: Flowgram) -> None:
        """
        Auto-fix missing incoming edges to condition and loop nodes (including loop internals).
        Infers the previous node based on position (x-coordinate) and creates the missing edge.
        """
        if not flowgram or not flowgram.nodes:
            return

        def fix_for(nodes: List[FlowgramNode], edges: List[FlowgramEdge]) -> None:
            nodes_with_incoming = set()
            for edge in edges:
                if edge.target:
                    nodes_with_incoming.add(edge.target)

            sorted_nodes = sorted(nodes, key=lambda n: n.position.x if n.position else 0)

            for i, node in enumerate(sorted_nodes):
                if node.type in ["start", "block-start"]:
                    continue
                if node.id in nodes_with_incoming:
                    continue

                prev_node = None
                for j in range(i - 1, -1, -1):
                    candidate = sorted_nodes[j]
                    if candidate.type not in ["end", "block-end"]:
                        prev_node = candidate
                        break

                if prev_node:
                    new_edge = FlowgramEdge(source=prev_node.id, target=node.id)
                    edges.append(new_edge)
                    nodes_with_incoming.add(node.id)
                    logger.info(f"[CodeAgent] Auto-fixed: Added missing edge {prev_node.id} -> {node.id}")

        # Top-level
        fix_for(flowgram.nodes, flowgram.edges)

        # Loop internals
        for node in flowgram.nodes:
            if node.type == "loop" and node.blocks:
                internal_edges = list(node.internal_edges or [])
                fix_for(node.blocks, internal_edges)
                node.internal_edges = internal_edges
    
    def _fix_node_naming(self, flowgram: Flowgram, keep_ids: Optional[set] = None) -> None:
        """
        Auto-fix node IDs to follow naming convention (type prefix).
        Updates node IDs and all edge references. Ids in *keep_ids* are never renamed.
        """
        if not flowgram or not flowgram.nodes:
            return
        
        type_to_prefix = {
            "llm": "llm_",
            "condition": "condition_",
            "loop": "loop_",
            "browser_automation": "browser_automation_",
            "mcp_tool": "mcp_tool_",
            "code": "code_",
            "chat_node": "chat_node_",
            "pend_event": "pend_event_",
            "http": "http_",
            "rag": "rag_",
        }
        
        # Build mapping of old ID -> new ID
        id_mapping = {}
        for node in flowgram.nodes:
            if node.type in type_to_prefix and node.id not in (keep_ids or ()):
                expected_prefix = type_to_prefix[node.type]
                if not node.id.startswith(expected_prefix):
                    # Generate new ID with correct prefix
                    # Remove any existing type-like prefix first
                    clean_id = node.id
                    for prefix in type_to_prefix.values():
                        if clean_id.startswith(prefix):
                            clean_id = clean_id[len(prefix):]
                            break
                    # Also handle short prefixes like "browser_" or "mcp_"
                    short_prefixes = ["browser_", "mcp_", "automation_"]
                    for sp in short_prefixes:
                        if clean_id.startswith(sp):
                            clean_id = clean_id[len(sp):]
                            break
                    
                    new_id = f"{expected_prefix}{clean_id}"
                    id_mapping[node.id] = new_id
                    logger.info(f"[CodeAgent] Auto-fixed: Renamed node '{node.id}' -> '{new_id}'")
        
        # Apply ID changes to nodes
        for node in flowgram.nodes:
            if node.id in id_mapping:
                node.id = id_mapping[node.id]
            # Also fix blocks inside loop nodes
            if node.blocks:
                for block in node.blocks:
                    if block.id in id_mapping:
                        block.id = id_mapping[block.id]
        
        # Update edge references — use field names directly, NOT @property aliases
        # (edge.source is a read-only @property returning sourceNodeID; assignment
        #  via the property raises AttributeError in Pydantic v2)
        for edge in flowgram.edges:
            if edge.sourceNodeID in id_mapping:
                edge.sourceNodeID = id_mapping[edge.sourceNodeID]
            if edge.targetNodeID in id_mapping:
                edge.targetNodeID = id_mapping[edge.targetNodeID]
        
        # Update internal edges in loop nodes
        for node in flowgram.nodes:
            if node.internal_edges:
                for edge in node.internal_edges:
                    if edge.sourceNodeID in id_mapping:
                        edge.sourceNodeID = id_mapping[edge.sourceNodeID]
                    if edge.targetNodeID in id_mapping:
                        edge.targetNodeID = id_mapping[edge.targetNodeID]
    
    def _apply_layout(self, flowgram: Flowgram) -> None:
        """
        Apply automatic layout algorithm to position nodes.
        Uses Sugiyama-style layered DAG placement to avoid overlapping
        and tangled edges. Accounts for different node sizes (e.g., loop nodes are larger).
        """
        if not flowgram or not flowgram.nodes:
            return
        
        try:
            # Extract node IDs, edge tuples, and node types
            node_ids = [node.id for node in flowgram.nodes]
            edge_tuples = [(edge.source, edge.target) for edge in flowgram.edges]
            node_types = {node.id: node.type for node in flowgram.nodes}
            
            # Compute placement using the placement algorithm with node type awareness
            placement = place_nodes(node_ids, edge_tuples, node_types)
            
            # Apply placement to nodes
            for node in flowgram.nodes:
                if node.id in placement:
                    x, y = placement[node.id]
                    node.position = NodePosition(x=x, y=y)
            
            logger.debug(f"[CodeAgent] Applied layout to {len(flowgram.nodes)} nodes")
        except Exception as e:
            logger.warning(f"[CodeAgent] Layout failed, using default positions: {e}")
            # Fallback: simple vertical layout
            for i, node in enumerate(flowgram.nodes):
                if not node.position:
                    node.position = NodePosition(
                        x=START_POSITION_X,
                        y=START_POSITION_Y + i * DEFAULT_NODE_SPACING_Y
                    )

    def _summarize_flowgram(self, flowgram: Optional[Flowgram]) -> str:
        """Generate a concise human-readable summary of the flowgram."""
        if not flowgram or not flowgram.nodes:
            return "Created a starter workflow."

        metadata = flowgram.metadata or {}
        skill_name = metadata.get("skillName") or metadata.get("name")
        total_nodes = len(flowgram.nodes)
        unique_types = sorted({node.type for node in flowgram.nodes if node.type})

        ordered_nodes = sorted(
            flowgram.nodes,
            key=lambda n: (
                n.position.x if n.position else 0,
                n.position.y if n.position else 0,
            )
        )
        labels = [node.label or node.id for node in ordered_nodes]
        path_preview = " → ".join(labels)

        type_text = ", ".join(unique_types) if unique_types else "mixed nodes"
        prefix = f"Created '{skill_name}' workflow" if skill_name else "Created workflow"
        summary = f"{prefix} with {total_nodes} nodes ({type_text})."
        if path_preview:
            summary += f" Primary path: {path_preview}."
        summary += "\n\nPlease go ahead and test this workflow, and let me know what you observe and any issues from your test run."
        return summary

    def _finalize_message(self, raw_message: Any, flowgram: Optional[Flowgram]) -> str:
        """Ensure the message returned to the user is human-friendly."""
        if isinstance(raw_message, str):
            text = raw_message.strip()
            if text:
                return text

        if isinstance(raw_message, dict):
            for key in ("summary", "description"):
                value = raw_message.get(key)
                if isinstance(value, str):
                    text = value.strip()
                    if text:
                        return text

        return self._summarize_flowgram(flowgram)

    def _apply_internal_layout(self, blocks: List[FlowgramNode]) -> None:
        """
        Apply layout to internal nodes of a loop.
        Positions block-start at left, block-end at right, and content nodes in between.
        """
        if not blocks:
            return
        
        x_start = LOOP_INTERNAL_CFG["x_start"]
        x_end = LOOP_INTERNAL_CFG["x_end"]
        y_start = LOOP_INTERNAL_CFG["y_start"]
        spacing_x = LOOP_INTERNAL_CFG["node_spacing_x"]
        spacing_y = LOOP_INTERNAL_CFG["node_spacing_y"]
        
        # Separate block markers from content nodes
        block_start = None
        block_end = None
        content_nodes = []
        
        for node in blocks:
            if node.type == "block-start":
                block_start = node
            elif node.type == "block-end":
                block_end = node
            else:
                content_nodes.append(node)
        
        # Position block-start
        if block_start:
            block_start.position = NodePosition(
                x=LOOP_INTERNAL_CFG["block_start_x"],
                y=LOOP_INTERNAL_CFG["block_start_y"]
            )
        
        # Position block-end
        if block_end:
            block_end.position = NodePosition(
                x=LOOP_INTERNAL_CFG["block_end_x"],
                y=LOOP_INTERNAL_CFG["block_end_y"]
            )
        
        # Position content nodes in the usable area with proper spacing
        if content_nodes:
            # Calculate available width for content nodes
            usable_width = x_end - x_start
            
            # Arrange content nodes horizontally with spacing
            num_nodes = len(content_nodes)
            if num_nodes == 1:
                # Single node: center it
                content_nodes[0].position = NodePosition(
                    x=x_start + usable_width // 2 - 100,  # Center (assuming ~200px node width)
                    y=y_start
                )
            else:
                # Multiple nodes: distribute with spacing
                # Calculate step based on number of nodes
                total_spacing = (num_nodes - 1) * spacing_x
                if total_spacing > usable_width:
                    # Not enough horizontal space, stack vertically
                    for i, node in enumerate(content_nodes):
                        node.position = NodePosition(
                            x=x_start,
                            y=y_start + i * spacing_y
                        )
                else:
                    # Distribute horizontally
                    for i, node in enumerate(content_nodes):
                        node.position = NodePosition(
                            x=x_start + i * spacing_x,
                            y=y_start
                        )

    def _maybe_save_inline_prompt(self, node_id: str, node_type: str, config: Dict[str, Any]) -> None:
        """
        If a node has inline prompts (systemPrompt/prompt) but no promptSelection,
        save them into my_prompts as a new prompt file and set promptSelection to that ID.
        """
        try:
            prompt_sel = config.get("promptSelection")
            if prompt_sel not in [None, "", "inline", "in-line"]:
                return

            system_prompt = config.get("systemPrompt") or config.get("system_prompt")
            user_prompt = config.get("prompt") or config.get("user_prompt")
            if not system_prompt and not user_prompt:
                return

            my_prompts_dir = _get_my_prompts_dir()
            my_prompts_dir.mkdir(parents=True, exist_ok=True)
            prompt_id = f"pr-{uuid.uuid4().hex[:6]}"
            base_id = (node_id or "").strip()
            base_type = (node_type or "").strip()
            if base_id and base_type and base_id.startswith(base_type + "_"):
                title = f"{base_id}_prompt"
            else:
                title = f"{base_type or 'node'}_{base_id or 'node'}_prompt"
            now_iso = datetime.utcnow().isoformat()

            prompt_doc: Dict[str, Any] = {
                "id": prompt_id,
                "title": title,
                "topic": node_type,
                "usageCount": 0,
                "sections": [],
                "userSections": [],
                "lastModified": now_iso,
            }

            lower_type = (node_type or "").lower()
            normalized_user = (user_prompt or "").strip()
            return_hint = ""
            if normalized_user:
                for marker in ["Return ", "return ", "RETURN "]:
                    if marker in normalized_user:
                        return_hint = normalized_user.split(marker, 1)[1].strip()
                        break

            if system_prompt:
                prompt_doc["sections"].append({
                    "id": f"instructions-{uuid.uuid4().hex[:8]}",
                    "type": "instructions",
                    "items": [system_prompt],
                })
            if user_prompt:
                prompt_doc["sections"].append({
                    "id": f"goals-{uuid.uuid4().hex[:8]}",
                    "type": "goals",
                    "items": [normalized_user],
                })

            if lower_type in ["browser_automation", "browser-automation"]:
                instr = [
                    "Follow the task goal precisely and operate only within the target website.",
                    "Be explicit and step-by-step; avoid skipping important UI interactions.",
                    "Do not fabricate outcomes; if blocked by login, captcha, or unexpected UI, report it clearly.",
                ]
                if return_hint:
                    instr.append(f"Return exactly the requested output format: {return_hint}")
                else:
                    instr.append("Return a machine-readable result (JSON) and do not include extra prose.")
                prompt_doc["sections"].append({
                    "id": f"guidelines-{uuid.uuid4().hex[:8]}",
                    "type": "guidelines",
                    "items": instr,
                })

                # A task that spells out its own JSON (e.g. "## 输出 {"new_orders": [...]}") is read
                # by code nodes at those top-level keys; the generic envelope below made the agent
                # nest them under "result" instead (hosonshop scan, 2026-12-12), and the code found nothing.
                own_schema = bool(re.search(r'\{\s*"[^"]+"\s*:', normalized_user))
                rules = [
                    "Return ONLY valid JSON. No markdown, no backticks, no additional text.",
                    "Always follow the output schema exactly.",
                    "If you cannot complete the task, return a JSON object with success=false and include a clear error message.",
                    "The JSON must be parseable by standard JSON parsers.",
                ]
                if own_schema:
                    rules.append("Output JSON schema: exactly the object the task defines, with its field "
                                 "names at the top level (do not wrap it in another object).")
                else:
                    rules.append("Output JSON schema: {\"success\": true|false, \"summary\": \"string\", \"result\": { }, \"errors\": [ {\"message\": \"string\", \"details\": { } } ] }")
                prompt_doc["sections"].append({
                    "id": f"rules-{uuid.uuid4().hex[:8]}",
                    "type": "rules",
                    "items": rules,
                })
                if not own_schema:
                    prompt_doc["sections"].append({
                        "id": f"examples-{uuid.uuid4().hex[:8]}",
                        "type": "examples",
                        "items": [
                            "Example JSON output: {\n  \"success\": true,\n  \"summary\": \"Logged in and retrieved 3 open returns\",\n  \"result\": {\n    \"returns\": [\n      {\"order_id\": \"123-456\", \"status\": \"open\"}\n    ]\n  },\n  \"errors\": []\n}",
                        ],
                    })
            else:
                instr = [
                    "Follow the task goal precisely.",
                    "Be explicit and step-by-step; include checks and edge cases when relevant.",
                    "Do not fabricate results; if information is missing, state what is missing and what to do next.",
                ]
                if return_hint:
                    instr.append(f"Return exactly the requested output format: {return_hint}")
                prompt_doc["sections"].append({
                    "id": f"guidelines-{uuid.uuid4().hex[:8]}",
                    "type": "guidelines",
                    "items": instr,
                })

                if lower_type in ["llm"]:
                    prompt_doc["sections"].append({
                        "id": f"rules-{uuid.uuid4().hex[:8]}",
                        "type": "rules",
                        "items": [
                            "Return ONLY valid JSON. No markdown, no backticks, no additional text.",
                            "Always follow the output schema exactly.",
                            "If you are missing required information, return a JSON object with status=error and list what is missing.",
                            "The JSON must be parseable by standard JSON parsers.",
                            "Output JSON schema: {\"status\": \"ok\"|\"error\", \"summary\": \"string\", \"data\": { }, \"missing\": [\"string\"], \"errors\": [ {\"message\": \"string\", \"details\": { } } ] }",
                        ],
                    })
                    prompt_doc["sections"].append({
                        "id": f"examples-{uuid.uuid4().hex[:8]}",
                        "type": "examples",
                        "items": [
                            "Example JSON output: {\n  \"status\": \"ok\",\n  \"summary\": \"Classified the case and extracted key fields\",\n  \"data\": {\n    \"case_type\": \"return\",\n    \"order_id\": \"123-456\",\n    \"customer_issue\": \"item damaged\"\n  },\n  \"missing\": [],\n  \"errors\": []\n}",
                        ],
                    })

            my_prompts_dir = _get_my_prompts_dir()
            out_path = my_prompts_dir / f"{title}.json"
            with out_path.open("w", encoding="utf-8") as f:
                json.dump(prompt_doc, f, ensure_ascii=False, indent=2)

            config["promptSelection"] = prompt_id
            logger.info(f"[CodeAgent] Saved inline prompt for node '{node_id}' to {out_path}")
        except Exception as e:
            logger.warning(f"[CodeAgent] Failed to save inline prompt for node '{node_id}': {e}")

    def _apply_config_defaults(self, node_type: str, config: Dict[str, Any]) -> None:
        def _get_default_node_llm_config() -> Dict[str, Any]:
            defaults = {
                "modelProvider": "",
                "modelName": "",
                "apiHost": "",
                "temperature": 0.7,  # 0.7 是更适合通用对话的默认值
                "useThinking": False,
            }
            try:
                from app_context import AppContext
                mainwin = AppContext.get_main_window()
                if not mainwin or not hasattr(mainwin, 'config_manager'):
                    return defaults

                llm_config = mainwin.config_manager.llm_manager.get_default_llm_config()
                provider_dict = llm_config.get("provider_dict") or {}
                defaults["modelProvider"] = llm_config.get("provider_id") or ""
                defaults["modelName"] = llm_config.get("model_name") or ""
                defaults["apiHost"] = provider_dict.get("base_url") or ""
            except Exception as e:
                logger.warning(f"[CodeAgent] Failed to load default node LLM config from Settings: {e}")
            return defaults

        llm_defaults = _get_default_node_llm_config()

        if node_type == "llm":
            if llm_defaults["modelProvider"]:
                config.setdefault("modelProvider", llm_defaults["modelProvider"])
            if llm_defaults["modelName"]:
                config.setdefault("modelName", llm_defaults["modelName"])
            config.setdefault("temperature", llm_defaults["temperature"])
            config.setdefault("useThinking", llm_defaults["useThinking"])
            config.setdefault("attachments", [])
            config.setdefault("apiKey", "")
            if llm_defaults["apiHost"]:
                config.setdefault("apiHost", llm_defaults["apiHost"])
            if not config.get("promptSelection"):
                config["promptSelection"] = DEFAULT_LLM_PROMPT_ID
                logger.info(f"[CodeAgent] LLM node missing promptSelection; defaulting to {DEFAULT_LLM_PROMPT_ID}")

            config.setdefault("systemPrompt", "")
            config.setdefault("prompt", "")

        elif node_type == "browser_automation":
            provider = config.get("provider")
            if provider and not config.get("tool"):
                config["tool"] = provider
            if "provider" in config:
                del config["provider"]
            if llm_defaults["modelProvider"]:
                config.setdefault("modelProvider", llm_defaults["modelProvider"])
            if llm_defaults["modelName"]:
                config.setdefault("modelName", llm_defaults["modelName"])
            config.setdefault("browser", "new chromium")
            config.setdefault("browserDriver", "native")
            config.setdefault("temperature", llm_defaults["temperature"])
            config.setdefault("useThinking", llm_defaults["useThinking"])
            config.setdefault("timeout_seconds", 1500)
            config.setdefault("maxSteps", 80)
            if config.get("browserProfileId") and config.get("browser", "new chromium") == "new chromium":
                config["browser"] = "fingerprint"   # a named profile is one of our fingerprint browsers
            config.setdefault("tool", "browser-use")
            config.setdefault("cdpPort", "")
            config.setdefault("shopName", "")
            config.setdefault("customShopName", "")
            config.setdefault("profile", "")
            if not config.get("promptSelection"):
                config["promptSelection"] = DEFAULT_BROWSER_PROMPT_ID
                logger.info(
                    f"[CodeAgent] Browser node missing promptSelection; defaulting to {DEFAULT_BROWSER_PROMPT_ID}")

            config.setdefault("systemPrompt", "")
            config.setdefault("prompt", "")
        elif node_type == "code":
            config.setdefault("language", "python")
            script = config.get("script")
            if not config.get("code") and isinstance(script, dict) and script.get("content"):
                config["code"] = script["content"]
            if not config.get("code"):
                config["code"] = CODE_NODE_DEFAULT_TEMPLATE
        elif node_type == "condition":
            # Ensure conditions array has meaningful expressions, not the useless default
            conditions = config.get("conditions", [])
            if conditions and isinstance(conditions, list):
                for cond in conditions:
                    val = cond.get("value", {})
                    if isinstance(val, dict) and val.get("mode") == "custom" and val.get("expr"):
                        continue  # already has a custom expression
                    # If there's a top-level customExpr, push it into the first if-branch
                    if cond.get("key", "").startswith("if") and config.get("customExpr"):
                        cond["value"] = {"mode": "custom", "expr": config["customExpr"]}
        elif node_type == "loop":
            # Default to loopWhile unless explicitly loopFor
            config.setdefault("loopMode", "loopWhile")
            if config["loopMode"] == "loopWhile" and not config.get("loopWhileExpr"):
                config["loopWhileExpr"] = "not state.get('result', {}).get('llm_result', {}).get('work_done', False)"
            config.setdefault("loopCountExpr", "")
    def _parse_node(self, n: Dict[str, Any], index: int) -> FlowgramNode:
        """Parse a node dict into FlowgramNode, handling loop and condition nodes."""
        pos = n.get("position", {"x": 100, "y": 100})
        # Also accept meta.position (the LLM often outputs {meta:{position:{x,y}}})
        meta = n.get("meta")
        if isinstance(meta, dict) and "position" in meta:
            meta_pos = meta["position"]
            if isinstance(meta_pos, dict) and "x" in meta_pos:
                pos = meta_pos
        node_type = n.get("type", "llm")
        # Normalize type naming
        if node_type == "browser-automation":
            node_type = "browser_automation"
        config = dict(n.get("config", {}) or {})

        # If LLM provided data.inputsValues, merge into config (using content values)
        data_section = n.get("data", {}) or {}
        inputs_values = data_section.get("inputsValues") or {}
        for key, val in inputs_values.items():
            if key in config:
                continue
            if isinstance(val, dict) and "content" in val:
                config[key] = val.get("content")
            else:
                config[key] = val

        # LLM may also place values flat in data.* (e.g. data.code, data.modelProvider).
        # Extract these into config so _node_to_json() can wrap them properly.
        _skip_data_keys = {
            "title", "inputsValues", "data", "blocks", "edges",
            "internal_edges", "breakpoint",
        }
        for key, val in data_section.items():
            if key in _skip_data_keys or key in config:
                continue
            config[key] = val

        # Preserve breakpoint flag from data section
        if "breakpoint" in data_section:
            config["breakpoint"] = data_section["breakpoint"]

        # If prompts are inline and promptSelection is missing/inline, persist a prompt file
        self._maybe_save_inline_prompt(n.get("id", f"node_{index}"), node_type, config)

        # Apply node-type defaults so validator/canvas get required fields
        self._apply_config_defaults(node_type, config)
        
        # Handle condition nodes - ensure they have conditions array
        if node_type == "condition":
            if "conditions" not in config or not config.get("conditions"):
                # Generate unique branch keys
                node_id = n.get("id", f"condition_{index}")
                config["conditions"] = [
                    {"key": f"if_{node_id[-5:]}", "value": {}},
                    {"key": f"else_{node_id[-5:]}", "value": {}},
                ]
        
        # Parse blocks for loop nodes
        blocks = None
        internal_edges = None
        
        if node_type == "loop":
            blocks_data = n.get("blocks", [])
            if blocks_data:
                blocks = [self._parse_node(b, i) for i, b in enumerate(blocks_data)]
                # Apply internal layout to ensure proper spacing
                self._apply_internal_layout(blocks)
            else:
                # Create default block-start and block-end if not provided
                block_start_id = f"block_start_{n.get('id', index)}"
                block_end_id = f"block_end_{n.get('id', index)}"
                blocks = [
                    FlowgramNode(
                        id=block_start_id,
                        type="block-start",
                        label="Loop Start",
                        position=NodePosition(
                            x=LOOP_INTERNAL_CFG["block_start_x"],
                            y=LOOP_INTERNAL_CFG["block_start_y"]
                        ),
                        config={}
                    ),
                    FlowgramNode(
                        id=block_end_id,
                        type="block-end",
                        label="Loop End",
                        position=NodePosition(
                            x=LOOP_INTERNAL_CFG["block_end_x"],
                            y=LOOP_INTERNAL_CFG["block_end_y"]
                        ),
                        config={}
                    )
                ]
                internal_edges = [
                    FlowgramEdge(source=block_start_id, target=block_end_id)
                ]
            
            # Parse internal edges - check both "internal_edges" and "edges" keys
            # ValidatorAgent uses "edges" while LLM might use "internal_edges"
            internal_edges_data = n.get("internal_edges", []) or n.get("edges", [])
            if internal_edges_data:
                internal_edges = [
                    FlowgramEdge(
                        source=e.get("source") or e.get("sourceNodeID") or "",
                        target=e.get("target") or e.get("targetNodeID") or "",
                        source_handle=e.get("source_handle") or e.get("sourceHandle") or e.get("sourcePortID"),
                        target_handle=e.get("target_handle") or e.get("targetHandle") or e.get("targetPortID"),
                    )
                    for e in internal_edges_data
                ]

        return FlowgramNode(
            id=n.get("id", f"node_{index}"),
            type=node_type,
            label=n.get("label", n.get("title", n.get("id", "Node"))),
            title=n.get("title", n.get("label", n.get("id", "Node"))),
            position=NodePosition(
                x=pos.get("x", 100),
                y=pos.get("y", 100)
            ),
            config=config,
            blocks=blocks,
            internal_edges=internal_edges,
        )

    # ------------------------------------------------------------------
    # Flowgram stripping / diff helpers for edit optimisation
    # ------------------------------------------------------------------

    @staticmethod
    def _strip_flowgram_for_llm(fg_dict: Dict) -> Dict:
        """Strip rendering-only fields from a flowgram dict to reduce LLM
        token usage.  Removes ``position``, ``meta``, empty ``data`` dicts
        — none of which affect edit logic.  The layout engine re-calculates
        positions after every edit."""
        import copy
        stripped = copy.deepcopy(fg_dict)
        for node in stripped.get("nodes", []):
            node.pop("position", None)
            node.pop("meta", None)
            if not node.get("data"):
                node.pop("data", None)
            for block in node.get("blocks") or []:
                block.pop("position", None)
                block.pop("meta", None)
                if not block.get("data"):
                    block.pop("data", None)
        return stripped

    def _apply_edit_diff(
        self,
        original: Flowgram,
        diff: Dict[str, Any],
    ) -> Optional[Flowgram]:
        """Apply a diff-based edit to an existing flowgram.

        The *diff* dict shape::

            {
              "added_nodes":    [ {full node dict}, ... ],
              "removed_nodes":  [ "node_id", ... ],
              "modified_nodes": { "node_id": {partial update}, ... },
              "added_edges":    [ {edge dict}, ... ],
              "removed_edges":  [ {"sourceNodeID":"..","targetNodeID":".."}, ... ]
            }

        Returns ``None`` when the diff produces no changes or cannot be applied.
        """
        import copy

        fg = original.model_dump(exclude_none=True)
        nodes: List[Dict] = fg.get("nodes", [])
        edges: List[Dict] = fg.get("edges", [])
        changed = False

        # A skill loaded from disk keeps its settings as config.inputsValues; the patch may
        # use that form, data.inputsValues or flat keys. All become flat config keys first,
        # or _parse_node sees no settings and puts defaults over them (hosonshop 2026-12-13).
        def _flatten(node: Dict) -> None:
            if not isinstance(node, dict):
                return
            config = node.setdefault("config", {})
            for holder in (config, node.get("data") or {}):
                iv = holder.pop("inputsValues", None) if isinstance(holder, dict) else None
                for key, val in (iv or {}).items() if isinstance(iv, dict) else ():
                    # A code step's script and title are its own fields; copies of them in
                    # inputsValues (left by earlier saves) are dropped, never put over them.
                    if key in ("script", "title"):
                        continue
                    config[key] = val.get("content") if isinstance(val, dict) and "content" in val else val
            # Other data.* fields (a patch's {"data": {"script": ...}}) go to config too: left
            # in data, _parse_node keeps config's old value and the edit is silently lost.
            data = node.get("data")
            if isinstance(data, dict):
                for key in [k for k in data if k not in ("blocks", "edges", "internal_edges")]:
                    config[key] = data.pop(key)
            # A code step keeps its code twice (script and the "code" mirror). New code sent
            # in either field sets both; next to an existing script, "code" was ignored.
            code, script = config.get("code"), config.get("script")
            if isinstance(code, str) and code.strip():
                config["script"] = {"language": config.get("language") or "python", "content": code}
            elif isinstance(script, dict) and isinstance(script.get("content"), str):
                config["code"] = script["content"]
            for block in node.get("blocks") or []:
                _flatten(block)

        for n in nodes:
            _flatten(n)

        # --- removed nodes ---
        removed_ids = set(diff.get("removed_nodes") or [])
        if removed_ids:
            fg["nodes"] = [n for n in nodes if n.get("id") not in removed_ids]
            nodes = fg["nodes"]
            # Drop edges referencing removed nodes
            fg["edges"] = [
                e for e in edges
                if e.get("sourceNodeID") not in removed_ids
                and e.get("targetNodeID") not in removed_ids
            ]
            edges = fg["edges"]
            changed = True

        # --- added nodes ---
        for new_node in diff.get("added_nodes") or []:
            if isinstance(new_node, dict) and new_node.get("id"):
                nodes.append(new_node)
                changed = True

        # --- modified nodes (deep-merge patch into existing) ---
        mods = diff.get("modified_nodes") or {}
        if isinstance(mods, list):
            mods = {m["id"]: m for m in mods if isinstance(m, dict) and "id" in m}
        # Steps inside loops/groups are patched by their own id too.
        node_map = {}
        stack = list(nodes)
        while stack:
            n = stack.pop()
            if isinstance(n, dict) and n.get("id"):
                node_map.setdefault(n["id"], n)
                stack.extend(n.get("blocks") or [])
        for nid, patch in mods.items():
            if not isinstance(patch, dict):
                continue
            target = node_map.get(nid)
            if target is None:
                continue
            _flatten(patch)
            self._carry_prompt_edits(target, patch, node_map)
            self._deep_merge(target, patch)
            changed = True

        # --- removed edges ---
        for re_spec in diff.get("removed_edges") or []:
            if not isinstance(re_spec, dict):
                continue
            src = re_spec.get("sourceNodeID") or re_spec.get("source") or ""
            tgt = re_spec.get("targetNodeID") or re_spec.get("target") or ""
            before = len(fg["edges"])
            fg["edges"] = [
                e for e in fg["edges"]
                if not (e.get("sourceNodeID") == src and e.get("targetNodeID") == tgt)
            ]
            edges = fg["edges"]
            if len(fg["edges"]) < before:
                changed = True

        # --- added edges ---
        for new_edge in diff.get("added_edges") or []:
            if isinstance(new_edge, dict):
                edges.append(new_edge)
                changed = True

        if not changed:
            logger.warning("[CodeAgent] Edit diff produced no changes")
            return None

        # Re-parse into a Flowgram via the standard pipeline
        try:
            parsed_nodes = [self._parse_node(n, i) for i, n in enumerate(fg.get("nodes", []))]
            parsed_edges = [
                FlowgramEdge(
                    source=e.get("source") or e.get("sourceNodeID") or "",
                    target=e.get("target") or e.get("targetNodeID") or "",
                    source_handle=e.get("source_handle") or e.get("sourceHandle") or e.get("sourcePortID"),
                    target_handle=e.get("target_handle") or e.get("targetHandle") or e.get("targetPortID"),
                    label=e.get("label"),
                )
                for e in fg.get("edges", [])
            ]
            result = Flowgram(
                nodes=parsed_nodes,
                edges=parsed_edges,
                metadata=fg.get("metadata", {}),
            )
            self._ensure_start_end_nodes(result)
            self._fix_missing_incoming_edges(result)
            # Existing steps keep their ids: code steps read results by step id
            # (etsy_after_sales 2026-12-16: etsy_buy_labels was renamed and finish_labels lost it).
            self._fix_node_naming(result, keep_ids={n.id for n in original.nodes})
            logger.info(f"[CodeAgent] Applied edit diff: {len(result.nodes)} nodes, {len(result.edges)} edges")
            return result
        except Exception as exc:
            logger.error(f"[CodeAgent] Failed to apply edit diff: {exc}")
            return None

    def _carry_prompt_edits(self, target: Dict, patch: Dict, node_map: Dict[str, Dict]) -> None:
        """A step with a saved prompt (promptSelection) runs that prompt and ignores its inline
        systemPrompt/prompt, so an edit to those texts did nothing (hosonshop login, 2026-12-13).
        The edited text goes into a copy of the saved prompt (instructions = systemPrompt,
        goals = prompt) and the patch points the step at the copy; the original is kept."""
        for block in patch.get("blocks") or []:
            if isinstance(block, dict) and block.get("id") in node_map:
                self._carry_prompt_edits(node_map[block["id"]], block, node_map)
        new_cfg = patch.get("config") or {}
        texts = {"instructions": new_cfg.get("systemPrompt"), "goals": new_cfg.get("prompt")}
        texts = {k: v for k, v in texts.items() if isinstance(v, str) and v.strip()}
        sel = new_cfg.get("promptSelection") or (target.get("config") or {}).get("promptSelection")
        if not texts or sel in (None, "", "inline", "in-line"):
            return
        prompts_dir = _get_my_prompts_dir()
        doc = None
        for path in prompts_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("id") == sel:
                doc = data
                break
        if doc is None:
            logger.warning(f"[CodeAgent] Saved prompt {sel} not found locally; the edited prompt text "
                           f"for {target.get('id')} is inline only and will not run")
            return
        doc = json.loads(json.dumps(doc))
        doc["id"] = f"pr-{uuid.uuid4().hex[:6]}"
        doc["lastModified"] = datetime.utcnow().isoformat()
        sections = doc.setdefault("sections", [])
        for kind, text in texts.items():
            section = next((s for s in sections if isinstance(s, dict) and s.get("type") == kind), None)
            if section is None:
                section = {"id": f"{kind}-{uuid.uuid4().hex[:8]}", "type": kind}
                sections.insert(0 if kind == "instructions" else len(sections), section)
            section["items"] = [text]
        title = doc.get("title") or f"{target.get('id')}_prompt"
        (prompts_dir / f"{title}_{doc['id']}.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        patch.setdefault("config", {})["promptSelection"] = doc["id"]
        logger.info(f"[CodeAgent] Edited prompt of {target.get('id')} saved as {doc['id']} (copy of {sel})")

    @staticmethod
    def _deep_merge(base: Dict, patch: Dict) -> None:
        """Recursively merge *patch* into *base* in-place.  Dict values are
        recursed; a loop's "blocks" are merged by id (a patch naming one inner step
        once replaced all of them with that partial step, hosonshop 2026-12-13);
        everything else (including other lists) is replaced."""
        for key, val in patch.items():
            if key == "id":
                continue  # never overwrite node id
            if key == "blocks" and isinstance(val, list) and isinstance(base.get(key), list):
                by_id = {b.get("id"): b for b in base[key] if isinstance(b, dict)}
                for item in val:
                    if isinstance(item, dict) and item.get("id") in by_id:
                        CodeAgent._deep_merge(by_id[item["id"]], item)
                    elif isinstance(item, dict):
                        base[key].append(item)
            elif isinstance(val, dict) and isinstance(base.get(key), dict):
                CodeAgent._deep_merge(base[key], val)
            else:
                base[key] = val

    def _parse_code_agent_output(self, response: str) -> CodeAgentOutput:
        """Parse LLM response into CodeAgentOutput"""
        data = self._parse_flowgram_from_response(response)
        
        if not data:
            return CodeAgentOutput(
                action=CodeAgentAction.ANSWER,
                message=response
            )
        
        # Parse action
        action_str = data.get("action", "generate_flowgram")
        try:
            action = CodeAgentAction(action_str)
        except ValueError:
            action = CodeAgentAction.GENERATE_FLOWGRAM
        
        # Parse flowgram if present
        flowgram = None
        flowgram_data = data.get("flowgram")
        if flowgram_data:
            try:
                nodes = []
                for n in flowgram_data.get("nodes", []):
                    nodes.append(self._parse_node(n, len(nodes)))
                
                edges = []
                for e in flowgram_data.get("edges", []):
                    # Handle both source/target and sourceNodeID/targetNodeID formats
                    source = e.get("source") or e.get("sourceNodeID") or ""
                    target = e.get("target") or e.get("targetNodeID") or ""
                    edges.append(FlowgramEdge(
                        source=source,
                        target=target,
                        source_handle=e.get("source_handle") or e.get("sourceHandle") or e.get("sourcePortID"),
                        target_handle=e.get("target_handle") or e.get("targetHandle") or e.get("targetPortID"),
                        label=e.get("label")
                    ))
                
                flowgram = Flowgram(
                    nodes=nodes,
                    edges=edges,
                    metadata=flowgram_data.get("metadata", {})
                )
                self._ensure_start_end_nodes(flowgram)
                self._fix_missing_incoming_edges(flowgram)
                self._fix_node_naming(flowgram)

                # Safety net: if edges were lost (e.g. node renaming failed earlier),
                # rebuild the sequential chain so nodes are never fully isolated.
                node_ids = {n.id for n in flowgram.nodes}
                valid_edges = [e for e in flowgram.edges if e.sourceNodeID in node_ids and e.targetNodeID in node_ids]
                if len(valid_edges) < len(flowgram.edges):
                    dropped = len(flowgram.edges) - len(valid_edges)
                    logger.warning(f"[CodeAgent] Dropped {dropped} invalid edge(s) referencing non-existent nodes")
                    flowgram.edges = valid_edges
                if len(flowgram.nodes) > 1 and not flowgram.edges:
                    logger.warning("[CodeAgent] No valid edges after parsing — rebuilding sequential chain")
                    self._fix_missing_incoming_edges(flowgram)
                    self._ensure_start_end_nodes(flowgram)

                logger.info(f"[CodeAgent] Parsed flowgram: {len(flowgram.nodes)} nodes, {len(flowgram.edges)} edges")
            except Exception as e:
                import traceback as _tb
                logger.warning(f"[CodeAgent] Error parsing flowgram: {e}\n{_tb.format_exc()}")

        message = self._finalize_message(data.get("message"), flowgram)

        # Extract data_mapping from LLM response and merge with baseline defaults
        data_mapping = self._build_data_mapping(data.get("data_mapping"))

        return CodeAgentOutput(
            action=action,
            message=message,
            flowgram=flowgram,
            data_mapping=data_mapping,
        )
    
    # ------------------------------------------------------------------
    # data_mapping.json construction
    # ------------------------------------------------------------------

    @staticmethod
    def _build_data_mapping(llm_mapping: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build a data_mapping.json payload by merging LLM-generated rules on
        top of the baseline defaults.

        The baseline covers event→state routing for human_text, qa_form,
        notification, cloud_task_id, and async_response.  The LLM may add
        workflow-specific rules (e.g. webhook fields, node transfers).

        Returns a ready-to-persist ``data_mapping.json`` dict.
        """
        import copy
        mapping = copy.deepcopy(DEFAULT_BASELINE_MAPPINGS)

        if not llm_mapping or not isinstance(llm_mapping, dict):
            return mapping

        # Merge extra mappings produced by the LLM into each run-mode section
        for mode in ("developing", "released"):
            extra = llm_mapping.get(mode)
            if isinstance(extra, dict):
                extra_rules = extra.get("mappings")
                if isinstance(extra_rules, list):
                    mapping[mode]["mappings"].extend(extra_rules)
                # Let LLM override options if explicitly provided
                extra_opts = extra.get("options")
                if isinstance(extra_opts, dict):
                    mapping[mode]["options"].update(extra_opts)

        # Merge node_transfers & event_routing if provided
        for key in ("node_transfers", "event_routing"):
            extra_section = llm_mapping.get(key)
            if isinstance(extra_section, dict):
                mapping[key].update(extra_section)

        return mapping


    # ------------------------------------------------------------------
    # Compiler contract
    # ------------------------------------------------------------------

    @staticmethod
    def _iter_all_nodes(flowgram: Flowgram):
        """Every node, loop bodies included. The dead node types lived inside
        loops, so a top-level-only check walked straight past them."""
        def walk(nodes):
            for n in nodes or []:
                yield n
                for inner in walk(getattr(n, "blocks", None) or []):
                    yield inner
        yield from walk(flowgram.nodes)

    def _check_compiler_contract(self, flowgram: Flowgram, errors: List[ValidationError]) -> None:
        """Fail generation for the things the compiler accepts in silence and
        then does not run. Every rule here has already cost a debugging session."""
        for node in self._iter_all_nodes(flowgram):
            emitted = to_compiler_type(node.type)
            if emitted not in COMPILER_ACCEPTED_TYPES:
                errors.append(ValidationError(
                    node_id=node.id, field="type",
                    message=(f"node type '{node.type}' is emitted as '{emitted}', which the "
                             "compiler does not dispatch on - it becomes a no-op and "
                             "executes nothing"),
                    severity="error"))

            config = getattr(node, "config", None) or {}
            data = getattr(node, "data", None) or {}

            # Store records and owner emails belong in a code node (kb_get / send_email_to_cloud):
            # an llm + mcp pair for them came out twice despite the prompt rule, and the email
            # step then sent nothing because the llm found no recipient (2026-11-19).
            if node.type in ("mcp", "mcp_tool"):
                said = " ".join([node.id, str(getattr(node, "label", "") or ""),
                                 json.dumps(config, ensure_ascii=False, default=str)]).lower()
                job = ("reads ec_kb" if re.search(r"ec_kb|owner_settings", said)
                       else "sends email" if re.search(r"e-?mail", said) else "")
                if job:
                    errors.append(ValidationError(
                        node_id=node.id, field="type",
                        message=(f"mcp node {job}; do that in a code node instead (kb_get / "
                                 "send_email_to_cloud, see the code-node rules) and remove this "
                                 "mcp node and the llm node that feeds it"),
                        severity="error"))

            if node.type == "loop":
                expr = str(config.get("loopWhileExpr") or data.get("loopWhileExpr") or "").strip()
                if expr and "state[" in expr and ".get(" not in expr:
                    errors.append(ValidationError(
                        node_id=node.id, field="loopWhileExpr",
                        message=("loop condition subscripts state directly "
                                 f"({expr[:60]!r}) - raises KeyError on the first iteration, "
                                 "before any node has populated it. Use "
                                 'state.get("result", {}).get(..., default)'),
                        severity="error"))
                blocks = getattr(node, "blocks", None) or []
                if blocks:
                    btypes = {b.type for b in blocks}
                    if "block-start" not in btypes or "block-end" not in btypes:
                        errors.append(ValidationError(
                            node_id=node.id, field="blocks",
                            message=("loop body needs both block-start and block-end; without "
                                     "them the body is never entered or never exits"),
                            severity="error"))

            if node.type == "llm":
                if "api.openai.com" in str(config.get("apiHost") or ""):
                    errors.append(ValidationError(
                        node_id=node.id, field="apiHost",
                        message=("apiHost points straight at api.openai.com, unreachable from "
                                 "China - every call times out at 45s unless the proxy rewrites "
                                 "it. Leave apiHost unset"),
                        severity="error"))
                key = str(config.get("apiKey") or "")
                if key and not key.startswith("sk-xxx"):
                    errors.append(ValidationError(
                        node_id=node.id, field="apiKey",
                        message="an API key must not be written into a skill; keys come from the server",
                        severity="error"))

        # Condition branches: the runtime takes one target per branch, and an empty branch test
        # means "state['condition'] is truthy", which a status string always is. A three-way
        # route built on that never reached its last branch (2026-11-20).
        containers = [(flowgram.nodes, flowgram.edges)] + [
            (n.blocks, n.edges or n.internal_edges or []) for n in self._iter_all_nodes(flowgram) if n.blocks]
        for nodes, edges in containers:
            for node in nodes:
                if node.type != "condition":
                    continue
                conds = (node.config or {}).get("conditions") or []
                targets: Dict[str, set] = {}
                for e in edges:
                    if e.sourceNodeID == node.id and e.sourcePortID:
                        targets.setdefault(e.sourcePortID, set()).add(e.targetNodeID)
                for port, tg in targets.items():
                    if len(tg) > 1:
                        errors.append(ValidationError(
                            node_id=node.id, field="conditions",
                            message=(f"condition branch '{port}' leads to {len(tg)} nodes ({', '.join(sorted(tg))}); "
                                     "only one runs. Give each target its own branch (if / elseif_* / else)"),
                            severity="error"))
                tests = [c for c in conds if not str(c.get("key", "")).startswith("else_")]
                untested = [c.get("key") for c in tests
                            if not (isinstance(c.get("value"), dict) and c["value"].get("mode") == "custom"
                                    and c["value"].get("expr"))]
                if len(tests) > 1 and untested:
                    errors.append(ValidationError(
                        node_id=node.id, field="conditions",
                        message=(f"condition branches {untested} have no test, so every one of them checks "
                                 "the same state['condition']. Set each if/elseif value to "
                                 '{"mode": "custom", "expr": "<python on state, e.g. '
                                 "state.get('attributes', {}).get('status') == 'LIVE'>\"}"),
                        severity="error"))

    def validate_flowgram(self, flowgram: Flowgram, plan: Optional[ImplementationPlan] = None) -> ValidationResult:
        """Validate a flowgram structure"""
        logger.debug(f"[CodeAgent] Validating flowgram with {len(flowgram.nodes)} nodes")
        errors = []
        warnings = []
        
        node_ids = {n.id for n in flowgram.nodes}
        
        # Check if plan's required node types are present
        if plan and plan.estimated_nodes:
            generated_types = {n.type for n in flowgram.nodes}
            # Also check blocks inside loop nodes
            for node in flowgram.nodes:
                if node.type == "loop" and node.blocks:
                    for block in node.blocks:
                        generated_types.add(block.type)
            
            # Resolve aliases so both plan and generated types use canonical names
            resolved_generated = set()
            for t in generated_types:
                resolved_generated.add(NODE_TYPE_ALIASES.get(t, t).replace("-", "_"))

            for required_type in plan.estimated_nodes:
                normalized_required = NODE_TYPE_ALIASES.get(required_type, required_type).replace("-", "_")
                
                if normalized_required not in resolved_generated and required_type not in ["start", "end", "block-start", "block-end"]:
                    # The plan's node types are an estimate. As an error, a correct flow
                    # without the estimated loop was sent through fix passes that cut
                    # every prompt and code body short (2026-11-19).
                    warnings.append(ValidationError(
                        message=f"Plan estimated a '{required_type}' node but none was generated.",
                        severity="warning"
                    ))
        
        # Check for start node
        has_start = any(n.type == "start" for n in flowgram.nodes)
        if not has_start:
            errors.append(ValidationError(
                message="Flowgram must have a 'start' node",
                severity="error"
            ))
        
        # Check for end node
        has_end = any(n.type == "end" for n in flowgram.nodes)
        if not has_end:
            errors.append(ValidationError(
                message="Flowgram must have an 'end' node",
                severity="error"
            ))
        
        # Check for duplicate node IDs
        seen_ids = set()
        for node in flowgram.nodes:
            if node.id in seen_ids:
                errors.append(ValidationError(
                    node_id=node.id,
                    message=f"Duplicate node ID: {node.id}",
                    severity="error"
                ))
            seen_ids.add(node.id)
        
        # Check node types are valid
        for node in flowgram.nodes:
            if node.type not in NODE_TYPES:
                warnings.append(ValidationError(
                    node_id=node.id,
                    message=f"Unknown node type: {node.type}",
                    severity="warning"
                ))

        # The checks above ask whether the flowgram is well formed as far as the
        # agent is concerned. This one asks whether it will actually execute.
        self._check_compiler_contract(flowgram, errors)
        
        # Check node naming convention - ID must start with node type prefix
        type_to_prefix = {
            "llm": "llm_",
            "condition": "condition_",
            "loop": "loop_",
            "browser_automation": "browser_automation_",
            "mcp_tool": "mcp_tool_",
            "code": "code_",
            "chat_node": "chat_node_",
            "pend_event": "pend_event_",
            "http": "http_",
            "rag": "rag_",
        }
        for node in flowgram.nodes:
            if node.type in type_to_prefix:
                expected_prefix = type_to_prefix[node.type]
                if not node.id.startswith(expected_prefix):
                    # A convention only: an existing step keeps its id (see _apply_edit_diff).
                    warnings.append(ValidationError(
                        node_id=node.id,
                        message=f"Node '{node.id}' has type '{node.type}' but ID doesn't start with '{expected_prefix}'. Rename to '{expected_prefix}{node.id}' or similar.",
                        severity="warning"
                    ))
        
        # Check edges reference valid nodes
        for edge in flowgram.edges:
            if edge.source not in node_ids:
                errors.append(ValidationError(
                    message=f"Edge source '{edge.source}' does not exist",
                    severity="error"
                ))
            if edge.target not in node_ids:
                errors.append(ValidationError(
                    message=f"Edge target '{edge.target}' does not exist",
                    severity="error"
                ))
        
        # Check for orphan nodes (not connected) and nodes missing incoming/outgoing edges
        nodes_with_incoming = set()
        nodes_with_outgoing = set()
        for edge in flowgram.edges:
            nodes_with_outgoing.add(edge.source)
            nodes_with_incoming.add(edge.target)
        
        for node in flowgram.nodes:
            # Skip start/end and internal block nodes
            if node.type in ["start", "block-start"]:
                # Start nodes should have outgoing edges
                if node.id not in nodes_with_outgoing:
                    errors.append(ValidationError(
                        node_id=node.id,
                        message=f"Start node '{node.id}' has no outgoing edge",
                        severity="error"
                    ))
            elif node.type in ["end", "block-end"]:
                # End nodes should have incoming edges
                if node.id not in nodes_with_incoming:
                    errors.append(ValidationError(
                        node_id=node.id,
                        message=f"End node '{node.id}' has no incoming edge",
                        severity="error"
                    ))
            else:
                # Regular nodes should have both incoming and outgoing edges
                if node.id not in nodes_with_incoming and node.id not in nodes_with_outgoing:
                    errors.append(ValidationError(
                        node_id=node.id,
                        message=f"Node '{node.id}' is completely disconnected (no edges)",
                        severity="error"
                    ))
                elif node.id not in nodes_with_incoming:
                    errors.append(ValidationError(
                        node_id=node.id,
                        message=f"Node '{node.id}' has no incoming edge - workflow cannot reach this node",
                        severity="error"
                    ))
                elif node.id not in nodes_with_outgoing:
                    # Nodes before end should have outgoing edges (except condition branches that may end)
                    warnings.append(ValidationError(
                        node_id=node.id,
                        message=f"Node '{node.id}' has no outgoing edge - workflow may dead-end here",
                        severity="warning"
                    ))
        
        # Check LLM nodes have required config
        for node in flowgram.nodes:
            if node.type == "llm":
                if not node.config.get("system_prompt") and not node.config.get("user_prompt"):
                    warnings.append(ValidationError(
                        node_id=node.id,
                        field="config",
                        message="LLM node should have system_prompt or user_prompt",
                        severity="warning"
                    ))
        
        is_valid = len(errors) == 0
        logger.info(f"[CodeAgent] Validation result: valid={is_valid}, errors={len(errors)}, warnings={len(warnings)}")
        for e in errors:
            logger.info(f"[CodeAgent]   error: node={e.node_id}, field={e.field}, msg={e.message}")
        for w in warnings:
            logger.info(f"[CodeAgent]   warning: node={w.node_id}, msg={w.message}")
        
        return ValidationResult(
            valid=is_valid,
            errors=errors,
            warnings=warnings
        )
    
    def _node_to_canvas_payload(self, node: FlowgramNode) -> Dict[str, Any]:
        """Convert a FlowgramNode to canvas command payload, handling loop and condition nodes."""
        payload = {
            # Translated, not raw: the canvas is what the user saves from, so an
            # internal type leaking through here is what reaches the skill file.
            "nodeType": to_compiler_type(node.type),
            "position": {"x": node.position.x, "y": node.position.y},
            "config": {
                "id": node.id,
                "label": getattr(node, "title", None) or node.label,
                **node.config
            }
        }
        
        # Handle condition nodes - ensure conditions array is in data for frontend
        if node.type == "condition":
            conditions = node.config.get("conditions", [])
            if not conditions:
                # Generate default conditions if not present
                conditions = [
                    {"key": f"if_{node.id[-5:]}", "value": {}},
                    {"key": f"else_{node.id[-5:]}", "value": {}},
                ]
            payload["data"] = {
                "title": node.label,
                "conditions": conditions,
            }
        
        # Handle loop nodes with blocks
        if node.type == "loop" and node.blocks:
            payload["blocks"] = [
                {
                    "id": b.id,
                    "type": b.type,
                    "meta": {"position": {"x": b.position.x, "y": b.position.y}},
                    "data": {"title": b.label, **b.config}
                }
                for b in node.blocks
            ]
            if node.internal_edges:
                payload["edges"] = [
                    {"sourceNodeID": e.source, "targetNodeID": e.target}
                    for e in node.internal_edges
                ]
        
        return payload
    
    def generate_canvas_commands(self, flowgram: Flowgram) -> List[CanvasCommand]:
        """Generate canvas commands from a flowgram"""
        logger.debug(f"[CodeAgent] Generating canvas commands for {len(flowgram.nodes)} nodes")
        commands = []
        
        # Clear existing canvas first
        commands.append(CanvasCommand(
            type="canvas.clear",
            payload={}
        ))
        
        # Add nodes
        for node in flowgram.nodes:
            commands.append(CanvasCommand(
                type="canvas.add_node",
                payload=self._node_to_canvas_payload(node)
            ))
        
        # Add edges
        for edge in flowgram.edges:
            commands.append(CanvasCommand(
                type="canvas.add_edge",
                payload={
                    "sourceNodeId": edge.source,
                    "targetNodeId": edge.target,
                    "sourceHandle": edge.source_handle,
                    "targetHandle": edge.target_handle,
                    "label": edge.label
                }
            ))
        
        logger.info(f"[CodeAgent] Generated {len(commands)} canvas commands")
        return commands
    
    async def generate(
        self,
        user_message: str,
        canvas_context: Optional[Dict] = None,
        plan: Optional[ImplementationPlan] = None,
        on_event: Optional[Callable] = None,
        tools_catalog: Optional[str] = None,
        user_lang: str = "en",
    ) -> CodeAgentOutput:
        """
        Generate a flowgram from user request and optional plan.
        
        Args:
            user_message: User's request
            canvas_context: Current canvas state
            plan: Implementation plan from PlannerAgent
            on_event: Callback for streaming events
            
        Returns:
            CodeAgentOutput with generated flowgram
        """
        logger.info(f"[CodeAgent] Generating flowgram for: {user_message[:100]}...")
        
        # Store task context for ValidatorAgent to use during edge fixing
        self._current_task_context = user_message
        
        try:
            await self._emit_progress(on_event, "Building generation prompt…")

            # Build prompt — safe_format leaves JSON braces in .md files intact
            raw_prompt = prompt_store.get("code_gen", default=CODE_GENERATION_PROMPT)
            prompt = safe_format(
                raw_prompt,
                node_types=get_node_types_description(),
                node_schema=prompt_store.get_node_schema(),
                mapping_dsl=prompt_store.get_mapping_dsl(),
                canvas_context=self._format_canvas_context(canvas_context),
                plan_context=self._format_plan_context(plan),
                tools_catalog=tools_catalog or "(tools catalog not available)",
            )
            
            prompt += f"\n\n## USER REQUEST:\n{user_message}"
            
            # Add language instruction for Chinese users
            if user_lang == "zh":
                from .i18n import get_language_instruction
                prompt += get_language_instruction(user_lang)
            
            # Invoke LLM
            await self._emit_progress(on_event, "Generating workflow — this may take 1-2 minutes for complex skills…")
            logger.debug("[CodeAgent] Invoking LLM for generation")
            response = await self._invoke_llm_async(prompt, action="generate")
            
            # Check for empty response
            if not response or not response.strip():
                logger.error("[CodeAgent] LLM returned empty response - possible timeout or API error")
                return CodeAgentOutput(
                    action=CodeAgentAction.REJECT,
                    message="I couldn't generate the workflow - the AI model returned an empty response. This might be due to a timeout or API issue. Please try again."
                )
            
            # Parse response
            output = self._parse_code_agent_output(response)
            
            # Validate if flowgram was generated
            if output.flowgram:
                await self._emit_progress(on_event, f"Validating generated workflow ({len(output.flowgram.nodes)} nodes)…")
                validation = self.validate_flowgram(output.flowgram, plan)
                output.validation = validation
                
                # Store current flowgram
                self._current_flowgram = output.flowgram
                
                # Retry if validation failed
                if not validation.valid and MAX_VALIDATION_RETRIES > 0:
                    n_errors = len(validation.errors)
                    # --- Quick-win 3: deterministic fix before LLM retry ---
                    await self._emit_progress(on_event, f"Validation found {n_errors} error(s) — attempting deterministic fix…")
                    logger.info("[CodeAgent] Validation failed, running deterministic fix first...")
                    det_fixed = self._deterministic_fix(output.flowgram, plan)
                    if det_fixed is not output.flowgram:
                        output.flowgram = det_fixed
                        self._current_flowgram = det_fixed
                        validation = self.validate_flowgram(det_fixed, plan)
                        output.validation = validation
                        if validation.valid:
                            logger.info("[CodeAgent] Deterministic fix resolved all errors")
                            await self._emit_progress(on_event, "Deterministic fix resolved all errors ✓")
                        else:
                            logger.info(f"[CodeAgent] Deterministic fix reduced errors to {len(validation.errors)}, proceeding to LLM fix")
                    if not validation.valid:
                        await self._emit_progress(on_event, f"{len(validation.errors)} error(s) remain — LLM auto-fix…")
                        fixed = await self._fix_validation_errors(
                            output, validation, user_message, canvas_context, plan,
                            on_event=on_event,
                        )
                        # Keep the fix only when it is better: a fix that leaves as many
                        # errors has only rewritten (and risked) the rest of the flow.
                        fixed_errors = len(fixed.validation.errors) if fixed.validation else len(validation.errors)
                        if fixed.flowgram and fixed_errors < len(validation.errors):
                            output = fixed
                        else:
                            logger.info(f"[CodeAgent] Fix did not reduce errors ({fixed_errors}); keeping the generated flowgram")
                            self._current_flowgram = output.flowgram
                
                if output.flowgram:
                    self._fix_browser_profiles(output.flowgram, user_message)
                    await self._review_file_writers(output.flowgram, user_message, on_event)
                    await self._review_required_columns(output.flowgram, user_message, on_event)

                # Send flowgram event
                if on_event and output.flowgram:
                    import asyncio
                    logger.info(f"[CodeAgent] 🎨 Sending flowgram event with {len(output.flowgram.nodes)} nodes, {len(output.flowgram.edges)} edges")
                    result = on_event({
                        "type": "flowgram",
                        "data": output.flowgram.model_dump(exclude_none=True)
                    })
                    # Handle both sync and async callbacks
                    if asyncio.iscoroutine(result):
                        await result
                    logger.info("[CodeAgent] 🎨 Flowgram event sent successfully")
                elif not on_event:
                    logger.warning("[CodeAgent] ⚠️ No on_event callback provided - flowgram event not sent")
                elif not output.flowgram:
                    logger.warning("[CodeAgent] ⚠️ No flowgram in output - flowgram event not sent")
            
            return output
            
        except Exception as e:
            import traceback
            logger.error(f"[CodeAgent] Generation failed: {e}\n{traceback.format_exc()}")
            return CodeAgentOutput(
                action=CodeAgentAction.REJECT,
                message=f"Failed to generate flowgram: {str(e)}"
            )
    
    @staticmethod
    def _all_nodes(nodes) -> List[FlowgramNode]:
        out = []
        for n in nodes or []:
            out.append(n)
            out += CodeAgent._all_nodes(n.blocks)
        return out

    def _fix_browser_profiles(self, flowgram: Flowgram, user_text: str) -> None:
        """A browser node's profile must be one the user named (it holds their logins); a made-up
        one (e.g. "supplier_0" when the user said shop_0 is logged in to both sites) gets the one
        the user named."""
        browsers = [n for n in self._all_nodes(flowgram.nodes) if n.type == "browser_automation"]
        used = [str(n.config.get("browserProfileId") or "") for n in browsers]
        named = [p for p in dict.fromkeys(used) if p and p in (user_text or "")]
        if not named:
            return
        for n in browsers:
            p = str(n.config.get("browserProfileId") or "")
            if p and p not in named:
                logger.info(f"[CodeAgent] Browser node {n.id}: profile {p} was not named by the user; using {named[0]}")
                n.config["browserProfileId"] = named[0]
                for k in ("prompt", "systemPrompt"):
                    if isinstance(n.config.get(k), str):
                        n.config[k] = n.config[k].replace(p, named[0])

    @staticmethod
    def _required_columns(user_text: str) -> List[str]:
        """Required (*) column headers of the spreadsheets in the request's LOCAL FILES section."""
        cols: List[str] = []
        for block in (user_text or "").split("## LOCAL FILES")[1:]:
            for line in block.splitlines():
                line = line.strip()
                if line.startswith("row ") and ":" in line:
                    cols += [c.strip() for c in line.split(":", 1)[1].split("|") if c.strip().startswith("*") and c.strip("* ")]
        return list(dict.fromkeys(cols))

    async def _review_required_columns(self, flowgram: Flowgram, user_text: str, on_event=None) -> None:
        """When the skill writes a file from a local template, check that every required column gets
        real data, collected by a browser step where it differs per item (a recipient's address), and
        apply the model's fixes to those nodes only."""
        required = self._required_columns(user_text)
        nodes = self._all_nodes(flowgram.nodes)
        writers = [n for n in nodes if n.type == "code" and "openpyxl" in str(n.config.get("code") or "")]
        if not required or not writers:
            return
        await self._emit_progress(on_event, "Checking the template's required columns…")
        browsers = [n for n in nodes if n.type == "browser_automation"]
        local_files = "## LOCAL FILES" + user_text.split("## LOCAL FILES", 1)[1][:8000]
        prompt = (
            "A generated skill writes a file from the template described below. Every required column "
            "(header starting with *) must get its real value for each item: copied from the template's "
            "example row or a fixed value when the user said so, otherwise data a browser step collects.\n"
            f"Required columns: {', '.join(required)}\n\n{local_files}\n\n"
            "## CODE NODES THAT WRITE THE FILE\n"
            + "\n\n".join(f"### {n.id}\n{n.config.get('code')}" for n in writers)
            + "\n\n## BROWSER STEPS\n"
            + "\n\n".join(f"### {n.id}\n{n.config.get('prompt')}" for n in browsers)
            + "\n\n## TASK\nFind required columns written blank, with a placeholder, or with a guessed constant "
            "although the value differs per item (recipient name, phone, address, city, state, zip, country...). "
            "For each: change the browser step that reads the item so its prompt asks for the value and its output "
            "JSON returns it, and change the code so it writes it (carrying it through the status file if the code "
            "reads items from there). Keep everything else exactly as it is.\n"
            'Return JSON only: {"ok": true} when nothing is missing, otherwise {"ok": false, "missing": ["*col", ...], '
            '"fixes": [{"node_id": "...", "field": "prompt" or "code", "value": "<the complete new prompt or code>"}]}'
        )
        try:
            response = await self._invoke_llm_async(prompt, action="review_required_columns")
            m = re.search(r"\{[\s\S]*\}", response or "")
            result = json.loads(m.group(0)) if m else {}
        except Exception as e:
            logger.warning(f"[CodeAgent] Required-column review failed: {e}")
            return
        if result.get("ok", True):
            logger.info("[CodeAgent] Required-column review: every required column is filled")
            return
        by_id = {n.id: n for n in nodes}
        for fix in result.get("fixes") or []:
            node, field, value = by_id.get(fix.get("node_id")), fix.get("field"), fix.get("value")
            if not node or field not in ("prompt", "code") or not isinstance(value, str) or not value.strip():
                continue
            if field == "code":
                try:
                    compile(value, node.id, "exec")
                except SyntaxError as e:
                    logger.warning(f"[CodeAgent] Required-column fix for {node.id} does not compile: {e}")
                    continue
            node.config[field] = value
            logger.info(f"[CodeAgent] Required-column fix applied to {node.id}.{field}")
        logger.info(f"[CodeAgent] Required-column review: missing {result.get('missing')}")

    def _containers(self, flowgram: Flowgram):
        """(nodes, edges) of the top level and of every loop body."""
        out = [(flowgram.nodes, flowgram.edges)]
        for n in self._all_nodes(flowgram.nodes):
            if n.blocks:
                if n.edges is None:
                    n.edges = n.internal_edges or []
                out.append((n.blocks, n.edges))
        return out

    def _move_after(self, flowgram: Flowgram, node_id: str, after_id: str) -> bool:
        """Move a node of a straight chain to just after another node of the same chain
        (same level or same loop body): its neighbours are joined, and it is put between
        `after_id` and that node's next one. Anything with branches is left as it is."""
        for nodes, edges in self._containers(flowgram):
            ids = [n.id for n in nodes]
            if node_id not in ids or after_id not in ids or node_id == after_id:
                continue
            ins = [e for e in edges if e.targetNodeID == node_id]
            outs = [e for e in edges if e.sourceNodeID == node_id]
            if len(ins) != 1 or len(outs) != 1:
                return False
            prev_id, next_id = ins[0].sourceNodeID, outs[0].targetNodeID
            if prev_id == after_id:
                return True  # already there
            edges.remove(ins[0])
            edges.remove(outs[0])
            ins[0].targetNodeID = next_id  # the node's neighbours now meet
            ins[0].targetPortID = outs[0].targetPortID
            edges.append(ins[0])
            after_outs = [e for e in edges if e.sourceNodeID == after_id]
            if len(after_outs) != 1:
                logger.warning(f"[CodeAgent] Cannot move {node_id} after {after_id}: it does not have one next node")
                return False
            nxt = after_outs[0]
            edges.append(FlowgramEdge(sourceNodeID=node_id, targetNodeID=nxt.targetNodeID, targetPortID=nxt.targetPortID))
            nxt.targetNodeID, nxt.targetPortID = node_id, None
            by_id = {n.id: n for n in nodes}
            node, after = by_id[node_id], by_id[after_id]
            if next_id == after_id:  # neighbours swapped places: swap where they are drawn too
                node.meta, after.meta = after.meta, node.meta
                node.position, after.position = after.position, node.position
            nodes.remove(node)
            nodes.insert(nodes.index(after) + 1, node)
            logger.info(f"[CodeAgent] Moved {node_id} to after {after_id}")
            return True
        logger.warning(f"[CodeAgent] Cannot move {node_id} after {after_id}: not in the same chain")
        return False

    async def _review_file_writers(self, flowgram: Flowgram, user_text: str, on_event=None) -> None:
        """When the skill writes a file (an import sheet), check what prompt rules alone did not
        hold: the file is written after the steps that decide its values, "the last" number is
        read from the newest file, and there is one row per item. Apply the model's fixes."""
        nodes = self._all_nodes(flowgram.nodes)
        writers = [n for n in nodes if n.type == "code" and "openpyxl" in str(n.config.get("code") or "")]
        if not writers:
            return
        await self._emit_progress(on_event, "Checking the files the skill writes…")

        def outline(ns, ind=""):
            lines = []
            for n in ns:
                lines.append(f"{ind}- {n.id} ({n.type}): {n.title or n.label or ''}")
                if n.blocks:
                    lines += outline(n.blocks, ind + "  ")
            return lines

        steps = [n for n in nodes if n.type in ("code", "browser_automation")]
        local_files = ("## LOCAL FILES" + user_text.split("## LOCAL FILES", 1)[1][:8000]) if "## LOCAL FILES" in (user_text or "") else ""
        prompt = (
            "A generated skill writes a file with code (openpyxl). Review it against the user's request.\n\n"
            f"## USER REQUEST\n{(user_text or '').split('## LOCAL FILES', 1)[0][-12000:]}\n\n{local_files}\n\n"
            "## STEPS IN RUN ORDER (indented = inside a loop)\n" + "\n".join(outline(flowgram.nodes))
            + "\n\n## STEP CODE AND PROMPTS\n"
            + "\n\n".join(f"### {n.id}\n" + (n.config.get("code") if n.type == "code" else n.config.get("prompt") or "")
                          for n in steps)
            + "\n\n## CHECKS\n"
            "1. ORDER: the file is written only after every step that decides a value in it, and before the step "
            "that uploads it. E.g. product names made of the options picked on the supplier site (material, model, "
            "color) are written after the browser step that picks them, from the exact names that step reports, "
            "even when the user listed the file earlier. If not, move the writer after that step, make that step's "
            "prompt return the picked names in its JSON, make the writer read them, and move whatever the writer "
            "did for the next steps (e.g. setting current_invocation_input) to the node that now runs before them.\n"
            "2. LAST NUMBER: \"the last X\" (order number, file number) is read at run time from the newest file "
            "(the highest number in the file names) and compared with the status file, the larger one wins; a "
            "default used alone is wrong.\n"
            "3. ROWS: one row per unit item (one phone case, one image): each row gets that item's own options and "
            "quantity, never the whole order's quantity repeated on every row.\n\n"
            "## OUTPUT\n"
            "Return JSON only: {\"ok\": true} when every check passes, otherwise {\"ok\": false, \"problems\": [\"...\"], "
            "\"moves\": [{\"node_id\": \"...\", \"after\": \"<node it must follow>\"}], "
            "\"fixes\": [{\"node_id\": \"...\", \"field\": \"prompt\" or \"code\", \"value\": \"<the complete new prompt or code>\"}]}. "
            "A move works inside one chain (same level or same loop). Keep everything else exactly as it is."
        )
        try:
            response = await self._invoke_llm_async(prompt, action="review_file_writers")
            m = re.search(r"\{[\s\S]*\}", response or "")
            result = json.loads(m.group(0)) if m else {}
        except Exception as e:
            logger.warning(f"[CodeAgent] File-writer review failed: {e}")
            return
        if result.get("ok", True):
            logger.info("[CodeAgent] File-writer review: all checks pass")
            return
        logger.info(f"[CodeAgent] File-writer review problems: {result.get('problems')}")
        by_id = {n.id: n for n in nodes}
        for fix in result.get("fixes") or []:
            node, field, value = by_id.get(fix.get("node_id")), fix.get("field"), fix.get("value")
            if not node or field not in ("prompt", "code") or not isinstance(value, str) or not value.strip():
                continue
            if field == "code":
                try:
                    compile(value, node.id, "exec")
                except SyntaxError as e:
                    logger.warning(f"[CodeAgent] File-writer fix for {node.id} does not compile: {e}")
                    continue
            node.config[field] = value
            logger.info(f"[CodeAgent] File-writer fix applied to {node.id}.{field}")
        for mv in result.get("moves") or []:
            if isinstance(mv, dict) and mv.get("node_id") and mv.get("after"):
                self._move_after(flowgram, mv["node_id"], mv["after"])

    def _deterministic_fix(self, flowgram: Flowgram, plan: Optional[ImplementationPlan] = None) -> Flowgram:
        """Try to fix common validation errors without calling the LLM.

        Currently handles:
        - Node type name hallucinations (e.g. pend_event_node → pend_event)
        - Disconnected / unreachable nodes inside loops (via ValidatorAgent)
        - Re-running _fix_missing_incoming_edges to patch broken chains
        Returns the (possibly mutated) flowgram.
        """
        try:
            # --- Fix node type aliases before anything else ---
            type_fixes = 0
            for node in flowgram.nodes:
                canonical = NODE_TYPE_ALIASES.get(node.type)
                if canonical:
                    logger.info(f"[CodeAgent] Deterministic fix: node '{node.id}' type '{node.type}' → '{canonical}'")
                    node.type = canonical
                    type_fixes += 1
                # Also fix types inside loop blocks
                if node.blocks:
                    for block in node.blocks:
                        blk_canonical = NODE_TYPE_ALIASES.get(block.type)
                        if blk_canonical:
                            logger.info(f"[CodeAgent] Deterministic fix: block '{block.id}' type '{block.type}' → '{blk_canonical}'")
                            block.type = blk_canonical
                            type_fixes += 1
            if type_fixes:
                logger.info(f"[CodeAgent] Deterministic fix: corrected {type_fixes} node type(s)")

            # Re-serialize → fix_disconnected_nodes → re-parse
            data = flowgram.model_dump(exclude_none=True)
            wrapped = {"action": "generate_flowgram", "flowgram": data, "message": ""}
            task_ctx = getattr(self, '_current_task_context', None)
            fixed = self._fix_disconnected_nodes(wrapped, task_context=task_ctx)
            fg_data = fixed.get("flowgram", fixed)

            nodes = [self._parse_node(n, i) for i, n in enumerate(fg_data.get("nodes", []))]
            edges = []
            for e in fg_data.get("edges", []):
                source = e.get("source") or e.get("sourceNodeID") or ""
                target = e.get("target") or e.get("targetNodeID") or ""
                edges.append(FlowgramEdge(
                    source=source, target=target,
                    source_handle=e.get("source_handle") or e.get("sourceHandle") or e.get("sourcePortID"),
                    target_handle=e.get("target_handle") or e.get("targetHandle") or e.get("targetPortID"),
                    label=e.get("label"),
                ))

            fixed_fg = Flowgram(nodes=nodes, edges=edges, metadata=fg_data.get("metadata", {}))
            self._ensure_start_end_nodes(fixed_fg)
            self._fix_missing_incoming_edges(fixed_fg)
            self._fix_node_naming(fixed_fg)
            return fixed_fg
        except Exception as exc:
            logger.warning(f"[CodeAgent] Deterministic fix failed: {exc}")
            return flowgram

    _LONG_FIELDS = ("system_prompt", "user_prompt", "prompt", "systemPrompt", "code")
    _TRUNCATED = "…[truncated]"

    @classmethod
    def _restore_truncated_fields(cls, original: Flowgram, fixed: Flowgram) -> None:
        """Put back the prompts and code the fix prompt sent cut to 200 chars.

        The fix pass shows the model each long field shortened; whatever it returns
        for an unchanged node is that shortened text, which replaced the real prompt
        or code (2026-11-19: every code node came back as `return state`)."""
        def by_id(nodes):
            out = {}
            for n in nodes or []:
                out[n.id] = n
                for b in n.blocks or []:
                    out[f"{n.id}/{b.id}"] = b
            return out
        old = by_id(original.nodes)
        for key, node in by_id(fixed.nodes).items():
            before = old.get(key)
            if not before or not isinstance(node.config, dict) or not isinstance(before.config, dict):
                continue
            for field in cls._LONG_FIELDS:
                was, now = before.config.get(field), node.config.get(field)
                if not isinstance(was, str) or len(was) <= 200:
                    continue
                stub = (now or "").replace(cls._TRUNCATED, "").rstrip()
                if not isinstance(now, str) or cls._TRUNCATED in now or was.startswith(stub) or len(now) < len(was) // 2:
                    node.config[field] = was

    async def _fix_validation_errors(
        self,
        output: CodeAgentOutput,
        validation: ValidationResult,
        user_message: str,
        canvas_context: Optional[Dict],
        plan: Optional[ImplementationPlan],
        retry_count: int = 0,
        on_event: Optional[Callable] = None,
    ) -> CodeAgentOutput:
        """Attempt to fix validation errors by re-generating with a slim prompt.

        Instead of re-sending the full ~80 K-char code_gen + schema prompt, we
        send only: the current (broken) flowgram JSON, the validation errors,
        and a short instruction block.  The LLM already produced the flowgram
        once — it just needs to patch it.
        """
        if retry_count >= MAX_VALIDATION_RETRIES:
            logger.warning(f"[CodeAgent] Max retries ({MAX_VALIDATION_RETRIES}) reached")
            return output
        
        logger.info(f"[CodeAgent] Fix attempt {retry_count + 1}/{MAX_VALIDATION_RETRIES}")
        await self._emit_progress(on_event, f"Fix attempt {retry_count + 1}/{MAX_VALIDATION_RETRIES} — regenerating…")
        
        # --- Quick-win 4: slim fix-only prompt (no full code_gen re-send) ---
        error_lines = []
        for e in validation.errors:
            parts = []
            if e.node_id:
                parts.append(f"node={e.node_id}")
            if e.field:
                parts.append(f"field={e.field}")
            parts.append(e.message)
            error_lines.append("- " + ", ".join(parts))

        current_flowgram_json = ""
        if output.flowgram:
            try:
                fg_data = output.flowgram.model_dump(exclude_none=True)
                # Strip bulky prompt text from node configs to shrink the payload
                for n in fg_data.get("nodes", []):
                    cfg = n.get("config") or {}
                    for key in ("system_prompt", "user_prompt", "prompt", "systemPrompt", "code"):
                        if key in cfg and isinstance(cfg[key], str) and len(cfg[key]) > 200:
                            cfg[key] = cfg[key][:200] + "…[truncated]"
                    # Same for loop blocks
                    for blk in n.get("blocks", []) or []:
                        bcfg = blk.get("config") or {}
                        for key in ("system_prompt", "user_prompt", "prompt", "systemPrompt", "code"):
                            if key in bcfg and isinstance(bcfg[key], str) and len(bcfg[key]) > 200:
                                bcfg[key] = bcfg[key][:200] + "…[truncated]"
                current_flowgram_json = json.dumps(fg_data)
            except Exception:
                current_flowgram_json = str(output.flowgram)

        plan_summary = ""
        if plan:
            plan_summary = f"Plan summary: {plan.summary}\nEstimated nodes: {', '.join(plan.estimated_nodes)}\n"

        prompt = f"""You are a workflow‑generation assistant. The flowgram below has validation errors.
Fix ONLY the errors listed — do NOT change parts that are already correct.
Return ONLY the corrected JSON (same schema: action, flowgram, message, data_mapping).

## VALIDATION ERRORS
{chr(10).join(error_lines)}

## CONTEXT
{plan_summary}Original request (abbreviated): {user_message[:500]}

## CURRENT FLOWGRAM (needs fixing)
```json
{current_flowgram_json}
```

Return the FULL corrected JSON — every node, every edge, every config field.
"""
        logger.info(f"[CodeAgent] Fix prompt size: {len(prompt)} chars (vs full code_gen ~80K)")
        
        # Re-invoke LLM
        response = await self._invoke_llm_async(prompt, action=f"fix_attempt_{retry_count + 1}")
        new_output = self._parse_code_agent_output(response)
        
        if new_output.flowgram:
            if output.flowgram:
                self._restore_truncated_fields(output.flowgram, new_output.flowgram)
            # Run deterministic fix on the new output too
            new_output.flowgram = self._deterministic_fix(new_output.flowgram, plan)
            self._current_flowgram = new_output.flowgram

            await self._emit_progress(on_event, f"Validating fix attempt {retry_count + 1}…")
            new_validation = self.validate_flowgram(new_output.flowgram, plan)
            new_output.validation = new_validation
            
            if new_validation.valid:
                logger.info("[CodeAgent] Fix successful, flowgram is now valid")
                await self._emit_progress(on_event, "Validation passed ✓")
                return new_output
            else:
                # Recurse
                return await self._fix_validation_errors(
                    new_output, new_validation, user_message, 
                    canvas_context, plan, retry_count + 1,
                    on_event=on_event,
                )
        
        return output

    # ------------------------------------------------------------------
    # Edit-time model routing
    # ------------------------------------------------------------------

    _COMPLEX_PATTERNS = re.compile(
        r"\b(wrap|unwrap|loop|condition.*branch|restructur|refactor|sub.?workflow"
        r"|split|merge|parallel|convert.*to|change.*mode|replace.*with"
        r"|move.*inside|extract.*from|reorgani[zs]e"
        r"|add.*node|remove.*node|delete.*node|insert.*node"
        r"|add.*between|insert.*between)",
        re.IGNORECASE,
    )

    @staticmethod
    def _classify_edit_complexity(edit_request: str, node_count: int) -> str:
        """Return 'simple' or 'complex' based on the edit request text and
        the size of the current flowgram.

        **Simple** (fast model): modify single node config, change a prompt,
        add/remove one node, rewire 1-2 edges, change a variable.

        **Complex** (full model): wrap/unwrap in loop, add condition branches
        with multiple paths, restructure 3+ nodes, change execution mode,
        large flowgrams (>12 nodes).
        """
        if node_count > 12:
            return "complex"
        if CodeAgent._COMPLEX_PATTERNS.search(edit_request):
            return "complex"
        return "simple"

    _fast_llm_cache = None  # class-level cache

    @staticmethod
    def _get_fast_llm():
        """Return a lightweight LLM instance for simple edits (gpt-4o-mini).
        Cached at class level so it's created only once per process."""
        if CodeAgent._fast_llm_cache is not None:
            return CodeAgent._fast_llm_cache
        try:
            import os
            from langchain_openai import ChatOpenAI
            api_key = os.environ.get("OPENAI_API_KEY")
            if not api_key:
                return None
            inst = ChatOpenAI(model="gpt-5-mini", api_key=api_key)
            if hasattr(inst, "max_tokens"):
                inst.max_tokens = 16384
            if hasattr(inst, "max_completion_tokens"):
                inst.max_completion_tokens = 16384
            CodeAgent._fast_llm_cache = inst
            logger.info("[CodeAgent] Created fast LLM (gpt-5-mini) for simple edits")
            return inst
        except Exception as exc:
            logger.warning(f"[CodeAgent] Could not create fast LLM: {exc}")
            return None

    async def edit(
        self,
        edit_request: str,
        current_flowgram: Optional[Flowgram] = None,
        on_event: Optional[Callable] = None,
        tools_catalog: Optional[str] = None,
        user_lang: str = "en",
    ) -> CodeAgentOutput:
        """
        Edit an existing flowgram.
        
        Args:
            edit_request: What to change
            current_flowgram: Current flowgram to edit
            on_event: Callback for streaming events
            
        Returns:
            CodeAgentOutput with edited flowgram
        """
        flowgram = current_flowgram or self._current_flowgram
        
        if not flowgram:
            return CodeAgentOutput(
                action=CodeAgentAction.REJECT,
                message="No flowgram to edit. Please generate one first."
            )
        
        logger.info(f"[CodeAgent] Editing flowgram: {edit_request[:100]}...")

        # Model routing: use fast LLM for simple edits
        complexity = self._classify_edit_complexity(edit_request, len(flowgram.nodes))
        original_llm = None
        if complexity == "simple":
            fast = self._get_fast_llm()
            if fast is not None:
                original_llm = self._llm
                self._llm = fast
                logger.info("[CodeAgent] Using fast model (gpt-4o-mini) for simple edit")
        if original_llm is None:
            logger.info(f"[CodeAgent] Using default model for {complexity} edit")

        try:
            await self._emit_progress(on_event, "Preparing edit…")

            # Build edit prompt — strip rendering fields & compact JSON
            raw_edit_prompt = prompt_store.get("edit_flowgram", default=EDIT_FLOWGRAM_PROMPT)
            fg_dict = self._strip_flowgram_for_llm(
                flowgram.model_dump(exclude_none=True)
            )
            prompt = safe_format(
                raw_edit_prompt,
                current_flowgram=json.dumps(fg_dict),
                edit_request=edit_request,
                node_types=get_node_types_description(),
                node_schema=prompt_store.get_node_schema(),
                mapping_dsl=prompt_store.get_mapping_dsl(),
                tools_catalog=tools_catalog or "(tools catalog not available)",
            )
            
            # Add language instruction for Chinese users
            if user_lang == "zh":
                from .i18n import get_language_instruction
                prompt += get_language_instruction(user_lang)
            
            # Invoke LLM
            await self._emit_progress(on_event, "Applying edit — please wait…")
            try:
                response = await self._invoke_llm_async(prompt, action="edit")
            except Exception as fast_err:
                if original_llm is None:
                    raise
                # The fast model calls OpenAI directly; its key may be refused while the default model works.
                logger.warning(f"[CodeAgent] Fast model failed ({fast_err}), using the default model")
                self._llm = original_llm
                response = await self._invoke_llm_async(prompt, action="edit")

            # Try diff-based response first (much faster output)
            data = self._parse_flowgram_from_response(response)
            diff = data.get("diff") if data else None

            if diff and not data.get("flowgram"):
                logger.info("[CodeAgent] Processing diff-based edit response")
                new_flowgram = self._apply_edit_diff(flowgram, diff)
                if new_flowgram:
                    message = self._finalize_message(data.get("message"), new_flowgram)
                    data_mapping = self._build_data_mapping(data.get("data_mapping"))
                    output = CodeAgentOutput(
                        action=CodeAgentAction.EDIT_FLOWGRAM,
                        message=message,
                        flowgram=new_flowgram,
                        data_mapping=data_mapping,
                    )
                else:
                    logger.warning("[CodeAgent] Diff apply failed, falling back to full parse")
                    output = self._parse_code_agent_output(response)
            else:
                # Full flowgram response (backward compat)
                output = self._parse_code_agent_output(response)
            
            if output.flowgram:
                output.action = CodeAgentAction.EDIT_FLOWGRAM
                
                # Re-run placement algorithm to avoid overlaps after edit
                self._apply_layout(output.flowgram)
                
                validation = self.validate_flowgram(output.flowgram)
                output.validation = validation
                self._current_flowgram = output.flowgram
                
                if on_event:
                    import asyncio
                    result = on_event({
                        "type": "flowgram",
                        "data": output.flowgram.model_dump(exclude_none=True)
                    })
                    # Handle both sync and async callbacks
                    if asyncio.iscoroutine(result):
                        await result
            elif '"diff"' in response:
                # An edit was attempted but could not be read: say so instead of passing the raw reply off as done.
                logger.error("[CodeAgent] Edit reply could not be read; nothing was changed")
                return CodeAgentOutput(
                    action=CodeAgentAction.REJECT,
                    message="The edit was not applied: the model's reply could not be read. Nothing was changed."
                )

            return output

        except Exception as e:
            logger.error(f"[CodeAgent] Edit failed: {e}")
            return CodeAgentOutput(
                action=CodeAgentAction.REJECT,
                message=f"Failed to edit flowgram: {str(e)}"
            )
        finally:
            # Restore original LLM if we swapped it
            if original_llm is not None:
                self._llm = original_llm
    
    def generate_sync(
        self,
        user_message: str,
        canvas_context: Optional[Dict] = None,
        plan: Optional[ImplementationPlan] = None,
        on_event: Optional[Callable] = None
    ) -> CodeAgentOutput:
        """Synchronous version of generate"""
        import asyncio
        
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                from agent.ec_skills.llm_utils.llm_utils import run_async_in_sync
                return run_async_in_sync(
                    self.generate(user_message, canvas_context, plan, on_event)
                )
            else:
                return loop.run_until_complete(
                    self.generate(user_message, canvas_context, plan, on_event)
                )
        except RuntimeError:
            return asyncio.run(
                self.generate(user_message, canvas_context, plan, on_event)
            )
    
    def get_current_flowgram(self) -> Optional[Flowgram]:
        """Get the current flowgram"""
        return self._current_flowgram
    
    def set_current_flowgram(self, flowgram: Flowgram):
        """Set the current flowgram"""
        self._current_flowgram = flowgram
    
    def clear(self):
        """Clear current flowgram and history"""
        self._current_flowgram = None
        self._generation_history = []
        logger.info("[CodeAgent] Cleared")


# ============================================================
# Singleton Instance
# ============================================================

_code_agent_instance: Optional[CodeAgent] = None


def get_code_agent() -> CodeAgent:
    """Get or create the singleton code agent instance"""
    global _code_agent_instance
    if _code_agent_instance is None:
        logger.info("[CodeAgent] Creating new singleton instance")
        _code_agent_instance = CodeAgent()
    return _code_agent_instance


def reset_code_agent():
    """Reset the singleton instance"""
    global _code_agent_instance
    logger.info("[CodeAgent] Resetting singleton instance")
    if _code_agent_instance:
        _code_agent_instance.clear()
    _code_agent_instance = None

