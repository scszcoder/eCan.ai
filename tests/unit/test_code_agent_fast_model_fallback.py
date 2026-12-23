"""A simple edit whose fast model fails is made with the default model.

hosonshop_import_orders, 2026-12-15: a one-step edit was routed to the fast model, which
calls OpenAI directly; its key was rejected (401) and the edit failed although the
default model (gpt-6-luna on the eCan proxy) was working.
"""
import asyncio

from agent.skill_editor import code_agent
from agent.skill_editor.schemas import Flowgram


class _Reply:
    def __init__(self, content):
        self.content = content
        self.response_metadata = {}


class _Llm:
    def __init__(self, content=None, error=None):
        self.content, self.error, self.calls = content, error, 0

    async def ainvoke(self, prompt):
        self.calls += 1
        if self.error:
            raise self.error
        return _Reply(self.content)


def _flowgram():
    return Flowgram.model_validate({"nodes": [{"id": "start", "type": "start"}, {"id": "end", "type": "end"}],
                                    "edges": [{"sourceNodeID": "start", "targetNodeID": "end"}]})


def test_a_failing_fast_model_falls_back_to_the_default(monkeypatch):
    fast = _Llm(error=RuntimeError("Error code: 401 - Incorrect API key provided"))
    default = _Llm(content='{"message": "done", "diff": {"modified_nodes": {"end": {"data": {"title": "End"}}}}}')
    monkeypatch.setattr(code_agent.CodeAgent, "_get_fast_llm", staticmethod(lambda: fast))
    agent = code_agent.CodeAgent(llm=default)

    out = asyncio.run(agent.edit("change the browser step's prompt", current_flowgram=_flowgram()))

    assert fast.calls == 1 and default.calls == 1
    assert out.action != code_agent.CodeAgentAction.REJECT, out.message
    assert agent._llm is default
