# -*- coding: utf-8 -*-
"""元信息接口单测（模块 3 · tests/test_routes_meta.py）。

不连真实外部服务：临时 SQLite 仓储经 set_biz_repo 注入 + create_app + TestClient。
覆盖：
  - GET /api/meta/categories：code=0、total=5、items 5 条字段齐全（category_id/code/name/
    description/sort_order）、按 sort_order 升序、code 仅五类之一、name 对应交通/景点/线路/美食/酒店；
  - 业务库读取失败（list_categories 抛 BizError(5002)）→ 返回 code=5002 与可读中文 message；
  - 接口纯读：不写任何数据；无查询参数校验错误。
"""
import pytest
from fastapi.testclient import TestClient

from rag.api.app import create_app
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings
from rag.infra.errors import BizError

# 五类固定编码与名称（SPEC §7.2）
EXPECTED_CODES = ["transport", "attraction", "route", "food", "hotel"]
EXPECTED_NAMES = ["交通", "景点", "线路", "美食", "酒店"]


def _settings(tmp_path):
    """测试用配置：SQLite 指向临时文件，日志写入临时目录。"""
    return Settings({
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    })


@pytest.fixture()
def temp_repo(tmp_path):
    """临时 SQLite 仓储（已建表 + 五类分类预置），经 set_biz_repo 注入。"""
    repo = BizRepo(str(tmp_path / "app.db"))
    repo.init_schema()
    repo.seed_categories()
    set_biz_repo(repo)
    yield repo
    set_biz_repo(None)
    reset_biz_repo_for_tests()
    try:
        repo.close()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clean_after_each():
    """每个用例前后恢复业务库单例，避免串扰。"""
    reset_biz_repo_for_tests()
    yield
    reset_biz_repo_for_tests()


def _make_app(tmp_path, repo=None):
    """创建测试应用（静态目录指向不存在的临时目录；repo 可选，传递为 lifespan 使用的仓储）。"""
    return create_app(
        settings=_settings(tmp_path),
        static_dir=str(tmp_path / "static_missing"),
        repo=repo,
    )


def test_get_categories_returns_five_sorted_items(tmp_path, temp_repo):
    """GET /api/meta/categories：code=0、total=5、五字段齐全、按 sort_order 升序、code 仅五类。"""
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/api/meta/categories")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0 and body["message"] == "ok"
    data = body["data"]
    assert data["total"] == 5
    items = data["items"]
    assert len(items) == 5
    # 字段齐全（五字段）
    for item in items:
        assert set(item.keys()) == {"category_id", "code", "name", "description", "sort_order"}
    # 按 sort_order 升序
    orders = [item["sort_order"] for item in items]
    assert orders == [1, 2, 3, 4, 5]
    # code 仅五类之一、名称对应
    assert [item["code"] for item in items] == EXPECTED_CODES
    assert [item["name"] for item in items] == EXPECTED_NAMES
    assert all(item["description"] for item in items)
    assert all(item["category_id"] for item in items)


def test_get_categories_is_read_only_and_ignores_query_params(tmp_path, temp_repo):
    """接口纯读：不修改数据；传入查询参数被忽略（不产生参数校验错误）。"""
    before = temp_repo.list_categories()
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/api/meta/categories?unexpected=1&page=2")
        assert resp.status_code == 200 and resp.json()["code"] == 0
    after = temp_repo.list_categories()
    assert before == after
    assert len(after) == 5


def test_get_categories_db_failure_returns_5002(tmp_path):
    """业务库读取失败（BizError 5002）→ 统一错误响应 code=5002 + 可读中文 message。"""
    class BrokenRepo:
        """假仓储：list_categories 抛 BizError(5002)，init_schema/seed_categories 为空操作。"""

        def init_schema(self):
            return None

        def seed_categories(self):
            return 0

        def list_categories(self):
            raise BizError(5002, "业务库读写失败，请重试")

    # 经 create_app(repo=假对象) 注入：lifespan 使用它（init_schema/seed_categories 为空操作）
    broken = BrokenRepo()
    set_biz_repo(broken)
    app = _make_app(tmp_path, repo=broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/meta/categories")
    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == 5002 and body["data"] is None
    assert "业务库" in body["message"]
