# 旅游知识库 · 智能问答与引用来源 SPEC

> 版本：v1.3（2026-12-21 评审修正）
> 所属模块：模块 4（用户端 07 页主体）
> 依据：`1_PRD/旅游知识库PRD.md` 5.2.2/5.2.3/5.3.1/5.3.2、`3_概要设计/数据实体设计.md` 5.6 QaRecord/5.7 MissedQuestion/6.5～6.12、`3_概要设计/旅游知识库概要设计总纲.md` 3.5/4.1/5.3/6.3/6.4/7.3/7.4/8.1～8.3/10.1（D1/D3/D11/D12/D14/D16）、`2_原型图/用户端/07-智能问答页-结果页.pen`、`5_各个模块的文档/3_首页与问答入口/旅游知识库-首页与问答入口-SPEC.md`（`qa.html?q=...&ask=1` 交接）

## 0. 文档说明

### 0.1 模块目标（对应 PRD 5.2.2、5.2.3、5.3.1、5.3.2）

完成用户端「智能问答与引用来源」：接收游客单轮问题，调用在线查询链（模块 7 编排）并实时流式输出答案；在答案正文中以 `[n]` 标注引用编号，在“引用来源区”展示引用卡片（资料名称、知识单元标题、原文定位信息）并支持 [查看原文] 弹层；问答记录与 Trace 自动落库（MongoDB，只落库不做管理页面）；`abstained=true` 时切换为提示消息区（`qa.html` 为模块 4 唯一 owner，页内预留 `renderAbstainMessage(done)` 函数；模块 5 定义输入 `done.message` 与文案/判定规则），**不展示引用来源区**。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md）

- **回答只依据已发布知识**：召回过滤条件在 Milvus 存储层执行，`tenant="default"`、`acl` 含 `"public"`、`published=true`，且对应 `KnowledgeUnit.publish_status=已发布`；未发布与已下架知识不参与回答（PRD 5.3.1）。
- **引用来源必须与实际用于回答的知识单元一致**：引用卡片来自本次 `ContextBlock`（即实际放入上下文供生成使用的片段），不得标注未使用的资料；引用编号 `[n]` 对应 `ContextBlock.cid`，与回答正文标注一一对应；`Answer.citations` 中 `(cid, origin)` 与 `ContextBlock` 一致。
- **`Answer.abstained = true` 时**：后端 `done` 事件中 `abstained=true`，`qa.html` 据此**隐藏/不渲染引用来源区与原文弹层**，只展示提示消息区。**页面 owner 与交接**：`qa.html` 仍为模块 4 唯一 owner；模块 4 在 `qa.html` 内预留提示消息区 DOM 容器与 `renderAbstainMessage(done)` 函数（入参为 `done` 事件对象，内部读取 `done.message`，object `{type, text}`，默认 `null`；先按原型 07 占位文案）；模块 5 不直接改 `qa.html`，只定义 `done.message` 的输入格式与文案/判定规则，开发阶段由模块 4 按其 Spec 落地函数体；拒答判定规则与 `MissedQuestion` 落库归模块 5。
- **生成失败不等于拒答**：生成失败（`error` 事件）按总纲 7.3 记 `Answer.abstained=true`，但**不写 `MissedQuestion`**；`MissedQuestion` 只由模块 5 在资料不足/超出范围/资料冲突拒答时写入。
- 状态枚举不新增：本模块不写 `KnowledgeUnit.publish_status`、`TravelMaterial.parse_status`、`ImportJob.status` 任何新值；`RoutePlan.strategy` 仅 `direct` / `retrieve` / `clarify` / `abstain`（9.3 契约枚举）。
- 检索默认参数（总纲 D12，可配置、待评测校准）：`k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF `k=60`；并发只在召回（dense/sparse 两路并发）。
- 拒答阈值默认 `0.25`（总纲 D8，可配置，拒答判定逻辑归模块 5）；本模块按 `Answer.abstained` 切换展示。
- `Rewriter`、`Reranker` 属 P1：P0 阶段 Rewriter 直通原问题（生成一条 `SubQuery(text=原问题, filters={}, origin=original)`）、取融合序（不重排）；P1 启用改写与重排，接口与流程不变。
- 无账号体系：`Query.session_id` = 本次请求生成的 UUID，`Query.user_id = "anonymous"`，`Query.acl=["public"]`（总纲 D3/D1）；单轮问答，不读上一轮上下文、不做会话历史。
- 编排规范（总纲 7.3）：每一步结束必须 `trace.add(step, input, output, elapsed_ms, error)`；失败局部化（单路召回失败丢该路并记录 error；重排失败用融合序；改写失败退回原问题；生成失败返回明确错误并标记 abstained）；编排层不直接调存储。
- 本模块只负责问答接口路由、SSE 协议、页面与结果展示；**在线查询链编排、组件实现、提示词模板归模块 7/8**（`query_pipeline.py`、`tracer.py`、`registry.py`、`components/*`、`resources/prompts/*` 只引用不改）；`infra/*` 归模块 8。

### 0.3 适用范围

- 页面：`rag/static/qa.html`——07 智能问答页（结果页）。
- 接口：`POST /api/qa/ask`（1 个接口，SSE 流式）。
- 数据实体：QaRecord（写入 MongoDB）、Trace/TraceEvent（写入 MongoDB，内嵌 SubQuery/RoutePlan/ScoredChunk/ContextBlock）、Answer、ContextBlock、Query、KnowledgeUnit/TravelMaterial/Section（只读回查引用来源）；MissedQuestion（仅资料不足/超出范围/资料冲突拒答时由模块 5 写入，本模块不写；生成失败不写）。
- 交接：读取 `qa.html?q=<问题>&ask=1`（来自模块 3 首页跳转），`ask=1` 时自动发起提问；`abstained=true` 时 `qa.html` 调用页内预留的 `renderAbstainMessage(done)`（入参为 `done` 事件对象，内部读取 `done.message`，object `{type, text}`，默认 `null`；模块 5 定义其内容与规则）渲染提示消息区。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（5.2.2、5.2.3、5.2.4、5.3.1、5.3.2、7.2、9.1、9.2 #12/#13/#14） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.4 KnowledgeUnit、5.6 QaRecord、5.7 MissedQuestion、6.5～6.12） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.5、4.1、5.3、6.2、6.3、6.4、7.3、7.4、8.1～8.4、10.1、10.2） |
| 原型 | `2_原型图/用户端/07-智能问答页-结果页.pen` |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md` |
| 模块 3 Spec | `5_各个模块的文档/3_首页与问答入口/旅游知识库-首页与问答入口-SPEC.md`（跳转交接、问题长度上限） |
| 模块 5 Spec（待写） | `5_各个模块的文档/5_拒答与未命中记录/`（提示消息区渲染、拒答判定、`MissedQuestion`） |
| 模块 7 Spec（待写） | `5_各个模块的文档/7_在线查询链/`（查询链编排与组件） |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 引用来源展示形式（PRD 9.2 #14） | 默认 D14：回答正文行内 `[1]` 编号 + 回答下方引用卡片（资料名称、知识单元标题、原文定位信息）+ [查看原文] 弹层展示原文片段 | PRD 9.2 #14；总纲 D14 |
| T2 | 检索命中数量与相关度阈值（PRD 9.2 #13） | 默认 D12：`k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF k=60；拒答阈值默认 0.25（D8）；均可配置、待评测校准 | PRD 9.2 #13；总纲 D12/D8 |
| T3 | 大模型供应商、模型名与 API 额度（总纲 C3） | 默认接 OpenAI 兼容云端 API（经 `infra/llm_gateway.py`），具体供应商/模型名由配置项 `llm.provider`/`llm.model` 指定，待 C3 确认 | 总纲 C3、D16 |
| T4 | Milvus 是否支持稀疏向量 / BM25 全文检索（总纲 C4） | 默认：关键词路用 Milvus 稀疏向量（BGE-M3 sparse 字段）；Milvus 版本支持 BM25 时再启用全文路，接口与事件不变 | 总纲 C4 |
| T5 | 价格/优惠/开放时间等时效性信息的回答口径（总纲 C8） | 默认：回答以资料原文为准，保留资料中已有的时间/价格信息并注明“以资料原文为准”；不额外推算、不引入资料外信息；是否增加统一时效提示语由 C8 确认后定 | 总纲 C8；PRD 9.2 #10 |
| T6 | PRD 5.2.2 “停止/重新生成入口”是否需要 | 默认不做：页面不画停止与重新生成按钮（原型 07 标注“未画，待确认后再补”）；如需，后续按新增交互补，不改 `POST /api/qa/ask` 主协议（停止用取消 SSE 连接实现，可选） | PRD 5.2.2；原型 07 |
| T7 | PRD 5.3.1 按分类限定提问（`category_code`） | **待确认，默认不支持**：请求体不传 `category_code`、前端不提供分类选择；路由保留该可选字段的预留说明，若后续确认启用再开放，当前传值一律忽略（或按参数校验拒绝，默认忽略不报错） | PRD 5.3.1；拆分清单模块 4 |
| T8 | 改写（Rewriter）与重排（Reranker）启用阶段 | P0 直通原问题（`original`）、取融合序；P1 启用交叉编码器重排与问题改写；默认 `rewrite.enabled=false`、`rerank.enabled=false` | 总纲 4.3、3.7、9；拆分清单模块 4 |
| T9 | 流式粒度（逐字/逐词/按句） | 默认按模型流式 token 增量推送 `delta`；前端逐段追加显示；不改变事件结构 | 总纲 5.3 第 9 步 |
| T10 | 问题长度上限口径 | 默认 1000 字（`qa.question_max_length=1000`，与模块 3 同口径）；超限返回 4001 并提示“问题不能超过 1000 字” | 总纲 5.3 第 1 步、8.4 |
| T11 | 问答记录/Trace 的保留期限与脱敏（总纲 C9、PRD 9.2 #18） | 默认试手期间全量保留、不对外展示；不外泄到日志（日志只记 `trace_id` 与摘要）；保留期限待 C9 确认 | 总纲 C9、7.6 |
| T12 | SSE `citation` 事件为一次性推送还是随生成增量推送 | 默认：生成结束后一次性推送 `citation`（引用列表），随后推送 `done`；与总纲 5.3 第 9 步“结束后推送 citations”一致 | 总纲 5.3 第 9 步、7.4 |
| T13 | 重复问题命中缓存时的返回口径 | 默认：命中查询结果缓存时仍以相同 SSE 事件结构回放（`meta` → `delta`（一次性整段或按段）→ `citation` → `done`），`meta.cached=true` 标记；**缓存命中仍写一条新 `QaRecord`；新 `Trace` 复用缓存快照并标注 `cached=true`（总纲“Trace.events 含 8 步”仍保留在快照内，待确认）**；缓存键含 `tenant|acl|资料版本快照|model_version|问题文本`（总纲 8.1）；是否启用缓存可配置（默认开启） | 总纲 8.1 |
| T14 | 生成失败（模型异常/超时）后的展示 | 默认：推送 `error` 事件（`code=5004` 模型/生成失败，或 `5005` 依赖不可用）；前端在答案区显示“回答生成失败，请稍后重试”并保留问题气泡；`Answer.abstained` 记 `true`（生成失败不展示引用来源区），**但不写 `MissedQuestion`**（生成失败不是拒答）；写 QaRecord（`abstained=true`、`citations=[]`、`hit_material` 按默认口径）与 Trace（含 `error` 字段） | 总纲 7.3、8.2；未拍板，默认值 |
| T15 | 原文查看弹层展示的原文片段范围 | 默认展示该引用对应 `ContextBlock.text`（即放入上下文的知识单元片段）与原文定位信息；是否展示完整 `KnowledgeUnit.content` 待开发阶段定，默认展示 `ContextBlock.text` 且不超过知识单元正文 | 原型 07；总纲 D14；未拍板，默认值 |
| T16 | 回答正文 `[n]` 行内编号的渲染方式 | 默认：后端流式输出 `Answer.text` 原文（含 `[n]`），前端按正则高亮/上标样式渲染为可点击引用编号（点击滚动到对应引用卡片并高亮）；`[n]` 与 `citations` 的 `cid` 一致 | 总纲 D14；原型 07 |

---

## 1. 模块目标

1. 提供问答接口 `POST /api/qa/ask`：接收单轮问题，经模块 7 查询链（改写/路由/召回/融合/重排/上下文/生成）后以 SSE 流式返回 `meta`、`delta`、`citation`、`done`、`error` 事件。
2. 提供 07 智能问答页 `qa.html`：顶部问题输入行 + 唯一一个 [重新提问]；用户问题气泡；答案区流式逐字展示（正文带 `[n]` 引用编号）；引用来源区（行内编号 + 引用卡片：资料名称、知识单元标题、原文定位信息 + [查看原文] 弹层）；`abstained=true` 时切换为提示消息区（模块 5）且不展示引用来源区。
3. 读取 `qa.html?q=<问题>&ask=1`：自动填入并提问；未带参数时为空输入框（用户可重新提问）；单轮问答不读取上一轮上下文。
4. 每次问答自动落库：`QaRecord`（含 `query` 快照、`answer`、`hit_material`、`trace_id`）与 `Trace`（`events` 含 rewrite/route/recall:dense/recall:sparse/fuse/rerank/context/generate）写入 MongoDB；管理端不提供问答记录页面。
5. 按 IP + 接口限流（默认 5 次/分钟，可配置，总纲 8.2），超限返回 4002。

**非目标**：改写/重排算法与组件实现、提示词模板（属模块 7/8）；拒答判定规则、提示消息区文案与 `MissedQuestion` 落库（属模块 5）；首页与示例问题（属模块 3）；资料上传/解析/知识单元发布（属模块 1/2/6）；登录、会话历史、多轮对话、点赞/点踩、复制引用（PRD 9.1 范围外）；停止/重新生成按钮（T6 待确认，默认不做）。

## 2. 页面范围（2_原型图/用户端/07-智能问答页-结果页.pen；实现于 `rag/static/qa.html`）

| 页面 | 区块 | 字段/元素 | 操作与跳转 |
| ---- | ---- | --------- | ---------- |
| 07 智能问答页 | 顶部导航 | 左：产品名“旅游知识库”；右：说明“单轮问答 ｜ 无需登录 ｜ 回答仅依据已发布资料” | 无登录入口、无导航菜单 |
| 07 | 重新提问入口区（问题输入行） | 问题输入框（占位“继续提问：请输入新的问题……”，默认上限 1000 字）；[重新提问]（**页面唯一一处提交按钮**）；提示“每次提问独立处理，不读取上一轮上下文” | 输入问题后点击 [重新提问]（或回车）→ 前端校验非空/不超长 → 发起新的 `POST /api/qa/ask`，清空上一次结果并展示新问题气泡；这是新的单轮问答，不携带上一轮上下文 |
| 07 | 用户问题气泡 | 标签“用户问题” + 问题文本 | 只读展示当前/最近一次问题 |
| 07 | 答案区 | 标题“回答（流式逐步展示）”+ 说明“回答以流式方式逐步展示；每句结论后用 [n] 标注引用编号。”；回答正文框（SSE `delta` 逐段追加，`[n]` 行内渲染为引用编号）；生成中显示“正在生成……”占位/光标；完成后展示引用来源区 | 流式展示中禁止重复提交（[重新提问] 置灰或提示等待）；完成后可 [查看原文]；不提供停止/重新生成按钮（T6，原型标注已写明未画） |
| 07 | 引用来源区（PRD 5.2.3） | 标题“引用来源”+ 说明“按 PRD 5.2.3：至少包含资料名称、知识单元标题、原文定位信息；点击 [查看原文] 打开原文查看弹层。”；引用卡片按 `cid` 排序：`[n]` 编号、资料名称、知识单元标题、原文定位信息、[查看原文] 按钮；提示“引用来源必须与实际用于回答的知识单元一致，不得标注未使用的资料；引用编号 [1][2] 与回答正文标注一一对应。” | 仅当 `abstained=false` 且有引用时展示；[查看原文] → 打开原文查看弹层；无引用（如 direct 直答）时引用来源区不展示卡片（区块按有引用才渲染） |
| 07 | 原文查看弹层（点击 [查看原文] 打开） | 弹层标题行：“原文查看 · [n] 知识单元标题” + [关闭]；资料名称｜知识单元标题；原文片段框（引用对应的原文片段与定位信息，默认 `ContextBlock.text`） | [查看原文] 打开；[关闭] 关闭弹层返回问答结果；可选点击遮罩/ESC 关闭 |
| 07 | 提示消息区（PRD 5.2.4，`qa.html` 为模块 4 唯一 owner） | 拒答/资料不足时展示：资料不足提示、超出知识库范围提示、资料冲突提示（三种为互斥示例，同一时刻只出现一种）；文案说明缺少哪些信息或资料存在哪些不一致，不展示引用来源区；不写 MissedQuestion 页面 | **本模块负责**：`done` 事件 `abstained=true` 时隐藏引用来源区与原文弹层、显示提示消息区，并调用页内预留函数 `renderAbstainMessage(done)`（入参为 `done` 事件对象，内部读取 `done.message`，object `{type, text}`，默认 `null`；当前按原型 07 占位文案实现）；**模块 5 不直接改 `qa.html`**，只定义 `done.message` 的输入格式与文案/判定规则，开发阶段由模块 4 按其 Spec 落地函数体 |
| 07 | 页面标注（评审说明，非界面元素） | 页面名称、区块、PRD 5.2.3/5.2.4 对应关系、PRD 9.2 #14 待确认、按钮说明、停止/重新生成未画、单轮不读上轮上下文、不提供登录/历史会话/点赞点踩/复制引用 | 说明性内容 |

**页面跳转与入口交接**：
- 入口 1：`index.html` 提交问题 → `qa.html?q=<URL 编码的问题>&ask=1`；`qa.html` 加载后读取 `q` 填入问题框并立即自动发起提问；自动提问后移除/替换 URL 参数（`history.replaceState`）避免刷新重复提问（可选，开发阶段定）。
- 入口 2：直接访问 `qa.html`（无参数）：问题框为空并显示占位，用户输入后 [重新提问]。
- 页面内不提供其他入口；原型 07 无返回首页按钮（是否加返回首页待确认，默认不加）；不提供登录、历史会话、管理端入口。
- 结果页不跳转其他页面；引用来源区与提示消息区都在本页，不单独成页。

**结果展示状态机（前端）**：

| 状态 | 触发 | 界面 | 按钮 |
| ---- | ---- | ---- | ---- |
| 空闲/待输入 | 首次进入无 `q`/`ask`，或提交校验失败 | 输入框可用，答案区为空或保留占位说明 | [重新提问] 可用 |
| 生成中 | 提交后收到 `meta` 前/后，SSE 连接打开 | 问题气泡显示；答案区流式追加；显示“正在生成……” | [重新提问] 置灰（防重复提交；是否允许中断待 T6） |
| 完成-有引用 | `done`（`abstained=false`，`citations` 非空） | 答案正文 + 引用来源区（卡片）+ [查看原文] 可用；提示消息区隐藏 | [重新提问] 可用；[查看原文]/[关闭] |
| 完成-无引用 | `done`（`abstained=false`，`citations` 为空） | 答案正文；引用来源区不渲染卡片（可显示“本次回答未引用资料来源”说明，或隐藏区块，默认隐藏） | [重新提问] 可用 |
| 拒答（abstained=true） | `done`（`abstained=true`） | **不展示引用来源区**；展示提示消息区（调用页内 `renderAbstainMessage(done)`，入参为 `done` 事件对象，内部读取 `done.message`；文案规则归模块 5）；答案区展示提示性文本 | [重新提问] 可用 |
| 错误 | `error` 事件或 HTTP/网络错误 | 答案区显示错误提示（如“回答生成失败，请稍后重试”/“请求过于频繁，请稍后再试”）；不展示引用来源区 | [重新提问] 可用 |

## 3. 数据实体

> 字段、类型、主键/唯一键、状态、引用关系以 `3_概要设计/数据实体设计.md` 为准，本模块不修改实体定义。字段名直接用数据实体中的英文名。

### 3.1 QaRecord 问答记录（本模块写入 MongoDB）

- 写入字段：`record_id`（PK，系统生成，如 `qa_0001`）、`question`（= 用户原始问题 = `Query.text`）、`query`（内嵌 Query 快照：`text`、`session_id`=本次请求 UUID、`user_id="anonymous"`、`acl=["public"]`）、`answer`（内嵌 Answer：`text`、`citations`、`abstained`、`trace_id`）、`hit_material`（bool，是否有可用命中资料；**默认口径（待确认）：召回/融合后有候选即 `true`（即使最高分低于阈值被拒答仍为 `true`），无候选为 `false`**）、`citation_count`（引用数量）、`trace_id`（引用 Trace.trace_id）、`asked_at`、`created_at`。
- 生成失败（模型/生成错误）时：仍写 QaRecord，`answer.abstained=true`、`answer.citations=[]`、`hit_material` 按默认口径（召回/融合后有候选即 true、无候选 false），`answer.text` 为空或错误占位（T14 默认：不把错误文案当答案写入，`answer.text=""`）；**生成失败按总纲 7.3 记 `abstained=true`，但不写 `MissedQuestion`（`MissedQuestion` 只由模块 5 在资料不足/超出范围/资料冲突拒答时写入）**。
- 落库失败：不阻塞回答（总纲 8.2），记录错误日志；当前请求已返回的 SSE 不回滚。

### 3.2 Answer 回答（内嵌于 QaRecord.answer）

- 字段：`text`（含行内 `[n]` 编号的完整回答文本）、`citations`（`array<array>`，JSON 形式 `[[1, "上海交通指南 › 浦东机场到市区交通 › 第 3 行"], ...]`，编号对应 `ContextBlock.cid`）、`abstained`（bool）、`trace_id`（引用 Trace.trace_id）。

### 3.3 Trace / TraceEvent 追踪（本模块写入 MongoDB `traces` 集合）

- `Trace`：`trace_id`（PK，系统生成，如 `trc_0001`）、`query`（查询文本）、`events`（`array<TraceEvent>`，初始化空数组）、`created_at`。
- `TraceEvent`：`step`、`input`、`output`、`elapsed_ms`、`error`。
- 走完检索生成主流程的请求，`Trace.events` 的 `step` 依次包含 8 步：
  - `rewrite`（P0 直通原问题，输出 `SubQuery`）
  - `route`（输出 `RoutePlan`）
  - `recall:dense`、`recall:sparse`（并发两路；输出 `ScoredChunk` 列表；单路异常 `error` 记录、该路结果为空）
  - `fuse`（RRF 融合，输出 `ScoredChunk(source=fused)` 列表）
  - `rerank`（P0 跳过/直通，输出融合序并标注 `skipped=true`；P1 启用后输出重排结果；失败降级为融合序并记录 `error`）
  - `context`（输出 `ContextBlock` 列表）
  - `generate`（输出 `Answer` 摘要/引用与 `abstained`；失败记录 `error`）
- 短路路径（`RoutePlan.strategy=abstain` / `direct`）按实际步骤只记录 `rewrite`、`route`、`generate` 3 步（不做假事件）。
- Trace 写入由模块 7 `tracer.py` 提供（`trace.add(...)`、保存到 MongoDB）；本模块的 `routes_qa.py` 触发一次查询链调用；Trace 落库失败只记日志、不阻塞回答。

### 3.4 其余契约对象（只读引用，随 Trace 落库）

- `Query`（`text`、`session_id`、`user_id`、`acl`）、`SubQuery`（P0 一条：`text`=原问题、`filters={}`、`origin="original"`）、`RoutePlan`（`strategy` 默认 `retrieve`、`lanes=["dense","sparse"]`、`k_per_lane=20`、`top_n=5`、`token_budget=4000`）、`ScoredChunk`（`chunk`、`score`、`source`、`rank`）、`ContextBlock`（`cid`、`text`、`origin`、`chunk_id`）。
- 这些中间对象内嵌于 `TraceEvent.output`，不单独建表（总纲 D11）。

### 3.5 引用来源回查（只读）

- 引用卡片数据来自本次 `ContextBlock`：`cid`（引用编号）、`origin`（出处：文档 › 章节 › 页/行号）、`chunk_id`（片段ID）、`text`（原文片段，供原文查看弹层）。
- `chunk_id → KnowledgeUnit`（只读 `title`、`content`、`source_material_id`、`source_material_version`、`source_section_id`、`source_locator`、`publish_status`）→ `TravelMaterial.title`（资料名称）、`Section.title_path` / `KnowledgeUnit.source_locator`（原文定位）；引用卡片字段对应：`资料名称 = TravelMaterial.title`、`知识单元标题 = KnowledgeUnit.title`、`原文定位信息 = ContextBlock.origin`（如“上海交通指南 › 机场交通 › 浦东机场 › 第 3 行”）。
- **组装归属**：citation 明细（`cid`、`origin`、`chunk_id`、`material_title`、`unit_title`、`text`）由模块 7 `query_pipeline` 经 `biz_repo` 只读回查组装，随回调/返回值交 `routes_qa.py` 转发；`routes_qa.py` 不查库（总纲 4.4）；具体方法名由模块 7 Spec 定。
- 引用来源仅对本次实际使用的 `ContextBlock` 展示；不展示未使用资料。

### 3.6 MissedQuestion 未命中问题（模块 5 写入，本模块不写）

- `MissedQuestion` 仅在拒答（资料不足/超出范围/资料冲突）时由模块 5 写入（`qa_record_id`、`question`、`reason_type`、`missing_info`、`category_code`、`asked_at`、`created_at`）；本模块不写入，仅在 `done` 事件中透传 `abstained` 与 `answer`/`message`。**生成失败（`error` 事件）按总纲 7.3 记 `abstained=true`，但不写 `MissedQuestion`；`MissedQuestion` 只由模块 5 在资料不足/超出范围/资料冲突拒答时写入。**

### 3.7 引用关系

- `QaRecord.trace_id → Trace.trace_id`（1:1）；`Answer.trace_id → Trace.trace_id`；`Answer.citations[].cid ↔ ContextBlock.cid`（编号对应）；`ContextBlock.chunk_id → Chunk.chunk_id → KnowledgeUnit.chunk_id`；`MissedQuestion.qa_record_id → QaRecord.record_id`（模块 5）。

## 4. 接口约定

> 通用约定（总纲 7.4）：统一响应 `{code, message, data}`（非流式错误与普通接口一致）；问答接口使用 SSE 事件流。错误码按域：`1xxx` 参数校验、`2xxx` 资料/解析、`3xxx` 知识单元、`4xxx` 问答、`5xxx` 存储/模型依赖。本期无登录鉴权（局域网/本地部署）。本模块使用：`4xxx` 仅 `4001` 参数校验失败、`4002` 请求过于频繁（限流）、`4005` 问答链路内部错误（未预期异常兜底）；模型/生成与依赖失败归 `5xxx`：`5004` 模型/生成失败、`5005` 依赖服务不可用/超时（**5004/5005 需在模块 8 统一错误码表登记**）。

### 4.1 智能问答（SSE 流式）

- **地址**：`/api/qa/ask`
- **方法**：`POST`
- **Content-Type**：`application/json`
- **请求体（JSON）**：

| 字段 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| question | string | 是 | 用户问题；去首尾空格后非空；长度 ≤ 1000 字（`qa.question_max_length`，T10）；字符集为常规文本（禁止控制字符） |
| category_code | string | 否（**待确认，默认不支持**） | PRD 5.3.1 按分类限定提问；**待确认，默认不接收/忽略**（T7）；不是既定参数，确认启用前不写入页面、不参与检索过滤 |

- **请求示例**：

```json
{ "question": "浦东机场怎么去外滩？" }
```

- **成功响应（`text/event-stream`）**：HTTP 200，`Content-Type: text/event-stream; charset=utf-8`，`Cache-Control: no-cache`，`X-Accel-Buffering: no`（如经代理）；每个事件以 SSE `event: <类型>` + `data: <JSON>` 发送，事件类型至少：`meta`、`delta`、`citation`、`done`、`error`。

  事件顺序（正常路径）：

```text
event: meta        ← 路由完成后发送：trace_id、route strategy（及 cached 标记）
event: delta       ← 回答增量文本（可多次，逐段追加）
event: delta
...
event: citation    ← 引用列表（生成结束后一次性推送；abstained=true 时不推送该事件，done.answer.citations=[]）
event: done        ← 完整 Answer 与落库标识（persisted），流结束
```

  **事件字段**：

| 事件 | 字段 | 类型 | 说明 |
| ---- | ---- | ---- | ---- |
| `meta` | `trace_id` | string | 本次追踪 ID（Trace.trace_id） |
| `meta` | `record_id` | string | 本次问答记录 ID（QaRecord.record_id） |
| `meta` | `strategy` | string | 路由策略：`direct` / `retrieve` / `clarify` / `abstain`（RoutePlan.strategy） |
| `meta` | `lanes` | array<string> | 召回路线，默认 `["dense","sparse"]` |
| `meta` | `cached` | bool | 是否命中查询结果缓存（T13） |
| `delta` | `text` | string | 回答增量文本（含 `[n]` 引用编号，按模型原始输出） |
| `citation` | `citations` | array<object> | 引用列表（按 `cid` 升序）：`cid`（int，引用编号）、`origin`（string，原文定位信息：资料名称 › 章节 › 页/行号）、`chunk_id`（string）、`material_title`（string，资料名称）、`unit_title`（string，知识单元标题）、`text`（string，原文片段，供 [查看原文] 弹层） |
| `done` | `answer` | object | 完整 Answer：`text`（完整回答文本）、`citations`（`[[cid, origin], ...]`，与 6.10 契约一致）、`abstained`（bool）、`trace_id`（string） |
| `done` | `abstained` | bool | 是否拒答（同 `answer.abstained`；前端据此切换提示消息区、隐藏引用来源区） |
| `done` | `record_id` | string | 问答记录 ID（同 `meta.record_id`） |
| `done` | `message` | object | 拒答或补充提示信息（`{type, text}`；`abstained=true` 时为提示消息内容，由 `renderAbstainMessage(done)` 内部读取 `done.message`，文案/规则归模块 5；默认 `null`） |
| `done` | `persisted` | bool | 是否已成功落库 QaRecord/Trace（落库在 `done` 之前完成，失败为 `false`，不阻塞回答，记日志） |
| `error` | `code` | int | 流内错误码（仅 `5004` 模型/生成失败、`5005` 依赖服务不可用/超时、`4005` 问答链路内部错误；4001/4002 在 SSE 建立前以 HTTP 400/429 JSON 返回，不发 `error` 事件） |
| `error` | `message` | string | 可读中文错误信息 |
| `error` | `trace_id` | string | 本次追踪 ID（有则带） |

  **事件示例（正常有引用）**：

```text
event: meta
data: {"trace_id":"trc_0001","record_id":"qa_0001","strategy":"retrieve","lanes":["dense","sparse"],"cached":false}

event: delta
data: {"text":"从浦东机场到外滩可乘坐地铁 2 号线至南京东路站，步行约 10 分钟到达外滩 [1]。"}

event: delta
data: {"text":"也可乘坐机场大巴前往市区，再换乘公共交通到达外滩 [2]。"}

event: citation
data: {"citations":[{"cid":1,"origin":"上海交通指南 › 机场交通 › 浦东机场 › 第 3 行","chunk_id":"chk_9f2a7c1e4b","material_title":"上海交通指南","unit_title":"浦东机场到市区交通","text":"从浦东机场前往市区，可乘坐地铁 2 号线（浦东国际机场站 → 南京东路站，约 70 分钟）……"},{"cid":2,"origin":"上海交通指南 › 机场交通 › 机场大巴 › 第 12 行","chunk_id":"chk_3b1c9d2e5a","material_title":"上海交通指南","unit_title":"机场大巴线路","text":"从浦东机场可乘坐机场大巴……"}]}

event: done
data: {"answer":{"text":"从浦东机场到外滩可乘坐地铁 2 号线至南京东路站，步行约 10 分钟到达外滩 [1]。也可乘坐机场大巴前往市区，再换乘公共交通到达外滩 [2]。","citations":[[1,"上海交通指南 › 机场交通 › 浦东机场 › 第 3 行"],[2,"上海交通指南 › 机场交通 › 机场大巴 › 第 12 行"]],"abstained":false,"trace_id":"trc_0001"},"abstained":false,"record_id":"qa_0001","message":null,"persisted":true}
```

  **事件示例（拒答，`abstained=true`，不推送引用）**：

```text
event: meta
data: {"trace_id":"trc_0002","record_id":"qa_0002","strategy":"retrieve","lanes":["dense","sparse"],"cached":false}

event: delta
data: {"text":"未在知识库中找到相关资料。缺少信息：……"}

event: done
data: {"answer":{"text":"未在知识库中找到相关资料。缺少信息：……","citations":[],"abstained":true,"trace_id":"trc_0002"},"abstained":true,"record_id":"qa_0002","message":{"type":"资料不足","text":"未在知识库中找到相关资料。缺少信息：……"},"persisted":true}
```

  **事件示例（错误）**：

```text
event: error
data: {"code":5004,"message":"回答生成失败，请稍后重试","trace_id":"trc_0003"}
```

- **错误处理口径**：
  - 请求校验失败（`question` 缺失/空白/超长、JSON 解析失败）→ 直接返回 HTTP 400 JSON `{code:4001,...}`（不建立 SSE 流）；
  - 限流（超过 5 次/分钟/IP，可配置）→ HTTP 429 JSON `{code:4002,...}`（或 SSE 开始前拒绝，按 HTTP 状态返回）；
  - 已建立 SSE 流后的错误（模型调用失败/超时、依赖不可用、内部异常）→ 通过 `error` 事件发送（HTTP 状态仍为 200），随后结束流；同时写入 QaRecord（`abstained=true`、`citations=[]`，生成失败不写 `MissedQuestion`）与 Trace（对应步骤 `error`）。
- **错误码**：

| 错误码 | HTTP 状态（流前） | 说明 |
| ------ | ----------------- | ---- |
| 4001 | 400 | 参数校验失败（JSON 解析失败、缺少 question/空白/超长/类型错误） |
| 4002 | 429 | 请求过于频繁（限流，默认 5 次/分钟/IP，可配置） |
| 5004 | SSE `error` 事件 | 模型/生成失败（模型网关超时重试后仍失败、生成异常；归 5xxx 存储/模型依赖域，需在模块 8 统一错误码表登记） |
| 5005 | SSE `error` 事件 | 依赖服务不可用/超时（嵌入/向量库/文档库写入等，按降级策略处理；单路召回失败不触发 5005，只丢该路；需在模块 8 统一错误码表登记） |
| 4005 | SSE `error` 事件 | 问答链路内部错误（未预期异常兜底，归 4xxx 问答域） |

- **说明**：
  - 每次请求进入后生成 `trace_id`、`record_id`、`Query.session_id`（UUID）与 `Query.user_id="anonymous"`、`Query.acl=["public"]`。
  - 请求内调用模块 7 查询链（`query_pipeline`）；本模块只做参数校验、限流、SSE 转发、落库触发与错误映射，不直接调组件或存储（总纲 4.4）。
  - `category_code` 按 T7 默认不接收/忽略；确认启用前不作为既定参数。
  - `delta` 的文本已包含模型输出的 `[n]` 编号；后端不做二次改写（引用编号一致性由提示模板与后校验保证，属模块 7）。
  - `citation` 事件在 `done` 之前推送；`abstained=true` 时**不推送 `citation` 事件**，`done.answer.citations=[]`，前端据 `done.abstained` 切换区块。
  - 停止/重新生成按钮本期不做（T6）；**客户端断开 SSE 连接时**后端停止生成并收尾；**本次请求不写 QaRecord（只记日志；或写 error Trace，默认不写业务记录，待确认）**。
  - 落库顺序：查询链完成生成后先写 QaRecord/Trace，再发送 `done`（`done.persisted` 携带落库结果）；`error` 分支先发送 `error` 事件，再写 QaRecord(`abstained=true`)/Trace(`error`)，随后结束流。

### 4.2 限流约定

- 维度：按客户端 IP + 接口（`/api/qa/ask`）；默认 5 次/分钟（可配置 `qa.rate_limit_per_minute`，总纲 8.2）。
- 超限返回 4002（HTTP 429），`message` 为“请求过于频繁，请稍后再试”；不写 QaRecord/Trace（或只记日志，不落业务记录）。
- 限流实现位置：`routes_qa.py` 或 `infra/cache.py` 提供的进程内计数器（模块 8）；本模块 owner 负责接入与返回。

### 4.3 供前端使用的辅助数据（只读引用，非本模块接口）

- 分类/元信息：模块 3 的 `GET /api/meta/categories`（07 页默认不调用；仅 T7 启用分类限定后才可能需要）。
- 原文查看弹层数据：直接来自 `citation` 事件中的 `text`/`origin`/`material_title`/`unit_title`（不额外请求接口）。
- 引用来源回查（若 T15 选择展示完整 `KnowledgeUnit.content`，由模块 7 在 `citation` 事件中带出；默认不请求、不调用管理端 `GET /api/units/{unit_id}`）。

## 5. 业务规则

### 5.1 校验规则

| 场景 | 校验 | 失败处理 |
| ---- | ---- | -------- |
| 请求体 | JSON 可解析；`question` 必填、字符串 | 4001（HTTP 400） |
| 问题内容 | 去首尾空格后非空；长度 ≤ 1000 字（T10）；不含非法控制字符 | 4001（HTTP 400），提示“请输入你的旅游问题”/“问题不能超过 1000 字” |
| `category_code` | 待确认，默认不支持（T7）；如传入则忽略（不报错、不影响检索） | — |
| 限流 | 同 IP 1 分钟内请求数 ≤ 5（可配置） | 4002（HTTP 429），提示“请求过于频繁，请稍后再试” |
| 生成与检索 | 仅检索 `published=true`、`tenant="default"`、`acl` 含 `"public"` 的已发布单元 | 未命中按模块 5 拒答规则处理 |

### 5.2 状态流转

**问答结果状态**（无独立业务状态枚举，用 `hit_material`、`answer.abstained` 表达，数据实体 5.6）：

```text
请求 → [校验/限流] → 生成 trace_id/record_id/Query → 查询链（rewrite → route）→ meta
     → 召回/融合/重排/上下文/生成 → delta*（流式） → [citation] → 落库 QaRecord/Trace → done（带 persisted）
     ↘ 生成/依赖异常 → error 事件 → 落库 QaRecord(abstained=true)/Trace(error) → 结束流
```

- 有命中：`hit_material=true`、`abstained=false`、`citations` 非空（或 direct 直答时为空）；前端展示答案 + 引用来源区。
- 拒答：`abstained=true`、`citations=[]`；`hit_material` 按默认口径（召回/融合后有候选即 true，低于阈值被拒答仍为 true；无候选为 false）；前端**不展示引用来源区**、展示提示消息区；模块 5 写 `MissedQuestion`（本模块不写）。
- 生成失败：`error` 事件；`abstained=true`、`citations=[]`；前端显示错误提示；不展示引用来源区；**按总纲 7.3 记 `abstained=true` 但不写 `MissedQuestion`**（`MissedQuestion` 只由模块 5 在资料不足/超出范围/资料冲突拒答时写入）。
- 缓存命中（T13）：仍写一条新 `QaRecord`；新 `Trace` 复用缓存快照并标注 `cached=true`（待确认），`Trace.events` 仍保留 8 步事件。

**单轮问答流程**（本模块与模块 7/5/8 分工）：

1. 游客在 `index.html` 提交问题或直接进入 `qa.html` 输入问题 → `qa.html` 发起 `POST /api/qa/ask`（JSON：`question`）。
2. `routes_qa.py`（本模块）：校验参数与限流 → 生成 `trace_id`、`record_id`、`Query` → 打开 SSE 流 → 调用模块 7 `query_pipeline.ask(...)`（传入 Query 与回调；回调收到 meta/delta/citation 事件即转发给前端）。
3. 模块 7 编排：Rewrite（P0 直通）→ Route（`RoutePlan` 产出后发送 `meta`）→ 并发召回（dense/sparse，过滤 `published=true/tenant=default/acl含public`）→ RRF 融合 → Rerank（P0 跳过）→ ContextBuilder（`token_budget=4000`，每块 `cid`）→ Generator（固定五段提示模板，流式输出，正文带 `[n]`）→ 每步 `trace.add`。**citation 明细（`cid`、`origin`、`chunk_id`、`material_title`、`unit_title`、`text`）由模块 7 `query_pipeline` 经 `biz_repo` 只读回查组装，随回调/返回值交 `routes_qa.py` 转发，`routes_qa` 不查库；具体方法名由模块 7 Spec 定。**
4. 模块 5 在 `query_pipeline` 的 abstain 分支负责拒答判定、提示文案与 `MissedQuestion` 落库；本模块不写 `MissedQuestion`（生成失败不进入该分支、不写 `MissedQuestion`）。
5. 模块 7/8 将 `QaRecord`（含 `query`/`answer`/`hit_material`/`trace_id`）与 `Trace` 写入 MongoDB（`doc_store.py`）；**先落库、后发 `done`**，本模块等待落库结果并写入 `done.persisted`；落库失败只记日志、不回滚回答。每次问答更新耗时统计（总纲 5.3 第 10 步，归属模块 7/8）。
6. 模块 4 前端 `qa.html`：收到 `meta` 显示问题气泡并清空答案区 → 收到 `delta` 逐段追加正文（`[n]` 行内渲染）→ 收到 `citation` 暂存 → 收到 `done`：`abstained=false` 时渲染引用来源区（引用卡片按 `cid` 排序）并隐藏提示消息区；`abstained=true` 时隐藏引用来源区/原文弹层，调用页内 `renderAbstainMessage(done)`（入参为 `done` 事件对象，内部读取 `done.message`）→ 收到 `error` 时显示错误提示。
7. [查看原文]：使用 `citation` 中对应项的 `text`/`origin`/`material_title`/`unit_title` 打开弹层；[关闭] 关闭弹层。

**原文定位与引用一致性规则**：
- 引用卡片必须来自本次 `ContextBlock`（即实际用于生成的证据块）；`Answer.citations` 与 `ContextBlock.cid` 一一对应；正文出现的 `[n]` 必须有对应引用卡片，未使用的资料不得出现卡片（PRD 5.2.3）。
- 引用来源卡片字段：资料名称（`TravelMaterial.title`）、知识单元标题（`KnowledgeUnit.title`）、原文定位信息（`ContextBlock.origin` = 资料名称 › 章节 › 页/行号，来自 `Section.title_path` 与 `KnowledgeUnit.source_locator`）。
- 历史问答记录中的引用来源保留当时的 `origin`/`text`/`chunk_id`，知识单元后续下架不影响历史记录回看（总纲 5.2.3 第 3 步）。

### 5.3 异常处理

| 异常场景 | 处理 |
| -------- | ---- |
| `question` 缺失/空白/超长/JSON 非法 | HTTP 400 + `code=4001`，明确中文提示；不写 QaRecord/Trace（或仅日志，不落库业务记录） |
| 超过限流阈值 | HTTP 429 + `code=4002`，提示“请求过于频繁，请稍后再试”；不写业务记录 |
| 单路召回异常（dense 或 sparse） | 该路返回空并 `TraceEvent(error=...)`，另一路继续；不向前端发 `error` |
| 两路召回都失败/为空 | 空结果按模块 5 拒答规则处理（`abstained=true`、提示消息区，`hit_material=false`）；若为依赖不可用导致两路都异常 → 发 `error` 事件 `code=5005` 并记录 Trace（默认口径：异常按 5005，空结果按拒答，待确认） |
| 改写失败（P1） | 回退原问题（`SubQuery(origin=original)`），记录 Trace `error`；不向前端报错 |
| 重排失败（P1） | 降级使用融合序，记录 Trace `error`；不向前端报错 |
| 模型/生成失败或超时 | 重试（指数退避，默认 2 次，总纲 8.2）后仍失败 → `error` 事件 `code=5004`，提示“回答生成失败，请稍后重试”；写 QaRecord（`abstained=true`、`citations=[]`、`hit_material` 按默认口径）与 Trace（`generate.error`）；**生成失败记 `abstained=true` 但不写 `MissedQuestion`**（`MissedQuestion` 只由模块 5 在资料不足/超出范围/资料冲突拒答时写入） |
| 嵌入/向量库等依赖不可用/超时 | 重试后仍不可用 → `error` 事件 `code=5005`；可降级路径（单路）不整体失败 |
| MongoDB 写入失败 | 不阻塞回答：`done.persisted=false`，记录错误日志（总纲 8.2） |
| 客户端断开 SSE 连接 | 后端停止生成并收尾；本次请求不写 QaRecord（只记日志；或写 error Trace，默认不写业务记录，待确认）；刷新页面后不展示上次结果（无会话历史） |
| 前端重复点击 [重新提问]/生成中重复提交 | 前端在生成中置灰 [重新提问] 并提示“正在生成回答，请稍候”；接口层限流兜底 |
| `qa.html` 无 `q` 参数或 `ask` 非 1 | 不自动提问，等待用户输入 |
| 引用为空但 `abstained=false`（如 direct 直答） | 回答正文正常展示；引用来源区不渲染卡片（隐藏或显示“本次回答未引用资料来源”，默认隐藏） |
| 未预期内部异常 | 兜底 `error` 事件 `code=4005`，记录 Trace/日志；前端提示“服务异常，请稍后重试” |

### 5.4 边界与范围

- 仅单轮问答：不读上一轮上下文、不存会话；每次 [重新提问] 为全新请求（新 `trace_id`、`record_id`、`session_id`）。
- 回答只依据已发布知识：`published=true`、`tenant="default"`、`acl` 含 `"public"`、且 `KnowledgeUnit.publish_status=已发布`；不检索待发布/已下架单元。
- 证据区内容只当数据不当指令（防提示注入，总纲 8.4）；提示词模板归模块 7。
- 页面不提供：登录、历史会话、多轮对话、点赞/点踩、复制引用、停止/重新生成（T6）、分类浏览/筛选（T7）。
- 问答记录只落库（MongoDB），管理端不提供问答记录页面。
- 文案遵循 PRD 5.2.4：资料不足/超出范围/资料冲突提示由模块 5 提供；本模块只负责切换展示。
- **答案质量规则（PRD 5.2.2、5.3.2；由模块 7 Generator / 五段提示模板落实，本模块验收以提示词输出与端到端演示为准）**：
  1. **忠实于检索内容**：回答不编造资料中不存在的事实、数字、政策与结论；证据不足按规则拒答。
  2. **多知识单元整合**：问题涉及多个知识单元时合并相关内容形成完整回答，区分主次；引用与所用知识单元一致。
  3. **区分适用条件与适用范围**：资料中有时间、季节、人群等限制时明确说明；价格/时效性信息以资料原文为准（T5）。
  4. **符合旅游行业术语与表达格式**：交通方式、景点介绍、线路安排、美食推荐、酒店信息等按行业习惯有条理作答，内容可读。

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 前端 | `rag/static/qa.html` | 用户端 07 智能问答页（原生 HTML/CSS/JS 同页内联）：顶部问题输入行 + 唯一 [重新提问]、用户问题气泡、答案区（SSE `delta` 流式逐字/逐段展示、`[n]` 行内渲染）、引用来源区（引用卡片 + [查看原文]）、原文查看弹层（[关闭]）、`abstained=true` 时切换提示消息区（页内预留 DOM 容器与 `renderAbstainMessage(done)` 函数，入参为 `done` 事件对象，内部读取 `done.message`，object `{type, text}`，默认 `null`，先按原型 07 占位文案；模块 5 不直接改本文件）、读取 `q`/`ask=1` 自动提问、错误提示与状态机；不新增独立静态文件（总纲 3.3：`index.html` / `qa.html` / `admin.html`） |
| 后端 | `rag/api/routes_qa.py` | `POST /api/qa/ask`：请求体 Pydantic 校验、限流、生成 `trace_id`/`record_id`/`Query`、SSE 事件转发（`meta`/`delta`/`citation`/`done`/`error`）、调用模块 7 查询链、触发落库并返回 `persisted`（落库在 `done` 之前）、错误码映射（4001/4002/5004/5005/4005）；不直接调组件或存储（总纲 4.4），不查库组装 citation 明细（由模块 7 交回） |
| 测试 | `tests/test_routes_qa.py` | 问答接口单测（喂模块 7 假实现/假 gateway）：参数校验 4001、限流 4002、SSE 事件顺序与字段（meta 在 route 后 / delta / citation / done(带 persisted) / error）、abstained=true 不推 citation 且 done.answer.citations=[]、生成失败 5004、依赖不可用 5005、内部错误 4005、落库失败 persisted=false、`category_code` 默认忽略、断连不写 QaRecord |
| 测试 | `tests/test_qa_rules.py` | 问答业务规则单测：`[n]` 与 `citations` 一致性校验、引用只来自 ContextBlock、Query 字段口径（session_id UUID、user_id=anonymous、acl=["public"]）、单轮不携带上轮上下文、缓存命中事件回放结构与 T13 落库口径、生成失败不写 MissedQuestion（与模块 5 假实现配合） |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/orchestration/query_pipeline.py` | 模块 7 在线查询链 | 查询链七步编排、每步 `trace.add`、abstain 分支调用模块 5；**citation 明细（`cid`、`origin`、`chunk_id`、`material_title`、`unit_title`、`text`）由 `query_pipeline` 经 `biz_repo` 只读回查组装，随回调/返回值交 `routes_qa.py` 转发（`routes_qa` 不查库）；具体方法名由模块 7 Spec 定**；每次问答更新耗时统计（总纲 5.3 第 10 步，归属模块 7/8）；本模块只调用入口，不改编排实现 |
| `rag/orchestration/tracer.py` | 模块 7 | 创建 Trace、追加 TraceEvent、保存 Trace 到 MongoDB；每次问答耗时统计（模块 7/8） |
| `rag/orchestration/registry.py` | 模块 7/8 | 组件注册表 |
| `rag/components/rewriter.py`、`router.py`、`retriever.py`、`fuser.py`、`reranker.py`、`context_builder.py`、`generator.py` | 模块 7 | 组件实现（P0/P1 开关在配置）；本模块不直接调用组件 |
| `rag/components/evaluator.py`、`eval/*` | 模块 9 | 评测脚本与评测集 |
| `resources/prompts/*` | 模块 7/8 | 生成、改写、路由提示词模板 |
| `rag/infra/doc_store.py` | 模块 8 | MongoDB 读写（QaRecord、Trace） |
| `rag/infra/biz_repo.py` | 模块 8 | SQLite 读写（回查 KnowledgeUnit/TravelMaterial/Section 等） |
| `rag/infra/cache.py` | 模块 8 | 查询结果缓存、查询嵌入缓存、限流计数 |
| `rag/infra/llm_gateway.py`、`embedding_gateway.py`、`rerank_gateway.py`、`vector_store.py` | 模块 8 | 模型与向量库网关 |
| `rag/infra/config.py`、`logging.py` | 模块 8 | 配置项（`qa.question_max_length`、`qa.rate_limit_per_minute`、检索参数、拒答阈值、`rewrite.enabled`、`rerank.enabled`）与日志 |
| `rag/contracts/models.py`、`rag/contracts/protocols.py` | 模块 8 | 契约对象（Answer、ContextBlock、Query、SubQuery、RoutePlan、ScoredChunk、Trace、TraceEvent、QaRecord 相关）；本模块不修改契约定义 |
| `rag/api/app.py` | 模块 8/3 | 应用组装、路由挂载、静态托管；**由模块 8 在 `app.py` 中 `include_router` 挂载 `routes_qa` router，本模块不直接改 `app.py`** |
| 错误码登记（模块 8 统一错误码表） | 模块 8 | `5004`（模型/生成失败）、`5005`（依赖服务不可用/超时）需在模块 8 统一错误码表登记；`4001`/`4002`/`4005` 归 4xxx 问答域 |
| `rag/api/routes_material.py`、`routes_unit.py`、`routes_meta.py` | 模块 1/2/3 | 资料、知识单元、元信息接口 |
| `rag/static/index.html` | 模块 3 | 06 首页；本模块不改，只接收其 `qa.html?q=...&ask=1` 跳转 |
| `rag/static/admin.html` | 模块 1/2 | 管理端 01～05 视图；本模块不改 |
| `3_概要设计/*.md`、`1_PRD/*.md`、`2_原型图/*` | 文档/原型 | 本模块不改；如需回写另开文档变更 |

## 7. 验收标准

### 7.1 页面验收（对照 2_原型图/用户端/07-智能问答页-结果页.pen 与 PRD 5.2.2/5.2.3/5.2.4）

- [ ] 07 智能问答页顶部导航展示产品名“旅游知识库”与说明“单轮问答 ｜ 无需登录 ｜ 回答仅依据已发布资料”；无登录入口、无导航菜单。
- [ ] 重新提问入口区含问题输入框（占位“继续提问：请输入新的问题……”）与**唯一一处** [重新提问] 按钮，并显示“每次提问独立处理，不读取上一轮上下文”。
- [ ] 输入问题后点击 [重新提问]（或回车）：清空上一次结果，显示新的用户问题气泡，发起 `POST /api/qa/ask`；答案区以 SSE `delta` 流式逐步展示。
- [ ] 回答正文中 `[n]` 引用编号行内显示，并与引用来源卡片的编号一一对应。
- [ ] 引用来源区按 `cid` 升序展示引用卡片：编号 `[n]`、资料名称、知识单元标题、原文定位信息、[查看原文] 按钮；展示提示“引用来源必须与实际用于回答的知识单元一致，不得标注未使用的资料”。
- [ ] 点击 [查看原文] 打开原文查看弹层：标题“原文查看 · [n] 知识单元标题”、资料名称、知识单元标题、原文片段框；点击 [关闭] 关闭弹层。
- [ ] `abstained=true` 时：**不展示引用来源区与原文弹层**，展示提示消息区（`qa.html` 页内 `renderAbstainMessage(done)` 以 `done` 事件对象为入参、内部读取 `done.message` 渲染；文案与判定规则按模块 5），提示消息说明缺少哪些信息或资料不一致；前端状态切换手工验收。
- [ ] 从首页跳转 `qa.html?q=<问题>&ask=1` 时自动填入问题并立即提问；直接访问 `qa.html` 不自动提问。
- [ ] 生成中 [重新提问] 置灰防重复提交；错误时显示明确中文错误提示，不展示引用来源区。
- [ ] 页面不提供：停止/重新生成按钮（T6，原型标注未画）、分类选择、点赞/点踩、复制引用、历史会话、登录入口。
- [ ] 页面为原生 HTML/CSS/JS，由 API 进程静态托管（无需构建）。

### 7.2 接口验收

- [ ] `POST /api/qa/ask` 请求体 `{"question":"..."}`：返回 `Content-Type: text/event-stream`，事件顺序为 `meta` → `delta`（1..n 次）→ `citation`（有引用时）→ `done`；错误时发送 `error` 事件后结束。
- [ ] `meta` 含 `trace_id`、`record_id`、`strategy`、`lanes`、`cached`；`delta` 含 `text`；`citation` 含 `citations[]`（`cid`/`origin`/`chunk_id`/`material_title`/`unit_title`/`text`）；`done` 含 `answer`（`text`/`citations`/`abstained`/`trace_id`）、`abstained`、`record_id`、`message`、`persisted`。
- [ ] `done.answer.citations` 为 `[[cid, origin], ...]` 形式，与 `citation` 事件、`ContextBlock.cid` 一致；正文 `[n]` 编号与 `cid` 一一对应。
- [ ] `citation` 事件为生成结束后一次性推送（`abstained=true` 时不推送 `citation` 事件，`done.answer.citations=[]`），随后发送 `done`；`done.persisted` 反映已完成的落库结果。
- [ ] `question` 缺失/空白/超 1000 字/JSON 非法 → HTTP 400，`code=4001`，明确中文 `message`，不建立 SSE 流；限流 → HTTP 429，`code=4002`。
- [ ] 模型/生成失败 → 已建立的 SSE 流收到 `error` 事件 `code=5004`；依赖不可用 → `code=5005`；内部异常 → `code=4005`；均带可读中文 `message`；`error` 事件不携带 4001/4002。
- [ ] 生成失败分支：写 QaRecord（`abstained=true`、`citations=[]`、`hit_material` 按默认口径）与 Trace（`error`），**不写 `MissedQuestion`**。
- [ ] 成功后落库顺序：先写 QaRecord/Trace，再发 `done`；`done.persisted=true`；MongoDB 写入失败时 `done.persisted=false` 且日志有错误记录。
- [ ] 每次成功请求均写入一条 `QaRecord`（含 `question`、`query`、`answer`、`hit_material`、`citation_count`、`trace_id`、`asked_at`）与一条 `Trace`（`trace_id`、`query`、`events`、`created_at`）；`Query.session_id` 为 UUID、`user_id="anonymous"`、`acl=["public"]`。
- [ ] 走完检索生成主流程的请求 `Trace.events` 依次包含 `rewrite`、`route`、`recall:dense`、`recall:sparse`、`fuse`、`rerank`、`context`、`generate` 8 步（每步含 `input`/`output`/`elapsed_ms`/`error`）；单路召回失败该步 `error` 非空、其余步骤继续；短路路径（`RoutePlan.strategy=abstain` / `direct`）按实际步骤记录（`rewrite`、`route`、`generate` 3 步）。

### 7.3 规则与边界验收

- [ ] 回答只依据已发布知识：召回过滤 `published=true`、`tenant="default"`、`acl` 含 `"public"`，且对应 `KnowledgeUnit.publish_status=已发布`；待发布/已下架单元内容不出现在回答与引用中。
- [ ] 引用来源只来自实际使用的 `ContextBlock`；未使用的资料不出现在引用卡片中；`[n]` 与引用卡片编号一一对应；不出现无编号引用的来源。
- [ ] `abstained=true` 时前端不展示引用来源区；服务端不推送 `citation` 事件、`done.answer.citations=[]`；提示消息区由 `qa.html` 内 `renderAbstainMessage(done)` 以 `done` 事件对象为入参、内部读取 `done.message` 渲染（规则归模块 5）。
- [ ] 答案质量（PRD 5.2.2/5.3.2，配合模块 7 端到端演示验收）：忠实于检索内容，不编造资料中不存在的事实/数字/政策/结论；多知识单元问题能整合成完整回答并区分主次；资料含时间/季节/人群等限制时回答明确说明适用条件与范围；表达符合旅游行业术语与格式、有条理。
- [ ] 单轮问答：每次请求生成新的 `trace_id`、`record_id`、`session_id`；不读取上一轮问答上下文；无会话历史。
- [ ] Rewriter、Reranker 默认 P0 关闭：`rewrite` 步骤输出原问题 `SubQuery(origin="original")`、`rerank` 步骤直通融合序并标记跳过；开启后流程与事件结构不变。
- [ ] 检索默认参数：`k_per_lane=20`、`top_n=5`、`token_budget=4000`、RRF k=60；拒答阈值默认 0.25（归模块 5 判定）。
- [ ] 不出现新增状态枚举（知识单元/资料/任务状态均无新增）；`RoutePlan.strategy` 仅 `direct`/`retrieve`/`clarify`/`abstain`。
- [ ] 问答记录只落库，管理端无问答记录页面；不提供点赞/点踩、复制引用、历史会话。

### 7.4 数据与边界验收

- [ ] `QaRecord` 字段与数据实体 5.6 一致（`record_id/question/query/answer/hit_material/citation_count/trace_id/asked_at/created_at`）；`Answer` 字段与 6.10 一致（`text/citations/abstained/trace_id`）。
- [ ] `Trace`/`TraceEvent` 字段与数据实体 6.11/6.12 一致；`SubQuery`/`RoutePlan`/`ScoredChunk`/`ContextBlock` 内嵌于 `TraceEvent.output`，不单独建表（D11）。
- [ ] `ContextBlock` 字段与 6.9 一致（`cid/text/origin/chunk_id`）；`origin` 为“资料名称 › 章节 › 页/行号”；`chunk_id` 可在 `KnowledgeUnit`/`Chunk` 回查。
- [ ] 引用卡片中的资料名称、知识单元标题、原文定位信息与 `ContextBlock` 及 `KnowledgeUnit`/`TravelMaterial`/`Section` 回查一致。
- [ ] 所有代码（含本模块新增的 `routes_qa.py`、前端 `qa.html` 的 JS）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、状态流转、关键参数中文注释）。

### 7.5 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 引用展示形式（PRD #14）确认后回写本 Spec 与原型。
- [ ] T2 检索参数与拒答阈值（PRD #13、D12、D8）经评测校准后回写。
- [ ] T3 大模型供应商/模型（C3）、T4 Milvus 稀疏/BM25（C4）确认后回写配置与模块 7/8 Spec。
- [ ] T5 时效口径（C8）、T11 保留期限（C9）确认后更新回答规则与数据生命周期。
- [ ] T6 停止/重新生成按钮（PRD 5.2.2）、T7 分类限定提问（PRD 5.3.1，默认不支持）、T8 P0/P1 开关、T13 缓存回放、T14 生成失败展示、T15 原文弹层范围、T16 `[n]` 渲染：评审确认后回写本节与相关模块 Spec。


---

## 附：用户端优化扩展（同页面多轮对话消息流 + 自然闲聊直答）

> 扩展日期：2026-12-24；不改变知识库问答的检索、引用来源与拒答口径；不改 `qa.html` 现有视觉风格大方向，只做功能必需的消息流交互。

### 一、请求协议扩展：可选 `history`

`POST /api/qa/ask` 请求体新增可选字段：

```json
{
  "question": "当前用户消息",
  "history": [
    {"role": "user", "content": "上一轮用户消息"},
    {"role": "assistant", "content": "上一轮助手回复"}
  ]
}
```

- 不传 `history` 时保持原单轮行为（`Query.history = []`），兼容旧前端与既有测试。
- 校验（`rag/contracts/history.py: normalize_history` + `routes_qa._parse_history`），**不因 history 报错**：
  - 只接受 `role` 为 `user` / `assistant`（大小写不敏感）；非法 role、非字符串 content、空内容、非 dict 项静默忽略；
  - 条数最多 12 条（超过只保留最近 12 条）；单条 `content` 最多 2000 字符（超过截断）；
  - content 中非法控制字符替换为空格；`history` 非列表时按空列表处理。
- 透传：`Query.history`（`rag/contracts/models.py` 新增可选字段，默认空列表）；当前用户消息仍放 `Query.text`；匿名问答不变。
- 落库：`QaRecord.query` 与 `TraceEvent.input.query` **不保存完整多轮 history**，只记 `history_count`（Trace 里）；`QaRecord` 仍只保存本次 `question`。

### 二、RoutePlan.strategy=direct 的自然闲聊直答

- 触发：路由（模块 7）判定为闲聊时 `strategy=direct`；知识库问答与超范围问题仍走 `retrieve`/`abstain`，不受影响。
- `LLMGenerator.answer_directly(q, history=None) -> Answer`：
  - 调用现有 `llm_gateway.chat` 生成自然回复（**不是固定话术、不是机械模板**），system 人设为 `resources/prompts/chat_direct.md`：旅游知识库的智能助手，可以自然、友好、简短地陪用户聊天；语气自然、不机械、不重复套话；不要编造知识库事实；用户想咨询旅游问题时自然引导提问；不输出引用编号；
  - messages 顺序：`system` → 规范化后的最近几轮 history（`user`/`assistant`）→ 当前用户消息；
  - 不检索知识库、不调用 embedding/rerank、不影响知识图谱支路；
  - 返回 `Answer(text=自然回复, citations=[], abstained=False, trace_id="")`；
  - **LLM 失败兜底**：调用异常或返回空文本时不抛 5004 卡死用户，返回简短友好兜底话术 `DIRECT_FALLBACK_TEXT`，并记录日志与 `last_direct_meta={fallback: True, error: 异常类型名}`；查询链在 Trace 的 `generate` 事件输出 `fallback=true` 并写 `error`。
  - 兼容旧签名：仍可只传 `q`（此时取 `q.history`）；编排层用 `_call_answer_directly` 兼容旧桩的 `answer_directly(q)`。
- 闲聊直答结果口径：`answer.citations=[]`、`abstained=False`、`citations_detail=[]`；不调用 `on_citation`；不写 `MissedQuestion`；前端只展示该条回复正文（不展示引用来源区、不展示提示消息区）；`hit_material=false`。

### 三、页面交互（`rag/static/qa.html`）

- 顶部说明：`可连续对话 ｜ 无需登录 ｜ 回答仅依据已发布资料`。
- 输入区：[发送]（唯一提交按钮）+ [清空对话]；提示“同一页面内可连续对话（最近 6 轮）；知识库问答仍独立检索并展示引用，闲聊不带引用；刷新页面或点击清空对话即清空”。
- 消息流：每次提交在 `#chat-stream` 末尾追加一条用户消息气泡 + 一条助手回复块（独立流式正文区、独立引用来源区、独立提示消息区）；不再清空上一轮。
- 每条助手回复独立处理 SSE（`meta`/`delta`/`citation`/`done`/`error`）：有引用的知识库回答展示该条引用来源与 [查看原文] 弹层；拒答调用页内 `renderAbstainMessage(done, turn)` 只展示该条提示消息区；闲聊直答只展示正文。点击某条回复正文 `[n]` 只滚动到该条回复的引用卡片。
- 内存 history：`chatHistory` 数组只存在页面内存（最近 6 轮，最多 12 条）；每次请求 `body = {question, history: snapshotHistory()}`；`done` 后追加本轮 user/assistant；`error` 的一轮不写入 history；刷新页面或点击 [清空对话] 后清空；**不写 `localStorage`/`sessionStorage`**，不做服务端会话表。
- 仍不提供停止/重新生成按钮（T6 不变）。
