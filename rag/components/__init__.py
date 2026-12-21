# -*- coding: utf-8 -*-
"""导入链组件包（模块 6 · 离线导入链）。

包含 5 个离线导入链组件（按概要设计总纲 4.3 / 7.2 组件规范）：
  - Parser（parser.py）：资料原文件 → Section 列表（Markdown H1~H3 标题层级）；
  - Cleaner（cleaner.py）：去噪、全半角/空白统一、段落去重；
  - Chunker（chunker.py）：结构感知分块 → Chunk 列表（注入 breadcrumb、生成 unit_id）；
  - Embedder（embedder.py）：Chunk → VectorRecord（稠密 + 稀疏）；
  - IndexWriter（index_writer.py）：VectorRecord + 过滤元数据 → Milvus。

约束：组件之间互不 import，只 import `rag.contracts` 与 `rag.infra`；
由 `rag.orchestration.import_pipeline` 串联调用。
"""
