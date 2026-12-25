"""docs/OWN_BROWSER_SESSION_PLAN.md, steps 4 and 6: the app loads and a front desk runs with browser-use blocked from import."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BLOCK = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "browser_use":
            raise ImportError("browser-use is blocked")
sys.meta_path.insert(0, Block())
"""


def run(code, seconds=100):
    return subprocess.run([sys.executable, "-X", "utf8", "-c", BLOCK + code], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=seconds,
                          env={**os.environ, "ECAN_LIVE_CHAT_SITE": "feige_chat,pdd_chat"})


def test_chat_platforms_register_their_tools():
    r = run("""
from agent.ec_skills import build_node, live_chat_dispatch
from agent.ec_skills.browser_node import own_session, runner
from agent.ec_skills.node_runtime import frontdesk_dispatch
from agent.ec_tasks import runner as task_runner
from gui.manager import browser_manager
import agent.ec_skills.browser_use_extension.hooks.external.pdd_chat, agent.ec_skills.browser_use_extension.hooks.external.feige_chat
from agent.ec_skills.browser_use_extension.browser_actions import custom_controller
for site in ("feige_chat", "pdd_chat"):
    b = live_chat_dispatch.runner_bridge(site)
    assert {b.open_session_tool_name, b.send_message_tool_name} <= set(custom_controller.actions), site
assert "browser_use" not in sys.modules
print("ALL", "GOOD", flush=True)
import os; os._exit(0)
""")
    assert "ALL GOOD" in r.stdout, r.stderr[-3000:]


def test_the_app_loads():
    r = run("""
import agent.ec_agent, agent.agent_converter, agent.mcp.server.server, agent.ec_agents.agent_utils, agent.ec_tasks.worker_context
import gui.unified_browser_manager
from agent.ec_agent import EC_Agent
assert EC_Agent.__mro__ == (EC_Agent, object) and "browser_use" not in sys.modules
print("ALL", "GOOD", flush=True)
import os; os._exit(0)
""")
    assert "ALL GOOD" in r.stdout, r.stderr[-3000:]


def test_the_app_does_not_load_it_even_where_installed():
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", """
import sys
import gui.MainGUI, agent.agent_converter, agent.mcp.server.server, agent.ec_skills.build_node, agent.ec_tasks.runner
import agent.ec_skills.browser_node.runner, agent.ec_skills.browser_node.own_session, agent.ec_skills.live_chat_dispatch
print("LOADED", "browser_use" in sys.modules, flush=True)
import os; os._exit(0)
"""], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=100)
    assert "LOADED False" in r.stdout, r.stdout[-500:] + r.stderr[-3000:]


def test_front_desk_runs():
    r = run("""
import pytest
code = pytest.main(["-q", "-p", "no:cacheprovider", "tests/unit/test_own_session_front_desk.py", "-k", "hears_customers"])
assert "browser_use" not in sys.modules
print("ALL", "GOOD" if code == 0 else f"BAD {code}", flush=True)
import os; os._exit(0)
""")
    assert "ALL GOOD" in r.stdout, r.stdout[-3000:]


# Loaded only when a 0.x agent runs. They go away with it; nothing may be added here.
BU0_ONLY = {f"agent/ec_skills/browser_use_extension/{n}.py"
            for n in ("agent_config", "cloud_agent", "lambda_proxy_llm", "passive_agent", "privacy_agent")}


def test_nothing_new_loads_browser_use_at_import():
    import ast
    import subprocess
    files = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split("\n")

    def at_import(body):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or (
                    isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)):
                continue
            yield node
            for part in ("body", "orelse", "finalbody", "handlers"):
                yield from at_import(getattr(node, part, []))

    found = set()
    for f in files:
        if not f or f.startswith(("tests/", "crawler_v1/")) or not (ROOT / f).exists():
            continue
        try:
            tree = ast.parse((ROOT / f).read_text(encoding="utf-8-sig"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        names = [n.module or "" for n in at_import(tree.body) if isinstance(n, ast.ImportFrom) and not n.level]
        names += [a.name for n in at_import(tree.body) if isinstance(n, ast.Import) for a in n.names]
        if any(n.split(".")[0] == "browser_use" for n in names):
            found.add(f)
    assert found == BU0_ONLY
