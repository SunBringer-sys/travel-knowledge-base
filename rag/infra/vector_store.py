# -*- coding: utf-8 -*-
"""Milvus 向量库封装（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.3 / 总纲 6.2）：
  - 集合 schema（默认集合名 `travel_kb_chunks`，可配 `milvus.collection`）：
      chunk_id(PK)、doc_id、unit_id、category_code、version、tenant、acl、
      published、model_name、model_version、dense、sparse；
  - 默认索引（T4/T9 待确认）：dense → HNSW/COSINE；sparse → SPARSE_INVERTED_INDEX/IP；
  - 过滤表达式口径（查询链下推）：
      `published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")`
      可按需追加 `category_code == "<code>"`；
  - 方法：upsert（按 chunk_id 覆盖写入，幂等）、delete_by_chunk_id（不存在视为成功）、
    search_dense / search_sparse（过滤下推）；
  - **search_* 只返回 Milvus 行字段 + score**：chunk_id、doc_id、unit_id、category_code、
    version、tenant、acl、published、model_name、model_version、score；
    **不返回 text/breadcrumb/metadata**——Chunk 的 text/breadcrumb/metadata 由模块 7
    Retriever 经 biz_repo.get_units_by_chunk_ids(chunk_ids) 回查 KnowledgeUnit 组装。

SDK 约束：pymilvus 类型只在文件内部出现，不向上层暴露。
单测：可注入假 collection 对象（需实现 upsert / delete / search / schema 访问）。
"""
import json
import threading
from typing import Any, Iterable, Optional

from rag.infra.errors import (
    CODE_DEPENDENCY_UNAVAILABLE,
    BizError,
)

# 集合默认名与向量维度（T9 待确认）
DEFAULT_COLLECTION = "travel_kb_chunks"
DEFAULT_DENSE_DIM = 1024

# Milvus 行字段（与模块 8 SPEC §5.3 表一致）
ROW_FIELDS = (
    "chunk_id",
    "doc_id",
    "unit_id",
    "category_code",
    "version",
    "tenant",
    "acl",
    "published",
    "model_name",
    "model_version",
)

# search 返回字段：行字段 + score（不包含 text/breadcrumb/metadata）
SEARCH_OUTPUT_FIELDS = list(ROW_FIELDS) + ["score"]

# 默认过滤表达式（查询链下推：仅已发布、默认租户、公开标签）
DEFAULT_FILTER_EXPR = 'published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")'


def _ids_expr(ids: Iterable[Any]) -> str:
    """把主键列表拼成 Milvus 过滤表达式字符串：`chunk_id in ["id1", "id2"]`。

    说明：pymilvus 3.x 的 Collection.delete(expr) 只接受过滤表达式字符串
    （传列表会报 ParamError: Illegal str variables）。每个 id 用 json.dumps 转义，
    避免 id 含双引号时破坏表达式（防注入）。
    """
    items = [json.dumps(str(x)) for x in (ids or [])]
    return "chunk_id in [%s]" % ", ".join(items)


def build_filter_expr(category_code: Optional[str] = None, extra: Optional[list[str]] = None) -> str:
    """构造 Milvus 过滤表达式（published/tenant/acl 为基础条件；分类过滤可选追加）。"""
    parts = [DEFAULT_FILTER_EXPR]
    if category_code:
        if not str(category_code).replace("_", "").isalnum():
            raise ValueError("非法分类编码")
        parts.append('category_code == "%s"' % category_code)
    for cond in extra or []:
        if cond:
            parts.append(str(cond))
    return " && ".join(parts)


def _hit_field(hit: Any, field: str) -> Any:
    """从一条 Milvus 命中结果中取字段（兼容 pymilvus 结果对象与单测假对象）。"""
    entity = getattr(hit, "entity", None)
    if entity is not None:
        # pymilvus Hit.entity 支持 entity.get(field) 或属性访问
        getter = getattr(entity, "get", None)
        if callable(getter):
            value = getter(field)
            if value is not None:
                return value
        if hasattr(entity, field):
            return getattr(entity, field)
    # 假对象：dict 或对象属性
    if isinstance(hit, dict):
        if field in hit:
            return hit[field]
        nested = hit.get("entity")
        if isinstance(nested, dict):
            return nested.get(field)
        return None
    return getattr(hit, field, None)


def _hit_score(hit: Any) -> float:
    """从一条 Milvus 命中结果中取相似度分数（兼容 hit.score 与 dict['score']）。"""
    if isinstance(hit, dict):
        value = hit.get("score", hit.get("distance", 0.0))
    else:
        value = getattr(hit, "score", getattr(hit, "distance", 0.0))
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _hit_to_row(hit: Any) -> dict:
    """把一条命中结果转为“Milvus 行字段 + score”的字典（只含白名单字段）。"""
    row = {}
    for field in ROW_FIELDS:
        value = _hit_field(hit, field)
        if value is None and field == "chunk_id":
            # 兼容只返回主键 id 的检索结果
            value = getattr(hit, "id", None) if not isinstance(hit, dict) else hit.get("id")
        row[field] = value
    row["score"] = _hit_score(hit)
    return row


class MilvusVectorStore:
    """Milvus 集合封装：ensure_collection / upsert / delete_by_chunk_id / search_dense / search_sparse。"""

    def __init__(
        self,
        uri: str = "",
        collection: str = DEFAULT_COLLECTION,
        dense_dim: int = DEFAULT_DENSE_DIM,
        collection_obj: Optional[Any] = None,
    ):
        """初始化向量库封装。

        参数：
            uri: Milvus 地址（如 http://192.168.10.150:19530）
            collection: 集合名（默认 travel_kb_chunks）
            dense_dim: 稠密向量维度（默认 1024，BGE-M3，T9 待确认）
            collection_obj: 可注入的 pymilvus Collection 或单测假 collection
        """
        self.uri = uri
        self.collection_name = collection
        self.dense_dim = int(dense_dim)
        self._collection = collection_obj
        self._ready = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 连接与集合创建
    # ------------------------------------------------------------------
    def _get_collection(self) -> Any:
        """获取集合对象：未注入时懒加载 pymilvus 连接并确保集合/索引存在（幂等）。"""
        if self._collection is not None:
            return self._collection
        with self._lock:
            if self._collection is not None:
                return self._collection
            try:
                from pymilvus import (
                    Collection,
                    CollectionSchema,
                    DataType,
                    FieldSchema,
                    connections,
                    utility,
                )
            except Exception as exc:  # pragma: no cover
                raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "pymilvus 依赖不可用：%s" % exc) from exc
            try:
                alias = "travel_kb"
                connections.connect(alias=alias, uri=self.uri)
                if not utility.has_collection(self.collection_name, using=alias):
                    schema = self._build_schema(CollectionSchema, FieldSchema, DataType)
                    coll = Collection(self.collection_name, schema, using=alias)
                    self._create_indexes(coll)
                else:
                    coll = Collection(self.collection_name, using=alias)
                    coll.load()
                self._collection = coll
                self._ready = True
                return coll
            except BizError:
                raise
            except Exception as exc:
                raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "Milvus 集合初始化失败：%s" % exc) from exc

    def _build_schema(self, CollectionSchema: Any, FieldSchema: Any, DataType: Any) -> Any:
        """构造集合 schema（字段与模块 8 SPEC §5.3 一致）。"""
        fields = [
            FieldSchema("chunk_id", DataType.VARCHAR, is_primary=True, max_length=128),
            FieldSchema("doc_id", DataType.VARCHAR, max_length=128),
            FieldSchema("unit_id", DataType.VARCHAR, max_length=128),
            FieldSchema("category_code", DataType.VARCHAR, max_length=32),
            FieldSchema("version", DataType.VARCHAR, max_length=32),
            FieldSchema("tenant", DataType.VARCHAR, max_length=64),
            FieldSchema("acl", DataType.ARRAY, element_type=DataType.VARCHAR, max_capacity=64, max_length=64),
            FieldSchema("published", DataType.BOOL),
            FieldSchema("model_name", DataType.VARCHAR, max_length=128),
            FieldSchema("model_version", DataType.VARCHAR, max_length=64),
            FieldSchema("dense", DataType.FLOAT_VECTOR, dim=self.dense_dim),
            FieldSchema("sparse", DataType.SPARSE_FLOAT_VECTOR),
        ]
        return CollectionSchema(fields=fields, description="旅游知识库已发布知识单元片段向量")

    def _create_indexes(self, coll: Any) -> None:
        """创建默认索引：dense HNSW/COSINE；sparse SPARSE_INVERTED_INDEX/IP（T4/T9 待确认）。"""
        coll.create_index("dense", {"index_type": "HNSW", "metric_type": "COSINE", "params": {"M": 16, "efConstruction": 200}})
        coll.create_index("sparse", {"index_type": "SPARSE_INVERTED_INDEX", "metric_type": "IP"})
        coll.load()

    def ensure_collection(self) -> Any:
        """公开的集合初始化入口（幂等）。"""
        return self._get_collection()

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def upsert(self, rows: list[dict]) -> None:
        """按 chunk_id 覆盖写入（幂等）；rows 每项须含 ROW_FIELDS 与 dense/sparse。

        upsert 语义通过“先按主键删除再插入”实现（Milvus 2.x 兼容写法）；
        入参为按行字典列表，调用 `coll.upsert` 前转为列式（12 个等长列表，每列对应一个 schema 字段）。
        """
        if not rows:
            return
        coll = self._get_collection()
        ids = [str(r["chunk_id"]) for r in rows]
        payload = []
        for r in rows:
            item = []
            for field in ROW_FIELDS:
                v = r.get(field)
                if field == "acl":
                    v = list(v or ["public"])
                elif field == "published":
                    v = bool(v)
                elif field in ("doc_id", "unit_id", "category_code", "version", "model_name", "model_version"):
                    v = v or ""
                elif field == "tenant":
                    v = v or "default"
                item.append(v)
            item.append(list(r.get("dense") or []))
            item.append(dict(r.get("sparse") or {}))
            payload.append(item)
        try:
            try:
                # pymilvus 3.x ORM 的 Collection.delete(expr) 只接受过滤表达式字符串（不是主键列表）
                coll.delete(_ids_expr(ids))
            except Exception:
                # 删除不存在的主键在部分版本会报错，忽略后继续插入
                pass
            # pymilvus ORM 的 Collection.upsert(data) 要求**列式**（每个字段一个列表，共 12 个列表且等长），
            # 不是按行字典/列表的列表；此处把按行构造的 payload 转置为列式：
            # 列顺序与 schema 字段顺序一致 = ROW_FIELDS（10 列）+ dense + sparse（共 12 列），
            # 每列为长度等于行数的 Python list（真实 Milvus 2.5.5 按行传会报
            # “The data doesn't match with schema fields, expect 12 list, got 1”）。
            columns = [[row[i] for row in payload] for i in range(len(payload[0]))]
            coll.upsert(columns)
            try:
                coll.flush()
            except Exception:
                pass
        except BizError:
            raise
        except Exception as exc:
            # 向量库属依赖服务：写入失败统一按 5005（依赖不可用）抛出，不归入模型/生成失败
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "Milvus 写入失败：%s" % exc) from exc

    def delete_by_chunk_id(self, chunk_id: str) -> None:
        """按 chunk_id 删除向量行（不存在视为成功，幂等）。"""
        if not chunk_id:
            return
        coll = self._get_collection()
        try:
            try:
                # pymilvus 3.x ORM 的 Collection.delete(expr) 只接受过滤表达式字符串（不是主键列表）
                coll.delete(_ids_expr([str(chunk_id)]))
                try:
                    coll.flush()
                except Exception:
                    pass
            except BizError:
                raise
            except Exception as exc:
                # 不存在视为成功；其它错误按依赖失败抛出
                text = str(exc).lower()
                if "not found" in text or "not exist" in text or "no such" in text:
                    return
                raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "Milvus 删除失败：%s" % exc) from exc
        except BizError:
            raise

    # ------------------------------------------------------------------
    # 检索（过滤下推；只返回行字段 + score）
    # ------------------------------------------------------------------
    def _search(self, field: str, vector: Any, k: int, filters: Optional[str] = None) -> list[dict]:
        """内部检索：向量字段 + k + 过滤表达式 → 行字段 + score 列表。"""
        if k is None or int(k) <= 0:
            return []
        coll = self._get_collection()
        expr = filters if filters else DEFAULT_FILTER_EXPR
        try:
            if field == "dense":
                params = {"metric_type": "COSINE", "params": {"ef": 64}}
            else:
                params = {"metric_type": "IP", "params": {}}
            # Milvus 的 output_fields 只能列 schema 字段，score 由命中项自带（hit.score），
            # 不能写入 output_fields（真实 Milvus 2.5.5 列 score 会报 field score not exist）；
            # 因此这里只传 ROW_FIELDS 10 个行字段，score 仍在 _hit_to_row 中经 _hit_score 提取。
            results = coll.search(
                data=[vector],
                anns_field=field,
                param=params,
                limit=int(k),
                expr=expr,
                output_fields=list(ROW_FIELDS),
            )
        except BizError:
            raise
        except Exception as exc:
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "Milvus 检索失败：%s" % exc) from exc
        rows: list[dict] = []
        try:
            for hit in (results[0] if results else []):
                rows.append(_hit_to_row(hit))
        except Exception:
            # 结果解析失败时按空结果处理（由编排层走拒答分支）
            return []
        return rows

    def search_dense(self, query_vector: list[float], k: int, filters: Optional[str] = None) -> list[dict]:
        """稠密向量检索（过滤下推）；只返回 Milvus 行字段 + score，不含 text/breadcrumb/metadata。"""
        return self._search("dense", list(query_vector or []), k, filters)

    def search_sparse(self, query_sparse: Any, k: int, filters: Optional[str] = None) -> list[dict]:
        """稀疏向量检索（过滤下推）；只返回 Milvus 行字段 + score，不含 text/breadcrumb/metadata。"""
        return self._search("sparse", dict(query_sparse or {}), k, filters)


# ---------------------------------------------------------------------------
# 模块级单例与注入口（依赖注入：单测/评测可替换）
# ---------------------------------------------------------------------------
_vector_store: Optional[MilvusVectorStore] = None
_vector_store_lock = threading.Lock()


def get_vector_store() -> MilvusVectorStore:
    """获取模块级向量库封装（未初始化时按当前配置懒加载）。"""
    global _vector_store
    if _vector_store is None:
        with _vector_store_lock:
            if _vector_store is None:
                from rag.infra.config import get_settings

                s = get_settings()
                _vector_store = MilvusVectorStore(
                    uri=str(s.get("milvus.uri") or ""),
                    collection=str(s.get("milvus.collection") or DEFAULT_COLLECTION),
                    dense_dim=int(s.get("milvus.dense_dim") or DEFAULT_DENSE_DIM),
                )
    return _vector_store


def set_vector_store(store: Optional[MilvusVectorStore]) -> None:
    """注入/替换向量库封装（依赖注入入口；传 None 恢复懒加载）。"""
    global _vector_store
    _vector_store = store


__all__ = [
    "DEFAULT_COLLECTION",
    "DEFAULT_DENSE_DIM",
    "ROW_FIELDS",
    "SEARCH_OUTPUT_FIELDS",
    "DEFAULT_FILTER_EXPR",
    "build_filter_expr",
    "MilvusVectorStore",
    "get_vector_store",
    "set_vector_store",
]
