"""Run one crawl job with browser-use 1.0, as a program separate from eCan.

    python run.py job.json result.json [--stop-on-stdin-close]

--stop-on-stdin-close: end the run and close its browser when stdin closes, which is how eCan
cancels a job, and what happens to a job whose eCan died.

job.json:
    task         what to collect (required)
    schema       JSON schema of the answer (an object); omit for plain text
    workspace    folder for the files the agent saves (required)
    headless     (default true)
    cdp_url      address of a running browser to work in; omit for a fresh one
    vision       send screenshots to the model (default true)
    max_steps, timeout (seconds)
    tools        eCan's own tools: [{name, description, schema}]
    tools_url    where to call them: POST {tools_url}/{name} with the arguments, answered with {"text"}

The model comes from the environment: CRAWLER_LLM_BASE (eCan's llm-proxy, ending in
/v1), CRAWLER_LLM_KEY, CRAWLER_LLM_MODEL.

The agent writes and runs Python on this PC with the user's own rights, and it is not a
sandbox. So never give a job the address of a browser with a login that matters: cdp_url is for
the browser of a skill run (eCan's shared_browser.py). With one tab open 1.0 takes that tab over
and navigates it away (tested 2026-12-23: a store's chat page was gone); with several it opens
its own. The browser stays open when the job ends.
"""
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

os.environ["ANONYMIZED_TELEMETRY"] = "false"  # read at import; also stops the model's problem reports

import jsonschema  # noqa: E402
from browser_use import Agent, Browser, ChatOpenAI, Tools  # noqa: E402

JOB_KEYS = {"task", "schema", "workspace", "headless", "vision", "max_steps", "timeout", "cdp_url",
            "tools", "tools_url"}


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        # Without an explicit model browser-use falls back to its own paid gateway.
        raise SystemExit(f"{name} is not set")
    return value


def trace(messages: list) -> list[dict]:
    """Per model turn: what it said and the code it ran, in the shape of eCan's step trace."""
    steps = []
    for m in messages:
        if m.kind != "response":
            continue
        calls = [p for p in m.parts if p.part_kind == "tool-call"]
        steps.append({
            "step": len(steps) + 1,
            "goal": " ".join(p.content for p in m.parts if p.part_kind == "text")[:300],
            "actions": [{p.tool_name: str(p.args)[:1000]} for p in calls],
        })
    return steps[-200:]


def check_answer(result: dict, schema: dict | None) -> dict:
    """An answer that does not match the job's schema is an error: 1.0 accepts any JSON object,
    even the text of a tool call that never ran."""
    if schema and result["status"] == "completed":
        try:
            jsonschema.validate(result["output"], schema)
        except jsonschema.ValidationError as e:
            return {**result, "status": "error", "success": False, "output": None, "partial": result["output"],
                    "error": f"answer does not match the schema: {e.message}"}
    return result


def ecan_tools(job: dict) -> Tools | None:
    if not job.get("tools"):
        return None
    import httpx
    from pydantic_ai import Tool

    def proxy(name: str):
        async def call(**args):
            async with httpx.AsyncClient(timeout=None, trust_env=False) as http:  # no system proxy: it is on this PC
                r = await http.post(f"{job['tools_url']}/{name}", json=args)
                r.raise_for_status()
                return r.json()["text"]
        return call

    tools = Tools()
    tools.functions += [Tool.from_schema(proxy(t["name"]), t["name"], t["description"], t["schema"], sequential=True)
                        for t in job["tools"]]
    return tools


async def crawl(job: dict) -> dict:
    unknown = set(job) - JOB_KEYS
    if unknown:
        raise SystemExit(f"unknown job keys: {sorted(unknown)}")
    llm = ChatOpenAI(env("CRAWLER_LLM_MODEL"), api_key=env("CRAWLER_LLM_KEY"), base_url=env("CRAWLER_LLM_BASE"))
    # The kind is always given: a bare Browser() is browser-use's paid cloud browser.
    if job.get("cdp_url"):
        browser = Browser(cdp_url=job["cdp_url"])
    else:
        browser = Browser("chromium", headless=job.get("headless", True))
    schema = None
    if job.get("schema"):
        from pydantic_ai import StructuredDict

        schema = StructuredDict(job["schema"], name="answer")
    agent = Agent(
        job["task"],
        llm=llm,
        browser=browser,
        tools=ecan_tools(job),
        output_model_schema=schema,
        workspace=job["workspace"],
        mode="ultrafast",  # numbered page elements: bu.state(), bu.click(id), bu.type(id, text)
        judge=False,
        highlight_actions=False,
        **({} if job.get("vision", True) else {"use_vision": False}),  # 1.0 only accepts turning it off
    )
    started = time.monotonic()
    result = await agent.run(max_steps=job.get("max_steps", 60), timeout=job.get("timeout", 900))
    return check_answer({
        "status": result.status,
        "success": result.success,
        "output": result.output if result.status == "completed" else None,
        "partial": result.partial,
        "error": result.error,
        "steps": result.steps,
        "seconds": round(time.monotonic() - started, 1),
        "usage": dict(result.usage),
        "trace": trace(result.messages),
    }, job.get("schema"))


async def crawl_until_stdin_closes(job: dict) -> dict:
    loop, task = asyncio.get_running_loop(), asyncio.current_task()
    # Watch a private copy: on Windows a child that inherits a pipe another thread is reading
    # hangs at startup, and browser-harness's daemon inherits stdin.
    fd, null = os.dup(0), os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)

    def watch() -> None:
        while os.read(fd, 4096):  # not sys.stdin: a blocked buffered read breaks interpreter exit
            pass
        loop.call_soon_threadsafe(task.cancel)

    threading.Thread(target=watch, daemon=True).start()
    return await crawl(job)


def main() -> None:
    job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    run = crawl_until_stdin_closes if "--stop-on-stdin-close" in sys.argv[3:] else crawl
    result = asyncio.run(run(job))
    Path(sys.argv[2]).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
