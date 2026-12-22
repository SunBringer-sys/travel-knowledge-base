# -*- coding: utf-8 -*-
"""管理端认证基础单测（管理端登录 + 两级角色 + 租户隔离扩展）。

不连外部服务：直接对 `rag/infra/auth.py` 与 `rag/infra/biz_repo.py` 的账号/会话方法做单测。
覆盖：
  - 密码哈希：PBKDF2-HMAC-SHA256 + 随机盐；相同密码两次哈希不同（盐不同）；校验通过/错误密码失败；
  - 会话令牌：token 随机生成、数据库只存 sha256(token) 摘要（不存明文）；
  - 角色仅 super_admin / admin；非法角色创建报错；
  - AppUser / UserSession 表在已有数据库上可幂等补充创建（CREATE TABLE IF NOT EXISTS）；
  - create-user 子命令：创建 admin/super_admin、缺密码/非法角色/重复用户名返回非 0；
  - public_user 过滤掉 password_hash / salt。
"""
import hashlib
import os
import sqlite3
import sys
import tempfile

import pytest

import rag.main as main_mod
from rag.infra.auth import (
    ROLES,
    ROLE_ADMIN,
    ROLE_SUPER_ADMIN,
    USER_STATUS_ACTIVE,
    USER_STATUS_DISABLED,
    generate_session_token,
    hash_password,
    hash_session_token,
    is_super_admin,
    public_user,
    verify_password,
)
from rag.infra.biz_repo import BizRepo


def _repo(tmp_path):
    """构造临时 SQLite 仓储并建表。"""
    repo = BizRepo(str(tmp_path / "auth.db"))
    repo.init_schema()
    repo.seed_categories()
    return repo


# ======================================================================
# 密码哈希
# ======================================================================
def test_password_hash_pbkdf2_with_random_salt():
    """密码哈希：pbkdf2_hmac sha256 + 随机盐；同密码两次结果不同；校验正确密码通过、错误密码失败。"""
    h1, s1 = hash_password("P@ssw0rd-123")
    h2, s2 = hash_password("P@ssw0rd-123")
    assert s1 != s2 and h1 != h2          # 随机盐：两次哈希不同
    assert len(s1) >= 32 and s1 != "P@ssw0rd-123"
    assert "P@ssw0rd-123" not in h1 and "P@ssw0rd-123" not in s1
    # 校验
    assert verify_password("P@ssw0rd-123", h1, s1) is True
    assert verify_password("P@ssw0rd-123", h2, s2) is True
    assert verify_password("wrong-password", h1, s1) is False
    assert verify_password("", h1, s1) is False
    assert verify_password("P@ssw0rd-123", None, s1) is False
    assert verify_password("P@ssw0rd-123", h1, None) is False
    # 同一盐+密码结果确定，且与标准库 pbkdf2_hmac 口径一致（可复算验证）
    h3, _ = hash_password("P@ssw0rd-123", salt=s1)
    assert h3 == h1
    expected = hashlib.pbkdf2_hmac("sha256", b"P@ssw0rd-123", s1.encode("utf-8"), 200000).hex()
    assert h1 == expected


def test_session_token_random_and_stored_as_sha256_hash():
    """会话令牌：token_urlsafe 随机生成；数据库只存 sha256(token) 摘要，不存明文 token。"""
    t1, t2 = generate_session_token(), generate_session_token()
    assert t1 != t2 and len(t1) >= 32
    digest = hash_session_token(t1)
    assert digest == hashlib.sha256(t1.encode("utf-8")).hexdigest()
    assert digest != t1 and t1 not in digest


# ======================================================================
# 角色与用户信息
# ======================================================================
def test_roles_only_two_values_and_public_user_filters_secrets():
    """角色仅 super_admin / admin；public_user 输出不含 password_hash / salt。"""
    assert ROLES == ("super_admin", "admin")
    raw = {"id": "u1", "username": "alice", "password_hash": "hash", "salt": "salt",
           "role": ROLE_ADMIN, "tenant_id": "t1", "acl_json": ["public", "internal"],
           "status": USER_STATUS_ACTIVE}
    assert is_super_admin(raw) is False
    assert is_super_admin(dict(raw, role=ROLE_SUPER_ADMIN)) is True
    pub = public_user(raw)
    assert set(pub.keys()) == {"id", "username", "role", "tenant_id", "acl", "status"}
    assert "password_hash" not in pub and "salt" not in pub
    assert pub["acl"] == ["public", "internal"]


# ======================================================================
# 仓储：用户/会话表（兼容已有 data/app.db）
# ======================================================================
def test_schema_tables_created_idempotently_on_existing_db(tmp_path):
    """AppUser / UserSession 表以 CREATE TABLE IF NOT EXISTS 创建，已有库再次初始化幂等。"""
    db_path = str(tmp_path / "old.db")
    # 模拟已有的旧库：只建旧表（使用仓储自身建表后删除新表再验证补齐能力）
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS knowledge_category (category_id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL, description TEXT, sort_order INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS travel_material (material_id TEXT NOT NULL, version TEXT NOT NULL, title TEXT NOT NULL, category_code TEXT NOT NULL, description TEXT, source TEXT NOT NULL, file_name TEXT NOT NULL, file_format TEXT NOT NULL, file_size INTEGER, file_path TEXT, tenant TEXT NOT NULL DEFAULT 'default', acl TEXT NOT NULL DEFAULT '[\"public\"]', parse_status TEXT NOT NULL, parse_error TEXT, parse_progress INTEGER, parsed_at TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, is_deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (material_id, version))")
    conn.commit()
    conn.close()

    repo = BizRepo(db_path)
    repo.init_schema()
    repo.init_schema()   # 再次初始化幂等
    tables = {r["name"] for r in repo._query_all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "app_user" in tables and "user_session" in tables
    # 表字段齐全
    cols = {r["name"] for r in repo._query_all("PRAGMA table_info(app_user)")}
    assert {"id", "username", "password_hash", "salt", "role", "tenant_id", "acl_json", "status", "created_at"} <= cols
    scols = {r["name"] for r in repo._query_all("PRAGMA table_info(user_session)")}
    assert {"token_hash", "user_id", "created_at", "expires_at"} <= scols
    repo.close()


def test_create_user_persists_hash_and_session_roundtrip(tmp_path):
    """create_user 入库只存哈希+盐；会话写入只存摘要，可按摘要读取与删除。"""
    repo = _repo(tmp_path)
    try:
        user = repo.create_user("alice", "secret-123", role=ROLE_ADMIN, tenant_id="t1", acl=["public"])
        assert user["username"] == "alice" and user["role"] == ROLE_ADMIN and user["tenant_id"] == "t1"
        assert user["acl_json"] == ["public"] and user["status"] == USER_STATUS_ACTIVE
        assert user["password_hash"] and user["salt"] and "secret-123" not in user["password_hash"]
        assert verify_password("secret-123", user["password_hash"], user["salt"]) is True
        # 用户名唯一：重复创建报错
        with pytest.raises(Exception):
            repo.create_user("alice", "another")
        # 非法角色/空密码/空用户名
        with pytest.raises(ValueError):
            repo.create_user("bob", "pw", role="guest")
        with pytest.raises(ValueError):
            repo.create_user("bob", "")
        with pytest.raises(ValueError):
            repo.create_user("", "pw")
        # 会话：只存摘要
        token = generate_session_token()
        digest = hash_session_token(token)
        repo.create_session(digest, user["id"], "2026-12-22T10:00:00+08:00", "2026-12-29T10:00:00+08:00")
        sess = repo.get_session(digest)
        assert sess and sess["user_id"] == user["id"]
        assert repo.get_session(token) is None      # 明文 token 不能直接查到
        assert repo.delete_session(digest) == 1
        assert repo.get_session(digest) is None
        # 停用状态常量存在
        assert USER_STATUS_DISABLED == "disabled"
    finally:
        repo.close()


# ======================================================================
# create-user 子命令（rag.main）
# ======================================================================
def test_create_user_cli_creates_accounts_and_validates(tmp_path, capsys, monkeypatch):
    """rag.main create-user：创建 super_admin/admin 成功；缺密码/非法角色/重复用户名返回非 0；输出不含密码。"""
    db = str(tmp_path / "cli.db")
    # 通过环境变量把 sqlite.path 指向临时库（load_settings 读环境变量）
    monkeypatch.setenv("SQLITE_PATH", db)
    monkeypatch.setenv("LOGGING_PATH", str(tmp_path / "logs" / "app.log"))
    import rag.infra.config as config_mod

    config_mod.set_settings(None)
    try:
        rc = main_mod.main(["create-user", "--username", "root", "--password", "pw-super-1",
                            "--role", "super_admin", "--tenant", "default"])
        out = capsys.readouterr()
        assert rc == 0
        assert "root" in out.out and "super_admin" in out.out
        assert "pw-super-1" not in out.out and "pw-super-1" not in out.err

        rc2 = main_mod.main(["create-user", "--username", "ops1", "--password", "pw-ops-1",
                             "--role", "admin", "--tenant", "tenant_a", "--acl", "public,internal"])
        out2 = capsys.readouterr()
        assert rc2 == 0 and "ops1" in out2.out and "tenant_a" in out2.out
        assert "pw-ops-1" not in out2.out

        # 缺密码 → 非 0（不提供默认密码）
        rc3 = main_mod.main(["create-user", "--username", "nopw"])
        assert rc3 != 0 and "password" in capsys.readouterr().err.lower()

        # 非法角色 → 非 0
        rc4 = main_mod.main(["create-user", "--username", "bad", "--password", "pw", "--role", "guest"])
        assert rc4 != 0
        assert "admin" in capsys.readouterr().err

        # 重复用户名 → 非 0
        rc6 = main_mod.main(["create-user", "--username", "root", "--password", "pw"])
        assert rc6 != 0
        capsys.readouterr()

        # 库中确认账号存在且角色/租户正确
        repo = BizRepo(db)
        try:
            u = repo.get_user_by_username("root")
            assert u and u["role"] == "super_admin" and u["tenant_id"] == "default"
            assert verify_password("pw-super-1", u["password_hash"], u["salt"])
            u2 = repo.get_user_by_username("ops1")
            assert u2 and u2["role"] == "admin" and u2["tenant_id"] == "tenant_a"
            assert u2["acl_json"] == ["public", "internal"]
        finally:
            repo.close()
    finally:
        config_mod.set_settings(None)


__all__ = []
