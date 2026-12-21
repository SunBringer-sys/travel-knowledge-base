# -*- coding: utf-8 -*-
"""Fuser 融合器组件（模块 7 · 在线查询链）。

职责（模块 7 SPEC §4.3 / §5.1 第 4 步 / 总纲 D12）：
  - `fuse(lanes: dict[str, list[ScoredChunk]]) -> list[ScoredChunk]`：RRF（Reciprocal Rank Fusion）；
  - k 从配置 `retrieval.rrf_k` 读（默认 `60`）；
  - **只用名次不用原始分数**：`score = Σ 1 / (k + rank)`（rank 为各路内名次，从 1 起）；
  - 按 `chunk_id` 去重合并，按融合分降序重排并写 `rank`（从 1 递增），`source="fused"`；
  - 不使用任何外部依赖，只 import `rag.contracts.models` 与 `rag.infra.config`。
"""
from typing import Any, Optional

from rag.contracts.models import SOURCE_FUSED, ScoredChunk
from rag.infra.config import get_settings

# 默认 RRF 常数（总纲 D12，可配置、待评测校准）
DEFAULT_RRF_K = 60


class RRFFuser:
    """RRF 融合器：按名次融合多路召回结果（k=60 默认），合并去重后按融合分降序。"""

    def __init__(self, k: Optional[int] = None, settings: Optional[Any] = None):
        """初始化融合器。

        参数：
            k: RRF 常数（None 时读配置 retrieval.rrf_k，默认 60）
            settings: 可注入配置对象；None 时取当前配置
        """
        self._k = k
        self._settings = settings

    def _rrf_k(self) -> int:
        """读取 RRF 常数 k（注入优先，其次配置，缺省 60；非法值回退默认）。"""
        if self._k is not None:
            try:
                value = int(self._k)
                return value if value >= 0 else DEFAULT_RRF_K
            except (TypeError, ValueError):
                return DEFAULT_RRF_K
        settings = self._settings if self._settings is not None else get_settings()
        value = settings.get_int("retrieval.rrf_k", DEFAULT_RRF_K)
        return value if value >= 0 else DEFAULT_RRF_K

    def fuse(self, lanes: dict) -> list[ScoredChunk]:
        """融合各路召回结果（总纲 9.5 rrf(lanes)）→ ScoredChunk(source="fused") 列表。

        参数：
            lanes: {路线名: ScoredChunk 列表}，如 {"dense": [...], "sparse": [...]}
        返回：
            融合后的 ScoredChunk 列表（按融合分降序，rank 从 1 递增，source="fused"）
        """
        k = self._rrf_k()
        # chunk_id → 融合分累计；chunk_id → 首次出现的 ScoredChunk（保留 chunk 内容）
        scores: dict = {}
        chunks: dict = {}
        for _lane, items in (lanes or {}).items():
            for idx, scored in enumerate(items or [], start=1):
                if scored is None or getattr(scored, "chunk", None) is None:
                    continue
                chunk_id = str(getattr(scored.chunk, "chunk_id", "") or "")
                if not chunk_id:
                    continue
                # RRF 只用名次：第 idx 名贡献 1/(k + idx)（不看 scored.score）
                contribution = 1.0 / (k + idx)
                scores[chunk_id] = scores.get(chunk_id, 0.0) + contribution
                if chunk_id not in chunks:
                    chunks[chunk_id] = scored
        # 按融合分降序重排（分数相同按 chunk_id 稳定排序，便于结果可复现）
        ordered = sorted(scores.keys(), key=lambda cid: (-scores[cid], cid))
        fused: list[ScoredChunk] = []
        for rank, chunk_id in enumerate(ordered, start=1):
            base = chunks[chunk_id]
            fused.append(
                ScoredChunk(
                    chunk=base.chunk,
                    score=float(scores[chunk_id]),
                    source=SOURCE_FUSED,
                    rank=rank,
                )
            )
        return fused


__all__ = ["DEFAULT_RRF_K", "RRFFuser"]
