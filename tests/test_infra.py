# -*- coding: utf-8 -*-
"""基础设施层单测（模块 8 · tests/test_infra.py）。

不连真实 Milvus / MongoDB / MinIO / LLM API：全部用临时 SQLite 文件、假客户端/桩。
覆盖：
  - config 优先级（环境变量 > .env > yaml > 默认）与缺必填报错（不打印密钥）；
  - logging 格式/按天滚动/脱敏（不打印密钥）；
  - cache LRU、三类键口径、失效、限流计数（5 次/分钟，第 6 次拒绝）；
  - biz_repo 全部方法（建表、五类预置幂等、poll_next_job 原子置执行中、fail_orphan_jobs、
    get_units_by_chunk_ids 等）；
  - object_store 路径遍历拒绝与对象键格式（假 MinIO 客户端）；
  - doc_store / vector_store / 三个网关用桩验证参数、过滤表达式与 GatewayError；
  - vector_store.search_* 只返回 Milvus 行字段 + score，不返回 text/breadcrumb/metadata。
"""
import io
import json
import logging
import os
import time

import pytest

from rag.infra import cache as cache_mod
from rag.infra import config as config_mod
from rag.infra import logging as log_mod
from rag.infra.biz_repo import BizRepo, SEED_CATEGORIES, get_biz_repo, now_iso, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.cache import (
    CACHE_CHUNK_EMBED,
    CACHE_QUERY_EMBED,
    CACHE_QUERY_RESULT,
    LRUCache,
    RateLimiter,
    build_chunk_embed_key,
    build_query_embed_key,
    build_query_result_key,
    get_cache,
    hit_rate_limit,
    init_cache,
    normalize_question,
    reset_for_tests,
)
from rag.infra.config import ConfigError, Settings, env_name, load_settings
from rag.infra.doc_store import MongoDocStore, get_doc_store, reset_doc_store_for_tests, set_doc_store
from rag.infra.embedding_gateway import EmbeddingGateway
from rag.infra.errors import ERROR_TABLE, GatewayError, BizError
from rag.infra.llm_gateway import LLMGateway
from rag.infra.object_store import MinioObjectStore, build_object_key, sanitize_filename, validate_object_key
from rag.infra.rerank_gateway import RerankGateway
from rag.infra.vector_store import (
    DEFAULT_FILTER_EXPR,
    MilvusVectorStore,
    ROW_FIELDS,
    SEARCH_OUTPUT_FIELDS,
    build_filter_expr,
)


# ======================================================================
# config
# ======================================================================
def test_config_priority_env_over_dotenv_over_yaml_over_default(tmp_path):
    """优先级：环境变量 > .env > config.yaml > 默认值。"""
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        "qa:\n  question_max_length: 500\nretrieval:\n  top_n: 7\nserver:\n  port: 8100\n",
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("QA_QUESTION_MAX_LENGTH=600\nSERVER_PORT=8200\n", encoding="utf-8")
    # 环境变量里同时给 QA_QUESTION_MAX_LENGTH（最高优先级）与只用 .env 的 SERVER_PORT
    settings = load_settings(
        config_path=str(yaml_path),
        env_path=str(env_path),
        environ={"QA_QUESTION_MAX_LENGTH": "700"},
    )
    assert settings.get("qa.question_max_length") == 700   # 环境变量胜出
    assert settings.get("server.port") == 8200             # .env 覆盖 yaml
    assert settings.get("retrieval.top_n") == 7            # yaml 覆盖默认值
    assert settings.get("retrieval.k_per_lane") == 20      # 默认值
    # 类型转换
    assert isinstance(settings.get("qa.question_max_length"), int)
    assert settings.get_bool("rerank.enabled") is False
    assert settings.get_float("abstain.threshold") == 0.25
    assert settings.get_list("eval.top_k_list") == [5, 20]
    # 没有 yaml/.env 时候使用默认值
    default_settings = load_settings(config_path=str(tmp_path / "missing.yaml"),
                                     env_path=str(tmp_path / "missing.env"), environ={})
    assert default_settings.get("server.host") == "127.0.0.1"
    assert default_settings.get("server.port") == 8000
    assert default_settings.get("cache.capacity") == 512
    assert default_settings.get("abstain.score_source") == "dense_max"
    assert default_settings.get("eval.top_k_list") == [5, 20]
    assert default_settings.get("eval.sample_ratio") == 1.0
    # eval.judge_model 为空时回退 llm.model
    s2 = Settings({"llm.model": "deepseek-chat", "eval.judge_model": ""})
    assert s2.get("eval.judge_model") == "deepseek-chat"
    assert env_name("llm.api_key") == "LLM_API_KEY"


def test_config_validate_missing_required_does_not_print_secret():
    """缺必填项抛 ConfigError，消息只含键名、不打印密钥值。"""
    settings = Settings({"llm.api_key": ""})
    with pytest.raises(ConfigError) as excinfo:
        settings.validate(require_llm=True)
    msg = str(excinfo.value)
    assert "LLM_API_KEY" in msg or "llm.api_key" in msg
    assert "minio.access_key" in msg or "MINIO_ACCESS_KEY" in msg
    # 填上全部必填后校验通过
    ok = Settings({
        "sqlite.path": "data/app.db",
        "mongodb.uri": "mongodb://127.0.0.1:27017",
        "milvus.uri": "http://127.0.0.1:19530",
        "minio.endpoint": "127.0.0.1:9000",
        "minio.access_key": "ak-secret-value",
        "minio.secret_key": "sk-secret-value",
        "llm.model": "m",
        "llm.api_key": "sk-llm-secret-value",
    })
    ok.validate(require_llm=True)
    # 脱敏输出不包含真实密钥
    masked = ok.as_dict(mask_secrets=True)
    assert masked["llm.api_key"] == "***"
    assert masked["minio.secret_key"] == "***"
    assert "sk-llm-secret-value" not in json.dumps(masked, ensure_ascii=False)


def test_config_defaults_cover_spec_table():
    """配置项默认值与模块 8 SPEC §4.4 总表一致（抽检关键项）。"""
    s = Settings()
    assert s.get("qa.question_max_length") == 1000
    assert s.get("qa.rate_limit_per_minute") == 5
    assert s.get("retrieval.k_per_lane") == 20
    assert s.get("retrieval.top_n") == 5
    assert s.get("retrieval.token_budget") == 4000
    assert s.get("retrieval.rrf_k") == 60
    assert s.get_bool("rewrite.enabled") is False
    assert s.get_bool("rerank.enabled") is False
    assert s.get_float("abstain.threshold") == 0.25
    assert s.get("abstain.score_source") == "dense_max"
    assert s.get("worker.poll_interval_sec") == 2
    assert s.get("worker.concurrency") == 1
    assert s.get("worker.orphan_timeout_sec") == 300
    assert s.get("material.allow_pdf") is False
    assert s.get("material.max_file_size_mb") == 10
    assert s.get("milvus.collection") == "travel_kb_chunks"
    assert s.get("llm.max_concurrency") == 5
    assert s.get("rerank.timeout") == 10
    assert s.get("logging.keep_days") == 7
    assert s.get("logging.path") == "data/logs/app.log"
    assert s.get("eval.judge_temperature") == 0
    assert s.get("eval.concurrency") == 1


# ======================================================================
# logging
# ======================================================================
def test_logging_format_rolling_and_no_secret(tmp_path):
    """日志格式为 `时间 | 级别 | 模块 | trace_id/material_id/unit_id | 内容`，按天滚动，不打印密钥。"""
    log_mod.reset_logging_for_tests()
    log_file = tmp_path / "logs" / "app.log"
    root = log_mod.setup_logging(log_path=str(log_file), level="INFO", keep_days=7, module_name="api")
    # 文件 handler 应为按天滚动（TimedRotatingFileHandler）且保留 7 天
    file_handlers = [h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler)]
    assert len(file_handlers) == 1
    assert file_handlers[0].backupCount == 7
    assert file_handlers[0].when == "MIDNIGHT"

    log = log_mod.get_logger("api")
    log.info("任务完成", extra={"trace_id": "trc_1", "material_id": "mat_1", "unit_id": "-"})
    log.warning("解析失败 api_key=sk-abcdef1234567890 secret_key=topsecret")
    for h in root.handlers:
        h.flush()
    content = log_file.read_text(encoding="utf-8")
    lines = [ln for ln in content.splitlines() if ln.strip()]
    assert lines, "日志文件应有内容"
    parts = lines[0].split(" | ")
    assert len(parts) == 5, lines[0]
    assert parts[1] == "INFO"
    assert parts[2] == "api"
    assert parts[3] == "trc_1/mat_1/-"
    assert parts[4] == "任务完成"
    full = "\n".join(lines)
    assert "sk-abcdef1234567890" not in full
    assert "topsecret" not in full
    # 重复初始化不重复挂 handler
    handlers_before = len(root.handlers)
    log_mod.setup_logging(log_path=str(log_file))
    assert len(root.handlers) == handlers_before
    log_mod.reset_logging_for_tests()


def test_logging_mask_secrets():
    """脱敏函数覆盖常见密钥写法。"""
    text = "Bearer sk-1234567890abcdef api_key=abc123 password: hunter2"
    masked = log_mod.mask_secrets(text)
    assert "sk-1234567890abcdef" not in masked
    assert "abc123" not in masked
    assert "hunter2" not in masked


# ======================================================================
# cache / rate limiter
# ======================================================================
def test_cache_lru_capacity_and_keys():
    """LRU 容量淘汰、三类缓存键口径。"""
    c = LRUCache(capacity=2)
    c.set("a", 1)
    c.set("b", 2)
    assert c.get("a") == 1  # a 变成最近使用
    c.set("c", 3)           # 淘汰 b
    assert c.get("b") is None
    assert c.get("a") == 1 and c.get("c") == 3
    # 禁用时全部未命中
    disabled = LRUCache(capacity=2, enabled=False)
    disabled.set("a", 1)
    assert disabled.get("a") is None
    # 键口径
    k1 = build_query_result_key("default", ["public"], "snap1", "1.0", "  浦东机场   怎么去外滩 ")
    assert k1 == "default|public|snap1|1.0|浦东机场 怎么去外滩"
    assert normalize_question("  a   b ") == "a b"
    assert build_query_embed_key(" 问题 ", "1.0") == "问题|1.0"
    assert build_chunk_embed_key("chk_1", "1.0") == "chk_1|1.0"


def test_cache_three_kinds_init_invalidate():
    """三类缓存独立实例、按 tag 失效（发布/下架/重传/模型版本变更）。"""
    reset_for_tests()
    init_cache(capacity=8, enabled=True)
    q = get_cache(CACHE_QUERY_RESULT)
    qe = get_cache(CACHE_QUERY_EMBED)
    ce = get_cache(CACHE_CHUNK_EMBED)
    q.set("default|public|snap1|1.0|问题A", {"answer": "x"})
    qe.set("问题A|1.0", [0.1])
    ce.set("chk_1|1.0", [0.2])
    assert q.get("default|public|snap1|1.0|问题A") == {"answer": "x"}
    assert len(q) == 1 and len(qe) == 1 and len(ce) == 1
    # 按 chunk_id 失效只清块嵌入缓存中的条目
    assert ce.invalidate("chk_1") == 1
    assert ce.get("chk_1|1.0") is None
    assert q.get("default|public|snap1|1.0|问题A") is not None
    # clear
    q.clear()
    assert len(q) == 0
    reset_for_tests()


def test_rate_limit_five_per_minute():
    """限流计数：5 次/分钟——前 5 次通过，第 6 次拒绝；窗口过期后恢复。"""
    clock = {"t": 1000.0}
    limiter = RateLimiter(window_sec=60, clock=lambda: clock["t"])
    results = [limiter.hit("rate:1.2.3.4:/api/qa/ask", 5) for _ in range(7)]
    assert results[:5] == [True] * 5
    assert results[5] is False and results[6] is False
    assert limiter.remaining("rate:1.2.3.4:/api/qa/ask", 5) == 0
    clock["t"] += 61  # 进入下一个固定窗口
    assert limiter.hit("rate:1.2.3.4:/api/qa/ask", 5) is True
    # 不同 key 互不影响
    assert limiter.hit("rate:5.6.7.8:/api/qa/ask", 5) is True
    # 模块级入口
    reset_for_tests()
    assert all(hit_rate_limit("rate:x:/api/qa/ask", 5) for _ in range(5))
    assert hit_rate_limit("rate:x:/api/qa/ask", 5) is False
    reset_for_tests()


# ======================================================================
# biz_repo
# ======================================================================
@pytest.fixture()
def repo(tmp_path):
    """临时 SQLite 文件上的仓储（建表 + 五类预置）。"""
    r = BizRepo(str(tmp_path / "app.db"))
    r.init_schema()
    r.seed_categories()
    yield r
    r.close()


def test_biz_repo_schema_and_seed_idempotent(repo):
    """建 6 张表、索引/唯一约束存在；五类分类预置幂等。"""
    names = {r["name"] for r in repo._query_all("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("knowledge_category", "travel_material", "section", "knowledge_unit", "import_job", "missed_question"):
        assert table in names
    indexes = {r["name"] for r in repo._query_all("SELECT name FROM sqlite_master WHERE type='index'")}
    for idx in ("idx_job_status_created", "idx_job_unit_status", "idx_unit_source", "idx_missed_qa_record"):
        assert idx in indexes
    cats = repo.list_categories()
    assert [c["code"] for c in cats] == ["transport", "attraction", "route", "food", "hotel"]
    assert [c["name"] for c in cats] == ["交通", "景点", "线路", "美食", "酒店"]
    assert [c["sort_order"] for c in cats] == [1, 2, 3, 4, 5]
    assert repo.get_category("transport")["name"] == "交通"
    assert repo.get_category("unknown") is None
    # 再次预置不重复插入
    assert repo.seed_categories() == 0
    assert len(repo.list_categories()) == 5
    assert len(SEED_CATEGORIES) == 5


def test_biz_repo_material_versions_and_list(repo):
    """资料版本行：主键 (material_id, version)、版本递增、列表只取最新版本、筛选分页。"""
    base = {
        "material_id": "mat_0001", "version": "v1", "title": "上海交通指南", "category_code": "transport",
        "description": "说明", "source": "upload/a.md", "file_name": "a.md", "file_format": ".md",
        "file_size": 12697, "file_path": "materials/transport/mat_0001/v1/a.md",
    }
    created = repo.create_material(base)
    assert created["parse_status"] == "待解析"
    assert created["tenant"] == "default" and created["acl"] == ["public"]
    assert created["created_by"] == "system"
    assert created["created_at"].startswith("20") and "+08:00" in created["created_at"]
    assert repo.next_version("mat_0001") == "v2"
    # 同 (material_id, version) 再插入应被主键约束拒绝
    with pytest.raises(BizError) as excinfo:
        repo.create_material(base)
    assert excinfo.value.code == 5002
    # v2 版本行
    v2 = dict(base, version="v2", file_size=20000)
    repo.create_material(v2)
    assert repo.get_material("mat_0001")["version"] == "v2"       # 默认取最新版本
    assert repo.get_material("mat_0001", "v1")["file_size"] == 12697
    assert repo.next_version("mat_0001") == "v3"
    # 更新字段（白名单过滤）
    updated = repo.update_material("mat_0001", "v1", {"parse_status": "解析完成", "parsed_at": now_iso(), "bogus": 1})
    assert updated["parse_status"] == "解析完成"
    assert repo.update_material("mat_0001", "v9", {"title": "x"}) is None
    # 列表：只列最新版本
    items, total = repo.list_materials({}, page=1, page_size=10)
    assert total == 1 and items[0]["version"] == "v2"
    # 另一份资料
    repo.create_material(dict(base, material_id="mat_0002", title="西湖景点介绍", category_code="attraction",
                              parse_status="解析失败", parse_error="文件编码无法识别"))
    items, total = repo.list_materials({"category_code": "attraction"})
    assert total == 1 and items[0]["material_id"] == "mat_0002"
    items, total = repo.list_materials({"name": "上海"})
    assert total == 1 and items[0]["material_id"] == "mat_0001"
    items, total = repo.list_materials({"parse_status": "解析失败"})
    assert total == 1 and items[0]["parse_error"] == "文件编码无法识别"
    items, total = repo.list_materials({"updated_from": "2099-01-01T00:00:00+08:00"})
    assert total == 0 and items == []
    items, total = repo.list_materials({}, page=2, page_size=1)
    assert total == 2 and len(items) == 1


def test_biz_repo_sections_units_and_chunk_lookup(repo):
    """章节/知识单元写入与读取；get_units_by_chunk_ids 批量回查；统计与按资料列出。"""
    repo.create_material({
        "material_id": "mat_0001", "version": "v1", "title": "上海交通指南", "category_code": "transport",
        "source": "s", "file_name": "a.md", "file_format": ".md",
    })
    n = repo.create_sections([
        {"section_id": "sec_0001", "doc_id": "mat_0001", "title_path": ["上海交通指南", "机场交通"],
         "page": None, "text": "章节正文", "seq_no": 1, "source_material_version": "v1"},
        {"section_id": "sec_0002", "doc_id": "mat_0001", "title_path": ["上海交通指南", "地铁"],
         "page": 2, "text": "地铁正文", "seq_no": 2, "source_material_version": "v1"},
    ])
    assert n == 2
    secs = repo.list_sections("mat_0001", "v1")
    assert [s["section_id"] for s in secs] == ["sec_0001", "sec_0002"]
    assert secs[0]["title_path"] == ["上海交通指南", "机场交通"]
    assert repo.get_section("sec_0002")["page"] == 2
    # 写知识单元（默认待发布、chunk_id 空）
    units = [
        {"unit_id": "unit_0001", "title": "浦东机场到市区交通", "content": "地铁2号线", "category_code": "transport",
         "source_material_id": "mat_0001", "source_section_id": "sec_0001",
         "source_locator": {"title_path": ["上海交通指南", "机场交通"], "start_line": 3, "end_line": 12},
         "source_material_version": "v1", "publish_status": "待发布", "chunk_id": None,
         "breadcrumb": "上海交通指南 › 机场交通", "metadata": {"unit_id": "unit_0001"}},
        {"unit_id": "unit_0002", "title": "虹桥枢纽换乘说明", "content": "虹桥2号线", "category_code": "transport",
         "source_material_id": "mat_0001", "source_section_id": "sec_0002",
         "source_locator": {}, "source_material_version": "v1", "publish_status": "已发布",
         "chunk_id": "chk_9f2a", "breadcrumb": "b", "metadata": {"unit_id": "unit_0002"}, "published_at": now_iso()},
    ]
    assert repo.create_units(units) == 2
    u1 = repo.get_unit("unit_0001")
    assert u1["publish_status"] == "待发布" and u1["chunk_id"] is None
    assert u1["source_locator"]["start_line"] == 3
    assert repo.get_unit("nope") is None
    # 按 chunk_id 读取与批量回查
    assert repo.get_unit_by_chunk_id("chk_9f2a")["unit_id"] == "unit_0002"
    assert repo.get_unit_by_chunk_id("") is None
    got = repo.get_units_by_chunk_ids(["chk_9f2a", "chk_missing"])
    assert [g["unit_id"] for g in got] == ["unit_0002"]
    assert repo.get_units_by_chunk_ids([]) == []
    # 状态流转：更新为已发布（才写 chunk_id）
    upd = repo.update_unit("unit_0001", {"publish_status": "已发布", "chunk_id": "chk_1111",
                                         "published_at": now_iso(), "bad_field": "x"})
    assert upd["publish_status"] == "已发布" and upd["chunk_id"] == "chk_1111"
    # chunk_id 唯一约束
    with pytest.raises(BizError) as excinfo:
        repo.update_unit("unit_0002", {"chunk_id": "chk_1111"})
    assert excinfo.value.code == 5002
    # 列表筛选与统计
    items, total = repo.list_units({"source_material_id": "mat_0001"})
    assert total == 2
    items, total = repo.list_units({"publish_status": "已发布"})
    assert total == 2
    items, total = repo.list_units({"keyword": "地铁2号线"})
    assert total == 1 and items[0]["unit_id"] == "unit_0001"
    items, total = repo.list_units({"category_code": "food"})
    assert total == 0
    summary = repo.count_units_by_material("mat_0001", "v1")
    assert summary == {"total": 2, "待发布": 0, "已发布": 2, "已下架": 0}
    listed = repo.list_units_by_material("mat_0001", "v1", limit=1)
    assert len(listed) == 1
    assert repo.list_units_by_material("mat_0001", "v2") == []


def test_biz_repo_import_jobs_poll_and_orphan(repo):
    """ImportJob：新建默认值、取任务原子置执行中（按 created_at 升序）、孤儿任务置失败。"""
    job1 = repo.create_job({"job_id": "job_0001", "job_type": "parse", "material_id": "mat_0001",
                            "material_version": "v1", "unit_id": None,
                            "created_at": "2026-12-21T10:00:00+08:00"})
    assert job1["status"] == "待执行" and job1["progress"] == 0 and job1["retry_count"] == 0
    repo.create_job({"job_id": "job_0002", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_0001",
                     "created_at": "2026-12-21T10:01:00+08:00"})
    # 取到最早的一条，并置执行中 + started_at
    got = repo.poll_next_job(now="2026-12-21T10:05:00+08:00")
    assert got["job_id"] == "job_0001" and got["status"] == "执行中"
    assert got["started_at"] == "2026-12-21T10:05:00+08:00"
    # 再取到第二条
    got2 = repo.poll_next_job(now="2026-12-21T10:05:01+08:00")
    assert got2["job_id"] == "job_0002" and got2["status"] == "执行中"
    assert repo.poll_next_job() is None
    # 更新任务状态
    done = repo.update_job("job_0001", {"status": "成功", "progress": 100, "finished_at": now_iso(), "elapsed_ms": 1200})
    assert done["status"] == "成功" and done["progress"] == 100
    assert repo.update_job("missing", {"status": "成功"}) is None
    # 最新任务与活跃索引任务判断
    assert repo.latest_job("mat_0001", "v1", "parse")["job_id"] == "job_0001"
    assert repo.latest_index_job("unit_0001")["job_id"] == "job_0002"
    assert repo.has_active_index_job("unit_0001") is True   # job_0002 执行中
    # 孤儿任务：job_0002 开始于 10:05:01，当前 10:20:00，超 300 秒 → 置失败
    count = repo.fail_orphan_jobs(timeout_sec=300, now="2026-12-21T10:20:00+08:00")
    assert count == 1
    failed = repo.get_job("job_0002")
    assert failed["status"] == "失败" and "超时" in failed["error"] or "中断" in failed["error"]
    assert failed["finished_at"] == "2026-12-21T10:20:00+08:00"
    assert failed["elapsed_ms"] > 0
    # 未超时的执行中任务不受影响
    repo.create_job({"job_id": "job_0003", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_0002", "created_at": "2026-12-21T10:21:00+08:00"})
    repo.poll_next_job(now="2026-12-21T10:22:00+08:00")
    assert repo.fail_orphan_jobs(timeout_sec=300, now="2026-12-21T10:24:00+08:00") == 0
    assert repo.get_job("job_0003")["status"] == "执行中"
    assert repo.has_active_index_job("unit_0001") is False


def test_biz_repo_missed_question(repo):
    """MissedQuestion 写入与列表（默认 reason_type=资料不足）。"""
    created = repo.create_missed_question({
        "missed_id": "missed_0001", "qa_record_id": "qa_0001", "question": "火星机票多少钱",
        "missing_info": "未找到相关资料", "category_code": None,
    })
    assert created["reason_type"] == "资料不足"
    assert created["asked_at"] == created["created_at"]
    rows = repo.list_missed_questions({"qa_record_id": "qa_0001"})
    assert len(rows) == 1 and rows[0]["missed_id"] == "missed_0001"
    assert repo.list_missed_questions({"category_code": "food"}) == []


def test_biz_repo_dependency_injection(tmp_path):
    """get_biz_repo/set_biz_repo 注入口：可替换为假实现（供模块 9 评测）。"""
    reset_biz_repo_for_tests()
    fake = object()
    set_biz_repo(fake)
    assert get_biz_repo() is fake
    set_biz_repo(None)
    reset_biz_repo_for_tests()
    # 默认按配置懒加载：临时指定 sqlite.path
    from rag.infra.config import Settings, set_settings

    db = str(tmp_path / "lazy.db")
    set_settings(Settings({"sqlite.path": db}))
    try:
        real = get_biz_repo()
        assert isinstance(real, BizRepo)
        assert len(real.list_categories()) == 5
    finally:
        reset_biz_repo_for_tests()


# ======================================================================
# object_store（假 MinIO 客户端）
# ======================================================================
class FakeMinio:
    """MinIO 客户端桩：内存对象字典 + 桶集合。"""

    def __init__(self):
        self.buckets = set()
        self.objects = {}
        self.put_calls = []

    def bucket_exists(self, bucket):
        return bucket in self.buckets

    def make_bucket(self, bucket):
        self.buckets.add(bucket)

    def put_object(self, bucket, key, stream, length):
        self.put_calls.append((bucket, key, length))
        self.objects[key] = stream.read()

    def get_object(self, bucket, key):
        if key not in self.objects:
            raise KeyError("NoSuchKey: %s" % key)
        data = self.objects[key]

        class _Resp(io.BytesIO):
            def close(self):
                pass

            def release_conn(self):
                pass

        return _Resp(data)

    def stat_object(self, bucket, key):
        if key not in self.objects:
            raise KeyError("NoSuchKey")
        return {}


def test_object_store_keys_traversal_and_put_get():
    """对象键格式、路径遍历拒绝、put/get/exists（假 MinIO 客户端，不连真实服务）。"""
    # 对象键格式：materials/{category_code}/{material_id}/{version}/{filename}
    assert build_object_key("transport", "mat_0001", "v1", "上海交通指南.md") == \
        "materials/transport/mat_0001/v1/上海交通指南.md"
    # 路径遍历 / 绝对路径 / 空段 / 反斜杠一律拒绝
    for bad in ("../etc/passwd", "/etc/passwd", "a/../b", "a//b", "a\\b", "", "a/./b"):
        with pytest.raises(ValueError):
            validate_object_key(bad)
    for bad_name in ("../evil.md", "..\\evil.md", "/abs.md", "C:evil.md", "..", ""):
        with pytest.raises(ValueError):
            sanitize_filename(bad_name)
    with pytest.raises(ValueError):
        build_object_key("../x", "mat_1", "v1", "a.md")
    # 正常文件名取基本名
    assert sanitize_filename("dir/sub/a.md") == "a.md"

    fake = FakeMinio()
    store = MinioObjectStore(endpoint="127.0.0.1:9000", bucket="travel-kb", client=fake)
    key = build_object_key("transport", "mat_0001", "v1", "guide.md")
    store.put(key, b"hello markdown")
    assert fake.put_calls[0][0] == "travel-kb" and fake.put_calls[0][1] == key
    assert store.get(key) == b"hello markdown"
    assert store.exists(key) is True
    assert store.exists("materials/transport/mat_0001/v1/missing.md") is False
    # 字符串内容也可写入
    store.put("materials/food/mat_0002/v1/food.md", "中文内容")
    assert store.get("materials/food/mat_0002/v1/food.md") == "中文内容".encode("utf-8")
    # 路径遍历的 key 在 put/get 时同样被拒绝
    with pytest.raises(ValueError):
        store.put("../escape.txt", b"x")
    with pytest.raises(ValueError):
        store.get("../escape.txt")
    # 写入失败映射为 5001
    class BrokenMinio(FakeMinio):
        def put_object(self, *a, **k):
            raise RuntimeError("network down")

    broken = MinioObjectStore(endpoint="x", bucket="travel-kb", client=BrokenMinio())
    with pytest.raises(BizError) as excinfo:
        broken.put(key, b"x")
    assert excinfo.value.code == 5001
    # exists 仅 NoSuchKey/NotFound 返回 False；其它依赖异常抛 5005
    class BrokenStatMinio(FakeMinio):
        def stat_object(self, bucket, key):
            raise RuntimeError("connection refused")

    broken_stat = MinioObjectStore(endpoint="x", bucket="travel-kb", client=BrokenStatMinio())
    with pytest.raises(BizError) as excinfo2:
        broken_stat.exists("materials/transport/mat_0001/v1/a.md")
    assert excinfo2.value.code == 5005


# ======================================================================
# doc_store（假 pymongo 客户端）
# ======================================================================
class FakeCollection:
    """pymongo 集合桩：内存字典 + 记录调用。"""

    def __init__(self):
        self.docs = {}
        self.indexes = []
        self.replace_calls = []

    def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    def replace_one(self, filt, doc, upsert=False):
        self.replace_calls.append((filt, doc, upsert))
        self.docs[filt.get("trace_id") or filt.get("record_id")] = doc


class FakeDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = FakeCollection()
        return self.collections[name]


class FakeMongoClient:
    def __init__(self):
        self.dbs = {}

    def __getitem__(self, name):
        if name not in self.dbs:
            self.dbs[name] = FakeDatabase()
        return self.dbs[name]

    def close(self):
        pass


def test_doc_store_save_trace_and_qa_record():
    """doc_store：集合名默认值、save_trace/save_qa_record 调用参数、失败抛 5005、依赖注入。"""
    fake = FakeMongoClient()
    store = MongoDocStore(uri="mongodb://x", db_name="travel_kb", client=fake)
    assert store.collection_traces == "traces" and store.collection_qa_records == "qa_records"
    store.ensure_indexes()
    db = fake["travel_kb"]
    # 索引：traces.trace_id 唯一；qa_records.record_id 唯一 + trace_id 普通
    assert db["traces"].indexes[0][0] == "trace_id" and db["traces"].indexes[0][1]["unique"] is True
    qa_indexes = dict((i[0], i[1]) for i in db["qa_records"].indexes)
    assert qa_indexes["record_id"]["unique"] is True
    assert qa_indexes["trace_id"].get("unique", False) is False
    # 写入（支持 dataclass 与 dict）
    from rag.contracts.models import Trace, TraceEvent

    tr = Trace(trace_id="trc_0001", query="浦东机场怎么去外滩", events=[TraceEvent(step="route")], created_at=now_iso())
    store.save_trace(tr)
    saved = db["traces"].docs["trc_0001"]
    assert saved["trace_id"] == "trc_0001" and saved["events"][0]["step"] == "route"
    store.save_qa_record({"record_id": "qa_0001", "question": "q", "answer": {"text": "a", "citations": [],
                                                                              "abstained": False, "trace_id": "trc_0001"}})
    assert db["qa_records"].docs["qa_0001"]["answer"]["abstained"] is False
    # 写入失败 → BizError 5005（依赖不可用）
    class BrokenCollection(FakeCollection):
        def replace_one(self, *a, **k):
            raise RuntimeError("mongo down")

    class BrokenClient(FakeMongoClient):
        def __getitem__(self, name):
            return {"traces": BrokenCollection(), "qa_records": BrokenCollection()}

    broken = MongoDocStore(uri="mongodb://x", client=BrokenClient())
    with pytest.raises(BizError) as excinfo:
        broken.save_trace(tr)
    assert excinfo.value.code == 5005
    # 依赖注入注入口
    reset_doc_store_for_tests()
    set_doc_store(fake)
    assert get_doc_store() is fake
    set_doc_store(None)
    reset_doc_store_for_tests()


# ======================================================================
# vector_store（假 collection）
# ======================================================================
class FakeHit:
    """模拟 pymilvus 的 search 命中项：entity 为 dict，score 为分数。"""

    def __init__(self, entity, score):
        self.entity = entity
        self.score = score


class FakeMilvusCollection:
    """Milvus Collection 桩：记录 upsert / delete / search 调用。"""

    def __init__(self, hits=None):
        self.upsert_calls = []
        self.delete_calls = []
        self.search_calls = []
        self.flushed = 0
        self.hits = hits or []

    def upsert(self, payload):
        self.upsert_calls.append(payload)

    def delete(self, expr):
        # pymilvus 3.x 的 delete 参数是过滤表达式字符串（记录原样，供断言）
        self.delete_calls.append(expr)

    def flush(self):
        self.flushed += 1

    def search(self, **kwargs):
        self.search_calls.append(kwargs)
        return [self.hits]


def _sample_row():
    return {
        "chunk_id": "chk_1", "doc_id": "mat_0001", "unit_id": "unit_0001", "category_code": "transport",
        "version": "v1", "tenant": "default", "acl": ["public"], "published": True,
        "model_name": "BAAI/bge-m3", "model_version": "1.0", "dense": [0.1, 0.2, 0.3], "sparse": {"浦东": 0.5},
    }


def test_vector_store_schema_filter_and_upsert_delete():
    """vector_store：字段清单、过滤表达式口径、upsert/delete 调用参数。"""
    assert ROW_FIELDS == ("chunk_id", "doc_id", "unit_id", "category_code", "version", "tenant", "acl",
                          "published", "model_name", "model_version")
    assert SEARCH_OUTPUT_FIELDS == list(ROW_FIELDS) + ["score"]
    # 过滤表达式：published/tenant/acl 基础条件，可选分类过滤
    assert DEFAULT_FILTER_EXPR == 'published == true && tenant == "default" && ARRAY_CONTAINS(acl, "public")'
    assert build_filter_expr() == DEFAULT_FILTER_EXPR
    assert build_filter_expr("transport") == DEFAULT_FILTER_EXPR + ' && category_code == "transport"'
    with pytest.raises(ValueError):
        build_filter_expr('x" or 1==1')

    fake_coll = FakeMilvusCollection()
    store = MilvusVectorStore(uri="http://x:19530", collection="travel_kb_chunks", dense_dim=1024,
                              collection_obj=fake_coll)
    assert store.collection_name == "travel_kb_chunks" and store.dense_dim == 1024
    # upsert：先删后插（幂等覆盖）；pymilvus ORM 要求列式（12 个等长列表，每列一个字段）
    # delete 参数为过滤表达式字符串（pymilvus 3.x：Collection.delete(expr)）
    store.upsert([_sample_row()])
    assert fake_coll.delete_calls == ['chunk_id in ["chk_1"]']
    payload = fake_coll.upsert_calls[0]
    # 列式：12 列（ROW_FIELDS 10 列 + dense + sparse），每列长度 == 行数（单行时为 1）
    assert isinstance(payload, list) and len(payload) == len(ROW_FIELDS) + 2 == 12
    assert all(isinstance(col, list) and len(col) == 1 for col in payload)
    # 列顺序 = ROW_FIELDS + dense + sparse，单行时每列是长度为 1 的列表
    assert payload[0] == ["chk_1"] and payload[6] == [["public"]] and payload[7] == [True]
    assert payload[10] == [[0.1, 0.2, 0.3]] and payload[11] == [{"浦东": 0.5}]
    store.upsert([])  # 空列表不调用
    assert len(fake_coll.upsert_calls) == 1
    # 多行用例：两行数据 upsert → 每列长度 == 2，chunk_id/dense/sparse 列按行对应；
    # delete 表达式包含两个主键
    row2 = dict(_sample_row(), chunk_id="chk_2", dense=[0.4, 0.5, 0.6], sparse={"外滩": 0.7})
    store.upsert([_sample_row(), row2])
    multi = fake_coll.upsert_calls[-1]
    assert len(multi) == 12 and all(isinstance(col, list) and len(col) == 2 for col in multi)
    assert multi[0] == ["chk_1", "chk_2"]
    assert multi[10] == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    assert multi[11] == [{"浦东": 0.5}, {"外滩": 0.7}]
    multi_delete_expr = fake_coll.delete_calls[-1]
    assert isinstance(multi_delete_expr, str)
    assert "chunk_id in [" in multi_delete_expr and "chk_1" in multi_delete_expr and "chk_2" in multi_delete_expr
    # 删除：delete_by_chunk_id 同样传过滤表达式字符串（含 chunk_id）
    store.delete_by_chunk_id("chk_1")
    assert fake_coll.delete_calls[-1] == 'chunk_id in ["chk_1"]'
    store.delete_by_chunk_id("")
    assert fake_coll.delete_calls[-1] == 'chunk_id in ["chk_1"]'
    # _ids_expr：含双引号的主键用 json.dumps 转义，不破坏表达式（防注入）
    from rag.infra.vector_store import _ids_expr

    assert _ids_expr(['a"b', "c"]) == 'chunk_id in ["a\\"b", "c"]'
    assert _ids_expr([]) == "chunk_id in []"
    # 写入失败 → 5005（依赖不可用；不用 5004 模型/生成失败）
    class BrokenUpsertCollection(FakeMilvusCollection):
        def upsert(self, payload):
            raise RuntimeError("milvus down")

    broken_store = MilvusVectorStore(collection_obj=BrokenUpsertCollection())
    with pytest.raises(BizError) as excinfo:
        broken_store.upsert([_sample_row()])
    assert excinfo.value.code == 5005


def test_vector_store_search_returns_only_row_fields_and_score():
    """search_* 只返回 Milvus 行字段 + score，不返回 text/breadcrumb/metadata。"""
    entity = {
        "chunk_id": "chk_1", "doc_id": "mat_0001", "unit_id": "unit_0001", "category_code": "transport",
        "version": "v1", "tenant": "default", "acl": ["public"], "published": True,
        "model_name": "BAAI/bge-m3", "model_version": "1.0",
        # 即使结果里错误带出 text/breadcrumb/metadata，也不得透传
        "text": "不应返回", "breadcrumb": "不应返回", "metadata": {"x": 1},
    }
    fake_coll = FakeMilvusCollection(hits=[FakeHit(entity, 0.87)])
    store = MilvusVectorStore(collection_obj=fake_coll)
    rows = store.search_dense([0.1, 0.2], k=5)
    assert len(rows) == 1
    row = rows[0]
    assert set(row.keys()) == set(SEARCH_OUTPUT_FIELDS)
    assert "text" not in row and "breadcrumb" not in row and "metadata" not in row
    assert row["chunk_id"] == "chk_1" and row["score"] == 0.87
    # search 调用参数：过滤下推（默认表达式）、anns_field、limit、output_fields
    call = fake_coll.search_calls[-1]
    assert call["anns_field"] == "dense"
    assert call["expr"] == DEFAULT_FILTER_EXPR
    assert call["limit"] == 5
    # output_fields 只传真实 schema 字段（ROW_FIELDS 10 个），不含由命中项自带的 score
    assert call["output_fields"] == list(ROW_FIELDS)
    assert "score" not in call["output_fields"]
    assert len(call["output_fields"]) == len(ROW_FIELDS)
    # 稀疏路 & 分类过滤追加
    rows_s = store.search_sparse({"浦东": 0.5}, k=20, filters=build_filter_expr("transport"))
    assert fake_coll.search_calls[-1]["anns_field"] == "sparse"
    assert 'category_code == "transport"' in fake_coll.search_calls[-1]["expr"]
    assert rows_s[0]["score"] == 0.87
    # k <= 0 直接返回空，不调用 search
    calls_before = len(fake_coll.search_calls)
    assert store.search_dense([0.1], k=0) == []
    assert len(fake_coll.search_calls) == calls_before


# ======================================================================
# 模型网关（假客户端 / 注入函数）
# ======================================================================
class FakeOpenAI:
    """OpenAI 兼容客户端桩：支持普通 chat 与流式 chunk。"""

    def __init__(self, fail_times=0, answer="回答 [1]。", chunks=("AI", " 回答")):
        self.fail_times = fail_times
        self.calls = 0
        self.answer = answer
        self.chunks = chunks
        self.chat = self

    @property
    def completions(self):
        return self

    def create(self, **kwargs):
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("rate limit")
        if kwargs.get("stream"):
            return [{"choices": [{"delta": {"content": c}}]} for c in self.chunks]
        return {"choices": [{"message": {"content": self.answer}}]}


def test_llm_gateway_chat_stream_and_retry():
    """llm_gateway：普通调用、流式回调、超时/重试参数、失败抛 GatewayError(5004)。"""
    fake = FakeOpenAI()
    gw = LLMGateway(model="deepseek-chat", api_base="http://x/v1", api_key="k", timeout=30, max_retries=2,
                    max_concurrency=5, client=fake, sleep_fn=lambda s: None)
    messages = [{"role": "user", "content": "hi"}]
    assert gw.chat(messages) == "回答 [1]。"
    assert fake.calls == 1
    deltas = []
    text = gw.stream_chat(messages, on_delta=deltas.append)
    assert text == "AI 回答" and deltas == ["AI", " 回答"]
    # 重试：前 2 次失败，第 3 次成功（max_retries=2 → 共 3 次尝试）
    flaky = FakeOpenAI(fail_times=2)
    gw2 = LLMGateway(model="m", client=flaky, max_retries=2, sleep_fn=lambda s: None)
    assert gw2.chat(messages) == "回答 [1]。"
    assert flaky.calls == 3
    # 持续失败 → GatewayError 5004
    broken = FakeOpenAI(fail_times=99)
    gw3 = LLMGateway(model="m", client=broken, max_retries=1, sleep_fn=lambda s: None)
    with pytest.raises(GatewayError) as excinfo:
        gw3.chat(messages)
    assert excinfo.value.code == 5004
    assert broken.calls == 2
    assert isinstance(excinfo.value, BizError)


def test_llm_gateway_stream_chat_no_retry_after_delta():
    """stream_chat：已通过 on_delta 发出增量后再抛异常 → 不重试、直接抛 GatewayError(5004)。"""
    calls = {"n": 0}

    def failing_chunks():
        # 第一片正常产出，第二片抛异常（模拟流中途断开）
        yield {"choices": [{"delta": {"content": "第一段"}}]}
        raise RuntimeError("stream interrupted")

    class StreamBrokenClient:
        """流式客户端桩：create 只被调用一次，流在产出首个增量后中断。"""

        def __init__(self):
            self.calls = 0

        @property
        def chat(self):
            return self

        @property
        def completions(self):
            return self

        def create(self, **kwargs):
            calls["n"] += 1
            self.calls += 1
            return failing_chunks()

    client = StreamBrokenClient()
    gw = LLMGateway(model="m", client=client, max_retries=2, sleep_fn=lambda s: None)
    deltas = []
    with pytest.raises(GatewayError) as excinfo:
        gw.stream_chat([{"role": "user", "content": "hi"}], on_delta=deltas.append)
    assert excinfo.value.code == 5004
    # 已发出增量：不重试（max_retries=2 也不应再次调用 create）
    assert client.calls == 1 and calls["n"] == 1
    # 已发出的增量只有第一段，不重复输出
    assert deltas == ["第一段"]


def test_embedding_gateway_outputs_and_batching():
    """embedding_gateway：dense+sparse+model_name/model_version、批量切分、查询嵌入、失败 5005。"""
    calls = []

    def fake_embed(texts):
        calls.append(list(texts))
        return [{"dense": [0.1] * 4, "sparse": {"浦东": 0.5}} for _ in texts]

    gw = EmbeddingGateway(provider="local", model_name="BAAI/bge-m3", model_version="1.0",
                          batch_size=2, max_concurrency=2, embed_fn=fake_embed, sleep_fn=lambda s: None)
    out = gw.embed_documents(["a", "b", "c"])
    assert len(out) == 3
    assert [len(c) for c in calls] == [2, 1]  # 按 batch_size=2 分批
    for item in out:
        assert item["dense"] == [0.1] * 4
        assert item["sparse"] == {"浦东": 0.5}
        assert item["model_name"] == "BAAI/bge-m3" and item["model_version"] == "1.0"
    # 查询嵌入
    q = gw.embed_query("问题")
    assert q["dense"] == [0.1] * 4 and q["sparse"] == {"浦东": 0.5}
    assert q["model_name"] == "BAAI/bge-m3"
    # 注入 query_fn
    gw2 = EmbeddingGateway(query_fn=lambda t: {"dense": [1.0, 2.0], "sparse": {}})
    q2 = gw2.embed_query("x")
    assert q2["dense"] == [1.0, 2.0] and q2["model_version"] == "1.0"
    # 失败重试后抛 5005
    def broken(texts):
        raise RuntimeError("model down")

    gw3 = EmbeddingGateway(embed_fn=broken, max_retries=1, sleep_fn=lambda s: None)
    with pytest.raises(GatewayError) as excinfo:
        gw3.embed_documents(["a"])
    assert excinfo.value.code == 5005


def test_rerank_gateway_disabled_default_and_scoring():
    """rerank_gateway：P1 默认禁用（调用抛异常由调用方降级）、启用后返回与 texts 等长对应的分数、失败 5005。"""
    # 默认禁用：调用即抛 GatewayError（不重试，直接由模块 7 降级融合序）
    disabled = RerankGateway()
    assert disabled.enabled is False and disabled.timeout == 10
    with pytest.raises(GatewayError) as excinfo:
        disabled.rerank("q", ["a", "b"], top_n=2)
    assert excinfo.value.code == 5005
    # 启用 + 注入假打分：返回与候选顺序一一对应、等长的分数列表（不截断、不重排）
    calls = []

    def score_fn(query, texts):
        calls.append((query, list(texts)))
        return [0.1, 0.9, 0.5]

    gw = RerankGateway(enabled=True, score_fn=score_fn)
    scores = gw.rerank("问题", ["t1", "t2", "t3"], top_n=2)
    assert calls == [("问题", ["t1", "t2", "t3"])]
    # 与 texts 等长且一一对应（top_n 截断留给模块 7 Reranker）
    assert scores == [0.1, 0.9, 0.5]
    # 打分异常 → 5005
    broken = RerankGateway(enabled=True, score_fn=lambda q, t: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(GatewayError) as excinfo2:
        broken.rerank("q", ["a"], top_n=1)
    assert excinfo2.value.code == 5005


def test_error_table_complete_and_no_new_codes():
    """统一错误码表覆盖 SPEC §4.2 全部错误码，无新增。"""
    expected = {1001, 1002, 2001, 2002, 2003, 2004, 3001, 3002, 3003, 3004,
                4001, 4002, 4005, 5001, 5002, 5003, 5004, 5005}
    assert set(ERROR_TABLE.keys()) == expected
    assert ERROR_TABLE[4002][2] == 429
    assert ERROR_TABLE[2004][2] == 404 and ERROR_TABLE[3001][2] == 404
    err = BizError(3002, "当前状态不可发布")
    assert err.code == 3002 and err.message == "当前状态不可发布" and err.http_status == 409
