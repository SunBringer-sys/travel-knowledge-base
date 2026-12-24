# -*- coding: utf-8 -*-
"""智能问答与引用来源路由（模块 4 · 用户端 07 页接口）。

职责（模块 4 SPEC v1.3 §4.1 / §4.2 / §5）：
  - `POST /api/qa/ask`（SSE 流式）：
      1) 手动解析请求体 JSON（不使用 Pydantic 体参数，避免触发全局 1001 校验响应）：
         JSON 非法 / 非对象 / question 缺失或非字符串 / 去首尾空格后为空 /
         超过 `qa.question_max_length`（默认 1000）/ 含控制字符 → `error_response(4001, ..., 400)`；
         `category_code` 按 SPEC T7 默认不支持：传了也忽略（不参与过滤、不报错）；
      2) 限流：按客户端 IP + 接口（`qa.rate_limit_per_minute` 默认 5 次/分钟）→ 超限
         `error_response(4002, "请求过于频繁，请稍后再试", 429)`，不写业务记录；
      3) 生成 `trace_id`（`trc_` + 12 位十六进制）、`record_id`（`qa_` + 12 位十六进制）与
         `Query(session_id=str(UUID), user_id="anonymous", acl=["public"])`；
      4) 以 SSE 事件流转发模块 7 `query_pipeline.ask(...)` 的回调与结果：
         - `meta`  ← on_meta(dict) 原样作为 data（trace_id/record_id/strategy/lanes/cached）；
         - `delta` ← `{"text": 增量}`；
         - `citation` ← `{"citations": citations_detail}`（仅 on_citation 回调时发送；拒答不回调）；
         - `done`  ← `{"answer": {text, citations, abstained, trace_id}, "abstained",
                       "record_id", "message", "persisted"}`（`result.error` 为空时发送）；
         - `error` ← `{"code", "message", "trace_id"}`（`result.error` 非空或 ask 抛未预期异常时
                       发送 `4005`，发完即结束流、不再发送 `done`；HTTP 仍为 200）。
      5) 执行模型：`query_pipeline.ask` 是同步函数，放到后台线程执行，通过线程安全桥
         （`loop.call_soon_threadsafe` + `asyncio.Queue`）把回调事件实时推成 SSE 事件；
         流程结束把 `QueryResult` 放入队列，由 SSE 生成器收尾。
      6) 断连（默认口径，断连登记口径待确认，见 SPEC §5.3）：发起 ask 前先检查
         `await request.is_disconnected()`，已断开直接结束、不调用 ask（不写 QaRecord）；
         流中途断连停止继续向前端推送并结束流（后台线程无法强杀；`query_pipeline` 自身
         先落库的行为不改）。
  - 本模块不直接调组件或存储（不查库、不调 Milvus/MongoDB/MinIO/模型网关）；不新增错误码与
    状态枚举；错误码只用既有值（4001/4002/4005/5004/5005）。
  - 管理端登录扩展（见 `routes_auth.py`）：本接口保持匿名可用、不要求登录；若请求携带有效
    管理端登录 Cookie，Query.acl 取当前用户 `acl_json`（未登录回退 `["public"]`），
    `Query.user_id` 仍为 `anonymous`。

路由挂载：由 `rag/api/app.py` 的 `ROUTER_MODULES`（`("rag.api.routes_qa", "router")`）自动挂载。
"""
import asyncio
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from rag.api.app import error_response
from rag.contracts.history import (
    HISTORY_MAX_CONTENT_LENGTH,
    HISTORY_MAX_ITEMS,
    normalize_history,
)
from rag.contracts.models import Query
from rag.infra import cache as cache_mod
from rag.infra.config import get_settings
from rag.infra.errors import (
    CODE_QA_INTERNAL,
    CODE_QA_PARAM_INVALID,
    CODE_QA_RATE_LIMITED,
    ERROR_TABLE,
)
from rag.infra.logging import get_logger
from rag.orchestration import query_pipeline

# 路由前缀与标签：/api/qa
router = APIRouter(prefix="/api/qa", tags=["qa"])

# 日志器（模块列记为 routes_qa）
logger = get_logger("routes_qa")

# 问答接口路径（限流维度：IP + 接口）
QA_ASK_ENDPOINT = "/api/qa/ask"

# 默认问题长度上限（SPEC T10：qa.question_max_length=1000，可配置）
DEFAULT_QUESTION_MAX_LENGTH = 1000

# 默认限流阈值（SPEC §4.2：5 次/分钟/IP，可配置 qa.rate_limit_per_minute）
DEFAULT_RATE_LIMIT_PER_MINUTE = 5

# 限流固定窗口（秒；与 infra/cache.py 默认 60 秒窗口一致）
RATE_LIMIT_WINDOW_SEC = 60

# SSE 响应头：禁用缓存与代理缓冲（SPEC §4.1）
SSE_MEDIA_TYPE = "text/event-stream; charset=utf-8"
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))


def _now_iso() -> str:
    """当前时间（ISO 8601 +08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


def _error_message(code: int) -> str:
    """按统一错误码表取默认中文提示（查不到时用问答内部错误默认文案）。"""
    try:
        entry = ERROR_TABLE.get(int(code))
        if entry:
            return str(entry[1])
    except Exception:
        pass
    return "服务异常，请稍后重试"


def _has_illegal_control_char(text: str) -> bool:
    """判断文本是否含非法控制字符（C0 控制符、DEL、C1 控制符）。

    说明（SPEC §5.1）：question 字符集为常规文本，禁止控制字符；制表/换行/回车等
    控制字符同样视为非法（前端为单行输入框）。
    """
    for ch in str(text or ""):
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
    return False


def _sse_event(event: str, data: Any) -> str:
    """格式化一条 SSE 事件：`event: <类型>\\ndata: <json>\\n\\n`（ensure_ascii=False）。"""
    payload = json.dumps(data, ensure_ascii=False)
    return "event: %s\ndata: %s\n\n" % (str(event), payload)


def _safe_list(value: Any) -> list:
    """把值规整为 list（非 list/tuple 时返回空列表；元素原样保留供 JSON 序列化）。"""
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _parse_history(raw_history: Any) -> list:
    """解析并规范化请求体中的可选 history 字段（不因 history 报错，非法项静默忽略/截断）。

    规则：
      - 只接受 [{"role": "user"|"assistant", "content": "..."}]；
      - 非法结构/非法 role/非字符串 content/空内容忽略；
      - 单条 content 最多 2000 字符（截断），最多保留最近 12 条；
      - content 中的非法控制字符替换为空格（不因此拒绝整个请求）。
    返回：list[{"role": ..., "content": ...}]
    """
    if raw_history is None:
        return []
    normalized = normalize_history(raw_history, max_items=HISTORY_MAX_ITEMS,
                                   max_content=HISTORY_MAX_CONTENT_LENGTH)
    cleaned: list = []
    for item in normalized:
        text = "".join(" " if _has_illegal_control_char(ch) else ch for ch in item["content"])
        text = text.strip()
        if text:
            cleaned.append({"role": item["role"], "content": text})
    return cleaned


# ===========================================================================
# 线程安全桥：后台线程（query_pipeline.ask）→ SSE 生成器（asyncio 队列）
# ===========================================================================
class _SseBridge:
    """后台线程到 SSE 事件队列的桥接对象（同时承担 query_pipeline 的回调接口）。

    query_pipeline.ask 的回调（on_meta / on_delta / on_citation）在后台线程被同步调用，
    通过 `loop.call_soon_threadsafe` 把事件按顺序放入 asyncio 队列，保证 SSE 生成器
    可以实时逐条转发。
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: "asyncio.Queue"):
        """初始化桥接对象。

        参数：
            loop: 当前 SSE 生成器所在的事件循环
            queue: 事件队列（元素为 (kind, payload) 元组）
        """
        self._loop = loop
        self._queue = queue

    def _put(self, item: tuple) -> None:
        """线程安全地把消息放入队列（事件循环已关闭时静默忽略）。"""
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
        except Exception:
            # 事件循环已关闭 / 队列不可用：忽略（客户端已断开场景）
            pass

    def on_meta(self, meta: Any) -> None:
        """回调：meta 事件（原样作为 data，含 trace_id/record_id/strategy/lanes/cached）。"""
        self._put(("event", "meta", dict(meta) if isinstance(meta, dict) else {}))

    def on_delta(self, text: Any) -> None:
        """回调：delta 事件（回答增量文本 → {"text": ...}）。"""
        self._put(("event", "delta", {"text": str(text or "")}))

    def on_citation(self, citations: Any) -> None:
        """回调：citation 事件（引用明细列表 → {"citations": [...]}）。"""
        self._put(("event", "citation", {"citations": _safe_list(citations)}))

    def finish_result(self, result: Any) -> None:
        """后台线程结束：投递 QueryResult（成功返回）供 SSE 生成器发 done/error。"""
        self._put(("result", result))

    def finish_exception(self, exc_name: str) -> None:
        """后台线程未预期异常：投递异常摘要，由 SSE 生成器发 error 4005。"""
        self._put(("exception", str(exc_name or "Exception")))


def _run_ask_in_thread(
    query: Query,
    bridge: _SseBridge,
    record_id: str,
    trace_id: str,
) -> None:
    """后台线程执行体：调用模块 7 `query_pipeline.ask`，把最终结果/异常投递给桥接对象。"""
    try:
        result = query_pipeline.ask(query, bridge, record_id=record_id, trace_id=trace_id)
    except Exception as exc:
        # 未预期异常：转 error 事件 4005（HTTP 仍 200）
        logger.error("问答查询链未预期异常：trace_id=%s（%s）" % (trace_id, type(exc).__name__))
        bridge.finish_exception(type(exc).__name__)
        return
    bridge.finish_result(result)


def _done_payload(result: Any, fallback_record_id: str) -> dict:
    """构造 done 事件 data（字段与模块 4 SPEC §4.1 / 模块 7 QueryResult 对齐）。"""
    answer = getattr(result, "answer", None)
    citations: list = []
    if answer is not None:
        citations = [list(c) for c in _safe_list(getattr(answer, "citations", None))]
    answer_text = str(getattr(answer, "text", "") or "")
    answer_abstained = bool(getattr(answer, "abstained", False))
    trace_id = str(getattr(result, "trace_id", "") or getattr(answer, "trace_id", "") or "")
    answer_trace_id = str(getattr(answer, "trace_id", "") or trace_id)
    message = getattr(result, "message", None)
    return {
        "answer": {
            "text": answer_text,
            "citations": citations,
            "abstained": answer_abstained,
            "trace_id": answer_trace_id,
        },
        "abstained": bool(getattr(result, "abstained", False)),
        "record_id": str(getattr(result, "record_id", "") or fallback_record_id or ""),
        "message": dict(message) if isinstance(message, dict) else None,
        "persisted": bool(getattr(result, "persisted", False)),
    }


def _error_payload_from_result(result: Any, fallback_trace_id: str) -> dict:
    """构造 error 事件 data（{code, message, trace_id}）；code 只用既有值 5004/5005/4005。"""
    err = getattr(result, "error", None) or {}
    try:
        code = int(err.get("code") or CODE_QA_INTERNAL)
    except (TypeError, ValueError):
        code = CODE_QA_INTERNAL
    message = str(err.get("message") or "").strip() or _error_message(code)
    trace_id = str(getattr(result, "trace_id", "") or fallback_trace_id or "")
    return {"code": code, "message": message, "trace_id": trace_id}


# ===========================================================================
# SSE 事件流生成器
# ===========================================================================
async def _event_stream(request: Request, query: Query, record_id: str, trace_id: str):
    """SSE 异步生成器：后台线程跑 query_pipeline.ask，实时转发 meta/delta/citation，最后 done/error。

    断连（默认口径，断连登记口径待确认，见 SPEC §5.3）：
      - 发起 ask 前先 `await request.is_disconnected()`，已断开直接结束、不调用 ask（不写 QaRecord）；
      - 流中途检测到断开时停止继续推送并结束流；后台线程无法强杀，query_pipeline 自身先落库的
        行为不改（是否跳过落库待确认）。
    """
    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue" = asyncio.Queue()
    bridge = _SseBridge(loop, queue)

    # 断连检查 1：发起 ask 前已断开 → 不调用 ask、不写业务记录，直接结束流
    try:
        if await request.is_disconnected():
            logger.info("客户端已断开，跳过查询链：trace_id=%s" % trace_id)
            return
    except Exception:
        # is_disconnected 异常按未断开处理（继续正常流程）
        pass

    # 后台线程执行同步查询链（线程为守护线程，无法强杀；结果经队列回传）
    worker = threading.Thread(
        target=_run_ask_in_thread,
        args=(query, bridge, record_id, trace_id),
        name="qa-ask-%s" % trace_id,
        daemon=True,
    )
    worker.start()

    while True:
        try:
            item = await queue.get()
        except asyncio.CancelledError:
            # 流被取消（客户端断开）：停止推送并结束流
            break
        kind = str(item[0]) if isinstance(item, tuple) and item else ""

        if kind == "event":
            event_name = str(item[1])
            event_data = item[2]
            # 断连检查 2：流中途断连 → 停止继续向前端推送并结束流
            try:
                if await request.is_disconnected():
                    logger.info("客户端中途断开，停止推送：trace_id=%s" % trace_id)
                    break
            except Exception:
                pass
            yield _sse_event(event_name, event_data)
            continue

        if kind == "result":
            result = item[1]
            # 若在收尾前客户端已断开，则不再推送 done/error
            try:
                if await request.is_disconnected():
                    break
            except Exception:
                pass
            error = getattr(result, "error", None)
            if error:
                # 流内错误（5004/5005/4005）：发送 error 即结束流、不再发送 done
                yield _sse_event("error", _error_payload_from_result(result, trace_id))
            else:
                yield _sse_event("done", _done_payload(result, record_id))
            break

        if kind == "exception":
            # ask 抛未预期异常：error 4005（HTTP 仍 200）后结束流
            try:
                if await request.is_disconnected():
                    break
            except Exception:
                pass
            yield _sse_event("error", {
                "code": CODE_QA_INTERNAL,
                "message": _error_message(CODE_QA_INTERNAL),
                "trace_id": trace_id,
            })
            break

        # 未知消息类型：忽略继续等待（理论不会出现）
        continue


# ===========================================================================
# 4.1 智能问答（SSE 流式）：POST /api/qa/ask
# ===========================================================================
@router.post("/ask")
async def ask_question(request: Request):
    """智能问答 SSE 接口：校验请求体 → 限流 → 生成 ID/Query → 流式转发查询链结果。

    请求体（JSON）：
        {"question": "用户问题"}；`category_code` 按 SPEC T7 默认忽略（传了不报错、不参与过滤）。
    返回：
        - 参数校验失败：HTTP 400 JSON `{code: 4001, message, data: null}`（不建立 SSE 流）；
        - 限流：HTTP 429 JSON `{code: 4002, message: "请求过于频繁，请稍后再试", data: null}`；
        - 通过：HTTP 200 `text/event-stream`，事件 meta / delta* / citation / done 或 error。
    """
    settings = get_settings()

    # ---------------- 1) 手动解析请求体 JSON（不使用 Pydantic 体参数） ----------------
    try:
        payload = await request.json()
    except Exception:
        return error_response(CODE_QA_PARAM_INVALID, "请求体不是合法的 JSON", 400)
    if not isinstance(payload, dict):
        return error_response(CODE_QA_PARAM_INVALID, "请求体必须为 JSON 对象", 400)

    raw_question = payload.get("question")
    if raw_question is None:
        return error_response(CODE_QA_PARAM_INVALID, "请输入你的旅游问题", 400)
    if not isinstance(raw_question, str):
        return error_response(CODE_QA_PARAM_INVALID, "问题必须为字符串", 400)

    question = raw_question.strip()
    if not question:
        return error_response(CODE_QA_PARAM_INVALID, "请输入你的旅游问题", 400)

    max_length = settings.get_int("qa.question_max_length", DEFAULT_QUESTION_MAX_LENGTH)
    if max_length <= 0:
        max_length = DEFAULT_QUESTION_MAX_LENGTH
    if len(question) > max_length:
        return error_response(CODE_QA_PARAM_INVALID, "问题不能超过 %d 字" % max_length, 400)
    if _has_illegal_control_char(question):
        return error_response(CODE_QA_PARAM_INVALID, "问题包含非法控制字符，请修改后重试", 400)

    # category_code 按 SPEC T7 默认不支持：传了也忽略（不参与过滤、不报错）
    _ = payload.get("category_code")
    # history（用户端优化扩展，可选）：不传时保持原单轮行为；非法项忽略/截断，不因 history 报错
    history = _parse_history(payload.get("history"))

    # ---------------- 2) 限流：按客户端 IP + 接口（默认 5 次/分钟） ----------------
    client_host = getattr(getattr(request, "client", None), "host", None) or "unknown"
    limit = settings.get_int("qa.rate_limit_per_minute", DEFAULT_RATE_LIMIT_PER_MINUTE)
    limit_key = "rate:%s:%s" % (client_host, QA_ASK_ENDPOINT)
    if not cache_mod.hit_rate_limit(limit_key, limit, RATE_LIMIT_WINDOW_SEC):
        logger.warning("问答接口触发限流：ip=%s" % client_host)
        return error_response(CODE_QA_RATE_LIMITED, "请求过于频繁，请稍后再试", 429)

    # ---------------- 3) 生成 trace_id / record_id / session_id 并构造 Query ----------------
    trace_id = "trc_" + uuid.uuid4().hex[:12]
    record_id = "qa_" + uuid.uuid4().hex[:12]
    # 管理端登录扩展：本期问答页仍匿名；若请求携带有效管理端登录 Cookie，则 Query.acl 取
    # 当前用户 acl_json（未登录/无效/过期时回退 ["public"]，不改变匿名问答行为）
    query_acl = ["public"]
    try:
        from rag.api.routes_auth import resolve_user_from_request

        current_user = resolve_user_from_request(request)
        if current_user and isinstance(current_user.get("acl_json"), list) and current_user.get("acl_json"):
            query_acl = [str(x) for x in current_user["acl_json"] if str(x)] or ["public"]
    except Exception:
        query_acl = ["public"]
    query = Query(
        text=question,
        session_id=str(uuid.uuid4()),
        user_id="anonymous",
        acl=query_acl,
        history=history,
    )
    asked_at = _now_iso()   # 本次提问时间（ISO 8601 +08:00；仅记录日志，落库时间由查询链记录）
    logger.info("问答请求进入：trace_id=%s record_id=%s asked_at=%s history_count=%s" % (
        trace_id, record_id, asked_at, len(history)))

    # ---------------- 4) 返回 SSE 流 ----------------
    stream = _event_stream(request=request, query=query, record_id=record_id, trace_id=trace_id)
    return StreamingResponse(stream, media_type=SSE_MEDIA_TYPE, headers=dict(SSE_HEADERS))


__all__ = [
    "router",
    "QA_ASK_ENDPOINT",
    "DEFAULT_QUESTION_MAX_LENGTH",
    "DEFAULT_RATE_LIMIT_PER_MINUTE",
    "ask_question",
]
