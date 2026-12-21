# -*- coding: utf-8 -*-
"""问答业务规则单测（模块 4 · tests/test_qa_rules.py）。

不连真实 Milvus/MongoDB/MinIO/LLM/网络：喂假组件/假仓储/假文档库/假 ask。
覆盖（模块 4 SPEC v1.3 §7.3 / §7.4）：
  - 正文 [n] 与 citations / ContextBlock.cid 一一对应；引用只来自本次 ContextBlock
    （未使用的资料不出现在 citation 明细）；citation 按 cid 升序；
  - 每次请求 trace_id / record_id / session_id 都不同，单轮不携带上轮上下文；
  - 缓存命中（meta.cached=true）的事件回放结构与 T13 落库口径（新 QaRecord、Trace 8 步 cached）；
  - 生成失败不写 MissedQuestion（结合假 repo 断言 create_missed_question 未被调用）。
"""
import json

import pytest
from fastapi.testclient import TestClient

from rag.api import routes_qa
from rag.api.app import create_app
from rag.components.fuser import RRFFuser
from rag.components.rewriter import LLMRewriter
from rag.components.router import RuleRouter
from rag.contracts.models import (
    Answer,
    Chunk,
    ContextBlock,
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
# 假实现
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
    """业务库桩：回查资料/单元，记录 MissedQuestion 写入次数。"""

    def __init__(self, units=None, materials=None):
        self.units = dict(units or {})
        self.materials = dict(materials or {})
        self.missed = []

    def list_units(self, filters=None, page=1, page_size=10):
        return [], 0

    def get_unit_by_chunk_id(self, chunk_id):
        return self.units.get(chunk_id)

    def get_units_by_chunk_ids(self, chunk_ids):
        return [self.units[c] for c in chunk_ids if c in self.units]

    def get_material(self, material_id, version=None):
        return self.materials.get((material_id, version)) or self.materials.get((material_id, None))

    def create_missed_question(self, row):
        self.missed.append(dict(row))
        return dict(row)


class FakeRetriever:
    """召回器桩。"""

    def __init__(self, results=None):
        self.results = results or []

    def retrieve(self, sub, k):
        return list(self.results)


class FakeFuser:
    """融合器桩（真实 RRF）。"""

    def __init__(self):
        self._rrf = RRFFuser()

    def fuse(self, lanes):
        return self._rrf.fuse(lanes)


class FakeReranker:
    """重排桩（透传）。"""

    def rerank(self, query, cands, top_n):
        return list(cands)[:top_n]


class FakeContextBuilder:
    """上下文构建器桩：按 ranked 生成 ContextBlock（cid 从 1 递增）。"""

    def build(self, ranked, token_budget):
        return [
            ContextBlock(cid=idx, text=s.chunk.text, origin=s.chunk.breadcrumb,
                         chunk_id=s.chunk.chunk_id)
            for idx, s in enumerate(ranked, start=1)
        ]


class FakeGenerator:
    """生成器桩：流式回调 delta，返回带 [n] 的 Answer；可注入异常。"""

    def __init__(self, chunks=None, error=None, text=None):
        self.chunks = chunks or ["可乘地铁 2 号线 [1]。"]
        self.error = error
        self.text = text

    def generate(self, query, blocks, on_delta):
        if self.error:
            raise self.error
        for piece in self.chunks:
            if on_delta:
                on_delta(piece)
        text = self.text if self.text is not None else "".join(self.chunks)
        citations = [[b.cid, b.origin] for b in blocks]
        return Answer(text=text, citations=citations, abstained=False, trace_id="")

    def answer_directly(self, q):
        return Answer(text="直答", citations=[], abstained=False, trace_id="")


def _scored(chunk_id="chk_1", text="地铁 2 号线", source="dense", score=0.8, rank=1):
    """构造 ScoredChunk。"""
    return ScoredChunk(
        chunk=Chunk(chunk_id=chunk_id, doc_id="mat_" + chunk_id, breadcrumb="上海交通指南 › 交通 › 第 3 行",
                    text=text, metadata={}),
        score=score, source=source, rank=rank,
    )


def _unit(chunk_id="chk_1", title="浦东机场到市区交通", category="transport"):
    """构造 KnowledgeUnit 回查字典。"""
    return {
        "chunk_id": chunk_id, "unit_id": "unit_" + chunk_id, "title": title,
        "content": "地铁 2 号线", "category_code": category, "source_material_id": "mat_" + chunk_id,
        "source_material_version": "v1", "publish_status": "已发布", "breadcrumb": "上海交通指南 › 交通 › 第 3 行",
        "metadata": {"unit_id": "unit_" + chunk_id}, "source_locator": {},
    }


def _register_defaults(dense=None, sparse=None, generator=None):
    """向注册表注入假组件（rewriter 直通）。"""
    registry.register_component("rewriter", LLMRewriter(settings=Settings({"rewrite.enabled": False})))
    registry.register_component("router", RuleRouter(settings=Settings()))
    registry.register_component("retrievers", dense or FakeRetriever([_scored("chk_1")]), name="dense")
    registry.register_component("retrievers", sparse or FakeRetriever([]), name="sparse")
    registry.register_component("fuser", FakeFuser())
    registry.register_component("reranker", FakeReranker())
    registry.register_component("context_builder", FakeContextBuilder())
    registry.register_component("generator", generator or FakeGenerator())


@pytest.fixture()
def env():
    """每个用例：重置注册表/仓储/文档库/缓存/配置，准备两个已发布+一个未使用单元。"""
    registry.reset_registry_for_tests()
    tracer.reset_timing_for_tests()
    repo = FakeRepo(
        units={
            "chk_1": _unit("chk_1", "浦东机场到市区交通", "transport"),
            "chk_2": _unit("chk_2", "机场大巴线路", "transport"),
            "chk_unused": _unit("chk_unused", "未使用资料单元", "food"),
        },
        materials={
            ("mat_chk_1", "v1"): {"material_id": "mat_chk_1", "title": "上海交通指南"},
            ("mat_chk_2", "v1"): {"material_id": "mat_chk_2", "title": "上海交通指南"},
            ("mat_chk_unused", "v1"): {"material_id": "mat_chk_unused", "title": "未使用资料"},
        },
    )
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
    tracer.reset_timing_for_tests()


class _Callbacks:
    """回调记录器。"""

    def __init__(self):
        self.events = []

    def on_meta(self, meta):
        self.events.append(("meta", meta))

    def on_delta(self, text):
        self.events.append(("delta", text))

    def on_citation(self, citations):
        self.events.append(("citation", citations))


def _ask(text="浦东机场怎么去外滩", record_id="qa_0001", trace_id="trc_0001", callbacks=None):
    """调用查询链入口（Query 字段按单轮无账号默认口径）。"""
    return query_pipeline.ask(
        Query(text=text, session_id="sess-1", user_id="anonymous", acl=["public"]),
        callbacks or _Callbacks(),
        record_id=record_id, trace_id=trace_id,
    )


# ======================================================================
# 引用一致性：正文 [n] 与 citations / ContextBlock.cid 一一对应；仅来自本次 ContextBlock
# ======================================================================
def test_citations_correspond_to_context_blocks_and_exclude_unused_material(env):
    """[n] 与 citations 的 cid 一一对应；citation 明细只来自本次 ContextBlock（未使用单元不出现）。"""
    chunks = ["从浦东机场可乘地铁 2 号线 [1]进入市区。", "也可乘机场大巴 [2]。"]
    generator = FakeGenerator(chunks=chunks)
    _register_defaults(
        dense=FakeRetriever([_scored("chk_1"), _scored("chk_2", source="dense", rank=2)]),
        sparse=FakeRetriever([_scored("chk_1", source="sparse", rank=1)]),
        generator=generator,
    )
    r = _ask()
    assert r.error is None and r.abstained is False
    # 引用明细按 cid 升序、仅含本次实际使用的 2 个 ContextBlock
    assert [d["cid"] for d in r.citations_detail] == [1, 2]
    assert [d["chunk_id"] for d in r.citations_detail] == ["chk_1", "chk_2"]
    assert all(d["chunk_id"] != "chk_unused" for d in r.citations_detail)
    assert [d["material_title"] for d in r.citations_detail] == ["上海交通指南", "上海交通指南"]
    assert [d["unit_title"] for d in r.citations_detail] == ["浦东机场到市区交通", "机场大巴线路"]
    # Answer.citations 与 ContextBlock.cid 一一对应
    assert [c[0] for c in r.answer.citations] == [1, 2]
    assert [c[1] for c in r.answer.citations] == [d["origin"] for d in r.citations_detail]
    # 正文中的 [n] 全部能在 citations 中找到
    import re
    cited = sorted({int(x) for x in re.findall(r"\[(\d+)\]", r.answer.text)})
    assert cited == [c[0] for c in r.answer.citations]
    # Trace generate 步骤记录一致性检测
    trace = env["store"].traces[-1]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.output["consistency"]["cited"] == [1, 2]
    assert gen_ev.output["consistency"]["missing"] == []


def test_consistent_detection_reports_missing_citation_without_rewriting(env):
    """T8 默认口径：正文引用越界只检测记录（missing 标记），不改写流式正文、不转 abstained。"""
    generator = FakeGenerator(chunks=["回答 [1] 与 [3]。"])
    _register_defaults(dense=FakeRetriever([_scored("chk_1")]), sparse=FakeRetriever([]), generator=generator)
    r = _ask()
    assert r.abstained is False and r.answer.text == "回答 [1] 与 [3]。"
    trace = env["store"].traces[-1]
    gen_ev = [ev for ev in trace.events if ev.step == "generate"][0]
    assert gen_ev.output["consistency"]["cited"] == [1, 3]
    assert gen_ev.output["consistency"]["missing"] == [3]


# ======================================================================
# 单轮独立：每次请求 trace_id/record_id/session_id 都不同、不带上一轮上下文
# ======================================================================
def _settings(tmp_path, **extra):
    """测试用配置：SQLite/日志写临时目录。"""
    values = {
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    }
    values.update(extra)
    return Settings(values)


def test_each_request_has_new_ids_and_no_carryover(tmp_path, monkeypatch):
    """同一问题连续两次 POST /api/qa/ask：trace_id/record_id/session_id 均不同；Query.text 为本次问题。"""
    cache_mod.reset_for_tests()
    seen = []

    def fake_ask(query, callbacks=None, *, record_id="", trace_id=""):
        seen.append({"query": query, "record_id": record_id, "trace_id": trace_id})
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id, "strategy": "retrieve",
                           "lanes": ["dense", "sparse"], "cached": False})
        callbacks.on_delta("回答")
        return query_pipeline.QueryResult(
            answer=Answer(text="回答", citations=[], abstained=False, trace_id=trace_id),
            abstained=False, hit_material=False, persisted=True,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False, error=None,
        )

    monkeypatch.setattr(routes_qa.query_pipeline, "ask", fake_ask)
    app = create_app(settings=_settings(tmp_path), static_dir=str(tmp_path / "no_static"))
    with TestClient(app) as client:
        first = client.post("/api/qa/ask", json={"question": "第一个问题"})
        second = client.post("/api/qa/ask", json={"question": "第二个问题"})
    assert first.status_code == 200 and second.status_code == 200
    assert len(seen) == 2
    # 每次请求全新 ID（trace_id / record_id / session_id 两两不同）
    assert seen[0]["trace_id"] != seen[1]["trace_id"]
    assert seen[0]["record_id"] != seen[1]["record_id"]
    assert seen[0]["query"].session_id != seen[1]["query"].session_id
    # 单轮：第二次只携带本次问题，不携带上一轮上下文
    assert seen[1]["query"].text == "第二个问题"
    assert "第一个问题" not in seen[1]["query"].text
    # 每次请求 Query 口径一致
    for item in seen:
        assert item["query"].user_id == "anonymous" and item["query"].acl == ["public"]
    cache_mod.reset_for_tests()


# ======================================================================
# 缓存命中回放（T13）：meta.cached=true、结构一致、新 QaRecord、Trace 8 步 cached
# ======================================================================
def test_cache_hit_replay_structure_and_t13_record(env):
    """T13：缓存命中仍回放 meta(cached=true) → delta → citation；新 QaRecord；Trace 8 步标注 cached。"""
    cache_mod.init_cache(capacity=32, enabled=True)
    generator = FakeGenerator(chunks=["可乘地铁 2 号线 [1]。"])
    _register_defaults(dense=FakeRetriever([_scored("chk_1")]), sparse=FakeRetriever([]), generator=generator)
    cbs1 = _Callbacks()
    first = _ask(record_id="qa_0001", trace_id="trc_0001", callbacks=cbs1)
    assert first.cached is False
    qa_before = len(env["store"].qa_records)
    trace_before = len(env["store"].traces)

    cbs2 = _Callbacks()
    second = _ask(record_id="qa_0002", trace_id="trc_0002", callbacks=cbs2)
    assert second.cached is True and second.error is None
    # 新 QaRecord、新 Trace
    assert len(env["store"].qa_records) == qa_before + 1
    rec2 = env["store"].qa_records[-1]
    assert rec2["record_id"] == "qa_0002" and rec2["trace_id"] == "trc_0002"
    assert len(env["store"].traces) == trace_before + 1
    trace2 = env["store"].traces[-1]
    assert trace2.trace_id == "trc_0002"
    # Trace 复用快照 events：保留 8 步且标注 cached=true
    steps = [ev.step for ev in trace2.events]
    assert steps == ["rewrite", "route", "recall:dense", "recall:sparse", "fuse", "rerank", "context", "generate"]
    assert all(ev.output.get("cached") is True for ev in trace2.events)
    assert getattr(trace2, "cached", False) is True
    # 事件回放结构：meta(cached=true，新 trace_id/record_id) → delta → citation
    kinds = [e[0] for e in cbs2.events]
    assert kinds == ["meta", "delta", "citation"]
    meta = cbs2.events[0][1]
    assert meta["cached"] is True and meta["trace_id"] == "trc_0002" and meta["record_id"] == "qa_0002"
    assert cbs2.events[1][1] == first.answer.text
    assert cbs2.events[2][1] == first.citations_detail


# ======================================================================
# 生成失败（error 事件 5004/5005/4005）不写 MissedQuestion
# ======================================================================
def test_generation_failure_no_missed_question_and_error_code(env):
    """生成失败：error 5004、answer.abstained=true、text=""；create_missed_question 未被调用。"""
    _register_defaults(dense=FakeRetriever([_scored("chk_1")]), sparse=FakeRetriever([]),
                       generator=FakeGenerator(error=GatewayError(5004, "模型失败")))
    r = _ask()
    assert r.error is not None and r.error["code"] == 5004
    assert r.abstained is True and r.answer.abstained is True and r.answer.text == ""
    assert r.answer.citations == [] and r.citations_detail == []
    # 未调用 create_missed_question；QaRecord 仍落库
    assert env["repo"].missed == []
    assert len(env["store"].qa_records) == 1
    rec = env["store"].qa_records[0]
    assert rec["answer"]["abstained"] is True and rec["answer"]["citations"] == []
    assert rec["citation_count"] == 0


def test_both_lanes_dependency_failure_no_missed_question(env):
    """两路召回都异常（5005 依赖不可用）：不写 MissedQuestion。"""
    class BrokenRetriever:
        def retrieve(self, sub, k):
            raise GatewayError(5005, "依赖不可用")

    _register_defaults(dense=BrokenRetriever(), sparse=BrokenRetriever())
    r = _ask()
    assert r.error is not None and r.error["code"] == 5005
    assert env["repo"].missed == []


def test_internal_error_4005_no_missed_question(env):
    """内部异常（如融合器抛错）→ error 4005，不写 MissedQuestion。"""
    class BrokenFuser:
        def fuse(self, lanes):
            raise RuntimeError("boom")

    _register_defaults(dense=FakeRetriever([_scored("chk_1")]), sparse=FakeRetriever([]))
    registry.register_component("fuser", BrokenFuser())
    r = _ask()
    assert r.error is not None and r.error["code"] == 4005
    assert env["repo"].missed == []


def test_router_strategy_abstain_short_circuit_has_3_steps(env):
    """strategy=abstain 短路：Trace 只记 rewrite/route/generate 3 步，拒答不推 citation。"""
    _register_defaults(dense=FakeRetriever([_scored("chk_1")]), sparse=FakeRetriever([]))
    registry.register_component("router", RuleRouter(strategy="abstain", settings=Settings()))
    cbs = _Callbacks()
    r = _ask(callbacks=cbs)
    assert r.abstained is True and r.hit_material is False
    assert "citation" not in [e[0] for e in cbs.events]
    trace = env["store"].traces[-1]
    assert [ev.step for ev in trace.events] == ["rewrite", "route", "generate"]


__all__ = []
