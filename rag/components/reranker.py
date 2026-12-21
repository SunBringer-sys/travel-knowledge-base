# -*- coding: utf-8 -*-
"""Reranker 重排器组件（模块 7 · 在线查询链，P1）。

职责（模块 7 SPEC §4.3 / §5.1 第 5 步 / T2）：
  - `rerank(query, cands, top_n) -> list[ScoredChunk]`：调 `rerank_gateway.rerank(query, texts, top_n)`；
  - `rerank_gateway.rerank` 返回与 texts 等长、一一对应的分数列表（不截断不重排）；
  - 本组件按分数降序重排候选、取前 `top_n`，`rank` 从 1 递增，更新 `score` 为相关性分；
  - 失败（`GatewayError` 等）向上抛，由编排层（`query_pipeline`）降级为融合序并记 `error`；
  - `rerank.enabled=false`（默认 P0）：编排层直接跳过本组件（Trace `rerank` 记 `skipped=true`）。

边界：本组件只 import `rag.contracts.models`、`rag.infra`（rerank_gateway），不 import 其他组件。
"""
from typing import Any, Optional

from rag.contracts.models import Query, ScoredChunk
from rag.infra.rerank_gateway import get_rerank_gateway


class GatewayReranker:
    """重排器：交叉编码器对融合候选重排取 top_n（失败由编排层降级融合序）。"""

    def __init__(self, gateway: Optional[Any] = None):
        """初始化重排器。

        参数：
            gateway: 可注入的重排网关（需实现 rerank(query, texts, top_n)）；
                     None 时取模块级单例 `get_rerank_gateway()`
        """
        self._gateway = gateway

    def _get_gateway(self) -> Any:
        """获取重排网关（注入优先）。"""
        return self._gateway if self._gateway is not None else get_rerank_gateway()

    def rerank(self, query: Query, cands: list[ScoredChunk], top_n: int) -> list[ScoredChunk]:
        """重排候选片段 → 重排后的 ScoredChunk 列表（长度 ≤ top_n，按相关性分降序）。

        参数：
            query: 原始查询（取 text 作为重排问题）
            cands: 融合候选 ScoredChunk 列表
            top_n: 重排后保留条数（≤ 0 时按候选数量）
        返回：
            重排后的 ScoredChunk 列表（rank 从 1 递增，score 为相关性分）
        """
        items = list(cands or [])
        if not items:
            return []
        limit = int(top_n) if top_n is not None and int(top_n) > 0 else len(items)
        query_text = str(getattr(query, "text", "") or "")
        texts = [str(getattr(c.chunk, "text", "") or "") for c in items]
        # 网关返回与 texts 等长、一一对应的分数列表（不截断不重排）
        scores = self._get_gateway().rerank(query_text, texts, limit)
        if not isinstance(scores, (list, tuple)) or len(scores) != len(items):
            raise ValueError("重排返回分数数量与候选数量不一致")
        # 按重排分降序取前 top_n（同分保持融合原序，便于复现）
        order = sorted(range(len(items)), key=lambda i: (-float(scores[i] or 0.0), i))[:limit]
        reranked: list[ScoredChunk] = []
        for rank, idx in enumerate(order, start=1):
            base = items[idx]
            reranked.append(
                ScoredChunk(
                    chunk=base.chunk,
                    score=float(scores[idx] or 0.0),
                    source=base.source,
                    rank=rank,
                )
            )
        return reranked


__all__ = ["GatewayReranker"]
