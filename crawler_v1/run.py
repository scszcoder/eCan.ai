"""Run one crawl job with browser-use 1.0, as a program separate from eCan.

    python run.py job.json result.json

job.json:
    task         what to collect (required)
    schema       JSON schema of the answer (an object); omit for plain text
    workspace    folder for the files the agent saves (required)
    headless     (default true)
    vision       send screenshots to the model (default true)
    max_steps, timeout (seconds)

The model comes from the environment: CRAWLER_LLM_BASE (eCan's llm-proxy, ending in
/v1), CRAWLER_LLM_KEY, CRAWLER_LLM_MODEL.

The agent writes and runs Python on this PC with the user's own rights, and it is not a
sandbox. Every job gets a fresh browser of its own: a job cannot name a profile folder or
a running browser. Attached to a store browser with one open tab, 1.0 takes that tab over
and navigates it away (tested 2026-12-23: the chat page was gone).
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

os.environ["ANONYMIZED_TELEMETRY"] = "false"  # read at import; also stops the model's problem reports

import jsonschema  # noqa: E402
from browser_use import Agent, Browser, ChatOpenAI  # noqa: E402

JOB_KEYS = {"task", "schema", "workspace", "headless", "vision", "max_steps", "timeout"}


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        # Without an explicit model browser-use falls back to its own paid gateway.
        raise SystemExit(f"{name} is not set")
    return value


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


async def crawl(job: dict) -> dict:
    unknown = set(job) - JOB_KEYS
    if unknown:
        raise SystemExit(f"unknown job keys: {sorted(unknown)}")
    llm = ChatOpenAI(env("CRAWLER_LLM_MODEL"), api_key=env("CRAWLER_LLM_KEY"), base_url=env("CRAWLER_LLM_BASE"))
    # The kind is always given: a bare Browser() is browser-use's paid cloud browser.
    browser = Browser("chromium", headless=job.get("headless", True))
    schema = None
    if job.get("schema"):
        from pydantic_ai import StructuredDict

        schema = StructuredDict(job["schema"], name="answer")
    agent = Agent(
        job["task"],
        llm=llm,
        browser=browser,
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
    }, job.get("schema"))


def main() -> None:
    job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    result = asyncio.run(crawl(job))
    Path(sys.argv[2]).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
