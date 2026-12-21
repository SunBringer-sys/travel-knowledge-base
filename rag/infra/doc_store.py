# -*- coding: utf-8 -*-
"""MongoDB 文档库封装（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.2）：
  - 集合：`traces`（Trace：trace_id/query/events/created_at）与
    `qa_records`（QaRecord：record_id/question/query/answer/hit_material/
    citation_count/trace_id/asked_at/created_at）；集合名由配置项
    `mongodb.collection_traces` / `mongodb.collection_qa_records` 指定（默认值 T8 待确认）；
  - 索引：traces.trace_id 唯一索引；qa_records.record_id 唯一索引、qa_records.trace_id 普通索引；
  - 方法：save_trace(trace) / save_qa_record(record)；失败抛异常，由调用方降级为
    persisted=false、记日志（总纲 8.2，不阻塞回答）。

依赖注入（模块 8 SPEC §5.2、模块 9 T7）：
  本模块提供类 + 模块级单例与注入口，供模块 9 评测 `--persist=false` 时替换为
  内存捕获器/假实现，收集 Trace/QaRecord 而不写正式 MongoDB：
      from rag.infra.doc_store import get_doc_store, set_doc_store
      set_doc_store(InMemoryDocStore())   # 注入假实现；传 None 恢复懒加载

SDK 约束：pymongo 类型只在本文件内部出现，不向调用方暴露。
"""
import threading
from dataclasses import asdict, is_dataclass
from typing import Any, Optional

from rag.infra.errors import CODE_DEPENDENCY_UNAVAILABLE, BizError

# 默认集合名（与模块 8 SPEC §4.4 一致）
DEFAULT_COLLECTION_TRACES = "traces"
DEFAULT_COLLECTION_QA_RECORDS = "qa_records"


def _to_doc(obj: Any) -> dict:
    """把契约对象（dataclass）或字典转为可落库的 dict（递归转换内部 dataclass）。"""
    if obj is None:
        return {}
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, dict):
        return {
            k: (_to_doc(v) if is_dataclass(v) else v)
            for k, v in obj.items()
        }
    return {"value": obj}


class MongoDocStore:
    """MongoDB 文档库封装：写入 Trace 与 QaRecord（只写不读的业务口径）。"""

    def __init__(
        self,
        uri: str = "",
        db_name: str = "travel_kb",
        collection_traces: str = DEFAULT_COLLECTION_TRACES,
        collection_qa_records: str = DEFAULT_COLLECTION_QA_RECORDS,
        client: Optional[Any] = None,
    ):
        """初始化文档库封装。

        参数：
            uri: MongoDB 连接串（client 为空时用于建立连接）
            db_name: 数据库名（配置项 mongodb.db）
            collection_traces: Trace 集合名
            collection_qa_records: QaRecord 集合名
            client: 可注入的 pymongo MongoClient（单测用桩；None 时懒加载真实客户端）
        """
        self.uri = uri
        self.db_name = db_name
        self.collection_traces = collection_traces
        self.collection_qa_records = collection_qa_records
        self._client = client
        self._lock = threading.Lock()
        self._indexes_ready = False

    def _database(self) -> Any:
        """获取数据库对象：懒加载 pymongo MongoClient（真实环境才 import）。"""
        if self._client is None:
            try:
                from pymongo import MongoClient  # 重/外部 SDK 只在 infra 内部出现
            except Exception as exc:  # pragma: no cover
                raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "MongoDB 客户端依赖不可用：%s" % exc) from exc
            self._client = MongoClient(self.uri, serverSelectionTimeoutMS=3000)
        return self._client[self.db_name]

    def ensure_indexes(self) -> None:
        """创建索引（幂等）：traces.trace_id 唯一；qa_records.record_id 唯一、qa_records.trace_id 普通。"""
        with self._lock:
            if self._indexes_ready:
                return
            try:
                db = self._database()
                db[self.collection_traces].create_index("trace_id", unique=True, name="uk_trace_id")
                db[self.collection_qa_records].create_index("record_id", unique=True, name="uk_record_id")
                db[self.collection_qa_records].create_index("trace_id", name="idx_qa_trace_id")
                self._indexes_ready = True
            except BizError:
                raise
            except Exception as exc:
                raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "MongoDB 索引创建失败：%s" % exc) from exc

    def save_trace(self, trace: Any) -> None:
        """写入一条 Trace 到 traces 集合（按 trace_id upsert；失败抛 BizError 5005）。"""
        doc = _to_doc(trace)
        try:
            db = self._database()
            db[self.collection_traces].replace_one({"trace_id": doc.get("trace_id")}, doc, upsert=True)
        except BizError:
            raise
        except Exception as exc:
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "Trace 写入失败：%s" % exc) from exc

    def save_qa_record(self, record: Any) -> None:
        """写入一条 QaRecord 到 qa_records 集合（按 record_id upsert；失败抛 BizError 5005）。"""
        doc = _to_doc(record)
        try:
            db = self._database()
            db[self.collection_qa_records].replace_one({"record_id": doc.get("record_id")}, doc, upsert=True)
        except BizError:
            raise
        except Exception as exc:
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "QaRecord 写入失败：%s" % exc) from exc

    def close(self) -> None:
        """关闭 MongoDB 连接（注入的 client 也一并关闭，忽略异常）。"""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None


# ---------------------------------------------------------------------------
# 模块级单例与注入口（依赖注入：模块 9 评测可替换为内存捕获器/假实现）
# ---------------------------------------------------------------------------
_doc_store: Optional[Any] = None
_doc_store_lock = threading.Lock()


def get_doc_store() -> Any:
    """获取模块级文档库实例（未初始化时按当前配置懒加载）。

    说明：本函数只创建实例，不自动建索引；索引需由调用方显式调用
    `ensure_indexes()`（幂等）创建。
    """
    global _doc_store
    if _doc_store is None:
        with _doc_store_lock:
            if _doc_store is None:
                from rag.infra.config import get_settings

                s = get_settings()
                store = MongoDocStore(
                    uri=str(s.get("mongodb.uri") or ""),
                    db_name=str(s.get("mongodb.db") or "travel_kb"),
                    collection_traces=str(s.get("mongodb.collection_traces") or DEFAULT_COLLECTION_TRACES),
                    collection_qa_records=str(s.get("mongodb.collection_qa_records") or DEFAULT_COLLECTION_QA_RECORDS),
                )
                _doc_store = store
    return _doc_store


def set_doc_store(store: Optional[Any]) -> None:
    """注入/替换文档库实例（依赖注入入口；模块 9 评测可传入内存捕获器/假实现；None 恢复懒加载）。"""
    global _doc_store
    _doc_store = store


def reset_doc_store_for_tests() -> None:
    """重置单例（仅供单测使用）。"""
    global _doc_store
    if isinstance(_doc_store, MongoDocStore):
        _doc_store.close()
    _doc_store = None


__all__ = [
    "DEFAULT_COLLECTION_TRACES",
    "DEFAULT_COLLECTION_QA_RECORDS",
    "MongoDocStore",
    "get_doc_store",
    "set_doc_store",
    "reset_doc_store_for_tests",
]
