# -*- coding: utf-8 -*-
"""SQLite 业务库仓储（模块 8 · 基础设施层）。

职责（模块 8 SPEC §5.1 / §5.5）：
  - 建表（KnowledgeCategory、TravelMaterial、Section、KnowledgeUnit、ImportJob、
    MissedQuestion）与索引/唯一约束；
  - 五类分类预置（transport/attraction/route/food/hotel），幂等；
  - 提供各模块调用的仓储方法（SQL 只允许出现在本文件）；
  - 业务实体不做物理删除（总纲 D10，is_deleted 仅预留）；
  - 时间统一 ISO 8601（+08:00），布尔存 0/1，数组/对象字段存 JSON 文本。

依赖注入（模块 8 SPEC §5.2/§5.5、模块 9 T7）：
  本模块提供模块级单例与注入口，供模块 9 评测 `--persist=false` 时替换为内存
  捕获器/假实现（收集 Trace/QaRecord/MissedQuestion 而不写正式库）：
      from rag.infra.biz_repo import get_biz_repo, set_biz_repo
      set_biz_repo(MyFakeRepo())   # 注入假实现；传 None 恢复懒加载
"""
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from rag.infra.errors import (
    CODE_BIZ_DB_FAILED,
    CODE_MATERIAL_NOT_FOUND,
    CODE_UNIT_NOT_FOUND,
    BizError,
)
from rag.infra.auth import (
    ROLE_ADMIN,
    ROLES,
    USER_STATUS_ACTIVE,
    hash_password,
)

# 东八区时区（时间统一 ISO 8601 +08:00）
CST = timezone(timedelta(hours=8))

# 项目根目录（rag/infra/biz_repo.py → 上两级，与 rag/api/app.py 的 PROJECT_ROOT 口径一致）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 五类分类预置数据（模块 3 T1/T2 默认；顺序即 sort_order）
SEED_CATEGORIES = [
    ("cat_transport", "transport", "交通", "交通方式、线路与换乘说明", 1),
    ("cat_attraction", "attraction", "景点", "景点介绍、开放时间与游玩看点", 2),
    ("cat_route", "route", "线路", "多日游线路与行程安排", 3),
    ("cat_food", "food", "美食", "特色美食与推荐说明", 4),
    ("cat_hotel", "hotel", "酒店", "住宿区域与酒店选择说明", 5),
]

# JSON 字段（读时反序列化、写时序列化）
_JSON_FIELDS = {
    "acl", "title_path", "source_locator", "metadata", "acl_json",
}


def now_iso() -> str:
    """当前时间（ISO 8601，+08:00，秒级精度），用于审计字段。"""
    return datetime.now(CST).isoformat(timespec="seconds")


def _loads(value: Any) -> Any:
    """把数据库中的 JSON 文本反序列化（已是对象则原样返回；解析失败返回原值）。"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


def _dumps(value: Any) -> Any:
    """把对象/数组序列化为 JSON 文本（已经是字符串或 None 则原样返回）。"""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    """sqlite3.Row → dict，并对 JSON 字段做反序列化。"""
    if row is None:
        return None
    d = dict(row)
    for key in list(d.keys()):
        if key in _JSON_FIELDS:
            d[key] = _loads(d[key])
    return d


def _bool_int(value: Any) -> int:
    """把布尔值转为 0/1 存储。"""
    return 1 if value else 0


# ---------------------------------------------------------------------------
# 建表 SQL（与模块 8 SPEC §5.1 字段、约束、索引逐项对应）
# ---------------------------------------------------------------------------
SCHEMA_STATEMENTS = [
    # 知识分类
    """CREATE TABLE IF NOT EXISTS knowledge_category (
        category_id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        description TEXT,
        sort_order INTEGER
    )""",
    # 旅游资料（按 (material_id, version) 版本行；旧版本保留不删）
    """CREATE TABLE IF NOT EXISTS travel_material (
        material_id TEXT NOT NULL,
        version TEXT NOT NULL,
        title TEXT NOT NULL,
        category_code TEXT NOT NULL,
        description TEXT,
        source TEXT NOT NULL,
        file_name TEXT NOT NULL,
        file_format TEXT NOT NULL,
        file_size INTEGER,
        file_path TEXT,
        tenant TEXT NOT NULL DEFAULT 'default',
        acl TEXT NOT NULL DEFAULT '["public"]',
        parse_status TEXT NOT NULL,
        parse_error TEXT,
        parse_progress INTEGER,
        parsed_at TEXT,
        created_by TEXT,
        created_at TEXT,
        updated_by TEXT,
        updated_at TEXT,
        is_deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (material_id, version)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_material_id ON travel_material(material_id)",
    "CREATE INDEX IF NOT EXISTS idx_material_category ON travel_material(category_code)",
    "CREATE INDEX IF NOT EXISTS idx_material_parse_status ON travel_material(parse_status)",
    "CREATE INDEX IF NOT EXISTS idx_material_updated_at ON travel_material(updated_at)",
    # 章节
    """CREATE TABLE IF NOT EXISTS section (
        section_id TEXT PRIMARY KEY,
        doc_id TEXT NOT NULL,
        title_path TEXT NOT NULL,
        page INTEGER,
        text TEXT NOT NULL,
        seq_no INTEGER,
        source_material_version TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_section_doc_ver ON section(doc_id, source_material_version)",
    "CREATE INDEX IF NOT EXISTS idx_section_doc_seq ON section(doc_id, seq_no)",
    # 知识单元
    """CREATE TABLE IF NOT EXISTS knowledge_unit (
        unit_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        category_code TEXT NOT NULL,
        source_material_id TEXT NOT NULL,
        source_section_id TEXT,
        source_locator TEXT,
        source_material_version TEXT,
        publish_status TEXT NOT NULL,
        chunk_id TEXT UNIQUE,
        breadcrumb TEXT,
        metadata TEXT,
        published_at TEXT,
        created_by TEXT,
        created_at TEXT,
        updated_by TEXT,
        updated_at TEXT,
        is_deleted INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_unit_source ON knowledge_unit(source_material_id, source_material_version)",
    "CREATE INDEX IF NOT EXISTS idx_unit_publish_status ON knowledge_unit(publish_status)",
    "CREATE INDEX IF NOT EXISTS idx_unit_category ON knowledge_unit(category_code)",
    "CREATE INDEX IF NOT EXISTS idx_unit_updated_at ON knowledge_unit(updated_at)",
    # 导入任务（import_job）
    """CREATE TABLE IF NOT EXISTS import_job (
        job_id TEXT PRIMARY KEY,
        job_type TEXT NOT NULL,
        material_id TEXT NOT NULL,
        material_version TEXT NOT NULL,
        unit_id TEXT,
        status TEXT NOT NULL,
        progress INTEGER,
        error TEXT,
        started_at TEXT,
        finished_at TEXT,
        elapsed_ms INTEGER,
        retry_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_job_status_created ON import_job(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_job_unit_status ON import_job(unit_id, job_type, status)",
    "CREATE INDEX IF NOT EXISTS idx_job_material ON import_job(material_id, material_version, job_type)",
    # 未命中问题
    """CREATE TABLE IF NOT EXISTS missed_question (
        missed_id TEXT PRIMARY KEY,
        qa_record_id TEXT NOT NULL,
        question TEXT NOT NULL,
        reason_type TEXT,
        missing_info TEXT,
        category_code TEXT,
        asked_at TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_missed_qa_record ON missed_question(qa_record_id)",
    "CREATE INDEX IF NOT EXISTS idx_missed_asked_at ON missed_question(asked_at)",
    # 管理端账号（AppUser 表，管理端登录扩展；username 唯一）
    """CREATE TABLE IF NOT EXISTS app_user (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        salt TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'admin',
        tenant_id TEXT NOT NULL DEFAULT 'default',
        acl_json TEXT NOT NULL DEFAULT '["public"]',
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_app_user_username ON app_user(username)",
    # 管理端会话（UserSession 表；只存 sha256(token) 摘要，不存明文 token）
    """CREATE TABLE IF NOT EXISTS user_session (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_user_session_user ON user_session(user_id)",
]

# 各表允许更新的字段白名单（防止调用方传入任意列名）
_UPDATABLE_MATERIAL_FIELDS = {
    "title", "category_code", "description", "source", "file_name", "file_format",
    "file_size", "file_path", "tenant", "acl", "parse_status", "parse_error",
    "parse_progress", "parsed_at", "updated_by", "updated_at", "is_deleted",
}
_UPDATABLE_UNIT_FIELDS = {
    "title", "content", "category_code", "source_material_id", "source_section_id",
    "source_locator", "source_material_version", "publish_status", "chunk_id",
    "breadcrumb", "metadata", "published_at", "updated_by", "updated_at", "is_deleted",
}
_UPDATABLE_JOB_FIELDS = {
    "status", "progress", "error", "started_at", "finished_at", "elapsed_ms",
    "retry_count", "updated_at",
}


class BizRepo:
    """SQLite 业务库仓储：封装连接、建表、预置与全部读写方法。"""

    def __init__(self, db_path: str):
        """初始化仓储。

        参数：
            db_path: SQLite 数据库文件路径（目录不存在时自动创建；":memory:" 用于单测）
        """
        self.db_path = db_path
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        # check_same_thread=False：允许跨线程复用连接（由本类内部锁保护单连接写操作）
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        # 开启外键约束（虽不建外键，保持默认一致性设置）与 WAL 提升并发读写
        if db_path != ":memory:":
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        """执行单条 SQL（加锁；SQLite 异常统一映射为 5002 业务库失败）。"""
        try:
            with self._lock:
                cur = self._conn.execute(sql, tuple(params))
                self._conn.commit()
                return cur
        except sqlite3.Error as exc:
            raise BizError(CODE_BIZ_DB_FAILED, "业务库操作失败：%s" % exc) from exc

    def _query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        """查询单行（加锁）。"""
        try:
            with self._lock:
                return self._conn.execute(sql, tuple(params)).fetchone()
        except sqlite3.Error as exc:
            raise BizError(CODE_BIZ_DB_FAILED, "业务库查询失败：%s" % exc) from exc

    def _query_all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """查询多行（加锁）。"""
        try:
            with self._lock:
                return self._conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error as exc:
            raise BizError(CODE_BIZ_DB_FAILED, "业务库查询失败：%s" % exc) from exc

    def close(self) -> None:
        """关闭数据库连接。"""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 建表与预置
    # ------------------------------------------------------------------
    def init_schema(self) -> None:
        """建表与索引（CREATE TABLE IF NOT EXISTS，幂等）。"""
        with self._lock:
            try:
                for stmt in SCHEMA_STATEMENTS:
                    self._conn.execute(stmt)
                self._conn.commit()
            except sqlite3.Error as exc:
                raise BizError(CODE_BIZ_DB_FAILED, "建表失败：%s" % exc) from exc

    def seed_categories(self) -> int:
        """预置五类分类（INSERT OR IGNORE，幂等；重复调用不重复插入），返回本次新增条数。"""
        added = 0
        with self._lock:
            try:
                for cid, code, name, desc, order in SEED_CATEGORIES:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO knowledge_category(category_id, code, name, description, sort_order) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (cid, code, name, desc, order),
                    )
                    added += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                self._conn.commit()
            except sqlite3.Error as exc:
                raise BizError(CODE_BIZ_DB_FAILED, "分类预置失败：%s" % exc) from exc
        return added

    # ------------------------------------------------------------------
    # KnowledgeCategory
    # ------------------------------------------------------------------
    def list_categories(self) -> list[dict]:
        """列出全部分类（按 sort_order 升序）。"""
        rows = self._query_all("SELECT * FROM knowledge_category ORDER BY sort_order ASC, code ASC")
        return [dict(r) for r in rows]

    def get_category(self, code: str) -> Optional[dict]:
        """按分类编码读取分类（不存在返回 None）。"""
        row = self._query_one("SELECT * FROM knowledge_category WHERE code = ?", (code,))
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # TravelMaterial
    # ------------------------------------------------------------------
    def create_material(self, row: dict) -> dict:
        """新建一条资料版本行（缺省审计字段自动补齐：created_by/updated_by=system、parse_status=待解析）。"""
        data = dict(row)
        now = now_iso()
        data.setdefault("parse_status", "待解析")
        data.setdefault("tenant", "default")
        data.setdefault("acl", ["public"])
        data.setdefault("created_by", "system")
        data.setdefault("updated_by", "system")
        data.setdefault("created_at", now)
        data.setdefault("updated_at", now)
        data.setdefault("is_deleted", 0)
        cols = [
            "material_id", "version", "title", "category_code", "description", "source",
            "file_name", "file_format", "file_size", "file_path", "tenant", "acl",
            "parse_status", "parse_error", "parse_progress", "parsed_at",
            "created_by", "created_at", "updated_by", "updated_at", "is_deleted",
        ]
        values = []
        for c in cols:
            v = data.get(c)
            if c == "acl":
                v = _dumps(v if v is not None else ["public"])
            elif c == "is_deleted":
                v = _bool_int(v)
            values.append(v)
        self._execute(
            "INSERT INTO travel_material(%s) VALUES (%s)" % (", ".join(cols), ", ".join(["?"] * len(cols))),
            values,
        )
        return self.get_material(data["material_id"], data["version"])  # type: ignore[return-value]

    def get_material(self, material_id: str, version: Optional[str] = None) -> Optional[dict]:
        """读取资料；version 为空时取该资料的最新版本（按版本号数值比较）。"""
        if version is None:
            versions = self._query_all(
                "SELECT * FROM travel_material WHERE material_id = ? ORDER BY CAST(SUBSTR(version, 2) AS INTEGER) DESC",
                (material_id,),
            )
            if not versions:
                return None
            return _row_to_dict(versions[0])
        row = self._query_one(
            "SELECT * FROM travel_material WHERE material_id = ? AND version = ?", (material_id, version)
        )
        return _row_to_dict(row)

    def list_materials(
        self,
        filters: Optional[dict] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[dict], int]:
        """分页查询资料列表（按更新时间倒序），返回 (items, total)。

        filters 支持：name（title 模糊）、category_code、parse_status、updated_from、updated_to。
        列表默认只取每份资料的最新版本行（同一 material_id 只展示当前版本）。
        """
        filters = filters or {}
        where = ["is_deleted = 0"]
        params: list[Any] = []
        # 只保留每份资料的最新版本行：版本号数值最大的那一行
        where.append(
            "version = (SELECT version FROM travel_material t2 WHERE t2.material_id = travel_material.material_id "
            "ORDER BY CAST(SUBSTR(t2.version, 2) AS INTEGER) DESC LIMIT 1)"
        )
        if filters.get("name"):
            where.append("title LIKE ?")
            params.append("%%%s%%" % filters["name"])
        if filters.get("category_code"):
            where.append("category_code = ?")
            params.append(filters["category_code"])
        if filters.get("parse_status"):
            where.append("parse_status = ?")
            params.append(filters["parse_status"])
        if filters.get("updated_from"):
            where.append("updated_at >= ?")
            params.append(filters["updated_from"])
        if filters.get("updated_to"):
            where.append("updated_at <= ?")
            params.append(filters["updated_to"])
        # 管理端租户隔离：按 tenant 过滤资料（super_admin 不传该条件，看全部租户）
        if filters.get("tenant"):
            where.append("tenant = ?")
            params.append(str(filters["tenant"]))
        where_sql = " AND ".join(where)
        total_row = self._query_one("SELECT COUNT(*) AS c FROM travel_material WHERE " + where_sql, params)
        total = int(total_row["c"]) if total_row else 0
        offset = max(0, (int(page) - 1) * int(page_size))
        rows = self._query_all(
            "SELECT * FROM travel_material WHERE " + where_sql + " ORDER BY updated_at DESC, material_id ASC LIMIT ? OFFSET ?",
            params + [int(page_size), offset],
        )
        return [_row_to_dict(r) for r in rows], total  # type: ignore[misc]

    def update_material(self, material_id: str, version: str, fields: dict) -> Optional[dict]:
        """更新指定版本资料的字段（字段白名单过滤），返回更新后的记录；记录不存在返回 None。"""
        fields = {k: v for k, v in (fields or {}).items() if k in _UPDATABLE_MATERIAL_FIELDS}
        if not fields:
            return self.get_material(material_id, version)
        fields.setdefault("updated_at", now_iso())
        sets, params = [], []
        for k, v in fields.items():
            if k == "acl":
                v = _dumps(v)
            elif k == "is_deleted":
                v = _bool_int(v)
            sets.append("%s = ?" % k)
            params.append(v)
        params.extend([material_id, version])
        cur = self._execute(
            "UPDATE travel_material SET %s WHERE material_id = ? AND version = ?" % ", ".join(sets), params
        )
        if cur.rowcount == 0:
            return None
        return self.get_material(material_id, version)

    def next_version(self, material_id: str) -> str:
        """计算该资料的下一个版本号：无记录→v1；已有最大 vN → v(N+1)。"""
        rows = self._query_all("SELECT version FROM travel_material WHERE material_id = ?", (material_id,))
        max_n = 0
        for r in rows:
            v = str(r["version"] or "")
            if v.startswith("v") and v[1:].isdigit():
                max_n = max(max_n, int(v[1:]))
        return "v%d" % (max_n + 1)

    # ------------------------------------------------------------------
    # Section
    # ------------------------------------------------------------------
    def create_sections(self, sections: list[dict]) -> int:
        """批量写入章节（同一事务），返回写入条数。"""
        now = now_iso()
        count = 0
        with self._lock:
            try:
                for s in sections or []:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO section(section_id, doc_id, title_path, page, text, seq_no, "
                        "source_material_version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            s.get("section_id"), s.get("doc_id"), _dumps(s.get("title_path") or []),
                            s.get("page"), s.get("text", ""), s.get("seq_no"),
                            s.get("source_material_version"), s.get("created_at") or now,
                        ),
                    )
                    count += 1
                self._conn.commit()
            except sqlite3.Error as exc:
                self._conn.rollback()
                raise BizError(CODE_BIZ_DB_FAILED, "章节写入失败：%s" % exc) from exc
        return count

    def list_sections(self, doc_id: str, version: Optional[str] = None) -> list[dict]:
        """按资料（与可选版本）列出章节，按 seq_no 升序。"""
        if version is not None:
            rows = self._query_all(
                "SELECT * FROM section WHERE doc_id = ? AND source_material_version = ? ORDER BY seq_no ASC",
                (doc_id, version),
            )
        else:
            rows = self._query_all("SELECT * FROM section WHERE doc_id = ? ORDER BY seq_no ASC", (doc_id,))
        return [_row_to_dict(r) for r in rows]  # type: ignore[misc]

    def get_section(self, section_id: str) -> Optional[dict]:
        """按 section_id 读取章节。"""
        return _row_to_dict(self._query_one("SELECT * FROM section WHERE section_id = ?", (section_id,)))

    # ------------------------------------------------------------------
    # KnowledgeUnit
    # ------------------------------------------------------------------
    def create_units(self, units: list[dict]) -> int:
        """批量写入知识单元（同一事务），返回写入条数；默认 publish_status=待发布、chunk_id 为空。"""
        now = now_iso()
        count = 0
        with self._lock:
            try:
                for u in units or []:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO knowledge_unit(unit_id, title, content, category_code, "
                        "source_material_id, source_section_id, source_locator, source_material_version, "
                        "publish_status, chunk_id, breadcrumb, metadata, published_at, created_by, created_at, "
                        "updated_by, updated_at, is_deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            u.get("unit_id"), u.get("title", ""), u.get("content", ""), u.get("category_code"),
                            u.get("source_material_id"), u.get("source_section_id"),
                            _dumps(u.get("source_locator")), u.get("source_material_version"),
                            u.get("publish_status") or "待发布", u.get("chunk_id"),
                            u.get("breadcrumb"), _dumps(u.get("metadata")), u.get("published_at"),
                            u.get("created_by") or "system", u.get("created_at") or now,
                            u.get("updated_by") or "system", u.get("updated_at") or now,
                            _bool_int(u.get("is_deleted", 0)),
                        ),
                    )
                    count += 1
                self._conn.commit()
            except sqlite3.Error as exc:
                self._conn.rollback()
                raise BizError(CODE_BIZ_DB_FAILED, "知识单元写入失败：%s" % exc) from exc
        return count

    def get_unit(self, unit_id: str) -> Optional[dict]:
        """按 unit_id 读取知识单元。"""
        return _row_to_dict(self._query_one("SELECT * FROM knowledge_unit WHERE unit_id = ?", (unit_id,)))

    def get_unit_by_chunk_id(self, chunk_id: str) -> Optional[dict]:
        """按 chunk_id 读取知识单元（发布后才有 chunk_id）。"""
        if not chunk_id:
            return None
        return _row_to_dict(self._query_one("SELECT * FROM knowledge_unit WHERE chunk_id = ?", (chunk_id,)))

    def get_units_by_chunk_ids(self, chunk_ids: list[str]) -> list[dict]:
        """批量只读回查知识单元（供模块 7 Retriever 组装 Chunk 的 text/breadcrumb/metadata/doc_id）。"""
        ids = [c for c in (chunk_ids or []) if c]
        if not ids:
            return []
        placeholders = ", ".join(["?"] * len(ids))
        rows = self._query_all(
            "SELECT * FROM knowledge_unit WHERE chunk_id IN (%s)" % placeholders, ids
        )
        return [_row_to_dict(r) for r in rows]  # type: ignore[misc]

    def list_units(
        self,
        filters: Optional[dict] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[dict], int]:
        """分页查询知识单元列表（按更新时间倒序），返回 (items, total)。

        filters 支持：source_material_id、category_code、publish_status、keyword（title/content 模糊）。
        """
        filters = filters or {}
        where = ["is_deleted = 0"]
        params: list[Any] = []
        if filters.get("source_material_id"):
            where.append("source_material_id = ?")
            params.append(filters["source_material_id"])
        if filters.get("category_code"):
            where.append("category_code = ?")
            params.append(filters["category_code"])
        if filters.get("publish_status"):
            where.append("publish_status = ?")
            params.append(filters["publish_status"])
        if filters.get("keyword"):
            where.append("(title LIKE ? OR content LIKE ?)")
            kw = "%%%s%%" % filters["keyword"]
            params.extend([kw, kw])
        # 管理端租户隔离：知识单元按来源资料所属 tenant 过滤（super_admin 不传该条件，看全部租户）
        if filters.get("tenant"):
            where.append(
                "EXISTS (SELECT 1 FROM travel_material tm WHERE tm.material_id = knowledge_unit.source_material_id "
                "AND (tm.version = knowledge_unit.source_material_version "
                "OR knowledge_unit.source_material_version IS NULL OR knowledge_unit.source_material_version = '') "
                "AND tm.tenant = ?)"
            )
            params.append(str(filters["tenant"]))
        where_sql = " AND ".join(where)
        total_row = self._query_one("SELECT COUNT(*) AS c FROM knowledge_unit WHERE " + where_sql, params)
        total = int(total_row["c"]) if total_row else 0
        offset = max(0, (int(page) - 1) * int(page_size))
        rows = self._query_all(
            "SELECT * FROM knowledge_unit WHERE " + where_sql + " ORDER BY updated_at DESC, unit_id ASC LIMIT ? OFFSET ?",
            params + [int(page_size), offset],
        )
        return [_row_to_dict(r) for r in rows], total  # type: ignore[misc]

    def update_unit(self, unit_id: str, fields: dict) -> Optional[dict]:
        """更新知识单元字段（字段白名单过滤），返回更新后的记录；不存在返回 None。"""
        fields = {k: v for k, v in (fields or {}).items() if k in _UPDATABLE_UNIT_FIELDS}
        if not fields:
            return self.get_unit(unit_id)
        fields.setdefault("updated_at", now_iso())
        sets, params = [], []
        for k, v in fields.items():
            if k in ("source_locator", "metadata"):
                v = _dumps(v)
            elif k == "is_deleted":
                v = _bool_int(v)
            sets.append("%s = ?" % k)
            params.append(v)
        params.append(unit_id)
        cur = self._execute("UPDATE knowledge_unit SET %s WHERE unit_id = ?" % ", ".join(sets), params)
        if cur.rowcount == 0:
            return None
        return self.get_unit(unit_id)

    def count_units_by_material(self, material_id: str, version: Optional[str] = None) -> dict:
        """统计某资料（某版本）知识单元总数与各发布状态数量：{total, 待发布, 已发布, 已下架}。"""
        sql = "SELECT publish_status, COUNT(*) AS c FROM knowledge_unit WHERE source_material_id = ? AND is_deleted = 0"
        params: list[Any] = [material_id]
        if version is not None:
            sql += " AND source_material_version = ?"
            params.append(version)
        sql += " GROUP BY publish_status"
        result = {"total": 0, "待发布": 0, "已发布": 0, "已下架": 0}
        for r in self._query_all(sql, params):
            status = r["publish_status"]
            cnt = int(r["c"])
            result["total"] += cnt
            if status in result:
                result[status] += cnt
        return result

    def list_units_by_material(self, material_id: str, version: Optional[str] = None, limit: int = 50) -> list[dict]:
        """列出某资料（某版本）的知识单元（最多 limit 条，按单元编号升序）。"""
        sql = "SELECT * FROM knowledge_unit WHERE source_material_id = ? AND is_deleted = 0"
        params: list[Any] = [material_id]
        if version is not None:
            sql += " AND source_material_version = ?"
            params.append(version)
        sql += " ORDER BY unit_id ASC LIMIT ?"
        params.append(int(limit))
        return [_row_to_dict(r) for r in self._query_all(sql, params)]  # type: ignore[misc]

    # ------------------------------------------------------------------
    # ImportJob
    # ------------------------------------------------------------------
    def create_job(self, job: dict) -> dict:
        """新建导入任务（默认 status=待执行、progress=0、retry_count=0、created_at=now）。"""
        data = dict(job)
        now = now_iso()
        data.setdefault("status", "待执行")
        data.setdefault("progress", 0)
        data.setdefault("retry_count", 0)
        data.setdefault("created_at", now)
        data.setdefault("updated_at", now)
        cols = [
            "job_id", "job_type", "material_id", "material_version", "unit_id", "status",
            "progress", "error", "started_at", "finished_at", "elapsed_ms", "retry_count",
            "created_at", "updated_at",
        ]
        self._execute(
            "INSERT INTO import_job(%s) VALUES (%s)" % (", ".join(cols), ", ".join(["?"] * len(cols))),
            [data.get(c) for c in cols],
        )
        return self.get_job(data["job_id"])  # type: ignore[return-value]

    def get_job(self, job_id: str) -> Optional[dict]:
        """按 job_id 读取任务。"""
        row = self._query_one("SELECT * FROM import_job WHERE job_id = ?", (job_id,))
        return dict(row) if row else None

    def latest_job(self, material_id: str, version: Optional[str], job_type: Optional[str]) -> Optional[dict]:
        """取某资料（某版本）某类型的最新一条任务（按 created_at 倒序）。"""
        return self._latest_job_by("material_id = ?", (material_id,), version, job_type)

    def latest_index_job(self, unit_id: str) -> Optional[dict]:
        """取某知识单元最近一条 job_type=index 的任务（按 created_at 倒序）。"""
        return self._latest_job_by("unit_id = ?", (unit_id,), None, "index")

    def _latest_job_by(self, where: str, params: tuple, version: Optional[str], job_type: Optional[str]) -> Optional[dict]:
        """内部工具：按条件取最新任务。"""
        sql = "SELECT * FROM import_job WHERE " + where
        p = list(params)
        if version is not None:
            sql += " AND material_version = ?"
            p.append(version)
        if job_type is not None:
            sql += " AND job_type = ?"
            p.append(job_type)
        sql += " ORDER BY created_at DESC, job_id DESC LIMIT 1"
        row = self._query_one(sql, p)
        return dict(row) if row else None

    def has_active_index_job(self, unit_id: str) -> bool:
        """判断该知识单元是否存在待执行/执行中的 index 任务（模块 2 发布防重 3004 依据）。"""
        row = self._query_one(
            "SELECT COUNT(*) AS c FROM import_job WHERE unit_id = ? AND job_type = 'index' AND status IN ('待执行', '执行中')",
            (unit_id,),
        )
        return bool(row and int(row["c"]) > 0)

    def poll_next_job(self, now: Optional[str] = None) -> Optional[dict]:
        """Worker 取任务：取最早创建的待执行任务，并在同一事务内原子置为执行中 + started_at。

        返回取到的任务记录（已更新为执行中）；无任务返回 None。
        """
        ts = now or now_iso()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT * FROM import_job WHERE status = '待执行' ORDER BY created_at ASC, job_id ASC LIMIT 1"
                ).fetchone()
                if row is None:
                    self._conn.commit()
                    return None
                job_id = row["job_id"]
                cur = self._conn.execute(
                    "UPDATE import_job SET status = '执行中', started_at = ?, updated_at = ? "
                    "WHERE job_id = ? AND status = '待执行'",
                    (ts, ts, job_id),
                )
                if cur.rowcount == 0:
                    # 极端并发下任务已被其他 Worker 取走：回滚后返回 None（调用方下一轮重试）
                    self._conn.rollback()
                    return None
                self._conn.commit()
                updated = self._conn.execute("SELECT * FROM import_job WHERE job_id = ?", (job_id,)).fetchone()
                return dict(updated) if updated else None
            except sqlite3.Error as exc:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                raise BizError(CODE_BIZ_DB_FAILED, "任务取用失败：%s" % exc) from exc

    def update_job(self, job_id: str, fields: dict) -> Optional[dict]:
        """更新任务字段（字段白名单过滤；未传 updated_at 时自动补当前时间）。"""
        fields = {k: v for k, v in (fields or {}).items() if k in _UPDATABLE_JOB_FIELDS}
        if not fields:
            return self.get_job(job_id)
        fields.setdefault("updated_at", now_iso())
        sets, params = [], []
        for k, v in fields.items():
            sets.append("%s = ?" % k)
            params.append(v)
        params.append(job_id)
        cur = self._execute("UPDATE import_job SET %s WHERE job_id = ?" % ", ".join(sets), params)
        if cur.rowcount == 0:
            return None
        return self.get_job(job_id)

    def fail_orphan_jobs(self, timeout_sec: int = 300, now: Optional[str] = None) -> int:
        """处理孤儿任务：把执行中且 started_at 超过阈值（默认 300 秒）的任务置为失败，返回处理条数。"""
        ts = now or now_iso()
        try:
            cutoff = datetime.fromisoformat(ts) - timedelta(seconds=int(timeout_sec))
        except Exception:
            cutoff = datetime.now(CST) - timedelta(seconds=int(timeout_sec))
        cutoff_iso = cutoff.isoformat(timespec="seconds")
        rows = self._query_all(
            "SELECT job_id, started_at FROM import_job WHERE status = '执行中' AND started_at IS NOT NULL AND started_at < ?",
            (cutoff_iso,),
        )
        count = 0
        for r in rows:
            # 计算耗时（毫秒），用于 elapsed_ms
            elapsed = None
            try:
                start_dt = datetime.fromisoformat(r["started_at"])
                elapsed = max(0, int((datetime.fromisoformat(ts) - start_dt).total_seconds() * 1000))
            except Exception:
                elapsed = None
            self._execute(
                "UPDATE import_job SET status = '失败', error = ?, finished_at = ?, elapsed_ms = COALESCE(?, elapsed_ms), "
                "updated_at = ? WHERE job_id = ? AND status = '执行中'",
                ("任务执行超时/Worker 重启中断", ts, elapsed, ts, r["job_id"]),
            )
            count += 1
        return count

    # ------------------------------------------------------------------
    # MissedQuestion
    # ------------------------------------------------------------------
    def create_missed_question(self, row: dict) -> dict:
        """写入一条未命中问题记录（只落库，不做管理页面/HTTP 接口）。"""
        data = dict(row)
        now = now_iso()
        data.setdefault("reason_type", "资料不足")
        data.setdefault("created_at", now)
        data.setdefault("asked_at", data.get("created_at"))
        cols = [
            "missed_id", "qa_record_id", "question", "reason_type", "missing_info",
            "category_code", "asked_at", "created_at",
        ]
        self._execute(
            "INSERT INTO missed_question(%s) VALUES (%s)" % (", ".join(cols), ", ".join(["?"] * len(cols))),
            [data.get(c) for c in cols],
        )
        row_db = self._query_one("SELECT * FROM missed_question WHERE missed_id = ?", (data["missed_id"],))
        return dict(row_db) if row_db else data

    def list_missed_questions(self, filters: Optional[dict] = None) -> list[dict]:
        """列出未命中问题（仅内部/评测使用；支持按 qa_record_id、category_code、reason_type 过滤）。"""
        filters = filters or {}
        where, params = [], []
        for key in ("qa_record_id", "category_code", "reason_type"):
            if filters.get(key):
                where.append("%s = ?" % key)
                params.append(filters[key])
        sql = "SELECT * FROM missed_question"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC"
        return [dict(r) for r in self._query_all(sql, params)]

    # ------------------------------------------------------------------
    # AppUser / UserSession（管理端账号与会话：管理端登录 + 两级角色 + 租户隔离）
    # ------------------------------------------------------------------
    def create_user(self, username: str, password: str, role: str = ROLE_ADMIN,
                    tenant_id: str = "default", acl: Optional[list] = None) -> dict:
        """创建管理端账号：密码用 PBKDF2-HMAC-SHA256 + 随机盐哈希后入库，返回用户记录（不含明文密码）。

        参数：
            username: 登录名（唯一；去首尾空格后非空）
            password: 明文密码（只在本方法内哈希，不落库）
            role: 角色，仅 super_admin / admin
            tenant_id: 所属租户（默认 default）
            acl: 可访问的 acl 标签列表（默认 ["public"]）
        异常：
            ValueError: 参数非法（用户名为空/密码为空/角色非法）
            BizError(5002): 业务库写入失败（如用户名重复触发唯一约束）
        """
        name = str(username or "").strip()
        if not name:
            raise ValueError("用户名不能为空")
        if not str(password or ""):
            raise ValueError("密码不能为空")
        role_text = str(role or ROLE_ADMIN).strip()
        if role_text not in ROLES:
            raise ValueError("角色仅支持 super_admin / admin")
        tenant_text = str(tenant_id or "default").strip() or "default"
        acl_list = [str(x) for x in (acl or ["public"]) if str(x)] or ["public"]
        password_hash, salt = hash_password(password)
        user_id = "user_" + os.urandom(8).hex()
        now = now_iso()
        self._execute(
            "INSERT INTO app_user(id, username, password_hash, salt, role, tenant_id, acl_json, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, name, password_hash, salt, role_text, tenant_text,
             _dumps(acl_list), USER_STATUS_ACTIVE, now),
        )
        return self.get_user_by_id(user_id)  # type: ignore[return-value]

    def get_user_by_id(self, user_id: str) -> Optional[dict]:
        """按 id 读取管理端账号（含 password_hash / salt，仅内部鉴权使用；对外应经 public_user 过滤）。"""
        row = self._query_one("SELECT * FROM app_user WHERE id = ?", (str(user_id or ""),))
        return _row_to_dict(row)

    def get_user_by_username(self, username: str) -> Optional[dict]:
        """按用户名读取管理端账号（登录校验用；不存在返回 None）。"""
        row = self._query_one("SELECT * FROM app_user WHERE username = ?", (str(username or "").strip(),))
        return _row_to_dict(row)

    def list_users(self) -> list[dict]:
        """列出全部分管理端账号（按创建时间升序；只读）。"""
        rows = self._query_all("SELECT * FROM app_user ORDER BY created_at ASC, username ASC")
        return [_row_to_dict(r) for r in rows]  # type: ignore[misc]

    def create_session(self, token_hash: str, user_id: str, created_at: str, expires_at: str) -> dict:
        """写入一条管理端会话记录（只存 sha256(token) 摘要，不存明文 token）。"""
        self._execute(
            "INSERT INTO user_session(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (str(token_hash), str(user_id), str(created_at), str(expires_at)),
        )
        return {"token_hash": str(token_hash), "user_id": str(user_id),
                "created_at": str(created_at), "expires_at": str(expires_at)}

    def get_session(self, token_hash: str) -> Optional[dict]:
        """按 token 摘要读取会话（不存在返回 None）。"""
        row = self._query_one("SELECT * FROM user_session WHERE token_hash = ?", (str(token_hash or ""),))
        return dict(row) if row else None

    def delete_session(self, token_hash: str) -> int:
        """删除指定会话（登出）；返回删除条数。"""
        cur = self._execute("DELETE FROM user_session WHERE token_hash = ?", (str(token_hash or ""),))
        return int(cur.rowcount or 0)

    def delete_expired_sessions(self, now: Optional[str] = None) -> int:
        """清理已过期会话（expires_at < 当前时间），返回清理条数（惰性清理，不影响鉴权正确性）。"""
        ts = now or now_iso()
        cur = self._execute("DELETE FROM user_session WHERE expires_at < ?", (ts,))
        return int(cur.rowcount or 0)

    def delete_user_sessions(self, user_id: str) -> int:
        """删除某用户的全部会话（账号停用/重置密码时清理），返回删除条数。"""
        cur = self._execute("DELETE FROM user_session WHERE user_id = ?", (str(user_id or ""),))
        return int(cur.rowcount or 0)


# ---------------------------------------------------------------------------
# 模块级单例与注入口（依赖注入：模块 9 评测可替换为内存捕获器/假实现）
# ---------------------------------------------------------------------------
_repo: Optional[BizRepo] = None
_repo_lock = threading.Lock()


def resolve_db_path(path: Optional[str]) -> str:
    """解析 SQLite 路径：相对路径按项目根目录解析（不依赖当前工作目录）。"""
    raw = str(path or "data/app.db")
    if not os.path.isabs(raw):
        raw = os.path.join(PROJECT_ROOT, raw)
    return raw


def get_biz_repo() -> BizRepo:
    """获取模块级业务库仓储实例（未初始化时按当前配置 sqlite.path 懒加载并建表预置）。

    sqlite.path 为相对路径时按项目根目录解析（与 rag/api/app.py 的 PROJECT_ROOT 口径一致）。
    """
    global _repo
    if _repo is None:
        with _repo_lock:
            if _repo is None:
                from rag.infra.config import get_settings

                path = resolve_db_path(get_settings().get("sqlite.path"))
                repo = BizRepo(path)
                repo.init_schema()
                repo.seed_categories()
                _repo = repo
    return _repo


def set_biz_repo(repo: Optional[Any]) -> None:
    """注入/替换业务库仓储（依赖注入入口；模块 9 评测可传入内存捕获器/假实现；None 恢复懒加载）。"""
    global _repo
    _repo = repo


def reset_biz_repo_for_tests() -> None:
    """重置单例（仅供单测使用）。"""
    global _repo
    if isinstance(_repo, BizRepo):
        _repo.close()
    _repo = None


__all__ = [
    "CST",
    "PROJECT_ROOT",
    "SEED_CATEGORIES",
    "SCHEMA_STATEMENTS",
    "now_iso",
    "resolve_db_path",
    "BizRepo",
    "get_biz_repo",
    "set_biz_repo",
    "reset_biz_repo_for_tests",
]
