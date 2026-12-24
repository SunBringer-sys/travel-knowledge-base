# -*- coding: utf-8 -*-
"""知识图谱存储（Neo4j 支路 · 基础设施层，模块 10）。

职责（模块 10 SPEC §4 / §5）：
  - 封装 Neo4j 驱动读写：schema 初始化、实体/关系幂等写入、按 unit_id 删除、按名称查询 1~2 跳证据；
  - 图数据模型：
      Entity(name, type, tenant, acl, unit_id, material_id, version) —— 唯一约束 (name, type)；
      KnowledgeUnitRef(unit_id, chunk_id, material_id, version, tenant, acl) —— unit_id 建索引；
      (a:Entity)-[:RELATED_TO {relation, unit_id, material_id, version, tenant, acl, chunk_id}]->(b:Entity)
        relation 仅限 LOCATED_IN / NEAR / INCLUDES / CONNECTS / RECOMMENDED_WITH；
        每条边必须带 chunk_id（非空），用于回查已发布 KnowledgeUnit 作为证据；
  - 查询强制 tenant="default" 且 acl 含 "public"；图谱查询只返回边事实（带 chunk_id），
    由编排层回查业务库过滤 未发布/已下架/旧版本，保证下架/旧版本数据不可查到。

驱动约束：`neo4j` 驱动只在 `graph.enabled=true` 时延迟导入；默认关闭时本模块不触发任何导入与连接。
单测通过注入 `driver`（假驱动）或 `set_graph_store` 注入假存储，不连真实 Neo4j。
"""
import threading
from typing import Any, Optional

from rag.infra.errors import BizError

# 错误码：图库依赖不可用沿用 5005 依赖服务不可用口径（不新增错误码）
CODE_GRAPH_UNAVAILABLE = 5005

# 允许的关系类型枚举（不新增）
RELATION_TYPES = ("LOCATED_IN", "NEAR", "INCLUDES", "CONNECTS", "RECOMMENDED_WITH")

# 查询强制过滤口径（模块 10 SPEC：只查默认租户 + 公开数据）
QUERY_TENANT = "default"
QUERY_ACL = "public"

# 单次查询返回的边事实上限（防止上下文膨胀）
DEFAULT_MAX_FACTS = 20


class GraphUnavailableError(BizError):
    """图库不可用/驱动缺失/执行失败：收敛为 5005，由编排层 best-effort 忽略并记日志。"""

    def __init__(self, message: str = "图数据库不可用"):
        """初始化：固定错误码 5005，消息为可读中文原因（不含连接串/密码）。"""
        super().__init__(CODE_GRAPH_UNAVAILABLE, message)


def _sanitize_acl(acl: Any) -> list:
    """规范化 acl 为字符串列表（非列表时回退 ["public"]）。"""
    if isinstance(acl, (list, tuple)):
        values = [str(x) for x in acl if str(x)]
        return values or ["public"]
    return ["public"]


class GraphStore:
    """Neo4j 图存储：实体/单元引用/关系写入、按 unit_id 删除、1~2 跳证据查询。"""

    def __init__(
        self,
        uri: str = "",
        user: str = "",
        password: str = "",
        database: str = "neo4j",
        timeout_seconds: float = 5,
        driver: Optional[Any] = None,
        driver_loader: Optional[Any] = None,
    ):
        """初始化图存储（不主动连接；driver 为 None 时首次使用才延迟导入 neo4j 并连接）。

        参数：
            uri: Neo4j Bolt 地址（来自 graph.uri / NEO4J_URL）
            user / password: 账号密码（来自 graph.user / graph.password；不打印）
            database: 目标数据库（来自 graph.database / NEO4J_DATABASE）
            timeout_seconds: 连接/查询超时（来自 graph.timeout_seconds）
            driver: 可注入的假驱动（单测用；需提供 verify_connectivity()/session()/close()）
            driver_loader: 可注入的驱动工厂（单测用；返回驱动对象）
        """
        self.uri = str(uri or "")
        self.user = str(user or "")
        self.password = str(password or "")
        self.database = str(database or "neo4j")
        self.timeout_seconds = float(timeout_seconds or 5)
        self._driver = driver
        self._driver_loader = driver_loader
        self._lock = threading.Lock()
        self._schema_ready = False

    # ------------------------------------------------------------------
    # 连接与 schema
    # ------------------------------------------------------------------
    def _get_driver(self) -> Any:
        """获取驱动：注入优先；未注入时延迟导入 neo4j（仅启用图谱后才会走到这里）。"""
        if self._driver is not None:
            return self._driver
        with self._lock:
            if self._driver is not None:
                return self._driver
            try:
                if self._driver_loader is not None:
                    self._driver = self._driver_loader()
                else:
                    from neo4j import GraphDatabase  # 仅在 graph.enabled=true 时延迟导入

                    self._driver = GraphDatabase.driver(
                        self.uri,
                        auth=(self.user, self.password),
                        connection_timeout=self.timeout_seconds,
                    )
            except Exception as exc:
                raise GraphUnavailableError("图数据库驱动不可用：%s" % type(exc).__name__) from exc
            return self._driver

    def _session(self) -> Any:
        """打开一次会话（指定 database；超时由驱动连接超时兜底）。"""
        try:
            driver = self._get_driver()
            return driver.session(database=self.database)
        except BizError:
            raise
        except Exception as exc:
            raise GraphUnavailableError("图数据库连接失败：%s" % type(exc).__name__) from exc

    def _run(self, cypher: str, params: Optional[dict] = None) -> list:
        """执行一条写/读语句并消费全部结果（list[dict]）；任何驱动异常收敛为 GraphUnavailableError。"""
        try:
            with self._session() as session:
                result = session.run(cypher, **(params or {}))
                return [dict(record) for record in result]
        except BizError:
            raise
        except Exception as exc:
            raise GraphUnavailableError("图数据库执行失败：%s" % type(exc).__name__) from exc

    def ensure_schema(self, force: bool = False) -> None:
        """初始化约束与索引（幂等）：
        - 唯一约束 entity_name_type ON Entity(name, type)；
        - 索引 unit_ref_unit_id ON KnowledgeUnitRef(unit_id)。
        单测假驱动可忽略 DDL 语句。
        """
        if self._schema_ready and not force:
            return
        self._run("CREATE CONSTRAINT entity_name_type IF NOT EXISTS FOR (e:Entity) REQUIRE (e.name, e.type) IS UNIQUE")
        self._run("CREATE INDEX unit_ref_unit_id IF NOT EXISTS FOR (u:KnowledgeUnitRef) ON (u.unit_id)")
        self._schema_ready = True

    def ping(self) -> bool:
        """连通性检查：成功返回 True，失败抛 GraphUnavailableError。"""
        try:
            driver = self._get_driver()
            checker = getattr(driver, "verify_connectivity", None)
            if callable(checker):
                checker()
            else:
                self._run("RETURN 1 AS ok")
            return True
        except BizError:
            raise
        except Exception as exc:
            raise GraphUnavailableError("图数据库连接检查失败：%s" % type(exc).__name__) from exc

    def close(self) -> None:
        """关闭驱动（忽略关闭异常）。"""
        driver = self._driver
        self._driver = None
        self._schema_ready = False
        if driver is not None:
            try:
                driver.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 写入（幂等）
    # ------------------------------------------------------------------
    def write_unit_graph(self, *, unit: dict, entities: list, relations: list) -> dict:
        """幂等写入一个知识单元的图数据（实体 + KnowledgeUnitRef + RELATED_TO 边）。

        幂等口径：同一 unit_id 重复写入前先删除其旧边与旧引用，再写入本次抽取结果；
        实体用 MERGE (name, type) 复用并补齐 tenant/acl/unit_id/material_id/version。
        参数：
            unit: 已发布知识单元（需含 unit_id/chunk_id/source_material_id/source_material_version/tenant/acl）
            entities: [{"name":..., "type":...}, ...]
            relations: [{"source":..., "target":..., "relation":..., "source_type"?, "target_type"?}, ...]
        返回：
            {"entities": 写入实体数, "relations": 写入关系数}
        约束：relation 不在 RELATION_TYPES 内或缺少 chunk_id 的关系直接丢弃（清洗在编排层，这里二次兜底）。
        """
        unit_id = str(unit.get("unit_id") or "")
        chunk_id = str(unit.get("chunk_id") or "")
        material_id = str(unit.get("source_material_id") or "")
        version = str(unit.get("source_material_version") or "")
        tenant = str(unit.get("tenant") or QUERY_TENANT)
        acl = _sanitize_acl(unit.get("acl"))
        if not unit_id or not chunk_id:
            raise GraphUnavailableError("写入图谱缺少 unit_id 或 chunk_id")
        self.ensure_schema()

        # 1) 记录单元引用节点（KnowledgeUnitRef）
        self._run(
            "MERGE (u:KnowledgeUnitRef {unit_id: $unit_id}) "
            "SET u.chunk_id = $chunk_id, u.material_id = $material_id, u.version = $version, "
            "u.tenant = $tenant, u.acl = $acl",
            {
                "unit_id": unit_id, "chunk_id": chunk_id, "material_id": material_id,
                "version": version, "tenant": tenant, "acl": acl,
            },
        )

        # 2) 实体 MERGE（唯一约束 (name, type)）
        written_entities = 0
        seen_entities: set = set()
        for ent in entities or []:
            name = str((ent or {}).get("name") or "").strip()
            etype = str((ent or {}).get("type") or "").strip() or "其他"
            if not name or (name, etype) in seen_entities:
                continue
            seen_entities.add((name, etype))
            self._run(
                "MERGE (e:Entity {name: $name, type: $type}) "
                "SET e.tenant = $tenant, e.acl = $acl, e.unit_id = $unit_id, "
                "e.material_id = $material_id, e.version = $version",
                {
                    "name": name, "type": etype, "tenant": tenant, "acl": acl,
                    "unit_id": unit_id, "material_id": material_id, "version": version,
                },
            )
            written_entities += 1

        # 3) 先清旧边（同 unit_id 重写幂等），再写本次关系
        self._run("MATCH ()-[r:RELATED_TO {unit_id: $unit_id}]->() DELETE r", {"unit_id": unit_id})
        written_relations = 0
        for rel in relations or []:
            relation = str((rel or {}).get("relation") or "").strip().upper()
            source = str((rel or {}).get("source") or "").strip()
            target = str((rel or {}).get("target") or "").strip()
            if relation not in RELATION_TYPES or not source or not target:
                continue
            source_type = str((rel or {}).get("source_type") or "").strip() or "其他"
            target_type = str((rel or {}).get("target_type") or "").strip() or "其他"
            # 每条边必须带 chunk_id 及归属字段（写入后查询再按 tenant/acl 过滤）
            self._run(
                "MATCH (a:Entity {name: $source, type: $source_type}), (b:Entity {name: $target, type: $target_type}) "
                "MERGE (a)-[r:RELATED_TO {relation: $relation, unit_id: $unit_id, chunk_id: $chunk_id}]->(b) "
                "SET r.material_id = $material_id, r.version = $version, r.tenant = $tenant, r.acl = $acl",
                {
                    "source": source, "source_type": source_type,
                    "target": target, "target_type": target_type,
                    "relation": relation, "unit_id": unit_id, "chunk_id": chunk_id,
                    "material_id": material_id, "version": version,
                    "tenant": tenant, "acl": acl,
                },
            )
            written_relations += 1
        return {"entities": written_entities, "relations": written_relations}

    def delete_by_unit_id(self, unit_id: str) -> dict:
        """按 unit_id 删除图谱数据（下架/重传旧版本下架时调用；幂等）。

        删除该单元的 KnowledgeUnitRef、RELATED_TO 边；Entity 节点仅删除“不再被任何其他单元引用”的孤立节点，
        保留仍被其他单元引用的实体。
        返回：{"unit_id": ..., "deleted_edges": n, "deleted_entities": m}
        """
        uid = str(unit_id or "")
        if not uid:
            return {"unit_id": uid, "deleted_edges": 0, "deleted_entities": 0}
        self.ensure_schema()
        edge_rows = self._run("MATCH ()-[r:RELATED_TO {unit_id: $unit_id}]->() DELETE r RETURN count(r) AS c",
                              {"unit_id": uid})
        self._run("MATCH (u:KnowledgeUnitRef {unit_id: $unit_id}) DETACH DELETE u", {"unit_id": uid})
        # 清理孤立实体：不再关联任何单元引用且不再被任何边连接的 Entity
        entity_rows = self._run(
            "MATCH (e:Entity {unit_id: $unit_id}) "
            "WHERE NOT EXISTS { MATCH (e)-[:RELATED_TO]-() } "
            "DETACH DELETE e RETURN count(e) AS c",
            {"unit_id": uid},
        )
        deleted_edges = int((edge_rows[0].get("c") if edge_rows else 0) or 0)
        deleted_entities = int((entity_rows[0].get("c") if entity_rows else 0) or 0)
        return {"unit_id": uid, "deleted_edges": deleted_edges, "deleted_entities": deleted_entities}

    # ------------------------------------------------------------------
    # 查询（1~2 跳；强制 tenant="default" 且 acl 含 "public"）
    # ------------------------------------------------------------------
    def query_facts(self, names: list, max_hops: int = 2, limit: int = DEFAULT_MAX_FACTS) -> list:
        """按实体名称集合查询 1~2 跳关系事实（只返回带 chunk_id 的边事实）。

        参数：
            names: 实体名称列表（由编排层从问题中匹配得到，不调用 LLM）
            max_hops: 跳数（1 或 2；越界收敛到 2）
            limit: 最多返回事实条数
        返回：
            [{"source","source_type","relation","target","target_type","chunk_id",
              "unit_id","material_id","version"}, ...]（去重、按 relation 稳定排序）
        约束：查询条件强制 r.tenant='default' 且 'public' IN r.acl，且只查两端实体同为默认租户公开数据。
        """
        clean_names = [str(n).strip() for n in (names or []) if str(n or "").strip()]
        if not clean_names:
            return []
        hops = 2 if int(max_hops or 1) >= 2 else 1
        params = {
            "names": clean_names,
            "tenant": QUERY_TENANT,
            "acl": QUERY_ACL,
            "limit": int(limit or DEFAULT_MAX_FACTS),
            "relations": list(RELATION_TYPES),
        }
        if hops == 1:
            # 1 跳：起点实体的一跳边；起止实体与边都强制 tenant/acl 过滤
            cypher = (
                "MATCH (a:Entity)-[r:RELATED_TO]->(b:Entity) "
                "WHERE a.name IN $names AND r.relation IN $relations "
                "AND r.tenant = $tenant AND $acl IN r.acl "
                "AND a.tenant = $tenant AND $acl IN a.acl "
                "AND b.tenant = $tenant AND $acl IN b.acl "
                "AND r.chunk_id IS NOT NULL AND r.chunk_id <> '' "
                "RETURN DISTINCT a.name AS source, a.type AS source_type, r.relation AS relation, "
                "b.name AS target, b.type AS target_type, r.chunk_id AS chunk_id, "
                "r.unit_id AS unit_id, r.material_id AS material_id, r.version AS version"
            )
        else:
            # 2 跳：终点必须是 Entity（a -r1-> m -r2-> c），两端与两条边都强制过滤
            cypher = (
                "MATCH (a:Entity)-[r1:RELATED_TO]->(m:Entity)-[r2:RELATED_TO]->(c:Entity) "
                "WHERE a.name IN $names AND r1.relation IN $relations AND r2.relation IN $relations "
                "AND r1.tenant = $tenant AND $acl IN r1.acl "
                "AND r2.tenant = $tenant AND $acl IN r2.acl "
                "AND a.tenant = $tenant AND $acl IN a.acl "
                "AND m.tenant = $tenant AND $acl IN m.acl "
                "AND c.tenant = $tenant AND $acl IN c.acl "
                "AND r1.chunk_id IS NOT NULL AND r1.chunk_id <> '' "
                "AND r2.chunk_id IS NOT NULL AND r2.chunk_id <> '' "
                "RETURN DISTINCT a.name AS source, coalesce(a.type, '') AS source_type, "
                "r1.relation AS relation, m.name AS target, coalesce(m.type, '') AS target_type, "
                "r1.chunk_id AS chunk_id, r1.unit_id AS unit_id, "
                "r1.material_id AS material_id, r1.version AS version "
                "UNION "
                "MATCH (a:Entity)-[r1:RELATED_TO]->(m:Entity)-[r2:RELATED_TO]->(c:Entity) "
                "WHERE a.name IN $names AND r1.relation IN $relations AND r2.relation IN $relations "
                "AND r1.tenant = $tenant AND $acl IN r1.acl "
                "AND r2.tenant = $tenant AND $acl IN r2.acl "
                "AND a.tenant = $tenant AND $acl IN a.acl "
                "AND m.tenant = $tenant AND $acl IN m.acl "
                "AND c.tenant = $tenant AND $acl IN c.acl "
                "AND r1.chunk_id IS NOT NULL AND r1.chunk_id <> '' "
                "AND r2.chunk_id IS NOT NULL AND r2.chunk_id <> '' "
                "RETURN DISTINCT m.name AS source, coalesce(m.type, '') AS source_type, "
                "r2.relation AS relation, c.name AS target, coalesce(c.type, '') AS target_type, "
                "r2.chunk_id AS chunk_id, r2.unit_id AS unit_id, "
                "r2.material_id AS material_id, r2.version AS version"
            )
        rows = self._run(cypher, params)
        # 后置兜底过滤：任何不满足默认租户/公开/关系枚举/带 chunk_id 的事实一律丢弃
        facts: list = []
        seen: set = set()
        for row in rows or []:
            fact = {
                "source": str(row.get("source") or ""),
                "source_type": str(row.get("source_type") or ""),
                "relation": str(row.get("relation") or ""),
                "target": str(row.get("target") or ""),
                "target_type": str(row.get("target_type") or ""),
                "chunk_id": str(row.get("chunk_id") or ""),
                "unit_id": str(row.get("unit_id") or ""),
                "material_id": str(row.get("material_id") or ""),
                "version": str(row.get("version") or ""),
            }
            if not fact["source"] or not fact["target"] or not fact["chunk_id"]:
                continue
            if fact["relation"] not in RELATION_TYPES:
                continue
            key = (fact["source"], fact["relation"], fact["target"], fact["chunk_id"])
            if key in seen:
                continue
            seen.add(key)
            facts.append(fact)
            if len(facts) >= int(limit or DEFAULT_MAX_FACTS):
                break
        return facts

    def list_entity_names(self) -> list:
        """列出默认租户公开实体的名称（供编排层做名称匹配；按长度降序便于优先匹配长名）。"""
        rows = self._run(
            "MATCH (e:Entity {tenant: $tenant}) WHERE $acl IN e.acl "
            "RETURN DISTINCT e.name AS name",
            {"tenant": QUERY_TENANT, "acl": QUERY_ACL},
        )
        names = [str(r.get("name") or "") for r in (rows or []) if str(r.get("name") or "")]
        names.sort(key=lambda n: (-len(n), n))
        return names


# ---------------------------------------------------------------------------
# 模块级单例与注入口
# ---------------------------------------------------------------------------
_store: Optional[GraphStore] = None
_store_lock = threading.Lock()


def get_graph_store(settings: Optional[Any] = None) -> GraphStore:
    """获取模块级图存储（未初始化时按当前配置懒加载；不主动连接）。

    仅当 `graph.enabled=true` 时调用方才会取用；本函数自身不检查开关。
    """
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                if settings is None:
                    from rag.infra.config import get_settings

                    settings = get_settings()
                _store = GraphStore(
                    uri=str(settings.get("graph.uri") or ""),
                    user=str(settings.get("graph.user") or ""),
                    password=str(settings.get("graph.password") or ""),
                    database=str(settings.get("graph.database") or "neo4j"),
                    timeout_seconds=float(settings.get("graph.timeout_seconds") or 5),
                )
    return _store


def set_graph_store(store: Optional[GraphStore]) -> None:
    """注入/替换图存储（依赖注入入口；传 None 恢复按配置懒加载；单测用）。"""
    global _store
    _store = store


def reset_graph_store_for_tests() -> None:
    """清空模块级图存储单例（单测用；不关闭外部注入的实例）。"""
    global _store
    _store = None


__all__ = [
    "CODE_GRAPH_UNAVAILABLE",
    "RELATION_TYPES",
    "QUERY_TENANT",
    "QUERY_ACL",
    "DEFAULT_MAX_FACTS",
    "GraphStore",
    "GraphUnavailableError",
    "get_graph_store",
    "set_graph_store",
    "reset_graph_store_for_tests",
]
