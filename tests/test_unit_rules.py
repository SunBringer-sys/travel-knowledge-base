# -*- coding: utf-8 -*-
"""知识单元管理业务规则单测（模块 2 · tests/test_unit_rules.py）。

覆盖：
  - 仅待发布可发布、仅已发布可下架；
  - 重复发布拦截（存在 待执行/执行中 index 任务 → 3004；失败任务不拦截可重试）；
  - 下架保留记录（不物理删除，chunk_id/published_at 保留）；
  - 投递参数：job_type=index、status=待执行、unit_id 正确、material_version=source_material_version；
  - 已下架无重新发布入口（接口返回 3002，T5 默认）。
"""
import pytest
from fastapi.testclient import TestClient

from rag.api.app import create_app
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings
from rag.infra.object_store import set_object_store


class FakeObjectStore:
    """对象存储桩：内存字典（占位）。"""

    def __init__(self):
        self.objects = {}


@pytest.fixture()
def env(tmp_path):
    """临时仓储 + 测试应用。"""
    repo = BizRepo(str(tmp_path / "app.db"))
    repo.init_schema()
    repo.seed_categories()
    set_biz_repo(repo)
    set_object_store(FakeObjectStore())
    settings = Settings({
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    })
    app = create_app(settings=settings, static_dir=str(tmp_path / "no_static"), repo=repo)
    # 管理端登录扩展：创建默认超级管理员账号；用例内以已登录态调用管理端接口
    repo.create_user("admin", "admin-pass-123", role="super_admin", tenant_id="default")
    yield {"repo": repo, "app": app, "client": TestClient(app)}
    set_biz_repo(None)
    set_object_store(None)
    reset_biz_repo_for_tests()
    try:
        repo.close()
    except Exception:
        pass



def _login(client, username="admin", password="admin-pass-123"):
    """管理端登录（测试辅助）：写入 Cookie，后续请求自动携带会话。"""
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    return client


def _seed(repo, status="待发布", unit_id="unit_0001", chunk_id=None, published_at=None, version="v2"):
    """写入资料（同版本只建一次）+ 一条知识单元。"""
    if repo.get_material("mat_0001", version) is None:
        repo.create_material({
            "material_id": "mat_0001", "version": version, "title": "上海交通指南",
            "category_code": "transport", "description": "", "source": "k",
            "file_name": "a.md", "file_format": ".md", "file_size": 10, "file_path": "k",
            "parse_status": "解析完成",
        })
    repo.create_units([{
        "unit_id": unit_id, "title": "浦东机场到市区交通", "content": "地铁 2 号线",
        "category_code": "transport", "source_material_id": "mat_0001",
        "source_section_id": "sec_1", "source_locator": {"title_path": ["上海交通指南"]},
        "source_material_version": version, "publish_status": status, "chunk_id": chunk_id,
        "breadcrumb": "上海交通指南", "metadata": {"unit_id": unit_id}, "published_at": published_at,
    }])
    return repo.get_unit(unit_id)


def test_only_waiting_can_publish_only_published_can_unpublish(env):
    """状态机前置校验：待发布→可发布；已发布→可下架；其它组合均被状态码拒绝。"""
    repo, client = env["repo"], env["client"]
    _seed(repo, status="待发布", unit_id="unit_wait")
    _seed(repo, status="已发布", unit_id="unit_pub", chunk_id="chk_pub",
          published_at="2026-12-21T10:00:00+08:00")
    _seed(repo, status="已下架", unit_id="unit_off", chunk_id="chk_off",
          published_at="2026-12-20T10:00:00+08:00")
    with client:
        _login(client)
        # 待发布：可发布；不可下架（3003）
        assert client.post("/api/units/unit_wait/publish").json()["code"] == 0
        assert client.post("/api/units/unit_wait/unpublish").json()["code"] == 3003
        # 已发布：不可发布（3002）；可下架
        assert client.post("/api/units/unit_pub/publish").json()["code"] == 3002
        assert client.post("/api/units/unit_pub/unpublish").json()["code"] == 0
        # 已下架（T5 默认不允许重新发布）：发布 3002；下架 3003
        assert client.post("/api/units/unit_off/publish").json()["code"] == 3002
        assert client.post("/api/units/unit_off/unpublish").json()["code"] == 3003


def test_duplicate_publish_blocked_by_active_job_and_retry_after_failure(env):
    """重复发布拦截：待执行/执行中 index 任务 → 3004；失败任务不拦截（可重试新建任务）。"""
    repo, client = env["repo"], env["client"]
    _seed(repo, status="待发布", unit_id="unit_1")
    _seed(repo, status="待发布", unit_id="unit_2")
    _seed(repo, status="待发布", unit_id="unit_3")
    # unit_1 有一次失败任务：可重新发布（新建任务）
    repo.create_job({"job_id": "job_fail", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v2", "unit_id": "unit_1", "status": "失败",
                     "error": "Milvus 写入超时"})
    with client:
        _login(client)
        # unit_1：失败任务不拦截 → 新建一条待执行任务成功
        r = client.post("/api/units/unit_1/publish").json()
        assert r["code"] == 0 and r["data"]["job_id"] != "job_fail"
        # 紧接着再次发布：已有待执行任务 → 3004
        r2 = client.post("/api/units/unit_1/publish").json()
        assert r2["code"] == 3004
        # unit_2：存在执行中任务 → 3004
        repo.create_job({"job_id": "job_run", "job_type": "index", "material_id": "mat_0001",
                         "material_version": "v2", "unit_id": "unit_2", "status": "执行中"})
        assert client.post("/api/units/unit_2/publish").json()["code"] == 3004
        # unit_3：无进行中任务 → 发布成功
        assert client.post("/api/units/unit_3/publish").json()["code"] == 0
    # 失败任务的单元仍保持待发布
    assert repo.get_unit("unit_1")["publish_status"] == "待发布"


def test_submit_job_parameters_are_correct(env):
    """投递参数：job_type=index、status=待执行、unit_id 正确、material_version=source_material_version。"""
    repo, client = env["repo"], env["client"]
    _seed(repo, status="待发布", unit_id="unit_v2", version="v2")
    _seed(repo, status="已发布", unit_id="unit_unpub", version="v2", chunk_id="chk_u",
          published_at="2026-12-21T10:00:00+08:00")
    with client:
        _login(client)
        pub = client.post("/api/units/unit_v2/publish").json()["data"]
        unpub = client.post("/api/units/unit_unpub/unpublish").json()["data"]
    pj = repo.get_job(pub["job_id"])
    assert pj["job_type"] == "index" and pj["status"] == "待执行"
    assert pj["unit_id"] == "unit_v2"
    assert pj["material_id"] == "mat_0001" and pj["material_version"] == "v2"
    assert pj["progress"] == 0 and pj["retry_count"] == 0
    uj = repo.get_job(unpub["cleanup_job_id"])
    assert uj["job_type"] == "index" and uj["status"] == "待执行"
    assert uj["unit_id"] == "unit_unpub"
    assert uj["material_id"] == "mat_0001" and uj["material_version"] == "v2"
    # 两条任务 job_type 只有 index（不新增 job_type=cleanup）
    jobs = repo._query_all("SELECT job_type FROM import_job")
    assert {j["job_type"] for j in jobs} == {"index"}
    assert len(jobs) == 2


def test_unpublish_keeps_record_no_physical_delete(env):
    """下架保留记录：记录仍在、publish_status=已下架、chunk_id/published_at 保留、is_deleted 未置位。"""
    repo, client = env["repo"], env["client"]
    _seed(repo, status="已发布", unit_id="unit_keep", chunk_id="chk_keep",
          published_at="2026-12-21T09:00:00+08:00")
    with client:
        _login(client)
        r = client.post("/api/units/unit_keep/unpublish").json()
        assert r["code"] == 0
    unit = repo.get_unit("unit_keep")
    assert unit is not None and unit["publish_status"] == "已下架"
    assert unit["chunk_id"] == "chk_keep"
    assert unit["published_at"] == "2026-12-21T09:00:00+08:00"
    assert int(unit.get("is_deleted") or 0) == 0
    # 仍可通过详情接口查询（记录保留、可追溯）
    with client:
        _login(client)
        detail = client.get("/api/units/unit_keep").json()
    assert detail["code"] == 0 and detail["data"]["unit"]["publish_status"] == "已下架"
    # 列表按 已下架 可查到
    with client:
        _login(client)
        listed = client.get("/api/units", params={"publish_status": "已下架"}).json()["data"]
    assert listed["total"] == 1 and listed["items"][0]["unit_id"] == "unit_keep"


def test_unpublished_cannot_republish_by_design(env):
    """已下架无重新发布入口（T5 默认）：接口对已下架单元返回 3002。"""
    repo, client = env["repo"], env["client"]
    _seed(repo, status="已下架", unit_id="unit_off", chunk_id="chk_off",
          published_at="2026-12-20T10:00:00+08:00")
    with client:
        _login(client)
        r = client.post("/api/units/unit_off/publish")
    assert r.status_code == 409 and r.json()["code"] == 3002
    assert "当前状态不可发布" in r.json()["message"]
    assert repo.get_unit("unit_off")["publish_status"] == "已下架"
    # 未新增任务
    assert repo._query_all("SELECT * FROM import_job") == []
