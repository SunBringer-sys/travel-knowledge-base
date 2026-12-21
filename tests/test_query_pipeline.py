# -*- coding: utf-8 -*-
"""在线查询链编排单测（模块 7 · tests/test_query_pipeline.py）。

不连真实 Milvus/MongoDB/LLM：假组件经 registry 注入、假 biz_repo 经 set_biz_repo 注入、
假 doc_store 经 set_doc_store 注入。
覆盖（模块 7 SPEC §7）：
  - meta 在 route 之后、meta 之前不发 delta；8 步 Trace 齐全（含输入输出耗时错误）；
  - 单路召回失败局部化（丢该路、recall:<lane> 记 error）；两路都异常 → error 5005；
  - 改写失败回退原问题；重排失败降级融合序；Router 异常/非法 RoutePlan 回退默认 retrieve；
  - 改写/重排降级、RRF k=60；
  - citation 明细经 biz_repo 回查组装（cid/origin/chunk_id/material_title/unit_title/text）；
  - 先落库后返回；落库失败 persisted=false；生成失败 5004 不写 MissedQuestion；
  - 拒答：strategy=abstain 短路 3 步、无候选（hit_material=false）、低于阈值（hit_material=true）；
    拒答不回调 on_citation、message={type:"资料不足", text}；经 biz_repo 写 MissedQuestion；
  - 缓存命中回放（meta.cached=true、不执行 route/召回/生成、新 QaRecord、Trace 8 步 cached）；
  - QueryResult 字段；耗时统计更新。
"""
import threading

import pytest

from rag.components.fuser import RRFFuser
from rag.components.generator import LLMGenerator
from rag.components.rewriter import LLMRewriter
from rag.components.router import RuleRouter
from rag.contracts.models import (
    STRATEGY_ABSTAIN,
    Answer,
    Chunk,
    ContextBlock,
    Query,
    RoutePlan,
    ScoredChunk,
    SubQuery,
)
from rag.infra import cache as cache_mod
from rag.infra.biz_repo import reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings, set_settings
from rag.infra.doc_store import reset_doc_store_for_tests, set_doc_store
from rag.infra.errors import GatewayError
from rag.orchestration import query_pipeline, registry, tracer


# ======================================================================
# 假实现
# ======================================================================
class FakeCallbacks:
    """回调记录器：按序记录 meta/delta/citation 事件。"""

    def __init__(self):
        self.events = []

    def on_meta(self, meta):
        self.events.append(("meta", dict(meta)))

    def on_delta(self, text):
        self.events.append(("delta", str(text)))

    def on_citation(self, citations):
        self.events.append(("citation", list(citations)))


class FakeDocStore:
    """文档库桩：记录 QaRecord/Trace 写入顺序，可注入失败。"""

    def __init__(self):
        self.writes = []
        self.qa_records = []
        self.traces = []
        self.fail_qa = False
        self.fail_trace = False

    def save_qa_record(self, record):
        if self.fail_qa:
            raise RuntimeError("mongo down")
        self.writes.append(("qa", record))
        self.qa_records.append(record)

    def save_trace(self, trace):
        if self.fail_trace:
            raise RuntimeError("mongo down")
        self.writes.append(("trace", trace))
        self.traces.append(trace)


class FakeRepo:
    """业务库桩：回查提供单元/资料，记录 MissedQuestion 写入。"""

    def __init__(self, units=None, materials=None, sections=None, published_units=None):
        self.units = dict(units or {})
        self.materials = dict(materials or {})
        self.sections = dict(sections or {})
        self.missed = []
        self.published_units = list(published_units or [])
        self.raise_list_units = False
        # 模拟回查 KnowledgeUnit 异常（供 Retriever 异常向上抛出用例使用）
        self.raise_get_units = False

    def list_units(self, filters=None, page=1, page_size=10):
        if self.raise_list_units:
            raise RuntimeError("db down")
        if filters and filters.get("publish_status") == "已发布":
            return list(self.published_units), len(self.published_units)
        return [], 0

    def get_unit_by_chunk_id(self, chunk_id):
        return self.units.get(chunk_id)

    def get_units_by_chunk_ids(self, chunk_ids):
        if self.raise_get_units:
            raise RuntimeError("biz_repo down")
        return [self.units[c] for c in chunk_ids if c in self.units]

    def get_material(self, material_id, version=None):
        return self.materials.get((material_id, version)) or self.materials.get((material_id, None))

    def get_section(self, section_id):
        return self.sections.get(section_id)

    def create_missed_question(self, row):
        self.missed.append(dict(row))
        return dict(row)


class FakeRetriever:
    """召回器桩：返回预置结果；可注入异常。"""

    def __init__(self, results=None, error=None, delay=0.0):
        self.results = results or []
        self.error = error
        self.delay = delay
        self.calls = []

    def retrieve(self, sub, k):
        self.calls.append((sub.text, k))
        if self.delay:
            threading.Event().wait(self.delay)
        if self.error:
            raise self.error
        return list(self.results)


class FakeFuser:
    """融合器桩（透传预设结果；默认使用真实 RRF）。"""

    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls = []

    def fuse(self, lanes):
        self.calls.append(lanes)
        if self._error:
            raise self._error
        if self._result is not None:
            return list(self._result)
        return RRFFuser().fuse(lanes)


class FakeReranker:
    """重排器桩：返回预置结果；可注入异常。"""

    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls = []

    def rerank(self, query, cands, top_n):
        self.calls.append((query.text, len(list(cands)), top_n))
        if self._error:
            raise self._error
        return list(self._result if self._result is not None else list(cands)[:top_n])


class FakeEmbeddingGateway:
    """嵌入网关桩（供真实 Retriever 用例）：embed_query 同时返回 dense 与 sparse。"""

    def embed_query(self, text):
        return {"dense": [0.1, 0.2], "sparse": {"浦东": 0.5}}


class FakeVectorStore:
    """向量库桩（供真实 Retriever 用例）：返回 Milvus 行字段（只含行字段 + score）。"""

    def __init__(self, rows=None):
        self.rows = list(rows or [{"chunk_id": "chk_1", "doc_id": "mat_1", "score": 0.9}])

    def search_dense(self, query_vector, k, filters=None):
        return list(self.rows)

    def search_sparse(self, query_sparse, k, filters=None):
        return list(self.rows)


class FakeContextBuilder:
    """上下文构建器桩：把 ranked 映射为 ContextBlock（可注入异常）。"""

    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def build(self, ranked, token_budget):
        self.calls.append((len(list(ranked)), token_budget))
        if self.error:
            raise self.error
        blocks = []
        for idx, scored in enumerate(ranked, start=1):
            chunk = scored.chunk
            blocks.append(ContextBlock(
                cid=idx,
                text=chunk.text,
                origin="上海交通指南 › 机场交通 › 第 %d 行" % idx,
                chunk_id=chunk.chunk_id,
            ))
        return blocks


class FakeGenerator:
    """生成器桩：流式回调增量并返回带 [n] 的 Answer；可注入异常/拒答。"""

    def __init__(self, text="可乘地铁 2 号线 [1]。", pieces=None, error=None, abstained=False, direct_text="直答"):
        self.text = text
        self.pieces = pieces if pieces is not None else [text]
        self.error = error
        self.abstained = abstained
        self.direct_text = direct_text
        self.calls = []

    def generate(self, query, blocks, on_delta):
        self.calls.append((query.text, len(list(blocks))))
        if self.error:
            raise self.error
        for piece in self.pieces:
            if on_delta is not None:
                on_delta(piece)
        citations = [[b.cid, b.origin] for b in blocks] if not self.abstained else []
        return Answer(text=self.text, citations=citations, abstained=self.abstained, trace_id="")

    def answer_directly(self, q):
        self.calls.append(("direct", q.text))
        return Answer(text=self.direct_text, citations=[], abstained=False, trace_id="")


def _scored(chunk_id, text="地铁 2 号线", score=0.8, source="dense", rank=1, doc_id="mat_1"):
    """构造 ScoredChunk。"""
    return ScoredChunk(
        chunk=Chunk(chunk_id=chunk_id, doc_id=doc_id, breadcrumb="上海交通指南 › 机场交通", text=text, metadata={}),
        score=score, source=source, rank=rank,
    )


def _unit(chunk_id="chk_1", status="已发布", category_code="transport"):
    """构造回查 KnowledgeUnit 字典。"""
    return {
        "chunk_id": chunk_id, "unit_id": "unit_" + chunk_id, "title": "浦东机场到市区交通",
        "content": "地铁 2 号线", "category_code": category_code, "source_material_id": "mat_1",
        "source_material_version": "v1", "publish_status": status, "breadcrumb": "上海交通指南 › 机场交通",
        "metadata": {"unit_id": "unit_" + chunk_id}, "source_locator": {"title_path": ["上海交通指南"]},
    }


def _query(text="浦东机场怎么去外滩"):
    """构造单轮 Query（无账号体系默认口径）。"""
    return Query(text=text, session_id="sess-uuid-1", user_id="anonymous", acl=["public"])


def _register_defaults(rewriter=None, router=None, dense=None, sparse=None, fuser=None,
                       reranker=None, builder=None, generator=None):
    """把一个用例所需的假组件全部注入注册表（未传的用默认假实现）。"""
    registry.register_component("rewriter", rewriter or LLMRewriter(settings=Settings({"rewrite.enabled": False})))
    registry.register_component("router", router or RuleRouter(settings=Settings()))
    registry.register_component("retrievers", dense or FakeRetriever([_scored("chk_1")]), name="dense")
    registry.register_component("retrievers", sparse or FakeRetriever([_scored("chk_1", score=0.7, source="sparse")]),
                                name="sparse")
    registry.register_component("fuser", fuser or FakeFuser())
    registry.register_component("reranker", reranker or FakeReranker())
    registry.register_component("context_builder", builder or FakeContextBuilder())
    registry.register_component("generator", generator or FakeGenerator())


@pytest.fixture()
def env():
    """每个用例：注册表清空 + 假仓储/文档库注入 + 缓存重置 + 默认配置。"""
    registry.reset_registry_for_tests()
    tracer.reset_timing_for_tests()
    repo = FakeRepo(
        units={"chk_1": _unit("chk_1")},
        materials={("mat_1", "v1"): {"material_id": "mat_1", "title": "上海交通指南"}},
    )
    store = FakeDocStore()
    set_biz_repo(repo)
    set_doc_store(store)
    set_settings(Settings())
    cache_mod.reset_for_tests()
    cache_mod.init_cache(capacity=32, enabled=False)   # 默认禁用缓存，避免串扰；缓存用例单独开启
    state = {"repo": repo, "store": store}
    yield state
    registry.reset_registry_for_tests()
    set_biz_repo(None)
    set_doc_store(None)
    reset_biz_repo_for_tests()
    reset_doc_store_for_tests()
    cache_mod.reset_for_tests()
    set_settings(Settings())
    tracer.reset_timing_for_tests()


# ======================================================================
# 主流程：meta 时机、8 步 Trace、citation 明细、先落库后返回
# ======================================================================
def test_main_flow_order_meta_trace_citation_and_persistence(env):
    """主流程：meta 在 route 后且 meta 前无 delta；ri Trace 8 步齐全；citation 明细回查；先落库后返回。"""
    retriever_dense = FakeRetriever([_scored("chk_1", score=0.9, source="dense")])
    retriever_sparse = FakeRetriever([_scored("chk_1", score=0.6, source="sparse")])
    _register_defaults(dense=retriever_dense, sparse=retriever_sparse)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_0001", trace_id="trc_0001")

    # 事件顺序：meta 先于 delta，delta 先于 citation；拒答不出现
    kinds = [e[0] for e in cbs.events]
    assert kinds[0] == "meta" and "delta" in kinds and kinds[-1] == "citation"
    m = cbs.events[0][1]
    assert m == {"trace_id": "trc_0001", "record_id": "qa_0001", "strategy": "retrieve",
                 "lanes": ["dense", "sparse"], "cached": False}

    # QueryResult 字段
    assert result.trace_id == "trc_0001" and result.record_id == "qa_0001"
    assert result.strategy == "retrieve" and result.cached is False
    assert result.abstained is False and result.hit_material is True
    assert result.message is None and result.error is None and result.persisted is True
    assert result.answer.text == "可乘地铁 2 号线 [1]。"
    assert result.answer.citations == [[1, "上海交通指南 › 机场交通 › 第 1 行"]]
    assert result.answer.abstained is False and result.answer.trace_id == "trc_0001"

    # citation 明细（由 query_pipeline 经 biz_repo 回查组装）
    assert result.citations_detail == [{
        "cid": 1, "origin": "上海交通指南 › 机场交通 › 第 1 行", "chunk_id": "chk_1",
        "material_title": "上海交通指南", "unit_title": "浦东机场到市区交通", "text": "地铁 2 号线",
    }]
    citation_events = [e[1] for e in cbs.events if e[0] == "citation"]
    assert len(citation_events) == 1 and citation_events[0] == result.citations_detail

    # Trace 8 步：rewrite/route/recall:dense/recall:sparse/fuse/rerank/context/generate
    trace = env["store"].traces[-1]
    steps = [ev.step for ev in trace.events]
    assert steps == ["rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context", "generate"]
    for ev in trace.events:
        assert isinstance(ev.input, dict) and isinstance(ev.output, dict)
        assert isinstance(ev.elapsed_ms, int) and ev.elapsed_ms >= 0
        assert ev.error is None
    # rerank.enabled=false（P0 默认）→ rerank 记 skipped=true
    rerank_ev = [ev for ev in trace.events if ev.step == "rerank"][0]
    assert rerank_ev.output.get("skipped") is True

    # QaRecord 落库（字段按数据实体 5.6）
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["record_id"] == "qa_0001" and rec["question"] == "浦东机场怎么去外滩"
    assert rec["query"] == {"text": "浦东机场怎么去外滩", "session_id": "sess-uuid-1",
                            "user_id": "anonymous", "acl": ["public"]}
    assert rec["answer"]["text"] == result.answer.text
    assert rec["answer"]["abstained"] is False and rec["answer"]["trace_id"] == "trc_0001"
    assert rec["hit_material"] is True and rec["citation_count"] == 1
    assert rec["trace_id"] == "trc_0001" and rec["asked_at"] and rec["created_at"]
    # 先写 QaRecord 再写 Trace（落库顺序）
    assert [w[0] for w in env["store"].writes] == ["qa", "trace"]
    # 未写 MissedQuestion
    assert env["repo"].missed == []
    # 耗时统计已更新
    stats = tracer.get_timing_stats()
    assert stats["count"] == 1 and stats["total_ms"] >= 0


def test_meta_before_delta_and_delta_forwarded(env):
    """meta 必须在 route 完成后（route 执行过才发 meta）；生成增量经 on_delta 透传。"""
    order = []

    class OrderedRouter:
        def route(self, q, subs):
            order.append("route")
            return RoutePlan(strategy="retrieve", lanes=["dense", "sparse"], k_per_lane=20, top_n=5, token_budget=4000)

    class OrderedGenerator(FakeGenerator):
        def generate(self, query, blocks, on_delta):
            order.append("generate")
            on_delta("第一段 ")
            on_delta("第二段 [1]")
            return Answer(text="第一段 第二段 [1]", citations=[[1, blocks[0].origin]], abstained=False, trace_id="")

    _register_defaults(router=OrderedRouter(), generator=OrderedGenerator())
    cbs = FakeCallbacks()
    query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert order == ["route", "generate"]
    # meta 在 delta 前
    kinds = [e[0] for e in cbs.events]
    assert kinds.index("meta") < kinds.index("delta")
    deltas = [e[1] for e in cbs.events if e[0] == "delta"]
    assert deltas == ["第一段 ", "第二段 [1]"]


def test_callbacks_none_tolerated(env):
    """callbacks 为 None 或缺回调方法时跳过（不报错）。"""
    _register_defaults()
    result = query_pipeline.ask(_query(), None, record_id="qa_1", trace_id="trc_1")
    assert result.abstained is False and result.error is None

    class PartialCallbacks:
        def on_meta(self, meta):
            self.meta = meta

    partial = PartialCallbacks()
    result2 = query_pipeline.ask(_query("另一个问题"), partial, record_id="qa_2", trace_id="trc_2")
    assert partial.meta["trace_id"] == "trc_2" and result2.error is None


# ======================================================================
# 单路失败局部化 / 两路 5005
# ======================================================================
def test_single_lane_failure_is_localized(env):
    """单路召回失败：丢该路并在 recall:dense 记 error，另一路继续并正常作答。"""
    dense = FakeRetriever(error=GatewayError(5005, "dense 不可用"))
    sparse = FakeRetriever([_scored("chk_1", score=0.6, source="sparse")])
    _register_defaults(dense=dense, sparse=sparse)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.abstained is False and result.error is None
    assert result.hit_material is True
    trace = env["store"].traces[-1]
    steps = {ev.step: ev for ev in trace.events}
    assert steps["recall:dense"].error is not None and steps["recall:dense"].error == "GatewayError"
    assert steps["recall:sparse"].error is None
    assert steps["recall:sparse"].output["results"][0]["chunk"]["chunk_id"] == "chk_1"
    # 8 步轨迹仍完整
    assert [ev.step for ev in trace.events] == [
        "rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context", "generate"]


def test_both_lanes_fail_returns_5005_and_no_missed(env):
    """两路都异常 → error={code:5005}；不写 MissedQuestion；仍写 QaRecord/Trace。"""
    _register_defaults(
        dense=FakeRetriever(error=GatewayError(5005, "dense down")),
        sparse=FakeRetriever(error=GatewayError(5005, "sparse down")),
    )
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is not None and result.error["code"] == 5005
    assert result.abstained is True and result.answer.abstained is True
    assert result.answer.citations == [] and result.citations_detail == []
    assert result.hit_material is False
    assert env["repo"].missed == []                 # 依赖失败不写未命中
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["answer"]["abstained"] is True and rec["answer"]["citations"] == []
    trace = env["store"].traces[-1]
    steps = {ev.step: ev for ev in trace.events}
    assert steps["recall:dense"].error and steps["recall:sparse"].error
    assert "citation" not in [e[0] for e in cbs.events]


# ======================================================================
# 降级：改写失败 / 重排失败 / Router 异常
# ======================================================================
def test_rewrite_failure_falls_back_to_original_question(env):
    """改写失败：回退原问题（SubQuery origin=original），rewrite 记 error，不向前端报错。"""
    class BrokenRewriter:
        def rewrite(self, q):
            raise RuntimeError("rewrite down")

    dense = FakeRetriever([_scored("chk_1", score=0.9)])
    _register_defaults(rewriter=BrokenRewriter(), dense=dense, sparse=FakeRetriever([]))
    result = query_pipeline.ask(_query("浦东机场怎么去外滩"), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.error is None and result.abstained is False
    # 召回用的子查询为原问题
    assert dense.calls[0][0] == "浦东机场怎么去外滩"
    trace = env["store"].traces[-1]
    rw = [ev for ev in trace.events if ev.step == "rewrite"][0]
    assert rw.error == "RuntimeError" and rw.output["subs"][0]["origin"] == "original"
    assert rw.output["subs"][0]["text"] == "浦东机场怎么去外滩"


def test_rerank_failure_degrades_to_fused_order(env):
    """重排启用但失败：降级为融合序（取前 top_n），rerank 记 error。"""
    set_settings(Settings({"rerank.enabled": True}))
    reranker = FakeReranker(error=GatewayError(5005, "rerank 未启用"))
    generator = FakeGenerator()
    _register_defaults(reranker=reranker, generator=generator)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is None and result.abstained is False
    trace = env["store"].traces[-1]
    rr = [ev for ev in trace.events if ev.step == "rerank"][0]
    assert rr.error == "GatewayError"
    assert rr.output.get("degraded") is True and rr.output.get("skipped") is False
    # 使用融合序第 1 条（chk_1）
    assert generator.calls[0][1] == 1


def test_router_exception_or_invalid_plan_falls_back_to_retrieve(env):
    """Router 异常或返回非法 RoutePlan：回退默认 retrieve（lanes/d12 参数）并在 route 记 error。"""
    class BrokenRouter:
        def route(self, q, subs):
            raise RuntimeError("router down")

    dense = FakeRetriever([_scored("chk_1", score=0.9)])
    _register_defaults(router=BrokenRouter(), dense=dense)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is None and result.strategy == "retrieve"
    m = cbs.events[0][1]
    assert m["strategy"] == "retrieve" and m["lanes"] == ["dense", "sparse"]
    trace = env["store"].traces[-1]
    route_ev = [ev for ev in trace.events if ev.step == "route"][0]
    assert route_ev.error == "RuntimeError"
    # 回退的 RoutePlan 用 D12 默认参数
    rp = route_ev.output["route_plan"]
    assert (rp["strategy"], rp["lanes"], rp["k_per_lane"], rp["top_n"], rp["token_budget"]) == (
        "retrieve", ["dense", "sparse"], 20, 5, 4000)

    # 非法 RoutePlan（strategy 不在枚举 / lanes 为空）
    class InvalidRouter:
        def route(self, q, subs):
            return RoutePlan(strategy="bogus", lanes=[], k_per_lane=0, top_n=0, token_budget=0)

    registry.register_component("router", InvalidRouter())
    result2 = query_pipeline.ask(_query("另一个问题"), FakeCallbacks(), record_id="qa_2", trace_id="trc_2")
    assert result2.error is None and result2.strategy == "retrieve"
    trace2 = env["store"].traces[-1]
    route_ev2 = [ev for ev in trace2.events if ev.step == "route"][0]
    assert route_ev2.error == "ValueError"


# ======================================================================
# RRF k=60（真实 Fuser）
# ======================================================================
def test_rrf_k60_in_pipeline(env):
    """编排使用真实 RRF 融合器（k=60，只用名次）：双路命中 chk_1 融合分最高。"""
    dense = FakeRetriever([_scored("chk_1", score=0.99, rank=1), _scored("chk_2", score=0.10, rank=2)])
    sparse = FakeRetriever([_scored("chk_2", score=0.20, rank=1, source="sparse"),
                            _scored("chk_3", score=0.30, rank=2, source="sparse")])
    _register_defaults(dense=dense, sparse=sparse, fuser=FakeFuser())
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    trace = env["store"].traces[-1]
    fuse_ev = [ev for ev in trace.events if ev.step == "fuse"][0]
    fused = fuse_ev.output["fused"]
    by_id = {s["chunk"]["chunk_id"]: s for s in fused}
    # chk_2：dense#2 + sparse#1 → 1/62 + 1/61 最高
    assert abs(by_id["chk_2"]["score"] - (1 / 62 + 1 / 61)) < 1e-12
    assert abs(by_id["chk_1"]["score"] - 1 / 61) < 1e-12
    assert all(s["source"] == "fused" for s in fused)
    assert [s["rank"] for s in fused] == [1, 2, 3]
    assert result.error is None


# ======================================================================
# 生成失败 5004 与落库失败 persisted=false
# ======================================================================
def test_generation_failure_5004_no_missed_question(env):
    """生成失败：error 5004、answer.abstained=true、text=""、不写 MissedQuestion，仍写 QaRecord/Trace。"""
    _register_defaults(generator=FakeGenerator(error=GatewayError(5004, "大模型调用失败")))
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is not None and result.error["code"] == 5004
    assert result.abstained is True
    assert result.answer.abstained is True and result.answer.text == "" and result.answer.citations == []
    assert result.hit_material is True          # 有候选（默认口径）
    assert result.citations_detail == [] and result.message is None
    # 不写 MissedQuestion、不回调 citation
    assert env["repo"].missed == []
    assert "citation" not in [e[0] for e in cbs.events]
    # 仍写 QaRecord 与 Trace（generate 记 error）
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["answer"]["abstained"] is True and rec["answer"]["text"] == "" and rec["citation_count"] == 0
    trace = env["store"].traces[-1]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.error == "GatewayError"


def test_dependency_failure_in_generation_maps_5005(env):
    """生成 GatewayError(5005) → error 5005（依赖不可用）。"""
    _register_defaults(generator=FakeGenerator(error=GatewayError(5005, "依赖不可用")))
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.error["code"] == 5005


def test_persistence_failure_sets_persisted_false_and_does_not_rollback(env):
    """落库失败：回答仍完整返回、persisted=false、不阻塞；未落库的 records 数为 0。"""
    env["store"].fail_qa = True
    env["store"].fail_trace = True
    _register_defaults()
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.persisted is False
    assert result.error is None and result.abstained is False
    assert result.answer.text == "可乘地铁 2 号线 [1]。"
    assert [e[0] for e in cbs.events][-1] == "citation"


def test_unexpected_exception_returns_4005(env):
    """未预期内部异常兜底 → error={code:4005}，不写 MissedQuestion。"""
    _register_defaults(builder=FakeContextBuilder(error=RuntimeError("boom")))
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is not None and result.error["code"] == 4005
    assert result.abstained is True and result.answer.citations == []
    assert env["repo"].missed == []
    assert "citation" not in [e[0] for e in cbs.events]


# ======================================================================
# 拒答：strategy=abstain 短路 / 无候选 / 低于阈值
# ======================================================================
def test_strategy_abstain_short_circuits_with_3_step_trace(env):
    """strategy=abstain：不进入召回/生成；Trace 只记 rewrite/route/generate 3 步；写 MissedQuestion。"""
    dense = FakeRetriever([_scored("chk_1", score=0.9)])
    sparse = FakeRetriever([_scored("chk_1", score=0.9)])
    generator = FakeGenerator()
    _register_defaults(router=RuleRouter(strategy="abstain", settings=Settings()), dense=dense,
                       sparse=sparse, generator=generator)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query("帮我订机票"), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.abstained is True and result.hit_material is False
    assert result.answer.abstained is True and result.answer.citations == []
    assert result.message == {"type": "资料不足", "text": result.answer.text}
    assert result.message["text"] == result.answer.text
    assert result.citations_detail == [] and result.error is None
    assert dense.calls == [] and sparse.calls == [] and generator.calls == []
    assert "citation" not in [e[0] for e in cbs.events]
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]
    # MissedQuestion 按默认口径写入（reason_type=资料不足，category_code 为空）
    assert len(env["repo"].missed) == 1
    mq = env["repo"].missed[0]
    assert mq["reason_type"] == "资料不足" and mq["qa_record_id"] == "qa_1"
    assert mq["question"] == "帮我订机票" and mq["category_code"] is None
    assert mq["missed_id"].startswith("missed_") and mq["asked_at"] and mq["created_at"]
    # QaRecord 仍写
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["answer"]["abstained"] is True and rec["citation_count"] == 0 and rec["hit_material"] is False


def test_no_candidate_abstain_hit_material_false(env):
    """无召回候选：拒答（hit_material=false）、8 步 Trace 仍完整、message=资料不足、写 MissedQuestion。"""
    _register_defaults(dense=FakeRetriever([]), sparse=FakeRetriever([]))
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.abstained is True and result.hit_material is False
    assert result.answer.citations == [] and result.citations_detail == []
    assert result.message["type"] == "资料不足"
    assert "citation" not in [e[0] for e in cbs.events]
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == [
        "rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context", "generate"]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.output["abstain"]["reason"] == "no_candidate"
    assert len(env["repo"].missed) == 1
    assert env["repo"].missed[0]["category_code"] is None


def test_below_threshold_abstain_hit_material_true_and_category_code(env):
    """最高分低于阈值（0.25）：拒答但 hit_material=true；category_code 取最高分命中单元分类。"""
    set_settings(Settings({"abstain.threshold": 0.25, "abstain.score_source": "dense_max"}))
    # dense 最高 0.2 < 0.25（虽然 RRF 融合分 ~0.016 远低于 0.25，阈值不得对融合分比较）
    dense = FakeRetriever([_scored("chk_1", score=0.2, source="dense")])
    sparse = FakeRetriever([_scored("chk_1", score=0.1, source="sparse")])
    _register_defaults(dense=dense, sparse=sparse)
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.abstained is True and result.hit_material is True
    assert result.message["type"] == "资料不足"
    assert result.citations_detail == []
    trace = env["store"].traces[-1]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.output["abstain"]["reason"] == "below_threshold"
    assert gen_ev.output["abstain"]["threshold"] == 0.25
    assert gen_ev.output["abstain"]["best_score"] == 0.2
    mq = env["repo"].missed[0]
    assert mq["category_code"] == "transport"
    assert mq["reason_type"] == "资料不足"


def test_threshold_does_not_compare_rrf_fused_score(env):
    """阈值不看 RRF 融合分：dense 最高分 0.9 ≥ 0.25 即正常回答（即使 fusion score≈0.03）。"""
    set_settings(Settings({"abstain.threshold": 0.25, "abstain.score_source": "dense_max"}))
    _register_defaults(dense=FakeRetriever([_scored("chk_1", score=0.9)]),
                       sparse=FakeRetriever([_scored("chk_1", score=0.8, source="sparse")]))
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.abstained is False and result.error is None


def test_score_source_rerank_uses_rerank_score(env):
    """abstain.score_source=rerank 且启用重排：阈值作用于重排分（rerank 分 < 阈值 → 拒答）。"""
    set_settings(Settings({"abstain.threshold": 0.25, "abstain.score_source": "rerank", "rerank.enabled": True}))
    # dense 相似度高（0.9）但重排分 0.1 < 0.25 → 拒答
    reranker = FakeReranker(result=[_scored("chk_1", score=0.1, source="fused", rank=1)])
    _register_defaults(reranker=reranker, dense=FakeRetriever([_scored("chk_1", score=0.9)]))
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.abstained is True and result.hit_material is True
    trace = env["store"].traces[-1]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.output["abstain"]["best_score"] == 0.1


def test_score_source_rerank_when_rerank_fails_falls_back_to_dense_max(env):
    """score_source=rerank 但重排失败降级：不得用 RRF 融合分（≈0.016）比较阈值，应走 dense_max 正常作答。"""
    set_settings(Settings({"abstain.threshold": 0.25, "abstain.score_source": "rerank", "rerank.enabled": True}))
    # 重排抛异常 → 降级为融合序（ranked[0].score 为 RRF 融合分 ≈1/61）；dense 相似度 0.9 ≥ 0.25 应正常回答
    reranker = FakeReranker(error=GatewayError(5005, "rerank 不可用"))
    generator = FakeGenerator()
    _register_defaults(
        reranker=reranker, generator=generator,
        dense=FakeRetriever([_scored("chk_1", score=0.9, source="dense")]),
        sparse=FakeRetriever([_scored("chk_1", score=0.8, source="sparse")]),
    )
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    # 不触发阈值拒答，正常生成结束
    assert result.error is None and result.abstained is False
    assert len(generator.calls) == 1
    assert result.answer.text == "可乘地铁 2 号线 [1]。"
    assert "citation" in [e[0] for e in cbs.events]
    # rerank 事件 error 非空（降级记录）
    trace = env["store"].traces[-1]
    rr_ev = [ev for ev in trace.events if ev.step == "rerank"][0]
    assert rr_ev.error == "GatewayError" and rr_ev.output.get("degraded") is True


# ======================================================================
# Retriever 异常向上抛出（不再吞成空结果）
# ======================================================================
def test_retriever_biz_repo_error_both_lanes_returns_5005_no_missed(env):
    """真实 Retriever 的 get_units_by_chunk_ids 抛错 + dense/sparse 两路都抛 → error 5005、不写 MissedQuestion。"""
    from rag.components.retriever import DenseRetriever, SparseRetriever

    env["repo"].raise_get_units = True   # 回查 KnowledgeUnit 异常：Retriever 应向上抛出
    dense = DenseRetriever(embedding_gateway=FakeEmbeddingGateway(), vector_store=FakeVectorStore(),
                           biz_repo=env["repo"])
    sparse = SparseRetriever(embedding_gateway=FakeEmbeddingGateway(), vector_store=FakeVectorStore(),
                             biz_repo=env["repo"])
    _register_defaults(dense=dense, sparse=sparse)
    cbs = FakeCallbacks()
    result = query_pipeline.ask(_query(), cbs, record_id="qa_1", trace_id="trc_1")
    assert result.error is not None and result.error["code"] == 5005
    assert result.abstained is True and result.hit_material is False
    assert env["repo"].missed == []                 # 依赖失败不写 MissedQuestion
    trace = env["store"].traces[-1]
    steps = {ev.step: ev for ev in trace.events}
    assert steps["recall:dense"].error == "RuntimeError"
    assert steps["recall:sparse"].error == "RuntimeError"


def test_retriever_biz_repo_error_single_lane_uses_other_lane(env):
    """仅 dense 路回查抛错 → 该路丢、recall:dense 记 error；用 sparse 结果正常回答。"""
    from rag.components.retriever import DenseRetriever

    env["repo"].raise_get_units = True
    dense = DenseRetriever(embedding_gateway=FakeEmbeddingGateway(), vector_store=FakeVectorStore(),
                           biz_repo=env["repo"])
    sparse = FakeRetriever([_scored("chk_1", score=0.7, source="sparse")])
    generator = FakeGenerator()
    _register_defaults(dense=dense, sparse=sparse, generator=generator)
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.error is None and result.abstained is False
    assert len(generator.calls) == 1
    trace = env["store"].traces[-1]
    steps = {ev.step: ev for ev in trace.events}
    assert steps["recall:dense"].error == "RuntimeError"
    assert steps["recall:sparse"].error is None


# ======================================================================
# 耗时统计补记：生成器自报拒答 / direct 两分支 / 缓存回放
# ======================================================================
def test_timing_recorded_for_generator_self_abstain_direct_and_cache_replay(env):
    """耗时统计在各收尾分支（生成器自报拒答、direct、缓存回放）均会更新 count。"""

    class DirectRouter:
        """直答路由桩（本期不启用，仅用于覆盖 _short_circuit_direct 两分支的耗时统计）。"""

        def route(self, q, subs):
            return RoutePlan(strategy="direct", lanes=["dense", "sparse"], k_per_lane=20,
                             top_n=5, token_budget=4000)

    # 1) 生成器自报拒答
    _register_defaults(generator=FakeGenerator(text="资料不足提示", abstained=True))
    result = query_pipeline.ask(_query("问题一"), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.abstained is True
    assert tracer.get_timing_stats()["count"] == 1

    # 2) direct 正常分支（枚举保留，由路由返回 strategy=direct 触发）
    _register_defaults(router=DirectRouter(), generator=FakeGenerator())
    result2 = query_pipeline.ask(_query("问题二"), FakeCallbacks(), record_id="qa_2", trace_id="trc_2")
    assert result2.abstained is False and result2.strategy == "direct"
    assert tracer.get_timing_stats()["count"] == 2

    # 2b) direct 拒答分支
    class DirectAbstainGenerator(FakeGenerator):
        """直答返回拒答的生成器桩（覆盖 direct 拒答分支）。"""

        def answer_directly(self, q):
            self.calls.append(("direct", q.text))
            return Answer(text="资料不足提示", citations=[], abstained=True, trace_id="")

    _register_defaults(router=DirectRouter(), generator=DirectAbstainGenerator())
    result3 = query_pipeline.ask(_query("问题三"), FakeCallbacks(), record_id="qa_3", trace_id="trc_3")
    assert result3.abstained is True and result3.strategy == "direct"
    assert tracer.get_timing_stats()["count"] == 3

    # 3) 缓存命中回放同样计入耗时统计
    cache_mod.init_cache(capacity=32, enabled=True)
    _register_defaults(generator=FakeGenerator())
    first = query_pipeline.ask(_query("缓存问题"), FakeCallbacks(), record_id="qa_4", trace_id="trc_4")
    assert first.cached is False and tracer.get_timing_stats()["count"] == 4
    second = query_pipeline.ask(_query("缓存问题"), FakeCallbacks(), record_id="qa_5", trace_id="trc_5")
    assert second.cached is True and tracer.get_timing_stats()["count"] == 5


# ======================================================================
# 缓存命中回放
# ======================================================================
def test_cache_hit_replays_without_route_or_recall(env):
    """缓存命中：meta(cached=true) → delta → citation → done；不执行 route/召回/生成；新 QaRecord；Trace 8 步 cached。"""
    cache_mod.init_cache(capacity=32, enabled=True)
    dense = FakeRetriever([_scored("chk_1", score=0.9)])
    sparse = FakeRetriever([_scored("chk_1", score=0.7, source="sparse")])
    generator = FakeGenerator()
    _register_defaults(dense=dense, sparse=sparse, generator=generator)
    cbs1 = FakeCallbacks()
    first = query_pipeline.ask(_query(), cbs1, record_id="qa_1", trace_id="trc_1")
    assert first.cached is False and first.error is None
    dense_calls_after_first = len(dense.calls)
    sparse_calls_after_first = len(sparse.calls)
    generator_calls_after_first = len(generator.calls)

    # 第二次同问题：命中缓存
    cbs2 = FakeCallbacks()
    second = query_pipeline.ask(_query(), cbs2, record_id="qa_2", trace_id="trc_2")
    assert second.cached is True and second.strategy == "retrieve"
    # 未执行 route/召回/生成：retriever/generator 调用次数不增加
    assert len(dense.calls) == dense_calls_after_first
    assert len(sparse.calls) == sparse_calls_after_first
    assert len(generator.calls) == generator_calls_after_first
    # 回放事件：meta(cached=true) → delta → citation
    assert cbs2.events[0][0] == "meta" and cbs2.events[0][1]["cached"] is True
    assert cbs2.events[0][1]["trace_id"] == "trc_2" and cbs2.events[0][1]["record_id"] == "qa_2"
    deltas = [e[1] for e in cbs2.events if e[0] == "delta"]
    assert deltas == [first.answer.text]
    assert cbs2.events[-1][0] == "citation"
    assert cbs2.events[-1][1] == first.citations_detail
    # 仍写一条新 QaRecord（新 record_id/trace_id）
    assert len(env["store"].qa_records) == 2
    rec2 = env["store"].qa_records[1]
    assert rec2["record_id"] == "qa_2" and rec2["trace_id"] == "trc_2"
    # 新 Trace 复用快照 events（8 步）并标注 cached=true
    trace2 = env["store"].traces[-1]
    assert trace2.trace_id == "trc_2"
    assert [ev.step for ev in trace2.events] == [
        "rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context", "generate"]
    assert all(ev.output.get("cached") is True for ev in trace2.events)


def test_cache_unavailable_degrades_to_direct_query(env):
    """缓存不可用（未初始化/读取异常）：降级直查，正常回答。"""
    cache_mod.reset_for_tests()   # 不初始化缓存
    _register_defaults()
    result = query_pipeline.ask(_query(), FakeCallbacks(), record_id="qa_1", trace_id="trc_1")
    assert result.error is None and result.abstained is False
    # 版本快照读取失败（仓储异常）也降级：跳过缓存读写，仍正常回答
    env["repo"].raise_list_units = True
    result2 = query_pipeline.ask(_query("新问题"), FakeCallbacks(), record_id="qa_2", trace_id="trc_2")
    assert result2.error is None and result2.abstained is False
