# -*- coding: utf-8 -*-
"""知识单元管理路由（模块 2 · 管理端 04～05 页）。

职责（模块 2 SPEC §4.1～4.4 / §6.1）：
  - `GET /api/units`：知识单元列表（按来源资料、分类、发布状态、关键词筛选；分页）；
    每项附最近一条 `job_type=index` 任务轻提示（latest_index_job，非知识单元状态）；
  - `GET /api/units/{unit_id}`：知识单元详情（基本信息、知识内容、来源资料与原文定位、最近索引任务）；
  - `POST /api/units/{unit_id}/publish`：发布（仅 `待发布` 可发布）：校验状态与进行中索引任务（3002/3004），
    只调用模块 6 `submit_index_job(unit_id)` 投递 index 任务，**不修改知识单元任何字段**
    （保持 `待发布`、`chunk_id` 为空；Worker 写入 Milvus 成功后才置 `已发布`）；
  - `POST /api/units/{unit_id}/unpublish`：下架（仅 `已发布` 可下架）：先置 `已下架`（保留记录、
    保留 `chunk_id`/`published_at`），再调用模块 6 `submit_cleanup_job(unit_id)` 投递清理任务。

约定：
  - 统一响应 `{code, message, data}`（ok_response）；业务错误一律 `raise BizError(CODE_xxx, "中文提示")`，
    由 rag/api/app.py 全局异常处理器转换为统一错误 JSON；
  - **不直接写 ImportJob**：经模块 6 投递入口写任务；投递失败统一映射 5003
    （发布场景状态未变更保持 `待发布`；下架场景状态已置 `已下架`，提示“下架成功，清理任务提交失败，可稍后重试”）；
  - 状态枚举不新增：`publish_status` 仅 待发布 / 已发布 / 已下架；`job_type` 仅 parse / index；
  - 不提供知识单元新增、编辑、删除。
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query

from rag.api.app import ok_response
from rag.api.routes_auth import _unit_visible_to, require_admin, tenant_filter_for
from rag.infra.biz_repo import get_biz_repo
from rag.infra.errors import (
    CODE_INDEX_JOB_RUNNING,
    CODE_JOB_SUBMIT_FAILED,
    CODE_PARAM_INVALID,
    CODE_UNIT_CANNOT_PUBLISH,
    CODE_UNIT_CANNOT_UNPUBLISH,
    CODE_UNIT_NOT_FOUND,
    BizError,
)
from rag.orchestration.import_pipeline import submit_cleanup_job, submit_index_job

# 路由前缀与标签：/api/units
router = APIRouter(prefix="/api/units", tags=["units"])

# 五类固定分类编码（总纲 D4；不设子分类）
CATEGORY_CODES = ("transport", "attraction", "route", "food", "hotel")

# 知识单元发布状态枚举（仅这 3 个值）
PUBLISH_STATUSES = ("待发布", "已发布", "已下架")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 列表分页：默认每页 10 条，最大 100
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100

# 关键词长度上限（SPEC §4.1：去首尾空格后 ≤ 100 字符）
KEYWORD_MAX_LEN = 100


def _now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度），用于下架时的 updated_at。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


# ===========================================================================
# 校验辅助
# ===========================================================================
def _check_page(page: Any, page_size: Any) -> tuple:
    """校验分页参数：page ≥ 1；1 ≤ pageSize ≤ 100，否则 1001。"""
    try:
        page_int = int(page)
        size_int = int(page_size)
    except (TypeError, ValueError) as exc:
        raise BizError(CODE_PARAM_INVALID, "分页参数必须为正整数") from exc
    if page_int < 1:
        raise BizError(CODE_PARAM_INVALID, "页码必须为正整数")
    if size_int < 1 or size_int > MAX_PAGE_SIZE:
        raise BizError(CODE_PARAM_INVALID, "每页条数必须在 1~%d 之间" % MAX_PAGE_SIZE)
    return page_int, size_int


def _check_filters(category_code: Optional[str], publish_status: Optional[str], keyword: Optional[str]) -> dict:
    """校验列表筛选参数：分类（五类或空）、发布状态（三值或空）、关键词（去空格 ≤100 字）。"""
    category = str(category_code or "").strip()
    if category and category not in CATEGORY_CODES:
        raise BizError(CODE_PARAM_INVALID, "分类参数不正确")
    status = str(publish_status or "").strip()
    if status and status not in PUBLISH_STATUSES:
        raise BizError(CODE_PARAM_INVALID, "发布状态参数不正确")
    kw = str(keyword or "").strip()
    if len(kw) > KEYWORD_MAX_LEN:
        raise BizError(CODE_PARAM_INVALID, "关键词不能超过 %d 字" % KEYWORD_MAX_LEN)
    return {"category_code": category, "publish_status": status, "keyword": kw}


# ===========================================================================
# 内部辅助
# ===========================================================================
def _category_name_map(repo: Any) -> dict:
    """读取分类编码 → 分类名称映射（读取失败退回空映射，不阻断展示）。"""
    try:
        rows = repo.list_categories() or []
    except Exception:
        return {}
    return {str(r.get("code") or ""): str(r.get("name") or "") for r in rows}


def _material_title(repo: Any, material_id: str, version: Optional[str]) -> str:
    """取来源资料名称：优先按来源版本读取；取不到再退回资料最新版本；再取不到返回空串。"""
    if not material_id:
        return ""
    try:
        material = repo.get_material(str(material_id), version) if version else None
        if material is None:
            material = repo.get_material(str(material_id))
    except Exception:
        material = None
    if material is None:
        return ""
    return str(material.get("title") or "")


def _job_light(job: Optional[dict]) -> Optional[dict]:
    """列表行内轻提示用的最近 index 任务摘要（无任务返回 None）。"""
    if job is None:
        return None
    return {
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type") or "index",
        "status": job.get("status"),
        "error": job.get("error"),
    }


def _job_full(job: Optional[dict]) -> Optional[dict]:
    """详情页用的最近 index 任务完整字段（无任务返回 None）。"""
    if job is None:
        return None
    return {
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type") or "index",
        "unit_id": job.get("unit_id"),
        "material_id": job.get("material_id"),
        "material_version": job.get("material_version"),
        "status": job.get("status"),
        "error": job.get("error"),
        "elapsed_ms": job.get("elapsed_ms"),
        "created_at": job.get("created_at"),
        "finished_at": job.get("finished_at"),
    }


def _list_item(unit: dict, repo: Any, category_names: dict) -> dict:
    """构造知识单元列表项（SPEC §4.1 字段）。"""
    material_id = str(unit.get("source_material_id") or "")
    version = str(unit.get("source_material_version") or "")
    latest_job = None
    try:
        latest_job = repo.latest_index_job(str(unit.get("unit_id") or ""))
    except Exception:
        latest_job = None
    return {
        "unit_id": unit.get("unit_id"),
        "title": unit.get("title"),
        "source_material_id": material_id,
        "source_material_title": _material_title(repo, material_id, version),
        "category_code": unit.get("category_code"),
        "category_name": category_names.get(str(unit.get("category_code") or ""), ""),
        "source_material_version": version,
        "publish_status": unit.get("publish_status"),
        "chunk_id": unit.get("chunk_id"),
        "updated_at": unit.get("updated_at"),
        "latest_index_job": _job_light(latest_job),
    }


def _section_title_path(repo: Any, section_id: Optional[str]) -> list:
    """取来源 Section 的标题路径（取不到时返回空列表，由调用方回退 source_locator.title_path）。"""
    if not section_id:
        return []
    try:
        section = repo.get_section(str(section_id))
    except Exception:
        section = None
    if not section:
        return []
    path = section.get("title_path")
    return list(path) if isinstance(path, list) else []


def _submit_index_or_5003(unit_id: str) -> dict:
    """投递发布索引任务；任何投递异常统一映射为 5003（任务提交失败，重试）。"""
    try:
        return submit_index_job(unit_id)
    except BizError as exc:
        raise BizError(CODE_JOB_SUBMIT_FAILED, "任务提交失败，请重试") from exc
    except Exception as exc:
        raise BizError(CODE_JOB_SUBMIT_FAILED, "任务提交失败，请重试") from exc


# ===========================================================================
# 4.1 知识单元列表：GET /api/units
# ===========================================================================
@router.get("")
@router.get("/")
def list_units(
    source_material_id: Optional[str] = Query(None),
    category_code: Optional[str] = Query(None),
    publish_status: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    page: int = Query(1),
    pageSize: int = Query(DEFAULT_PAGE_SIZE),
    user: dict = Depends(require_admin),
):
    """知识单元列表：按来源资料/分类/发布状态/关键词筛选，按 updated_at 倒序分页返回。

    数据范围：admin 只返回自己 tenant_id 来源资料的单元（total 与分页同口径）；
    super_admin 看全部租户。
    """
    page_int, size_int = _check_page(page, pageSize)
    checked = _check_filters(category_code, publish_status, keyword)
    filters = {
        "source_material_id": str(source_material_id or "").strip(),
        "category_code": checked["category_code"],
        "publish_status": checked["publish_status"],
        "keyword": checked["keyword"],
        # 租户过滤：super_admin 为 None（不过滤）；admin 为自己的 tenant_id
        "tenant": tenant_filter_for(user),
    }
    repo = get_biz_repo()
    items, total = repo.list_units(filters, page=page_int, page_size=size_int)
    category_names = _category_name_map(repo)
    return ok_response({
        "page": page_int,
        "pageSize": size_int,
        "total": int(total or 0),
        "items": [_list_item(dict(u), repo, category_names) for u in items],
    })


# ===========================================================================
# 4.2 知识单元详情：GET /api/units/{unit_id}
# ===========================================================================
@router.get("/{unit_id}")
def get_unit_detail(unit_id: str, user: dict = Depends(require_admin)):
    """知识单元详情：基本信息 + 知识内容 + 来源资料与原文定位 + 最近索引任务。

    数据范围：admin 访问非本租户知识单元返回 404（3001，不暴露对象存在性）；super_admin 放行。
    """
    repo = get_biz_repo()
    unit = repo.get_unit(unit_id)
    if unit is None:
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    # 租户校验：admin 只能查看本租户来源资料的知识单元；越权按“知识单元不存在”404 处理
    if not _unit_visible_to(user, repo, unit):
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    category_names = _category_name_map(repo)
    material_id = str(unit.get("source_material_id") or "")
    version = str(unit.get("source_material_version") or "")
    section_id = unit.get("source_section_id")
    locator = unit.get("source_locator") if isinstance(unit.get("source_locator"), dict) else {}
    section_path = _section_title_path(repo, section_id)
    # section_title_path 优先取来源 Section 的 title_path；取不到回退 source_locator.title_path
    if not section_path:
        section_path = list(locator.get("title_path") or [])
    latest_job = None
    try:
        latest_job = repo.latest_index_job(unit_id)
    except Exception:
        latest_job = None
    return ok_response({
        "unit": {
            "unit_id": unit.get("unit_id"),
            "title": unit.get("title"),
            "content": unit.get("content") or "",
            "category_code": unit.get("category_code"),
            "category_name": category_names.get(str(unit.get("category_code") or ""), ""),
            "publish_status": unit.get("publish_status"),
            "chunk_id": unit.get("chunk_id"),
            "breadcrumb": unit.get("breadcrumb") or "",
            "metadata": unit.get("metadata") if isinstance(unit.get("metadata"), dict) else {},
            "source_material_id": material_id,
            "source_material_title": _material_title(repo, material_id, version),
            "source_material_version": version,
            "source_section_id": section_id,
            "source_locator": locator,
            "section_title_path": section_path,
            "published_at": unit.get("published_at"),
            "created_at": unit.get("created_at"),
            "updated_at": unit.get("updated_at"),
        },
        "latest_index_job": _job_full(latest_job),
    })


# ===========================================================================
# 4.3 发布知识单元：POST /api/units/{unit_id}/publish
# ===========================================================================
@router.post("/{unit_id}/publish")
def publish_unit(unit_id: str, user: dict = Depends(require_admin)):
    """发布知识单元：只投递 index 任务，不修改知识单元任何字段（保持 待发布、chunk_id 为空）。

    数据范围：admin 发布非本租户知识单元返回 404（3001，不暴露对象存在性）；super_admin 放行。
    """
    repo = get_biz_repo()
    unit = repo.get_unit(unit_id)
    if unit is None:
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    # 租户校验：admin 只能发布本租户来源资料的知识单元；越权按“知识单元不存在”404 处理
    if not _unit_visible_to(user, repo, unit):
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    # 1) 状态校验：仅 待发布 允许发布（已发布/已下架 → 3002；已下架默认不允许重新发布 T5）
    if str(unit.get("publish_status") or "") != "待发布":
        raise BizError(CODE_UNIT_CANNOT_PUBLISH, "当前状态不可发布，请刷新后重试")
    # 2) 防重：存在 待执行/执行中 的 index 任务 → 3004（不重复投递）
    if repo.has_active_index_job(unit_id):
        raise BizError(CODE_INDEX_JOB_RUNNING, "索引任务进行中，请稍候")
    # 3) 投递 index 任务（模块 6 投递入口；失败 → 5003，知识单元状态仍未变更）
    job = _submit_index_or_5003(unit_id)
    # 4) 响应中 publish_status 仍为 待发布、chunk_id 为 null（不虚报已发布）
    return ok_response({
        "unit_id": unit_id,
        "publish_status": "待发布",
        "chunk_id": None,
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type") or "index",
        "job_status": job.get("status") or "待执行",
    })


# ===========================================================================
# 4.4 下架知识单元：POST /api/units/{unit_id}/unpublish
# ===========================================================================
@router.post("/{unit_id}/unpublish")
def unpublish_unit(unit_id: str, user: dict = Depends(require_admin)):
    """下架知识单元：置 已下架（保留记录与 chunk_id/published_at）→ 投递 index 清理任务。

    数据范围：admin 下架非本租户知识单元返回 404（3001，不暴露对象存在性）；super_admin 放行。
    """
    repo = get_biz_repo()
    unit = repo.get_unit(unit_id)
    if unit is None:
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    # 租户校验：admin 只能下架本租户来源资料的知识单元；越权按“知识单元不存在”404 处理
    if not _unit_visible_to(user, repo, unit):
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    # 1) 状态校验：仅 已发布 允许下架（待发布/已下架 → 3003）
    if str(unit.get("publish_status") or "") != "已发布":
        raise BizError(CODE_UNIT_CANNOT_UNPUBLISH, "当前状态不可下架，请刷新后重试")
    # 2) 置已下架：保留 chunk_id / published_at 用于追溯；不物理删除记录；updated_by=当前用户名
    updated = repo.update_unit(unit_id, {
        "publish_status": "已下架",
        "updated_by": str(user.get("username") or "system"),
        "updated_at": _now_iso(),
    })
    chunk_id = (updated or unit).get("chunk_id")
    # 3) 投递清理任务（模块 6 submit_cleanup_job → job_type=index）
    #    投递失败时状态已置已下架不回滚，按约定给 5003 与可读提示
    try:
        job = submit_cleanup_job(unit_id)
    except BizError as exc:
        raise BizError(CODE_JOB_SUBMIT_FAILED, "下架成功，清理任务提交失败，可稍后重试") from exc
    except Exception as exc:
        raise BizError(CODE_JOB_SUBMIT_FAILED, "下架成功，清理任务提交失败，可稍后重试") from exc
    return ok_response({
        "unit_id": unit_id,
        "publish_status": "已下架",
        "chunk_id": chunk_id,
        "cleanup_job_id": job.get("job_id"),
        "cleanup_job_type": job.get("job_type") or "index",
        "cleanup_job_status": job.get("status") or "待执行",
    })


__all__ = ["router", "CATEGORY_CODES", "PUBLISH_STATUSES"]
