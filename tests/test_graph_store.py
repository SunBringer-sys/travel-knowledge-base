# -*- coding: utf-8 -*-
"""知识图谱存储与配置单测（模块 10 · tests/test_graph_store.py）。

不连真实 Neo4j：全部使用假驱动（FakeDriver/FakeSession）验证 Cypher 参数与读写语义；
同时覆盖配置项 graph.* 默认值、.env / 环境变量 NEO4J_* 别名、graph.password 脱敏。
"""
import sys

import pytest

from rag.infra.config import DEFAULTS, SECRET_KEYS, Settings, load_settings
from rag.infra.graph_store import (
    QUERY_ACL,
    QUERY_TENANT,
    RELATION_TYPES,
    GraphStore,
    GraphUnavailableError,
)


# ======================================================================
# 假驱动：记录每条 Cypher 与参数，按预置结果返回
# ======================================================================
class FakeResult:
    """假查询结果：可迭代返回字典记录列表。"""

    def __init__(self, rows):
        self._rows = list(rows or [])

    def __iter__(self):
        return iter(self._rows)


class FakeSession:
    """假会话：记录 (cypher, params)，按 handler 返回结果；可注入异常。"""

    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def run(self, cypher, **params):
        self.driver.calls.append((cypher, dict(params)))
        if self.driver.fail:
            raise RuntimeError("neo4j down")
        if self.driver.handler is not None:
            return FakeResult(self.driver.handler(cypher, dict(params)))
        return FakeResult([])


class FakeDriver:
    """假 Neo4j 驱动：记录调用；可注入会话异常与查询结果。"""

    def __init__(self, fail=False, handler=None, verify_fail=False):
        self.calls = []
        self.fail = fail
        self.handler = handler
        self.verify_fail = verify_fail
        self.closed = False
        self.verified = 0

    def session(self, database=None):
        self.database = database
        return FakeSession(self)

    def verify_connectivity(self):
        self.verified += 1
        if self.verify_fail:
            raise RuntimeError("cannot connect")

    def close(self):
        self.closed = True


# ======================================================================
# 一、配置项
# ======================================================================
def test_graph_config_defaults_are_disabled():
    """graph.enabled 默认 false；其余 graph.* 默认值齐全且 password 纳入脱敏。"""
    assert DEFAULTS["graph.enabled"] is False
    assert DEFAULTS["graph.uri"]
    assert DEFAULTS["graph.user"] == "neo4j"
    assert DEFAULTS["graph.database"] == "neo4j"
    assert DEFAULTS["graph.timeout_seconds"] == 5
    assert "graph.password" in SECRET_KEYS
    s = Settings()
    assert s.get_bool("graph.enabled", True) is False
    s2 = Settings({"graph.password": "secret-pwd"})
    assert s2.as_dict()["graph.password"] == "***"
    assert "secret-pwd" not in str(s2.as_dict())


def test_graph_env_aliases_neo4j_variables(tmp_path):
    """graph.* 从 .env / 环境变量按 NEO4J_URL / NEO4J_USER / NEO4J_PASSWORD / NEO4J_DATABASE / NEO4J_TIMEOUT_SECONDS 读取。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GRAPH_ENABLED=true\n"
        "NEO4J_URL=bolt://10.0.0.5:7687\n"
        "NEO4J_USER=kg_user\n"
        "NEO4J_PASSWORD=pwd_from_dotenv\n"
        "NEO4J_DATABASE=kg_db\n"
        "NEO4J_TIMEOUT_SECONDS=9\n",
        encoding="utf-8",
    )
    # 不读真实 config.yaml：指向不存在的路径
    s = load_settings(config_path=str(tmp_path / "none.yaml"), env_path=str(env_file), environ={})
    assert s.get_bool("graph.enabled") is True
    assert s.get("graph.uri") == "bolt://10.0.0.5:7687"
    assert s.get("graph.user") == "kg_user"
    assert s.get("graph.password") == "pwd_from_dotenv"
    assert s.get("graph.database") == "kg_db"
    assert s.get("graph.timeout_seconds") == 9

    # 进程环境变量优先级高于 .env
    s2 = load_settings(
        config_path=str(tmp_path / "none.yaml"),
        env_path=str(env_file),
        environ={"NEO4J_URL": "bolt://10.0.0.6:7687", "NEO4J_TIMEOUT_SECONDS": "3", "GRAPH_ENABLED": "false"},
    )
    assert s2.get("graph.uri") == "bolt://10.0.0.6:7687"
    assert s2.get("graph.timeout_seconds") == 3
    assert s2.get_bool("graph.enabled") is False


def test_graph_store_does_not_import_neo4j_when_driver_injected():
    """注入假驱动时不会触发 neo4j 驱动导入（真实环境未安装 neo4j 也能工作）。"""
    driver = FakeDriver()
    store = GraphStore(uri="bolt://x", driver=driver)
    assert store.ping() is True
    store.close()
    assert driver.closed is True
    # 模块源码里 neo4j 导入仅出现在 _get_driver 延迟导入分支
    import inspect

    from rag.infra import graph_store as gs

    src = inspect.getsource(gs)
    assert "from neo4j import GraphDatabase" in src


# ======================================================================
# 二、schema、写入与幂等
# ======================================================================
def _unit_dict(unit_id="unit_1", chunk_id="chk_v1_1", version="v1", tenant="default", acl=None):
    """构造写图用单元信息。"""
    return {
        "unit_id": unit_id, "chunk_id": chunk_id,
        "source_material_id": "mat_1", "source_material_version": version,
        "tenant": tenant, "acl": acl if acl is not None else ["public"],
    }


def test_ensure_schema_creates_unique_constraint_and_unit_index():
    """ensure_schema：Entity(name,type) 唯一约束 + KnowledgeUnitRef(unit_id) 索引；重复调用不重复执行。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    store.ensure_schema()
    store.ensure_schema()   # 幂等：已初始化后不再重复执行 DDL
    ddls = [c for c, _ in driver.calls]
    assert len(driver.calls) == 2
    assert "CREATE CONSTRAINT entity_name_type" in ddls[0] and "IS UNIQUE" in ddls[0]
    assert "REQUIRE (e.name, e.type) IS UNIQUE" in ddls[0]
    assert "CREATE INDEX unit_ref_unit_id" in ddls[1] and "KnowledgeUnitRef" in ddls[1]


def test_write_unit_graph_writes_entities_ref_and_edges_with_chunk_id():
    """写图：KnowledgeUnitRef、Entity MERGE、RELATED_TO 边带 relation/unit_id/material_id/version/tenant/acl/chunk_id。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    result = store.write_unit_graph(
        unit=_unit_dict(unit_id="unit_1", chunk_id="chk_1", version="v1"),
        entities=[{"name": "浦东机场", "type": "景点"}, {"name": "地铁2号线", "type": "交通"}],
        relations=[
            {"source": "浦东机场", "source_type": "景点", "target": "地铁2号线", "target_type": "交通",
             "relation": "CONNECTS"},
            # 非法 relation 丢弃
            {"source": "浦东机场", "source_type": "景点", "target": "地铁2号线", "target_type": "交通",
             "relation": "UNKNOWN_REL"},
        ],
    )
    assert result == {"entities": 2, "relations": 1}
    edge_calls = [(c, p) for c, p in driver.calls if "RELATED_TO" in c and "MERGE" in c]
    assert len(edge_calls) == 1
    cypher, params = edge_calls[0]
    # 每条边必须带 chunk_id 与归属字段
    assert params["chunk_id"] == "chk_1"
    assert params["relation"] == "CONNECTS" and params["relation"] in RELATION_TYPES
    assert params["unit_id"] == "unit_1" and params["material_id"] == "mat_1"
    assert params["version"] == "v1" and params["tenant"] == "default" and params["acl"] == ["public"]
    # 实体 MERGE 含唯一键 name + type
    entity_calls = [p for c, p in driver.calls if "MERGE (e:Entity {name: $name, type: $type})" in c]
    assert {p["name"] for p in entity_calls} == {"浦东机场", "地铁2号线"}
    # 单元引用节点写入
    ref_calls = [p for c, p in driver.calls if "KnowledgeUnitRef" in c and "MERGE" in c]
    assert ref_calls and ref_calls[0]["chunk_id"] == "chk_1" and ref_calls[0]["unit_id"] == "unit_1"


def test_write_unit_graph_is_idempotent_by_unit_id():
    """幂等：同一 unit_id 重复写入时先删旧边再写，同一输入两次调用产生相同边集合。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    unit = _unit_dict()
    entities = [{"name": "外滩", "type": "景点"}, {"name": "南京路", "type": "景点"}]
    relations = [{"source": "外滩", "source_type": "景点", "target": "南京路", "target_type": "景点",
                  "relation": "NEAR"}]
    store.write_unit_graph(unit=unit, entities=entities, relations=relations)
    first_count = len(driver.calls)
    store.write_unit_graph(unit=unit, entities=entities, relations=relations)
    second_calls = driver.calls[first_count:]
    # 第二次同样先删旧边（按 unit_id），再 MERGE
    delete_calls = [p for c, p in second_calls if "DELETE r" in c and "unit_id" in p]
    assert delete_calls and delete_calls[0]["unit_id"] == unit["unit_id"]
    # MERGE 节点使用同一唯一键，不产生新节点
    assert any("MERGE (u:KnowledgeUnitRef {unit_id: $unit_id})" in c for c, _ in second_calls)
    assert any("MERGE (e:Entity {name: $name, type: $type})" in c for c, _ in second_calls)


def test_relation_types_are_restricted():
    """relation 枚举只允许五种。"""
    assert RELATION_TYPES == ("LOCATED_IN", "NEAR", "INCLUDES", "CONNECTS", "RECOMMENDED_WITH")


# ======================================================================
# 三、删除（下架 / 重传旧版本）
# ======================================================================
def test_delete_by_unit_id_removes_edges_ref_and_orphan_entities():
    """按 unit_id 删图：删 RELATED_TO 边、KnowledgeUnitRef、仅删除孤立 Entity；空 unit_id 直接返回。"""
    driver = FakeDriver(handler=lambda c, p: [{"c": 3}] if "RETURN count" in c else [])
    store = GraphStore(driver=driver)
    result = store.delete_by_unit_id("unit_1")
    assert result["deleted_edges"] == 3
    del_edge = [p for c, p in driver.calls if "MATCH ()-[r:RELATED_TO {unit_id: $unit_id}]->() DELETE r" in c]
    assert del_edge and del_edge[0]["unit_id"] == "unit_1"
    del_ref = [p for c, p in driver.calls if "DETACH DELETE u" in c]
    assert del_ref and del_ref[0]["unit_id"] == "unit_1"
    del_entity = [c for c, _ in driver.calls if "DETACH DELETE e" in c]
    assert del_entity and "NOT EXISTS { MATCH (e)-[:RELATED_TO]-() }" in del_entity[0]
    # 空 unit_id 不访问驱动
    calls_before = len(driver.calls)
    assert store.delete_by_unit_id("")["deleted_edges"] == 0
    assert len(driver.calls) == calls_before


# ======================================================================
# 四、查询过滤：tenant=default + acl 含 public + 1~2 跳 + 必带 chunk_id
# ======================================================================
def test_query_facts_enforces_tenant_default_and_public_acl():
    """查询强制 tenant='default' 且 acl 含 'public'，只返回带 chunk_id 的边事实。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    rows = [{
        "source": "浦东机场", "source_type": "景点", "relation": "CONNECTS",
        "target": "地铁2号线", "target_type": "交通", "chunk_id": "chk_1",
        "unit_id": "unit_1", "material_id": "mat_1", "version": "v1",
    }]
    driver.handler = lambda c, p: rows
    store.ensure_schema()
    facts = store.query_facts(["浦东机场"], max_hops=2)
    assert len(facts) == 1 and facts[0]["chunk_id"] == "chk_1"
    query_calls = [(c, p) for c, p in driver.calls if "MATCH (a:Entity)-[r" in c]
    assert query_calls
    cypher, params = query_calls[0]
    assert params["tenant"] == QUERY_TENANT == "default"
    assert params["acl"] == QUERY_ACL == "public"
    assert "$acl IN r1.acl" in cypher and "r1.tenant = $tenant" in cypher
    assert "r1.chunk_id IS NOT NULL" in cypher
    assert "r1.relation IN $relations" in cypher
    assert "a.tenant = $tenant" in cypher and "c.tenant = $tenant" in cypher


def test_query_facts_one_hop_and_two_hop_use_different_cypher():
    """1 跳只查一跳边；2 跳查两跳（a -r1-> m -r2-> c），且都带 tenant/acl/chunk_id 过滤。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    store.ensure_schema()
    store.query_facts(["外滩"], max_hops=1)
    c1, p1 = [x for x in driver.calls if "MATCH (a:Entity)-[r:RELATED_TO]->(b:Entity)" in x[0]][0]
    assert "chunk_id" in c1 and p1["tenant"] == "default" and p1["acl"] == "public"

    driver.calls = []
    store.query_facts(["外滩"], max_hops=2)
    c2 = [x for x in driver.calls if "MATCH (a:Entity)-[r1:RELATED_TO]->(m:Entity)-[r2:RELATED_TO]->(c:Entity)" in x[0]]
    assert len(c2) == 1
    assert "r1.chunk_id IS NOT NULL" in c2[0][0] and "r2.chunk_id IS NOT NULL" in c2[0][0]
    assert "$acl IN r2.acl" in c2[0][0]


def test_query_facts_post_filters_bad_rows():
    """后置兜底：缺 chunk_id / 非法 relation 的行直接丢弃，结果去重。"""
    driver = FakeDriver()
    store = GraphStore(driver=driver)
    store.ensure_schema()
    good = {"source": "A", "source_type": "x", "relation": "NEAR", "target": "B", "target_type": "y",
            "chunk_id": "chk_1", "unit_id": "u1", "material_id": "m1", "version": "v1"}
    bad_chunk = dict(good, chunk_id="")
    bad_rel = dict(good, relation="HACKED")
    driver.handler = lambda c, p: [good, dict(good), bad_chunk, bad_rel]
    facts = store.query_facts(["A"], max_hops=1)
    assert len(facts) == 1 and facts[0]["relation"] == "NEAR"


def test_graph_store_errors_are_wrapped_as_unavailable():
    """驱动异常统一收敛为 GraphUnavailableError(5005)，不泄露连接串或密码。"""
    driver = FakeDriver(fail=True)
    store = GraphStore(driver=driver, uri="bolt://secret-host", password="secret-pwd")
    with pytest.raises(GraphUnavailableError) as excinfo:
        store.query_facts(["A"])
    assert excinfo.value.code == 5005
    assert "secret-pwd" not in str(excinfo.value)
    # ping 异常收敛
    broken = GraphStore(driver=FakeDriver(verify_fail=True))
    with pytest.raises(GraphUnavailableError):
        broken.ping()


def test_graph_store_delayed_driver_import_failure_is_wrapped(monkeypatch):
    """graph.enabled=true 但环境缺 neo4j 依赖：延迟导入失败收敛为 GraphUnavailableError（只含异常类型名）。"""
    monkeypatch.setitem(sys.modules, "neo4j", None)  # 让 from neo4j import GraphDatabase 抛 ImportError
    store = GraphStore(uri="bolt://x")
    with pytest.raises(GraphUnavailableError) as excinfo:
        store.query_facts(["A"])
    assert excinfo.value.code == 5005
