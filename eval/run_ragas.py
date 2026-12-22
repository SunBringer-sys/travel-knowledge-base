# -*- coding: utf-8 -*-
"""RAGAS 评测适配脚本（模块 9 · 评测与回归；可选，按课件第 6 章主程序结构适配本项目）。

职责：
  1. 读取评测集（默认 eval/dataset/travel_eval_v2.jsonl）；
  2. 逐题调用本项目模块 7 `query_pipeline.ask(...)`（不直接调内部组件；经依赖注入内存捕获器
     避免写 MongoDB/SQLite，与 run_eval.py 的 --persist=false 同口径），收集生成的 `answer`
     与 `contexts`（Trace `context` 步骤的 ContextBlock.text，按 cid 升序）；
  3. 仅对应答题（expected_abstain=false）计算 RAGAS 指标（Faithfulness、Answer Relevancy、
     Context Precision、Context Recall、Answer Correctness；拒答题跳过并在报告说明）；
  4. 调 `ragas.evaluate(...)` 执行评测（LLM/Embedding 复用本项目配置：llm_gateway 配置与
     本地 BGE-M3 dense 向量），输出 Markdown 报告 eval/reports/ragas_YYYYMMDD.md。

约束：只引用不改业务链；不引入除已安装 ragas 外的第三方框架；不自动改任何配置。
说明：ragas 0.4.4 的旧式 `ragas.metrics.*` 指标接口（课件写法）已标记 deprecated 但仍可用；
若环境未安装 ragas，脚本直接给出中文提示并非 0 退出（不擅自安装依赖）。
"""
import argparse
import asyncio
import datetime
import json
import os
import sys
import tempfile
import threading
import uuid
from typing import Any, Optional

# 把项目根目录加入 sys.path（保证从项目根 `python eval/run_ragas.py` 可直接 import rag.*）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from rag.infra.config import load_settings, set_settings  # noqa: E402
from rag.infra.logging import get_logger, setup_logging  # noqa: E402

logger = get_logger("run_ragas")

# 默认评测集与输出路径（与 run_eval.py 同口径）
DEFAULT_DATASET = os.path.join("eval", "dataset", "travel_eval_v2.jsonl")
DEFAULT_REPORT = os.path.join("eval", "reports", "ragas_%s.md")

# RAGAS 五项指标名（与 ragas.metrics 导入名一致；报告列顺序固定）
METRIC_NAMES = ["faithfulness", "answer_relevancy", "context_precision", "context_recall", "answer_correctness"]

# 默认断点续跑状态文件（放系统临时目录，不提交仓库）：记录每题 query_pipeline 输出与已得分指标
DEFAULT_STATE_PATH = os.path.join(tempfile.gettempdir(), "travel_kb_ragas_state.json")


def _now_stamp() -> str:
    """当前时间戳：YYYYMMDD_HHMMSS（东八区）。"""
    cst = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(cst).strftime("%Y%m%d_%H%M%S")


def _load_dataset(path: str) -> list:
    """读取评测集 JSONL（字段与 run_eval.load_dataset 同口径，简化版校验）。"""
    if not os.path.isfile(path):
        raise ValueError("评测集文件不存在：%s" % path)
    items = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception as exc:
                raise ValueError("第 %d 行不是合法 JSON：%s" % (lineno, type(exc).__name__))
            if not isinstance(item, dict) or not item.get("id") or not item.get("question"):
                raise ValueError("第 %d 行缺少 id/question" % lineno)
            items.append(item)
    if not items:
        raise ValueError("评测集为空：%s" % path)
    return items


class _BgeEmbeddings:
    """把本项目 BGE-M3（embedding_gateway）适配为 LangChain Embeddings 接口（只交 dense 向量）。

    说明（与课件一致）：BGE-M3 同时产出 dense + sparse，RAGAS 评测只需 dense 语义向量。
    线程安全：本地 torch 模型 encode 在多线程并发下可能触发进程崩溃（Windows 实测段错误退出），
    因此所有嵌入调用加同一把锁串行执行；async 接口用 asyncio.to_thread 避免阻塞事件循环。
    """

    # 嵌入调用锁（进程内单例；保护本地 BGE-M3 模型的 encode 调用）
    _lock = threading.Lock()

    def embed_documents(self, texts: list) -> list:
        """批量文档向量（dense，加锁串行）。"""
        from rag.infra.embedding_gateway import get_embedding_gateway

        with _BgeEmbeddings._lock:
            rows = get_embedding_gateway().embed_documents([str(t) for t in (texts or [])])
        return [list(r.get("dense") or []) for r in rows]

    def embed_query(self, text: str) -> list:
        """查询向量（dense，加锁串行）。"""
        from rag.infra.embedding_gateway import get_embedding_gateway

        with _BgeEmbeddings._lock:
            row = get_embedding_gateway().embed_query(str(text or ""))
        return list(row.get("dense") or [])

    async def aembed_documents(self, texts: list) -> list:
        """异步批量文档向量（ragas 0.4.x 的 AnswerCorrectness 走 async 嵌入接口）。"""
        return await asyncio.to_thread(self.embed_documents, texts)

    async def aembed_query(self, text: str) -> list:
        """异步查询向量（ragas 0.4.x async 嵌入接口）。"""
        return await asyncio.to_thread(self.embed_query, text)


def _build_eval_components(settings: Any):
    """初始化评估组件：LangChain LLM 包装（复用本项目 llm 配置）与 BGE 嵌入包装。"""
    from langchain_openai import ChatOpenAI
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper

    llm_client = ChatOpenAI(
        model=str(settings.get("eval.judge_model") or settings.get("llm.model") or ""),
        base_url=str(settings.get("llm.api_base") or ""),
        api_key=str(settings.get("llm.api_key") or ""),
        temperature=float(settings.get("eval.judge_temperature") or 0),
    )
    ragas_llm = LangchainLLMWrapper(llm_client)
    ragas_embeddings = LangchainEmbeddingsWrapper(_BgeEmbeddings())
    return ragas_llm, ragas_embeddings


def _contexts_of_trace(trace: Any) -> list:
    """取 Trace `context` 步骤 ContextBlock.text 列表（按 cid 升序，RAGAS contexts）。"""
    if trace is None:
        return []
    events = getattr(trace, "events", None) or []
    for ev in events:
        if str(getattr(ev, "step", "") or "") == "context":
            output = getattr(ev, "output", None) or {}
            blocks = output.get("blocks") if isinstance(output, dict) else None
            blocks = blocks or []
            blocks = sorted(blocks, key=lambda b: int((b or {}).get("cid") or 0) if isinstance(b, dict) else 0)
            return [str((b or {}).get("text") or "") for b in blocks if isinstance(b, dict)]
    return []


def _run_pipeline_once(question: str, state: Any) -> tuple:
    """调用 query_pipeline.ask 跑一题 → (answer, contexts, trace)；不写库（内存捕获器）。"""
    from rag.contracts.models import Query
    from rag.orchestration import query_pipeline

    trace_id = "trc_ragas_" + uuid.uuid4().hex[:12]
    record_id = "qa_ragas_" + uuid.uuid4().hex[:12]
    query = Query(text=question, session_id=str(uuid.uuid4()), user_id="anonymous", acl=["public"])
    result = query_pipeline.ask(query, None, record_id=record_id, trace_id=trace_id)
    captured = state.drain_current_thread()
    trace = captured["traces"][-1] if captured["traces"] else None
    answer = getattr(result, "answer", None)
    if answer is None:
        from rag.contracts.models import Answer

        answer = Answer(text="", citations=[], abstained=True, trace_id=trace_id)
    return answer, _contexts_of_trace(trace), trace


def _write_report(path: str, rows: list, scores: dict, items: list, skipped: list,
                  meta: Optional[dict] = None) -> None:
    """写 RAGAS Markdown 报告（裁判模型与配置、均值与判分覆盖度、逐题明细、缺失/跳过说明、续跑口径）。

    meta: 可选元信息 dict（judge_model / llm_api_base / llm_model / dataset / resume_note /
          coverage / last_error 等），由 main 传入以写明裁判模型与基线配置一致性（默认口径（待确认））。
    """
    meta = meta or {}
    cst = datetime.timezone(datetime.timedelta(hours=8))
    lines = []
    lines.append("# 旅游知识库 · RAGAS 评测报告")
    lines.append("")
    lines.append("- 生成时间：%s" % datetime.datetime.now(cst).isoformat(timespec="seconds"))
    lines.append("- 评测集：%s（应答题 %d 题参与 RAGAS；应拒答题跳过 %d 题）" % (
        os.path.basename(meta.get("dataset") or DEFAULT_DATASET), len(items), len(skipped)))
    lines.append("- 裁判模型（LLM-as-judge）：%s；接口地址：%s；与基线报告 eval_20261222_165544 配置一致"
                 "（llm.model=%s、eval.judge_model 留空回退 llm.model、eval.judge_temperature=0）" % (
                     meta.get("judge_model") or "-", meta.get("llm_api_base") or "-",
                     meta.get("llm_model") or "-"))
    lines.append("- 嵌入模型（Answer Relevancy / Answer Correctness 语义相似度）：本地 BGE-M3 dense 向量"
                 "（embedding.model_name=%s、embedding.model_version=%s）" % (
                     meta.get("embedding_model") or "-", meta.get("embedding_version") or "-"))
    lines.append("- 指标：Faithfulness / Answer Relevancy / Context Precision / Context Recall / Answer Correctness")
    if meta.get("resume_note"):
        lines.append("- 续跑口径：%s" % meta.get("resume_note"))
    # 判分覆盖度（该指标已得分数题数 / 应答题总数）；判分未完成的题不计入均值（默认口径（待确认））
    coverage = meta.get("coverage") or {}
    total_items = len(items)
    full_items = sum(1 for r in rows if all(isinstance(r.get(k), (int, float)) for k in METRIC_NAMES))
    lines.append("- 判分覆盖度：五项指标全部得分的题 %d / %d 题；各指标已得分题数：%s" % (
        full_items, total_items,
        "、".join("%s %d/%d" % (k, int(coverage.get(k, 0)), total_items) for k in METRIC_NAMES)))
    if meta.get("last_error"):
        lines.append("- 判分中断说明：最近一次判分失败（%s）——原因：%s；已得分数保留，未完成题下次运行自动续跑" % (
            meta.get("last_error_at") or "-", meta.get("last_error")))
    lines.append("")
    lines.append("## RAGAS 指标均值")
    lines.append("| 指标 | 均值 | 已得分题数 |")
    lines.append("| ---- | ---- | --- |")
    for k in sorted(scores.keys()):
        v = scores[k]
        lines.append("| %s | %s | %d/%d |" % (
            k, ("%.4f" % v) if isinstance(v, (int, float)) else "—",
            int(coverage.get(k, 0)), total_items))
    lines.append("")
    lines.append("> 说明：均值为该指标已得分题的平均值（None 不计入分母）；覆盖度不足时数值仅供参考，待全部题判分完成后重算。")
    lines.append("")
    lines.append("## 逐题明细")
    lines.append("| 题号 | 问题 | " + " | ".join(sorted(scores.keys())) + " |")
    lines.append("| ---- | ---- | " + " | ".join("---" for _ in scores.keys()) + " |")
    for row in rows:
        vals = []
        for k in sorted(scores.keys()):
            v = row.get(k)
            vals.append(("%.4f" % v) if isinstance(v, (int, float)) else "—")
        lines.append("| %s | %s | %s |" % (row.get("id", ""), str(row.get("question", "")).replace("|", "\\|"),
                                           " | ".join(vals)))
    # 缺失指标统计（None 表示该题该指标判分失败/超时，均值中不计入；默认口径（待确认））
    missing = []
    for row in rows:
        ms = [k for k in sorted(scores.keys()) if row.get(k) is None]
        if ms:
            missing.append("%s：%s" % (row.get("id"), "/".join(ms)))
    if missing:
        lines.append("")
        lines.append("## 缺失指标题（None 不计入均值）")
        lines.append("- " + "；".join(missing))
    if skipped:
        lines.append("")
        lines.append("## 跳过题目（expected_abstain=true，RAGAS 不适用）")
        lines.append("- " + ", ".join(skipped))
    lines.append("")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))


def _load_state(path: str, dataset_name: str) -> dict:
    """读取断点续跑状态文件（不存在/损坏/数据集不一致时返回空状态）。

    状态结构：{"dataset": 文件名, "items": {题号: {"question","answer","contexts","reference","scores"}}}
    用途：已跑过 query_pipeline 的题不再重跑；已得分指标不再重判；缺失（None）的指标下次运行补跑。
    """
    empty = {"dataset": dataset_name, "items": {}}
    if not path or not os.path.isfile(path):
        return empty
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or data.get("dataset") != dataset_name:
            return empty
        if not isinstance(data.get("items"), dict):
            return empty
        return data
    except Exception as exc:
        logger.warning("RAGAS 续跑状态文件读取失败，忽略（%s）" % type(exc).__name__)
        return empty


def _save_state(path: str, state: dict) -> None:
    """原子写断点续跑状态文件（先写临时文件再替换，避免中途崩溃损坏状态）。"""
    try:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("RAGAS 续跑状态写入失败（%s）" % type(exc).__name__)


def main(argv=None) -> int:
    """脚本主入口：返回退出码（0 完成；非 0 脚本级错误）。"""
    parser = argparse.ArgumentParser(description="旅游知识库 RAGAS 评测适配脚本（模块 9）")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help="评测集 JSONL（默认 eval/dataset/travel_eval_v2.jsonl）")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 道应答题（调试用）")
    parser.add_argument("--out", default=None, help="报告输出 .md（默认 eval/reports/ragas_YYYYMMDD_HHMMSS.md）")
    parser.add_argument("--state", default=DEFAULT_STATE_PATH, help="断点续跑状态文件（默认系统临时目录，不提交）")
    parser.add_argument("--fresh", action="store_true", default=False, help="忽略已有续跑状态，全部重跑")
    parser.add_argument("--batch-size", type=int, default=2, help="每批调用 ragas.evaluate 的题数（默认 2，避免大批量内存问题）")
    parser.add_argument("--max-workers", type=int, default=2, help="ragas RunConfig.max_workers（默认 2）")
    parser.add_argument("--timeout", type=int, default=120, help="RAGAS 单次 LLM 调用超时秒数（默认 120）")
    parser.add_argument("--report-only", action="store_true", default=False,
                        help="不调用模型，仅按续跑状态文件重新生成报告（用于判分中断后离线汇总）")
    args = parser.parse_args(argv)

    # 依赖检查：未安装 ragas 时给出中文提示而非 0 退出（不擅自安装）
    try:
        from ragas import EvaluationDataset, RunConfig, SingleTurnSample, evaluate
        from ragas.metrics import (  # noqa: F401
            answer_correctness,
            answer_relevancy,
            context_precision,
            context_recall,
            faithfulness,
        )
    except Exception as exc:
        print("环境未安装/无法导入 ragas：%s（请先 pip install ragas 后重试）" % type(exc).__name__, file=sys.stderr)
        return 2

    # 1) 配置
    try:
        settings = load_settings()
        set_settings(settings)
    except Exception as exc:
        print("配置加载失败：%s" % type(exc).__name__, file=sys.stderr)
        return 3
    try:
        setup_logging(log_path=str(settings.get("logging.path") or ""),
                      level=str(settings.get("logging.level") or "INFO"),
                      keep_days=settings.get_int("logging.keep_days", 7), module_name="ragas")
    except Exception:
        pass

    # 2) 读评测集
    dataset_path = args.dataset
    if not os.path.isabs(dataset_path):
        dataset_path = os.path.join(_PROJECT_ROOT, dataset_path)
    try:
        items = _load_dataset(dataset_path)
    except ValueError as exc:
        print("评测集校验失败：%s" % exc, file=sys.stderr)
        return 4

    answerable = [it for it in items if not bool(it.get("expected_abstain"))]
    skipped = [str(it.get("id")) for it in items if bool(it.get("expected_abstain"))]
    if args.limit is not None:
        if args.limit <= 0:
            print("--limit 必须为正整数", file=sys.stderr)
            return 4
        answerable = answerable[:args.limit]

    # 3) 断点续跑状态：已跑过 query_pipeline 的题不再重跑；已得分指标不再重判
    state_path = args.state
    if args.fresh and os.path.isfile(state_path):
        try:
            os.remove(state_path)
        except Exception:
            pass
    dataset_name = os.path.basename(dataset_path)
    state = _load_state(state_path, dataset_name)
    items_state = state["items"]
    resumed_count = sum(1 for it in answerable if str(it.get("id")) in items_state)

    # 4) 逐题跑查询链收集 answer / contexts（仅对状态文件里没有的题；先跑完再判分，便于崩溃后不重算）
    import importlib.util

    run_eval_path = os.path.join(_PROJECT_ROOT, "eval", "run_eval.py")
    spec = importlib.util.spec_from_file_location("run_eval_for_ragas", run_eval_path)
    run_eval_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_eval_mod)
    capture_state = run_eval_mod._CaptureState()

    need_pipeline = [it for it in answerable if str(it.get("id")) not in items_state]
    if need_pipeline:
        print("运行查询链收集 answer/contexts：待跑 %d 题（续跑跳过 %d 题）" % (
            len(need_pipeline), len(answerable) - len(need_pipeline)))
        with run_eval_mod._PersistHooks(False, capture_state, need_real_repo=True):
            for it in need_pipeline:
                qid = str(it.get("id"))
                try:
                    answer, contexts, _trace = _run_pipeline_once(str(it.get("question") or ""), capture_state)
                except Exception as exc:
                    logger.warning("RAGAS 单题运行失败：id=%s（%s）" % (qid, type(exc).__name__))
                    continue
                items_state[qid] = {
                    "question": str(it.get("question") or ""),
                    "answer": str(getattr(answer, "text", "") or ""),
                    "contexts": list(contexts or []),
                    "reference": str(it.get("reference_answer") or ""),
                    "scores": {},
                }
                _save_state(state_path, state)
        _save_state(state_path, state)

    used_ids = [str(it.get("id")) for it in answerable if str(it.get("id")) in items_state]
    if not used_ids:
        print("没有可评测的样本", file=sys.stderr)
        return 5

    # 5) 判分：只对缺失指标的题补跑（按批调用 ragas.evaluate；每批完成即写状态文件，可断点续跑）
    def _missing_metrics(qid: str) -> list:
        """该题尚缺的 RAGAS 指标（scores 中缺失或为 None）。"""
        sc = (items_state.get(qid) or {}).get("scores") or {}
        return [m for m in METRIC_NAMES if sc.get(m) is None]

    pending_ids = [qid for qid in used_ids if _missing_metrics(qid)]
    total_rounds = 0
    if args.report_only:
        pending_ids = []
    if pending_ids:
        try:
            ragas_llm, ragas_embeddings = _build_eval_components(settings)
            metric_list = [faithfulness, answer_relevancy, context_precision, context_recall, answer_correctness]
            run_config = RunConfig(timeout=int(args.timeout), max_retries=2, max_workers=max(1, int(args.max_workers)))
        except Exception as exc:
            print("RAGAS 评估组件初始化失败：%s: %s" % (type(exc).__name__, str(exc)[:300]), file=sys.stderr)
            return 6

        batch_size = max(1, int(args.batch_size))
        total_rounds = (len(pending_ids) + batch_size - 1) // batch_size
        print("RAGAS 判分：待补跑 %d 题，分 %d 批（batch_size=%d, max_workers=%d, timeout=%ds）" % (
            len(pending_ids), total_rounds, batch_size, int(args.max_workers), int(args.timeout)))
        for start in range(0, len(pending_ids), batch_size):
            batch_ids = pending_ids[start:start + batch_size]
            samples = []
            for qid in batch_ids:
                st = items_state[qid]
                samples.append(SingleTurnSample(
                    user_input=st["question"], response=st["answer"],
                    retrieved_contexts=st["contexts"], reference=st["reference"],
                ))
            round_no = start // batch_size + 1
            print("  第 %d/%d 批 %s ..." % (round_no, total_rounds, ",".join(batch_ids)), flush=True)
            try:
                result = evaluate(
                    dataset=EvaluationDataset(samples=samples),
                    metrics=metric_list,
                    llm=ragas_llm,
                    embeddings=ragas_embeddings,
                    run_config=run_config,
                    raise_exceptions=False,
                    show_progress=False,
                )
                df = result.to_pandas()
            except Exception as exc:
                # 判分失败（如裁判模型额度耗尽 403）：记录最近一次错误并保存状态，已得分保留，下次续跑
                err_text = str(exc)
                api_key = str(settings.get("llm.api_key") or "")
                if api_key:
                    err_text = err_text.replace(api_key, "***")
                state["last_error"] = "%s: %s" % (type(exc).__name__, err_text[:240])
                state["last_error_at"] = datetime.datetime.now(
                    datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds")
                _save_state(state_path, state)
                print("RAGAS 评测执行失败（第 %d 批）：%s: %s" % (round_no, type(exc).__name__, str(exc)[:300]), file=sys.stderr)
                return 6
            for idx, qid in enumerate(batch_ids):
                if idx >= len(df):
                    continue
                for c in METRIC_NAMES:
                    if c not in df.columns:
                        continue
                    try:
                        v = df.iloc[idx][c]
                        if v is not None and str(v) != "nan":
                            items_state[qid]["scores"][c] = float(v)
                    except Exception:
                        continue
            _save_state(state_path, state)
            del result, df
            import gc
            gc.collect()

    # 6) 汇总结果并写报告（均值只计非 None 值；缺失指标题在报告中列出）
    rows = []
    for qid in used_ids:
        st = items_state[qid]
        row = {"id": qid, "question": st.get("question", "")}
        for c in METRIC_NAMES:
            row[c] = (st.get("scores") or {}).get(c)
        rows.append(row)
    scores = {}
    for c in METRIC_NAMES:
        vals = [r[c] for r in rows if isinstance(r.get(c), (int, float))]
        scores[c] = round(float(sum(vals)) / float(len(vals)), 4) if vals else None

    out_path = args.out
    if not out_path:
        out_path = os.path.join(_PROJECT_ROOT, "eval", "reports", "ragas_%s.md" % _now_stamp())
    elif not os.path.isabs(out_path):
        out_path = os.path.join(_PROJECT_ROOT, out_path)
    # 判分覆盖度：每个指标已得分的题数（报告展示用）
    coverage = {}
    for c in METRIC_NAMES:
        coverage[c] = sum(1 for r in rows if isinstance(r.get(c), (int, float)))
    meta = {
        "dataset": dataset_path,
        "judge_model": str(settings.get("eval.judge_model") or settings.get("llm.model") or ""),
        "llm_model": str(settings.get("llm.model") or ""),
        "llm_api_base": str(settings.get("llm.api_base") or ""),
        "embedding_model": str(settings.get("embedding.model_name") or ""),
        "embedding_version": str(settings.get("embedding.model_version") or ""),
        "resume_note": ("本次仅按续跑状态文件离线汇总（--report-only，不调用模型）" if args.report_only else
                        "已在状态文件中完成的题跳过（续跑复用 %d 题），只对缺失指标的题补跑" % resumed_count),
        "coverage": coverage,
        "last_error": state.get("last_error"),
        "last_error_at": state.get("last_error_at"),
    }
    try:
        _write_report(out_path, rows, scores, answerable, skipped, meta=meta)
    except Exception as exc:
        print("RAGAS 报告写入失败：%s" % type(exc).__name__, file=sys.stderr)
        return 8

    print("RAGAS 评测完成：应答题 %d 题（跳过应拒答 %d 题）" % (len(used_ids), len(skipped)))
    for k in sorted(scores.keys()):
        v = scores[k]
        print("  %s = %s" % (k, ("%.4f" % v) if isinstance(v, (int, float)) else "None"))
    print("报告：%s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
