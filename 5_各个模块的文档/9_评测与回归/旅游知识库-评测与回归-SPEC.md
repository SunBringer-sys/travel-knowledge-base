# 旅游知识库 · 评测与回归 SPEC

> 版本：v1.1（2026-12-21 评审修正）
> 所属模块：模块 9（评测与回归，P1，无页面）
> 依据：`1_PRD/旅游知识库PRD.md` 6.1/7.2/9.2 #12、`3_概要设计/数据实体设计.md` 5.6 QaRecord/5.7 MissedQuestion/6.11 TraceEvent/6.12 Trace、`3_概要设计/旅游知识库概要设计总纲.md` 3.4/8.3/8.5/9/10.1（D8/D12/D13）/10.2（C1/C7）、`5_各个模块的文档/0_模块Spec拆分清单.md`（模块 9）、模块 1～8 SPEC（`query_pipeline` 入口、Trace/QaRecord/MissedQuestion 字段、配置项、`Evaluator` Protocol、`eval/*` 归属）

## 0. 文档说明

### 0.1 模块目标（对应总纲 8.5、RAG 教材 5.1～5.3、9.8）

建设 `eval/` 目录与 `rag/components/evaluator.py`：评测集（JSONL，版本化）、评测脚本 `eval/run_eval.py`、回归报告 `eval/reports/`；实现**三层指标**——检索层（Recall@k、Precision@k、MRR/Hit@k）、生成层（忠实度、答案正确率/完整性、引用准确率、拒答正确率）、端到端（人工抽检通过率）；**拒答正确率单独统计**（不混入正确率）；坏例归因链（三问定位到层）；改动前后跑同一评测集输出对比报告（每次改动只动一个变量）；为拒答阈值（默认 0.25）与 `abstain.score_source` 校准提供数字依据。

**阶段说明（P1 可延后）**：本模块属 P1（总纲 9 落地路线图、8.5 标注 P1）；若本期试手不进入执行，只落目录、评测集字段与指标约定（即本 Spec + 占位目录/模板），不要求跑通全量评测。

### 0.2 前置约定（硬规则，来自 PRD 9.1 / 总纲 / CLAUDE.md / RAG 教材 5.1 三条硬规矩 / 模块 1～8 SPEC）

- **三条硬规矩（RAG 教材 5.1）**：
  1. **拒答正确率必须单独统计**，不混入答案正确率；
  2. **检索指标用金标准块评估**（`gold_chunk_ids`），不用最终答案倒推；
  3. **每次改动只动一个变量**，改动前后跑同一评测集输出对比报告。
- **先有评测数字，再进下一阶段**（RAG 教材 9.8；总纲 8.5、9 铁律）。
- **不改业务链**：`query_pipeline.py`、各组件（`evaluator.py` 除外）、`infra/*`、`contracts/*`、`routes_*`、`import_pipeline.py` 只引用不改；不写业务链代码（只写评测脚本 `run_eval.py` 与 `evaluator.py`）。
- **不新增页面 / HTTP 接口 / 状态枚举 / 错误码**；不引入 LangChain / LangGraph / LlamaIndex 或新框架（纯 Python 脚本 + 复用已有 `query_pipeline`）。
- **不自动修改配置**：评测脚本只输出报告，不自动改 `abstain.threshold`/`abstain.score_source` 等配置（人工据报告改配置并回写 Spec，T9）。
- **评测不污染生产库**：默认 `--persist=false`（评测不写正式 `QaRecord`/`Trace`，T7）。
- 项目根目录下已有 `rag/`、`resources/`、`data/`、`config/`、`tests/` 等目录；`eval/` 与 `rag/` 同级（总纲 3.4 目录结构）。
- 评测集版本化只增不改；样例依赖真实资料（C7）与模型供应商（C3）。
- 配置项与 `Evaluator` Protocol 签名以模块 8 SPEC 与本 Spec 为准（eval 相关配置项待模块 8 配置表登记，T10）。

### 0.3 适用范围

- 目录与文件：`eval/dataset/`（评测集 JSONL，版本化）、`eval/run_eval.py`、`eval/reports/`（报告 `.md` + `.json`）、`eval/README.md`（可选）。
- 组件：`rag/components/evaluator.py`（实现 `contracts/protocols.py` 已定义的 `Evaluator` Protocol：`evaluate(...) -> dict`）。
- 数据：只读引用 `Trace`（含 `TraceEvent.output` 的 SubQuery/RoutePlan/ScoredChunk/ContextBlock）、`QaRecord`、`MissedQuestion`；读取配置快照；默认 `--persist=false` 时经依赖注入的内存捕获器收集本次 `Trace`/`QaRecord`/`MissedQuestion`，不写 MongoDB/SQLite。
- 非页面：无页面、无 HTTP 接口。

### 0.4 相关文档

| 文档 | 路径 |
| ---- | ---- |
| PRD | `1_PRD/旅游知识库PRD.md`（6.1、7.2、9.2 #12） |
| 数据实体设计 | `3_概要设计/数据实体设计.md`（5.6、5.7、6.11、6.12） |
| 概要设计总纲 | `3_概要设计/旅游知识库概要设计总纲.md`（3.4、8.3、8.5、9、10.1、10.2） |
| 拆分清单 | `5_各个模块的文档/0_模块Spec拆分清单.md`（模块 9） |
| 模块 7 Spec | `5_各个模块的文档/7_在线查询链/…-SPEC.md` v1.1（`query_pipeline.ask` 入口、Trace 8 步/短路口径、`QueryResult`） |
| 模块 8 Spec | `5_各个模块的文档/8_契约与基础设施/…-SPEC.md` v1.1（`Evaluator` Protocol、配置项总表、`config.py`、`doc_store`、`biz_repo`） |
| 模块 4/5 Spec | `4_…-SPEC.md` v1.3、`5_…-SPEC.md` v1.1（`Answer`、`ContextBlock`、拒答口径、`MissedQuestion`） |

### 0.5 待确认项（标“待确认”，给出默认值，不写死）

| 编号 | 待确认事项 | 本 SPEC 默认取值 | 出处 |
| ---- | ---------- | ---------------- | ---- |
| T1 | 评测集规模与样例来源（总纲 C7；PRD 9.2 #2） | 默认 P1 初版 100 题级（RAG 教材 100~300 起步），五类（交通/景点/线路/美食/酒店）均覆盖、无答案类 ≥10%；金标准块需人工确认标注；资料样例待 C7 提供后建库 | 总纲 8.5、C7；PRD 9.2 #2 |
| T2 | 本期（试手）是否进入 P1 执行 | 默认：本 Spec 先落地，评测脚本与评测集执行可延后（P1）；不进入执行时只保留目录、评测集字段与指标约定（占位样例/空模板） | 总纲 8.5、9；拆分清单模块 9 |
| T3 | 指标 k 口径 | 默认 `k_list = [5, 20]`：Recall@5、Recall@20、Precision@5、MRR、Hit@5（另有 Hit@20 可选）；与 `retrieval.top_n=5`、`retrieval.k_per_lane=20` 对应；可配置 `eval.top_k_list` | 总纲 8.5、D12；RAG 教材 5.1 |
| T4 | LLM-as-judge 模型与判分一致性抽检（总纲 C3） | 默认用配置的大模型（`llm`）作为判分模型（`eval.judge_model` 可单独配置，默认同 `llm.model`）；主观题（忠实度、正确率、完整性、引用准确率）先由 LLM 判分 + 人工抽检 10%~20% 校验判分一致性（一致性阈值与抽样比例待确认） | 总纲 C3；RAG 教材 5.2 |
| T5 | 端到端人工抽检样本量与通过标准 | 默认每次评测抽检 20 题（或全量 20%，取小），通过标准：答案可用、引用正确、拒答得当（主观评分 ≥ 通过线，具体量表待确认） | 总纲 8.5；RAG 教材 5.1 |
| T6 | 评测耗时与并发（C1/C2） | 默认顺序执行（`eval.concurrency=1`），不并发调用模型；单题端到端依赖 D13（P95 ≤ 8 秒）与模型额度；全量 100 题预计数十分钟级，待 C1/C3 确认后可调并发 | 总纲 C1/C2/D13 |
| T7 | 评测是否落库（写正式 QaRecord/Trace） | 默认 `--persist=false`：`run_eval.py` 通过依赖注入替换模块 8 `infra/doc_store.py`、`biz_repo.py`（内存版捕获器/假实现）来收集本次 `Trace`/`QaRecord`/`MissedQuestion`（不写 MongoDB/SQLite）；`--persist=true` 时用真实 `doc_store`/`biz_repo`（同时落库并收集，用于留档）；需模块 8 `infra` 支持可注入假实现（待确认） | 总纲 8.5；未拍板，默认值 |
| T8 | 报告文件命名与格式 | 默认 `eval/reports/eval_YYYYMMDD_HHMMSS.md` + 同名 `.json`；`--baseline` 指定上一份 `.json` 做对比 | 总纲 8.5；未拍板，默认值 |
| T9 | 拒答阈值 / `abstain.score_source` 校准流程 | 默认：评测脚本不自动改配置；人工据报告中的拒答正确率、误拒/漏拒分布调整 `abstain.threshold`/`abstain.score_source`，并回写模块 5/7/8 Spec | 总纲 D8/D12、8.5；PRD 9.2 #12 |
| T10 | eval 相关配置项登记 | 默认新增 `eval.judge_model`、`eval.top_k_list`、`eval.judge_temperature`（默认 0）、`eval.concurrency`（默认 1）、`eval.sample_ratio`（默认 1.0，全量）；待模块 8 配置表登记 | 模块 8 §4.4；本 Spec |
| T11 | 评测集是否入提交目录 | 默认评测集模板/占位样例入提交目录（随 `eval/`）；若使用真实资料样例生成，按 C7/C12 确认后决定是否入提交 | 总纲 C7、C12；PRD 9.4 |

---

## 1. 模块目标

1. 建立 `eval/` 目录：`eval/dataset/`（版本化 JSONL 评测集）、`eval/run_eval.py`（评测脚本）、`eval/reports/`（回归报告，`.md` + `.json`）、`eval/README.md`（运行方法说明，可选）。
2. 实现 `rag/components/evaluator.py`（`Evaluator` Protocol：`evaluate(...) -> dict`）：给定评测集条目与查询链输出（Trace/QaRecord/MissedQuestion），计算检索层、生成层、端到端三层指标并返回指标 dict + 坏例列表。
3. 实现 `run_eval.py`：读评测集 → 调用 `query_pipeline` 跑每题（真实或假 infra 可配置）→ 收集 Trace/QaRecord/MissedQuestion → 调 `evaluator` 计算三层指标 → 生成报告（含配置快照、基线对比 Δ、拒答正确率单独一行、坏例清单、结论与下一步）。
4. 建立坏例归因链（三问定位到层：检索 / 重排 / 生成 / 阈值），每条坏例标「归因层 + 具体原因」写入报告。
5. 为拒答阈值（默认 0.25）与 `abstain.score_source` 校准提供数字依据（只出报告，不自动改配置）。
6. 在 `tests/test_evaluator.py` 落 evaluator 单测（喂假数据/假 Trace）。

**非目标**：页面与 HTTP 接口；修改业务链（`query_pipeline`/组件/`infra`/`contracts`）；自动修改配置；评测集标注工具/界面；模型微调（PRD 9.1 不做）；运营统计看板；线上监控（P3）。

## 2. 页面范围

**无页面**。本模块不新增页面、不新增静态文件、不改 `rag/static/*`；仅命令行脚本 `eval/run_eval.py` 与报告文件（Markdown/JSON）。报告可被人工阅读或后续看板使用（看板不属本模块）。

## 3. 数据实体 / 契约对象

> 只读引用数据实体与契约对象定义，不修改。字段名直接用数据实体中的英文名。

### 3.1 评测集 JSONL 字段（`eval/dataset/travel_eval_v1.jsonl`，每行一条 JSON）

| 字段 | 类型 | 必填 | 说明 |
| ---- | ---- | ---- | ---- |
| `id` | string | 是 | 题号，如 `q001`（评测集内唯一，版本内稳定） |
| `question` | string | 是 | 用户问题（中文，单轮） |
| `reference_answer` | string | 否 | 参考答案（无答案/越界类可空或写期望的拒答说明要点） |
| `gold_chunk_ids` | array<string> | 是 | 金标准块 `chunk_id` 列表；可空数组 `[]` = 应拒答/无答案类；**需人工确认**（C7） |
| `expected_abstain` | bool | 是 | 是否期望拒答（无答案/越界类为 `true`） |
| `category` | string | 是 | `transport` / `attraction` / `route` / `food` / `hotel` / `no_answer` / `out_of_scope` |
| `question_type` | string | 是 | 题型：`simple`（简单）/ `complex`（复杂）/ `multi_hop`（多跳）/ `no_answer`（无答案）/ `out_of_scope`（越界） |
| `version` | string | 是 | 评测集版本（如 `v1`），与文件名一致；版本化只增不改 |
| `notes` | string | 否 | 备注（出处、限制条件、标注人/日期、注意事项等） |

- **样例（占位，待 C7 资料样例确认后替换为真实标注）**：

```json
{"id":"q001","question":"浦东机场到市区有哪些交通方式？","reference_answer":"可乘坐地铁 2 号线或机场大巴……","gold_chunk_ids":["chk_9f2a7c1e4b"],"expected_abstain":false,"category":"transport","question_type":"simple","version":"v1","notes":"交通类；金标准块待人工确认"}
{"id":"q042","question":"西湖的开放时间和游玩看点是什么？","reference_answer":"……","gold_chunk_ids":[],"expected_abstain":true,"category":"no_answer","question_type":"no_answer","version":"v1","notes":"当前未发布对应资料，应拒答"}
{"id":"q050","question":"明天上海到北京的机票价格是多少？","reference_answer":"知识库不包含实时票价类信息。","gold_chunk_ids":[],"expected_abstain":true,"category":"out_of_scope","question_type":"out_of_scope","version":"v1","notes":"超出知识库范围"}
```

- **分布要求（P1 初版，T1）**：100 题级；五类（交通/景点/线路/美食/酒店）均覆盖（建议每类 ≥15 题）；无答案 + 越界（应拒答）合计 ≥10%（≥10 题）；题型覆盖简单/复杂/多跳/无答案/越界。
- **版本化**：`travel_eval_v1.jsonl`、`travel_eval_v2.jsonl`…；只增不改（新增题目或修订以新版本文件发布，并在 `README.md`/报告记录版本号）。

### 3.2 只读引用的运行结果对象

- **Trace**（6.12）：`trace_id`、`query`、`events`（TraceEvent 数组）、`created_at`；`TraceEvent.output` 内嵌 `SubQuery`/`RoutePlan`/`ScoredChunk`（`recall:dense`/`recall:sparse`/`fuse`/`rerank` 步骤）/`ContextBlock`（`context` 步骤）。
- **QaRecord**（5.6）：`record_id`、`question`、`query`、`answer`（`text`/`citations`/`abstained`/`trace_id`）、`hit_material`、`citation_count`、`trace_id`、`asked_at`、`created_at`。
- **MissedQuestion**（5.7）：`missed_id`、`qa_record_id`、`question`、`reason_type`、`missing_info`、`category_code`、`asked_at`、`created_at`。
- **_ScoredChunk / ContextBlock / Answer_**：用于检索层与引用准确率计算；不写库。

### 3.3 评测结果对象（`Evaluator` 输入/输出，本模块定义）

- **输入（单题）**：评测条目（§3.1）+ 本次运行结果 `{answer: Answer, trace: Trace, qa_record: QaRecord|null, missed_question: MissedQuestion|null}`。
- **输出（`evaluate(...) -> dict`）**：

```json
{
  "retrieval": {"recall_at_5": 0.8, "recall_at_20": 0.95, "precision_at_5": 0.6, "mrr": 0.75, "hit_at_5": 0.9},
  "generation": {"faithfulness": 0.92, "answer_correctness": 0.85, "answer_completeness": 0.8, "citation_accuracy": 0.9, "abstain_accuracy": 0.88},
  "abstain_detail": {"should_abstain_total": 20, "actually_abstained": 17, "false_reject": 1, "missed_reject": 2, "abstain_accuracy": 0.88, "false_reject_rate": 0.05, "missed_reject_rate": 0.10},
  "bad_cases": [{"id": "q012", "question": "...", "layer": "retrieval|rerank|generation|threshold", "reason": "..."}],
  "counts": {"total": 100, "evaluated": 98, "failed": 2}
}
```

> 注：`evaluate(...)` 的 `dict` 形状与字段名以本 Spec 为准（模块 8 `Evaluator` Protocol 只约束 `evaluate(...) -> dict`）；聚合口径见 §5.1。

## 4. 接口约定

> 本模块**无 HTTP 接口、无 SSE**。对外协作面：`eval/run_eval.py` 命令行参数；`evaluator.py` 的 `Evaluator` Protocol 方法；报告文件格式；`eval/dataset/` JSONL 格式（§3.1）。

### 4.1 `rag/components/evaluator.py`（`Evaluator` Protocol 实现）

- **协议**（模块 8 `contracts/protocols.py`）：`Evaluator.evaluate(...) -> dict`（P1，模块 9 定接口细节）。
- **方法（本 Spec 定）**：

```python
class Evaluator:
    def evaluate(self, items: list[EvalItem], results: list[QueryResultSnapshot]) -> dict:
        """对一批评测条目及其运行结果计算三层指标与坏例列表，返回 §3.3 形状的 dict。"""
```

- **入参**：
  - `items`：评测条目列表（字段见 §3.1；实现可用 dataclass/dict，内部转换）。
  - `results`：每题运行结果快照列表，每项含 `answer`（Answer）、`trace`（Trace）、`qa_record`（QaRecord 或 `None`）、`missed_question`（MissedQuestion 或 `None`）、`failed`（bool，运行失败标记）。
- **出参**：§3.3 的 `dict`（三层指标、`abstain_detail`、`bad_cases`、`counts`）。
- **约束**：只读数据、不写库、不改业务链、不调 `query_pipeline`（由 `run_eval.py` 调用）；LLM-as-judge 判分可注入（假实现可替换，便于单测）；判分模型经 `llm_gateway` 调用（不直连 SDK）；函数带中文 docstring。
- **判分方法**：忠实度/正确率/完整性/引用准确率默认由 LLM-as-judge 评分；评测专用判分提示词与评分量表放 `eval/prompts/`（或 `eval/` 内），不改 `resources/prompts/*`（模块 7 owner）（T4）；可配置规则判分作为兜底/单测（如引用编号检查、拒答判定可直接规则计算）。

### 4.2 `eval/run_eval.py` 命令行参数

| 参数 | 类型 | 默认 | 说明 |
| ---- | ---- | ---- | ---- |
| `--dataset` | string | `eval/dataset/travel_eval_v1.jsonl` | 评测集 JSONL 路径 |
| `--limit` | int | 不限制 | 只跑前 N 题（调试用） |
| `--out` | string | `eval/reports/eval_YYYYMMDD_HHMMSS.md` | 报告输出路径（同目录生成同名 `.json`） |
| `--baseline` | string | 无 | 上一份报告 `.json` 路径；给出则输出指标对比 Δ |
| `--persist` | bool | `false` | 是否写入正式 `QaRecord`/`Trace`：`false`（默认）时通过依赖注入用内存版 `doc_store`/`biz_repo` 捕获器收集 `Trace`/`QaRecord`/`MissedQuestion`（不写 MongoDB/SQLite）；`true` 时使用真实 `doc_store`/`biz_repo`（落库并收集，用于留档）；T7 |
| `--config` | string | 默认配置 | 配置文件路径（可选；配置快照写入报告） |
| `--mock` | bool | `false` | 使用假 infra/假 `query_pipeline` 跑通脚本（不调真实模型/向量库，用于自测；待确认） |
| `--concurrency` | int | `eval.concurrency`（默认 1） | 并发评测题数（默认顺序执行；T6） |

- **运行流程**：
  1. 读取配置（`infra/config.py`）与评测集（§3.1 校验字段）；记录配置快照到报告。
  2. 逐题调用模块 7 `query_pipeline.ask(...)`（通过依赖注入替换模块 8 `infra/doc_store.py`、`biz_repo.py`：`--persist=false` 用内存版捕获器/假实现，不写 MongoDB/SQLite；`--persist=true` 用真实 `doc_store`/`biz_repo`，落库并收集）；运行失败的题目标记 `failed=true`，**不中断全量**。
  3. 收集每题 `Trace`/`QaRecord`/`MissedQuestion`（来自捕获器/真实仓储调用的返回对象）。
  4. 调 `Evaluator.evaluate(items, results)` 计算三层指标与坏例。
  5. 写报告 `.md` + `.json`（§4.3）；如给 `--baseline` 则加载基线并输出 Δ。
  6. 打印摘要（各指标值 + 报告路径）；退出码 0（运行完成，含部分题目失败）或非 0（评测集/配置/脚本级错误）。
- **依赖**：复用模块 7 `query_pipeline`、模块 8 `infra/*` 与 `contracts/*`；不修改它们。

### 4.3 报告文件格式（`eval/reports/`）

- **文件命名（T8）**：`eval_YYYYMMDD_HHMMSS.md` + 同名 `eval_YYYYMMDD_HHMMSS.json`（`--out` 可改）。
- **内容结构（Markdown）**：

```markdown
# 旅游知识库评测报告
- 运行时间：2026-12-21 15:00:00 +08:00
- 数据集：travel_eval_v1.jsonl（版本 v1，共 100 题，已评测 98 题，失败 2 题）
- 评测模式：--persist=false；--mock=false
## 配置快照
| 配置项 | 值 |
| abstain.threshold | 0.25 |
| abstain.score_source | dense_max |
| retrieval.k_per_lane / top_n / token_budget / rrf_k | 20 / 5 / 4000 / 60 |
| rewrite.enabled / rerank.enabled | false / false |
| embedding.model_name / model_version | BAAI/bge-m3 / 1.0 |
| llm.provider / llm.model | ... / ... |
## 三层指标
### 检索层（用金标准块评估，k=5/20）
| 指标 | 本次 | 基线 | Δ |
| Recall@5 | 0.80 | 0.72 | +0.08 |
| Recall@20 | 0.95 | — | — |
| Precision@5 | 0.60 | — | — |
| MRR | 0.75 | — | — |
| Hit@5 | 0.90 | — | — |
### 生成层
| 指标 | 本次 | 基线 | Δ |
| 忠实度（faithfulness） | 0.92 | — | — |
| 答案正确率（answer_correctness） | 0.85 | — | — |
| 答案完整性（answer_completeness） | 0.80 | — | — |
| 引用准确率（citation_accuracy） | 0.90 | — | — |
### 拒答正确率（单独统计）
| 指标 | 本次 | 基线 | Δ |
| 拒答正确率（abstain_accuracy） | 0.88 | — | — |
| 该拒未拒（missed_reject） | 2 | — | — |
| 不该拒却拒（false_reject） | 1 | — | — |
### 端到端
| 人工抽检通过率 | 0.85（抽检 20 题） | — | — |
## 坏例清单
| 题号 | 问题 | 归因层 | 具体原因 |
| q012 | ... | retrieval | top-k 无金标准块；分块过粗 |
...
## 结论与下一步
- ...
```

- **JSON 报告**：与 `.md` 同内容的结构化数据（运行元信息、配置快照、指标 dict、基线 Δ、`bad_cases`、`counts`、结论）；用于 `--baseline` 读取与程序化对比。

## 5. 业务规则

### 5.1 三层指标口径（总纲 8.5、RAG 教材 5.1）

**检索层（用金标准块评估，`gold_chunk_ids`；数据来自 Trace 的 `recall:dense`/`recall:sparse`/`fuse`/`rerank`/`context` 步骤 output）**：

| 指标 | 口径 | 对应环节 |
| ---- | ---- | -------- |
| Recall@k | 金标准块中被捞进前 k 的比例（`|top_k ∩ gold| / |gold|`，按题平均；`gold` 为空（应拒答题）不计入检索层分母） | 分块 / 嵌入 / 改写 / 召回 |
| Precision@k | 前 k 个结果中属于金标准块的比例（`|top_k ∩ gold| / k`，按题平均） | 召回 / 融合 / 重排 |
| MRR | 第一个金标准块排名倒数的平均（`1/rank_first`；未命中为 0） | 召回 + 融合 + 重排 |
| Hit@k | 至少命中一个金标准块的问题占比 | 召回 / 重排 |

- **默认 k 口径（T3）**：`k_list=[5, 20]`，报告 Recall@5、Recall@20、Precision@5、MRR、Hit@5（可加 Hit@20）；5 对应 `retrieval.top_n`，20 对应 `retrieval.k_per_lane`。
- 取哪一步的 top-k：默认取最终进入生成的 `context` 步骤 `ContextBlock.chunk_id`（k=top_n）与融合/重排后的排序（k=20 取召回/融合并集或 `fuse` 输出前 20）；两种口径均在报告中注明（默认以 `context` 为 Recall@5/Hit@5 口径，`fuse`/`rerank` 前 20 为 Recall@20 口径，待确认）。
- **不用最终答案倒推检索指标**（硬规矩 2）：即使答案答对，金标准块未进 top-k 仍记检索失败。

**生成层**：

| 指标 | 口径 | 计算方式 | 对应环节 |
| ---- | ---- | -------- | -------- |
| 忠实度（faithfulness） | 答案每句/每个结论是否有证据支撑（不编造资料中不存在的事实/数字/政策/结论） | LLM-as-judge 逐句判 + 人工抽检（T4） | 提示模板 / 模型 / 上下文构建 |
| 答案正确率（answer_correctness） | 与 `reference_answer` 比对，答案是否正确覆盖关键结论 | LLM-as-judge + 人工抽检 | 提示模板 / 模型 / 检索质量 |
| 答案完整性（answer_completeness） | 与 `reference_answer` 比对，关键要点是否完整（多知识单元整合、适用条件/范围是否说明） | LLM-as-judge + 人工抽检 | 提示模板 / 模型 / 上下文构建 |
| 引用准确率（citation_accuracy） | 正文 `[n]` 与 `citations`/`ContextBlock` 是否指向正确内容、编号是否一致、是否引用未使用资料 | 规则校验（编号一致性、越界、未使用引用）+ LLM/人工抽检 | 引用实现 / 生成 |
| 拒答正确率（abstain_accuracy） | **单独统计**：该拒就拒、不该拒就不拒（与 `expected_abstain` 比对） | 规则计算 | 阈值设置 / 拒答规则 / 检索质量 |

- **拒答正确率单独统计（硬规矩 1）**：不混入答案正确率；报告单列一行；明细含 `should_abstain_total`、`actually_abstained`、`false_reject`（不该拒却拒）、`missed_reject`（该拒未拒）、`abstain_accuracy`、`false_reject_rate`、`missed_reject_rate`。应拒答题（`expected_abstain=true`）不计入答案正确率/忠实度的分母。
- 每题先按 `expected_abstain` 分类：应拒答题看拒答是否正确；应答题看检索/生成指标。

**端到端**：

| 指标 | 口径 |
| ---- | ---- |
| 人工抽检通过率 | 抽检样本中人工判定“答案可用、引用正确、拒答得当”的占比（样本量与通过标准见 T5；默认抽检 20 题或 20%） |

**每个指标注明负责环节**（报告中给出或在 README 中说明）：
- 分块 / 嵌入 / 改写 → 检索层 Recall/Precision；
- 融合 / 重排 → MRR / Hit@k / Precision@k；
- 提示模板 / 模型 → 忠实度 / 正确率；
- 上下文构建 → 完整性 / 忠实度（噪声与预算）；
- 引用实现 → 引用准确率；
- 阈值设置（`abstain.threshold` / `abstain.score_source`）→ 拒答正确率。

### 5.2 评测集规则

1. **字段**按 §3.1；每行一条 JSON（JSONL），UTF-8；`id` 唯一；`category` 与 `question_type` 仅取规定值（不新增取值）。
2. **规模与分布**（T1）：P1 初版 100 题级（RAG 教材 100~300 起步）；五类资料均覆盖；无答案 + 越界（应拒答题）合计 ≥10%；题型覆盖简单/复杂/多跳/无答案/越界。
3. **金标准人工确认**：`gold_chunk_ids` 必须与当前已发布 `KnowledgeUnit`/`Chunk` 对应并人工确认（依赖 C7 资料样例与已发布知识；未发布/待确认的占位题在 `notes` 标注）；`gold_chunk_ids=[]` 且 `expected_abstain=false` 仅用于“待补充资料”占位（评测时计为无效/跳过，待确认）。
4. **版本化只增不改**：新版本文件 `travel_eval_v2.jsonl`…；旧版本保留；报告记录数据集版本；对比须用同一版本评测集（硬规矩 3“每次改动只动一个变量”）。
5. **样例来源**（C7）：真实资料样例由项目组提供后标注；在 C7 前可先用占位样例（`notes` 标注“占位”）。
6. **入提交目录**（T11）：默认评测集模板/占位样例随 `eval/` 入提交目录；真实资料样例按 C7/C12 确认后决定。

### 5.3 坏例归因链（RAG 教材 5.3、总纲 8.3）

对每个失败/低分题（检索未命中、答案错误、引用错误、拒答判断错误等）按链定位三问：

```text
① top-k 里有没有金标准块？
   ├─ 没有 → 归因层 = 检索问题（retrieval）：回查分块（Chunker）、嵌入（Embedder/模型）、改写（Rewriter）、召回（Retriever 过滤/参数）
   └─ 有但排名低 → 归因层 = 重排问题（rerank）：看 MRR/排名，检查重排（Reranker）/融合（RRF）
② 金标准块进了上下文还答错？
   └─ 是 → 归因层 = 生成问题（generation）：看忠实度/提示模板/上下文噪声/答案完整性
③ 该拒未拒或不该拒却拒？
   └─ 是 → 归因层 = 阈值问题（threshold）：看拒答正确率、`abstain.threshold`/`abstain.score_source`、最高分分布
```

- 每条坏例在报告中记录：`id`、`question`、`expected_abstain`、实际 `abstained`、归因层（`retrieval`/`rerank`/`generation`/`threshold`）、具体原因（如“top-k 无金标准块；分块过粗”“金标准块排名第 8；重排未启用”“证据含金标准块但答案引入资料外数字”“最高分 0.28 > 阈值 0.25，该拒未拒”）、建议（可选）。
- 归因结论写入报告（`bad_cases` 列表 + `.md` 表格）；不落业务库、不改配置（T9）。
- 归因层取值仅 `retrieval` / `rerank` / `generation` / `threshold`（不新增其他枚举，报告内不引入状态枚举）。

### 5.4 报告与基线对比

1. 每次运行生成 `.md` + `.json`；报告含：运行时间、数据集版本与题数、评测模式（`--persist`、`--mock`）、配置快照（`abstain.threshold`、`abstain.score_source`、`retrieval.k_per_lane`/`top_n`/`token_budget`/`rrf_k`、`rewrite.enabled`、`rerank.enabled`、embedding/llm 模型名与版本、`eval.*`）、三层指标表、拒答正确率单独一行、坏例清单、结论与下一步。
2. `--baseline` 指定上一份 `.json`：逐指标输出 Δ（本次 − 基线）；提示“只动一个变量”的对比约束（两次运行配置差异在报告中用配置快照对比标出，若差异 >1 项给出提醒）。
3. **单变量对比**（硬规矩 3）：改动前后跑同一评测集、同一数据集版本；报告中标注改动项（人工填写或对比配置快照）。
4. **失败题目处理**：单题运行失败（模型/判分超时、异常）→ 标记 `failed`，计入 `counts.failed`，不中断全量；指标分母为 `evaluated` 题数（失败题不计入指标，但报告列出失败题号）。
5. **阈值校准关系**（PRD 9.2 #12、总纲 D8/D12、T9）：报告提供拒答正确率、误拒/漏拒分布、最高分分布（可选）供人工校准 `abstain.threshold`（默认 0.25）与 `abstain.score_source`（`dense_max`/`rerank`）；**脚本不自动改配置**；校准后回写模块 5/7/8 Spec 与配置默认值。

### 5.5 执行与性能

- 默认顺序执行（`eval.concurrency=1`，T6）；全量耗时受 C1（VM 规格）/C3（模型额度）影响；单题端到端预算按 D13（P95 ≤ 8 秒）。
- `--mock` 模式使用假 infra/假 `query_pipeline` 跑通脚本与报告生成（不调真实模型，不读真实 Milvus/MongoDB），用于开发自测与 CI（脚本级，待确认）。
- 评测运行日志按总纲 7.6 记摘要（`run_eval.py` 可复用 `logging.py`，不打印密钥/完整提示词）。
- **评测结果获取与 `--persist` 机制（依赖注入替换）**：`query_pipeline.ask(...)` 返回 `QueryResult`（不含 `trace`/`qa_record`/`missed_question` 对象）且默认先落库再返回；因此 `run_eval.py` 通过**依赖注入替换模块 8 `infra/doc_store.py`、`biz_repo.py`（内存版捕获器/假实现）**来收集本次 `Trace`/`QaRecord`/`MissedQuestion`：`--persist=false`（默认）用内存捕获器（不写 MongoDB/SQLite，仍可计算指标与写报告）；`--persist=true` 用真实 `doc_store`/`biz_repo`（落库留档并收集）。**依赖模块 8 `infra` 支持可注入假实现**（待确认，见 T7；如模块 8 未提供注入点，需在模块 8 评审时补充，本模块不改 `infra/*` 实现）。

### 5.6 边界与范围

- 不新增页面、HTTP 接口、SSE、状态枚举、错误码；不引入 LangChain/LangGraph/LlamaIndex 或新框架。
- 不改业务链：`query_pipeline.py`、组件（`evaluator.py` 除外）、`infra/*`、`contracts/*`、`routes_*`、`import_pipeline.py`、`rag/static/*`、`resources/prompts/*`（评测专用判分提示词与评分量表放 `eval/prompts/`（或 `eval/` 内），不改业务模板）。
- 不写业务库（`--persist=false` 默认）；不修改数据实体定义；P1 可延后（本期不进入执行则只保留目录、评测集字段与指标约定）。
- 评测集样例依赖 C7（资料样例）与 C3（判分模型）；生成或发布窗口。
- 不自动校准阈值/配置；不评估模型微调（不做）。

## 6. 文件规划

### 6.1 本 Spec 负责新建/修改（唯一 owner）

| 端 | 路径 | 说明 |
| -- | ---- | ---- |
| 评测集 | `eval/dataset/`（`travel_eval_v1.jsonl` 占位样例/空模板） | 评测集 JSONL（§3.1 字段），版本化只增不改；初版 100 题级（占位样例 + 字段模板，待 C7 资料样例后补齐并人工确认金标准块） |
| 脚本 | `eval/run_eval.py` | 评测脚本：读评测集 → 调 `query_pipeline`（依赖注入替换 `doc_store`/`biz_repo` 为内存捕获器或真实实现）→ 收集 Trace/QaRecord/MissedQuestion → 调 `evaluator` → 写 `.md`+`.json` 报告 → 打印摘要；参数 `--dataset`、`--limit`、`--out`、`--baseline`、`--persist`、`--config`、`--mock`、`--concurrency` |
| 提示词 | `eval/prompts/`（或 `eval/` 内） | 评测专用判分提示词与评分量表（LLM-as-judge；不改 `resources/prompts/*`） |
| 报告 | `eval/reports/` | 目录与报告模板说明（`eval_YYYYMMDD_HHMMSS.md`/`.json`；报告结构见 §4.3） |
| 说明 | `eval/README.md`（可选） | 评测集字段说明、运行方法、指标口径与归因链说明 |
| 组件 | `rag/components/evaluator.py` | `Evaluator` Protocol 实现：`evaluate(items, results) -> dict`（三层指标、`abstain_detail`、`bad_cases`、`counts`）；判分可注入（假实现可替换）；只读、不写库、不改业务链；中文 docstring/注释 |
| 测试 | `tests/test_evaluator.py` | evaluator 单测（喂假数据/假 Trace/假判分）：检索层 Recall@5/20、Precision@5、MRR、Hit@5 计算（含空 gold 题不计入）；生成层指标（假判分返回值）；拒答正确率单独统计（该拒就拒/该拒未拒/不该拒却拒/误拒率/漏拒率）；坏例归因三问（retrieval/rerank/generation/threshold 各构造例）；失败题计入 counts 不中断；`evaluate` 出参字段齐全 |
| 文档 | `5_各个模块的文档/9_评测与回归/旅游知识库-评测与回归-SPEC.md` | 本 Spec |

### 6.2 只引用不改

| 路径 | 归属 | 说明 |
| ---- | ---- | ---- |
| `rag/orchestration/query_pipeline.py`、`tracer.py` | 模块 7 | 评测调 `query_pipeline.ask(...)` 获取运行结果与 Trace；不改编排 |
| `rag/components/{rewriter,router,retriever,fuser,reranker,context_builder,generator}.py` | 模块 7 | 业务组件；评测只通过 `query_pipeline` 使用，不直接改 |
| `rag/infra/doc_store.py`、`biz_repo.py`、`config.py`、`llm_gateway.py`、`embedding_gateway.py`、`vector_store.py`、`cache.py`、`logging.py` | 模块 8 | 读取配置快照、写报告时复用日志；判分模型经 `llm_gateway`；不改 |
| `rag/contracts/models.py`、`rag/contracts/protocols.py` | 模块 8 | 契约对象（Answer/Trace/TraceEvent/ContextBlock/ScoredChunk 等）与 `Evaluator` Protocol；只实现不改契约定义（如需调整 `evaluate(...)` 签名，回写模块 8 Spec） |
| `rag/orchestration/import_pipeline.py` 与导入组件（parser/cleaner/chunker/embedder/index_writer） | 模块 6 | 评测间接依赖（资料解析/索引），不直接改 |
| `rag/api/*`（`app.py`、`routes_*`） | 模块 1/2/3/4/8 | 不改；评测不经 HTTP 接口（直接调 `query_pipeline`） |
| `rag/static/*` | 模块 1/2/3/4 | 不改 |
| `resources/prompts/*` | 模块 7 | 业务提示词；评测专用判分模板放 `eval/` 内，不改业务模板 |
| `rag/main.py` | 模块 8 | 不改（评测脚本独立运行，不走 main 角色） |
| `1_PRD/*.md`、`3_概要设计/*.md`、`2_原型图/*`、其他模块 Spec | 文档/原型 | 本模块不改；如需回写另开文档变更 |

### 6.3 与拆分清单 v1.1 的口径差异说明

- 拆分清单模块 9 的范围与文件规划（`eval/dataset/`、`eval/run_eval.py`、`eval/reports/`、`rag/components/evaluator.py`）与本 Spec 一致，无归属变更。
- 补充：`eval/README.md` 为可选说明文件（本模块 owner）；评测专用判分模板默认放 `eval/` 内（不改 `resources/prompts/*`）；`eval.*` 配置项需在模块 8 配置表登记（T10）。

## 7. 验收标准

### 7.1 评测集与目录验收

- [ ] `eval/` 目录与 `rag/` 同级，含 `eval/dataset/`、`eval/run_eval.py`、`eval/reports/`（及可选 `eval/README.md`）；不新增页面、不新增 HTTP 接口。
- [ ] 评测集 JSONL 字段齐全且校验通过：`id`、`question`、`reference_answer`、`gold_chunk_ids`、`expected_abstain`、`category`、`question_type`、`version`、`notes`；`id` 唯一；`category` 取 `transport/attraction/route/food/hotel/no_answer/out_of_scope`；`question_type` 取 `simple/complex/multi_hop/no_answer/out_of_scope`。
- [ ] 评测集分布满足（P1 初版，T1）：100 题级、五类均覆盖、应拒答题（无答案 + 越界）≥10%、题型覆盖；版本化只增不改（新版本新文件）。
- [ ] 占位样例标注 `notes`（待 C7 资料样例后人工确认金标准块）；评测集模板/占位样例入提交（T11 默认）。

### 7.2 三层指标与坏例验收

- [ ] 检索层：Recall@k、Precision@k、MRR、Hit@k 均按金标准块 `gold_chunk_ids` 计算（非用答案倒推）；空 `gold` 的应拒答题不计入检索层分母；`k_list=[5, 20]`（T3）输出 Recall@5、Recall@20、Precision@5、MRR、Hit@5。
- [ ] 生成层：忠实度、答案正确率、答案完整性、引用准确率均计算并在报告单列；计算方式标注（LLM-as-judge + 规则校验 + 人工抽检，T4）；判分模型可配置 `eval.judge_model`（默认同 `llm.model`）。
- [ ] **拒答正确率单独统计**（不混入答案正确率）：报告单列一行，含 `should_abstain_total`、`actually_abstained`、`false_reject`、`missed_reject`、`abstain_accuracy`、`false_reject_rate`、`missed_reject_rate`；应拒答题与应答题分开统计。
- [ ] 端到端：人工抽检通过率计算并写入报告（样本量与通过标准 T5）。
- [ ] 每个指标在报告/README 中注明负责环节（分块/嵌入/改写、融合/重排、提示模板/模型、上下文构建、引用实现、阈值设置）。
- [ ] 坏例归因链三问齐全：① top-k 无金标准块 → retrieval；② 有但排名低 → rerank；③ 金标准块进了上下文仍答错 → generation；④ 该拒未拒/不该拒却拒 → threshold；每条坏例含 `id`、`question`、`layer`、`reason`，写入报告 `bad_cases` 与 `.md` 表格。
- [ ] 指标口径与 RAG 教材 5.1 / 总纲 8.5 一致：拒答正确率单独统计、检索指标用金标准块、每次改动只动一个变量。

### 7.3 脚本、报告与边界验收

- [ ] `eval/run_eval.py` 支持 `--dataset`、`--limit`、`--out`、`--baseline`、`--persist`（默认 `false`）、`--config`、`--mock`、`--concurrency`；逐题调 `query_pipeline.ask(...)`（不直接调内部组件），通过依赖注入替换 `doc_store`/`biz_repo`（内存捕获器或真实实现）收集 `Trace`/`QaRecord`/`MissedQuestion`。
- [ ] 单题运行/判分失败不中断全量：标记 `failed=true`、计入 `counts.failed`、报告列出失败题号；退出码语义正确（运行完成 0，脚本级错误非 0）。
- [ ] 报告同时生成 `.md` 与 `.json`，含：运行时间、数据集版本与题数、评测模式、配置快照（`abstain.threshold`、`abstain.score_source`、`retrieval.*`、`rewrite.enabled`、`rerank.enabled`、embedding/llm 模型名与版本）、三层指标表、拒答正确率单独一行、坏例清单、结论与下一步。
- [ ] `--baseline` 读取上一份 `.json` 输出逐指标 Δ；配置快照差异 >1 项时提醒“非单变量对比”。
- [ ] 默认 `--persist=false`：`run_eval.py` 通过依赖注入替换模块 8 `infra/doc_store.py`、`biz_repo.py` 为内存版捕获器/假实现来收集本次 `Trace`/`QaRecord`/`MissedQuestion`（不写 MongoDB/SQLite，不污染生产库）；`--persist=true` 时使用真实 `doc_store`/`biz_repo`（落库留档并收集）（T7 待确认；需模块 8 `infra` 支持可注入假实现）。
- [ ] 脚本**不自动修改配置**（`abstain.threshold` 等）；阈值/`abstain.score_source` 校准由人工据报告进行并回写 Spec（T9）。
- [ ] `rag/components/evaluator.py` 实现 `Evaluator.evaluate(items, results) -> dict`，出参含 `retrieval`、`generation`、`abstain_detail`、`bad_cases`、`counts`；只读、不写库、不调 `query_pipeline`；判分可注入假实现；中文 docstring/注释。
- [ ] 不新增页面/HTTP 接口/状态枚举/错误码；不引入 LangChain/LangGraph/LlamaIndex；不改 `query_pipeline`、业务组件、`infra/*`、`contracts/*`、`routes_*`、`import_pipeline.py`、`rag/static/*`、`resources/prompts/*`。
- [ ] P1 可延后说明在文档中明确：本期不进入执行时只落目录、评测集字段与指标约定（占位样例/模板），不要求跑通全量评测（T2）。
- [ ] 所有代码（`run_eval.py`、`evaluator.py`、测试文件、评测集说明）按 CLAUDE.md 写中文注释（模块/函数/类中文 docstring，关键逻辑、指标公式、参数中文注释）。

### 7.4 待确认项回写（在验收/评审时逐条确认）

- [ ] T1 评测集规模与样例来源（C7）、T11 评测集是否入提交目录（C7/C12）：确认后补齐真实评测集并人工确认金标准块。
- [ ] T2 本期是否进入 P1 执行、T6 评测耗时/并发（C1/C2）、T7 评测是否落库：确认后回写执行范围与参数默认值。
- [ ] T3 指标 k 口径、T4 判分模型与一致性抽检（C3）、T5 人工抽检样本量与通过标准、T8 报告命名与格式、T9 阈值校准流程：确认后回写本 Spec 与模块 5/7/8 Spec。
- [ ] T10 `eval.*` 配置项在模块 8 配置表登记后回写模块 8 Spec。

### 7.5 落地状态（2026-12-22 第 6 步实测，P1 已执行）

- **评测集**：新增 `eval/dataset/travel_eval_v2.jsonl`（只增不改，保留 v1 占位样例）——50 题，`gold_chunk_ids` 均为 `data/app.db` 已发布 `KnowledgeUnit.chunk_id`（只读查询核实，无占位值）；五类各 8 题、no_answer 5 题、out_of_scope 5 题（应拒答 10 题）；simple 19 / complex 13 / multi_hop 8 / no_answer 5 / out_of_scope 5。
- **评测脚本**：`eval/run_eval.py` 已按本 Spec 实现（`--dataset/--limit/--out/--baseline/--persist/--config/--mock/--concurrency`；`--persist=false` 默认经依赖注入内存捕获器收集，不写 MongoDB/SQLite）；新增 `eval/run_ragas.py`（ragas 0.4.4 可用时按课件第 6 章结构输出 RAGAS 指标报告 `eval/reports/ragas_*.md`）。
- **基线报告**：`eval/reports/eval_20261222_165544.md` / `.json`（2026-12-22 真实全量 50 题，失败 0 题，`--persist=false`、`--mock=false`）；指标汇总页 `eval/reports/eval_report_20261222.html`；截图 `测试截图/10_评测结果.png`。
- **基线指标**：Recall@5 0.9333、Recall@20 0.9917、Precision@5 0.2350、MRR 0.8946、Hit@5 0.9750；faithfulness 0.9913、answer_correctness 0.9532、answer_completeness 0.9350、citation_accuracy 1.0000；abstain_accuracy 0.8000（应拒答 10 题、实际拒答 0、该拒未拒 10、不该拒却拒 0、误拒率 0.0、漏拒率 1.0）。
- **坏例归因**：12 条（abstain/threshold 10 条——10 道应拒答题均未拒答，说明默认 `abstain.threshold=0.25` / `abstain.score_source=dense_max` 偏松，需人工据报告校准并回写 Spec（T9 口径，脚本不改配置）；generation 1 条 v2r07 答案正确率 0.40；rerank 1 条 v2a04 金标准块排名第 18 未进 top 5）。报告展示层归因层为 `retrieval` / `rerank` / `generation` / `abstain`（内部 `threshold` 映射 `abstain`）。
- **RAGAS 口径对应**：报告新增“与课件 RAGAS 指标口径对应”一节（Faithfulness→faithfulness、Answer Relevancy/Answer Correctness→answer_correctness、Context Precision→Precision@5、Context Recall→Recall@5/Recall@20，并说明差异）。
- **阈值校准（T9）**：脚本未改任何配置；建议下一步据基线报告手工评估 `abstain.threshold` / `abstain.score_source`，并用 `--baseline eval/reports/eval_20261222_165544.json` 做单变量回归对比。
- **RAGAS 状态（2026-12-22 续跑后）**：`eval/reports/ragas_20261222.md` 已生成——40 道应答题全部完成查询链 answer/contexts 采集并存于断点续跑状态文件（系统临时目录，不入库）；判分因裁判模型配额不足（`403 Insufficient user quota`，剩余额度 ¥-0.001186）中断，当前覆盖度 3/40 题五项齐全（v2t01~v2t03）+ 1 题部分（v2t04 faithfulness）；已得分均值（仅供参考，非全量）：faithfulness 0.9549、answer_relevancy 0.9850、context_precision 1.0000、context_recall 1.0000、answer_correctness 0.8235。脚本已支持 `--state` 断点续跑（不重跑已完成题，只补缺失指标）、`--report-only` 离线重写报告、分批 `evaluate` 与嵌入调用加锁（解决全量 40 题一次判分 exit 139 的崩溃）；额度恢复后重跑同命令续跑剩余 37 题。此前 `--limit 3/5/10/20` 均已验证可跑通（无 403）。
