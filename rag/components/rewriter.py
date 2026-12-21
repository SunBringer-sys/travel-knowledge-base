# -*- coding: utf-8 -*-
"""Rewriter 改写器组件（模块 7 · 在线查询链）。

职责（模块 7 SPEC T1 / 总纲 4.3 组件清单）：
  - `rewrite(q) -> list[SubQuery]`：问题改写/约束解析；
  - `rewrite.enabled=false`（P0 默认）直接直通：返回
    `[SubQuery(text=原问题, filters={}, origin="original")]`，不调用模型；
  - `rewrite.enabled=true`（P1）调用 `llm_gateway.chat` 按 `resources/prompts/rewriter.md`
    改写为一到多条子查询（`origin="rewritten"`），且**原问题保留**（先放原问题子查询）；
    改写不得增加用户未说的条件；
  - 改写失败时向上抛异常，由编排层（`query_pipeline`）回退原问题并在 `rewrite` 记 `error`。

边界：本组件只 import `rag.contracts.models` 与 `rag.infra`（config / llm_gateway / logging），
不 import 其他组件。
"""
import os
from typing import Any, Optional

from rag.contracts.models import ORIGIN_ORIGINAL, ORIGIN_REWRITTEN, Query, SubQuery
from rag.infra.config import get_settings
from rag.infra.llm_gateway import get_llm_gateway
from rag.infra.logging import get_logger

logger = get_logger("rewriter")

# 项目根目录：rag/components/rewriter.py → 上三级
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 改写提示词模板路径（resources/prompts/rewriter.md）
_PROMPT_PATH = os.path.join(_PROJECT_ROOT, "resources", "prompts", "rewriter.md")


def _load_rewriter_prompt() -> str:
    """读取改写提示词模板；文件缺失时使用内置默认模板（默认口径（待确认））。"""
    try:
        with open(_PROMPT_PATH, "r", encoding="utf-8") as fh:
            content = fh.read()
        # 去掉文件头注释行（以单个 "# " 开头的说明行），保留正文模板
        lines = [ln for ln in content.splitlines() if not ln.startswith("# ")]
        text = "\n".join(lines).strip()
        if text:
            return text
    except Exception:
        pass
    return "你是旅游知识库的查询改写助手。请把用户问题改写为一到两条用于检索的子查询，每行一条，不增加用户未说的条件：\n{question}"


class LLMRewriter:
    """改写器：P0 直通原问题；P1 经大模型改写（失败抛异常由编排层回退）。"""

    def __init__(self, gateway: Optional[Any] = None, settings: Optional[Any] = None):
        """初始化改写器。

        参数：
            gateway: 可注入的大模型网关（需实现 chat(messages) -> str）；None 时取模块级单例
            settings: 可注入配置对象；None 时取当前配置 get_settings()
        """
        self._gateway = gateway
        self._settings = settings

    def _get_settings(self) -> Any:
        """获取配置对象（注入优先）。"""
        return self._settings if self._settings is not None else get_settings()

    def _get_gateway(self) -> Any:
        """获取大模型网关（注入优先）。"""
        return self._gateway if self._gateway is not None else get_llm_gateway()

    def rewrite(self, q: Query) -> list[SubQuery]:
        """改写查询 → 子查询列表。

        - rewrite.enabled=false（默认 P0）：直通原问题，不调用模型；
        - rewrite.enabled=true（P1）：调模型改写；原问题保留在首位（不得增加用户未说的条件）。
        """
        question = str(getattr(q, "text", "") or "")
        settings = self._get_settings()
        if not settings.get_bool("rewrite.enabled", False):
            # P0 默认（T1）：直通原问题，filters 为空、origin=original
            return [SubQuery(text=question, filters={}, origin=ORIGIN_ORIGINAL)]

        # P1：调用大模型改写（失败向上抛，由编排层回退原问题）
        template = _load_rewriter_prompt()
        prompt = template.replace("{question}", question)
        raw = self._get_gateway().chat([{"role": "user", "content": prompt}])
        results: list[SubQuery] = [
            SubQuery(text=question, filters={}, origin=ORIGIN_ORIGINAL)
        ]
        seen = {question.strip()}
        for line in str(raw or "").splitlines():
            text = line.strip()
            # 清理常见编号前缀（如 "1. " / "- "）
            for prefix in ("1.", "2.", "3.", "-", "*", "•"):
                if text.startswith(prefix):
                    text = text[len(prefix):].strip()
            if not text or text in seen:
                continue
            seen.add(text)
            results.append(SubQuery(text=text, filters={}, origin=ORIGIN_REWRITTEN))
        return results


__all__ = ["LLMRewriter"]
