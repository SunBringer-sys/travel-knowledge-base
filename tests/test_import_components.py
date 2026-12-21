# -*- coding: utf-8 -*-
"""离线导入链组件单测（模块 6 · tests/test_import_components.py）。

不连真实 MinIO/Milvus/嵌入模型：全部用内存假实现/桩。
覆盖：
  - Parser：Markdown H1~H3 标题层级 → Section、title_path、表格保留、行号旁路属性、
    噪声行剔除、确定性 section_id；
  - Cleaner：去噪、NFKC 全半角统一、空白压缩、段落去重、保留标题层级、原文旁路保存；
  - Chunker：分块参数（300~600 token、overlap_ratio）、breadcrumb 注入、
    chunk_id 为空、unit_id 确定性、metadata 业务字段；
  - Embedder：VectorRecord 字段（chunk_id/dense/sparse/model_name/model_version/created_at）；
  - IndexWriter：过滤字段齐全（chunk_id/doc_id/unit_id/category_code/version/tenant/acl/
    published/model_name/model_version）、published=True、dense/sparse。
"""
from rag.contracts.models import Chunk, Section, VectorRecord
from rag.components.chunker import (
    StructureAwareChunker,
    estimate_tokens,
    parse_target_tokens,
)
from rag.components.cleaner import TextCleaner
from rag.components.embedder import GatewayEmbedder
from rag.components.index_writer import MilvusIndexWriter
from rag.components.parser import MarkdownParser


# ======================================================================
# Parser
# ======================================================================
SAMPLE_MD = """第 1 页

# 上海交通指南

上海交通概览段落，介绍地铁与公交。

## 机场交通

### 浦东机场到市区

可乘地铁 2 号线，约 60 分钟。

| 方式 | 耗时 | 费用 |
| --- | --- | --- |
| 地铁 | 60 分钟 | 7 元 |
| 大巴 | 80 分钟 | 25 元 |

---

## 虹桥枢纽

虹桥 2 号线与 10 号线换乘说明。

Page 2
"""


def test_parser_heading_hierarchy_table_and_line_numbers():
    """Parser：H1~H3 标题层级、title_path、表格保留、行号旁路属性、噪声剔除、确定性 id。"""
    parser = MarkdownParser(doc_id="mat_0001", version="v1")
    sections = parser.parse(SAMPLE_MD)
    # 4 个有正文的小节：概览 / 浦东机场到市区 / 虹桥枢纽，以及“机场交通”标题下无正文不产出 Section
    # （heading 本身无正文时跳过；其子标题 H3 带正文单独成节）
    assert len(sections) == 3
    # 标题层级：H1 → [上海交通指南]；H3 继承 H2 父级 → [..., 机场交通, 浦东机场到市区]
    paths = [s.title_path for s in sections]
    assert paths[0] == ["上海交通指南"]
    assert paths[1] == ["上海交通指南", "机场交通", "浦东机场到市区"]
    assert paths[2] == ["上海交通指南", "虹桥枢纽"]
    # 全部 doc_id 正确、page 为空（Markdown 无页码）
    assert all(s.doc_id == "mat_0001" and s.page is None for s in sections)
    # 表格结构保留（含表头与分隔行）
    assert "| 方式 | 耗时 | 费用 |" in sections[1].text
    assert "| 地铁 | 60 分钟 | 7 元 |" in sections[1].text
    # 噪声行剔除：第 1 页 / Page 2 不进正文；分隔线 --- 不作为独立行保留（表格分隔行 | --- | 属表格结构保留）
    all_text = "\n".join(s.text for s in sections)
    lines = [ln.strip() for t in (s.text for s in sections) for ln in t.splitlines()]
    assert "第 1 页" not in lines and "Page 2" not in lines and "---" not in lines
    assert "Page 2" not in all_text and "第 1 页" not in all_text
    # 行号旁路属性：每节 start_line/end_line 为 1 基且递增
    for s in sections:
        loc = parser.last_locators[s.section_id]
        assert loc["title_path"] == s.title_path
        assert 1 <= loc["start_line"] <= loc["end_line"]
    assert parser.last_locators[sections[0].section_id]["start_line"] == 3   # “# 上海交通指南”行
    assert parser.last_locators[sections[1].section_id]["start_line"] == 9   # “### 浦东机场到市区”行
    # 确定性 section_id：同 doc/version 重复解析得到相同 id（幂等基础）
    parser2 = MarkdownParser(doc_id="mat_0001", version="v1")
    sections2 = parser2.parse(SAMPLE_MD)
    assert [s.section_id for s in sections2] == [s.section_id for s in sections]
    assert all(s.section_id.startswith("sec_") and len(s.section_id) == 16 for s in sections)
    # 不同版本 → 不同 section_id
    parser3 = MarkdownParser(doc_id="mat_0001", version="v2")
    assert [s.section_id for s in parser3.parse(SAMPLE_MD)] != [s.section_id for s in sections]
    # 接受 bytes 输入
    assert len(parser3.parse(SAMPLE_MD.encode("utf-8"))) == 3


def test_parser_code_fence_not_treated_as_heading():
    """Parser：围栏代码块内的 `#` 行不按标题切分。"""
    md = "# 标题\n\n```python\n# 注释不是标题\nprint(1)\n```\n\n正文继续。\n"
    sections = MarkdownParser(doc_id="mat_x", version="v1").parse(md)
    assert len(sections) == 1
    assert "# 注释不是标题" in sections[0].text
    assert sections[0].title_path == ["标题"]


# ======================================================================
# Cleaner
# ======================================================================
def test_cleaner_normalize_dedup_and_keep_original():
    """Cleaner：去噪、NFKC 全半角统一、空白压缩、段落去重、保留标题层级、原文旁路保存。"""
    raw = (
        "第一段　全角空格与ＡＢＣ全角字母。\n\n"
        "Page 3\n\n"
        "第一段 全角空格与ABC全角字母。\n\n"
        "重复段落内容。\n\n"
        "重复段落内容。\n\n"
        "---\n"
        "  多个   空格   压缩   \n"
    )
    sec = Section(section_id="sec_1", doc_id="mat_0001", title_path=["指南", "章节"], page=None, text=raw)
    cleaner = TextCleaner()
    cleaned = cleaner.clean([sec])
    assert len(cleaned) == 1
    out = cleaned[0]
    # 标题层级原样保留
    assert out.title_path == ["指南", "章节"] and out.section_id == "sec_1"
    text = out.text
    # 去噪与 NFKC
    assert "Page 3" not in text and "---" not in text
    assert "ABC" in text and "ＡＢＣ" not in text
    # 空白压缩
    assert "多个 空格 压缩" in text
    # 段落去重（重复段落只保留一次；“第一段”经 NFKC 后相同也只保留一次）
    assert text.count("重复段落内容。") == 1
    assert text.count("第一段") == 1
    # 原文旁路保存（原文与清洗文本各存一份）
    assert cleaner.last_original["sec_1"] == raw


# ======================================================================
# Chunker
# ======================================================================
def test_chunker_params_breadcrumb_and_empty_chunk_id():
    """Chunker：target_tokens 解析、分块不超过上限、breadcrumb 注入、chunk_id 为空、unit_id 确定性。"""
    assert parse_target_tokens("300~600") == (300, 600)
    assert parse_target_tokens("400") == (400, 400)
    assert parse_target_tokens("bad") == (300, 600)
    assert estimate_tokens("浦东机场怎么去外滩") == 9
    assert estimate_tokens("Pudong airport metro line 2") >= 4

    # 构造足够长的正文（每段约 120 token，共 12 段 → 总 ~1440 token > 600）
    para = "浦东机场到市区可以乘坐地铁二号线，全程约六十分钟，票价七元，换乘方便。" * 4
    text = "\n\n".join("%s第%d段" % (para, i) for i in range(12))
    sec = Section(section_id="sec_abc", doc_id="mat_0001", title_path=["上海交通指南", "机场交通"], page=None, text=text)
    chunker = StructureAwareChunker(
        doc_id="mat_0001", version="v1", target_tokens="300~600", overlap_ratio=0.12,
        category_code="transport", title="上海交通指南",
    )
    chunks = chunker.split([sec])
    # 切出多块且每块不超过 600 token
    assert len(chunks) >= 2
    for c in chunks:
        assert estimate_tokens(c.text) <= 600
        # 待发布为空：chunk_id 必须为空字符串
        assert c.chunk_id == ""
        assert c.doc_id == "mat_0001"
        # breadcrumb 注入
        assert c.breadcrumb == "上海交通指南 › 机场交通"
        meta = c.metadata
        assert meta["unit_id"].startswith("unit_")
        assert meta["category_code"] == "transport"
        assert meta["source_material_id"] == "mat_0001"
        assert meta["source_material_version"] == "v1"
        assert meta["source_section_id"] == "sec_abc"
        assert meta["source_locator"]["title_path"] == ["上海交通指南", "机场交通"]
        assert meta["title"].startswith("机场交通：")
    # 重叠：相邻块存在共享尾部内容（overlap_ratio > 0）
    assert chunker.overlap_tokens == int(600 * 0.12)
    # unit_id 确定性：重复调用得到相同 id
    chunks2 = StructureAwareChunker(
        doc_id="mat_0001", version="v1", target_tokens="300~600", overlap_ratio=0.12,
        category_code="transport", title="上海交通指南",
    ).split([sec])
    assert [c.metadata["unit_id"] for c in chunks] == [c.metadata["unit_id"] for c in chunks2]
    # 所有 unit_id 互不相同
    ids = [c.metadata["unit_id"] for c in chunks]
    assert len(ids) == len(set(ids))


def test_chunker_short_section_single_chunk():
    """Chunker：短小节只产出一块且内容完整。"""
    sec = Section(section_id="sec_s", doc_id="mat_0001", title_path=["交通"], page=None, text="地铁 2 号线直达。")
    chunks = StructureAwareChunker(doc_id="mat_0001", version="v1", target_tokens="300~600").split([sec])
    assert len(chunks) == 1
    assert chunks[0].text == "地铁 2 号线直达。"
    assert chunks[0].metadata["source_locator"]["title_path"] == ["交通"]


# ======================================================================
# Embedder
# ======================================================================
class FakeEmbeddingGateway:
    """嵌入网关桩：embed_documents 返回固定 dense/sparse/model 版本。"""

    def __init__(self, dim=3):
        self.dim = dim
        self.doc_calls = []
        self.query_calls = []

    def embed_documents(self, texts):
        self.doc_calls.append(list(texts))
        return [
            {"dense": [0.1 * (i + 1)] * self.dim, "sparse": {"浦东": 0.5}, "model_name": "BAAI/bge-m3", "model_version": "1.0"}
            for i, _ in enumerate(texts)
        ]

    def embed_query(self, text):
        self.query_calls.append(text)
        return {"dense": [0.9] * self.dim, "sparse": {"外滩": 0.3}, "model_name": "BAAI/bge-m3", "model_version": "1.0"}


def test_embedder_vector_record_fields():
    """Embedder：输出 VectorRecord 字段齐全（chunk_id/dense/sparse/model_name/model_version/created_at）。"""
    gw = FakeEmbeddingGateway()
    embedder = GatewayEmbedder(gateway=gw)
    chunks = [
        Chunk(chunk_id="chk_a", doc_id="mat_0001", breadcrumb="b", text="浦东机场交通", metadata={}),
        Chunk(chunk_id="chk_b", doc_id="mat_0001", breadcrumb="b", text="虹桥枢纽换乘", metadata={}),
    ]
    records = embedder.embed_documents(chunks)
    assert len(records) == 2 and gw.doc_calls == [["浦东机场交通", "虹桥枢纽换乘"]]
    r0 = records[0]
    assert isinstance(r0, VectorRecord)
    assert r0.chunk_id == "chk_a"
    assert r0.dense == [0.1, 0.1, 0.1]
    assert r0.sparse == {"浦东": 0.5}
    assert r0.model_name == "BAAI/bge-m3" and r0.model_version == "1.0"
    assert r0.created_at and "+08:00" in r0.created_at
    # embed_query 返回 list[float]（取 dense）
    vec = embedder.embed_query("浦东机场怎么去外滩")
    assert vec == [0.9, 0.9, 0.9] and gw.query_calls == ["浦东机场怎么去外滩"]
    # 空列表不调用网关
    assert embedder.embed_documents([]) == []


# ======================================================================
# IndexWriter
# ======================================================================
class FakeVectorStore:
    """向量库桩：记录 upsert 调用。"""

    def __init__(self):
        self.rows = []

    def upsert(self, rows):
        self.rows.extend(rows)


def test_index_writer_filter_fields_and_published():
    """IndexWriter：过滤字段齐全（chunk_id/doc_id/unit_id/category_code/version/tenant/acl/published/model 等）。"""
    store = FakeVectorStore()
    writer = MilvusIndexWriter(vector_store=store)
    record = VectorRecord(
        chunk_id="chk_1", dense=[0.1, 0.2], sparse={"浦东": 0.5},
        model_name="BAAI/bge-m3", model_version="1.0", created_at="2026-12-21T10:00:00+08:00",
    )
    meta = {
        "doc_id": "mat_0001", "unit_id": "unit_0001", "category_code": "transport",
        "version": "v2", "tenant": "default", "acl": ["public"], "published": True,
    }
    writer.write([record], metas=[meta])
    assert len(store.rows) == 1
    row = store.rows[0]
    assert row["chunk_id"] == "chk_1"
    assert row["doc_id"] == "mat_0001"
    assert row["unit_id"] == "unit_0001"
    assert row["category_code"] == "transport"
    assert row["version"] == "v2"
    assert row["tenant"] == "default"
    assert row["acl"] == ["public"]
    assert row["published"] is True
    assert row["model_name"] == "BAAI/bge-m3" and row["model_version"] == "1.0"
    assert row["dense"] == [0.1, 0.2] and row["sparse"] == {"浦东": 0.5}
    # 不传 metas（保持 write(records) 协议签名可调用）：过滤字段按默认补齐
    writer.write([record])
    assert store.rows[1]["tenant"] == "default" and store.rows[1]["acl"] == ["public"]
    assert store.rows[1]["published"] is True
    # 空列表不调用
    writer.write([])
    assert len(store.rows) == 2
