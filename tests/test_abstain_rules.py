# -*- coding: utf-8 -*-
"""拒答规则单测（模块 5 · tests/test_abstain_rules.py）。

按模块 5 SPEC §7 验收：覆盖阈值（0.25，作用于召回/重排分，不对 RRF 融合分比较）、
提示互斥（三种 done.message.type）、reason_type 默认“资料不足”与枚举约束、
MissedQuestion 字段与写入时机、生成失败不写、abstained 不推送 citation、hit_material 口径。
喂模块 7 编排的假组件与模块 8 的假仓储/文档库；不连真实网络。
"""
import pytest

from rag.api import app as app_mod
from rag.components.generator import ABSTAIN_MESSAGE_TYPES, DEFAULT_ABSTAIN_TEXTS, build_abstain_message
from rag.components.rewriter import LLMRewriter
from rag.components.router import RuleRouter
from rag.contracts.models import (
    MISSED_REASON_TYPES,
    Answer,
    Chunk,
    Query,
    RoutePlan,
    ScoredChunk,
)
from rag.infra import cache as cache_mod
from rag.infra.biz_repo import reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings, set_settings
from rag.infra.doc_store import reset_doc_store_for_tests, set_doc_store
from rag.infra.errors import GatewayError
from rag.orchestration import query_pipeline, registry, tracer


# ======================================================================
# 假实现（与 test_query_pipeline 同构，轻量独立以便本文件自包含）
# ======================================================================
class FakeDocStore:
    """文档库桩：记录 QaRecord/Trace 写入。"""

    def __init__(self):
        self.qa_records = []
        self.traces = []

    def save_qa_record(self, record):
        self.qa_records.append(record)

    def save_trace(self, trace):
        self.traces.append(trace)


class FakeRepo:
    """业务库桩：按 chunk_id 提供 KnowledgeUnit，记录 MissedQuestion 写入。"""

    def __init__(self, units=None):
        self.units = dict(units or {})
        self.missed = []

    def list_units(self, filters=None, page=1, page_size=10):
        return [], 0

    def get_unit_by_chunk_id(self, chunk_id):
        return self.units.get(chunk_id)

    def get_units_by_chunk_ids(self, chunk_ids):
        return [self.units[c] for c in chunk_ids if c in self.units]

    def get_material(self, material_id, version=None):
        return {"material_id": material_id, "title": "上海交通指南"}

    def get_section(self, section_id):
        return None

    def create_missed_question(self, row):
        self.missed.append(dict(row))
        return dict(row)


class FakeCallbacks:
    """回调记录器。"""

    def __init__(self):
        self.events = []

    def on_meta(self, meta):
        self.events.append(("meta", meta))

    def on_delta(self, text):
        self.events.append(("delta", text))

    def on_citation(self, citations):
        self.events.append(("citation", citations))


class FakeRetriever:
    """召回器桩。"""

    def __init__(self, results=None, error=None):
        self.results = results or []
        self.error = error

    def retrieve(self, sub, k):
        if self.error:
            raise self.error
        return list(self.results)


class FakeFuser:
    """融合器桩（使用真实 RRF 公式）。"""

    def __init__(self):
        from rag.components.fuser import RRFFuser

        self._rrf = RRFFuser()

    def fuse(self, lanes):
        return self._rrf.fuse(lanes)


class FakeContextBuilder:
    """上下文构建器桩（可注入异常）。"""

    def __init__(self, error=None):
        self.error = error

    def build(self, ranked, token_budget):
        if self.error:
            raise self.error
        from rag.contracts.models import ContextBlock

        return [
            ContextBlock(cid=idx, text=s.chunk.text,
                         origin="上海交通指南 › 机场交通 › 第 %d 行" % idx, chunk_id=s.chunk.chunk_id)
            for idx, s in enumerate(ranked, start=1)
        ]


class FakeGenerator:
    """生成器桩：可注入异常或拒答。"""

    def __init__(self, text="可乘地铁 2 号线 [1]。", error=None, abstained=False):
        self.text = text
        self.error = error
        self.abstained = abstained
        self.calls = []

    def generate(self, query, blocks, on_delta):
        self.calls.append((query.text, len(list(blocks))))
        if self.error:
            raise self.error
        if self.abstained:
            return Answer(text=self.text, citations=[], abstained=True, trace_id="")
        if on_delta:
            on_delta(self.text)
        citations = [[b.cid, b.origin] for b in blocks]
        return Answer(text=self.text, citations=citations, abstained=False, trace_id="")

    def answer_directly(self, q):
        return Answer(text="直答", citations=[], abstained=False, trace_id="")


def _scored(chunk_id="chk_1", text="地铁 2 号线", score=0.8, source="dense", rank=1):
    """构造 ScoredChunk。"""
    return ScoredChunk(
        chunk=Chunk(chunk_id=chunk_id, doc_id="mat_1", breadcrumb="面包屑", text=text, metadata={}),
        score=score, source=source, rank=rank,
    )


def _unit(chunk_id="chk_1", category_code="transport"):
    """构造回查 KnowledgeUnit 字典。"""
    return {
        "chunk_id": chunk_id, "unit_id": "unit_" + chunk_id, "title": "浦东机场到市区交通",
        "content": "地铁 2 号线", "category_code": category_code, "source_material_id": "mat_1",
        "source_material_version": "v1", "publish_status": "已发布", "breadcrumb": "面包屑",
        "metadata": {"unit_id": "unit_" + chunk_id}, "source_locator": {},
    }


def _register(router=None, dense=None, sparse=None, fuser=None, reranker=None,
              builder=None, generator=None):
    """注入假组件到注册表。"""
    registry.register_component("rewriter", LLMRewriter(settings=Settings({"rewrite.enabled": False})))
    registry.register_component("router", router or RuleRouter(settings=Settings()))
    registry.register_component("retrievers", dense or FakeRetriever([_scored()]), name="dense")
    registry.register_component("retrievers", sparse or FakeRetriever([_scored(score=0.7, source="sparse")]),
                                name="sparse")
    registry.register_component("fuser", fuser or FakeFuser())
    registry.register_component("reranker", reranker or _NoopReranker())
    registry.register_component("context_builder", builder or FakeContextBuilder())
    registry.register_component("generator", generator or FakeGenerator())


class _NoopReranker:
    """默认重排桩（P0 不调用）。"""

    def rerank(self, query, cands, top_n):
        return list(cands)[:top_n]


@pytest.fixture()
def env():
    """每个用例重置注册表/仓储/文档库/缓存/配置。"""
    registry.reset_registry_for_tests()
    tracer.reset_timing_for_tests()
    repo = FakeRepo(units={"chk_1": _unit("chk_1")})
    store = FakeDocStore()
    set_biz_repo(repo)
    set_doc_store(store)
    set_settings(Settings())
    cache_mod.reset_for_tests()
    cache_mod.init_cache(capacity=32, enabled=False)
    yield {"repo": repo, "store": store}
    registry.reset_registry_for_tests()
    set_biz_repo(None)
    set_doc_store(None)
    reset_biz_repo_for_tests()
    reset_doc_store_for_tests()
    cache_mod.reset_for_tests()
    set_settings(Settings())


def _ask(**kwargs):
    """调用查询链入口（固定 record_id/trace_id）。"""
    return query_pipeline.ask(
        Query(text=kwargs.pop("text", "浦东机场怎么去外滩"), session_id="s1", user_id="anonymous", acl=["public"]),
        kwargs.pop("callbacks", None) or FakeCallbacks(),
        record_id=kwargs.pop("record_id", "qa_0001"),
        trace_id=kwargs.pop("trace_id", "trc_0001"),
    )


# ======================================================================
# 模块 5 §7.3：阈值作用分数与触发
# ======================================================================
def test_threshold_acts_on_recall_score_not_rrf(env):
    """阈值 0.25 作用于召回相似度分：dense 最高 0.2 < 0.25 → 拒答；0.3 ≥ 0.25 → 正常回答。"""
    set_settings(Settings({"abstain.threshold": 0.25, "abstain.score_source": "dense_max"}))
    # 低于阈值 → 拒答
    _register(dense=FakeRetriever([_scored(score=0.2)]), sparse=FakeRetriever([]))
    r1 = _ask()
    assert r1.abstained is True and r1.hit_material is True
    # 高于阈值 → 正常回答
    _register(dense=FakeRetriever([_scored(score=0.3)]), sparse=FakeRetriever([]))
    r2 = _ask()
    assert r2.abstained is False and r2.error is None
    # RRF 融合分本身（≈0.0164/0.0328）远低于 0.25，但未被用于阈值比较
    trace = env["store"].traces[-1]
    fuse_ev = [ev for ev in trace.events if ev.step == "fuse"][0]
    fused_score = fuse_ev.output["fused"][0]["score"]
    assert fused_score < 0.25 and r2.abstained is False


def test_threshold_configurable(env):
    """阈值可配置：abstain.threshold=0.5 时 dense 最高 0.4 被拒答。"""
    set_settings(Settings({"abstain.threshold": 0.5, "abstain.score_source": "dense_max"}))
    _register(dense=FakeRetriever([_scored(score=0.4)]), sparse=FakeRetriever([]))
    r = _ask()
    assert r.abstained is True and r.hit_material is True


def test_no_candidate_triggers_abstain_hit_material_false(env):
    """无召回候选：拒答、hit_material=false。"""
    _register(dense=FakeRetriever([]), sparse=FakeRetriever([]))
    r = _ask()
    assert r.abstained is True and r.hit_material is False
    assert r.message["type"] == "资料不足"


def test_strategy_abstain_direct_reject(env):
    """strategy=abstain 直接拒答（不进入召回与生成，hit_material=false）。"""
    dense = FakeRetriever([_scored(score=0.9)])
    generator = FakeGenerator()
    _register(router=RuleRouter(strategy="abstain", settings=Settings({})), dense=dense, generator=generator)
    r = _ask()
    assert r.abstained is True and r.hit_material is False
    assert generator.calls == []
    # 短路 Trace 只 3 步
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]


# ======================================================================
# 模块 5 §7.2：提示互斥、done.message、不推 citation
# ======================================================================
def test_abstain_message_type_mutual_exclusion_and_defaults():
    """三种提示互斥类型与默认文案；非法类型回退“资料不足”。"""
    assert ABSTAIN_MESSAGE_TYPES == ("资料不足", "超出知识库范围", "资料冲突")
    for t in ABSTAIN_MESSAGE_TYPES:
        msg = build_abstain_message(t)
        assert msg["type"] == t and msg["text"] == DEFAULT_ABSTAIN_TEXTS[t]
    assert build_abstain_message("未知")["type"] == "资料不足"
    # 同一时刻只一种：message 是单个 dict {type, text}
    msg = build_abstain_message("资料不足")
    assert set(msg.keys()) == {"type", "text"}


def test_abstain_does_not_emit_citation_and_citations_empty(env):
    """拒答：不回调 on_citation；answer.citations=[]；message={type:"资料不足", text}；answer.text 同 message.text。"""
    _register(dense=FakeRetriever([_scored(score=0.1)]), sparse=FakeRetriever([]))
    cbs = FakeCallbacks()
    r = _ask(callbacks=cbs)
    assert r.abstained is True
    assert "citation" not in [e[0] for e in cbs.events]
    assert r.answer.citations == [] and r.citations_detail == []
    assert r.message == {"type": "资料不足", "text": r.answer.text}
    assert DEFAULT_ABSTAIN_TEXTS["资料不足"] == r.message["text"]
    # 落库 QaRecord 同步字段
    rec = env["store"].qa_records[-1]
    assert rec["answer"]["citations"] == [] and rec["citation_count"] == 0
    assert rec["answer"]["abstained"] is True and rec["hit_material"] is True


# ======================================================================
# 模块 5 §7.3：MissedQuestion 字段、reason_type 默认与枚举、落库时机
# ======================================================================
def test_missed_question_fields_and_reason_type_enum(env):
    """MissedQuestion 字段齐全（数据实体 5.7）；reason_type 默认“资料不足”且仅三候选值；category_code 回查。"""
    _register(dense=FakeRetriever([_scored(score=0.1)]), sparse=FakeRetriever([]))
    r = _ask(record_id="qa_0042", trace_id="trc_0042")
    assert len(env["repo"].missed) == 1
    mq = env["repo"].missed[0]
    # 字段齐全（数据实体 5.7 / 模块 5 §3.1）
    assert set(mq.keys()) == {
        "missed_id", "qa_record_id", "question", "reason_type",
        "missing_info", "category_code", "asked_at", "created_at",
    }
    assert mq["missed_id"].startswith("missed_")
    assert mq["qa_record_id"] == "qa_0042"
    assert mq["question"] == "浦东机场怎么去外滩"
    # reason_type 默认“资料不足”，且取值在数据实体三候选值内（不新增“资料冲突”等）
    assert mq["reason_type"] == "资料不足"
    assert mq["reason_type"] in MISSED_REASON_TYPES
    assert MISSED_REASON_TYPES == ("资料不足", "未找到相关资料", "超出资料范围")
    # missing_info 固定模板占位（T6 默认不调模型）
    assert mq["missing_info"] and "缺少信息" in mq["missing_info"]
    # category_code 取最高分命中单元分类
    assert mq["category_code"] == "transport"
    assert mq["asked_at"] and mq["created_at"]
    # 写入发生在 QaRecord/Trace 之后、返回之前
    assert env["store"].qa_records and env["store"].traces
    assert r.abstained is True


def test_missed_question_category_code_null_when_no_candidate(env):
    """无命中时候选为空：MissedQuestion.category_code 为空（null）。"""
    _register(dense=FakeRetriever([]), sparse=FakeRetriever([]))
    _ask()
    mq = env["repo"].missed[-1]
    assert mq["category_code"] is None and mq["reason_type"] == "资料不足"


def test_generation_failure_does_not_write_missed_question(env):
    """生成失败（error 事件 5004/5005/4005）：不写 MissedQuestion；answer.abstained=true、citations=[]、text=""。"""
    # 5004 模型失败
    _register(generator=FakeGenerator(error=GatewayError(5004, "大模型调用失败")))
    r1 = _ask()
    assert r1.error["code"] == 5004 and r1.abstained is True
    assert r1.answer.abstained is True and r1.answer.text == "" and r1.answer.citations == []
    # 5005 依赖失败
    _register(generator=FakeGenerator(error=GatewayError(5005, "依赖不可用")))
    r2 = _ask()
    assert r2.error["code"] == 5005
    # 4005 内部错误
    _register(builder=FakeContextBuilder(error=RuntimeError("boom")))
    r3 = _ask()
    assert r3.error["code"] == 4005
    # 三者都不写 MissedQuestion（生成失败不是拒答）
    assert env["repo"].missed == []
    # 三条 QaRecord/Trace 仍写
    assert len(env["store"].qa_records) == 3


def test_dependency_failure_both_lanes_does_not_write_missed_question(env):
    """两路召回都异常（5005）：不写 MissedQuestion。"""
    _register(dense=FakeRetriever(error=GatewayError(5005, "down")),
              sparse=FakeRetriever(error=GatewayError(5005, "down")))
    r = _ask()
    assert r.error["code"] == 5005
    assert env["repo"].missed == []


def test_normal_answer_does_not_write_missed_question(env):
    """正常回答（abstained=false）：不写 MissedQuestion，message=null。"""
    _register()
    r = _ask()
    assert r.abstained is False and r.message is None
    assert env["repo"].missed == []


def test_missed_question_write_failure_does_not_block(env):
    """MissedQuestion 写入失败不阻塞回答：仍返回 QueryResult、照常落库 QaRecord/Trace。"""
    class BrokenRepo(FakeRepo):
        def create_missed_question(self, row):
            raise RuntimeError("db down")

    set_biz_repo(BrokenRepo(units={"chk_1": _unit("chk_1")}))
    _register(dense=FakeRetriever([_scored(score=0.1)]), sparse=FakeRetriever([]))
    r = _ask()
    assert r.abstained is True and r.error is None
    assert env["store"].qa_records and env["store"].traces


def test_generator_returned_abstained_branch_writes_missed_question(env):
    """生成器返回 abstained=true（例如模型判定证据不足）：按拒答处理写 MissedQuestion、不回调 citation。"""
    _register(generator=FakeGenerator(text=DEFAULT_ABSTAIN_TEXTS["资料不足"], abstained=True))
    cbs = FakeCallbacks()
    r = _ask(callbacks=cbs)
    assert r.abstained is True and r.answer.abstained is True
    assert r.answer.citations == [] and "citation" not in [e[0] for e in cbs.events]
    assert r.message is not None and r.message["type"] == "资料不足"
    assert len(env["repo"].missed) == 1


def test_abstain_done_message_structure_matches_module4_contract():
    """done.message 结构 {type, text} 与模块 4 v1.3 / 模块 5 一致（类型集合与文案）。"""
    assert set(DEFAULT_ABSTAIN_TEXTS.keys()) == set(ABSTAIN_MESSAGE_TYPES)
    assert "实时票价" in DEFAULT_ABSTAIN_TEXTS["超出知识库范围"]
    assert "不一致" in DEFAULT_ABSTAIN_TEXTS["资料冲突"]
    assert "缺少信息" in DEFAULT_ABSTAIN_TEXTS["资料不足"]
    # 模块 4 契约对象 Answer 默认字段
    a = Answer(text="")
    assert a.citations == [] and a.abstained is False
    # app_mod 仍可导入（避免与 api 断链）
    assert callable(app_mod.ok_response)
