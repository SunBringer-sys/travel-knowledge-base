# -*- coding: utf-8 -*-
"""Retriever 召回器组件（模块 7 · 在线查询链；dense / sparse 两个实现）。

职责（模块 7 SPEC §4.3 / §5.1 第 3 步 / 模块 8 v1.1 §5.3 口径）：
  - `retrieve(sub, k) -> list[ScoredChunk]`：按子查询检索已发布知识单元片段；
  - 查询向量：经 `embedding_gateway.embed_query(text)` 取 `dense` / `sparse`；
  - 向量检索：经 `vector_store.search_dense(query_vector, k, filters)` /
    `search_sparse(query_sparse, k, filters)`；过滤条件在 Milvus 存储层下推
    `published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")`
    （`DEFAULT_FILTER_EXPR` / `build_filter_expr`）；
  - **Milvus 只返回行字段 + score**（chunk_id、doc_id、unit_id、category_code、version、
    tenant、acl、published、model_name、model_version、score）；`Chunk.text/breadcrumb/metadata`
    必须经 `biz_repo.get_units_by_chunk_ids(chunk_ids)` 批量只读回查 KnowledgeUnit 组装
    （`text=content`、`breadcrumb=unit["breadcrumb"]`、`doc_id=source_material_id`），
    再以 `publish_status=="已发布"` 兜底过滤掉未发布/已下架单元；
  - `ScoredChunk.source` 只能是 `dense` / `sparse`；`rank` 从 1 递增；`score` 取 Milvus score。
"""
from typing import Any, Optional

from rag.contracts.models import (
    SOURCE_DENSE,
    SOURCE_SPARSE,
    Chunk,
    ScoredChunk,
    SubQuery,
)
from rag.infra.biz_repo import get_biz_repo
from rag.infra.embedding_gateway import get_embedding_gateway
from rag.infra.logging import get_logger
from rag.infra.vector_store import DEFAULT_FILTER_EXPR, get_vector_store

logger = get_logger("retriever")


class _BaseRetriever:
    """召回器公共基类（不继承协议；dense/sparse 两个实现共用查询向量 + 回查组装逻辑）。"""

    # 子类覆盖：路线名、ScoredChunk.source 取值、搜索方法名
    LANE = ""
    SOURCE = SOURCE_DENSE
    SEARCH_METHOD = "search_dense"

    def __init__(
        self,
        embedding_gateway: Optional[Any] = None,
        vector_store: Optional[Any] = None,
        biz_repo: Optional[Any] = None,
    ):
        """初始化召回器。

        参数：
            embedding_gateway: 可注入的嵌入网关（需实现 embed_query）；None 时取模块级单例
            vector_store: 可注入的向量库封装（需实现 search_dense/search_sparse）；None 时取单例
            biz_repo: 可注入的业务库仓储（用于回查 KnowledgeUnit）；None 时取 get_biz_repo()
        """
        self._embedding = embedding_gateway
        self._vector_store = vector_store
        self._biz_repo = biz_repo

    def _get_embedding(self) -> Any:
        """获取嵌入网关（注入优先）。"""
        return self._embedding if self._embedding is not None else get_embedding_gateway()

    def _get_vector_store(self) -> Any:
        """获取向量库封装（注入优先）。"""
        return self._vector_store if self._vector_store is not None else get_vector_store()

    def _get_repo(self) -> Any:
        """获取业务库仓储（注入优先）。"""
        return self._biz_repo if self._biz_repo is not None else get_biz_repo()

    def _query_vector(self, text: str) -> Any:
        """取查询向量：dense 取 embed_query()["dense"]；sparse 取 embed_query()["sparse"]。"""
        result = self._get_embedding().embed_query(str(text or ""))
        if isinstance(result, dict):
            if self.LANE == "sparse":
                sparse = result.get("sparse")
                return dict(sparse) if isinstance(sparse, dict) else {}
            return [float(x) for x in (result.get("dense") or [])]
        # 兼容网关直接返回稠密向量列表
        if self.LANE == "sparse":
            return {}
        return [float(x) for x in (result or [])]

    def _search(self, vector: Any, k: int, filters: Optional[str]) -> list[dict]:
        """调用向量库检索（过滤在存储层下推；使用默认过滤表达式）。"""
        store = self._get_vector_store()
        method = getattr(store, self.SEARCH_METHOD)
        return list(method(vector, int(k), filters or DEFAULT_FILTER_EXPR) or [])

    def _assemble(self, rows: list[dict]) -> list[ScoredChunk]:
        """把 Milvus 行字段 + score 回查 KnowledgeUnit 组装为 ScoredChunk 列表。

        规则（模块 8 v1.1 §5.3）：
          - 只保留 `publish_status == "已发布"` 的单元（兜底过滤未发布/已下架）；
          - Chunk：chunk_id、doc_id=source_material_id、breadcrumb=unit["breadcrumb"]、
            text=unit["content"]、metadata=unit["metadata"]（含 unit_id/category_code 等）；
          - ScoredChunk：chunk、score=Milvus score、source=当前路线、rank 从 1 递增。
        """
        if not rows:
            return []
        chunk_ids = [str(r.get("chunk_id") or "") for r in rows if r.get("chunk_id")]
        units_by_chunk: dict = {}
        if chunk_ids:
            try:
                units = self._get_repo().get_units_by_chunk_ids(chunk_ids) or []
            except Exception as exc:
                logger.warning("召回回查 KnowledgeUnit 失败：%s" % type(exc).__name__)
                units = []
            for unit in units:
                cid = str(unit.get("chunk_id") or "")
                if cid:
                    units_by_chunk[cid] = unit
        result: list[ScoredChunk] = []
        rank = 0
        for row in rows:
            chunk_id = str(row.get("chunk_id") or "")
            unit = units_by_chunk.get(chunk_id)
            if unit is None:
                # 回查不到知识单元（或已物理不存在）：不参与召回
                continue
            if str(unit.get("publish_status") or "") != "已发布":
                # 兜底过滤：仅已发布知识单元可被检索与引用
                continue
            metadata = unit.get("metadata") if isinstance(unit.get("metadata"), dict) else {}
            chunk = Chunk(
                chunk_id=chunk_id,
                doc_id=str(unit.get("source_material_id") or row.get("doc_id") or ""),
                breadcrumb=str(unit.get("breadcrumb") or ""),
                text=str(unit.get("content") or ""),
                metadata=dict(metadata) if isinstance(metadata, dict) else {},
            )
            # metadata 至少带 unit_id、category_code（供引用回查别名兜底）
            if "unit_id" not in chunk.metadata:
                chunk.metadata["unit_id"] = str(unit.get("unit_id") or row.get("unit_id") or "")
            if "category_code" not in chunk.metadata:
                chunk.metadata["category_code"] = str(unit.get("category_code") or row.get("category_code") or "")
            rank += 1
            try:
                score = float(row.get("score", 0.0) or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            result.append(ScoredChunk(chunk=chunk, score=score, source=self.SOURCE, rank=rank))
        return result

    def retrieve(self, sub: SubQuery, k: int) -> list[ScoredChunk]:
        """按子查询召回 top-k 片段 → ScoredChunk 列表（仅已发布单元）。"""
        text = str(getattr(sub, "text", "") or "")
        if not text or k is None or int(k) <= 0:
            return []
        query_vector = self._query_vector(text)
        # 过滤条件在 Milvus 存储层下推（published=true、tenant=default、acl 含 public）
        rows = self._search(query_vector, int(k), DEFAULT_FILTER_EXPR)
        return self._assemble(rows)


class DenseRetriever(_BaseRetriever):
    """稠密召回器：embedding dense 向量 + Milvus search_dense。"""

    LANE = "dense"
    SOURCE = SOURCE_DENSE
    SEARCH_METHOD = "search_dense"


class SparseRetriever(_BaseRetriever):
    """稀疏召回器：embedding sparse 向量 + Milvus search_sparse。"""

    LANE = "sparse"
    SOURCE = SOURCE_SPARSE
    SEARCH_METHOD = "search_sparse"


__all__ = ["DenseRetriever", "SparseRetriever"]
