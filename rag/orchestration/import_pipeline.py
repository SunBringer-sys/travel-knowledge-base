# -*- coding: utf-8 -*-
"""离线导入链编排（模块 6 · 离线导入链）。

职责（模块 6 SPEC §1 / §4 / §5）：
  - 三个投递入口（API 侧调用，只写 ImportJob 不执行）：
      submit_parse_job(material_id, version)   —— 模块 1 上传/重新上传时投递 parse 任务；
      submit_index_job(unit_id)                —— 模块 2 发布时投递 index 任务（发布）；
      submit_cleanup_job(unit_id)              —— 模块 2 下架时投递 index 任务（下架清理）；
  - Worker 循环入口 run_worker_loop()：启动先处理孤儿任务，再轮询 `import_job` 中
    `status=待执行` 的任务（按 created_at 升序，由 biz_repo.poll_next_job 原子置执行中），
    按 job_type 分派执行并推进任务状态（待执行 → 执行中 → 成功 / 失败）；
  - parse 任务：读 TravelMaterial → 置解析中 → 读 MinIO 原文件 → UTF-8 校验 →
    Parser → Cleaner → Chunker → 写 Section 与待发布 KnowledgeUnit →
    置解析完成/解析失败；新版本 parse 先下架旧版本已发布单元并删旧版本向量、清缓存；
  - index 任务：按 KnowledgeUnit.publish_status 分流（T7 默认口径）：
      待发布 → 发布索引（生成 chunk_id → Embedder → IndexWriter 写 Milvus →
              写入成功后置已发布、写 chunk_id、published_at、清缓存）；
      已下架 → 下架清理（按 chunk_id 删向量 + 清缓存，单元保持已下架）；
      已发布 → 幂等跳过置成功；单元不存在 → 任务失败 error="知识单元不存在"。

硬规则（CLAUDE.md / SPEC §0.2）：
  - 状态枚举不新增：publish_status 仅 待发布/已发布/已下架；parse_status 仅
    待解析/解析中/解析完成/解析失败；ImportJob.status 仅 待执行/执行中/成功/失败；
    job_type 仅 parse/index（下架清理沿用 index）；
  - 发布成功置 `已发布` 的时机严格在 Milvus 写入成功之后；
  - 不物理删除业务实体；组件互不调用，由本编排层串联；外部存储只经 infra/* 访问。
"""
import hashlib
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from rag.components.chunker import StructureAwareChunker
from rag.components.cleaner import TextCleaner
from rag.components.embedder import GatewayEmbedder
from rag.components.index_writer import MilvusIndexWriter
from rag.components.parser import MarkdownParser
from rag.contracts.models import Chunk
from rag.infra.biz_repo import (
    get_biz_repo,
)
from rag.infra.cache import invalidate_all_tags
from rag.infra.config import get_settings
from rag.infra.errors import CODE_UNIT_NOT_FOUND, BizError
from rag.infra.logging import get_logger
from rag.infra.object_store import build_object_key, get_object_store
from rag.infra.vector_store import get_vector_store
from rag.orchestration import kg_pipeline

# 东八区时区（时间统一 ISO 8601 +08:00）
_CST = timezone(timedelta(hours=8))

# 日志器：模块列记为 import_pipeline（任务相关标识 job_id/material_id/unit_id 记入消息或 extra）
logger = get_logger("import_pipeline")

# 分页取知识单元的每页条数（重传下架旧版本已发布单元时使用）
_UNIT_PAGE_SIZE = 100


def _now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度）。"""
    return datetime.now(_CST).isoformat(timespec="seconds")


def _elapsed_ms(started_at: Optional[str], finished_at: Optional[str] = None) -> Optional[int]:
    """计算任务耗时（毫秒）：finished_at - started_at；时间无法解析时返回 None。"""
    if not started_at:
        return None
    try:
        start = datetime.fromisoformat(started_at)
        end = datetime.fromisoformat(finished_at) if finished_at else datetime.now(_CST)
        return max(0, int((end - start).total_seconds() * 1000))
    except Exception:
        return None


class JobError(Exception):
    """任务可预期失败：消息为可读中文原因，直接写入 ImportJob.error（及 parse_error）。"""


def _error_message(exc: BaseException) -> str:
    """把任务执行异常转为可读中文原因（不泄露堆栈/密钥）。"""
    if isinstance(exc, JobError):
        return str(exc) or "任务执行失败"
    if isinstance(exc, BizError):
        # 业务/网关异常已带可读中文消息（如“Milvus 写入失败”“嵌入服务不可用”）
        return str(exc.message or "任务执行失败")
    return "任务执行失败：%s" % type(exc).__name__


def _new_job_id() -> str:
    """生成任务编号：`job_` + uuid4 十六进制前 12 位。"""
    return "job_" + uuid.uuid4().hex[:12]


# ===========================================================================
# 一、三个投递入口（API 侧调用：只写 ImportJob，不执行任务、不改业务状态）
# ===========================================================================
def _create_job(job_type: str, material_id: str, material_version: Optional[str], unit_id: Optional[str]) -> dict:
    """内部工具：写入一条 `status=待执行`、`progress=0`、`retry_count=0` 的 ImportJob，返回摘要。

    投递失败（SQLite 异常）由 biz_repo 抛 BizError(5002)，由调用方 API 映射为 5003。
    """
    repo = get_biz_repo()
    job_id = _new_job_id()
    job = {
        "job_id": job_id,
        "job_type": job_type,
        "material_id": material_id,
        "material_version": material_version,
        "unit_id": unit_id,            # parse 任务为 None；index 任务（发布/清理）非空
        "status": "待执行",
        "progress": 0,
        "error": None,
        "started_at": None,
        "finished_at": None,
        "elapsed_ms": None,
        "retry_count": 0,
    }
    created = repo.create_job(job)
    return {
        "job_id": created["job_id"],
        "job_type": created["job_type"],
        "status": created["status"],
    }


def submit_parse_job(material_id: str, version: str) -> dict:
    """投递 parse 任务（模块 1 上传/重新上传时调用）。

    参数：
        material_id: 资料编号
        version: 资料版本（如 v1/v2）
    返回：
        {"job_id": ..., "job_type": "parse", "status": "待执行"}
    约束：只写一条 ImportJob（unit_id 为空），不执行任务、不改 TravelMaterial 状态。
    """
    return _create_job("parse", str(material_id or ""), str(version or ""), None)


def _submit_unit_job(unit_id: str) -> dict:
    """内部工具：读取知识单元取 material_id / source_material_version，投递 index 任务（发布或清理共用）。"""
    repo = get_biz_repo()
    unit = repo.get_unit(str(unit_id or ""))
    if unit is None:
        # 单元不存在：按统一错误码 3001 抛出
        raise BizError(CODE_UNIT_NOT_FOUND, "知识单元不存在")
    return _create_job(
        "index",
        str(unit.get("source_material_id") or ""),
        str(unit.get("source_material_version") or ""),
        str(unit.get("unit_id") or unit_id),
    )


def submit_index_job(unit_id: str) -> dict:
    """投递 index 任务（发布，模块 2 发布接口调用）。

    参数：
        unit_id: 知识单元编号
    返回：
        {"job_id": ..., "job_type": "index", "status": "待执行"}
    约束：只写一条 ImportJob（unit_id 非空、status=待执行），不改知识单元状态；
          单元不存在抛 BizError(3001)。
    """
    return _submit_unit_job(unit_id)


def submit_cleanup_job(unit_id: str) -> dict:
    """投递 index 任务（下架清理，模块 2 下架接口调用；不新增 job_type 枚举）。

    参数：
        unit_id: 知识单元编号
    返回：
        {"job_id": ..., "job_type": "index", "status": "待执行"}
    约束：与 submit_index_job 写同样的任务字段，Worker 按单元 publish_status 分流为清理（T7）；
          单元不存在抛 BizError(3001)。
    """
    return _submit_unit_job(unit_id)


# ===========================================================================
# 二、Worker 循环入口
# ===========================================================================
def run_worker_loop(stop_event: Optional[Any] = None, max_jobs: Optional[int] = None) -> int:
    """Worker 轮询循环（`python -m rag.main worker` 调用；无参可直接调用）。

    参数：
        stop_event: 可选停止信号（threading.Event 等，提供 is_set()/wait()）；
                    为 None 时阻塞轮询直到 KeyboardInterrupt。
        max_jobs: 可选最多处理任务数（单测/一次性排空用；队列为空即结束；None 表示一直轮询）。
    返回：
        本次循环处理的任务条数。
    流程：
        1. 启动先处理孤儿任务（执行中且 started_at 超过 worker.orphan_timeout_sec → 置失败）；
        2. poll_next_job() 原子取一条待执行任务（置执行中 + started_at）；
        3. 无任务：按 worker.poll_interval_sec 休眠（可被 stop_event 提前唤醒）；
        4. 有任务：execute_job(job)，单任务异常只置失败不退出循环；
        5. 收到 KeyboardInterrupt 优雅退出。
    """
    settings = get_settings()
    repo = get_biz_repo()
    poll_interval = max(0.0, settings.get_float("worker.poll_interval_sec", 2))
    orphan_timeout = settings.get_int("worker.orphan_timeout_sec", 300)

    # 启动：孤儿任务置失败（幂等；失败仅记日志，不阻断启动）
    try:
        orphans = repo.fail_orphan_jobs(timeout_sec=orphan_timeout)
        if orphans:
            logger.warning("Worker 启动处理孤儿任务 %s 条（阈值 %s 秒）" % (orphans, orphan_timeout))
    except Exception as exc:
        logger.warning("Worker 启动处理孤儿任务失败：%s" % type(exc).__name__)

    processed = 0
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if max_jobs is not None and processed >= max_jobs:
                break

            # 取任务：异常只记日志并休眠，避免数据库短暂故障导致忙等
            try:
                job = repo.poll_next_job()
            except Exception as exc:
                logger.error("Worker 取任务失败：%s" % type(exc).__name__)
                job = None
                _sleep(poll_interval, stop_event)
                continue

            if job is None:
                if max_jobs is not None:
                    # 限次模式（单测/一次性排空）：队列已空即结束，避免空转
                    break
                # 无任务：休眠等待下一轮（stop_event 存在时用 wait 以便及时退出）
                _sleep(poll_interval, stop_event)
                continue

            # 有任务：执行（execute_job 内部捕获异常并更新任务状态，不向外抛）
            execute_job(job)
            processed += 1
    except KeyboardInterrupt:
        logger.info("Worker 收到退出信号，优雅退出（已处理 %s 条任务）" % processed)
    return processed


def _sleep(interval: float, stop_event: Optional[Any]) -> None:
    """轮询休眠：优先使用 stop_event.wait(interval) 以便被提前唤醒；否则 time.sleep。"""
    if interval <= 0:
        return
    try:
        if stop_event is not None and hasattr(stop_event, "wait"):
            stop_event.wait(interval)
            return
    except Exception:
        pass
    time.sleep(interval)


def execute_job(job: dict) -> bool:
    """执行一条已取到的 ImportJob（status=执行中）：按 job_type 分派并更新任务状态。

    参数：
        job: biz_repo.poll_next_job() 返回的任务记录
    返回：
        True 表示任务成功，False 表示失败（失败原因已写入 ImportJob.error）。
    约束：本函数不向外抛业务异常（KeyboardInterrupt 除外）；单任务失败不阻断循环。
    """
    repo = get_biz_repo()
    job_id = str(job.get("job_id") or "")
    job_type = str(job.get("job_type") or "")
    material_id = str(job.get("material_id") or "")
    unit_id = str(job.get("unit_id") or "")
    started_at = job.get("started_at") or _now_iso()
    extra = {"material_id": material_id or "-", "unit_id": unit_id or "-"}

    logger.info("任务开始：job_id=%s job_type=%s material_version=%s" % (
        job_id, job_type, job.get("material_version")), extra=extra)
    try:
        if job_type == "parse":
            _run_parse_job(job, repo)
        elif job_type == "index":
            _run_index_job(job, repo)
        else:
            raise JobError("未知任务类型：%s" % job_type)
    except Exception as exc:
        # 单任务失败：置 status=失败、error 可读原因、finished_at、elapsed_ms（保留失败前进度）
        message = _error_message(exc)
        finished_at = _now_iso()
        try:
            repo.update_job(job_id, {
                "status": "失败",
                "error": message,
                "finished_at": finished_at,
                "elapsed_ms": _elapsed_ms(started_at, finished_at),
            })
        except Exception as update_exc:
            logger.error("任务失败状态写入失败：job_id=%s（%s）" % (job_id, type(update_exc).__name__))
        logger.warning("任务失败：job_id=%s error=%s" % (job_id, message), extra=extra)
        return False

    # 成功：status=成功、progress=100、error=null、finished_at、elapsed_ms
    finished_at = _now_iso()
    try:
        repo.update_job(job_id, {
            "status": "成功",
            "progress": 100,
            "error": None,
            "finished_at": finished_at,
            "elapsed_ms": _elapsed_ms(started_at, finished_at),
        })
    except Exception as exc:
        logger.error("任务成功状态写入失败：job_id=%s（%s）" % (job_id, type(exc).__name__))
        return False
    logger.info("任务成功：job_id=%s job_type=%s" % (job_id, job_type), extra=extra)
    return True


def _set_progress(repo: Any, job_id: str, progress: int) -> None:
    """更新任务进度（0~100 整数；用于表达步骤进度，不新增任务状态）。"""
    try:
        repo.update_job(job_id, {"progress": int(progress)})
    except Exception as exc:
        logger.warning("任务进度写入失败：job_id=%s progress=%s（%s）" % (job_id, progress, type(exc).__name__))


# ===========================================================================
# 三、parse 任务：读原文件 → Parser → Cleaner → Chunker → 写库；重传时先下架旧版本
# ===========================================================================
def _run_parse_job(job: dict, repo: Any) -> None:
    """执行 parse 任务（§5.2 / §5.3）。

    参数：
        job: ImportJob 记录（material_id、material_version）
        repo: 业务库仓储（biz_repo）
    异常：失败抛出（JobError 可读原因 / BizError / 其它异常），由 execute_job 置任务失败。
    """
    settings = get_settings()
    job_id = str(job.get("job_id") or "")
    material_id = str(job.get("material_id") or "")
    version = str(job.get("material_version") or "")

    # 1. 读资料（不存在或版本不匹配 → 任务失败）
    material = repo.get_material(material_id, version)
    if material is None:
        raise JobError("资料不存在或版本不匹配")

    try:
        # 2. 置解析中（parse_status 仅 待解析/解析中/解析完成/解析失败，不新增状态）
        repo.update_material(material_id, version, {
            "parse_status": "解析中",
            "parse_progress": 0,
            "parse_error": None,
            "updated_by": "system",
            "updated_at": _now_iso(),
        })
        _set_progress(repo, job_id, 10)

        # 3. 新版本 parse：先下架旧版本已发布单元 → 删旧版本向量 → 清缓存（§5.3）
        _demote_old_version_units(repo, material_id, version)

        # 4. 读原文件（MinIO）并做 UTF-8 校验
        raw = _read_material_file(material, settings)
        text = _decode_utf8(raw)

        # 5. Parser：Markdown H1~H3 → Section 列表（保留行号旁路属性）
        parser = MarkdownParser(doc_id=material_id, version=version)
        sections = parser.parse(text)
        _set_progress(repo, job_id, 20)

        # 6. Cleaner：去噪、全半角/空白统一、段落去重
        cleaner = TextCleaner()
        sections = cleaner.clean(sections)
        _set_progress(repo, job_id, 50)
        if not sections:
            raise JobError("资料内容为空，未解析出有效章节")

        # 7. Chunker：结构感知分块 → Chunk 列表（breadcrumb、确定性 unit_id、chunk_id 为空）
        chunker = StructureAwareChunker(
            doc_id=material_id,
            version=version,
            category_code=str(material.get("category_code") or ""),
            title=str(material.get("title") or ""),
        )
        chunks = chunker.split(sections)
        _set_progress(repo, job_id, 80)

        # 8. 写 Section 与 KnowledgeUnit（全部待发布、chunk_id=None；INSERT OR REPLACE 幂等）
        _write_sections(repo, material_id, version, sections)
        _write_units(repo, material, version, sections, chunks, parser.last_locators)
        _set_progress(repo, job_id, 90)

        # 9. 成功：解析完成、parse_progress=100、parse_error=null、parsed_at=now
        now = _now_iso()
        repo.update_material(material_id, version, {
            "parse_status": "解析完成",
            "parse_progress": 100,
            "parse_error": None,
            "parsed_at": now,
            "updated_by": "system",
            "updated_at": now,
        })
    except Exception as exc:
        # 失败：parse_status=解析失败、parse_error=可读中文原因（不泄露堆栈/密钥）
        message = _error_message(exc)
        try:
            repo.update_material(material_id, version, {
                "parse_status": "解析失败",
                "parse_error": message,
                "updated_by": "system",
                "updated_at": _now_iso(),
            })
        except Exception as update_exc:
            logger.error("解析失败状态写入失败：material_id=%s（%s）" % (material_id, type(update_exc).__name__))
        raise


def _demote_old_version_units(repo: Any, material_id: str, new_version: str) -> None:
    """重传：把该资料旧版本（source_material_version != 新版本）已发布单元置已下架并删除向量、清缓存。

    说明（T12 默认口径）：旧版本“待发布”单元保留不动；旧版本已下架单元不重复处理；
    已下架记录保留 chunk_id/published_at 用于追溯。无旧版本已发布单元时直接返回。
    """
    page = 1
    demoted: list[dict] = []
    while True:
        items, total = repo.list_units(
            {"source_material_id": material_id, "publish_status": "已发布"},
            page=page,
            page_size=_UNIT_PAGE_SIZE,
        )
        if not items:
            break
        for unit in items:
            # 只处理旧版本（新版本单元的重复解析不在此下架）
            if str(unit.get("source_material_version") or "") != new_version:
                demoted.append(unit)
        if page * _UNIT_PAGE_SIZE >= int(total or 0):
            break
        page += 1

    if not demoted:
        return

    vector_store = get_vector_store()
    for unit in demoted:
        unit_id = str(unit.get("unit_id") or "")
        chunk_id = unit.get("chunk_id")
        # 1) 置已下架（保留 chunk_id/published_at，不物理删除；不新增“下架中”状态）
        repo.update_unit(unit_id, {
            "publish_status": "已下架",
            "updated_by": "system",
            "updated_at": _now_iso(),
        })
        # 2) 删除旧版本向量（不存在视为成功，幂等）
        if chunk_id:
            vector_store.delete_by_chunk_id(str(chunk_id))
        # 3) 清理缓存（按单元/片段/资料标识及旧版本快照失效；跨进程口径见 T10）
        invalidate_all_tags(unit_id)
        if chunk_id:
            invalidate_all_tags(str(chunk_id))
        invalidate_all_tags(material_id)
        # 版本快照：查询结果缓存键含“资料版本快照”，下架旧版本后按旧版本失效
        old_version = str(unit.get("source_material_version") or "")
        if old_version:
            invalidate_all_tags(old_version)
        # 4) 图谱支路：按 unit_id 删除旧版本图数据（best-effort，失败只记日志不阻塞主流程）
        kg_pipeline.delete_unit_graph(unit_id, settings=get_settings())
    logger.info("重传旧版本已发布单元自动下架 %s 条：material_id=%s new_version=%s" % (
        len(demoted), material_id, new_version), extra={"material_id": material_id, "unit_id": "-"})


def _read_material_file(material: dict, settings: Any) -> bytes:
    """读取原文件内容（MinIO）：PDF 默认关闭（material.allow_pdf=false 时明确失败）。"""
    file_name = str(material.get("file_name") or "")
    file_format = str(material.get("file_format") or "")
    ext = (file_format or "").lower()
    if not ext and "." in file_name:
        ext = "." + file_name.rsplit(".", 1)[-1].lower()
    if ext in ("pdf", ".pdf") and not settings.get_bool("material.allow_pdf", False):
        # PDF 解析开关默认关闭（T2）
        raise JobError("文件格式不支持（仅支持 .md；PDF 可选）")

    # 对象键：优先使用资料记录中的 file_path（上传时写入的对象键），否则按约定拼装
    key = str(material.get("file_path") or "")
    if not key:
        key = build_object_key(
            str(material.get("category_code") or ""),
            str(material.get("material_id") or ""),
            str(material.get("version") or ""),
            file_name,
        )
    store = get_object_store()
    try:
        data = store.get(key)
    except BizError as exc:
        logger.warning("原文件读取失败：material_id=%s（%s）" % (material.get("material_id"), exc.message))
        raise JobError("原文件读取失败") from exc
    except Exception as exc:
        logger.warning("原文件读取失败：material_id=%s（%s）" % (material.get("material_id"), type(exc).__name__))
        raise JobError("原文件读取失败") from exc
    return data if isinstance(data, (bytes, bytearray)) else bytes(data or b"")


def _decode_utf8(raw: bytes) -> str:
    """UTF-8 校验并解码（去掉 BOM）：为空 → 文件为空；解码失败 → 文件编码无法识别。"""
    data = bytes(raw or b"")
    if not data.strip():
        raise JobError("文件为空或超出大小上限")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise JobError("文件编码无法识别") from exc
    if not text.strip():
        raise JobError("文件为空或超出大小上限")
    return text


def _write_sections(repo: Any, material_id: str, version: str, sections: list[Any]) -> int:
    """写 Section 表（section_id 确定性生成，同版本重复解析覆盖同 id，不产生重复行）。"""
    now = _now_iso()
    rows = []
    for seq, section in enumerate(sections, start=1):
        rows.append({
            "section_id": section.section_id,
            "doc_id": material_id,
            "title_path": list(section.title_path or []),
            "page": section.page,
            "text": section.text,
            "seq_no": seq,
            "source_material_version": version,
            "created_at": now,
        })
    return repo.create_sections(rows)


def _write_units(
    repo: Any,
    material: dict,
    version: str,
    sections: list[Any],
    chunks: list[Chunk],
    locators: dict,
) -> int:
    """写 KnowledgeUnit 表（全部待发布、chunk_id=None；同 unit_id 覆盖，已发布/已下架单元保留不覆盖）。

    参数：
        locators: Parser 旁路行号映射 section_id → {"title_path", "start_line", "end_line"}
    """
    material_id = str(material.get("material_id") or "")
    category_code = str(material.get("category_code") or "")
    now = _now_iso()
    # 章节对象索引：用于回填可选页码到 source_locator
    section_texts = {s.section_id: s for s in sections}
    rows: list[dict] = []
    for chunk in chunks:
        meta = dict(chunk.metadata or {})
        unit_id = str(meta.get("unit_id") or "")
        section_id = str(meta.get("source_section_id") or "")
        locator = dict(meta.get("source_locator") or {})
        # 合并 Parser 记录的行号（start_line/end_line）到 source_locator（总纲 D6）
        line_loc = locators.get(section_id) if isinstance(locators, dict) else None
        if isinstance(line_loc, dict):
            locator.setdefault("title_path", list(line_loc.get("title_path") or []))
            if line_loc.get("start_line") is not None:
                locator["start_line"] = line_loc["start_line"]
            if line_loc.get("end_line") is not None:
                locator["end_line"] = line_loc["end_line"]
        if section_id and section_id in section_texts and section_texts[section_id].page is not None:
            locator.setdefault("page", section_texts[section_id].page)

        # 幂等保护：同 unit_id 已是 已发布/已下架 时保留原记录（不覆盖 chunk_id/published_at）
        existing = repo.get_unit(unit_id)
        if existing is not None and existing.get("publish_status") in ("已发布", "已下架"):
            continue

        rows.append({
            "unit_id": unit_id,
            "title": str(meta.get("title") or material.get("title") or ""),
            "content": chunk.text,
            "category_code": category_code,
            "source_material_id": material_id,
            "source_section_id": section_id,
            "source_locator": locator,
            "source_material_version": version,
            "publish_status": "待发布",   # parse 阶段一律待发布
            "chunk_id": None,             # 待发布为空（发布写 Milvus 成功后才生成并写回）
            "breadcrumb": chunk.breadcrumb or "",
            "metadata": {
                "unit_id": unit_id,
                "category_code": category_code,
                "source_section_id": section_id,
                "source_material_version": version,
                "doc_id": material_id,
            },
            "created_by": "system",
            "created_at": now,
            "updated_by": "system",
            "updated_at": now,
        })
    if not rows:
        return 0
    return repo.create_units(rows)


# ===========================================================================
# 四、index 任务：按 publish_status 分流（待发布=发布 / 已下架=清理 / 已发布=幂等跳过）
# ===========================================================================
def _run_index_job(job: dict, repo: Any) -> None:
    """执行 index 任务（§5.4 发布 / §5.5 下架清理 / T7 分流）。"""
    job_id = str(job.get("job_id") or "")
    unit_id = str(job.get("unit_id") or "")
    unit = repo.get_unit(unit_id)
    if unit is None:
        # 单元不存在 → 任务失败，error="知识单元不存在"
        raise JobError("知识单元不存在")

    status = str(unit.get("publish_status") or "")
    if status == "待发布":
        _publish_unit(job, repo, unit)
    elif status == "已下架":
        _cleanup_unit(job, repo, unit)
    elif status == "已发布":
        # 幂等跳过：已发布无需再次索引，任务置成功
        logger.info("索引任务幂等跳过（单元已发布）：job_id=%s unit_id=%s" % (job_id, unit_id),
                    extra={"material_id": str(job.get("material_id") or "-"), "unit_id": unit_id})
    else:
        raise JobError("知识单元状态无法识别：%s" % status)


def _make_chunk_id(content: str, version: str, unit_id: str) -> str:
    """生成 chunk_id（T9 默认算法）：`chk_` + sha256(内容)[:8] + `_` + 版本 + `_` + unit_id 短标识。

    短标识取 unit_id 的哈希部分前 8 位（如 unit_ab12cd34ef56 → ab12cd34），
    含文档版本保证新旧版本片段不冲突；待发布阶段不生成、不写回。
    """
    content_hash = hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()[:8]
    short = str(unit_id or "")
    if short.startswith("unit_"):
        short = short[5:]
    short = short[:8]
    return "chk_%s_%s_%s" % (content_hash, str(version or ""), short)


def _publish_unit(job: dict, repo: Any, unit: dict) -> None:
    """发布索引（§5.4）：生成 chunk_id → Embedder → IndexWriter 写 Milvus → 成功后才置已发布。

    失败约束：写入 Milvus 失败保持 待发布、chunk_id 为空、不写 published_at。
    """
    job_id = str(job.get("job_id") or "")
    unit_id = str(unit.get("unit_id") or "")
    material_id = str(unit.get("source_material_id") or "")
    version = str(unit.get("source_material_version") or "")
    content = str(unit.get("content") or "")
    category_code = str(unit.get("category_code") or "")
    extra = {"material_id": material_id or "-", "unit_id": unit_id or "-"}

    # 读资料：取 tenant / acl 等过滤字段（总纲 6.2）
    material = repo.get_material(material_id, version) if material_id and version else None
    if material is None:
        raise JobError("资料不存在或版本不匹配")
    tenant = str(material.get("tenant") or "default")
    acl = material.get("acl") if isinstance(material.get("acl"), list) else ["public"]

    # 1. 生成 chunk_id（T9 默认算法；此时不写回 KnowledgeUnit）
    chunk_id = _make_chunk_id(content, version, unit_id)
    _set_progress(repo, job_id, 10)

    # 2. Chunk 发布投影（Chunk.text = KnowledgeUnit.content）
    chunk = Chunk(
        chunk_id=chunk_id,
        doc_id=material_id,
        breadcrumb=str(unit.get("breadcrumb") or ""),
        text=content,
        metadata={
            "unit_id": unit_id,
            "doc_id": material_id,
            "category_code": category_code,
            "source_section_id": str(unit.get("source_section_id") or ""),
            "source_material_version": version,
            "title": str(unit.get("title") or ""),
        },
    )

    # 3. 嵌入（BGE-M3 稠密 + 稀疏；网关内部重试，仍失败抛 GatewayError(5005)）
    embedder = GatewayEmbedder()
    records = embedder.embed_documents([chunk])
    _set_progress(repo, job_id, 60)

    # 4. 写 Milvus（带过滤字段 published=true / tenant / acl / version 等；幂等 upsert）
    meta = {
        "doc_id": material_id,
        "unit_id": unit_id,
        "category_code": category_code,
        "version": version,
        "tenant": tenant,
        "acl": list(acl or ["public"]),
        "published": True,
    }
    writer = MilvusIndexWriter()
    writer.write(records, metas=[meta])

    # 5. 写入 Milvus 成功后才置已发布、写 chunk_id、published_at（硬规则）
    now = _now_iso()
    repo.update_unit(unit_id, {
        "publish_status": "已发布",
        "chunk_id": chunk_id,
        "published_at": now,
        "updated_by": "system",
        "updated_at": now,
    })
    # 6. 清理缓存（按单元/片段/资料标识及版本失效）
    invalidate_all_tags(unit_id)
    invalidate_all_tags(chunk_id)
    invalidate_all_tags(material_id)
    if version:
        invalidate_all_tags(version)
    _set_progress(repo, job_id, 90)
    logger.info("知识单元发布成功：job_id=%s unit_id=%s chunk_id=%s" % (job_id, unit_id, chunk_id), extra=extra)
    # 7) 图谱支路（best-effort，仅 graph.enabled=true 执行）：发布置已发布后抽取实体/关系写图；
    #    幂等；任何失败只记日志，绝不改变发布状态与任务状态
    try:
        kg_pipeline.ingest_unit_graph(
            {
                "unit_id": unit_id,
                "chunk_id": chunk_id,
                "content": content,
                "source_material_id": material_id,
                "source_material_version": version,
                "title": str(unit.get("title") or ""),
            },
            material={"material_id": material_id, "version": version, "tenant": tenant, "acl": acl},
            settings=get_settings(),
        )
    except Exception as exc:
        # 双保险：kg_pipeline 内部已兜底，这里确保任何异常都不影响发布任务
        logger.warning("图谱写入异常（忽略）：unit_id=%s（%s）" % (unit_id, type(exc).__name__))


def _cleanup_unit(job: dict, repo: Any, unit: dict) -> None:
    """下架清理（§5.5）：按 chunk_id 删除 Milvus 向量行并清理缓存；单元保持已下架。

    幂等：chunk_id 为空（从未成功发布）直接成功；删除不存在的行视为成功。
    """
    job_id = str(job.get("job_id") or "")
    unit_id = str(unit.get("unit_id") or "")
    material_id = str(unit.get("source_material_id") or "")
    chunk_id = unit.get("chunk_id")
    extra = {"material_id": material_id or "-", "unit_id": unit_id or "-"}
    if not chunk_id:
        # 无可清理向量：幂等成功
        logger.info("清理任务幂等跳过（chunk_id 为空）：job_id=%s unit_id=%s" % (job_id, unit_id), extra=extra)
        # 下架清理同样兜底删除该单元图数据（best-effort；曾发布过的单元必有 chunk_id，这里仅防御）
        _safe_delete_unit_graph(unit_id)
        return
    _set_progress(repo, job_id, 50)
    # 按 chunk_id 删除向量（不存在视为成功，幂等；失败抛 BizError(5005) 由 execute_job 置失败）
    get_vector_store().delete_by_chunk_id(str(chunk_id))
    # 清理缓存（单元保持已下架，保留记录与 chunk_id/published_at）
    invalidate_all_tags(unit_id)
    invalidate_all_tags(str(chunk_id))
    invalidate_all_tags(material_id)
    version = str(unit.get("source_material_version") or "")
    if version:
        invalidate_all_tags(version)
    _set_progress(repo, job_id, 90)
    # 图谱支路：下架清理后按 unit_id 删除图数据（best-effort，失败只记日志不阻塞主流程）
    _safe_delete_unit_graph(unit_id)


def _safe_delete_unit_graph(unit_id: str) -> None:
    """下架/清理时删除图数据的兜底包装：任何异常只记日志，绝不阻塞主流程、不改任务状态。"""
    try:
        kg_pipeline.delete_unit_graph(unit_id, settings=get_settings())
    except Exception as exc:
        logger.warning("图谱删除异常（忽略）：unit_id=%s（%s）" % (unit_id, type(exc).__name__))


__all__ = [
    "JobError",
    "submit_parse_job",
    "submit_index_job",
    "submit_cleanup_job",
    "run_worker_loop",
    "execute_job",
]
