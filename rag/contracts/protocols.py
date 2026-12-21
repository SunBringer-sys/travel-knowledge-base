# -*- coding: utf-8 -*-
"""组件协议（模块 8 · 契约层）。

按概要设计总纲 4.3 组件模块清单与 7.2 组件协议与注册规范，用 typing.Protocol
定义 13 个组件的输入输出契约（只写方法签名与返回类型，不含实现）：
  Parser、Cleaner、Chunker、Embedder、IndexWriter、
  Rewriter、Router、Retriever、Fuser、Reranker、ContextBuilder、Generator、Evaluator。

约定：
  - 实现类不继承、不耦合，只按协议实现（结构化子类型），由编排层通过
    registry.py（模块 7）按配置名取实现；
  - 组件之间不互相调用，只接收/返回契约对象；
  - 本文件只 import contracts.models，不 import 组件/api/orchestration/infra。
"""
from typing import Any, Callable, Protocol, runtime_checkable

from rag.contracts.models import (
    Answer,
    Chunk,
    ContextBlock,
    Query,
    RoutePlan,
    ScoredChunk,
    Section,
    SubQuery,
    VectorRecord,
)


@runtime_checkable
class Parser(Protocol):
    """Parser 解析器：把资料原文件解析为带标题层级、页码/行号的 Section 列表。"""

    def parse(self, source: Any) -> list[Section]:
        """解析资料 → Section 列表（Markdown H1~H3 标题层级/段落/表格；PDF 可选）。"""
        ...


@runtime_checkable
class Cleaner(Protocol):
    """Cleaner 清洗器：去噪、全半角与空白统一、段落去重、保留标题层级。"""

    def clean(self, sections: list[Section]) -> list[Section]:
        """清洗 Section 列表 → 清洗后的 Section 列表（原文与清洗文本各存一份）。"""
        ...


@runtime_checkable
class Chunker(Protocol):
    """Chunker 分块器：结构感知分块，每块注入面包屑，生成 unit_id（chunk_id 待发布为空）。"""

    def split(self, sections: list[Section]) -> list[Chunk]:
        """按结构把 Section 切分为 Chunk 列表（默认 300~600 token、重叠 10%~15%）。"""
        ...


@runtime_checkable
class Embedder(Protocol):
    """Embedder 嵌入器：调模型网关输出稠密 + 稀疏表示，写入模型名与版本。"""

    def embed_documents(self, chunks: list[Chunk]) -> list[VectorRecord]:
        """批量嵌入文档片段 → VectorRecord 列表（含 dense/sparse/model_name/model_version）。"""
        ...

    def embed_query(self, text: str) -> list[float]:
        """嵌入查询文本 → 稠密向量（稀疏查询向量由 embedding_gateway 可选返回，待确认）。"""
        ...


@runtime_checkable
class IndexWriter(Protocol):
    """IndexWriter 索引写入器：把 VectorRecord 与过滤元数据写入 Milvus。"""

    def write(self, records: list[VectorRecord]) -> None:
        """写入向量记录到 Milvus（含过滤元数据；按 chunk_id 覆盖写入幂等）。"""
        ...


@runtime_checkable
class Rewriter(Protocol):
    """Rewriter 改写器（P1）：问题改写/约束解析，产出 SubQuery；P0 直通原问题。"""

    def rewrite(self, q: Query) -> list[SubQuery]:
        """改写查询 → 子查询列表（不得增加用户未说的条件；原问题保留）。"""
        ...


@runtime_checkable
class Router(Protocol):
    """Router 路由器：输出策略（direct/retrieve/clarify/abstain）与召回参数。"""

    def route(self, q: Query, subs: list[SubQuery]) -> RoutePlan:
        """生成路由计划 → RoutePlan（默认 retrieve + D12 参数）。"""
        ...


@runtime_checkable
class Retriever(Protocol):
    """Retriever 召回器（dense / sparse 两个实现）：只检索已发布单元，过滤在存储层下推。"""

    def retrieve(self, sub: SubQuery, k: int) -> list[ScoredChunk]:
        """按子查询召回 top-k 片段 → ScoredChunk 列表（source 取 dense/sparse）。"""
        ...


@runtime_checkable
class Fuser(Protocol):
    """Fuser 融合器：RRF（k=60）按名次融合多路召回结果。"""

    def fuse(self, lanes: dict[str, list[ScoredChunk]]) -> list[ScoredChunk]:
        """融合各路召回结果（总纲 9.5 rrf(lanes)）→ ScoredChunk(source=fused) 列表（按融合分降序）。

        lanes 为 {路线名: ScoredChunk 列表}，如 {"dense": [...], "sparse": [...]}。
        """
        ...


@runtime_checkable
class Reranker(Protocol):
    """Reranker 重排器（P1）：交叉编码器对融合候选重排取 top_n；失败由编排层降级融合序。"""

    def rerank(self, query: Query, cands: list[ScoredChunk], top_n: int) -> list[ScoredChunk]:
        """重排候选片段 → 重排后的 ScoredChunk 列表（长度 ≤ top_n）。"""
        ...


@runtime_checkable
class ContextBuilder(Protocol):
    """ContextBuilder 上下文构建器：预算内挑块、去重合并、首尾放高相关、编号 cid。"""

    def build(self, ranked: list[ScoredChunk], token_budget: int) -> list[ContextBlock]:
        """构建上下文块 → ContextBlock 列表（cid 从 1 递增，带 origin 出处）。"""
        ...


@runtime_checkable
class Generator(Protocol):
    """Generator 生成器：固定五段提示模板；流式输出正文带 [n] 引用编号；拒答按模块 5 规则。"""

    def generate(self, query: Query, blocks: list[ContextBlock], on_delta: Callable[[str], None]) -> Answer:
        """基于上下文块生成回答 → Answer（流式增量经 on_delta(text) 回调；正文含 [n]）。"""
        ...

    def answer_directly(self, q: Query) -> Answer:
        """直答（RoutePlan.strategy=direct）→ Answer；本期默认不启用（模块 7 T10）。"""
        ...


@runtime_checkable
class Evaluator(Protocol):
    """Evaluator 评测器（P1，模块 9）：对评测集条目及其运行结果计算三层指标与坏例。"""

    def evaluate(self, items: list[Any], results: list[Any]) -> dict:  # type: ignore[type-arg]
        """计算三层指标与坏例列表 → dict（接口细节由模块 9 SPEC 定）。"""
        ...


__all__ = [
    "Parser",
    "Cleaner",
    "Chunker",
    "Embedder",
    "IndexWriter",
    "Rewriter",
    "Router",
    "Retriever",
    "Fuser",
    "Reranker",
    "ContextBuilder",
    "Generator",
    "Evaluator",
]
