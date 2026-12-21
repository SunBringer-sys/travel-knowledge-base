# -*- coding: utf-8 -*-
"""离线导入链编排单测（模块 6 · tests/test_import_pipeline.py）。

不连真实 Milvus/MongoDB/MinIO/LLM：临时 SQLite（bool: BizRepo）+ 注入假 object_store /
vector_store / embedding_gateway / 缓存；用例结束 reset 注入。
覆盖：
  - 三个投递入口只写 ImportJob 且字段正确（job_type、status=待执行、unit_id 仅 index 非空、retry_count=0）；
  - Worker 取任务状态流转（待执行 → 执行中 → 成功/失败、progress/elapsed_ms/error、孤儿任务）；
  - parse 成功置 解析完成 + parsed_at；失败置 解析失败 + parse_error（编码/空文件/材料不存在/PDF 关闭）；
  - 重新上传先下架旧版本已发布单元 + 删向量 + 清缓存再解析新版本；
  - 发布成功后才置 已发布 + chunk_id + published_at；失败保持 待发布 且 chunk_id 为空；
  - 清理任务删向量 + 清缓存、单元保持 已下架；chunk_id 为空幂等成功；
  - index 四路分流（待发布/已下架/已发布/不存在）；单任务失败不阻断循环；重复投递/重复解析幂等。
"""
import threading

import pytest

from rag.infra import cache as cache_mod
from rag.infra.biz_repo import BizRepo, reset_biz_repo_for_tests, set_biz_repo
from rag.infra.config import Settings, set_settings
from rag.infra.embedding_gateway import set_embedding_gateway
from rag.infra.errors import CODE_UNIT_NOT_FOUND, BizError, GatewayError
from rag.infra.object_store import set_object_store
from rag.infra.vector_store import set_vector_store
from rag.orchestration import import_pipeline as pipeline


# ======================================================================
# 假实现（object_store / vector_store / embedding_gateway）
# ======================================================================
class FakeObjectStore:
    """对象存储桩：内存对象字典，记录 get 调用。"""

    def __init__(self):
        self.objects = {}
        self.get_calls = []

    def put(self, key, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        if not isinstance(data, bytes):
            data = bytes(data)
        self.objects[key] = data

    def get(self, key):
        self.get_calls.append(key)
        if key not in self.objects:
            raise BizError(5005, "原文件读取失败")
        return self.objects[key]

    def exists(self, key):
        return key in self.objects


class FakeVectorStore:
    """向量库桩：记录 upsert（写入行）与 delete_by_chunk_id 调用；可注入失败。"""

    def __init__(self, fail_delete=False, fail_upsert=False):
        self.rows = {}                # chunk_id -> row（覆盖写入，幂等）
        self.upsert_calls = []
        self.delete_calls = []
        self.flushed = 0
        self.fail_delete = fail_delete
        self.fail_upsert = fail_upsert

    def upsert(self, rows):
        if self.fail_upsert:
            raise BizError(5005, "Milvus 写入失败")
        for row in rows:
            self.rows[row["chunk_id"]] = dict(row)
        self.upsert_calls.append([dict(r) for r in rows])

    def delete_by_chunk_id(self, chunk_id):
        if self.fail_delete:
            raise BizError(5005, "Milvus 删除失败")
        self.delete_calls.append(chunk_id)
        self.rows.pop(chunk_id, None)


class FakeEmbeddingGateway:
    """嵌入网关桩：embed_documents 返回固定向量；可注入失败。"""

    def __init__(self, fail=False, dim=4):
        self.fail = fail
        self.dim = dim
        self.calls = []

    def embed_documents(self, texts):
        if self.fail:
            raise GatewayError(5005, "嵌入服务不可用")
        self.calls.append(list(texts))
        return [
            {"dense": [0.1, 0.2, 0.3, 0.4], "sparse": {"浦东": 0.5}, "model_name": "BAAI/bge-m3", "model_version": "1.0"}
            for _ in texts
        ]

    def embed_query(self, text):
        return {"dense": [0.1, 0.2, 0.3, 0.4], "sparse": {}}


# ======================================================================
# 夹具：临时 SQLite + 注入假实现 + 设置
# ======================================================================
@pytest.fixture()
def env(tmp_path):
    """临时 SQLite 仓储 + 注入假对象存储/向量库/嵌入网关/缓存；用例结束 reset。"""
    repo = BizRepo(str(tmp_path / "app.db"))
    repo.init_schema()
    repo.seed_categories()
    store = FakeObjectStore()
    vs = FakeVectorStore()
    embed = FakeEmbeddingGateway()
    set_biz_repo(repo)
    set_object_store(store)
    set_vector_store(vs)
    set_embedding_gateway(embed)
    cache_mod.reset_for_tests()
    cache_mod.init_cache(capacity=32, enabled=True)
    set_settings(Settings({"sqlite.path": str(tmp_path / "app.db"), "worker.poll_interval_sec": 0}))
    state = {"repo": repo, "store": store, "vs": vs, "embed": embed}
    yield state
    set_biz_repo(None)
    set_object_store(None)
    set_vector_store(None)
    set_embedding_gateway(None)
    cache_mod.reset_for_tests()
    reset_biz_repo_for_tests()
    try:
        repo.close()
    except Exception:
        pass


def _seed_material(repo, store, material_id="mat_0001", version="v1", content=None, file_name="a.md",
                   category_code="transport", parse_status="待解析"):
    """写入一条 TravelMaterial 并把原文件放进假对象存储；返回 (material, file_path)。"""
    if content is None:
        content = (
            "# 上海交通指南\n\n"
            "上海交通概览，介绍地铁与公交。\n\n"
            "## 机场交通\n\n"
            "### 浦东机场到市区\n\n"
            "浦东机场可乘地铁 2 号线到市区，约 60 分钟，票价 7 元。\n\n"
            "## 虹桥枢纽\n\n"
            "虹桥 2 号线与 10 号线换乘说明。\n"
        )
    file_path = "materials/%s/%s/%s/%s" % (category_code, material_id, version, file_name)
    file_format = "." + file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    store.put(file_path, content if isinstance(content, (bytes, bytearray)) else content.encode("utf-8"))
    repo.create_material({
        "material_id": material_id, "version": version, "title": "上海交通指南",
        "category_code": category_code, "description": "说明", "source": "upload/a.md",
        "file_name": file_name, "file_format": file_format, "file_size": len(content),
        "file_path": file_path, "parse_status": parse_status,
    })
    return repo.get_material(material_id, version), file_path


def _seed_unit(repo, material_id="mat_0001", version="v1", unit_id="unit_0001",
               status="待发布", chunk_id=None, published_at=None, content="浦东机场可乘地铁 2 号线"):
    """写入一条 KnowledgeUnit（按需指定状态/chunk_id）；返回 unit 字典。"""
    repo.create_units([{
        "unit_id": unit_id, "title": "浦东机场到市区交通", "content": content,
        "category_code": "transport", "source_material_id": material_id,
        "source_section_id": "sec_x", "source_locator": {"title_path": ["上海交通指南"], "start_line": 1, "end_line": 2},
        "source_material_version": version, "publish_status": status, "chunk_id": chunk_id,
        "breadcrumb": "上海交通指南 › 机场交通", "metadata": {"unit_id": unit_id},
        "published_at": published_at,
    }])
    return repo.get_unit(unit_id)


# ======================================================================
# 一、三个投递入口
# ======================================================================
def test_submit_entries_only_write_import_job(env):
    """三个投递入口只写一条 ImportJob（status=待执行、progress=0、retry_count=0），不改业务状态。"""
    repo = env["repo"]
    # parse 投递：unit_id 为空
    res = pipeline.submit_parse_job("mat_0001", "v1")
    assert res["job_type"] == "parse" and res["status"] == "待执行"
    assert res["job_id"].startswith("job_") and len(res["job_id"]) == 16
    job = repo.get_job(res["job_id"])
    assert job["material_id"] == "mat_0001" and job["material_version"] == "v1"
    assert job["unit_id"] is None and job["progress"] == 0 and job["retry_count"] == 0
    assert job["status"] == "待执行" and job["error"] is None
    # 单元不存在 → BizError(3001)
    with pytest.raises(BizError) as excinfo:
        pipeline.submit_index_job("unit_missing")
    assert excinfo.value.code == CODE_UNIT_NOT_FOUND
    with pytest.raises(BizError) as excinfo2:
        pipeline.submit_cleanup_job("unit_missing")
    assert excinfo2.value.code == CODE_UNIT_NOT_FOUND
    # index 投递：unit_id 非空，只写任务不改单元状态
    _seed_material(repo, env["store"])
    unit = _seed_unit(repo)
    res2 = pipeline.submit_index_job("unit_0001")
    job2 = repo.get_job(res2["job_id"])
    assert job2["job_type"] == "index" and job2["unit_id"] == "unit_0001"
    assert job2["material_id"] == "mat_0001" and job2["material_version"] == "v1"
    assert job2["status"] == "待执行" and job2["progress"] == 0 and job2["retry_count"] == 0
    assert repo.get_unit("unit_0001")["publish_status"] == "待发布"   # 单元状态未被投递改动
    res3 = pipeline.submit_cleanup_job("unit_0001")
    job3 = repo.get_job(res3["job_id"])
    assert job3["job_type"] == "index" and job3["unit_id"] == "unit_0001" and job3["status"] == "待执行"
    assert repo.get_unit("unit_0001")["publish_status"] == "待发布"
    # 投递后没有执行任何任务：向量库与嵌入网关均未被调用
    assert env["vs"].upsert_calls == [] and env["embed"].calls == []


# ======================================================================
# 二、parse 任务
# ======================================================================
def test_parse_job_success_sets_parsed_and_writes_units(env):
    """parse 任务成功：Section/KnowledgeUnit 写入、全部待发布、chunk_id 为空、解析完成 + parsed_at。"""
    repo, store = env["repo"], env["store"]
    _seed_material(repo, store)
    pipeline.submit_parse_job("mat_0001", "v1")
    processed = pipeline.run_worker_loop(max_jobs=1)
    assert processed == 1
    # 任务状态：待执行 → 执行中 → 成功（progress=100、finished_at、elapsed_ms）
    items = repo._query_all("SELECT * FROM import_job")
    assert len(items) == 1
    job = dict(items[0])
    assert job["status"] == "成功" and job["progress"] == 100
    assert job["error"] is None and job["finished_at"] and job["elapsed_ms"] is not None
    assert job["started_at"] is not None
    # 资料：解析完成、parse_progress=100、parse_error 为空、parsed_at 写入
    material = repo.get_material("mat_0001", "v1")
    assert material["parse_status"] == "解析完成" and material["parse_progress"] == 100
    assert material["parse_error"] is None and material["parsed_at"]
    assert "+08:00" in material["parsed_at"]
    # 章节与知识单元写入
    sections = repo.list_sections("mat_0001", "v1")
    assert len(sections) == 3
    assert all(s["source_material_version"] == "v1" for s in sections)
    units, total = repo.list_units({"source_material_id": "mat_0001"})
    assert total == len(units) >= 3
    for u in units:
        assert u["publish_status"] == "待发布"
        assert u["chunk_id"] is None            # 待发布必须为 None（非 ""）
        assert u["source_material_version"] == "v1"
        assert u["category_code"] == "transport"
        assert u["created_by"] == "system" and u["updated_by"] == "system"
        assert u["source_locator"].get("start_line") is not None
        assert u["source_locator"].get("end_line") is not None
        assert u["source_locator"].get("title_path")
        assert u["metadata"]["unit_id"] == u["unit_id"]
    # parse 阶段不写向量、不调嵌入
    assert env["vs"].upsert_calls == [] and env["embed"].calls == []
    # 二次 parse 幂等：同版本重复解析不产生重复块（同 unit_id 覆盖）
    pipeline.submit_parse_job("mat_0001", "v1")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    units2, total2 = repo.list_units({"source_material_id": "mat_0001"})
    assert total2 == total and {u["unit_id"] for u in units2} == {u["unit_id"] for u in units}
    assert repo.get_material("mat_0001", "v1")["parse_status"] == "解析完成"


def test_parse_job_failures_set_parse_failed_with_readable_error(env):
    """parse 失败场景：材料不存在 / 编码无法识别 / 文件为空 / 原文件读取失败 / PDF 默认关闭。"""
    repo = env["repo"]
    cases = []
    # 1) 资料不存在
    pipeline.submit_parse_job("mat_missing", "v1")
    # 2) 编码非 UTF-8
    _seed_material(repo, env["store"], material_id="mat_enc", content=b"\xff\xfe\x00bad bytes")
    pipeline.submit_parse_job("mat_enc", "v1")
    # 3) 文件为空
    _seed_material(repo, env["store"], material_id="mat_empty", content="   \n")
    pipeline.submit_parse_job("mat_empty", "v1")
    # 4) 原文件读取失败（对象键不存在）
    repo.create_material({
        "material_id": "mat_nofile", "version": "v1", "title": "无文件", "category_code": "transport",
        "description": "", "source": "upload/x.md", "file_name": "x.md", "file_format": ".md",
        "file_size": 10, "file_path": "materials/transport/mat_nofile/v1/x.md", "parse_status": "待解析",
    })
    pipeline.submit_parse_job("mat_nofile", "v1")
    # 5) PDF 默认关闭
    _seed_material(repo, env["store"], material_id="mat_pdf", file_name="guide.pdf", content="%PDF-1.4 fake")
    pipeline.submit_parse_job("mat_pdf", "v1")

    assert pipeline.run_worker_loop(max_jobs=5) == 5
    jobs = {j["material_id"]: j for j in (dict(r) for r in repo._query_all("SELECT * FROM import_job"))}
    for mid, expected in (
        ("mat_missing", "资料不存在或版本不匹配"),
        ("mat_enc", "文件编码无法识别"),
        ("mat_empty", "文件为空或超出大小上限"),
        ("mat_nofile", "原文件读取失败"),
        ("mat_pdf", "文件格式不支持（仅支持 .md；PDF 可选）"),
    ):
        assert jobs[mid]["status"] == "失败", mid
        assert expected in jobs[mid]["error"], (mid, jobs[mid]["error"])
        assert jobs[mid]["finished_at"] and jobs[mid]["elapsed_ms"] is not None
    for mid in ("mat_enc", "mat_empty", "mat_nofile", "mat_pdf"):
        m = repo.get_material(mid, "v1")
        assert m["parse_status"] == "解析失败", mid
        assert m["parse_error"] == jobs[mid]["error"], mid
        assert m["parsed_at"] is None


# ======================================================================
# 三、重传（新版本 parse）
# ======================================================================
def test_reupload_demotes_old_published_units_then_parses_new_version(env):
    """重传：旧版本已发布单元先置已下架 + 删向量 + 清缓存，再解析新版本生成待发布单元。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store, version="v1")
    _seed_material(repo, store, version="v2", content="# 上海交通指南\n\n## 新版本交通\n\n新版地铁 18 号线已开通。\n")
    # 旧版本：一个已发布单元（有向量）、一个待发布单元；各放一条向量行与缓存条目
    old_pub = _seed_unit(repo, version="v1", unit_id="unit_old_pub", status="已发布",
                         chunk_id="chk_old_1", published_at="2026-12-20T10:00:00+08:00")
    _seed_unit(repo, version="v1", unit_id="unit_old_wait", status="待发布", chunk_id=None)
    vs.rows["chk_old_1"] = {"chunk_id": "chk_old_1", "published": True}
    cache_mod.init_cache(capacity=32, enabled=True)
    cache_mod.get_cache(cache_mod.CACHE_QUERY_RESULT).set("default|public|v1|1.0|浦东机场怎么去", {"a": 1})
    cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).set("chk_old_1|1.0", [0.1])
    cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).set("unit_old_pub|1.0", [0.1])

    pipeline.submit_parse_job("mat_0001", "v2")
    assert pipeline.run_worker_loop(max_jobs=1) == 1

    # 旧版本已发布单元 → 已下架（保留记录、保留 chunk_id/published_at）
    demoted = repo.get_unit("unit_old_pub")
    assert demoted["publish_status"] == "已下架"
    assert demoted["chunk_id"] == "chk_old_1"
    assert demoted["published_at"] == "2026-12-20T10:00:00+08:00"
    # 旧版本向量已删、旧版本缓存已失效
    assert "chk_old_1" in vs.delete_calls and "chk_old_1" not in vs.rows
    assert cache_mod.get_cache(cache_mod.CACHE_QUERY_RESULT).get("default|public|v1|1.0|浦东机场怎么去") is None
    assert cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).get("chk_old_1|1.0") is None
    assert cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).get("unit_old_pub|1.0") is None
    # 旧版本原“待发布”单元保留不动（T12 默认）
    assert repo.get_unit("unit_old_wait")["publish_status"] == "待发布"
    # 新版本解析完成，新单元全部待发布、chunk_id 为空、版本 v2
    assert repo.get_material("mat_0001", "v2")["parse_status"] == "解析完成"
    new_units, total = repo.list_units({"source_material_id": "mat_0001"})
    v2_units = [u for u in new_units if u["source_material_version"] == "v2"]
    assert total >= 1 and len(v2_units) >= 1
    for u in v2_units:
        assert u["publish_status"] == "待发布" and u["chunk_id"] is None
        assert u["unit_id"] not in ("unit_old_pub", "unit_old_wait")


def test_reupload_without_old_published_units_parses_normally(env):
    """重传：旧版本无已发布单元时直接解析新版本，不报错、不调删除。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store, version="v1")
    _seed_material(repo, store, version="v2", content="# 新版本\n\n只有新内容。\n")
    _seed_unit(repo, version="v1", unit_id="unit_wait_only", status="待发布")
    pipeline.submit_parse_job("mat_0001", "v2")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    assert vs.delete_calls == []
    assert repo.get_material("mat_0001", "v2")["parse_status"] == "解析完成"


# ======================================================================
# 四、index 任务：发布 / 清理 / 分流
# ======================================================================
def test_publish_success_sets_published_only_after_milvus_write(env):
    """发布成功：写 Milvus 成功后才置已发布、写 chunk_id、published_at；缓存失效。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store)
    _seed_unit(repo)
    cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).set("unit_0001|1.0", [0.1])
    pipeline.submit_index_job("unit_0001")
    assert pipeline.run_worker_loop(max_jobs=1) == 1

    job = dict(repo._query_all("SELECT * FROM import_job")[0])
    assert job["status"] == "成功" and job["progress"] == 100 and job["error"] is None
    unit = repo.get_unit("unit_0001")
    assert unit["publish_status"] == "已发布"
    chunk_id = unit["chunk_id"]
    # chunk_id 含内容哈希 + 文档版本 + 单元短标识
    assert chunk_id.startswith("chk_") and "_v1_" in chunk_id and chunk_id.endswith("0001")
    assert unit["published_at"] and "+08:00" in unit["published_at"]
    assert unit["updated_by"] == "system"
    # Milvus 行过滤字段齐全（published=true 等）
    rows = list(vs.rows.values())
    assert len(rows) == 1
    row = rows[0]
    assert row["chunk_id"] == chunk_id and row["unit_id"] == "unit_0001"
    assert row["doc_id"] == "mat_0001" and row["category_code"] == "transport"
    assert row["version"] == "v1" and row["tenant"] == "default" and row["acl"] == ["public"]
    assert row["published"] is True and row["dense"] == [0.1, 0.2, 0.3, 0.4]
    assert row["model_name"] == "BAAI/bge-m3" and row["model_version"] == "1.0"
    # 缓存已失效
    assert cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).get("unit_0001|1.0") is None
    # 重复投递：单元已发布 → 幂等跳过置成功，不重复写向量
    upserts_before = len(vs.upsert_calls)
    pipeline.submit_index_job("unit_0001")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    assert len(vs.upsert_calls) == upserts_before
    assert repo.get_unit("unit_0001")["chunk_id"] == chunk_id


def test_publish_failure_keeps_waiting_and_empty_chunk_id(env):
    """发布失败（嵌入失败 / Milvus 写入失败）：保持 待发布、chunk_id 为空、不写 published_at。"""
    repo, store = env["repo"], env["store"]
    _seed_material(repo, store)
    _seed_unit(repo, unit_id="unit_embed_fail")
    _seed_unit(repo, unit_id="unit_write_fail")

    # 场景 1：嵌入网关失败
    env["embed"].fail = True
    pipeline.submit_index_job("unit_embed_fail")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    u1 = repo.get_unit("unit_embed_fail")
    assert u1["publish_status"] == "待发布" and u1["chunk_id"] is None and u1["published_at"] is None
    job1 = repo.latest_index_job("unit_embed_fail")
    assert job1["status"] == "失败" and "嵌入" in job1["error"]

    # 场景 2：Milvus 写入失败
    env["embed"].fail = False
    env["vs"].fail_upsert = True
    pipeline.submit_index_job("unit_write_fail")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    u2 = repo.get_unit("unit_write_fail")
    assert u2["publish_status"] == "待发布" and u2["chunk_id"] is None and u2["published_at"] is None
    job2 = repo.latest_index_job("unit_write_fail")
    assert job2["status"] == "失败" and "Milvus" in job2["error"]
    # 重新发布（新建 index 任务）可重试成功
    env["vs"].fail_upsert = False
    pipeline.submit_index_job("unit_write_fail")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    u2b = repo.get_unit("unit_write_fail")
    assert u2b["publish_status"] == "已发布" and u2b["chunk_id"] and u2b["published_at"]


def test_cleanup_index_job_deletes_vector_and_clears_cache(env):
    """下架清理：按 chunk_id 删向量 + 清缓存；单元保持已下架并保留 chunk_id/published_at。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store)
    _seed_unit(repo, status="已下架", chunk_id="chk_old_9", published_at="2026-12-20T10:00:00+08:00")
    vs.rows["chk_old_9"] = {"chunk_id": "chk_old_9", "published": True}
    cache_mod.get_cache(cache_mod.CACHE_QUERY_RESULT).set("default|public|v1|1.0|浦东机场", {"a": 1})
    cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).set("chk_old_9|1.0", [0.1])

    pipeline.submit_cleanup_job("unit_0001")
    # 任务由 Worker 按 publish_status=已下架 分流为清理（不新增 job_type）
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    job = repo.latest_index_job("unit_0001")
    assert job["status"] == "成功" and job["progress"] == 100
    assert vs.delete_calls == ["chk_old_9"] and "chk_old_9" not in vs.rows
    assert cache_mod.get_cache(cache_mod.CACHE_QUERY_RESULT).get("default|public|v1|1.0|浦东机场") is None
    assert cache_mod.get_cache(cache_mod.CACHE_CHUNK_EMBED).get("chk_old_9|1.0") is None
    unit = repo.get_unit("unit_0001")
    assert unit["publish_status"] == "已下架"
    assert unit["chunk_id"] == "chk_old_9" and unit["published_at"] == "2026-12-20T10:00:00+08:00"


def test_cleanup_without_chunk_id_is_idempotent_success(env):
    """清理任务：chunk_id 为空（从未成功发布）→ 幂等成功、不调向量库。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store)
    _seed_unit(repo, status="已下架", chunk_id=None)
    pipeline.submit_cleanup_job("unit_0001")
    assert pipeline.run_worker_loop(max_jobs=1) == 1
    job = repo.latest_index_job("unit_0001")
    assert job["status"] == "成功" and job["progress"] == 100
    assert vs.delete_calls == []
    assert repo.get_unit("unit_0001")["publish_status"] == "已下架"


def test_index_four_way_dispatch_and_missing_unit(env):
    """index 四路分流：待发布→发布、已下架→清理、已发布→幂等跳过、不存在→失败。"""
    repo, store, vs = env["repo"], env["store"], env["vs"]
    _seed_material(repo, store)
    _seed_unit(repo, version="v1", unit_id="unit_wait", status="待发布")
    _seed_unit(repo, version="v1", unit_id="unit_down", status="已下架", chunk_id="chk_down")
    _seed_unit(repo, version="v1", unit_id="unit_pub", status="已发布", chunk_id="chk_pub",
               published_at="2026-12-20T10:00:00+08:00")
    vs.rows["chk_down"] = {"chunk_id": "chk_down"}
    vs.rows["chk_pub"] = {"chunk_id": "chk_pub"}

    pipeline.submit_index_job("unit_wait")       # 待发布 → 发布
    pipeline.submit_cleanup_job("unit_down")     # 已下架 → 清理
    pipeline.submit_index_job("unit_pub")        # 已发布 → 幂等跳过
    # 单元不存在：直接写一条 index 任务（绕过投递入口）
    repo.create_job({"job_id": "job_missing_unit", "job_type": "index", "material_id": "mat_0001",
                     "material_version": "v1", "unit_id": "unit_missing"})

    assert pipeline.run_worker_loop(max_jobs=4) == 4
    assert repo.get_unit("unit_wait")["publish_status"] == "已发布"
    assert "chk_down" in vs.delete_calls and "chk_down" not in vs.rows
    assert repo.get_unit("unit_down")["publish_status"] == "已下架"
    assert "chk_pub" in vs.rows and repo.get_unit("unit_pub")["publish_status"] == "已发布"
    # 已发布单元任务幂等成功且未重写向量（upsert 只发生 1 次：unit_wait）
    assert len(vs.upsert_calls) == 1
    assert repo.latest_index_job("unit_pub")["status"] == "成功"
    missing_job = repo.get_job("job_missing_unit")
    assert missing_job["status"] == "失败" and missing_job["error"] == "知识单元不存在"
    other = repo.get_job(repo.latest_index_job("unit_wait")["job_id"])
    assert other["status"] == "成功"


# ======================================================================
# 五、Worker 循环健壮性
# ======================================================================
def test_single_job_failure_does_not_stop_loop(env):
    """单任务失败不阻断循环：失败任务后继续执行后续任务。"""
    repo, store = env["repo"], env["store"]
    _seed_material(repo, store)
    _seed_unit(repo, unit_id="unit_ok", status="待发布")
    # 先投递一个必然失败的任务（资料不存在），再投递一个可成功的发布任务
    pipeline.submit_parse_job("mat_missing", "v1")
    pipeline.submit_index_job("unit_ok")
    assert pipeline.run_worker_loop(max_jobs=2) == 2
    failed = [dict(r) for r in repo._query_all("SELECT * FROM import_job") if r["material_id"] == "mat_missing"]
    assert failed and failed[0]["status"] == "失败"
    assert repo.get_unit("unit_ok")["publish_status"] == "已发布"
    assert pipeline.run_worker_loop(max_jobs=1) == 0   # 队列已空


def test_worker_loop_stop_event_and_orphan_jobs(env):
    """Worker 启动处理孤儿任务（执行中且超时 → 失败）；stop_event 可提前结束循环。"""
    repo = env["repo"]
    repo.create_job({
        "job_id": "job_orphan", "job_type": "parse", "material_id": "mat_x", "material_version": "v1",
        "unit_id": None, "created_at": "2026-12-20T10:00:00+08:00",
    })
    repo.update_job("job_orphan", {"status": "执行中", "started_at": "2026-12-20T10:00:00+08:00"})
    stop = threading.Event()
    stop.set()   # 立即停止：不取任务
    assert pipeline.run_worker_loop(stop_event=stop) == 0
    orphan = repo.get_job("job_orphan")
    assert orphan["status"] == "失败" and "超时" in orphan["error"] or "中断" in orphan["error"]
    assert orphan["finished_at"] and orphan["elapsed_ms"] is not None


def test_worker_takes_jobs_fifo_and_marks_executing(env, monkeypatch):
    """Worker 取任务按 created_at 升序；取到后立即为 执行中（poll_next_job 原子置位）。"""
    repo = env["repo"]
    seen = []
    real_execute = pipeline.execute_job

    def spy(job):
        # 执行前：任务已被取走并置为执行中 + started_at（不抛异常，仅记录）
        current = repo.get_job(job["job_id"])
        seen.append((current["job_id"], current["status"], current["started_at"] is not None))
        return True

    monkeypatch.setattr(pipeline, "execute_job", spy)
    repo.create_job({"job_id": "job_a", "job_type": "parse", "material_id": "m1", "material_version": "v1",
                     "created_at": "2026-12-21T10:00:00+08:00"})
    repo.create_job({"job_id": "job_b", "job_type": "parse", "material_id": "m2", "material_version": "v1",
                     "created_at": "2026-12-21T10:01:00+08:00"})
    assert pipeline.run_worker_loop(max_jobs=2) == 2
    assert seen == [("job_a", "执行中", True), ("job_b", "执行中", True)]
    monkeypatch.setattr(pipeline, "execute_job", real_execute)
