# -*- coding: utf-8 -*-
"""进程入口（模块 8 · 应用入口）。

启动角色（模块 8 SPEC §4.3）：
  python -m rag.main api      # 查询 API 进程：加载配置/日志 → 建表与五类分类预置 → uvicorn 启动 app
  python -m rag.main worker   # 导入 Worker 进程：加载配置/日志 → 调用模块 6 run_worker_loop()
  python -m rag.main model    # 模型服务进程（可选）：默认不实现（T13，使用外部 API/本地模型库）

硬规则：
  - api 与 worker 分进程、不共享内存缓存；任务通过 SQLite import_job 传递；
  - main.py 只负责角色启动与配置加载，不重复实现业务逻辑；
  - worker 角色延迟 import 模块 6 的 import_pipeline.run_worker_loop（尚未落地时打印中文提示并退出非 0）；
  - 密钥只从环境变量 / .env 读取，不打印。
"""
import argparse
import os
import sys
from typing import Optional, Sequence

from rag.infra.config import ConfigError, load_settings, set_settings
from rag.infra.logging import get_logger, setup_logging

USAGE_HINT = "用法：python -m rag.main <api|worker|model> [--config PATH] [--host HOST] [--port PORT]"


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析命令行参数：位置参数角色（api|worker|model）+ 可选覆盖项。"""
    parser = argparse.ArgumentParser(
        prog="python -m rag.main",
        description="旅游知识库进程入口（api / worker / model）",
        add_help=True,
    )
    parser.add_argument("role", help="启动角色：api | worker | model")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 config/config.yaml）")
    parser.add_argument("--host", default=None, help="API 监听地址（覆盖 server.host）")
    parser.add_argument("--port", type=int, default=None, help="API 监听端口（覆盖 server.port）")
    return parser.parse_args(argv)


def _init_runtime(config_path: Optional[str] = None, module_name: str = "main"):
    """加载配置、初始化日志，并把当前配置设为模型级配置；返回 (settings, logger)。"""
    settings = load_settings(config_path=config_path)
    setup_logging(
        log_path=str(settings.get("logging.path") or ""),
        level=str(settings.get("logging.level") or "INFO"),
        keep_days=settings.get_int("logging.keep_days", 7),
        module_name=module_name,
    )
    set_settings(settings)
    return settings, get_logger(module_name)


def run_api(config_path: Optional[str] = None, host: Optional[str] = None, port: Optional[int] = None) -> int:
    """启动 API 进程：校验配置 → 创建应用 → uvicorn 启动（默认 127.0.0.1:8000，可配置）。"""
    try:
        settings, logger = _init_runtime(config_path, "api")
        # 启动校验：缺必填项给出明确错误（不打印密钥）
        settings.validate(require_llm=False)
    except ConfigError as exc:
        print("启动失败：%s" % exc, file=sys.stderr)
        return 2
    listen_host = host or str(settings.get("server.host") or "127.0.0.1")
    listen_port = int(port if port is not None else settings.get_int("server.port", 8000))

    import uvicorn

    from rag.api.app import create_app

    app_obj = create_app(settings=settings, validate_config=False)
    logger.info("API 进程启动：%s:%s" % (listen_host, listen_port))
    try:
        uvicorn.run(app_obj, host=listen_host, port=listen_port, log_level="info")
    except Exception as exc:
        logger.error("API 进程退出：%s" % type(exc).__name__)
        return 1
    return 0


def run_worker(config_path: Optional[str] = None) -> int:
    """启动 Worker 进程：加载配置/日志后调用模块 6 的 run_worker_loop()（不实现任务逻辑）。"""
    try:
        settings, logger = _init_runtime(config_path, "worker")
    except ConfigError as exc:
        print("启动失败：%s" % exc, file=sys.stderr)
        return 2
    # 延迟 import：模块 6 import_pipeline 尚未落地时给出中文提示并退出非 0
    try:
        from rag.orchestration.import_pipeline import run_worker_loop  # 模块 6 提供的 Worker 循环入口
    except ModuleNotFoundError:
        print("未找到离线导入链模块（rag.orchestration.import_pipeline），请先完成模块 6 代码。", file=sys.stderr)
        return 3
    except Exception as exc:
        print("离线导入链模块导入失败：%s" % type(exc).__name__, file=sys.stderr)
        return 3
    try:
        logger.info("Worker 进程启动：调用 import_pipeline.run_worker_loop()")
        run_worker_loop()
    except KeyboardInterrupt:
        logger.info("Worker 进程收到中断信号，退出")
        return 0
    except Exception as exc:
        logger.error("Worker 进程异常退出：%s" % type(exc).__name__)
        return 1
    return 0


def run_model(config_path: Optional[str] = None) -> int:
    """model 角色：默认不实现（T13），提示使用外部 API/本地模型库后返回 0。"""
    try:
        _settings, logger = _init_runtime(config_path, "model")
    except ConfigError as exc:
        print("启动失败：%s" % exc, file=sys.stderr)
        return 2
    msg = "model 角色本期默认不实现（T13）：嵌入/重排/生成经 infra/*_gateway.py 调用外部 API 或本地模型库。"
    logger.info(msg)
    print(msg)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """入口函数：按角色分派；未知角色或缺少角色时打印用法并返回非 0。"""
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        # argparse 在缺少参数/--help 时会 SystemExit；--help 返回 0，缺参数返回 2
        return int(exc.code) if isinstance(exc.code, int) else 2
    role = str(args.role or "").strip().lower()
    if role == "api":
        return run_api(config_path=args.config, host=args.host, port=args.port)
    if role == "worker":
        return run_worker(config_path=args.config)
    if role == "model":
        return run_model(config_path=args.config)
    print("未知角色：%s\n%s" % (args.role, USAGE_HINT), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
