# -*- coding: utf-8 -*-
"""Parser 解析器组件（模块 6 · 离线导入链）。

职责（模块 6 SPEC §5.2 第 3 步 / 组件协议 protocols.Parser）：
  - 把资料原文件（Markdown 文本，PDF 可选默认关闭）解析为 Section 列表；
  - 按 H1~H3 标题层级切分，保留 title_path（面包屑）、正文段落与表格结构；
  - 起止行号记录在实例旁路属性 `last_locators`（section_id → {title_path, start_line, end_line}），
    供 import_pipeline 组装 KnowledgeUnit.source_locator；
  - 剔除页眉页脚类噪声（如“第 N 页”“Page N”）与 Markdown 分隔线；
  - section_id 使用确定性算法（`sec_` + sha1(doc_id|version|序号) 前 12 位），
    同版本重复解析得到相同 id，配合仓储 INSERT OR REPLACE 实现幂等（T8 默认口径）。

边界：本组件只 import `rag.contracts.models` 与标准库，不 import 其他组件与 infra。
PDF：默认关闭（material.allow_pdf=false）；启用时由调用方或后续扩展处理页码。
"""
import hashlib
import re

from rag.contracts.models import Section

# 一级～三级 Markdown 标题（H4 及以下视为正文，不切分章节）
_HEADING_RE = re.compile(r"^(#{1,3})[ \t]+(.+?)[ \t]*#*[ \t]*$")

# 代码围栏（``` 或 ~~~）：围栏内的 `#` 行不按标题处理
_FENCE_RE = re.compile(r"^\s*(```|~~~)")

# 页眉页脚类噪声行：第 N 页 / 共 N 页 第 N 页 / Page N (of M) / - N - / 纯页码行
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

# Markdown 分隔线（--- / *** / ___）作为噪声剔除
_HR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")


class MarkdownParser:
    """Markdown 解析器：按 H1~H3 标题层级把正文切为 Section 列表。

    使用方式：
        parser = MarkdownParser(doc_id="mat_0001", version="v1")
        sections = parser.parse(markdown_text)
        parser.last_locators[section_id]  # {"title_path": [...], "start_line": n, "end_line": m}
    """

    def __init__(self, doc_id: str = "", version: str = ""):
        """初始化解析器。

        参数：
            doc_id: 资料编号（= TravelMaterial.material_id，写入 Section.doc_id 并参与 section_id 生成）
            version: 资料版本（如 v1/v2，参与 section_id 生成，保证新旧版本 id 不冲突）
        """
        self.doc_id = str(doc_id or "")
        self.version = str(version or "")
        # 旁路属性：section_id → {"title_path", "start_line", "end_line"}（1 基行号）
        self.last_locators: dict[str, dict] = {}

    def _make_section_id(self, seq: int) -> str:
        """生成确定性 section_id：`sec_` + sha1(doc_id|version|序号) 前 12 位。"""
        raw = "%s|%s|%d" % (self.doc_id, self.version, int(seq))
        return "sec_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def parse(self, source) -> list[Section]:
        """解析 Markdown 资料 → Section 列表。

        参数：
            source: Markdown 文本（str）或 UTF-8 字节（bytes/bytearray）
        返回：
            list[Section]：每个有正文的标题小节一个 Section（按出现顺序、seq 递增）
        """
        if isinstance(source, (bytes, bytearray)):
            text = bytes(source).decode("utf-8")
        elif isinstance(source, str):
            text = source
        else:
            raise ValueError("Parser 输入须为 Markdown 文本（str 或 bytes）")

        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_locators = {}
        sections: list[Section] = []

        # 标题栈：[(level, title)]，用于计算当前小节的 title_path
        stack: list[tuple[int, str]] = []
        buf: list[str] = []
        state = {"start_line": 0, "end_line": 0, "seq": 0}
        # 围栏代码块状态（进入后不解析标题/噪声/分隔线）
        in_fence = False
        fence_marker = ""

        def _flush() -> None:
            """把当前缓冲的正文落为一个 Section；正文为空的标题小节直接跳过。"""
            body = "\n".join(buf).strip("\n")
            if body.strip():
                sid = self._make_section_id(state["seq"])
                tp = [title for _, title in stack]
                sections.append(
                    Section(section_id=sid, doc_id=self.doc_id, title_path=list(tp), page=None, text=body)
                )
                self.last_locators[sid] = {
                    "title_path": list(tp),
                    "start_line": state["start_line"],
                    "end_line": state["end_line"],
                }
                state["seq"] += 1
            buf.clear()
            state["start_line"] = 0
            state["end_line"] = 0

        for idx, raw in enumerate(lines, start=1):
            line = raw.rstrip()

            # 围栏代码块：原样保留内容，不当作标题
            fence = _FENCE_RE.match(line)
            if fence:
                marker = fence.group(1)
                if not in_fence:
                    in_fence = True
                    fence_marker = marker
                elif marker == fence_marker:
                    in_fence = False
                    fence_marker = ""
                if state["start_line"] == 0:
                    state["start_line"] = idx
                buf.append(raw)
                state["end_line"] = idx
                continue
            if in_fence:
                if state["start_line"] == 0:
                    state["start_line"] = idx
                buf.append(raw)
                state["end_line"] = idx
                continue

            # H1~H3 标题：结束上一小节，更新标题栈（同级或更深层级出栈）
            heading = _HEADING_RE.match(line)
            if heading:
                _flush()
                level = len(heading.group(1))
                title = heading.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                # 该小节起止行号从标题行开始（正文在后续行追加，标题本身不重复写入正文）
                state["start_line"] = idx
                state["end_line"] = idx
                continue

            # 噪声行与分隔线剔除
            if _NOISE_RE.match(line) or _HR_RE.match(line):
                continue

            if line.strip() == "":
                # 只在已有正文时保留段落分隔空行（避免开头堆叠空行）
                if buf:
                    buf.append("")
                continue

            if state["start_line"] == 0:
                state["start_line"] = idx
            buf.append(line)
            state["end_line"] = idx

        _flush()
        return sections


__all__ = ["MarkdownParser"]
