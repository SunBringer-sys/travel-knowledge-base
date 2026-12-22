# -*- coding: utf-8 -*-
"""FastAPI 应用组装（模块 8 · 应用入口）。

职责（模块 8 SPEC §4.1 / §6.1 / 模块 1～4 交接口径）：
  - 创建 FastAPI 应用，挂载 4 个业务 router：
      routes_material（模块 1）、routes_unit（模块 2）、routes_meta（模块 3）、routes_qa（模块 4）；
    这些模块的文件当前可能尚未落地：逐个 try import，ModuleNotFoundError 时跳过并记 INFO 日志，
    后续模块补齐后自动生效；
  - 静态托管：rag/static（GET / → index.html、/qa.html、/admin.html、/index.html 及 /static/*）；
    目录/文件不存在时不挂载并在启动日志提示；访问缺失页面返回统一 JSON 404
    （code=1001、message="接口不存在"）；
  - 统一响应 {code, message, data} 与全局异常处理：
      * 全局 RequestValidationError → 1001 + HTTP 400（仅非 /api/qa/ask 路径）；
      * /api/qa/ask 的校验错误由路由内自行返回 4001（不走全局 1001）；
      * 业务异常 BizError → 按错误码表返回 {code, message, data: null} + 对应 HTTP 状态；
      * 全局 Exception 兜底只处理非 SSE 请求 → 5002 + HTTP 500（不泄露堆栈/密钥）；
      * /api/qa/ask 流内未预期异常由 routes_qa 捕获转 error 事件 4005，不走全局处理器；
      * 未知路径 404 → {code: 1001, message: "接口不存在", data: null}；
  - 启动生命周期（lifespan）：初始化 SQLite 表与五类分类预置（幂等）、初始化缓存与日志；
  - 健康检查：GET /api/health → {code: 0, message: "ok", data: {status: "ok"}}。
"""
import importlib
import os
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from rag.infra.config import Settings, load_settings, set_settings
from rag.infra.errors import (
    CODE_BIZ_DB_FAILED,
    CODE_OK,
    CODE_PARAM_INVALID,
    CODE_QA_INTERNAL,
    CODE_QA_PARAM_INVALID,
    BizError,
)
from rag.infra.logging import get_logger, setup_logging

# 项目根目录（rag/api/app.py → 上两级）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 需要挂载的业务 router（模块名, router 属性名）；当前模块尚未落地时自动跳过
ROUTER_MODULES = (
    ("rag.api.routes_material", "router"),
    ("rag.api.routes_unit", "router"),
    ("rag.api.routes_meta", "router"),
    ("rag.api.routes_qa", "router"),
    ("rag.api.routes_auth", "router"),   # 管理端登录/登出/当前用户（管理端鉴权扩展）
)

# 问答 SSE 接口路径：全局校验/兜底异常处理器必须跳过该路径
QA_ASK_PATH = "/api/qa/ask"

# 静态页面路径 → 相对 static 目录的文件名
STATIC_PAGES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/qa.html": "qa.html",
    "/admin.html": "admin.html",
}


def ok_response(data: Any = None) -> JSONResponse:
    """统一成功响应：{code: 0, message: "ok", data: data}（HTTP 200）。"""
    return JSONResponse({"code": CODE_OK, "message": "ok", "data": data}, status_code=200)


def error_response(code: int, message: str, http_status: int) -> JSONResponse:
    """统一错误响应：{code, message, data: null} + 指定 HTTP 状态。"""
    return JSONResponse({"code": code, "message": message, "data": None}, status_code=http_status)


def _is_qa_ask(request: Request) -> bool:
    """判断当前请求是否为问答 SSE 接口（/api/qa/ask）。"""
    try:
        return request.url.path.rstrip("/") == QA_ASK_PATH
    except Exception:
        return False


def _missing_page_response() -> JSONResponse:
    """静态页面文件缺失时的统一 JSON 404（code=1001、message="接口不存在"）。"""
    return error_response(CODE_PARAM_INVALID, "接口不存在", 404)


def _safe_error_text(exc: BaseException) -> str:
    """异常摘要（只取类型名，避免把堆栈/密钥写入响应）。"""
    return "服务异常，请稍后重试"


def _skip_if_missing_router(logger: Any, module_name: str) -> bool:
    """导入 router 模块；模块文件尚未落地（ModuleNotFoundError）时返回 True 并记 INFO 日志。"""
    try:
        importlib.import_module(module_name)
        return False
    except ModuleNotFoundError as exc:
        # 仅当缺失的正是该模块本身（或其父包）时才视为“尚未落地”跳过
        missing = exc.name or ""
        if missing == module_name or module_name.startswith(missing + ".") or missing.startswith("rag.api"):
            logger.info("router 模块尚未落地，已跳过挂载：%s" % module_name)
            return True
        logger.warning("router 模块导入失败（依赖缺失），已跳过：%s（%s）" % (module_name, missing))
        return True
    except Exception as exc:  # 模块存在但导入出错：记录警告并跳过，避免拖垮整个应用启动
        logger.warning("router 模块导入出错，已跳过：%s（%s）" % (module_name, type(exc).__name__))
        return True


def register_routers(app: FastAPI, logger: Any) -> list[str]:
    """逐个尝试导入并挂载业务 router；返回已挂载的模块名列表。"""
    mounted: list[str] = []
    for module_name, attr in ROUTER_MODULES:
        if _skip_if_missing_router(logger, module_name):
            continue
        module = importlib.import_module(module_name)
        router = getattr(module, attr, None)
        if router is None:
            logger.warning("router 模块缺少 %s 属性，已跳过：%s" % (attr, module_name))
            continue
        try:
            app.include_router(router)
            mounted.append(module_name)
            logger.info("已挂载 router：%s" % module_name)
        except Exception as exc:
            logger.warning("router 挂载失败，已跳过：%s（%s）" % (module_name, type(exc).__name__))
    return mounted


def register_static(app: FastAPI, static_dir: str, logger: Any) -> None:
    """注册静态页面路由（/ → index.html、/qa.html、/admin.html、/index.html 与 /static/*）。

    目录不存在时不挂载 /static 并在日志提示；各页面路由始终注册，
    文件缺失时统一返回 JSON 404（code=1001、message="接口不存在"）。
    """
    exists = bool(static_dir) and os.path.isdir(static_dir)
    if exists:
        # 其余静态资源（CSS/JS/图片等）挂到 /static；页面本身用下面的显式路由托管
        try:
            app.mount("/static", StaticFiles(directory=static_dir), name="static")
        except Exception as exc:
            logger.warning("静态目录挂载失败：%s" % type(exc).__name__)
    else:
        logger.info("静态目录不存在，未挂载静态托管：%s" % static_dir)

    def _make_handler(filename: str):
        """生成某个静态页面的 GET 处理函数（文件存在返回文件，缺失返回统一 JSON 404）。"""
        def _handler() -> Any:
            path = os.path.join(static_dir or "", filename)
            if exists and os.path.isfile(path):
                return FileResponse(path)
            return _missing_page_response()
        return _handler

    for route_path, filename in STATIC_PAGES.items():
        app.add_api_route(
            route_path,
            _make_handler(filename),
            methods=["GET"],
            include_in_schema=False,
        )


def register_exception_handlers(app: FastAPI, logger: Any) -> None:
    """注册全局异常处理器（统一响应 {code, message, data} 与错误码口径）。"""

    @app.exception_handler(BizError)
    async def _handle_biz_error(request: Request, exc: BizError) -> JSONResponse:
        """业务异常 → 按错误码表返回 {code, message, data: null} + 对应 HTTP 状态。"""
        logger.info("业务异常：code=%s path=%s" % (exc.code, request.url.path))
        return error_response(exc.code, exc.message, exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        """参数校验失败：问答接口返回 4001（模块 4 口径），其余路由返回 1001（HTTP 400）。"""
        if _is_qa_ask(request):
            # /api/qa/ask 不走全局 1001；路由内自行捕获返回 4001，这里兜底仍按 4001 口径
            logger.info("问答接口参数校验失败（全局兜底）：path=%s" % request.url.path)
            return error_response(CODE_QA_PARAM_INVALID, "参数校验失败", 400)
        logger.info("参数校验失败：path=%s" % request.url.path)
        return error_response(CODE_PARAM_INVALID, "参数校验失败", 400)

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """HTTP 异常：未知路径 404 → code=1001、message="接口不存在"；其它按状态映射。"""
        status = int(getattr(exc, "status_code", 500) or 500)
        if status == 404:
            return error_response(CODE_PARAM_INVALID, "接口不存在", 404)
        detail = getattr(exc, "detail", None)
        message = str(detail) if detail else ("请求失败" if status < 500 else "服务异常，请稍后重试")
        code = CODE_PARAM_INVALID if status < 500 else CODE_BIZ_DB_FAILED
        return error_response(code, message, status)

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        """未预期异常兜底：只处理非 SSE 请求（5002 + HTTP 500）；问答流内 4005 由 routes_qa 处理。"""
        if _is_qa_ask(request):
            # /api/qa/ask 的流内未预期异常应由 routes_qa 捕获转 error 事件 4005（HTTP 200）；
            # 此处仅在异常逃逸出路由时兜底，不映射为 1001/5002，也不泄露堆栈与密钥
            logger.error("问答接口出现未捕获异常：%s" % type(exc).__name__)
            return error_response(CODE_QA_INTERNAL, "服务异常，请稍后重试", 500)
        logger.error("未预期异常：path=%s type=%s" % (request.url.path, type(exc).__name__))
        return error_response(CODE_BIZ_DB_FAILED, "服务异常，请稍后重试", 500)


def create_app(
    settings: Optional[Settings] = None,
    static_dir: Optional[str] = None,
    repo: Optional[Any] = None,
    validate_config: bool = False,
) -> FastAPI:
    """创建并组装 FastAPI 应用。

    参数：
        settings: 配置对象；None 时按优先级加载（环境变量 > .env > config/config.yaml > 默认值）
        static_dir: 静态文件目录；None 时默认项目根目录下 rag/static
        repo: 业务库仓储对象（单测可注入内存/临时 SQLite 仓储；None 时按配置 sqlite.path 新建）
        validate_config: 是否在创建时执行配置必填校验（main.py 启动 API 进程时为 True）
    返回：
        已完成路由挂载、静态托管、异常处理注册的 FastAPI 应用
    """
    settings = settings or load_settings()
    if validate_config:
        settings.validate(require_llm=False)

    # 初始化日志与模块级配置（供 infra 懒加载单例使用当前配置）
    setup_logging(
        log_path=str(settings.get("logging.path") or ""),
        level=str(settings.get("logging.level") or "INFO"),
        keep_days=settings.get_int("logging.keep_days", 7),
        module_name="api",
    )
    set_settings(settings)
    logger = get_logger("api")

    # 初始化缓存（容量/开关来自配置）
    try:
        from rag.infra.cache import init_cache

        init_cache(
            capacity=settings.get_int("cache.capacity", 512),
            enabled=settings.get_bool("cache.enabled", True),
        )
    except Exception as exc:
        logger.warning("缓存初始化失败，降级为不缓存：%s" % type(exc).__name__)

    static_path = static_dir if static_dir is not None else os.path.join(PROJECT_ROOT, "rag", "static")

    @asynccontextmanager
    async def lifespan(app_obj: FastAPI):
        """启动生命周期：初始化 SQLite 表与五类分类预置（幂等）。"""
        db_path = str(settings.get("sqlite.path") or "data/app.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(PROJECT_ROOT, db_path)
        try:
            # 业务库仓储：优先使用注入实例，否则按 sqlite.path 新建（相对路径相对项目根目录）
            from rag.infra.biz_repo import BizRepo, set_biz_repo

            if repo is not None:
                app_repo = repo
            else:
                app_repo = BizRepo(db_path)
            app_repo.init_schema()
            added = app_repo.seed_categories()
            app_obj.state.repo = app_repo
            # 注入模块级单例，保证各路由/编排经 get_biz_repo() 拿到同一仓储实例
            set_biz_repo(app_repo)
            logger.info("SQLite 初始化完成：schema 就绪，分类预置新增 %s 条" % added)
        except Exception as exc:
            logger.error("SQLite 初始化失败：%s" % type(exc).__name__)
            raise
        yield

    app = FastAPI(title="旅游知识库", lifespan=lifespan)
    app.state.settings = settings
    app.state.static_dir = static_path

    # 健康检查（T12 默认提供；不依赖业务库）
    @app.get("/api/health")
    async def health() -> JSONResponse:
        """健康检查：返回 {code: 0, message: "ok", data: {status: "ok"}}。"""
        return ok_response({"status": "ok"})

    # 业务路由（逐个 try import 挂载；尚未落地的模块跳过并记 INFO）
    app.state.mounted_routers = register_routers(app, logger)
    # 静态托管（目录不存在时只注册页面路由，缺失时返回统一 JSON 404）
    register_static(app, static_path, logger)
    # 统一异常处理（放最后注册，确保覆盖全部路由）
    register_exception_handlers(app, logger)
    return app


# 模块级默认应用实例（懒创建；uvicorn 以 "rag.api.app:app" 启动时经 __getattr__ 获取）
_default_app: Optional[FastAPI] = None


def get_app() -> FastAPI:
    """获取默认应用实例（未创建时按当前配置创建一次；import 本模块时不创建）。"""
    global _default_app
    if _default_app is None:
        _default_app = create_app()
    return _default_app


def __getattr__(name: str) -> Any:
    """PEP 562 模块级动态属性：访问 `rag.api.app.app` 时返回懒创建的默认应用。

    保证 `from rag.api.app import app` 与 `uvicorn rag.api.app:app` 可用，
    且 import 本模块时无创建应用/加载配置的副作用。
    """
    if name == "app":
        return get_app()
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


__all__ = [
    "PROJECT_ROOT",
    "ROUTER_MODULES",
    "QA_ASK_PATH",
    "STATIC_PAGES",
    "ok_response",
    "error_response",
    "register_routers",
    "register_static",
    "register_exception_handlers",
    "create_app",
    "get_app",
    "app",
]
