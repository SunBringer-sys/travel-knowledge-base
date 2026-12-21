# 评测与回归说明（模块 9 · P1 可延后）

本目录与 `rag/` 同级，属模块 9「评测与回归」owner。**不新增页面、不新增 HTTP 接口、不修改业务链**（`query_pipeline.py`、各组件、`infra/*`、`contracts/*`、`routes_*`、`resources/prompts/*` 只引用不改）。

## 目录

```text
eval/
  README.md                  # 本说明
  run_eval.py                # 评测脚本（命令行）
  dataset/
    travel_eval_v1.jsonl     # 评测集（JSONL，版本化；当前为占位样例 + 字段模板）
  prompts/
    judge.md                 # 评测专用 LLM-as-judge 判分提示词与评分量表（不改 resources/prompts/*）
  reports/
    eval_YYYYMMDD_HHMMSS.md  # 回归报告（Markdown）
    eval_YYYYMMDD_HHMMSS.json# 同名结构化报告（供 --baseline 读取）
```

## 评测集字段（`eval/dataset/travel_eval_v1.jsonl`，每行一条 JSON）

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
# 1) 冒烟（不连真实 Milvus/MongoDB/LLM/网络，不读 .env 密钥；输出到临时目录，勿提交到仓库）
E:/my_envs/py311/python.exe eval/run_eval.py --mock --out C:/tmp/eval_mock/eval_smoke.md

# 2) 正常评测（默认 --persist=false：用内存捕获器收集 Trace/QaRecord/MissedQuestion，不写库）
E:/my_envs/py311/python.exe eval/run_eval.py --dataset eval/dataset/travel_eval_v1.jsonl --limit 20

# 3) 与基线对比（读上一份 .json；配置快照差异 >1 项会提示“非单变量对比”）
E:/my_envs/py311/python.exe eval/run_eval.py --baseline eval/reports/eval_20261221_150000.json

# 4) 落库留档（--persist=true：使用真实 doc_store/biz_repo，同时收集并输出报告）
E:/my_envs/py311/python.exe eval/run_eval.py --persist

# 5) 指定配置 / 并发（并发默认 eval.concurrency=1，标待确认）
E:/my_envs/py311/python.exe eval/run_eval.py --config config/config.yaml --concurrency 2
```

参数：`--dataset`（默认 `eval/dataset/travel_eval_v1.jsonl`）、`--limit`、`--out`（默认 `eval/reports/eval_YYYYMMDD_HHMMSS.md`，同目录同名 `.json`）、`--baseline`、`--persist`（默认 `false`）、`--config`、`--mock`（默认 `false`）、`--concurrency`（默认 `eval.concurrency=1`）。

退出码：运行完成 0（含部分题 `failed`，不中断全量）；评测集校验失败/配置加载失败/基线与报告写入失败等脚本级错误非 0。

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
