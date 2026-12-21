# -*- coding: utf-8 -*-
"""Cleaner 清洗器组件（模块 6 · 离线导入链）。

职责（模块 6 SPEC §5.2 第 4 步 / 组件协议 protocols.Cleaner）：
  - 去噪：剔除页码/页眉页脚类噪声行（如“第 N 页”“Page N”）与 Markdown 分隔线；
  - 全半角与空白统一：使用 unicodedata.normalize("NFKC") 统一全半角；
    非表格行压缩连续空白为单空格、去除行尾空白；连续空行折叠为单个空行；
  - 段落去重：相同段落（以空行分隔的文本块）只保留首次出现，避免重复噪声段落；
  - 保留标题层级（Section.title_path 原样保留）；
  - 原文与清洗文本各存一份：清洗后文本写入返回的 Section.text；
    原文保存在实例旁路属性 `last_original`（section_id → 原文），供重跑/比对（T12 默认口径）。

边界：本组件只 import `rag.contracts.models` 与标准库，不 import 其他组件与 infra。
"""
import re
import unicodedata

from rag.contracts.models import Section

# 页眉页脚类噪声行（与 Parser 同口径；组件间不互相 import，规则各自维护）
_NOISE_RE = re.compile(
    r"^\s*(?:"
    r"第\s*\d+\s*页(?:\s*[/／]\s*共\s*\d+\s*页)?"
    r"|共\s*\d+\s*页\s*第\s*\d+\s*页"
    r"|page\s+\d+(?:\s+of\s+\d+)?"
    r"|-\s*\d+\s*-"
    r"|\d+"
    r")\s*$",
    re.IGNORECASE,
)

# Markdown 分隔线
_HR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")


class TextCleaner:
    """文本清洗器：去噪、全半角/空白统一、段落去重、保留标题层级。"""

    def __init__(self):
        """初始化清洗器（无状态配置；每次 clean 重置原文旁路记录）。"""
        # 旁路属性：section_id → 清洗前的原文（原文与清洗文本各存一份）
        self.last_original: dict[str, str] = {}

    def clean(self, sections: list[Section]) -> list[Section]:
        """清洗 Section 列表 → 清洗后的 Section 列表。

        参数：
            sections: Parser 输出的 Section 列表
        返回：
            list[Section]：section_id/doc_id/title_path/page 保持不变，text 为清洗后文本；
            清洗后正文为空的 Section 被跳过。
        """
        self.last_original = {}
        result: list[Section] = []
        # 跨 Section 的段落去重集合（同一资料内重复段落只保留首次出现）
        seen_blocks: set[str] = set()
        for section in sections or []:
            self.last_original[section.section_id] = section.text
            cleaned = self._clean_text(section.text, seen_blocks)
            if not cleaned.strip():
                continue
            result.append(
                Section(
                    section_id=section.section_id,
                    doc_id=section.doc_id,
                    title_path=list(section.title_path or []),
                    page=section.page,
                    text=cleaned,
                )
            )
        return result

    def _clean_text(self, text: str, seen_blocks: set[str]) -> str:
        """清洗单段 Section 正文：NFKC → 逐行规整/去噪 → 段落块去重 → 空行折叠。"""
        # 全半角统一与兼容字符规范化（NFKC）
        normalized = unicodedata.normalize("NFKC", str(text or ""))
        normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")

        lines: list[str] = []
        for raw in normalized.split("\n"):
            line = raw.rstrip()
            # 去噪：页码/页眉页脚噪声与分隔线
            if _NOISE_RE.match(line) or _HR_RE.match(line):
                continue
            if line.lstrip().startswith("|"):
                # 表格行保留原有列结构，仅去行尾空白
                line = line.rstrip()
            else:
                # 非表格行：去首尾空白并把连续空白（含全角空格经 NFKC 后的空格）压缩为单空格
                line = re.sub(r"[ \t]+", " ", line.strip())
            lines.append(line)

        # 以空行切分段落块（列表项连续行算同一块）
        blocks: list[str] = []
        current: list[str] = []
        for line in lines:
            if line.strip() == "":
                if current:
                    blocks.append("\n".join(current))
                    current = []
            else:
                current.append(line)
        if current:
            blocks.append("\n".join(current))

        # 段落去重：相同段落只保留首次出现
        kept: list[str] = []
        for block in blocks:
            key = block.strip()
            if not key or key in seen_blocks:
                continue
            seen_blocks.add(key)
            kept.append(block)
        return "\n\n".join(kept)


__all__ = ["TextCleaner"]
