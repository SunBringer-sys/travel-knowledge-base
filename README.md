# 旅游知识库
面向旅游领域的知识库管理与智能问答系统（RAG）：管理端上传、解析、发布旅游资料，用户端无需登录即可提问并带引用来源作答（知识库问答仍单轮独立；同页面内支持自然多轮闲聊，不持久化会话历史）。

## 项目简介
旅游知识分散在交通、景点、线路、美食、酒店五类资料中。本项目把这五类资料汇集为知识库：管理端上传资料、查看解析结果与知识单元、对知识单元执行发布与下架；用户端以单轮问答的方式只依据已发布知识内容作答，展示引用来源、资料不足时拒答；同时支持同页面内与助手自然多轮闲聊（不持久化、刷新即清空）。

系统分管理端与用户端两部分。管理端包括资料管理（上传/列表/详情/重新上传生成新版本）与知识单元管理（列表/详情/发布/下架）；用户端包括知识库首页（问答入口、五类知识范围说明、示例问题、回答边界提示）与智能问答页（流式回答、引用来源、拒答提示）。分类固定五类：`transport` 交通、`attraction` 景点、`route` 线路、`food` 美食、`hotel` 酒店，不设子分类。

用户端支持同页面内自然多轮闲聊（由大模型结合最近几轮上下文生成自然回复，不持久化会话历史、刷新页面即清空）；知识库检索问答仍为每次独立检索 + 引用 + 拒答（仍不使用会话上下文改变检索/引用/拒答口径）。

系统按两条链组织：离线导入链（资料解析、分块、嵌入、写入索引、发布/下架/重传清理）由独立的 Worker 进程执行；在线查询链（改写、路由、多路召回、融合、重排、上下文构建、生成与拒答）由查询 API 进程执行。两进程不共享内存，任务通过 SQLite 的 `import_job` 表传递。

## 功能范围
### 管理端
- **旅游资料管理**：按五类分类上传旅游资料（Markdown 为主，PDF 可选）；按资料名称、分类、解析状态、更新时间区间查询列表；查看资料详情（基本信息、解析任务状态、解析后的知识单元列表）；对同一资料重新上传生成新版本（`v1 → v2` 递增，旧版本记录保留）。
- **知识单元查看与发布/下架**：按来源资料、分类、发布状态、关键词查询知识单元列表，查看详情（知识内容、来源资料与原文定位信息）；发布（只投递索引任务，Worker 写入 Milvus 成功后才置 `已发布`）；下架（二次确认后置 `已下架`，删除向量并清理缓存，保留记录）。

### 用户端
- **知识库首页 / 问答入口**：展示产品名、问题输入框、五类知识范围说明、示例问题与回答边界提示；首页文案引导用户跨类别、多跳提问（把交通、景点、线路、美食、酒店串起来问），5 条示例问题中多条为跨类别多跳问题且与已发布演示资料一致；无需注册登录。
- **智能问答与引用来源**：自然语言提问，流式逐步展示回答；知识库问答每次独立检索、严格依据已发布资料，不编造资料中不存在的事实、数字、政策与结论；正文以 `[n]` 标注引用编号并展示对应引用来源（资料名称、知识单元标题、原文定位信息）。页面内支持连续对话：可在同一页面内自然多轮闲聊（大模型结合最近 6 轮上下文生成，非固定话术；闲聊不展示引用、不写未命中记录），刷新页面或点击“清空对话”即清空，不写浏览器本地存储、不做服务端会话表。
- **拒答提示与记录落库**：资料不足或问题超出知识库范围时明确说明缺失信息，不强行回答；每次问答内容与结果自动保存（不提供管理页面）。

### 管理端登录与数据隔离（后续扩展）
- 管理端需登录后使用：`POST /api/auth/login` 登录、`POST /api/auth/logout` 退出、`GET /api/auth/me` 当前用户；未登录访问管理端接口返回 HTTP 401。
- 两级角色：`super_admin`（看全部租户、可创建用户）/ `admin`（只看自己 `tenant_id` 的资料和知识单元）；跨租户访问按 404 处理。
- 账号由管理员通过命令行创建（不硬编码默认密码）：`python -m rag.main create-user --username NAME --password PWD [--role admin|super_admin] [--tenant default] [--acl public]`。
- 用户端问答仍匿名可用（`/api/qa/ask` 无需登录）；页面不新增用户管理页，不做自助注册、完整 RBAC 菜单权限与发布审核流。

### 本期不做
用户端注册登录、持久化会话历史（不做服务端会话表/浏览器本地存储；仅同页面内内存多轮闲聊，刷新即清空）、多语言、图片类资料解析、模型微调、运营统计看板、完整 RBAC 角色权限/自助注册/用户管理页面（管理端仅保留登录 + 两级角色 + 租户隔离）、操作记录、系统配置、发布审核流、Redis；图谱支路仅作为默认关闭的可选扩展（Neo4j，`graph.enabled=false`，见下文“知识图谱支路”）；管理端不做资料删除/替换/编辑，不做知识单元新增/编辑/删除；问答记录与未命中问题不提供管理页面。

## 技术方案
系统按五层自研架构组织：API 层（协议转换、参数校验、SSE 推送）→ 编排层（显式步骤、失败降级、任务状态推进）→ 组件层（解析、分块、嵌入、召回、融合、重排、上下文构建、生成等，一个组件一个职责）→ 契约层（业务实体与契约对象的数据结构）→ 基础设施层（模型网关、向量库、文档库、对象存储、业务库、缓存、配置、日志）。

```mermaid
flowchart TB
    FE["前端网页：管理端 admin.html · 用户端 index.html / qa.html（原生 HTML/CSS/JS + SSE）"]
    subgraph API["API 层 rag/api"]
        ROUTES["app.py · routes_material · routes_unit · routes_meta · routes_qa"]
    end
    subgraph ORCH["编排层 rag/orchestration"]
        IMP["ImportPipeline：parse / index 发布 / index 清理"]
        QRY["QueryPipeline：rewrite → route → recall → fuse → rerank → context → generate"]
    end
    subgraph COMP["组件层 rag/components"]
        C1["Parser · Cleaner · Chunker · Embedder · IndexWriter"]
        C2["Rewriter · Router · Retriever · Fuser · Reranker · ContextBuilder · Generator"]
    end
    subgraph CONTRACT["契约层 rag/contracts"]
        M["models.py · 12 个 dataclass 契约对象"]
        P["protocols.py · 13 个组件 Protocol"]
    end
    subgraph INFRA["基础设施层 rag/infra"]
        G["模型网关：llm_gateway / embedding_gateway / rerank_gateway"]
        S["biz_repo · vector_store · doc_store · object_store · graph_store（可选）· cache · config · logging"]
    end
    DB[("SQLite data/app.db")]
    MV[("Milvus travel_kb_chunks")]
    MG[("MongoDB traces / qa_records")]
    MO[("MinIO travel-kb")]
    FE --> API
    API --> ORCH
    ORCH --> COMP
    COMP --> CONTRACT
    INFRA --> CONTRACT
    IMP --> C1
    QRY --> C2
    ORCH --> INFRA
    S --> DB
    S --> MV
    S --> MG
    S --> MO
    G --> LLM["大模型与嵌入 / 重排模型服务"]
```

**离线导入链（Worker 进程，`python -m rag.main worker`）**：`parse` 任务读取资料原文件 → Parser（按 H1~H3 标题层级、段落、表格切 Section）→ Cleaner（去噪、全半角与空白统一、段落去重）→ Chunker（结构感知分块，默认 300~600 token、重叠 10%~15%，注入 `breadcrumb`、生成 `unit_id`、`chunk_id` 留空）→ 写入 Section 与全部 `待发布` 的知识单元。发布任务只投递索引任务，知识单元保持 `待发布`、`chunk_id` 为空；Worker 生成 `chunk_id`、调用嵌入（BGE-M3 稠密 + 稀疏）并写入 Milvus，写入成功后才置 `已发布`、写回 `chunk_id`、记录 `published_at`；写入失败保持 `待发布` 可重试；下架由 Worker 按 `chunk_id` 删除向量、清理缓存并保留记录；重新上传新版本时旧版本已发布单元自动下架并删除旧版本向量。

**在线查询链（查询 API 进程，`python -m rag.main api`）**：问题 → 改写（P1，默认直通原问题）→ 路由（默认 `retrieve`；规则判定的自然闲聊/寒暄或上一轮闲聊后的简短追问走 `direct`，由 `llm_gateway` 结合可选 `history` 生成自然回复，不检索、无引用、不写 MissedQuestion，Trace 只记 3 步；带“你好”的旅游问题与写代码/医疗/股票等超范围问题仍走 `retrieve`）→ 稠密 + 稀疏双路并发召回（`k_per_lane=20`）→ RRF 融合（`k=60`）→ 重排（P1，默认降级为融合序）→ 上下文构建（`token_budget=4000`）→ 固定五段模板流式生成，回答正文以 `[n]` 标注引用编号，与引用来源一一对应；`Answer.abstained=true` 时只展示提示消息区、不展示引用来源区，并写入 `MissedQuestion`（拒答阈值默认 0.25，可配置）。

系统不使用 LangChain / LangGraph / LlamaIndex 等编排框架，按五层自研组织；契约层只放 `dataclass` 数据，不写行为（如 `Trace.add` 一类行为属于编排层组件）。

## 项目文档
项目按 Spec Coding 流程推进：PRD → 数据实体 → 概要设计 → 原型图 → 模块 SPEC → 代码。

| 文档 / 目录 | 说明 |
| --- | --- |
| `1_PRD/旅游知识库PRD.md` | 产品需求文档：背景、用户角色、业务流程、功能说明、非功能需求、验收标准与待确认清单 |
| `3_概要设计/数据实体设计.md` | 数据实体设计：7 个业务实体、12 个契约对象的字段/主键/状态与引用关系 |
| `3_概要设计/旅游知识库概要设计总纲.md` | 概要设计总纲：五层架构、技术选型、两条链、目录约定、部署、落地路线图与待确认清单 |
| `2_原型图/` | 7 页低保真原型（管理端 01～05、用户端 06～07）的 `.pen` 文件、线框图与生成/自检脚本（`_gen_pen.py`、`_check_pen.py`） |
| `5_各个模块的文档/0_模块Spec拆分清单.md` | 9 个模块的拆分总览与统一约束 |
| `5_各个模块的文档/1～9/` | 9 份模块级 SPEC：资料管理、知识单元管理、首页与问答入口、智能问答与引用来源、拒答与未命中记录、离线导入链、在线查询链、契约与基础设施、评测与回归 |
| `5_各个模块的文档/10_知识图谱支路/旅游知识库-知识图谱支路-SPEC.md` | 知识图谱支路 SPEC（P2 扩展，默认关闭）：图数据模型、导入/查询链改动、配置与部署示例 |
| `CLAUDE.md` | 项目约定：范围、目录结构、硬规则（状态枚举、发布/重传/拒答规则）与常用命令 |

## 目录结构
```text
1组_鲍晓斌_知识库_旅游/
├── 1_PRD/              # 产品需求文档
├── 2_原型图/            # 7 页 .pen 原型、线框图与生成/自检脚本
├── 3_概要设计/          # 数据实体设计与概要设计总纲
├── 5_各个模块的文档/     # 模块 Spec 拆分清单与 9 份模块级 SPEC
├── rag/
│   ├── api/            # 路由与协议转换（app / routes_material / routes_unit / routes_meta / routes_qa）
│   ├── orchestration/  # 编排：import_pipeline / query_pipeline / kg_pipeline / tracer / registry
│   ├── components/     # 组件：解析、清洗、分块、嵌入、索引写入与查询链各组件
│   ├── contracts/      # 契约：models.py（12 个契约对象）+ protocols.py（13 个组件协议）
│   ├── infra/          # 基础设施：模型网关、向量库、文档库、对象存储、图存储（可选）、仓储、缓存、配置、日志
│   ├── static/         # 前端页面：index.html（用户端首页）/ qa.html（问答页）/ admin.html（管理端）
│   └── main.py         # 进程入口：api / worker / model 三种角色
├── resources/prompts/  # 提示词模板
├── eval/               # 评测集、评测脚本、回归报告
├── data/               # 运行时数据（SQLite、日志），不提交
├── config/             # 配置模板（config.example.yaml / .env.example），真实密钥不入库
└── tests/              # 契约、基础设施、组件、编排与接口单测
```

## 快速开始
### 环境依赖
Python 3.11；依赖：`fastapi`、`uvicorn`、`pydantic`、`pyyaml`、`python-dotenv`、`pymongo`、`pymilvus`、`minio`、`httpx`、`openai`、`numpy`、`FlagEmbedding`、`torch`、`pytest`（`FlagEmbedding` / `torch` 仅在本地嵌入或重排时才用到，可后装；`neo4j` 仅在启用知识图谱支路时手动 `pip install neo4j`，默认关闭时不需要，代码不自动安装）。

### 中间件（示例环境：Ubuntu 虚拟机 `192.168.10.150`）
| 服务 | 端口 | 用途 |
| --- | --- | --- |
| Milvus | 19530 | 稠密 + 稀疏向量与过滤字段 |
| Attu | 7000 | Milvus 可视化管理（可选） |
| MinIO | 9000 / 9001 | 资料原文件（API 9000，控制台 9001） |
| MongoDB | 27017 | Trace 与 QaRecord |
| Neo4j（可选，默认不启用） | 7474 / 7687 | 知识图谱证据支路（仅 `graph.enabled=true` 时使用） |

### 配置
```bash
cp config/config.example.yaml config/config.yaml
cp config/.env.example .env        # 注意：load_settings 只读项目根目录的 .env
```
在项目根目录 `.env` 中填写：`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`LLM_API_KEY`、`LLM_API_BASE`、`LLM_MODEL`。密钥只放 `.env`（已被 `.gitignore` 忽略），不要写入 `config.yaml` 或提交到仓库。配置优先级：环境变量 > `.env` > `config/config.yaml` > 默认值。

### 启动
```bash
python -m rag.main api       # 查询 API 进程：默认 http://127.0.0.1:8000
python -m rag.main worker    # 导入 Worker 进程：另开终端启动
```

健康检查：`GET /api/health` 返回 `{"code":0,"message":"ok","data":{"status":"ok"}}`。部署时可通过 `config/config.yaml` 的 `server.host` 调整监听地址。

### 测试
```bash
python -m pytest tests -q
```

### 评测（模块 9 · 评测与回归）
评测脚本独立运行（不走 `rag.main` 角色），复用配置与模块 7 查询链；评测集版本化只增不改（`eval/dataset/travel_eval_v1.jsonl` 为占位样例，`travel_eval_v2.jsonl` 为基于真实已发布知识单元标注的 50 题评测集）。

```bash
# 1) 真实评测（默认 --persist=false：内存捕获器收集 Trace/QaRecord/MissedQuestion，不写库）
python eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl

# 2) 与基线对比（输出逐指标 Δ；配置快照差异 >1 项会提示“非单变量对比”）
python eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl --baseline eval/reports/eval_20261222_165544.json

# 3) 冒烟（假 ask/假判分，不连 Milvus/MongoDB/LLM/网络；输出到临时目录，勿提交）
python eval/run_eval.py --mock --limit 5 --out /tmp/eval_smoke.md

# 4) RAGAS 指标适配（需已安装 ragas；输出 eval/reports/ragas_YYYYMMDD.md；支持断点续跑）
python eval/run_ragas.py --dataset eval/dataset/travel_eval_v2.jsonl
#   已跑过查询链的题不重跑、已得分指标不重判，只补跑缺失指标的题（状态在系统临时目录）
#   仅按状态文件离线重写报告：python eval/run_ragas.py --report-only --out eval/reports/ragas_20261222.md
```

- **RAGAS 报告**：`eval/reports/ragas_20261222.md`（裁判模型 `deepseek-v4.1-flash-1214`，与基线报告配置一致）。40 道应答题查询链结果已采集；判分因裁判模型配额不足（403 Insufficient user quota）部分完成（3/40 题五项齐全），额度恢复后重跑同命令自动续跑剩余题。

- **当前基线报告**：`eval/reports/eval_20261222_165544.md` / `.json`（2026-12-22 真实全量 50 题，失败 0 题），指标汇总页 `eval/reports/eval_report_20261222.html`，评测结果截图 `测试截图/10_评测结果.png`。
- **基线关键指标**：Recall@5 0.9333、Recall@20 0.9917、Precision@5 0.2350、MRR 0.8946、Hit@5 0.9750；faithfulness 0.9913、answer_correctness 0.9532、answer_completeness 0.9350、citation_accuracy 1.0000；abstain_accuracy 0.8000（应拒答 10 题、实际拒答 0 题、该拒未拒 10 题 → 说明默认阈值 0.25 偏松，需人工据报告校准 `abstain.threshold` / `abstain.score_source`，脚本不自动改配置）。
- **口径**：检索层指标用金标准块 `gold_chunk_ids` 规则计算（不用答案倒推，空 gold 不计入分母）；生成层指标由 LLM-as-judge（`eval/prompts/judge.md`）打分；拒答正确率单独统计，不混入答案正确率；坏例按 `retrieval` / `rerank` / `generation` / `abstain` 归因。与课件 RAGAS 指标的对应关系见评测报告“与课件 RAGAS 指标口径对应”一节。
- 详见 `eval/README.md`。

## 知识图谱支路（Neo4j，可选，默认关闭）

> 对应 SPEC：`5_各个模块的文档/10_知识图谱支路/旅游知识库-知识图谱支路-SPEC.md`

- **默认 `graph.enabled=false`**：不导入 `neo4j` 驱动、不连接图库、不产生任何图库调用；发布/下架/重传与查询行为、Trace 8 步、dense/sparse、RRF、重排、拒答阈值均与未引入图谱支路前完全一致。
- **启用步骤**（代码不会自动安装依赖）：
  1. 手动安装驱动：`pip install neo4j`；
  2. 在项目根目录 `.env` 配置（按课件变量名，不用 `NEO4J_URI` / `NEO4J_USERNAME`）：
     `NEO4J_URL=bolt://192.168.10.150:7687`、`NEO4J_USER=neo4j`、`NEO4J_PASSWORD=<密码>`、`NEO4J_DATABASE=neo4j`、`NEO4J_TIMEOUT_SECONDS=5`；
  3. 在 `config/config.yaml` 设置 `graph.enabled: true`（或环境变量 `GRAPH_ENABLED=true`；`graph.uri/user/database/timeout_seconds` 也可在配置文件中覆盖）；
  4. 重启 API 进程与 Worker 进程；之后**新发布**的知识单元会在置 `已发布` 后 best-effort 抽取实体/关系写图（已发布历史单元因索引任务幂等跳过，不会自动补写图）。
- **图数据模型**：`Entity(name, type, tenant, acl, unit_id, material_id, version)`（唯一约束 `(name, type)`）；`KnowledgeUnitRef(unit_id, chunk_id, material_id, version, tenant, acl)`（`unit_id` 索引）；`RELATED_TO(relation, unit_id, material_id, version, tenant, acl, chunk_id)`，`relation` 仅限 `LOCATED_IN / NEAR / INCLUDES / CONNECTS / RECOMMENDED_WITH`，每条边必须带 `chunk_id`。
- **导入链**：发布置 `已发布` 后经 `llm_gateway` + `resources/prompts/kg_extract.md` 抽取写图，幂等；失败只记日志不改发布状态。下架与重传旧版本下架时按 `unit_id` 删图，失败不阻塞主流程；不新增状态枚举。
- **查询链**：仅启用时执行；不调用 LLM 匹配实体（问题文本对图中实体名子串匹配），查 1~2 跳，强制 `tenant="default"` 且 `acl` 含 `public`；每条事实用边上的 `chunk_id` 回查已发布知识单元，未发布/已下架/旧版本丢弃；图谱证据以 `ContextBlock.source="kg"` 独立成段（模板单独成段“图谱证据链”，保留 `[n]` 编号），不进 Fuser/RRF/Reranker；图库异常只丢图谱段并写 `TraceEvent(step="graph")`，不影响正常回答。
- **Neo4j 部署示例**（仅示例，不随项目自动启动容器；按课件镜像与变量名）：

```yaml
# docker-compose.kg.example.yml（示例）
services:
  neo4j:
    image: neo4j:5.15.0-community
    ports:
      - "7474:7474"      # Neo4j Browser
      - "7687:7687"      # Bolt
    environment:
      NEO4J_AUTH: neo4j/CHANGE_ME_PASSWORD
    volumes:
      - neo4j_data:/data
volumes:
  neo4j_data:
```

```bash
# 修改 .env 中 NEO4J_PASSWORD 与示例 NEO4J_AUTH 一致后，按需启动（示例）
docker compose -f docker-compose.kg.example.yml up -d
```

## 当前进度
| 阶段 | 状态 |
| --- | --- |
| 第 1 步 PRD（`1_PRD/旅游知识库PRD.md`） | 已完成 |
| 第 2 步 数据实体设计（`3_概要设计/数据实体设计.md`） | 已完成 |
| 第 3 步 概要设计总纲（`3_概要设计/旅游知识库概要设计总纲.md`） | 已完成 |
| 第 4 步 低保真原型图（`2_原型图/` 7 页 .pen 原型与线框图） | 已完成 |
| 第 5 步 模块级 SPEC（`5_各个模块的文档/` 9 份） | 已完成 |
| 第 6 步 代码 · 模块 8 契约与基础设施 | 已完成 |
| 第 6 步 代码 · 模块 6 离线导入链 | 已完成 |
| 第 6 步 代码 · 模块 3 首页与问答入口 | 已完成 |
| 第 6 步 代码 · 模块 1 资料管理 | 已完成 |
| 第 6 步 代码 · 模块 2 知识单元管理 | 已完成 |
| 第 6 步 代码 · 模块 7 在线查询链 | 已完成 |
| 第 6 步 代码 · 模块 4 智能问答与引用来源（含 `qa.html`） | 已完成 |
| 第 6 步 代码 · 模块 5 拒答与未命中记录 | 已完成 |
| 第 6 步 代码 · 模块 9 评测与回归 | 已完成 |
| 扩展 · 管理端登录与数据隔离 | 已完成 |
| 扩展 · 知识图谱支路（Neo4j，默认关闭） | 已完成 |
| 扩展 · 用户端跨类提问文案与自然多轮闲聊（`feat/ux-direct`） | 已完成 |

## 说明
本项目为课程实战项目，未声明开源许可证。性能指标、分块参数、检索参数、拒答阈值等默认值均为可配置项，待评测后校准（见概要设计总纲 10.1）。
