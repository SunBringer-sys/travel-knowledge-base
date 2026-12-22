# -*- coding: utf-8 -*-
"""资料管理接口单测（模块 1 · tests/test_routes_material.py）。

不连真实 MinIO/外部服务：临时 SQLite 仓储 + 注入假对象存储（内存对象字典）。
覆盖：
  - POST /api/materials/upload：成功（code=0、parse_status=待解析、version=v1、job_type=parse、
    job_status=待执行、库里多一条 TravelMaterial + 一条 ImportJob）；缺文件 1002；缺 title/分类非法 1001；
    格式非法 2001；空文件/超限 2002；非 UTF-8 2003；submit_parse_job 抛异常 → 5003 且资料记录仍在；
  - GET /api/materials：列表筛选各参数与分页、parse_error 仅在失败时返回；
  - GET /api/materials/{material_id}：详情结构、不存在 2004；
  - POST /api/materials/{material_id}/reupload：生成 v2、previous_version=v1、旧版本保留、不存在 2004。
"""
import pytest
from fastapi.testclient import TestClient

from rag.api import routes_material as routes_material_mod
from rag.api.app import create_app
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings
from rag.infra.errors import BizError
from rag.infra.object_store import set_object_store


class FakeObjectStore:
    """对象存储桩：内存对象字典，记录 put 调用。"""

    def __init__(self):
        self.objects = {}
        self.put_calls = []

    def put(self, key, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.put_calls.append(key)
        self.objects[key] = bytes(data)

    def get(self, key):
        return self.objects[key]

    def exists(self, key):
        return key in self.objects


def _settings(tmp_path, **extra):
    """测试用配置：SQLite 指向临时文件，日志写入临时目录。"""
    values = {
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    }
    values.update(extra)
    return Settings(values)


@pytest.fixture()
def env(tmp_path):
    """临时仓储 + 假对象存储 + 测试应用；用例结束清理注入。"""
    repo = BizRepo(str(tmp_path / "app.db"))
    repo.init_schema()
    repo.seed_categories()
    store = FakeObjectStore()
    set_biz_repo(repo)
    set_object_store(store)
    settings = _settings(tmp_path)
    app = create_app(settings=settings, static_dir=str(tmp_path / "static_missing"), repo=repo)
    # 管理端登录扩展：创建默认超级管理员账号并登录（旧用例以已登录态调用管理端接口）
    repo.create_user("admin", "admin-pass-123", role="super_admin", tenant_id="default")
    session = {"client": None}
    yield {"repo": repo, "store": store, "app": app, "settings": settings, "tmp_path": tmp_path, "session": session}
    set_biz_repo(None)
    set_object_store(None)
    reset_biz_repo_for_tests()
    try:
        repo.close()
    except Exception:
        pass


def _md_bytes():
    """样例 Markdown 资料内容（UTF-8）。"""
    return "# 上海交通指南\n\n浦东机场可乘地铁 2 号线到市区。\n".encode("utf-8")


def _upload(client, **overrides):
    """调用上传接口（默认合法参数，可按需覆盖/删除字段）。"""
    data = {
        "category_code": "transport",
        "title": "上海交通指南",
        "description": "上海市内交通说明",
    }
    data.update(overrides.pop("data", {}))
    files = overrides.pop("files", {"file": ("shanghai_guide.md", _md_bytes(), "text/markdown")})
    return client.post("/api/materials/upload", data=data, files=files)



def _login(client, username="admin", password="admin-pass-123"):
    """管理端登录（测试辅助）：写入 Cookie，后续请求自动携带会话。"""
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    return client


def _authed_client(env):
    """创建已登录的 TestClient（测试辅助）：进入上下文后自动登录并返回。"""
    return TestClient(env["app"])


# ======================================================================
# 上传
# ======================================================================
def test_upload_success_creates_material_and_parse_job(env):
    """上传成功：code=0、待解析、v1、parse 任务待执行；库里多一条资料 + 一条 ImportJob；原文件进对象存储。"""
    repo = env["repo"]
    with TestClient(env["app"]) as client:
        _login(client)
        resp = _upload(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0 and body["message"] == "ok"
    data = body["data"]
    assert data["version"] == "v1"
    assert data["parse_status"] == "待解析"
    assert data["job_type"] == "parse" and data["job_status"] == "待执行"
    assert data["job_id"].startswith("job_")
    assert data["file_format"] == ".md" and data["file_size"] == len(_md_bytes())
    assert data["material_id"].startswith("mat_") and len(data["material_id"]) == 12
    assert data["category_code"] == "transport" and data["title"] == "上海交通指南"
    assert data["created_at"] and "+08:00" in data["created_at"]
    # 库里：一条资料 + 一条 ImportJob
    material = repo.get_material(data["material_id"], "v1")
    assert material is not None
    assert material["parse_status"] == "待解析"
    assert material["tenant"] == "default" and material["acl"] == ["public"]
    assert material["file_format"] == ".md" and material["file_name"] == "shanghai_guide.md"
    # 管理端登录扩展：写操作的 created_by/updated_by 记录当前登录用户名
    assert material["created_by"] == "admin" and material["updated_by"] == "admin"
    # 对象键：materials/{category_code}/{material_id}/{version}/{filename}
    expected_key = "materials/transport/%s/v1/shanghai_guide.md" % data["material_id"]
    assert material["source"] == expected_key and material["file_path"] == expected_key
    assert env["store"].objects[expected_key] == _md_bytes()
    job = repo.get_job(data["job_id"])
    assert job["job_type"] == "parse" and job["status"] == "待执行"
    assert job["material_id"] == data["material_id"] and job["material_version"] == "v1"
    assert job["unit_id"] is None and job["progress"] == 0 and job["retry_count"] == 0


def test_upload_validation_errors(env):
    """上传校验：缺文件 1002；缺 title/分类非五类/超长 1001；格式非法 2001；空文件 2002；非 UTF-8 2003。"""
    with TestClient(env["app"]) as client:
        _login(client)
        # 缺文件 → 1002（不能落入全局 1001）
        r = client.post("/api/materials/upload", data={"category_code": "transport", "title": "t"})
        assert r.status_code == 400 and r.json()["code"] == 1002
        # 缺 title（FastAPI 校验）→ 1001
        r = client.post("/api/materials/upload", data={"category_code": "transport"},
                        files={"file": ("a.md", _md_bytes(), "text/markdown")})
        assert r.status_code == 400 and r.json()["code"] == 1001
        # 分类不在五类内 → 1001
        r = _upload(client, data={"category_code": "unknown"})
        assert r.json()["code"] == 1001
        # title 空白 / 超长 → 1001
        assert _upload(client, data={"title": "   "}).json()["code"] == 1001
        assert _upload(client, data={"title": "x" * 101}).json()["code"] == 1001
        # description 超长 → 1001
        assert _upload(client, data={"description": "d" * 501}).json()["code"] == 1001
        # 格式非法（.txt）→ 2001
        r = _upload(client, files={"file": ("a.txt", b"plain text", "text/plain")})
        assert r.json()["code"] == 2001
        # PDF 默认关闭（allow_pdf=false）→ 2001
        r = _upload(client, files={"file": ("a.pdf", b"%PDF-1.4 fake", "application/pdf")})
        assert r.json()["code"] == 2001
        # 空文件 → 2002；全空白 → 2002
        assert _upload(client, files={"file": ("e.md", b"", "text/markdown")}).json()["code"] == 2002
        assert _upload(client, files={"file": ("w.md", b"  \n\t ", "text/markdown")}).json()["code"] == 2002
        # 非 UTF-8 → 2003
        r = _upload(client, files={"file": ("b.md", b"\xff\xfe\x00bad", "text/markdown")})
        assert r.json()["code"] == 2003
    # 上述校验失败均不创建资料记录与任务
    assert env["repo"].list_materials({})[1] == 0
    assert len(env["repo"]._query_all("SELECT * FROM import_job")) == 0


def test_upload_size_limit_from_config(env):
    """文件超 material.max_file_size_mb 上限 → 2002。"""
    env["settings"] = Settings({
        "sqlite.path": str(env["tmp_path"] / "app.db"),
        "logging.path": str(env["tmp_path"] / "logs" / "app.log"),
        "material.max_file_size_mb": 0.001,
    })
    # 通过环境变量配置不可行：直接改模块内 get_settings 的当前配置即可影响路由
    from rag.infra.config import set_settings

    set_settings(env["settings"])
    try:
        with TestClient(env["app"]) as client:
            _login(client)
            r = _upload(client, files={"file": ("big.md", b"a" * 5000, "text/markdown")})
        assert r.json()["code"] == 2002
    finally:
        set_settings(None)


def test_upload_job_submit_failure_returns_5003_and_keeps_material(env, monkeypatch):
    """submit_parse_job 抛异常 → 5003；已写资料记录不回滚（默认口径）。"""
    repo = env["repo"]

    def broken_submit(material_id, version):
        raise BizError(5002, "业务库读写失败，请重试")

    monkeypatch.setattr(routes_material_mod, "submit_parse_job", broken_submit)
    with TestClient(env["app"]) as client:
        _login(client)
        r = _upload(client)
    assert r.status_code == 500
    body = r.json()
    assert body["code"] == 5003 and body["data"] is None
    # 资料记录仍在（不回滚），但没有创建 ImportJob
    items, total = repo.list_materials({})
    assert total == 1 and items[0]["title"] == "上海交通指南"
    assert len(repo._query_all("SELECT * FROM import_job")) == 0


def test_upload_store_failure_returns_5001_and_creates_nothing(env):
    """MinIO 写入失败（BizError 5001）→ 5001，不创建资料记录与任务。"""
    class BrokenStore(FakeObjectStore):
        def put(self, key, data):
            raise BizError(5001, "文件存储失败，请重试")

    set_object_store(BrokenStore())
    try:
        with TestClient(env["app"]) as client:
            _login(client)
            r = _upload(client)
        assert r.status_code == 500 and r.json()["code"] == 5001
        assert env["repo"].list_materials({})[1] == 0
        assert len(env["repo"]._query_all("SELECT * FROM import_job")) == 0
    finally:
        set_object_store(env["store"])


# ======================================================================
# 列表
# ======================================================================
def _seed_two_materials(env):
    """写入两条资料（一条解析完成、一条解析失败）用于列表筛选测试。"""
    repo = env["repo"]
    repo.create_material({
        "material_id": "mat_a", "version": "v1", "title": "上海交通指南", "category_code": "transport",
        "description": "交通", "source": "k1", "file_name": "a.md", "file_format": ".md",
        "file_size": 12697, "file_path": "k1", "parse_status": "解析完成",
        "parse_progress": 100, "parsed_at": "2026-12-21T10:05:12+08:00",
        "updated_at": "2026-12-21T10:05:12+08:00",
    })
    repo.create_material({
        "material_id": "mat_b", "version": "v2", "title": "西湖景点介绍", "category_code": "attraction",
        "description": "景点", "source": "k2", "file_name": "b.md", "file_format": ".md",
        "file_size": 8294, "file_path": "k2", "parse_status": "解析失败",
        "parse_error": "文件编码无法识别", "updated_at": "2026-12-20T16:30:00+08:00",
    })


def test_list_materials_filters_and_pagination(env):
    """GET /api/materials：筛选 name/category_code/parse_status/时间区间；分页字段；parse_error 仅失败时返回。"""
    _seed_two_materials(env)
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.get("/api/materials")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["page"] == 1 and data["pageSize"] == 10 and data["total"] == 2
        assert len(data["items"]) == 2
        # 字段齐全（SPEC §4.2）；解析完成行 parse_error 为 None
        done = [i for i in data["items"] if i["material_id"] == "mat_a"][0]
        failed = [i for i in data["items"] if i["material_id"] == "mat_b"][0]
        assert set(done.keys()) == {
            "material_id", "title", "category_code", "category_name", "file_format", "file_size",
            "version", "parse_status", "parse_error", "parse_progress", "updated_at",
        }
        assert done["category_name"] == "交通" and done["parse_error"] is None
        assert done["parse_progress"] == 100
        assert failed["category_name"] == "景点" and failed["parse_error"] == "文件编码无法识别"
        # 名称筛选
        data = client.get("/api/materials?name=上海").json()["data"]
        assert data["total"] == 1 and data["items"][0]["material_id"] == "mat_a"
        # 分类筛选
        data = client.get("/api/materials?category_code=attraction").json()["data"]
        assert data["total"] == 1 and data["items"][0]["material_id"] == "mat_b"
        # 解析状态筛选
        data = client.get("/api/materials", params={"parse_status": "解析失败"}).json()["data"]
        assert data["total"] == 1 and data["items"][0]["parse_status"] == "解析失败"
        # 更新时间区间（纯日期补全）
        data = client.get("/api/materials?updated_from=2026-12-21&updated_to=2026-12-21").json()["data"]
        assert data["total"] == 1 and data["items"][0]["material_id"] == "mat_a"
        # 分页
        data = client.get("/api/materials?page=2&pageSize=1").json()["data"]
        assert data["page"] == 2 and data["pageSize"] == 1 and data["total"] == 2 and len(data["items"]) == 1
        # 无匹配 → 空数组
        data = client.get("/api/materials?name=不存在的资料").json()["data"]
        assert data["total"] == 0 and data["items"] == []


def test_list_materials_param_validation(env):
    """列表参数校验（1001）：page/pageSize 越界、parse_status 非枚举、category_code 非五类、日期非法或起>止。"""
    with TestClient(env["app"]) as client:
        _login(client)
        for qs in (
            "page=0", "pageSize=0", "pageSize=101",
            "parse_status=解析中ing", "category_code=unknown",
            "updated_from=2026-13-01", "updated_from=not-a-date",
            "updated_from=2026-12-22&updated_to=2026-12-21",
        ):
            r = client.get("/api/materials?" + qs)
            assert r.status_code == 400 and r.json()["code"] == 1001, qs


# ======================================================================
# 详情
# ======================================================================
def test_material_detail_structure_and_not_found(env):
    """GET /api/materials/{id}：material/latest_parse_job/unit_summary/units 结构；不存在 2004。"""
    repo = env["repo"]
    with TestClient(env["app"]) as client:
        _login(client)
        # 先上传一份资料（得到 parse 任务）
        up = _upload(client).json()["data"]
        mid = up["material_id"]
        # 写入一个 Section 与知识单元
        repo.create_units([{
            "unit_id": "unit_0001", "title": "浦东机场到市区交通", "content": "地铁 2 号线",
            "category_code": "transport", "source_material_id": mid,
            "source_section_id": "sec_0001", "source_locator": {"title_path": ["上海交通指南"]},
            "source_material_version": "v1", "publish_status": "待发布", "chunk_id": None,
            "breadcrumb": "上海交通指南 › 机场交通", "metadata": {"unit_id": "unit_0001"},
        }])
        r = client.get("/api/materials/" + mid)
        assert r.status_code == 200
        data = r.json()["data"]
        m = data["material"]
        assert m["material_id"] == mid and m["title"] == "上海交通指南"
        assert m["category_name"] == "交通" and m["version"] == "v1"
        assert m["parse_status"] == "待解析" and m["parse_error"] is None
        assert m["file_format"] == ".md" and m["file_size"] == len(_md_bytes())
        assert m["file_name"] == "shanghai_guide.md" and m["description"] == "上海市内交通说明"
        for key in ("parse_progress", "parsed_at", "updated_at", "category_code"):
            assert key in m
        job = data["latest_parse_job"]
        assert job["job_id"] == up["job_id"] and job["job_type"] == "parse"
        assert job["status"] == "待执行" and job["material_version"] == "v1"
        assert "progress" in job and "elapsed_ms" in job and "error" in job
        assert data["unit_summary"] == {"total": 1, "待发布": 1, "已发布": 0, "已下架": 0}
        assert len(data["units"]) == 1
        u = data["units"][0]
        assert set(u.keys()) == {"unit_id", "title", "category_code", "publish_status", "chunk_id", "updated_at"}
        assert u["unit_id"] == "unit_0001" and u["chunk_id"] is None
        # 不存在 → 2004
        r = client.get("/api/materials/mat_missing")
        assert r.status_code == 404 and r.json()["code"] == 2004
        # 指定不存在版本 → 2004
        r = client.get("/api/materials/%s?version=v9" % mid)
        assert r.status_code == 404 and r.json()["code"] == 2004


# ======================================================================
# 重新上传
# ======================================================================
def test_reupload_creates_new_version_and_keeps_old(env):
    """POST /api/materials/{id}/reupload：生成 v2、previous_version=v1、旧版本保留、投递新 parse 任务。"""
    repo = env["repo"]
    with TestClient(env["app"]) as client:
        _login(client)
        up = _upload(client).json()["data"]
        mid = up["material_id"]
        new_content = "# 上海交通指南\n\n## 新版\n\n新增地铁 18 号线。\n".encode("utf-8")
        r = client.post(
            "/api/materials/%s/reupload" % mid,
            files={"file": ("shanghai_v2.md", new_content, "text/markdown")},
        )
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["material_id"] == mid
        assert data["version"] == "v2" and data["previous_version"] == "v1"
        assert data["parse_status"] == "待解析" and data["job_type"] == "parse"
        assert data["job_status"] == "待执行" and data["job_id"].startswith("job_")
        # 新版本记录：对象键含 v2 路径，沿用旧标题/分类/说明，解析状态待解析
        v2 = repo.get_material(mid, "v2")
        assert v2 is not None and v2["parse_status"] == "待解析"
        expected_v2_key = "materials/transport/%s/v2/shanghai_v2.md" % mid
        assert v2["file_path"] == expected_v2_key
        assert v2["title"] == up["title"] and v2["category_code"] == "transport"
        assert v2["description"] == "上海市内交通说明"
        assert env["store"].objects[expected_v2_key] == new_content
        # 旧版本记录仍保留（v1 未删除）
        v1 = repo.get_material(mid, "v1")
        assert v1 is not None and v1["version"] == "v1"
        # 新版本 parse 任务：material_version=v2
        job = repo.get_job(data["job_id"])
        assert job["material_version"] == "v2" and job["job_type"] == "parse"
        assert job["status"] == "待执行" and job["unit_id"] is None


def test_reupload_not_found_and_file_validation(env):
    """重新上传：资料不存在 2004；缺文件 1002；非法格式 2001；非 UTF-8 2003。"""
    repo = env["repo"]
    with TestClient(env["app"]) as client:
        _login(client)
        # 不存在 → 2004
        r = client.post("/api/materials/mat_missing/reupload",
                        files={"file": ("a.md", _md_bytes(), "text/markdown")})
        assert r.status_code == 404 and r.json()["code"] == 2004
        up = _upload(client).json()["data"]
        mid = up["material_id"]
        # 缺文件 → 1002
        r = client.post("/api/materials/%s/reupload" % mid)
        assert r.status_code == 400 and r.json()["code"] == 1002
        # 非法格式 → 2001
        r = client.post("/api/materials/%s/reupload" % mid,
                        files={"file": ("a.txt", b"text", "text/plain")})
        assert r.json()["code"] == 2001
        # 非 UTF-8 → 2003
        r = client.post("/api/materials/%s/reupload" % mid,
                        files={"file": ("a.md", b"\xff\xfe bad", "text/markdown")})
        assert r.json()["code"] == 2003
        # 校验失败不生成新版本
        versions = repo._query_all("SELECT version FROM travel_material WHERE material_id = ?", (mid,))
        assert [v["version"] for v in versions] == ["v1"]


def test_reupload_job_submit_failure_returns_5003(env, monkeypatch):
    """重新上传：submit_parse_job 抛异常 → 5003，新版本记录不回滚。"""
    repo = env["repo"]
    with TestClient(env["app"]) as client:
        _login(client)
        up = _upload(client).json()["data"]
        mid = up["material_id"]

        def broken_submit(material_id, version):
            raise BizError(5002, "业务库读写失败")

        monkeypatch.setattr(routes_material_mod, "submit_parse_job", broken_submit)
        r = client.post("/api/materials/%s/reupload" % mid,
                        files={"file": ("v2.md", _md_bytes(), "text/markdown")})
        assert r.status_code == 500 and r.json()["code"] == 5003
        assert repo.get_material(mid, "v2") is not None


def test_admin_html_served_when_present(tmp_path):
    """admin.html 存在时可由静态托管访问（不依赖外部资源）。"""
    from pathlib import Path

    static = Path("rag/static")
    assert (static / "admin.html").is_file()
    html = (static / "admin.html").read_text(encoding="utf-8")
    # 关键区块/文案存在（模块 1 视图）
    for text in ("旅游资料列表", "+ 上传资料", "资料上传", "资料详情", "重新上传（生成新版本）",
                 "/api/materials", "#materials", "#upload"):
        assert text in html, text
    # 不出现新增状态枚举字样
    for bad in ("发布中", "索引中", "清理中"):
        assert bad not in html
    # 不提供资料删除/替换/编辑入口
    assert "删除资料" not in html
