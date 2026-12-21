# -*- coding: utf-8 -*-
"""日志初始化（模块 8 · 基础设施层）。

日志规范（总纲 7.6 / 模块 8 SPEC §5.7）：
  - 文件：`data/logs/app.log`（配置项 `logging.path`），按天滚动
    （TimedRotatingFileHandler，保留 `logging.keep_days` 天，默认 7）；
  - 格式：`时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容`
    （缺失的标识用 `-` 占位）；
  - 级别：INFO 记录请求、任务、状态变更；WARN/ERROR 记录校验失败、解析失败、
    组件降级、外部依赖错误；
  - 绝不打印密钥、完整提示词、证据原文（只记 trace_id 与摘要/截断文本）。

用法：
    from rag.infra.logging import get_logger
    log = get_logger("api")
    log.info("service started", extra={"trace_id": "-", "material_id": "-", "unit_id": "-"})
"""
import logging
import os
import re
from logging.handlers import TimedRotatingFileHandler
from typing import Optional

# 日志格式：时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(module_name)s | %(trace_id)s/%(material_id)s/%(unit_id)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# 日志中必须脱敏的敏感模式（兜底：即使调用方误传，也不把密钥写进日志）
_SECRET_PATTERNS = [
    re.compile(r"(sk-[A-Za-z0-9_\-]{8,})"),                 # OpenAI 风格密钥
    re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)(\S+)"),        # api_key=xxx
    re.compile(r"(?i)(secret[_-]?key\s*[=:]\s*)(\S+)"),     # secret_key=xxx
    re.compile(r"(?i)(password\s*[=:]\s*)(\S+)"),           # password=xxx
]

# 模块级日志器缓存：同一 name 只初始化一次，避免重复挂 handler
_loggers: dict[str, logging.Logger] = {}
_initialized_path: Optional[str] = None


def mask_secrets(text: str) -> str:
    """对日志文本做敏感信息脱敏（密钥/密码替换为 ***）。"""
    if not isinstance(text, str):
        text = str(text)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: m.group(1) + "***", text)
        else:
            text = pattern.sub("***", text)
    return text


class _ContextFilter(logging.Filter):
    """补齐 trace_id / material_id / unit_id / module_name 默认值，并对消息脱敏。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """为日志记录补默认字段，避免格式化时缺键报错。"""
        for attr in ("trace_id", "material_id", "unit_id"):
            if not hasattr(record, attr) or getattr(record, attr) in (None, ""):
                setattr(record, attr, "-")
        if not hasattr(record, "module_name") or not getattr(record, "module_name"):
            # 模块名取自日志器名：travel_kb.api → api；无子名时用默认 app
            record.module_name = record.name.split(".")[-1] if "." in record.name else "app"
        # 对最终消息做脱敏（不打印密钥）
        try:
            record.msg = mask_secrets(record.getMessage())
            record.args = ()
        except Exception:
            # 脱敏失败时不阻断日志，但放弃打印原始参数，防止密钥泄露
            record.msg = "[日志消息格式化失败，已省略]"
            record.args = ()
        return True


def setup_logging(
    log_path: Optional[str] = None,
    level: str = "INFO",
    keep_days: int = 7,
    module_name: str = "app",
) -> logging.Logger:
    """初始化根日志器（按天滚动文件 + 控制台），返回根日志器。

    参数：
        log_path: 日志文件路径（默认取配置项 logging.path，即 data/logs/app.log）
        level: 日志级别（默认取配置项 logging.level）
        keep_days: 历史保留天数（默认取配置项 logging.keep_days=7）
        module_name: 默认模块标识
    说明：幂等——重复调用不会重复挂 handler；目录不存在时自动创建。
    """
    global _initialized_path

    root = logging.getLogger("travel_kb")
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    root.propagate = False

    if _initialized_path is not None:
        return root

    fmt = logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT)
    ctx_filter = _ContextFilter()

    # 控制台 handler（开发调试用；同样套用统一格式与脱敏）
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(ctx_filter)
    root.addHandler(console)

    # 文件 handler：按天滚动，保留 keep_days 天
    if log_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            file_handler = TimedRotatingFileHandler(
                log_path, when="midnight", interval=1, backupCount=max(1, int(keep_days)), encoding="utf-8"
            )
            file_handler.suffix = "%Y-%m-%d"
            file_handler.setFormatter(fmt)
            file_handler.addFilter(ctx_filter)
            root.addHandler(file_handler)
            _initialized_path = log_path
        except Exception:
            # 文件 handler 创建失败不阻断进程启动（只保留控制台日志）
            root.addHandler(_ErrorNoteHandler("日志文件初始化失败，已降级为仅控制台日志"))
    return root


class _ErrorNoteHandler(logging.Handler):
    """内部兜底 handler：文件日志初始化失败时在控制台提示一次。"""

    def __init__(self, note: str):
        """保存提示文案。"""
        super().__init__(level=logging.WARNING)
        self._note = note

    def emit(self, record: logging.LogRecord) -> None:
        """输出提示（不打印任何配置值/密钥）。"""
        try:
            print("[logging] %s" % self._note)
        except Exception:
            pass


def get_logger(name: str = "app") -> logging.Logger:
    """获取带统一格式的子日志器（模块名写入日志的“模块”列）。

    参数：
        name: 模块/子日志器名（如 "api"、"worker"、"biz_repo"）
    返回：
        已配置统一格式与脱敏 filter 的 logging.Logger
    """
    full_name = "travel_kb.%s" % name
    if full_name in _loggers:
        return _loggers[full_name]
    root = logging.getLogger("travel_kb")
    logger = logging.getLogger(full_name)
    logger.setLevel(root.level)
    # propagate=True：交给 travel_kb 根日志器统一输出（格式里的模块名由 _ContextFilter 从日志器名取得）
    logger.propagate = True
    _loggers[full_name] = logger
    return logger


def reset_logging_for_tests() -> None:
    """清空模块级日志器缓存（仅供单测使用）。"""
    global _initialized_path
    root = logging.getLogger("travel_kb")
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    _loggers.clear()
    _initialized_path = None


__all__ = [
    "LOG_FORMAT",
    "DATE_FORMAT",
    "mask_secrets",
    "setup_logging",
    "get_logger",
    "reset_logging_for_tests",
]
