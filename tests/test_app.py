# -*- coding: utf-8 -*-
"""应用组装与入口单测（模块 8 · tests/test_app.py）。

不连真实 Milvus/MongoDB/MinIO/LLM，不启动常驻 uvicorn：
  - create_app 可创建；统一响应 {code, message, data}；
  - 异常处理：1001/4001/2004/3001/5002/5001、未知路径 404 + 1001；
  - 五类分类预置幂等；/api/health 返回 {code:0, message:"ok", data:{status:"ok"}}；
  - 4 个 router 在存在时可被挂载（sys.modules 注入假 router 模块验证）；
  - 静态页面缺失返回统一 JSON 404；存在时正常返回文件；
  - main.py 角色分派（api/worker 用桩、未知角色非 0、model 提示）。
"""
import logging
import sys
import types

import pytest
from fastapi import APIRouter, Query
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse

import rag.main as main_mod
from rag.api import app as app_mod
from rag.api.app import create_app
from rag.infra import logging as log_mod
from rag.infra.biz_repo import BizRepo, get_biz_repo, reset_biz_repo_for_tests
from rag.infra.config import Settings
from rag.infra.errors import BizError


def _settings(tmp_path, **extra):
    """构造测试用配置：SQLite 指向临时文件，日志写入临时目录。"""
    values = {
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    }
    values.update(extra)
    return Settings(values)


@pytest.fixture()
def repo(tmp_path):
    """临时 SQLite 仓储（已建表 + 五类预置）。"""
    r = BizRepo(str(tmp_path / "app.db"))
    r.init_schema()
    r.seed_categories()
    yield r
    r.close()


@pytest.fixture(autouse=True)
def _clean_logging_and_routers():
    """每个用例前后清理日志器、临时注入的假路由模块与业务库单例，避免串扰。"""
    saved = {name: sys.modules.get(name) for name in
             ("rag.api.routes_material", "rag.api.routes_unit", "rag.api.routes_meta", "rag.api.routes_qa",
              "rag.api.routes_auth")}
    reset_biz_repo_for_tests()
    yield
    log_mod.reset_logging_for_tests()
    # 清理 lifespan 注入的模块级仓储单例，避免影响后续用例
    reset_biz_repo_for_tests()
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


def _make_app(tmp_path, static_dir=None, repo=None, **extra):
    """创建测试应用并返回 (app, settings)。"""
    settings = _settings(tmp_path, **extra)
    app = create_app(settings=settings, static_dir=str(static_dir) if static_dir else str(tmp_path / "no_static"),
                     repo=repo)
    return app, settings


# ======================================================================
# 基础：创建、健康检查、五类分类预置幂等
# ======================================================================
def test_create_app_and_health(tmp_path):
    """create_app 可创建；/api/health 返回统一成功响应；启动建表与五类分类预置幂等。"""
    db_path = tmp_path / "app.db"
    settings = _settings(tmp_path)
    app = create_app(settings=settings, static_dir=str(tmp_path / "static_missing"))
    # 使用 TestClient 上下文触发 lifespan（建表 + 预置）
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json() == {"code": 0, "message": "ok", "data": {"status": "ok"}}
        # 建表 + 预置：6 张表、五类分类；lifespan 已将仓储注入模块级单例
        repo_obj = app.state.repo
        assert get_biz_repo() is repo_obj
        assert len(repo_obj.list_categories()) == 5
        table_names = {r["name"] for r in repo_obj._query_all("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("knowledge_category", "travel_material", "section", "knowledge_unit", "import_job", "missed_question"):
            assert table in table_names
    assert db_path.exists()
    # 再次启动（同库）不重复插入分类：仍为 5 条
    app2 = create_app(settings=settings, static_dir=str(tmp_path / "static_missing"))
    with TestClient(app2):
        assert len(app2.state.repo.list_categories()) == 5


def test_lifespan_injects_biz_repo_singleton(tmp_path):
    """create_app(repo=xxx) 启动后：app.state.repo 与模块级 get_biz_repo() 均为同一实例。"""
    injected = BizRepo(str(tmp_path / "injected.db"))
    try:
        app, _ = _make_app(tmp_path, repo=injected)
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            # lifespan 中通过 set_biz_repo 注入，保证路由/编排经 get_biz_repo() 拿到同一仓储
            assert app.state.repo is injected
            assert get_biz_repo() is injected
    finally:
        # 用例结束后恢复单例（reset 会关闭 BizRepo 实例）
        reset_biz_repo_for_tests()


def test_module_level_app_available_via_pep562_getattr(tmp_path, monkeypatch):
    """PEP 562：import 无副作用；访问 rag.api.app.app 懒创建默认应用且不为 None。"""
    # 直接 import 模块不产生模块级 app 属性（无创建应用副作用）
    assert "app" not in app_mod.__dict__
    # 用桩替换 create_app，避免创建真实应用；访问 `from rag.api.app import app` 走 __getattr__
    sentinel = object()
    monkeypatch.setattr(app_mod, "_default_app", None)
    monkeypatch.setattr(app_mod, "create_app", lambda settings=None, validate_config=False: sentinel)
    from rag.api.app import app as exported_app

    assert exported_app is sentinel and exported_app is not None
    assert app_mod.get_app() is sentinel
    # 重复访问返回同一实例（懒创建一次）
    assert app_mod.app is sentinel


# ======================================================================
# 静态托管与未知路径
# ======================================================================
def test_static_pages_missing_return_unified_404(tmp_path):
    """静态目录/页面缺失时：GET /、/qa.html、/admin.html 返回统一 JSON 404（1001 接口不存在）。"""
    app, _ = _make_app(tmp_path, static_dir=tmp_path / "missing_static")
    with TestClient(app) as client:
        for path in ("/", "/index.html", "/qa.html", "/admin.html"):
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert resp.json() == {"code": 1001, "message": "接口不存在", "data": None}
        # 未知 API 路径同样返回 404 + 1001
        resp = client.get("/api/does-not-exist")
        assert resp.status_code == 404
        assert resp.json() == {"code": 1001, "message": "接口不存在", "data": None}


def test_static_pages_served_when_present(tmp_path):
    """静态目录存在时：/ → index.html、/qa.html、/admin.html 可访问。"""
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>首页</html>", encoding="utf-8")
    (static / "qa.html").write_text("<html>问答页</html>", encoding="utf-8")
    (static / "admin.html").write_text("<html>管理端</html>", encoding="utf-8")
    app, _ = _make_app(tmp_path, static_dir=static)
    with TestClient(app) as client:
        r1 = client.get("/")
        assert r1.status_code == 200 and "首页" in r1.text
        r2 = client.get("/qa.html")
        assert r2.status_code == 200 and "问答页" in r2.text
        r3 = client.get("/index.html")
        assert r3.status_code == 200 and "首页" in r3.text
        r4 = client.get("/admin.html")
        assert r4.status_code == 200 and "管理端" in r4.text


# ======================================================================
# router 挂载（sys.modules 注入假 router 模块验证）
# ======================================================================
def _fake_router_module(name, routes):
    """构造并注入一个假 router 模块（带 router 属性）。"""
    mod = types.ModuleType(name)
    router = APIRouter()

    for method, path, handler in routes:
        router.add_api_route(path, handler, methods=[method])

    mod.router = router
    sys.modules[name] = mod
    return mod


def test_four_routers_mounted_when_present(tmp_path):
    """5 个 router 存在时可被挂载（routes_material/unit/meta/qa/auth：管理端登录扩展新增 auth）。"""
    async def _ok():
        return app_mod.ok_response({"mounted": True})

    _fake_router_module("rag.api.routes_material", [("GET", "/api/__probe/material", _ok)])
    _fake_router_module("rag.api.routes_unit", [("GET", "/api/__probe/unit", _ok)])
    _fake_router_module("rag.api.routes_meta", [("GET", "/api/__probe/meta", _ok)])
    _fake_router_module("rag.api.routes_qa", [("GET", "/api/__probe/qa", _ok)])
    _fake_router_module("rag.api.routes_auth", [("GET", "/api/__probe/auth", _ok)])
    app, _ = _make_app(tmp_path)
    assert app.state.mounted_routers == [
        "rag.api.routes_material", "rag.api.routes_unit", "rag.api.routes_meta", "rag.api.routes_qa",
        "rag.api.routes_auth",
    ]
    with TestClient(app) as client:
        for path in ("/api/__probe/material", "/api/__probe/unit", "/api/__probe/meta",
                     "/api/__probe/qa", "/api/__probe/auth"):
            resp = client.get(path)
            assert resp.status_code == 200 and resp.json()["code"] == 0
            assert resp.json()["data"] == {"mounted": True}


def test_missing_routers_are_skipped_and_logged(tmp_path):
    """router 模块文件不存在时跳过挂载并记 INFO 日志（不抛错）。"""
    logs = []

    class _Capture(logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    log_mod.reset_logging_for_tests()
    log_mod.setup_logging(log_path=str(tmp_path / "app.log"), level="INFO")
    logging.getLogger("travel_kb").addHandler(_Capture())
    try:
        app, _ = _make_app(tmp_path)
        # 不存在的模块被跳过（返回 True 并记 INFO）
        assert app_mod._skip_if_missing_router(log_mod.get_logger("api"), "rag.api.routes_not_exist_xyz") is True
        assert app is not None
    finally:
        for handler in list(logging.getLogger("travel_kb").handlers):
            if isinstance(handler, _Capture):
                logging.getLogger("travel_kb").removeHandler(handler)
    assert any("routes_not_exist_xyz" in m for m in logs)


# ======================================================================
# 统一响应与异常处理
# ======================================================================
def test_exception_handlers_biz_error_and_validation(tmp_path):
    """BizError → 对应错误码与 HTTP 状态；非问答路由参数校验失败 → 1001 + 400。"""
    async def raise_material_not_found():
        raise BizError(2004, "资料不存在")

    async def raise_unit_not_found():
        raise BizError(3001)

    async def raise_unit_conflict():
        raise BizError(3002, "当前状态不可发布，请刷新后重试")

    async def raise_object_store():
        raise BizError(5001)

    async def raise_unexpected():
        raise RuntimeError("boom sk-secret-123456")

    async def validate_int(q: int = Query(...)):
        return app_mod.ok_response({"q": q})

    _fake_router_module("rag.api.routes_material", [
        ("GET", "/api/__t/material404", raise_material_not_found),
        ("GET", "/api/__t/obj500", raise_object_store),
        ("GET", "/api/__t/validate", validate_int),
    ])
    _fake_router_module("rag.api.routes_unit", [
        ("GET", "/api/__t/unit404", raise_unit_not_found),
        ("GET", "/api/__t/unit409", raise_unit_conflict),
    ])
    _fake_router_module("rag.api.routes_meta", [("GET", "/api/__t/crash", raise_unexpected)])
    app, _ = _make_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        # 2004 资料不存在 → 404
        r = client.get("/api/__t/material404")
        assert r.status_code == 404 and r.json() == {"code": 2004, "message": "资料不存在", "data": None}
        # 3001（默认消息取错误码表）→ 404
        r = client.get("/api/__t/unit404")
        assert r.status_code == 404 and r.json()["code"] == 3001 and r.json()["data"] is None
        # 3002 状态冲突 → 409
        r = client.get("/api/__t/unit409")
        assert r.status_code == 409 and r.json()["code"] == 3002
        assert r.json()["message"] == "当前状态不可发布，请刷新后重试"
        # 5001 存储失败 → 500
        r = client.get("/api/__t/obj500")
        assert r.status_code == 500 and r.json()["code"] == 5001
        # 参数校验失败 → 1001 + 400
        r = client.get("/api/__t/validate?q=abc")
        assert r.status_code == 400
        assert r.json() == {"code": 1001, "message": "参数校验失败", "data": None}
        # 未预期异常 → 5002 + 500，且不泄露堆栈/密钥
        r = client.get("/api/__t/crash")
        assert r.status_code == 500
        body = r.json()
        assert body["code"] == 5002 and body["data"] is None
        assert "sk-secret-123456" not in r.text and "Traceback" not in r.text


def test_qa_ask_path_not_handled_by_global_1001_or_5002(tmp_path):
    """/api/qa/ask：全局校验处理器返回 4001（非 1001）；SSE 接口原样返回流式响应、不包统一响应。"""
    async def ask(question: str = Query(...)):
        async def gen():
            yield "event: delta\ndata: {\"text\":\"hi\"}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    async def ask_crash():
        raise RuntimeError("unexpected in qa")

    _fake_router_module("rag.api.routes_qa", [
        ("GET", "/api/qa/ask", ask),
        ("POST", "/api/qa/ask/crash", ask_crash),
    ])
    app, _ = _make_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        # 参数校验失败：/api/qa/ask 不走全局 1001，按 4001 口径
        r = client.get("/api/qa/ask")
        assert r.status_code == 400
        assert r.json()["code"] == 4001
        # 正常调用：SSE 响应体不被统一响应包裹
        r = client.get("/api/qa/ask?question=hi")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert "event: delta" in r.text and '"code": 0' not in r.text


def test_custom_route_can_use_unified_response_helpers():
    """ok_response / error_response 结构正确。"""
    ok = app_mod.ok_response({"x": 1})
    assert ok.body.decode("utf-8") == '{"code":0,"message":"ok","data":{"x":1}}'
    err = app_mod.error_response(1001, "接口不存在", 404)
    assert err.status_code == 404
    assert '"code":1001' in err.body.decode("utf-8")


# ======================================================================
# main.py 角色分派
# ======================================================================
def test_main_unknown_role_and_usage(capsys):
    """未知角色打印用法并返回非 0；缺少角色返回非 0。"""
    assert main_mod.main(["bogus"]) != 0
    out = capsys.readouterr()
    assert "未知角色" in out.err and "api|worker|model" in out.err
    # 无参数：argparse 报错 → 返回非 0
    assert main_mod.main([]) != 0


def test_main_model_role_prints_hint(tmp_path, capsys):
    """model 角色默认不实现（T13）：提示外部 API/本地模型库并返回 0。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("logging:\n  path: %s\n" % str(tmp_path / "app.log").replace("\\", "/"), encoding="utf-8")
    code = main_mod.main(["model", "--config", str(cfg)])
    out = capsys.readouterr()
    assert code == 0
    assert "model 角色本期默认不实现" in out.out


def test_main_api_role_uses_uvicorn_with_config(tmp_path, monkeypatch):
    """api 角色：校验配置后调用 uvicorn.run（用桩，不启动常驻进程），默认 127.0.0.1:8000 可配。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "sqlite:\n  path: %s\nlogging:\n  path: %s\nserver:\n  host: 127.0.0.1\n  port: 8123\n"
        % (str(tmp_path / "app.db").replace("\\", "/"), str(tmp_path / "app.log").replace("\\", "/")),
        encoding="utf-8",
    )
    # 通过环境变量补齐启动校验所需密钥（只用于通过配置校验，不打印）
    monkeypatch.setenv("MINIO_ACCESS_KEY", "test-ak")
    monkeypatch.setenv("MINIO_SECRET_KEY", "test-sk")
    captured = {}

    def fake_run(app_obj, host=None, port=None, log_level=None):
        captured["host"] = host
        captured["port"] = port
        captured["app"] = app_obj

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setattr("rag.api.app.create_app", lambda settings=None, validate_config=False: _StubApp())
    code = main_mod.main(["api", "--config", str(cfg)])
    assert code == 0
    assert captured["host"] == "127.0.0.1" and captured["port"] == 8123
    # 命令行 --host/--port 覆盖配置
    captured.clear()
    code = main_mod.main(["api", "--config", str(cfg), "--host", "0.0.0.0", "--port", "9001"])
    assert code == 0 and captured["host"] == "0.0.0.0" and captured["port"] == 9001


class _StubApp:
    """uvicorn.run 的占位 app 对象。"""


def test_main_worker_role_calls_import_pipeline_or_hints(tmp_path, monkeypatch, capsys):
    """worker 角色：延迟 import 模块 6 run_worker_loop 并调用；模块未落地时打印中文提示并返回非 0。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("logging:\n  path: %s\n" % str(tmp_path / "app.log").replace("\\", "/"), encoding="utf-8")
    # 场景 1：模块 6 未落地（sys.modules 置 None 使 import 真正抛 ModuleNotFoundError，
    # 避免从磁盘重新导入真实 import_pipeline 后进入无限轮询循环）
    saved = sys.modules.get("rag.orchestration.import_pipeline")
    saved_orch = sys.modules.get("rag.orchestration")
    sys.modules["rag.orchestration.import_pipeline"] = None
    try:
        code = main_mod.main(["worker", "--config", str(cfg)])
        out = capsys.readouterr()
        assert code != 0
        assert "未找到离线导入链模块" in out.err
    finally:
        # 恢复原模块状态（含“原本不存在”的情况）
        if saved_orch is not None:
            sys.modules["rag.orchestration"] = saved_orch
        else:
            sys.modules.pop("rag.orchestration", None)
        if saved is not None:
            sys.modules["rag.orchestration.import_pipeline"] = saved
        else:
            sys.modules.pop("rag.orchestration.import_pipeline", None)
    # 场景 2：模块 6 存在 → 调用 run_worker_loop（桩）
    fake_orch = types.ModuleType("rag.orchestration")
    fake_pipeline = types.ModuleType("rag.orchestration.import_pipeline")
    called = []

    def fake_loop():
        called.append(True)

    fake_pipeline.run_worker_loop = fake_loop
    monkeypatch.setitem(sys.modules, "rag.orchestration", fake_orch)
    monkeypatch.setitem(sys.modules, "rag.orchestration.import_pipeline", fake_pipeline)
    code = main_mod.main(["worker", "--config", str(cfg)])
    assert code == 0 and called == [True]


def test_main_api_role_config_error_exits_nonzero(tmp_path, capsys, monkeypatch):
    """api 启动时缺必填配置 → 明确错误并返回非 0，不打印密钥。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("logging:\n  path: %s\n" % str(tmp_path / "app.log").replace("\\", "/"), encoding="utf-8")
    # 用 monkeypatch 清空环境中的密钥类变量（用例结束后自动恢复），确保校验失败
    for env_key in ("MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "LLM_API_KEY", "MONGODB_URI", "MILVUS_URI"):
        monkeypatch.delenv(env_key, raising=False)
    # 单测隔离仓库根 .env，避免本机真实配置影响“缺密钥启动失败”用例
    # （rag/main.py 通过 from rag.infra.config import load_settings 引入，替换 main_mod.load_settings 生效）
    from rag.infra import config as config_mod

    _real_load = config_mod.load_settings
    monkeypatch.setattr(
        main_mod,
        "load_settings",
        lambda config_path=None: _real_load(config_path=config_path, env_path=str(tmp_path / "no.env")),
    )
    code = main_mod.main(["api", "--config", str(cfg)])
    out = capsys.readouterr()
    assert code != 0
    assert "缺少必填配置项" in out.err
    assert "MINIO_ACCESS_KEY" in out.err
