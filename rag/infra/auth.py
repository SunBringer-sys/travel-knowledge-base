# -*- coding: utf-8 -*-
"""管理端认证工具（管理端登录与权限扩展；infra 层，只使用 Python 标准库）。

职责：
  - 密码哈希：`hashlib.pbkdf2_hmac('sha256')` + 随机盐（`secrets.token_hex(16)`），
    校验使用 `hmac.compare_digest` 定长比较（防时序攻击）；不引入第三方依赖；
  - 会话令牌：`secrets.token_urlsafe(32)` 生成随机 token；数据库只保存 `sha256(token)` 摘要，
    不保存明文 token；
  - 角色常量：`super_admin`（超级管理员：看全部租户、可创建用户）/ `admin`
    （管理员：只看自己 `tenant_id` 的资料和知识单元）；仅这两种角色；
  - 默认会话 Cookie 名 `tk_session`、过期 7 天（可由配置 `auth.cookie_name` /
    `auth.session_ttl_seconds` 覆盖）；
  - `public_user` 输出去掉 `password_hash` / `salt` 的安全用户信息。

说明：账号表 `app_user` 与 会话表 `user_session` 在 `rag/infra/biz_repo.py` 建表与读写；
本文件只做纯计算，不访问数据库。
"""
import hashlib
import hmac
import secrets
from typing import Any, Optional, Tuple

# PBKDF2-HMAC-SHA256 迭代次数（创建账号与校验密码必须一致；不写入库，随代码版本固定）
PBKDF2_ITERATIONS = 200_000
# 密码摘要算法
PASSWORD_ALGO = "sha256"

# 管理端角色（仅两种）
ROLE_SUPER_ADMIN = "super_admin"
ROLE_ADMIN = "admin"
ROLES = (ROLE_SUPER_ADMIN, ROLE_ADMIN)

# 账号状态（active=可用；disabled=停用，不能登录/已登录态失效）
USER_STATUS_ACTIVE = "active"
USER_STATUS_DISABLED = "disabled"

# 会话 Cookie 默认名与有效期（7 天）
SESSION_COOKIE_NAME = "tk_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600


def hash_password(password: str, salt: Optional[str] = None) -> Tuple[str, str]:
    """把明文密码转为 (password_hash, salt)。

    使用标准库 hashlib.pbkdf2_hmac('sha256') + 随机盐；salt 为 16 字节随机数的十六进制串
    （32 个字符）。返回的 password_hash 为十六进制摘要字符串。
    """
    raw = str(password or "")
    salt_text = str(salt) if salt else secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        PASSWORD_ALGO, raw.encode("utf-8"), salt_text.encode("utf-8"), PBKDF2_ITERATIONS
    )
    return digest.hex(), salt_text


def verify_password(password: str, password_hash: Optional[str], salt: Optional[str]) -> bool:
    """校验明文密码与存储的哈希是否一致（使用 hmac.compare_digest 定长比较）。"""
    if not password_hash or not salt:
        return False
    calc, _ = hash_password(password, salt=str(salt))
    return hmac.compare_digest(calc, str(password_hash))


def generate_session_token() -> str:
    """生成随机会话令牌（secrets.token_urlsafe(32)），仅下发给客户端 Cookie。"""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """会话令牌取 sha256 十六进制摘要（数据库只存摘要，不存明文 token）。"""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def is_super_admin(user: Optional[dict]) -> bool:
    """判断用户是否超级管理员（看全部租户、可创建用户）。"""
    return bool(user) and str((user or {}).get("role") or "") == ROLE_SUPER_ADMIN


def public_user(user: Optional[dict]) -> Optional[dict]:
    """返回可对外暴露的用户信息（去掉 password_hash / salt 等敏感字段）。

    字段：id、username、role、tenant_id、acl（列表）、status。
    """
    if not user:
        return None
    acl = user.get("acl")
    if not isinstance(acl, list) or not acl:
        # 数据库字段名为 acl_json（biz_repo 读时反序列化为列表）
        acl = user.get("acl_json")
    if not isinstance(acl, list) or not acl:
        acl = ["public"]
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "role": user.get("role"),
        "tenant_id": user.get("tenant_id"),
        "acl": [str(x) for x in acl],
        "status": user.get("status"),
    }


__all__ = [
    "PBKDF2_ITERATIONS",
    "PASSWORD_ALGO",
    "ROLE_SUPER_ADMIN",
    "ROLE_ADMIN",
    "ROLES",
    "USER_STATUS_ACTIVE",
    "USER_STATUS_DISABLED",
    "SESSION_COOKIE_NAME",
    "SESSION_TTL_SECONDS",
    "hash_password",
    "verify_password",
    "generate_session_token",
    "hash_session_token",
    "is_super_admin",
    "public_user",
]
