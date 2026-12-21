# -*- coding: utf-8 -*-
"""元信息路由（模块 3 · 首页与问答入口）。

职责（模块 3 SPEC §4.1 / §6.1）：
  - 提供 `GET /api/meta/categories`：读取 `KnowledgeCategory` 五类分类（按 sort_order 升序），
    以统一响应 `{code: 0, message: "ok", data: {"items": [...], "total": 5}}` 返回；
  - 每项字段：category_id、code、name、description、sort_order（五字段）；
  - 本接口同时供管理端 01/02/04 分类下拉使用（只读引用）；
  - 不接参数、不写数据、不 catch 业务库异常：业务库读取失败时由 biz_repo 抛 BizError(5002)，
    经 rag/api/app.py 的全局异常处理器转为统一错误响应（code=5002 + 对应 HTTP 状态）。

路由挂载：由 rag/api/app.py 的 ROUTER_MODULES（`("rag.api.routes_meta", "router")`）自动挂载。
"""
from fastapi import APIRouter

from rag.infra.biz_repo import get_biz_repo

# 路由前缀：/api/meta；本模块只有 GET /categories 一个接口
router = APIRouter(prefix="/api/meta", tags=["meta"])

# 接口返回的字段白名单（category_id/code/name/description/sort_order 五字段）
_CATEGORY_FIELDS = ("category_id", "code", "name", "description", "sort_order")


def _to_category_item(row: dict) -> dict:
    """把仓储返回的分类行裁剪为五字段（保持字段顺序与 SPEC §4.1 示例一致）。"""
    return {
        "category_id": row.get("category_id"),
        "code": row.get("code"),
        "name": row.get("name"),
        "description": row.get("description"),
        "sort_order": row.get("sort_order"),
    }


@router.get("/categories")
def get_categories():
    """获取五类知识分类列表（只读；按 sort_order 升序）。

    返回：
        统一响应 JSONResponse：{code: 0, message: "ok", data: {"items": [5 条], "total": 5}}；
        业务库读取失败时由全局异常处理器返回 code=5002（本路由不捕获）。
    """
    # 延迟 import 响应助手，避免与本模块加载顺序耦合（app.py 组装时 include_router）
    from rag.api.app import ok_response

    # 仓储查询已按 sort_order ASC, code ASC 排序；此处不再排序，直接裁剪字段
    rows = get_biz_repo().list_categories()
    items = [_to_category_item(dict(row)) for row in (rows or [])]
    return ok_response({"items": items, "total": len(items)})


__all__ = ["router", "get_categories"]
