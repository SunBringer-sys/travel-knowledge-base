# 旅游知识库 · 离线导入链 SPEC

> 版本：v1.0（2026-12-21）
> 所属模块：模块 6（离线导入链 / Worker 侧，无页面）
> 依据：`1_PRD/旅游知识库PRD.md` 5.1.1/5.1.2/4.1/4.3/4.4/9.1/9.2 #8、`3_概要设计/数据实体设计.md` 5.2 TravelMaterial/5.3 Section/5.4 KnowledgeUnit/5.5 ImportJob/6.1～6.4/7/8 第 2、3、10 条/9.1 Q5、Q7、Q13、`3_概要设计/旅游知识库概要设计总纲.md` 3.5/3.6/4.2/4.3/4.4/5.2.1～5.2.5/5.5/6.1～6.4/7.2/7.3/7.5/7.6/8.1/8.2/10.1（D2/D5/D6/D10/D12/D15/D16）/10.2（C1/C4/C6/C7）、`5_各个模块的文档/1_资料管理/旅游知识库-资料管理-SPEC.md`、`5_各个模块的文档/2_知识单元管理/旅游知识库-知识单元管理-SPEC.md`、`5_各个模块的文档/0_模块Spec拆分清单.md`

## 0. 文档说明

### 0.1 模块目标（对应 PRD 5.1.1、5.1.2）

实现离线导入链的 Worker 侧（导入链六步做到 ⑤；⑥ 本体与图谱作为 P2 扩展“知识图谱支路”实现，默认关闭，见 `5_各个模块的文档/10_知识图谱支路/旅游知识库-知识图谱支路-SPEC.md`）：
1. **parse 任务**：读原文件（MinIO）→ Parser → Cleaner → Chunker → 写 `Section` 与 `待发布` 的 `KnowledgeUnit` → 推进 `TravelMaterial.parse_status`（解析中 / 解析完成 / 解析失败）。
2. **index 任务（发布）**：生成 `chunk_id` → Embedder（稠密 + 稀疏）→ IndexWriter 写 Milvus → 写入成功后置 `KnowledgeUnit.publish_status=已发布`、写 `chunk_id`、记录 `published_at`。
3. **index 任务（下架清理）**：按 `chunk_id` 删除 Milvus 向量、清理缓存。
4. **重新上传新版本**：旧版本已发布单元自动下架 + 删向量 + 清缓存，再按新版本解析生成待发布单元（`source_material_version=新版本`）。
5. **ImportJob 任务机制**：轮询 SQLite `import_job`、取任务、状态推进、进度/耗时/失败原因记录、重试与幂等。
6. **三个投递入口**（供模块 1/2 的 API 调用，只写 `ImportJob`、不执行任务）：`submit_parse_job(material_id, version)`、`submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md / 模块 1/2/4/5 SPEC）

- **状态枚举不新增**：
  - `KnowledgeUnit.publish_status` 仅 `待发布` / `已发布` / `已下架`。
  - `TravelMaterial.parse_status` 仅 `待解析` / `解析中` / `解析完成` / `解析失败`。
  - `ImportJob.status` 仅 `待执行` / `执行中` / `成功` / `失败`；`ImportJob.job_type` 仅 `parse` / `index`（**下架清理任务沿用 `job_type=index`，不新增 `cleanup` 等枚举**）。
  - 不在界面或任务中使用“发布中”“索引中”“清理中”等字样；进度与失败原因用 `ImportJob.progress` / `ImportJob.error` 表达。
- **发布规则（硬规则）**：Worker 写入 Milvus 成功后**才**置 `publish_status=已发布`、写 `chunk_id`、记录 `published_at`；写入失败保持 `待发布`、`chunk_id` 仍为空，`ImportJob.status=失败`、`error` 记录可读原因；可重新点击发布（新建 `index` 任务）重试。
- **下架规则（硬规则）**：`已下架` 状态下 Worker 按 `chunk_id` 删除 Milvus 向量行并清理缓存；保留记录（不删除知识单元），保留 `chunk_id`/`published_at` 用于追溯；不新增“下架中/清理中”状态。
- **重传规则（硬规则）**：同一资料重新上传生成新版本 `v1 → v2` 递增；旧版本记录保留；旧版本**已发布**的知识单元自动下架（保留记录）并删除旧版本向量、清缓存；新版本解析出的知识单元为 `待发布`；`chunk_id` 含文档版本，新旧版本片段互不冲突。
- **parse 幂等**：同版本重复解析 / 失败重跑不产生重复块（`chunk_id` 含版本；默认口径见 T8）；业务实体不做物理删除（总纲 D10）。
- **两条链分进程（总纲 3.5）**：查询 API 进程（`python -m rag.main api`）与导入 Worker 进程（`python -m rag.main worker`）分离，不共享内存缓存；任务通过 SQLite `import_job` 表传递；API 与 Worker 互不调用对方函数。**投递入口**（`submit_*`）是 API 侧可调用的函数；**Worker 循环与执行函数**只由 Worker 进程调用。
- **编排规范（总纲 4.4、7.3）**：编排层只依赖 `contracts/` 与注册表，不直接调用 Milvus/MongoDB/MinIO 客户端（经 `infra/*`）；组件之间不互相调用（Parser → Cleaner → Chunker 由 `import_pipeline.py` 编排串联，组件只接收/返回契约对象）；每步记录任务进度与失败原因。
- **组件规范（总纲 7.2）**：组件实现不 import 其他组件，只 import `contracts/` 与 `infra/`；新增/替换组件只改配置，组件必须提供可注入假实现单测。
- **对象存储（总纲 7.5）**：原文件对象键 `materials/{category_code}/{material_id}/{version}/{filename}`；清洗后文本与原文分开保存，清洗规则可重跑。
- **缓存（总纲 8.1）**：查询缓存、查询嵌入缓存、块嵌入缓存键含 `tenant | acl | 资料版本快照 | model_version | 问题文本`；发布/下架/重传时失效。Worker 调 `infra/cache.py` 失效；API 进程内存缓存为独立进程，跨进程失效由模块 7/8 口径处理（T10）。
- **日志（总纲 7.6）**：INFO 记录任务与状态变更，WARN/ERROR 记录解析失败、组件降级与外部依赖错误；带 `job_id`/`material_id`/`unit_id`；不打印密钥与敏感提示词。
- **不引入编排框架**：不用 LangChain / LangGraph / LlamaIndex（CLAUDE.md）；不引入图数据库（P2）；不新增 `job_type`、状态枚举。
- **归属口径（与拆分清单 v1.1 的差异，见 §6.3）**：`registry.py`、`tracer.py` 归模块 7/8；`rag/main.py` 归模块 8（只调用本模块的 worker 循环入口）；本模块不抢这三类文件。

### 0.3 适用范围

- 进程：导入 Worker 进程（`python -m rag.main worker`，`main.py` 归模块 8，调用本模块 `run_worker_loop()`）。
- 页面：无页面；支撑管理端 01～05 的资料解析状态、解析结果、知识单元发布/下架状态与索引进度展示（数据来自 `ImportJob` 与实体状态）。
- 接口：无 HTTP 接口；提供 3 个投递入口函数（API 侧调用）+ 1 个 worker 循环入口（Worker 进程入口调用）。
- 数据实体：TravelMaterial（更新 `parse_status`/`parse_error`/`parse_progress`/`parsed_at`）、Section（写）、KnowledgeUnit（写/更新 `publish_status`/`chunk_id`/`published_at`）、ImportJob（读/更新/投递写入）；契约对象 Document/Section/Chunk/VectorRecord；只读引用 TravelMaterial、KnowledgeCategory（分类编码）、`infra/*`。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.1.1、5.1.2、4.1、4.3、4.4、9.1、9.2 #8） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.2、5.3、5.4、5.5、6.1～6.4、7、8 第 2/3/10 条、9.1 Q5/Q7/Q13） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.5、3.6、4.2、4.3、4.4、5.2.1～5.2.5、5.5、6.1～6.4、7.2、7.3、7.5、7.6、8.1、8.2、10.1 D2/D5/D6/D10/D12/D15/D16、10.2 C1/C4/C6/C7） |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md`（模块 6） |
| 模块 1 Spec | `5_各个模块的文档/1_资料管理/旅游知识库-资料管理-SPEC.md`（`submit_parse_job`、解析状态流转、重新上传旧版本自动下架） |
| 模块 2 Spec | `5_各个模块的文档/2_知识单元管理/旅游知识库-知识单元管理-SPEC.md`（`submit_index_job` / `submit_cleanup_job`、`chunk_id` 规则、发布/下架/清理） |
| 模块 4/5 Spec | 查询链与拒答不属本模块；本模块不实现查询/问答 |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 切分粒度与分块参数（PRD 9.2 #8；数据实体 Q5） | 默认 D5：结构感知分块（按标题/段落优先级逐层切）；`chunk.target_tokens` 默认 300~600 token、`chunk.overlap_ratio` 默认 10%~15%，可配置；PDF 可选时 `page` 记录页码；不决定“知识单元定位粒度”之外的字段细节 | PRD 9.2 #8；总纲 D5/D6；数据实体 Q5/Q7 |
| T2 | PDF 是否启用解析（总纲 C6；PRD #7/#16） | 默认关闭：`material.allow_pdf=false`；启用后 Parser 用 `PyMuPDF`/`pdfplumber` 抽取文本层并记录 `page`；不做图片类资料解析 | 总纲 C6/D15；PRD 9.2 #7/#16 |
| T3 | Milvus 是否支持稀疏向量 / BM25 全文检索（总纲 C4） | 默认：关键词路使用 Milvus 稀疏向量（BGE-M3 sparse 字段）；Milvus 版本支持 BM25 时再启用全文路（本模块只负责写入向量与过滤字段，不涉及查询路） | 总纲 C4；拆分清单模块 6 |
| T4 | 嵌入运行方式：BGE-M3 本地 CPU 或云端 API（总纲 C1、D16） | 默认 `embedding.provider=local`（BGE-M3 本地 CPU 运行），不可用时经 `embedding_gateway` 改接 API；模型名与版本写入 `VectorRecord.model_name`/`model_version`，禁止混用 | 总纲 C1/D16；PRD #19 |
| T5 | Worker 轮询间隔 / 并发 / 取任务顺序 / 孤儿任务处理 | 默认 `worker.poll_interval_sec=2`（秒，可配置）；单 Worker 进程串行取任务（`worker.concurrency=1`，可配置）；取任务按 `created_at` 升序（先入先出，`ORDER BY created_at ASC LIMIT 1`）；多 Worker 时需保证同一任务只被一个 Worker 取到（默认单 Worker 进程，待确认）；**孤儿任务：Worker 启动时把 `status=执行中` 且 `started_at` 超过阈值（默认 `worker.orphan_timeout_sec=300`，待确认）的任务置 `失败`（`error` 记录“任务执行超时/Worker 重启中断”，`finished_at`、`elapsed_ms` 补齐）** | 总纲 3.5、D13；未拍板，默认值 |
| T6 | 失败重试策略（数据实体 Q13） | 默认：任务 `status=失败` 后不自动原地重试；由调用方/管理员重新点击（模块 2 发布重试、模块 1 重新上传）**新建同类型任务**重试；模型网关调用内部重试 2 次指数退避（总纲 8.2）；新建任务 `retry_count=0`；历史累计口径（是否按同 unit/material + job_type 失败次数累计）待确认，不写死 | 数据实体 Q13；总纲 5.2.5、8.2 |
| T7 | `index` 任务分流规则（发布 vs 下架清理） | 默认按 `KnowledgeUnit.publish_status` 分流（与 `job_type=index` + `unit_id` 非空一致，不新增 `job_type`）：`待发布` → 发布索引（嵌入 + 写 Milvus + 成功后置 `已发布`）；`已下架` → 下架清理（按已有 `chunk_id` 删向量 + 清缓存）；`已发布` → 幂等跳过并置任务 `成功`；知识单元不存在 → 任务 `失败` 记录 `error` | 模块 2 T3/T4；总纲 5.2.2/5.2.3；待确认 |
| T8 | 同版本解析失败重跑 / 重复解析时已生成部分 `KnowledgeUnit` 的处理与幂等 | 默认：不物理删除（总纲 D10）；同 `material_id + source_material_version` 先清理（逻辑删除或按 `is_deleted` 标记，待模块 8 仓储口径）再写入，或按 `unit_id` 幂等 upsert（同 `unit_id` 覆盖）；`chunk_id` 含文档版本保证不产生重复块；具体幂等策略（逻辑删重建 vs upsert）待确认 | 总纲 5.2.5、D10；数据实体 Q13；待确认 |
| T9 | `unit_id` / `chunk_id` 生成算法 | 默认 `unit_id` 系统生成（如 `unit_0001` 递增或 `unit_` + 短哈希）；`chunk_id` = 内容哈希 + 文档版本 + 单元标识（总纲 6.4；哈希算法默认 SHA-256 前若干位，如 `chk_` + 内容哈希前 8 位 + `_` + 版本 + `_` + 单元标识，具体格式待确认）；待发布时 `chunk_id` 为空 | 总纲 6.4、数据实体 5.4/6.3；待确认 |
| T10 | 跨进程缓存失效口径（API 进程独立内存缓存） | 默认：Worker 调 `infra/cache.py` 清理本进程缓存；API 进程缓存以缓存键中的“资料版本快照”失效（发布/下架/重传后版本摘要变化即不命中）；跨进程主动失效方式由模块 7/8 定（总纲 8.1） | 总纲 8.1；模块 7/8 |
| T11 | parse 失败文案（`parse_error` / `ImportJob.error`） | 默认可读中文原因，如“文件编码无法识别”、“文件为空或超出大小上限”、“文件格式不支持（仅支持 .md；PDF 可选）”、“原文件读取失败”、“解析超时”；具体文案清单随模块 1/8 统一 | 数据实体 5.2/5.5；模块 1 异常处理 |
| T12 | 重传后旧版本原“待发布”知识单元的处理；原文与清洗文本分开保存的落点 | **旧版本原“待发布”单元：默认保留原样、不物理删除**（不自动下架；旧版本只有“已发布”单元自动下架，发布限制归模块 2 规则，待确认）。**原文与清洗文本落点默认：原文件在 MinIO（对象键 `materials/{category_code}/{material_id}/{version}/{filename}`）、清洗文本写 `Section.text`；未清洗原文路径/存储位置由模块 8 定**（总纲 7.5：清洗规则改错可重跑） | 总纲 7.5、5.2.4；模块 1/2 重传规则；待确认 |

---

## 1. 模块目标

1. 提供 Worker 循环入口 `run_worker_loop()`（模块 8 `rag/main.py` 在 `python -m rag.main worker` 时调用）：轮询 SQLite `import_job` 中 `status=待执行` 的任务，逐个取任务执行。
2. 提供 3 个投递入口（API 侧调用，只写 `ImportJob`、不执行任务）：`submit_parse_job(material_id, version)`、`submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`。
3. 执行 `parse` 任务：读原文件 → Parser → Cleaner → Chunker → 写 `Section` 与 `待发布` 的 `KnowledgeUnit` → 推进 `TravelMaterial.parse_status`（解析中 / 解析完成 / 解析失败），记录 `parse_error`、`parse_progress`、`parsed_at`。
4. 执行 `index` 任务（发布）：生成 `chunk_id` → Chunk 发布投影 / VectorRecord → Embedder（BGE-M3 稠密 + 稀疏）→ IndexWriter 写 Milvus（含过滤字段）→ 成功后置 `已发布`、写 `chunk_id`、记录 `published_at`、清缓存。
5. 执行 `index` 任务（下架清理）：按 `chunk_id` 从 Milvus 删除向量行、清理缓存；保留记录。
6. 执行重新上传新版本时的旧版本处理：旧版本已发布单元自动下架（保留记录）→ 删旧版本向量 → 清缓存 → 按新版本解析生成待发布单元。
7. 任务状态推进与重试：`待执行 → 执行中 → 成功 / 失败`，记录 `progress`、`started_at`、`finished_at`、`elapsed_ms`、`error`、`retry_count`；失败可重试（默认新建同类型任务，T6）。
8. 在 `tests/test_import_pipeline.py`、`tests/test_import_components.py` 落单测（喂假实现）。

**非目标**：HTTP 接口与页面（无页面、无 HTTP 接口）；资料上传/列表/详情（模块 1）；知识单元列表/详情/发布/下架 API 与页面（模块 2）；在线查询链与问答（模块 4/5/7）；本体与图谱（P2，不做）；图数据库、Redis（C5 不引入）；`rag/main.py` 进程入口、`registry.py`、`tracer.py`、`infra/*`、`contracts/*`（模块 7/8）。

## 2. 页面范围

**无页面**。本模块是 Worker 侧支撑能力，不新增页面、不新增静态文件；支撑管理端 01～05 的资料解析状态、解析结果、知识单元发布/下架状态与 `ImportJob` 任务展示（页面由模块 1/2 在 `rag/static/admin.html` 实现）。用户端问答不直接调用本模块。

## 3. 数据实体

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准，本模块不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 TravelMaterial 旅游资料（parse 任务读写）

- 读取字段：`material_id`、`title`、`category_code`、`file_name`、`file_format`、`file_size`、`file_path`、`version`、`parse_status`、`tenant`、`acl`、`source`。
- 写入字段（仅 parse 流程）：`parse_status`（`解析中` / `解析完成` / `解析失败`）、`parse_error`、`parse_progress`、`parsed_at`、`updated_at`、`updated_by="system"`。
- 只处理 `ImportJob.material_version` 对应的版本记录（同一 `material_id` 多版本行按数据实体 5.2 + 模块 1 T5 口径：`material_id` 不变、`version` 递增）。
- `parse_status` 仅 `待解析` / `解析中` / `解析完成` / `解析失败`；本模块不把状态置为“解析中”以外的中间态，不新增枚举。

### 3.2 Section 章节（parse 任务写入）

- 写入字段：`section_id`（PK，系统生成）、`doc_id`（= `material_id`）、`title_path`（`array<string>`，标题路径）、`page`（PDF 可选时页码，可空）、`text`（清洗后文本，原文另存一份，见 7.5）、`seq_no`（解析顺序）、`source_material_version`（= 当前 `version`）、`created_at`。

### 3.3 KnowledgeUnit 知识单元（parse 写入；index 任务读写）

- parse 写入字段：`unit_id`（PK，系统生成）、`title`（知识单元标题）、`content`（知识内容，须与来源资料一致）、`category_code`（= `TravelMaterial.category_code`）、`source_material_id`、`source_section_id`、`source_locator`（object：默认 `title_path` + 起止行号，PDF 可选时含 `page`，总纲 D6）、`source_material_version`（= 当前版本）、`publish_status="待发布"`、`chunk_id=null`（待发布为空）、`breadcrumb`（如“资料名 › 章节 › 小节”）、`metadata`（object，含 `unit_id`、`category_code` 等）、`created_by/created_at/updated_by/updated_at`（`created_by/updated_by="system"`，本期无登录）。
- index 发布任务写入字段（仅在 Milvus 写入成功后）：`publish_status="已发布"`、`chunk_id`、`published_at`、`updated_at`/`updated_by="system"`。
- index 清理任务 / 重传旧版本：将旧版本 `已发布` 单元 `publish_status` 置 `已下架`（保留记录、保留 `chunk_id`/`published_at`；`updated_at`/`updated_by="system"`）。
- 枚举：`publish_status` 仅 `待发布` / `已发布` / `已下架`。

### 3.4 ImportJob 导入任务（本模块读/写任务状态；投递入口写入新任务）

- 字段：`job_id`（PK，系统生成，如 `job_0001`）、`job_type`（`parse` / `index`）、`material_id`、`material_version`、`unit_id`（`parse` 任务为空；`index` 任务非空）、`status`（`待执行` / `执行中` / `成功` / `失败`）、`progress`（0~100 整数）、`error`（失败原因）、`started_at`、`finished_at`、`elapsed_ms`、`retry_count`（默认 0）、`created_at`、`updated_at`。
- 任务类型语义：
  - `parse`：资料解析任务（模块 1 上传/重新上传时由 `submit_parse_job` 投递）。
  - `index`：索引任务（发布与下架清理共用，**不新增 `job_type`**）；发布由 `submit_index_job` 投递，下架清理由 `submit_cleanup_job` 投递；Worker 按 `KnowledgeUnit.publish_status` 分流（T7）。
- 枚举：`status` 仅 `待执行` / `执行中` / `成功` / `失败`；`job_type` 仅 `parse` / `index`。

### 3.5 契约对象（components 输入输出，只引用契约定义）

- **Document**（6.1）：`doc_id`= `material_id`、`source`、`tenant`、`acl`、`version`；Parser 输入来源标识，Chunk 关联 `doc_id`。
- **Section**（6.2）：`section_id`、`doc_id`、`title_path`、`page`、`text`；Parser 输出 → Cleaner 输入输出 → Chunker 输入。
- **Chunk**（6.3）：`chunk_id`、`doc_id`、`breadcrumb`、`text`（= `KnowledgeUnit.content`）、`metadata`（含 `unit_id`、`category_code` 等）。
- **VectorRecord**（6.4）：`chunk_id`、`dense`（`array<float>`）、`sparse`（object 词项→权重）、`model_name`、`model_version`、`created_at`；`chunk_id + model_name + model_version` 组合唯一。
- 组件输入输出只传契约对象；不传 ORM 实体或存储 SDK 对象。

### 3.6 状态与枚举汇总

| 对象 | 字段 | 取值（只允许） | 本模块写入 |
| ---- | ---- | -------------- | ---------- |
| TravelMaterial | `parse_status` | 待解析 / 解析中 / 解析完成 / 解析失败 | `解析中` / `解析完成` / `解析失败` |
| KnowledgeUnit | `publish_status` | 待发布 / 已发布 / 已下架 | `待发布`（parse 生成）/ `已发布`（Milvus 写入成功后）/ `已下架`（清理任务、重传旧版本） |
| ImportJob | `status` | 待执行 / 执行中 / 成功 / 失败 | 全部（投递 `待执行`；Worker 推进） |
| ImportJob | `job_type` | parse / index | parse / index |

### 3.7 引用关系

- `Section.doc_id → TravelMaterial.material_id`（配 `source_material_version` 定位版本）
- `KnowledgeUnit.source_material_id → TravelMaterial.material_id`；`source_section_id → Section.section_id`；`category_code → KnowledgeCategory.code`
- `ImportJob.material_id → TravelMaterial.material_id`；`material_version` 对齐 `TravelMaterial.version`；`unit_id → KnowledgeUnit.unit_id`（仅 `index` 任务）
- `KnowledgeUnit.chunk_id → Chunk.chunk_id`（发布投影 1:1）；`VectorRecord.chunk_id → Chunk.chunk_id`（Milvus 行）
- 对象键 `materials/{category_code}/{material_id}/{version}/{filename}`（MinIO）

## 4. 接口约定

> 本模块**无 HTTP 接口、无 SSE、无对外路由**。对外协作面为 Python 函数（投递入口由 API 进程的 `routes_material.py`/`routes_unit.py` 调用；worker 循环入口由模块 8 `rag/main.py` 的 worker 角色调用）与 SQLite `import_job` 任务表约定。统一响应结构与错误码（总纲 7.4）由调用方 API 负责，本模块投递失败时抛出异常由调用方映射为 `5003`（模块 1/2 约定的“任务投递失败”）。

### 4.1 投递入口（API 侧调用，只写 ImportJob，不执行）

| 函数 | 调用方 | 入参 | 写入 ImportJob 字段 | 返回 |
| ---- | ------ | ---- | ------------------- | ---- |
| `submit_parse_job(material_id, version)` | 模块 1 `routes_material.py`（上传 / 重新上传） | `material_id`（string）、`version`（string，如 `v1`/`v2`） | `job_id`（生成）、`job_type="parse"`、`material_id`、`material_version=version`、`unit_id=null`、`status="待执行"`、`progress=0`、`error=null`、`retry_count=0`、`created_at`、`updated_at` | `{job_id, job_type, status}` |
| `submit_index_job(unit_id)` | 模块 2 `routes_unit.py`（发布） | `unit_id`（string） | 先读 KnowledgeUnit 取 `material_id`、`source_material_version`；写 `job_id`、`job_type="index"`、`material_id`、`material_version=source_material_version`、`unit_id`、`status="待执行"`、`progress=0`、`error=null`、`retry_count=0`、`created_at`、`updated_at` | `{job_id, job_type, status}` |
| `submit_cleanup_job(unit_id)` | 模块 2 `routes_unit.py`（下架） | `unit_id`（string） | 同上（`job_type="index"`、`unit_id` 非空、`status="待执行"`）；Worker 按单元 `publish_status` 分流为清理（T7） | `{job_id, job_type, status}` |

- **约束**：
  - 三个入口**只写 `ImportJob`**（`status="待执行"`），**不执行任务、不修改 `TravelMaterial`/`KnowledgeUnit` 状态、不写 Section/知识单元、不调用模型/Milvus**。
  - 投递失败（SQLite 写入异常）向上抛出，由 API 映射错误码 `5003`（模块 2 已约定 `5003`；模块 1 投递失败默认同样映射 `5003`，需模块 1 评审时回写）。
  - 名称与模块 1（`submit_parse_job(material_id, version)`）和模块 2（`submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`）Spec 一致。
  - 是否允许同单元重复投递：允许（幂等由 Worker 侧按 T7/T8 保证）；模块 2 已在 API 层对“存在待执行/执行中 index 任务”返回 3004 防重（属模块 2 规则）。
  - 入口函数放在 `rag/orchestration/import_pipeline.py`（本模块 owner）；`routes_material.py`/`routes_unit.py` 只调用不改本模块实现。

### 4.2 Worker 循环入口（Worker 进程调用）

| 函数 | 调用方 | 说明 |
| ---- | ------ | ---- |
| `run_worker_loop()` | 模块 8 `rag/main.py`（`python -m rag.main worker`） | 阻塞式轮询循环：按 `worker.poll_interval_sec`（默认 2 秒，T5）轮询 `import_job` 中 `status=待执行` 的任务；取到任务 → 执行 → 更新状态；无任务时休眠等待；捕获单任务异常并记录 `失败`，不使循环退出；收到退出信号（如 KeyboardInterrupt/SIGTERM）时优雅退出 |

- **约束**：Worker 执行函数（`run_parse_job`、`run_index_job` 等）只由 `run_worker_loop()` 调用，API 进程不得直接调用；`rag/main.py` 只负责进程启动与调用 `run_worker_loop()`，不含任务执行逻辑。

### 4.3 ImportJob 任务约定（SQLite 任务表，跨进程协作面）

- **投递（API 侧）**：写入 `status="待执行"`、`created_at`、`retry_count=0`；`parse` 任务 `unit_id` 为空；`index` 任务 `unit_id` 非空。
- **取任务（Worker 侧）**：轮询 `status="待执行"`，按 `created_at` 升序取一条（T5，默认）；取到即更新 `status="执行中"`、`started_at=now`、`updated_at=now`（单 Worker 串行取任务，默认无并发竞争；若配置多 Worker，需保证取任务原子性，待确认）。
- **成功**：`status="成功"`、`progress=100`、`error=null`、`finished_at=now`、`elapsed_ms=finished_at - started_at`（毫秒）、`updated_at=now`。
- **失败**：`status="失败"`、`error=可读中文原因`（如“文件编码无法识别”“Milvus 写入超时”）、`finished_at=now`、`elapsed_ms`、`updated_at=now`；进度保留失败前值。
- **进度**：执行过程中按步骤更新 `progress`（0~100 整数，如解析 20/50/80/100、索引 10/60/100）；不新增状态。
- **重试**：失败后不自动原地改回 `待执行`（默认口径，T6）；由调用方重新投递新建一条同类型任务；**新建任务 `retry_count=0`**（与投递入口、T6 口径一致）；是否按“同 unit/material + job_type 历史失败次数”累计的历史口径待确认（不写死）。
- **并发/幂等**：同单元重复投递的 `index` 任务、同版本重复 `parse` 任务，Worker 侧幂等（T7/T8）；任务执行失败不阻断其他任务。

### 4.4 配置项（只引用，归模块 8 `infra/config.py`；名称待模块 8 统一登记）

| 配置项 | 默认值 | 说明 |
| ------ | ------ | ---- |
| `worker.poll_interval_sec` | `2` | Worker 轮询间隔（秒），T5 |
| `worker.concurrency` | `1` | Worker 并发任务数（默认单任务串行），T5 |
| `chunk.target_tokens` | `300~600` | 分块目标 token 区间（T1） |
| `chunk.overlap_ratio` | `0.10~0.15` | 分块重叠比例（T1） |
| `material.allow_pdf` | `false` | PDF 解析开关（T2） |
| `embedding.provider` / `embedding.model_name` / `embedding.model_version` | `local` / BGE-M3 / 配置值 | 嵌入运行方式与模型版本（T4/D16） |
| `milvus.collection` 等 | 见模块 8 | Milvus 集合与过滤字段约定（总纲 6.2） |
| `llm` 重试次数 / 退避 | 2 次指数退避 | 模型网关内部重试（总纲 8.2） |
| `embedding.batch_size` / `embedding.max_concurrency` | 待模块 8 定 | 嵌入批量与并发上限（总纲 5.2.2 第 6 步、8.2） |

## 5. 业务规则

### 5.1 Worker 任务循环与状态流转

```text
待执行 ──(Worker 取任务：置 执行中、started_at)──▶ 执行中 ──(执行成功)──▶ 成功（progress=100、finished_at、elapsed_ms）
                                                   └──(执行失败)──▶ 失败（error、finished_at、elapsed_ms）──(新建同类型任务)──▶ 待执行 …
```

1. Worker 启动后进入 `run_worker_loop()`：轮询 `import_job`（`status=待执行`，按 `created_at` 升序取 1 条）。
2. 取到任务：更新 `status=执行中`、`started_at`、`updated_at`。
3. 按 `job_type` 分派：
   - `parse` → 解析流程（§5.2；重新上传新版本见 §5.3）。
   - `index` → 读 `KnowledgeUnit` 按 `publish_status` 分流（§5.4/§5.5/T7）。
4. 成功：置 `status=成功`、`progress=100`、`error=null`、`finished_at`、`elapsed_ms`。
5. 失败：置 `status=失败`、`error=可读原因`、`finished_at`、`elapsed_ms`；记录 WARN/ERROR 日志；不影响其他任务。
6. 单任务异常不得导致 Worker 循环退出；循环记录日志后继续轮询。

### 5.2 parse 任务流程（资料解析）

**输入**：`ImportJob(job_type=parse, material_id, material_version)`。

1. **读资料**：按 `material_id` + `material_version` 读 `TravelMaterial`（不存在或版本不匹配 → 任务失败，`error="资料不存在或版本不匹配"`）；更新当前版本 `parse_status="解析中"`、`parse_progress=0~`（`parse_error=null`）、`updated_at`。
2. **读原文件**：经模块 8 `infra/object_store.py` 按对象键 `materials/{category_code}/{material_id}/{version}/{filename}` 读取原文件（失败 → `parse_error="原文件读取失败"`）；校验编码（UTF-8，可解码、非空；失败 → `parse_error="文件编码无法识别"`）。
3. **Parser**（`components/parser.py`）：解析 Markdown（PDF 可选，默认关闭 T2）：按 H1～H3 标题层级、段落、表格切 `Section`；保留 `title_path`（面包屑）、起止行号（PDF 记录 `page`）；保留表格结构、剔除页眉页脚类噪声。输出 `list[Section]`。进度如 20。
4. **Cleaner**（`components/cleaner.py`）：去噪、全半角与空白统一、段落去重、保留标题层级；**原文与清洗文本各存一份**（落点按 T12 默认：原文件在 MinIO、清洗文本写 `Section.text`；未清洗原文路径/存储位置由模块 8 定，供重跑/比对）。输出 `list[Section]`。进度如 50。
5. **Chunker**（`components/chunker.py`）：结构感知分块（按标题/段落优先级逐层切）；默认 300~600 token、重叠 10%~15%（可配置 T1）；每块注入 `breadcrumb`；生成 `unit_id`（T9）；**`chunk_id` 保持为空**（待发布为空，发布时才生成）；生成 `KnowledgeUnit` 草稿（`title`、`content`、`category_code`、`source_material_id`、`source_section_id`、`source_locator`、`source_material_version`、`publish_status="待发布"`、`breadcrumb`、`metadata`）。输出 `list[Chunk]`/知识单元草稿。进度如 80。
6. **写库**：写 `Section`（要点 3.2）与 `KnowledgeUnit`（要点 3.3，全部 `待发布`、`chunk_id=null`）；`created_by/updated_by="system"`。同版本重复解析按 T8 口径幂等处理（默认不物理删除）。
7. **成功**：`TravelMaterial.parse_status="解析完成"`、`parse_progress=100`、`parse_error=null`、`parsed_at=now`、`updated_at=now`；`ImportJob` 成功（进度、耗时）。
8. **失败**：`TravelMaterial.parse_status="解析失败"`、`parse_error=可读原因`（T11）、`updated_at=now`；`ImportJob` 失败并写 `error`；不阻断其他资料；失败原因在管理端 01 状态列与 03 解析任务区可见。

**parse 流程分工**：Parser/Cleaner/Chunker 各自只接收/返回契约对象，互不调用；由 `import_pipeline.py` 串联并写任务进度。

**chunk_id 生成时机**：parse 阶段不生成（待发布时为空）；仅在 index 发布任务写入 Milvus 成功时生成并写回 `KnowledgeUnit.chunk_id`（总纲 6.4、模块 2 §5.2）。

### 5.3 重新上传新版本（新版本 parse 任务）

**触发**：模块 1 `POST /api/materials/{material_id}/reupload` 写新版本 `TravelMaterial(version=v2, parse_status=待解析)` 并调 `submit_parse_job(material_id, "v2")`。

**Worker 执行顺序**（以 `ImportJob.material_version` 为新版本号；旧版本 = 该 `material_id` 下 `< 新版本` 的版本记录，默认取上一版本）：

1. **旧版本已发布知识单元自动下架**：将旧版本（`source_material_version != 新版本`）且 `publish_status="已发布"` 的 `KnowledgeUnit` 置 `publish_status="已下架"`（保留记录、保留 `chunk_id`/`published_at`、`updated_at/updated_by="system"`）。
2. **删除旧版本向量**：按这些旧单元的 `chunk_id` 调 `infra/vector_store.py` 删除 Milvus 对应向量行（失败记录日志/任务失败，可重试；幂等：删除不存在的行视为成功）。
3. **清理缓存**：调 `infra/cache.py` 失效相关缓存（跨进程口径见 T10/总纲 8.1）。
4. **解析新版本**：按 §5.2 对新版本 `v2` 执行 Parser → Cleaner → Chunker → 写 `Section` 与 `KnowledgeUnit`（`publish_status="待发布"`、`source_material_version="v2"`、`chunk_id=null`），成功后 `v2` 的 `parse_status="解析完成"`、写 `parsed_at`。
5. **幂等**：旧版本已下架单元不再重复下架；旧版本已下架单元保留不删；新版本 `chunk_id` 含版本号（`v2`），与旧版本片段不冲突。
6. **失败**：任一步失败 → 新版本 `parse_status="解析失败"`、`parse_error` 记录原因；已完成的旧版本下架/删向量不自动回滚（旧版本已下架记录保留）；`ImportJob` 失败，可由管理员重新上传（生成新版本）重试。

> 说明：模块 1/2 的 API 只投递任务与展示状态，不执行上述旧版本处理；`chunk_id` 含版本保证新旧不冲突（总纲 5.2.4、6.4）。

### 5.4 index 任务（发布索引）流程

**前置**：模块 2 发布接口已校验 `publish_status=待发布`、无进行中索引任务后调 `submit_index_job(unit_id)` 写入 `ImportJob(job_type=index, unit_id, status=待执行)`；知识单元保持 `待发布`、`chunk_id=null`。

**分流（T7，默认口径）**：Worker 取到 `index` 任务后读 `KnowledgeUnit(unit_id)`：
- 单元不存在 → 任务失败，`error="知识单元不存在"`。
- `publish_status="待发布"` → 执行发布索引（本节）。
- `publish_status="已下架"` → 执行下架清理（§5.5）。
- `publish_status="已发布"` → 幂等跳过（已发布无需再次索引），任务置 `成功`（`progress=100`）。

**发布索引步骤**：
1. **校验**：`KnowledgeUnit.publish_status="待发布"`；读 `TravelMaterial`（`material_id`、`category_code`、`title`、`version`、`tenant`、`acl`）与 `Section`（`title_path`）用于投影与过滤字段。
2. **生成 `chunk_id`**：`内容哈希 + 文档版本 + 单元标识`（总纲 6.4；T9 默认算法）；**此时不写回 KnowledgeUnit**（仅内存/投影使用，写入 Milvus 成功后统一落库）。
3. **Chunk 发布投影**：`Chunk(chunk_id, doc_id=material_id, breadcrumb, text=KnowledgeUnit.content, metadata={unit_id, category_code, source_material_version, ...})`（数据实体 6.3）。
4. **嵌入**：调模块 8 `infra/embedding_gateway.py`（BGE-M3 输出稠密 `dense` + 稀疏 `sparse`，带 `model_name`/`model_version`；T4）→ `VectorRecord(chunk_id, dense, sparse, model_name, model_version)`；批量调用受 `embedding.max_concurrency`/`batch_size` 约束（总纲 5.2.2 第 6 步、8.2）；模型网关内部重试 2 次指数退避（总纲 8.2），仍失败 → 任务失败。
5. **写 Milvus**：`components/index_writer.py` 调 `infra/vector_store.py` 写入 `VectorRecord` 与过滤字段（总纲 6.2）：`chunk_id`、`doc_id`、`unit_id`、`category_code`、`version`（= `source_material_version`）、`tenant`（默认 `default`）、`acl`（默认 `["public"]`）、`published=true`、`model_name`、`model_version`、`dense`、`sparse`。
6. **成功后置位（仅在 Milvus 写入成功后）**：`KnowledgeUnit.publish_status="已发布"`、`chunk_id=<生成值>`、`published_at=now`、`updated_at/updated_by="system"`；调 `infra/cache.py` 清缓存（T10）。
7. **成功**：`ImportJob.status="成功"`、`progress=100`、`elapsed_ms`、`finished_at`。
8. **失败**：**保持 `KnowledgeUnit.publish_status="待发布"`、`chunk_id` 仍为空**（不写 `published_at`）；`ImportJob.status="失败"`、`error=可读原因`（如“Milvus 写入超时”“嵌入服务不可用”）；记录日志；不影响其他单元；管理员重新点击 [发布] → 新建 `index` 任务重试（T6）。

**发布投影约束**：只有 `已发布` 的 `KnowledgeUnit` 才在 Milvus 有向量行（Chunk/VectorRecord 为发布投影）；`KnowledgeUnit.content = Chunk.text`、`KnowledgeUnit.chunk_id = Chunk.chunk_id`（总纲 6.4 第 2 条）。

### 5.5 index 任务（下架清理）流程

**触发**：模块 2 `POST /api/units/{unit_id}/unpublish` 已置 `publish_status="已下架"` 并调 `submit_cleanup_job(unit_id)` 写入 `ImportJob(job_type=index, unit_id, status=待执行)`；或 §5.3 重传旧版本时由 parse 流程内部执行同样的清理步骤（不另建任务）。

**步骤**：
1. 读 `KnowledgeUnit(unit_id)`；不存在 → 任务失败 `error="知识单元不存在"`；若 `publish_status="待发布"`（已无需清理）→ 幂等置任务 `成功`（默认口径，待确认）；若 `chunk_id` 为空（从未成功发布）→ 无可清理向量，幂等置任务 `成功`。
2. 按 `unit.chunk_id` 调 `infra/vector_store.py` 删除 Milvus 对应向量行（不存在视为成功，幂等）。
3. 调 `infra/cache.py` 清理查询缓存、嵌入缓存中相关条目（T10）。
4. 成功：`ImportJob.status="成功"`、`progress=100`、`elapsed_ms`。
5. 失败：知识单元保持 `已下架`（保留记录、保留 `chunk_id`/`published_at`）；`ImportJob.status="失败"`、`error=可读原因`；按重试策略可新建同类型任务重试（T6）；查询链仍以 `publish_status=已发布` 过滤兜底（模块 7）。
6. **不新增状态/枚举**（无“下架中”“清理中”）；不物理删除 `KnowledgeUnit`；保留 `chunk_id`/`published_at` 用于历史追溯。

### 5.6 重试、幂等与异常处理

| 场景 | 处理 |
| ---- | ---- |
| 任务执行异常（解析/嵌入/写 Milvus/删向量/写库） | 捕获 → 任务置 `失败`、`error=可读中文原因`、`finished_at`、`elapsed_ms`；按业务状态规则回滚/保持（如发布失败保持 `待发布`、解析失败置 `解析失败`）；记录 WARN/ERROR 日志；不阻断其他任务 |
| 模型网关超时/失败 | `embedding_gateway`/网关内部重试 2 次指数退避（总纲 8.2）；仍失败 → 任务失败，`error` 说明；可重投任务重试 |
| Worker 进程重启 | 重启后继续轮询 `待执行` 任务；**孤儿任务按 T5 默认口径**：启动时把 `status=执行中` 且 `started_at` 超过阈值（默认 `worker.orphan_timeout_sec=300`，待确认）的任务置 `失败` 并记录 `error` |
| 同单元重复投递 index 任务 | 幂等：已发布 → 跳过置成功（T7）；待发布重复发布 → 若前一次已成功置已发布，后一次因 `publish_status=已发布` 跳过；若仍待发布则重新执行索引（模块 2 已用 3004 防重） |
| 同版本重复 parse | 幂等（T8）：不产生重复块；`chunk_id` 含版本；已生成部分按 T8 默认口径不物理删除 |
| 任务 `unit_id` 对应单元不存在 | 任务失败，`error="知识单元不存在"` |
| 任务 `material_id`/版本不存在 | 任务失败，`error="资料不存在或版本不匹配"` |
| 原文件读取失败 / 编码错误 / 文件为空 | parse 失败：`parse_status="解析失败"`、`parse_error` 可读原因（T11）；`ImportJob` 失败 |
| Milvus 写入失败 | 发布失败：保持 `待发布`、`chunk_id` 为空；`ImportJob` 失败 `error` 可读原因；可重试 |
| 删向量失败 | 任务失败，单元保持 `已下架`；`ImportJob` 失败；可新建任务重试（幂等） |
| 投递入口写库失败 | 抛出异常，由 API 映射 `5003`；不产生半成品任务 |
| 业务库/Milvus 部分成功 | 以“先写 Milvus 成功再置已发布”为边界：Milvus 未成功则不得置 `已发布`；Milvus 成功但后续状态更新失败 → 任务失败并允许重试（重试时同 `chunk_id` 覆盖写入幂等） |
| 未预期异常 | 捕获 → 任务失败 `error=可读原因`（不泄露堆栈/密钥）；记录 ERROR 日志含 `job_id` |

### 5.7 缓存与日志

- **缓存**：Worker 在发布成功、下架清理、重传旧版本下架/删向量后调用 `infra/cache.py` 失效缓存（键含 `tenant | acl | 资料版本快照 | model_version`）；API 进程内存缓存为独立进程，跨进程失效口径见 T10（模块 7/8）。
- **日志**：按总纲 7.6：INFO 记录任务开始/结束、状态变更、进度节点；WARN/ERROR 记录解析失败、嵌入/写 Milvus 失败、降级与外部依赖错误；日志格式 `时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容`（任务相关使用 `job_id`/`material_id`/`unit_id`）；不打印密钥、完整提示词或敏感内容。
- **指标**：本模块不新增监控面板（P3 再做）；任务耗时以 `ImportJob.elapsed_ms` 为准。

### 5.8 边界与范围

- 不引入 LangChain / LangGraph / LlamaIndex 等编排框架（CLAUDE.md）；不引入图数据库、Redis（C5）。
- 不新增状态枚举（三套枚举仅用既有值）；不新增 `job_type`（清理沿用 `index`）。
- 无页面、无 HTTP 接口；不实现查询/问答链；本体与图谱不做（P2）。
- 不执行资料上传/列表/详情逻辑（模块 1）；不执行知识单元列表/详情/发布/下架 API 与页面（模块 2）。
- `chunk_id` 只在发布写入 Milvus 成功后生成并写回；待发布为空。
- 组件不互相 import；编排层不直接调 Milvus/MinIO 客户端（经 `infra/*`）。

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 编排 | `rag/orchestration/import_pipeline.py` | 三个投递入口（`submit_parse_job(material_id, version)`、`submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`）、Worker 循环入口 `run_worker_loop()`、任务分派与状态推进（`parse` / `index` 发布 / `index` 清理）、重新上传旧版本处理、重试/进度/耗时/错误记录；只做编排，不直接调用存储 SDK（经 `infra/*`） |
| 组件 | `rag/components/parser.py` | Parser：`parse(source) -> list[Section]`（Markdown H1~H3 标题层级/段落/表格 → Section，保留 `title_path`、行号/页码；PDF 可选默认关闭）；中文 docstring/注释 |
| 组件 | `rag/components/cleaner.py` | Cleaner：`clean(sections) -> list[Section]`（去噪、全半角/空白统一、段落去重、保留标题层级；原文与清洗文本各存一份） |
| 组件 | `rag/components/chunker.py` | Chunker：`split(sections) -> list[Chunk]`（结构感知分块，300~600 token、重叠 10%~15%，注入 `breadcrumb`，生成 `unit_id`；`chunk_id` 待发布为空） |
| 组件 | `rag/components/embedder.py` | Embedder：`embed_documents(chunks) -> list[VectorRecord]`、`embed_query(text) -> list[float]`（调 `embedding_gateway`，输出稠密 + 稀疏，写 `model_name`/`model_version`） |
| 组件 | `rag/components/index_writer.py` | IndexWriter：`write(records) -> None`（将 VectorRecord 与过滤元数据写入 Milvus，经 `vector_store`） |
| 测试 | `tests/test_import_pipeline.py` | 编排单测（喂假组件/假 infra）：三个投递入口只写 ImportJob 且字段正确（`job_type`、`status=待执行`、`unit_id` 仅 index 非空、`retry_count=0`）；Worker 取任务状态流转（待执行→执行中→成功/失败、progress/elapsed_ms/error）；parse 成功置 `解析完成`+`parsed_at`、失败置 `解析失败`+`parse_error`；重新上传先下架旧版本已发布单元并删向量再解析新版本；发布成功后才置 `已发布`+`chunk_id`+`published_at`、失败保持 `待发布` 且 `chunk_id` 为空；清理任务删向量+清缓存、单元保持 `已下架`；index 分流规则（待发布/已下架/已发布/不存在）；失败不阻断循环；重复投递幂等 |
| 测试 | `tests/test_import_components.py` | 组件单测（可注入假实现）：Parser 对 Markdown 标题层级/表格/行号的解析与 Section 输出；Cleaner 去噪/全半角/去重；Chunker 分块参数（300~600 token、重叠 10%~15%）、`breadcrumb` 注入、`chunk_id` 待发布为空；Embedder 输出 VectorRecord 字段（dense/sparse/model_name/model_version）；IndexWriter 写入过滤字段（`chunk_id/doc_id/unit_id/category_code/version/tenant/acl/published/model_name/model_version`） |
| 文档 | `5_各个模块的文档/6_离线导入链/旅游知识库-离线导入链-SPEC.md` | 本 Spec |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/main.py` | 模块 8 | 进程入口（`api` / `worker` / `model` 角色）；worker 角色只调用本模块 `run_worker_loop()`，本模块不改 `main.py` |
| `rag/orchestration/registry.py` | 模块 7/8 | 组件注册表；本模块组件按配置名注册（模块 4/5 已定口径，本模块不改其实现） |
| `rag/orchestration/tracer.py` | 模块 7/8 | Trace 记录（查询链用）；本模块不涉及 |
| `rag/orchestration/query_pipeline.py` | 模块 7 | 在线查询链；本模块不涉及 |
| `rag/infra/biz_repo.py` | 模块 8 | SQLite 仓储方法（TravelMaterial/Section/KnowledgeUnit/ImportJob 读写）；本模块调用，不直接写 SQL |
| `rag/infra/object_store.py` | 模块 8 | MinIO 原文件读取/写入（对象键 `materials/{category_code}/{material_id}/{version}/{filename}`） |
| `rag/infra/embedding_gateway.py` | 模块 8 | 嵌入模型网关（BGE-M3 本地或 API）；重试/超时/并发上限 |
| `rag/infra/vector_store.py` | 模块 8 | Milvus 写入/删除与过滤字段；上层不出现 Milvus 客户端类型 |
| `rag/infra/cache.py` | 模块 8 | 缓存失效（发布/下架/重传时清理）；跨进程口径见 T10 |
| `rag/infra/config.py`、`logging.py` | 模块 8 | 配置项（`worker.*`、`chunk.*`、`material.allow_pdf`、`embedding.*`）与日志 |
| `rag/contracts/models.py`、`rag/contracts/protocols.py` | 模块 8 | 契约对象（Document、Section、Chunk、VectorRecord 等）与组件 Protocol；组件按协议实现、不继承 |
| `rag/api/routes_material.py` | 模块 1 | 调用 `submit_parse_job(material_id, version)`；本模块不修改其实现 |
| `rag/api/routes_unit.py` | 模块 2 | 调用 `submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`；本模块不修改其实现 |
| `rag/static/*`（`admin.html` / `index.html` / `qa.html`） | 模块 1/2/3/4 | 页面展示任务状态与知识单元状态；本模块无页面 |
| `1_PRD/*.md`、`3_概要设计/*.md`、`2_原型图/*`、其他模块 Spec | 文档/原型 | 本模块不改；如需回写另开文档变更 |

### 6.3 与拆分清单 v1.1 的口径差异说明

- 拆分清单 v1.1 模块 6 的“职责范围”原列 `registry.py`、`tracer.py`、`rag/main.py` 的 worker 角色；按模块 4/5 SPEC 已定口径，**`registry.py`、`tracer.py` 归模块 7/8，`rag/main.py`（含 api/worker 进程入口）归模块 8**，本模块只提供 `run_worker_loop()` 由 `main.py` 调用；三者在本模块 SPEC 中列为“只引用不改”。
- 下架清理任务沿用 `ImportJob.job_type=index`（不新增 `cleanup` 枚举），与模块 2 T4 一致。
- 数据实体设计 5.5 关于 `ImportJob.unit_id` 的说明已覆盖“仅 index 任务填写”，本模块按该口径实施。

## 7. 验收标准

### 7.1 任务循环与投递入口验收

- [ ] 三个投递入口函数名称与签名与模块 1/2 一致：`submit_parse_job(material_id, version)`、`submit_index_job(unit_id)`、`submit_cleanup_job(unit_id)`；调用后只新增一条 `ImportJob`（`status=待执行`、`progress=0`、`retry_count=0`），不执行任务、不改 `TravelMaterial`/`KnowledgeUnit` 状态。
- [ ] `parse` 任务 `unit_id` 为空；`index`（发布/清理）任务 `unit_id` 非空；`job_type` 仅 `parse` / `index`。
- [ ] `run_worker_loop()` 轮询 `status=待执行` 任务，按 `created_at` 升序取任务；取到即置 `执行中`、`started_at`；成功置 `成功`、`progress=100`、`finished_at`、`elapsed_ms`；失败置 `失败`、`error`、`finished_at`、`elapsed_ms`。
- [ ] 单任务异常不导致 Worker 循环退出；不阻断其他任务。
- [ ] `rag/main.py`（模块 8）worker 角色只调用 `run_worker_loop()`；API 进程不调用 Worker 执行函数；两进程不共享内存缓存。

### 7.2 parse 任务验收

- [ ] Parser 将 Markdown（H1~H3）解析为 `Section`（`section_id`、`doc_id`、`title_path`、`page`、`text`、`seq_no`、`source_material_version`），保留表格结构与行号；PDF 默认关闭（`material.allow_pdf=false`）。
- [ ] Cleaner 完成去噪、全半角/空白统一、段落去重、保留标题层级；原文与清洗文本各存一份。
- [ ] Chunker 结构感知分块（默认 300~600 token、重叠 10%~15%，可配置），每块注入 `breadcrumb`，生成 `unit_id`；`chunk_id` 保持为空。
- [ ] 解析成功：写 `Section` 与 `KnowledgeUnit`（`publish_status=待发布`、`source_material_id`、`source_section_id`、`source_locator`、`source_material_version`、`category_code`、`title`、`content`、`breadcrumb`、`metadata`、`created_by/updated_by="system"`）；`TravelMaterial.parse_status=解析完成`、`parsed_at` 写入、`parse_error=null`。
- [ ] 解析失败（编码无法识别/原文件读取失败/文件为空等）：`parse_status=解析失败`、`parse_error` 可读原因；`ImportJob.status=失败`、`error` 非空；不阻断其他资料。
- [ ] 进度写入 `ImportJob.progress`（0~100 整数），不新增任何状态枚举。

### 7.3 重新上传（新版本）验收

- [ ] 新版本 `parse` 任务执行时，旧版本（`source_material_version != 新版本`）`已发布` 知识单元自动置 `已下架`（保留记录、保留 `chunk_id`/`published_at`），旧版本 Milvus 向量按 `chunk_id` 删除，缓存清理。
- [ ] 新版本解析生成的新 `KnowledgeUnit` 均为 `待发布`、`source_material_version=新版本`、`chunk_id=null`。
- [ ] 旧版本已下架单元保留不删；新旧版本 `chunk_id` 不冲突（含版本号）。
- [ ] 旧版本无已发布单元时，重传流程不报错、直接解析新版本；任一步失败时新版本 `parse_status=解析失败` 且 `error` 可读原因，已完成的旧版本下架不回滚（保留记录）。

### 7.4 index 任务验收（发布 / 清理）

- [ ] 分流：`待发布` → 发布索引；`已下架` → 下架清理；`已发布` → 幂等跳过置成功；单元不存在 → 失败记录 `error="知识单元不存在"`。
- [ ] 发布索引：生成 `chunk_id`（内容哈希 + 文档版本 + 单元标识）；Chunk 投影（`Chunk.text=KnowledgeUnit.content`、`doc_id=material_id`、`breadcrumb`、`metadata`）；VectorRecord（`chunk_id`、`dense`、`sparse`、`model_name`、`model_version`）；写入 Milvus 含过滤字段 `chunk_id`、`doc_id`、`unit_id`、`category_code`、`version`、`tenant`、`acl`、`published=true`、`model_name`、`model_version`。
- [ ] 写入 Milvus 成功后：`KnowledgeUnit.publish_status=已发布`、`chunk_id` 写入、`published_at` 记录、缓存清理、`ImportJob.status=成功`。
- [ ] 写入失败：`KnowledgeUnit` 保持 `待发布`、`chunk_id` 仍为空、不写 `published_at`；`ImportJob.status=失败`、`error` 可读原因；可重新发布（新建 `index` 任务）重试。
- [ ] 下架清理：按 `chunk_id` 删除 Milvus 向量行、清理缓存；`KnowledgeUnit` 保持 `已下架`（保留记录与 `chunk_id`/`published_at`）；`ImportJob.status=成功`；删除失败时任务失败 `error` 可读原因，可重试（幂等）。
- [ ] `chunk_id` 为空的下架单元清理任务幂等置成功。

### 7.5 状态、幂等与边界验收

- [ ] 状态枚举只出现：`KnowledgeUnit.publish_status`（待发布/已发布/已下架）、`TravelMaterial.parse_status`（待解析/解析中/解析完成/解析失败）、`ImportJob.status`（待执行/执行中/成功/失败）、`ImportJob.job_type`（parse/index）；不新增“发布中”“索引中”“清理中”或 `cleanup` 类型。
- [ ] 发布成功置 `已发布` 的时机严格在 Milvus 写入成功之后；不存在 Milvus 未成功而单元已发布的路径。
- [ ] 重试默认：失败任务不自动原地改回待执行；重新发布/重新上传新建同类型任务；模型网关内部重试 2 次指数退避（T6）。
- [ ] 同单元重复投递、同版本重复解析、重复删向量均幂等，不产生重复块（T7/T8）。
- [ ] 不引入 LangChain/LangGraph/LlamaIndex；组件互不 import；编排层经 `infra/*` 访问外部存储；不新增页面与 HTTP 接口；不物理删除业务实体（总纲 D10）。
- [ ] 日志按总纲 7.6 输出（含 `job_id`/`material_id`/`unit_id`，不打印密钥/敏感内容）。
- [ ] 所有代码（含 `import_pipeline.py`、`parser.py`、`cleaner.py`、`chunker.py`、`embedder.py`、`index_writer.py`、测试文件）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.6 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 切分粒度与分块参数（PRD #8、D5）确认后回写本 Spec 与配置默认值。
- [ ] T2 PDF 解析开关（C6）、T3 Milvus 稀疏/BM25（C4）、T4 嵌入运行方式（C1/D16）确认后回写配置与模块 8 Spec。
- [ ] T5 Worker 轮询间隔/并发/取任务顺序/孤儿任务处理、T6 失败重试策略（Q13）、T7 index 分流规则、T8 同版本重复解析幂等、T9 `unit_id`/`chunk_id` 生成算法、T10 跨进程缓存失效口径、T11 parse 失败文案、T12 重传后旧版本待发布单元处理与原文/清洗文本落点：确认后回写本 Spec 与数据实体设计（Q13 等）。


## 附：知识图谱支路扩展（P2，默认关闭）

> 详见 `5_各个模块的文档/10_知识图谱支路/旅游知识库-知识图谱支路-SPEC.md`；以下为对模块 6 的增量说明，不改变原有 parse/index 任务与状态枚举。

- **开关**：`graph.enabled` 默认 `false`。关闭时本模块不调用图谱代码、不导入 `neo4j` 驱动，行为与上文完全一致。
- **发布成功后写图（best-effort）**：`_publish_unit` 在 Milvus 写入成功、置 `已发布` 并清缓存之后，调用 `kg_pipeline.ingest_unit_graph(unit, material)`：经 `llm_gateway` + `resources/prompts/kg_extract.md` 抽取 `entities/relations`，写入 Neo4j（`Entity(name,type)` 唯一约束、`KnowledgeUnitRef(unit_id)`、带 `chunk_id` 的 `RELATED_TO` 边，relation 限 5 种），按 `unit_id` 幂等覆盖。任何失败只记日志，**不改发布状态与任务状态**。
- **下架 / 重传旧版本删图（best-effort）**：`_cleanup_unit` 与 `_demote_old_version_units` 在置 `已下架`、删向量、清缓存之后调用 `kg_pipeline.delete_unit_graph(unit_id)`；失败只记日志，不阻塞主流程。
- **不变项**：状态枚举不新增；`job_type` 不新增；发布时机（Milvus 写入成功后才置已发布）不变；重传 `v1 → v2` 规则不变。
