# -*- coding: utf-8 -*-
"""Router 路由器组件（模块 7 · 在线查询链）。

职责（模块 7 SPEC §4.3 / §5.1 第 2 步 / T10）：
  - `route(q, subs) -> RoutePlan`：输出策略（direct / retrieve / clarify / abstain）
    与召回参数（lanes / k_per_lane / top_n / token_budget）；
  - 默认（P0）：`strategy="retrieve"`、`lanes=["dense","sparse"]`、
    `k_per_lane=20`、`top_n=5`、`token_budget=4000`（D12，可配置、待评测校准）；
  - 支持显式配置（`route.strategy`）或关键词触发 `abstain` 分支（`route.abstain_keywords`）；
  - `direct` / `clarify` 本期默认不启用（T10），枚举保留在 `contracts/models.py`。

边界：本组件只 import `rag.contracts.models` 与 `rag.infra.config`，不 import 其他组件。
"""
from typing import Any, Optional

from rag.contracts.models import (
    ROUTE_STRATEGIES,
    STRATEGY_ABSTAIN,
    STRATEGY_RETRIEVE,
    Query,
    RoutePlan,
    SubQuery,
)
from rag.infra.config import get_settings

# 默认召回路线（总纲 D12）
DEFAULT_LANES = ["dense", "sparse"]
# 默认召回参数（总纲 D12，可配置、待评测校准）
DEFAULT_K_PER_LANE = 20
DEFAULT_TOP_N = 5
DEFAULT_TOKEN_BUDGET = 4000


class RuleRouter:
    """规则路由器：默认 retrieve + D12 参数；支持显式配置/关键词触发 abstain。"""

    def __init__(
        self,
        strategy: Optional[str] = None,
        abstain_keywords: Optional[list] = None,
        settings: Optional[Any] = None,
    ):
        """初始化路由器。

        参数：
            strategy: 显式指定策略（仅 retrieve / abstain 本期生效；None 时读配置 route.strategy）
            abstain_keywords: 触发 abstain 的关键词列表（None 时读配置 route.abstain_keywords）
            settings: 可注入配置对象；None 时取当前配置
        """
        self._strategy = strategy
        self._abstain_keywords = abstain_keywords
        self._settings = settings

    def _get_settings(self) -> Any:
        """获取配置对象（注入优先）。"""
        return self._settings if self._settings is not None else get_settings()

    def _resolve_strategy(self, question: str, settings: Any) -> str:
        """确定路由策略：显式配置 > 关键词触发 > 默认 retrieve。

        说明（T10 默认口径）：direct / clarify 本期不启用；仅 retrieve / abstain 生效。
        """
        explicit = self._strategy
        if explicit is None:
            explicit = settings.get("route.strategy")
        if explicit is not None and str(explicit) in ROUTE_STRATEGIES:
            if str(explicit) in (STRATEGY_RETRIEVE, STRATEGY_ABSTAIN):
                return str(explicit)
        keywords = self._abstain_keywords
        if keywords is None:
            keywords = settings.get("route.abstain_keywords")
        if isinstance(keywords, str):
            keywords = [k for k in keywords.split(",") if k.strip()]
        if keywords:
            text = str(question or "")
            for kw in keywords:
                if str(kw).strip() and str(kw).strip() in text:
                    # 问题命中配置的 abstain 关键词 → 直接拒答
                    return STRATEGY_ABSTAIN
        # 默认 retrieve（T10）
        return STRATEGY_RETRIEVE

    def route(self, q: Query, subs: list[SubQuery]) -> RoutePlan:
        """生成路由计划 → RoutePlan（默认 retrieve + D12 参数）。"""
        settings = self._get_settings()
        strategy = self._resolve_strategy(getattr(q, "text", ""), settings)
        # 召回路线：默认 ["dense","sparse"]；允许配置 route.lanes 覆盖（过滤非法值）
        lanes_cfg = settings.get("route.lanes")
        if isinstance(lanes_cfg, (list, tuple)) and lanes_cfg:
            lanes = [str(x) for x in lanes_cfg if str(x) in ("dense", "sparse")]
        else:
            lanes = list(DEFAULT_LANES)
        if not lanes:
            lanes = list(DEFAULT_LANES)
        # D12 默认参数（可配置、待评测校准）
        k_per_lane = settings.get_int("retrieval.k_per_lane", DEFAULT_K_PER_LANE)
        top_n = settings.get_int("retrieval.top_n", DEFAULT_TOP_N)
        token_budget = settings.get_int("retrieval.token_budget", DEFAULT_TOKEN_BUDGET)
        # 参数越界保护：回退默认值
        if k_per_lane <= 0:
            k_per_lane = DEFAULT_K_PER_LANE
        if top_n <= 0:
            top_n = DEFAULT_TOP_N
        if token_budget <= 0:
            token_budget = DEFAULT_TOKEN_BUDGET
        return RoutePlan(
            strategy=strategy,
            lanes=lanes,
            k_per_lane=k_per_lane,
            top_n=top_n,
            token_budget=token_budget,
        )


__all__ = [
    "DEFAULT_LANES",
    "DEFAULT_K_PER_LANE",
    "DEFAULT_TOP_N",
    "DEFAULT_TOKEN_BUDGET",
    "RuleRouter",
]
