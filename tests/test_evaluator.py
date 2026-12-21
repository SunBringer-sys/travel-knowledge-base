# -*- coding: utf-8 -*-
"""评测器与评测脚本单测（模块 9 · tests/test_evaluator.py）。

不连真实 Milvus/MongoDB/MinIO/LLM/网络：喂假判分器与假 Trace/Answer/QaRecord 数据；
不修改任何业务链代码。
覆盖（模块 9 SPEC §7.2 / §7.3）：
  - 检索层：Recall@5/Recall@20、Precision@5、MRR、Hit@5（含空 gold 不计入分母）；
  - 生成层：忠实度/答案正确率/答案完整性/引用准确率（假判分器返回值）；
  - 拒答正确率单独统计：该拒就拒/该拒未拒/不该拒却拒/误拒率/漏拒率，不混入答案正确率；
  - 坏例归因 retrieval / rerank / generation / threshold 各构造例；
  - 失败题计入 counts.failed 且不中断；
  - 占位题（空 gold 且 expected_abstain=false）跳过；
  - 出参字段齐全（SPEC §3.3 形状）；
  - 判分器可注入（构造参数 / set_judge）；
  - run_eval --mock 冒烟（输出到 tmp_path，不污染仓库）。
"""
import json
import os
import sys

import pytest

from rag.components.evaluator import (
    BAD_CASE_LAYERS,
    Evaluator,
    rule_citation_accuracy,
)
from rag.contracts.models import (
    Answer,
    Chunk,
    ContextBlock,
    Query,
    ScoredChunk,
    Trace,
    TraceEvent,
)
from rag.infra.config import Settings, set_settings


# ======================================================================
# 假数据构造
# ======================================================================
class FakeJudge:
    """假判分器：按题号返回预设分数（记录调用次数）。"""

    def __init__(self, scores=None):
        # scores: {id: {faithfulness, answer_correctness, answer_completeness, citation_accuracy?}}
        self.scores = scores or {}
        self.calls = []

    def score(self, item, payload):
        """按条目 id 返回分数；缺省返回全 1.0。"""
        item_id = str(item.get("id") if isinstance(item, dict) else getattr(item, "id", ""))
        self.calls.append(item_id)
        preset = self.scores.get(item_id)
        if preset:
            return dict(preset)
        return {"faithfulness": 1.0, "answer_correctness": 1.0, "answer_completeness": 1.0}


def _item(item_id, gold=None, expected_abstain=False, question=None, category="transport",
          question_type="simple"):
    """构造评测条目 dict（字段按 SPEC §3.1）。"""
    return {
        "id": item_id,
        "question": question or ("问题 %s" % item_id),
        "reference_answer": "参考答案 %s" % item_id,
        "gold_chunk_ids": list(gold or []),
        "expected_abstain": bool(expected_abstain),
        "category": category,
        "question_type": question_type,
        "version": "v1",
        "notes": "",
    }


def _scored(chunk_id, rank=1, source="fused"):
    """构造 ScoredChunk。"""
    return ScoredChunk(
        chunk=Chunk(chunk_id=chunk_id, doc_id="mat_1", breadcrumb="资料 › 章节", text="片段 %s" % chunk_id,
                    metadata={}),
        score=1.0 / (60 + rank), source=source, rank=rank,
    )


def _trace(context_ids, fused_ids=None, ranked_ids=None):
    """构造含 context/fuse/rerank 步骤 output 的 Trace。"""
    fused_ids = list(fused_ids if fused_ids is not None else context_ids)
    ranked_ids = list(ranked_ids if ranked_ids is not None else fused_ids[:5])
    blocks = [
        ContextBlock(cid=idx, text="证据 %s" % cid, origin="资料 › 章节 › 第 %d 行" % idx, chunk_id=cid)
        for idx, cid in enumerate(context_ids, start=1)
    ]
    events = [
        TraceEvent(step="rewrite", input={}, output={"subs": []}, elapsed_ms=1, error=None),
        TraceEvent(step="route", input={}, output={"route_plan": {}}, elapsed_ms=1, error=None),
        TraceEvent(step="recall:dense", input={}, output={"results": []}, elapsed_ms=1, error=None),
        TraceEvent(step="recall:sparse", input={}, output={"results": []}, elapsed_ms=1, error=None),
        TraceEvent(step="fuse", input={},
                   output={"fused": [_scored_dict(s) for s in [_scored(c, i + 1) for i, c in enumerate(fused_ids)]]},
                   elapsed_ms=1, error=None),
        TraceEvent(step="rerank", input={},
                   output={"ranked": [_scored_dict(s) for s in [_scored(c, i + 1) for i, c in enumerate(ranked_ids)]],
                           "skipped": True},
                   elapsed_ms=1, error=None),
        TraceEvent(step="context", input={}, output={"blocks": [b.__dict__ for b in blocks]},
                   elapsed_ms=1, error=None),
        TraceEvent(step="generate", input={}, output={"answer": {}}, elapsed_ms=1, error=None),
    ]
    return Trace(trace_id="trc_1", query="q", events=events, created_at="2026-12-21T00:00:00+08:00")


def _scored_dict(scored):
    """把 ScoredChunk 转 dict（模拟 TraceEvent.output 的 JSON 结构）。"""
    return {
        "chunk": {"chunk_id": scored.chunk.chunk_id, "doc_id": scored.chunk.doc_id,
                  "breadcrumb": scored.chunk.breadcrumb, "text": scored.chunk.text, "metadata": {}},
        "score": scored.score, "source": scored.source, "rank": scored.rank,
    }


def _result(context_ids, fused_ids=None, ranked_ids=None, abstained=False, text=None, citations=None,
            failed=False):
    """构造单题运行结果快照 {answer, trace, qa_record, missed_question, failed}。"""
    blocks = [ContextBlock(cid=i + 1, text="证据 %s" % cid, origin="资料 › 章节 › 第 %d 行" % (i + 1), chunk_id=cid)
              for i, cid in enumerate(context_ids)]
    if text is None:
        text = "".join("证据 %d [%d]。" % (i + 1, i + 1) for i in range(len(blocks)))
    if citations is None:
        # 默认引用与 ContextBlock 一致
        if context_ids:
            citations = [[i + 1, "资料 › 章节 › 第 %d 行" % (i + 1)] for i in range(len(blocks))]
        else:
            citations = []
    answer = Answer(text=text, citations=citations, abstained=abstained, trace_id="trc_1")
    trace = _trace(context_ids, fused_ids=fused_ids, ranked_ids=ranked_ids)
    return {
        "answer": answer,
        "trace": trace,
        "qa_record": None,
        "missed_question": None,
        "failed": bool(failed),
    }


@pytest.fixture(autouse=True)
def _reset_settings():
    """每个用例前后重置默认配置，避免串扰。"""
    set_settings(Settings())
    yield
    set_settings(Settings())


# ======================================================================
# 检索层指标
# ======================================================================
def test_retrieval_metrics_basic():
    """Recall@5/20、Precision@5、MRR、Hit@5 按金标准块计算（含空 gold 不计入分母）。"""
    items = [
        _item("q1", gold=["c1", "c2"]),                # context 命中 c1（排名 1），gold 2 → recall 0.5
        _item("q2", gold=["c9"]),                      # context 无 c9，但 fused 前 20 有 c9（排名 3）
        _item("q3", gold=["c3"]),                      # context 排名 2 命中 c3
        _item("q4", gold=[], expected_abstain=True),   # 应拒答：空 gold 不计入检索层分母
    ]
    results = [
        _result(["c1", "c4"]),                         # q1：precision@5 = 1/5，MRR=1
        _result(["c5", "c6"], fused_ids=["c5", "c9", "c6"]),  # q2：context 未命中，Recall@20 命中 1/1，MRR=0
        _result(["c7", "c3"], fused_ids=["c7", "c3"]),  # q3：context 排名 2 → MRR=1/2，precision@5=1/5
        _result([], abstained=True),                   # q4：应拒答
    ]
    judge = FakeJudge()
    metrics = Evaluator(judge=judge).evaluate(items, results)
    ret = metrics["retrieval"]
    assert set(ret.keys()) == {"recall_at_5", "recall_at_20", "precision_at_5", "mrr", "hit_at_5"}
    # q1: 1/2, q2: context 0, q3: 1 → recall@5 = (0.5+0+1)/3
    assert abs(ret["recall_at_5"] - round((0.5 + 0.0 + 1.0) / 3.0, 4)) < 1e-4
    # recall@20: q1 1/2, q2 1/1, q3 1/1 → (0.5+1+1)/3
    assert abs(ret["recall_at_20"] - round((0.5 + 1.0 + 1.0) / 3.0, 4)) < 1e-4
    # precision@5: q1 1/5, q2 0, q3 1/5 → 0.1333
    assert abs(ret["precision_at_5"] - round((0.2 + 0.0 + 0.2) / 3.0, 4)) < 1e-4
    # MRR: 1 + 0 + 0.5 → 0.5
    assert abs(ret["mrr"] - round((1.0 + 0.0 + 0.5) / 3.0, 4)) < 1e-4
    # Hit@5: q1 1, q2 0, q3 1 → 0.6667
    assert abs(ret["hit_at_5"] - round(2.0 / 3.0, 4)) < 1e-4


def test_empty_gold_excluded_from_retrieval_denominator():
    """空 gold（应拒答题）不进入检索层分母：只有 1 题有效 gold 时指标等于该题值。"""
    items = [
        _item("q1", gold=["c1"]),
        _item("q2", gold=[], expected_abstain=True),
    ]
    results = [
        _result(["c1"]),
        _result([], abstained=True),
    ]
    ret = Evaluator(judge=FakeJudge()).evaluate(items, results)["retrieval"]
    assert ret["recall_at_5"] == 1.0 and ret["mrr"] == 1.0 and ret["hit_at_5"] == 1.0
    assert ret["precision_at_5"] == 0.2


# ======================================================================
# 生成层指标与判分器可注入
# ======================================================================
def test_generation_metrics_from_injected_judge():
    """生成层：假判分器分数进入 faithfulness/answer_correctness/answer_completeness；
    引用准确率由判分器（若返回）或规则校验决定。"""
    judge = FakeJudge({
        "q1": {"faithfulness": 0.8, "answer_correctness": 0.7, "answer_completeness": 0.6},
        "q2": {"faithfulness": 0.9, "answer_correctness": 0.85, "answer_completeness": 0.75,
               "citation_accuracy": 1.0},
    })
    items = [_item("q1", gold=["c1"]), _item("q2", gold=["c2"])]
    results = [_result(["c1"]), _result(["c2"])]
    evaluator = Evaluator()
    evaluator.set_judge(judge)   # 构造后注入亦可
    metrics = evaluator.evaluate(items, results)
    gen = metrics["generation"]
    assert set(gen.keys()) == {"faithfulness", "answer_correctness", "answer_completeness",
                               "citation_accuracy", "abstain_accuracy"}
    assert abs(gen["faithfulness"] - 0.85) < 1e-6
    assert abs(gen["answer_correctness"] - 0.775) < 1e-6
    assert abs(gen["answer_completeness"] - 0.675) < 1e-6
    assert gen["citation_accuracy"] == 1.0
    assert judge.calls == ["q1", "q2"]


def test_rule_citation_accuracy_detects_mismatch_and_out_of_range():
    """规则引用准确率：编号一致为 1.0；越界/未使用引用/错配逐项扣分。"""
    blocks = [
        {"cid": 1, "chunk_id": "c1", "text": "证据1", "origin": "o1"},
        {"cid": 2, "chunk_id": "c2", "text": "证据2", "origin": "o2"},
    ]
    good = Answer(text="回答 [1]。", citations=[[1, "o1"]], abstained=False)
    assert rule_citation_accuracy(good, blocks) == 1.0
    # 正文引用越界 [3]
    bad_num = Answer(text="回答 [1] [3]。", citations=[[1, "o1"]], abstained=False)
    assert rule_citation_accuracy(bad_num, blocks) < 1.0
    # 未使用引用：citations 有 [2] 但正文没有 [2]
    unused = Answer(text="回答 [1]。", citations=[[1, "o1"], [2, "o2"]], abstained=False)
    assert rule_citation_accuracy(unused, blocks) < 1.0
    # origin 不一致
    wrong_origin = Answer(text="回答 [1]。", citations=[[1, "错误origin"]], abstained=False)
    assert rule_citation_accuracy(wrong_origin, blocks) < 1.0


# ======================================================================
# 拒答正确率单独统计
# ======================================================================
def test_abstain_detail_separate_from_answer_correctness():
    """拒答正确率单独统计：该拒就拒/该拒未拒/不该拒却拒/误拒率/漏拒率；
    应拒答题不计入答案正确率/忠实度分母。"""
    items = [
        _item("q1", gold=["c1"]),                       # 应作答，实际作答（正常）
        _item("q2", gold=["c2"]),                       # 应作答，实际拒答 → false_reject
        _item("q3", gold=[], expected_abstain=True),    # 应拒答，实际拒答 → 正确
        _item("q4", gold=[], expected_abstain=True),    # 应拒答，实际作答 → missed_reject
    ]
    judge = FakeJudge({"q1": {"faithfulness": 0.8, "answer_correctness": 0.6, "answer_completeness": 0.7}})
    results = [
        _result(["c1"]),                                 # q1 正常
        _result([], abstained=True),                     # q2 不该拒却拒
        _result([], abstained=True),                     # q3 该拒就拒
        _result([], abstained=False, text="作答"),  # q4 该拒未拒
    ]
    metrics = Evaluator(judge=judge).evaluate(items, results)
    detail = metrics["abstain_detail"]
    assert set(detail.keys()) == {"should_abstain_total", "actually_abstained", "false_reject",
                                  "missed_reject", "abstain_accuracy", "false_reject_rate",
                                  "missed_reject_rate"}
    assert detail["should_abstain_total"] == 2
    assert detail["actually_abstained"] == 1
    assert detail["false_reject"] == 1
    assert detail["missed_reject"] == 1
    # 正确拒答判断：q3(应拒就拒) + q1(应作就作) = 2 / 4
    assert abs(detail["abstain_accuracy"] - 0.5) < 1e-6
    # 误拒率 = false_reject / 应作答题数(2) = 0.5；漏拒率 = missed_reject / 应拒答题数(2) = 0.5
    assert abs(detail["false_reject_rate"] - 0.5) < 1e-6
    assert abs(detail["missed_reject_rate"] - 0.5) < 1e-6
    # 应拒答题不计入生成层分母：judge 只被 q1 调用（q2 被拒答也不调用）
    assert judge.calls == ["q1"]
    # 生成层 answer_correctness 仅由 q1 决定
    assert metrics["generation"]["answer_correctness"] == 0.6
    assert metrics["generation"]["faithfulness"] == 0.8
    assert metrics["generation"]["abstain_accuracy"] == detail["abstain_accuracy"]


# ======================================================================
# 坏例归因链四层
# ======================================================================
def test_bad_cases_attribution_four_layers():
    """坏例归因链：retrieval / rerank / generation / threshold 各构造一例。"""
    items = [
        _item("q_ret", gold=["gold_ret"]),                 # 检索层：top-k 与融合前 20 均无金标准块
        _item("q_rr", gold=["gold_rr"]),                   # 重排层：在融合候选中但未进 context
        _item("q_gen", gold=["gold_gen"]),                 # 生成层：进了上下文但判分低
        _item("q_thr", gold=[], expected_abstain=True),    # 阈值层：应拒未拒
    ]
    judge = FakeJudge({
        "q_ret": {"faithfulness": 0.9, "answer_correctness": 0.9, "answer_completeness": 0.9},
        "q_rr": {"faithfulness": 0.9, "answer_correctness": 0.9, "answer_completeness": 0.9},
        "q_gen": {"faithfulness": 0.3, "answer_correctness": 0.2, "answer_completeness": 0.4},
        "q_thr": {"faithfulness": 0.9, "answer_correctness": 0.9, "answer_completeness": 0.9},
    })
    results = [
        _result(["other_1"], fused_ids=["other_1", "other_2"]),           # q_ret
        _result(["other_2"], fused_ids=["other_2", "gold_rr"], ranked_ids=["other_2", "gold_rr"]),  # q_rr（排名 2，未进 context）
        _result(["gold_gen"]),                                             # q_gen
        _result([], abstained=False, text="作答"),                        # q_thr
    ]
    bad = Evaluator(judge=judge).evaluate(items, results)["bad_cases"]
    by_id = {case["id"]: case for case in bad}
    assert set(by_id.keys()) == {"q_ret", "q_rr", "q_gen", "q_thr"}
    assert all(case["layer"] in BAD_CASE_LAYERS for case in bad)
    assert BAD_CASE_LAYERS == ("retrieval", "rerank", "generation", "threshold")
    assert by_id["q_ret"]["layer"] == "retrieval"
    assert by_id["q_rr"]["layer"] == "rerank"
    assert by_id["q_gen"]["layer"] == "generation"
    assert by_id["q_thr"]["layer"] == "threshold"
    for case in bad:
        assert set(["id", "question", "layer", "reason"]).issubset(set(case.keys()))
        assert case["question"] and case["reason"]


def test_false_reject_attributed_to_threshold():
    """不该拒却拒（应作答题实际拒答）→ 归因层 threshold。"""
    items = [_item("q1", gold=["c1"])]
    results = [_result([], abstained=True)]
    bad = Evaluator(judge=FakeJudge()).evaluate(items, results)["bad_cases"]
    assert len(bad) == 1 and bad[0]["layer"] == "threshold"
    assert "不该拒却拒" in bad[0]["reason"]


# ======================================================================
# 失败题、占位题与 counts
# ======================================================================
def test_failed_items_counted_without_interrupting():
    """failed=True 的题计入 counts.failed，不进指标分母；判分器抛错的题同样计失败、不中断。"""
    class BrokenJudge(FakeJudge):
        def score(self, item, payload):
            item_id = str(item.get("id"))
            if item_id == "q2":
                raise RuntimeError("judge down")
            return super().score(item, payload)

    items = [
        _item("q1", gold=["c1"]),
        _item("q2", gold=["c2"]),                         # 判分抛错 → failed
        _item("q3", gold=["c3"]),                         # 运行 failed=True → failed
    ]
    results = [
        _result(["c1"]),
        _result(["c2"]),
        _result(["c3"], failed=True),
    ]
    metrics = Evaluator(judge=BrokenJudge()).evaluate(items, results)
    counts = metrics["counts"]
    assert counts == {"total": 3, "evaluated": 1, "failed": 2}
    assert metrics["retrieval"]["recall_at_5"] == 1.0


def test_placeholder_question_skipped():
    """gold 为空且 expected_abstain=false 的占位题默认跳过（不计入 evaluated/failed）。"""
    items = [
        _item("q_placeholder", gold=[], expected_abstain=False),
        _item("q_real", gold=["c1"]),
    ]
    results = [
        _result([], abstained=False, text="占位回答"),
        _result(["c1"]),
    ]
    metrics = Evaluator(judge=FakeJudge()).evaluate(items, results)
    assert metrics["counts"]["total"] == 2
    assert metrics["counts"]["evaluated"] == 1
    assert metrics["counts"]["failed"] == 0
    assert metrics["retrieval"]["recall_at_5"] == 1.0


def test_evaluate_output_shape_complete():
    """出参字段齐全且严格符合 SPEC §3.3（retrieval/generation/abstain_detail/bad_cases/counts）。"""
    items = [_item("q1", gold=["c1"]), _item("q2", gold=[], expected_abstain=True)]
    results = [_result(["c1"]), _result([], abstained=True)]
    metrics = Evaluator(judge=FakeJudge()).evaluate(items, results)
    assert set(metrics.keys()) == {"retrieval", "generation", "abstain_detail", "bad_cases", "counts"}
    assert set(metrics["retrieval"].keys()) == {"recall_at_5", "recall_at_20", "precision_at_5", "mrr", "hit_at_5"}
    assert set(metrics["generation"].keys()) == {"faithfulness", "answer_correctness", "answer_completeness",
                                                 "citation_accuracy", "abstain_accuracy"}
    assert set(metrics["abstain_detail"].keys()) == {
        "should_abstain_total", "actually_abstained", "false_reject", "missed_reject",
        "abstain_accuracy", "false_reject_rate", "missed_reject_rate"}
    assert isinstance(metrics["bad_cases"], list)
    assert set(metrics["counts"].keys()) == {"total", "evaluated", "failed"}


def test_evaluator_accepts_dataclass_items_and_object_results():
    """items/results 支持 dict 与对象属性两种形态（SPEC §4.1 入参约定）。"""

    class ItemObj:
        id = "q1"
        question = "问题"
        reference_answer = "参考"
        gold_chunk_ids = ["c1"]
        expected_abstain = False

    class ResultObj:
        answer = Answer(text="回答 [1]。", citations=[[1, "资料 › 章节 › 第 1 行"]], abstained=False)
        trace = _trace(["c1"])
        qa_record = None
        missed_question = None
        failed = False

    metrics = Evaluator(judge=FakeJudge()).evaluate([ItemObj()], [ResultObj()])
    assert metrics["retrieval"]["recall_at_5"] == 1.0
    assert metrics["counts"]["evaluated"] == 1


# ======================================================================
# run_eval --mock 冒烟（输出到 tmp_path，不污染仓库）
# ======================================================================
def test_run_eval_mock_smoke(tmp_path):
    """run_eval.py --mock 冒烟：脚本退出码 0，生成 .md + .json 报告且结构齐全。"""
    import importlib.util

    run_eval_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "eval", "run_eval.py")
    spec = importlib.util.spec_from_file_location("run_eval_test_mod", run_eval_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out_md = tmp_path / "eval_smoke.md"
    out_json = tmp_path / "eval_smoke.json"
    # 指定 --limit 3 减少耗时；不使用真实网络/存储
    code = mod.main(["--mock", "--limit", "3", "--out", str(out_md),
                     "--dataset", os.path.join(os.path.dirname(run_eval_path), "dataset", "travel_eval_v1.jsonl")])
    assert code == 0
    assert out_md.exists() and out_json.exists()
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert "meta" in report and "config_snapshot" in report and "metrics" in report
    assert report["meta"]["mode"]["mock"] is True and report["meta"]["mode"]["persist"] is False
    assert report["metrics"]["counts"]["total"] == 3
    md = out_md.read_text(encoding="utf-8")
    for section in ("# 旅游知识库评测报告", "## 配置快照", "## 三层指标", "### 检索层", "### 生成层",
                    "### 拒答正确率", "## 坏例清单", "## 结论与下一步"):
        assert section in md
    # 密钥不从配置快照泄露（as_dict mask_secrets）
    assert "api_key" not in md and "secret" not in md.lower()


def test_run_eval_invalid_dataset_exits_nonzero(tmp_path):
    """评测集校验失败（缺字段/非法枚举）→ 退出码非 0。"""
    import importlib.util

    run_eval_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "eval", "run_eval.py")
    spec = importlib.util.spec_from_file_location("run_eval_test_mod2", run_eval_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    bad_dataset = tmp_path / "bad.jsonl"
    bad_dataset.write_text(json.dumps({"id": "q1", "question": "x"}) + "\n", encoding="utf-8")
    code = mod.main(["--mock", "--dataset", str(bad_dataset), "--out", str(tmp_path / "o.md")])
    assert code != 0
    # 非法 category 枚举
    bad2 = tmp_path / "bad2.jsonl"
    bad2.write_text(json.dumps({
        "id": "q1", "question": "x", "gold_chunk_ids": [], "expected_abstain": True,
        "category": "unknown", "question_type": "simple", "version": "v1",
    }) + "\n", encoding="utf-8")
    code2 = mod.main(["--mock", "--dataset", str(bad2), "--out", str(tmp_path / "o2.md")])
    assert code2 != 0


def test_shipped_dataset_fields_and_enums():
    """仓库内评测集 travel_eval_v1.jsonl：字段齐全、id 唯一、枚举合法、占位 notes 标注、应拒答覆盖。"""
    dataset_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "eval", "dataset", "travel_eval_v1.jsonl")
    items, version = None, None
    rows = []
    with open(dataset_path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    assert rows, "评测集不能为空"
    assert all(row.get("version") == "v1" for row in rows)
    assert len({row["id"] for row in rows}) == len(rows)
    allowed_categories = {"transport", "attraction", "route", "food", "hotel", "no_answer", "out_of_scope"}
    allowed_types = {"simple", "complex", "multi_hop", "no_answer", "out_of_scope"}
    for row in rows:
        for field in ("id", "question", "reference_answer", "gold_chunk_ids", "expected_abstain",
                      "category", "question_type", "version", "notes"):
            assert field in row, (row.get("id"), field)
        assert row["category"] in allowed_categories
        assert row["question_type"] in allowed_types
        assert isinstance(row["expected_abstain"], bool)
        assert isinstance(row["gold_chunk_ids"], list)
        # 占位数据必须在 notes 标注待 C7 人工确认
        assert "占位" in row["notes"] and "C7" in row["notes"]
        # 不应编造真实 chunk_id：占位值带 placeholder 前缀
        for cid in row["gold_chunk_ids"]:
            assert cid.startswith("chk_placeholder_")
    # 五类与无答案/越界均覆盖
    categories = {row["category"] for row in rows}
    assert {"transport", "attraction", "route", "food", "hotel", "no_answer", "out_of_scope"} <= categories
    assert any(row["expected_abstain"] for row in rows)


__all__ = []
