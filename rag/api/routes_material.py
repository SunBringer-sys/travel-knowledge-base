# -*- coding: utf-8 -*-
"""资料管理路由（模块 1 · 管理端 01～03 页）。

职责（模块 1 SPEC §4.1～4.4 / §6.1）：
  - `POST /api/materials/upload`：上传旅游资料（multipart：category_code、title、description、file）；
    校验分类/名称/说明/文件（格式、大小、UTF-8 编码）→ 原文件写入 MinIO（对象键
    `materials/{category_code}/{material_id}/{version}/{filename}`）→ 写入 TravelMaterial
    （`parse_status=待解析`、`version=v1`）→ 模块 6 `submit_parse_job(material_id, version)` 投递 parse 任务；
  - `GET /api/materials`：资料列表（name/category_code/parse_status/updated_from/updated_to + 分页）；
  - `GET /api/materials/{material_id}`：资料详情（基本信息 + 最近一条 parse 任务 + 知识单元统计与列表前 50 条）；
  - `POST /api/materials/{material_id}/reupload`：重新上传生成新版本（`v1 → v2` 递增，旧版本记录保留）；
    投递新版本 parse 任务，旧版本已发布单元自动下架/删向量/清缓存由 Worker 异步执行（模块 6）。

约定：
  - 统一响应 `{code, message, data}`（ok_response）；业务错误一律 `raise BizError(CODE_xxx, "中文提示")`，
    由 rag/api/app.py 全局异常处理器转换为统一错误 JSON；
  - **不直接写 ImportJob**：通过模块 6 的 `submit_parse_job(material_id, version)` 投递；
  - 状态枚举不新增：parse_status 仅 待解析 / 解析中 / 解析完成 / 解析失败；
  - 本模块不提供资料删除、替换（原地覆盖）与编辑。
"""
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile

from rag.api.app import ok_response
from rag.api.routes_auth import require_admin, tenant_filter_for
from rag.infra.auth import is_super_admin
from rag.infra.biz_repo import get_biz_repo
from rag.infra.config import get_settings
from rag.infra.errors import (
    CODE_FILE_ENCODING_INVALID,
    CODE_FILE_FORMAT_UNSUPPORTED,
    CODE_FILE_SIZE_INVALID,
    CODE_JOB_SUBMIT_FAILED,
    CODE_MATERIAL_NOT_FOUND,
    CODE_NO_FILE,
    CODE_PARAM_INVALID,
    BizError,
)
from rag.infra.object_store import build_object_key, get_object_store, sanitize_filename
from rag.orchestration.import_pipeline import submit_parse_job

# 路由前缀与标签：/api/materials
router = APIRouter(prefix="/api/materials", tags=["materials"])

# 五类固定分类编码（总纲 D4；不设子分类）
CATEGORY_CODES = ("transport", "attraction", "route", "food", "hotel")

# 资料解析状态枚举（仅这 4 个值）
PARSE_STATUSES = ("待解析", "解析中", "解析完成", "解析失败")

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 纯日期格式（YYYY-MM-DD）与 ISO 8601 日期时间
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 资料名称 / 说明长度上限（SPEC §4.1：title 1~100、description 0~500）
TITLE_MAX_LEN = 100
DESCRIPTION_MAX_LEN = 500

# 列表分页：默认每页 10 条，最大 100
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100

# 详情页知识单元列表默认取前 50 条
DETAIL_UNITS_LIMIT = 50


def _now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


# ===========================================================================
# 校验辅助
# ===========================================================================
def _check_category(category_code: Any) -> str:
    """校验分类编码：必须为五类之一，否则 1001。"""
    code = str(category_code or "").strip()
    if code not in CATEGORY_CODES:
        raise BizError(CODE_PARAM_INVALID, "请选择资料分类（交通/景点/线路/美食/酒店）")
    return code


def _check_title(title: Any) -> str:
    """校验资料名称：去首尾空格后非空，长度 1~100 字，否则 1001。"""
    text = str(title or "").strip()
    if not text:
        raise BizError(CODE_PARAM_INVALID, "请输入资料名称")
    if len(text) > TITLE_MAX_LEN:
        raise BizError(CODE_PARAM_INVALID, "资料名称不能超过 %d 字" % TITLE_MAX_LEN)
    return text


def _check_description(description: Any) -> str:
    """校验资料说明（选填）：去首尾空格，长度 ≤ 500 字，否则 1001。"""
    text = str(description or "").strip()
    if len(text) > DESCRIPTION_MAX_LEN:
        raise BizError(CODE_PARAM_INVALID, "资料说明不能超过 %d 字" % DESCRIPTION_MAX_LEN)
    return text


def _normalize_time(value: Optional[str], end_of_day: bool = False) -> Optional[str]:
    """校验并规范化更新时间参数：接受 `YYYY-MM-DD` 或 ISO 8601 日期时间。

    - 纯日期：起始补全为 `T00:00:00+08:00`、截止补全为 `T23:59:59+08:00`；
    - ISO 8601：原样返回（可解析校验）；
    - 非法格式 → BizError(1001)。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise BizError(CODE_PARAM_INVALID, "更新时间格式不正确，请使用 YYYY-MM-DD 或 ISO 8601 格式") from exc
        suffix = "T23:59:59+08:00" if end_of_day else "T00:00:00+08:00"
        return text + suffix
    # ISO 8601 日期时间：尝试解析校验
    try:
        _parse_dt(text)
    except ValueError as exc:
        raise BizError(CODE_PARAM_INVALID, "更新时间格式不正确，请使用 YYYY-MM-DD 或 ISO 8601 格式") from exc
    return text


def _parse_dt(text: str) -> datetime:
    """解析 ISO 8601 时间字符串为 datetime（无时区时按东八区处理，便于比较）。"""
    normalized = str(text).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_CST)
    return dt


def _check_time_range(updated_from: Optional[str], updated_to: Optional[str]) -> tuple:
    """校验更新时间区间：起始时间不得晚于截止时间（起 > 止 → 1001）。"""
    start = _normalize_time(updated_from, end_of_day=False)
    end = _normalize_time(updated_to, end_of_day=True)
    if start and end:
        try:
            if _parse_dt(start) > _parse_dt(end):
                raise BizError(CODE_PARAM_INVALID, "更新时间起始不能晚于截止时间")
        except BizError:
            raise
        except ValueError as exc:
            raise BizError(CODE_PARAM_INVALID, "更新时间格式不正确，请使用 YYYY-MM-DD 或 ISO 8601 格式") from exc
    return start, end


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


# ===========================================================================
# 文件校验（上传与重新上传共用）
# ===========================================================================
async def _validate_upload_file(file: Optional[UploadFile], settings: Any) -> tuple:
    """校验上传文件并返回 (文件字节, 文件名, 文件格式)。

    校验顺序（SPEC §5.1）：
      1. 未选择文件 → 1002；
      2. 扩展名：默认仅 `.md`；`material.allow_pdf=false` 时 `.pdf` 拒收 → 2001；其它扩展名同样 2001；
      3. 读字节判空 / 超 `material.max_file_size_mb`（默认 10MB）→ 2002；
      4. UTF-8 解码（`utf-8-sig` 去 BOM）失败 → 2003；解码后全空白 → 2002。
    """
    if file is None:
        raise BizError(CODE_NO_FILE, "请选择要上传的文件")
    raw_name = str(getattr(file, "filename", "") or "").strip()
    if not raw_name:
        raise BizError(CODE_NO_FILE, "请选择要上传的文件")
    try:
        file_name = sanitize_filename(raw_name)
    except ValueError as exc:
        raise BizError(CODE_PARAM_INVALID, "文件名不合法") from exc

    # 1) 扩展名校验
    allow_pdf = bool(settings.get_bool("material.allow_pdf", False))
    allowed = {".md"} | ({".pdf"} if allow_pdf else set())
    ext = ""
    if "." in file_name:
        ext = "." + file_name.rsplit(".", 1)[-1].lower()
    if ext not in allowed:
        raise BizError(CODE_FILE_FORMAT_UNSUPPORTED, "文件格式不支持（仅支持 .md；PDF 可选）")

    # 2) 读取字节并判断为空 / 超限
    try:
        data = await file.read()
    except Exception as exc:
        raise BizError(CODE_FILE_SIZE_INVALID, "文件读取失败，请重试") from exc
    data = bytes(data or b"")
    max_mb = settings.get_float("material.max_file_size_mb", 10)
    try:
        max_bytes = int(max_mb * 1024 * 1024)
    except (TypeError, ValueError):
        max_bytes = 10 * 1024 * 1024
    if len(data) == 0 or len(data) > max_bytes:
        raise BizError(CODE_FILE_SIZE_INVALID, "文件为空或超出大小上限")

    # 3) UTF-8 编码校验（utf-8-sig 兼容带 BOM 的文本；解码后全空白视为空文件）
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BizError(CODE_FILE_ENCODING_INVALID, "文件编码无法识别") from exc
    if not text.strip():
        raise BizError(CODE_FILE_SIZE_INVALID, "文件为空或超出大小上限")

    return data, file_name, ext


# ===========================================================================
# 内部辅助
# ===========================================================================
def _category_name_map(repo: Any) -> dict:
    """读取分类编码 → 分类名称映射（五类固定；读取失败时退回空映射，不阻断展示）。"""
    try:
        rows = repo.list_categories() or []
    except Exception:
        return {}
    return {str(r.get("code") or ""): str(r.get("name") or "") for r in rows}


def _generate_material_id(repo: Any) -> str:
    """生成资料编号：`mat_` + uuid4 十六进制前 8 位（极小概率冲突时重试）。"""
    for _ in range(5):
        candidate = "mat_" + uuid.uuid4().hex[:8]
        try:
            if repo.get_material(candidate) is None:
                return candidate
        except Exception:
            return candidate
    # 极端情况下仍冲突：追加更长随机串保证唯一
    return "mat_" + uuid.uuid4().hex[:16]


def _submit_parse_or_5003(material_id: str, version: str) -> dict:
    """投递 parse 任务；任何投递异常统一映射为 5003（任务投递失败，已写资料记录不回滚）。"""
    try:
        return submit_parse_job(material_id, version)
    except BizError as exc:
        # 投递入口内部可能抛业务库异常（如 BizError(5002)）：按“任务投递失败 5003”返回
        raise BizError(CODE_JOB_SUBMIT_FAILED, "任务提交失败，请重试") from exc
    except Exception as exc:
        raise BizError(CODE_JOB_SUBMIT_FAILED, "任务提交失败，请重试") from exc


def _progress_for(material: dict, repo: Any) -> Any:
    """解析进度：解析中时取最近一条 parse 任务进度（无则用资料记录的值），其余用资料记录值。"""
    progress = material.get("parse_progress")
    if str(material.get("parse_status") or "") == "解析中":
        try:
            job = repo.latest_job(
                str(material.get("material_id") or ""),
                str(material.get("version") or ""),
                "parse",
            )
        except Exception:
            job = None
        if job is not None and job.get("progress") is not None:
            progress = job.get("progress")
    return progress


def _material_item(material: dict, category_names: dict, repo: Any) -> dict:
    """构造列表项（SPEC §4.2 字段：parse_error 仅解析失败时返回）。"""
    status = str(material.get("parse_status") or "")
    return {
        "material_id": material.get("material_id"),
        "title": material.get("title"),
        "category_code": material.get("category_code"),
        "category_name": category_names.get(str(material.get("category_code") or ""), ""),
        "file_format": material.get("file_format"),
        "file_size": material.get("file_size"),
        "version": material.get("version"),
        "parse_status": status,
        "parse_error": material.get("parse_error") if status == "解析失败" else None,
        "parse_progress": _progress_for(material, repo),
        "updated_at": material.get("updated_at"),
    }


def _job_brief(job: Optional[dict], full: bool = False) -> Optional[dict]:
    """把 ImportJob 记录裁剪为响应字段；无任务返回 None。"""
    if job is None:
        return None
    base = {
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type"),
        "status": job.get("status"),
        "progress": job.get("progress"),
        "error": job.get("error"),
    }
    if full:
        base.update({
            "material_version": job.get("material_version"),
            "elapsed_ms": job.get("elapsed_ms"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
        })
    return base


# ===========================================================================
# 4.1 上传资料：POST /api/materials/upload
# ===========================================================================
@router.post("/upload")
async def upload_material(
    category_code: str = Form(...),
    title: str = Form(...),
    description: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user: dict = Depends(require_admin),
):
    """上传旅游资料：校验 → MinIO 写原文件 → 建 TravelMaterial（待解析）→ 投递 parse 任务。

    权限：需已登录（未登录 401）；资料归入当前用户 tenant_id；created_by/updated_by=当前用户名。
    返回 data：material_id、version(v1)、title、category_code、file_name、file_format、
    file_size、parse_status(待解析)、job_id、job_type(parse)、job_status(待执行)、created_at。
    """
    settings = get_settings()
    category = _check_category(category_code)
    clean_title = _check_title(title)
    clean_desc = _check_description(description)
    data, file_name, file_format = await _validate_upload_file(file, settings)

    repo = get_biz_repo()
    material_id = _generate_material_id(repo)
    version = "v1"
    # 对象键：materials/{category_code}/{material_id}/{version}/{filename}（总纲 7.5）
    key = build_object_key(category, material_id, version, file_name)
    # 原文件写 MinIO：失败抛 BizError(5001)，不创建业务记录
    get_object_store().put(key, data)

    # 当前登录用户：写入资料所属租户与操作人（created_by/updated_by 改为当前用户名）
    operator = str(user.get("username") or "system")
    owner_tenant = str(user.get("tenant_id") or "default")
    user_acl = user.get("acl_json") if isinstance(user.get("acl_json"), list) else ["public"]

    # 写 TravelMaterial：parse_status=待解析；source 记录对象键；tenant 取当前用户租户
    created = repo.create_material({
        "material_id": material_id,
        "version": version,
        "title": clean_title,
        "category_code": category,
        "description": clean_desc,
        "source": key,
        "file_name": file_name,
        "file_format": file_format,
        "file_size": len(data),
        "file_path": key,
        "tenant": owner_tenant,
        "acl": list(user_acl or ["public"]),
        "parse_status": "待解析",
        "created_by": operator,
        "updated_by": operator,
    })

    # 投递 parse 任务（模块 6 投递入口，只写 ImportJob，不改资料状态；失败 → 5003）
    job = _submit_parse_or_5003(material_id, version)
    return ok_response({
        "material_id": material_id,
        "version": version,
        "title": clean_title,
        "category_code": category,
        "file_name": file_name,
        "file_format": file_format,
        "file_size": len(data),
        "parse_status": "待解析",
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type") or "parse",
        "job_status": job.get("status") or "待执行",
        "created_at": created.get("created_at"),
    })


# ===========================================================================
# 4.2 资料列表：GET /api/materials
# ===========================================================================
@router.get("")
@router.get("/")
def list_materials(
    name: Optional[str] = Query(None),
    category_code: Optional[str] = Query(None),
    parse_status: Optional[str] = Query(None),
    updated_from: Optional[str] = Query(None),
    updated_to: Optional[str] = Query(None),
    page: int = Query(1),
    pageSize: int = Query(DEFAULT_PAGE_SIZE),
    user: dict = Depends(require_admin),
):
    """资料列表：按名称/分类/解析状态/更新时间筛选，分页返回（默认每页 10 条，最大 100）。

    数据范围：admin 只返回本 tenant_id 的资料（total 与分页同口径）；super_admin 看全部租户。
    """
    page_int, size_int = _check_page(page, pageSize)
    category = str(category_code or "").strip()
    if category and category not in CATEGORY_CODES:
        raise BizError(CODE_PARAM_INVALID, "分类参数不正确")
    status = str(parse_status or "").strip()
    if status and status not in PARSE_STATUSES:
        raise BizError(CODE_PARAM_INVALID, "解析状态参数不正确")
    from_norm, to_norm = _check_time_range(updated_from, updated_to)

    repo = get_biz_repo()
    filters = {
        "name": str(name or "").strip(),
        "category_code": category,
        "parse_status": status,
        "updated_from": from_norm,
        "updated_to": to_norm,
        # 租户过滤：super_admin 为 None（不过滤）；admin 为自己的 tenant_id
        "tenant": tenant_filter_for(user),
    }
    items, total = repo.list_materials(filters, page=page_int, page_size=size_int)
    category_names = _category_name_map(repo)
    return ok_response({
        "page": page_int,
        "pageSize": size_int,
        "total": int(total or 0),
        "items": [_material_item(dict(m), category_names, repo) for m in items],
    })


# ===========================================================================
# 4.3 资料详情：GET /api/materials/{material_id}
# ===========================================================================
@router.get("/{material_id}")
def get_material_detail(material_id: str, version: Optional[str] = Query(None),
                        user: dict = Depends(require_admin)):
    """资料详情：基本信息 + 最近一条 parse 任务 + 知识单元统计（全量） + 知识单元列表（前 50 条）。

    数据范围：admin 访问非本租户资料返回 404（2004，不暴露对象存在性）；super_admin 放行。
    """
    repo = get_biz_repo()
    material = repo.get_material(material_id, version)
    if material is None:
        raise BizError(CODE_MATERIAL_NOT_FOUND, "资料不存在")
    # 租户校验：admin 只能访问自己 tenant_id 的资料；越权按“资料不存在”404 处理
    if not is_super_admin(user) and str(material.get("tenant") or "default") != str(user.get("tenant_id") or "default"):
        raise BizError(CODE_MATERIAL_NOT_FOUND, "资料不存在")
    used_version = str(material.get("version") or "")
    category_names = _category_name_map(repo)
    status = str(material.get("parse_status") or "")

    job = repo.latest_job(material_id, used_version, "parse")
    latest_parse_job = None
    if job is not None:
        latest_parse_job = {
            "job_id": job.get("job_id"),
            "job_type": job.get("job_type") or "parse",
            "material_version": job.get("material_version"),
            "status": job.get("status"),
            "progress": job.get("progress"),
            "error": job.get("error"),
            "elapsed_ms": job.get("elapsed_ms"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
        }

    unit_summary = repo.count_units_by_material(material_id, used_version)
    raw_units = repo.list_units_by_material(material_id, used_version, limit=DETAIL_UNITS_LIMIT)
    units = [
        {
            "unit_id": u.get("unit_id"),
            "title": u.get("title"),
            "category_code": u.get("category_code"),
            "publish_status": u.get("publish_status"),
            "chunk_id": u.get("chunk_id"),
            "updated_at": u.get("updated_at"),
        }
        for u in (raw_units or [])
    ]

    return ok_response({
        "material": {
            "material_id": material.get("material_id"),
            "title": material.get("title"),
            "category_code": material.get("category_code"),
            "category_name": category_names.get(str(material.get("category_code") or ""), ""),
            "description": material.get("description"),
            "file_name": material.get("file_name"),
            "file_format": material.get("file_format"),
            "file_size": material.get("file_size"),
            "version": used_version,
            "parse_status": status,
            "parse_error": material.get("parse_error") if status == "解析失败" else None,
            "parse_progress": _progress_for(material, repo),
            "parsed_at": material.get("parsed_at"),
            "updated_at": material.get("updated_at"),
        },
        "latest_parse_job": latest_parse_job,
        "unit_summary": unit_summary,
        "units": units,
    })


# ===========================================================================
# 4.4 重新上传资料（生成新版本）：POST /api/materials/{material_id}/reupload
# ===========================================================================
@router.post("/{material_id}/reupload")
async def reupload_material(material_id: str, file: Optional[UploadFile] = File(None),
                            user: dict = Depends(require_admin)):
    """重新上传生成新版本：版本号递增（v1 → v2），旧版本记录保留；投递新版本 parse 任务。

    权限：需已登录；admin 重新上传非本租户资料返回 404（2004，不暴露对象存在性）；super_admin 放行。
    说明：T6 默认不允许修改名称/分类/说明，新版本沿用旧记录的 title/category_code/description/
    tenant/acl；旧版本已发布知识单元自动下架与删向量、清缓存由模块 6 Worker 异步执行；
    created_by/updated_by 记录当前用户名。
    """
    repo = get_biz_repo()
    old = repo.get_material(material_id)  # 默认取最新版本
    if old is None:
        raise BizError(CODE_MATERIAL_NOT_FOUND, "资料不存在")
    # 租户校验：admin 只能重新上传自己 tenant_id 的资料；越权按“资料不存在”404 处理
    if not is_super_admin(user) and str(old.get("tenant") or "default") != str(user.get("tenant_id") or "default"):
        raise BizError(CODE_MATERIAL_NOT_FOUND, "资料不存在")
    operator = str(user.get("username") or "system")

    settings = get_settings()
    data, file_name, file_format = await _validate_upload_file(file, settings)

    new_version = repo.next_version(material_id)
    previous_version = str(old.get("version") or "")
    category = str(old.get("category_code") or "")
    # 新版本对象键写入新版本路径，旧版本路径保留（总纲 7.5）
    key = build_object_key(category, material_id, new_version, file_name)
    get_object_store().put(key, data)

    repo.create_material({
        "material_id": material_id,
        "version": new_version,
        "title": old.get("title") or "",
        "category_code": category,
        "description": old.get("description") or "",
        "source": key,
        "file_name": file_name,
        "file_format": file_format,
        "file_size": len(data),
        "file_path": key,
        "tenant": old.get("tenant") or "default",
        "acl": old.get("acl") or ["public"],
        "parse_status": "待解析",
        "created_by": operator,
        "updated_by": operator,
    })

    # 投递新版本 parse 任务（失败 → 5003，已写的新版本记录不回滚）
    job = _submit_parse_or_5003(material_id, new_version)
    return ok_response({
        "material_id": material_id,
        "version": new_version,
        "previous_version": previous_version,
        "parse_status": "待解析",
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type") or "parse",
        "job_status": job.get("status") or "待执行",
    })


__all__ = ["router", "CATEGORY_CODES", "PARSE_STATUSES"]
