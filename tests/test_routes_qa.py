# -*- coding: utf-8 -*-
"""问答接口单测（模块 4 · tests/test_routes_qa.py）。

不连真实 Milvus/MongoDB/MinIO/LLM/网络：喂假 `query_pipeline.ask`（monkeypatch），
使用 create_app + TestClient；限流计数器用例间用 cache.reset_for_tests() 隔离。
覆盖（模块 4 SPEC §7.2）：
  - 4001：JSON 非法、非对象、缺 question、非字符串、空白、超 1000 字、含控制字符
          → HTTP 400 code=4001 且未建立 SSE 流、未调用 ask；
  - 4002：同 IP 第 6 次（默认 5 次/分钟）→ HTTP 429 code=4002，不调用 ask；
  - 正常流：Content-Type text/event-stream（含 Cache-Control/X-Accel-Buffering），
          事件顺序 meta → delta* → citation → done，字段齐全；
  - 拒答流：abstained=true 无 citation 事件、done.answer.citations=[]、message 透传、persisted 透传；
  - error：5004/5005/4005 发 error 事件后结束流（HTTP 200），不带 4001/4002 语义；
          ask 抛未预期异常 → error 4005；
  - persisted=false 透传；category_code 传入被忽略仍正常；
  - Query 字段口径（session_id 为 UUID、user_id=anonymous、acl=["public"]、问题去首尾空格）；
  - trace_id/record_id 前缀与格式；
  - 断连：发起前已断开 → 不调用 ask（ask 调用计数为 0）。
"""
import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from rag.api import routes_qa
from rag.api.app import create_app
from rag.contracts.models import Answer, Query
from rag.infra import cache as cache_mod
from rag.infra.config import Settings, set_settings


# ======================================================================
# 公共桩与工具
# ======================================================================
class FakeAsk:
    """假 query_pipeline.ask：按预设行为回调/返回 QueryResult，并记录调用入参。"""

    def __init__(self, behavior=None):
        # behavior(query, callbacks, record_id, trace_id) -> QueryResult；None 时返回正常结果
        self.behavior = behavior
        self.calls = []

    def __call__(self, query, callbacks=None, *, record_id="", trace_id=""):
        self.calls.append({
            "query": query, "record_id": record_id, "trace_id": trace_id,
            "callbacks": callbacks,
        })
        if self.behavior is not None:
            return self.behavior(query, callbacks, record_id, trace_id)
        callbacks.on_meta({
            "trace_id": trace_id, "record_id": record_id,
            "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False,
        })
        callbacks.on_delta("从浦东机场到外滩可乘地铁 2 号线")
        callbacks.on_delta(" [1]。")
        callbacks.on_citation([{
            "cid": 1, "origin": "上海交通指南 › 机场交通 › 第 3 行", "chunk_id": "chk_1",
            "material_title": "上海交通指南", "unit_title": "浦东机场到市区交通",
            "text": "从浦东机场可乘地铁 2 号线",
        }])
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(
                text="从浦东机场到外滩可乘地铁 2 号线 [1]。",
                citations=[[1, "上海交通指南 › 机场交通 › 第 3 行"]],
                abstained=False, trace_id=trace_id,
            ),
            abstained=False, hit_material=True,
            citations_detail=[{
                "cid": 1, "origin": "上海交通指南 › 机场交通 › 第 3 行", "chunk_id": "chk_1",
                "material_title": "上海交通指南", "unit_title": "浦东机场到市区交通",
                "text": "从浦东机场可乘地铁 2 号线",
            }],
            message=None, persisted=True, trace_id=trace_id, record_id=record_id,
            strategy="retrieve", cached=False, error=None,
        )


def _parse_sse(text: str) -> list:
    """解析 SSE 文本为 [(event, data_dict), ...]（按空行分块）。"""
    result = []
    for block in str(text or "").split("\n\n"):
        block = block.strip("\r\n")
        if not block:
            continue
        event_name = ""
        data_lines = []
        for line in block.split("\n"):
            line = line.rstrip("\r")
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].lstrip())
        if event_name:
            raw = "\n".join(data_lines)
            result.append((event_name, json.loads(raw) if raw else {}))
    return result


def _settings(tmp_path, **extra):
    """测试用配置：SQLite/日志写临时目录；可传入问答相关配置覆盖。"""
    values = {
        "sqlite.path": str(tmp_path / "app.db"),
        "logging.path": str(tmp_path / "logs" / "app.log"),
    }
    values.update(extra)
    return Settings(values)


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    """构造 TestClient 工厂：每个用例注入假 ask、重置缓存/限流并恢复。"""
    cache_mod.reset_for_tests()
    fake = FakeAsk()
    monkeypatch.setattr(routes_qa.query_pipeline, "ask", fake)
    created = []

    def _factory(**extra):
        app = create_app(settings=_settings(tmp_path, **extra), static_dir=str(tmp_path / "no_static"))
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        created.append(client)
        return client

    yield _factory, fake
    for c in created:
        c.__exit__(None, None, None)
    cache_mod.reset_for_tests()
    set_settings(Settings())


# ======================================================================
# 4001 参数校验（HTTP 400 JSON，不建立 SSE 流，不调用 ask）
# ======================================================================
def test_invalid_payloads_return_4001_without_sse(make_client):
    """各类非法请求体 → HTTP 400 code=4001，非 SSE，未调用 query_pipeline.ask。"""
    factory, fake = make_client
    client = factory()
    invalid_bodies = [
        ("{bad json", "application/json"),
        ("[1, 2]", "application/json"),
        ('"just string"', "application/json"),
        ("{}", "application/json"),
        ('{"question": 123}', "application/json"),
        ('{"question": null}', "application/json"),
        ('{"question": "   "}', "application/json"),
        (json.dumps({"question": "长" * 1001}), "application/json"),
        (json.dumps({"question": "带控制字符\u0007的问题"}), "application/json"),
        (json.dumps({"question": "带换行\n的问题"}), "application/json"),
    ]
    for body, ctype in invalid_bodies:
        resp = client.post("/api/qa/ask", content=body.encode("utf-8"),
                           headers={"Content-Type": ctype})
        assert resp.status_code == 400, body[:40]
        assert resp.headers["content-type"].startswith("application/json")
        payload = resp.json()
        assert payload["code"] == 4001 and payload["data"] is None
        assert payload["message"] and isinstance(payload["message"], str)
    assert fake.calls == []


def test_question_length_limit_configurable(make_client):
    """问题长度上限读 qa.question_max_length：设为 5 时 6 个字 → 4001。"""
    factory, fake = make_client
    client = factory(**{"qa.question_max_length": 5})
    ok = client.post("/api/qa/ask", json={"question": "五个字问题"})
    assert ok.status_code == 200
    resp = client.post("/api/qa/ask", json={"question": "超过五个字的问题啦"})
    assert resp.status_code == 400 and resp.json()["code"] == 4001
    assert "5" in resp.json()["message"]


# ======================================================================
# 4002 限流（HTTP 429）
# ======================================================================
def test_rate_limit_returns_4002_on_sixth_request(make_client):
    """同 IP 默认 5 次/分钟：前 5 次通过，第 6 次 HTTP 429 code=4002，不调用 ask。"""
    factory, fake = make_client
    client = factory()
    for i in range(5):
        resp = client.post("/api/qa/ask", json={"question": "第 %d 个问题" % i})
        assert resp.status_code == 200, i
    assert len(fake.calls) == 5
    resp = client.post("/api/qa/ask", json={"question": "第六个问题"})
    assert resp.status_code == 429
    body = resp.json()
    assert body["code"] == 4002 and body["data"] is None
    assert body["message"] == "请求过于频繁，请稍后再试"
    assert len(fake.calls) == 5


def test_rate_limit_reset_after_cache_reset(make_client):
    """限流计数重置后（cache.reset_for_tests）可再次请求；上限可配置。"""
    factory, fake = make_client
    client = factory(**{"qa.rate_limit_per_minute": 2})
    assert client.post("/api/qa/ask", json={"question": "问题一"}).status_code == 200
    assert client.post("/api/qa/ask", json={"question": "问题二"}).status_code == 200
    assert client.post("/api/qa/ask", json={"question": "问题三"}).status_code == 429
    cache_mod.reset_for_tests()
    assert client.post("/api/qa/ask", json={"question": "问题四"}).status_code == 200
    assert len(fake.calls) == 3


# ======================================================================
# 正常 SSE 流：事件顺序与字段
# ======================================================================
def test_normal_sse_event_order_and_fields(make_client):
    """正常流：meta → delta* → citation → done；响应头与各事件字段齐全。"""
    factory, fake = make_client
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "  浦东机场怎么去外滩？  "})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers.get("cache-control") == "no-cache"
    assert resp.headers.get("x-accel-buffering") == "no"

    events = _parse_sse(resp.text)
    kinds = [e[0] for e in events]
    assert kinds == ["meta", "delta", "delta", "citation", "done"]

    call = fake.calls[0]
    meta = events[0][1]
    assert set(meta.keys()) == {"trace_id", "record_id", "strategy", "lanes", "cached"}
    assert meta["trace_id"] == call["trace_id"] and meta["record_id"] == call["record_id"]
    assert meta["trace_id"].startswith("trc_") and meta["record_id"].startswith("qa_")
    assert meta["strategy"] == "retrieve" and meta["lanes"] == ["dense", "sparse"]
    assert meta["cached"] is False

    assert events[1][1] == {"text": "从浦东机场到外滩可乘地铁 2 号线"}
    assert events[2][1] == {"text": " [1]。"}

    citation = events[3][1]
    assert set(citation.keys()) == {"citations"}
    item = citation["citations"][0]
    assert set(item.keys()) == {"cid", "origin", "chunk_id", "material_title", "unit_title", "text"}
    assert item["cid"] == 1 and item["chunk_id"] == "chk_1"

    done = events[4][1]
    assert set(done.keys()) == {"answer", "abstained", "record_id", "message", "persisted"}
    assert set(done["answer"].keys()) == {"text", "citations", "abstained", "trace_id"}
    assert done["answer"]["text"] == "从浦东机场到外滩可乘地铁 2 号线 [1]。"
    assert done["answer"]["citations"] == [[1, "上海交通指南 › 机场交通 › 第 3 行"]]
    assert done["answer"]["abstained"] is False
    assert done["answer"]["trace_id"] == call["trace_id"]
    assert done["abstained"] is False and done["record_id"] == call["record_id"]
    assert done["message"] is None and done["persisted"] is True


def test_query_field_conventions_and_category_code_ignored(make_client):
    """Query 口径：question 去首尾空格、session_id 为 UUID、user_id=anonymous、acl=[public]；
    category_code 按 T7 默认忽略（传了不报错、仍正常回答）。"""
    factory, fake = make_client
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "  西湖怎么玩？  ", "category_code": "attraction"})
    assert resp.status_code == 200
    q = fake.calls[0]["query"]
    assert isinstance(q, Query)
    assert q.text == "西湖怎么玩？"
    assert q.user_id == "anonymous" and q.acl == ["public"]
    # session_id 为合法 UUID
    parsed = uuid.UUID(str(q.session_id))
    assert str(parsed) == str(q.session_id)


def test_persisted_false_passthrough(make_client):
    """落库失败：done.persisted=false 原样透传，回答仍完整返回。"""
    factory, _ = make_client

    def behavior(query, callbacks, record_id, trace_id):
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id,
                           "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False})
        callbacks.on_delta("回答正文 [1]。")
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(text="回答正文 [1]。", citations=[[1, "o"]], abstained=False, trace_id=trace_id),
            abstained=False, hit_material=True, persisted=False,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False, error=None,
        )

    routes_qa.query_pipeline.ask = behavior
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "问题"})
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["meta", "delta", "done"]
    assert events[-1][1]["persisted"] is False
    assert events[-1][1]["answer"]["text"] == "回答正文 [1]。"


# ======================================================================
# 拒答流与错误流
# ======================================================================
def test_abstain_stream_has_no_citation_and_passes_message(make_client):
    """拒答流：无 citation 事件；done.answer.citations=[]、message={type,text}、persisted 透传。"""
    factory, _ = make_client
    msg = {"type": "资料不足", "text": "未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。"}

    def behavior(query, callbacks, record_id, trace_id):
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id,
                           "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False})
        callbacks.on_delta(msg["text"])
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(text=msg["text"], citations=[], abstained=True, trace_id=trace_id),
            abstained=True, hit_material=False, citations_detail=[], message=msg,
            persisted=True, trace_id=trace_id, record_id=record_id, strategy="retrieve",
            cached=False, error=None,
        )

    routes_qa.query_pipeline.ask = behavior
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "帮我订机票"})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["meta", "delta", "done"]
    done = events[-1][1]
    assert done["abstained"] is True and done["answer"]["abstained"] is True
    assert done["answer"]["citations"] == []
    assert done["message"] == msg and done["persisted"] is True


@pytest.mark.parametrize("code,message", [
    (5004, "回答生成失败，请稍后重试"),
    (5005, "依赖服务不可用，请稍后重试"),
    (4005, "服务异常，请稍后重试"),
])
def test_error_result_sends_error_event_and_ends_stream(make_client, code, message):
    """error 结果（5004/5005/4005）：发 error 事件后结束流（HTTP 200），不发 done。"""
    factory, _ = make_client

    def behavior(query, callbacks, record_id, trace_id):
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id,
                           "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False})
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(text="", citations=[], abstained=True, trace_id=trace_id),
            abstained=True, hit_material=True, persisted=True,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False,
            error={"code": code, "message": message},
        )

    routes_qa.query_pipeline.ask = behavior
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "问题"})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["meta", "error"]
    err = events[-1][1]
    assert set(err.keys()) == {"code", "message", "trace_id"}
    assert err["code"] == code and err["message"] == message
    assert err["trace_id"].startswith("trc_")
    assert err["code"] not in (4001, 4002)


def test_ask_unexpected_exception_sends_error_4005(make_client):
    """假 ask 抛未预期异常：SSE 内发 error 4005（HTTP 仍 200）后结束流。"""
    factory, _ = make_client

    def behavior(query, callbacks, record_id, trace_id):
        raise RuntimeError("boom")

    routes_qa.query_pipeline.ask = behavior
    client = factory()
    resp = client.post("/api/qa/ask", json={"question": "问题"})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["error"]
    err = events[0][1]
    assert err["code"] == 4005 and err["message"] == "服务异常，请稍后重试"
    assert err["trace_id"].startswith("trc_")


# ======================================================================
# 断连
# ======================================================================
class _DisconnectedRequest:
    """假 Request：is_disconnected 始终返回 True（发起 ask 前已断开）。"""

    def __init__(self, results):
        self._results = list(results)
        self.calls = 0

    async def is_disconnected(self):
        self.calls += 1
        if self._results:
            return bool(self._results.pop(0))
        return True


def test_disconnect_before_ask_does_not_call_pipeline(make_client, monkeypatch):
    """发起 ask 前已断开：不调用 query_pipeline.ask（调用计数 0），流立即结束。"""
    factory, fake = make_client
    req = _DisconnectedRequest([True])
    query = Query(text="问题", session_id="sid", user_id="anonymous", acl=["public"])

    async def _collect():
        chunks = []
        async for chunk in routes_qa._event_stream(req, query, "qa_x", "trc_x"):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(_collect())
    assert chunks == []
    assert fake.calls == []
    assert req.calls >= 1


def test_disconnect_mid_stream_stops_pushing(make_client, monkeypatch):
    """流中途断连：停止继续向前端推送并结束流（不产出后续事件）。"""
    factory, _ = make_client

    def behavior(query, callbacks, record_id, trace_id):
        callbacks.on_meta({"trace_id": trace_id, "record_id": record_id,
                           "strategy": "retrieve", "lanes": ["dense", "sparse"], "cached": False})
        callbacks.on_delta("回答")
        return routes_qa.query_pipeline.QueryResult(
            answer=Answer(text="回答", citations=[], abstained=False, trace_id=trace_id),
            abstained=False, hit_material=False, persisted=True,
            trace_id=trace_id, record_id=record_id, strategy="retrieve", cached=False, error=None,
        )

    routes_qa.query_pipeline.ask = behavior
    # 第一次 is_disconnected（发起前）返回 False，之后返回 True（模拟中途断连）
    req = _DisconnectedRequest([False])
    query = Query(text="问题", session_id="sid", user_id="anonymous", acl=["public"])

    async def _collect():
        chunks = []
        async for chunk in routes_qa._event_stream(req, query, "qa_y", "trc_y"):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(_collect())
    # 中途断连：meta 等事件不再推送
    assert chunks == []


__all__ = []
