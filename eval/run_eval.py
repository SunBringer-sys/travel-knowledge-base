# -*- coding: utf-8 -*-
"""评测与回归命令行脚本（模块 9 · 评测与回归，P1 可延后）。

职责（模块 9 SPEC v1.1 §4.2 / §4.3 / §5）：
  1. 读取配置（rag/infra/config.py）与评测集 JSONL（字段/枚举/id 唯一校验，非法则退出码非 0）；
  2. 逐题构造 Query 调用模块 7 `query_pipeline.ask(query, callbacks=None, record_id=..., trace_id=...)`
     （不直接调内部组件）；单题异常标记 failed=true、不中断全量；
  3. 收集 Trace / QaRecord / MissedQuestion：
       - `--persist=false`（默认，T7）：经依赖注入把 `infra/doc_store.py`、`infra/biz_repo.py`
         替换为内存捕获器（不写 MongoDB/SQLite）；读方法仍透传真实 biz_repo；
       - `--persist=true`：使用真实 doc_store / biz_repo 落库，同时包一层捕获代理收集；
  4. 调 `rag.components.evaluator.Evaluator.evaluate(items, results)` 计算三层指标与坏例；
  5. 写 Markdown + JSON 报告到 `--out`（默认 eval/reports/eval_YYYYMMDD_HHMMSS.md 同名 .json）；
     `--baseline` 读取上一份 .json 输出逐指标 Δ 并对比配置快照（差异 >1 项提醒“非单变量对比”）；
  6. 打印摘要；退出码：运行完成 0（含部分题 failed），脚本级错误非 0。

边界：只引用不改业务链；不自动修改任何配置（阈值校准只出报告，T9）；不引入第三方框架。
`--mock` 模式用假 ask 与假判分器跑通脚本与报告生成（不连真实 Milvus/MongoDB/LLM/网络）。
"""
import argparse
import datetime
import json
import os
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

# 把项目根目录加入 sys.path（保证从项目根 `python eval/run_eval.py` 可直接 import rag.*）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from rag.components.evaluator import Evaluator  # noqa: E402
from rag.contracts.models import (  # noqa: E402
    Answer,
    Chunk,
    ContextBlock,
    ScoredChunk,
    Trace,
    TraceEvent,
)
from rag.orchestration import query_pipeline  # noqa: E402
from rag.infra import biz_repo as biz_repo_mod  # noqa: E402
from rag.infra import doc_store as doc_store_mod  # noqa: E402
from rag.infra.config import Settings, load_settings, set_settings  # noqa: E402
from rag.infra.logging import get_logger, setup_logging  # noqa: E402

logger = get_logger("run_eval")

# 评测集字段枚举（SPEC §3.1；不新增取值）
DATASET_CATEGORIES = ("transport", "attraction", "route", "food", "hotel", "no_answer", "out_of_scope")
DATASET_QUESTION_TYPES = ("simple", "complex", "multi_hop", "no_answer", "out_of_scope")
REQUIRED_FIELDS = ("id", "question", "gold_chunk_ids", "expected_abstain", "category", "question_type", "version")
OPTIONAL_FIELDS = ("reference_answer", "notes")
DATASET_VERSION = "v1"

# 默认报告路径（SPEC T8：eval/reports/eval_YYYYMMDD_HHMMSS.md + 同名 .json）
DEFAULT_DATASET = os.path.join("eval", "dataset", "travel_eval_v1.jsonl")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = datetime.timezone(datetime.timedelta(hours=8))


def _now_iso() -> str:
    """当前时间（ISO 8601 +08:00，秒级精度）。"""
    return datetime.datetime.now(_CST).isoformat(timespec="seconds")


def _stamp() -> str:
    """报告文件名时间戳：YYYYMMDD_HHMMSS。"""
    return datetime.datetime.now(_CST).strftime("%Y%m%d_%H%M%S")


# ===========================================================================
# 评测集读取与校验（SPEC §3.1 / §5.2）
# ===========================================================================
def load_dataset(path: str) -> tuple:
    """读取并校验评测集 JSONL → (items, dataset_version)。

    校验：每行合法 JSON 对象、必填字段齐全、id 唯一、category/question_type 枚举合法、
    gold_chunk_ids 为字符串列表、expected_abstain 为布尔、question 非空。
    校验失败抛 ValueError（脚本级错误，退出码非 0）。
    """
    if not path or not os.path.isfile(path):
        raise ValueError("评测集文件不存在：%s" % path)
    items = []
    seen_ids = set()
    version = ""
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            raw = line.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except Exception as exc:
                raise ValueError("第 %d 行不是合法 JSON：%s" % (lineno, type(exc).__name__))
            if not isinstance(item, dict):
                raise ValueError("第 %d 行必须为 JSON 对象" % lineno)
            for field in REQUIRED_FIELDS:
                if field not in item:
                    raise ValueError("第 %d 行缺少字段：%s" % (lineno, field))
            item_id = str(item.get("id") or "").strip()
            if not item_id:
                raise ValueError("第 %d 行 id 不能为空" % lineno)
            if item_id in seen_ids:
                raise ValueError("第 %d 行 id 重复：%s" % (lineno, item_id))
            seen_ids.add(item_id)
            if not str(item.get("question") or "").strip():
                raise ValueError("第 %d 行 question 不能为空（id=%s）" % (lineno, item_id))
            category = str(item.get("category") or "")
            if category not in DATASET_CATEGORIES:
                raise ValueError("第 %d 行 category 非法：%s（允许：%s）" % (
                    lineno, category, "/".join(DATASET_CATEGORIES)))
            qtype = str(item.get("question_type") or "")
            if qtype not in DATASET_QUESTION_TYPES:
                raise ValueError("第 %d 行 question_type 非法：%s（允许：%s）" % (
                    lineno, qtype, "/".join(DATASET_QUESTION_TYPES)))
            gold = item.get("gold_chunk_ids")
            if not isinstance(gold, list) or any(not isinstance(x, str) for x in gold):
                raise ValueError("第 %d 行 gold_chunk_ids 必须为字符串列表（id=%s）" % (lineno, item_id))
            if not isinstance(item.get("expected_abstain"), bool):
                raise ValueError("第 %d 行 expected_abstain 必须为布尔值（id=%s）" % (lineno, item_id))
            item_version = str(item.get("version") or "")
            if not item_version:
                raise ValueError("第 %d 行 version 不能为空（id=%s）" % (lineno, item_id))
            if version and item_version != version:
                raise ValueError("第 %d 行 version 不一致：%s ≠ %s" % (lineno, item_version, version))
            version = item_version
            items.append(item)
    if not items:
        raise ValueError("评测集为空：%s" % path)
    return items, version


# ===========================================================================
# 依赖注入替换：doc_store / biz_repo 捕获器（--persist=false 不写库；true 落库并收集）
# ===========================================================================
class _CaptureState:
    """捕获收集状态（按线程隔离，支持 --concurrency>1）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._qa_by_thread: dict = {}
        self._trace_by_thread: dict = {}
        self._missed_by_thread: dict = {}
        self.missed_visible = {}

    def add_qa(self, record: dict) -> None:
        """记录一条 QaRecord 到当前线程桶。"""
        with self._lock:
            self._qa_by_thread.setdefault(threading.get_ident(), []).append(record)

    def add_trace(self, trace) -> None:
        """记录一条 Trace 到当前线程桶。"""
        with self._lock:
            self._trace_by_thread.setdefault(threading.get_ident(), []).append(trace)

    def add_missed(self, row: dict) -> None:
        """记录一条 MissedQuestion 到当前线程桶。"""
        with self._lock:
            self._missed_by_thread.setdefault(threading.get_ident(), []).append(row)

    def drain_current_thread(self) -> dict:
        """取出并清空当前线程的捕获记录（每条题目调用一次）。"""
        tid = threading.get_ident()
        with self._lock:
            return {
                "qa_records": list(self._qa_by_thread.pop(tid, []) or []),
                "traces": list(self._trace_by_thread.pop(tid, []) or []),
                "missed": list(self._missed_by_thread.pop(tid, []) or []),
            }


class _MemoryDocStore:
    """内存版文档库捕获器（--persist=false）：save_* 只记录不写 MongoDB。"""

    def __init__(self, state: _CaptureState):
        self._state = state

    def save_qa_record(self, record) -> None:
        """记录 QaRecord（不写库）。"""
        self._state.add_qa(dict(record) if isinstance(record, dict) else record)

    def save_trace(self, trace) -> None:
        """记录 Trace（不写库）。"""
        self._state.add_trace(trace)


class _CaptureDocStore:
    """真实文档库捕获代理（--persist=true）：先落库再记录（写失败上抛，与真实行为一致）。"""

    def __init__(self, real: object, state: _CaptureState):
        self._real = real
        self._state = state

    def save_qa_record(self, record) -> None:
        """调用真实 save_qa_record 并记录。"""
        self._real.save_qa_record(record)
        self._state.add_qa(dict(record) if isinstance(record, dict) else record)

    def save_trace(self, trace) -> None:
        """调用真实 save_trace 并记录。"""
        self._real.save_trace(trace)
        self._state.add_trace(trace)

    def __getattr__(self, name):
        """其它属性透传给真实文档库。"""
        return getattr(self._real, name)


class _RepoProxy:
    """业务库仓储代理：读方法透传真实仓储；create_missed_question 按 persist 决定是否落库并记录。

    persist=false 且 mock=true 时不加载真实仓储（real=None）：所有写入只记录到内存，
    读方法在 mock 模式下不会被调用（mock 版 ask 不读业务库）。
    """

    def __init__(self, real: object, state: _CaptureState, persist: bool):
        self._real = real
        self._state = state
        self._persist = bool(persist)

    def create_missed_question(self, row) -> dict:
        """记录 MissedQuestion；persist=true 时调用真实写入并返回其结果，否则只记录不写 SQLite。"""
        self._state.add_missed(dict(row) if isinstance(row, dict) else row)
        if self._persist and self._real is not None:
            return self._real.create_missed_question(row)
        return dict(row) if isinstance(row, dict) else row

    def __getattr__(self, name):
        """其它方法/属性透传给真实业务库仓储（读方法透传）。"""
        if self._real is None:
            raise AttributeError("业务库未加载（mock 模式）：%s" % name)
        return getattr(self._real, name)


class _PersistHooks:
    """上下文管理器：设置 doc_store/biz_repo 捕获器，结束后恢复原状（依赖注入替换，不改 infra）。"""

    def __init__(self, persist: bool, state: _CaptureState, need_real_repo: bool = True):
        self._persist = bool(persist)
        self._state = state
        self._need_real_repo = bool(need_real_repo)
        self._prev_doc = None
        self._prev_repo = None

    def __enter__(self):
        # 记录原对象以便复原（_doc_store/_repo 为模块级单例槽位；None 表示懒加载）
        self._prev_doc = getattr(doc_store_mod, "_doc_store", None)
        self._prev_repo = getattr(biz_repo_mod, "_repo", None)
        if self._persist:
            # --persist=true：真实 doc_store / biz_repo 落库，同时包一层捕获代理
            real_doc = doc_store_mod.get_doc_store()
            real_repo = biz_repo_mod.get_biz_repo()
            doc_store_mod.set_doc_store(_CaptureDocStore(real_doc, self._state))
            biz_repo_mod.set_biz_repo(_RepoProxy(real_repo, self._state, True))
            return self
        # --persist=false（默认）：内存捕获器，不写 MongoDB/SQLite
        doc_store_mod.set_doc_store(_MemoryDocStore(self._state))
        real_repo = biz_repo_mod.get_biz_repo() if self._need_real_repo else None
        biz_repo_mod.set_biz_repo(_RepoProxy(real_repo, self._state, False))
        return self

    def __exit__(self, exc_type, exc, tb):
        # 复原：恢复进入前的对象（None 时回到懒加载，相当于 reset_*_for_tests 的语义）
        doc_store_mod.set_doc_store(self._prev_doc)
        biz_repo_mod.set_biz_repo(self._prev_repo)
        return False


# ===========================================================================
# 运行单题与 mock 实现
# ===========================================================================
def _run_one(item: dict, mock: bool, mock_map: dict) -> dict:
    """运行单题：构造 Query → 调 query_pipeline.ask（mock 时用假 ask）→ 返回结果快照。"""
    item_id = str(item.get("id") or "")
    question = str(item.get("question") or "")
    trace_id = "trc_eval_" + uuid.uuid4().hex[:12]
    record_id = "qa_eval_" + uuid.uuid4().hex[:12]
    from rag.contracts.models import Query

    query = Query(text=question, session_id=str(uuid.uuid4()), user_id="anonymous", acl=["public"])
    failed = False
    result = None
    try:
        if mock:
            result = _mock_ask(mock_map)(query, None, record_id=record_id, trace_id=trace_id)
        else:
            result = query_pipeline.ask(query, None, record_id=record_id, trace_id=trace_id)
    except Exception as exc:
        # 单题异常：标记 failed，不中断全量
        logger.warning("评测单题运行异常：id=%s（%s）" % (item_id, type(exc).__name__))
        failed = True
    if result is not None and getattr(result, "error", None):
        failed = True
    captured = _CAPTURE_STATE.drain_current_thread()
    trace = None
    if captured["traces"]:
        trace = captured["traces"][-1]
    qa_record = None
    if captured["qa_records"]:
        qa_record = captured["qa_records"][-1]
    missed = None
    if captured["missed"]:
        missed = captured["missed"][-1]
    answer = getattr(result, "answer", None) if result is not None else None
    if answer is None:
        answer = Answer(text="", citations=[], abstained=True, trace_id=trace_id)
    return {
        "id": item_id,
        "answer": answer,
        "trace": trace,
        "qa_record": qa_record,
        "missed_question": missed,
        "failed": bool(failed),
        "trace_id": trace_id,
        "record_id": record_id,
    }


def _mock_ask(mock_map: dict):
    """构造 mock 版 query_pipeline.ask（不连真实 Milvus/Mongo/LLM；写捕获器产生 Trace/QaRecord/MissedQuestion）。"""

    def _fake_ask(query, callbacks=None, *, record_id="", trace_id=""):
        item = mock_map.get(str(getattr(query, "text", "") or ""), {})
        gold = [str(x) for x in (item.get("gold_chunk_ids") or []) if str(x)]
        expected_abstain = bool(item.get("expected_abstain", False))
        abstained = expected_abstain
        # 模拟 8 步 Trace：context 输出金标准块（应答题）或空块（应拒答）
        contexts = []
        if gold and not abstained:
            for idx, cid in enumerate(gold[:5], start=1):
                contexts.append(ContextBlock(cid=idx, text="占位证据：%s" % cid,
                                             origin="占位资料 › 占位章节 › 第 1 行", chunk_id=cid))
        fused = [ScoredChunk(chunk=Chunk(chunk_id=cid, doc_id="mat_mock", breadcrumb="占位资料",
                                         text="占位证据：%s" % cid, metadata={}), score=0.032, source="fused", rank=i)
                 for i, cid in enumerate(gold[:20], start=1)]
        events = [
            TraceEvent(step="rewrite", input={}, output={"subs": []}, elapsed_ms=1, error=None),
            TraceEvent(step="route", input={}, output={"route_plan": {"strategy": "retrieve"}}, elapsed_ms=1, error=None),
            TraceEvent(step="recall:dense", input={}, output={"results": []}, elapsed_ms=1, error=None),
            TraceEvent(step="recall:sparse", input={}, output={"results": []}, elapsed_ms=1, error=None),
            TraceEvent(step="fuse", input={}, output={"fused": [_scored_to_dict(s) for s in fused]}, elapsed_ms=1, error=None),
            TraceEvent(step="rerank", input={}, output={"ranked": [_scored_to_dict(s) for s in fused[:5]], "skipped": True}, elapsed_ms=1, error=None),
            TraceEvent(step="context", input={}, output={"blocks": [b.__dict__ for b in contexts]}, elapsed_ms=1, error=None),
            TraceEvent(step="generate", input={}, output={"answer": {"text": ""}}, elapsed_ms=1, error=None),
        ]
        trace = Trace(trace_id=trace_id, query=str(getattr(query, "text", "") or ""),
                      events=events, created_at=_now_iso())
        if abstained:
            msg = {"type": "资料不足",
                   "text": "未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。"}
            answer = Answer(text=msg["text"], citations=[], abstained=True, trace_id=trace_id)
            missed_row = {
                "missed_id": "missed_" + uuid.uuid4().hex[:12],
                "qa_record_id": record_id, "question": str(getattr(query, "text", "") or ""),
                "reason_type": "资料不足", "missing_info": msg["text"],
                "category_code": None, "asked_at": _now_iso(), "created_at": _now_iso(),
            }
            biz_repo_mod.get_biz_repo().create_missed_question(missed_row)
            message = msg
        else:
            parts = ["%s [%d]。" % (str(getattr(query, "text", "") or "")[:10], b.cid) for b in contexts]
            text = "".join(parts) or "占位回答（无证据）。"
            answer = Answer(text=text, citations=[[b.cid, b.origin] for b in contexts],
                            abstained=False, trace_id=trace_id)
            message = None
        qa_record = {
            "record_id": record_id, "question": str(getattr(query, "text", "") or ""),
            "query": {"text": str(getattr(query, "text", "") or ""), "session_id": getattr(query, "session_id", ""),
                      "user_id": "anonymous", "acl": ["public"]},
            "answer": {"text": answer.text, "citations": [list(c) for c in answer.citations],
                       "abstained": answer.abstained, "trace_id": trace_id},
            "hit_material": bool(contexts), "citation_count": len(answer.citations),
            "trace_id": trace_id, "asked_at": _now_iso(), "created_at": _now_iso(),
        }
        doc_store_mod.get_doc_store().save_qa_record(qa_record)
        doc_store_mod.get_doc_store().save_trace(trace)
        return query_pipeline.QueryResult(
            answer=answer, abstained=answer.abstained, hit_material=bool(contexts),
            citations_detail=[{"cid": b.cid, "origin": b.origin, "chunk_id": b.chunk_id,
                               "material_title": "占位资料", "unit_title": "占位知识单元", "text": b.text}
                              for b in contexts],
            message=message, persisted=True, trace_id=trace_id, record_id=record_id,
            strategy="retrieve", cached=False, error=None,
        )

    return _fake_ask


def _scored_to_dict(scored: ScoredChunk) -> dict:
    """把 ScoredChunk 转为 dict（mock Trace 的 output 用）。"""
    return {
        "chunk": {"chunk_id": scored.chunk.chunk_id, "doc_id": scored.chunk.doc_id,
                  "breadcrumb": scored.chunk.breadcrumb, "text": scored.chunk.text, "metadata": {}},
        "score": scored.score, "source": scored.source, "rank": scored.rank,
    }


class _MockJudge:
    """mock 判分器：返回固定分数（不做真实 LLM 调用；--mock 模式用）。"""

    def score(self, item, payload):
        """返回固定判分（忠实度/正确率/完整性均 0.9；引用由规则兜底）。"""
        return {
            "faithfulness": 0.9,
            "answer_correctness": 0.9,
            "answer_completeness": 0.85,
        }


_CAPTURE_STATE = _CaptureState()


# ===========================================================================
# 报告（SPEC §4.3 / §5.4）
# ===========================================================================
def _config_snapshot(settings: Settings) -> dict:
    """配置快照（密钥类打码）：含 abstain/retrieval/rewrite/rerank/embedding/llm/eval 等关键项。"""
    keys = [
        "abstain.threshold", "abstain.score_source",
        "retrieval.k_per_lane", "retrieval.top_n", "retrieval.token_budget", "retrieval.rrf_k",
        "rewrite.enabled", "rerank.enabled",
        "embedding.model_name", "embedding.model_version",
        "llm.provider", "llm.model",
        "eval.judge_model", "eval.top_k_list", "eval.judge_temperature", "eval.concurrency",
        "eval.sample_ratio",
    ]
    full = settings.as_dict(mask_secrets=True)
    snapshot = {}
    for key in keys:
        snapshot[key] = full.get(key, settings.get(key))
    return snapshot


def _fmt(value) -> str:
    """报告表格数值格式化（None → “—”；float 保留 4 位）。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return "%.4f" % value
    if isinstance(value, list):
        return ", ".join(str(x) for x in value)
    return str(value)


def _delta(current, base):
    """逐指标 Δ（本次 − 基线）；任一缺失返回 None。"""
    if base is None or current is None:
        return None
    try:
        return round(float(current) - float(base), 4)
    except (TypeError, ValueError):
        return None


def _fmt_delta(d):
    """Δ 格式化（正数带 +）。"""
    if d is None:
        return "—"
    return ("%+.4f" % d)


def _config_diff(cur: dict, base: dict) -> list:
    """对比两份配置快照，返回差异项键列表。"""
    diff = []
    for key in sorted(set(cur.keys()) | set(base.keys())):
        if cur.get(key) != base.get(key):
            diff.append(key)
    return diff


def build_report_meta(dataset_path: str, dataset_version: str, counts: dict, persist: bool, mock: bool) -> dict:
    """构造报告元信息（运行时间、数据集、评测模式）。"""
    return {
        "run_at": _now_iso(),
        "dataset": os.path.basename(dataset_path),
        "dataset_version": dataset_version,
        "counts": counts,
        "mode": {"persist": bool(persist), "mock": bool(mock)},
    }


def build_report(dataset_path: str, dataset_version: str, metrics: dict, config_snapshot: dict,
                 persist: bool, mock: bool, baseline: dict = None, baseline_path: str = None,
                 failed_ids: list = None) -> dict:
    """组装 JSON 报告（与 .md 同内容的结构化数据）。"""
    counts = metrics.get("counts", {})
    baseline_metrics = None
    config_diff = []
    if baseline:
        baseline_metrics = baseline.get("metrics")
        config_diff = _config_diff(config_snapshot, baseline.get("config_snapshot") or {})
    # 端到端人工抽检（T5 默认口径（待确认）：默认抽检 20 题或全量 20%，待人工填写）
    total_evaluated = int(counts.get("evaluated") or 0)
    sample_size = min(20, max(0, total_evaluated)) if total_evaluated else 0
    human_check = {
        "sample_size": sample_size,
        "sample_rule": "默认抽检 20 题（或全量 20%，取小）",
        "pass_rate": None,
        "status": "待人工抽检填写（默认口径（待确认））",
        "note": "由人工按答案可用、引用正确、拒答得当判定；本脚本不调模型",
    }
    conclusions = _build_conclusions(metrics, baseline_metrics)
    return {
        "meta": build_report_meta(dataset_path, dataset_version, counts, persist, mock),
        "config_snapshot": config_snapshot,
        "metrics": metrics,
        "baseline": {
            "path": baseline_path,
            "metrics": baseline_metrics,
            "config_diff": config_diff,
            "single_variable_warning": ("非单变量对比：配置快照差异 %d 项（%s）" % (
                len(config_diff), ", ".join(config_diff))) if len(config_diff) > 1 else None,
        },
        "failed_ids": list(failed_ids or []),
        "e2e_manual_check": human_check,
        "conclusions": conclusions,
    }


def _build_conclusions(metrics: dict, baseline_metrics: dict = None) -> list:
    """根据指标自动生成“结论与下一步”提示（不改配置，只提示人工校准）。"""
    retrieval = metrics.get("retrieval") or {}
    abstain = metrics.get("abstain_detail") or {}
    bad_cases = metrics.get("bad_cases") or []
    lines = []
    layers = {}
    for case in bad_cases:
        layer = str(case.get("layer") or "")
        layers[layer] = layers.get(layer, 0) + 1
    if layers:
        lines.append("坏例归因分布：%s（详见坏例清单）" % "，".join(
            "%s=%d" % (k, layers[k]) for k in sorted(layers)))
    else:
        lines.append("本次未归因出坏例（或全部指标达标）")
    lines.append("拒答正确率 %.4f，误拒 %d 题、漏拒 %d 题：阈值/score_source 校准由人工据报告调整并回写 Spec（脚本不改配置）" % (
        float(abstain.get("abstain_accuracy") or 0.0),
        int(abstain.get("false_reject") or 0), int(abstain.get("missed_reject") or 0)))
    if baseline_metrics:
        lines.append("已对比基线：请确认两次运行只改动一个变量（配置快照差异 >1 项时报告会提醒）")
    else:
        lines.append("未提供 --baseline：下次对比请用 --baseline 指定本次 .json 报告")
    lines.append("检索层 Recall@5=%.4f / MRR=%.4f：偏低的指标优先回查分块/嵌入/融合/重排环节" % (
        float(retrieval.get("recall_at_5") or 0.0), float(retrieval.get("mrr") or 0.0)))
    return lines


def render_markdown(report: dict) -> str:
    """把报告 dict 渲染为 Markdown（结构按 SPEC §4.3）。"""
    meta = report["meta"]
    counts = meta.get("counts") or {}
    metrics = report["metrics"]
    baseline = report.get("baseline") or {}
    base = baseline.get("metrics") or {}
    lines = []
    lines.append("# 旅游知识库评测报告")
    lines.append("- 运行时间：%s" % meta.get("run_at"))
    lines.append("- 数据集：%s（版本 %s，共 %d 题，已评测 %d 题，失败 %d 题）" % (
        meta.get("dataset"), meta.get("dataset_version"),
        int(counts.get("total") or 0), int(counts.get("evaluated") or 0), int(counts.get("failed") or 0)))
    lines.append("- 评测模式：--persist=%s；--mock=%s" % (
        _fmt(meta["mode"]["persist"]).lower(), _fmt(meta["mode"]["mock"]).lower()))
    if report.get("failed_ids"):
        lines.append("- 失败题号：%s" % ", ".join(str(x) for x in report["failed_ids"]))
    warning = baseline.get("single_variable_warning")
    if warning:
        lines.append("- ⚠ %s" % warning)
    if baseline.get("path"):
        lines.append("- 基线：%s" % baseline.get("path"))

    lines.append("")
    lines.append("## 配置快照")
    lines.append("| 配置项 | 值 |")
    lines.append("| ------ | --- |")
    for key in sorted((report.get("config_snapshot") or {}).keys()):
        lines.append("| %s | %s |" % (key, _fmt(report["config_snapshot"][key])))

    lines.append("")
    lines.append("## 与课件 RAGAS 指标口径对应")
    lines.append("| 课件 RAGAS 指标 | 本项目指标 | 对应/差异说明 |")
    lines.append("| --------------- | ---------- | ------------- |")
    lines.append("| Faithfulness（忠实度） | faithfulness | 同一含义：答案陈述能否被上下文证据支撑；本项目由 LLM-as-judge（eval/prompts/judge.md 评分量表）打分（0~1），课件 RAGAS 为 LLM 拆句 NLI 判定 |")
    lines.append("| Answer Relevancy / Answer Correctness | answer_correctness | 本项目与 reference_answer 比对关键结论是否一致（LLM-as-judge）；课件 RAGAS 的 Answer Relevancy 只看与问题相关性、Answer Correctness 与参考答案对齐（embedding+LLM）；本项目额外保留 answer_completeness 衡量要点与适用条件完整度 |")
    lines.append("| Context Precision | Precision@5 | 前 5 个上下文中金标准块占比（用 gold_chunk_ids 规则计算）；课件 RAGAS 由 LLM 判断上下文对参考答案的有用性并折合排序；本项目对 5 个已发布金标准块可精确判定 |")
    lines.append("| Context Recall | Recall@5 / Recall@20 | 金标准块被召回（context 前 5 / fuse（或 rerank）前 20）的比例（规则计算，空 gold 不计入分母）；课件 RAGAS 由 LLM 判断上下文是否覆盖 ground_truth 关键点 |")
    lines.append("| （无对应） | MRR / Hit@5 | 本项目额外输出排序指标（最先命中金标准块排名倒数 / 至少命中一个金标准块） |")
    lines.append("| （无对应） | citation_accuracy | 本项目额外用规则校验正文 [n] 与 ContextBlock/citations 一致性、越界、未使用引用 |")
    lines.append("| （无对应） | abstain_accuracy（含 should_abstain_total / actually_abstained / false_reject / missed_reject 等） | 本项目按硬规矩单独统计拒答正确率（不混入答案正确率），对应阈值设置环节；课件 RAGAS 无该指标 |")
    lines.append("")
    lines.append("> 说明：本项目检索层指标用人工核对的金标准块（gold_chunk_ids）规则计算，不用答案倒推；生成层指标由 LLM-as-judge（eval/prompts/judge.md）打分，可注入假判分器单测。")

    lines.append("")
    lines.append("## 三层指标")
    lines.append("### 检索层（用金标准块评估，k=5/20）")
    lines.append("| 指标 | 本次 | 基线 | Δ |")
    lines.append("| ---- | ---- | ---- | -- |")
    retrieval = metrics.get("retrieval") or {}
    base_ret = base.get("retrieval") or {}
    for label, key in [
        ("Recall@5", "recall_at_5"), ("Recall@20", "recall_at_20"),
        ("Precision@5", "precision_at_5"), ("MRR", "mrr"), ("Hit@5", "hit_at_5"),
    ]:
        cur_val = retrieval.get(key)
        base_val = base_ret.get(key)
        lines.append("| %s | %s | %s | %s |" % (
            label, _fmt(cur_val), _fmt(base_val), _fmt_delta(_delta(cur_val, base_val))))

    lines.append("")
    lines.append("### 生成层")
    lines.append("| 指标 | 本次 | 基线 | Δ |")
    lines.append("| ---- | ---- | ---- | -- |")
    generation = metrics.get("generation") or {}
    base_gen = base.get("generation") or {}
    for label, key in [
        ("忠实度（faithfulness）", "faithfulness"),
        ("答案正确率（answer_correctness）", "answer_correctness"),
        ("答案完整性（answer_completeness）", "answer_completeness"),
        ("引用准确率（citation_accuracy）", "citation_accuracy"),
    ]:
        cur_val = generation.get(key)
        base_val = base_gen.get(key)
        lines.append("| %s | %s | %s | %s |" % (
            label, _fmt(cur_val), _fmt(base_val), _fmt_delta(_delta(cur_val, base_val))))

    lines.append("")
    lines.append("### 拒答正确率（单独统计，不混入答案正确率）")
    lines.append("| 指标 | 本次 | 基线 | Δ |")
    lines.append("| ---- | ---- | ---- | -- |")
    abstain = metrics.get("abstain_detail") or {}
    base_abs = base.get("abstain_detail") or {}
    for label, key in [
        ("拒答正确率（abstain_accuracy）", "abstain_accuracy"),
        ("应拒答总数（should_abstain_total）", "should_abstain_total"),
        ("实际拒答（actually_abstained）", "actually_abstained"),
        ("该拒未拒（missed_reject）", "missed_reject"),
        ("不该拒却拒（false_reject）", "false_reject"),
        ("误拒率（false_reject_rate）", "false_reject_rate"),
        ("漏拒率（missed_reject_rate）", "missed_reject_rate"),
    ]:
        cur_val = abstain.get(key)
        base_val = base_abs.get(key)
        lines.append("| %s | %s | %s | %s |" % (
            label, _fmt(cur_val), _fmt(base_val), _fmt_delta(_delta(cur_val, base_val))))

    lines.append("")
    lines.append("### 端到端")
    hc = report.get("e2e_manual_check") or {}
    lines.append("| 人工抽检通过率 | %s（抽检 %s 题） | — | — |" % (
        _fmt(hc.get("pass_rate")), _fmt(hc.get("sample_size"))))
    lines.append("")
    lines.append("> %s：%s" % (hc.get("status"), hc.get("note")))

    lines.append("")
    lines.append("## 坏例清单")
    bad_cases = metrics.get("bad_cases") or []
    if not bad_cases:
        lines.append("（无）")
    else:
        # 展示层 layer 映射：内部 threshold → 报告展示 abstain（只影响报告展示文案，不改内部枚举）
        layer_label = {"threshold": "abstain"}
        lines.append("| 题号 | 问题 | 归因层 | 具体原因 |")
        lines.append("| ---- | ---- | ------ | -------- |")
        for case in bad_cases[:10]:
            layer = str(case.get("layer") or "")
            lines.append("| %s | %s | %s | %s |" % (
                str(case.get("id") or ""), str(case.get("question") or "").replace("|", "\\|"),
                layer_label.get(layer, layer), str(case.get("reason") or "").replace("|", "\\|")))
        if len(bad_cases) > 10:
            lines.append("")
            lines.append("（共 %d 条坏例，上表仅列前 10 条；完整清单见同名 .json 的 metrics.bad_cases）" % len(bad_cases))

    lines.append("")
    lines.append("## 结论与下一步")
    for line in report.get("conclusions") or []:
        lines.append("- %s" % line)
    lines.append("")
    return "\n".join(lines)


# ===========================================================================
# 命令行入口
# ===========================================================================
def _build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器（SPEC §4.2）。"""
    parser = argparse.ArgumentParser(description="旅游知识库评测与回归脚本（模块 9）")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help="评测集 JSONL 路径（默认 eval/dataset/travel_eval_v1.jsonl）")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 题（调试用）")
    parser.add_argument("--out", default=None, help="报告输出 .md 路径（默认 eval/reports/eval_YYYYMMDD_HHMMSS.md，同目录同名 .json）")
    parser.add_argument("--baseline", default=None, help="上一份报告 .json 路径（输出逐指标 Δ）")
    parser.add_argument("--persist", action="store_true", default=False, help="是否写入正式 QaRecord/Trace（默认 false，不写库）")
    parser.add_argument("--config", default=None, help="配置文件路径（可选）")
    parser.add_argument("--mock", action="store_true", default=False, help="mock 模式（假 ask/假判分，不调真实模型与存储）")
    parser.add_argument("--concurrency", type=int, default=None, help="并发评测题数（默认 eval.concurrency=1）")
    return parser


def main(argv=None) -> int:
    """脚本主入口：返回退出码（0 运行完成；非 0 脚本级错误）。"""
    parser = _build_parser()
    args = parser.parse_args(argv)

    # 1) 配置加载（--config 指定时按该路径加载；否则按默认优先级）
    try:
        settings = load_settings(config_path=args.config) if args.config else load_settings()
        set_settings(settings)
    except Exception as exc:
        print("配置加载失败：%s" % type(exc).__name__, file=sys.stderr)
        return 2

    # 日志（不打印密钥/完整提示词）
    try:
        setup_logging(log_path=str(settings.get("logging.path") or ""),
                      level=str(settings.get("logging.level") or "INFO"),
                      keep_days=settings.get_int("logging.keep_days", 7), module_name="eval")
    except Exception:
        pass

    # 2) 评测集读取与校验
    dataset_path = args.dataset
    if not os.path.isabs(dataset_path):
        dataset_path = os.path.join(_PROJECT_ROOT, dataset_path)
    try:
        items, dataset_version = load_dataset(dataset_path)
    except ValueError as exc:
        print("评测集校验失败：%s" % exc, file=sys.stderr)
        return 3
    if args.limit is not None:
        if args.limit <= 0:
            print("--limit 必须为正整数", file=sys.stderr)
            return 3
        items = items[:args.limit]

    # 3) 基线读取（可选）
    baseline = None
    baseline_path = None
    if args.baseline:
        baseline_path = args.baseline
        if not os.path.isabs(baseline_path):
            baseline_path = os.path.join(_PROJECT_ROOT, baseline_path)
        try:
            with open(baseline_path, "r", encoding="utf-8") as fh:
                baseline = json.load(fh)
            if not isinstance(baseline, dict):
                raise ValueError("基线不是 JSON 对象")
        except Exception as exc:
            print("基线报告读取失败：%s" % type(exc).__name__, file=sys.stderr)
            return 4

    # 并发度（默认 eval.concurrency=1；--concurrency 优先）
    concurrency = args.concurrency if args.concurrency is not None else settings.get_int("eval.concurrency", 1)
    if concurrency is None or int(concurrency) <= 0:
        concurrency = 1
    concurrency = int(concurrency)

    # 4) 逐题运行（依赖注入替换 doc_store/biz_repo 捕获）
    mock_map = {str(item.get("question") or ""): item for item in items}
    results = []
    failed_ids = []
    global _CAPTURE_STATE
    _CAPTURE_STATE = _CaptureState()
    state = _CAPTURE_STATE

    def _work(item):
        """单题任务（线程池或顺序调用）。"""
        res = _run_one(item, args.mock, mock_map)
        return res

    with _PersistHooks(args.persist, state, need_real_repo=not args.mock):
        if concurrency > 1:
            # 并发执行（默认口径（待确认）：按线程桶隔离捕获；不并发调用判分）
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                results = list(pool.map(_work, items))
        else:
            results = [_work(item) for item in items]

    for res in results:
        if res.get("failed"):
            failed_ids.append(res.get("id"))

    # 5) 计算指标（判分器可注入：mock 用固定判分器）
    evaluator = Evaluator(settings=settings, judge=_MockJudge() if args.mock else None)
    try:
        metrics = evaluator.evaluate(items, results)
    except Exception as exc:
        print("指标计算失败：%s" % type(exc).__name__, file=sys.stderr)
        return 5

    # 6) 写报告（.md + .json）
    out_md = args.out
    if not out_md:
        out_md = os.path.join(_PROJECT_ROOT, "eval", "reports", "eval_%s.md" % _stamp())
    elif not os.path.isabs(out_md):
        out_md = os.path.join(_PROJECT_ROOT, out_md)
    out_json = os.path.splitext(out_md)[0] + ".json"
    report = build_report(
        dataset_path=dataset_path, dataset_version=dataset_version, metrics=metrics,
        config_snapshot=_config_snapshot(settings), persist=args.persist, mock=args.mock,
        baseline=baseline, baseline_path=baseline_path, failed_ids=failed_ids,
    )
    try:
        os.makedirs(os.path.dirname(out_md) or ".", exist_ok=True)
        with open(out_md, "w", encoding="utf-8") as fh:
            fh.write(render_markdown(report))
        with open(out_json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    except Exception as exc:
        print("报告写入失败：%s" % type(exc).__name__, file=sys.stderr)
        return 6

    # 7) 打印摘要
    ret = metrics.get("retrieval") or {}
    gen = metrics.get("generation") or {}
    abstain = metrics.get("abstain_detail") or {}
    print("评测完成：共 %d 题，已评测 %d 题，失败 %d 题" % (
        int((metrics.get("counts") or {}).get("total") or 0),
        int((metrics.get("counts") or {}).get("evaluated") or 0),
        int((metrics.get("counts") or {}).get("failed") or 0)))
    print("检索层：Recall@5=%.4f Recall@20=%.4f Precision@5=%.4f MRR=%.4f Hit@5=%.4f" % (
        float(ret.get("recall_at_5") or 0), float(ret.get("recall_at_20") or 0),
        float(ret.get("precision_at_5") or 0), float(ret.get("mrr") or 0),
        float(ret.get("hit_at_5") or 0)))
    print("生成层：faithfulness=%.4f answer_correctness=%.4f answer_completeness=%.4f citation_accuracy=%.4f" % (
        float(gen.get("faithfulness") or 0), float(gen.get("answer_correctness") or 0),
        float(gen.get("answer_completeness") or 0), float(gen.get("citation_accuracy") or 0)))
    print("拒答：abstain_accuracy=%.4f false_reject=%d missed_reject=%d" % (
        float(abstain.get("abstain_accuracy") or 0), int(abstain.get("false_reject") or 0),
        int(abstain.get("missed_reject") or 0)))
    print("报告：%s" % out_md)
    print("JSON：%s" % out_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
