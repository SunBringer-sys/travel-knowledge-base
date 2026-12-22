# 旅游知识库 · 契约与基础设施 SPEC

> 版本：v1.2（2026-12-21 评审修正）
> 所属模块：模块 8（契约层 + 基础设施层 + 应用组装入口，无页面）
> 依据：`1_PRD/旅游知识库PRD.md` 5.1/5.2/6.1～6.6/9.1、`3_概要设计/数据实体设计.md` 第 5 章（7 个业务实体）、第 6 章（12 个契约对象）、7 状态枚举、8 关键映射、9 待确认、`3_概要设计/旅游知识库概要设计总纲.md` 3.3/3.4/3.5/3.6/3.7/3.8/4.2/4.3/4.4/5.5/6.1～6.4/7.1～7.6/8.1～8.4/10.1（D1/D3/D4/D11/D13/D16）/10.2（C1/C2/C3/C4/C6/C9/C12）、`5_各个模块的文档/1_资料管理/…-SPEC.md`、`2_知识单元管理/…-SPEC.md`、`3_首页与问答入口/…-SPEC.md`、`4_智能问答与引用来源/…-SPEC.md` v1.3、`5_拒答与未命中记录/…-SPEC.md` v1.1、`6_离线导入链/…-SPEC.md`、`7_在线查询链/…-SPEC.md` v1.1、`0_模块Spec拆分清单.md`

## 0. 文档说明

### 0.1 模块目标（五层架构的契约层 + 基础设施层 + 应用组装）

1. **`rag/contracts/models.py`**：12 个契约对象字段落地（Document、Section、Chunk、VectorRecord、Query、SubQuery、ScoredChunk、RoutePlan、ContextBlock、Answer、TraceEvent、Trace）；dataclass **只放数据无方法**（`Trace.add` 在模块 7 `tracer.py`）；可 JSON 化落库；字段命名跟业务语义走。
2. **`rag/contracts/protocols.py`**：13 个组件 Protocol（Parser、Cleaner、Chunker、Embedder、IndexWriter、Rewriter、Router、Retriever、Fuser、Reranker、ContextBuilder、Generator、Evaluator），签名与模块 6/7 SPEC 对齐。
3. **`rag/infra/*`**：`llm_gateway.py`、`embedding_gateway.py`、`rerank_gateway.py`、`vector_store.py`、`object_store.py`、`doc_store.py`、`biz_repo.py`、`cache.py`、`config.py`、`logging.py`；**外部 SDK 类型只在 `infra/` 内出现**，上层只见统一接口。
4. **`rag/main.py`** 进程入口（`api` / `worker` / `model` 角色）与 **`rag/api/app.py`** 应用组装（挂载 `routes_material`/`routes_unit`/`routes_meta`/`routes_qa`、静态托管 `index.html`/`qa.html`/`admin.html`、`/` → `index.html`、统一响应与异常处理）。
5. **存储约定**：SQLite 业务表（KnowledgeCategory/TravelMaterial/Section/KnowledgeUnit/ImportJob/MissedQuestion）、MongoDB 集合（`traces`、`qa_records`）、Milvus 集合 schema 与过滤字段、MinIO 桶与对象键、五类分类预置、`(material_id, version)` 版本行口径。
6. **统一响应 `{code, message, data}`**（成功 `code=0`、`message="ok"`）与**统一错误码表**（收齐模块 1～7 全部错误码，正式登记 `5004`/`5005`）。
7. **配置项总表**（把模块 1～7 全部“待模块 8 统一登记”的配置项定名并给默认值）。
8. 缓存（LRU 512、键含 `tenant|acl|资料版本快照|model_version|问题文本`）、限流计数（IP + 接口 5 次/分钟，进程内计数）、日志（`data/logs/app.log` 按天滚动）、安全（密钥只从 env/.env 读）。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md / 模块 1～7 SPEC）

- **契约层只有数据，没有行为**（9.3 三条规矩）：`models.py` 只用 dataclass 字段，不含方法；`contracts/` 不允许 import 组件、`api/`、`orchestration/`；`components/` 不允许 import `api/`；`infra/` 的外部 SDK 类型只能在 `infra/` 内部出现。
- **状态枚举不新增**：`KnowledgeUnit.publish_status`（待发布/已发布/已下架）、`TravelMaterial.parse_status`（待解析/解析中/解析完成/解析失败）、`ImportJob.status`（待执行/执行中/成功/失败）、`ImportJob.job_type`（parse/index）、`RoutePlan.strategy`（direct/retrieve/clarify/abstain）、`ScoredChunk.source`（dense/sparse/graph/sql/web/fused）、`SubQuery.origin`（original/rewritten/decomposed）、`MissedQuestion.reason_type`（待确认：资料不足/未找到相关资料/超出资料范围）。
- **业务实体不做物理删除**（总纲 D10）：`is_deleted` 仅预留；`TravelMaterial` 按 `(material_id, version)` 版本行（模块 1 T5 默认）；公共审计字段 `created_by/updated_by="system"`（本期无登录，数据实体设计 2.2）。
- **统一响应与错误码**（总纲 7.4）：统一 `{code, message, data}`；错误码按域 `1xxx` 参数校验、`2xxx` 资料/解析、`3xxx` 知识单元、`4xxx` 问答、`5xxx` 存储/模型依赖；**本模块负责登记全部错误码，不新增未列过的码**。
- **进程分离（总纲 3.5）**：`python -m rag.main api`（在线查询链 + 管理端接口 + 静态页面）与 `python -m rag.main worker`（离线导入链）分进程、不共享内存缓存；任务通过 SQLite `import_job` 传递；`rag/main.py` 只负责角色启动，不重复实现业务逻辑（worker 角色调用模块 6 `run_worker_loop()`）。
- **归属口径（与拆分清单 v1.1 的差异，见 §6.3）**：`registry.py` 归模块 7（模块 7 v1.1 owner）；`app.py` 与 `main.py` 归本模块；`contracts/*`、`infra/*`、`config/`、`tests/test_contracts.py`/`test_infra.py`/`test_app.py` 归本模块。
- **安全（总纲 8.4）**：密钥（模型 API Key、数据库密码）只从环境变量 / `.env` 读取，不入库、不进提交目录（`.gitignore`）；局域网/本地部署（默认仅本机可访问，部署 VM 时按 `server.host` 配置改内网地址，待确认）；禁止路径遍历；日志与异常信息不打印密钥。**管理端登录扩展（后续扩展）**：管理端接口需登录，会话用 SQLite `user_session` 表 + HttpOnly Cookie，token 只存 sha256 摘要；用户端问答仍匿名。
- **不引入 LangChain / LangGraph / LlamaIndex**（CLAUDE.md）；不引入图数据库 / Redis（C5）。
- **统一错误码与配置项名称以本 Spec 为准**（其他 Spec 评审后回写；本模块不改其他 Spec）。

### 0.3 适用范围

- 契约层：`rag/contracts/models.py`、`rag/contracts/protocols.py`（12 个契约对象 + 13 个组件 Protocol）。
- 基础设施层：`rag/infra/` 10 个文件（模型网关 3 个、存储封装 5 个、配置与日志 2 个）。
- 应用组装：`rag/api/app.py`（FastAPI 应用、路由挂载、静态托管、统一响应/异常处理、启动初始化）；`rag/main.py`（api/worker/model 角色）。
- 配置文件：`config/config.yaml`（示例模板 `config/config.example.yaml`，不含真实密钥）+ `.env` 覆盖；`data/` 运行时目录（不提交）。
- 错误码与配置项：统一错误码总表、配置项总表（模块 1～7 已出现项全部收齐并定名）。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.1、5.2、6.1～6.6、9.1） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（第 5 章、第 6 章、7、8、9） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.3～3.8、4.2～4.4、5.5、6.1～6.4、7.1～7.6、8.1～8.4、10.1、10.2） |
| 模块 1～7 Spec | `5_各个模块的文档/1_资料管理/` ~ `7_在线查询链/`（错误码、配置项名、组件签名、仓储口径、限流/缓存/落库约定） |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md`（模块 8） |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | Ubuntu 虚拟机（192.168.10.150）CPU/内存/磁盘规格；能否同时运行 BGE-M3 嵌入与 bge-reranker 重排（C1） | 默认嵌入 `embedding.provider=local`（BGE-M3 本地 CPU），不可用时经 `embedding_gateway` 改接 API；重排 P1 默认不启用 | 总纲 C1、D16；PRD #19 |
| T2 | 应用进程（API、Worker）部署在 VM 还是 Windows 本机（C2） | 默认统一部署在 VM（`192.168.10.150`），配置中 `milvus.uri`/`mongodb.uri`/`minio.endpoint` 指向 VM；本机仅开发调试与浏览器 | 总纲 C2 |
| T3 | 大模型供应商、模型名与 API 额度；是否要求私有化部署（C3） | 默认接 OpenAI 兼容云端 API（`llm.provider` / `llm.model` 由 `.env` 配置，不写死供应商）；不要求私有化 | 总纲 C3、D16 |
| T4 | Milvus 版本及是否支持稀疏向量 / BM25 全文检索；向量索引类型（C4） | 默认：关键词路用 Milvus 稀疏向量（BGE-M3 sparse）；dense 索引默认 `HNSW` + `COSINE`，sparse 索引默认 `SPARSE_INVERTED_INDEX` + `IP`；如版本不支持稀疏向量则退化仅稠密（待确认） | 总纲 C4；拆分清单模块 8 |
| T5 | 问答记录 / Trace 保留期限与脱敏要求（C9） | 默认试手期间全量保留、不对外展示；不写入日志全文（只记 `trace_id` 与摘要）；保留期限待 C9 确认 | 总纲 C9、7.6 |
| T6 | 项目提交目录与组名、姓名最终写法（C12） | 默认提交目录名 `1组_鲍晓斌_知识库_旅游`（CLAUDE.md）；交付阶段确认 | 总纲 C12；PRD #22 |
| T7 | 性能默认值与 `query.timeout_ms` / `query.first_token_timeout_ms` 默认值（D13） | 默认端到端 P95 ≤ 8 秒（`query.timeout_ms=8000`）、流式首包 ≤ 3 秒（`query.first_token_timeout_ms=3000`）、并发 5；可配置 | 总纲 D13；PRD 6.1 |
| T8 | MongoDB `qa_records` 集合名与索引 | 默认集合名 `traces`（Trace）与 `qa_records`（QaRecord）；`traces.trace_id` 唯一索引、`qa_records.trace_id` 普通索引、`qa_records.record_id` 唯一索引；名称待确认 | 总纲 6.3；数据实体 6.12/5.6 |
| T9 | Milvus 集合名 / 索引类型 / 向量维度（BGE-M3 维度） | 默认集合名 `travel_kb_chunks`（可配 `milvus.collection`）；dense 维度默认 1024（BGE-M3，待确认）；索引类型见 T4 | 总纲 6.2、C4 |
| T10 | SQLite 版本行口径（模块 1 T5）、审计字段与时间格式 | 默认 `TravelMaterial` 按 `(material_id, version)` 版本行（`material_id` 逻辑主键 + `version` 区分版本，旧版本保留）；审计字段 `created_by/updated_by="system"`；时间统一 ISO 8601（`+08:00`） | 模块 1 T5；数据实体 2.2；总纲 D2 |
| T11 | 限流窗口（固定窗口 / 滑动窗口）与计数存储 | 默认进程内固定 1 分钟窗口计数（IP + 接口，`qa.rate_limit_per_minute=5`）；多进程/多实例时计数不共享（单 API 进程默认，待确认）；是否换滑动窗口/Redis（P3）待确认 | 总纲 8.2；模块 4 §4.2 |
| T12 | `/api/health` 健康检查接口是否提供 | 默认提供 `GET /api/health`（返回 `{code:0, message:"ok", data:{status:"ok"}}`，不依赖业务库）；待确认 | 未拍板，默认值 |
| T13 | `rag.main model` 角色是否实现 | 默认不实现模型服务进程，嵌入/重排/生成经 `infra/*_gateway.py` 调外部 API 或本地模型库；如后续需要独立模型服务进程再接 | 总纲 3.5、3.6；未拍板，默认值 |
| T14 | `embedding.batch_size` / `embedding.max_concurrency` 默认值 | 默认 `embedding.batch_size=16`、`embedding.max_concurrency=2`（本地 CPU 约束，待 C1 确认后调整） | 总纲 5.2.2 第 6 步、8.2 |
| T15 | 配置文件命名与示例模板 | 默认 `config/config.yaml`（配置项）+ `.env`（密钥与覆盖）+ `config/config.example.yaml`（示例模板，不含真实密钥，入提交目录）；`.env` 不入库不提交 | 总纲 3.8、8.4；CLAUDE.md |

---

## 1. 模块目标

1. **契约层**：落地 12 个契约对象（dataclass，只放数据、可 JSON 化）与 13 个组件 Protocol（`typing.Protocol`，实现类不继承、不耦合）；`contracts/` 不 import 组件。
2. **基础设施层**：10 个 `infra/*` 模块封装全部外部系统（模型网关 3 个、存储 5 个、配置与日志 2 个），使上层不出现 Milvus/MongoDB/MinIO/模型 SDK 类型；统一超时、重试、并发上限、降级与错误抛出口径。
3. **应用组装**：`rag/api/app.py` 创建 FastAPI 应用、挂载 4 个路由、静态托管 3 个页面、统一响应与异常处理、启动时初始化 SQLite 表与五类分类预置；`rag/main.py` 提供 `api` / `worker` / `model` 三个角色启动入口。
4. **存储约定**：SQLite 6 张业务表结构、MongoDB 2 个集合、Milvus 集合 schema 与过滤字段、MinIO 桶与对象键、五类分类预置数据、`(material_id, version)` 版本行口径。
5. **统一错误码与配置**：错误码总表（收齐模块 1～7 所有错误码并登记 `5004`/`5005`）、配置项总表（收齐模块 1～7 全部配置项并给默认值）、`config/` 约定与校验。
6. **公共能力**：缓存（LRU 512、三类缓存、键口径、失效、降级）、限流计数（IP + 接口 5 次/分钟）、日志（按天滚动、格式、不打印密钥/完整提示词）、安全（密钥只从 env/.env）。
7. **测试**：`tests/test_contracts.py`、`tests/test_infra.py`、`tests/test_app.py`（喂假实现/假 SDK）。

**非目标**：业务 HTTP 路由实现（模块 1～4 各 `routes_*.py`）；编排与组件实现（模块 6/7）；`registry.py`（模块 7 owner，只引用不改）；业务规则（拒答、重试降级策略由编排层决定）；评测（模块 9）；前端页面（`rag/static/*` 归模块 1～4）；`resources/prompts/*`（模块 7）。

## 2. 页面范围

**本模块无页面**。仅负责 `app.py` 中的静态托管：
- `GET /` → `rag/static/index.html`（06 首页，模块 3）；
- `GET /qa.html`、`GET /admin.html` 及静态目录 `rag/static`（模块 3/4/1/2 的页面文件）；
- 不新增页面、不新增静态文件、不改 `rag/static/*` 内容（归模块 1～4）。

## 3. 数据实体 / 契约对象

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准；本模块落地契约对象与存储表结构，不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 契约对象（`rag/contracts/models.py`，12 个，dataclass 只放数据）

| 契约对象 | 字段（中文名：类型，必填） | 说明 / 对应实体 |
| -------- | -------------------------- | -------------- |
| **Document**（6.1） | `doc_id`：string（= `material_id`）；`source`：string；`tenant`：string；`acl`：array<string>；`version`：string | 与 `TravelMaterial` 合一；`doc_id` 即 `material_id`；`source/tenant/acl/version` 保留在 `TravelMaterial` |
| **Section**（6.2） | `section_id`：string（PK，补充）；`doc_id`：string；`title_path`：array<string>；`page`：int\|null；`text`：string | 对应业务实体 Section；另含补充字段 `seq_no`、`source_material_version`（在业务实体中，契约对象保留 6.2 字段） |
| **Chunk**（6.3） | `chunk_id`：string（PK）；`doc_id`：string；`breadcrumb`：string；`text`：string；`metadata`：object | 发布投影：`text` = `KnowledgeUnit.content`；`metadata` 建议含 `unit_id`、`category_code`、`source_section_id`、`source_material_version` |
| **VectorRecord**（6.4） | `chunk_id`：string；`dense`：array<float>；`sparse`：object（词项→权重）；`model_name`：string；`model_version`：string；`created_at`：datetime | 组合唯一 `chunk_id + model_name + model_version` |
| **Query**（6.5） | `text`：string；`session_id`：string；`user_id`：string；`acl`：array<string> | `session_id`=请求 UUID、`user_id="anonymous"`、`acl=["public"]`（D1/D3） |
| **SubQuery**（6.6） | `text`：string；`filters`：object；`origin`：enum(string)（`original`/`rewritten`/`decomposed`）；`query_id`：string\|null（补充） | P0 一条：`text`=原问题、`filters={}`、`origin="original"` |
| **ScoredChunk**（6.7） | `chunk`：object(Chunk)；`score`：float；`source`：string（`dense`/`sparse`/`graph`/`sql`/`web`/`fused`）；`rank`：int | 本期只用 `dense`/`sparse`/`fused` |
| **RoutePlan**（6.8） | `strategy`：enum(string)（`direct`/`retrieve`/`clarify`/`abstain`）；`lanes`：array<string>；`k_per_lane`：int；`top_n`：int；`token_budget`：int | 默认 `retrieve` / `["dense","sparse"]` / `20` / `5` / `4000`（D12） |
| **ContextBlock**（6.9） | `cid`：int；`text`：string；`origin`：string；`chunk_id`：string | `cid` 从 1 递增；`origin` = 资料名 › 章节 › 页/行号 |
| **Answer**（6.10） | `text`：string；`citations`：array<array>（`[[cid, origin], ...]`）；`abstained`：bool；`trace_id`：string | 内嵌于 `QaRecord.answer` |
| **TraceEvent**（6.11） | `step`：string；`input`：object；`output`：object；`elapsed_ms`：int；`error`：string\|null | `Trace.events` 数组元素；`step` 如 `rewrite`/`route`/`recall:dense`/`recall:sparse`/`fuse`/`rerank`/`context`/`generate` |
| **Trace**（6.12） | `trace_id`：string（PK）；`query`：string；`events`：array<TraceEvent>；`created_at`：datetime（补充） | 落 MongoDB `traces` 集合 |

- **建模约束**：dataclass（`@dataclass`），`models.py` 的 dataclass **不写任何方法**（不提供 `to_dict`/`from_dict`）；需要序列化时在外部用标准库 `dataclasses.asdict` 或外部转换函数，不在契约对象上挂方法（总纲 7.1、9.3：契约层只有数据没有行为；`Trace.add` 行为在模块 7 `tracer.py`）。
- **枚举**：按数据实体 7 与总纲 6.4 第 8 条；`RoutePlan.strategy`、`ScoredChunk.source`、`SubQuery.origin` 的取值集合在 `models.py` 以常量/`Literal` 形式声明（不新增取值）；`MissedQuestion.reason_type` 为待确认枚举，默认值 `资料不足`（模块 5 T2）。
- **`contracts/` 禁止**：不得 import `components/`、`api/`、`orchestration/`、`infra/`（`contracts/` 是最内层）。

### 3.2 组件 Protocol（`rag/contracts/protocols.py`，13 个，`typing.Protocol`）

> 实现类不继承、不耦合，按协议实现；编排层通过 `registry.py`（模块 7）按配置名取实现；组件实现不 import 其他组件，仅可 import `contracts/` 与 `infra/`。

| 组件 | Protocol 方法（签名与模块 6/7 SPEC 对齐） | 归属模块（实现方） |
| ---- | ------------------------------------------- | ------------------ |
| Parser | `parse(source) -> list[Section]` | 模块 6 `components/parser.py` |
| Cleaner | `clean(sections) -> list[Section]` | 模块 6 `components/cleaner.py` |
| Chunker | `split(sections) -> list[Chunk]` | 模块 6 `components/chunker.py` |
| Embedder | `embed_documents(chunks) -> list[VectorRecord]`；`embed_query(text) -> list[float]`（稀疏查询向量口径：默认返回稠密 `list[float]`，稀疏查询向量由 `embedding_gateway` 可选返回，待确认） | 模块 6 `components/embedder.py` |
| IndexWriter | `write(records) -> None` | 模块 6 `components/index_writer.py` |
| Rewriter | `rewrite(q) -> list[SubQuery]` | 模块 7 `components/rewriter.py` |
| Router | `route(q, subs) -> RoutePlan` | 模块 7 `components/router.py` |
| Retriever | `retrieve(sub, k) -> list[ScoredChunk]` | 模块 7 `components/retriever.py`（dense / sparse 两个实现） |
| Fuser | `fuse(lanes) -> list[ScoredChunk]` | 模块 7 `components/fuser.py` |
| Reranker | `rerank(query, cands, top_n) -> list[ScoredChunk]` | 模块 7 `components/reranker.py` |
| ContextBuilder | `build(ranked, token_budget) -> list[ContextBlock]` | 模块 7 `components/context_builder.py` |
| Generator | `generate(query, blocks, on_delta) -> Answer`（`on_delta(text)` 为流式增量回调；或组件内部使用 gateway 流式迭代器再回调）；`answer_directly(q) -> Answer` | 模块 7 `components/generator.py` |
| Evaluator | `evaluate(...) -> dict`（P1，模块 9；接口细节由模块 9 SPEC 定） | 模块 9 `components/evaluator.py` |

- Protocol 定义只写方法签名与返回类型，不含实现；可提供 `@runtime_checkable`（可选）。

### 3.3 业务实体与存储映射（概览；详细表结构见 §5.1～§5.4）

| 存储 | 实体 / 对象 | 主键 / 唯一键 | 说明 |
| ---- | ----------- | ------------- | ---- |
| SQLite `data/app.db` | KnowledgeCategory | `category_id` PK；`code` UK | 五类预置（transport/attraction/route/food/hotel） |
| SQLite | TravelMaterial | `material_id` + `version`（逻辑主键 + 版本）；见 T10 | 版本行；旧版本保留 |
| SQLite | Section | `section_id` PK | 解析产物 |
| SQLite | KnowledgeUnit | `unit_id` PK；`chunk_id` UK（可空） | 发布状态 3 值 |
| SQLite | ImportJob | `job_id` PK | 任务表（解析/索引） |
| SQLite | MissedQuestion | `missed_id` PK | 拒答落库（无管理页面） |
| MongoDB | `traces`（Trace） | `trace_id` 唯一索引 | 查询链追踪 |
| MongoDB | `qa_records`（QaRecord） | `record_id` 唯一索引；`trace_id` 索引 | 问答记录 |
| Milvus | `travel_kb_chunks` | 主键 `chunk_id` | 已发布单元向量行 + 过滤字段 |
| MinIO | `travel-kb` 桶 | 对象键 `materials/{category_code}/{material_id}/{version}/{filename}` | 资料原文件 |
| 进程内内存 | cache / 限流计数 | 键见 §5.5 | 不跨进程共享 |

### 3.4 状态与枚举（唯一来源）

| 实体 / 对象 | 字段 | 取值（只允许） |
| ----------- | ---- | -------------- |
| TravelMaterial | `parse_status` | 待解析 / 解析中 / 解析完成 / 解析失败 |
| KnowledgeUnit | `publish_status` | 待发布 / 已发布 / 已下架 |
| ImportJob | `status` | 待执行 / 执行中 / 成功 / 失败 |
| ImportJob | `job_type` | parse / index |
| RoutePlan | `strategy` | direct / retrieve / clarify / abstain |
| ScoredChunk | `source` | dense / sparse / graph / sql / web / fused |
| SubQuery | `origin` | original / rewritten / decomposed |
| MissedQuestion | `reason_type` | 待确认（候选：资料不足 / 未找到相关资料 / 超出资料范围）；默认写 `资料不足` |

## 4. 接口约定

> 本模块**无业务 HTTP 接口**；提供统一响应/错误码总表、异常处理口径、`main.py` 角色与启动方式、配置项总表。业务接口由模块 1～4 的 `routes_*.py` 定义，本模块只负责在 `app.py` 挂载与统一异常处理。

### 4.1 统一响应与异常处理（总纲 7.4，`app.py`）

- **成功响应**：`{ "code": 0, "message": "ok", "data": ... }`（HTTP 200）。
- **错误响应**：`{ "code": <错误码>, "message": "<可读中文>", "data": null }` + 对应 HTTP 状态（见 §4.2）。
- **异常处理**（`app.py` 注册全局异常处理器）：
  - 全局 `RequestValidationError`（Pydantic/FastAPI 参数校验失败，非问答路由）→ `code=1001` + HTTP 400；**`/api/qa/ask` 路由内自行捕获校验错误返回 `4001`（模块 4 v1.3 口径），不走全局 1001**。
  - 自定义业务异常 `BizError(code, message, http_status)`（`infra` 或路由抛出）→ 按错误码表返回对应 JSON + HTTP 状态。
  - `HTTPException` → 按 `code` 映射（无则 `500`）；全局 `Exception` 兜底**只处理非 SSE 请求** → `code=5002` + HTTP 500（记录 ERROR 日志，不泄露堆栈与密钥）；**`/api/qa/ask` 流内未预期异常由 `routes_qa` 捕获转 `error` 事件 `4005`（HTTP 200），不走全局处理器**。
  - **SSE 接口**（`POST /api/qa/ask`）不包统一响应：`routes_qa.py` 直接返回 `StreamingResponse`（`text/event-stream`）；流前校验失败/限流仍按普通 JSON 错误响应（HTTP 400/429），流内错误走 `error` 事件（模块 4 v1.3 口径）。
  - 未知路径（静态资源/接口不存在）：HTTP 404，按统一结构返回 `{"code": 1001, "message": "接口不存在", "data": null}`（默认口径，待确认；不复用 `5002`，不新增未登记错误码）。
- **CORS**：本期不启用跨域（同源静态托管 + API 同进程），如需要后续再加。

### 4.2 统一错误码总表（正式登记，收齐模块 1～7）

| 错误码 | 域 | 名称 | 说明 | HTTP 状态（流前） | 归属模块 |
| ------ | -- | ---- | ---- | ----------------- | -------- |
| 0 | — | 成功 | `message="ok"` | 200 | 全部 |
| 1001 | 1xxx 参数校验 | 参数校验失败 | 缺少必填项/字段超长/枚举不在取值内/分页参数非法/JSON 解析失败（非问答域） | 400 | 模块 1/2/3（问答域用 4001） |
| 1002 | 1xxx 参数校验 | 未选择上传文件 | 上传/重新上传未带文件 | 400 | 模块 1 |
| 2001 | 2xxx 资料/解析 | 文件格式不支持 | 仅支持 `.md`；PDF 可选（`material.allow_pdf`） | 400 | 模块 1 |
| 2002 | 2xxx 资料/解析 | 文件为空或超出大小上限 | 默认 10 MB（`material.max_file_size_mb`） | 400 | 模块 1 |
| 2003 | 2xxx 资料/解析 | 文件编码无法识别 | 仅接受 UTF-8 可解码非空文本 | 400 | 模块 1 |
| 2004 | 2xxx 资料/解析 | 资料不存在 | 详情/重新上传的 `material_id` 不存在 | 404 | 模块 1 |
| 3001 | 3xxx 知识单元 | 知识单元不存在 | 详情/发布/下架/索引任务 | 404 | 模块 2 |
| 3002 | 3xxx 知识单元 | 当前状态不允许发布 | `publish_status` 非 `待发布`（已发布/已下架） | 409 | 模块 2 |
| 3003 | 3xxx 知识单元 | 当前状态不允许下架 | `publish_status` 非 `已发布`（待发布/已下架） | 409 | 模块 2 |
| 3004 | 3xxx 知识单元 | 索引任务进行中 | 该单元存在 `待执行`/`执行中` 的 `job_type=index` 任务，拒绝重复投递 | 409 | 模块 2 |
| 4001 | 4xxx 问答 | 参数校验失败 | 问答请求体校验失败（JSON 解析失败、`question` 缺失/空白/超长/类型错误） | 400 | 模块 4 |
| 4002 | 4xxx 问答 | 请求过于频繁 | 限流（默认 5 次/分钟/IP） | 429 | 模块 4 |
| 4005 | 4xxx 问答 | 问答链路内部错误 | 未预期异常兜底 | SSE `error` 事件（HTTP 200 流内） | 模块 4/7 |
| 5001 | 5xxx 存储/模型依赖 | 文件存储（MinIO）写入失败 | 上传/重新上传写 MinIO 失败 | 500 | 模块 1（`object_store` 抛） |
| 5002 | 5xxx 存储/模型依赖 | 业务库读写失败 | SQLite 读写失败（含业务库读取失败） | 500 | 模块 1/2/3（`biz_repo` 抛） |
| 5003 | 5xxx 存储/模型依赖 | 任务投递失败 | 写 `ImportJob` 失败（模块 2 已约定；模块 1 默认同样映射，待模块 1 评审回写） | 500 | 模块 1/2/6（`import_pipeline` 抛） |
| 5004 | 5xxx 存储/模型依赖 | 模型/生成失败 | 模型网关超时重试后仍失败、生成异常（**本模块正式登记**） | SSE `error` 事件（流内） | 模块 4/5/7 |
| 5005 | 5xxx 存储/模型依赖 | 依赖服务不可用/超时 | 嵌入/向量库/文档库等依赖不可用或超时（**本模块正式登记**） | SSE `error` 事件（流内） | 模块 4/5/7 |

- **说明**：
  - `5004`/`5005` 在模块 4/5/7 SPEC 中已按 `5xxx` 归域并标注“需在模块 8 统一错误码表登记”，本表正式登记；**不新增未列过的错误码**。
  - HTTP 状态口径：模块 1/2 仅明确 404 为 2004/3001；其余按上表默认（业务状态冲突 3002/3003/3004 → 409，文件/参数校验 → 400，存储/模型 → 500，限流 → 429）；如有不同以模块 Spec 为准并在评审时回写（标待确认：3002～3004 的 409 为默认口径）。
  - 问答域（`/api/qa/ask`）流前错误返回 JSON（HTTP 400/429），流内错误走 SSE `error` 事件（HTTP 200）；本模块不改变该口径。
  - 本模块不建议新增错误码；如需新增，先在错误码表登记再实现。
  - **管理端登录扩展（后续扩展）**：未登录/会话失效统一返回 `{code: 401, message, data: null}` + HTTP 401；`401` 为 HTTP 状态同值码，**不写入本表 `ERROR_TABLE`**（保持 `ERROR_TABLE` 既有键集合不变）。登录参数校验沿用 `1001`。

### 4.3 `main.py` 角色与启动方式

| 角色 | 命令 | 行为 |
| ---- | ---- | ---- |
| `api` | `python -m rag.main api` | 加载配置与日志 → 初始化 SQLite 表与五类分类预置（幂等） → uvicorn 启动 `rag.api.app:app`（默认 `host=127.0.0.1`，仅本机可访问；部署 VM 时按 `server.host` 配置改内网地址，待确认；`port` 默认 8000，可配置） |
| `worker` | `python -m rag.main worker` | 加载配置与日志 → 调用模块 6 `import_pipeline.run_worker_loop()`（**不重复实现任务逻辑**）；worker 不初始化路由/静态托管 |
| `model` | `python -m rag.main model` | 可选模型服务进程；默认不实现（T13），打印提示并退出或按配置直接使用外部 API |
| 无参数/未知角色 | — | 打印用法（`api | worker | model`）并退出非 0 |

- **参数解析**：`argparse`（或环境变量 `RAG_ROLE` 覆盖）；支持的配置覆盖：`--config`、`--host`、`--port`（可选，待确认）。
- **分进程（总纲 3.5）**：`api` 与 `worker` 为两个独立进程，不共享内存缓存；任务通过 SQLite `import_job` 传递；两者均不调用对方函数（`api` 只调用 `import_pipeline` 的三个投递入口；`worker` 只调用 `run_worker_loop()`）。
- **启动初始化**：`app.py` 启动生命周期（lifespan/startup）中建表（`CREATE TABLE IF NOT EXISTS`）与五类分类预置（`INSERT OR IGNORE`，幂等）；worker 启动时按模块 6 T5 处理孤儿任务（`started_at` 超过 `worker.orphan_timeout_sec` 的 `执行中` 任务置 `失败`）。
- **配置校验**：缺必填项（如 `sqlite.path`、`llm.api_key` 在启用生成时）启动报明确错误并退出，**不打印密钥**。

### 4.4 配置项总表（模块 1～9 全部收齐并定名；名称以本表为准；末尾 `eval.*` 5 项为模块 9 评测配置）

| 配置项 | 默认值 | 说明 | 使用的模块 | 来源 SPEC |
| ------ | ------ | ---- | ---------- | --------- |
| `sqlite.path` | `data/app.db` | SQLite 业务库文件路径 | 8/全部 | 总纲 3.7 |
| `mongodb.uri` | `mongodb://192.168.10.150:27017` | MongoDB 连接串（环境变量 `MONGODB_URI` 覆盖） | 4/7/8 | 总纲 3.6/3.8 |
| `mongodb.db` | `travel_kb` | MongoDB 数据库名 | 7/8 | 总纲 3.8 |
| `mongodb.collection_traces` | `traces` | Trace 集合名（T8） | 7/8 | T8 |
| `mongodb.collection_qa_records` | `qa_records` | QaRecord 集合名（T8） | 7/8 | T8 |
| `milvus.uri` | `http://192.168.10.150:19530` | Milvus 地址 | 6/7/8 | 总纲 3.6 |
| `milvus.collection` | `travel_kb_chunks` | Milvus 集合名（T9） | 6/7/8 | 模块 6 §4.4；T9 |
| `milvus.dense_dim` | `1024` | 稠密向量维度（BGE-M3，T9 待确认） | 6/8 | T9 |
| `minio.endpoint` | `192.168.10.150:9000` | MinIO 地址 | 1/6/8 | 总纲 3.6 |
| `minio.bucket` | `travel-kb` | MinIO 桶名 | 1/6/8 | 总纲 7.5 |
| `minio.access_key` / `minio.secret_key` | 无（必填，从 env/.env 读） | MinIO 密钥（不入库不提交） | 8 | 总纲 8.4 |
| `material.allow_pdf` | `false` | PDF 解析开关（C6；模块 1 T2） | 1/6 | 模块 1 T2、模块 6 T2 |
| `material.max_file_size_mb` | `10` | 上传文件大小上限（MB；模块 1 T3） | 1 | 模块 1 T3 |
| `chunk.target_tokens` | `300~600`（区间可配，如 `min=300,max=600`） | 分块目标 token 区间（D5；模块 6 T1） | 6 | 模块 6 §4.4 |
| `chunk.overlap_ratio` | `0.10~0.15`（默认取 0.12） | 分块重叠比例（D5；模块 6 T1） | 6 | 模块 6 §4.4 |
| `embedding.provider` | `local` | 嵌入运行方式：`local`（BGE-M3 本地 CPU）/ `api` | 6/8 | 模块 6 T4、D16 |
| `embedding.model_name` | `BAAI/bge-m3` | 嵌入模型名（写入 `VectorRecord.model_name`） | 6/8 | 模块 6 T4、D16 |
| `embedding.model_version` | `1.0`（配置值） | 嵌入模型版本（写入 `VectorRecord.model_version`） | 6/8 | 模块 6 T4 |
| `embedding.batch_size` | `16` | 嵌入批大小（T14） | 6/8 | 模块 6 §4.4；T14 |
| `embedding.max_concurrency` | `2` | 嵌入并发上限（T14） | 6/8 | 模块 6 §4.4；T14 |
| `rerank.enabled` | `false` | 重排开关（P1；模块 7 T2） | 7 | 模块 7 §4.4 |
| `rerank.model_name` | `BAAI/bge-reranker-base` | 重排模型名（P1） | 7/8 | 总纲 3.7 |
| `llm.provider` | `openai_compatible`（不写死供应商） | 大模型供应商类型（C3/D16） | 4/7/8 | 模块 4 T3、模块 7 T4 |
| `llm.model` | 无（`.env` 配置） | 模型名（C3） | 4/7/8 | 模块 4 T3、模块 7 T4 |
| `llm.api_base` / `llm.api_key` | 无（`.env` 配置） | OpenAI 兼容接口地址与密钥（密钥只从 env/.env 读） | 8 | 总纲 C3、8.4 |
| `llm.timeout` | `60`（秒） | 生成调用超时（模块 7 T9） | 7/8 | 模块 7 §4.4 |
| `llm.max_retries` | `2` | 模型网关指数退避重试次数（总纲 8.2） | 7/8 | 模块 7 §4.4 |
| `llm.max_concurrency` | `5` | 生成调用并发上限 | 7/8 | 模块 8 新增默认值 |
| `rerank.timeout` | `10` | 重排调用超时（秒） | 7/8 | 模块 8 新增默认值 |
| `rewrite.enabled` | `false` | 改写开关（P1；模块 7 T1） | 7 | 模块 7 §4.4 |
| `retrieval.k_per_lane` | `20` | 每路召回数（D12） | 7 | 模块 7 §4.4 |
| `retrieval.top_n` | `5` | 重排后保留数（D12） | 7 | 模块 7 §4.4 |
| `retrieval.token_budget` | `4000` | 上下文预算（D12） | 7 | 模块 7 §4.4 |
| `retrieval.rrf_k` | `60` | RRF 常数（D12） | 7 | 模块 7 §4.4 |
| `abstain.threshold` | `0.25` | 拒答阈值（D8；作用于召回相似度分/重排分，不对 RRF 融合分比较） | 7 | 模块 5 T1、模块 7 T3 |
| `abstain.score_source` | `dense_max` | 阈值作用分数来源（`dense_max` / `rerank`） | 7 | 模块 7 T3 |
| `qa.question_max_length` | `1000` | 问题长度上限（字） | 3/4 | 模块 3 T5、模块 4 T10 |
| `qa.rate_limit_per_minute` | `5` | 问答接口限流（次/分钟/IP） | 4/8 | 模块 4 §4.2、总纲 8.2 |
| `query.timeout_ms` | `8000` | 端到端超时预算（D13；T7） | 7/8 | 模块 7 T9 |
| `query.first_token_timeout_ms` | `3000` | 流式首包超时预算（D13；T7） | 7/8 | 模块 7 T9 |
| `cache.enabled` | `true` | 缓存开关（模块 7 T7） | 7/8 | 模块 7 §4.4 |
| `cache.capacity` | `512` | 缓存 LRU 容量（总纲 8.1） | 7/8 | 模块 7 §4.4 |
| `worker.poll_interval_sec` | `2` | Worker 轮询间隔（秒；模块 6 T5） | 6/8 | 模块 6 §4.4 |
| `worker.concurrency` | `1` | Worker 并发任务数（模块 6 T5） | 6/8 | 模块 6 §4.4 |
| `worker.orphan_timeout_sec` | `300` | 孤儿任务判定阈值（秒；模块 6 T5） | 6/8 | 模块 6 T5 |
| `server.host` / `server.port` | `127.0.0.1` / `8000` | API 进程监听地址与端口（默认仅本机可访问；部署 VM 时按配置改内网地址，待确认） | 8 | 总纲 3.6 |
| `logging.path` | `data/logs/app.log` | 日志文件路径（按天滚动） | 8 | 总纲 7.6 |
| `logging.level` | `INFO` | 日志级别 | 8 | 总纲 7.6 |
| `logging.keep_days` | `7` | 日志保留天数（按天滚动历史保留） | 8 | 总纲 7.6 |
| `eval.judge_model` | 同 `llm.model` | 评测 LLM-as-judge 判分模型（可单独指定；T4） | 9 | 模块 9 T10 |
| `eval.top_k_list` | `[5, 20]` | 评测检索层指标 k 列表（对应 `top_n=5` / `k_per_lane=20`） | 9 | 模块 9 T10 |
| `eval.judge_temperature` | `0` | 评测判分温度（`0` 保证判分稳定） | 9 | 模块 9 T10 |
| `eval.concurrency` | `1` | 评测并发题数（默认顺序执行） | 9 | 模块 9 T10 |
| `eval.sample_ratio` | `1.0` | 评测抽样比例（`1.0` = 全量） | 9 | 模块 9 T10 |
| `auth.cookie_name` | `tk_session` | 管理端会话 Cookie 名（HttpOnly + SameSite=Lax） | 10（管理端登录扩展） | 10_管理端登录与数据隔离 SPEC §0.5 |
| `auth.session_ttl_seconds` | `604800` | 管理端会话有效期（秒，默认 7 天） | 10（管理端登录扩展） | 10_管理端登录与数据隔离 SPEC §0.5 |
| `auth.cookie_secure` | `false` | 管理端 Cookie 是否仅 HTTPS | 10（管理端登录扩展） | 10_管理端登录与数据隔离 SPEC §0.5 |

- **说明**：配置项名称以本表为准（其他 Spec 评审后回写）；未在本表但其他 Spec 出现的临时名按本表归一（如 `embedding.provider=local` 对应“BGE-M3 本地 CPU 默认”）。`config/config.example.yaml` 提供全部非密钥项示例；密钥项只出现在 `.env.example`（占位符，不含真实密钥，入提交目录）与本地 `.env`（不入库）。

## 5. 业务规则

### 5.1 SQLite 业务表（`data/app.db`）

> 字段以数据实体 5.1～5.7 为准；表名与字段名使用 snake_case 英文原名；时间为 ISO 8601 字符串（`+08:00`）；布尔用 0/1。

**KnowledgeCategory（知识分类，预置五类）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| category_id | TEXT | PK | 如 `cat_transport` |
| code | TEXT | NOT NULL, UNIQUE | `transport`/`attraction`/`route`/`food`/`hotel` |
| name | TEXT | NOT NULL | 交通/景点/线路/美食/酒店 |
| description | TEXT | | 分类说明（模块 3 T2 默认文案） |
| sort_order | INTEGER | | 1..5 |

- **预置数据**（`app.py` 启动时 `INSERT OR IGNORE`，幂等；模块 3 T1/T2 默认）：
  1. `cat_transport` / `transport` / 交通 / “交通方式、线路与换乘说明” / 1
  2. `cat_attraction` / `attraction` / 景点 / “景点介绍、开放时间与游玩看点” / 2
  3. `cat_route` / `route` / 线路 / “多日游线路与行程安排” / 3
  4. `cat_food` / `food` / 美食 / “特色美食与推荐说明” / 4
  5. `cat_hotel` / `hotel` / 酒店 / “住宿区域与酒店选择说明” / 5
- 分类固定五类、不设子分类、无启停；不做物理删除。

**TravelMaterial（旅游资料，按 `(material_id, version)` 版本行）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| material_id | TEXT | NOT NULL | 资料逻辑主键（如 `mat_0001`） |
| version | TEXT | NOT NULL | `v1`、`v2`…（与 `material_id` 组合唯一） |
| title | TEXT | NOT NULL | 资料名称 |
| category_code | TEXT | NOT NULL | 关联 `KnowledgeCategory.code` |
| description | TEXT | | 资料说明 |
| source | TEXT | NOT NULL | 资料来源（上传路径/来源标识） |
| file_name | TEXT | NOT NULL | 原始文件名 |
| file_format | TEXT | NOT NULL | `.md` / `.pdf` |
| file_size | INTEGER | | 字节数 |
| file_path | TEXT | | MinIO 对象键 |
| tenant | TEXT | NOT NULL DEFAULT `default` | D1 |
| acl | TEXT(JSON) | NOT NULL DEFAULT `["public"]` | D1 |
| parse_status | TEXT | NOT NULL | 待解析/解析中/解析完成/解析失败 |
| parse_error | TEXT | | 失败原因 |
| parse_progress | INTEGER | | 0~100 |
| parsed_at | TEXT | | 解析完成时间（ISO 8601） |
| created_by / created_at / updated_by / updated_at | TEXT | | 审计字段（`created_by/updated_by="system"`） |
| is_deleted | INTEGER | NOT NULL DEFAULT 0 | 仅预留（D10，不做物理删除） |

- 主键与版本约束：`PRIMARY KEY (material_id, version)`（与 T10 版本行口径一致）；`UNIQUE(material_id, version)` 由主键保证；索引：`INDEX(material_id)`、`INDEX(category_code)`、`INDEX(parse_status)`、`INDEX(updated_at)`。
- 版本行口径（模块 1 T5/T10 默认）：同一 `material_id` 多版本行、`version` 递增；旧版本保留不删。

**Section（章节）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| section_id | TEXT | PK | 如 `sec_0001` |
| doc_id | TEXT | NOT NULL | = `TravelMaterial.material_id` |
| title_path | TEXT(JSON) | NOT NULL | `array<string>` |
| page | INTEGER | | PDF 可选时页码 |
| text | TEXT | NOT NULL | 清洗后文本（原文另存） |
| seq_no | INTEGER | | 解析顺序 |
| source_material_version | TEXT | | 来源资料版本 |
| created_at | TEXT | NOT NULL | 解析生成时间 |

- 索引：`INDEX(doc_id, source_material_version)`、`INDEX(doc_id, seq_no)`。

**KnowledgeUnit（知识单元）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| unit_id | TEXT | PK | 如 `unit_0001` |
| title | TEXT | NOT NULL | 知识单元标题 |
| content | TEXT | NOT NULL | 知识内容（= `Chunk.text`） |
| category_code | TEXT | NOT NULL | 关联 `KnowledgeCategory.code` |
| source_material_id | TEXT | NOT NULL | 关联 `TravelMaterial.material_id` |
| source_section_id | TEXT | | 关联 `Section.section_id` |
| source_locator | TEXT(JSON) | | 标题路径 + 起止行号（PDF 含 `page`） |
| source_material_version | TEXT | | 来源资料版本 |
| publish_status | TEXT | NOT NULL | 待发布/已发布/已下架 |
| chunk_id | TEXT | UNIQUE（可空，SQLite 多 NULL 允许） | 发布时生成；待发布为空 |
| breadcrumb | TEXT | | 如“文档 › 章节 › 小节” |
| metadata | TEXT(JSON) | | 含 `unit_id`、`category_code` 等 |
| published_at | TEXT | | 发布时间（ISO 8601） |
| created_by / created_at / updated_by / updated_at | TEXT | | 审计字段 |
| is_deleted | INTEGER | NOT NULL DEFAULT 0 | 仅预留（D10） |

- 索引：`UNIQUE(chunk_id)`（可空唯一）、`INDEX(source_material_id, source_material_version)`、`INDEX(publish_status)`、`INDEX(category_code)`、`INDEX(updated_at)`。
- 不新增状态；已下架保留记录与 `chunk_id`/`published_at`。

**ImportJob（导入任务）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| job_id | TEXT | PK | 如 `job_0001` |
| job_type | TEXT | NOT NULL | `parse` / `index` |
| material_id | TEXT | NOT NULL | 关联 `TravelMaterial.material_id` |
| material_version | TEXT | NOT NULL | 与 `TravelMaterial.version` 对齐 |
| unit_id | TEXT | | 仅 `index` 任务非空；`parse` 任务为空 |
| status | TEXT | NOT NULL | 待执行/执行中/成功/失败 |
| progress | INTEGER | | 0~100 |
| error | TEXT | | 失败原因 |
| started_at | TEXT | | 开始时间 |
| finished_at | TEXT | | 完成时间 |
| elapsed_ms | INTEGER | | 耗时（毫秒） |
| retry_count | INTEGER | NOT NULL DEFAULT 0 | 新建任务为 0（历史累计口径待确认） |
| created_at | TEXT | NOT NULL | 创建时间 |
| updated_at | TEXT | | 更新时间 |

- 索引：`INDEX(status, created_at)`（Worker 轮询）、`INDEX(unit_id, job_type, status)`（模块 2 3004 判断）、`INDEX(material_id, material_version, job_type)`。

**MissedQuestion（未命中问题）**

| 字段 | 类型 | 约束 | 说明 |
| ---- | ---- | ---- | ---- |
| missed_id | TEXT | PK | 如 `missed_0001` |
| qa_record_id | TEXT | NOT NULL | 关联 `QaRecord.record_id` |
| question | TEXT | NOT NULL | 用户提问文本 |
| reason_type | TEXT | | 待确认枚举（资料不足/未找到相关资料/超出资料范围）；默认 `资料不足` |
| missing_info | TEXT | | 缺失信息说明（默认固定模板占位） |
| category_code | TEXT | | 关联 `KnowledgeCategory.code`，可空 |
| asked_at | TEXT | | 提问时间 |
| created_at | TEXT | NOT NULL | 创建时间 |

- 索引：`INDEX(qa_record_id)`、`INDEX(asked_at)`；不做管理页面与查询接口。

### 5.2 MongoDB 集合（`doc_store.py`）

| 集合（默认，T8） | 对象 | 字段 | 索引 |
| ---------------- | ---- | ---- | ---- |
| `traces` | Trace | `trace_id`、`query`、`events`（TraceEvent 数组：`step`/`input`/`output`/`elapsed_ms`/`error`）、`created_at` | `trace_id` 唯一索引 |
| `qa_records` | QaRecord | `record_id`、`question`、`query`（Query 快照）、`answer`（Answer：`text`/`citations`/`abstained`/`trace_id`）、`hit_material`、`citation_count`、`trace_id`、`asked_at`、`created_at` | `record_id` 唯一索引、`trace_id` 普通索引（`asked_at` 可选索引） |

- **`doc_store` 方法**：`save_trace(trace) -> None`、`save_qa_record(record) -> None`（失败抛异常，由调用方降级为 `persisted=false`、记日志，不阻塞回答，总纲 8.2）。
- **依赖注入**：`doc_store` 支持依赖注入（可注入内存/假实现），供模块 9 评测 `--persist=false` 收集 `Trace`/`QaRecord`/`MissedQuestion` 而不写正式库（模块 9 T7）。
- **保留期限与脱敏**：默认全量保留、不对外展示（T5/C9）；写库失败不改变回答结果。

### 5.3 Milvus 集合（`vector_store.py`）

- **集合名**：默认 `travel_kb_chunks`（`milvus.collection`，T9）。
- **字段（按总纲 6.2）**：

| 字段 | 类型 | 说明 |
| ---- | ---- | ---- |
| chunk_id | VARCHAR（主键） | 片段 ID（内容哈希 + 文档版本 + 单元标识） |
| doc_id | VARCHAR | 资料 ID（= `material_id`） |
| unit_id | VARCHAR | 知识单元 ID |
| category_code | VARCHAR | 分类编码 |
| version | VARCHAR | 资料版本（= `source_material_version`） |
| tenant | VARCHAR | 默认 `default` |
| acl | ARRAY<VARCHAR> | 默认 `["public"]` |
| published | BOOL | 已发布（仅 `true` 行存在） |
| model_name | VARCHAR | 嵌入模型名 |
| model_version | VARCHAR | 嵌入模型版本 |
| dense | FLOAT_VECTOR | 稠密向量（维度 `milvus.dense_dim`，默认 1024，T9 待确认） |
| sparse | SPARSE_FLOAT_VECTOR | 稀疏向量（BGE-M3 sparse） |

- **索引（默认，T4/T9 待确认）**：`dense` → `HNSW`（metric `COSINE`）；`sparse` → `SPARSE_INVERTED_INDEX`（metric `IP`）；过滤字段自动/显式建立标量索引（Milvus 版本决定）。
- **过滤表达式口径**（查询链下推，模块 7）：`published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")`；分类过滤追加 `category_code == "<code>"`（如启用）。
- **`vector_store` 方法**：
  - `upsert(records_with_meta) -> None`（IndexWriter 调用；按 `chunk_id` 覆盖写入，幂等）；
  - `delete_by_chunk_id(chunk_id) -> None`（下架清理/重传旧版本；不存在视为成功）；
  - `search_dense(query_vector, k, filters) -> list[row]`、`search_sparse(query_sparse, k, filters) -> list[row]`（过滤下推）；**只返回 Milvus 行字段 + `score`：`chunk_id`、`doc_id`、`unit_id`、`category_code`、`version`、`tenant`、`acl`、`published`、`model_name`、`model_version`、`score`**；**`Chunk.text/breadcrumb/metadata` 不在 Milvus 行中，由模块 7 Retriever 经 `biz_repo.get_units_by_chunk_ids(chunk_ids)` 批量只读回查 `KnowledgeUnit` 组装（`text=content`、`breadcrumb`、`metadata`、`doc_id=source_material_id`），再构造 `ScoredChunk`**；
  - 集合创建：启动或首次使用时检查并创建集合/索引（幂等，待确认）。
- **换模型重建**：模型版本变更需重建集合或新建集合切换（总纲 6.2）；`model_name`/`model_version` 入索引，禁止混用不同版本向量；本期默认不做自动重建（手工/脚本，P3）。

### 5.4 MinIO（`object_store.py`）

- **桶**：默认 `travel-kb`（`minio.bucket`）；不存在时启动创建（幂等）。
- **对象键**：`materials/{category_code}/{material_id}/{version}/{filename}`（总纲 7.5）；重新上传写入新版本路径，旧路径保留。
- **方法**：`put(key, data/stream) -> None`、`get(key) -> bytes/stream`、`exists(key) -> bool`；禁止路径遍历（文件名消毒，不接受 `..`）；上传校验（格式/大小/编码）由模块 1 负责，`object_store` 只做存取；写入失败抛异常由模块 1 映射 `5001`。

### 5.5 biz_repo 与缓存、限流（SQLite 仓储 / 内存）

**biz_repo（SQLite 仓储方法，供模块 1～7 调用；SQL 只在本文件）**

- 按实体分组方法（命名以本 Spec 为准，调用方按此使用）：
  - KnowledgeCategory：`list_categories()`、`get_category(code)`；
  - TravelMaterial：`create_material(row)`、`get_material(material_id, version=None)`、`list_materials(filters, page, page_size)`、`update_material(material_id, version, fields)`、`next_version(material_id)`；
  - Section：`create_sections(sections)`、`list_sections(doc_id, version)`、`get_section(section_id)`；
  - KnowledgeUnit：`create_units(units)`、`get_unit(unit_id)`、`get_unit_by_chunk_id(chunk_id)`、`get_units_by_chunk_ids(chunk_ids)`（批量只读回查，供模块 7 Retriever 组装 Chunk 的 `text/breadcrumb/metadata/doc_id`）、`list_units(filters, page, page_size)`、`update_unit(unit_id, fields)`、`count_units_by_material(material_id, version)`、`list_units_by_material(material_id, version, limit)`；
  - ImportJob：`create_job(job)`、`get_job(job_id)`、`latest_job(material_id, version, job_type)`、`latest_index_job(unit_id)`、`has_active_index_job(unit_id)`、`poll_next_job()`（取 `待执行` 最早已 `created_at` 任务并原子置 `执行中`/`started_at`）、`update_job(job_id, fields)`、`fail_orphan_jobs(timeout_sec)`；
  - MissedQuestion：`create_missed_question(row)`、`list_missed_questions(filters)`（仅内部/评测使用，不做管理页面与 HTTP 接口）。
- **事务边界**：建资料 + 投递任务（模块 1：写 `TravelMaterial` 在 `biz_repo`，投递 `ImportJob` 经模块 6 `submit_parse_job`，投递失败不回滚资料记录，由 API 提示可重试——默认口径，待确认）；Worker 取任务原子性由 `poll_next_job()` 在单连接事务内完成（`UPDATE ... WHERE status='待执行'`）；`chunk_id` 唯一约束保证幂等。
- **不做物理删除**（D10）；`is_deleted` 仅预留；查询默认过滤 `is_deleted=0`（如有）。
- **依赖注入**：`biz_repo` 支持依赖注入（可注入内存/假实现），供模块 9 评测 `--persist=false` 收集 `Trace`/`QaRecord`/`MissedQuestion` 而不写正式库（模块 9 T7）。

**cache（`cache.py`，进程内 LRU，总纲 8.1）**

- **容量**：`cache.capacity=512`，可配置；LRU 淘汰；`cache.enabled` 可配置（默认开启）。
- **三类缓存与键**：
  - 查询结果缓存：键 `tenant|acl|资料版本快照|model_version|问题文本（规范化）`；值为 SSE 回放所需快照（`meta` 字段、`delta` 文本、`citation` 明细、`answer`/`abstained`/`message`/`hit_material`）；
  - 查询嵌入缓存：键 `问题文本（规范化）|model_version` → 查询向量；
  - 块嵌入缓存：键 `chunk_id|model_version`（或内容哈希 + 模型版本）→ 向量。
- **方法**：`get(key)`、`set(key, value)`、`invalidate(prefix/tag)`、`clear()`；失效时机：资料发布、知识单元发布/下架、资料重新上传、模型版本变更（模块 6 Worker 调用 + 模块 7 按版本快照校验；跨进程见模块 6 T10）。
- **降级**：缓存不可用/未命中 → 直查业务链（不报错）。
- **限流计数**（同文件或独立方法）：`hit_rate_limit(key, limit, window_sec=60)` → bool；键为 `rate:{client_ip}:{endpoint}`；默认固定 1 分钟窗口计数（T11），`qa.rate_limit_per_minute=5`；进程内字典（无 Redis）；超限由 `routes_qa` 返回 `4002`（HTTP 429）。

### 5.6 模型网关（`llm_gateway.py` / `embedding_gateway.py` / `rerank_gateway.py`）

| 网关 | 职责 | 接口（示意） | 超时/重试/并发 | 异常出口 |
| ---- | ---- | ------------ | -------------- | -------- |
| `llm_gateway` | OpenAI 兼容云端 API 调用（`llm.provider`/`llm.model`）；支持流式迭代与回调（`stream_chat(messages, on_delta) -> str` 等） | `chat(messages) -> str`、`stream_chat(messages, on_delta) -> str` | 超时 `llm.timeout`（默认 60s）；指数退避重试 `llm.max_retries=2`；并发上限（配置，默认 5）；不把 SDK 类型暴露给上层 | 抛 `GatewayError(5004/5005, message)`，由编排层映射为 `5004`（模型/生成失败） |
| `embedding_gateway` | BGE-M3 嵌入：`embedding.provider=local`（本地 CPU，默认）或 `api`；输出稠密 + 稀疏 + `model_name`/`model_version` | `embed_documents(texts) -> list[{dense, sparse, model_name, model_version}]`、`embed_query(text) -> {dense, sparse?}` | 批量 `embedding.batch_size=16`、并发 `embedding.max_concurrency=2`（T14）；超时与重试（默认 2 次指数退避） | 抛 `GatewayError(5005)`，由模块 6/7 映射 |
| `rerank_gateway` | `bge-reranker-base` 交叉编码器（P1，默认禁用）；失败由调用方降级融合序 | `rerank(query, texts, top_n) -> list[score]` | 超时 `rerank.timeout`（默认 10s）；**rerank 属 P1，默认失败不重试直接降级（待确认；如需按总纲 8.2 同口径 2 次指数退避再降级，则由编排层在 `rerank` 步骤处理）** | 抛异常由模块 7 捕获降级 |

- **通用**：网关只封装外部调用，不写业务规则（拒答/重试降级策略由编排层决定）；密钥只从配置/env 读取；异常消息用中文可读描述、不包含密钥与完整请求体。

### 5.7 配置与日志

**`config.py` 与 `config/`**

- 文件：`config/config.yaml`（非密钥配置项）+ `.env`（密钥与覆盖项）+ `config/config.example.yaml` / `.env.example`（示例模板，入提交目录，不含真实密钥）；`.env`、`data/` 不入库（`.gitignore`）。
- 优先级：环境变量 > `.env` > `config/config.yaml` > 默认值；`config.py` 提供 `get(key, default)` / `settings` 只读访问；启动时校验必填项（`sqlite.path`、`llm.api_key` 在启用生成时、`minio.access_key/secret_key`、`mongodb.uri`、`milvus.uri`），缺必填项给出明确启动错误并退出（不打印密钥）。
- 密钥项（`llm.api_key`、`minio.access_key`、`minio.secret_key`、`mongodb.uri` 中的口令）只能从环境变量/`.env` 读取，不写入 `config.yaml`、不入库、不进日志。

**`logging.py`**

- 文件：`data/logs/app.log`（`logging.path`），按天滚动（`TimedRotatingFileHandler`，保留天数默认 7，可配置）。
- 格式：`时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容`（缺失标识用 `-`）；级别 INFO/WARN/ERROR。
- 内容规则（总纲 7.6）：INFO 记录请求、任务、状态变更；WARN/ERROR 记录校验失败、解析失败、组件降级、外部依赖错误；**绝不打印密钥、完整提示词、证据原文**（只记 `trace_id` 与摘要/截断文本）；问答过程以 `Trace` 落 MongoDB，日志只记 `trace_id`。

### 5.8 安全与边界

- 密钥只从 env/.env；默认 `server.host=127.0.0.1` 仅本机可访问，部署 VM 时按 `server.host` 配置改内网地址（待确认）；输入校验由各路由 Pydantic 负责；禁止路径遍历（`object_store`）。
- 外部 SDK 类型只在 `infra/` 内出现；契约层不含行为；`infra` 不写业务规则（拒答/重试降级策略由编排层决定）。
- 不引入 LangChain/LangGraph/LlamaIndex；不使用图数据库/Redis；不新增状态枚举与错误码。
- 不改其他模块 Spec/PRD/总纲/数据实体/原型；不写模块 9。

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 契约 | `rag/contracts/models.py` | 12 个契约对象 dataclass（Document、Section、Chunk、VectorRecord、Query、SubQuery、ScoredChunk、RoutePlan、ContextBlock、Answer、TraceEvent、Trace）；只放数据；枚举常量；中文注释 |
| 契约 | `rag/contracts/protocols.py` | 13 个组件 Protocol（Parser/Cleaner/Chunker/Embedder/IndexWriter/Rewriter/Router/Retriever/Fuser/Reranker/ContextBuilder/Generator/Evaluator）；签名与模块 6/7 SPEC 对齐 |
| 基础设施 | `rag/infra/llm_gateway.py` | OpenAI 兼容模型网关（流式迭代/回调、超时 `llm.timeout`、指数退避重试 `llm.max_retries=2`、并发上限、错误抛出口径） |
| 基础设施 | `rag/infra/embedding_gateway.py` | BGE-M3 嵌入（本地 CPU 默认 / API 备用；dense+sparse；`model_name`/`model_version`；批量与并发上限） |
| 基础设施 | `rag/infra/rerank_gateway.py` | `bge-reranker-base` 重排网关（P1；超时；失败由调用方降级） |
| 基础设施 | `rag/infra/vector_store.py` | Milvus 集合 schema/索引创建、`upsert`、`delete_by_chunk_id`、`search_dense`、`search_sparse`（过滤下推）；Milvus 客户端类型只在本文件出现 |
| 基础设施 | `rag/infra/object_store.py` | MinIO 桶/对象键 `materials/{category_code}/{material_id}/{version}/{filename}`；`put`/`get`/`exists`；路径遍历防护 |
| 基础设施 | `rag/infra/doc_store.py` | MongoDB `traces`/`qa_records` 的 `save_trace`/`save_qa_record`；索引；失败抛异常；支持依赖注入（可注入内存/假实现，供模块 9 评测 `--persist=false` 收集） |
| 基础设施 | `rag/infra/biz_repo.py` | SQLite 6 张表仓储方法（§5.5 方法清单）；事务与取任务原子性；SQL 只在本文件；支持依赖注入（可注入内存/假实现，供模块 9 评测 `--persist=false` 收集） |
| 基础设施 | `rag/infra/cache.py` | 进程内 LRU 缓存（三类缓存与键口径、失效、降级）+ 限流计数（IP + 接口，默认 5 次/分钟，固定窗口） |
| 基础设施 | `rag/infra/config.py` | 配置加载（环境变量 > `.env` > `config/config.yaml` > 默认值）、配置项总表（§4.4）、启动校验（不打印密钥） |
| 基础设施 | `rag/infra/logging.py` | 日志初始化（`data/logs/app.log` 按天滚动、统一格式、不打印密钥/完整提示词） |
| 应用组装 | `rag/api/app.py` | FastAPI 应用创建、挂载 `routes_material`/`routes_unit`/`routes_meta`/`routes_qa`（各模块只提供 router，本模块挂载不改其逻辑）、静态托管（`/` → `index.html`、`/qa.html`、`/admin.html`、`rag/static`）、统一响应/异常处理、启动生命周期（建表 + 五类分类预置，幂等）；含可选 `GET /api/health`（T12 默认提供） |
| 入口 | `rag/main.py` | `python -m rag.main api`（uvicorn 启动 `app`）、`worker`（调用模块 6 `run_worker_loop()`）、`model`（默认不实现，T13）；参数解析、配置加载、日志初始化 |
| 配置模板 | `config/config.example.yaml`、`.env.example` | 配置示例模板（不含真实密钥，入提交目录）；`.env`/`data/` 在 `.gitignore` |
| 测试 | `tests/test_contracts.py` | 12 个契约对象字段齐全/JSON 化往返/无方法/枚举取值；13 个 Protocol 签名自检（含 `Generator.generate(query, blocks, on_delta)`) |
| 测试 | `tests/test_infra.py` | config 加载优先级与校验（不打印密钥）；logging 格式与不打印密钥；cache LRU/键/失效/限流计数；biz_repo 各方法（内存 SQLite 或临时文件）；object_store 路径遍历防护；doc_store/vector_store/网关 用假实现/桩验证调用与错误抛出口径 |
| 测试 | `tests/test_app.py` | app 创建、路由挂载齐全、静态 `/` → `index.html`、统一响应 `{code,message,data}` 与异常处理（1001/3001/2004/5002/5001 等）、五类分类预置幂等、`main.py` 角色分派（api/worker 调用桩） |
| 文档 | `5_各个模块的文档/8_契约与基础设施/旅游知识库-契约与基础设施-SPEC.md` | 本 Spec |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/orchestration/registry.py` | 模块 7 | 组件注册表（拆分清单原列模块 8，按模块 7 SPEC 已定口径归模块 7，本模块只引用不改） |
| `rag/orchestration/tracer.py`、`query_pipeline.py` | 模块 7 | Trace 记录与查询链编排；调用 `doc_store`/`biz_repo`/`cache`/网关 |
| `rag/orchestration/import_pipeline.py`、`rag/components/{parser,cleaner,chunker,embedder,index_writer}.py` | 模块 6 | 离线导入链；本模块提供 `infra` 与 `contracts`；`run_worker_loop()` 由 `main.py` worker 角色调用 |
| `rag/components/{rewriter,router,retriever,fuser,reranker,context_builder,generator}.py` | 模块 7 | 在线查询组件 |
| `rag/api/routes_material.py` | 模块 1 | 资料接口；只提供 `router`，由 `app.py` 挂载 |
| `rag/api/routes_unit.py` | 模块 2 | 知识单元接口 |
| `rag/api/routes_meta.py` | 模块 3 | 元信息接口（`GET /api/meta/categories`） |
| `rag/api/routes_qa.py` | 模块 4 | 问答 SSE 接口 |
| `rag/static/index.html`、`qa.html`、`admin.html` | 模块 3/4/1/2 | 静态页面；本模块只托管不改内容 |
| `resources/prompts/*` | 模块 7 | 提示词模板 |
| `rag/components/evaluator.py`、`eval/*` | 模块 9 | 评测（P1 可延后） |
| `1_PRD/*.md`、`3_概要设计/*.md`、`2_原型图/*`、其他模块 Spec | 文档/原型 | 本模块不改；其他 Spec 中“待模块 8 统一登记”的配置项名与错误码以本 Spec 为准，评审后回写 |

### 6.3 与拆分清单 v1.1 的口径差异说明

- 拆分清单模块 8 原列“配置项与注册表”：**`registry.py` 归模块 7**（模块 7 v1.1 owner），本模块只提供配置（`config.py` + `config/`），只引用不改 `registry.py`。
- `rag/api/app.py` 与 `rag/main.py` 按模块 3/4/6 SPEC 已定口径归本模块（`app.py` 由模块 8 挂载各路由，模块 1～4 只提供 router；`main.py` worker 角色调用模块 6 `run_worker_loop()`）。
- `rag/contracts/*`、`rag/infra/*` 归本模块；模块 6/7 的组件实现与编排只引用。
- 模块 1～7 SPEC 中“待模块 8 统一登记”的配置项名与错误码，以本 Spec §4.2/§4.4 为准（其他 Spec 评审后回写具体条目）。
- `rag/api/routes_meta.py` 归模块 3（其 SPEC 已定 owner），`app.py` 仅挂载。

## 7. 验收标准

### 7.1 契约对象与 Protocol 验收

- [ ] `rag/contracts/models.py` 含 12 个契约对象：Document、Section、Chunk、VectorRecord、Query、SubQuery、ScoredChunk、RoutePlan、ContextBlock、Answer、TraceEvent、Trace；字段与数据实体 6.1～6.12 一致（Document 与 TravelMaterial 合一、`doc_id` = `material_id`）。
- [ ] 契约对象为 dataclass、只放数据无方法（不提供 `to_dict`/`from_dict`，`Trace.add` 不在 `models.py`）；需要序列化时在外部用标准库 `dataclasses.asdict`；`contracts/` 不 import 组件 / `api/` / `orchestration/` / `infra/`。
- [ ] `rag/contracts/protocols.py` 含 13 个 Protocol：Parser/Cleaner/Chunker/Embedder/IndexWriter/Rewriter/Router/Retriever/Fuser/Reranker/ContextBuilder/Generator/Evaluator；签名与模块 6/7 SPEC 一致（含 `Generator.generate(query, blocks, on_delta)`、`answer_directly(q)`）。
- [ ] 枚举取值与数据实体 7 / 总纲 6.4 一致，未新增枚举（`RoutePlan.strategy`、`ScoredChunk.source`、`SubQuery.origin`、`ImportJob.job_type`、三套状态枚举）。

### 7.2 基础设施验收（存储与网关）

- [ ] SQLite：`app.py` 启动建 6 张表（KnowledgeCategory、TravelMaterial、Section、KnowledgeUnit、ImportJob、MissedQuestion）与索引/唯一约束（`chunk_id` 唯一、`(material_id, version)` 唯一、`ImportJob(status, created_at)` 索引等）；五类分类预置幂等（重复启动不重复插入）；业务实体不做物理删除。
- [ ] MongoDB：`doc_store` 提供 `save_trace`/`save_qa_record`；集合名默认 `traces`/`qa_records`（T8）；失败抛异常由调用方降级 `persisted=false`。
- [ ] Milvus：`vector_store` 创建/校验集合 `travel_kb_chunks`（T9）、schema 字段与总纲 6.2 一致（含 `published`/`tenant`/`acl`/`model_name`/`model_version`/`dense`/`sparse`）；过滤表达式 `published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")`；提供 `upsert`/`delete_by_chunk_id`/`search_dense`/`search_sparse`；**`search_*` 只返回 Milvus 行字段 + `score`（`chunk_id`/`doc_id`/`unit_id`/`category_code`/`version`/`tenant`/`acl`/`published`/`model_name`/`model_version`/`score`），不返回 `text`/`breadcrumb`/`metadata`**；按 `chunk_id` 删除幂等。
- [ ] `biz_repo.get_units_by_chunk_ids(chunk_ids)` 提供批量只读回查 KnowledgeUnit（供模块 7 Retriever 组装 Chunk 的 `text`/`breadcrumb`/`metadata`/`doc_id`）。
- [ ] MinIO：桶 `travel-kb`、对象键 `materials/{category_code}/{material_id}/{version}/{filename}`；`put`/`get`/`exists` 可用；路径遍历（`..`、绝对路径）被拒绝。
- [ ] `biz_repo` 提供 §5.5 所列仓储方法（含 `get_units_by_chunk_ids(chunk_ids)`）；SQL 只出现在 `biz_repo.py`；`poll_next_job()` 取任务在事务内原子置 `执行中`；`fail_orphan_jobs(timeout_sec)` 按 `worker.orphan_timeout_sec` 处理孤儿任务。
- [ ] `doc_store` 与 `biz_repo` 支持依赖注入（可注入内存/假实现），供模块 9 评测 `--persist=false` 收集 `Trace`/`QaRecord`/`MissedQuestion` 而不写正式库（模块 9 T7）。
- [ ] 三个网关：`llm_gateway` 支持流式迭代/回调、超时、指数退避重试默认 2 次、并发上限 `llm.max_concurrency=5`；`embedding_gateway` 输出 dense + sparse + `model_name`/`model_version`、批量与并发上限；`rerank_gateway` P1 默认禁用、超时 `rerank.timeout=10`；网关异常抛 `GatewayError` 由编排层映射 `5004`/`5005`；外部 SDK 类型只在 `infra/` 内出现。

### 7.3 应用组装、入口与公共能力验收

- [ ] `app.py` 创建 FastAPI 应用并挂载 `routes_material`、`routes_unit`、`routes_meta`、`routes_qa` 四个 router；`/` → `index.html`，`/qa.html`、`/admin.html` 可访问（静态托管 `rag/static`）。
- [ ] 统一响应 `{code, message, data}`（成功 `code=0`、`message="ok"`）；异常处理：非问答路由参数校验失败 → 全局 `1001` + HTTP 400，`/api/qa/ask` 路由内自行捕获校验错误 → `4001` + HTTP 400（不走全局 1001）；业务异常按错误码表返回对应 JSON + HTTP 状态（404/409/429/500）；全局 `Exception` 兜底只处理非 SSE 请求 → `5002` + HTTP 500 且不泄露堆栈/密钥，`/api/qa/ask` 流内未预期异常由 `routes_qa` 捕获转 `error` 事件 `4005`（HTTP 200，不走全局处理器）；未知路径 → HTTP 404 + `code=1001`、`message="接口不存在"`（不复用 5002）；SSE 接口不包统一响应（`StreamingResponse`），流前错误 JSON、流内错误 `error` 事件。
- [ ] `main.py`：`python -m rag.main api` 启动 uvicorn（默认 `server.host=127.0.0.1`、`server.port=8000`，配置 host/port）；`worker` 调用模块 6 `run_worker_loop()`（不重复实现任务逻辑）；`model` 默认不实现（T13）给出提示；未知角色打印用法并退出非 0；`api` 与 `worker` 分进程、不共享内存缓存。
- [ ] 配置：`config/config.yaml` + `.env` 覆盖，`config/config.example.yaml` / `.env.example` 为模板；优先级 环境变量 > `.env` > `config.yaml` > 默认值；缺必填项启动报明确错误且不打印密钥；§4.4 配置项总表全部可读取且默认值一致（含新增 `llm.max_concurrency=5`、`rerank.timeout=10`、`logging.keep_days=7`、`eval.judge_model`、`eval.top_k_list=[5, 20]`、`eval.judge_temperature=0`、`eval.concurrency=1`、`eval.sample_ratio=1.0` 5 个 eval 项）。
- [ ] 缓存：LRU 默认 512、可配置；三类缓存与键口径（查询结果 `tenant|acl|资料版本快照|model_version|问题文本（规范化）`、查询嵌入、块嵌入）；失效（发布/下架/重传/模型版本变更）；不可用降级直查。
- [ ] 限流计数：按 IP + 接口，默认 5 次/分钟，固定 1 分钟窗口（T11）；超限返回 `4002` + HTTP 429。
- [ ] 日志：`data/logs/app.log` 按天滚动、保留 `logging.keep_days=7` 天；格式 `时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容`；不打印密钥、完整提示词与证据原文。
- [ ] `/api/health`（T12 默认提供）返回 `{code:0, message:"ok", data:{status:"ok"}}`。
- [ ] 所有代码（含 `contracts/*`、`infra/*`、`app.py`、`main.py`、测试文件）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.4 错误码与边界验收

- [ ] 错误码总表（§4.2）覆盖模块 1～7 全部错误码：1001、1002、2001～2004、3001～3004、4001、4002、4005、5001～5005；`5004`/`5005` 正式登记；未新增未列过的错误码。
- [ ] 每个错误码的 HTTP 状态与归属模块明确；`3002`～`3004` 默认 409 标待确认；模块 1/2 明确项（2004/3001 → 404、4001 → 400、4002 → 429）保持一致。
- [ ] 不引入 LangChain/LangGraph/LlamaIndex；不使用图数据库/Redis；不改其他模块 Spec/PRD/总纲/数据实体/原型；不写模块 9。
- [ ] 密钥只从 env/.env 读，`.env` 与 `data/` 在 `.gitignore`；提交目录不含真实密钥。

### 7.5 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 C1 VM 规格与嵌入/重排运行方式、T2 C2 部署位置、T3 C3 模型供应商/模型名/额度、T4 C4 Milvus 版本/稀疏/BM25/索引类型：确认后回写配置默认值与模块 6/7 Spec。
- [ ] T5 C9 保留期限与脱敏、T6 C12 提交目录写法：确认后回写数据生命周期与交付物说明。
- [ ] T7 D13 性能默认值、T8 MongoDB 集合名与索引、T9 Milvus 集合名/索引/维度、T10 SQLite 版本行口径与审计/时间格式、T11 限流窗口与计数存储、T12 `/api/health`、T13 `main.py model` 角色、T14 `embedding.batch_size`/`max_concurrency`、T15 config 文件命名：确认后回写本 Spec 与相关 Spec。
