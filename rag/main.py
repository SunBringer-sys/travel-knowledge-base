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

USAGE_HINT = ("用法：python -m rag.main <api|worker|model|create-user> [--config PATH] [--host HOST] [--port PORT]\n"
              "      python -m rag.main create-user --username NAME --password PWD [--role admin|super_admin] "
              "[--tenant default] [--acl public,internal]")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析命令行参数：位置参数角色（api|worker|model|create-user）+ 可选覆盖项。"""
    parser = argparse.ArgumentParser(
        prog="python -m rag.main",
        description="旅游知识库进程入口（api / worker / model / create-user）",
        add_help=True,
    )
    parser.add_argument("role", help="启动角色：api | worker | model | create-user")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 config/config.yaml）")
    parser.add_argument("--host", default=None, help="API 监听地址（覆盖 server.host）")
    parser.add_argument("--port", type=int, default=None, help="API 监听端口（覆盖 server.port）")
    # create-user 子命令参数（管理端登录扩展：创建管理端账号；不硬编码默认密码）
    parser.add_argument("--username", default=None, help="create-user：登录用户名（唯一）")
    parser.add_argument("--password", default=None, help="create-user：明文密码（必填，不在日志/输出中打印）")
    # 注意：位置参数 role 已占用 dest=role；这里用 dest=user_role 避免与 --role 冲突
    parser.add_argument("--role", dest="user_role", default="admin",
                        help="create-user：角色，admin（默认）| super_admin")
    parser.add_argument("--tenant", default="default", help="create-user：所属租户（默认 default）")
    parser.add_argument("--acl", default="public", help="create-user：acl 标签列表，逗号分隔（默认 public）")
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


def run_create_user(config_path: Optional[str] = None, username: Optional[str] = None,
                    password: Optional[str] = None, role: str = "admin",
                    tenant: str = "default", acl: Optional[str] = "public") -> int:
    """create-user 子命令：在业务库中创建一个管理端账号（管理端登录 + 两级角色 + 租户隔离扩展）。

    参数：
        config_path: 配置文件路径（可选）
        username: 登录用户名（必填，唯一）
        password: 明文密码（必填；只写入 PBKDF2 哈希，不打印、不落库明文）
        role: 角色，仅 admin（默认）| super_admin
        tenant: 所属租户（默认 default）
        acl: acl 标签（逗号分隔，默认 public）
    返回：
        0 创建成功；2 配置/参数错误；1 写入失败（如用户名重复）
    """
    try:
        settings, logger = _init_runtime(config_path, "main")
    except ConfigError as exc:
        print("启动失败：%s" % exc, file=sys.stderr)
        return 2
    if not str(username or "").strip():
        print("创建失败：缺少 --username（用户名不能为空）", file=sys.stderr)
        return 2
    if not str(password or ""):
        print("创建失败：缺少 --password（密码不能为空，不提供默认密码）", file=sys.stderr)
        return 2
    role_text = str(role or "admin").strip()
    if role_text not in ("admin", "super_admin"):
        print("创建失败：--role 仅支持 admin 或 super_admin", file=sys.stderr)
        return 2
    acl_list = [x.strip() for x in str(acl or "public").split(",") if x.strip()] or ["public"]

    # 直接按配置 sqlite.path 打开业务库（不依赖模块级单例，避免影响已注入的测试仓储）
    from rag.infra.biz_repo import BizRepo, resolve_db_path

    db_path = resolve_db_path(str(settings.get("sqlite.path") or "data/app.db"))
    repo = None
    try:
        repo = BizRepo(db_path)
        repo.init_schema()       # 幂等建表（含 app_user / user_session）
        repo.seed_categories()   # 幂等预置五类分类
        user = repo.create_user(
            str(username).strip(), str(password), role=role_text, tenant_id=str(tenant or "default"), acl=acl_list,
        )
        logger.info("管理端账号已创建：username=%s role=%s tenant=%s id=%s" % (
            user.get("username"), user.get("role"), user.get("tenant_id"), user.get("id")))
        # 输出不含密码与哈希
        print("创建成功：id=%s username=%s role=%s tenant_id=%s acl=%s" % (
            user.get("id"), user.get("username"), user.get("role"), user.get("tenant_id"),
            ",".join(user.get("acl_json") or acl_list)))
        return 0
    except ValueError as exc:
        print("创建失败：%s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:
        # 常见原因：用户名已存在（唯一约束）或业务库写入失败；只打印异常类型，不打印密码
        msg = "创建失败：%s" % type(exc).__name__
        if "unique" in str(exc).lower() or "unique" in str(getattr(exc, "__cause__", "")).lower():
            msg += "（用户名已存在，请更换用户名）"
        print(msg, file=sys.stderr)
        return 1
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass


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
    if role == "create-user":
        return run_create_user(
            config_path=args.config, username=args.username, password=args.password,
            role=args.user_role, tenant=args.tenant, acl=args.acl,
        )
    print("未知角色：%s\n%s" % (args.role, USAGE_HINT), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
