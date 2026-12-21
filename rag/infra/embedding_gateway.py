# -*- coding: utf-8 -*-
"""嵌入模型网关（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.6 / 总纲 3.7、D16）：
  - BGE-M3 嵌入：`embedding.provider=local`（本地 CPU，默认）或 `api`（备用）；
  - 输出稠密（dense）+ 稀疏（sparse）+ `model_name` / `model_version`
    （写入 `VectorRecord.model_name/model_version`，禁止混用不同版本向量）；
  - 批量 `embedding.batch_size`（默认 16）与并发上限 `embedding.max_concurrency`（默认 2，T14）；
  - 方法：embed_documents(texts) -> list[{dense, sparse, model_name, model_version}]
          embed_query(text) -> {dense, sparse?}；
  - 失败统一抛 GatewayError(5005 依赖服务不可用/超时)，由模块 6/7 映射；
  - 重依赖懒加载：FlagEmbedding / torch 只在真正做本地嵌入时才 import，单测用注入
    的假 embed_fn / 假客户端，不触发大包加载。

SDK 约束：FlagEmbedding / torch / openai 客户端类型只在文件内部出现。
"""
import threading
import time
from typing import Any, Callable, Optional

from rag.infra.errors import CODE_DEPENDENCY_UNAVAILABLE, GatewayError

# 默认批量与并发（T14，待 C1 确认后调整）
DEFAULT_BATCH_SIZE = 16
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_MODEL_NAME = "BAAI/bge-m3"
DEFAULT_MODEL_VERSION = "1.0"
DEFAULT_RETRIES = 2


class EmbeddingGateway:
    """嵌入网关：本地 BGE-M3（默认）或 HTTP API 备用；批量 + 并发上限 + 有限重试。"""

    def __init__(
        self,
        provider: str = "local",
        model_name: str = DEFAULT_MODEL_NAME,
        model_version: str = DEFAULT_MODEL_VERSION,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        api_base: str = "",
        api_key: str = "",
        timeout: int = 30,
        max_retries: int = DEFAULT_RETRIES,
        embed_fn: Optional[Callable[[list[str]], list[dict]]] = None,
        query_fn: Optional[Callable[[str], dict]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        """初始化嵌入网关。

        参数：
            provider: "local"（本地模型，默认）或 "api"（HTTP 服务）
            model_name / model_version: 嵌入模型名与版本（写入向量记录）
            batch_size: 单批文本数上限
            max_concurrency: 并发批次上限
            api_base / api_key: provider=api 时的服务地址与密钥
            timeout: 请求超时（秒）
            max_retries: 调用失败重试次数（默认 2 次指数退避）
            embed_fn: 可注入的文档嵌入函数（单测/替换实现；入参 list[str] → list[dict]）
            query_fn: 可注入的查询嵌入函数（单测/替换实现；入参 str → dict）
            sleep_fn: 退避等待函数（单测可注入空函数）
        """
        self.provider = (provider or "local").lower()
        self.model_name = model_name or DEFAULT_MODEL_NAME
        self.model_version = str(model_version or DEFAULT_MODEL_VERSION)
        self.batch_size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        self.api_base = api_base
        self.api_key = api_key
        self.timeout = int(timeout)
        self.max_retries = max(0, int(max_retries))
        self._embed_fn = embed_fn
        self._query_fn = query_fn
        self._sleep = sleep_fn
        self._semaphore = threading.BoundedSemaphore(self.max_concurrency)
        self._local_model: Optional[Any] = None
        self._local_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 本地模型懒加载 / API 客户端（重依赖只在此时 import）
    # ------------------------------------------------------------------
    def _get_local_model(self) -> Any:
        """懒加载本地 BGE-M3 模型（FlagEmbedding / torch 只在真正本地嵌入时才 import）。"""
        if self._local_model is None:
            with self._local_lock:
                if self._local_model is None:
                    try:
                        from FlagEmbedding import BGEM3FlagModel  # 重依赖，延迟 import
                    except Exception as exc:  # pragma: no cover - 运行环境无本地模型库时
                        raise GatewayError(
                            CODE_DEPENDENCY_UNAVAILABLE,
                            "本地嵌入模型依赖（FlagEmbedding）不可用：%s" % type(exc).__name__,
                        ) from exc
                    try:
                        self._local_model = BGEM3FlagModel(self.model_name, use_fp16=False)
                    except Exception as exc:
                        raise GatewayError(
                            CODE_DEPENDENCY_UNAVAILABLE, "本地嵌入模型加载失败：%s" % type(exc).__name__
                        ) from exc
        return self._local_model

    def _call_with_retry(self, fn: Callable[[], Any]) -> Any:
        """执行嵌入调用；失败按指数退避重试，最终抛 GatewayError(5005)。"""
        attempts = self.max_retries + 1
        last_exc: Optional[BaseException] = None
        with self._semaphore:
            for attempt in range(attempts):
                try:
                    return fn()
                except GatewayError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt < attempts - 1:
                        try:
                            self._sleep(0.5 * (2 ** attempt))
                        except Exception:
                            pass
        raise GatewayError(
            CODE_DEPENDENCY_UNAVAILABLE, "嵌入服务不可用：%s" % type(last_exc).__name__
        ) from last_exc

    # ------------------------------------------------------------------
    # 单批嵌入（统一输出 dense + sparse + model_name + model_version）
    # ------------------------------------------------------------------
    def _embed_batch(self, texts: list[str]) -> list[dict]:
        """对一批文本做嵌入（按 provider 分派），返回每条带 dense/sparse/model 版本。"""
        if self._embed_fn is not None:
            raw = self._call_with_retry(lambda: self._embed_fn(list(texts)))
            return [self._normalize(item) for item in (raw or [])]
        if self.provider == "api":
            return self._embed_batch_api(texts)
        return self._embed_batch_local(texts)

    def _embed_batch_local(self, texts: list[str]) -> list[dict]:
        """本地 BGE-M3 嵌入（不做重试包装之外的业务处理）。"""
        model = self._get_local_model()

        def _call() -> list[dict]:
            out = model.encode(list(texts), return_dense=True, return_sparse=True, return_colbert_vecs=False)
            dense_vecs = out.get("dense_vecs") if isinstance(out, dict) else getattr(out, "dense_vecs", None)
            sparse_vecs = out.get("lexical_weights") if isinstance(out, dict) else getattr(out, "lexical_weights", None)
            result = []
            for i in range(len(texts)):
                dense = dense_vecs[i] if dense_vecs is not None else []
                sparse = sparse_vecs[i] if sparse_vecs is not None else {}
                result.append(self._normalize({"dense": _to_floats(dense), "sparse": _to_sparse_dict(sparse)}))
            return result

        return self._call_with_retry(_call)

    def _embed_batch_api(self, texts: list[str]) -> list[dict]:
        """备用：通过 OpenAI 兼容接口调用嵌入服务（httpx 延迟 import）。"""
        def _call() -> list[dict]:
            try:
                import httpx
            except Exception as exc:  # pragma: no cover
                raise GatewayError(CODE_DEPENDENCY_UNAVAILABLE, "httpx 依赖不可用") from exc
            headers = {"Authorization": "Bearer %s" % self.api_key} if self.api_key else {}
            resp = httpx.post(
                "%s/embeddings" % self.api_base.rstrip("/"),
                json={"model": self.model_name, "input": list(texts)},
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or []
            result = []
            for item in sorted(data, key=lambda d: d.get("index", 0)):
                dense = _to_floats(item.get("embedding"))
                sparse = item.get("sparse") or {}
                result.append(self._normalize({"dense": dense, "sparse": _to_sparse_dict(sparse)}))
            return result

        return self._call_with_retry(_call)

    def _normalize(self, item: Any) -> dict:
        """统一单条嵌入输出为 {dense, sparse, model_name, model_version}。"""
        if isinstance(item, dict):
            dense = item.get("dense", item.get("dense_vecs", []))
            sparse = item.get("sparse", item.get("lexical_weights", {}))
        else:
            dense = getattr(item, "dense", [])
            sparse = getattr(item, "sparse", {})
        return {
            "dense": _to_floats(dense),
            "sparse": _to_sparse_dict(sparse),
            "model_name": self.model_name,
            "model_version": self.model_version,
        }

    # ------------------------------------------------------------------
    # 对外方法
    # ------------------------------------------------------------------
    def embed_documents(self, texts: list[str]) -> list[dict]:
        """批量嵌入文档：按 batch_size 分批，逐批输出 {dense, sparse, model_name, model_version}。"""
        items = [str(t) for t in (texts or [])]
        result: list[dict] = []
        for start in range(0, len(items), self.batch_size):
            batch = items[start:start + self.batch_size]
            result.extend(self._embed_batch(batch))
        return result

    def embed_query(self, text: str) -> dict:
        """嵌入查询文本：返回 {dense, sparse?, model_name, model_version}。

        说明：稀疏查询向量（sparse）为可选字段（模块 8 SPEC §3.2 待确认口径）；
        默认同时返回 dense 与 sparse，调用方按需取用。
        """
        if self._query_fn is not None:
            raw = self._call_with_retry(lambda: self._query_fn(str(text)))
            return self._normalize(raw)
        # 复用文档嵌入路径（BGE-M3 同一模型可编码查询与文档）
        out = self._embed_batch([str(text)])
        return out[0] if out else self._normalize({"dense": [], "sparse": {}})


def _to_floats(vec: Any) -> list[float]:
    """把向量（list/numpy 数组/None）转为 Python float 列表。"""
    if vec is None:
        return []
    try:
        return [float(x) for x in list(vec)]
    except Exception:
        return []


def _to_sparse_dict(sparse: Any) -> dict:
    """把稀疏表示（dict[词项→权重] / numpy / 其他）规范为 dict[str, float]。"""
    if not sparse:
        return {}
    if isinstance(sparse, dict):
        return {str(k): float(v) for k, v in sparse.items()}
    try:
        # 形如 {"indices": [...], "values": [...]} 或 (indices, values) 的稀疏输出
        if isinstance(sparse, (list, tuple)) and len(sparse) == 2:
            keys, vals = sparse
            return {str(k): float(v) for k, v in zip(keys, vals)}
        if isinstance(sparse, dict):  # pragma: no cover
            return {str(k): float(v) for k, v in sparse.items()}
    except Exception:
        return {}
    return {}


# ---------------------------------------------------------------------------
# 模块级单例与注入口
# ---------------------------------------------------------------------------
_gateway: Optional[EmbeddingGateway] = None
_gateway_lock = threading.Lock()


def get_embedding_gateway() -> EmbeddingGateway:
    """获取模块级嵌入网关（未初始化时按当前配置懒加载）。"""
    global _gateway
    if _gateway is None:
        with _gateway_lock:
            if _gateway is None:
                from rag.infra.config import get_settings

                s = get_settings()
                _gateway = EmbeddingGateway(
                    provider=str(s.get("embedding.provider") or "local"),
                    model_name=str(s.get("embedding.model_name") or DEFAULT_MODEL_NAME),
                    model_version=str(s.get("embedding.model_version") or DEFAULT_MODEL_VERSION),
                    batch_size=int(s.get("embedding.batch_size") or DEFAULT_BATCH_SIZE),
                    max_concurrency=int(s.get("embedding.max_concurrency") or DEFAULT_MAX_CONCURRENCY),
                    api_base=str(s.get("llm.api_base") or ""),
                    api_key=str(s.get("llm.api_key") or ""),
                )
    return _gateway


def set_embedding_gateway(gateway: Optional[EmbeddingGateway]) -> None:
    """注入/替换嵌入网关（依赖注入入口；传 None 恢复懒加载）。"""
    global _gateway
    _gateway = gateway


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MODEL_NAME",
    "DEFAULT_MODEL_VERSION",
    "EmbeddingGateway",
    "get_embedding_gateway",
    "set_embedding_gateway",
]
