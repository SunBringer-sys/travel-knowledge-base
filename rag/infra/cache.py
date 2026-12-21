# -*- coding: utf-8 -*-
"""进程内缓存与限流计数（模块 8 · 基础设施层）。

按总纲 8.1 / 8.2 与模块 8 SPEC §5.5：
  - 进程内 LRU 缓存（默认容量 `cache.capacity=512`，`cache.enabled` 可配置开关）；
  - 三类缓存与键口径：
      * 查询结果缓存：键 `tenant|acl|资料版本快照|model_version|问题文本（规范化）`
      * 查询嵌入缓存：键 `问题文本（规范化）|model_version`
      * 块嵌入缓存：键 `chunk_id|model_version`
  - 失效时机：资料发布、知识单元发布/下架、资料重新上传、模型版本变更；
  - 缓存不可用 / 未命中 → 降级直查（本模块不抛错，只返回 None / 不缓存）；
  - 限流计数：按 IP + 接口，默认 5 次/分钟，固定 1 分钟窗口（T11 待确认），
    进程内字典（无 Redis）；超限由 routes_qa 返回 4002（HTTP 429）。

注意：API 与 Worker 分进程，各自拥有独立的内存缓存，不共享。
"""
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

# 缓存类型标签（用于失效时按类型清理）
CACHE_QUERY_RESULT = "query_result"   # 查询结果缓存
CACHE_QUERY_EMBED = "query_embed"     # 查询嵌入缓存
CACHE_CHUNK_EMBED = "chunk_embed"     # 块嵌入缓存

# 默认容量与限流窗口
DEFAULT_CAPACITY = 512
DEFAULT_RATE_LIMIT_WINDOW_SEC = 60


def normalize_question(text: str) -> str:
    """规范化问题文本（去首尾空格、合并连续空白；不改语义），用于缓存键。"""
    return " ".join(str(text or "").split())


def normalize_acl(acl: Any) -> str:
    """把 acl 列表/元组规范为逗号拼接字符串（缓存键组成部分）。"""
    if isinstance(acl, (list, tuple)):
        return ",".join(sorted(str(x) for x in acl))
    return str(acl or "")


def build_query_result_key(
    tenant: str,
    acl: Any,
    version_snapshot: str,
    model_version: str,
    question: str,
) -> str:
    """构造查询结果缓存键：`tenant|acl|资料版本快照|model_version|问题文本（规范化）`。"""
    return "%s|%s|%s|%s|%s" % (
        tenant or "default",
        normalize_acl(acl),
        version_snapshot or "",
        model_version or "",
        normalize_question(question),
    )


def build_query_embed_key(question: str, model_version: str) -> str:
    """构造查询嵌入缓存键：`问题文本（规范化）|model_version`。"""
    return "%s|%s" % (normalize_question(question), model_version or "")


def build_chunk_embed_key(chunk_id: str, model_version: str) -> str:
    """构造块嵌入缓存键：`chunk_id|model_version`。"""
    return "%s|%s" % (chunk_id or "", model_version or "")


class LRUCache:
    """线程安全的进程内 LRU 缓存（带容量上限，按 tag 包含匹配失效）。

    三类缓存分别管理：`init_cache(capacity)` 会为查询结果缓存（CACHE_QUERY_RESULT）、
    查询嵌入缓存（CACHE_QUERY_EMBED）、块嵌入缓存（CACHE_CHUNK_EMBED）各建一个独立
    LRUCache 实例，各实例容量均为 `cache.capacity`（默认 512，配置项，互不挤占）；
    调用方通过 `get_cache(kind)` 取对应实例。

    缓存不可用或内部异常时一律降级为“未命中”（get 返回 None，set 静默忽略），
    保证调用方可以无脑降级直查。
    """

    def __init__(self, capacity: int = DEFAULT_CAPACITY, enabled: bool = True):
        """初始化缓存。

        参数：
            capacity: LRU 最大条数（默认 512）
            enabled: 是否启用（关闭时 get 永远未命中、set 不保存）
        """
        self.capacity = max(1, int(capacity))
        self.enabled = bool(enabled)
        self._data: "OrderedDict[str, Any]" = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: str) -> Optional[Any]:
        """读缓存（命中时移到最近使用端）；未命中/关闭/异常返回 None。"""
        if not self.enabled:
            return None
        try:
            with self._lock:
                if key not in self._data:
                    return None
                self._data.move_to_end(key)
                return self._data[key]
        except Exception:
            return None

    def set(self, key: str, value: Any) -> None:
        """写缓存（超容量时淘汰最久未使用项）；关闭或异常时静默忽略。"""
        if not self.enabled:
            return
        try:
            with self._lock:
                self._data[key] = value
                self._data.move_to_end(key)
                while len(self._data) > self.capacity:
                    self._data.popitem(last=False)
        except Exception:
            return

    def delete(self, key: str) -> None:
        """删除单个键。"""
        with self._lock:
            self._data.pop(key, None)

    def invalidate(self, tag: str) -> int:
        """按标签/前缀失效：删除键中包含 tag 的条目，返回删除条数。

        参数：
            tag: 失效标签（如 chunk_id、unit_id、model_version、资料版本快照）
        说明：一个 LRUCache 实例只对应一类缓存（查询结果/查询嵌入/块嵌入三类缓存
              由 init_cache 分别创建独立实例，通过 get_cache(kind) 获取），
              因此本方法只在本实例内匹配，不需要 kind 参数；
              跨三类统一失效请用模块级 invalidate_all_tags(tag)。
        """
        removed = 0
        try:
            with self._lock:
                for key in list(self._data.keys()):
                    if tag and str(tag) in str(key):
                        self._data.pop(key, None)
                        removed += 1
        except Exception:
            return removed
        return removed

    def clear(self) -> None:
        """清空全部缓存。"""
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        """当前缓存条数。"""
        with self._lock:
            return len(self._data)


class RateLimiter:
    """限流计数：按 key（IP + 接口）统计固定时间窗口内的请求次数。

    默认固定 1 分钟窗口（T11 待确认）；进程内字典，多进程不共享。
    """

    def __init__(self, window_sec: int = DEFAULT_RATE_LIMIT_WINDOW_SEC, clock: Optional[Callable[[], float]] = None):
        """初始化限流器。

        参数：
            window_sec: 窗口长度（秒），默认 60
            clock: 时间函数（单测可注入假时钟），默认 time.time
        """
        self.window_sec = max(1, int(window_sec))
        self._clock = clock or time.time
        # key -> [窗口起始时间, 计数]
        self._buckets: dict[str, list] = {}
        self._lock = threading.RLock()

    def hit(self, key: str, limit: int) -> bool:
        """记录一次请求并判断是否超限。

        返回：True 表示本次请求允许通过；False 表示已超过 limit（请求应被拒绝）。
        规则：固定窗口——窗口内计数 >= limit 时拒绝并计入（后续仍拒绝）；
              窗口过期后重新计数。
        """
        if limit <= 0:
            return True
        now = self._clock()
        try:
            with self._lock:
                bucket = self._buckets.get(key)
                if bucket is None or now - bucket[0] >= self.window_sec or now < bucket[0]:
                    # 新窗口：从当前时间重新计数
                    bucket = [now, 0]
                    self._buckets[key] = bucket
                if bucket[1] >= limit:
                    # 已超限：拒绝本次请求（计数不再增加）
                    return False
                bucket[1] += 1
                return True
        except Exception:
            # 限流内部异常时放行（避免误伤正常请求），由调用方日志记录
            return True

    def remaining(self, key: str, limit: int) -> int:
        """查询当前窗口剩余可用次数（供测试/排查）。"""
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None or now - bucket[0] >= self.window_sec:
                return limit
            return max(0, limit - bucket[1])

    def reset(self) -> None:
        """清空全部限流计数。"""
        with self._lock:
            self._buckets.clear()


# ---------------------------------------------------------------------------
# 模块级单例与注入口（依赖注入：单测/评测可替换）
# ---------------------------------------------------------------------------
_cache: Optional[LRUCache] = None
_rate_limiter: Optional[RateLimiter] = None
_caches_by_kind: dict[str, LRUCache] = {}


def init_cache(capacity: int = DEFAULT_CAPACITY, enabled: bool = True) -> LRUCache:
    """初始化全局缓存实例（启动时调用；按三类分别建实例，避免相互挤占容量）。"""
    global _cache, _caches_by_kind
    _cache = LRUCache(capacity=capacity, enabled=enabled)
    _caches_by_kind = {
        CACHE_QUERY_RESULT: LRUCache(capacity=capacity, enabled=enabled),
        CACHE_QUERY_EMBED: LRUCache(capacity=capacity, enabled=enabled),
        CACHE_CHUNK_EMBED: LRUCache(capacity=capacity, enabled=enabled),
    }
    return _cache


def get_cache(kind: Optional[str] = None) -> LRUCache:
    """获取指定类型的缓存实例（未初始化时按默认配置懒加载）。"""
    global _cache
    if _cache is None:
        init_cache()
    if kind is None:
        return _cache  # type: ignore[return-value]
    if kind not in _caches_by_kind:
        _caches_by_kind[kind] = LRUCache(capacity=_cache.capacity if _cache else DEFAULT_CAPACITY,
                                         enabled=_cache.enabled if _cache else True)
    return _caches_by_kind[kind]


def set_cache(cache: Optional[LRUCache]) -> None:
    """注入/替换全局缓存实例（依赖注入入口；传 None 表示恢复懒加载）。"""
    global _cache
    _cache = cache


def get_rate_limiter() -> RateLimiter:
    """获取全局限流器（未初始化时懒加载）。"""
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = RateLimiter()
    return _rate_limiter


def set_rate_limiter(limiter: Optional[RateLimiter]) -> None:
    """注入/替换全局限流器（依赖注入入口；传 None 表示恢复懒加载）。"""
    global _rate_limiter
    _rate_limiter = limiter


def hit_rate_limit(key: str, limit: int, window_sec: int = DEFAULT_RATE_LIMIT_WINDOW_SEC) -> bool:
    """限流入口：记录一次请求并返回是否通过（True=允许，False=超限拒绝）。

    键格式约定：`rate:{client_ip}:{endpoint}`（由 routes_qa 构造后传入）。
    """
    limiter = get_rate_limiter()
    if window_sec and limiter.window_sec != int(window_sec):
        limiter = RateLimiter(window_sec=window_sec)
        set_rate_limiter(limiter)
    return limiter.hit(key, limit)


def invalidate_all_tags(tag: str) -> int:
    """按标签失效（发布/下架/重传/模型版本变更时调用）：清理三类缓存中包含 tag 的条目。"""
    removed = 0
    for kind in (CACHE_QUERY_RESULT, CACHE_QUERY_EMBED, CACHE_CHUNK_EMBED):
        removed += get_cache(kind).invalidate(tag)
    return removed


def reset_for_tests() -> None:
    """重置模块级单例（仅供单测使用）。"""
    global _cache, _rate_limiter, _caches_by_kind
    _cache = None
    _rate_limiter = None
    _caches_by_kind = {}


__all__ = [
    "CACHE_QUERY_RESULT",
    "CACHE_QUERY_EMBED",
    "CACHE_CHUNK_EMBED",
    "DEFAULT_CAPACITY",
    "DEFAULT_RATE_LIMIT_WINDOW_SEC",
    "normalize_question",
    "normalize_acl",
    "build_query_result_key",
    "build_query_embed_key",
    "build_chunk_embed_key",
    "LRUCache",
    "RateLimiter",
    "init_cache",
    "get_cache",
    "set_cache",
    "get_rate_limiter",
    "set_rate_limiter",
    "hit_rate_limit",
    "invalidate_all_tags",
    "reset_for_tests",
]
