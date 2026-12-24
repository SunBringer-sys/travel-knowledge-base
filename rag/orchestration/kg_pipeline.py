# -*- coding: utf-8 -*-
"""知识图谱支路编排（模块 10 · 知识图谱支路，P2 扩展，默认关闭）。

职责：
  - 导入链侧（best-effort，所有异常只记日志、不向上抛、不阻塞主流程、不改状态机）：
      ingest_unit_graph(unit, material)：调用 llm_gateway + resources/prompts/kg_extract.md 抽取
        entities/relations，清洗后写入图库（幂等，同 unit_id 覆盖）；
      delete_unit_graph(unit_id)：下架 / 重传旧版本下架时按 unit_id 删除图数据；
  - 查询链侧（仅 graph.enabled=true 执行，异常只丢图谱段）：
      query_graph_evidence(query_text)：不调用 LLM，用问题文本与图中实体名做子串匹配，
        查询 1~2 跳事实；每条事实通过边上的 chunk_id 回查业务库 KnowledgeUnit，
        只保留 已发布 + 与资料当前版本一致 的单元，未发布/已下架/旧版本一律丢弃；
  - 开关：graph.enabled 默认 false，关闭时本模块不导入 neo4j、不连接图库、不产生任何调用。
"""
import json
import os
import re
from typing import Any, Optional

from rag.infra.config import get_settings
from rag.infra.errors import BizError
from rag.infra.graph_store import (
    DEFAULT_MAX_FACTS,
    RELATION_TYPES,
    QUERY_ACL,
    QUERY_TENANT,
    get_graph_store,
)
from rag.infra.llm_gateway import get_llm_gateway
from rag.infra.logging import get_logger

logger = get_logger("kg_pipeline")

# 项目根目录：rag/orchestration/kg_pipeline.py → 上三级
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 图谱抽取提示词模板路径
_PROMPT_PATH = os.path.join(_PROJECT_ROOT, "resources", "prompts", "kg_extract.md")

# 查询链图谱证据最多取多少条事实（避免上下文膨胀）
MAX_EVIDENCE_FACTS = 5
# 事实来源名（ContextBlock.origin / 来源标记）
KG_ORIGIN = "知识图谱证据"

# 实体类型兜底（抽取结果未给类型时使用）
DEFAULT_ENTITY_TYPE = "其他"


def graph_enabled(settings: Optional[Any] = None) -> bool:
    """读取 graph.enabled 开关（默认 False）。"""
    s = settings if settings is not None else get_settings()
    try:
        return bool(s.get_bool("graph.enabled", False))
    except Exception:
        return False


def _load_prompt() -> str:
    """读取图谱抽取提示词模板（去掉文件头注释行）。"""
    with open(_PROMPT_PATH, "r", encoding="utf-8") as fh:
        content = fh.read()
    lines = [ln for ln in content.splitlines() if not ln.startswith("# ")]
    return "\n".join(lines).strip()


def _parse_json_object(text: str) -> dict:
    """从模型输出中解析 JSON 对象（兼容 ```json 代码块包裹与前后多余文字）。"""
    raw = str(text or "").strip()
    if not raw:
        return {}
    if raw.startswith("```"):
        # 去掉 Markdown 代码块围栏
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        pass
    # 兜底：截取第一个 { 到最后一个 } 之间的内容再解析
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(raw[start:end + 1])
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def clean_extraction(data: dict) -> tuple:
    """清洗抽取结果：返回 (entities, relations)。

    规则：实体去重（name, type）且名称为空丢弃；关系 relation 必须属于 RELATION_TYPES，
    source/target 非空，且两端实体已在 entities 中（缺失时按默认类型“其他”补入）。
    """
    entities: list = []
    seen: set = set()
    for item in (data or {}).get("entities") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        etype = str(item.get("type") or "").strip() or DEFAULT_ENTITY_TYPE
        if not name or len(name) > 64 or (name, etype) in seen:
            continue
        seen.add((name, etype))
        entities.append({"name": name, "type": etype})
    # 建立名称 → 类型映射（同名多类型时取首个），供关系补齐 source_type/target_type
    type_by_name: dict = {}
    for ent in entities:
        type_by_name.setdefault(ent["name"], ent["type"])

    relations: list = []
    seen_rel: set = set()
    for item in (data or {}).get("relations") or []:
        if not isinstance(item, dict):
            continue
        relation = str(item.get("relation") or "").strip().upper()
        source = str(item.get("source") or "").strip()
        target = str(item.get("target") or "").strip()
        if relation not in RELATION_TYPES or not source or not target:
            continue
        if source == target:
            continue
        source_type = str(item.get("source_type") or "").strip() or type_by_name.get(source) or DEFAULT_ENTITY_TYPE
        target_type = str(item.get("target_type") or "").strip() or type_by_name.get(target) or DEFAULT_ENTITY_TYPE
        # 关系两端的实体若不在 entities 中，补入（带默认类型），保证写入时 MATCH 能命中
        for name, etype in ((source, source_type), (target, target_type)):
            if (name, etype) not in seen and name not in type_by_name:
                seen.add((name, etype))
                type_by_name[name] = etype
                entities.append({"name": name, "type": etype})
        key = (source, source_type, relation, target, target_type)
        if key in seen_rel:
            continue
        seen_rel.add(key)
        relations.append({
            "source": source, "source_type": source_type,
            "target": target, "target_type": target_type,
            "relation": relation,
        })
    return entities, relations


def extract_kg(content: str, llm_gateway: Optional[Any] = None) -> tuple:
    """调用大模型从知识单元正文抽取实体与关系（失败抛异常，由调用方捕获）。"""
    prompt = _load_prompt()
    prompt = prompt.replace("{relation_types}", " / ".join(RELATION_TYPES))
    prompt = prompt.replace("{content}", str(content or ""))
    gateway = llm_gateway if llm_gateway is not None else get_llm_gateway()
    # 非流式 chat：messages 单轮 user，便于复用 llm_gateway 的重试/超时/并发
    text = gateway.chat([{"role": "user", "content": prompt}])
    return clean_extraction(_parse_json_object(text))


def ingest_unit_graph(
    unit: dict,
    material: Optional[dict] = None,
    *,
    settings: Optional[Any] = None,
    graph_store: Optional[Any] = None,
    llm_gateway: Optional[Any] = None,
) -> bool:
    """发布成功后 best-effort 写图（幂等）。

    返回 True 表示写入成功（或开关关闭无需写入）；任何异常只记日志返回 False，
    绝不向上抛，不影响发布状态。
    """
    s = settings if settings is not None else get_settings()
    if not graph_enabled(s):
        return True
    unit_id = str((unit or {}).get("unit_id") or "")
    chunk_id = str((unit or {}).get("chunk_id") or "")
    content = str((unit or {}).get("content") or "")
    if not unit_id or not chunk_id or not content.strip():
        return True
    try:
        entities, relations = extract_kg(content, llm_gateway=llm_gateway)
        if not entities and not relations:
            logger.info("图谱抽取结果为空，跳过写图：unit_id=%s" % unit_id)
            return True
        # 组装写图用的单元信息（tenant/acl 取资料记录，默认 default/["public"]）
        material = material or {}
        unit_info = {
            "unit_id": unit_id,
            "chunk_id": chunk_id,
            "source_material_id": str(unit.get("source_material_id") or material.get("material_id") or ""),
            "source_material_version": str(unit.get("source_material_version") or material.get("version") or ""),
            "tenant": str(material.get("tenant") or QUERY_TENANT),
            "acl": material.get("acl") if isinstance(material.get("acl"), list) else [QUERY_ACL],
        }
        store = graph_store if graph_store is not None else get_graph_store(s)
        store.write_unit_graph(unit=unit_info, entities=entities, relations=relations)
        logger.info("图谱写入成功：unit_id=%s entities=%s relations=%s" % (
            unit_id, len(entities), len(relations)))
        return True
    except Exception as exc:
        # best-effort：只记日志（不打印连接串/密码），不改发布状态
        logger.warning("图谱写入失败（忽略，不影响发布状态）：unit_id=%s（%s）" % (unit_id, type(exc).__name__))
        return False


def delete_unit_graph(
    unit_id: str,
    *,
    settings: Optional[Any] = None,
    graph_store: Optional[Any] = None,
) -> bool:
    """下架 / 重传旧版本下架时 best-effort 按 unit_id 删除图数据（失败不阻塞主流程）。"""
    s = settings if settings is not None else get_settings()
    if not graph_enabled(s):
        return True
    uid = str(unit_id or "")
    if not uid:
        return True
    try:
        store = graph_store if graph_store is not None else get_graph_store(s)
        store.delete_by_unit_id(uid)
        logger.info("图谱删除成功：unit_id=%s" % uid)
        return True
    except Exception as exc:
        logger.warning("图谱删除失败（忽略，不阻塞主流程）：unit_id=%s（%s）" % (uid, type(exc).__name__))
        return False


# ---------------------------------------------------------------------------
# 查询链：按实体名匹配 + 1~2 跳查询 + 回查已发布单元过滤
# ---------------------------------------------------------------------------
def match_entity_names(query_text: str, entity_names: list, limit: int = 5) -> list:
    """不调用 LLM：用问题文本对图中实体名做子串匹配（长名优先），返回命中的实体名列表。"""
    text = str(query_text or "")
    matched: list = []
    for name in sorted([str(n) for n in (entity_names or []) if str(n)], key=lambda n: (-len(n), n)):
        if len(name) < 2:
            continue
        if name.lower() in text.lower():
            matched.append(name)
            if len(matched) >= limit:
                break
    return matched


def _unit_is_active(unit: Optional[dict], chunk_id: str, material: Optional[dict]) -> bool:
    """校验回查到的单元是否可作为证据：已发布、chunk_id 一致、非旧版本。"""
    if not isinstance(unit, dict):
        return False
    if str(unit.get("publish_status") or "") != "已发布":
        return False
    if str(unit.get("chunk_id") or "") != str(chunk_id or ""):
        return False
    if material is not None:
        # 资料当前版本与单元来源版本不一致视为旧版本，丢弃
        current_version = str(material.get("version") or "")
        unit_version = str(unit.get("source_material_version") or "")
        if current_version and unit_version and current_version != unit_version:
            return False
    return True


def query_graph_evidence(
    query_text: str,
    *,
    settings: Optional[Any] = None,
    graph_store: Optional[Any] = None,
    biz_repo: Optional[Any] = None,
    max_hops: int = 2,
) -> dict:
    """查询图谱证据：返回 {"entities": [...], "facts": [...], "dropped": n}（只含已发布单元的事实）。

    步骤：
      1. 图中取默认租户公开实体名 → 与问题文本子串匹配（不调用 LLM）；
      2. 按命中实体名查 1~2 跳事实（每条事实带 chunk_id）；
      3. 用 chunk_id 回查 biz_repo.get_unit_by_chunk_id，只保留 已发布 + 当前版本 的单元；
         未发布 / 已下架 / 旧版本一律丢弃；
      4. 事实去重并限制条数（MAX_EVIDENCE_FACTS）。
    异常向上抛，由调用方（查询链）捕获后只丢图谱段并写 TraceEvent。
    """
    text = str(query_text or "")
    if not text.strip():
        return {"entities": [], "facts": [], "dropped": 0}
    s = settings if settings is not None else get_settings()
    store = graph_store if graph_store is not None else get_graph_store(s)
    entity_names = store.list_entity_names()
    matched = match_entity_names(text, entity_names)
    if not matched:
        return {"entities": [], "facts": [], "dropped": 0}
    raw_facts = store.query_facts(matched, max_hops=max_hops, limit=DEFAULT_MAX_FACTS)

    from rag.infra.biz_repo import get_biz_repo

    repo = biz_repo if biz_repo is not None else get_biz_repo()
    unit_cache: dict = {}
    material_cache: dict = {}
    facts: list = []
    dropped = 0
    seen_chunks: set = set()
    for fact in raw_facts or []:
        chunk_id = str((fact or {}).get("chunk_id") or "")
        if not chunk_id:
            dropped += 1
            continue
        if chunk_id not in unit_cache:
            try:
                unit_cache[chunk_id] = repo.get_unit_by_chunk_id(chunk_id)
            except Exception:
                unit_cache[chunk_id] = None
        unit = unit_cache.get(chunk_id)
        material = None
        if isinstance(unit, dict):
            material_id = str(unit.get("source_material_id") or "")
            # 取该资料最新版本记录（version=None）用于比较单元版本是否为旧版本
            if material_id not in material_cache:
                try:
                    material_cache[material_id] = repo.get_material(material_id) if material_id else None
                except Exception:
                    material_cache[material_id] = None
            material = material_cache.get(material_id)
        if not _unit_is_active(unit, chunk_id, material):
            dropped += 1
            continue
        # 同一条边/同一 chunk 去重
        dedup_key = (fact.get("source"), fact.get("relation"), fact.get("target"), chunk_id)
        if dedup_key in seen_chunks:
            continue
        seen_chunks.add(dedup_key)
        item = dict(fact)
        item["unit_title"] = str((unit or {}).get("title") or "")
        item["unit_content"] = str((unit or {}).get("content") or "")
        facts.append(item)
        if len(facts) >= MAX_EVIDENCE_FACTS:
            break
    return {"entities": matched, "facts": facts, "dropped": dropped}


def format_fact_text(fact: dict) -> str:
    """把一条图事实格式化为可读中文证据文本（供 ContextBlock.text 使用）。"""
    source = str((fact or {}).get("source") or "")
    target = str((fact or {}).get("target") or "")
    relation = str((fact or {}).get("relation") or "")
    content = str((fact or {}).get("unit_content") or "").strip()
    # 原文摘录控制长度，避免图谱段挤占上下文预算
    snippet = content[:160] + ("…" if len(content) > 160 else "")
    line = "图谱关系：%s -[%s]-> %s" % (source, relation, target)
    if snippet:
        line += "；依据原文：%s" % snippet
    return line


__all__ = [
    "MAX_EVIDENCE_FACTS",
    "KG_ORIGIN",
    "graph_enabled",
    "clean_extraction",
    "extract_kg",
    "ingest_unit_graph",
    "delete_unit_graph",
    "match_entity_names",
    "query_graph_evidence",
    "format_fact_text",
]
