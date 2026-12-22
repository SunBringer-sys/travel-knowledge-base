# 旅游知识库 · 资料管理 SPEC

> 版本：v1.1（2026-12-21 评审修正）
> 所属模块：模块 1（管理端 01～03 页）
> 依据：`1_PRD/旅游知识库PRD.md` 5.1.1、`3_概要设计/数据实体设计.md` 5.1/5.2/5.3/5.4/5.5、`3_概要设计/旅游知识库概要设计总纲.md` 3.3/3.4/4.1/5.2/7.4/10.1、`2_原型图/后台管理页面/01～03`、`5_各个模块的文档/0_模块Spec拆分清单.md`

## 0. 文档说明

### 0.1 模块目标（对应 PRD 5.1.1）

完成管理端「旅游资料管理」：按五类分类上传旅游资料、列表筛选与分页查看、资料详情查看（含解析任务状态与解析后的知识单元列表），并支持对同一资料重新上传生成新版本（版本号递增）。**不提供资料删除、替换（原地覆盖）与编辑**。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md）

> 管理端登录扩展（后续扩展，详见 `5_各个模块的文档/10_管理端登录与数据隔离/…-SPEC.md`）：本模块 4 个接口 `/api/materials*` 均需登录（未登录 HTTP 401 统一错误响应 `{code:401,...,data:null}`）；列表按当前用户 `tenant_id` 过滤（`super_admin` 看全部），`total` 同口径；详情/重新上传访问非本租户资料返回 404（`2004`，与资料不存在一致，不暴露存在性）；上传资料的 `tenant` 取当前用户 `tenant_id`，写操作 `created_by/updated_by` 记录当前用户名。

- 状态枚举不新增：
  - 资料解析状态 `TravelMaterial.parse_status`：`待解析` / `解析中` / `解析完成` / `解析失败`（仅这 4 个值）。
  - 知识单元发布状态 `KnowledgeUnit.publish_status`：`待发布` / `已发布` / `已下架`（本模块只读展示，不写）。
  - `ImportJob.status`：`待执行` / `执行中` / `成功` / `失败`；`ImportJob.job_type`：`parse` / `index`。
- 解析进度、失败原因、耗时由 `ImportJob` 任务表达，不新增资料状态枚举，不在界面使用“发布中/索引中”等字样。
- 重新上传规则（已拍板，PRD 9.1、数据实体 5.2）：同一资料重新上传生成新版本 `v1 → v2` 递增；旧版本记录保留不删；旧版本已发布的知识单元自动下架（保留记录）；新版本解析出的知识单元默认 `待发布`。
- 拒答不展示引用：属于模块 4/5 的问答链路规则（`Answer.abstained=true` 时不展示引用来源区），本模块不涉及。
- 发布规则（属模块 2）：发布只投递索引任务，Milvus 写入成功才置 `已发布` 并生成 `chunk_id`；本模块不执行发布/下架。
- 分类固定五类 `transport`（交通）/ `attraction`（景点）/ `route`（线路）/ `food`（美食）/ `hotel`（酒店），不设子分类；分类预置由模块 8 初始化，本模块只引用。
- 资料格式：Markdown（`.md`）为主，PDF 可选（默认关闭，待确认 C6）。
- 本模块只负责资料管理相关的 API、页面与触发器；**实际解析/分块/嵌入/建索引由模块 6 离线导入链（Worker 进程）执行**；`infra/*` 数据访问归模块 8。

### 0.3 适用范围

- 页面：`rag/static/admin.html` 中的 3 个页面/视图——01 旅游资料列表页、02 资料上传页、03 资料详情页。
- 接口：`/api/materials` 系列 4 个接口（上传、列表、详情、重新上传）。
- 数据实体：TravelMaterial（读写）、ImportJob（只读，parse 任务展示）、Section（只读引用）、KnowledgeUnit（只读展示）、KnowledgeCategory（只读引用）。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.1.1、7.1、9.1、9.2） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.1～5.5、6.1 Document、7 枚举） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.3、3.4、4.1、5.2.1、5.2.4、5.2.5、7.4） |
| 原型 | `2_原型图/后台管理页面/01-旅游资料列表页.pen`、`02-资料上传页.pen`、`03-资料详情页.pen` |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 资料切分粒度与知识单元字段（PRD 9.2 #8） | 不决定切分细节，本模块只展示解析生成的知识单元；默认按总纲 D5：结构感知分块、300~600 token、重叠 10%~15%，可配置；知识单元字段按数据实体 5.4 | PRD 9.2 #8；数据实体 Q5 |
| T2 | 资料格式支持范围（PRD 9.2 #7、#16；总纲 C6） | 默认仅接收 `.md`（Markdown）；PDF 开关 `material.allow_pdf=false`，开启后接收 `.pdf`；不做图片类资料解析 | PRD 9.2 #7/#16；总纲 C6 |
| T3 | 上传文件大小上限（未拍板） | 默认 10 MB（`material.max_file_size_mb=10`，可配置） | 新增默认值 |
| T4 | 解析进度取值为百分比还是阶段（数据实体 5.2 `parse_progress` 说明） | 默认取整数百分比 0~100（`ImportJob.progress`） | 数据实体 5.2 |
| T5 | 新版本资料的存储方式：同一 `material_id` 多版本行 vs 新 `material_id`（总纲 D2 “新增一条或更新当前版本”；数据实体 5.2 主键为单列 `material_id`） | 默认 `material_id` 不变、`version` 递增，同一资料以 `(material_id, version)` 定位版本记录、旧版本记录保留；数据实体 5.2 主键说明需同步为“`material_id` 逻辑主键 + `version` 区分版本” | 总纲 D2、数据实体 5.2（待确认） |
| T6 | 重新上传时是否允许修改资料名称/分类/说明 | 默认不允许，仅替换文件；标题/分类/说明沿用原资料 | 未拍板，默认值 |
| T7 | 资料样例（PRD 9.2 #2；总纲 C7） | 页面示例数据为占位，待真实资料样例提供 | PRD 9.2 #2；总纲 C7 |
| T8 | 解析失败后重试方式（数据实体 Q13、总纲 5.2.5） | 默认：重新上传生成新版本触发重新解析；不提供“原地重试解析”按钮 | 数据实体 Q13；总纲 5.2.5 |

---

## 1. 模块目标

1. 提供五类旅游资料的上传入口：选择分类（五类固定）、填写资料名称与说明、上传 Markdown 文件（PDF 可选），上传后创建 `TravelMaterial`（`parse_status=待解析`）并投递 `ImportJob`（`job_type=parse`，`status=待执行`），由导入 Worker 异步解析。
2. 提供资料列表：按资料名称关键词、分类、解析状态、更新时间区间筛选；分页展示资料名称、分类、格式、大小、版本、解析状态、更新时间与操作入口。
3. 提供资料详情：展示基本信息、解析任务状态（`ImportJob`：状态/进度/失败原因/耗时）与解析后生成的知识单元列表（只读，可跳知识单元详情）。
4. 提供重新上传入口：对同一资料重新上传文件，生成新版本 `v1 → v2`（旧版本记录保留），并触发旧版本已发布知识单元自动下架、新版本重新解析。
5. 解析失败时展示失败原因（`parse_error` / `ImportJob.error`），支持重新上传重新解析。

**非目标**：资料删除、资料替换（原地覆盖）、资料编辑、知识单元新增/编辑/删除、发布/下架操作（属模块 2）、实际解析与分块执行（属模块 6）、分类与用户权限维护（属模块 8）。

## 2. 页面范围（2_原型图/后台管理页面/01～03；实现于 `rag/static/admin.html`）

| 页面 | 区块 | 字段/元素 | 操作与跳转 |
| ---- | ---- | --------- | ---------- |
| 01 旅游资料列表页 | 筛选区 | 资料名称关键词输入；分类下拉（全部分类 / 交通 / 景点 / 线路 / 美食 / 酒店）；解析状态下拉（全部状态 / 待解析 / 解析中 / 解析完成 / 解析失败）；更新时间起止日期；[查询]、[重置] | [查询] 带条件刷新列表；[重置] 清空条件并重新查询 |
| 01 | 列表区 | 列：资料名称、分类、格式、大小、版本、解析状态、更新时间、操作；解析失败行在状态列下显示失败原因；解析中行显示进度（来自 ImportJob）；分页（总数、上一页/页码/下一页）；空态（暂无符合条件的资料，提示可点击 [+ 上传资料]）；加载态（骨架占位，按钮置灰）；错误态（加载失败 + [重试]） | 页头 [+ 上传资料] → 02 资料上传页；行操作 [查看详情] → 03 资料详情页 |
| 02 资料上传页 | 表单区 | 资料分类 *（单选五类）；资料名称 *；资料说明（选填）；上传文件 *（点击选择/拖拽，显示已选文件名；提示“支持 .md，PDF 可选”）；[提交]、[取消] | [提交] 调上传接口；成功后显示“上传成功 → 已创建解析任务”，当前解析状态 `待解析（import_job：待执行）`，提供 [查看资料详情] → 03 与 [返回资料列表] → 01；[取消]/[返回资料列表] → 01；校验失败显示对应提示（未选择文件/格式不支持/未选择分类/名称为空） |
| 02 | 提示区 | 解析失败时资料详情页可见（本页仅提示错误文案；页头使用统一页头，无重复页头） | — |
| 03 资料详情页 | 页头 | 标题（资料名称）+ 解析状态标签；操作：[← 返回资料列表]、[重新上传（生成新版本）]（仅此一处） | 返回 01；[重新上传（生成新版本）] → 02 资料上传页（带 `material_id` 与重新上传标识，提交时走重新上传接口） |
| 03 | 基本信息 | 资料名称、资料ID、分类、版本、文件格式、文件大小、原始文件名（`file_name`）、解析状态、解析完成时间（`parsed_at`）、更新时间、资料说明 | 只读 |
| 03 | 解析任务区 | 解析任务 `import_job`（类型=parse）、任务状态（`待执行`/`执行中`/`成功`/`失败`）、进度、耗时、失败原因（`parse_error`/`ImportJob.error`） | 只读；解析中页面可刷新 |
| 03 | 解析结果（知识单元列表） | 列：编号、标题、分类、发布状态、更新时间、chunk_id、操作；顶部统计“共 N 个：待发布 x / 已发布 y / 已下架 z”；[查看详情] → 05 知识单元详情页；[查看全部知识单元 →] → 04 知识单元列表页（带入来源资料筛选） | 只读（发布/下架在模块 2 做） |
| 03 | 状态示例（页面标注区） | 解析中（解析状态：解析中，进度 60%，来自 ImportJob 执行中）；解析失败（解析状态：解析失败，失败原因）；重新上传后（版本 v1 → v2，旧版本已发布单元自动下架保留记录，新解析单元待发布） | 说明性内容 |

**页面间跳转**：01 →[+ 上传资料]→ 02 →[提交成功/查看资料详情]→ 03 →[查看全部知识单元]→ 04（模块 2）；03 →[查看详情]→ 05（模块 2）；02/03 →[返回]→ 01。

## 3. 数据实体

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准，本模块不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 TravelMaterial 旅游资料（本模块读写）

- 读写字段：`material_id`（PK，系统生成，如 `mat_0001`）、`title`、`category_code`、`description`、`source`、`file_name`、`file_format`、`file_size`、`file_path`、`tenant`、`acl`、`version`、`parse_status`、`parse_error`、`parse_progress`、`parsed_at`、公共审计字段（`created_by/created_at/updated_by/updated_at/is_deleted`）。
- 默认值：`tenant="default"`、`acl=["public"]`（总纲 D1）；`version="v1"`（上传）/ 递增（重新上传）；`parse_status="待解析"`；`created_by/updated_by="system"`（本期无登录，数据实体设计 2.2）。
- 枚举：`parse_status` 仅 `待解析` / `解析中` / `解析完成` / `解析失败`。

### 3.2 ImportJob 导入任务（本模块只读：解析任务展示）

- 使用字段：`job_id`、`job_type`（`parse`/`index`）、`material_id`、`material_version`、`unit_id`（parse 任务为空）、`status`（`待执行`/`执行中`/`成功`/`失败`）、`progress`、`error`、`started_at`、`finished_at`、`elapsed_ms`、`retry_count`、`created_at`、`updated_at`。
- 本模块只读取 `job_type=parse` 且 `material_id`、`material_version` 对应的任务；**本模块不直接写 `ImportJob`**，通过模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务；`ImportJob` 的创建/更新归模块 6。

### 3.3 Section 章节（本模块只读，解析产物）

- 只读字段：`section_id`、`doc_id`、`title_path`、`page`、`text`、`seq_no`、`source_material_version`；由模块 6 在解析时生成。

### 3.4 KnowledgeUnit 知识单元（本模块只读）

- 展示字段：`unit_id`、`title`、`category_code`、`publish_status`、`chunk_id`、`updated_at`、`source_material_id`、`source_material_version`。
- 本模块不写入 `publish_status`、`chunk_id`（属模块 2、6）。

### 3.5 KnowledgeCategory 知识分类（只读引用）

- 引用 `code`、`name`、`description`、`sort_order`；五类固定、无子分类、无启停。

### 3.6 引用关系

- `TravelMaterial.category_code → KnowledgeCategory.code`
- `Section.doc_id → TravelMaterial.material_id`（配 `source_material_version` 定位版本）
- `KnowledgeUnit.source_material_id → TravelMaterial.material_id`
- `ImportJob.material_id → TravelMaterial.material_id`；`ImportJob.material_version` 对齐 `TravelMaterial.version`
- Document 契约与 TravelMaterial 合一：`Document.doc_id = TravelMaterial.material_id`，`source/tenant/acl/version` 保留在 TravelMaterial。

## 4. 接口约定

> 通用约定（总纲 7.4）：统一响应 `{code, message, data}`；错误码按域：`1xxx` 参数校验、`2xxx` 资料/解析、`3xxx` 知识单元、`4xxx` 问答、`5xxx` 存储/模型依赖。分页返回 `page`、`pageSize`、`total`、`items`。本期无登录鉴权（局域网/本地部署）。

### 4.1 上传资料

- **地址**：`/api/materials/upload`
- **方法**：`POST`
- **Content-Type**：`multipart/form-data`
- **参数**：

| 参数 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| category_code | string | 是 | 五类之一：`transport` / `attraction` / `route` / `food` / `hotel`（参数名即“分类”） |
| title | string | 是 | 资料名称，1~100 字 |
| description | string | 否 | 资料说明，0~500 字 |
| file | file | 是 | 资料文件；默认接受 `.md`（`file_format=".md"`），PDF 可选（`allow_pdf=true` 时接受 `.pdf`） |

- **成功返回**（`code=0`）：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "material_id": "mat_0001",
    "version": "v1",
    "title": "上海交通指南",
    "category_code": "transport",
    "file_name": "shanghai_transport_guide.md",
    "file_format": ".md",
    "file_size": 12697,
    "parse_status": "待解析",
    "job_id": "job_0001",
    "job_type": "parse",
    "job_status": "待执行",
    "created_at": "2026-12-21T10:05:00+08:00"
  }
}
```

- **错误码**：

| 错误码 | 说明 |
| ------ | ---- |
| 1001 | 参数校验失败（缺少必填项/字段超长/分类不在五类内） |
| 1002 | 未选择上传文件 |
| 2001 | 文件格式不支持（仅支持 .md；PDF 可选） |
| 2002 | 文件为空或超出大小上限（默认 10 MB） |
| 2003 | 文件编码无法识别（仅接受 UTF-8 文本） |
| 5001 | 文件存储（MinIO）写入失败 |
| 5002 | 业务库写入失败 |
| 5003 | 任务投递失败（`submit_parse_job` 写 ImportJob 失败；与模块 2/6 一致） |

- **说明**：上传成功后 `parse_status=待解析`，本模块不直接写 `ImportJob`，通过模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务（`job_type=parse`、`status=待执行`、`material_id`、`material_version=v1`）；投递失败（写 `ImportJob` 抛异常）返回 `5003`。**本模块不把状态置为“解析中”**；解析中/完成/失败由 Worker 后续更新。

### 4.2 资料列表

- **地址**：`/api/materials`
- **方法**：`GET`
- **查询参数**：

| 参数 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| name | string | 否 | 资料名称关键词（模糊匹配 title） |
| category_code | string | 否 | 分类编码，空表示全部分类 |
| parse_status | string | 否 | `待解析` / `解析中` / `解析完成` / `解析失败`，空表示全部状态 |
| updated_from | string | 否 | 更新时间起（ISO 8601，含） |
| updated_to | string | 否 | 更新时间止（ISO 8601，含） |
| page | int | 否 | 页码，默认 1 |
| pageSize | int | 否 | 每页条数，默认 10，最大 100 |

- **成功返回**：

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
        "material_id": "mat_0001",
        "title": "上海交通指南",
        "category_code": "transport",
        "category_name": "交通",
        "file_format": ".md",
        "file_size": 12697,
        "version": "v1",
        "parse_status": "解析完成",
        "parse_error": null,
        "parse_progress": 100,
        "updated_at": "2026-12-21T10:05:00+08:00"
      },
      {
        "material_id": "mat_0002",
        "title": "西湖景点介绍",
        "category_code": "attraction",
        "category_name": "景点",
        "file_format": ".md",
        "file_size": 8294,
        "version": "v2",
        "parse_status": "解析失败",
        "parse_error": "文件编码无法识别",
        "parse_progress": null,
        "updated_at": "2026-12-20T16:30:00+08:00"
      }
    ]
  }
}
```

- **说明**：默认 `pageSize=10`；列表为空时 `items=[]`、`total=0`（前端展示空态）；`parse_error` 仅解析失败时返回；`parse_progress` 用于解析中行显示进度（来自 ImportJob.progress）。
- **错误码**：1001（参数校验失败，如 page/pageSize 非正整数、parse_status 不在枚举内）、5002（业务库读取失败）。

### 4.3 资料详情

- **地址**：`/api/materials/{material_id}`
- **方法**：`GET`
- **路径参数**：`material_id`（string，必填）；可选查询参数 `version`（默认当前最新版本）。
- **成功返回**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "material": {
      "material_id": "mat_0001",
      "title": "上海交通指南",
      "category_code": "transport",
      "category_name": "交通",
      "description": "上海市内交通与机场往返说明",
      "file_name": "shanghai_transport_guide.md",
      "file_format": ".md",
      "file_size": 12697,
      "version": "v1",
      "parse_status": "解析完成",
      "parse_error": null,
      "parse_progress": 100,
      "parsed_at": "2026-12-21T10:05:12+08:00",
      "updated_at": "2026-12-21T10:05:12+08:00"
    },
    "latest_parse_job": {
      "job_id": "job_0001",
      "job_type": "parse",
      "material_version": "v1",
      "status": "成功",
      "progress": 100,
      "error": null,
      "elapsed_ms": 12000,
      "started_at": "2026-12-21T10:05:00+08:00",
      "finished_at": "2026-12-21T10:05:12+08:00"
    },
    "unit_summary": { "total": 12, "待发布": 3, "已发布": 8, "已下架": 1 },
    "units": [
      {
        "unit_id": "unit_0001",
        "title": "浦东机场到市区交通",
        "category_code": "transport",
        "publish_status": "待发布",
        "chunk_id": null,
        "updated_at": "2026-12-21T10:05:12+08:00"
      }
    ]
  }
}
```

- **说明**：`material` 不存在返回 `code=2004`（404）；`latest_parse_job` 取该资料当前版本最近一条 `job_type=parse` 任务（无则 `null`）；`units` 返回该资料当前版本解析出的知识单元（默认前 50 条，`unit_summary` 为全量统计；完整列表通过模块 2 的 `/api/units?source_material_id=...` 查看）。
- **错误码**：2004（资料不存在）、5002（业务库读取失败）。

### 4.4 重新上传资料（生成新版本）

- **地址**：`/api/materials/{material_id}/reupload`
- **方法**：`POST`
- **Content-Type**：`multipart/form-data`
- **路径参数**：`material_id`（必填）。
- **参数**：

| 参数 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| file | file | 是 | 新版本资料文件（格式校验同 4.1：默认 `.md`，PDF 可选） |

- **成功返回**：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "material_id": "mat_0001",
    "version": "v2",
    "previous_version": "v1",
    "parse_status": "待解析",
    "job_id": "job_0012",
    "job_type": "parse",
    "job_status": "待执行"
  }
}
```

- **说明**：同一 `material_id` 下 `version` 递增（`v1 → v2`）；旧版本记录保留；新版本 `parse_status=待解析`，并通过模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务（`job_type=parse`、`status=待执行`）。旧版本已发布知识单元自动置 `已下架`、删除旧版本向量、清理缓存，以及新版本解析生成待发布知识单元，均由导入 Worker（模块 6）异步执行；本接口不等待其完成，也不在响应中虚报结果。
- **错误码**：2004（资料不存在）、2001/2002/2003（文件格式/大小/编码校验失败，同 4.1）、1002（未选择文件）、5001/5002/5003（存储/业务库/任务投递失败）。

### 4.5 供前端使用的辅助数据（只读引用，非本模块接口）

- 分类下拉选项：由模块 3 的 `GET /api/meta/categories` 提供（五类固定）。
- 知识单元详情/列表：模块 2 的 `/api/units` 系列接口。

## 5. 业务规则

### 5.1 校验规则

| 场景 | 校验 | 失败处理 |
| ---- | ---- | -------- |
| 分类 | 必须为五类之一（`transport/attraction/route/food/hotel`），固定无子分类 | 1001，提示“请选择资料分类（交通/景点/线路/美食/酒店）” |
| 资料名称 | 必填、去首尾空格后非空、≤100 字符 | 1001，提示“请输入资料名称” |
| 资料说明 | 选填，≤500 字符 | 1001 |
| 上传文件 | 必填；扩展名默认仅 `.md`（`allow_pdf=false` 时拒绝 `.pdf`；开关打开后接受 `.pdf`）；大小 ≤ 默认 10 MB；内容为 UTF-8 可解码的非空文本 | 1002/2001/2002/2003，给出明确中文提示 |
| 重新上传 | `material_id` 必须存在；新文件校验同上 | 2004 或 2001/2002/2003 |
| 列表筛选 | `parse_status` 只能是 4 个枚举值之一或空；`page ≥ 1`；`1 ≤ pageSize ≤ 100`；日期范围起 ≤ 止 | 1001 |
| 分类和名称/格式大小展示 | `file_format` 取扩展名（`.md`/`.pdf`）；`file_size` 以字节存储，前端展示为 KB/MB | — |

### 5.2 状态流转

**资料解析状态**（`TravelMaterial.parse_status`，仅 4 个值）：

```text
上传成功 ──▶ 待解析 ──(Worker 取任务)──▶ 解析中 ──(解析成功)──▶ 解析完成
                                        └──(解析失败)──▶ 解析失败 ──(重新上传新版本)──▶ 待解析 …
```

- 上传/重新上传成功：由本模块 API 将新版本记录置 `待解析`，并调用模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务（`job_type=parse`、`status=待执行`）；本模块不直接写 `ImportJob`。
- `待解析 → 解析中`：由导入 Worker（模块 6）取到任务后置位。
- `解析中 → 解析完成`：Worker 解析出 `Section` 与 `KnowledgeUnit`（默认 `待发布`）后置位，记录 `parsed_at`。
- `解析中 → 解析失败`：Worker 记录 `parse_error`（可读原因，如“文件编码无法识别”）。
- 解析失败后：管理员重新上传（4.4/5.2 重新上传流程）→ 生成新版本，新版本重新走 `待解析 → 解析中 → …`；旧版本记录保留不删。

**重新上传（版本 `v1 → v2`）流程**（本模块触发，执行分工见下）：

1. 管理员在 03 资料详情页点击 [重新上传（生成新版本）] → 进入 02 上传页（带 `material_id`）。
2. 管理员选择新文件并提交 → 调 `POST /api/materials/{material_id}/reupload`。
3. 本模块 API：校验 → 写新版本 `TravelMaterial`（`version=v2`、`parse_status=待解析`；旧版本记录保留）→ 调用模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务（待执行）→ 返回。
4. 导入 Worker（模块 6）执行：将旧版本（`v1`）已发布的知识单元置 `已下架`（保留记录），并从 Milvus 删除其向量、清理缓存；再按新版本解析生成新 `Section` 与 `KnowledgeUnit`（`publish_status=待发布`、`source_material_version=v2`）；成功后新版本 `parse_status=解析完成`。
5. 管理员在 03/02 查看新版本解析结果，在 04/05（模块 2）确认后发布新版本知识单元；`chunk_id` 含文档版本，新旧版本片段互不冲突。

> 边界说明：第 4 步的“旧版本已发布单元自动下架 + 删除向量 + 清缓存”以及“新版本解析”由模块 6 离线导入链执行（本模块只负责投递触发与状态展示）；本模块不写 `KnowledgeUnit.publish_status` 与 `chunk_id`。

**ImportJob 状态**（仅 4 个值，本模块只读）：`待执行 → 执行中 → 成功 / 失败`。失败记录 `error`，可重试（默认：新建同类型任务重试；是否原地重试待确认 Q13）。

### 5.3 异常处理

| 异常场景 | 处理 |
| -------- | ---- |
| 上传缺必填/分类非法/字段超长 | 返回 1xxx，页面表单下方显示明确中文提示，不创建记录、不投递任务 |
| 文件格式不支持/为空/超限/非 UTF-8 | 返回 2001/2002/2003，页面提示，不创建记录 |
| MinIO 写失败或业务库写失败 | 返回 5001/5002，页面提示“保存失败，请重试”；已写入 MinIO 的半成品对象不对外可见（对象键仅在业务记录成功后引用） |
| 任务投递失败（`submit_parse_job` 抛异常） | 返回 5003，页面提示“任务提交失败，请重试”；上传/重传时已写资料记录不回滚（默认口径，标待确认） |
| 资料不存在（详情/重新上传） | 返回 2004；页面提示“资料不存在或已失效”，提供返回列表入口 |
| 解析失败（Worker 侧） | `parse_status=解析失败`，`parse_error` 记录原因；列表状态列与 03 解析任务区展示失败原因；不阻断其他资料；管理员通过重新上传新版本触发重新解析 |
| 解析中 | 03 显示解析中进度（来自 ImportJob.progress），页面可刷新查看；不阻塞管理端其他操作 |
| 重新上传失败（文件校验失败） | 不生成新版本、旧版本不变，返回 2xxx |
| 列表筛选无结果 | 返回 `items=[]`、`total=0`；列表页显示空态 |
| 服务异常/加载失败 | 列表页显示错误态 + [重试]；加载中显示骨架占位 |
| 并发重复提交 | 前端提交按钮置灰防重复；接口层允许但需保证同一请求只创建一条记录（幂等/防抖，实现细节在开发阶段定）；不新增状态枚举 |

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 前端 | `rag/static/admin.html` | 管理端静态页（与总纲 3.3 对齐、与模块 2 共用）：本模块负责其中的 01 旅游资料列表页、02 资料上传页、03 资料详情页三个视图；原生 HTML/CSS/JS 同页内联，不新增独立静态文件 |
| 后端 | `rag/api/routes_material.py` | 4 个接口：上传、列表、详情、重新上传；只做协议转换、参数校验、调用编排/仓储；请求/响应模型（Pydantic）可定义在本文件或同目录 `schemas_material.py`（并入本模块 owner） |
| 测试 | `tests/test_routes_material.py` | 4 个接口的参数校验、成功路径、错误码、状态初始值（待解析）单测 |
| 测试 | `tests/test_material_rules.py` | 上传/重新上传的业务规则单测（版本递增、旧版本保留、投递 parse 任务） |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/orchestration/import_pipeline.py` | 模块 6 离线导入链 | 本模块不直接写 `ImportJob`，通过模块 6 的 `submit_parse_job(material_id, version)` 投递 parse 任务；`submit_parse_job` 的 owner 为模块 6；解析执行部分（Parser/Cleaner/Chunker 调用、解析状态推进）同样归模块 6，本模块只调用投递入口 |
| `rag/components/parser.py`、`cleaner.py`、`chunker.py` | 模块 6 | 解析/清洗/分块执行 |
| `rag/infra/biz_repo.py`（`TravelMaterial`/`Section`/`KnowledgeUnit`/`ImportJob` 仓储方法） | 模块 8 | 本模块调用仓储方法，不直接写 SQL |
| `rag/infra/object_store.py` | 模块 8 | 原文件写 MinIO（对象键 `materials/{category_code}/{material_id}/{version}/{filename}`） |
| `rag/infra/config.py`、`logging.py`、`cache.py` | 模块 8 | 配置项（`material.allow_pdf`、`material.max_file_size_mb`）与日志、缓存失效 |
| `rag/contracts/models.py`（Document 等）、`rag/contracts/protocols.py` | 模块 8 | 契约对象；本模块不修改契约定义 |
| `rag/api/app.py` | 模块 8/3 | 应用组装、路由挂载、静态托管；本模块注册 `routes_material` 路由 |
| `rag/api/routes_unit.py`、`rag/api/routes_qa.py`、`rag/api/routes_meta.py`（或 app.py 内元信息路由） | 模块 2/4/3 | 知识单元接口、问答接口、分类接口 |
| `rag/static/admin.html` | 模块 1 与模块 2 共用 | 04～05 知识单元视图由模块 2 负责；本模块只负责 01～03 资料管理视图，不改动知识单元视图的 HTML/JS |
| `rag/static/index.html`、`rag/static/qa.html` | 模块 3/4 | 用户端页面 |
| `3_概要设计/*.md`、`1_PRD/*.md`、`2_原型图/*` | 文档/原型 | 本模块不改；如需回写另开文档变更 |

## 7. 验收标准

### 7.1 页面验收（对照 2_原型图/后台管理页面/01～03 与 PRD 5.1.1）

- [ ] 01 资料列表页：筛选区含资料名称关键词、分类（五类固定）、解析状态、更新时间区间；[查询] 按条件刷新列表，[重置] 清空条件。
- [ ] 01 列表列含：资料名称、分类、格式、大小、版本、解析状态、更新时间、操作；解析失败行显示失败原因，解析中行显示进度（来自 ImportJob）。
- [ ] 01 分页区展示总数与上一页/下一页；无结果时展示空态；加载中展示加载态；接口异常展示错误态与 [重试]。
- [ ] 01 页头有且只有一个 [+ 上传资料] 入口，点击进入 02；行操作 [查看详情] 进入 03。
- [ ] 02 资料上传页表单含：资料分类 *（五类单选）、资料名称 *、资料说明、上传文件 *（Markdown 为主，PDF 可选提示）、[提交]、[取消]；校验失败显示明确中文提示。
- [ ] 02 提交成功后显示“上传成功 → 已创建解析任务”，解析状态显示 `待解析（import_job：待执行）`，提供 [查看资料详情] → 03、[返回资料列表] → 01。
- [ ] 03 资料详情页页头只有一套操作按钮：[← 返回资料列表]、[重新上传（生成新版本）]（仅一处）。
- [ ] 03 基本信息展示：资料名称、资料ID、分类、版本、文件格式、文件大小、原始文件名、解析状态、解析完成时间、更新时间、资料说明。
- [ ] 03 解析任务区展示 ImportJob（类型=parse）的任务状态（待执行/执行中/成功/失败）、进度、耗时、失败原因；解析失败时可见失败原因。
- [ ] 03 解析结果区展示知识单元列表（编号、标题、分类、发布状态、更新时间、chunk_id、操作）与统计；[查看详情] → 05 知识单元详情页（模块 2），[查看全部知识单元] → 04 知识单元列表页并带入来源资料筛选。
- [ ] 03 无资料编辑、删除、替换按钮；解析失败时通过 [重新上传（生成新版本）] 触发重新上传。

### 7.2 接口验收

- [ ] `POST /api/materials/upload`：合法请求返回 `code=0`，`parse_status="待解析"`、`version="v1"`、`job_type="parse"`、`job_status="待执行"`；创建 TravelMaterial 记录，并通过模块 6 `submit_parse_job` 投递 ImportJob 记录。
- [ ] 上传缺少必填项/分类非五类之一返回 1001；缺文件返回 1002；非法格式返回 2001；空文件/超限返回 2002；非 UTF-8 返回 2003；`submit_parse_job` 投递失败返回 5003（已写资料记录不回滚，默认口径待确认）。
- [ ] `GET /api/materials`：支持 `name`、`category_code`、`parse_status`、`updated_from`、`updated_to`、`page`、`pageSize` 全部筛选；返回 `page/pageSize/total/items`，字段与 4.2 一致；无匹配返回空数组。
- [ ] `GET /api/materials/{material_id}`：返回 `material`、`latest_parse_job`、`unit_summary`、`units`；不存在的 `material_id` 返回 2004。
- [ ] `POST /api/materials/{material_id}/reupload`：合法请求生成新版本 `v2`（`previous_version="v1"`）、新版本 `parse_status="待解析"`、投递新的 parse 任务；旧版本记录保留。
- [ ] 重新上传后，旧版本已发布知识单元自动置 `已下架`（由 Worker 执行，可在 03/04 查到）、新版本知识单元均为 `待发布`；`chunk_id` 含版本号，新旧版本不冲突（由模块 6 验收配合）。

### 7.3 状态与规则验收

- [ ] 资料解析状态只出现：待解析 / 解析中 / 解析完成 / 解析失败；不存在其他解析状态枚举。
- [ ] ImportJob 状态只出现：待执行 / 执行中 / 成功 / 失败；不存在“发布中”“索引中”等字样出现在资料相关界面。
- [ ] 上传成功接口返回后（Worker 尚未取任务前）状态为 `待解析`，不是 `解析中`。
- [ ] 解析失败时 `parse_error` 记录原因并在 01/03 展示；重新上传生成新版本后重新解析。
- [ ] 资料不提供删除/替换/编辑操作；管理端页面无对应按钮。
- [ ] 分类固定五类，无子分类、无分类启停入口。

### 7.4 数据与边界验收

- [ ] TravelMaterial 字段与数据实体 5.2 一致（含 `file_name`、`source`、`tenant="default"`、`acl=["public"]`、`version`、`parse_status`、`parse_error`、`parse_progress`、`parsed_at` 及公共审计字段）。
- [ ] MinIO 对象键符合 `materials/{category_code}/{material_id}/{version}/{filename}`；重新上传写入新版本路径，旧路径保留。
- [ ] ImportJob 记录字段与数据实体 5.5 一致（`job_id/job_type/material_id/material_version/unit_id/status/progress/error/started_at/finished_at/elapsed_ms/retry_count`）。
- [ ] 所有代码（含本模块新增的接口、schema、前端 JS）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.5 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 切分粒度（PRD #8）确认后回写本 Spec 与模块 6 Spec。
- [ ] T2 资料格式（PDF 是否启用，C6）确认后更新 `allow_pdf` 默认值与页面提示。
- [ ] T3 文件大小上限、T4 进度取值口径、T5 版本存储方式、T6 重新上传是否可改名称/分类/说明、T7 资料样例、T8 解析失败重试方式：评审确认后回写本节与数据实体设计。
