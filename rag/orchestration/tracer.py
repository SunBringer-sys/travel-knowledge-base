# -*- coding: utf-8 -*-
"""Trace 追踪与步骤耗时统计（模块 7 · 在线查询链）。

职责（模块 7 SPEC §5.4 / 总纲 7.3）：
  - 创建 Trace（trace_id、query、events、created_at）；
  - 追加 TraceEvent：`add_event(trace, step, input, output, elapsed_ms, error)`
    （`Trace.add` 一类行为放在本文件，不改 `rag/contracts/models.py`——契约层只放数据）；
  - 保存 Trace 到 MongoDB（经 `rag.infra.doc_store.save_trace`）；落库失败只记日志、不阻塞回答；
  - 提供步骤/整次问答的耗时计时工具与进程内耗时统计（总纲 5.3 第 10 步，归属模块 7/8）。
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from rag.contracts.models import Trace, TraceEvent
from rag.infra.doc_store import get_doc_store
from rag.infra.logging import get_logger

# 日志器（模块列记为 query_pipeline）
logger = get_logger("query_pipeline")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))


def now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


def create_trace(trace_id: str, query_text: str = "") -> Trace:
    """创建 Trace 对象（events 初始化为空数组，created_at 取当前时间）。"""
    return Trace(
        trace_id=str(trace_id or ""),
        query=str(query_text or ""),
        events=[],
        created_at=now_iso(),
    )


def add_event(
    trace: Trace,
    step: str,
    input: Optional[dict] = None,
    output: Optional[dict] = None,
    elapsed_ms: Any = 0,
    error: Optional[str] = None,
) -> TraceEvent:
    """向 Trace 追加一条 TraceEvent（每步结束必须调用；失败也记 error）。

    参数：
        trace: Trace 对象（由 create_trace 创建）
        step: 步骤名（rewrite / route / recall:dense / recall:sparse / fuse / rerank / context / generate）
        input: 步骤输入（JSON 对象；内嵌契约对象由调用方先转成 dict）
        output: 步骤产出（JSON 对象）
        elapsed_ms: 步骤耗时（毫秒，非负整数）
        error: 失败原因（可读中文；成功为 None）
    返回：
        追加的 TraceEvent 对象
    """
    try:
        ms = max(0, int(elapsed_ms or 0))
    except (TypeError, ValueError):
        ms = 0
    event = TraceEvent(
        step=str(step or ""),
        input=input if isinstance(input, dict) else {},
        output=output if isinstance(output, dict) else {},
        elapsed_ms=ms,
        error=(str(error) if error else None),
    )
    # Trace.add 行为：把事件追加到 events 数组（契约对象本身不含方法）
    trace.events.append(event)
    return event


def save_trace(trace: Trace, store: Optional[Any] = None) -> bool:
    """保存 Trace 到 MongoDB（traces 集合，经 doc_store）；失败只记日志返回 False。"""
    try:
        target = store if store is not None else get_doc_store()
        target.save_trace(trace)
        return True
    except Exception as exc:
        logger.error("Trace 落库失败，不阻塞回答：trace_id=%s（%s）" % (
            getattr(trace, "trace_id", "-"), type(exc).__name__))
        return False


# ===========================================================================
# 步骤耗时计时与进程内耗时统计
# ===========================================================================
def start_timer() -> float:
    """开始计时（高精度单调时钟），返回起始时间戳。"""
    return time.perf_counter()


def elapsed_ms(started: float) -> int:
    """计算自 started 起的耗时（毫秒，非负整数）。"""
    try:
        return max(0, int((time.perf_counter() - float(started)) * 1000))
    except (TypeError, ValueError):
        return 0


# 进程内耗时统计（总纲 5.3 第 10 步“每次问答更新耗时统计”，归属模块 7/8；进程内简单累加）
_timing_lock = threading.Lock()
_timing_stats: dict = {"count": 0, "total_ms": 0, "min_ms": None, "max_ms": None}


def record_timing(ms: Any) -> None:
    """记录一次问答的端到端耗时（毫秒），更新进程内统计（count/total/min/max）。"""
    try:
        value = max(0, int(ms or 0))
    except (TypeError, ValueError):
        value = 0
    with _timing_lock:
        _timing_stats["count"] = int(_timing_stats.get("count") or 0) + 1
        _timing_stats["total_ms"] = int(_timing_stats.get("total_ms") or 0) + value
        current_min = _timing_stats.get("min_ms")
        current_max = _timing_stats.get("max_ms")
        _timing_stats["min_ms"] = value if current_min is None else min(int(current_min), value)
        _timing_stats["max_ms"] = value if current_max is None else max(int(current_max), value)


def get_timing_stats() -> dict:
    """读取进程内耗时统计副本（count/total_ms/avg_ms/min_ms/max_ms）。"""
    with _timing_lock:
        count = int(_timing_stats.get("count") or 0)
        total = int(_timing_stats.get("total_ms") or 0)
        return {
            "count": count,
            "total_ms": total,
            "avg_ms": (total / count) if count else 0,
            "min_ms": _timing_stats.get("min_ms"),
            "max_ms": _timing_stats.get("max_ms"),
        }


def reset_timing_for_tests() -> None:
    """重置进程内耗时统计（仅供单测使用）。"""
    with _timing_lock:
        _timing_stats.update({"count": 0, "total_ms": 0, "min_ms": None, "max_ms": None})


__all__ = [
    "now_iso",
    "create_trace",
    "add_event",
    "save_trace",
    "start_timer",
    "elapsed_ms",
    "record_timing",
    "get_timing_stats",
    "reset_timing_for_tests",
]
