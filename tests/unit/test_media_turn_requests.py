"""What the LLM node really sends for a turn with a picture on the CN default
route (address, model, headers, body size), and what it does when the server
refuses it: a real node and OpenAI client, only the HTTP transport is replaced."""

import base64
import io
import json
import os
import types

import httpx
import pytest
from a2a.types import TaskState
from PIL import Image

import agent.ec_skills.build_node as bn
import agent.ec_skills.llm_utils.media_route as mr
from agent.ec_skills import turn_pictures
from agent.ec_skills.dev_defs import BreakpointManager
from utils import app_env

PROXY = "https://proxy.example.com/api/llm-proxy"
DIRECT_URL = "https://proxy.example.com/api/llm-proxy-b/v1/chat/completions"
NORMAL_URL = PROXY + "/v1/chat/completions"
VISION, TEXT = "qwen3-vl-plus", "qwen3.8-flash"
REPLY = json.dumps({"tool_name": "send_chat", "tool_input": {"input": {"message": "ok"}}})


def photo_uri():
    """A noisy 1600x1200 JPEG: several hundred KB, as a phone sends it."""
    out = io.BytesIO()
    Image.frombytes("RGB", (1600, 1200), os.urandom(1600 * 1200 * 3)).resize((1600, 1200)).save(out, "JPEG", quality=30)
    assert len(out.getvalue()) > 400_000
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


PHOTO = photo_uri()


class Wire:
    """Every HTTP request the model client makes. ``answer(request, body)`` gives (status, text)."""

    def __init__(self, monkeypatch):
        self.requests, self.answer = [], lambda request, body: (200, REPLY)

        def handle(request):
            body = json.loads(request.content)
            self.requests.append(types.SimpleNamespace(
                url=str(request.url), model=body["model"], size=len(request.content),
                headers=request.headers, text=json.dumps(body["messages"], ensure_ascii=False),
                picture=b"data:image/" in request.content))
            status, text = self.answer(request, body)
            if status != 200:
                return httpx.Response(status, json={"code": text, "message": text})
            return httpx.Response(200, json={
                "id": "x", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})

        async def handle_async(request):
            return handle(request)
        for cls, fn in ((httpx.Client, handle), (httpx.AsyncClient, handle_async)):
            real = cls.__init__

            def init(self, *a, _real=real, _fn=fn, **k):
                k["transport"] = httpx.MockTransport(_fn)
                _real(self, *a, **k)
            monkeypatch.setattr(cls, "__init__", init)


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(app_env, "is_cn", lambda: True)
    monkeypatch.setattr(mr, "_gateway_models", lambda: None)
    for name in ("ECAN_MEDIA_MODEL", "ECAN_MEDIA_LLM_URL", "ECAN_MEDIA_ROUTE", "ECAN_LLM_FORCE_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bn, "_get_proxy_config",
                        lambda: {"endpoint": PROXY, "auth_token": "user-token", "user_id": "u1"})
    monkeypatch.setattr(bn, "_should_use_proxy", lambda *a, **k: False)
    agent = types.SimpleNamespace(mainwin=types.SimpleNamespace(agent_skills=[]),
                                  card=types.SimpleNamespace(name="qa", id="qa"))
    monkeypatch.setattr("agent.agent_service.get_agent_by_id", lambda _id: agent)
    monkeypatch.setattr("agent.ec_skills.llm_hooks.llm_hooks.get_agent_by_id", lambda _id: agent)
    bn._LLM_INSTANCE_CACHE.clear()
    monkeypatch.setattr(turn_pictures, "_recent", {})
    yield Wire(monkeypatch)
    bn._LLM_INSTANCE_CACHE.clear()


def node(model=TEXT, host=PROXY + "/v1", provider="eCanAI", key="test"):
    values = {"systemPrompt": {"type": "constant", "content": "You answer buyers."},
              "prompt": {"type": "template", "content": "{{input}}"},
              "modelProvider": {"type": "constant", "content": provider},
              "modelName": {"type": "constant", "content": model},
              "apiKey": {"type": "constant", "content": key},
              "apiHost": {"type": "constant", "content": host}}
    return bn.build_llm_node({"inputsValues": values}, "reply", "s", "o", BreakpointManager())


def turn(picture=PHOTO, msg_id="m1", text="[图片]\n有这款的吗？", **extra):
    payload = {"customer_id": "c1", "customer_name": "买家甲", "latest_message": text,
               "latest_message_msg_id": msg_id, **extra}
    if picture:
        payload["latest_message_attachments"] = [{"kind": "image", "data_uri": picture}]
    return {"input": json.dumps(payload, ensure_ascii=False), "attributes": {}, "messages": ["agent_id"],
            "history": [], "prompts": [], "events": [], "result": {}, "tool_result": {}, "metadata": {}}


def run(the_node, state, task=None):
    out = the_node(state, runtime=types.SimpleNamespace(context={"task": task}, store=None), store=None)
    return out if isinstance(out, dict) else state


def test_a_picture_turn_goes_to_the_direct_route_and_is_made_smaller(wire):
    state = run(node(), turn())
    [sent] = wire.requests
    assert (sent.url, sent.model, sent.picture) == (DIRECT_URL, VISION, True)
    assert sent.size < len(PHOTO) * 0.8
    assert sent.headers["authorization"] == "Bearer user-token"
    assert (sent.headers["x-user-id"], sent.headers["x-ecan-modality"]) == ("u1", "multimodal")
    assert state["result"]["tool_name"] == "send_chat"


@pytest.mark.parametrize("branch", ["forced", "proxy setting", "no local key"])
def test_every_way_onto_the_proxy_uses_the_direct_route_for_a_picture(wire, monkeypatch, branch):
    if branch == "forced":
        monkeypatch.setenv("ECAN_LLM_FORCE_PROXY", "1")
    elif branch == "proxy setting":
        monkeypatch.setattr(bn, "_should_use_proxy", lambda *a, **k: True)
    if branch != "forced":
        monkeypatch.setattr(app_env, "is_cn", lambda: False)
    if branch == "no local key":
        monkeypatch.setattr(bn, "_API_KEY_CACHE", {})
        provider = {"provider": "ecanai", "runtime_kind": "openai_compatible",
                    "special_features": {"requires_api_key": True}}
        manager = types.SimpleNamespace(get_provider=lambda name: provider)
        window = types.SimpleNamespace(config_manager=types.SimpleNamespace(llm_manager=manager))
        monkeypatch.setattr("app_context.AppContext.get_main_window", lambda *a: window)
        monkeypatch.setattr(bn.secure_store, "get", lambda *a, **k: None)
        the_node = node(key="****")                     # masked, as an exported skill has it
    else:
        the_node = node()
    run(the_node, turn())
    assert [(r.url, r.model) for r in wire.requests] == [(DIRECT_URL, VISION)]


def test_a_text_turn_after_a_picture_turn_on_the_same_model_uses_the_normal_route(wire):
    the_node = node(model=VISION)
    run(the_node, turn())
    run(the_node, turn(picture=None, msg_id="m2", text="多少钱"))
    run(the_node, turn(msg_id="m3"))
    assert [(r.url, r.model, r.picture) for r in wire.requests] == [
        (DIRECT_URL, VISION, True), (NORMAL_URL, VISION, False), (DIRECT_URL, VISION, True)]


def test_the_intl_proxy_has_no_direct_route_and_keeps_its_address(wire, monkeypatch):
    monkeypatch.setattr(app_env, "is_cn", lambda: False)
    monkeypatch.setattr(bn, "_should_use_proxy", lambda *a, **k: True)
    monkeypatch.setattr(bn, "_get_proxy_config", lambda: {
        "endpoint": "https://x.lambda-url.example.com/", "auth_token": "intl-token", "user_id": "u1"})
    run(node(), turn())
    [sent] = wire.requests
    assert sent.url == "https://x.lambda-url.example.com/v1/chat/completions"
    assert sent.headers["authorization"] == "Bearer intl-token"


def test_a_small_picture_is_sent_as_it_is(wire):
    out = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(out, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()
    run(node(), turn(uri))
    assert uri in wire.requests[0].text


# ── a request that cannot succeed ────────────────────────────────────────────

def refuse_pictures(status):
    return lambda request, body: (status, "REFUSED") if b"data:image/" in request.content else (200, REPLY)


def rounds(the_node, state, task=None, limit=20):
    """The skill's loop: back to the reply node until its result is send_chat."""
    for n in range(1, limit + 1):
        state = run(the_node, state, task)
        if (state.get("result") or {}).get("tool_name") == "send_chat":
            return state, n
        state["result"] = {}
    pytest.fail("the graph never got a reply")


@pytest.mark.parametrize("status", [400, 404, 413, 422])
def test_a_refused_picture_is_asked_once_more_without_it(wire, status):
    wire.answer = refuse_pictures(status)
    _, n = rounds(node(), turn())
    assert n == 1
    assert [(r.url, r.model, r.picture) for r in wire.requests] == [
        (DIRECT_URL, VISION, True), (NORMAL_URL, TEXT, False)]
    assert "图片没有加载出来" in wire.requests[1].text and "不要猜测" in wire.requests[1].text
    assert "x-ecan-modality" not in wire.requests[1].headers


def test_a_later_round_of_the_same_turn_does_not_send_the_refused_picture_again(wire):
    wire.answer = refuse_pictures(413)
    the_node, state = node(), turn()
    state = run(the_node, state)
    state["result"] = {}
    run(the_node, state)
    assert [r.picture for r in wire.requests] == [True, False, False]
    assert "图片没有加载出来" in wire.requests[2].text
    fresh = {**turn(msg_id="m2"), "attributes": state["attributes"]}
    run(the_node, fresh)                                        # a new picture is tried
    assert wire.requests[3].picture


@pytest.mark.parametrize("status", [401, 408, 429, 500])
def test_a_refusal_that_may_pass_keeps_the_picture_and_the_rounds_are_bounded(wire, monkeypatch, status):
    monkeypatch.setattr("openai._base_client.BaseClient._calculate_retry_timeout", lambda *a, **k: 0)
    wire.answer = lambda request, body: (status, "LATER")
    task = types.SimpleNamespace(status=types.SimpleNamespace(state=TaskState.failed))
    state, n = rounds(node(), turn(), task)
    assert n == bn._QA_MAX_LLM_FAILURES
    assert all(r.picture for r in wire.requests)
    message = json.loads(state["result"]["llm_result"]["tool_input"]["input"]["message"])
    assert message["customer_id"] == "c1" and "图片没有加载出来" in message["response_text"]
    assert task.status.state != TaskState.failed                # else the turn is handed out again


def test_a_text_turn_that_keeps_failing_ends_in_one_fixed_reply(wire):
    wire.answer = lambda request, body: (400, "BAD")
    state, n = rounds(node(), turn(picture=None, text="多少钱"))
    assert n == len(wire.requests) == bn._QA_MAX_LLM_FAILURES
    assert "图片" not in state["result"]["llm_result"]["tool_input"]["input"]["message"]


def test_a_node_that_is_not_answering_a_buyer_gets_no_fixed_reply(wire):
    wire.answer = lambda request, body: (400, "BAD")
    state = turn(picture=None)
    state["input"] = "write a report"
    the_node = node()
    for _ in range(5):
        state = run(the_node, state)
    assert (state.get("result") or {}).get("tool_name") != "send_chat"


def test_the_fixed_reply_is_what_the_tool_node_sends(wire, monkeypatch):
    wire.answer = lambda request, body: (400, "BAD")
    state, _ = rounds(node(), turn(picture=None, text="多少钱"))
    state["attributes"]["agent_id"] = "qa"
    state["events"] = [{"context": {"senderId": "front"}, "data": {}}]
    sent = []

    async def send_chat(mainwin, args):
        sent.append(args)
        return []
    monkeypatch.setattr("agent.mcp.server.chat_utils.chat_tools.async_send_chat", send_chat)
    monkeypatch.setattr("agent.mcp.server.tool_schemas.get_tool_schemas",
                        lambda: [{"name": "send_chat", "inputSchema": {}}])
    tool = bn.build_mcp_tool_calling_node({"callable": {"id": "llm-auto-select"}}, "tools", "s", "o", BreakpointManager())
    run(tool, state)
    [args] = sent
    message = json.loads(args["input"]["message"])
    assert message["customer_id"] == "c1" and message["response_text"]
    assert message["source_customer_msg_id"] == "m1"
    assert args["input"]["recipient_agent_id"] == "front"


# ── a follow-up about a picture from an earlier turn ─────────────────────────

@pytest.fixture
def follow_up(monkeypatch):
    """KEN 2026-12-30: a photo of a whole outfit, then a question about its
    trousers; the one-line description named only the top."""
    from agent.ec_skills import live_chat_dispatch
    from knowledge.ks import product_images
    monkeypatch.setattr(live_chat_dispatch, "resolve_image_ref", lambda ref: PHOTO if ref == "img:1" else "")
    monkeypatch.setattr(product_images, "describe_bytes", lambda data, ask=None: "黑色短袖上衣")
    return lambda ref="img:1", **extra: turn(picture=None, text="我问你这款的裤子有没有束紧带",
                                             earlier_picture={"kind": "image", "image_ref": ref}, **extra)


def test_a_follow_up_sends_the_earlier_picture_again(wire, follow_up):
    run(node(), follow_up())
    [request] = wire.requests
    assert (request.url, request.model, request.picture) == (DIRECT_URL, VISION, True)
    assert "几分钟前发的" in request.text and "黑色短袖上衣" not in request.text


def test_each_round_of_a_follow_up_says_once_that_the_picture_is_attached(wire, follow_up):
    the_node, state = node(), follow_up()
    state = run(the_node, state)
    state["result"] = {}
    run(the_node, state)
    assert [(r.picture, r.text.count("附图是")) for r in wire.requests] == [(True, 1), (True, 1)]


def test_a_follow_up_whose_picture_is_gone_still_gets_no_picture(wire, follow_up):
    run(node(), follow_up("img:gone"))
    [request] = wire.requests
    assert (request.model, request.picture) == (TEXT, False) and "附图" not in request.text


def test_a_refused_follow_up_picture_is_replaced_by_what_it_shows(wire, follow_up):
    wire.answer = refuse_pictures(413)
    the_node, state = node(), follow_up()
    state = run(the_node, state)
    state["result"] = {}
    run(the_node, state)
    assert [r.picture for r in wire.requests] == [True, False, False]
    for request in wire.requests[1:]:
        assert request.text.count("黑色短袖上衣") == 1
        assert "附图" not in request.text and "图片没有加载出来" not in request.text


def test_a_follow_up_that_keeps_failing_does_not_blame_the_picture(wire, follow_up):
    wire.answer = lambda request, body: (400, "BAD")
    state, _ = rounds(node(), follow_up())
    assert "图片" not in state["result"]["llm_result"]["tool_input"]["input"]["message"]
