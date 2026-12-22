# 旅游知识库 · 知识单元管理 SPEC

> 版本：v1.0（2026-12-21）
> 所属模块：模块 2（管理端 04～05 页）
> 依据：`1_PRD/旅游知识库PRD.md` 5.1.2、`3_概要设计/数据实体设计.md` 5.4/5.5/6.3、`3_概要设计/旅游知识库概要设计总纲.md` 4.1/5.2.2/5.2.3/7.4/10.1、`2_原型图/后台管理页面/04-知识单元列表页.pen`、`05-知识单元详情页.pen`、`5_各个模块的文档/0_模块Spec拆分清单.md`

## 0. 文档说明

### 0.1 模块目标（对应 PRD 5.1.2）

完成管理端「知识单元查看与发布/下架」：按来源资料、分类、发布状态、关键词筛选并查看知识单元列表；查看知识单元详情（知识内容、来源资料与原文定位信息）；对知识单元执行发布、下架操作。**不提供知识单元的新增、编辑、删除**。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md）

> 管理端登录扩展（后续扩展，详见 `5_各个模块的文档/10_管理端登录与数据隔离/…-SPEC.md`）：本模块 4 个接口 `/api/units*` 均需登录（未登录 HTTP 401 统一错误响应 `{code:401,...,data:null}`）；列表按来源资料所属 `tenant_id` 过滤（`super_admin` 看全部），`total` 同口径；详情/发布/下架访问非本租户知识单元返回 404（`3001`，与知识单元不存在一致，不暴露存在性）；下架写操作 `updated_by` 记录当前用户名；发布/下架的原有状态规则不变（仍只投递任务 / 置已下架并投递清理任务）。

- 状态枚举不新增：
  - 知识单元发布状态 `KnowledgeUnit.publish_status`：`待发布` / `已发布` / `已下架`（仅这 3 个值）。
  - `ImportJob.status`：`待执行` / `执行中` / `成功` / `失败`；`ImportJob.job_type`：`parse` / `index`（仅这两类）。
  - 资料解析状态 `TravelMaterial.parse_status`：`待解析` / `解析中` / `解析完成` / `解析失败`（本模块只读引用，不写）。
- 不得新增“发布中”“索引中”等状态枚举；索引进度、失败原因用 `ImportJob`（`job_type=index`）表达，界面只以“索引任务：待执行/执行中/成功/失败（可重试）”轻提示展示，不改变知识单元状态。
- 发布规则（硬规则）：
  - 点击发布只投递索引任务（`ImportJob`，`job_type=index`，`status=待执行`），**知识单元保持 `待发布`、`chunk_id` 为空**。
  - Worker 写入 Milvus 成功后，才置 `已发布`、生成 `chunk_id`、记录 `published_at`。
  - 写入失败保持 `待发布` 并记录错误原因，可重试。
- 下架规则（硬规则）：
  - 下架从 `已发布` 发起：置 `已下架`、删除 Milvus 向量、清理缓存（Worker 执行）、保留记录（不删记录）。
  - 已下架知识单元不可被用户端检索与引用；历史记录保留，`chunk_id`、`published_at` 保留用于追溯。
- 重传规则（已拍板，PRD 9.1、数据实体 5.2）：同一资料重新上传生成新版本 `v1 → v2` 递增；旧版本已发布的知识单元由导入 Worker（模块 6）自动下架（保留记录）；新解析出的知识单元为 `待发布`，管理员确认后再发布；`chunk_id` 含文档版本。
- 拒答规则（属模块 4/5 的问答链路规则）：`Answer.abstained=true` 时不展示引用来源区，本模块不涉及。
- 分类固定五类 `transport`（交通）/ `attraction`（景点）/ `route`（线路）/ `food`（美食）/ `hotel`（酒店），不设子分类；分类预置由模块 8 初始化，本模块只引用。
- 本模块只负责知识单元管理相关的 API、页面与触发器；**索引任务（嵌入、写 Milvus、置 `已发布`、下架清理）由模块 6 离线导入链（Worker 进程）执行**；`infra/*` 数据访问归模块 8。
- 模块边界：本模块**不直接写 `ImportJob`**，通过模块 6 的投递入口写任务（发布：`submit_index_job(unit_id)`，命名/签名以模块 6 Spec 为准，见 T3）；`submit_index_job` 与 index 任务执行归模块 6 的 owner。

### 0.3 适用范围

- 页面：`rag/static/admin.html` 中的 2 个页面/视图——04 知识单元列表页、05 知识单元详情页（01～03 资料管理视图归模块 1，本模块不动）。
- 接口：`/api/units` 系列 4 个接口（列表、详情、发布、下架）。
- 数据实体：KnowledgeUnit（读写）、ImportJob（只读展示；index 任务投递经模块 6 入口，本模块不直接写）、Chunk（发布投影，只读引用）、Section（只读引用）、TravelMaterial（只读引用）、KnowledgeCategory（只读引用）。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.1.2、7.1、7.3、9.1、9.2） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.4 KnowledgeUnit、5.5 ImportJob、6.3 Chunk、7 枚举、8 第 2/3/5/10 条） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.5、4.1、5.2.2、5.2.3、5.2.4、5.5、6.1、6.2、6.4、7.4、8.1、10.1） |
| 原型 | `2_原型图/后台管理页面/04-知识单元列表页.pen`、`05-知识单元详情页.pen` |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md` |
| 模块 1 Spec | `5_各个模块的文档/1_资料管理/旅游知识库-资料管理-SPEC.md` |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 知识单元切分粒度与字段（PRD 9.2 #8） | 不决定切分细节（由模块 6 解析/分块生成）；字段按数据实体 5.4；默认按总纲 D5/D6：结构感知分块、300~600 token、重叠 10%~15%，`source_locator` 记录标题路径 + 起止行号（PDF 可选时记录页码） | PRD 9.2 #8；数据实体 Q5/Q7；总纲 D5/D6 |
| T2 | 列表“编号”列展示值 | 默认展示 `unit_id`（如 `unit_0001`）；原型示例 `KU-0001` 为占位文案，不代表真实编号规则 | 原型 04 |
| T3 | 索引任务投递入口的名称与签名（本模块不直接写 `ImportJob`） | 默认由模块 6 `import_pipeline.py` 提供 `submit_index_job(unit_id)`（读该单元 `material_id`/`source_material_version`，写 `ImportJob`：`job_type=index`、`unit_id`、`status=待执行`），本模块只调用；最终签名以模块 6 Spec 为准 | 总纲 4.4、5.2.2；拆分清单模块 6 |
| T4 | 下架清理 Milvus 向量与缓存的执行方式与任务表达 | 默认：下架 API 置 `已下架` 后，调用模块 6 投递入口 `submit_cleanup_job(unit_id)`（同属模块 6，以模块 6 Spec 为准）投递一条 `job_type=index` 的清理任务（`status=待执行`，不新增 `job_type` 枚举），Worker 按 `chunk_id` 删除 Milvus 向量行并清理缓存；查询链同时以 `publish_status=已发布` 兜底过滤 | 总纲 5.2.3、D10；数据实体 Q11 |
| T5 | 已下架知识单元是否允许重新发布 | 默认不允许：`已下架` 无 [发布] 入口；如需重新上线，走资料重新上传生成新版本，解析出新的待发布单元后再发布 | PRD 5.1.2；总纲 5.2.2（“校验 `publish_status=待发布`”） |
| T6 | 同一单元重复点击发布 / 已有进行中的索引任务时的处理 | 默认：若该单元存在 `job_type=index` 且 `status ∈ {待执行, 执行中}` 的任务，返回 `3004` 并提示“索引任务进行中，请稍候”，不重复投递；前端按钮置灰防重复点击 | 未拍板，默认值 |
| T7 | 索引写入失败后的重试方式（数据实体 Q13） | 默认：失败保持 `待发布`、`ImportJob.error` 记录原因；管理员重新点击 [发布] 时新建一条 `index` 任务（不原地改旧任务状态除外） | 数据实体 Q13；总纲 5.2.2 第 5 步 |
| T8 | Milvus 是否支持稀疏向量 / BM25（总纲 C4） | 默认按 BGE-M3 稠密 + 稀疏向量写入；若 Milvus 版本不支持再调整（属模块 6/8 决定，本模块接口与页面不感知） | 总纲 10.2 C4；拆分清单模块 2 |
| T9 | `chunk_id` 在列表与详情的展示方式 | 默认：列表展示前 8 位 + `…`（如 `chk_9f2a…`），为空时显示“—（空）”；详情展示完整 `chunk_id` | 原型 04/05 |
| T10 | 关键词筛选范围 | 默认对 `title` 与 `content` 做模糊匹配（不搜 `chunk_id`、来源资料名称）；关键词去首尾空格，≤100 字符 | 原型 04（“关键词：标题 / 内容”） |
| T11 | 按来源资料筛选时是否含该资料的历史版本知识单元 | 默认返回该 `source_material_id` 的全部版本知识单元（含 `已下架` 的旧版本记录），按 `updated_at` 倒序 | 数据实体 5.2/5.4；未拍板，默认值 |
| T12 | 下架清理任务失败后的重试与提示 | 默认：清理失败记录 `ImportJob.error`，知识单元保持 `已下架`；由模块 6 的重试策略（重试次数/退避，默认 2 次指数退避）重试，管理端不新增“清理中”状态与独立按钮 | 总纲 8.2；未拍板，默认值 |
| T13 | 词条/列表默认排序 | 默认 `updated_at` 倒序；`pageSize` 默认 10、最大 100 | 模块 1 同口径 |

---

## 1. 模块目标

1. 提供知识单元列表：按来源资料、分类、发布状态、关键词筛选；分页展示编号、标题、来源资料、分类、版本、发布状态（行内附 `ImportJob` 索引任务轻提示）、更新时间、`chunk_id` 占位与操作入口。
2. 提供知识单元详情：展示基本信息（按数据实体 5.4）、知识内容（只读）、来源资料与原文定位信息（标题路径 / 行号 / 页码），来源资料可跳转资料详情页。
3. 提供发布操作：只投递索引任务，知识单元保持 `待发布`、`chunk_id` 为空；Worker 写入 Milvus 成功后由 Worker 置 `已发布`、生成 `chunk_id`、记录 `published_at`；失败保持 `待发布` 可重试。
4. 提供下架操作：从 `已发布` 发起，二次确认后置 `已下架`、保留记录，Worker 删除 Milvus 向量并清理缓存，用户端不再检索与引用。
5. 列表与详情按当前状态只展示允许的操作：`待发布` → [发布] + [查看]；`已发布` → [下架] + [查看]；`已下架` → [查看]；详情页头按状态只显示 [发布] 或 [下架] 之一。

**非目标**：知识单元新增/编辑/删除、资料删除/替换/编辑、资料上传与解析（属模块 1/6）、嵌入与写 Milvus 的实际执行（属模块 6）、用户端检索与问答（属模块 4/7）、分类与权限维护（属模块 8）。

## 2. 页面范围（2_原型图/后台管理页面/04～05；实现于 `rag/static/admin.html`）

| 页面 | 区块 | 字段/元素 | 操作与跳转 |
| ---- | ---- | --------- | ---------- |
| 04 知识单元列表页 | 筛选区 | 来源资料下拉（全部资料 / 资料列表；选项来自 `GET /api/materials`）；分类下拉（全部分类 / 交通 / 景点 / 线路 / 美食 / 酒店）；发布状态下拉（全部状态 / 待发布 / 已发布 / 已下架）；关键词输入（标题 / 内容）；[查询]、[重置] | [查询] 带条件刷新列表；[重置] 清空条件并重新查询 |
| 04 | 列表区 | 列：编号（`unit_id`）、标题、来源资料、分类、版本（`source_material_version`）、发布状态（标签 + 行内“索引任务：待执行/执行中/成功/失败（可重试）”轻提示，取该单元最近一条 `job_type=index` 任务）、更新时间、`chunk_id`（空显示“—（空）”，有值截断展示）、操作；分页（总数、上一页/页码/下一页）；空态（暂无符合条件的知识单元，可调整筛选条件）；加载态（骨架占位）；错误态（加载失败 + [重试]） | 操作按状态：待发布 → [发布]、[查看]；已发布 → [下架]、[查看]；已下架 → [查看]；来源资料列名称可点击 → 03 资料详情页；[查看] → 05 知识单元详情页；[发布]/[下架] 留在当前页更新状态（不跳页） |
| 04 | 状态与操作反馈示例（页面标注区） | 发布动作（点击 [发布] 只投递索引任务，保持“待发布”、`chunk_id` 为空；Milvus 写入成功才置“已发布”、生成 `chunk_id`、记录 `published_at`；失败保持“待发布”可重试）；下架动作（点击 [下架] → 二次确认弹层 → 置“已下架”、保留记录、删除 Milvus 向量并清理缓存、用户端不再检索与引用）；空态 / 错误态 | 说明性内容；下架须二次确认 |
| 05 知识单元详情页 | 页头 | 标题（知识单元标题）+ 当前状态；操作：[← 返回知识单元列表] + 按状态只显示一个：[发布]（`待发布`）或 [下架]（`已发布`）；`已下架` 只显示 [← 返回知识单元列表] | 返回 04；[发布] 调发布接口（留在当前页刷新）；[下架] 先弹二次确认弹层，确认后调下架接口（留在当前页刷新） |
| 05 | 基本信息 | 编号（`unit_id`）、标题（`title`）、分类（`category_code` + 中文名）、发布状态（`publish_status`）、来源资料（`source_material_id` + 资料名称，可点击跳资料详情页）、来源版本（`source_material_version`，**只在此处出现一处**）、来源资料ID（`source_material_id`）、来源 Section（`source_section_id`，标题路径）、原文定位信息（`source_locator`）、单元 ID（`unit_id`）、`chunk_id`（待发布为空；发布并写入索引成功后生成）、发布时间（`published_at`，发布成功后记录）、更新时间（`updated_at`）、面包屑（`breadcrumb`）；其中“编号”与“单元 ID”同为 `unit_id`（同值，原型如此保留） | 只读；来源资料名称可点击 → 03 资料详情页 |
| 05 | 知识内容区 | 知识单元 `content` 正文（只读，不提供编辑入口）；提示“内容必须与来源资料一致；用于回答引用来源展示” | 只读 |
| 05 | 来源资料与原文定位区 | 来源资料（名称 + 跳转提示）｜ 来源 Section（`section_id`）｜ 定位（`source_locator`：标题路径 + 行号，PDF 可选时含页码）；提示“来源资料或原文定位信息为引用来源展示依据；不可为空（由资料解析生成）” | 来源资料可点击 → 03 资料详情页 |
| 05 | 状态与操作说明区（页面标注区） | 三种状态示例（按当前状态只显示一种）：待发布（页头只显示 [发布]）、已发布（页头只显示 [下架]）、已下架（页头无发布/下架按钮）；发布/下架规则说明 | 说明性内容 |

**页面间跳转**：04 →[查看]→ 05；05 →[← 返回知识单元列表]→ 04；04/05 →[来源资料]→ 03 资料详情页（模块 1）；04 →[发布]/[下架]→ 留在当前页（列表行刷新/详情刷新），不跳页；04 →左侧菜单 [资料管理]→ 01 资料列表页（模块 1）。

**操作按钮矩阵（列表与详情一致）**：

| 当前状态 | 列表行操作 | 详情页头操作（除 [← 返回知识单元列表] 外） |
| -------- | ---------- | ------------------------------------------ |
| 待发布 | [发布]、[查看] | [发布] |
| 已发布 | [下架]、[查看] | [下架] |
| 已下架 | [查看] | 无 |

> 发布与下架按钮不同时出现；不提供新增、编辑、删除入口。

## 3. 数据实体

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准，本模块不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 KnowledgeUnit 知识单元（本模块读写）

- 读写字段：
  - 读取展示：`unit_id`（PK）、`title`、`content`、`category_code`、`source_material_id`、`source_section_id`、`source_locator`、`source_material_version`、`publish_status`、`chunk_id`、`breadcrumb`、`metadata`、`published_at`、公共审计字段（`created_by/created_at/updated_by/updated_at/is_deleted`）。
- 本模块写入：仅 `publish_status`（`已发布 → 已下架` 由下架接口置位；`待发布 → 已发布` **由模块 6 Worker 写入 Milvus 成功后置位**，本模块 API 不置 `已发布`）、`updated_at`、`updated_by="system"`（本期无登录，数据实体设计 2.2）。
- 本模块**不写** `chunk_id`、`published_at`（由模块 6 Worker 在写入 Milvus 成功后写入）；不写 `title`、`content`、`source_*` 等解析产物字段（由模块 6 解析生成）。
- 枚举：`publish_status` 仅 `待发布` / `已发布` / `已下架`。

### 3.2 ImportJob 导入任务（本模块只读展示；index 任务经模块 6 投递入口写入）

- 使用字段：`job_id`、`job_type`（`parse`/`index`）、`material_id`、`material_version`、`unit_id`、`status`（`待执行`/`执行中`/`成功`/`失败`）、`progress`、`error`、`started_at`、`finished_at`、`elapsed_ms`、`retry_count`、`created_at`、`updated_at`。
- 本模块读取 `job_type=index` 且 `unit_id` 对应知识单元的任务（列表行内轻提示取最近一条，详情可展示最近一条索引任务状态/错误/耗时）。
- **本模块不直接写 `ImportJob`**：发布/下架时调用模块 6 的投递入口（默认 `submit_index_job(unit_id)`，见 T3/T4）写 `job_type=index`、`status=待执行` 的任务；任务取用、执行、状态推进与 `error` 写入归模块 6。

### 3.3 Chunk 片段（发布投影，本模块只读引用）

- 只读字段：`chunk_id`、`doc_id`、`breadcrumb`、`text`、`metadata`；由 `KnowledgeUnit` 在 `已发布` 时生成发布投影（`Chunk.text = KnowledgeUnit.content`、`Chunk.chunk_id = KnowledgeUnit.chunk_id`）；本模块不改写。
- `chunk_id` 规则：内容哈希 + 文档版本 + 单元标识；发布时由模块 6 生成，待发布时为空；含文档版本，新旧版本不冲突。

### 3.4 Section 章节（只读引用）

- 只读字段：`section_id`、`doc_id`、`title_path`、`page`、`text`、`seq_no`、`source_material_version`；用于详情页“来源 Section”“原文定位信息”展示。

### 3.5 TravelMaterial 旅游资料（只读引用）

- 只读字段：`material_id`、`title`（来源资料名称）、`category_code`、`version`（当前最新版本）、`parse_status`；用于列表“来源资料”“版本”列与详情“来源资料”“来源版本”展示及跳转 03 资料详情页。

### 3.6 KnowledgeCategory 知识分类（只读引用）

- 引用 `code`、`name`、`sort_order`；五类固定、无子分类、无启停；用于分类筛选下拉与分类中文名展示。

### 3.7 引用关系

- `KnowledgeUnit.category_code → KnowledgeCategory.code`
- `KnowledgeUnit.source_material_id → TravelMaterial.material_id`；`source_material_version` 对齐 `TravelMaterial.version`
- `KnowledgeUnit.source_section_id → Section.section_id`
- `ImportJob.material_id → TravelMaterial.material_id`；`ImportJob.material_version` 对齐 `TravelMaterial.version`；`ImportJob.unit_id → KnowledgeUnit.unit_id`（仅 `index` 任务）
- `KnowledgeUnit.chunk_id → Chunk.chunk_id`（1:1，发布投影）；`VectorRecord.chunk_id → Chunk.chunk_id`（Milvus 行，由模块 6 写入/删除）

## 4. 接口约定

> 通用约定（总纲 7.4）：统一响应 `{code, message, data}`；错误码按域：`1xxx` 参数校验、`2xxx` 资料/解析、`3xxx` 知识单元、`4xxx` 问答、`5xxx` 存储/模型依赖。分页返回 `page`、`pageSize`、`total`、`items`。本期无登录鉴权（局域网/本地部署）。知识单元域错误码 `3xxx`：`3001` 知识单元不存在、`3002` 当前状态不允许发布、`3003` 当前状态不允许下架、`3004` 索引任务进行中。

### 4.1 知识单元列表

- **地址**：`/api/units`
- **方法**：`GET`
- **查询参数**：

| 参数 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| source_material_id | string | 否 | 来源资料ID，空表示全部资料；来自资料列表（04 来源资料下拉） |
| category_code | string | 否 | 分类编码：`transport` / `attraction` / `route` / `food` / `hotel`，空表示全部分类 |
| publish_status | string | 否 | `待发布` / `已发布` / `已下架`，空表示全部状态 |
| keyword | string | 否 | 关键词，模糊匹配 `title` 或 `content`（T10），去首尾空格，≤100 字符 |
| page | int | 否 | 页码，默认 1 |
| pageSize | int | 否 | 每页条数，默认 10，最大 100 |

- **成功返回**（`code=0`）：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "page": 1,
    "pageSize": 10,
    "total": 5,
    "items": [
      {
        "unit_id": "unit_0001",
        "title": "浦东机场到市区交通",
        "source_material_id": "mat_0001",
        "source_material_title": "上海交通指南",
        "category_code": "transport",
        "category_name": "交通",
        "source_material_version": "v1",
        "publish_status": "待发布",
        "chunk_id": null,
        "updated_at": "2026-12-21T10:05:00+08:00",
        "latest_index_job": {
          "job_id": "job_0021",
          "job_type": "index",
          "status": "待执行",
          "error": null
        }
      },
      {
        "unit_id": "unit_0002",
        "title": "虹桥枢纽换乘说明",
        "source_material_id": "mat_0001",
        "source_material_title": "上海交通指南",
        "category_code": "transport",
        "category_name": "交通",
        "source_material_version": "v1",
        "publish_status": "已发布",
        "chunk_id": "chk_9f2a7c1e4b...",
        "updated_at": "2026-12-21T10:05:00+08:00",
        "latest_index_job": {
          "job_id": "job_0018",
          "job_type": "index",
          "status": "成功",
          "error": null
        }
      },
      {
        "unit_id": "unit_0004",
        "title": "西湖开放时间与游玩看点",
        "source_material_id": "mat_0002",
        "source_material_title": "西湖景点介绍",
        "category_code": "attraction",
        "category_name": "景点",
        "source_material_version": "v2",
        "publish_status": "待发布",
        "chunk_id": null,
        "updated_at": "2026-12-21T11:20:00+08:00",
        "latest_index_job": {
          "job_id": "job_0022",
          "job_type": "index",
          "status": "失败",
          "error": "Milvus 写入超时"
        }
      }
    ]
  }
}
```

- **说明**：
  - 默认 `pageSize=10`，按 `updated_at` 倒序；列表为空时 `items=[]`、`total=0`（前端展示空态）。
  - `latest_index_job` 取该单元最近一条 `job_type=index` 任务（无则 `null`）；前端据此在发布状态旁显示“索引任务：待执行 / 执行中 / 成功 / 失败（可重试）”轻提示（`失败` 时附“（可重试）”）；**该轻提示不是知识单元状态**。
  - `chunk_id` 待发布时为 `null`；已发布/已下架为发布时生成的片段 ID；列表前端按 T9 截断展示。
  - 按 `source_material_id` 筛选默认返回该资料全部版本的单元（含已下架旧版本，T11）。
- **错误码**：1001（参数校验失败，如 `page`/`pageSize` 非正整数、`publish_status` 不在 3 个枚举内、`category_code` 不在五类内、`keyword` 超长）、5002（业务库读取失败）。

### 4.2 知识单元详情

- **地址**：`/api/units/{unit_id}`
- **方法**：`GET`
- **路径参数**：`unit_id`（string，必填）。
- **成功返回**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "unit": {
      "unit_id": "unit_0001",
      "title": "浦东机场到市区交通",
      "content": "从浦东机场前往市区，可乘坐地铁 2 号线……",
      "category_code": "transport",
      "category_name": "交通",
      "publish_status": "待发布",
      "chunk_id": null,
      "breadcrumb": "上海交通指南 › 机场交通 › 浦东机场",
      "metadata": { "unit_id": "unit_0001", "category_code": "transport" },
      "source_material_id": "mat_0001",
      "source_material_title": "上海交通指南",
      "source_material_version": "v1",
      "source_section_id": "sec_0001",
      "source_locator": {
        "title_path": ["上海交通指南", "机场交通", "浦东机场"],
        "start_line": 3,
        "end_line": 12,
        "page": null
      },
      "section_title_path": ["上海交通指南", "机场交通", "浦东机场"],
      "published_at": null,
      "created_at": "2026-12-21T10:05:12+08:00",
      "updated_at": "2026-12-21T10:05:12+08:00"
    },
    "latest_index_job": {
      "job_id": "job_0021",
      "job_type": "index",
      "unit_id": "unit_0001",
      "material_id": "mat_0001",
      "material_version": "v1",
      "status": "待执行",
      "error": null,
      "elapsed_ms": null,
      "created_at": "2026-12-21T10:10:00+08:00",
      "finished_at": null
    }
  }
}
```

- **说明**：`source_locator` 字段口径待确认（数据实体 5.4/Q7），默认按总纲 D6 取标题路径 + 起止行号（PDF 可选时含 `page`）；`latest_index_job` 取该单元最近一条 `job_type=index` 任务（无则 `null`）；`section_title_path` 来自 `Section.title_path`（只读引用）；`chunk_id`、`published_at` 待发布时为 `null`。
- **错误码**：3001（知识单元不存在，404）、5002（业务库读取失败）。

### 4.3 发布知识单元

- **地址**：`/api/units/{unit_id}/publish`
- **方法**：`POST`
- **路径参数**：`unit_id`（string，必填）。
- **请求体**：无（空 JSON 或 `{}`）。
- **处理逻辑**：
  1. 校验 `unit_id` 存在（不存在 → 3001）。
  2. 校验 `publish_status = 待发布`（否则 → 3002；`已下架` 默认不允许重新发布，T5）。
  3. 校验该单元无进行中的 `job_type=index` 任务（`status ∈ {待执行, 执行中}`）；存在则返回 3004（T6，默认口径）。
  4. **不修改 `publish_status`（保持 `待发布`）、不写 `chunk_id`、不写 `published_at`**；调用模块 6 投递入口（默认 `submit_index_job(unit_id)`）写入 `ImportJob`：`job_type=index`、`material_id`、`material_version=source_material_version`、`unit_id`、`status=待执行`。
  5. 返回任务信息；后续由模块 6 Worker 执行嵌入、写 Milvus，成功后置 `已发布`、写 `chunk_id`、`published_at`。
- **成功返回**（`code=0`）：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "unit_id": "unit_0001",
    "publish_status": "待发布",
    "chunk_id": null,
    "job_id": "job_0021",
    "job_type": "index",
    "job_status": "待执行"
  }
}
```

- **说明**：响应中 `publish_status` 必须仍为 `待发布`、`chunk_id` 为 `null`（发布只投递索引任务，不虚报已发布）；同单元再次点击 [发布] 时若前一次任务已失败（`status=失败`），允许新建一条 `index` 任务重试（T7）；若前一次任务待执行/执行中，返回 3004。
- **错误码**：3001（知识单元不存在）、3002（当前状态不允许发布，如已发布/已下架）、3004（索引任务进行中）、5002（业务库写入失败）、5003（任务投递失败）。

### 4.4 下架知识单元

- **地址**：`/api/units/{unit_id}/unpublish`
- **方法**：`POST`
- **路径参数**：`unit_id`（string，必填）。
- **请求体**：无（空 JSON 或 `{}`）。
- **处理逻辑**：
  1. 校验 `unit_id` 存在（不存在 → 3001）。
  2. 校验 `publish_status = 已发布`（否则 → 3003）。
  3. 本模块 API 将 `publish_status` 置为 `已下架`，保留记录（不删除）；`chunk_id`、`published_at` 保留用于追溯；更新 `updated_at`/`updated_by`。
  4. 调用模块 6 投递入口 `submit_cleanup_job(unit_id)` 写清理任务：`ImportJob`（`job_type=index`、`unit_id`、`material_id`、`material_version`、`status=待执行`），由 Worker 按 `chunk_id` 删除 Milvus 对应向量行并清理查询缓存、嵌入缓存（T4）。
  5. 返回下架结果与清理任务信息；不等待 Worker 完成。
- **成功返回**（`code=0`）：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "unit_id": "unit_0002",
    "publish_status": "已下架",
    "chunk_id": "chk_9f2a7c1e4b...",
    "cleanup_job_id": "job_0025",
    "cleanup_job_type": "index",
    "cleanup_job_status": "待执行"
  }
}
```

- **说明**：下架后知识单元不可被用户端检索与引用（查询链过滤 `publish_status=已发布` 兜底，Milvus 向量由 Worker 删除）；清理由 Worker 异步执行，失败记录 `ImportJob.error` 并按模块 6 策略重试（T12）；本模块不新增“下架中/清理中”等状态。
- **错误码**：3001（知识单元不存在）、3003（当前状态不允许下架，如待发布/已下架）、5002（业务库写入失败）、5003（任务投递失败）。

### 4.5 供前端使用的辅助数据（只读引用，非本模块接口）

- 来源资料下拉选项：由模块 1 的 `GET /api/materials` 提供（或复用其列表数据）。
- 分类下拉选项：由模块 3 的 `GET /api/meta/categories` 提供（五类固定）。
- 来源资料跳转：模块 1 的 03 资料详情页（`admin.html` 内视图切换，带 `material_id`）。

## 5. 业务规则

### 5.1 校验规则

| 场景 | 校验 | 失败处理 |
| ---- | ---- | -------- |
| 列表筛选 | `publish_status` 只能是 `待发布` / `已发布` / `已下架` 之一或空；`category_code` 只能是五类之一或空；`page ≥ 1`；`1 ≤ pageSize ≤ 100`；`keyword` 去首尾空格后 ≤100 字符 | 1001，给出明确中文提示 |
| 详情 | `unit_id` 必须存在 | 3001，页面提示“知识单元不存在或已失效”，提供返回列表入口 |
| 发布 | `publish_status` 必须为 `待发布`；该单元无 `待执行`/`执行中` 的 `job_type=index` 任务 | 3002 / 3004 |
| 下架 | `publish_status` 必须为 `已发布` | 3003 |
| 关键词 | 对 `title`、`content` 模糊匹配（T10） | — |
| chunk_id 展示 | 待发布为空显示“—（空）”；已发布/已下架截断展示（T9） | — |

### 5.2 状态流转

**知识单元发布状态**（`KnowledgeUnit.publish_status`，仅 3 个值）：

```text
待发布 ──(管理员点击 [发布]：投递 index 任务)──▶ 待发布（chunk_id 仍为空）
待发布 ──(Worker 写入 Milvus 成功：置 已发布、写 chunk_id、published_at)──▶ 已发布
待发布 ──(Worker 写入 Milvus 失败：保持 待发布，ImportJob.error 记录原因，可重试)──▶ 待发布
已发布 ──(管理员点击 [下架] 并二次确认：置 已下架、投递清理任务)──▶ 已下架
已发布 ──(资料重新上传生成新版本，Worker 自动执行)──▶ 已下架
```

- `待发布 → 已发布` 只能由模块 6 Worker 在 Milvus 写入成功后置位；**模块 2 的发布接口不改变状态**。
- 索引失败时知识单元保持 `待发布`，管理端列表/详情按最近一条 `index` 任务显示“索引任务：失败（可重试）”；管理员可重新点击 [发布] 新建 `index` 任务重试。
- `已发布 → 已下架` 由管理员下架或“资料重新上传新版本时 Worker 自动下架”触发；下架后保留记录，`chunk_id`/`published_at` 保留；默认不允许从 `已下架` 再发布（T5）。
- 不新增“发布中”“索引中”“清理中”等状态；索引/清理进度与错误以 `ImportJob` 表达。

**发布流程**（本模块触发，执行分工见下）：

1. 管理员在 04 列表行或 05 详情页点击 [发布]（`待发布` 状态才显示该按钮）。
2. 前端调 `POST /api/units/{unit_id}/publish`；本模块 API 校验状态为 `待发布` 且无进行中索引任务 → 调用模块 6 `submit_index_job(unit_id)` 写入 `ImportJob`（`job_type=index`、`status=待执行`）→ 返回 `job_id`、`job_status=待执行`；**知识单元保持 `待发布`、`chunk_id` 为空**。
3. 前端刷新列表/详情，显示“索引任务：待执行”（后续轮询/刷新变为“执行中”）。
4. 导入 Worker（模块 6）取到任务：生成 `chunk_id`（内容哈希 + 文档版本 + 单元标识）→ Embedder 生成稠密 + 稀疏 VectorRecord → IndexWriter 写入 Milvus（过滤字段：`chunk_id`、`doc_id`、`unit_id`、`category_code`、`version`、`tenant`、`acl`、`published=true`、`model_name`、`model_version`）。
5. 写入成功：Worker 置 `publish_status=已发布`、写 `chunk_id`、记录 `published_at`，`ImportJob.status=成功`；此后用户端可检索，命中 `chunk_id` 可回查 KnowledgeUnit/TravelMaterial/Section 组装引用来源。
6. 写入失败：Worker 保持 `publish_status=待发布`，`ImportJob.status=失败`、`error` 记录可读原因（如“Milvus 写入超时”），不影响其他单元；管理员重新点击 [发布] 重试。

**下架流程**（本模块触发，执行分工见下）：

1. 管理员在 04 列表行或 05 详情页点击 [下架]（`已发布` 状态才显示该按钮）→ 前端弹出二次确认弹层（确认文案提示“下架后用户端不再检索与引用，记录保留”）。
2. 确认后调 `POST /api/units/{unit_id}/unpublish`；本模块 API 校验状态为 `已发布` → 将 `publish_status` 置为 `已下架`（保留记录，保留 `chunk_id`/`published_at`）→ 调用模块 6 投递入口 `submit_cleanup_job(unit_id)` 写清理任务（`ImportJob`，`job_type=index`、`status=待执行`）→ 返回。
3. 导入 Worker（模块 6）取到清理任务：按 `chunk_id` 从 Milvus 删除对应向量行；清理查询缓存、嵌入缓存中对应条目；`ImportJob.status=成功`。
4. 下架后用户端不再检索与引用；历史问答记录中的引用来源仍可通过 `chunk_id` 回查历史单元详情（保留展示用文本）。
5. 清理失败：`ImportJob.status=失败`、`error` 记录原因，知识单元保持 `已下架`，按模块 6 策略重试；查询链仍以 `publish_status=已发布` 过滤兜底。

**ImportJob 状态**（仅 4 个值，本模块只读）：`待执行 → 执行中 → 成功 / 失败`。失败记录 `error`，可重试（默认：新建同类型任务重试，数据实体 Q13）。

### 5.3 异常处理

| 异常场景 | 处理 |
| -------- | ---- |
| 列表筛选无结果 | 返回 `items=[]`、`total=0`；04 列表区显示空态（暂无符合条件的知识单元，可调整筛选条件） |
| 知识单元不存在（详情/发布/下架） | 返回 3001；页面提示“知识单元不存在或已失效”，提供返回知识单元列表入口 |
| 非 `待发布` 点击发布 | 返回 3002；页面提示“当前状态不可发布，请刷新后重试”并刷新列表/详情 |
| 非 `已发布` 点击下架 | 返回 3003；页面提示“当前状态不可下架，请刷新后重试”并刷新列表/详情 |
| 已有待执行/执行中的索引任务再次发布 | 返回 3004；页面提示“索引任务进行中，请稍候”；前端发布按钮置灰防重复点击 |
| 索引写入失败（Worker 侧） | 知识单元保持 `待发布`，`ImportJob.status=失败`、`error` 记录原因；列表/详情行内显示“索引任务：失败（可重试）”；管理员重新点击 [发布] 重试，不阻断其他单元 |
| 索引执行中 | 知识单元保持 `待发布`；行内显示“索引任务：执行中”；页面可刷新/轮询查看；不阻塞管理端其他操作 |
| 下架清理失败（Worker 侧） | 知识单元保持 `已下架`（用户端已不可检索）；`ImportJob.error` 记录原因；按模块 6 重试策略处理，不新增状态 |
| 业务库写入失败 | 返回 5002，页面提示“保存失败，请重试” |
| 任务投递失败（写 `ImportJob` 失败） | 返回 5003，页面提示“任务提交失败，请重试”；发布场景状态保持 `待发布`（未变更）；下架场景状态已置 `已下架`，页面提示“下架成功，清理任务提交失败，可稍后重试”（T12） |
| 服务异常/加载失败 | 列表页显示错误态 + [重试]；加载中显示骨架占位 |
| 并发重复提交 | 前端 [发布]/[下架] 请求中置灰防重复；接口层按状态校验 + 3004 防重（T6）；不新增状态枚举 |

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 前端 | `rag/static/admin.html`（04～05 视图） | 管理端静态页（与模块 1 共用同一文件）：本模块负责其中的 04 知识单元列表页、05 知识单元详情页两个视图及其 CSS/JS；**不动 01～03 资料管理视图**；原生 HTML/CSS/JS 同页内联，不新增独立静态文件 |
| 后端 | `rag/api/routes_unit.py` | 4 个接口：列表、详情、发布、下架；只做协议转换、参数校验、状态校验、调用模块 6 投递入口与仓储；请求/响应模型（Pydantic）可定义在本文件或同目录 `schemas_unit.py`（并入本模块 owner） |
| 测试 | `tests/test_routes_unit.py` | 4 个接口的参数校验、成功路径、错误码（1001/3001/3002/3003/3004/5002/5003）、状态初值（发布后保持 `待发布`、`chunk_id` 为空）单测 |
| 测试 | `tests/test_unit_rules.py` | 发布/下架业务规则单测（仅待发布可发布、仅已发布可下架、重复发布拦截、下架保留记录、任务投递参数 `job_type=index`/`status=待执行`、worker 成功后置已发布由模块 6 验收配合） |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/orchestration/import_pipeline.py`（`submit_index_job`/`submit_cleanup_job` 投递入口、index 任务执行、嵌入/写 Milvus/置已发布/清理向量） | 模块 6 离线导入链 | 本模块只调用投递入口，不修改 index 任务执行实现；`submit_cleanup_job` 同属模块 6（以模块 6 Spec 为准） |
| `rag/components/embedder.py`、`index_writer.py` | 模块 6 | 嵌入与写入 Milvus 执行 |
| `rag/infra/biz_repo.py`（`KnowledgeUnit`/`ImportJob`/`TravelMaterial`/`Section` 仓储方法） | 模块 8 | 本模块调用仓储方法，不直接写 SQL |
| `rag/infra/vector_store.py`、`cache.py` | 模块 8 | Milvus 向量删除与缓存清理（由模块 6 Worker 调用） |
| `rag/infra/config.py`、`logging.py` | 模块 8 | 配置项与日志 |
| `rag/contracts/models.py`（Chunk、VectorRecord 等）、`rag/contracts/protocols.py` | 模块 8 | 契约对象；本模块不修改契约定义 |
| `rag/api/app.py` | 模块 8/3 | 应用组装、路由挂载、静态托管；本模块注册 `routes_unit` 路由 |
| `rag/api/routes_material.py`、`rag/api/routes_meta.py` | 模块 1/3 | 资料列表（来源资料下拉、来源资料跳转）与分类接口 |
| `rag/static/admin.html`（01～03 资料管理视图） | 模块 1 | 本模块不改动资料管理视图的 HTML/JS |
| `rag/static/index.html`、`rag/static/qa.html` | 模块 3/4 | 用户端页面 |
| `3_概要设计/*.md`、`1_PRD/*.md`、`2_原型图/*` | 文档/原型 | 本模块不改；如需回写另开文档变更 |

## 7. 验收标准

### 7.1 页面验收（对照 2_原型图/后台管理页面/04～05 与 PRD 5.1.2）

- [ ] 04 知识单元列表页：筛选区含来源资料下拉、分类（五类固定）、发布状态（全部状态 / 待发布 / 已发布 / 已下架）、关键词（标题 / 内容）；[查询] 按条件刷新列表，[重置] 清空条件。
- [ ] 04 列表列含：编号（`unit_id`）、标题、来源资料、分类、版本、发布状态、更新时间、`chunk_id`、操作；`chunk_id` 为空显示“—（空）”。
- [ ] 04 发布状态旁展示行内“索引任务：待执行 / 执行中 / 成功 / 失败（可重试）”轻提示（取自最近一条 `job_type=index` 任务）；不出现“发布中”“索引中”等状态字样。
- [ ] 04 行操作按状态：待发布 → [发布]、[查看]；已发布 → [下架]、[查看]；已下架 → [查看]；[发布]/[下架] 留在当前页，来源资料列名称可点击跳 03 资料详情页。
- [ ] 04 分页区展示总数与上一页/下一页；无结果时展示空态；加载中展示加载态；接口异常展示错误态与 [重试]。
- [ ] 04/05 无新增、编辑、删除按钮。
- [ ] 05 知识单元详情页页头只有：[← 返回知识单元列表] + 按状态只显示一个（待发布 → [发布]；已发布 → [下架]；已下架 → 无发布/下架按钮）；发布与下架不同时出现。
- [ ] 05 基本信息展示：编号、标题、分类、发布状态、来源资料、来源版本（仅一处）、来源资料ID、来源 Section、原文定位信息、单元 ID、`chunk_id`、发布时间（`published_at`）、更新时间、面包屑。
- [ ] 05 知识内容区展示 `content` 正文（只读）；来源资料与原文定位区展示来源资料、Section 与标题路径/行号/页码；来源资料可点击跳 03 资料详情页。
- [ ] 05 点击 [下架] 先弹出二次确认弹层，确认后才调用下架接口。
- [ ] 05 来源版本只出现一处，不在其他区块重复展示。

### 7.2 接口验收

- [ ] `GET /api/units`：支持 `source_material_id`、`category_code`、`publish_status`、`keyword`、`page`、`pageSize` 全部筛选；返回 `page/pageSize/total/items`，字段与 4.1 一致；每项含 `latest_index_job`（无则 `null`）；无匹配返回空数组。
- [ ] `GET /api/units/{unit_id}`：返回 `unit`（含 `content`、`source_locator`、`breadcrumb`、`published_at` 等）与 `latest_index_job`；不存在的 `unit_id` 返回 3001。
- [ ] `POST /api/units/{unit_id}/publish`：合法请求返回 `code=0`，`publish_status="待发布"`、`chunk_id=null`、`job_type="index"`、`job_status="待执行"`，并写入一条 `ImportJob`（`job_type=index`、`status=待执行`、`unit_id`、`material_id`、`material_version=source_material_version`）；**不修改 `publish_status`、`chunk_id`、`published_at`**。
- [ ] 发布接口对已发布/已下架单元返回 3002；对不存在单元返回 3001；存在待执行/执行中索引任务时返回 3004。
- [ ] `POST /api/units/{unit_id}/unpublish`：合法请求（仅已发布）返回 `code=0`、`publish_status="已下架"`，记录保留、`chunk_id`/`published_at` 保留，并投递清理任务（`job_type=index`、`status=待执行`）；对不存在/待发布/已下架单元分别返回 3001/3003/3003。
- [ ] Worker 写入 Milvus 成功后（模块 6 验收配合）：该单元 `publish_status="已发布"`、`chunk_id` 非空、`published_at` 有值，`ImportJob.status="成功"`；写入失败时 `publish_status` 仍为 `待发布`、`ImportJob.status="失败"`、`error` 非空，可重新发布重试。
- [ ] 下架后（模块 6 验收配合）：Milvus 对应 `chunk_id` 向量行被删除、缓存已清理，用户端不再检索与引用该单元。

### 7.3 状态与规则验收

- [ ] 知识单元发布状态只出现：待发布 / 已发布 / 已下架；不存在“发布中”“索引中”“清理中”等其他状态枚举。
- [ ] ImportJob 状态只出现：待执行 / 执行中 / 成功 / 失败；`job_type` 只出现 `parse` / `index`。
- [ ] 点击 [发布] 后接口返回瞬间，知识单元状态仍为 `待发布`、`chunk_id` 为空；仅 Worker 写入 Milvus 成功后才变为 `已发布`。
- [ ] 索引失败保持 `待发布`，行内提示“索引任务：失败（可重试）”，重新点击 [发布] 新建 index 任务重试。
- [ ] 下架仅从 `已发布` 发起，必须二次确认；下架后记录保留、不可被用户端检索与引用。
- [ ] 已下架单元默认不提供重新发布入口（T5）。
- [ ] 知识单元不提供新增、编辑、删除入口；分类固定五类，无子分类。
- [ ] 资料重新上传生成新版本后，旧版本已发布单元自动下架（模块 6 执行，本模块列表可查到 `已下架` 旧单元）；新解析单元为 `待发布`。

### 7.4 数据与边界验收

- [ ] KnowledgeUnit 字段与数据实体 5.4 一致（含 `unit_id`、`title`、`content`、`category_code`、`source_material_id`、`source_section_id`、`source_locator`、`source_material_version`、`publish_status`、`chunk_id`、`breadcrumb`、`metadata`、`published_at` 及公共审计字段）。
- [ ] `chunk_id` 规则符合总纲 6.4：内容哈希 + 文档版本 + 单元标识；待发布为空；发布并写入索引成功后生成；含版本号，新旧版本不冲突。
- [ ] ImportJob 记录字段与数据实体 5.5 一致（`job_id/job_type/material_id/material_version/unit_id/status/progress/error/started_at/finished_at/elapsed_ms/retry_count/created_at/updated_at`）；index 任务 `unit_id` 非空。
- [ ] 所有代码（含本模块新增的接口、schema、前端 JS）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.5 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 切分粒度（PRD #8）确认后回写本 Spec 与模块 6 Spec。
- [ ] T3 `submit_index_job` 入口名称/签名与模块 6 Spec 对齐后回写。
- [ ] T4 下架清理任务表达方式（`job_type=index` 清理任务）与 T12 清理失败重试策略确认后回写本 Spec 与模块 6 Spec。
- [ ] T5 已下架是否可重新发布、T6 重复发布口径、T7 索引失败重试方式、T11 来源资料筛选是否含历史版本确认后回写本节与数据实体设计（Q13）。
- [ ] T8 Milvus 稀疏/BM25（C4）确认后由模块 6/8 回写。
