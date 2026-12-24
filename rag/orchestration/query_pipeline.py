# -*- coding: utf-8 -*-
"""在线查询链编排（模块 7 · 在线查询链）。

职责（模块 7 SPEC §4.1 / §4.2 / §5 / §6.1）：
  - 对外入口：`ask(query, callbacks, *, record_id, trace_id) -> QueryResult`（模块 4 `routes_qa.py` 调用）；
  - 七步显式编排（不使用 LangChain / LangGraph / LlamaIndex）：
      rewrite → route → callbacks.on_meta(...) → 并发召回 dense/sparse → fuse → rerank
      → context → generate → 拒答判定/引用明细组装 → 先写 QaRecord + Trace 落库
      → 拒答时经 biz_repo 写 MissedQuestion → 非拒答且有引用时 callbacks.on_citation(...) → 返回 QueryResult；
  - meta 必须在 route 完成后发送，meta 之前不发 delta；citation 生成结束后一次性回调；拒答不回调 on_citation；
  - 并发只在召回（dense/sparse 两路线程池并发；单路异常丢该路并在 recall:<lane> 记 error；
    两路都异常返回 error={code:5005}）；
  - 降级与错误映射（SPEC §5.7）：改写失败回退原问题；重排失败降级融合序；
    Router 异常/非法 RoutePlan 回退默认 retrieve 方案并在 route 记 error；生成失败 5004
    （不写 MissedQuestion）；嵌入/向量库依赖失败 5005；未预期异常 4005；错误码只用既有值；
  - 拒答规则（模块 5 SPEC）：strategy=abstain 直接拒答（Trace 只记 rewrite/route/generate 3 步）；
    无候选拒答（hit_material=false）；最高分低于 abstain.threshold 拒答（hit_material=true；
    阈值作用于 dense 路最高相似度分 / P1 重排分（abstain.score_source），绝不对 RRF 融合分比较）；
    拒答时 message={type:"资料不足", text:...}，answer.text 同 message.text，citations=[]；
    经 biz_repo.create_missed_question 写 MissedQuestion（失败只记日志）；
  - 生成失败：answer.abstained=true、citations=[]、answer.text=""，仍写 QaRecord/Trace，不写 MissedQuestion；
  - QaRecord/Trace 先落库再返回（doc_store.save_qa_record / save_trace），落库失败只记日志、persisted=false；
  - citation 明细由本文件经 biz_repo 只读回查组装（cid/origin/chunk_id/material_title/unit_title/text）；
  - 查询结果缓存命中时按缓存快照回放 meta(cached=true)→delta→citation→done，仍写新 QaRecord；
  - 每次问答更新耗时统计（tracer.record_timing，归属模块 7/8）。
"""
import hashlib
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from rag.components.generator import DEFAULT_MISSING_INFO, build_abstain_message
from rag.contracts.models import (
    ORIGIN_ORIGINAL,
    ROUTE_STRATEGIES,
    STRATEGY_ABSTAIN,
    STRATEGY_DIRECT,
    STRATEGY_RETRIEVE,
    Answer,
    ContextBlock,
    Query,
    RoutePlan,
    SubQuery,
    Trace,
)
from rag.infra.biz_repo import get_biz_repo
from rag.infra.cache import (
    CACHE_QUERY_RESULT,
    build_query_result_key,
    get_cache,
)
from rag.infra.config import get_settings
from rag.infra.doc_store import get_doc_store
from rag.infra.errors import (
    CODE_DEPENDENCY_UNAVAILABLE,
    CODE_MODEL_GENERATE_FAILED,
    CODE_QA_INTERNAL,
    BizError,
    GatewayError,
)
from rag.infra.logging import get_logger
from rag.orchestration import kg_pipeline, registry, tracer
from rag.orchestration.tracer import add_event, create_trace, elapsed_ms, start_timer

# 日志器（模块列记为 query_pipeline）
logger = get_logger("query_pipeline")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 默认召回路线与参数（总纲 D12，可配置、待评测校准）
DEFAULT_LANES = ("dense", "sparse")
DEFAULT_K_PER_LANE = 20
DEFAULT_TOP_N = 5
DEFAULT_TOKEN_BUDGET = 4000
# 默认拒答阈值（总纲 D8，可配置、待评测校准）
DEFAULT_ABSTAIN_THRESHOLD = 0.25

# 报错默认文案（与模块 4 v1.3 错误码口径一致，不新增错误码）
ERROR_MESSAGES = {
    CODE_MODEL_GENERATE_FAILED: "回答生成失败，请稍后重试",
    CODE_DEPENDENCY_UNAVAILABLE: "依赖服务不可用，请稍后重试",
    CODE_QA_INTERNAL: "服务异常，请稍后重试",
}


def _now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


def _to_jsonable(obj: Any) -> Any:
    """把契约对象（dataclass）递归转为可 JSON 序列化的 dict/list（供 TraceEvent.input/output）。"""
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def _error_payload(code: int, message: Optional[str] = None) -> dict:
    """构造 QueryResult.error：{code, message}（错误码只用既有值）。"""
    return {"code": int(code), "message": str(message or ERROR_MESSAGES.get(code, "服务异常，请稍后重试"))}


def _query_for_trace(query: Query) -> dict:
    """Trace 里记录的 Query 摘要：不含完整多轮 history，只保留条数 history_count。

    约定：history 仅用于当次请求的闲聊直答，不落 QaRecord、不在 Trace 中无限展开。
    """
    data = _to_jsonable(query)
    if isinstance(data, dict):
        history = data.pop("history", None)
        if history is not None:
            data["history_count"] = len(history) if isinstance(history, list) else 0
    return data


# ===========================================================================
# QueryResult 查询结果（字段与模块 4 v1.3 done 事件对齐）
# ===========================================================================
@dataclass
class QueryResult:
    """在线查询链最终结果（模块 7 SPEC §4.1）。

    字段：
        answer: Answer（text、citations=[[cid, origin], ...]、abstained、trace_id）
        abstained: bool（同 answer.abstained）
        hit_material: bool（有召回候选即 true；低于阈值被拒答仍为 true；无候选 false；默认口径）
        citations_detail: 引用明细列表（cid/origin/chunk_id/material_title/unit_title/text；拒答为空）
        message: 拒答提示 {type, text}（仅拒答非空；非拒答为 None）
        persisted: QaRecord/Trace 是否落库成功（先落库后返回；失败只记日志）
        trace_id: 本次追踪 ID
        record_id: 本次问答记录 ID
        strategy: 本次 RoutePlan.strategy（透传给 meta）
        cached: 是否命中查询结果缓存（meta.cached）
        error: 生成/依赖/内部错误 {code, message}；正常为 None
    """

    answer: Answer = field(default_factory=lambda: Answer(text=""))
    abstained: bool = False
    hit_material: bool = False
    citations_detail: list = field(default_factory=list)
    message: Optional[dict] = None
    persisted: bool = False
    trace_id: str = ""
    record_id: str = ""
    strategy: str = STRATEGY_RETRIEVE
    cached: bool = False
    error: Optional[dict] = None


# ===========================================================================
# 回调封装与缓存工具
# ===========================================================================
def _emit(callbacks: Any, name: str, *args: Any) -> None:
    """安全调用回调方法（缺失/为 None 时跳过；回调异常只记日志不阻断链路）。"""
    if callbacks is None:
        return
    fn = getattr(callbacks, name, None)
    if fn is None or not callable(fn):
        return
    try:
        fn(*args)
    except Exception as exc:
        logger.warning("回调 %s 执行异常（忽略继续）：%s" % (name, type(exc).__name__))


def _get_query_cache() -> Any:
    """获取查询结果缓存实例；缓存不可用返回 None（降级直查）。"""
    try:
        return get_cache(CACHE_QUERY_RESULT)
    except Exception as exc:
        logger.warning("查询结果缓存不可用，降级直查：%s" % type(exc).__name__)
        return None


def _cache_get(key: str) -> Optional[dict]:
    """读查询结果缓存（异常/未命中返回 None）。"""
    cache = _get_query_cache()
    if cache is None:
        return None
    try:
        value = cache.get(key)
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def _cache_set(key: str, snapshot: dict) -> None:
    """写查询结果缓存（异常静默忽略，不影响回答）。"""
    cache = _get_query_cache()
    if cache is None:
        return
    try:
        cache.set(key, snapshot)
    except Exception:
        pass


def _version_snapshot(repo: Any) -> Optional[str]:
    """计算资料版本快照（默认口径（待确认））：已发布知识单元集合 (chunk_id, updated_at) 摘要。

    说明（总纲 8.1：“资料版本快照取当前已发布单元集合的版本摘要”）：
      - 分页读取 publish_status=已发布 的单元，按 (chunk_id, updated_at) 排序后取 sha1 前 12 位；
      - 无已发布单元时返回 "empty"；读取失败返回 None（本次跳过缓存读写，降级直查）。
    """
    try:
        pairs: list = []
        page = 1
        page_size = 100
        while True:
            items, total = repo.list_units({"publish_status": "已发布"}, page=page, page_size=page_size)
            if not items:
                break
            for unit in items:
                pairs.append("%s|%s" % (
                    str(unit.get("chunk_id") or unit.get("unit_id") or ""),
                    str(unit.get("updated_at") or ""),
                ))
            if page * page_size >= int(total or 0):
                break
            page += 1
        if not pairs:
            return "empty"
        pairs.sort()
        raw = "\n".join(pairs).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:12]
    except Exception as exc:
        logger.warning("资料版本快照计算失败，跳过缓存：%s" % type(exc).__name__)
        return None


def _cache_key(query: Query, version_snapshot: str, settings: Any) -> str:
    """构造查询结果缓存键：`tenant|acl|资料版本快照|model_version|问题文本（规范化）`。

    默认口径（待确认）：model_version 段拼上生成模型 `embedding.model_version + "|" + llm.model`，
    使生成模型变更时查询结果缓存自然失效（总纲 8.1 默认口径，待确认）。
    """
    embedding_version = str(settings.get("embedding.model_version") or "")
    llm_model = str(settings.get("llm.model") or "")
    # 图谱开关纳入 model_version 段：启用/关闭图谱的查询结果缓存互不串用
    kg_flag = "kg=1" if kg_pipeline.graph_enabled(settings) else "kg=0"
    model_version = embedding_version + "|" + llm_model + "|" + kg_flag
    tenant = "default"
    return build_query_result_key(tenant, getattr(query, "acl", None) or ["public"],
                                  version_snapshot, model_version, getattr(query, "text", ""))


# ===========================================================================
# 引用明细与落库
# ===========================================================================
def _build_citation_detail(blocks: list, repo: Any) -> list:
    """经 biz_repo 只读回查组装 citation 明细（按 cid 升序；回查失败降级记日志不阻断）。

    字段：cid、origin、chunk_id、material_title、unit_title、text（= ContextBlock.text）。
    """
    detail: list = []
    unit_cache: dict = {}
    material_cache: dict = {}
    for block in sorted(blocks or [], key=lambda b: int(getattr(b, "cid", 0) or 0)):
        chunk_id = str(getattr(block, "chunk_id", "") or "")
        material_title = ""
        unit_title = ""
        if chunk_id:
            try:
                if chunk_id not in unit_cache:
                    unit_cache[chunk_id] = repo.get_unit_by_chunk_id(chunk_id)
                unit = unit_cache.get(chunk_id)
                if isinstance(unit, dict):
                    unit_title = str(unit.get("title") or "")
                    material_id = str(unit.get("source_material_id") or "")
                    version = str(unit.get("source_material_version") or "")
                    if material_id:
                        mkey = "%s|%s" % (material_id, version)
                        if mkey not in material_cache:
                            try:
                                material = repo.get_material(material_id, version) if version else None
                                if material is None:
                                    material = repo.get_material(material_id)
                                material_cache[mkey] = material
                            except Exception:
                                material_cache[mkey] = None
                        material = material_cache.get(mkey)
                        if isinstance(material, dict):
                            material_title = str(material.get("title") or "")
            except Exception as exc:
                # 回查失败：该条降级（material_title/unit_title 留空），不阻断回答
                logger.warning("citation 明细回查失败，降级留空：chunk_id=%s（%s）" % (
                    chunk_id, type(exc).__name__))
        detail.append({
            "cid": int(getattr(block, "cid", 0) or 0),
            "origin": str(getattr(block, "origin", "") or ""),
            "chunk_id": chunk_id,
            "material_title": material_title,
            "unit_title": unit_title,
            "text": str(getattr(block, "text", "") or ""),
        })
    return detail


def _build_qa_record(record_id: str, query: Query, answer: Answer, hit_material: bool,
                     trace_id: str, asked_at: str) -> dict:
    """构造 QaRecord 落库文档（数据实体 5.6 / 模块 7 SPEC §5.5 字段口径）。"""
    return {
        "record_id": str(record_id or ""),
        "question": str(getattr(query, "text", "") or ""),
        "query": {
            "text": str(getattr(query, "text", "") or ""),
            "session_id": str(getattr(query, "session_id", "") or ""),
            "user_id": str(getattr(query, "user_id", "anonymous") or "anonymous"),
            "acl": list(getattr(query, "acl", None) or ["public"]),
        },
        "answer": {
            "text": str(getattr(answer, "text", "") or ""),
            "citations": [list(c) for c in (getattr(answer, "citations", None) or [])],
            "abstained": bool(getattr(answer, "abstained", False)),
            "trace_id": str(getattr(answer, "trace_id", "") or trace_id or ""),
        },
        "hit_material": bool(hit_material),
        "citation_count": len(getattr(answer, "citations", None) or []),
        "trace_id": str(trace_id or ""),
        "asked_at": asked_at,
        "created_at": _now_iso(),
    }


def _persist(record: dict, trace: Trace) -> bool:
    """先落库 QaRecord 与 Trace 再返回（doc_store 门面）；任一失败只记日志、返回 persisted=False。"""
    ok = True
    try:
        store = get_doc_store()
    except Exception as exc:
        logger.error("文档库不可用，QaRecord/Trace 落库失败：%s" % type(exc).__name__)
        return False
    try:
        store.save_qa_record(record)
    except Exception as exc:
        logger.error("QaRecord 落库失败（不阻塞回答）：record_id=%s（%s）" % (
            record.get("record_id"), type(exc).__name__))
        ok = False
    try:
        store.save_trace(trace)
    except Exception as exc:
        logger.error("Trace 落库失败（不阻塞回答）：trace_id=%s（%s）" % (
            getattr(trace, "trace_id", "-"), type(exc).__name__))
        ok = False
    return ok


def _write_missed_question(repo: Any, record_id: str, question: str,
                           category_code: Optional[str], asked_at: str) -> None:
    """拒答分支经 biz_repo 写 MissedQuestion（模块 5 规则；失败只记日志不阻塞）。"""
    row = {
        "missed_id": "missed_" + uuid.uuid4().hex[:12],
        "qa_record_id": str(record_id or ""),
        "question": str(question or ""),
        "reason_type": "资料不足",          # T2 默认口径（待确认）：统一写“资料不足”
        "missing_info": DEFAULT_MISSING_INFO,  # T6 默认：固定模板占位（不调模型）
        "category_code": category_code if category_code else None,
        "asked_at": asked_at,
        "created_at": _now_iso(),
    }
    try:
        repo.create_missed_question(row)
    except Exception as exc:
        logger.error("MissedQuestion 写入失败（不阻塞回答）：record_id=%s（%s）" % (
            record_id, type(exc).__name__))


# ===========================================================================
# 缓存快照序列化/回放
# ===========================================================================
def _finish_and_persist(
    *,
    query: Query,
    callbacks: Any,
    record_id: str,
    trace_id: str,
    trace: Trace,
    answer: Answer,
    abstained: bool,
    hit_material: bool,
    citations_detail: list,
    message: Optional[dict],
    strategy: str,
    cached: bool,
    error: Optional[dict],
    asked_at: str,
    write_missed: bool,
    category_code: Optional[str],
    emit_citation: bool,
    lanes: list,
    cache_key: Optional[str],
    timing_ms: Optional[int] = None,
) -> QueryResult:
    """统一收尾：先落库 QaRecord/Trace → 拒答写 MissedQuestion → 回调 on_citation → 耗时统计 → 返回。"""
    answer.trace_id = str(trace_id or "")
    record = _build_qa_record(record_id, query, answer, hit_material, trace_id, asked_at)
    persisted = _persist(record, trace)
    if write_missed:
        _write_missed_question(get_biz_repo(), record_id, getattr(query, "text", ""), category_code, asked_at)
    if emit_citation and not abstained and citations_detail:
        _emit(callbacks, "on_citation", citations_detail)

    result = QueryResult(
        answer=answer,
        abstained=bool(abstained),
        hit_material=bool(hit_material),
        citations_detail=list(citations_detail or []),
        message=dict(message) if isinstance(message, dict) else None,
        persisted=bool(persisted),
        trace_id=str(trace_id or ""),
        record_id=str(record_id or ""),
        strategy=str(strategy or ""),
        cached=bool(cached),
        error=error,
    )
    # 缓存：只缓存非错误结果（命中缓存回放时不再重复写缓存）
    if cache_key and error is None and not cached:
        snapshot = {
            "answer": {
                "text": str(answer.text or ""),
                "citations": [list(c) for c in (answer.citations or [])],
                "abstained": bool(answer.abstained),
            },
            "abstained": bool(abstained),
            "hit_material": bool(hit_material),
            "citations_detail": [dict(c) for c in (citations_detail or [])],
            "message": dict(message) if isinstance(message, dict) else None,
            "strategy": str(strategy or ""),
            "lanes": [str(x) for x in (lanes or [])],
            "category_code": category_code,
            "events": [_to_jsonable(ev) for ev in trace.events],
        }
        _cache_set(cache_key, snapshot)
    # 每次问答更新耗时统计（总纲 5.3 第 10 步，归属模块 7/8）；未传时按 0 计
    if timing_ms is not None:
        tracer.record_timing(timing_ms)
    return result


def _error_finish(
    *,
    query: Query,
    callbacks: Any,
    record_id: str,
    trace_id: str,
    trace: Trace,
    strategy: str,
    hit_material: bool,
    error_code: int,
    error_message: Optional[str],
    asked_at: str,
    lanes: list,
    cached: bool = False,
    timing_ms: Optional[int] = None,
) -> QueryResult:
    """错误收尾（生成失败/依赖失败/内部错误）：写 QaRecord(abstained=true, text="") 与 Trace，不写 MissedQuestion。"""
    answer = Answer(text="", citations=[], abstained=True, trace_id=str(trace_id or ""))
    return _finish_and_persist(
        query=query,
        callbacks=callbacks,
        record_id=record_id,
        trace_id=trace_id,
        trace=trace,
        answer=answer,
        abstained=True,
        hit_material=bool(hit_material),
        citations_detail=[],
        message=None,
        strategy=strategy,
        cached=cached,
        error=_error_payload(error_code, error_message),
        asked_at=asked_at,
        write_missed=False,       # 生成失败/依赖失败/内部错误不写 MissedQuestion（模块 5 规则）
        category_code=None,
        emit_citation=False,
        lanes=lanes,
        cache_key=None,
        timing_ms=timing_ms,
    )


def _replay_cache(
    *,
    snapshot: dict,
    query: Query,
    callbacks: Any,
    record_id: str,
    trace_id: str,
    trace: Trace,
    asked_at: str,
    started_all: float,
) -> QueryResult:
    """缓存命中回放：meta(cached=true) → delta → citation → done（不执行 route/召回/生成）。

    仍写一条新 QaRecord（新 record_id/trace_id），新 Trace 复用快照 events 并标注 cached=true；
    started_all 由 ask 传入，用于收尾时更新本次问答的耗时统计。
    """
    strategy = str(snapshot.get("strategy") or STRATEGY_RETRIEVE)
    lanes = list(snapshot.get("lanes") or list(DEFAULT_LANES))
    cached_flag = True
    _emit(callbacks, "on_meta", {
        "trace_id": trace_id, "record_id": record_id,
        "strategy": strategy, "lanes": lanes, "cached": cached_flag,
    })
    # 新 Trace 复用缓存快照 events（保留原步数与步骤），并在 output 中标注 cached=true
    cached_events = snapshot.get("events") or []
    for ev in cached_events:
        if not isinstance(ev, dict):
            continue
        output = dict(ev.get("output") or {})
        output["cached"] = True
        add_event(
            trace,
            str(ev.get("step") or ""),
            input=dict(ev.get("input") or {}),
            output=output,
            elapsed_ms=ev.get("elapsed_ms") or 0,
            error=ev.get("error"),
        )
    # 缓存命中标记（旁路属性，便于观测；不改变契约字段）
    try:
        setattr(trace, "cached", cached_flag)
    except Exception:
        pass

    answer_data = snapshot.get("answer") or {}
    abstained = bool(snapshot.get("abstained") or answer_data.get("abstained"))
    text = str(answer_data.get("text") or "")
    answer = Answer(
        text=text,
        citations=[list(c) for c in (answer_data.get("citations") or [])] if not abstained else [],
        abstained=abstained,
        trace_id=str(trace_id or ""),
    )
    citations_detail = [] if abstained else [dict(c) for c in (snapshot.get("citations_detail") or [])]
    message = snapshot.get("message") if abstained else None
    hit_material = bool(snapshot.get("hit_material"))
    # 按快照回放 delta（整段一次性）→ 非拒答且有引用时回放 citation
    if text:
        _emit(callbacks, "on_delta", text)
    return _finish_and_persist(
        query=query,
        callbacks=callbacks,
        record_id=record_id,
        trace_id=trace_id,
        trace=trace,
        answer=answer,
        abstained=abstained,
        hit_material=hit_material,
        citations_detail=citations_detail,
        message=message,
        strategy=strategy,
        cached=cached_flag,
        error=None,
        asked_at=asked_at,
        write_missed=abstained,   # 缓存快照为拒答时，同样按拒答规则写 MissedQuestion（默认口径）
        category_code=snapshot.get("category_code"),
        emit_citation=True,       # emit 条件内部判断 abstained/明细为空
        lanes=lanes,
        cache_key=None,
        timing_ms=elapsed_ms(started_all),   # 缓存回放同样计入耗时统计
    )


# ===========================================================================
# 主入口：七步编排
# ===========================================================================
def ask(query: Query, callbacks: Any = None, *, record_id: str = "", trace_id: str = "") -> QueryResult:
    """在线查询链入口（模块 4 `routes_qa.py` 调用）。

    参数：
        query: Query 查询对象（text、session_id、user_id、acl）
        callbacks: 回调对象，含 on_meta(meta)/on_delta(text)/on_citation(citations)（可缺省/为 None）
        record_id: 本次问答记录 ID（模块 4 生成）
        trace_id: 本次追踪 ID（模块 4 生成）
    返回：
        QueryResult（answer/abstained/hit_material/citations_detail/message/persisted/
                    trace_id/record_id/strategy/cached/error）
    """
    settings = get_settings()
    repo = get_biz_repo()
    asked_at = _now_iso()
    strategy = STRATEGY_RETRIEVE
    lanes: list = list(DEFAULT_LANES)
    trace = create_trace(trace_id, getattr(query, "text", ""))
    started_all = start_timer()
    # 查询结果缓存：入口先算资料版本快照与缓存键（命中直接回放）
    # 说明（用户端优化扩展）：带 history 的请求不命中/不写缓存，避免多轮闲聊上下文串用单轮缓存快照
    cache_key: Optional[str] = None
    has_history = bool(getattr(query, "history", None))
    version_snap = _version_snapshot(repo)
    if version_snap is not None:
        try:
            cache_key = _cache_key(query, version_snap, settings)
        except Exception:
            cache_key = None
    if has_history:
        cache_key = None

    try:
        # ---------------- 缓存命中：直接回放（不执行 route/召回/生成） ----------------
        if cache_key:
            hit = _cache_get(cache_key)
            if hit is not None:
                # 防御：缓存快照为直答（strategy=direct）时不回放，按正常流程重新走闲聊直答
                if str(hit.get("strategy") or "") == STRATEGY_DIRECT:
                    hit = None
            if hit is not None:
                result = _replay_cache(
                    snapshot=hit, query=query, callbacks=callbacks,
                    record_id=record_id, trace_id=trace_id, trace=trace, asked_at=asked_at,
                    started_all=started_all,
                )
                return result

        # ---------------- 第 1 步：改写（Rewriter） ----------------
        t0 = start_timer()
        rewrite_error: Optional[str] = None
        subs: list = []
        try:
            rewriter = registry.get_component("rewriter")
            subs = list(rewriter.rewrite(query) or [])
            if not subs:
                # 改写返回空：回退原问题
                raise ValueError("rewrite returned empty")
        except Exception as exc:
            # 改写失败回退原问题（不向前端报错），在 rewrite 记 error
            rewrite_error = type(exc).__name__
            logger.warning("改写失败，回退原问题：trace_id=%s（%s）" % (trace_id, rewrite_error))
            subs = [SubQuery(text=str(getattr(query, "text", "") or ""), filters={}, origin=ORIGIN_ORIGINAL)]
        add_event(
            trace, "rewrite",
            input={"query": _query_for_trace(query)},
            output={"subs": _to_jsonable(subs)},
            elapsed_ms=elapsed_ms(t0), error=rewrite_error,
        )
        primary_sub = subs[0]

        # ---------------- 第 2 步：路由（Router） ----------------
        t0 = start_timer()
        route_error: Optional[str] = None
        default_plan = _default_route_plan(settings)
        plan = None
        try:
            router = registry.get_component("router")
            plan = router.route(query, subs)
            if not _is_valid_route_plan(plan):
                raise ValueError("invalid RoutePlan")
        except Exception as exc:
            # Router 异常或返回非法 RoutePlan：回退默认 retrieve 方案（D12 参数）并记 error
            route_error = type(exc).__name__
            logger.warning("路由异常/非法 RoutePlan，回退默认 retrieve：trace_id=%s（%s）" % (
                trace_id, route_error))
            plan = default_plan
        strategy = str(plan.strategy or STRATEGY_RETRIEVE)
        lanes = [str(x) for x in (plan.lanes or list(DEFAULT_LANES))]
        add_event(
            trace, "route",
            input={"query": _query_for_trace(query), "subs": _to_jsonable(subs)},
            output={"route_plan": _to_jsonable(plan)},
            elapsed_ms=elapsed_ms(t0), error=route_error,
        )
        # meta 必须在 route 完成后发送（meta 之前不发送 delta）
        _emit(callbacks, "on_meta", {
            "trace_id": trace_id, "record_id": record_id,
            "strategy": strategy, "lanes": lanes, "cached": False,
        })

        # ---------------- 短路分支：strategy=abstain（直接拒答） ----------------
        if strategy == STRATEGY_ABSTAIN:
            return _short_circuit_abstain(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, lanes=lanes, asked_at=asked_at,
                started_all=started_all, cache_key=cache_key,
            )

        # ---------------- 短路分支：strategy=direct（自然闲聊直答；结合 history，由 LLM 生成） ----------------
        # 不进 dense/sparse、Fuser、Reranker、ContextBuilder；不写 MissedQuestion；不写查询结果缓存
        if strategy == STRATEGY_DIRECT:
            return _short_circuit_direct(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, lanes=lanes, asked_at=asked_at,
                started_all=started_all, cache_key=None,
            )

        # ---------------- 第 3 步：并发召回 dense / sparse ----------------
        recall = _recall_lanes(lanes, primary_sub, int(plan.k_per_lane), trace)
        lane_results: dict = recall["results"]
        lane_errors: dict = recall["errors"]
        all_failed = bool(lanes) and all(lane in lane_errors for lane in lanes)
        if all_failed:
            # 两路都异常 → 依赖不可用 5005（不写 MissedQuestion）
            return _error_finish(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, hit_material=False,
                error_code=CODE_DEPENDENCY_UNAVAILABLE, error_message=None,
                asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
            )

        # ---------------- 第 4 步：融合（Fuser，RRF k=60） ----------------
        t0 = start_timer()
        fused: list = []
        fuse_error: Optional[str] = None
        try:
            fuser = registry.get_component("fuser")
            fused = list(fuser.fuse(lane_results) or [])
        except Exception as exc:
            # 融合异常按内部错误兜底 4005
            fuse_error = type(exc).__name__
            add_event(trace, "fuse", input={"lanes": _lane_summary(lane_results)},
                      output={"fused": []}, elapsed_ms=elapsed_ms(t0), error=fuse_error)
            return _error_finish(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, hit_material=False,
                error_code=CODE_QA_INTERNAL, error_message=None,
                asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
            )
        add_event(
            trace, "fuse",
            input={"lanes": _lane_summary(lane_results)},
            output={"fused": _to_jsonable(fused)},
            elapsed_ms=elapsed_ms(t0), error=fuse_error,
        )

        # ---------------- 第 5 步：重排（Reranker；P1） ----------------
        t0 = start_timer()
        ranked: list = []
        rerank_error: Optional[str] = None
        rerank_enabled = settings.get_bool("rerank.enabled", False)
        top_n = int(plan.top_n or DEFAULT_TOP_N)
        if not fused:
            ranked = []
            add_event(trace, "rerank", input={"fused": [], "top_n": top_n},
                      output={"ranked": [], "skipped": True}, elapsed_ms=elapsed_ms(t0), error=None)
        elif not rerank_enabled:
            # P0 默认：跳过重排，取融合序前 top_n（记 skipped=true）
            ranked = list(fused[:top_n])
            add_event(trace, "rerank", input={"fused": _to_jsonable(fused), "top_n": top_n},
                      output={"ranked": _to_jsonable(ranked), "skipped": True},
                      elapsed_ms=elapsed_ms(t0), error=None)
        else:
            try:
                reranker = registry.get_component("reranker")
                ranked = list(reranker.rerank(query, fused, top_n) or [])
            except Exception as exc:
                # 重排失败降级为融合序（取前 top_n）并记 error
                rerank_error = type(exc).__name__
                logger.warning("重排失败，降级融合序：trace_id=%s（%s）" % (trace_id, rerank_error))
                ranked = list(fused[:top_n])
            add_event(trace, "rerank", input={"fused": _to_jsonable(fused), "top_n": top_n},
                      output={"ranked": _to_jsonable(ranked), "skipped": False, "degraded": bool(rerank_error)},
                      elapsed_ms=elapsed_ms(t0), error=rerank_error)

        # ---------------- 第 6 步：上下文构建（ContextBuilder） ----------------
        t0 = start_timer()
        blocks: list = []
        context_error: Optional[str] = None
        try:
            builder = registry.get_component("context_builder")
            blocks = list(builder.build(ranked, int(plan.token_budget or DEFAULT_TOKEN_BUDGET)) or [])
        except Exception as exc:
            # 上下文构建异常按内部错误兜底 4005
            context_error = type(exc).__name__
            add_event(trace, "context", input={"ranked": _to_jsonable(ranked), "token_budget": plan.token_budget},
                      output={"blocks": []}, elapsed_ms=elapsed_ms(t0), error=context_error)
            return _error_finish(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, hit_material=bool(fused),
                error_code=CODE_QA_INTERNAL, error_message=None,
                asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
            )
        add_event(
            trace, "context",
            input={"ranked": _to_jsonable(ranked), "token_budget": plan.token_budget},
            output={"blocks": _to_jsonable(blocks)},
            elapsed_ms=elapsed_ms(t0), error=context_error,
        )

        # ---------------- 拒答判定（模块 5 规则） ----------------
        hit_material = bool(fused)
        # 重排是否真正生效：启用 + 未降级/异常 + 有融合候选（仅真正生效时才允许用重排分判阈值）
        rerank_applied = bool(rerank_enabled and not rerank_error and fused)
        best_score, score_chunk_id, score_category = _abstain_score(
            settings=settings, lane_results=lane_results, ranked=ranked,
            rerank_applied=rerank_applied, repo=repo,
        )
        threshold = settings.get_float("abstain.threshold", DEFAULT_ABSTAIN_THRESHOLD)
        no_candidate = not fused
        below_threshold = (not no_candidate) and (best_score is not None and best_score < float(threshold))
        # 无候选或低于阈值 → 拒答（含 8 步 Trace，generate 记拒答输出）
        if no_candidate or below_threshold:
            return _abstain_finish(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, lanes=lanes, hit_material=hit_material,
                blocks=blocks, category_code=score_category, asked_at=asked_at,
                started_all=started_all, cache_key=cache_key,
                reason=("no_candidate" if no_candidate else "below_threshold"),
                best_score=best_score, threshold=threshold,
            )

        # ---------------- 第 7 步：生成（Generator，流式） ----------------
        t0 = start_timer()
        gen_error: Optional[str] = None
        gen_code: Optional[int] = None
        answer: Optional[Answer] = None
        # 图谱支路（P2，仅 graph.enabled=true）：在拒答判定之后、生成之前追加图谱证据块；
        # 不进 Fuser/RRF/Reranker，不影响 dense/sparse、拒答阈值与 hit_material；
        # 图支路失败只丢图谱段并写 TraceEvent(graph)，不影响正常回答
        blocks = _append_graph_blocks(query, blocks, repo, settings, trace)
        try:
            generator = registry.get_component("generator")

            def _on_delta(piece: str) -> None:
                """透传生成增量给 routes_qa 回调（正文含 [n] 引用编号）。"""
                _emit(callbacks, "on_delta", piece)

            answer = generator.generate(query, blocks, _on_delta)
            if answer is None:
                raise RuntimeError("generator returned None")
            answer = Answer(
                text=str(answer.text or ""),
                citations=[list(c) for c in (answer.citations or [])],
                abstained=bool(answer.abstained),
                trace_id=str(trace_id or ""),
            )
        except Exception as exc:
            # 生成失败：模型/生成失败 5004（依赖 5005 透传）；不写 MissedQuestion
            if isinstance(exc, (GatewayError, BizError)) and int(getattr(exc, "code", 0) or 0) == CODE_DEPENDENCY_UNAVAILABLE:
                gen_code = CODE_DEPENDENCY_UNAVAILABLE
            else:
                gen_code = CODE_MODEL_GENERATE_FAILED
            gen_error = type(exc).__name__
            logger.error("生成失败：trace_id=%s code=%s（%s）" % (trace_id, gen_code, gen_error))
            add_event(trace, "generate", input={"query": _query_for_trace(query), "blocks": len(blocks)},
                      output={"error": True, "abstained": True}, elapsed_ms=elapsed_ms(t0), error=gen_error)
            return _error_finish(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, strategy=strategy, hit_material=hit_material,
                error_code=int(gen_code or CODE_MODEL_GENERATE_FAILED), error_message=None,
                asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
            )

        # 生成步骤 Trace（input 含 blocks 摘要；output 含 Answer 摘要与引用一致性检测）
        consistency = _citation_consistency(answer.text, blocks)
        add_event(
            trace, "generate",
            input={"query": _query_for_trace(query), "blocks": _to_jsonable(blocks)},
            output={
                "answer": _to_jsonable(answer),
                "consistency": consistency,
            },
            elapsed_ms=elapsed_ms(t0), error=gen_error,
        )

        # ---------------- 收尾：拒答标记透传（生成器可能返回 abstained=true）/ 引用明细组装 ----------------
        abstained = bool(answer.abstained)
        if abstained:
            # 生成器给出拒答：answer.citations=[]、message 走模块 5 默认，写 MissedQuestion
            answer.citations = []
            # T9 默认口径：done.message.text 与 answer.text 一致（生成器已给出文案则沿用该文案）
            message = build_abstain_message("资料不足", answer.text or None)
            answer.text = message["text"]
            # 拒答话术：可推送提示文案 delta（不回调 on_citation）
            if answer.text:
                _emit(callbacks, "on_delta", answer.text)
            return _finish_and_persist(
                query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
                trace=trace, answer=answer, abstained=True, hit_material=hit_material,
                citations_detail=[], message=message, strategy=strategy, cached=False,
                error=None, asked_at=asked_at, write_missed=True, category_code=score_category,
                emit_citation=False, lanes=lanes, cache_key=cache_key,
                timing_ms=elapsed_ms(started_all),   # 生成器自报拒答同样计入耗时统计
            )

        # 引用明细：经 biz_repo 只读回查组装（仅非拒答；按 cid 升序）
        citations_detail = _build_citation_detail(blocks, repo) if blocks else []
        # 一致性：citations 以 ContextBlock 为准
        return _finish_and_persist(
            query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
            trace=trace, answer=answer, abstained=False, hit_material=hit_material,
            citations_detail=citations_detail, message=None, strategy=strategy, cached=False,
            error=None, asked_at=asked_at, write_missed=False, category_code=None,
            emit_citation=True, lanes=lanes, cache_key=cache_key,
            timing_ms=elapsed_ms(started_all),
        )
    except Exception as exc:
        # 未预期内部异常兜底：error={code:4005}（不写 MissedQuestion），仍尝试写 QaRecord/Trace
        logger.error("问答链路未预期异常：trace_id=%s（%s）" % (trace_id, type(exc).__name__))
        return _error_finish(
            query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
            trace=trace, strategy=strategy, hit_material=False,
            error_code=CODE_QA_INTERNAL, error_message=None,
            asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
        )


# ===========================================================================
# 内部辅助：图谱证据段（模块 10 · 知识图谱支路，仅 graph.enabled=true）
# ===========================================================================
def _append_graph_blocks(query: Query, blocks: list, repo: Any, settings: Any, trace: Trace) -> list:
    """查询图谱证据并追加为独立 ContextBlock（source="kg"，保留全局 [n] 编号）。

    - graph.enabled=false（默认）：直接返回原 blocks，不写 TraceEvent、不调用图库；
    - 启用：经 kg_pipeline 查 1~2 跳事实并回查已发布单元；成功写 TraceEvent(step="graph")，
      每条事实生成一个 ContextBlock（cid 接在检索证据之后递增，origin 标注图谱来源，
      chunk_id 为事实边上的 chunk_id）；无命中写空结果事件；
    - 异常/失败：只丢弃图谱段并写 TraceEvent(step="graph", error=异常类型)，原 blocks 不受影响。
    """
    if not kg_pipeline.graph_enabled(settings):
        return blocks
    t0 = start_timer()
    graph_error: Optional[str] = None
    graph_blocks: list = []
    output: dict = {"entities": [], "facts": [], "dropped": 0}
    try:
        evidence = kg_pipeline.query_graph_evidence(
            str(getattr(query, "text", "") or ""), settings=settings, biz_repo=repo,
        )
        output = {
            "entities": list(evidence.get("entities") or []),
            "facts": len(evidence.get("facts") or []),
            "dropped": int(evidence.get("dropped") or 0),
        }
        next_cid = max([int(getattr(b, "cid", 0) or 0) for b in (blocks or [])] or [0]) + 1
        for fact in evidence.get("facts") or []:
            title = str(fact.get("unit_title") or "")
            origin = kg_pipeline.KG_ORIGIN + ((" › " + title) if title else "")
            graph_blocks.append(ContextBlock(
                cid=next_cid,
                text=kg_pipeline.format_fact_text(fact),
                origin=origin,
                chunk_id=str(fact.get("chunk_id") or ""),
                source="kg",
            ))
            next_cid += 1
    except Exception as exc:
        # 图支路失败：只丢图谱段并记 TraceEvent，不影响正常回答
        graph_error = type(exc).__name__
        logger.warning("图谱证据查询失败，丢弃图谱段继续回答：trace_id=%s（%s）" % (
            getattr(trace, "trace_id", "-"), graph_error))
        graph_blocks = []
    add_event(
        trace, "graph",
        input={"query": str(getattr(query, "text", "") or "")},
        output=output,
        elapsed_ms=elapsed_ms(t0), error=graph_error,
    )
    if not graph_blocks:
        return blocks
    return list(blocks or []) + graph_blocks


# ===========================================================================
# 内部辅助：路由计划校验 / 召回 / 拒答分 / 短路分支
# ===========================================================================
def _default_route_plan(settings: Any) -> RoutePlan:
    """默认路由计划（D12）：retrieve + lanes=["dense","sparse"] + k_per_lane=20/top_n=5/token_budget=4000。"""
    k = settings.get_int("retrieval.k_per_lane", DEFAULT_K_PER_LANE)
    top_n = settings.get_int("retrieval.top_n", DEFAULT_TOP_N)
    budget = settings.get_int("retrieval.token_budget", DEFAULT_TOKEN_BUDGET)
    return RoutePlan(
        strategy=STRATEGY_RETRIEVE,
        lanes=list(DEFAULT_LANES),
        k_per_lane=k if k > 0 else DEFAULT_K_PER_LANE,
        top_n=top_n if top_n > 0 else DEFAULT_TOP_N,
        token_budget=budget if budget > 0 else DEFAULT_TOKEN_BUDGET,
    )


def _is_valid_route_plan(plan: Any) -> bool:
    """校验 RoutePlan 是否合法：strategy 在枚举内（retrieve/abstain/direct；clarify 本期不启用）、
    lanes 非空且均为 dense/sparse、k_per_lane/top_n/token_budget 为正整数。"""
    if not isinstance(plan, RoutePlan):
        return False
    strategy = str(getattr(plan, "strategy", "") or "")
    if strategy not in ROUTE_STRATEGIES:
        return False
    # T10 默认口径：clarify 本期不启用，视为非法计划回退 retrieve
    if strategy == "clarify":
        return False
    lanes = getattr(plan, "lanes", None)
    if not isinstance(lanes, (list, tuple)) or not lanes:
        return False
    if any(str(x) not in DEFAULT_LANES for x in lanes):
        return False
    for attr in ("k_per_lane", "top_n", "token_budget"):
        try:
            if int(getattr(plan, attr, 0) or 0) <= 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _lane_summary(lane_results: dict) -> dict:
    """各路召回结果摘要（Trace 输入用，避免重复保存完整对象）。"""
    return {
        lane: [_to_jsonable(s) for s in (items or [])]
        for lane, items in (lane_results or {}).items()
    }


def _recall_lanes(lanes: list, sub: SubQuery, k: int, trace: Trace) -> dict:
    """并发召回（dense/sparse 线程池）：单路异常丢该路并记 recall:<lane> error。

    Trace 追加顺序：线程内只收集各路结果，全部完成后按 lanes 声明顺序依次 add_event，
    保证 events 顺序稳定（recall:dense 在 recall:sparse 之前）。
    """
    lanes_list = [str(x) for x in lanes or []]
    if not lanes_list:
        return {"results": {}, "errors": {}}
    collected: dict = {}

    def _run(lane: str) -> None:
        """单路召回任务（线程内执行；只收集结果，不直接写 Trace）。"""
        started = start_timer()
        err: Optional[str] = None
        items: list = []
        try:
            retriever = registry.get_retriever(lane)
            items = list(retriever.retrieve(sub, int(k)) or [])
        except Exception as exc:
            # 单路异常局部化：丢该路，另一路继续
            err = type(exc).__name__
            logger.warning("召回单路失败（丢该路）：lane=%s（%s）" % (lane, err))
        collected[lane] = {
            "items": items,
            "error": err,
            "elapsed_ms": elapsed_ms(started),
        }

    # 并发只在召回：线程池并发执行 dense/sparse 两路
    with ThreadPoolExecutor(max_workers=len(lanes_list)) as pool:
        futures = [pool.submit(_run, lane) for lane in lanes_list]
        for fut in futures:
            try:
                fut.result()
            except Exception as exc:
                logger.warning("召回线程异常：%s" % type(exc).__name__)

    # 按 lanes 声明顺序追加 Trace 事件并整理结果（顺序稳定、可回放）
    ordered_results: dict = {}
    ordered_errors: dict = {}
    entry_input = {"sub": _to_jsonable(sub), "k": int(k)}
    for lane in lanes_list:
        info = collected.get(lane) or {"items": [], "error": "ThreadError", "elapsed_ms": 0}
        ordered_results[lane] = info["items"]
        if info["error"]:
            ordered_errors[lane] = info["error"]
        add_event(
            trace, "recall:%s" % lane,
            input=entry_input,
            output={"results": _to_jsonable(info["items"])},
            elapsed_ms=info["elapsed_ms"],
            error=info["error"],
        )
    return {"results": ordered_results, "errors": ordered_errors}


def _abstain_score(settings: Any, lane_results: dict, ranked: list, rerank_applied: bool, repo: Any) -> tuple:
    """计算拒答判定用的最高分与最高分命中单元分类。

    口径（T3 / 模块 5 T1，默认值、待评测校准）：
      - 阈值作用于召回相似度分 / 重排分（0~1），**不对 RRF 融合分直接比较**；
      - abstain.score_source=rerank 且重排真正生效（rerank_applied=True，启用且未降级）→ 取重排后 ranked[0].score；
        重排未启用或失败降级时 ranked[0].score 为 RRF 融合分（≈0.016~0.033），不得用于阈值比较，走 dense_max 分支；
      - 默认 dense_max → 取 dense 路最高相似度分；dense 路无结果/失败时不按阈值拒答，best_score 保持 None
        （不回退 sparse 最高分，sparse 分尺度不保证 0~1）；
      - 返回 (best_score, top_chunk_id, top_category_code)；无候选时 best_score=None。
    """
    source = str(settings.get("abstain.score_source") or "dense_max").strip().lower()
    top_chunk_id = ""
    best_score: Optional[float] = None
    if source == "rerank" and rerank_applied and ranked:
        best_score = float(getattr(ranked[0], "score", 0.0) or 0.0)
        top_chunk_id = str(getattr(getattr(ranked[0], "chunk", None), "chunk_id", "") or "")
    else:
        # 默认 dense_max：阈值只作用于召回相似度分（dense 路最高分）
        dense_items = list(lane_results.get("dense") or [])
        for scored in dense_items:
            try:
                score = float(getattr(scored, "score", 0.0) or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            if best_score is None or score > best_score:
                best_score = score
                top_chunk_id = str(getattr(getattr(scored, "chunk", None), "chunk_id", "") or "")
        if best_score is None:
            # dense 路无结果：有候选但不取分数（best_score=None）→ 不按阈值误拒答，
            # 但最高分命中单元取融合首位用于 MissedQuestion.category_code 回查
            if ranked:
                top_chunk_id = str(getattr(getattr(ranked[0], "chunk", None), "chunk_id", "") or "")

    category_code: Optional[str] = None
    if top_chunk_id:
        try:
            unit = repo.get_unit_by_chunk_id(top_chunk_id)
            if isinstance(unit, dict):
                category_code = str(unit.get("category_code") or "") or None
        except Exception as exc:
            logger.warning("MissedQuestion 分类回查失败：chunk_id=%s（%s）" % (top_chunk_id, type(exc).__name__))
    return best_score, top_chunk_id, category_code


def _citation_consistency(text: str, blocks: list) -> dict:
    """正文 [n] 与 ContextBlock.cid 一致性检测（T8 默认口径：只检测并记录，不改写正文）。"""
    valid = {int(getattr(b, "cid", 0) or 0) for b in (blocks or [])}
    cited = sorted({int(m) for m in re.findall(r"\[(\d+)\]", str(text or ""))})
    missing = sorted(c for c in cited if c not in valid)
    out_of_range = sorted(c for c in cited if c not in valid and c > (max(valid) if valid else 0))
    if missing or out_of_range:
        logger.warning("回答正文引用编号与 ContextBlock 不一致（仅记录）：missing=%s out_of_range=%s" % (
            missing, out_of_range))
    return {"cited": cited, "missing": missing, "out_of_range": out_of_range}


def _short_circuit_abstain(*, query: Query, callbacks: Any, record_id: str, trace_id: str,
                           trace: Trace, strategy: str, lanes: list, asked_at: str,
                           started_all: float, cache_key: Optional[str]) -> QueryResult:
    """strategy=abstain 短路拒答：不进入召回/生成；Trace 只记 rewrite/route/generate 3 步。"""
    t0 = start_timer()
    message = build_abstain_message("资料不足")
    answer = Answer(text=message["text"], citations=[], abstained=True, trace_id=str(trace_id or ""))
    add_event(
        trace, "generate",
        input={"query": _query_for_trace(query), "blocks": 0, "short_circuit": "abstain"},
        output={"answer": _to_jsonable(answer), "message": message},
        elapsed_ms=elapsed_ms(t0), error=None,
    )
    # 拒答可推送提示文案 delta；不回调 on_citation
    _emit(callbacks, "on_delta", answer.text)
    result = _finish_and_persist(
        query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
        trace=trace, answer=answer, abstained=True, hit_material=False,
        citations_detail=[], message=message, strategy=strategy, cached=False,
        error=None, asked_at=asked_at, write_missed=True, category_code=None,
        emit_citation=False, lanes=lanes, cache_key=cache_key,
        timing_ms=elapsed_ms(started_all),
    )
    return result


def _call_answer_directly(generator: Any, query: Query, history: list) -> Answer:
    """调用生成器的 answer_directly：兼容旧签名 answer_directly(q) 与新签名 answer_directly(q, history)。"""
    try:
        import inspect

        params = list(inspect.signature(generator.answer_directly).parameters.values())
        accepts_history = len(params) >= 2 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    except Exception:
        accepts_history = False
    if accepts_history:
        return generator.answer_directly(query, history)
    return generator.answer_directly(query)


def _short_circuit_direct(*, query: Query, callbacks: Any, record_id: str, trace_id: str,
                          trace: Trace, strategy: str, lanes: list, asked_at: str,
                          started_all: float, cache_key: Optional[str]) -> QueryResult:
    """strategy=direct 短路直答（自然闲聊）：Trace 只记 rewrite/route/generate 3 步。

    - 把 Query.history（规范化后最近几轮）传给 generator.answer_directly；
      生成器内部用 llm_gateway 生成自然回复，LLM 失败由生成器返回兜底话术（不抛 5004）；
    - 不召回、不重排、不调用 ContextBuilder（不进入 dense/sparse/Fuser/Reranker/graph）；
    - 不写 MissedQuestion（write_missed=False）；citations=[]；abstained=False；
    - 正常输出 Answer（人工兜底也正常输出，不返回 error）；仅在非 LLM 的未预期异常时走 5004 兜底。
    """
    from rag.contracts.history import normalize_history

    t0 = start_timer()
    history = normalize_history(getattr(query, "history", None) or [])
    try:
        generator = registry.get_component("generator")
        answer = _call_answer_directly(generator, query, history)
        if answer is None:
            raise RuntimeError("generator returned None")
        raw_text = str(answer.text or "")
        # 生成器返回的 Answer：citations 恒为空（直答不引用知识库）；
        # 正常闲聊 LLMGenerator 恒返回 abstained=False；仅兼容旧桩返回 abstained=True 时保留其值
        answer = Answer(
            text=raw_text,
            citations=[],
            abstained=bool(getattr(answer, "abstained", False)),
            trace_id=str(trace_id or ""),
        )
        meta = getattr(generator, "last_direct_meta", None)
        fallback_used = bool(isinstance(meta, dict) and meta.get("fallback"))
        # LLM 调用失败时生成器返回兜底话术：记日志并把失败类型写入 TraceEvent(generate).error
        gen_error = (meta.get("error") if fallback_used and isinstance(meta, dict) else None)
    except Exception as exc:
        logger.error("直答生成失败：trace_id=%s（%s）" % (trace_id, type(exc).__name__))
        add_event(trace, "generate", input={"query": _query_for_trace(query), "direct": True},
                  output={"error": True}, elapsed_ms=elapsed_ms(t0), error=type(exc).__name__)
        return _error_finish(
            query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
            trace=trace, strategy=strategy, hit_material=False,
            error_code=CODE_MODEL_GENERATE_FAILED, error_message=None,
            asked_at=asked_at, lanes=lanes, timing_ms=elapsed_ms(started_all),
        )
    add_event(trace, "generate", input={"query": _query_for_trace(query), "direct": True,
                                        "history_count": len(history)},
              output={"answer": _to_jsonable(answer), "fallback": fallback_used},
              elapsed_ms=elapsed_ms(t0), error=gen_error)
    if answer.text:
        _emit(callbacks, "on_delta", answer.text)
    if answer.abstained:
        # 兼容旧直答桩：生成器自报 abstained 时按拒答展示，但闲聊直答不写 MissedQuestion
        message = build_abstain_message("资料不足")
        answer.citations = []
        answer.text = answer.text or message["text"]
        return _finish_and_persist(
            query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
            trace=trace, answer=answer, abstained=True, hit_material=False,
            citations_detail=[], message=message, strategy=strategy, cached=False,
            error=None, asked_at=asked_at, write_missed=False, category_code=None,
            emit_citation=False, lanes=lanes, cache_key=cache_key,
            timing_ms=elapsed_ms(started_all),   # 直答拒答分支计入耗时统计
        )
    # 闲聊直答：不写 MissedQuestion、不回调 on_citation、不写缓存（citations=[]）
    result = _finish_and_persist(
        query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
        trace=trace, answer=answer, abstained=False, hit_material=False,
        citations_detail=[], message=None, strategy=strategy, cached=False,
        error=None, asked_at=asked_at, write_missed=False, category_code=None,
        emit_citation=False, lanes=lanes, cache_key=cache_key,
        timing_ms=elapsed_ms(started_all),   # 直答分支计入耗时统计
    )
    return result


def _abstain_finish(*, query: Query, callbacks: Any, record_id: str, trace_id: str,
                    trace: Trace, strategy: str, lanes: list, hit_material: bool,
                    blocks: list, category_code: Optional[str], asked_at: str,
                    started_all: float, cache_key: Optional[str],
                    reason: str, best_score: Optional[float], threshold: float) -> QueryResult:
    """无候选或低于阈值拒答：走完主流程 8 步（generate 记拒答输出），写 MissedQuestion，不回调 citation。"""
    t0 = start_timer()
    message = build_abstain_message("资料不足")
    answer = Answer(text=message["text"], citations=[], abstained=True, trace_id=str(trace_id or ""))
    add_event(
        trace, "generate",
        input={"query": _query_for_trace(query), "blocks": len(blocks or []), "abstain_reason": reason},
        output={
            "answer": _to_jsonable(answer),
            "message": message,
            "abstain": {
                "reason": reason,
                "best_score": best_score,
                "threshold": float(threshold),
            },
        },
        elapsed_ms=elapsed_ms(t0), error=None,
    )
    # 拒答可推送提示文案 delta；不回调 on_citation
    _emit(callbacks, "on_delta", answer.text)
    result = _finish_and_persist(
        query=query, callbacks=callbacks, record_id=record_id, trace_id=trace_id,
        trace=trace, answer=answer, abstained=True, hit_material=hit_material,
        citations_detail=[], message=message, strategy=strategy, cached=False,
        error=None, asked_at=asked_at, write_missed=True, category_code=category_code,
        emit_citation=False, lanes=lanes, cache_key=cache_key,
        timing_ms=elapsed_ms(started_all),
    )
    return result


__all__ = [
    "QueryResult",
    "ask",
    "DEFAULT_LANES",
    "DEFAULT_K_PER_LANE",
    "DEFAULT_TOP_N",
    "DEFAULT_TOKEN_BUDGET",
    "DEFAULT_ABSTAIN_THRESHOLD",
]
