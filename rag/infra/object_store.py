# -*- coding: utf-8 -*-
"""MinIO 对象存储封装（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.4 / 总纲 7.5）：
  - 桶：默认 `travel-kb`（配置项 `minio.bucket`）；不存在时启动创建（幂等）；
  - 对象键：`materials/{category_code}/{material_id}/{version}/{filename}`；
    重新上传写入新版本路径，旧路径保留；
  - 方法：put(key, data) / get(key) / exists(key)；路径遍历（`..`、绝对路径）
    一律拒绝（抛 ValueError）；上传校验（格式/大小/编码）由模块 1 负责，本封装只做存取；
  - 写入失败抛 BizError(5001)，由模块 1 映射为“文件存储写入失败”。

SDK 约束：minio 客户端类型只在文件内部出现，不暴露给上层。
"""
import io
import os
import threading
from typing import Any, Optional

from rag.infra.errors import (
    CODE_DEPENDENCY_UNAVAILABLE,
    CODE_OBJECT_STORE_FAILED,
    BizError,
)


def build_object_key(category_code: str, material_id: str, version: str, filename: str) -> str:
    """构造资料原文件对象键：`materials/{category_code}/{material_id}/{version}/{filename}`。

    对 filename 做路径清洗（只保留基本名，拒绝 `..` 与路径分隔符注入）。
    """
    for label, val in (("category_code", category_code), ("material_id", material_id), ("version", version)):
        if not val or "/" in str(val) or "\\" in str(val) or ".." in str(val):
            raise ValueError("非法对象键片段：%s" % label)
    clean_name = sanitize_filename(filename)
    return "materials/%s/%s/%s/%s" % (category_code, material_id, version, clean_name)


def sanitize_filename(filename: str) -> str:
    """清洗文件名：取基本名并拒绝空名、`..`、绝对路径与路径分隔符（防路径遍历）。"""
    if filename is None:
        raise ValueError("文件名不能为空")
    name = str(filename).strip()
    if not name or name in (".", ".."):
        raise ValueError("非法文件名")
    # 统一分隔符后只取最后一段；含 ".." 或绝对路径标记一律拒绝
    unified = name.replace("\\", "/")
    if unified.startswith("/") or ".." in unified.split("/") or ":" in unified.split("/")[0]:
        raise ValueError("非法文件名（禁止路径遍历/绝对路径）")
    base = os.path.basename(unified)
    if not base or base in (".", ".."):
        raise ValueError("非法文件名")
    return base


def validate_object_key(key: str) -> str:
    """校验对象键：禁止空键、绝对路径、`..` 段、反斜杠与空段。"""
    if not key or not isinstance(key, str):
        raise ValueError("对象键不能为空")
    if key.startswith("/") or "\\" in key:
        raise ValueError("非法对象键（禁止绝对路径/反斜杠）")
    parts = key.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("非法对象键（禁止空段/./..）")
    return key


class MinioObjectStore:
    """MinIO 对象存储封装：put / get / exists（桶懒创建，幂等）。"""

    def __init__(
        self,
        endpoint: str = "",
        access_key: str = "",
        secret_key: str = "",
        bucket: str = "travel-kb",
        secure: bool = False,
        client: Optional[Any] = None,
    ):
        """初始化对象存储封装。

        参数：
            endpoint: MinIO 地址（如 192.168.10.150:9000）
            access_key / secret_key: 访问密钥（只从配置/env 读取，不打印）
            bucket: 桶名（默认 travel-kb）
            secure: 是否 HTTPS
            client: 可注入的 MinIO 客户端桩（单测用；None 时懒加载真实客户端）
        """
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.secure = secure
        self._client = client
        self._bucket_ready = False
        self._lock = threading.Lock()

    def _get_client(self) -> Any:
        """获取 MinIO 客户端并确保桶存在（幂等；真实环境才 import minio SDK）。"""
        with self._lock:
            if self._client is None:
                try:
                    from minio import Minio  # 外部 SDK 只在 infra 内部出现
                except Exception as exc:  # pragma: no cover
                    raise BizError(CODE_OBJECT_STORE_FAILED, "MinIO 客户端依赖不可用：%s" % exc) from exc
                self._client = Minio(
                    self.endpoint,
                    access_key=self.access_key,
                    secret_key=self.secret_key,
                    secure=self.secure,
                )
            if not self._bucket_ready:
                try:
                    if not self._client.bucket_exists(self.bucket):
                        self._client.make_bucket(self.bucket)
                    self._bucket_ready = True
                except BizError:
                    raise
                except Exception as exc:
                    raise BizError(CODE_OBJECT_STORE_FAILED, "MinIO 桶初始化失败：%s" % exc) from exc
            return self._client

    def put(self, key: str, data: Any) -> None:
        """写入对象（key 需先通过路径遍历校验；data 可为 bytes/str/文件对象）。"""
        validate_object_key(key)
        client = self._get_client()
        try:
            if isinstance(data, str):
                data = data.encode("utf-8")
            if isinstance(data, (bytes, bytearray)):
                stream = io.BytesIO(bytes(data))
                length = len(data)
            else:
                # 文件对象：读取剩余内容确定长度（试手项目文件 ≤ 10MB，直接读入内存）
                content = data.read()
                if isinstance(content, str):
                    content = content.encode("utf-8")
                stream = io.BytesIO(content)
                length = len(content)
            client.put_object(self.bucket, key, stream, length)
        except BizError:
            raise
        except Exception as exc:
            raise BizError(CODE_OBJECT_STORE_FAILED, "原文件写入 MinIO 失败：%s" % exc) from exc

    def get(self, key: str) -> bytes:
        """读取对象内容（bytes）；读取失败抛 BizError(5005 依赖不可用或 5001)。"""
        validate_object_key(key)
        client = self._get_client()
        response = None
        try:
            response = client.get_object(self.bucket, key)
            return response.read()
        except BizError:
            raise
        except Exception as exc:
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "原文件读取失败：%s" % exc) from exc
        finally:
            if response is not None:
                try:
                    response.close()
                    response.release_conn()
                except Exception:
                    pass

    def exists(self, key: str) -> bool:
        """判断对象是否存在。

        仅“对象不存在”（NoSuchKey / NotFound）返回 False；
        其它异常（网络/认证/服务不可用等）一律抛 BizError(5005 依赖不可用)。
        """
        validate_object_key(key)
        client = self._get_client()
        try:
            client.stat_object(self.bucket, key)
            return True
        except BizError:
            raise
        except Exception as exc:
            # 区分“对象不存在”与“依赖异常”：按异常类型名/消息识别 NoSuchKey/NotFound
            name = type(exc).__name__.lower()
            text = str(exc).lower()
            if "nosuchkey" in name or "notfound" in name or "nosuchkey" in text or "not found" in text:
                return False
            # 其它异常属于依赖不可用：按 5005 抛出，交由上层处理
            raise BizError(CODE_DEPENDENCY_UNAVAILABLE, "原文件存在性检查失败：%s" % type(exc).__name__) from exc


# ---------------------------------------------------------------------------
# 模块级单例与注入口
# ---------------------------------------------------------------------------
_object_store: Optional[MinioObjectStore] = None
_object_store_lock = threading.Lock()


def get_object_store() -> MinioObjectStore:
    """获取模块级对象存储实例（未初始化时按当前配置懒加载；桶在首次使用时创建）。"""
    global _object_store
    if _object_store is None:
        with _object_store_lock:
            if _object_store is None:
                from rag.infra.config import get_settings

                s = get_settings()
                _object_store = MinioObjectStore(
                    endpoint=str(s.get("minio.endpoint") or ""),
                    access_key=str(s.get("minio.access_key") or ""),
                    secret_key=str(s.get("minio.secret_key") or ""),
                    bucket=str(s.get("minio.bucket") or "travel-kb"),
                )
    return _object_store


def set_object_store(store: Optional[MinioObjectStore]) -> None:
    """注入/替换对象存储实例（依赖注入入口；传 None 恢复懒加载）。"""
    global _object_store
    _object_store = store


__all__ = [
    "build_object_key",
    "sanitize_filename",
    "validate_object_key",
    "MinioObjectStore",
    "get_object_store",
    "set_object_store",
]
