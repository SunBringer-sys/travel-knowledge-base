# -*- coding: utf-8 -*-
"""Chunker 分块器组件（模块 6 · 离线导入链）。

职责（模块 6 SPEC §5.2 第 5 步 / 组件协议 protocols.Chunker）：
  - 结构感知分块：按 Section（标题小节）→ 段落（空行分隔）优先级切分，
    段落超长时按句子/行进一步切分；默认每块 300~600 token、相邻块重叠 10%~15%；
    参数来自配置 `chunk.target_tokens`（形如 "300~600"）与 `chunk.overlap_ratio`（默认 0.12）；
  - 每块注入 breadcrumb（`title_path` 用 " › " 连接）；
  - 生成确定性 unit_id（`unit_` + sha1(doc_id|version|section_id|序号) 前 12 位），
    同版本重复解析得到相同 unit_id（T8/T9 默认口径），配合仓储 INSERT OR REPLACE 幂等；
  - **chunk_id 保持为空字符串**（待发布为空，发布成功写入 Milvus 后才生成并写回 KnowledgeUnit）；
  - metadata 带业务元数据：unit_id、title、doc_id、category_code、source_section_id、
    source_material_version、source_locator（title_path + 起止行号，可带 page）。

token 估算（默认口径，可替换）：CJK 字符按 1 字 ≈ 1 token；非 CJK 连续字母数字按 4 字符 ≈ 1 token。

边界：本组件只 import `rag.contracts.models`、`rag.infra.config` 与标准库，
不 import 其他组件与外部存储。
"""
import hashlib
import re
import unicodedata
from typing import Optional

from rag.contracts.models import Chunk, Section
from rag.infra.config import get_settings

# 默认分块参数（与模块 8 配置默认值一致：chunk.target_tokens=300~600、chunk.overlap_ratio=0.12）
DEFAULT_TARGET_TOKENS = "300~600"
DEFAULT_OVERLAP_RATIO = 0.12

# CJK 字符（粗略判断：汉字/假名/谚文/全角标点）
_CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]")
# 非 CJK 连续字符（英文单词/数字）
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
# 句子切分：中文/英文句末标点后的位置
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（CJK 字符 1 字≈1 token；英文/数字 4 字符≈1 token）。"""
    s = str(text or "")
    cjk = len(_CJK_RE.findall(s))
    # 去掉 CJK 字符后，仅统计非空白字符（空白不单独计 token）
    rest = _CJK_RE.sub(" ", s)
    non_space = re.sub(r"\s+", "", rest)
    words = _WORD_RE.findall(rest)
    # 非 CJK 部分：按字符数 / 4 估算（至少按单词数计 1）
    latin = max(len(words), len(non_space) // 4)
    return cjk + latin


def parse_target_tokens(value) -> tuple[int, int]:
    """解析 `chunk.target_tokens`（如 "300~600"）为 (下限, 上限)；非法值回退默认 300~600。"""
    default_min, default_max = 300, 600
    if isinstance(value, (int, float)):
        n = max(1, int(value))
        return n, n
    text = str(value or "").strip()
    parts = re.split(r"\s*[~～\-]\s*", text)
    try:
        if len(parts) >= 2 and parts[0] and parts[1]:
            lo, hi = int(parts[0]), int(parts[1])
            if lo > 0 and hi >= lo:
                return lo, hi
        if len(parts) == 1 and parts[0]:
            n = int(parts[0])
            if n > 0:
                return n, n
    except (TypeError, ValueError):
        pass
    return default_min, default_max


class StructureAwareChunker:
    """结构感知分块器：Section → Chunk 列表（默认 300~600 token、重叠 10%~15%）。"""

    def __init__(
        self,
        doc_id: str = "",
        version: str = "",
        target_tokens: Optional[object] = None,
        overlap_ratio: Optional[float] = None,
        category_code: str = "",
        title: str = "",
    ):
        """初始化分块器。

        参数：
            doc_id: 资料编号（= material_id，写入 Chunk.doc_id）
            version: 资料版本（参与 unit_id 确定性生成与 metadata.source_material_version）
            target_tokens: 每块目标 token 区间（默认取配置 chunk.target_tokens="300~600"）
            overlap_ratio: 相邻块重叠比例（默认取配置 chunk.overlap_ratio=0.12）
            category_code: 资料分类编码（写入 metadata）
            title: 资料标题（用于生成 KnowledgeUnit.title 兜底）
        """
        settings = None
        if target_tokens is None or overlap_ratio is None:
            try:
                settings = get_settings()
            except Exception:
                settings = None
        if target_tokens is None:
            target_tokens = settings.get("chunk.target_tokens") if settings is not None else DEFAULT_TARGET_TOKENS
        if overlap_ratio is None:
            overlap_ratio = settings.get("chunk.overlap_ratio") if settings is not None else DEFAULT_OVERLAP_RATIO
        self.doc_id = str(doc_id or "")
        self.version = str(version or "")
        self.category_code = str(category_code or "")
        self.title = str(title or "")
        self.min_tokens, self.max_tokens = parse_target_tokens(target_tokens)
        try:
            ratio = float(overlap_ratio)
        except (TypeError, ValueError):
            ratio = DEFAULT_OVERLAP_RATIO
        # 重叠比例限制在 [0, 0.5) 内，避免重叠不小于块长导致死循环
        self.overlap_ratio = min(max(ratio, 0.0), 0.49)
        self.overlap_tokens = int(self.max_tokens * self.overlap_ratio)

    # ------------------------------------------------------------------
    # 确定性 unit_id
    # ------------------------------------------------------------------
    def _make_unit_id(self, section_id: str, index_in_section: int) -> str:
        """生成确定性 unit_id：`unit_` + sha1(doc_id|version|section_id|序号) 前 12 位。"""
        raw = "%s|%s|%s|%d" % (self.doc_id, self.version, section_id, int(index_in_section))
        return "unit_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    # ------------------------------------------------------------------
    # 切分主流程
    # ------------------------------------------------------------------
    def split(self, sections: list[Section]) -> list[Chunk]:
        """把 Section 列表切分为 Chunk 列表（结构感知、注入 breadcrumb、chunk_id=""）。

        参数：
            sections: Cleaner 输出的 Section 列表
        返回：
            list[Chunk]：chunk_id 为空字符串（待发布），metadata 含 unit_id 等业务元数据。
        """
        chunks: list[Chunk] = []
        for section in sections or []:
            title_path = list(section.title_path or [])
            breadcrumb = " › ".join([str(t) for t in title_path if str(t)])
            section_title = str(title_path[-1]) if title_path else (self.title or "未命名章节")
            pieces = self._split_section_text(section.text or "")
            for idx, piece in enumerate(pieces):
                unit_id = self._make_unit_id(section.section_id, idx)
                metadata = {
                    "unit_id": unit_id,
                    "doc_id": self.doc_id,
                    "title": self._make_title(section_title, piece),
                    "category_code": self.category_code,
                    "source_section_id": section.section_id,
                    "source_material_id": self.doc_id,
                    "source_material_version": self.version,
                    "source_locator": {
                        "title_path": title_path,
                        **({"page": section.page} if section.page is not None else {}),
                    },
                }
                chunks.append(
                    Chunk(
                        chunk_id="",  # 待发布为空：发布写入 Milvus 成功后才生成并写回
                        doc_id=self.doc_id,
                        breadcrumb=breadcrumb,
                        text=piece,
                        metadata=metadata,
                    )
                )
        return chunks

    def _make_title(self, section_title: str, piece: str) -> str:
        """生成知识单元标题：章节标题 + 片段首句（截断到 40 字），保持可读。"""
        first_line = ""
        for line in str(piece or "").split("\n"):
            if line.strip():
                first_line = line.strip()
                break
        first_line = self._strip_markdown(first_line)
        if len(first_line) > 40:
            first_line = first_line[:40] + "…"
        if first_line:
            return "%s：%s" % (section_title, first_line)
        return section_title

    @staticmethod
    def _strip_markdown(text: str) -> str:
        """去掉标题内部常见的 Markdown 强调/行内代码标记，便于生成可读标题。"""
        return re.sub(r"[*_`]+", "", str(text or "")).strip()

    # ------------------------------------------------------------------
    # 单 Section 内切分：段落 → 超长段落按句子拆 → 按 token 上限装块 + 重叠
    # ------------------------------------------------------------------
    def _split_section_text(self, text: str) -> list[str]:
        """把单 Section 正文切为若干块文本（每块 ≤ max_tokens，块间按 overlap_ratio 重叠）。"""
        text = str(text or "").strip()
        if not text:
            return []
        paragraphs = self._split_paragraphs(text)
        # 先把超长段落拆成不超过 max_tokens 的原子片段（句子级，必要时硬切）
        atoms: list[str] = []
        for para in paragraphs:
            if estimate_tokens(para) <= self.max_tokens:
                atoms.append(para)
            else:
                atoms.extend(self._split_long_paragraph(para))

        chunks: list[str] = []
        current: list[str] = []
        current_tokens = 0
        for atom in atoms:
            atom_tokens = estimate_tokens(atom)
            if current and current_tokens + atom_tokens > self.max_tokens:
                # 当前块已满：落块，并按 overlap_ratio 从块尾回带若干句子作为下一块开头
                chunks.append("\n\n".join(current))
                overlap = self._tail_overlap(current)
                current = list(overlap)
                current_tokens = sum(estimate_tokens(x) for x in current)
            current.append(atom)
            current_tokens += atom_tokens
        if current:
            chunks.append("\n\n".join(current))
        return [c for c in chunks if c.strip()]

    @staticmethod
    def _split_paragraphs(text: str) -> list[str]:
        """按空行切段落；若没有空行则按单个换行切（列表/短行结构）。"""
        parts = [p.strip("\n") for p in re.split(r"\n\s*\n", text)]
        parts = [p.strip() for p in parts if p.strip()]
        if len(parts) <= 1 and "\n" in text:
            parts = [p.strip() for p in text.split("\n") if p.strip()]
        return parts

    def _split_long_paragraph(self, paragraph: str) -> list[str]:
        """把超过 max_tokens 的段落按句子切为不超过 max_tokens 的片段。"""
        sentences = [s.strip() for s in _SENTENCE_RE.findall(paragraph) if s.strip()]
        if not sentences:
            sentences = [paragraph]
        pieces: list[str] = []
        buf: list[str] = []
        buf_tokens = 0
        for sent in sentences:
            sent_tokens = estimate_tokens(sent)
            if sent_tokens > self.max_tokens:
                # 单句仍超长：先落已有缓冲，再按字符硬切
                if buf:
                    pieces.append("".join(buf).strip())
                    buf, buf_tokens = [], 0
                pieces.extend(self._hard_split(sent))
                continue
            if buf and buf_tokens + sent_tokens > self.max_tokens:
                pieces.append("".join(buf).strip())
                buf, buf_tokens = [], 0
            buf.append(sent)
            buf_tokens += sent_tokens
        if buf:
            pieces.append("".join(buf).strip())
        return [p for p in pieces if p]

    def _hard_split(self, text: str) -> list[str]:
        """按字符硬切超长单句，每片不超过 max_tokens（无重叠，避免无法收敛）。"""
        pieces: list[str] = []
        step = max(1, self.max_tokens)
        # 逐字符估算太慢：按 CJK 字符 1 token 近似，直接按字符数切分
        for start in range(0, len(text), step):
            piece = text[start:start + step].strip()
            if piece:
                pieces.append(piece)
        return pieces

    def _tail_overlap(self, current: list[str]) -> list[str]:
        """从当前块尾部按 overlap_tokens 取回带内容（以段落/原子为单位，保持语义完整）。"""
        if self.overlap_tokens <= 0 or not current:
            return []
        picked: list[str] = []
        total = 0
        for atom in reversed(current):
            atom_tokens = estimate_tokens(atom)
            if total + atom_tokens > self.overlap_tokens and picked:
                break
            picked.insert(0, atom)
            total += atom_tokens
            if total >= self.overlap_tokens:
                break
        # 若整个块都被回带（块本身很短），下一块会重复整块：只在还有新内容时才回带
        if len(picked) >= len(current):
            return picked[1:] if len(picked) > 1 else []
        return picked


__all__ = [
    "DEFAULT_TARGET_TOKENS",
    "DEFAULT_OVERLAP_RATIO",
    "estimate_tokens",
    "parse_target_tokens",
    "StructureAwareChunker",
]
