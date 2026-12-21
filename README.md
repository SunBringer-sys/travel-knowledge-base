# 旅游知识库 · Travel Knowledge Base

> 面向旅游领域的知识库管理与单轮智能问答系统（RAG），采用五层自研契约架构，导入链与查询链分进程部署。

## 项目定位

围绕交通、景点、线路、美食、酒店五类旅游资料，提供管理端的资料上传/解析/知识单元发布与下架，以及用户端无需登录的单轮智能问答、流式回答与引用来源展示；资料不足时明确拒答并落库未命中问题。

### 工程亮点

1. **五层自研契约架构**：`api / orchestration / components / contracts / infra` 五层，**不使用 LangChain / LangGraph / LlamaIndex 等编排框架**；契约层用 `dataclass` 定义 12 个契约对象（只放数据、无方法），`typing.Protocol` 定义 13 个组件协议；编排层用显式步骤函数串联（概要设计总纲 9.5），每一步写入 `TraceEvent` 并可回放。
2. **两条链分进程 + 状态机驱动**：`python -m rag.main api`（查询 API）与 `python -m rag.main worker`（导入 Worker）独立进程，任务通过 SQLite `import_job` 表传递。发布只投递索引任务，知识单元保持 `待发布`、`chunk_id` 为空；**Worker 写入 Milvus 成功后才置 `已发布`、生成 `chunk_id`、记录 `published_at`**；写入失败保持 `待发布` 并可重试；下架删除向量并清理缓存、保留记录；重传 `v1 → v2` 时旧版本已发布知识单元自动下架。
3. **可控问答与可观测**：稠密 + 稀疏双路召回（`k_per_lane=20`）→ RRF 融合（`rrf_k=60`）→ `top_n=5` → `token_budget=4000` 上下文 → 固定五段提示模板流式生成，正文 `[n]` 引用与 `ContextBlock.cid` 一一对应；`Answer.abstained=true` 时不展示引用来源并写入 `MissedQuestion`（拒答阈值默认 `0.25`）；`Trace` 8 步事件与 `QaRecord` 落 MongoDB；P1 提供评测三层指标（召回层 / 生成层 / 端到端）与坏例归因。

**固定五类分类**：`transport` 交通、`attraction` 景点、`route` 线路、`food` 美食、`hotel` 酒店，不设子分类。

## 系统架构

```mermaid
flowchart TB
    subgraph FE["前端网页（原生 HTML/CSS/JS + SSE）"]
        HOME["index.html · 06 首页（已落地）"]
        QA["qa.html · 07 问答页（规划）"]
        ADMIN["admin.html · 01～05 管理端（规划）"]
    end

    subgraph API["API 层 rag/api"]
        APP["app.py · 静态托管 / 统一响应 / 全局异常"]
        RME["routes_meta.py · GET /api/meta/categories（已落地）"]
        RM["routes_material.py / routes_unit.py（规划）"]
        RQ["routes_qa.py · POST /api/qa/ask SSE（规划）"]
    end

    subgraph ORCH["编排层 rag/orchestration（显式步骤 + Trace）"]
        IMP["ImportPipeline：parse → clean → chunk → 写待发布单元；index 发布；index 清理"]
        QRY["QueryPipeline：rewrite → route → recall:dense + recall:sparse → fuse → rerank → context → generate"]
    end

    subgraph COMP["组件层 rag/components（13 个 Protocol 实现）"]
        IC["已落地：Parser · Cleaner · Chunker · Embedder · IndexWriter"]
        QC["规划：Rewriter · Router · Retriever · Fuser · Reranker · ContextBuilder · Generator · Evaluator"]
    end

    subgraph CONTRACT["契约层 rag/contracts（只放数据）"]
        MODELS["models.py · 12 个 dataclass 契约对象"]
        PROTO["protocols.py · 13 个组件 Protocol"]
    end

    subgraph INFRA["基础设施层 rag/infra"]
        REPO["biz_repo.py · SQLite 仓储 + import_job 任务表"]
        CACHE["cache.py · 进程内 LRU 缓存 + 限流"]
        VEC["vector_store.py · Milvus 稠密 + 稀疏"]
        DOC["doc_store.py · MongoDB traces / qa_records"]
        OBJ["object_store.py · MinIO 原文件"]
        GW["模型网关：llm_gateway / embedding_gateway / rerank_gateway"]
        CFG["config.py + logging.py"]
    end

    subgraph EXT["外部系统与服务"]
        SQLITE[("SQLite data/app.db")]
        MILVUS[("Milvus travel_kb_chunks")]
        MONGO[("MongoDB traces / qa_records")]
        MINIO[("MinIO travel-kb")]
        MODEL["OpenAI 兼容 LLM / BGE-M3 嵌入 / bge-reranker-base（P1）"]
    end

    HOME --> APP
    QA --> APP
    ADMIN --> APP
    APP --> RME
    APP --> RM
    APP --> RQ
    RME --> REPO
    RM -->|"投递任务"| IMP
    RQ -->|"调用编排"| QRY
    IMP --> IC
    QRY --> QC
    IC --> MODELS
    QC --> MODELS
    PROTO --> MODELS
    IMP --> REPO
    IMP --> OBJ
    IMP --> GW
    IMP --> VEC
    IMP --> CACHE
    QRY --> REPO
    QRY --> VEC
    QRY --> GW
    QRY --> DOC
    QRY --> CACHE
    REPO --> SQLITE
    VEC --> MILVUS
    DOC --> MONGO
    OBJ --> MINIO
    GW --> MODEL
```

### 架构红线

- 依赖方向：`api → orchestration → components → contracts ← infra`；API 层不写业务逻辑，编排层不直接调用存储客户端。
- `contracts/` 只放数据：dataclass 契约对象不含方法，不 import 组件 / api / orchestration / infra。
- 组件互不调用，只通过契约对象传递；组件只 import `contracts/` 与 `infra/`；编排层经注册表按配置名取实现。
- 外部 SDK 类型（Milvus / MongoDB / MinIO / LLM / embedding）只在 `rag/infra/` 内出现，不泄露到上层。
- 不引入 LangChain / LangGraph / LlamaIndex 等编排框架；不引入图数据库与 Redis。
- 状态枚举不新增：`TravelMaterial.parse_status`（待解析 / 解析中 / 解析完成 / 解析失败）、`KnowledgeUnit.publish_status`（待发布 / 已发布 / 已下架）、`ImportJob.status`（待执行 / 执行中 / 成功 / 失败）；`ImportJob.job_type` 仅 `parse` / `index`（下架清理沿用 `index`）。
- 业务实体不做物理删除；密钥只从环境变量 / `.env` 读取，不写入配置模板、日志和文档。

## 技术栈

| 分层 | 技术选型 | 说明 / 默认值 |
| ---- | -------- | ------------- |
| 后端框架 | Python 3.11 + FastAPI + Uvicorn | 版本以环境为准；`server.host=127.0.0.1`、`server.port=8000` |
| 业务库 | SQLite | `data/app.db`；6 张业务表（含 `import_job` 任务表），WAL 模式 |
| 向量库 | Milvus | 集合 `travel_kb_chunks`；稠密 `dense`（HNSW/COSINE）+ 稀疏 `sparse`（SPARSE_INVERTED_INDEX/IP）；元数据过滤下推 |
| 文档库 | MongoDB | 集合 `traces`、`qa_records`（`mongodb.db=travel_kb`） |
| 对象存储 | MinIO | 桶 `travel-kb`；对象键 `materials/{category_code}/{material_id}/{version}/{filename}` |
| 嵌入 | BGE-M3 | `embedding.provider=local`（本地 CPU 默认），不可用时可改接 API；写入 `model_name` / `model_version` |
| 重排 | bge-reranker-base | P1；`rerank.enabled=false` 默认关闭，失败降级融合序 |
| 大模型 | OpenAI 兼容接口 | `llm.provider=openai_compatible`，模型与密钥由 `.env` 配置（`LLM_MODEL` / `LLM_API_BASE` / `LLM_API_KEY`） |
| 前端 | 原生 HTML/CSS/JS + SSE | `rag/static/`，由 API 进程静态托管，无构建依赖 |
| 测试 | pytest | 单测喂假实现，不连真实 Milvus / MongoDB / MinIO / LLM |

**克制边界（本期明确不做）**：注册登录、会话历史、多轮对话、多语言、图片解析、模型微调、运营统计看板、角色权限、操作记录、系统配置、发布审核流、本体与图谱、图数据库 / Redis；管理端不做资料删除 / 替换 / 编辑与知识单元新增 / 编辑 / 删除；问答记录只落库不做管理页面。

## 仓库目录规划

```text
旅游知识库/
├── 1_PRD/                       # 产品需求文档（旅游知识库PRD.md）
├── 2_原型图/                    # 7 页 .pen 低保真原型、线框图与生成/自检脚本
├── 3_概要设计/                  # 数据实体设计.md、旅游知识库概要设计总纲.md
├── 5_各个模块的文档/            # 9 份模块级 SPEC（0_模块Spec拆分清单 + 1～9 模块）
├── rag/
│   ├── api/                     # 路由与协议转换：app.py、routes_meta.py（规划：routes_material/unit/qa.py）
│   ├── orchestration/           # 编排：import_pipeline.py（规划：query_pipeline.py、tracer.py、registry.py）
│   ├── components/              # 组件：parser / cleaner / chunker / embedder / index_writer（规划：查询链 8 个组件）
│   ├── contracts/               # 契约：models.py（12 个dataclass）+ protocols.py（13 个 Protocol）
│   ├── infra/                   # 基础设施：网关 / 存储 / 仓储 / 缓存 / 配置 / 日志 / 错误码
│   ├── static/                  # 前端页面：index.html（已落地）；qa.html、admin.html（规划）
│   └── main.py                  # 进程入口：api / worker / model 三种角色
├── resources/prompts/           # 提示词模板（规划，与 rag/ 同级）
├── eval/                        # 评测集、评测脚本、回归报告（规划，与 rag/ 同级）
├── data/                        # 运行时数据：SQLite、日志（不提交）
├── config/                      # config.example.yaml、.env.example（真实 config.yaml / .env 不入库）
└── tests/                       # 契约 / 基础设施 / 导入链 / 接口与应用单测
```

## 快速开始（开发环境）

### 1. 中间件（示例：Ubuntu 虚拟机 `192.168.10.150`）

| 服务 | 端口 | 用途 |
| ---- | ---- | ---- |
| Milvus | 19530 | 稠密 + 稀疏向量与过滤字段 |
| Attu | 7000 | Milvus 可视化管理（可选） |
| MinIO | 9000 / 9001 | 资料原文件（API 9000，控制台 9001） |
| MongoDB | 27017 | Trace 与 QaRecord |

### 2. Python 环境

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux / macOS: source .venv/bin/activate
pip install fastapi uvicorn pydantic pyyaml python-dotenv pymongo pymilvus minio httpx openai numpy FlagEmbedding torch pytest
```

> `FlagEmbedding` / `torch` 仅在本地嵌入或重排实际调用时才被 import（重依赖懒加载），只跑接口与单测时可后装。

### 3. 配置

```bash
cp config/config.example.yaml config/config.yaml
cp config/.env.example .env        # .env 必须放在项目根目录（load_settings 只读项目根目录 .env）
```

在项目根目录 `.env` 中填写：`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`LLM_API_KEY`、`LLM_API_BASE`、`LLM_MODEL`。密钥只放 `.env`（已被 `.gitignore` 忽略），不要写入 `config.yaml` 或提交到仓库。配置优先级：环境变量 > `.env` > `config/config.yaml` > 代码默认值。

### 4. 启动

```bash
python -m rag.main api       # 查询 API 进程：默认 http://127.0.0.1:8000
python -m rag.main worker    # 导入 Worker 进程：另开终端启动，轮询 import_job
```

健康检查：`GET /api/health` 返回 `{"code":0,"message":"ok","data":{"status":"ok"}}`。

### 5. 测试

```bash
python -m pytest tests -q
```

## 当前进度与里程碑

### 仓库现状（以实际文件与 git 记录为准）

| 阶段 | 内容 | 状态 |
| ---- | ---- | ---- |
| 第 1 步 | `1_PRD/旅游知识库PRD.md` | 已完成 |
| 第 2 步 | `3_概要设计/数据实体设计.md`（7 个业务实体 + 12 个契约对象） | 已完成 |
| 第 3 步 | `3_概要设计/旅游知识库概要设计总纲.md` | 已完成 |
| 第 4 步 | `2_原型图/` 7 页 .pen 原型 + 线框图 + 布局自检脚本 | 已完成 |
| 第 5 步 | `5_各个模块的文档/` 9 份模块级 SPEC | 已完成 |
| 第 6 步 · 模块 8 契约与基础设施 | `rag/contracts/`、`rag/infra/`、`rag/api/app.py`、`rag/main.py` 及测试 | 代码已落地 |
| 第 6 步 · 模块 6 离线导入链 | `rag/components/{parser,cleaner,chunker,embedder,index_writer}.py`、`rag/orchestration/import_pipeline.py` 及测试 | 代码已落地 |
| 第 6 步 · 模块 3 首页与问答入口 | `rag/api/routes_meta.py`、`rag/static/index.html` 及测试 | 代码已落地 |
| 第 6 步 · 模块 1 资料管理 | `routes_material.py`、`admin.html`（01～03） | 待落地 / 规划中 |
| 第 6 步 · 模块 2 知识单元管理 | `routes_unit.py`、`admin.html`（04～05） | 待落地 / 规划中 |
| 第 6 步 · 模块 7 在线查询链 | `query_pipeline.py`、`tracer.py`、`registry.py`、`resources/prompts/` | 待落地 / 规划中 |
| 第 6 步 · 模块 4 智能问答与引用来源 | `routes_qa.py`、`qa.html`、查询链组件（rewriter / router / retriever / fuser / reranker / context_builder / generator） | 待落地 / 规划中 |
| 第 6 步 · 模块 5 拒答与未命中记录 | 拒答分支、`MissedQuestion` 落库、`qa.html` 提示消息区 | 待落地 / 规划中 |
| 第 6 步 · 模块 9 评测与回归 | `eval/`、`rag/components/evaluator.py` | 待落地 / 规划中 |

当前 `python -m pytest tests -q` 共 67 条用例通过（覆盖契约、基础设施、应用组装、导入链组件与编排、元信息接口）。

### 里程碑（概要设计总纲 9）

| 阶段 | 本项目范围 | 验收口径（PRD / 总纲原文） |
| ---- | ---------- | -------------------------- |
| **P0 最小可用** | 解析 → 结构分块 → 稠密 + 稀疏召回 → RRF → 生成带引用；管理端资料上传/列表/详情、解析、知识单元查看/发布/下架；用户端单轮问答 + 引用来源 + 拒答提示；QaRecord / Trace 落库 | 评测集上召回率有基线数字；答案带编号引用；五类资料各有一条端到端问答演示；解析失败与拒答可展示 |
| **P1 提质** | 启用 Rewriter、Reranker（`bge-reranker-base`）、拒答阈值调优；建评测集与回归报告 | 三层指标都有数字；坏例能归因到层；**拒答正确率单独统计** |
| P2 进阶 / P3 运营 | 本体与图谱支路、结构化旁路、权限与多租户、监控面板等 | 本期不做（可延后） |

> 每个阶段的铁律：先有评测数字，再进下一阶段。性能指标、预算与阈值等默认值均为可配置、待评测校准项。

## License

本项目为课程实战项目，未声明开源许可证。
