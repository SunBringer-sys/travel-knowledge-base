# -*- coding: utf-8 -*-
"""契约层单测（模块 8 · tests/test_contracts.py）。

覆盖：
  - 12 个契约对象字段齐全、dataclasses.asdict 可 JSON 往返；
  - dataclass 无自定义方法（不提供 to_dict/from_dict）；
  - 枚举取值齐全且与数据实体设计一致（未新增枚举）；
  - 13 个组件 Protocol 方法签名自检（含 Generator.generate(query, blocks, on_delta)）。
"""
import dataclasses
import importlib
import inspect
import json

import rag.contracts.models as models
import rag.contracts.protocols as protocols

# 12 个契约对象与其字段名（数据实体设计 6.1～6.12）
CONTRACT_FIELDS = {
    "Document": ["doc_id", "source", "tenant", "acl", "version"],
    "Section": ["section_id", "doc_id", "title_path", "page", "text"],
    "Chunk": ["chunk_id", "doc_id", "breadcrumb", "text", "metadata"],
    "VectorRecord": ["chunk_id", "dense", "sparse", "model_name", "model_version", "created_at"],
    "Query": ["text", "session_id", "user_id", "acl"],
    "SubQuery": ["text", "filters", "origin", "query_id"],
    "ScoredChunk": ["chunk", "score", "source", "rank"],
    "RoutePlan": ["strategy", "lanes", "k_per_lane", "top_n", "token_budget"],
    "ContextBlock": ["cid", "text", "origin", "chunk_id"],
    "Answer": ["text", "citations", "abstained", "trace_id"],
    "TraceEvent": ["step", "input", "output", "elapsed_ms", "error"],
    "Trace": ["trace_id", "query", "events", "created_at"],
}


def _make_sample(name: str):
    """按契约对象构造一个含嵌套对象的样例实例（用于字段与 JSON 往返测试）。"""
    if name == "Document":
        return models.Document(doc_id="mat_0001", source="upload/a.md", tenant="default", acl=["public"], version="v1")
    if name == "Section":
        return models.Section(section_id="sec_1", doc_id="mat_0001", title_path=["A", "B"], page=3, text="正文")
    if name == "Chunk":
        return models.Chunk(chunk_id="chk_1", doc_id="mat_0001", breadcrumb="A › B", text="片段", metadata={"unit_id": "u1"})
    if name == "VectorRecord":
        return models.VectorRecord(chunk_id="chk_1", dense=[0.1, 0.2], sparse={"浦东": 0.5}, model_name="bge-m3",
                                   model_version="1.0", created_at="2026-12-21T10:00:00+08:00")
    if name == "Query":
        return models.Query(text="浦东机场怎么去外滩", session_id="sess-1", user_id="anonymous", acl=["public"])
    if name == "SubQuery":
        return models.SubQuery(text="浦东机场怎么去外滩", filters={"category_code": "transport"}, origin="original")
    if name == "ScoredChunk":
        chunk = models.Chunk(chunk_id="chk_1", doc_id="mat_0001", breadcrumb="A", text="片段", metadata={})
        return models.ScoredChunk(chunk=chunk, score=0.9, source="fused", rank=1)
    if name == "RoutePlan":
        return models.RoutePlan(strategy="retrieve", lanes=["dense", "sparse"], k_per_lane=20, top_n=5, token_budget=4000)
    if name == "ContextBlock":
        return models.ContextBlock(cid=1, text="证据", origin="资料 › 章节 › 第3行", chunk_id="chk_1")
    if name == "Answer":
        return models.Answer(text="回答 [1]。", citations=[[1, "资料 › 章节 › 第3行"]], abstained=False, trace_id="trc_1")
    if name == "TraceEvent":
        return models.TraceEvent(step="route", input={"q": "x"}, output={"strategy": "retrieve"}, elapsed_ms=12, error=None)
    if name == "Trace":
        event = models.TraceEvent(step="route", input={}, output={}, elapsed_ms=1, error=None)
        return models.Trace(trace_id="trc_1", query="问题", events=[event], created_at="2026-12-21T10:00:00+08:00")
    raise AssertionError(name)


def test_twelve_contract_objects_exist_with_fields():
    """12 个契约对象都用 @dataclass 定义且字段名齐全。"""
    assert len(CONTRACT_FIELDS) == 12
    for name, fields in CONTRACT_FIELDS.items():
        cls = getattr(models, name)
        assert dataclasses.is_dataclass(cls), "%s 应为 dataclass" % name
        actual = [f.name for f in dataclasses.fields(cls)]
        for field_name in fields:
            assert field_name in actual, "%s 缺少字段 %s" % (name, field_name)


def test_contract_dataclasses_have_no_custom_methods():
    """契约 dataclass 只放数据、不写任何方法（不提供 to_dict/from_dict）。"""
    for name in CONTRACT_FIELDS:
        cls = getattr(models, name)
        own = {k for k in cls.__dict__.keys() if not k.startswith("__")}
        # 只允许 dataclass 字段（Field 描述符）与类级默认值，不应出现可调用方法
        for attr in own:
            value = cls.__dict__[attr]
            assert not callable(value), "%s 不应定义方法 %s" % (name, attr)
        assert not hasattr(cls, "to_dict")
        assert not hasattr(cls, "from_dict")
        assert "add" not in cls.__dict__


def test_contract_objects_json_roundtrip():
    """每个契约对象可用标准库 dataclasses.asdict 序列化为 JSON 并往返一致。"""
    for name in CONTRACT_FIELDS:
        obj = _make_sample(name)
        data = dataclasses.asdict(obj)
        text = json.dumps(data, ensure_ascii=False)
        assert json.loads(text) == data, "%s JSON 往返不一致" % name
        # 反序列化：用字段重建对象
        cls = getattr(models, name)
        rebuilt = cls(**json.loads(text))
        assert dataclasses.asdict(rebuilt) == data


def test_enum_values_complete_and_unchanged():
    """枚举取值与数据实体设计 7 / 总纲 6.4 一致，未新增枚举。"""
    assert models.ROUTE_STRATEGIES == ("direct", "retrieve", "clarify", "abstain")
    assert models.SCORED_SOURCES == ("dense", "sparse", "graph", "sql", "web", "fused")
    assert models.SUBQUERY_ORIGINS == ("original", "rewritten", "decomposed")
    assert models.PARSE_STATUSES == ("待解析", "解析中", "解析完成", "解析失败")
    assert models.PUBLISH_STATUSES == ("待发布", "已发布", "已下架")
    assert models.JOB_STATUSES == ("待执行", "执行中", "成功", "失败")
    assert models.JOB_TYPES == ("parse", "index")
    assert models.MISSED_REASON_TYPES == ("资料不足", "未找到相关资料", "超出资料范围")
    # 路由计划默认值（总纲 D12）
    plan = models.RoutePlan()
    assert plan.strategy == "retrieve" and plan.lanes == ["dense", "sparse"]
    assert (plan.k_per_lane, plan.top_n, plan.token_budget) == (20, 5, 4000)
    # Query 默认口径（D1/D3）
    q = models.Query(text="x")
    assert q.user_id == "anonymous" and q.acl == ["public"]


def test_thirteen_protocols_have_expected_methods():
    """13 个组件 Protocol 存在且方法签名自检（含 Generator.generate(query, blocks, on_delta)）。"""
    expected = {
        "Parser": ["parse"],
        "Cleaner": ["clean"],
        "Chunker": ["split"],
        "Embedder": ["embed_documents", "embed_query"],
        "IndexWriter": ["write"],
        "Rewriter": ["rewrite"],
        "Router": ["route"],
        "Retriever": ["retrieve"],
        "Fuser": ["fuse"],
        "Reranker": ["rerank"],
        "ContextBuilder": ["build"],
        "Generator": ["generate", "answer_directly"],
        "Evaluator": ["evaluate"],
    }
    assert len(expected) == 13
    for name, methods in expected.items():
        proto = getattr(protocols, name)
        for method in methods:
            assert hasattr(proto, method), "%s 缺少方法 %s" % (name, method)
    # 逐个核对方法形参
    assert list(inspect.signature(protocols.Parser.parse).parameters) == ["self", "source"]
    assert list(inspect.signature(protocols.Cleaner.clean).parameters) == ["self", "sections"]
    assert list(inspect.signature(protocols.Chunker.split).parameters) == ["self", "sections"]
    assert list(inspect.signature(protocols.Embedder.embed_documents).parameters) == ["self", "chunks"]
    assert list(inspect.signature(protocols.Embedder.embed_query).parameters) == ["self", "text"]
    assert list(inspect.signature(protocols.IndexWriter.write).parameters) == ["self", "records"]
    assert list(inspect.signature(protocols.Rewriter.rewrite).parameters) == ["self", "q"]
    assert list(inspect.signature(protocols.Router.route).parameters) == ["self", "q", "subs"]
    assert list(inspect.signature(protocols.Retriever.retrieve).parameters) == ["self", "sub", "k"]
    assert list(inspect.signature(protocols.Fuser.fuse).parameters) == ["self", "lanes"]
    assert list(inspect.signature(protocols.Reranker.rerank).parameters) == ["self", "query", "cands", "top_n"]
    assert list(inspect.signature(protocols.ContextBuilder.build).parameters) == ["self", "ranked", "token_budget"]
    assert list(inspect.signature(protocols.Generator.generate).parameters) == ["self", "query", "blocks", "on_delta"]
    assert list(inspect.signature(protocols.Generator.answer_directly).parameters) == ["self", "q"]
    assert list(inspect.signature(protocols.Evaluator.evaluate).parameters) == ["self", "items", "results"]


def test_contracts_package_boundary():
    """contracts/ 不 import 组件 / api / orchestration / infra（只在 stdlib 范围内）。"""
    contract_src = inspect.getsource(models) + inspect.getsource(protocols)
    for forbidden in ("rag.components", "rag.api", "rag.orchestration", "rag.infra"):
        assert forbidden not in contract_src
    # 重新导入不报错
    importlib.reload(models)
    importlib.reload(protocols)
