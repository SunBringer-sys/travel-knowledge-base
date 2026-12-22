# -*- coding: utf-8 -*-
"""管理端登录路由（管理端登录 + 两级角色 + 租户隔离扩展）。

职责：
  - `POST /api/auth/login`：校验用户名/密码（PBKDF2 哈希比较）与账号状态，成功后生成
    `secrets.token_urlsafe(32)` 会话令牌；数据库只保存 `sha256(token)` 摘要；通过
    HttpOnly、SameSite=Lax 的 Cookie（默认名 `tk_session`，默认 7 天过期）下发给浏览器；
  - `POST /api/auth/logout`：删除当前会话记录（按 token 摘要）并清除 Cookie；
  - `GET /api/auth/me`：返回当前登录用户（未登录/会话失效返回 401）；
  - `get_current_user` / `require_admin`：FastAPI 依赖，从 Cookie 取 token，校验哈希、过期时间
    与账号 status；失败抛 `BizError(401, "未登录或登录已过期", 401)`，经全局异常处理器输出统一
    错误响应 `{code: 401, message, data: null}` + HTTP 401；
  - 租户数据范围辅助：`tenant_filter_for(user)`（super_admin 返回 None 表示看全部租户，
    admin 返回自己的 tenant_id）；`is_super_admin(user)`。

说明：
  - 账号与角色仅两种：`super_admin`（看全部租户、可创建用户）/ `admin`（只看自己 `tenant_id`
    的资料和知识单元）；不做自助注册、不做完整 RBAC 菜单权限、不做发布审核流；
  - 用户端问答 `/api/qa/ask` 仍匿名可用，本模块的 `resolve_user_from_request` 供其可选读取
    当前登录用户的 `acl`（未登录时回退 `["public"]`）；
  - 错误码：未登录/登录失效使用 401（与 HTTP 状态同值，不写入模块 8 封闭错误码表）；
    参数校验沿用 1001（CODE_PARAM_INVALID）。
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Request

from rag.api.app import error_response
from rag.infra import biz_repo as biz_repo_mod
from rag.infra.auth import (
    ROLES,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    USER_STATUS_ACTIVE,
    generate_session_token,
    hash_session_token,
    is_super_admin,
    public_user,
    verify_password,
)
from rag.infra.config import get_settings
from rag.infra.errors import (
    CODE_AUTH_REQUIRED,
    CODE_PARAM_INVALID,
    BizError,
)
from rag.infra.logging import get_logger

# 路由前缀与标签：/api/auth
router = APIRouter(prefix="/api/auth", tags=["auth"])

# 日志器（模块列记为 auth）
logger = get_logger("routes_auth")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 未登录/登录失效的默认提示文案
AUTH_REQUIRED_MESSAGE = "未登录或登录已过期，请先登录"


def _now_iso() -> str:
    """当前时间（ISO 8601 +08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


def _expires_iso(ttl_seconds: int) -> str:
    """当前时间 + ttl 秒（ISO 8601 +08:00，秒级精度）。"""
    return (datetime.now(_CST) + timedelta(seconds=int(ttl_seconds))).isoformat(timespec="seconds")


def _is_expired(expires_at: Optional[str]) -> bool:
    """判断会话过期时间是否已过（解析失败按已过期处理，保证安全默认）。"""
    if not expires_at:
        return True
    try:
        text = str(expires_at).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CST)
        return dt <= datetime.now(_CST)
    except Exception:
        return True


def _cookie_name() -> str:
    """会话 Cookie 名称（默认 tk_session，可由 auth.cookie_name 配置）。"""
    try:
        return str(get_settings().get("auth.cookie_name") or SESSION_COOKIE_NAME)
    except Exception:
        return SESSION_COOKIE_NAME


def _session_ttl() -> int:
    """会话有效期（秒，默认 7 天，可由 auth.session_ttl_seconds 配置）。"""
    try:
        ttl = get_settings().get_int("auth.session_ttl_seconds", SESSION_TTL_SECONDS)
        return int(ttl) if ttl and int(ttl) > 0 else SESSION_TTL_SECONDS
    except Exception:
        return SESSION_TTL_SECONDS


def _cookie_secure() -> bool:
    """Cookie 是否要求 HTTPS（默认 False；本地 HTTP 部署）。"""
    try:
        return bool(get_settings().get_bool("auth.cookie_secure", False))
    except Exception:
        return False


def _set_session_cookie(response: Any, token: str) -> None:
    """在响应上设置会话 Cookie：HttpOnly、SameSite=Lax、path=/、7 天过期。"""
    response.set_cookie(
        key=_cookie_name(),
        value=token,
        max_age=_session_ttl(),
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
        path="/",
    )


def _clear_session_cookie(response: Any) -> None:
    """清除会话 Cookie（登出）。"""
    response.delete_cookie(key=_cookie_name(), path="/")


# ===========================================================================
# 当前用户解析（依赖与可选读取共用）
# ===========================================================================
def resolve_user_from_request(request: Request) -> Optional[dict]:
    """从请求 Cookie 解析当前登录用户；未登录/无效/过期/停用返回 None（不抛异常）。

    校验链：Cookie 取 token → sha256(token) → 查 user_session → 会话未过期 →
    查 app_user → status=active → 角色合法。任何一步失败返回 None。
    """
    try:
        token = request.cookies.get(_cookie_name())
    except Exception:
        token = None
    if not token:
        return None
    try:
        repo = biz_repo_mod.get_biz_repo()
        session = repo.get_session(hash_session_token(token))
        if not session:
            return None
        if _is_expired(session.get("expires_at")):
            # 过期会话：删除并视为未登录
            try:
                repo.delete_session(session.get("token_hash"))
            except Exception:
                pass
            return None
        user = repo.get_user_by_id(session.get("user_id"))
        if not user:
            return None
        if str(user.get("status") or "") != USER_STATUS_ACTIVE:
            return None
        if str(user.get("role") or "") not in ROLES:
            return None
        return user
    except Exception as exc:
        logger.warning("解析登录态失败（按未登录处理）：%s" % type(exc).__name__)
        return None


def get_current_user(request: Request) -> dict:
    """FastAPI 依赖：获取当前登录用户；未登录/登录失效抛 BizError(401, ..., 401)。"""
    user = resolve_user_from_request(request)
    if not user:
        raise BizError(CODE_AUTH_REQUIRED, AUTH_REQUIRED_MESSAGE, 401)
    return user


def require_admin(request: Request) -> dict:
    """FastAPI 依赖：管理端接口要求已登录的管理员（admin 或 super_admin）。

    未登录/失效 → 401；角色不在 {admin, super_admin} → 401。返回当前用户记录（含敏感字段，
    路由内只使用 username / role / tenant_id / acl，不直接返回给前端）。
    """
    user = get_current_user(request)
    if str(user.get("role") or "") not in ROLES:
        raise BizError(CODE_AUTH_REQUIRED, AUTH_REQUIRED_MESSAGE, 401)
    return user


def tenant_filter_for(user: Optional[dict]) -> Optional[str]:
    """返回列表查询使用的 tenant 过滤值：super_admin 返回 None（不过滤，看全部租户）；
    admin 返回自己的 tenant_id（只看本租户）。未登录返回 "__none__"（不会匹配任何租户）。"""
    if not user:
        return "__none__"
    if is_super_admin(user):
        return None
    return str(user.get("tenant_id") or "default")


def _unit_visible_to(user: dict, repo: Any, unit: Optional[dict]) -> bool:
    """判断知识单元是否在当前用户可见范围内（super_admin 全部可见；admin 仅本租户来源资料）。

    租户归属经 `unit.source_material_id + source_material_version` 回查 TravelMaterial.tenant；
    回查不到来源资料的孤儿单元：admin 视为不可见（返回 False，避免越权），super_admin 可见。
    """
    if unit is None:
        return False
    if is_super_admin(user):
        return True
    tenant = str(user.get("tenant_id") or "default")
    material_id = str(unit.get("source_material_id") or "")
    version = unit.get("source_material_version")
    if not material_id:
        return False
    try:
        material = repo.get_material(material_id, version) if version else repo.get_material(material_id)
    except Exception:
        material = None
    if not material:
        return False
    return str(material.get("tenant") or "default") == tenant


# ===========================================================================
# 接口：POST /api/auth/login
# ===========================================================================
@router.post("/login")
async def login(request: Request):
    """管理端登录：校验用户名/密码 → 生成会话并写入 HttpOnly Cookie。

    请求体（JSON）：{"username": "...", "password": "..."}
    返回：
        - 参数缺失/为空：HTTP 400，code=1001；
        - 用户名或密码错误/账号停用：HTTP 401，code=401；
        - 成功：HTTP 200，{code: 0, message: "ok", data: {user: {...}}}，并 Set-Cookie tk_session。
    """
    try:
        payload = await request.json()
    except Exception:
        return error_response(CODE_PARAM_INVALID, "请求体不是合法的 JSON", 400)
    if not isinstance(payload, dict):
        return error_response(CODE_PARAM_INVALID, "请求体必须为 JSON 对象", 400)
    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(username, str) or not isinstance(password, str) \
            or not username.strip() or not password:
        return error_response(CODE_PARAM_INVALID, "请输入用户名和密码", 400)
    username = username.strip()

    repo = biz_repo_mod.get_biz_repo()
    user = repo.get_user_by_username(username)
    # 统一错误文案，不区分“用户不存在/密码错误”，避免用户名枚举
    if not user or not verify_password(password, user.get("password_hash"), user.get("salt")):
        logger.info("管理端登录失败：username=%s（用户名或密码错误）" % username)
        return error_response(CODE_AUTH_REQUIRED, "用户名或密码错误", 401)
    if str(user.get("status") or "") != USER_STATUS_ACTIVE:
        logger.info("管理端登录失败：username=%s（账号已停用）" % username)
        return error_response(CODE_AUTH_REQUIRED, "账号已停用，请联系管理员", 401)
    if str(user.get("role") or "") not in ROLES:
        return error_response(CODE_AUTH_REQUIRED, "账号角色无效，请联系管理员", 401)

    # 生成会话：服务端随机 token 下发给 Cookie；数据库只存 sha256(token)
    token = generate_session_token()
    now = _now_iso()
    repo.create_session(hash_session_token(token), str(user.get("id")), now, _expires_iso(_session_ttl()))
    # 惰性清理过期会话（失败不影响登录）
    try:
        repo.delete_expired_sessions(now)
    except Exception:
        pass
    logger.info("管理端登录成功：username=%s role=%s tenant=%s" % (
        username, user.get("role"), user.get("tenant_id")))
    from rag.api.app import ok_response

    response = ok_response({"user": public_user(user)})
    _set_session_cookie(response, token)
    return response


# ===========================================================================
# 接口：POST /api/auth/logout
# ===========================================================================
@router.post("/logout")
async def logout(request: Request):
    """管理端登出：删除当前会话记录并清除 Cookie（未登录时也返回成功，幂等）。"""
    token = request.cookies.get(_cookie_name())
    if token:
        try:
            biz_repo_mod.get_biz_repo().delete_session(hash_session_token(token))
        except Exception as exc:
            logger.warning("登出删除会话失败（忽略）：%s" % type(exc).__name__)
    from rag.api.app import ok_response

    response = ok_response({"logged_out": True})
    _clear_session_cookie(response)
    return response


# ===========================================================================
# 接口：GET /api/auth/me
# ===========================================================================
@router.get("/me")
def me(request: Request):
    """当前登录用户信息；未登录或会话已过期返回 HTTP 401（统一错误响应 code=401）。"""
    user = resolve_user_from_request(request)
    if not user:
        return error_response(CODE_AUTH_REQUIRED, AUTH_REQUIRED_MESSAGE, 401)
    from rag.api.app import ok_response

    return ok_response({"user": public_user(user)})


__all__ = [
    "router",
    "login",
    "logout",
    "me",
    "get_current_user",
    "require_admin",
    "resolve_user_from_request",
    "tenant_filter_for",
    "AUTH_REQUIRED_MESSAGE",
]
