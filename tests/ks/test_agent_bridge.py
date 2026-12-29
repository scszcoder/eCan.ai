"""Agent bridge: rag_query answers from product knowledge, scoped by state."""
import pytest

from knowledge.ks import agent_bridge as ab


@pytest.fixture(autouse=True)
def _fresh_cache():
    ab._stats_cache.update({"at": 0.0, "has_data": False, "key": None})


@pytest.fixture
def wired(svc, shop, monkeypatch):
    import knowledge.ks.service as service_mod
    monkeypatch.setattr(service_mod, "get_service", lambda main_window=None: svc)
    return svc


def test_extract_item_id_takes_the_latest_card():
    text = "[商品卡片] 旧款 价格:￥59 商品ID:6600002\n...\n[商品卡片] 男士纯棉T恤 价格:￥69 商品ID:6600001"
    assert ab.extract_item_id(text) == "6600001"
    assert ab.extract_item_id("没有卡片") == ""


def test_scope_from_state_reads_task_store_and_card():
    state = {
        "prompt_refs": {"store_id": "优衣小铺天猫店"},
        "attributes": {"customer_recent_messages": ["[商品卡片] 男士纯棉圆领短袖T恤 价格:￥69 商品ID:6600001", "这件起球吗"]},
    }
    assert ab.scope_from_state(state) == {"store_id": "优衣小铺天猫店", "platform_item_id": "6600001"}


def test_answers_from_product_card_without_store(wired):
    # A shared Q&A agent doesn't know the store; the item id identifies both.
    meta = ab.try_product_answer(None, {"query": "这件是什么材质", "_ks_scope": {"platform_item_id": "3500009"}})
    assert meta["data"]["source"] == "product_knowledge"
    pk = meta["data"]["product_knowledge"]
    assert pk["product"]["code"] == "TS-001" and pk["store"]["name"] == "优衣小铺抖音店"
    assert "100%棉" in meta["data"]["response"]
    assert meta["data"]["confidence"]["decision"]["should_answer"] is True


def test_store_policy_comes_from_the_card_store(wired):
    meta = ab.try_product_answer(None, {"query": "可以退货吗 [商品卡片] 男士纯棉T恤 商品ID:3500009"})
    assert "运费险" in meta["data"]["response"]  # douyin store override, found via the card


def test_unconfident_answers_fall_through(wired):
    assert ab.try_product_answer(None, {"query": "你们老板贵姓"}) is None


def test_disabled_or_empty_catalog_falls_through(svc, monkeypatch):
    import knowledge.ks.service as service_mod
    monkeypatch.setattr(service_mod, "get_service", lambda main_window=None: svc)
    assert ab.try_product_answer(None, {"query": "这件是什么材质"}) is None  # no products yet
    monkeypatch.setenv("ECAN_KS_PRODUCT_QA", "0")
    assert ab.try_product_answer(None, {"query": "这件是什么材质"}) is None


async def test_rag_query_tool_uses_product_knowledge_before_lightrag(wired, monkeypatch):
    from agent.ec_skills.rag import local_rag_mcp

    def no_lightrag():
        raise AssertionError("LightRAG must not be called when product knowledge answers")

    monkeypatch.setattr(local_rag_mcp, "get_client", no_lightrag)
    # Awaited inside pytest-asyncio's loop: asyncio.run() would leave no current
    # loop behind and break later tests that call get_event_loop().
    out = await local_rag_mcp.rag_query(None, {"input": {
        "query": "身高170穿什么码", "_ks_scope": {"platform_item_id": "6600001"}}})
    assert out[0].meta["data"]["source"] == "product_knowledge"
    assert "尺码表" in out[0].text


def test_workspace_pinned_query_skips_product_knowledge(wired):
    """A rag_query pinned to a LightRAG workspace keeps its tenant isolation."""
    assert ab.try_product_answer(None, {"query": "这件是什么材质", "workspace": "storeB",
                                        "_ks_scope": {"platform_item_id": "3500009"}}) is None


def test_run_scope_wins_over_llm_supplied_ids(wired):
    """The LLM's tool args can't override the run's own product scope."""
    meta = ab.try_product_answer(None, {"query": "这件是什么材质", "platform_item_id": "999999999",
                                        "_ks_scope": {"platform_item_id": "3500009"}})
    assert meta["data"]["product_knowledge"]["product"]["code"] == "TS-001"


def test_a_shared_qa_turn_is_scoped_to_the_store_that_dispatched_it():
    """A Q&A agent shared by several stores' front desks has no store of its own:
    the store comes from the front desk's dispatch JSON for that turn."""
    import json
    turn = {"input": json.dumps({"customer_id": "c1", "session_id": "s1", "store_id": "优衣小铺天猫店",
                                 "latest_message": "store_id: 别的店"}, ensure_ascii=False),
            "prompt_refs": {"front_desk_agent_id": "fdA,fdB"}}
    assert ab.scope_from_state(turn)["store_id"] == "优衣小铺天猫店"
    own = dict(turn, prompt_refs={"store_id": "自己的店"})     # a task's own store wins
    assert ab.scope_from_state(own)["store_id"] == "自己的店"
    chat = {"input": json.dumps({"text": "hi", "store_id": "x"})}   # not a dispatch payload
    assert ab.scope_from_state(chat)["store_id"] == ""


def test_inside_a_run_the_llm_cannot_name_the_store(wired, monkeypatch):
    seen = {}
    import knowledge.ks.service as service_mod
    real = service_mod.get_service

    def spy():
        svc = real()
        orig = svc.search
        svc.search = lambda *a, **k: seen.update(k) or orig(*a, **k)
        return svc
    monkeypatch.setattr(service_mod, "get_service", spy)
    ab.try_product_answer(None, {"query": "这件是什么材质", "store_id": "别人的店",
                                 "_ks_scope": {"store_id": "", "platform_item_id": "3500009"}})
    assert not seen.get("store_ref")


def test_a_shared_turn_puts_its_store_on_the_run_scope():
    """Usage / metering of a shared Q&A turn is attributed to the asking store."""
    import contextvars
    import json
    from types import SimpleNamespace
    from agent.ec_tasks.runner import TaskRunner
    from utils.log_scope import get_scope, set_scope
    r = TaskRunner.__new__(TaskRunner)
    text = json.dumps({"customer_id": "c1", "session_id": "s1", "store_id": "店B"}, ensure_ascii=False)
    msg = SimpleNamespace(message=SimpleNamespace(parts=[{"type": "text", "text": text}]))

    def turn(scope_fields):
        set_scope(**scope_fields)
        r._scope_turn_store(msg)
        return get_scope().get("store_id")
    assert contextvars.copy_context().run(turn, {"agent_id": "qa1"}) == "店B"
    assert contextvars.copy_context().run(turn, {"store_id": "自己的店"}) == "自己的店"   # the task's own wins


# ── standard store policies when the store has none saved (2026-10-20) ──────

def test_an_empty_store_answers_policy_questions_from_the_standard_template(svc, monkeypatch):
    import knowledge.ks.service as service_mod
    monkeypatch.setattr(service_mod, "get_service", lambda main_window=None: svc)
    meta = ab.try_product_answer(None, {"query": "支持七天无理由吗，有没有包运费险"})
    assert meta["data"]["source"] == "default_policies"
    assert meta["data"]["product_knowledge"]["topics"] == ["returns", "shipping"]
    assert "七天无理由" in meta["data"]["response"] and "店铺标准规则" in meta["data"]["response"]
    assert meta["data"]["confidence"]["decision"]["should_answer"] is True


def test_a_product_question_on_an_empty_store_still_falls_through(svc, monkeypatch):
    import knowledge.ks.service as service_mod
    monkeypatch.setattr(service_mod, "get_service", lambda main_window=None: svc)
    assert ab.try_product_answer(None, {"query": "这件耐洗吗"}) is None


def test_the_stores_own_rule_wins_over_the_template_per_topic():
    meta = ab._default_policy_answer("支持七天无理由吗，包邮吗", "s1",
                                     [{"topic": "returns", "text": "本店仅支持换货，不退款"}], "test")
    text = meta["data"]["response"]
    assert "本店仅支持换货，不退款" in text                       # saved rule used as-is
    assert "发货与物流（店铺标准规则）" in text                     # template only for the missing topic
    assert [r["reference_id"] for r in meta["data"]["references"]] == ["default_policy_shipping"]


def test_the_template_promises_no_free_return_shipping():
    # 小店二号 2026-12-25: "多数订单含运费险" was sent for a store that never said so.
    assert "赠送运费险" not in ab.default_policies()["returns"]


def test_the_backend_template_is_the_frontends_word_for_word():
    import json
    import os
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    ts = open(os.path.join(root, "gui_v2", "src", "pages", "Knowledge", "ProductKnowledge", "policyTemplate.ts"),
              encoding="utf-8").read()
    for topic, text in ab.default_policies().items():
        assert f"{topic}: {json.dumps(text, ensure_ascii=False)}" in ts, topic


def test_card_question_without_a_fact_is_answered_from_the_record(wired):
    meta = ab.try_product_answer(None, {"query": "会不会起球", "_ks_scope": {"platform_item_id": "6600001"}})
    assert meta["data"]["source"] == "product_knowledge"
    assert "100%棉" in meta["data"]["response"] and "核实后再回复" not in meta["data"]["response"]
    assert meta["data"]["confidence"]["decision"]["should_answer"] is True


def test_the_standard_template_says_it_has_no_shipping_city():
    assert "没有写发货地" in ab._default_policy_answer("哪里发货的亲", "s1", [], "test")["data"]["response"]
    assert "没有写发货地" not in ab._default_policy_answer("几天发货", "s1", [], "test")["data"]["response"]


@pytest.mark.parametrize("latest", ["[图片]", "[客户发来1张图片，但图片暂时无法加载，请让客户描述图片内容]"])
@pytest.mark.parametrize("ks_on", ["1", "0"])
def test_a_picture_nobody_can_read_is_not_searched_for(wired, monkeypatch, latest, ks_on):
    # A search on "[图片]" returned an unrelated product, described to the buyer as their photo.
    import json
    from agent.ec_skills import turn_pictures
    monkeypatch.setenv("ECAN_KS_PRODUCT_QA", ks_on)
    monkeypatch.setattr(wired, "search", lambda *a, **k: pytest.fail("must not search"))
    if "无法加载" in latest:                       # an earlier photo is not this one
        monkeypatch.setattr(turn_pictures, "recent", lambda cid: "data:image/png;base64,AAAA")
    turn = json.dumps({"customer_id": "c1", "latest_message": latest,
                       "latest_message_attachments": [{"kind": "image", "url": "https://img/x.jpeg"}]}, ensure_ascii=False)
    for query in (latest, turn):
        meta = ab.try_product_answer(None, {"query": query, "_ks_scope": {}})
        assert "不要猜测或编造图片内容" in meta["data"]["response"]
        assert meta["data"]["references"] == []


def test_a_picture_marker_with_a_described_picture_or_words_is_still_searched(wired, monkeypatch):
    import json
    asked = []
    real = wired.search
    monkeypatch.setattr(wired, "search", lambda q, **k: asked.append(q) or real(q, **k))
    ab.try_product_answer(None, {"query": "[图片]", "_ks_scope": {"image_desc": "蓝色牛仔短裤"}})
    ab.try_product_answer(None, {"query": json.dumps({"latest_message": "[图片]\n这件是什么材质"}), "_ks_scope": {}})
    assert "蓝色牛仔短裤" in asked[0] and asked[-1] == "这件是什么材质"
