# -*- coding: utf-8 -*-
"""组件注册表（模块 7 · 在线查询链）。

职责（模块 7 SPEC §4.3 / §6.1 / 总纲 7.2）：
  - 按配置名注册/获取组件实现，编排层（`query_pipeline.py`）只经本注册表取组件，
    不直接 import 具体组件实现；
  - 组件类别：`rewriter`、`router`、`fuser`、`reranker`、`context_builder`、`generator`，
    以及按路线名索引的 `retrievers`（`{"dense": ..., "sparse": ...}`）；
  - 默认实现首次 `get_component` 时懒加载并实例化；替换实现（换检索路、换模型、
    单测/评测注入假实现）只改注册表（`register_component`），编排代码不变。

说明（待确认）：组件“配置名”当前即类别名与路线名；是否支持在 `config.yaml`
按 `component.*` 键覆盖实现名，待模块 8/7 评审确认，本期以 `register_component` 注入。
"""
import importlib
import threading
from typing import Any, Optional

# 单例组件类别 → (module, class)
DEFAULT_COMPONENTS = {
    "rewriter": ("rag.components.rewriter", "LLMRewriter"),
    "router": ("rag.components.router", "RuleRouter"),
    "fuser": ("rag.components.fuser", "RRFFuser"),
    "reranker": ("rag.components.reranker", "GatewayReranker"),
    "context_builder": ("rag.components.context_builder", "BudgetContextBuilder"),
    "generator": ("rag.components.generator", "LLMGenerator"),
}

# 召回路线名 → (module, class)：retrievers={"dense": DenseRetriever, "sparse": SparseRetriever}
DEFAULT_RETRIEVERS = {
    "dense": ("rag.components.retriever", "DenseRetriever"),
    "sparse": ("rag.components.retriever", "SparseRetriever"),
}

# 注册表：(kind, name) → 实现实例/类/工厂
_registry: dict = {}
_lock = threading.RLock()


def register_component(kind: str, impl: Any, name: Optional[str] = None) -> None:
    """注册/替换组件实现。

    参数：
        kind: 组件类别（rewriter/router/fuser/reranker/context_builder/generator/retrievers）
        impl: 实现实例（或类，首次 get 时实例化）
        name: 路线名（仅 retrievers 需要，如 dense / sparse）
    """
    key = (str(kind), str(name or ""))
    with _lock:
        _registry[key] = impl


def get_component(kind: str, name: Optional[str] = None) -> Any:
    """按类别（与可选路线名）获取组件实现；未注册时懒加载默认实现并缓存实例。"""
    key = (str(kind), str(name or ""))
    with _lock:
        if key in _registry:
            impl = _registry[key]
            # 注册的是类时，首次取用实例化（单例缓存）
            if isinstance(impl, type):
                impl = impl()
                _registry[key] = impl
            return impl
        if key[0] == "retrievers":
            source = DEFAULT_RETRIEVERS.get(key[1])
        else:
            source = DEFAULT_COMPONENTS.get(key[0])
        if source is None:
            raise ValueError("未注册的组件：%s%s" % (kind, ("/" + name) if name else ""))
        module = importlib.import_module(source[0])
        cls = getattr(module, source[1])
        impl = cls()
        _registry[key] = impl
        return impl


def get_retriever(lane: str) -> Any:
    """按路线名获取召回器实现（dense / sparse）。"""
    return get_component("retrievers", name=lane)


def reset_registry_for_tests() -> None:
    """清空注册表（仅供单测使用；清空后再次 get 会回到默认实现）。"""
    with _lock:
        _registry.clear()


__all__ = [
    "DEFAULT_COMPONENTS",
    "DEFAULT_RETRIEVERS",
    "register_component",
    "get_component",
    "get_retriever",
    "reset_registry_for_tests",
]
