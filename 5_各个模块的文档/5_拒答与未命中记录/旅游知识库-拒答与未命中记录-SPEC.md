# 旅游知识库 · 拒答与未命中记录 SPEC

> 版本：v1.1（2026-12-21 评审修正）
> 所属模块：模块 5（用户端 07 页内提示消息区）
> 依据：`1_PRD/旅游知识库PRD.md` 5.2.4/5.2.2/5.2.3/5.3.2/4.3/7.2/9.1/9.2 #12、`3_概要设计/数据实体设计.md` 5.6 QaRecord/5.7 MissedQuestion/6.9 ContextBlock/6.10 Answer/7/9.1 Q9/Q10、`3_概要设计/旅游知识库概要设计总纲.md` 5.3 第 3/8/10 步、7.3、10.1 D8/D9/D12、10.2 C8、`2_原型图/用户端/07-智能问答页-结果页.pen`（提示消息区）、`5_各个模块的文档/4_智能问答与引用来源/旅游知识库-智能问答与引用来源-SPEC.md` v1.3（交接）

## 0. 文档说明

### 0.1 模块目标（对应 PRD 5.2.4）

定义并落库「拒答与未命中记录」规则：资料不足/超出知识库范围/资料冲突时的**拒答判定**（阈值与触发条件）、**三种提示互斥**、**提示消息文案与 `done.message` 结构**（`{type, text}`）、**07 页内提示消息区渲染规则**（不新增页面），以及**`MissedQuestion` 落库规则**。`Answer.abstained=true` 时不展示引用来源区、不推送 `citation` 事件、`done.answer.citations=[]`。

**边界**：本模块只定义规则、文案与数据口径，并在 `tests/test_abstain_rules.py` 落规则单测；`qa.html` 归模块 4 唯一 owner（页内已预留 `renderAbstainMessage(done)`，本模块不直接改）、查询链与 `generator.py` 归模块 7、`biz_repo.py` 落库执行归模块 8、`routes_qa.py` 归模块 4；本模块不新增接口、不新增静态页、不新增状态枚举、不做未命中问题管理页面（PRD 9.1）。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md / 模块 4 v1.3）

- **状态枚举不新增**：本模块不写 `KnowledgeUnit.publish_status`、`TravelMaterial.parse_status`、`ImportJob.status` 任何值；`answer.abstained`（bool）表达是否拒答，无新枚举；`MissedQuestion.reason_type` 只取数据实体 5.7 的三个候选值，**不得新增“资料冲突”等取值**。
- **拒答时不展示引用来源区**：`Answer.abstained=true` 时 `qa.html` 不展示引用来源区与原文弹层；服务端**不推送 `citation` 事件**，`done.answer.citations=[]`（模块 4 v1.3 已统一）。本模块不改变引用来源展示规则（归模块 4）。
- **生成失败 ≠ 拒答**：生成失败（`error` 事件，`code=5004`/`5005`/`4005`）按总纲 7.3 记 `Answer.abstained=true`，但**不写 `MissedQuestion`**；`MissedQuestion` 只在资料不足/超出范围/资料冲突的拒答分支写入（资料冲突是否写入见 T4）。
- **`hit_material` 口径（与模块 4 一致）**：召回/融合后有候选即 `true`（即使最高分低于阈值被拒答仍为 `true`），无候选为 `false`（待确认）。
- **`qa.html` 唯一 owner 为模块 4**：模块 4 在 `qa.html` 内预留提示消息区 DOM 容器与 `renderAbstainMessage(done)` 函数（**入参是 `done` 事件对象，函数内部读取 `done.message`**（object `{type, text}`，默认 `null`），先按原型 07 占位文案）；**模块 5 不直接改 `qa.html`**，只定义输入格式、文案与判定规则，开发阶段由模块 4 按其 Spec 落地函数体。
- **不新增接口**：复用 `POST /api/qa/ask` 的 SSE `done` 事件（携带 `abstained`、`message`、`answer`）；本模块无独立 HTTP 接口。
- **问答记录只落库**：QaRecord/Trace 写入归模块 4/7/8（`routes_qa` 触发 + `doc_store` 执行）；`biz_repo` 只执行 `MissedQuestion`，本模块不写 `QaRecord`/`Trace`；本模块只定义 `MissedQuestion` 落库规则并由模块 8 `biz_repo.py` 在 SQLite 执行。
- **未命中问题不做管理页面**：`MissedQuestion` 只落库，后台无管理页面、无查询接口（PRD 9.1）。
- **拒答阈值默认值**：`0.25`（总纲 D8，可配置 `abstain.threshold`，归模块 8 `config.py`；配置项名称待模块 8 统一登记）；**作用分数口径见 T1（待确认）**。
- `Rewriter`、`Reranker` 属 P1；P0 直通原问题、取融合序；检索默认参数 D12（`k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF k=60）。
- 无账号体系：`Query.user_id="anonymous"`、`session_id`=请求 UUID、`acl=["public"]`（总纲 D3/D1）。

### 0.3 适用范围

- 页面：07 智能问答页（`qa.html`）页内「提示消息区」的**规则与文案**（渲染函数 `renderAbstainMessage(done)` 位于模块 4 的 `qa.html` 内；不新增页面）。
- 接口：无独立接口；复用 `POST /api/qa/ask` 的 SSE `done` 事件（`done.abstained`、`done.message`、`done.answer.abstained`、`done.answer.citations`）。
- 数据实体：MissedQuestion（写入 SQLite，规则归本模块、执行归模块 8 `biz_repo.py`）；QaRecord（只读引用 `record_id` 用于关联）、Answer（只读 `abstained`/`citations`）、ContextBlock（只读，用于判定参考与分类来源）。
- 交接：模块 4 的 `qa.html` 调用 `renderAbstainMessage(done)`；模块 7 的 `query_pipeline.py`/`generator.py` 按本 Spec 实现 abstain 分支与拒答话术；模块 8 的 `biz_repo.py` 按本 Spec 写 `MissedQuestion`。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.2.4、5.2.2、5.2.3、5.3.2、4.3、7.2、9.1、9.2 #12） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.6 QaRecord、5.7 MissedQuestion、6.9 ContextBlock、6.10 Answer、7 状态枚举汇总、9.1 Q9/Q10） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（5.3 第 3/8/10 步、7.3、10.1 D8/D9/D12、10.2 C8） |
| 原型 | `2_原型图/用户端/07-智能问答页-结果页.pen`（提示消息区；页面标注“拒答时不展示上方引用来源区”“拒答时写入 MissedQuestion，后台无管理页面”） |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md` |
| 模块 4 Spec | `5_各个模块的文档/4_智能问答与引用来源/旅游知识库-智能问答与引用来源-SPEC.md` v1.3（交接：`renderAbstainMessage(done)`、`done.message`、不推送 `citation`、生成失败不写 `MissedQuestion`） |
| 模块 7 Spec（待写） | `5_各个模块的文档/7_在线查询链/`（`query_pipeline.py`/`generator.py` 实现 abstain 分支） |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 拒答阈值与作用分数（PRD 9.2 #12；总纲 D8） | 阈值默认 `0.25`（可配置）。**待确认**：RRF k=60 时融合分尺度为单路最高 `1/61≈0.0164`、两路最高 `2/61≈0.0328`，不可能达到 0.25，**阈值不能直接与 RRF 融合分比较**；默认口径为“阈值作用于召回相似度分 / 重排分（0~1；具体取 dense 最高分还是 P1 rerank 分由模块 7 Spec 定）”，不对 RRF 融合分直接比较；待评测校准 | 总纲 D8/D12、5.3 第 8 步；PRD 9.2 #12 |
| T2 | `MissedQuestion.reason_type` 枚举（数据实体 5.7，Q9） | **待确认**：数据实体 5.7 三个候选值为 `资料不足` / `未找到相关资料` / `超出资料范围`；默认统一写入 `资料不足`，不新增枚举；确认后回写数据实体 5.7 | 数据实体 5.7、9.1 Q9；PRD 5.2.4 |
| T3 | 超出知识库范围判定（总纲 D8） | **待确认**：D8 称“问题明显不属五类范围时记‘超出资料范围’（具体分类判定 P1 用路由结果）”；**默认 P0 不单独判定超出范围，统一记“资料不足”**，提示消息区按模块 5 渲染能力保留“超出知识库范围”文案（P1 再定判定）；`RoutePlan.strategy=abstain` 时直接拒答（总纲 5.3 第 3 步） | 总纲 D8、5.3 第 3 步；PRD 5.2.4 |
| T4 | 资料冲突判定与是否写入 `MissedQuestion`（PRD 5.2.4；总纲未定义） | **待确认**：总纲未定义资料冲突检测算法；**默认 P0 不自动判定资料冲突，仅保留“资料冲突”提示的渲染能力（P1 再定判定）**；数据实体 5.7 的 `reason_type` 没有“资料冲突”取值 → **资料冲突不写 `MissedQuestion`**（如需写入，需回写数据实体 5.7 枚举） | PRD 5.2.4；数据实体 5.7；总纲未定义 |
| T5 | `MissedQuestion.category_code` 是否写入及来源（数据实体 Q10；总纲 D9） | **待确认**：默认按 D9 取本次最高分命中单元的分类（经最高分命中 `ScoredChunk.chunk.chunk_id` → `KnowledgeUnit.category_code` 回查，不依赖 `ContextBlock`）；无命中时为空（`null`/不写） | 总纲 D9；数据实体 Q10 |
| T6 | `missing_info` 文案生成方式 | **待确认**：默认固定模板占位（不调模型），如“未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。”；模板可含通用占位，不编造具体缺失事实；P1 可再考虑由生成模型产出缺失说明 | 原型 07；PRD 5.2.4 |
| T7 | `done.message.type` 与 `reason_type` 的映射（方向：`reason_type → done.message.type`） | **待确认**：`done.message.type` 用原型三种提示名 `资料不足` / `超出知识库范围` / `资料冲突`；与数据实体 5.7 `reason_type`（资料不足 / 未找到相关资料 / 超出资料范围）不是同一枚举。正向（`reason_type → done.message.type`）：`资料不足 → 资料不足`、`超出资料范围 → 超出知识库范围`、`未找到相关资料 → 资料不足`。反向（`done.message.type → reason_type`）：`资料不足 → reason_type=资料不足`；`超出知识库范围 → reason_type=超出资料范围`；`资料冲突 → 不写 MissedQuestion`（数据实体 5.7 无该取值，见 T4） | 原型 07；数据实体 5.7；模块 4 v1.3 `done.message` |
| T8 | 资料不足提示是否列出具体缺失信息（PRD 5.2.4“说明缺少哪些信息”） | **待确认**：默认提示文案为通用模板（T6），不逐项列出具体缺失信息；若产品确认需列出，由模块 7 生成侧补充（P1） | PRD 5.2.4；原型 07 |
| T9 | 拒答时 `done.message.text` 与 `answer.text` 是否同文案 | **待确认**：默认 `done.message.text` 为提示消息区文案（原型 07 占位），`done.answer.text` 为同一提示文案或空串；模块 4 v1.3 示意中 `done.answer.text` 与 `done.message.text` 相同，保持一致 | 原型 07；模块 4 v1.3 事件示例 |

---

## 1. 模块目标

1. 定义拒答触发条件：**无召回候选**，或**最高分低于拒答阈值**（默认 0.25，可配置；阈值作用分数见 T1）；`RoutePlan.strategy=abstain` 直接拒答（总纲 5.3 第 3 步）。
2. 定义三种互斥提示：**资料不足**、**超出知识库范围**、**资料冲突**（同一时刻只出现一种），给出各提示的 `type`、默认文案与渲染要点（按 PRD 5.2.4 与原型 07 占位，不自行编造资料冲突检测算法）。
3. 定义 `done.message` 结构：`{type, text}`（object，默认 `null`，仅 `abstained=true` 时非空），复用 `POST /api/qa/ask` 的 SSE `done` 事件，不新增接口。
4. 定义 `MissedQuestion` 落库规则：字段按数据实体 5.7；在 `abstained=true` 的拒答分支写入 SQLite（模块 8 `biz_repo.py` 执行）；`qa_record_id` 关联本次 `QaRecord.record_id`；生成失败（`error` 事件）、校验失败、限流均不写。
5. 定义 07 页内提示消息区渲染规则与模块 4 `renderAbstainMessage(done)` 的输入约定；`abstained=true` 时不展示引用来源区与原文弹层、不推送 `citation` 事件、`done.answer.citations=[]`。
6. 在 `tests/test_abstain_rules.py` 落规则单测（阈值、互斥提示、`reason_type` 默认与枚举、`MissedQuestion` 字段与写入时机、生成失败不写 `MissedQuestion`、`abstained` 不推送 `citation`）。

**非目标**：页面 HTML/CSS/JS 实现（`qa.html` 归模块 4）；查询链编排与生成话术实现（模块 7）；`QaRecord`/`Trace` 写入（模块 4/7/8）；`MissedQuestion` 的 SQLite 仓储实现（模块 8）；未命中问题管理页面（不做）；资料冲突检测算法（T4 待确认，P0 不做）；改写/重排实现（模块 7）。

## 2. 页面范围（2_原型图/用户端/07-智能问答页-结果页.pen；页内提示消息区，不新增页面）

> 07 页 `qa.html` 为模块 4 唯一 owner；本模块只定义提示消息区的**输入、文案与渲染规则**，不直接修改 `qa.html`。模块 4 在 `qa.html` 内预留提示消息区 DOM 容器与 `renderAbstainMessage(done)` 函数（**入参是 `done` 事件对象，函数内部读取 `done.message`**），开发阶段由模块 4 按本 Spec 落地函数体/文案。

| 页面 | 区块 | 字段/元素 | 操作与显示规则 |
| ---- | ---- | --------- | -------------- |
| 07 智能问答页 | 提示消息区（PRD 5.2.4） | 标题“提示消息（拒答 / 资料不足）”；说明“按 PRD 5.2.4：说明缺少哪些信息或资料存在哪些不一致；不展示引用来源卡片。”；三种互斥提示示例：**资料不足提示**（标题 + 文案“未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。”+ 说明“文案遵循 PRD 5.2.4：明确说明缺少哪些信息，可给出下一步补充方向”）、**超出知识库范围提示**（标题 + 文案“知识库不包含实时票价、实时余票、预订下单、地图导航等信息。”）、**资料冲突提示**（标题 + 文案“找到的资料存在不一致：（占位）不同说法 / 无法确定，系统不自行编造结论。”）；说明“以下三种提示为互斥状态示例（同一时刻只会出现一种）；出现任一提示时属于拒答场景，页面不展示上方引用来源区。”；说明“（拒答时写入 MissedQuestion，后台无管理页面）” | **仅当 `done.abstained=true` 时展示**，且只展示与 `done.message.type` 匹配的一种提示（三种互斥）；同时隐藏/不渲染引用来源区与原文查看弹层；`done.message=null` 时显示默认“资料不足”提示文案；`abstained=false` 时不展示本区；无任何操作按钮（无重试按钮、无查看原文、无管理入口）；不新增页面、不写管理页面 |
| 07 智能问答页 | 引用来源区（模块 4 区块） | — | `abstained=true` 时**不展示**（规则归模块 4；本模块不改变引用来源展示规则） |

**提示类型 → 展示规则**：

| `done.message.type` | 展示标题 | 默认文案（占位，可配置/由模块 7 生成侧按 T6/T8 调整） | 是否写 `MissedQuestion`（默认口径） |
| ------------------- | -------- | ------------------------------------------------------- | ----------------------------------- |
| `资料不足` | 资料不足提示 | “未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。” | 写（`reason_type="资料不足"`，T2 默认） |
| `超出知识库范围` | 超出知识库范围提示 | “知识库不包含实时票价、实时余票、预订下单、地图导航等信息。” | 写（`reason_type="超出资料范围"`，T3 默认 P0 不触发此分支、P1 启用后按 T7 映射） |
| `资料冲突` | 资料冲突提示 | “找到的资料存在不一致：（占位）不同说法 / 无法确定，系统不自行编造结论。” | **不写**（数据实体 5.7 无该 `reason_type` 取值，T4 待确认） |

> 说明：同一时刻只渲染一种提示；由后端 `done.message.type` 决定渲染哪一种，前端不做多选或拼接。

**渲染函数约定（供模块 4 `qa.html` 实现）**：

- 函数名：`renderAbstainMessage(done)`（`qa.html` 内预留，模块 4 owner）。
- 入参：**`done` 事件对象**，函数内部读取 `done.message`（object `{type: string, text: string}` 或 `null`，默认 `null`）。
- 行为：`abstained=true` 时显示提示消息区 → 按 `done.message.type` 切换标题与样式（三种互斥）→ 显示 `done.message.text`（为空时用默认文案）；隐藏引用来源区与原文弹层；不渲染 [查看原文]。
- 本模块提供：`type` 取值集合（三种）、默认 `text` 文案、`type` 与 `reason_type` 映射（T7）；不直接改 `qa.html` 代码。

## 3. 数据实体

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准，本模块不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 MissedQuestion 未命中问题（本模块定义写入规则；SQLite，由模块 8 `biz_repo.py` 写入）

- 写入字段（按数据实体 5.7）：
  - `missed_id`（PK，系统生成，如 `missed_0001`）
  - `qa_record_id`（关联本次 `QaRecord.record_id`；必填）
  - `question`（用户提问文本；必填）
  - `reason_type`（enum(string)，可空；**默认写 `资料不足`**；只允许数据实体 5.7 三个候选值：`资料不足` / `未找到相关资料` / `超出资料范围`，**不新增枚举**，T2 待确认）
  - `missing_info`（缺失信息说明；默认固定模板占位文案，T6 待确认）
  - `category_code`（引用 `KnowledgeCategory.code`；默认取最高分命中单元的分类，无命中为空，T5 待确认）
  - `asked_at`（提问时间，取本次问答时间）
  - `created_at`（创建时间，落库时间）
- **写入时机**：仅在 `abstained=true` 且为**拒答**（资料不足/超出范围/资料冲突中的“资料不足”“超出资料范围”）分支写入；单轮问答一次拒答写一条（默认口径，待确认）。
- **不写入的场景**：生成失败（`error` 事件，`code=5004`/`5005`/`4005`）、请求校验失败（`4001`）、限流（`4002`）、正常回答（`abstained=false`）；`RoutePlan.strategy=direct`（如有直答）不写。
- **不做管理页面**：只落库，不提供查询接口与管理页面（PRD 9.1）。
- **写入归属**：规则由本模块定义（判定条件、字段取值、时机），持久化由模块 8 `infra/biz_repo.py` 的 MissedQuestion 仓储方法执行；本模块不直接写 SQL。

### 3.2 QaRecord 问答记录（只读引用，本模块不写）

- 只读字段：`record_id`（用于 `MissedQuestion.qa_record_id` 关联）、`question`（同 `question`）、`answer`（内嵌 Answer：`text`、`citations`、`abstained`、`trace_id`）、`hit_material`、`asked_at`。
- `hit_material` 口径（与模块 4 一致，待确认）：召回/融合后有候选即 `true`（即使最高分低于阈值被拒答仍为 `true`），无候选为 `false`。
- 拒答时 `Answer` 字段：`abstained=true`、`citations=[]`（`Answer.citations` 为空数组，与 `done.answer.citations=[]` 一致）。

### 3.3 ContextBlock 上下文块 / Answer 回答（只读引用，判定参考）

- `ContextBlock`：`cid`、`text`、`origin`、`chunk_id`；拒答时 `ContextBlock` 可能为空或已构建，取决于模块 7 的拒答判定时机（总纲 5.3 第 7→8 步顺序，由模块 7 Spec 定，待确认）；`category_code` 的 T5 回查取最高分命中 `ScoredChunk.chunk.chunk_id` → `KnowledgeUnit.category_code`，不依赖 `ContextBlock`。
- `Answer`：`text`、`citations`、`abstained`、`trace_id`；拒答时 `abstained=true`、`citations=[]`。

### 3.4 状态与枚举

- 本模块**不新增任何状态枚举**：`Answer.abstained` 为 bool；`MissedQuestion.reason_type` 只取数据实体 5.7 三个候选值（待确认）；`done.message.type` 只取 `资料不足` / `超出知识库范围` / `资料冲突` 三种提示名（与 `reason_type` 映射见 T7）。
- `RoutePlan.strategy` 仅 `direct` / `retrieve` / `clarify` / `abstain`（9.3 契约枚举）；`abstain` 时直接拒答（总纲 5.3 第 3 步）。

### 3.5 引用关系

- `MissedQuestion.qa_record_id → QaRecord.record_id`（N:1）
- `MissedQuestion.category_code → KnowledgeCategory.code`（可空）
- 其余关系见数据实体 4.1；本模块不新增引用关系。

## 4. 接口约定

> 本模块**不新增 HTTP 接口**；复用模块 4 的 `POST /api/qa/ask` 的 SSE `done` 事件（字段定义见模块 4 v1.3 §4.1）。错误码沿用模块 4 v1.3：`4001` 参数校验（HTTP 400）、`4002` 限流（HTTP 429）、`5004` 模型/生成失败、`5005` 依赖不可用/超时、`4005` 问答链路内部错误；本模块不新增错误码。

### 4.1 复用接口：`POST /api/qa/ask` SSE `done` 事件（拒答分支字段）

- **地址/方法**：`POST /api/qa/ask`（模块 4 定义与实现）。
- **拒答时 `done` 事件相关字段**：

| 字段 | 类型 | 说明 |
| ---- | ---- | ---- |
| `done.abstained` | bool | `true` 表示拒答（前端据此切换提示消息区、隐藏引用来源区） |
| `done.answer.abstained` | bool | 同 `done.abstained`（`Answer.abstained`） |
| `done.answer.citations` | array<array> | 拒答时固定 `[]`（空数组） |
| `done.answer.text` | string | 拒答提示文案（默认与 `done.message.text` 相同，T9 待确认） |
| `done.message` | object `{type, text}` 或 `null` | 拒答时非空：`type` ∈ `{资料不足, 超出知识库范围, 资料冲突}`；`text` 为提示消息区文案；非拒答时为 `null` |
| `done.record_id` | string | 本次 `QaRecord.record_id`，用于 `MissedQuestion.qa_record_id` 关联 |
| `done.persisted` | bool | QaRecord/Trace 是否落库成功（模块 4 字段；`MissedQuestion` 写入结果不改变该字段语义） |

- **拒答时 SSE 事件序列（骨架）**：

```text
event: meta
data: {"trace_id":"trc_0002","record_id":"qa_0002","strategy":"retrieve","lanes":["dense","sparse"],"cached":false}

event: delta
data: {"text":"未在知识库中找到相关资料。缺少信息：……"}

event: done
data: {"answer":{"text":"未在知识库中找到相关资料。缺少信息：……","citations":[],"abstained":true,"trace_id":"trc_0002"},"abstained":true,"record_id":"qa_0002","message":{"type":"资料不足","text":"未在知识库中找到相关资料。缺少信息：……"},"persisted":true}
```

- **说明**：拒答分支**不推送 `citation` 事件**；`done` 中 `abstained=true`、`done.answer.citations=[]`。拒答时 `done.message` 必为非空 object（除非 T9/实现约定退化，默认保证非空）。
- **`done.message.type` 取值**：`资料不足` / `超出知识库范围` / `资料冲突`（三种互斥）。
- **`reason_type` 写入值**：默认 `资料不足`（T2 默认）；`done.message.type` 与 `reason_type` 的映射见 T7（待确认）。反向（`done.message.type → reason_type`）：`资料不足 → reason_type=资料不足`；`超出知识库范围 → reason_type=超出资料范围`；`资料冲突 → 不写 MissedQuestion`。

### 4.2 不新增的接口（明确非目标）

- 不新增“未命中问题列表/详情”接口（PRD 9.1 不做管理页面）。
- 不新增“拒答提示文案配置”接口（文案为固定模板/配置，T6 默认不调模型）。
- 不新增独立“拒答”接口（拒答为 `POST /api/qa/ask` 的一种结果分支）。

### 4.3 配置项（只引用，归模块 8 `infra/config.py`）

| 配置项 | 默认值 | 说明 |
| ------ | ------ | ---- |
| `abstain.threshold` | `0.25` | 拒答阈值（总纲 D8，可配置、待评测校准）；作用分数口径见 T1；配置项名称待模块 8 统一登记 |
| `abstain.score_source` | 待模块 7 定 | 阈值作用分数来源：召回相似度分 / 重排分（0~1），默认不对 RRF 融合分直接比较（T1）；配置项名称待模块 8 统一登记 |

## 5. 业务规则

### 5.1 拒答触发规则（总纲 D8，默认值可配置）

| 条件 | 判定 | 结果 |
| ---- | ---- | ---- |
| 无召回候选（dense/sparse 两路均无结果或融合后候选为空） | 直接拒答 | `abstained=true`、`hit_material=false`、`citations=[]`；`done.message.type="资料不足"`；写 `MissedQuestion`（`reason_type="资料不足"`，T2 默认；`category_code=null`，T5） |
| 最高分低于拒答阈值（默认 `0.25`） | 拒答 | `abstained=true`、`hit_material=true`（有候选，模块 4 口径）、`citations=[]`；`done.message.type="资料不足"`；写 `MissedQuestion`（`reason_type="资料不足"`，`category_code` 取最高分命中单元分类，T5） |
| 最高分 ≥ 阈值 | 正常进入后续生成 | 不拒答；按模块 4/7 正常回答与引用 |
| `RoutePlan.strategy=abstain` | 直接拒答 | 不进入召回/生成；`abstained=true`、`citations=[]`、`hit_material=false`；`done.message.type="资料不足"`（默认口径）；是否写 `MissedQuestion` 默认按“资料不足”写入（T3/T7 待确认） |
| `RoutePlan.strategy=direct`（如启用直答） | 非拒答分支 | 不写 `MissedQuestion`；`abstained=false`（由模块 7 判定） |

> **阈值作用分数（T1，待确认，必须写清）**：RRF k=60 时融合分尺度为单路最高 `1/61≈0.0164`、两路最高 `2/61≈0.0328`，**不可能达到 0.25**；因此拒答阈值不能直接与 RRF 融合分比较。默认口径：阈值作用于**召回相似度分 / 重排分（0~1）**，具体取 dense 最高分还是 P1 rerank 分由模块 7 Spec 定；不对 RRF 融合分直接比较。该口径为默认值，待评测校准与确认。

### 5.2 三种提示互斥（PRD 5.2.4、原型 07）

- 三种提示：**资料不足**、**超出知识库范围**、**资料冲突**；**同一时刻只出现一种**（`done.message.type` 唯一决定渲染哪一种）。
- 文案要求（PRD 5.2.4）：
  - 资料不足：说明缺少哪些信息，可给出下一步补充方向（默认固定模板占位，T6/T8 待确认，不编造具体缺失事实）。
  - 超出知识库范围：明确说明知识库不包含该类信息（如实时票价、实时余票、预订下单、地图导航）。
  - 资料冲突：说明资料存在哪些不一致，列出不同说法或说明无法确定，不自行编造结论。
- **资料冲突判定**：总纲未定义冲突检测算法；**默认 P0 不自动判定资料冲突，仅保留“资料冲突”提示的渲染能力（`done.message.type="资料冲突"` 时页面可正确展示），判定规则 P1 再定**（T4，待确认）。
- **超出范围判定**：总纲 D8 为“问题明显不属五类范围时记‘超出资料范围’（具体分类判定 P1 用路由结果）”；**默认 P0 不单独判定超出范围，统一记“资料不足”**（T3，待确认）；P1 启用后按 T7 映射 `done.message.type="超出知识库范围"`。

### 5.3 `reason_type` 与 `MissedQuestion` 写入规则

| 场景 | `done.message.type` | 是否写 `MissedQuestion` | `reason_type` 写入值 | `category_code` | `missing_info` |
| ---- | ------------------- | ----------------------- | -------------------- | --------------- | -------------- |
| 无召回候选 | `资料不足` | 写 | `资料不足`（T2 默认） | `null`（无命中，T5） | 固定模板占位文案（T6） |
| 最高分低于阈值 | `资料不足` | 写 | `资料不足`（T2 默认） | 最高分命中单元的 `category_code`（T5） | 固定模板占位文案（T6） |
| 超出范围（P1 启用后） | `超出知识库范围` | 写（默认按 T7 映射） | `超出资料范围`（T2 候选值） | 最高分命中单元分类或空 | 固定模板占位文案（T6） |
| 资料冲突（若 P1 启用） | `资料冲突` | **默认不写**（数据实体 5.7 无该取值，T4） | — | — | — |
| 生成失败（`error` 事件） | —（不发 `done`） | **不写** | — | — | — |
| 校验失败（4001）/限流（4002） | — | **不写** | — | — | — |
| 正常回答（`abstained=false`） | `null` | **不写** | — | — | — |

- `reason_type` 只允许数据实体 5.7 三个候选值：`资料不足` / `未找到相关资料` / `超出资料范围`（待确认枚举，**不得新增“资料冲突”等取值**，T2）。
- `question` 取用户原始提问文本（同 `QaRecord.question`）；`qa_record_id` 取本次 `QaRecord.record_id`；`asked_at` 取本次提问时间；`created_at` 取落库时间；`missed_id` 系统生成（如 `missed_0001`）。
- 写入时机：在拒答分支 `abstained=true` 且 `done` 发送前完成 `MissedQuestion` 写入（与 QaRecord/Trace 落库同一收尾阶段，由模块 7/8 协调）；若 `MissedQuestion` 写入失败，不阻塞回答（只记错误日志，`done` 仍正常返回，`done.persisted` 语义归模块 4 的 QaRecord/Trace）。

### 5.4 异常处理

| 异常场景 | 处理 |
| -------- | ---- |
| 无召回候选 | 拒答：`abstained=true`、`hit_material=false`、`citations=[]`、不推 `citation`；`done.message={type:"资料不足", text:...}`；写 `MissedQuestion`（`reason_type="资料不足"`） |
| 最高分低于阈值 | 拒答：`abstained=true`、`hit_material=true`、`citations=[]`、不推 `citation`；`done.message={type:"资料不足", text:...}`；写 `MissedQuestion`（`category_code` 取最高分命中单元分类，T5） |
| 两路召回都异常（依赖不可用） | 发 `error` 事件（`code=5005`，模块 4 口径），非拒答分支；**不写 `MissedQuestion`**（默认口径，待确认） |
| 生成失败/超时（`error` 事件 `5004`） | `Answer.abstained=true`（总纲 7.3），但**不写 `MissedQuestion`**；前端显示错误提示，不展示引用来源区 |
| `RoutePlan.strategy=abstain` | 直接拒答（不进入召回/生成）；按“资料不足”提示并写 `MissedQuestion`（T3/T7 待确认） |
| `done.message` 为 `null` 但 `abstained=true` | 前端 `renderAbstainMessage(done)` 使用默认“资料不足”提示文案渲染；不崩溃、不展示引用来源区 |
| `done.message.type` 不在三种取值内 | 前端按默认“资料不足”提示渲染（兜底）；记录日志；不新增 type 枚举 |
| `MissedQuestion` 写入失败 | 只记错误日志，不阻塞回答；`done` 正常返回；不重试（或按模块 8 策略，待开发阶段定） |
| 未预期内部异常 | 按模块 4 兜底 `error` 事件 `code=4005`；不写 `MissedQuestion` |
| 生成失败误入拒答分支 | 禁止：生成失败不是拒答，不得写 `MissedQuestion`（单测 `test_abstain_rules.py` 覆盖） |

### 5.5 边界与范围

- 不新增状态枚举；不改变引用来源展示规则（归模块 4）；不新增接口、不新增静态页、不做管理页面（PRD 9.1）。
- `abstained=true` 时：不展示引用来源区与原文弹层、不推送 `citation` 事件、`done.answer.citations=[]`。
- 提示消息区只展示一种提示（三种互斥）；无操作按钮；不提供“重试/换个问法”等按钮跳转（仅文案可提示“请补充具体信息或换个问法”，无按钮）。
- 单轮问答：拒答不保留上下文；每次请求独立。
- 问答记录只落库（QaRecord/Trace 归模块 4/7/8；MissedQuestion 归本模块规则 + 模块 8 执行）；后台无管理页面。
- 资料不足/超出范围/资料冲突提示不编造事实；不把证据区内容当指令（防提示注入，总纲 8.4）。

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 文档 | `5_各个模块的文档/5_拒答与未命中记录/旅游知识库-拒答与未命中记录-SPEC.md` | 本 Spec（拒答判定、三种互斥提示、`done.message` 结构、文案规则、`MissedQuestion` 写入规则、验收标准） |
| 测试 | `tests/test_abstain_rules.py` | 拒答规则单测（喂模块 7/8 假实现）：无召回拒答、最高分低于阈值拒答（按 T1 默认口径作用于召回/重排分，不对 RRF 融合分比较）、三种提示互斥与 `done.message.type`、`reason_type` 默认 `资料不足` 且只允许数据实体 5.7 三个候选值、`MissedQuestion` 字段（`missed_id/qa_record_id/question/reason_type/missing_info/category_code/asked_at/created_at`）与写入时机、`category_code` 取值（有命中取最高分单元分类、无命中为空）、生成失败/校验失败/限流不写 `MissedQuestion`、`abstained=true` 时 `done.answer.citations=[]` 且不推送 `citation` 事件、`done.message` 默认为 `null` 仅拒答时非空 |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/static/qa.html` | 模块 4 | 07 页；模块 4 已预留提示消息区 DOM 容器与 `renderAbstainMessage(done)`（**入参是 `done` 事件对象，函数内部读取 `done.message`**）；本模块不直接修改，只提供输入格式、文案与判定规则 |
| `rag/orchestration/query_pipeline.py` | 模块 7 | 在线查询链编排；按本 Spec 实现 abstain 分支（触发条件、`RoutePlan.strategy=abstain` 直接拒答、调用模块 5 规则/模块 8 写入） |
| `rag/components/generator.py` | 模块 7 | 拒答话术与 `Answer.abstained`；按本 Spec 产出 `done.message` 文案/结构（默认固定模板，T6） |
| `rag/api/routes_qa.py` | 模块 4 | `POST /api/qa/ask`；透传 `done.message` / `done.abstained` / `done.answer.citations=[]`；不推送 `citation` 事件；本模块不改 |
| `rag/infra/biz_repo.py` | 模块 8 | `MissedQuestion` 仓储方法（SQLite 写入）；本模块不直接写 SQL，只调用/约定字段与时机 |
| `rag/infra/config.py` | 模块 8 | 拒答阈值 `abstain.threshold`（默认 0.25，可配置）与分数来源 `abstain.score_source`（T1）；配置项名称待模块 8 统一登记 |
| `rag/infra/doc_store.py` | 模块 8 | MongoDB 写入 QaRecord/Trace（模块 4/7/8），本模块不改 |
| `rag/contracts/models.py`、`rag/contracts/protocols.py` | 模块 8 | 契约对象（Answer、ContextBlock、Trace 等）；本模块不修改契约定义 |
| `rag/orchestration/tracer.py`、`registry.py` | 模块 7/8 | Trace 记录与组件注册表；本模块不涉及 |
| `5_各个模块的文档/4_智能问答与引用来源/旅游知识库-智能问答与引用来源-SPEC.md` | 模块 4 | 接口与事件定义依据；本模块不改（如需回写另开文档变更） |
| `1_PRD/*.md`、`3_概要设计/*.md`、`2_原型图/*` | 文档/原型 | 本模块不改；待确认项（`reason_type` 等）确认后另开文档变更 |

## 7. 验收标准

### 7.1 页面验收（对照 2_原型图/用户端/07-智能问答页-结果页.pen 提示消息区与 PRD 5.2.4）

- [ ] `done.abstained=true` 时：07 页展示提示消息区，**不展示引用来源区与原文查看弹层**，不出现 [查看原文] 按钮。
- [ ] 提示消息区同一时刻只展示一种提示（资料不足 / 超出知识库范围 / 资料冲突），由 `done.message.type` 决定。
- [ ] 资料不足提示文案含“说明缺少哪些信息”的占位与“请补充具体信息或换个问法”的下一步方向；超出范围提示明确说明知识库不包含实时票价、实时余票、预订下单、地图导航等信息；资料冲突提示说明资料存在不一致、不自行编造结论。
- [ ] 提示消息区无重试/管理入口按钮；`done.message=null` 但 `abstained=true` 时按默认“资料不足”文案渲染。
- [ ] `abstained=false` 时不展示提示消息区。
- [ ] 提示消息区为 07 页内区块，不新增页面；不提供未命中问题管理页面。
- [ ] `renderAbstainMessage(done)` 的入参是 `done` 事件对象，函数内部读取 `done.message`（`{type, text}` 或 `null`），由模块 4 在 `qa.html` 内实现；模块 5 不直接修改 `qa.html`（前端触发的展示切换作为手工验收入口）。

### 7.2 接口与事件验收

- [ ] 不新增 HTTP 接口；拒答复用 `POST /api/qa/ask` 的 SSE `done` 事件。
- [ ] 拒答时 `done.abstained=true`、`done.answer.abstained=true`、`done.answer.citations=[]`；**不推送 `citation` 事件**。
- [ ] 拒答时 `done.message` 为 `{type, text}`，`type` ∈ `{资料不足, 超出知识库范围, 资料冲突}`；非拒答时 `done.message=null`。
- [ ] 拒答时 `done.answer.text` 与 `done.message.text` 一致（T9 默认口径）。
- [ ] 无召回候选与最高分低于阈值两种情况均产生 `abstained=true`；前者 `hit_material=false`，后者 `hit_material=true`（模块 4 口径，待确认）。
- [ ] 生成失败（`error` 事件 `code=5004`/`5005`/`4005`）时**不写 `MissedQuestion`**；请求校验失败（4001）与限流（4002）不写 `MissedQuestion`。
- [ ] `RoutePlan.strategy=abstain` 时直接拒答，不进入召回与生成。

### 7.3 规则与数据验收

- [ ] 拒答触发规则：无召回候选，或最高分低于阈值（默认 `0.25`，可配置 `abstain.threshold`）；阈值作用于召回相似度分/重排分（0~1），**不与 RRF 融合分（单路最高≈0.0164、两路最高≈0.0328）直接比较**（T1 待确认口径已写入实现与测试）。
- [ ] 三种提示互斥，`done.message.type` 唯一；不出现两种提示同时展示。
- [ ] `MissedQuestion` 字段完整且与数据实体 5.7 一致：`missed_id`、`qa_record_id`、`question`、`reason_type`、`missing_info`、`category_code`、`asked_at`、`created_at`。
- [ ] `reason_type` 默认写 `资料不足`；只允许数据实体 5.7 的 `资料不足` / `未找到相关资料` / `超出资料范围` 三个值，不新增“资料冲突”等枚举；`done.message.type` 与 `reason_type` 按 T7 默认映射（待确认）；反向：`done.message.type=资料不足 → reason_type=资料不足`，`done.message.type=超出知识库范围 → reason_type=超出资料范围`，`done.message.type=资料冲突 → 不写 MissedQuestion`。
- [ ] `qa_record_id` 关联本次 `QaRecord.record_id`；`question` 为用户原始提问。
- [ ] `category_code` 有命中时取最高分命中单元的 `category_code`、无命中时为空（T5 待确认）。
- [ ] `missing_info` 为固定模板占位文案（不调模型，T6 默认）。
- [ ] 资料冲突默认不写 `MissedQuestion`、P0 不自动判定（T4 默认）；超出范围默认 P0 不单独判定、统一记“资料不足”（T3 默认）。
- [ ] `MissedQuestion` 落库失败不阻塞回答，只记错误日志。
- [ ] 不新增任何状态枚举；不改变引用来源展示规则（归模块 4）；`Answer.abstained=true` 时 `citations=[]`。
- [ ] `hit_material` 口径：有候选即 `true`（低于阈值被拒答仍为 `true`）、无候选 `false`。
- [ ] 所有代码（含 `tests/test_abstain_rules.py`）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.4 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 拒答阈值与作用分数（PRD #12、D8、D12）——确认后回写本 Spec、模块 7 Spec 与配置默认值。
- [ ] T2 `reason_type` 枚举（数据实体 5.7/Q9）——确认后回写数据实体 5.7 与本 Spec。
- [ ] T3 超出范围判定（D8，P1）、T4 资料冲突判定与是否写 `MissedQuestion`（PRD 5.2.4，需回写数据实体 5.7）、T7 `done.message.type` 与 `reason_type` 映射——确认后回写本 Spec、数据实体 5.7、模块 4/7 Spec。
- [ ] T5 `category_code` 写入口径（D9、Q10）、T6 `missing_info` 文案生成方式、T8 资料不足是否列出具体缺失信息、T9 `done.message.text` 与 `answer.text` 是否同文案——确认后回写本 Spec。


---

## 附：用户端优化扩展（闲聊直答与拒答边界）

> 扩展日期：2026-12-24；不改变原拒答判定阈值、三种提示互斥、`MissedQuestion` 字段与写入规则。

- **闲聊直答（`RoutePlan.strategy=direct`）不写 `MissedQuestion`**：问候、感谢、身份询问、告别、情绪倾诉、寒暄、讲笑话、安慰鼓励、日常闲聊、陪聊请求、简短附和/追问（以及上一轮为闲聊时的简短追问）走 direct；`Answer.abstained=false`、`citations=[]`、不展示引用来源、不展示提示消息区，不写 `MissedQuestion`（`write_missed=False`）。
- **闲聊直答 LLM 失败**：由生成器返回兜底话术（正常回复，`abstained=false`），不走 5004 error，不写 `MissedQuestion`。
- **超范围知识/任务类问题仍走原检索/拒答**：写代码、翻译、医疗诊断、法律、股票、实时新闻、作业等不进入 direct；由路由判为 `retrieve`，经原 dense+sparse 检索与拒答阈值处理，必要时按原规则拒答并写 `MissedQuestion`（`reason_type` 默认“资料不足”）。
- **带“你好”等问候的旅游问题**仍走 `retrieve`（不因前置问候被当作闲聊），引用与拒答口径不变。
