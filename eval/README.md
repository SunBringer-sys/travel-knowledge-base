# 评测与回归说明（模块 9 · P1 可延后）

本目录与 `rag/` 同级，属模块 9「评测与回归」owner。**不新增页面、不新增 HTTP 接口、不修改业务链**（`query_pipeline.py`、各组件、`infra/*`、`contracts/*`、`routes_*`、`resources/prompts/*` 只引用不改）。

## 目录

```text
eval/
  README.md                  # 本说明
  run_eval.py                # 评测脚本（命令行）
  run_ragas.py               # RAGAS 指标适配脚本（需已安装 ragas；课件第 6 章结构适配）
  dataset/
    travel_eval_v1.jsonl     # 评测集 v1（占位样例 + 字段模板，保留）
    travel_eval_v2.jsonl     # 评测集 v2（50 题，基于 data/app.db 真实已发布知识单元标注）
  prompts/
    judge.md                 # 评测专用 LLM-as-judge 判分提示词与评分量表（不改 resources/prompts/*）
  reports/
    README.md                # 报告命名与格式说明
    eval_YYYYMMDD_HHMMSS.md  # 回归报告（Markdown）
    eval_YYYYMMDD_HHMMSS.json# 同名结构化报告（供 --baseline 读取）
    eval_report_YYYYMMDD.html# 评测结果汇总页（基于真实报告生成，供截图/阅读）
    ragas_YYYYMMDD_HHMMSS.md # RAGAS 指标报告（由 run_ragas.py 生成）
```

## 当前数据集（v2，真实评测集）

`eval/dataset/travel_eval_v2.jsonl` 共 **50 题**，`gold_chunk_ids` 均取自 `data/app.db` 已发布 `KnowledgeUnit.chunk_id`（只读查询核实，无占位值）：

| 维度 | 分布 |
| --- | --- |
| category | transport 8、attraction 8、route 8、food 8、hotel 8、no_answer 5、out_of_scope 5 |
| question_type | simple 19、complex 13、multi_hop 8、no_answer 5、out_of_scope 5 |
| expected_abstain | true 10（no_answer 5 + out_of_scope 5，`gold_chunk_ids=[]`） |

- 来源：演示资料 5 份（上海交通出行指南、杭州西湖景点游玩指南、成都三日游线路推荐、成都特色美食推荐、杭州西湖周边住宿区域指南），每题 `notes` 写明出处资料、已发布单元数与人工核对说明。
- v1（13 条占位样例）保留，只增不改；v2 为当前回归基线使用的版本。

## 评测集字段（JSONL 每行一条 JSON）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 是 | 题号，如 `q001`（版本内唯一、稳定） |
| `question` | string | 是 | 用户问题（中文，单轮） |
| `reference_answer` | string | 否 | 参考答案（无答案/越界类可空或写期望拒答要点） |
| `gold_chunk_ids` | array<string> | 是 | 金标准块 `chunk_id` 列表；`[]` = 应拒答/无答案类；**须人工确认**（C7） |
| `expected_abstain` | bool | 是 | 是否期望拒答（无答案/越界类为 `true`） |
| `category` | string | 是 | 仅取 `transport` / `attraction` / `route` / `food` / `hotel` / `no_answer` / `out_of_scope` |
| `question_type` | string | 是 | 仅取 `simple` / `complex` / `multi_hop` / `no_answer` / `out_of_scope` |
| `version` | string | 是 | 评测集版本（如 `v1`），与文件名一致 |
| `notes` | string | 否 | 备注（出处、限制、标注人/日期；占位样例题必须标“待 C7 真实资料后人工确认并替换”） |

- **分布要求（P1 初版，SPEC T1）**：100 题级；五类（交通/景点/线路/美食/酒店）均覆盖（建议每类 ≥15 题）；应拒答（无答案 + 越界）合计 ≥10%；题型覆盖简单/复杂/多跳/无答案/越界。
- **版本化只增不改**：新版本以新文件 `travel_eval_v2.jsonl` 发布并在报告记录版本号，旧版本保留。
- **当前状态（占位）**：`travel_eval_v1.jsonl` 共 13 条占位样例（五类各 2 题 + 无答案 2 题 + 越界 1 题），其中所有 `gold_chunk_ids` 均为 `chk_placeholder_*` 占位值、`notes` 已标“占位，待 C7 真实资料后人工确认并替换”。C7 资料样例确认后，须替换为真实已发布 `KnowledgeUnit`/`Chunk` 的 `chunk_id` 并补齐到 100 题级。

## 运行命令

```bash
# 1) 真实评测 v2（默认 --persist=false：内存捕获器收集 Trace/QaRecord/MissedQuestion，不写库）
E:/my_envs/py311/python.exe eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl

# 2) 与基线对比（读上一份 .json；配置快照差异 >1 项会提示“非单变量对比”）
E:/my_envs/py311/python.exe eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl \
  --baseline eval/reports/eval_20261222_165544.json

# 3) 冒烟（不连真实 Milvus/MongoDB/LLM/网络，不读 .env 密钥；输出到临时目录，勿提交到仓库）
E:/my_envs/py311/python.exe eval/run_eval.py --mock --limit 5 --out C:/tmp/eval_mock/eval_smoke.md

# 4) 调试只跑前 N 题
E:/my_envs/py311/python.exe eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl --limit 20

# 5) 落库留档（--persist=true：使用真实 doc_store/biz_repo，同时收集并输出报告）
E:/my_envs/py311/python.exe eval/run_eval.py --dataset eval/dataset/travel_eval_v2.jsonl --persist

# 6) RAGAS 指标适配（环境已安装 ragas 0.4.4；输出 eval/reports/ragas_YYYYMMDD_HHMMSS.md）
E:/my_envs/py311/python.exe eval/run_ragas.py --dataset eval/dataset/travel_eval_v2.jsonl
```

参数：`--dataset`（默认 `eval/dataset/travel_eval_v1.jsonl`）、`--limit`、`--out`（默认 `eval/reports/eval_YYYYMMDD_HHMMSS.md`，同目录同名 `.json`）、`--baseline`、`--persist`（默认 `false`）、`--config`、`--mock`（默认 `false`）、`--concurrency`（默认 `eval.concurrency=1`）。

退出码：运行完成 0（含部分题 `failed`，不中断全量）；评测集校验失败/配置加载失败/基线与报告写入失败等脚本级错误非 0。

## 当前基线报告与评测结果截图

- 基线：`eval/reports/eval_20261222_165544.md` / `.json`（2026-12-22 16:55 真实全量 v2，共 50 题，已评测 50，失败 0；`--persist=false`、`--mock=false`）。
- 汇总页：`eval/reports/eval_report_20261222.html`（基于基线真实报告生成）。
- 截图：`测试截图/10_评测结果.png`（无头 Edge 渲染汇总页，真实数据）。

基线关键指标（默认配置 `abstain.threshold=0.25`、`abstain.score_source=dense_max`、`rewrite.enabled=false`、`rerank.enabled=false`）：

| 层 | 指标 | 数值 |
| --- | --- | --- |
| 检索 | Recall@5 / Recall@20 / Precision@5 / MRR / Hit@5 | 0.9333 / 0.9917 / 0.2350 / 0.8946 / 0.9750 |
| 生成 | faithfulness / answer_correctness / answer_completeness / citation_accuracy | 0.9913 / 0.9532 / 0.9350 / 1.0000 |
| 拒答 | abstain_accuracy（应拒答 10、实际拒答 0、该拒未拒 10、不该拒却拒 0、漏拒率 1.0） | 0.8000 |

坏例 12 条：abstain/threshold 10（10 道应拒答题均未拒答 → 阈值偏松，需人工校准 `abstain.threshold` / `abstain.score_source`）、generation 1（v2r07 答案正确率 0.40）、rerank 1（v2a04 金标准块排名第 18 未进 top 5）。报告中的坏例归因层展示为 `retrieval` / `rerank` / `generation` / `abstain`（内部 `threshold` 映射为 `abstain`）。

## 指标口径（SPEC §5.1）

| 层 | 指标 | 口径 | 负责环节 |
| --- | --- | --- | --- |
| 检索层 | Recall@5 | context 步骤 `ContextBlock.chunk_id` 前 5 命中金标准块 / 金标准块总数（按题平均；空 gold 不计入分母） | 分块 / 嵌入 / 改写 / 召回 |
| 检索层 | Recall@20 | `rerank.ranked`（P0 为 `fuse.fused` 前 top_n）前 20 命中金标准块比例（默认口径（待确认）） | 召回 / 融合 / 重排 |
| 检索层 | Precision@5 | context 前 5 中金标准块比例（`|top5 ∩ gold| / 5`） | 召回 / 融合 / 重排 |
| 检索层 | MRR | 第一个金标准块在 context 排序中的 rank 倒数（未命中 0） | 召回 + 融合 + 重排 |
| 检索层 | Hit@5 | 至少命中一个金标准块的问题占比 | 召回 / 重排 |
| 生成层 | faithfulness | LLM-as-judge（`eval/prompts/judge.md` 评分量表，0~1） | 提示模板 / 模型 / 上下文构建 |
| 生成层 | answer_correctness | LLM-as-judge 与 `reference_answer` 比对 | 提示模板 / 模型 / 检索质量 |
| 生成层 | answer_completeness | LLM-as-judge 关键要点与适用条件 | 提示模板 / 模型 / 上下文构建 |
| 生成层 | citation_accuracy | 规则校验（正文 `[n]` 与 ContextBlock/citations 一致性、越界、未使用引用）+ 判分器可覆盖 | 引用实现 / 生成 |
| 拒答 | abstain_accuracy | **单独统计**（不混入答案正确率）：`expected_abstain` 与 `answer.abstained` 比对 | 阈值设置 / 拒答规则 / 检索质量 |
| 端到端 | 人工抽检通过率 | 默认抽检 20 题（或全量 20%，取小）；脚本不调模型，报告留 `e2e_manual_check` 字段待人工填写（T5 默认口径（待确认）） | 全链路 |

**硬规矩**：
1. 拒答正确率单独统计（`abstain_detail`：`should_abstain_total`、`actually_abstained`、`false_reject`、`missed_reject`、`abstain_accuracy`、`false_reject_rate`、`missed_reject_rate`），不混入答案正确率；应拒答题不计入答案正确率/忠实度分母。
2. 检索指标用金标准块 `gold_chunk_ids` 评估，不用最终答案倒推。
3. 每次改动只动一个变量，改动前后跑同一评测集输出对比报告（`--baseline`）。

**占位题/失败题处理**：`gold_chunk_ids=[]` 且 `expected_abstain=false` 的占位题默认跳过（不计入 `evaluated`/`failed`）；运行或判分失败的题计 `failed` 并列入报告失败题号，不计入指标分母（默认口径（待确认））。

## 坏例归因链（三问定位到层，layer 仅四个值）

```text
① top-k 有没有金标准块？
   ├─ 没有 → layer=retrieval：回查分块（Chunker）、嵌入（Embedder/模型）、改写（Rewriter）、召回过滤/参数
   └─ 有但排名低（在 fuse/rerank 候选但未进 context top-k）→ layer=rerank：查 Reranker/RRF/top_n
② 金标准块进了上下文仍答错/引用错 → layer=generation：查忠实度/正确率/引用准确率、提示模板、上下文噪声
③ 该拒未拒或不该拒却拒 → layer=threshold：查 abstain.threshold / abstain.score_source 与最高分分布
```

每条坏例含 `id`、`question`、`layer`、`reason`（可带 `suggestion`、`expected_abstain`、`abstained`），写入报告 `bad_cases` 与 `.md` 表格。

## `--persist` 说明（依赖注入，不改 infra）

- `--persist=false`（默认，T7）：`run_eval.py` 通过 `doc_store.set_doc_store(内存捕获器)` 与 `biz_repo.set_biz_repo(代理)` 收集本次 `Trace` / `QaRecord` / `MissedQuestion`，**不写 MongoDB/SQLite**；读方法透传真实 `biz_repo`。
- `--persist=true`：使用真实 `doc_store` / `biz_repo` 落库留档，同时包一层捕获代理记录返回给评测。
- 结束（含异常）时复原进入前的单例对象。

## 配置与阈值校准（T9）

- 脚本**不自动修改任何配置**；报告中的配置快照（密钥打码）供人工对照。
- 拒答阈值 `abstain.threshold`（默认 0.25）与 `abstain.score_source`（默认 `dense_max`）的校准由人工依据报告的拒答正确率、误拒/漏拒分布进行，确认后回写模块 5/7/8 Spec 与配置默认值。
- `--baseline` 对比时自动比对两份配置快照，差异 >1 项在报告中提示“非单变量对比”。

## 自检单测

```bash
E:/my_envs/py311/python.exe -m pytest tests/test_evaluator.py -q
```

## 与课件 RAGAS 指标口径对应

| 课件 RAGAS 指标 | 本项目指标 | 说明 |
| --- | --- | --- |
| Faithfulness | faithfulness | 同一含义；本项目 LLM-as-judge（`eval/prompts/judge.md` 评分量表） |
| Answer Relevancy / Answer Correctness | answer_correctness | 与 `reference_answer` 比对关键结论；额外保留 answer_completeness |
| Context Precision | Precision@5 | 前 5 上下文命中金标准块比例（规则计算，用 `gold_chunk_ids`） |
| Context Recall | Recall@5 / Recall@20 | 金标准块被召回比例（context 前 5 / fuse 或 rerank 前 20） |
| （无） | MRR / Hit@5 | 额外输出排序指标 |
| （无） | citation_accuracy | 规则校验正文 `[n]` 与 ContextBlock/citations 一致性、越界、未使用引用 |
| （无） | abstain_accuracy | **单独统计**拒答正确率（不混入答案正确率），对应阈值设置环节 |

## RAGAS 适配脚本（`eval/run_ragas.py`，可选）

- 环境已安装 `ragas 0.4.4`（`ragas`/`langchain_openai`/`datasets` 均可用）；课件第 6 章的 `ragas.evaluate` 主程序结构已按本项目 `query_pipeline.ask` 适配：读 `travel_eval_v2.jsonl`，仅对应答题运行 RAGAS（应拒答题跳过并在报告说明），LLM 复用本项目 `llm.*` 配置（裁判模型 `deepseek-v4.1-flash-1214`，与基线报告 `eval_20261222_165544` 配置一致）、Embedding 用本地 BGE-M3 dense 向量。
- 断点续跑：`--state`（默认系统临时目录 `travel_kb_ragas_state.json`，不提交仓库）记录每题查询链输出与已得分指标；再次运行时已跑过查询链的题不重跑、已得分指标不重判，只补跑缺失（None）的题；`--fresh` 忽略状态全部重跑；`--report-only` 不调用模型，仅按状态文件离线重写报告。
- 稳定性选项：`--batch-size`（默认 2）、`--max-workers`（默认 2）、`--timeout`（默认 120s）；本地 BGE-M3 嵌入调用加线程锁串行执行（避免并发 encode 触发进程崩溃）。
- 运行：`E:/my_envs/py311/python.exe eval/run_ragas.py --dataset eval/dataset/travel_eval_v2.jsonl` → 输出 `eval/reports/ragas_YYYYMMDD.md`（裁判模型与配置、指标均值与判分覆盖度、逐题明细、缺失指标题、跳过题）。
- **当前状态**：`eval/reports/ragas_20261222.md`。40 道应答题的查询链 answer/contexts 已全部采集并保存在续跑状态中；判分阶段因裁判模型配额不足（`403 Insufficient user quota`，剩余额度 ¥-0.001186）中断，目前仅完成 3/40 题五项指标齐全（v2t01~v2t03）+ 1 题部分（v2t04 faithfulness）。已得分（仅供参考，非全量）：faithfulness 0.9549、answer_relevancy 0.9850、context_precision 1.0000、context_recall 1.0000、answer_correctness 0.8235。**待额度恢复后执行同一条运行命令即可续跑剩余 37 题**（不会重跑已完成题），完成后重算全量均值。
