# -*- coding: utf-8 -*-
"""资料管理业务规则单测（模块 1 · tests/test_material_rules.py）。

覆盖：
  - 版本递增（next_version v1 → v2 → v3）；
  - 重新上传沿用旧标题/分类/说明（T6 默认不允许修改）；
  - 对象键含新版本（materials/{category_code}/{material_id}/{version}/{filename}）；
  - 投递 parse 任务只写 ImportJob，不改 TravelMaterial 状态（待解析 不被接口置为 解析中）；
  - 重新上传后旧版本记录仍存在、旧版本内容不变。
"""
import pytest
from fastapi.testclient import TestClient

from rag.api.app import create_app
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings
from rag.infra.object_store import set_object_store


class FakeObjectStore:
    """对象存储桩：内存对象字典。"""

    def __init__(self):
        self.objects = {}

    def put(self, key, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.objects[key] = bytes(data)

    def get(self, key):
        return self.objects[key]

    def exists(self, key):
        return key in self.objects


@pytest.fixture()
def env(tmp_path):
    """临时仓储 + 假对象存储 + 应用。"""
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
    app = create_app(settings=settings, static_dir=str(tmp_path / "static_missing"), repo=repo)
    # 管理端登录扩展：创建默认超级管理员账号；用例内以已登录态调用管理端接口
    repo.create_user("admin", "admin-pass-123", role="super_admin", tenant_id="default")
    yield {"repo": repo, "store": store, "app": app, "client": TestClient(app)}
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


def _md(title="上海交通指南", body="浦东机场可乘地铁 2 号线。"):
    """构造 Markdown 字节。"""
    return ("# %s\n\n%s\n" % (title, body)).encode("utf-8")


def test_version_increments_v1_v2_v3(env):
    """版本递增：首次上传 v1，连续重新上传得到 v2、v3；每次重新上传均为新版本行。"""
    repo, client = env["repo"], env["client"]
    with client:
        _login(client)
        up = client.post("/api/materials/upload", data={
            "category_code": "transport", "title": "上海交通指南", "description": "说明",
        }, files={"file": ("a.md", _md(), "text/markdown")}).json()["data"]
        mid = up["material_id"]
        assert up["version"] == "v1"
        assert repo.next_version(mid) == "v2"
        r2 = client.post("/api/materials/%s/reupload" % mid,
                         files={"file": ("b.md", _md(body="第二版"), "text/markdown")}).json()["data"]
        assert r2["version"] == "v2" and r2["previous_version"] == "v1"
        assert repo.next_version(mid) == "v3"
        r3 = client.post("/api/materials/%s/reupload" % mid,
                         files={"file": ("c.md", _md(body="第三版"), "text/markdown")}).json()["data"]
        assert r3["version"] == "v3" and r3["previous_version"] == "v2"
        # 三份版本记录都在（旧版本记录保留不删）
        rows = repo._query_all("SELECT version FROM travel_material WHERE material_id = ? ORDER BY version", (mid,))
        assert [r["version"] for r in rows] == ["v1", "v2", "v3"]


def test_reupload_inherits_old_fields_without_editing(env):
    """重新上传沿用旧标题/分类/说明（T6 默认：不允许改名/分类/说明）。"""
    repo, client = env["repo"], env["client"]
    with client:
        _login(client)
        up = client.post("/api/materials/upload", data={
            "category_code": "food", "title": "成都美食清单", "description": "特色美食与推荐",
        }, files={"file": ("cd.md", _md("成都美食清单"), "text/markdown")}).json()["data"]
        mid = up["material_id"]
        r = client.post("/api/materials/%s/reupload" % mid,
                        files={"file": ("cd2.md", _md("成都美食清单", "第二版内容"), "text/markdown")}).json()["data"]
        assert r["version"] == "v2"
        v2 = repo.get_material(mid, "v2")
        assert v2["title"] == "成都美食清单"
        assert v2["category_code"] == "food"
        assert v2["description"] == "特色美食与推荐"


def test_object_keys_include_version_and_old_key_kept(env):
    """对象键含版本：v1 写 v1 路径、v2 写 v2 路径；旧路径对象保留。"""
    repo, store, client = env["repo"], env["store"], env["client"]
    with client:
        _login(client)
        up = client.post("/api/materials/upload", data={
            "category_code": "attraction", "title": "西湖景点介绍", "description": "",
        }, files={"file": ("westlake.md", _md("西湖景点介绍"), "text/markdown")}).json()["data"]
        mid = up["material_id"]
        k1 = "materials/attraction/%s/v1/westlake.md" % mid
        assert k1 in store.objects
        client.post("/api/materials/%s/reupload" % mid,
                    files={"file": ("westlake_v2.md", _md("西湖景点介绍", "新版"), "text/markdown")})
        k2 = "materials/attraction/%s/v2/westlake_v2.md" % mid
        assert k2 in store.objects and k1 in store.objects
        # 旧版本原文件内容未被覆盖
        assert store.objects[k1] == _md("西湖景点介绍")
        v1 = repo.get_material(mid, "v1")
        v2 = repo.get_material(mid, "v2")
        assert v1["file_path"] == k1 and v2["file_path"] == k2
        assert v1["file_size"] == len(_md("西湖景点介绍"))


def test_submit_parse_job_only_writes_import_job(env):
    """投递 parse 任务只写 ImportJob：资料解析状态保持 待解析，不被接口置为 解析中。"""
    repo, client = env["repo"], env["client"]
    with client:
        _login(client)
        up = client.post("/api/materials/upload", data={
            "category_code": "hotel", "title": "西湖周边酒店", "description": "",
        }, files={"file": ("hotel.md", _md("西湖周边酒店"), "text/markdown")}).json()["data"]
        mid = up["material_id"]
        # 接口返回后（Worker 尚未取任务）：资料状态为 待解析（不是 解析中）
        assert repo.get_material(mid, "v1")["parse_status"] == "待解析"
        assert repo.get_material(mid, "v1")["parsed_at"] is None
        assert repo.get_material(mid, "v1")["parse_error"] is None
        job = repo.get_job(up["job_id"])
        assert job["status"] == "待执行" and job["progress"] == 0
        # 重新上传同样只新建一条待执行任务，不改任何资料状态
        r2 = client.post("/api/materials/%s/reupload" % mid,
                         files={"file": ("hotel2.md", _md("西湖周边酒店", "新版"), "text/markdown")}).json()["data"]
        assert repo.get_material(mid, "v2")["parse_status"] == "待解析"
        job2 = repo.get_job(r2["job_id"])
        assert job2["status"] == "待执行" and job2["material_version"] == "v2"
        # 资料记录上的 parse_status 全为 待解析（接口不写解析中/解析完成）
        rows = repo._query_all("SELECT parse_status FROM travel_material WHERE material_id = ?", (mid,))
        assert {r["parse_status"] for r in rows} == {"待解析"}
        # ImportJob 只有 parse 类型（2 条），均为 待执行
        jobs = repo._query_all("SELECT job_type, status FROM import_job")
        assert {(j["job_type"], j["status"]) for j in jobs} == {("parse", "待执行")}
        assert len(jobs) == 2
