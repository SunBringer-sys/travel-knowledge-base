# -*- coding: utf-8 -*-
"""知识单元管理接口单测（模块 2 · tests/test_routes_unit.py）。

不连真实外部服务：临时 SQLite 仓储 + 注入假对象存储。仅测 API 层行为；
Worker 执行嵌入/写 Milvus/清理向量属模块 6（其单测见 test_import_pipeline.py）。
覆盖：
  - 列表筛选与返回字段（含 latest_index_job）、参数校验 1001；
  - 详情 3001 与结构；
  - 发布成功（返回 publish_status=待发布/chunk_id=null/job_type=index/job_status=待执行，
    且单元状态与 chunk_id 未被修改、库里新增一条 ImportJob）；
  - 已发布/已下架发布 → 3002；有进行中任务 → 3004；投递失败 → 5003；
  - 下架成功（置已下架，chunk_id/published_at 保留，投递 index 任务）；
  - 待发布/已下架下架 → 3003；下架投递失败 → 5003 且状态已下架。
"""
import pytest
from fastapi.testclient import TestClient

from rag.api import routes_unit as routes_unit_mod
from rag.api.app import create_app
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings
from rag.infra.errors import BizError
from rag.infra.object_store import set_object_store


class FakeObjectStore:
    """对象存储桩：内存字典（模块 2 接口不读写对象存储，仅占位避免误连 MinIO）。"""

    def __init__(self):
        self.objects = {}

    def put(self, key, data):
        self.objects[key] = data

    def get(self, key):
        return self.objects[key]

    def exists(self, key):
        return key in self.objects


@pytest.fixture()
def env(tmp_path):
    """临时仓储 + 假对象存储 + 测试应用。"""
    repo = BizRepo(str(tmp_path / "app.db"))
    repo.init_schema()
    repo.seed_categories()
    store = FakeObjectStore()
    set_biz_repo(repo)
    set_object_store(store)
    settings = Settings({
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    })
    app = create_app(settings=settings, static_dir=str(tmp_path / "no_static"), repo=repo)
    # 管理端登录扩展：创建默认超级管理员账号并登录（旧用例以已登录态调用管理端接口）
    repo.create_user("admin", "admin-pass-123", role="super_admin", tenant_id="default")
    yield {"repo": repo, "store": store, "app": app}
    set_biz_repo(None)
    set_object_store(None)
    reset_biz_repo_for_tests()
    try:
        repo.close()
    except Exception:
        pass


def _seed_material(repo, material_id="mat_0001", version="v1", title="上海交通指南", category_code="transport"):
    """写入一条资料版本行。"""
    repo.create_material({
        "material_id": material_id, "version": version, "title": title,
        "category_code": category_code, "description": "说明", "source": "k",
        "file_name": "a.md", "file_format": ".md", "file_size": 100, "file_path": "k",
        "parse_status": "解析完成",
    })


def _seed_unit(repo, unit_id="unit_0001", material_id="mat_0001", version="v1", status="待发布",
               category_code="transport", chunk_id=None, published_at=None, title="浦东机场到市区交通",
               content="浦东机场可乘地铁 2 号线。", section_id="sec_0001"):
    """写入一条知识单元记录。"""
    repo.create_units([{
        "unit_id": unit_id, "title": title, "content": content, "category_code": category_code,
        "source_material_id": material_id, "source_section_id": section_id,
        "source_locator": {"title_path": ["上海交通指南", "机场交通"], "start_line": 3, "end_line": 12},
        "source_material_version": version, "publish_status": status, "chunk_id": chunk_id,
        "breadcrumb": "上海交通指南 › 机场交通", "metadata": {"unit_id": unit_id, "category_code": category_code},
        "published_at": published_at,
    }])
    return repo.get_unit(unit_id)



def _login(client, username="admin", password="admin-pass-123"):
    """管理端登录（测试辅助）：写入 Cookie，后续请求自动携带会话。"""
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    return client


# ======================================================================
# 列表
# ======================================================================
def test_list_units_filters_and_fields(env):
    """GET /api/units：筛选 source_material_id/category_code/publish_status/keyword 与分页；字段齐全。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_material(repo, material_id="mat_0002", version="v2", title="西湖景点介绍", category_code="attraction")
    _seed_unit(repo, unit_id="unit_a", material_id="mat_0001", version="v1", status="待发布",
               title="浦东机场到市区交通", content="地铁 2 号线")
    _seed_unit(repo, unit_id="unit_b", material_id="mat_0001", version="v1", status="已发布",
               chunk_id="chk_9f2a7c1e4b", published_at="2026-12-21T10:05:00+08:00",
               title="虹桥枢纽换乘说明", content="虹桥 2 号线换乘")
    _seed_unit(repo, unit_id="unit_c", material_id="mat_0002", version="v2", status="已下架",
               category_code="attraction", chunk_id="chk_3b1c", title="西湖开放时间", content="全天开放")
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.get("/api/units")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["page"] == 1 and data["pageSize"] == 10 and data["total"] == 3
        by_id = {i["unit_id"]: i for i in data["items"]}
        item = by_id["unit_a"]
        assert set(item.keys()) == {
            "unit_id", "title", "source_material_id", "source_material_title", "category_code",
            "category_name", "source_material_version", "publish_status", "chunk_id", "updated_at",
            "latest_index_job",
        }
        assert item["source_material_title"] == "上海交通指南"
        assert item["category_name"] == "交通"
        assert item["source_material_version"] == "v1" and item["publish_status"] == "待发布"
        assert item["chunk_id"] is None and item["latest_index_job"] is None
        assert by_id["unit_b"]["chunk_id"] == "chk_9f2a7c1e4b"
        assert by_id["unit_c"]["category_name"] == "景点"
        # 筛选：来源资料（含该资料全部版本单元）
        data = client.get("/api/units?source_material_id=mat_0001").json()["data"]
        assert data["total"] == 2 and {i["unit_id"] for i in data["items"]} == {"unit_a", "unit_b"}
        # 筛选：分类
        data = client.get("/api/units?category_code=attraction").json()["data"]
        assert data["total"] == 1 and data["items"][0]["unit_id"] == "unit_c"
        # 筛选：发布状态
        data = client.get("/api/units", params={"publish_status": "已发布"}).json()["data"]
        assert data["total"] == 1 and data["items"][0]["unit_id"] == "unit_b"
        # 筛选：关键词（标题/内容）
        data = client.get("/api/units?keyword=虹桥").json()["data"]
        assert data["total"] == 1 and data["items"][0]["unit_id"] == "unit_b"
        data = client.get("/api/units", params={"keyword": "全天开放"}).json()["data"]
        assert data["total"] == 1 and data["items"][0]["unit_id"] == "unit_c"
        # 分页
        data = client.get("/api/units?page=1&pageSize=2").json()["data"]
        assert data["pageSize"] == 2 and data["total"] == 3 and len(data["items"]) == 2
        # 无匹配
        data = client.get("/api/units?keyword=不存在").json()["data"]
        assert data["total"] == 0 and data["items"] == []


def test_list_units_includes_latest_index_job_and_validates(env):
    """列表 latest_index_job 取最近一条 index 任务；非法参数返回 1001。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, status="待发布")
    repo.create_job({"job_id": "job_old", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_0001", "status": "失败",
                     "error": "Milvus 写入超时", "created_at": "2026-12-21T10:00:00+08:00"})
    repo.create_job({"job_id": "job_new", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_0001", "status": "待执行",
                     "created_at": "2026-12-21T10:05:00+08:00"})
    with TestClient(env["app"]) as client:
        _login(client)
        data = client.get("/api/units").json()["data"]
        job = data["items"][0]["latest_index_job"]
        assert job == {"job_id": "job_new", "job_type": "index", "status": "待执行", "error": None}
        # 参数校验 1001
        for qs in ("page=0", "pageSize=0", "pageSize=101",
                   "publish_status=发布中", "category_code=unknown", "keyword=" + "k" * 101):
            r = client.get("/api/units?" + qs)
            assert r.status_code == 400 and r.json()["code"] == 1001, qs


# ======================================================================
# 详情
# ======================================================================
def test_unit_detail_structure_and_not_found(env):
    """GET /api/units/{id}：unit 全字段 + latest_index_job；不存在 3001；section_title_path 回退。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, status="已发布", chunk_id="chk_abc", published_at="2026-12-21T10:05:00+08:00")
    # 写入来源 Section（title_path 优先取 Section.title_path）
    repo.create_sections([{
        "section_id": "sec_0001", "doc_id": "mat_0001", "title_path": ["上海交通指南", "机场交通", "浦东机场"],
        "page": None, "text": "章节正文", "seq_no": 1, "source_material_version": "v1",
    }])
    repo.create_job({"job_id": "job_1", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_0001", "status": "成功", "progress": 100,
                     "created_at": "2026-12-21T10:00:00+08:00"})
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.get("/api/units/unit_0001")
        assert r.status_code == 200
        data = r.json()["data"]
        u = data["unit"]
        assert u["unit_id"] == "unit_0001" and u["title"] == "浦东机场到市区交通"
        assert u["content"].startswith("浦东机场可乘地铁")
        assert u["category_code"] == "transport" and u["category_name"] == "交通"
        assert u["publish_status"] == "已发布" and u["chunk_id"] == "chk_abc"
        assert u["breadcrumb"] == "上海交通指南 › 机场交通"
        assert u["metadata"]["unit_id"] == "unit_0001"
        assert u["source_material_id"] == "mat_0001"
        assert u["source_material_title"] == "上海交通指南"
        assert u["source_material_version"] == "v1"
        assert u["source_section_id"] == "sec_0001"
        assert u["source_locator"]["start_line"] == 3 and u["source_locator"]["end_line"] == 12
        assert u["section_title_path"] == ["上海交通指南", "机场交通", "浦东机场"]
        assert u["published_at"] == "2026-12-21T10:05:00+08:00"
        assert u["created_at"] and u["updated_at"]
        job = data["latest_index_job"]
        assert job["job_id"] == "job_1" and job["job_type"] == "index"
        assert job["material_id"] == "mat_0001" and job["material_version"] == "v1"
        assert job["status"] == "成功" and job["error"] is None
        # 不存在 → 3001
        r = client.get("/api/units/unit_missing")
        assert r.status_code == 404 and r.json()["code"] == 3001
        # latest_index_job 为空时返回 None，section_title_path 回退 source_locator.title_path
        _seed_unit(repo, unit_id="unit_nosec", section_id="sec_missing", status="待发布")
        data = client.get("/api/units/unit_nosec").json()["data"]
        assert data["latest_index_job"] is None
        assert data["unit"]["section_title_path"] == ["上海交通指南", "机场交通"]


# ======================================================================
# 发布
# ======================================================================
def test_publish_success_only_submits_index_job(env):
    """发布成功：返回仍为 待发布/chunk_id=null，单元字段未修改，新增一条 index 任务。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, status="待发布", chunk_id=None)
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.post("/api/units/unit_0001/publish")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["unit_id"] == "unit_0001"
        assert data["publish_status"] == "待发布" and data["chunk_id"] is None
        assert data["job_type"] == "index" and data["job_status"] == "待执行"
        assert data["job_id"].startswith("job_")
    # 单元未被接口修改：仍待发布、chunk_id 为空、published_at 为空
    unit = repo.get_unit("unit_0001")
    assert unit["publish_status"] == "待发布"
    assert unit["chunk_id"] is None and unit["published_at"] is None
    # 库里新增一条 index 任务（待执行、unit_id 非空、material_version=source_material_version）
    job = repo.get_job(data["job_id"])
    assert job["job_type"] == "index" and job["status"] == "待执行"
    assert job["unit_id"] == "unit_0001" and job["material_id"] == "mat_0001"
    assert job["material_version"] == "v1" and job["progress"] == 0 and job["retry_count"] == 0


def test_publish_rejects_non_waiting_and_active_job_and_submit_failure(env):
    """发布：已发布/已下架 → 3002；不存在 → 3001；有进行中任务 → 3004；投递失败 → 5003。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, unit_id="unit_pub", status="已发布", chunk_id="chk_pub",
               published_at="2026-12-21T10:00:00+08:00")
    _seed_unit(repo, unit_id="unit_off", status="已下架", chunk_id="chk_off")
    _seed_unit(repo, unit_id="unit_run", status="待发布")
    repo.create_job({"job_id": "job_running", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_run", "status": "执行中"})
    _seed_unit(repo, unit_id="unit_fail", status="待发布")
    with TestClient(env["app"]) as client:
        _login(client)
        # 已发布/已下架 → 3002
        r = client.post("/api/units/unit_pub/publish")
        assert r.status_code == 409 and r.json()["code"] == 3002
        r = client.post("/api/units/unit_off/publish")
        assert r.status_code == 409 and r.json()["code"] == 3002
        # 不存在 → 3001
        r = client.post("/api/units/unit_missing/publish")
        assert r.status_code == 404 and r.json()["code"] == 3001
        # 有进行中任务 → 3004（不新增任务）
        before = len(repo._query_all("SELECT * FROM import_job"))
        r = client.post("/api/units/unit_run/publish")
        assert r.status_code == 409 and r.json()["code"] == 3004
        assert len(repo._query_all("SELECT * FROM import_job")) == before

    # 投递失败 → 5003，单元仍待发布，未新增任务
    def broken_submit(unit_id):
        raise BizError(5002, "业务库读写失败")

    monkeypatch_ok = True
    orig = routes_unit_mod.submit_index_job
    routes_unit_mod.submit_index_job = broken_submit
    try:
        before = len(repo._query_all("SELECT * FROM import_job"))
        with TestClient(env["app"]) as client:
            _login(client)
            r = client.post("/api/units/unit_fail/publish")
        assert r.status_code == 500 and r.json()["code"] == 5003
        assert len(repo._query_all("SELECT * FROM import_job")) == before
        assert repo.get_unit("unit_fail")["publish_status"] == "待发布"
    finally:
        routes_unit_mod.submit_index_job = orig


# ======================================================================
# 下架
# ======================================================================
def test_unpublish_success_keeps_record_and_submits_cleanup_job(env):
    """下架成功：置已下架，保留 chunk_id/published_at，投递 index 清理任务。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, status="已发布", chunk_id="chk_pub_1", published_at="2026-12-21T10:00:00+08:00")
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.post("/api/units/unit_0001/unpublish")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["unit_id"] == "unit_0001" and data["publish_status"] == "已下架"
        assert data["chunk_id"] == "chk_pub_1"
        assert data["cleanup_job_type"] == "index" and data["cleanup_job_status"] == "待执行"
        assert data["cleanup_job_id"].startswith("job_")
    # 记录保留、chunk_id/published_at 保留
    unit = repo.get_unit("unit_0001")
    assert unit is not None and unit["publish_status"] == "已下架"
    assert unit["chunk_id"] == "chk_pub_1"
    assert unit["published_at"] == "2026-12-21T10:00:00+08:00"
    # 管理端登录扩展：下架写操作的 updated_by 记录当前登录用户名
    assert unit["updated_by"] == "admin"
    # 投递一条 index 任务
    job = repo.get_job(data["cleanup_job_id"])
    assert job["job_type"] == "index" and job["status"] == "待执行"
    assert job["unit_id"] == "unit_0001" and job["material_id"] == "mat_0001"
    assert job["material_version"] == "v1"


def test_unpublish_rejects_wrong_status_and_submit_failure(env):
    """下架：待发布/已下架 → 3003；不存在 → 3001；投递失败 → 5003 且状态已置已下架。"""
    repo = env["repo"]
    _seed_material(repo)
    _seed_unit(repo, unit_id="unit_wait", status="待发布")
    _seed_unit(repo, unit_id="unit_off", status="已下架", chunk_id="chk_off")
    _seed_unit(repo, unit_id="unit_fail", status="已发布", chunk_id="chk_fail",
               published_at="2026-12-20T10:00:00+08:00")
    with TestClient(env["app"]) as client:
        _login(client)
        r = client.post("/api/units/unit_wait/unpublish")
        assert r.status_code == 409 and r.json()["code"] == 3003
        r = client.post("/api/units/unit_off/unpublish")
        assert r.status_code == 409 and r.json()["code"] == 3003
        r = client.post("/api/units/unit_missing/unpublish")
        assert r.status_code == 404 and r.json()["code"] == 3001
    # 投递失败 → 5003，但状态已置已下架（不回滚），保留 chunk_id/published_at
    orig = routes_unit_mod.submit_cleanup_job
    routes_unit_mod.submit_cleanup_job = lambda unit_id: (_ for _ in ()).throw(BizError(5002, "业务库读写失败"))
    try:
        with TestClient(env["app"]) as client:
            _login(client)
            r = client.post("/api/units/unit_fail/unpublish")
        assert r.status_code == 500
        body = r.json()
        assert body["code"] == 5003
        assert "下架成功" in body["message"]
        unit = repo.get_unit("unit_fail")
        assert unit["publish_status"] == "已下架"
        assert unit["chunk_id"] == "chk_fail"
        assert unit["published_at"] == "2026-12-20T10:00:00+08:00"
    finally:
        routes_unit_mod.submit_cleanup_job = orig


# ======================================================================
# admin.html 模块 2 视图存在性（静态检查）
# ======================================================================
def test_admin_html_has_unit_views_and_no_forbidden_entries():
    """admin.html 含 04/05 视图、下架确认弹层与路由；无新增/编辑/删除入口与状态枚举。"""
    html = open("rag/static/admin.html", encoding="utf-8").read()
    for text in ("data-view=\"units\"", "data-view=\"unit-detail\"", "知识单元列表", "知识单元详情",
                 "确认下架", "/api/units", "#units", "#unit/", "索引任务：", "—（空）"):
        assert text in html, text
    for bad in ("发布中", "索引中", "清理中"):
        assert bad not in html, bad
