"""qwen runs in thinking mode on the llm-proxy unless the caller turns it off;
browser steps took 20-75 s each on KEN (10-27) from hidden reasoning."""
import asyncio

from browser_use.llm.messages import UserMessage

from agent.ec_skills.browser_use_extension.lambda_proxy_llm import ChatLambdaProxy

HOST = "https://example.invalid/api/llm-proxy"


def _payload(model, provider="eCanAI"):
    llm = ChatLambdaProxy(model=model, provider_name=provider, user_id="u", lambda_endpoint=HOST,
                          auth_token="t", max_retries=1)
    seen = []

    async def fake(url, headers, payload, output_format):
        seen.append(payload)
        return "ok"
    llm._do_request = fake
    asyncio.run(llm.ainvoke([UserMessage(content="点击商品管理")]))
    return seen[0]


def test_qwen_calls_turn_thinking_off():
    assert _payload("qwen3.8-flash")["enable_thinking"] is False


def test_other_models_get_no_dashscope_field():
    assert "enable_thinking" not in _payload("gpt-5.4")


def test_ecanai_is_not_sent_as_a_model_vendor():
    # The US proxy refuses it: 502 "Unknown provider: ecanai" (2026-12-23).
    assert "provider" not in _payload("gpt-5.4")
    assert _payload("gpt-5.4", "openai")["provider"] == "openai"


def test_llm_node_does_not_send_ecanai_as_a_vendor_either():
    from agent.ec_skills.lambda_proxy_langchain import create_lambda_proxy_langchain

    def headers(provider):
        return create_lambda_proxy_langchain(provider=provider, model="gpt-5.4", user_id="u",
                                             lambda_endpoint=HOST, auth_token="t").default_headers
    assert "X-Provider" not in headers("eCanAI")
    assert headers("openai")["X-Provider"] == "openai"
