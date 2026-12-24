# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

**旅游知识库**：面向旅游领域的知识库系统，分管理端和用户端。

- 管理端：旅游资料上传/列表/详情、资料解析、知识单元查看/发布/下架。
- 用户端：网页问答（无需登录），知识库问答仍单轮独立、基于已发布资料作答并展示引用来源、资料不足时拒答；同页面内支持自然多轮闲聊（不持久化会话历史、刷新即清空）。
- 行业范围：交通、景点、线路、美食、酒店五类资料（固定分类，无子分类）。
- 提交目录名：`1组_鲍晓斌_知识库_旅游`（交付时含代码文件，不带依赖，附测试截图）。

## 每次新会话先读

动手前先读本文件和 `3_概要设计/` 下的两份文档：

1. `3_概要设计/旅游知识库概要设计总纲.md`（技术选型、五层架构、流程、部署、待确认清单）
2. `3_概要设计/数据实体设计.md`（业务实体与 9.3 契约对象、状态、引用关系）

再按需参考：

- `1_PRD/旅游知识库PRD.md`：需求范围、功能说明、验收标准
- `2_原型图/`：7 个 .pen 低保真原型 + 线框图
- `5_各个模块的文档/`：模块级 Spec（待编写）

## 流程目录

| 目录 | 内容 | 状态 |
| ---- | ---- | ---- |
| `1_PRD/` | `旅游知识库PRD.md` | 已完成 |
| `3_概要设计/` | `数据实体设计.md`、`旅游知识库概要设计总纲.md` | 已完成 |
| `2_原型图/` | `后台管理页面/`、`用户端/` 7 个 .pen；`旅游知识库线框图.html`；`_gen_pen.py`、`_check_pen.py` | 已完成 |
| `5_各个模块的文档/` | 模块级 Spec（9 个模块） | 下一步（第 5 步） |

原型 7 页：管理端 5 页（01 旅游资料列表页、02 资料上传页、03 资料详情页、04 知识单元列表页、05 知识单元详情页）+ 用户端 2 页（06 知识库首页/问答页、07 智能问答页/结果页）。

## 技术栈与目录

- **后端**：Python 3.11 + FastAPI + Uvicorn
- **业务库**：SQLite
- **向量库**：Milvus（稠密 + 稀疏向量，元数据过滤）
- **图数据库**：Neo4j（可选，P2 知识图谱支路；`graph.enabled` 默认 `false`，启用时手动 `pip install neo4j`，代码不自动安装）
- **文档库**：MongoDB（Trace、QaRecord）
- **对象存储**：MinIO（资料原文件）
- **前端**：原生 HTML/CSS/JS + SSE，由 API 进程静态托管
- **编排**：不用 LangChain / LangGraph / LlamaIndex 等编排框架，按概要设计总纲第 9 章五层自研架构；不照搬掌柜智库节点编排。

目录结构（以 `3_概要设计/旅游知识库概要设计总纲.md` 为准）：

```text
1组_鲍晓斌_知识库_旅游/
  ├── 1_PRD/
  ├── 3_概要设计/
  ├── 2_原型图/
  ├── 5_各个模块的文档/
  ├── rag/
  │   ├── api/                # routes_material.py / routes_unit.py / routes_qa.py / app.py
  │   ├── orchestration/      # import_pipeline.py / query_pipeline.py / kg_pipeline.py / tracer.py / registry.py
  │   ├── components/         # parser / cleaner / chunker / embedder / index_writer / rewriter /
  │   │                       # router / retriever / fuser / reranker / context_builder / generator / evaluator
  │   ├── contracts/          # models.py（12 个契约对象，只放数据）/ protocols.py
  │   ├── infra/              # llm_gateway / embedding_gateway / rerank_gateway / vector_store /
  │   │                       # object_store / doc_store / graph_store / biz_repo / cache / config / logging
  │   ├── static/             # 前端网页
  │   └── main.py             # 入口：api / worker / model 角色
  ├── resources/prompts/      # 提示词模板（与 rag/ 同级）
  ├── eval/                   # 评测集、评测脚本、回归报告（与 rag/ 同级）
  ├── data/                   # 运行时数据（不提交）
  ├── config/                 # 配置文件（密钥不入库）
  └── tests/                  # 单测
```

两条链分进程部署：查询 API 进程（`python -m rag.main api`）与导入 Worker 进程（`python -m rag.main worker`）分离，不共享内存缓存；任务通过 SQLite `import_job` 表传递。

## 硬规则（必须遵守）

### 1. 状态枚举不新增

- 知识单元 `publish_status`：`待发布` / `已发布` / `已下架`
- 资料解析 `parse_status`：`待解析` / `解析中` / `解析完成` / `解析失败`
- `import_job` 任务状态：`待执行` / `执行中` / `成功` / `失败`

不得新增“发布中”“索引中”等状态枚举；解析/发布的进度、失败原因用 `import_job` 任务状态表达。

### 2. 发布规则

点击发布只投递索引任务，知识单元保持 `待发布`、`chunk_id` 为空；Worker 写入 Milvus 成功后，才置 `已发布`、生成 `chunk_id`、记录 `published_at`；写入失败保持 `待发布` 并记录错误，可重试。下架从 `已发布` 发起：置 `已下架`、删除 Milvus 向量、清理缓存、保留记录。

### 3. 重传规则

重新上传同一资料生成新版本，`v1 → v2` 递增；旧版本已发布的知识单元自动下架（保留记录），新解析出的知识单元为 `待发布`，管理员确认后再发布；`chunk_id` 含文档版本。

### 4. 拒答规则

`Answer.abstained = true` 时用户端只展示提示消息区（按 PRD 5.2.4），不展示引用来源区，并写入 `MissedQuestion`（后台无管理页面）。

### 5. 【必须】所有代码必须写中文注释

- 模块、函数、类加中文 docstring。
- 关键逻辑、状态流转、关键参数用中文注释。
- 代码标识符、命令、字段名保持英文原名；说明性文字用中文。

### 6. 其他已拍板范围

- 用户端不做注册登录，游客直接问答；**知识库检索问答仍单轮独立**（每次独立检索、引用、拒答，不结合历史改变检索/引用/拒答口径）；**用户端支持同页面内自然多轮闲聊**（`RoutePlan.strategy=direct`，由 `llm_gateway` 结合 `Query.history` 最近 6 轮/最多 12 条消息生成自然回复，`resources/prompts/chat_direct.md` 人设，不是固定话术；LLM 失败返回兜底话术不报 5004）。闲聊不检索、不展示引用、不写 MissedQuestion；chatHistory 只在页面内存，不写 localStorage/sessionStorage、不做服务端会话表、不做登录，刷新页面或点击清空对话即清空。`POST /api/qa/ask` 可选 `history`（最多 12 条、单条 ≤ 2000 字，非法项忽略/截断，不因 history 报错；不传时保持原单轮行为）。带“你好”的旅游问题与写代码/翻译/医疗/法律/股票/实时新闻/作业等超范围问题仍走 retrieve/拒答，不进 direct。
- 管理端只保留资料上传/列表/详情、知识单元查看/发布/下架；不做资料删除/替换/编辑，不做知识单元新增/编辑/删除。
- 管理端鉴权（后续扩展已落地）：管理端登录 + 两级角色（`super_admin` / `admin`）+ 租户隔离（`tenant_id`），所有管理端接口（`/api/materials*`、`/api/units*`）需登录（未登录 401）；账号由 `python -m rag.main create-user` 创建；用户端问答仍匿名（`/api/qa/ask` 公开可用）；会话用 SQLite `user_session` 表 + HttpOnly `SameSite=Lax` 的 `tk_session` Cookie，token 只存 sha256 摘要；**不做完整 RBAC 菜单权限、不做自助注册、不做发布审核流、不做用户管理页面**。
- 不做操作记录、系统配置、未命中问题管理页、问答记录页、发布审核流、多语言、图片解析、模型微调、运营统计看板。
- 问答记录只落库（MongoDB），不做管理页面。
- 知识图谱支路（P2 扩展，默认关闭）：`graph.enabled` 默认 `false`；关闭时不导入 neo4j 驱动、不产生任何图库调用，行为不变。启用时：发布置已发布后 best-effort 抽取写图、下架/重传旧版本 best-effort 按 `unit_id` 删图（失败只记日志，不改发布状态、不新增状态枚举）；查询链仅启用时执行，不调用 LLM 匹配实体，查 1~2 跳，强制 `tenant=default` 且 `acl` 含 `public`，按边 `chunk_id` 回查已发布单元过滤未发布/已下架/旧版本，图谱证据用 `ContextBlock.source="kg"` 独立成段（模板单独“图谱证据链”段，保留 `[n]`），不进 Fuser/RRF/Reranker，不改 dense/sparse、RRF、重排与拒答阈值；图库异常只丢图谱段并写 `TraceEvent(graph)`。`.env` 变量名按课件：`NEO4J_URL` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE` / `NEO4J_TIMEOUT_SECONDS`（不写 `NEO4J_URI` / `NEO4J_USERNAME`）。详见 `5_各个模块的文档/10_知识图谱支路/旅游知识库-知识图谱支路-SPEC.md`。
- 产品名：旅游知识库；用户端形态：网页；资料格式：Markdown 为主，PDF 可选。
- 分类固定五类：交通、景点、线路、美食、酒店，不设子分类。

## 待确认项标记约定

PRD 9.2（#8 切分粒度、#12 拒答口径、#14 引用展示等）与概要设计总纲 C1～C12 未确认项：

- 文档中标“待确认”，并给默认取值，不自行定死。
- 概要设计总纲 10.1 已给出默认值（如 `tenant=default`、`acl=["public"]`、拒答阈值默认 0.25、检索参数 `k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF k=60），可配置、待评测校准。
- 不得把待确认项写成已确认规则。

## 原型约定

- 7 个 `.pen` 由 `2_原型图/_gen_pen.py` 生成，**不要手改 .pen JSON**；改脚本后重跑生成。
- `2_原型图/_check_pen.py` 是布局自检脚本，改完原型后跑一遍，要求 0 命中。
- 只改布局/原型时不写前端业务代码；原型文件仅作评审与后续 Spec 依据。

## 当前进度

- 第 1 步 PRD：已完成（`1_PRD/旅游知识库PRD.md`）。
- 第 2 步 数据实体设计：已完成（`3_概要设计/数据实体设计.md`）。
- 第 3 步 概要设计总纲：已完成（`3_概要设计/旅游知识库概要设计总纲.md`）。
- 第 4 步 低保真原型图（7 页 .pen + 线框图）及评审修正：已完成。
- 扩展 · 管理端登录与数据隔离：已完成（模块 10 文档 `5_各个模块的文档/10_管理端登录与数据隔离/`）。
- 扩展 · 知识图谱支路（Neo4j，默认关闭）：已完成（`5_各个模块的文档/10_知识图谱支路/`、`rag/infra/graph_store.py`、`rag/orchestration/kg_pipeline.py`、`resources/prompts/kg_extract.md`）。
- 扩展 · 用户端跨类提问文案与自然多轮闲聊：已完成（`rag/static/index.html`、`rag/static/qa.html`、`rag/components/router.py`、`rag/components/generator.py`、`rag/orchestration/query_pipeline.py`、`rag/api/routes_qa.py`、`rag/contracts/history.py`、`resources/prompts/router.md`、`resources/prompts/chat_direct.md`、`tests/test_ux_direct.py`；PRD 与模块 3/4/5/7 SPEC 已补“用户端优化扩展”附节）。

## 常用命令（原型生成与检查）

```bash
# 重新生成 7 个 .pen 原型
cd 2_原型图 && E:/develop/Aanconda/python.exe _gen_pen.py

# 布局自检（要求 0 命中）
cd 2_原型图 && E:/develop/Aanconda/python.exe _check_pen.py
```
