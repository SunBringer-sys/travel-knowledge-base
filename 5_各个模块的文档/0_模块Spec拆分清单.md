# 旅游知识库 · 模块级 Spec 拆分清单

> 版本：v1.1（2026-12-21 修订）
> 依据：`1_PRD/旅游知识库PRD.md` 第 5 章、`3_概要设计/旅游知识库概要设计总纲.md` 第 4 章、`3_概要设计/数据实体设计.md`
> 修订记录：见文末“修订记录”。

## 一、拆分依据

- 总纲第 4 章模块划分：4.1 API 模块（资料接口、知识单元接口、问答接口、元信息接口）、4.2 编排模块（`import_pipeline`、`query_pipeline`、`tracer`、`registry`）、4.3 组件模块（13 个）、**4.4 模块依赖关系**；infra 见 3.3/3.4。
- PRD 第 5 章功能：5.1.1 旅游资料管理、5.1.2 知识单元查看与发布/下架、5.2.1 知识库首页与问答入口、5.2.2 智能问答、5.2.3 引用来源展示、5.2.4 资料不足拒答提示、5.3.1 知识检索与范围限定、5.3.2 答案生成规则。
- 原型 7 页：管理端 01 旅游资料列表页、02 资料上传页、03 资料详情页、04 知识单元列表页、05 知识单元详情页；用户端 06 知识库首页/问答页、07 智能问答页（含引用来源区、原文查看弹层、提示消息区）。
- 数据实体：`3_概要设计/数据实体设计.md` 第 5 章 7 个业务实体（KnowledgeCategory、TravelMaterial、Section、KnowledgeUnit、ImportJob、QaRecord、MissedQuestion）与第 6 章 12 个契约对象。

合计 **9 份 Spec**（管理端 2 份、用户端 3 份、支撑层 4 份），每个模块一份 Spec，放在 `5_各个模块的文档/<序号>_<模块名>/` 下。

## 二、模块拆分总览

| 序号 | 目录 / Spec 文件 | 对应 PRD | 对应原型页 | 总纲章节 | 阶段 | 主要待确认项 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `1_资料管理/旅游知识库-资料管理-SPEC.md` | 5.1.1 | 01、02、03 | 4.1 资料接口；4.3 Parser/Cleaner/Chunker；5.2.1、5.2.4 | P0 | #8、C6、C7 |
| 2 | `2_知识单元管理/旅游知识库-知识单元管理-SPEC.md` | 5.1.2 | 04、05 | 4.1 知识单元接口；4.3 Embedder/IndexWriter；5.2.2、5.2.3、5.2.4 | P0 | #8、C4 |
| 3 | `3_首页与问答入口/旅游知识库-首页与问答入口-SPEC.md` | 5.2.1 | 06 | 4.1 元信息接口；3.4 static | P0 | D4、D7、C7 |
| 4 | `4_智能问答与引用来源/旅游知识库-智能问答与引用来源-SPEC.md` | 5.2.2、5.2.3、5.3.1、5.3.2 | 07 | 4.1 问答接口；4.2 查询编排；4.3 Rewriter/Router/Retriever/Fuser/Reranker/ContextBuilder/Generator | P0（改写/重排 P1） | #14、#13、C3、C4、C8、5.3.1 分类筛选（待确认，默认不支持） |
| 5 | `5_拒答与未命中记录/旅游知识库-拒答与未命中记录-SPEC.md` | 5.2.4 | 07 内提示消息区（不新增页） | 4.2 查询编排 abstain 分支；4.3 Generator | P0 | #12、D8、D9、reason_type 三个候选值待确认 |
| 6 | `6_离线导入链/旅游知识库-离线导入链-SPEC.md` | 5.1.1、5.1.2 | 无页面（支撑 01～05） | 3.5 Worker 进程；4.2 `import_pipeline.py`、`registry.py`、`tracer.py`；4.3 Parser/Cleaner/Chunker/Embedder/IndexWriter | P0 | #8、C1、C4、C6、C5 |
| 7 | `7_在线查询链/旅游知识库-在线查询链-SPEC.md` | 5.2.2、5.3.1、5.3.2 | 无页面（支撑 07） | 3.5 API 进程；4.2 `query_pipeline.py`；4.3 Rewriter/Router/Retriever/Fuser/Reranker/ContextBuilder/Generator；8.x 缓存/限流/降级/可观测 | P0～P1 | #12、#13、D12、C3、C4 |
| 8 | `8_契约与基础设施/旅游知识库-契约与基础设施-SPEC.md` | 6.x、7.x | 无页面 | 3.4 目录；4.3 契约；6 数据结构；7 统一设计规范 | P0 | C1、C2、C3、C4、C9、C12 |
| 9 | `9_评测与回归/旅游知识库-评测与回归-SPEC.md` | 6.1、验收标准 | 无页面 | 8.5 评测与回归；9 落地路线图；eval/ 目录 | P1（可延后） | #12、C7、C1 |
| 10 | `10_管理端登录与数据隔离/旅游知识库-管理端登录与数据隔离-SPEC.md` | 9.1、6.2（后续扩展） | admin.html 登录态（不新增页面） | 7.4 接口规范、8.4 安全（后续扩展） | 后续扩展 | 两级角色/租户隔离范围（PRD 9.2 #23） |

## 三、各模块范围要点

### 模块 1：资料管理（管理端 01、02、03）
- **目标**：完成旅游资料的上传、列表筛选、详情查看与解析结果查看；支持重新上传生成新版本；不提供删除/替换/编辑。
- **接口（草拟）**：`POST /api/materials/upload`（multipart：category_code、title、description、file）、`GET /api/materials`（name、category_code、parse_status、updated_from/to、page/pageSize）、`GET /api/materials/{material_id}`（含解析任务与知识单元列表摘要）、`POST /api/materials/{material_id}/reupload`（multipart）。
- **文件规划**：前端 `rag/static/admin.html`（01～03 三页，本模块唯一 owner）；后端 `rag/api/routes_material.py`、`tests/test_routes_material.py`（本模块唯一 owner）；解析执行（Parser/Cleaner/Chunker/ImportJob 执行、`import_pipeline.py`）归模块 6 离线导入链，本模块只调用任务投递入口；`infra/*` 归模块 8。
- **数据实体**：`TravelMaterial`、`Section`、`KnowledgeUnit`（解析生成的待发布单元）、`ImportJob`（解析任务）、`KnowledgeCategory`（分类引用）。
- **待确认与默认**：PRD #8 切分粒度 → 默认 D5（结构感知 300～600 token、重叠 10%～15%，可配置）；C6 PDF 解析 → 默认只做 Markdown、PDF 开关关闭；C7 资料样例待提供。

### 模块 2：知识单元管理（管理端 04、05）
- **目标**：知识单元列表筛选、详情查看、发布与下架；不提供新增/编辑/删除。
- **接口（草拟）**：`GET /api/units`（source_material_id、category_code、publish_status、keyword、page/pageSize）、`GET /api/units/{unit_id}`、`POST /api/units/{unit_id}/publish`、`POST /api/units/{unit_id}/unpublish`。
- **文件规划**：前端 `rag/static/admin.html`（04～05 两页视图，与模块 1 共用同一管理端静态页；本模块负责视图与 JS，资料管理视图归模块 1）；后端 `rag/api/routes_unit.py`、`tests/test_routes_unit.py`（本模块唯一 owner）；嵌入/建索引执行（Embedder/IndexWriter、`import_pipeline.py` 的 index 任务）归模块 6，Milvus/缓存 infra 归模块 8。
- **数据实体**：`KnowledgeUnit`、`Chunk`/`VectorRecord`（发布投影）、`ImportJob`（index 任务）、`Section`、`TravelMaterial`（来源回溯）。
- **待确认与默认**：C4 Milvus 版本是否支持稀疏/BM25（默认先用稀疏向量）；#8 知识单元字段与定位粒度（默认按数据实体设计 5.4 的 `source_locator`=`title_path`+行号）。

### 模块 3：首页与问答入口（用户端 06）
- **目标**：展示产品名“旅游知识库”、问题输入框、五类知识范围说明、示例问题、回答边界提示；无登录、无历史会话。
- **接口（草拟）**：`GET /api/meta/categories`（返回五类固定分类及说明）；示例问题前端静态配置（D7），不建实体。
- **文件规划**：前端 `rag/static/index.html`（06 首页）；`rag/static/qa.html`（07 问答页，含 06→07 跳转，与模块 4/5 共用页面）；后端 `rag/api/app.py`（静态托管）、元信息路由（`rag/api/routes_meta.py` 或在 `app.py` 内定义）。
- **数据实体**：`KnowledgeCategory`（五类固定、无子分类、无启停）。
- **待确认与默认**：D4 分类编码固定 `transport/attraction/route/food/hotel`；分类说明用默认占位文案；示例问题是否与已发布内容一致按 PRD 规则，样例待 C7 提供。

### 模块 4：智能问答与引用来源（用户端 07 页主体）
- **目标**：单轮问答的接口与页面：问题提交、SSE 流式回答、引用编号、引用来源卡片、原文查看弹层；落库 QaRecord/Trace。
- **接口（草拟）**：`POST /api/qa/ask`（JSON：question，可选 category_code）→ SSE 事件 `meta`、`delta`、`citation`、`done`、`error`；`citation` 含引用编号、资料名称、知识单元标题、原文定位、原文片段、chunk_id。
- **文件规划**：前端 `rag/static/qa.html`（含引用来源区、原文查看弹层，与模块 5 共用页面）；后端 `rag/api/routes_qa.py`、`rag/orchestration/query_pipeline.py`（调用）、`tracer.py`；组件 `rewriter.py`/`router.py`/`retriever.py`/`fuser.py`/`reranker.py`/`context_builder.py`/`generator.py`；`rag/infra/doc_store.py`、`biz_repo.py`。
- **数据实体**：`QaRecord`、`Answer`、`ContextBlock`、`Trace`/`TraceEvent`、`Chunk`（引用回溯）。
- **待确认与默认**：PRD #14 引用展示细节 → 默认 D14（行内 `[n]` + 引用卡片 + 原文弹层）；#13 检索参数 → 默认 D12（`k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF k=60）；**PRD 5.3.1 按分类限定提问（category_code）→ 待确认，默认不支持（不按分类筛选，可在提问中解析分类意图为 P1 可选）**；C3 大模型供应商；C8 价格/时效性口径；改写与重排 P1 启用（P0 直通原问题、取融合序）。

### 模块 5：拒答与未命中记录（用户端 07 页内提示消息区）
- **目标**：资料不足/超出范围/资料冲突时的提示消息区渲染与 `MissedQuestion` 落库；拒答时不展示引用来源区（不新增页面）。
- **接口（草拟）**：复用 `POST /api/qa/ask` 的 SSE `done` 事件；`Answer.abstained=true` 时前端隐藏引用来源区，只展示提示消息区；无独立接口。
- **文件规划**：前端 `rag/static/qa.html`（提示消息区，与模块 4 同页）；后端 `rag/components/generator.py`（拒答话术与 abstained）、`rag/orchestration/query_pipeline.py`（abstain 分支）、`rag/infra/biz_repo.py`（写 `MissedQuestion`）。
- **数据实体**：`MissedQuestion`、`Answer.abstained`、`ContextBlock`（判定参考）。
- **待确认与默认**：PRD #12 拒答口径与阈值 → 默认 D8（无召回或最高分 < 0.25，可配置）；**`reason_type` 取数据实体 5.7 的三个候选值（资料不足 / 未找到相关资料 / 超出资料范围）为待确认枚举，默认按“资料不足”写入，不写死**；`category_code` 取最高分命中单元分类（D9，待确认）；三种提示为互斥示例（PRD 5.2.4 文案不改写）。

### 模块 6：离线导入链（无页面，Worker 侧）
- **目标**：承载导入链六步（本期做到 ⑤）：接入解析 → 清洗规范 → 分块 → 嵌入 → 建索引；不引入 LangChain/LlamaIndex；两条链分进程。
- **职责范围**：`rag/orchestration/import_pipeline.py`（解析任务、索引任务）、`registry.py`、`tracer.py`；组件 `parser.py`、`cleaner.py`、`chunker.py`、`embedder.py`、`index_writer.py`；`rag/main.py` 的 worker 角色；`ImportJob` 任务轮询、重试、失败记录。
- **数据实体**：`Document`/`Section`/`Chunk`/`VectorRecord`、`ImportJob`、`TravelMaterial`、`KnowledgeUnit`。
- **待确认与默认**：PRD #8 分块参数 → 默认 D5；C1 BGE-M3 本地 CPU 或 API；C4 Milvus 稀疏/BM25；C6 PDF；C5 图数据库/Redis 本期不引入。
- **规则**：状态枚举仅 `待发布 / 已发布 / 已下架`（知识单元）、`待解析 / 解析中 / 解析完成 / 解析失败`（资料）、`待执行 / 执行中 / 成功 / 失败`（ImportJob）；同资料重复解析幂等（chunk_id 含版本）；本体与图谱不纳入。

### 模块 7：在线查询链（无页面，支撑 07）
- **目标**：查询链七步显式编排：改写 → 路由 → 多路召回（并发、失败局部化）→ RRF 融合 → 重排 → 上下文构建 → 生成引用/拒答；每步 `trace.add`；含缓存/限流/降级与日志。
- **职责范围**：`rag/orchestration/query_pipeline.py`、`tracer.py`、`registry.py`；组件 `rewriter.py`、`router.py`、`retriever.py`、`fuser.py`、`reranker.py`、`context_builder.py`、`generator.py`；`rag/infra/cache.py`、`llm_gateway.py`、`embedding_gateway.py`、`rerank_gateway.py`、`vector_store.py`、`resources/prompts/`。
- **数据实体**：`Query`、`SubQuery`、`RoutePlan`、`ScoredChunk`、`ContextBlock`、`Answer`、`Trace`/`TraceEvent`。
- **待确认与默认**：D12 检索参数；#12 拒答阈值（默认 0.25）；C3 模型供应商；C4 Milvus；P0/P1 范围（`rewriter`、`reranker` 为 P1）。
- **规则**：每步留痕、失败局部化、并发只在召回、不使用编排框架。

### 模块 8：契约与基础设施（无页面）
- **目标**：统一数据契约对象与基础设施封装：`models.py`、`protocols.py`、`infra/*`（llm/embedding/rerank/vector_store/object_store/doc_store/biz_repo/cache/config/logging）、`rag/main.py` 进程入口、`config/` 与 `tests/` 约定；`ImportJob` 表结构（见数据实体设计 5.5）与 `import_job` 仓储方法归本模块。
- **内容**：12 个契约对象（Document、Section、Chunk、VectorRecord、Query、SubQuery、ScoredChunk、RoutePlan、ContextBlock、Answer、TraceEvent、Trace）字段落地；SQLite 业务表（含 import_job）、MongoDB 集合、Milvus 集合过滤字段、MinIO 对象键约定；配置项与注册表；缓存/限流/降级/日志/安全/可观测；统一响应结构与错误码。
- **数据实体**：全部契约对象 + 业务实体存储映射 + ImportJob。
- **待确认与默认**：C1 VM 规格（D13 性能默认值：P95 ≤ 8s、首包 ≤ 3s、并发 5）；C2 部署位置；C3；C4；C9 保留期限；C12 提交目录写法；D1 `tenant=default`、`acl=["public"]`。

### 模块 9：评测与回归（无页面，P1）
- **目标**：`eval/` 目录与 `rag/components/evaluator.py`：评测集（JSONL）、评测脚本 `run_eval.py`、回归报告 `reports/`；**三层指标（检索层召回/精确/MRR、生成层忠实度/正确率/引用准确率/拒答正确率、端到端人工抽检通过率）**，`拒答正确率`单独统计。
- **文件规划**：`eval/dataset/`、`eval/run_eval.py`、`eval/reports/`、`rag/components/evaluator.py`。
- **待确认与默认**：PRD #12 阈值由评测校准（默认 0.25）；C7 资料样例用于建 100 题级评测集；C1 算力影响评测耗时。
- **说明**：可延后（8.5 标注 P1），若本期试手不进入则只在 Spec 中列目录和指标约定。

## 四、统一约束（确认后写入每份 Spec 的“前置约定”）

- 状态枚举不新增：知识单元仅 `待发布 / 已发布 / 已下架`；资料解析仅 `待解析 / 解析中 / 解析完成 / 解析失败`；`ImportJob` 仅 `待执行 / 执行中 / 成功 / 失败`。
- 发布规则：点击发布只投递索引任务，知识单元保持 `待发布`、`chunk_id` 为空；Milvus 写入成功后才置 `已发布` 并生成 `chunk_id`、记录 `published_at`；失败保持 `待发布` 可重试。
- 重传规则：`v1 → v2` 递增；旧版本已发布知识单元自动下架（保留记录）；新解析单元 `待发布`。
- 拒答规则：`Answer.abstained=true` 时不展示引用来源区，只展示提示消息区，并写 `MissedQuestion`。
- 目录结构：`rag/{api,orchestration,components,contracts,infra,static}`，`resources/prompts/`、`eval/` 与 `rag/` 同级；`data/`、`config/`、`tests/` 按总纲。
- 前端静态文件与总纲 3.3 对齐：`index.html`（06 首页）、`qa.html`（07 问答页）、`admin.html`（01～05 管理端，按视图切换，不拆 admin-units.html）。
- 待确认项：PRD 9.2 #8/#12/#14 及总纲 C1～C12 在对应 Spec 中标注“待确认”，并给出上述默认取值，不自行定死。

## 五、修订记录

- v1.1（2026-12-21）：
  1. 拆分依据：将“4.4 infra”改为“4.4 模块依赖关系；infra 见 3.3/3.4”。
  2. 前端静态文件与总纲 3.3 对齐：使用 `admin.html` + `index.html` + `qa.html`（管理端 01～05 在 admin.html 内按视图切换，不拆 admin-units.html）；不新增静态页，总纲 3.3/3.4 的静态页文件清单与之一致（index.html / qa.html / admin.html）。
  3. 模块 4 的 `category_code` 按 PRD 5.3.1 标“待确认，默认不支持”。
  4. 模块 9 的“三层指标”补上端到端（人工抽检通过率）。
  5. `ImportJob` 补入数据实体设计（新增 5.5 节），原 QaRecord/MissedQuestion 顺延为 5.6/5.7；表结构与仓储归模块 8。
  6. 模块 5 的 `reason_type` 按数据实体 5.7 三个候选值标“待确认”，不写死。
  7. 每份 Spec 的“文件规划”改为两栏：“本 Spec 负责新建/修改（唯一 owner）”与“只引用不改”。

- v1.2（2026-12-22，后续扩展）：
  1. 新增模块 10「管理端登录与数据隔离」（`10_管理端登录与数据隔离/旅游知识库-管理端登录与数据隔离-SPEC.md`）：管理端登录 + 两级角色（super_admin / admin）+ 租户隔离；不改 9 个模块的状态枚举与发布/下架/重传规则；用户端问答仍匿名。
  2. 模块 1/2 的接口增加登录与租户隔离口径（未登录 401、跨租户 404、写操作记录当前用户名）；模块 8 增加 `AppUser`/`UserSession` 表、`auth.*` 配置项与 401 口径说明。
