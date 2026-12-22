# -*- coding: utf-8 -*-
"""管理端登录路由与租户隔离接口单测（管理端登录 + 两级角色 + 租户隔离扩展）。

不连真实 Milvus/MongoDB/MinIO/LLM：临时 SQLite 仓储 + 假对象存储 + 假 query_pipeline.ask。
覆盖：
  - POST /api/auth/login：成功下发 HttpOnly Cookie（tk_session、SameSite=lax、Max-Age=7 天）、
    密码错误 401、缺参数 1001、停用账号 401；
  - GET /api/auth/me：已登录返回用户（不含 password_hash/salt）、未登录 401；
  - POST /api/auth/logout：删除会话、清除 Cookie，之后 /api/auth/me 401；
  - 会话过期 / 篡改 token：/api/auth/me 401，管理端接口 401；
  - 管理端接口未登录 401：/api/materials 列表/上传/详情/重传、/api/units 列表/详情/发布/下架；
  - 数据范围：admin 列表只返回本租户资料/知识单元（total 同口径）；详情/重传/发布/下架
    访问非本租户对象返回 404（2004/3001，不暴露存在性）；super_admin 看全部、可操作任意租户；
  - 写操作 created_by/updated_by = 当前用户名；
  - /api/qa/ask 保持匿名可用；已登录时 Query.acl 取当前用户 acl_json，未登录 ["public"]；
  - /api/health、/api/meta/categories 保持公开（首页 index.html 匿名调用分类接口）。
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from rag.api import routes_qa
from rag.api.app import create_app
from rag.contracts.models import Answer, Query
from rag.infra import cache as cache_mod
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings, set_settings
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


class FakeAsk:
    """假 query_pipeline.ask：记录 Query 入参并返回一个最小正常 QueryResult。"""

    def __init__(self):
        self.calls = []

    def __call__(self, query, callbacks=None, *, record_id="", trace_id=""):
        self.calls.append({"query": query, "record_id": record_id, "trace_id": trace_id})
        if callbacks is not None:
            callbacks.on_meta({
                "trace_id": trace_id, "record_id": record_id,
                "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False,
            })
            callbacks.on_delta("回答")
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(text="回答", citations=[], abstained=False, trace_id=trace_id),
            abstained=False, hit_material=True, persisted=True,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False, error=None,
        )


def _md(title="上海交通指南", body="浦东机场可乘地铁 2 号线。"):
    """构造 Markdown 字节。"""
    return ("# %s\n\n%s\n" % (title, body)).encode("utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时仓储 + 假对象存储 + 测试应用 + 假 ask；创建三个账号（超管 / 租户 a / 租户 b）。"""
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
    set_settings(settings)
    cache_mod.reset_for_tests()
    fake_ask = FakeAsk()
    monkeypatch.setattr(routes_qa.query_pipeline, "ask", fake_ask)
    app = create_app(settings=settings, static_dir=str(tmp_path / "static_missing"), repo=repo)
    # 账号：超级管理员、租户 a 的 admin、租户 b 的 admin（密码由 create_user 哈希）
    repo.create_user("root", "root-pass-123", role="super_admin", tenant_id="default")
    repo.create_user("alice", "alice-pass-123", role="admin", tenant_id="tenant_a")
    repo.create_user("bob", "bob-pass-123", role="admin", tenant_id="tenant_b")
    yield {"repo": repo, "store": store, "app": app, "settings": settings, "ask": fake_ask}
    set_biz_repo(None)
    set_object_store(None)
    reset_biz_repo_for_tests()
    cache_mod.reset_for_tests()
    set_settings(Settings())
    try:
        repo.close()
    except Exception:
        pass


def _login(client, username, password):
    """登录（测试辅助）：返回登录响应对象。"""
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _seed_material(repo, material_id, tenant, title="资料"):
    """写入一条指定租户的资料（解析完成）。"""
    repo.create_material({
        "material_id": material_id, "version": "v1", "title": title, "category_code": "transport",
        "description": "", "source": "k", "file_name": "a.md", "file_format": ".md", "file_size": 10,
        "file_path": "k", "tenant": tenant, "acl": ["public"], "parse_status": "解析完成",
    })


def _seed_unit(repo, unit_id, material_id, tenant, status="待发布", chunk_id=None, version="v1"):
    """写入一条指定租户来源资料的知识单元。"""
    repo.create_units([{
        "unit_id": unit_id, "title": "单元 " + unit_id, "content": "内容", "category_code": "transport",
        "source_material_id": material_id, "source_section_id": "sec_1",
        "source_locator": {"title_path": ["章节"]}, "source_material_version": version,
        "publish_status": status, "chunk_id": chunk_id, "breadcrumb": "面包屑",
        "metadata": {"unit_id": unit_id},
        "published_at": "2026-12-21T10:00:00+08:00" if status == "已发布" else None,
    }])


# ======================================================================
# 登录 / 登出 / me / Cookie 属性
# ======================================================================
def test_login_success_sets_httponly_cookie_and_me_returns_public_user(env):
    """登录成功：HTTP 200、Set-Cookie 含 tk_session + HttpOnly + SameSite=lax + Max-Age=604800；
    /api/auth/me 返回用户且不含 password_hash/salt；Cookie 值不是数据库中的明文（库中存 sha256 摘要）。"""
    with TestClient(env["app"]) as client:
        r = _login(client, "alice", "alice-pass-123")
        assert r.status_code == 200 and r.json()["code"] == 0
        user = r.json()["data"]["user"]
        assert user["username"] == "alice" and user["role"] == "admin" and user["tenant_id"] == "tenant_a"
        assert "password_hash" not in user and "salt" not in user
        set_cookie = r.headers.get("set-cookie", "")
        assert "tk_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=lax" in set_cookie.lower()
        assert "Max-Age=604800" in set_cookie
        assert "Path=/" in set_cookie
        # me：已登录返回同一用户
        me = client.get("/api/auth/me")
        assert me.status_code == 200 and me.json()["code"] == 0
        assert me.json()["data"]["user"]["username"] == "alice"
        # 会话表中只存 sha256(token)，不存明文 token
        token = client.cookies.get("tk_session")
        assert token
        sessions = env["repo"]._query_all("SELECT token_hash, user_id FROM user_session")
        assert len(sessions) == 1
        assert sessions[0]["token_hash"] != token
        assert len(sessions[0]["token_hash"]) == 64
        assert "alice" not in token


def test_login_wrong_password_and_missing_fields(env):
    """密码错误 → 401；未知用户 → 401（同一文案）；缺参数/空值 → 1001；停用账号 → 401。"""
    with TestClient(env["app"]) as client:
        r = _login(client, "alice", "wrong-pass")
        assert r.status_code == 401 and r.json()["code"] == 401 and r.json()["data"] is None
        r2 = _login(client, "nobody", "whatever")
        assert r2.status_code == 401 and r2.json()["message"] == r.json()["message"]
        # 缺字段/空值/非 JSON → 1001
        for body in ({}, {"username": "alice"}, {"username": "alice", "password": ""},
                     {"username": "", "password": "x"}, {"username": 1, "password": "x"}):
            bad = client.post("/api/auth/login", json=body)
            assert bad.status_code == 400 and bad.json()["code"] == 1001, body
        # 停用账号：直接改库状态后登录 → 401
        env["repo"]._execute("UPDATE app_user SET status = 'disabled' WHERE username = 'bob'")
        r3 = _login(client, "bob", "bob-pass-123")
        assert r3.status_code == 401 and r3.json()["code"] == 401
        # 无 Cookie 下发
        assert "tk_session=" not in r3.headers.get("set-cookie", "")


def test_logout_clears_session_and_me_returns_401(env):
    """登出：清除 Cookie、删除会话记录；之后 /api/auth/me 与管理端接口 401。"""
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        assert client.get("/api/auth/me").status_code == 200
        out = client.post("/api/auth/logout")
        assert out.status_code == 200 and out.json()["code"] == 0
        # 会话记录已删除
        assert env["repo"]._query_all("SELECT * FROM user_session") == []
        # 即使客户端保留旧 token，也 401
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/materials").status_code == 401


def test_me_unauthorized_and_expired_session(env):
    """未登录 → 401；会话过期（expires_at 已过）→ 401 且过期会话被清理；伪造/篡改 token → 401。"""
    with TestClient(env["app"]) as client:
        r = client.get("/api/auth/me")
        assert r.status_code == 401 and r.json() == {"code": 401, "message": r.json()["message"], "data": None}
        # 登录后把会话过期时间改成过去 → 401，且过期会话删除
        assert _login(client, "root", "root-pass-123").status_code == 200
        env["repo"]._execute("UPDATE user_session SET expires_at = '2000-01-01T00:00:00+08:00'")
        r2 = client.get("/api/auth/me")
        assert r2.status_code == 401 and r2.json()["code"] == 401
        assert env["repo"]._query_all("SELECT * FROM user_session") == []
        # 伪造 cookie token → 401
        client.cookies.set("tk_session", "forged-token-value")
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/materials").status_code == 401


def test_password_not_stored_in_plaintext_in_db(env):
    """库中 app_user.password_hash 不等于明文密码、不包含明文；salt 非空。"""
    rows = env["repo"]._query_all("SELECT username, password_hash, salt FROM app_user")
    for row in rows:
        assert row["password_hash"] and row["password_hash"] not in ("alice-pass-123", "bob-pass-123", "root-pass-123")
        assert "pass-123" not in row["password_hash"] and row["salt"]
    alice = env["repo"].get_user_by_username("alice")
    assert alice["password_hash"] != "alice-pass-123"
    assert "alice-pass-123" not in alice["password_hash"]


# ======================================================================
# 未登录 401（所有管理端接口）
# ======================================================================
def test_management_endpoints_require_login_401(env):
    """未登录调用全部管理端接口 → HTTP 401 + 统一错误响应 {code:401, message, data:null}。"""
    with TestClient(env["app"]) as client:
        checks = [
            ("GET", "/api/materials", None),
            ("GET", "/api/materials/mat_x", None),
            ("POST", "/api/materials/mat_x/reupload", None),
            ("GET", "/api/units", None),
            ("GET", "/api/units/unit_x", None),
            ("POST", "/api/units/unit_x/publish", None),
            ("POST", "/api/units/unit_x/unpublish", None),
        ]
        for method, path, body in checks:
            r = client.request(method, path, json=body)
            assert r.status_code == 401, (method, path, r.status_code)
            payload = r.json()
            assert payload["code"] == 401 and payload["data"] is None and payload["message"]
        # 上传接口未登录 → 401（不落数据）
        r = client.post("/api/materials/upload", data={"category_code": "transport", "title": "t"},
                        files={"file": ("a.md", _md(), "text/markdown")})
        assert r.status_code == 401 and r.json()["code"] == 401
        assert env["repo"].list_materials({})[1] == 0


def test_public_endpoints_stay_open(env):
    """/api/health、/api/meta/categories 保持公开（首页 index.html 匿名调用分类接口）；/api/qa/ask 匿名可用。"""
    with TestClient(env["app"]) as client:
        assert client.get("/api/health").status_code == 200
        r = client.get("/api/meta/categories")
        assert r.status_code == 200 and r.json()["code"] == 0 and r.json()["data"]["total"] == 5
        qa = client.post("/api/qa/ask", json={"question": "浦东机场怎么去外滩？"})
        assert qa.status_code == 200 and "text/event-stream" in qa.headers.get("content-type", "")
        assert len(env["ask"].calls) == 1
        assert env["ask"].calls[0]["query"].acl == ["public"]


# ======================================================================
# 数据范围：资料管理（列表 / 详情 / 重传）
# ======================================================================
def test_material_list_tenant_isolation_and_total(env):
    """列表：alice(a) 只见 tenant_a 资料且 total 只计本租户；bob(b) 只见 tenant_b；root 看全部。"""
    repo = env["repo"]
    _seed_material(repo, "mat_a1", "tenant_a", "A资料1")
    _seed_material(repo, "mat_a2", "tenant_a", "A资料2")
    _seed_material(repo, "mat_b1", "tenant_b", "B资料1")
    _seed_material(repo, "mat_d1", "default", "默认租户资料")
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        data = client.get("/api/materials").json()["data"]
        assert data["total"] == 2 and {m["material_id"] for m in data["items"]} == {"mat_a1", "mat_a2"}
        # 分页 total 也基于过滤范围
        p = client.get("/api/materials?page=1&pageSize=1").json()["data"]
        assert p["total"] == 2 and len(p["items"]) == 1
        # 按名称筛选仍受租户限制
        assert client.get("/api/materials?name=B资料").json()["data"]["total"] == 0
        # 换 bob
        client.post("/api/auth/logout")
        assert _login(client, "bob", "bob-pass-123").status_code == 200
        data_b = client.get("/api/materials").json()["data"]
        assert data_b["total"] == 1 and data_b["items"][0]["material_id"] == "mat_b1"
        # 换 root：看全部租户（4 条）
        client.post("/api/auth/logout")
        assert _login(client, "root", "root-pass-123").status_code == 200
        data_r = client.get("/api/materials").json()["data"]
        assert data_r["total"] == 4
        assert {m["material_id"] for m in data_r["items"]} == {"mat_a1", "mat_a2", "mat_b1", "mat_d1"}


def test_material_detail_and_reupload_cross_tenant_404(env):
    """详情/重传跨租户：admin 访问非本租户资料返回 404（2004，与不存在一致）；super_admin 放行。"""
    repo = env["repo"]
    _seed_material(repo, "mat_a1", "tenant_a", "A资料")
    _seed_material(repo, "mat_b1", "tenant_b", "B资料")
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        assert client.get("/api/materials/mat_a1").status_code == 200
        # 跨租户详情 → 404 code=2004，与不存在资料一致
        r = client.get("/api/materials/mat_b1")
        assert r.status_code == 404 and r.json()["code"] == 2004
        r_missing = client.get("/api/materials/mat_not_exist")
        assert r_missing.status_code == 404 and r_missing.json()["code"] == 2004
        assert r.json()["message"] == r_missing.json()["message"]
        # 跨租户重传 → 404 code=2004，不生成新版本
        r2 = client.post("/api/materials/mat_b1/reupload",
                         files={"file": ("v2.md", _md("B资料", "新版"), "text/markdown")})
        assert r2.status_code == 404 and r2.json()["code"] == 2004
        assert repo.get_material("mat_b1", "v2") is None
        # 本租户重传成功：新版本沿用原 tenant；created_by/updated_by=alice
        r3 = client.post("/api/materials/mat_a1/reupload",
                         files={"file": ("v2.md", _md("A资料", "新版"), "text/markdown")})
        assert r3.status_code == 200 and r3.json()["data"]["version"] == "v2"
        v2 = repo.get_material("mat_a1", "v2")
        assert v2["tenant"] == "tenant_a"
        assert v2["created_by"] == "alice" and v2["updated_by"] == "alice"
    # super_admin 可看/可重传任意租户
    with TestClient(env["app"]) as client:
        assert _login(client, "root", "root-pass-123").status_code == 200
        assert client.get("/api/materials/mat_b1").status_code == 200
        r4 = client.post("/api/materials/mat_b1/reupload",
                         files={"file": ("v2.md", _md("B资料", "新版"), "text/markdown")})
        assert r4.status_code == 200 and r4.json()["data"]["version"] == "v2"
        assert repo.get_material("mat_b1", "v2")["created_by"] == "root"


def test_upload_uses_current_user_tenant_and_username(env):
    """上传：资料 tenant=当前用户 tenant_id，created_by/updated_by=当前用户名。"""
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        r = client.post("/api/materials/upload", data={
            "category_code": "transport", "title": "A租户资料", "description": "说明",
        }, files={"file": ("a.md", _md("A租户资料"), "text/markdown")})
        assert r.status_code == 200 and r.json()["code"] == 0
        mid = r.json()["data"]["material_id"]
        m = env["repo"].get_material(mid, "v1")
        assert m["tenant"] == "tenant_a" and m["created_by"] == "alice" and m["updated_by"] == "alice"
        # 上传后该资料归 tenant_a：bob 看不到
        client.post("/api/auth/logout")
        assert _login(client, "bob", "bob-pass-123").status_code == 200
        assert client.get("/api/materials").json()["data"]["total"] == 0
        assert client.get("/api/materials/" + mid).status_code == 404


# ======================================================================
# 数据范围：知识单元管理（列表 / 详情 / 发布 / 下架）
# ======================================================================
def test_unit_list_tenant_isolation_and_total(env):
    """知识单元列表：admin 只见本租户来源资料的单元（total 同口径）；super_admin 看全部。"""
    repo = env["repo"]
    _seed_material(repo, "mat_a1", "tenant_a", "A资料")
    _seed_material(repo, "mat_b1", "tenant_b", "B资料")
    _seed_unit(repo, "unit_a1", "mat_a1", "tenant_a", status="待发布")
    _seed_unit(repo, "unit_a2", "mat_a1", "tenant_a", status="已发布", chunk_id="chk_a2")
    _seed_unit(repo, "unit_b1", "mat_b1", "tenant_b", status="待发布")
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        data = client.get("/api/units").json()["data"]
        assert data["total"] == 2 and {u["unit_id"] for u in data["items"]} == {"unit_a1", "unit_a2"}
        assert client.get("/api/units?page=1&pageSize=1").json()["data"]["total"] == 2
        # 用另一租户的 source_material_id 过滤：查不到
        assert client.get("/api/units?source_material_id=mat_b1").json()["data"]["total"] == 0
        client.post("/api/auth/logout")
        assert _login(client, "root", "root-pass-123").status_code == 200
        data_r = client.get("/api/units").json()["data"]
        assert data_r["total"] == 3


def test_unit_detail_publish_unpublish_cross_tenant_404(env):
    """知识单元详情/发布/下架跨租户：admin 访问非本租户单元返回 404（3001）；super_admin 放行。"""
    repo = env["repo"]
    _seed_material(repo, "mat_a1", "tenant_a", "A资料")
    _seed_material(repo, "mat_b1", "tenant_b", "B资料")
    _seed_unit(repo, "unit_a_wait", "mat_a1", "tenant_a", status="待发布")
    _seed_unit(repo, "unit_b_wait", "mat_b1", "tenant_b", status="待发布")
    _seed_unit(repo, "unit_b_pub", "mat_b1", "tenant_b", status="已发布", chunk_id="chk_b_pub")
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        # 本租户详情/发布放行
        assert client.get("/api/units/unit_a_wait").status_code == 200
        pub_a = client.post("/api/units/unit_a_wait/publish")
        assert pub_a.status_code == 200 and pub_a.json()["code"] == 0
        # 跨租户详情 → 404 code=3001
        r = client.get("/api/units/unit_b_wait")
        assert r.status_code == 404 and r.json()["code"] == 3001
        r_missing = client.get("/api/units/unit_not_exist")
        assert r_missing.status_code == 404 and r.json()["code"] == 3001
        assert r.json()["message"] == r_missing.json()["message"]
        # 跨租户发布 → 404 code=3001，不投递任务
        jobs_before = len(repo._query_all("SELECT * FROM import_job WHERE unit_id = 'unit_b_wait'"))
        r2 = client.post("/api/units/unit_b_wait/publish")
        assert r2.status_code == 404 and r2.json()["code"] == 3001
        assert len(repo._query_all("SELECT * FROM import_job WHERE unit_id = 'unit_b_wait'")) == jobs_before
        # 跨租户下架 → 404 code=3001，状态保持已发布
        r3 = client.post("/api/units/unit_b_pub/unpublish")
        assert r3.status_code == 404 and r3.json()["code"] == 3001
        assert repo.get_unit("unit_b_pub")["publish_status"] == "已发布"
    # super_admin：跨租户可看、可发布、可下架；下架 updated_by=root
    with TestClient(env["app"]) as client:
        assert _login(client, "root", "root-pass-123").status_code == 200
        assert client.get("/api/units/unit_b_wait").status_code == 200
        r4 = client.post("/api/units/unit_b_wait/publish")
        assert r4.status_code == 200 and r4.json()["code"] == 0
        r5 = client.post("/api/units/unit_b_pub/unpublish")
        assert r5.status_code == 200 and r5.json()["code"] == 0
        assert repo.get_unit("unit_b_pub")["publish_status"] == "已下架"
        assert repo.get_unit("unit_b_pub")["updated_by"] == "root"


def test_unpublish_updates_updated_by_to_current_user(env):
    """下架：updated_by 记录当前登录用户名（非 system）。"""
    repo = env["repo"]
    _seed_material(repo, "mat_a1", "tenant_a", "A资料")
    _seed_unit(repo, "unit_a_pub", "mat_a1", "tenant_a", status="已发布", chunk_id="chk_a_pub")
    with TestClient(env["app"]) as client:
        assert _login(client, "alice", "alice-pass-123").status_code == 200
        r = client.post("/api/units/unit_a_pub/unpublish")
        assert r.status_code == 200 and r.json()["code"] == 0
        unit = repo.get_unit("unit_a_pub")
        assert unit["publish_status"] == "已下架" and unit["updated_by"] == "alice"


# ======================================================================
# /api/qa/ask：未登录仍可用；已登录 acl 取 acl_json
# ======================================================================
def test_qa_ask_anonymous_and_logged_in_acl(env):
    """/api/qa/ask 未登录可用（acl=["public"]）；已登录时 Query.acl 取当前用户 acl_json，user_id 仍 anonymous。"""
    repo = env["repo"]
    repo.create_user("carol", "carol-pass-123", role="admin", tenant_id="tenant_c", acl=["public", "internal"])
    with TestClient(env["app"]) as client:
        # 匿名
        r1 = client.post("/api/qa/ask", json={"question": "匿名提问"})
        assert r1.status_code == 200
        q1 = env["ask"].calls[0]["query"]
        assert q1.acl == ["public"] and q1.user_id == "anonymous"
        # 已登录（带 Cookie）
        assert _login(client, "carol", "carol-pass-123").status_code == 200
        r2 = client.post("/api/qa/ask", json={"question": "登录后提问"})
        assert r2.status_code == 200
        q2 = env["ask"].calls[1]["query"]
        assert q2.acl == ["public", "internal"]
        assert q2.user_id == "anonymous" and isinstance(q2.session_id, str) and q2.session_id
        # 登出后恢复匿名 acl
        client.post("/api/auth/logout")
        r3 = client.post("/api/qa/ask", json={"question": "登出后提问"})
        assert r3.status_code == 200
        assert env["ask"].calls[2]["query"].acl == ["public"]


def test_expired_session_cookie_falls_back_to_public_acl(env):
    """登录态过期后访问 /api/qa/ask：不报错，acl 回退 ["public"]。"""
    with TestClient(env["app"]) as client:
        assert _login(client, "root", "root-pass-123").status_code == 200
        env["repo"]._execute("UPDATE user_session SET expires_at = '2000-01-01T00:00:00+08:00'")
        r = client.post("/api/qa/ask", json={"question": "过期会话提问"})
        assert r.status_code == 200
        assert env["ask"].calls[0]["query"].acl == ["public"]


# ======================================================================
# admin.html 登录界面静态检查
# ======================================================================
def test_admin_html_has_login_form_and_logout():
    """admin.html 含登录表单、页头用户名/角色/退出与 401 切回登录态逻辑；无用户管理页面。"""
    html = open("rag/static/admin.html", encoding="utf-8").read()
    for text in ("login-form", "login-username", "login-password", "btn-login", "btn-logout",
                 "auth-box", "auth-user", "auth-role", "/api/auth/login", "/api/auth/logout",
                 "/api/auth/me", "handleUnauthorized", "超级管理员", "管理员"):
        assert text in html, text
    # 不新增用户管理页面
    for bad in ("用户管理", "新增用户", "创建用户"):
        assert bad not in html, bad


__all__ = []
