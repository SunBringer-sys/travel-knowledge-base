# -*- coding: utf-8 -*-
"""用户端优化扩展单测（跨类提问文案 + 自然多轮闲聊直答 · tests/test_ux_direct.py）。

不访问真实模型/网络：LLM 全部用假 gateway 注入。
覆盖：
  1) 问候/感谢/身份/告别/情绪闲聊/陪聊请求/简短追问分别走 direct；
  2) 带“你好”的旅游问题仍走 retrieve；
  3) 写代码、医疗、股票等超范围问题不被误判为 direct；
  4) 上一轮 direct 后简单追问继续 direct；
  5) answer_directly 使用 llm_gateway 而不是固定话术，messages 包含 history，返回 citations=[]、abstained=False；
  6) direct 分支 LLM 异常时返回兜底回复并记 Trace；
  7) query_pipeline direct 端到端：不召回、不重排、不写 MissedQuestion、Trace 只有 3 步；
  8) routes_qa 支持可选 history，不传时旧行为不变，非法 history 不导致 500；
  9) qa.html 内存 history 连续追加消息，不写 localStorage/sessionStorage；
 10) index.html 有更新后的文案和 5 条示例，至少 2 条跨类多跳且与演示资料一致。
"""
import json
import os
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from rag.api import routes_qa
from rag.api.app import create_app
from rag.components.generator import DIRECT_FALLBACK_TEXT, LLMGenerator
from rag.components.rewriter import LLMRewriter
from rag.components.router import RuleRouter
from rag.contracts.history import HISTORY_MAX_CONTENT_LENGTH, HISTORY_MAX_ITEMS, normalize_history
from rag.contracts.models import Answer, Chunk, ContextBlock, Query, RoutePlan, ScoredChunk, SubQuery
from rag.infra import cache as cache_mod
from rag.infra.biz_repo import reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings, set_settings
from rag.infra.doc_store import reset_doc_store_for_tests, set_doc_store
from rag.infra.errors import GatewayError
from rag.orchestration import query_pipeline, registry, tracer

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ======================================================================
# 公共桩
# ======================================================================
class FakeChatGateway:
    """假大模型网关：chat 返回预设文本或抛异常，记录 messages。"""

    def __init__(self, reply="好呀，我在呢～", error=None):
        self.reply = reply
        self.error = error
        self.chat_calls = []
        self.stream_calls = []

    def chat(self, messages):
        self.chat_calls.append(messages)
        if self.error:
            raise self.error
        return self.reply

    def stream_chat(self, messages, on_delta=None):
        self.stream_calls.append(messages)
        if on_delta is not None:
            on_delta(self.reply)
        return self.reply


class FakeCallbacks:
    """回调记录器。"""

    def __init__(self):
        self.events = []

    def on_meta(self, meta):
        self.events.append(("meta", dict(meta)))

    def on_delta(self, text):
        self.events.append(("delta", str(text)))

    def on_citation(self, citations):
        self.events.append(("citation", list(citations)))


class FakeDocStore:
    """文档库桩。"""

    def __init__(self):
        self.qa_records = []
        self.traces = []

    def save_qa_record(self, record):
        self.qa_records.append(record)

    def save_trace(self, trace):
        self.traces.append(trace)


class FakeRepo:
    """业务库桩：记录 MissedQuestion 写入，list_units 返回空。"""

    def __init__(self):
        self.missed = []

    def list_units(self, filters=None, page=1, page_size=10):
        return [], 0

    def get_unit_by_chunk_id(self, chunk_id):
        return None

    def get_material(self, material_id, version=None):
        return None

    def create_missed_question(self, row):
        self.missed.append(dict(row))


class SpyRetriever:
    """召回器探针：被调用则记录。"""

    def __init__(self):
        self.calls = []

    def retrieve(self, sub, k):
        self.calls.append((sub.text, k))
        return []


class SpyReranker:
    """重排器探针：被调用则记录。"""

    def __init__(self):
        self.calls = []

    def rerank(self, query, cands, top_n):
        self.calls.append((query.text, list(cands), top_n))
        return list(cands)[:top_n]


# ======================================================================
# 一~四：路由规则
# ======================================================================
def _router(**kw):
    """构造规则路由器（未配置模型，LLM 意图判断默认回退 retrieve）。"""
    return RuleRouter(settings=Settings({"llm.model": "", "llm.api_key": ""}), **kw)


def _strategy(text, history=None, router=None):
    router = router or _router()
    q = Query(text=text, history=list(history or []))
    return router.route(q, [SubQuery(text=text)]).strategy


@pytest.mark.parametrize("text", [
    "你好", "您好！", "嗨", "谢谢", "感谢你", "你是谁", "你能做什么", "再见", "晚安",
    "讲个笑话吧", "我好累", "今天有点难过", "陪我聊聊天", "哈哈", "嗯嗯", "然后呢", "真的吗", "好无聊啊",
])
def test_chat_phrases_route_to_direct(text):
    """1) 问候/感谢/身份/告别/情绪闲聊/陪聊请求/简短附和追问 → direct。"""
    assert _strategy(text) == "direct", text


@pytest.mark.parametrize("text", [
    "你好，浦东机场怎么去外滩？", "您好，西湖周边酒店怎么选？", "嗨，成都有哪些特色美食？",
    "你好，成都三日游线路怎么安排？", "浦东机场到外滩怎么走", "去杭州玩住哪里比较好",
    "从浦东机场到外滩怎么走？沿途或者附近有什么美食推荐？",
    "去杭州西湖玩两天，住在湖滨商圈的话怎么安排景点和交通？",
    "上海迪士尼和豫园分别坐哪条地铁线能到？",
    "你好，帮我看看上海交通", "请问西湖景点有哪些",
])
def test_greeting_with_travel_question_still_retrieves(text):
    """2) 带“你好”或任何问候的旅游知识诉求问题仍走 retrieve。"""
    assert _strategy(text) == "retrieve", text


@pytest.mark.parametrize("text", [
    "帮我写代码", "用 python 写一个排序函数", "翻译一下这句话", "我头疼吃什么药", "感冒了怎么办",
    "股票怎么样", "帮我看看基金", "今天的实时新闻", "帮我写作业", "解方程 x+2=3", "签合同被坑了怎么办",
])
def test_out_of_scope_questions_not_direct(text):
    """3) 写代码、医疗、股票等超范围问题不被误判为 direct（仍走 retrieve/拒答）。"""
    assert _strategy(text) == "retrieve", text
    # 即使处于上一轮闲聊后，也不把超范围问题当作闲聊继续
    history = [{"role": "user", "content": "讲个笑话"}, {"role": "assistant", "content": "从前有座山"}]
    assert _strategy(text, history=history) == "retrieve", text


def test_followup_after_direct_continues_direct():
    """4) 上一轮 direct 后简单追问继续 direct（规则未直接命中的短句靠 history 延续）。"""
    router = _router()
    history = [{"role": "user", "content": "讲个笑话吧"}, {"role": "assistant", "content": "从前有座山，山里有座庙。"}]
    # 无 history 时该短句规则未命中且未配置模型 → retrieve
    assert _strategy("再讲一个关于小猫的故事", router=router) == "retrieve"
    # 有上一轮闲聊 history → 继续 direct
    assert _strategy("再讲一个关于小猫的故事", history=history, router=router) == "direct"
    # 上一轮是知识库问答时，简短附和不延续为“闲聊追问”，仍按规则处理
    rag_history = [{"role": "user", "content": "浦东机场怎么去外滩"},
                   {"role": "assistant", "content": "可乘地铁 2 号线 [1]。"}]
    assert _strategy("浦东机场附近有什么美食", history=rag_history, router=router) == "retrieve"
    # history 中未带 assistant 回复 → 不延续
    only_user = [{"role": "user", "content": "讲个笑话吧"}]
    assert _strategy("再讲一个关于小猫的故事", history=only_user, router=router) == "retrieve"


def test_rule_unmatched_short_phrase_uses_llm_intent_and_falls_back():
    """规则无法判断的非旅游短句：轻量 LLM 意图判断；LLM 失败回退 retrieve，不阻塞问答。"""
    # 规则未命中、非旅游、短句 → 调 LLM 且输出 direct
    gw = FakeChatGateway(reply="direct")
    router = RuleRouter(settings=Settings({"llm.model": "fake-model"}), gateway=gw)
    assert router.route(Query(text="你今天心情好吗"), []).strategy == "direct"
    assert len(gw.chat_calls) == 1
    # 提示词模板要求只输出 direct/retrieve
    prompt = gw.chat_calls[0][0]["content"]
    assert "direct" in prompt and "retrieve" in prompt and "你今天心情好吗" in prompt
    # 同一短句再次路由命中缓存，不重复调用 LLM
    router.route(Query(text="你今天心情好吗"), [])
    assert len(gw.chat_calls) == 1
    # LLM 输出 retrieve
    gw2 = FakeChatGateway(reply="retrieve")
    router2 = RuleRouter(settings=Settings({"llm.model": "fake-model"}), gateway=gw2)
    assert router2.route(Query(text="你今天心情好吗"), []).strategy == "retrieve"
    # LLM 异常 → 回退 retrieve
    gw3 = FakeChatGateway(error=GatewayError(5004, "模型失败"))
    router3 = RuleRouter(settings=Settings({"llm.model": "fake-model"}), gateway=gw3)
    assert router3.route(Query(text="你今天心情好吗"), []).strategy == "retrieve"
    # 超范围/旅游问题不交给 LLM 判断（直接 retrieve）
    gw4 = FakeChatGateway(reply="direct")
    router4 = RuleRouter(settings=Settings({"llm.model": "fake-model"}), gateway=gw4)
    assert router4.route(Query(text="帮我写代码"), []).strategy == "retrieve"
    assert gw4.chat_calls == []


def test_router_backward_compatible_constructor_and_explicit_strategy():
    """保持 RuleRouter(strategy/abstain_keywords) 构造兼容；显式 direct/clarify 仍回退 retrieve。"""
    q = Query(text="帮我订机票去上海")
    r = RuleRouter(abstain_keywords=["订机票", "下单"], settings=Settings())
    assert r.route(q, []).strategy == "abstain"
    assert r.route(Query(text="浦东机场怎么去外滩"), []).strategy == "retrieve"
    assert RuleRouter(strategy="abstain", settings=Settings()).route(q, []).strategy == "abstain"
    assert RuleRouter(strategy="direct", settings=Settings()).route(q, []).strategy == "retrieve"
    assert RuleRouter(strategy="clarify", settings=Settings()).route(q, []).strategy == "retrieve"
    plan = RuleRouter(settings=Settings()).route(Query(text="你好"), [])
    assert isinstance(plan, RoutePlan) and plan.strategy == "direct"
    assert plan.lanes == ["dense", "sparse"] and (plan.k_per_lane, plan.top_n, plan.token_budget) == (20, 5, 4000)


# ======================================================================
# 五、六：answer_directly 自然闲聊生成
# ======================================================================
def test_answer_directly_uses_llm_with_history_and_no_citations():
    """5) answer_directly 调 llm_gateway.chat（非固定话术），messages 含 system 人设 + history + 当前消息。"""
    gw = FakeChatGateway(reply="哈哈，你好呀！今天想聊点什么？")
    gen = LLMGenerator(gateway=gw)
    history = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好呀，有什么可以帮你的？"},
    ]
    # 传 history 参数
    answer = gen.answer_directly(Query(text="我有点无聊"), history=history)
    assert answer.text == "哈哈，你好呀！今天想聊点什么？"
    assert answer.citations == [] and answer.abstained is False
    assert len(gw.chat_calls) == 1
    messages = gw.chat_calls[0]
    assert messages[0]["role"] == "system"
    assert "旅游知识库" in messages[0]["content"] and "不输出" in messages[0]["content"]
    # history 按顺序放入，最后一条是当前用户消息
    assert messages[1:] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好呀，有什么可以帮你的？"},
        {"role": "user", "content": "我有点无聊"},
    ]
    # 不传 history 时兼容（从 q.history 取，默认空）
    answer2 = gen.answer_directly(Query(text="早安"))
    assert answer2.citations == [] and answer2.abstained is False
    assert gw.chat_calls[1][-1] == {"role": "user", "content": "早安"}
    # 两次调用回复来自网关返回值不同（证明不是固定话术）
    gw.reply = "早呀，新的一天加油！"
    assert gen.answer_directly(Query(text="早安")).text == "早呀，新的一天加油！"
    # 使用 chat_direct.md 模板
    tmpl = open(os.path.join(_PROJECT_ROOT, "resources", "prompts", "chat_direct.md"), encoding="utf-8").read()
    assert "旅游知识库" in tmpl and "不输出" in tmpl


def test_answer_directly_llm_failure_returns_fallback_not_5004():
    """6) direct 分支 LLM 异常：返回兜底话术（不抛异常），记录 last_direct_meta.fallback=True。"""
    gw = FakeChatGateway(error=GatewayError(5004, "模型失败"))
    gen = LLMGenerator(gateway=gw)
    answer = gen.answer_directly(Query(text="你好"), history=[])
    assert answer.text == DIRECT_FALLBACK_TEXT
    assert answer.citations == [] and answer.abstained is False
    assert gen.last_direct_meta["fallback"] is True
    assert gen.last_direct_meta["error"] == "GatewayError"
    # 空回复同样兜底
    gw_empty = FakeChatGateway(reply="   ")
    gen2 = LLMGenerator(gateway=gw_empty)
    assert gen2.answer_directly(Query(text="你好")).text == DIRECT_FALLBACK_TEXT
    assert gen2.last_direct_meta["fallback"] is True


# ======================================================================
# 七：query_pipeline direct 端到端
# ======================================================================
@pytest.fixture()
def pipe_env():
    """查询链夹具：假仓储/文档库/假网关；注册真实 RuleRouter 与 LLMGenerator。"""
    registry.reset_registry_for_tests()
    tracer.reset_timing_for_tests()
    repo = FakeRepo()
    store = FakeDocStore()
    gw = FakeChatGateway(reply="在呢，今天想聊点什么？")
    set_biz_repo(repo)
    set_doc_store(store)
    set_settings(Settings({"llm.model": "fake-model", "llm.api_key": "x", "rewrite.enabled": False}))
    cache_mod.reset_for_tests()
    cache_mod.init_cache(capacity=32, enabled=False)
    dense = SpyRetriever()
    sparse = SpyRetriever()
    reranker = SpyReranker()
    registry.register_component("rewriter", LLMRewriter(gateway=gw, settings=Settings({"rewrite.enabled": False})))
    registry.register_component("router", RuleRouter(settings=Settings({"llm.model": "fake-model"}), gateway=gw))
    registry.register_component("retrievers", dense, name="dense")
    registry.register_component("retrievers", sparse, name="sparse")
    registry.register_component("fuser", SpyReranker())  # 占位：若被调用会记录（fuse 名不同，不会被调用）
    registry.register_component("reranker", reranker)
    registry.register_component("context_builder", SpyReranker())
    registry.register_component("generator", LLMGenerator(gateway=gw))
    state = {"repo": repo, "store": store, "gw": gw, "dense": dense, "sparse": sparse, "reranker": reranker}
    yield state
    registry.reset_registry_for_tests()
    set_biz_repo(None)
    set_doc_store(None)
    reset_biz_repo_for_tests()
    reset_doc_store_for_tests()
    cache_mod.reset_for_tests()
    set_settings(Settings())
    tracer.reset_timing_for_tests()


def test_pipeline_direct_end_to_end_no_recall_no_missed_three_steps(pipe_env):
    """7) direct 端到端：不召回、不重排、不写 MissedQuestion、Trace 只有 rewrite/route/generate 3 步。"""
    env = pipe_env
    history = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好呀"}]
    query = Query(text="哈哈", session_id="s1", user_id="anonymous", acl=["public"], history=history)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(query, cbs, record_id="qa_1", trace_id="trc_1")
    assert result.strategy == "direct"
    assert result.abstained is False and result.error is None
    assert result.answer.text == "在呢，今天想聊点什么？"
    assert result.answer.citations == [] and result.citations_detail == []
    # 不召回、不重排
    assert env["dense"].calls == [] and env["sparse"].calls == []
    assert env["reranker"].calls == []
    # 不写 MissedQuestion、不推送 citation
    assert env["repo"].missed == []
    assert "citation" not in [e[0] for e in cbs.events]
    assert "delta" in [e[0] for e in cbs.events]
    # Trace 只有 3 步，且 generate 的输入记录 history_count（不展开完整 history）
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.input.get("direct") is True and gen_ev.input.get("history_count") == 2
    assert "history" not in gen_ev.input.get("query", {})
    route_ev = [ev for ev in trace.events if ev.step == "route"][0]
    assert route_ev.output["route_plan"]["strategy"] == "direct"
    # 仍然写 QaRecord（只保存本次问题，不存完整 history）
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["question"] == "哈哈"
    assert "history" not in rec["query"]
    assert rec["answer"]["citations"] == [] and rec["answer"]["abstained"] is False
    # 生成器收到的 messages 中包含 history
    chat_messages = env["gw"].chat_calls[-1]
    assert [m["role"] for m in chat_messages] == ["system", "user", "assistant", "user"]
    assert chat_messages[-1]["content"] == "哈哈"


def test_pipeline_direct_llm_failure_fallback_recorded_in_trace(pipe_env):
    """6/7) direct 分支 LLM 异常：返回兜底回复（非 error 结果），Trace 的 generate.error 记异常类型。"""
    env = pipe_env
    env["gw"].error = GatewayError(5004, "模型失败")
    registry.register_component("generator", LLMGenerator(gateway=env["gw"]))
    result = query_pipeline.ask(Query(text="你好"), FakeCallbacks(), record_id="qa_2", trace_id="trc_2")
    assert result.strategy == "direct" and result.error is None and result.abstained is False
    assert result.answer.text == DIRECT_FALLBACK_TEXT
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.error == "GatewayError" and gen_ev.output.get("fallback") is True


def test_pipeline_history_does_not_affect_retrieve_branch(pipe_env):
    """知识库 retrieve 分支不因 history 字段改变：带 history 的旅游问题仍走完整 8 步主链路。"""
    from rag.components.fuser import RRFFuser

    env = pipe_env
    registry.register_component("fuser", RRFFuser())
    from rag.components.context_builder import BudgetContextBuilder

    registry.register_component("context_builder", BudgetContextBuilder(biz_repo=env["repo"]))
    # 让 dense 返回一个候选（需要真实 Chunk 结构与回查）
    scored = ScoredChunk(chunk=Chunk(chunk_id="chk_1", doc_id="mat_1", breadcrumb="上海", text="地铁2号线", metadata={}),
                         score=0.9, source="dense", rank=1)
    class DenseStub:
        calls = []

        def retrieve(self, sub, k):
            self.calls.append((sub.text, k))
            return [scored]

    env["dense"] = DenseStub()
    registry.register_component("retrievers", env["dense"], name="dense")
    env["gw"].stream_chat = lambda messages, on_delta=None: (on_delta("地铁 2 号线 [1]。") if on_delta else None) or "地铁 2 号线 [1]。"
    registry.register_component("generator", LLMGenerator(gateway=env["gw"]))
    history = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好呀"}]
    result = query_pipeline.ask(Query(text="你好，浦东机场怎么去外滩", history=history),
                                FakeCallbacks(), record_id="qa_3", trace_id="trc_3")
    assert result.strategy == "retrieve"
    assert len(env["dense"].calls) == 1
    trace = env["store"].traces[-1]
    steps = [ev.step for ev in trace.events]
    assert steps[:7] == ["rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context"]
    assert steps[-1] == "generate"


# ======================================================================
# 八：routes_qa history 协议
# ======================================================================
class _FakeAsk:
    """假 query_pipeline.ask：记录 Query 并返回普通知识库回答。"""

    def __init__(self):
        self.calls = []

    def __call__(self, query, callbacks=None, *, record_id="", trace_id=""):
        self.calls.append({"query": query, "record_id": record_id, "trace_id": trace_id})
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id,
                           "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False})
        callbacks.on_delta("回答")
        return query_pipeline.QueryResult(
            answer=Answer(text="回答", citations=[], abstained=False, trace_id=trace_id),
            abstained=False, hit_material=True, persisted=True,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False, error=None,
        )


@pytest.fixture()
def routes_env(tmp_path, monkeypatch):
    """问答接口夹具：假 ask + 临时 SQLite/日志；限流默认放开。"""
    cache_mod.reset_for_tests()
    fake = _FakeAsk()
    monkeypatch.setattr(routes_qa.query_pipeline, "ask", fake)
    settings = Settings({
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
        "qa.rate_limit_per_minute": 100,
    })
    set_settings(settings)
    app = create_app(settings=settings, static_dir=str(tmp_path / "no_static"))
    with TestClient(app) as client:
        yield client, fake
    cache_mod.reset_for_tests()
    set_settings(Settings())


def test_routes_qa_history_optional_and_normalized(routes_env):
    """8) 不传 history 时旧行为不变（history=[]）；合法 history 透传；非法 history 被忽略/截断，不 500。"""
    client, fake = routes_env
    # 不传 history → 空列表，原单轮行为
    resp = client.post("/api/qa/ask", json={"question": "浦东机场怎么去外滩"})
    assert resp.status_code == 200
    assert fake.calls[-1]["query"].history == []
    assert fake.calls[-1]["query"].text == "浦东机场怎么去外滩"
    # 合法 history 透传
    history = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好呀"},
    ]
    resp = client.post("/api/qa/ask", json={"question": "哈哈", "history": history})
    assert resp.status_code == 200
    assert fake.calls[-1]["query"].history == history
    # 非法 history（字符串/数字/对象/null/数组/非法 role/非字符串 content/空内容）不报错
    for bad in ["not-a-list", 123, {"role": "user"}, None, [1, "x", None], [{"role": "system", "content": "x"}],
                [{"role": "user", "content": 123}], [{"role": "user", "content": "   "}]]:
        resp = client.post("/api/qa/ask", json={"question": "你好", "history": bad})
        assert resp.status_code == 200, bad
    assert fake.calls[-1]["query"].history == []
    # 超长 content 截断到 2000，条数截断到最近 12 条
    long_history = [{"role": "user" if i % 2 == 0 else "assistant", "content": "第%d条" % i} for i in range(20)]
    long_history.append({"role": "user", "content": "长" * 3000})
    resp = client.post("/api/qa/ask", json={"question": "你好", "history": long_history})
    assert resp.status_code == 200
    got = fake.calls[-1]["query"].history
    assert len(got) == HISTORY_MAX_ITEMS
    assert len(got[-1]["content"]) == HISTORY_MAX_CONTENT_LENGTH
    # 控制字符替换而不报错
    resp = client.post("/api/qa/ask", json={"question": "你好", "history": [{"role": "user", "content": "带\u0007字符"}]})
    assert resp.status_code == 200
    assert fake.calls[-1]["query"].history == [{"role": "user", "content": "带 字符"}]
    # 规范化函数本身：保留末尾；
    norm = normalize_history([{"role": "USER", "content": " a "}, {"role": "tool", "content": "x"}])
    assert norm == [{"role": "user", "content": "a"}]


def test_routes_qa_direct_chat_sse_end_to_end(tmp_path, monkeypatch):
    """routes_qa + 真实 query_pipeline：闲聊直答 SSE 返回 meta(strategy=direct) → delta → done（无 citation）。"""
    cache_mod.reset_for_tests()
    tracer.reset_timing_for_tests()
    registry.reset_registry_for_tests()
    gw = FakeChatGateway(reply="你好呀，我可以陪你聊聊天～")
    repo = FakeRepo()
    store = FakeDocStore()
    set_biz_repo(repo)
    set_doc_store(store)
    registry.register_component("rewriter", LLMRewriter(gateway=gw, settings=Settings({"rewrite.enabled": False})))
    registry.register_component("router", RuleRouter(settings=Settings({"llm.model": ""}), gateway=gw))
    registry.register_component("generator", LLMGenerator(gateway=gw))
    settings = Settings({"sqlite.path": str(tmp_path / "app.db"), "logging.path": str(tmp_path / "l.log"),
                         "qa.rate_limit_per_minute": 100})
    set_settings(settings)
    try:
        app = create_app(settings=settings, static_dir=str(tmp_path / "no_static"))
        with TestClient(app) as client:
            resp = client.post("/api/qa/ask", json={"question": "你好"})
            assert resp.status_code == 200
            body = resp.text
            assert "event: meta" in body and '"strategy": "direct"' in body
            assert 'event: delta' in body and "你好呀" in body
            assert "event: done" in body and "event: citation" not in body
        assert repo.missed == []
        trace = store.traces[-1]
        assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]
    finally:
        registry.reset_registry_for_tests()
        set_biz_repo(None)
        set_doc_store(None)
        reset_biz_repo_for_tests()
        reset_doc_store_for_tests()
        cache_mod.reset_for_tests()
        tracer.reset_timing_for_tests()
        set_settings(Settings())


# ======================================================================
# 九：qa.html 内存 history + 无本地存储
# ======================================================================
def test_qa_html_no_browser_storage_and_memory_history():
    """9a) qa.html 不使用 localStorage/sessionStorage，含内存 chatHistory 与清空对话。"""
    html = open(os.path.join(_PROJECT_ROOT, "rag", "static", "qa.html"), encoding="utf-8").read()
    assert "localStorage" not in html
    assert "sessionStorage" not in html
    assert "var chatHistory = []" in html
    assert "HISTORY_MAX_MESSAGES = 12" in html
    assert "snapshotHistory" in html and "pushHistory" in html
    assert "clearConversation" in html and "清空对话" in html
    assert "history: snapshotHistory()" in html
    assert "可连续对话" in html
    assert "单轮问答" not in html


def test_qa_html_message_stream_via_node_harness(tmp_path):
    """9b) 用 Node 最小 DOM 桩运行 qa.html 脚本：连续两轮追加消息、second 请求带 history、清空后 history 为空。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端脚本执行测试")
    html = open(os.path.join(_PROJECT_ROOT, "rag", "static", "qa.html"), encoding="utf-8").read()
    match = re.search(r"<script>(.*?)</script>", html, re.S)
    assert match
    script = match.group(1)
    harness = r"""
const fs = require("fs");
const script = fs.readFileSync(process.argv[2], "utf8");
// ---- 最小 DOM 桩 ----
function makeEl(tag) {
  const el = {
    tagName: tag, children: [], style: {}, className: "", _text: "", _html: "",
    parentNode: null, listeners: {},
    appendChild(c) { c.parentNode = el; el.children.push(c); return c; },
    addEventListener(name, fn) { (el.listeners[name] = el.listeners[name] || []).push(fn); },
    setAttribute(k, v) { el[k] = v; },
    getAttribute(k) { return el[k]; },
    querySelectorAll() { return []; },
    scrollIntoView() {},
  };
  Object.defineProperty(el, "textContent", { get() { return el._text; }, set(v) { el._text = String(v); } });
  Object.defineProperty(el, "innerHTML", { get() { return el._html; }, set(v) { el._html = String(v); if (v === "") el.children = []; } });
  return el;
}
const byId = {};
["question-input","send-btn","clear-btn","error-msg","busy-hint","chat-stream","chat-empty",
 "modal-mask","modal-title","modal-meta","modal-text","modal-origin","modal-close-btn"].forEach(id => { byId[id] = makeEl("div"); });
global.document = {
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return makeEl(tag); },
  addEventListener() {},
};
global.window = { location: { search: "", pathname: "/qa.html" }, history: { replaceState() {} } };
global.AbortController = class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } };

// ---- 假 fetch：返回两段 SSE 流（meta/delta/done）----
const payloads = [];
let turn = 0;
global.fetch = function (url, options) {
  payloads.push(JSON.parse(options.body));
  turn += 1;
  const reply = turn === 1 ? "你好呀，很高兴见到你！" : "哈哈，我也觉得挺有意思的。";
  const sse = "event: meta\ndata: " + JSON.stringify({trace_id:"t", record_id:"r", strategy: turn === 1 ? "direct" : "direct", lanes:["dense","sparse"], cached:false}) + "\n\n"
    + "event: delta\ndata: " + JSON.stringify({text: reply}) + "\n\n"
    + "event: done\ndata: " + JSON.stringify({answer:{text:reply, citations:[], abstained:false, trace_id:"t"}, abstained:false, record_id:"r", message:null, persisted:true}) + "\n\n";
  const bytes = new TextEncoder().encode(sse);
  let sent = false;
  return Promise.resolve({
    ok: true,
    status: 200,
    headers: { get() { return "text/event-stream"; } },
    body: { getReader() { return { read() { if (sent) return Promise.resolve({done: true}); sent = true; return Promise.resolve({done: false, value: bytes}); } }; } },
  });
};

eval(script);

function flush() { return new Promise(r => setTimeout(r, 30)); }
(async () => {
  const input = byId["question-input"];
  const send = byId["send-btn"];
  // 第 1 轮
  input.value = "你好";
  send.listeners["click"][0]();
  await flush();
  // 第 2 轮（同一页面，不清空）
  input.value = "哈哈";
  send.listeners["click"][0]();
  await flush();
  const histAfter2 = window.__qa.getHistory();
  const streamChildren = byId["chat-stream"].children.length;
  const assistantMsgs = byId["chat-stream"].children.filter(c => c.className === "msg assistant").length;
  // 第 2 次请求携带 history（第 1 轮 user + assistant）
  const secondPayloadHistory = payloads[1].history;
  // 清空对话
  byId["clear-btn"].listeners["click"][0]();
  const histAfterClear = window.__qa.getHistory();
  console.log(JSON.stringify({
    payloadCount: payloads.length,
    firstHistory: payloads[0].history,
    secondHistory: secondPayloadHistory,
    histAfter2: histAfter2,
    streamChildren: streamChildren,
    assistantMsgs: assistantMsgs,
    histAfterClear: histAfterClear,
    hasStorage: (typeof localStorage !== "undefined") || (typeof sessionStorage !== "undefined"),
  }));
})();
"""
    harness_path = tmp_path / "harness.js"
    harness_path.write_text(harness, encoding="utf-8")
    script_path = tmp_path / "qa_script.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(harness_path), str(script_path)], capture_output=True, text=True,
                          encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    # 第 1 次请求 history 为空；第 2 次请求 history 含第 1 轮的 user+assistant
    assert out["firstHistory"] == []
    assert out["secondHistory"] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好呀，很高兴见到你！"},
    ]
    # 消息流连续追加（2 条用户 + 2 条助手，不覆盖上一轮）
    assert out["assistantMsgs"] == 2
    # 两轮后内存 history 为 4 条
    assert len(out["histAfter2"]) == 4
    assert out["histAfter2"][-1] == {"role": "assistant", "content": "哈哈，我也觉得挺有意思的。"}
    # 清空对话后 history 为空
    assert out["histAfterClear"] == []
    assert out["hasStorage"] is False


# ======================================================================
# 十：index.html 首页文案与 5 条示例
# ======================================================================
def test_index_html_cross_category_copy_and_five_examples():
    """10) index.html：跨类提问文案 + 5 条示例，至少 2 条跨类多跳，且与演示资料一致。"""
    html = open(os.path.join(_PROJECT_ROOT, "rag", "static", "index.html"), encoding="utf-8").read()
    # 文案：明确可跨类别、多跳提问，串起五类
    assert "跨类别" in html and "多跳" in html
    for word in ("交通", "景点", "线路", "美食", "酒店"):
        assert word in html
    assert "可连续对话" in html
    # 保留 5 条布局与点击填入跳转逻辑
    assert "renderExamples" in html and "jumpToQa" in html
    assert "EXAMPLE_QUESTIONS.slice(0, 3)" in html and "EXAMPLE_QUESTIONS.slice(3)" in html
    # 解析 EXAMPLE_QUESTIONS
    match = re.search(r"var EXAMPLE_QUESTIONS = \[(.*?)\];", html, re.S)
    assert match
    examples = re.findall(r'"([^"]+)"', match.group(1))
    assert len(examples) == 5, examples
    # 统计跨类多跳示例：单条同时涉及 ≥2 个类别关键词
    category_words = {
        "transport": ("机场", "地铁", "怎么走", "怎么坐车", "公交", "交通", "线路"),
        "attraction": ("景点", "西湖", "外滩", "迪士尼", "豫园", "都江堰", "青城山", "大熊猫", "宽窄巷子", "锦里"),
        "route": ("三日游", "线路", "安排", "串"),
        "food": ("美食", "小吃", "吃"),
        "hotel": ("住宿", "酒店", "住在", "住"),
    }
    cross = 0
    for ex in examples:
        hit = sum(1 for words in category_words.values() if any(w in ex for w in words))
        if hit >= 2:
            cross += 1
    assert cross >= 2, examples
    # 与演示资料的覆盖关键词一致（只引用演示资料中存在的地点/主题，不编造）
    demo_text = ""
    demo_dir = os.path.join(_PROJECT_ROOT, "演示资料")
    for name in os.listdir(demo_dir):
        if name.endswith(".md"):
            demo_text += open(os.path.join(demo_dir, name), encoding="utf-8").read()
    anchors = ["浦东机场", "外滩", "西湖", "湖滨商圈", "成都三日游", "都江堰", "青城山", "大熊猫", "迪士尼", "豫园", "宽窄巷子", "锦里"]
    for ex in examples:
        for anchor in anchors:
            if anchor in ex:
                assert anchor in demo_text, anchor
    # 所有示例至少命中一个演示资料中的地名/主题
    assert all(any(a in ex for a in anchors) for ex in examples), examples
    # index.html 不写本地存储
    assert "localStorage" not in html and "sessionStorage" not in html
