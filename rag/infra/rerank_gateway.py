# -*- coding: utf-8 -*-
"""重排模型网关（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.6 / 总纲 3.7）：
  - bge-reranker-base 交叉编码器重排（P1，`rerank.enabled` 默认 false）；
  - 接口：rerank(query, texts, top_n) -> list[float|dict]（按相关性降序分数/带索引结果）；
  - 超时 `rerank.timeout`（默认 10s）；
  - **rerank 属 P1，默认失败不重试直接降级**（由调用方模块 7 捕获异常后使用融合序）；
    如需按总纲 8.2 同口径 2 次指数退避再降级，由编排层在 `rerank` 步骤处理；
  - 成功后返回每个候选的相关性分数列表（与 texts 顺序对应），仅保留 top_n。

SDK 约束：FlagEmbedding / torch / httpx 类型只在文件内部出现（延迟 import）。
单测用注入的 score_fn / 假客户端避免加载重依赖。
"""
import threading
import time
from typing import Any, Callable, Optional

from rag.infra.errors import CODE_DEPENDENCY_UNAVAILABLE, GatewayError

DEFAULT_MODEL_NAME = "BAAI/bge-reranker-base"
DEFAULT_TIMEOUT = 10


class RerankGateway:
    """重排网关：对 (query, texts) 打分并按 top_n 截断返回。"""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL_NAME,
        timeout: int = DEFAULT_TIMEOUT,
        enabled: bool = False,
        score_fn: Optional[Callable[[str, list[str]], list[float]]] = None,
        api_base: str = "",
        api_key: str = "",
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        """初始化重排网关。

        参数：
            model_name: 重排模型名（默认 bge-reranker-base）
            timeout: 超时（秒，默认 10）
            enabled: 是否启用（P1，默认 false；未启用时调用直接抛异常，由调用方降级）
            score_fn: 可注入的打分函数（单测/替换实现；入参 (query, texts) → 分数列表）
            api_base / api_key: 可选 HTTP 重排服务地址与密钥
            sleep_fn: 保留参数（默认不重试；编排层如需重试自行处理）
        """
        self.model_name = model_name or DEFAULT_MODEL_NAME
        self.timeout = int(timeout or DEFAULT_TIMEOUT)
        self.enabled = bool(enabled)
        self._score_fn = score_fn
        self.api_base = api_base
        self.api_key = api_key
        self._sleep = sleep_fn
        self._model: Optional[Any] = None
        self._lock = threading.Lock()

    def _get_model(self) -> Any:
        """懒加载本地 bge-reranker（FlagEmbedding 只在真正调用时才 import）。"""
        if self._model is None:
            with self._lock:
                if self._model is None:
                    try:
                        from FlagEmbedding import FlagReranker  # 重依赖，延迟 import
                    except Exception as exc:  # pragma: no cover
                        raise GatewayError(
                            CODE_DEPENDENCY_UNAVAILABLE, "重排模型依赖不可用：%s" % type(exc).__name__
                        ) from exc
                    try:
                        self._model = FlagReranker(self.model_name, use_fp16=False)
                    except Exception as exc:
                        raise GatewayError(
                            CODE_DEPENDENCY_UNAVAILABLE, "重排模型加载失败：%s" % type(exc).__name__
                        ) from exc
        return self._model

    def rerank(self, query: str, texts: list[str], top_n: int = 5) -> list[float]:
        """对候选文本打分并按 top_n 截断，返回与入参 texts 顺序对应的相关性分数列表。

        失败（未启用/依赖不可用/异常）一律抛 GatewayError(5005)，由模块 7 捕获后
        降级为融合序（默认不重试，P1；T2 待确认）。
        """
        if not self.enabled:
            # P1 默认不启用：明确提示由调用方降级
            raise GatewayError(CODE_DEPENDENCY_UNAVAILABLE, "重排未启用（rerank.enabled=false）")
        candidates = [str(t) for t in (texts or [])]
        if not candidates:
            return []
        try:
            if self._score_fn is not None:
                scores = [float(s) for s in self._score_fn(str(query), candidates)]
            elif self.api_base:
                scores = self._score_api(str(query), candidates)
            else:
                model = self._get_model()
                pairs = [[str(query), t] for t in candidates]
                raw = model.compute_score(pairs)
                if isinstance(raw, (int, float)):
                    scores = [float(raw)]
                else:
                    scores = [float(s) for s in raw]
            if len(scores) != len(candidates):
                raise ValueError("重排返回分数数量与候选数量不一致")
            # 只保留 top_n：按分数降序取对应索引的前 top_n 个，再按原顺序返回其分数
            # （调用方按分数自行排序；这里返回的列表长度 = min(top_n, 候选数)）
            order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[: max(0, int(top_n or 0)) or len(scores)]
            order_sorted = sorted(order)
            return [scores[i] for i in order_sorted]
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(CODE_DEPENDENCY_UNAVAILABLE, "重排服务失败：%s" % type(exc).__name__) from exc

    def _score_api(self, query: str, candidates: list[str]) -> list[float]:
        """通过 HTTP 重排服务打分（备用；httpx 延迟 import）。"""
        try:
            import httpx
        except Exception as exc:  # pragma: no cover
            raise GatewayError(CODE_DEPENDENCY_UNAVAILABLE, "httpx 依赖不可用") from exc
        headers = {"Authorization": "Bearer %s" % self.api_key} if self.api_key else {}
        resp = httpx.post(
            "%s/rerank" % self.api_base.rstrip("/"),
            json={"model": self.model_name, "query": query, "texts": candidates},
            headers=headers,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json().get("results") or []
        scores = [0.0] * len(candidates)
        for item in data:
            idx = int(item.get("index", 0))
            if 0 <= idx < len(scores):
                scores[idx] = float(item.get("relevance_score", item.get("score", 0.0)))
        return scores


# ---------------------------------------------------------------------------
# 模块级单例与注入口
# ---------------------------------------------------------------------------
_gateway: Optional[RerankGateway] = None
_gateway_lock = threading.Lock()


def get_rerank_gateway() -> RerankGateway:
    """获取模块级重排网关（未初始化时按当前配置懒加载；默认禁用）。"""
    global _gateway
    if _gateway is None:
        with _gateway_lock:
            if _gateway is None:
                from rag.infra.config import get_settings

                s = get_settings()
                _gateway = RerankGateway(
                    model_name=str(s.get("rerank.model_name") or DEFAULT_MODEL_NAME),
                    timeout=int(s.get("rerank.timeout") or DEFAULT_TIMEOUT),
                    enabled=bool(s.get("rerank.enabled")),
                )
    return _gateway


def set_rerank_gateway(gateway: Optional[RerankGateway]) -> None:
    """注入/替换重排网关（依赖注入入口；传 None 恢复懒加载）。"""
    global _gateway
    _gateway = gateway


__all__ = [
    "DEFAULT_MODEL_NAME",
    "DEFAULT_TIMEOUT",
    "RerankGateway",
    "get_rerank_gateway",
    "set_rerank_gateway",
]
