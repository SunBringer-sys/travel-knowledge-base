# -*- coding: utf-8 -*-
"""契约对象模型（模块 8 · 契约层）。

本文件只定义 12 个契约对象的数据结构（rag 五层架构的契约层）：
  Document、Section、Chunk、VectorRecord、Query、SubQuery、ScoredChunk、
  RoutePlan、ContextBlock、Answer、TraceEvent、Trace。

硬规则（数据实体设计 9.3 三条规矩 / 总纲 7.1）：
  1. 契约层只有数据，没有行为——所有对象都是纯 dataclass 字段，不写任何方法
     （不提供 to_dict/from_dict，Trace.add 之类的行为放在模块 7 的 tracer.py）。
  2. 每个对象能直接 JSON 化落库——需要序列化时在外部用标准库
     `dataclasses.asdict(obj)`，时间字段统一用 ISO 8601 字符串（+08:00）。
  3. 字段命名跟业务语义走——字段名与数据实体设计第 6 章保持一致。

依赖边界：本文件只依赖 Python 标准库，不 import 组件、api、orchestration、infra。
"""
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

# ---------------------------------------------------------------------------
# 枚举取值常量（与数据实体设计第 7 章 / 总纲 6.4 第 8 条一致，不新增取值）
# 用模块级常量声明，方便校验；契约对象本身不挂任何方法。
# ---------------------------------------------------------------------------

# 路由计划策略（RoutePlan.strategy）
STRATEGY_DIRECT = "direct"
STRATEGY_RETRIEVE = "retrieve"
STRATEGY_CLARIFY = "clarify"
STRATEGY_ABSTAIN = "abstain"
ROUTE_STRATEGIES = (
    STRATEGY_DIRECT,
    STRATEGY_RETRIEVE,
    STRATEGY_CLARIFY,
    STRATEGY_ABSTAIN,
)

# 打分片段来源（ScoredChunk.source）；本期过程只用 dense / sparse / fused
SOURCE_DENSE = "dense"
SOURCE_SPARSE = "sparse"
SOURCE_FUSED = "fused"
SCORED_SOURCES = ("dense", "sparse", "graph", "sql", "web", "fused")

# 子查询来源（SubQuery.origin）
ORIGIN_ORIGINAL = "original"
ORIGIN_REWRITTEN = "rewritten"
ORIGIN_DECOMPOSED = "decomposed"
SUBQUERY_ORIGINS = (ORIGIN_ORIGINAL, ORIGIN_REWRITTEN, ORIGIN_DECOMPOSED)

# 业务状态枚举（仅作取值校验用，名称与数据实体设计第 7 章一致，不新增）
PARSE_STATUSES = ("待解析", "解析中", "解析完成", "解析失败")
PUBLISH_STATUSES = ("待发布", "已发布", "已下架")
JOB_STATUSES = ("待执行", "执行中", "成功", "失败")
JOB_TYPES = ("parse", "index")
# MissedQuestion.reason_type 为待确认枚举（模块 5 T2），默认写“资料不足”
MISSED_REASON_TYPES = ("资料不足", "未找到相关资料", "超出资料范围")

# 类型别名：与数据实体设计第 6 章、模块 8 SPEC §3.1 字段口径对应
RouteStrategy = Literal["direct", "retrieve", "clarify", "abstain"]
ScoredSource = Literal["dense", "sparse", "graph", "sql", "web", "fused"]
SubQueryOrigin = Literal["original", "rewritten", "decomposed"]


@dataclass
class Document:
    """Document 文档（数据实体 6.1）：与业务实体 TravelMaterial 合一。

    doc_id 即 TravelMaterial.material_id；source/tenant/acl/version 保留在资料实体上。
    """

    doc_id: str
    source: str
    tenant: str = "default"
    acl: list[str] = field(default_factory=lambda: ["public"])
    version: str = "v1"


@dataclass
class Section:
    """Section 章节（数据实体 6.2）：资料解析后的章节结构（契约字段）。"""

    section_id: str
    doc_id: str
    title_path: list[str] = field(default_factory=list)
    page: Optional[int] = None
    text: str = ""


@dataclass
class Chunk:
    """Chunk 片段（数据实体 6.3）：知识单元“已发布”时的发布投影。

    Chunk.text = KnowledgeUnit.content；metadata 建议含 unit_id、category_code、
    source_section_id、source_material_version 等业务元数据。
    """

    chunk_id: str
    doc_id: str
    breadcrumb: str = ""
    text: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class VectorRecord:
    """VectorRecord 向量记录（数据实体 6.4）：片段的向量表示与模型版本。

    组合唯一：chunk_id + model_name + model_version；sparse 为“词项 → 权重”映射。
    """

    chunk_id: str
    dense: list[float] = field(default_factory=list)
    sparse: dict[str, float] = field(default_factory=dict)
    model_name: str = ""
    model_version: str = ""
    created_at: Optional[str] = None  # ISO 8601 字符串（+08:00），可空


@dataclass
class Query:
    """Query 查询（数据实体 6.5）：一次用户提问的查询对象（内嵌于 QaRecord.query）。

    本期无登录、单轮知识库问答：session_id = 本次请求 UUID、user_id = "anonymous"、
    acl 默认 ["public"]（总纲 D1/D3）；history 为页面内存传入的最近几轮对话
    （[{"role": "user"|"assistant", "content": "..."}]，默认空列表，仅用于闲聊直答上下文，
    不写入 QaRecord）。
    """

    text: str
    session_id: str = ""
    user_id: str = "anonymous"
    acl: list[str] = field(default_factory=lambda: ["public"])
    history: list[dict[str, str]] = field(default_factory=list)


@dataclass
class SubQuery:
    """SubQuery 子查询（数据实体 6.6）：改写/分解后的子查询（P0 直通原问题）。

    P0 默认一条：text = 原问题、filters = {}、origin = "original"。
    query_id 为补充字段，关联 QaRecord.record_id 或 trace_id，便于回放。
    """

    text: str
    filters: dict[str, Any] = field(default_factory=dict)
    origin: SubQueryOrigin = ORIGIN_ORIGINAL
    query_id: Optional[str] = None


@dataclass
class ScoredChunk:
    """ScoredChunk 打分片段（数据实体 6.7）：召回/融合/重排后的片段及得分。"""

    chunk: Chunk
    score: float = 0.0
    source: ScoredSource = SOURCE_FUSED
    rank: int = 0


@dataclass
class RoutePlan:
    """RoutePlan 路由计划（数据实体 6.8）：本次查询的策略与召回路线。

    默认（总纲 D12，可配置、待评测校准）：strategy="retrieve"、
    lanes=["dense","sparse"]、k_per_lane=20、top_n=5、token_budget=4000。
    """

    strategy: RouteStrategy = STRATEGY_RETRIEVE
    lanes: list[str] = field(default_factory=lambda: ["dense", "sparse"])
    k_per_lane: int = 20
    top_n: int = 5
    token_budget: int = 4000


@dataclass
class ContextBlock:
    """ContextBlock 上下文块（数据实体 6.9 / 模块 10 扩展）：提供给生成的证据块（带引用编号）。

    cid 从 1 递增，与 Answer.citations 的编号一一对应；
    origin 形如“资料名称 › 章节 › 页/行号”；
    source 为来源标记：rag=检索/重排证据（默认，兼容既有构造），kg=知识图谱证据链。
    """

    cid: int
    text: str
    origin: str
    chunk_id: str
    source: str = "rag"


@dataclass
class Answer:
    """Answer 回答（数据实体 6.10）：生成的答案、引用与拒答标记（内嵌于 QaRecord.answer）。

    citations 为 [(编号, 出处), ...] 的 JSON 形式：[[1, "出处"], ...]；
    编号对应 ContextBlock.cid；abstained=true 时 citations 为空数组。
    """

    text: str
    citations: list[list[Any]] = field(default_factory=list)
    abstained: bool = False
    trace_id: str = ""


@dataclass
class TraceEvent:
    """TraceEvent 追踪事件（数据实体 6.11）：单个步骤的输入、输出、耗时与错误。

    作为 Trace.events 数组元素落库；error 为 None 表示该步骤成功。
    """

    step: str
    input: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: int = 0
    error: Optional[str] = None


@dataclass
class Trace:
    """Trace 追踪记录（数据实体 6.12）：一次查询的完整中间过程记录（落 MongoDB traces 集合）。

    events 初始化空数组；追加事件的行为（trace.add）在模块 7 tracer.py，不在契约对象上。
    """

    trace_id: str
    query: str = ""
    events: list[TraceEvent] = field(default_factory=list)
    created_at: Optional[str] = None  # ISO 8601 字符串（+08:00），可空


__all__ = [
    "Document",
    "Section",
    "Chunk",
    "VectorRecord",
    "Query",
    "SubQuery",
    "ScoredChunk",
    "RoutePlan",
    "ContextBlock",
    "Answer",
    "TraceEvent",
    "Trace",
    "STRATEGY_DIRECT",
    "STRATEGY_RETRIEVE",
    "STRATEGY_CLARIFY",
    "STRATEGY_ABSTAIN",
    "ROUTE_STRATEGIES",
    "SOURCE_DENSE",
    "SOURCE_SPARSE",
    "SOURCE_FUSED",
    "SCORED_SOURCES",
    "ORIGIN_ORIGINAL",
    "ORIGIN_REWRITTEN",
    "ORIGIN_DECOMPOSED",
    "SUBQUERY_ORIGINS",
    "PARSE_STATUSES",
    "PUBLISH_STATUSES",
    "JOB_STATUSES",
    "JOB_TYPES",
    "MISSED_REASON_TYPES",
    "RouteStrategy",
    "ScoredSource",
    "SubQueryOrigin",
]
