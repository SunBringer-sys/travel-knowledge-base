# -*- coding: utf-8 -*-
"""IndexWriter 索引写入器组件（模块 6 · 离线导入链）。

职责（模块 6 SPEC §5.4 第 5 步 / 组件协议 protocols.IndexWriter / 总纲 6.2）：
  - `write(records, metas=None)`：把 VectorRecord 与过滤元数据写入 Milvus（经 `vector_store.upsert`）；
  - 写入行字段（与 vector_store.ROW_FIELDS 一致）：
      chunk_id、doc_id、unit_id、category_code、version、tenant、acl、published、
      model_name、model_version，外加 dense、sparse；
      过滤表达式口径：`published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")`；
  - **元数据传递方式（待确认）**：VectorRecord 契约只含 chunk_id/dense/sparse/model_name/model_version/
    created_at，不含过滤字段；为保持 `write(records)` 协议签名可调用，本实现增加可选第二参数
    `metas`（与 records 一一对应的 dict 列表），`write(records, metas)` 可被导入链调用，
    `write(records)` 也可调用（此时过滤字段取默认：tenant="default"、acl=["public"]、published=True，
    其余字段为空串，适合单测或独立使用）。若后续 SPEC 调整（如在 VectorRecord 增过滤字段或
    由 vector_store 传入映射），只需改本文件。
  - 失败（BizError 5005 等）向上抛出，由 import_pipeline 置任务失败并保持单元待发布。

边界：本组件只 import `rag.contracts.models`、`rag.infra`（vector_store、errors、logging）
与标准库，不 import 其他组件与 SDK 类型。
"""
from typing import Any, Optional

from rag.contracts.models import VectorRecord
from rag.infra.logging import get_logger
from rag.infra.vector_store import get_vector_store

# 日志器（模块列记为 index_writer）
logger = get_logger("index_writer")

# 过滤字段默认值（与总纲 6.2 / 模块 8 过滤表达式口径一致）
DEFAULT_TENANT = "default"
DEFAULT_ACL = ["public"]
DEFAULT_PUBLISHED = True

# 元数据字段（从 metas 中读取并写入 Milvus 行）
_META_FIELDS = (
    "doc_id",
    "unit_id",
    "category_code",
    "version",
    "tenant",
    "acl",
    "published",
)


class MilvusIndexWriter:
    """索引写入器：VectorRecord + 过滤元数据 → Milvus（经 vector_store.upsert 幂等覆盖）。"""

    def __init__(self, vector_store: Optional[Any] = None):
        """初始化索引写入器。

        参数：
            vector_store: 可注入的向量库封装（需实现 upsert(rows)）；
                          None 时每次调用取模块级单例 `get_vector_store()`。
        """
        self._vector_store = vector_store

    def _get_store(self) -> Any:
        """获取向量库封装：优先注入实例，否则取模块级单例。"""
        return self._vector_store if self._vector_store is not None else get_vector_store()

    def write(self, records: list[VectorRecord], metas: Optional[list[dict]] = None) -> None:
        """把 VectorRecord 与过滤元数据写入 Milvus。

        参数：
            records: 待写入的向量记录列表（chunk_id、dense、sparse、model_name、model_version）
            metas: 可选，与 records 一一对应的过滤元数据 dict 列表，字段：
                   doc_id、unit_id、category_code、version、tenant、acl、published；
                   缺省字段按默认值补齐（tenant="default"、acl=["public"]、published=True）。
        返回：
            None；失败抛 BizError(5005)（由 vector_store 抛出）。
        """
        items = list(records or [])
        if not items:
            return
        meta_list = list(metas or [])
        if meta_list and len(meta_list) != len(items):
            raise ValueError("过滤元数据条数与向量记录数量不一致")
        rows: list[dict] = []
        for idx, record in enumerate(items):
            meta = dict(meta_list[idx]) if idx < len(meta_list) and isinstance(meta_list[idx], dict) else {}
            # 过滤元数据：缺失字段按默认值补齐，保证查询链过滤表达式可命中
            row = {
                "chunk_id": str(record.chunk_id or ""),
                "doc_id": str(meta.get("doc_id") or ""),
                "unit_id": str(meta.get("unit_id") or ""),
                "category_code": str(meta.get("category_code") or ""),
                "version": str(meta.get("version") or ""),
                "tenant": str(meta.get("tenant") or DEFAULT_TENANT),
                "acl": list(meta.get("acl") or DEFAULT_ACL),
                "published": bool(meta.get("published", DEFAULT_PUBLISHED)),
                "model_name": str(record.model_name or ""),
                "model_version": str(record.model_version or ""),
                "dense": list(record.dense or []),
                "sparse": dict(record.sparse or {}),
            }
            rows.append(row)
        # 经 vector_store.upsert 幂等覆盖写入（同 chunk_id 覆盖），失败抛 BizError(5005)
        self._get_store().upsert(rows)


__all__ = [
    "DEFAULT_TENANT",
    "DEFAULT_ACL",
    "DEFAULT_PUBLISHED",
    "MilvusIndexWriter",
]
