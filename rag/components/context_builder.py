# -*- coding: utf-8 -*-
"""ContextBuilder 上下文构建器组件（模块 7 · 在线查询链）。

职责（模块 7 SPEC §4.3 / §5.1 第 6 步 / 总纲 D14）：
  - `build(ranked, token_budget) -> list[ContextBlock]`：在 `token_budget` 预算内按排名挑块；
  - 按 `chunk_id` 去重合并；**首尾放高相关**（高相关块放首尾位置，对抗“中间遗忘”）；
  - 每块生成 `ContextBlock(cid, text, origin, chunk_id)`，`cid` 从 1 递增（1..n）；
  - `origin` 按“资料名称 › 章节 › 页/行号”经 `biz_repo` 只读回查组装
    （`chunk_id → KnowledgeUnit → TravelMaterial/Section/source_locator`）；
    回查失败时用 `Chunk.breadcrumb` 兜底并记日志（默认口径，待确认）。

token 估算（默认口径（待确认））：近似按字符数估算（CJK 1 字≈1 token，非 CJK 4 字符≈1 token）。

边界：本组件只 import `rag.contracts.models`、`rag.infra`（biz_repo、logging），不 import 其他组件。
"""
import re
from typing import Any, Optional

from rag.contracts.models import ContextBlock, ScoredChunk
from rag.infra.biz_repo import get_biz_repo
from rag.infra.logging import get_logger

logger = get_logger("context_builder")

# CJK 与英文词估算（与 Chunker 的口径保持近似一致；默认口径（待确认））
_CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]")


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（CJK 1 字≈1 token；其它字符 4 字符≈1 token，默认口径（待确认））。"""
    s = str(text or "")
    cjk = len(_CJK_RE.findall(s))
    rest = re.sub(r"\s+", "", _CJK_RE.sub(" ", s))
    return cjk + max(0, len(rest) // 4)


class BudgetContextBuilder:
    """上下文构建器：预算内挑块、去重合并、首尾放高相关、cid 从 1 递增。"""

    def __init__(self, biz_repo: Optional[Any] = None):
        """初始化上下文构建器。

        参数：
            biz_repo: 可注入的业务库仓储（用于回查 KnowledgeUnit/TravelMaterial/Section 组装 origin）；
                      None 时取 get_biz_repo()
        """
        self._biz_repo = biz_repo

    def _get_repo(self) -> Any:
        """获取业务库仓储（注入优先）。"""
        return self._biz_repo if self._biz_repo is not None else get_biz_repo()

    # ------------------------------------------------------------------
    # origin 组装（经 biz_repo 只读回查）
    # ------------------------------------------------------------------
    def _build_origin(self, scored: ScoredChunk) -> str:
        """组装 ContextBlock.origin：“资料名称 › 章节 › 页/行号”；回查失败用 breadcrumb 兜底。"""
        chunk = scored.chunk
        chunk_id = str(getattr(chunk, "chunk_id", "") or "")
        fallback = str(getattr(chunk, "breadcrumb", "") or "")
        try:
            repo = self._get_repo()
            unit = repo.get_unit_by_chunk_id(chunk_id) if chunk_id else None
        except Exception as exc:
            logger.warning("上下文 origin 回查失败，使用 breadcrumb 兜底：chunk_id=%s（%s）" % (
                chunk_id, type(exc).__name__))
            unit = None
        if not unit:
            return fallback
        parts: list[str] = []
        # 资料名称：KnowledgeUnit.source_material_id + source_material_version → TravelMaterial.title
        material_id = str(unit.get("source_material_id") or "")
        version = str(unit.get("source_material_version") or "")
        material_title = ""
        if material_id:
            try:
                repo = self._get_repo()
                material = repo.get_material(material_id, version) if version else None
                if material is None:
                    material = repo.get_material(material_id)
                material_title = str((material or {}).get("title") or "")
            except Exception as exc:
                logger.warning("上下文 origin 回查资料失败：material_id=%s（%s）" % (
                    material_id, type(exc).__name__))
        if material_title:
            parts.append(material_title)
        # 章节：Section.title_path（取不到时用 source_locator.title_path）
        locator = unit.get("source_locator") if isinstance(unit.get("source_locator"), dict) else {}
        title_path: list = []
        section_id = unit.get("source_section_id")
        if section_id:
            try:
                section = self._get_repo().get_section(str(section_id))
                if section and isinstance(section.get("title_path"), list):
                    title_path = [str(t) for t in section["title_path"] if str(t)]
            except Exception as exc:
                logger.warning("上下文 origin 回查章节失败：section_id=%s（%s）" % (
                    section_id, type(exc).__name__))
        if not title_path and isinstance(locator.get("title_path"), list):
            title_path = [str(t) for t in locator["title_path"] if str(t)]
        # 避免资料名与标题路径首项重复
        if title_path and material_title and title_path[0] == material_title:
            title_path = title_path[1:]
        for t in title_path:
            parts.append(t)
        # 页码/行号（source_locator.page / start_line / end_line）
        page = locator.get("page")
        start_line = locator.get("start_line")
        end_line = locator.get("end_line")
        if page is not None and str(page) != "":
            parts.append("第 %s 页" % page)
        elif start_line is not None and str(start_line) != "":
            if end_line is not None and str(end_line) != "" and str(end_line) != str(start_line):
                parts.append("第 %s~%s 行" % (start_line, end_line))
            else:
                parts.append("第 %s 行" % start_line)
        text = " › ".join([p for p in parts if p])
        # 回查结果为空时回退 breadcrumb
        return text or fallback

    # ------------------------------------------------------------------
    # 预算内挑块 + 首尾布局
    # ------------------------------------------------------------------
    def build(self, ranked: list[ScoredChunk], token_budget: int) -> list[ContextBlock]:
        """构建上下文块 → ContextBlock 列表（cid 从 1 递增，带 origin 出处）。

        参数：
            ranked: 重排/融合后的 ScoredChunk 列表（按相关度降序）
            token_budget: 上下文字符预算（`retrieval.token_budget`，默认 4000）
        返回：
            list[ContextBlock]：按“首尾放高相关”排布，cid 1..n 对应排布后顺序
        """
        items = list(ranked or [])
        if not items:
            return []
        try:
            budget = int(token_budget)
        except (TypeError, ValueError):
            budget = 0
        if budget <= 0:
            return []

        # 1) 按 chunk_id 去重（保留排名靠前的一条）
        chosen: list[ScoredChunk] = []
        seen: set = set()
        for scored in items:
            chunk = getattr(scored, "chunk", None)
            if chunk is None:
                continue
            chunk_id = str(getattr(chunk, "chunk_id", "") or "")
            key = chunk_id or str(getattr(chunk, "text", "") or "")
            if key in seen:
                continue
            seen.add(key)
            chosen.append(scored)

        # 2) 预算内按排名挑块（排名靠前优先，超出预算停止累加）
        used = 0
        picked: list[ScoredChunk] = []
        for scored in chosen:
            cost = estimate_tokens(getattr(scored.chunk, "text", ""))
            if picked and used + cost > budget:
                break
            if not picked and cost > budget:
                # 首块就超预算：仍保留首块（截断到预算字符内），避免空上下文
                picked.append(scored)
                used += cost
                break
            picked.append(scored)
            used += cost
            if used >= budget:
                break
        if not picked:
            return []

        # 3) 首尾放高相关：排名 0 → 首，1 → 尾，2 → 首二，3 → 尾二 …（对抗“中间遗忘”）
        ordered: list[ScoredChunk] = []
        front: list[ScoredChunk] = []
        back: list[ScoredChunk] = []
        for idx, scored in enumerate(picked):
            if idx % 2 == 0:
                front.append(scored)
            else:
                back.append(scored)
        ordered = front + list(reversed(back))

        # 4) 逐块组装 ContextBlock（cid 从 1 递增；origin 回查组装）
        blocks: list[ContextBlock] = []
        for idx, scored in enumerate(ordered, start=1):
            chunk = scored.chunk
            text = str(getattr(chunk, "text", "") or "")
            # 单块文本超预算时截断（保留前 budget 个字符，默认口径（待确认））
            if estimate_tokens(text) > budget and budget > 0:
                text = text[: max(1, budget)]
            blocks.append(
                ContextBlock(
                    cid=idx,
                    text=text,
                    origin=self._build_origin(scored),
                    chunk_id=str(getattr(chunk, "chunk_id", "") or ""),
                )
            )
        return blocks


__all__ = ["estimate_tokens", "BudgetContextBuilder"]
