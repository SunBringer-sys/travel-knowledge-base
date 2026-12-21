# -*- coding: utf-8 -*-
"""Embedder 嵌入器组件（模块 6 · 离线导入链）。

职责（模块 6 SPEC §5.2 / §5.4 第 4 步 / 组件协议 protocols.Embedder）：
  - `embed_documents(chunks) -> list[VectorRecord]`：把 Chunk 列表经 `embedding_gateway`
    批量嵌入（BGE-M3 稠密 dense + 稀疏 sparse），输出 VectorRecord（含 model_name/model_version）；
  - `embed_query(text) -> list[float]`：把查询文本嵌入为稠密向量（取 gateway 返回的 dense）；
  - 依赖注入：可传入 gateway（默认取 `get_embedding_gateway()`），单测不连真实模型；
  - 失败（GatewayError 5005）向上抛出，由 import_pipeline 置任务失败并记录可读原因。

边界：本组件只 import `rag.contracts.models`、`rag.infra`（embedding_gateway、logging）
与标准库，不 import 其他组件。
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from rag.contracts.models import Chunk, VectorRecord
from rag.infra.embedding_gateway import get_embedding_gateway
from rag.infra.logging import get_logger

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 日志器（模块列记为 import_pipeline 的组件名 embedder）
logger = get_logger("embedder")


def _now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度），用于 VectorRecord.created_at。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


class GatewayEmbedder:
    """嵌入器：Chunk → VectorRecord（经 embedding_gateway 输出 dense + sparse + 模型版本）。"""

    def __init__(self, gateway: Optional[Any] = None):
        """初始化嵌入器。

        参数：
            gateway: 可注入的嵌入网关（需实现 embed_documents / embed_query）；
                     None 时每次调用取模块级单例 `get_embedding_gateway()`。
        """
        self._gateway = gateway

    def _get_gateway(self) -> Any:
        """获取嵌入网关：优先使用注入实例，否则取模块级单例。"""
        return self._gateway if self._gateway is not None else get_embedding_gateway()

    def embed_documents(self, chunks: list[Chunk]) -> list[VectorRecord]:
        """批量嵌入 Chunk 列表 → VectorRecord 列表（顺序与入参一致）。

        参数：
            chunks: 待嵌入的片段列表（需带 chunk_id 与 text）
        返回：
            list[VectorRecord]：chunk_id、dense、sparse、model_name、model_version、created_at
        """
        items = list(chunks or [])
        if not items:
            return []
        gateway = self._get_gateway()
        texts = [str(c.text or "") for c in items]
        # 网关按 embedding.batch_size 分批并限制并发；失败抛 GatewayError(5005)
        embedded = gateway.embed_documents(texts)
        if len(embedded) != len(items):
            raise ValueError("嵌入返回条数与片段数量不一致")
        now = _now_iso()
        records: list[VectorRecord] = []
        for chunk, emb in zip(items, embedded):
            item = emb if isinstance(emb, dict) else {}
            records.append(
                VectorRecord(
                    chunk_id=str(chunk.chunk_id or ""),
                    dense=[float(x) for x in (item.get("dense") or [])],
                    sparse={str(k): float(v) for k, v in (item.get("sparse") or {}).items()},
                    model_name=str(item.get("model_name") or ""),
                    model_version=str(item.get("model_version") or ""),
                    created_at=now,
                )
            )
        return records

    def embed_query(self, text: str) -> list[float]:
        """嵌入查询文本 → 稠密向量 list[float]（取网关 embed_query(text)["dense"]）。"""
        gateway = self._get_gateway()
        result = gateway.embed_query(str(text or ""))
        if isinstance(result, dict):
            return [float(x) for x in (result.get("dense") or [])]
        # 兼容网关直接返回向量列表的情况
        return [float(x) for x in (result or [])]


__all__ = ["GatewayEmbedder"]
