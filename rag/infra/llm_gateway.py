# -*- coding: utf-8 -*-
"""大模型网关（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.6 / 总纲 3.7、8.2）：
  - 以 OpenAI 兼容接口调用云端大模型（`llm.provider` / `llm.model`，不写死供应商）；
  - 支持普通调用 chat(messages) -> str 与流式调用 stream_chat(messages, on_delta) -> str
    （流式迭代与回调：逐段把增量文本交给 on_delta(text)）；
  - 超时 `llm.timeout`（默认 60s）；指数退避重试 `llm.max_retries`（默认 2 次）；
    并发上限 `llm.max_concurrency`（默认 5）；
  - 异常统一抛 GatewayError(5004 模型/生成失败)，由编排层（模块 7）映射为
    QueryResult.error / SSE error 事件；错误消息用可读中文，不含密钥与完整请求体。

SDK 约束：openai 客户端类型只在文件内部出现，不向调用方暴露；
单测通过注入 `client`（假客户端）或 `request_fn` 避免连真实 API。
"""
import threading
import time
from typing import Any, Callable, Iterable, Optional

from rag.infra.errors import CODE_MODEL_GENERATE_FAILED, GatewayError

# 默认超时 / 重试 / 并发（与模块 8 SPEC §4.4 配置项一致）
DEFAULT_TIMEOUT = 60
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_CONCURRENCY = 5


class LLMGateway:
    """OpenAI 兼容大模型网关：重试 + 超时 + 并发上限 + 流式回调。"""

    def __init__(
        self,
        provider: str = "openai_compatible",
        model: str = "",
        api_base: str = "",
        api_key: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        client: Optional[Any] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        """初始化大模型网关。

        参数：
            provider: 供应商类型（默认 openai_compatible，不写死具体供应商）
            model: 模型名（C3，由配置指定）
            api_base: OpenAI 兼容接口地址
            api_key: 密钥（只从配置/env 读取，不打印）
            timeout: 单次调用超时（秒）
            max_retries: 失败后指数退避重试次数（默认 2）
            max_concurrency: 并发上限（默认 5）
            client: 可注入的 OpenAI 兼容客户端（单测桩；None 时懒加载真实客户端）
            sleep_fn: 退避等待函数（单测可注入空函数，避免真实等待）
        """
        self.provider = provider or "openai_compatible"
        self.model = model
        self.api_base = api_base
        self.api_key = api_key
        self.timeout = int(timeout or DEFAULT_TIMEOUT)
        self.max_retries = max(0, int(max_retries))
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        self._client = client
        self._sleep = sleep_fn
        self._semaphore = threading.BoundedSemaphore(self.max_concurrency)

    def _get_client(self) -> Any:
        """获取客户端：未注入时懒加载 openai.OpenAI（SDK 类型只在本文件内部使用）。"""
        if self._client is None:
            try:
                from openai import OpenAI  # 外部 SDK 类型只在 infra 内部出现
            except Exception as exc:  # pragma: no cover
                # 只记录异常类型名，不拼接异常文本，避免泄露密钥/请求细节
                raise GatewayError(CODE_MODEL_GENERATE_FAILED, "大模型客户端依赖不可用：%s" % type(exc).__name__) from exc
            self._client = OpenAI(api_key=self.api_key, base_url=self.api_base or None, timeout=self.timeout)
        return self._client

    def _with_retry(self, fn: Callable[[], Any]) -> Any:
        """在并发信号量内执行调用；失败按指数退避重试，最终失败抛 GatewayError(5004)。"""
        last_exc: Optional[BaseException] = None
        attempts = self.max_retries + 1
        with self._semaphore:
            for attempt in range(attempts):
                try:
                    return fn()
                except GatewayError:
                    raise
                except Exception as exc:  # 外部 SDK 异常统一收敛为网关异常
                    last_exc = exc
                    if attempt < attempts - 1:
                        # 指数退避：0.5s、1.0s、2.0s …
                        try:
                            self._sleep(0.5 * (2 ** attempt))
                        except Exception:
                            pass
        raise GatewayError(CODE_MODEL_GENERATE_FAILED, "大模型调用失败：%s" % _safe_err(last_exc)) from last_exc

    def chat(self, messages: list[dict]) -> str:
        """普通（非流式）对话：messages=[{"role":..., "content":...}] → 回答文本。"""
        client = self._get_client()

        def _call() -> str:
            resp = client.chat.completions.create(
                model=self.model, messages=messages, timeout=self.timeout
            )
            return _extract_content(resp)

        return self._with_retry(_call)

    def stream_chat(self, messages: list[dict], on_delta: Optional[Callable[[str], None]] = None) -> str:
        """流式对话：逐段调用 on_delta(text) 回调，返回完整回答文本。

        兼容两种流式形态：
          1. OpenAI SDK：create(..., stream=True) 返回可迭代的 chunk（chunk.choices[0].delta.content）；
          2. 注入的假客户端：返回可迭代的字符串或 {"delta": "..."} 字典。
        重试约束：已经通过 on_delta 发出过增量后不再重试（避免重复输出），
        流中途异常直接抛 GatewayError(5004)。
        """
        client = self._get_client()
        # 是否已通过 on_delta 向外发出过增量（发出过则禁止重试，防止用户看到重复内容）
        emitted = {"any": False}

        def _call() -> str:
            try:
                stream = client.chat.completions.create(
                    model=self.model, messages=messages, timeout=self.timeout, stream=True
                )
                parts: list[str] = []
                for chunk in _iter_stream(stream):
                    piece = _extract_delta(chunk)
                    if not piece:
                        continue
                    parts.append(piece)
                    if on_delta is not None:
                        on_delta(piece)
                        # 增量已发出：后续再异常也不能重试
                        emitted["any"] = True
                return "".join(parts)
            except GatewayError:
                raise
            except Exception as exc:
                if emitted["any"]:
                    # 已发出过增量：不重试，直接转为 GatewayError(5004) 抛出（_with_retry 对 GatewayError 不重试）
                    raise GatewayError(
                        CODE_MODEL_GENERATE_FAILED, "大模型流式调用中断：%s" % _safe_err(exc)
                    ) from exc
                # 尚未发出任何增量：交给 _with_retry 走指数退避重试
                raise

        return self._with_retry(_call)


def _iter_stream(stream: Any) -> Iterable[Any]:
    """把流式返回值统一为可迭代对象（兼容列表/生成器/SDK 流对象）。"""
    if stream is None:
        return []
    try:
        return iter(stream)
    except TypeError:
        return [stream]


def _extract_content(resp: Any) -> str:
    """从普通响应中提取文本内容（兼容 SDK 响应与假字典）。"""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        if "content" in resp:
            return str(resp["content"] or "")
        choices = resp.get("choices") or []
    else:
        choices = getattr(resp, "choices", None) or []
    if not choices:
        return ""
    first = choices[0]
    if isinstance(first, dict):
        msg = first.get("message") or {}
        return str(msg.get("content") or "")
    msg = getattr(first, "message", None)
    return str(getattr(msg, "content", "") or "")


def _extract_delta(chunk: Any) -> str:
    """从流式分片中提取增量文本（兼容 SDK chunk、字符串、{"delta": ...} 字典）。"""
    if chunk is None:
        return ""
    if isinstance(chunk, str):
        return chunk
    if isinstance(chunk, dict):
        if "delta" in chunk:
            return str(chunk.get("delta") or "")
        if "content" in chunk:
            return str(chunk.get("content") or "")
        choices = chunk.get("choices") or []
    else:
        choices = getattr(chunk, "choices", None) or []
    if not choices:
        return ""
    first = choices[0]
    if isinstance(first, dict):
        delta = first.get("delta") or {}
        return str(delta.get("content") or "")
    delta = getattr(first, "delta", None)
    return str(getattr(delta, "content", "") or "")


def _safe_err(exc: Optional[BaseException]) -> str:
    """把异常转为可读中文摘要：只保留异常类型名，不拼接异常文本（避免泄露密钥/请求体）。"""
    if exc is None:
        return "未知错误"
    return type(exc).__name__


# ---------------------------------------------------------------------------
# 模块级单例与注入口
# ---------------------------------------------------------------------------
_gateway: Optional[LLMGateway] = None
_gateway_lock = threading.Lock()


def get_llm_gateway() -> LLMGateway:
    """获取模块级大模型网关（未初始化时按当前配置懒加载）。"""
    global _gateway
    if _gateway is None:
        with _gateway_lock:
            if _gateway is None:
                from rag.infra.config import get_settings

                s = get_settings()
                _gateway = LLMGateway(
                    provider=str(s.get("llm.provider") or "openai_compatible"),
                    model=str(s.get("llm.model") or ""),
                    api_base=str(s.get("llm.api_base") or ""),
                    api_key=str(s.get("llm.api_key") or ""),
                    timeout=int(s.get("llm.timeout") or DEFAULT_TIMEOUT),
                    max_retries=int(s.get("llm.max_retries") if s.get("llm.max_retries") is not None else DEFAULT_MAX_RETRIES),
                    max_concurrency=int(s.get("llm.max_concurrency") or DEFAULT_MAX_CONCURRENCY),
                )
    return _gateway


def set_llm_gateway(gateway: Optional[LLMGateway]) -> None:
    """注入/替换大模型网关（依赖注入入口；传 None 恢复懒加载）。"""
    global _gateway
    _gateway = gateway


__all__ = [
    "DEFAULT_TIMEOUT",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_MAX_CONCURRENCY",
    "LLMGateway",
    "get_llm_gateway",
    "set_llm_gateway",
]
