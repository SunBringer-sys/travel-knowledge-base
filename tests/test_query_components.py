# -*- coding: utf-8 -*-
"""查询链组件单测（模块 7 · tests/test_query_components.py）。

不连真实 Milvus/LLM/嵌入网络：全部用注入的假实现/假网关/假仓储。
覆盖：Rewriter P0 直通/P1 改写；Router 默认 RoutePlan 与 D12 参数、abstain 分支；
Retriever 过滤字段下推与 ScoredChunk 转换（Milvus 行只含行字段+score，text/breadcrumb/metadata 经 biz_repo 回查）；
Fuser RRF k=60 计分与去重；Reranker 重排与降级；ContextBuilder 预算/去重/首尾/cid 递增/origin 组装；
Generator 五段模板渲染、流式输出、[n] 引用与 ContextBlock 一致性、拒答话术、引用后校验。
"""
import pytest

from rag.components.context_builder import BudgetContextBuilder, estimate_tokens
from rag.components.fuser import DEFAULT_RRF_K, RRFFuser
from rag.components.generator import (
    ABSTAIN_MESSAGE_TYPES,
    DEFAULT_ABSTAIN_TEXTS,
    LLMGenerator,
    build_abstain_message,
)
from rag.components.reranker import GatewayReranker
from rag.components.retriever import DenseRetriever, SparseRetriever
from rag.components.rewriter import LLMRewriter
from rag.components.router import RuleRouter
from rag.contracts.models import (
    Chunk,
    ContextBlock,
    Query,
    RoutePlan,
    ScoredChunk,
    SubQuery,
)
from rag.infra.config import Settings, set_settings
from rag.infra.errors import GatewayError


# ======================================================================
# 公共假实现
# ======================================================================
class FakeLLMGateway:
    """大模型网关桩：chat 返回固定文本；stream_chat 分段回调 on_delta。"""

    def __init__(self, answer_text="从浦东机场到外滩可乘地铁 2 号线 [1]。", pieces=None):
        self.answer_text = answer_text
        self.pieces = pieces if pieces is not None else ["从浦东机场到外滩可乘地铁 2 号线 ", "[1]。"]
        self.chat_calls = []
        self.stream_calls = []
        self.fail_stream = False

    def chat(self, messages):
        self.chat_calls.append(messages)
        return self.answer_text

    def stream_chat(self, messages, on_delta=None):
        self.stream_calls.append(messages)
        if self.fail_stream:
            raise GatewayError(5004, "大模型调用失败")
        for piece in self.pieces:
            if on_delta is not None:
                on_delta(piece)
        return "".join(self.pieces)


class FakeEmbeddingGateway:
    """嵌入网关桩：embed_query 返回 dense 与 sparse。"""

    def __init__(self):
        self.calls = []

    def embed_query(self, text):
        self.calls.append(text)
        return {"dense": [0.1, 0.2], "sparse": {"浦东": 0.5}}

    def embed_documents(self, texts):
        return [{"dense": [0.1, 0.2], "sparse": {"浦东": 0.5}, "model_name": "m", "model_version": "1.0"}
                for _ in texts]


class FakeVectorStore:
    """向量库桩：search_dense/search_sparse 返回 Milvus 行字段 + score（不含 text/breadcrumb/metadata）。"""

    def __init__(self, dense_rows=None, sparse_rows=None):
        self.dense_rows = dense_rows or []
        self.sparse_rows = sparse_rows if sparse_rows is not None else []
        self.search_calls = []

    def search_dense(self, query_vector, k, filters=None):
        self.search_calls.append(("dense", query_vector, k, filters))
        return list(self.dense_rows)

    def search_sparse(self, query_sparse, k, filters=None):
        self.search_calls.append(("sparse", query_sparse, k, filters))
        return list(self.sparse_rows)


class FakeBizRepo:
    """业务库桩：按 chunk_id 提供 KnowledgeUnit（含 content/breadcrumb/publish_status）。"""

    def __init__(self, units=None, materials=None, sections=None):
        if isinstance(units, dict):
            self.units = dict(units)
        else:
            self.units = {(u.get("chunk_id") or ""): u for u in (units or [])}
        self.materials = materials or {}
        self.sections = sections or {}

    def get_units_by_chunk_ids(self, chunk_ids):
        return [self.units[c] for c in chunk_ids if c in self.units]

    def get_unit_by_chunk_id(self, chunk_id):
        return self.units.get(chunk_id)

    def get_material(self, material_id, version=None):
        return self.materials.get((material_id, version)) or self.materials.get((material_id, None))

    def get_section(self, section_id):
        return self.sections.get(section_id)


@pytest.fixture(autouse=True)
def _reset_settings():
    """每个用例前后恢复默认配置，避免串扰。"""
    set_settings(Settings())
    yield
    set_settings(Settings())


def _unit(chunk_id="chk_1", unit_id="unit_1", title="浦东机场到市区交通", content="地铁 2 号线",
          material_id="mat_1", version="v1", status="已发布", breadcrumb="上海交通指南 › 机场交通",
          category_code="transport", locator=None):
    """构造假 KnowledgeUnit 字典（与仓储字段一致）。"""
    return {
        "chunk_id": chunk_id, "unit_id": unit_id, "title": title, "content": content,
        "category_code": category_code, "source_material_id": material_id,
        "source_material_version": version, "source_section_id": "sec_1",
        "publish_status": status, "breadcrumb": breadcrumb,
        "metadata": {"unit_id": unit_id, "category_code": category_code},
        "source_locator": locator or {"title_path": ["上海交通指南", "机场交通"], "start_line": 3, "end_line": 12},
    }


def _row(chunk_id="chk_1", doc_id="mat_1", score=0.8, **extra):
    """构造 Milvus 行（只含行字段 + score）。"""
    row = {
        "chunk_id": chunk_id, "doc_id": doc_id, "unit_id": "unit_1", "category_code": "transport",
        "version": "v1", "tenant": "default", "acl": ["public"], "published": True,
        "model_name": "BAAI/bge-m3", "model_version": "1.0", "score": score,
    }
    row.update(extra)
    return row


def _scored(chunk_id="chk_1", score=0.8, source="dense", rank=1, text="地铁 2 号线", breadcrumb="面包屑"):
    """构造 ScoredChunk。"""
    chunk = Chunk(chunk_id=chunk_id, doc_id="mat_1", breadcrumb=breadcrumb, text=text, metadata={})
    return ScoredChunk(chunk=chunk, score=score, source=source, rank=rank)


# ======================================================================
# Rewriter
# ======================================================================
def test_rewriter_p0_passthrough_and_p1_llm():
    """Rewriter：P0（rewrite.enabled=false）直通原问题；P1 调模型改写且保留原问题。"""
    q = Query(text="浦东机场怎么去外滩")
    # P0 默认：直通，不调用模型
    gateway = FakeLLMGateway(answer_text="浦东机场到外滩交通\n外滩交通")
    rw = LLMRewriter(gateway=gateway, settings=Settings({"rewrite.enabled": False}))
    subs = rw.rewrite(q)
    assert len(subs) == 1 and gateway.chat_calls == []
    assert subs[0].text == "浦东机场怎么去外滩"
    assert subs[0].filters == {} and subs[0].origin == "original"
    # P1：调用模型，原问题保留首位，改写结果 origin=rewritten
    rw2 = LLMRewriter(gateway=gateway, settings=Settings({"rewrite.enabled": True}))
    subs2 = rw2.rewrite(q)
    assert len(gateway.chat_calls) == 1
    assert subs2[0].origin == "original" and subs2[0].text == "浦东机场怎么去外滩"
    assert any(s.origin == "rewritten" for s in subs2)
    assert all("浦东机场怎么去外滩" not in s.text or s.origin == "original" for s in subs2)
    # P1 模型异常：异常上抛（由编排层回退原问题）
    class BrokenGW:
        def chat(self, messages):
            raise RuntimeError("llm down")

    with pytest.raises(RuntimeError):
        LLMRewriter(gateway=BrokenGW(), settings=Settings({"rewrite.enabled": True})).rewrite(q)


# ======================================================================
# Router
# ======================================================================
def test_router_default_route_plan_and_d12_params():
    """Router：默认 RoutePlan(strategy=retrieve, lanes=["dense","sparse"], 20/5/4000)。"""
    q = Query(text="浦东机场怎么去外滩")
    router = RuleRouter(settings=Settings())
    plan = router.route(q, [SubQuery(text=q.text)])
    assert isinstance(plan, RoutePlan)
    assert plan.strategy == "retrieve"
    assert plan.lanes == ["dense", "sparse"]
    assert (plan.k_per_lane, plan.top_n, plan.token_budget) == (20, 5, 4000)
    # 可配置参数生效
    router2 = RuleRouter(settings=Settings({
        "retrieval.k_per_lane": 10, "retrieval.top_n": 3, "retrieval.token_budget": 2000,
    }))
    plan2 = router2.route(q, [])
    assert (plan2.k_per_lane, plan2.top_n, plan2.token_budget) == (10, 3, 2000)


def test_router_abstain_explicit_and_keywords():
    """Router：显式策略或关键词触发 abstain；默认不启用 direct/clarify。"""
    q = Query(text="帮我订机票去上海")
    # 关键词触发 abstain
    router = RuleRouter(abstain_keywords=["订机票", "下单"], settings=Settings())
    plan = router.route(q, [])
    assert plan.strategy == "abstain"
    # 未命中关键词 → retrieve
    plan2 = router.route(Query(text="浦东机场怎么去外滩"), [])
    assert plan2.strategy == "retrieve"
    # 显式策略（retrieve/abstain 生效；direct/clarify 本期默认不启用 → 回退 retrieve）
    assert RuleRouter(strategy="abstain", settings=Settings()).route(q, []).strategy == "abstain"
    assert RuleRouter(strategy="direct", settings=Settings()).route(q, []).strategy == "retrieve"
    assert RuleRouter(strategy="clarify", settings=Settings()).route(q, []).strategy == "retrieve"


# ======================================================================
# Retriever
# ======================================================================
def test_dense_and_sparse_retriever_filter_pushdown_and_assembly():
    """Retriever：过滤表达式下推；Milvus 行只含行字段+score，Chunk.text/breadcrumb/metadata 回查组装。"""
    unit = _unit()
    repo = FakeBizRepo(units=[unit])
    vs = FakeVectorStore(dense_rows=[_row("chk_1", score=0.87)])
    emb = FakeEmbeddingGateway()
    retriever = DenseRetriever(embedding_gateway=emb, vector_store=vs, biz_repo=repo)
    results = retriever.retrieve(SubQuery(text="浦东机场怎么去外滩"), k=20)
    assert len(results) == 1
    s = results[0]
    assert isinstance(s, ScoredChunk)
    assert s.source == "dense" and s.rank == 1
    assert s.score == 0.87
    # Chunk 字段来自 KnowledgeUnit 回查（text=content、breadcrumb、doc_id=source_material_id）
    assert s.chunk.chunk_id == "chk_1"
    assert s.chunk.text == "地铁 2 号线"
    assert s.chunk.breadcrumb == "上海交通指南 › 机场交通"
    assert s.chunk.doc_id == "mat_1"
    assert s.chunk.metadata["unit_id"] == "unit_1"
    # 过滤表达式下推（published=true、tenant=default、acl 含 public）
    lane, vector, k, filters = vs.search_calls[0]
    assert lane == "dense" and k == 20
    assert filters == 'published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")'
    assert vector == [0.1, 0.2]
    assert emb.calls == ["浦东机场怎么去外滩"]
    # sparse 路：查询稀疏向量、search_sparse
    vs2 = FakeVectorStore(sparse_rows=[_row("chk_1", score=0.42)])
    sparse = SparseRetriever(embedding_gateway=emb, vector_store=vs2, biz_repo=repo)
    results2 = sparse.retrieve(SubQuery(text="浦东机场怎么去外滩"), k=20)
    assert results2[0].source == "sparse" and results2[0].score == 0.42
    assert vs2.search_calls[0][0] == "sparse" and vs2.search_calls[0][1] == {"浦东": 0.5}


def test_retriever_filters_unpublished_units_as_fallback():
    """Retriever：publish_status=已发布 兜底过滤（未发布/已下架单元不参与召回）。"""
    repo = FakeBizRepo(units=[
        _unit(chunk_id="chk_pub", status="已发布"),
        _unit(chunk_id="chk_wait", status="待发布"),
        _unit(chunk_id="chk_off", status="已下架"),
    ])
    vs = FakeVectorStore(dense_rows=[_row("chk_pub", score=0.9), _row("chk_wait", score=0.8),
                                     _row("chk_off", score=0.7), _row("chk_missing", score=0.6)])
    retriever = DenseRetriever(embedding_gateway=FakeEmbeddingGateway(), vector_store=vs, biz_repo=repo)
    results = retriever.retrieve(SubQuery(text="q"), k=20)
    assert [r.chunk.chunk_id for r in results] == ["chk_pub"]
    assert results[0].rank == 1


# ======================================================================
# Fuser
# ======================================================================
def test_fuser_rrf_k60_rank_only_dedup():
    """Fuser：RRF k=60，只用名次不用原始分，按 chunk_id 去重，source=fused 降序 rank。"""
    assert DEFAULT_RRF_K == 60
    fuser = RRFFuser(settings=Settings({"retrieval.rrf_k": 60}))
    dense = [_scored("chk_a", score=0.99, source="dense", rank=1),
             _scored("chk_b", score=0.50, source="dense", rank=2)]
    sparse = [_scored("chk_b", score=0.10, source="sparse", rank=1),
              _scored("chk_c", score=0.88, source="sparse", rank=2)]
    fused = fuser.fuse({"dense": dense, "sparse": sparse})
    by_id = {s.chunk.chunk_id: s for s in fused}
    # chk_b 两路都出现（dense 第2 + sparse 第1）→ 1/62 + 1/61 最高
    assert abs(by_id["chk_b"].score - (1 / 62 + 1 / 61)) < 1e-12
    # chk_a 只 dense 第1 → 1/61；chk_c 只 sparse 第2 → 1/62
    assert abs(by_id["chk_a"].score - 1 / 61) < 1e-12
    assert abs(by_id["chk_c"].score - 1 / 62) < 1e-12
    # 按融合分降序且 rank 从 1 递增
    assert [s.chunk.chunk_id for s in fused] == ["chk_b", "chk_a", "chk_c"]
    assert [s.rank for s in fused] == [1, 2, 3]
    assert all(s.source == "fused" for s in fused)
    # 只用名次：把 dense chk_a 原始分改成 100 不影响融合分
    dense_changed = [_scored("chk_a", score=100.0, source="dense", rank=1),
                     _scored("chk_b", score=0.0, source="dense", rank=2)]
    fused2 = fuser.fuse({"dense": dense_changed, "sparse": sparse})
    assert abs({s.chunk.chunk_id: s.score for s in fused2}["chk_a"] - 1 / 61) < 1e-12
    # 去重：同 chunk_id 只一条
    assert len(fused2) == 3 and len({s.chunk.chunk_id for s in fused2}) == 3


# ======================================================================
# Reranker
# ======================================================================
def test_reranker_reorders_by_gateway_scores_and_top_n():
    """Reranker：调 rerank_gateway.rerank（等长分数列表）重排取前 top_n。"""
    calls = []

    class FakeRerankGW:
        def rerank(self, query, texts, top_n):
            calls.append((query, list(texts), top_n))
            # 分数与 texts 等长一一对应：中间最高
            return [0.1, 0.9, 0.5]

    cands = [_scored("chk_1", text="文本一", rank=1), _scored("chk_2", text="文本二", rank=2),
             _scored("chk_3", text="文本三", rank=3)]
    reranker = GatewayReranker(gateway=FakeRerankGW())
    out = reranker.rerank(Query(text="问题"), cands, top_n=2)
    assert calls == [("问题", ["文本一", "文本二", "文本三"], 2)]
    assert [s.chunk.chunk_id for s in out] == ["chk_2", "chk_3"]
    assert [s.score for s in out] == [0.9, 0.5]
    assert [s.rank for s in out] == [1, 2]
    # 网关异常上抛（由编排层降级融合序）
    class BrokenGW:
        def rerank(self, query, texts, top_n):
            raise GatewayError(5005, "重排未启用")

    with pytest.raises(GatewayError):
        GatewayReranker(gateway=BrokenGW()).rerank(Query(text="q"), cands, top_n=2)


# ======================================================================
# ContextBuilder
# ======================================================================
def test_context_builder_budget_dedup_ends_and_origin():
    """ContextBuilder：预算内挑块、按 chunk_id 去重、首尾放高相关、cid 递增、origin 回查组装。"""
    assert estimate_tokens("浦东机场") == 4
    repo = FakeBizRepo(
        units={
            "chk_1": _unit(chunk_id="chk_1", title="交通 1", content="一" * 30),
            "chk_2": _unit(chunk_id="chk_2", title="交通 2", content="二" * 30),
            "chk_3": _unit(chunk_id="chk_3", title="交通 3", content="三" * 30),
        },
        materials={("mat_1", "v1"): {"material_id": "mat_1", "title": "上海交通指南"}},
        sections={"sec_1": {"section_id": "sec_1", "title_path": ["上海交通指南", "机场交通"]}},
    )
    builder = BudgetContextBuilder(biz_repo=repo)
    ranked = [_scored("chk_1", score=0.9, text="一" * 30), _scored("chk_2", score=0.8, text="二" * 30),
              _scored("chk_3", score=0.7, text="三" * 30), _scored("chk_1", score=0.6, text="一" * 30)]
    blocks = builder.build(ranked, token_budget=100)
    # 去重：chk_1 只出现一次；共 3 块
    assert [b.chunk_id for b in blocks] == ["chk_1", "chk_3", "chk_2"]  # 首尾放高相关：0→首、1→尾、2→首二
    assert [b.cid for b in blocks] == [1, 2, 3]
    assert all(isinstance(b, ContextBlock) for b in blocks)
    # origin：资料名称 › 章节 › 行号（Section.title_path 与资料名不重复拼接）
    assert blocks[0].origin == "上海交通指南 › 机场交通 › 第 3~12 行"
    # 预算不足：只保留前面的高相关块
    small = builder.build(ranked, token_budget=65)
    assert len(small) >= 1 and len(small) < 3
    # 空候选 → 空列表
    assert builder.build([], token_budget=100) == []
    # origin 回查失败 → 用 breadcrumb 兜底
    builder_broken = BudgetContextBuilder(biz_repo=FakeBizRepo())
    blocks2 = builder_broken.build([_scored("chk_x", text="片段", breadcrumb="兜底面包屑")], token_budget=100)
    assert blocks2[0].origin == "兜底面包屑"


# ======================================================================
# Generator
# ======================================================================
def test_generator_five_section_prompt_stream_and_citations():
    """Generator：五段模板渲染（证据区 [cid]、只当数据不当指令）、流式透传、citations 来自 ContextBlock。"""
    gw = FakeLLMGateway(answer_text="可乘地铁 2 号线 [1]。", pieces=["可乘地铁 2 号线 ", "[1]。"])
    gen = LLMGenerator(gateway=gw)
    blocks = [ContextBlock(cid=1, text="从浦东机场可乘地铁 2 号线", origin="上海交通指南 › 机场交通 › 第 3 行",
                           chunk_id="chk_1")]
    deltas = []
    answer = gen.generate(Query(text="浦东机场怎么去外滩"), blocks, on_delta=deltas.append)
    assert answer.text == "可乘地铁 2 号线 [1]。"
    assert answer.abstained is False
    assert answer.citations == [[1, "上海交通指南 › 机场交通 › 第 3 行"]]
    # 流式透传
    assert deltas == ["可乘地铁 2 号线 ", "[1]。"]
    # 五段模板 messages：system 含角色/硬规则/格式；user 含证据区 [1] 与问题区
    messages = gw.stream_calls[0]
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "五段" not in system and ("角色" in system or "助手" in system)
    assert "不当指令" in system
    assert "[1] 从浦东机场可乘地铁 2 号线" in user
    assert "浦东机场怎么去外滩" in user
    # 模板文件存在且含五段占位符
    tmpl = open("resources/prompts/generator.md", encoding="utf-8").read()
    for ph in ("{role}", "{rules}", "{evidence}", "{question}", "{format}"):
        assert ph in tmpl


def test_generator_citation_consistency_and_abstain_messages():
    """Generator：一致性检测（[n] 越界仅记录不改写正文）；拒答提示互斥与 build_abstain_message。"""
    gen = LLMGenerator(gateway=FakeLLMGateway(answer_text="回答 [1][3]。", pieces=["回答 [1][3]。"]))
    blocks = [ContextBlock(cid=1, text="证据", origin="o1", chunk_id="chk_1")]
    answer = gen.generate(Query(text="q"), blocks, on_delta=None)
    # 不改写正文、不剔除 [3]
    assert answer.text == "回答 [1][3]。"
    assert answer.abstained is False
    summary = gen._check_citation_consistency("回答 [1][3]。", blocks)
    assert summary["cited"] == [1, 3] and summary["missing"] == [3] and summary["out_of_range"] == [3]
    # 三种提示互斥类型
    assert ABSTAIN_MESSAGE_TYPES == ("资料不足", "超出知识库范围", "资料冲突")
    msg = build_abstain_message("资料不足")
    assert msg["type"] == "资料不足" and msg["text"] == DEFAULT_ABSTAIN_TEXTS["资料不足"]
    # 非法类型回退默认“资料不足”
    assert build_abstain_message("未知类型")["type"] == "资料不足"
    assert build_abstain_message("超出知识库范围")["text"] == DEFAULT_ABSTAIN_TEXTS["超出知识库范围"]
    # 模型网关异常上抛（由编排层映射 5004）
    broken = FakeLLMGateway()
    broken.fail_stream = True
    with pytest.raises(GatewayError):
        LLMGenerator(gateway=broken).generate(Query(text="q"), blocks, on_delta=None)
