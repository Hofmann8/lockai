"""外接服务（LockCloud 的 MCP）：拉工具列表、转发调用、执行类工具的确认门、卡片上点确认 / 放弃。

工具列表取自 LockCloud 仓库导出的真实 tools/list（tests/fixtures/lockcloud_tools.json，2026-11-24），
对方用 httpx.MockTransport 扮演，不连网。
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

if "boto3" not in sys.modules:
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: None
    sys.modules["boto3"] = boto3

import httpx
import pytest

from services import ai as ai_module
from services.ai import AIService
from services.connector_cards import card_action, collect_previews, history_line
from services.connectors import AUTH_EXPIRED, ConnectorHub

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "lockcloud_tools.json").read_text(encoding="utf-8"))
SPEC = {"name": "LockCloud", "url": "https://cloud.example/api/mcp", "audience": "lockcloud", "icon": "cloud", "prompt": "可以查阅和整理团队的资料库 LockCloud。",
        "drafts": {"apply": "cloud_apply", "discard": "cloud_discard", "argument": "changeset_id"}}

DRAFT = {"id": "c_1", "title": "整理例训", "status": "pending", "link": "https://cloud.example/drafts?id=c_1",
         "steps": [{"step": 1, "title": "移到回收站", "parts": [{"mode": "direct", "count": 2, "files": ["a.mp4", "b.mp4"]}]}]}


class FakeCloud:
    """扮演 LockCloud 的 /api/mcp，记下收到的每个请求"""

    def __init__(self):
        self.requests: list[tuple[dict, dict]] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((dict(request.headers), body))
        if self.down:
            return httpx.Response(502)
        if request.headers.get("authorization") == "Bearer bad":
            return httpx.Response(401, headers={"WWW-Authenticate": "Bearer"})
        method = body["method"]
        if method == "initialize":
            return self.ok(body, {"protocolVersion": "2025-11-25", "instructions": FIXTURE["instructions"]})
        if method == "tools/list":
            return self.ok(body, {"tools": FIXTURE["tools"]})
        name, args = body["params"]["name"], body["params"]["arguments"]
        if name == "cloud_propose":
            data = DRAFT
        elif name == "cloud_apply":
            data = {**DRAFT, "status": "applied", "result": [{"step": 1, "mode": "direct", "ok": 2}], "can_undo": True}
        elif name == "cloud_discard":
            data = {**DRAFT, "status": "discarded"}
        elif name == "cloud_search":
            data = {"results": [{"name": "a.jpg", "preview_url": "https://oss/a.jpg?sig", "link": "https://cloud/f/1"},
                                {"name": "b.mp4", "frame_url": "https://oss/b.jpg", "t": 12}]}
        elif name == "cloud_file" and args.get("file_id") == 404:
            return self.ok(body, {"content": [{"type": "text", "text": "没有这个文件"}], "isError": True})
        else:
            data = {"activities": [{"date": "2026-11-22", "weekday": "周日", "name": "例训"}]}
        return self.ok(body, {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                              "structuredContent": data, "isError": False})

    @staticmethod
    def ok(body, result):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def calls(self, method="tools/call"):
        return [b for _, b in self.requests if b["method"] == method]


@pytest.fixture
def cloud():
    return FakeCloud()


@pytest.fixture
def hub(cloud):
    return ConnectorHub([SPEC], transport=httpx.MockTransport(cloud))


class FakeAuth:
    """登录的用户：按服务换令牌（测试里直接给固定的令牌，记下换过哪些 audience）"""

    def __init__(self, token="tok"):
        self.token = token
        self.audiences = []

    def token_for(self, audience):
        self.audiences.append(audience)
        return self.token


def _service(hub):
    service = AIService.__new__(AIService)
    service.connectors = hub
    return service


def _drain(gen):
    events = []
    try:
        while True:
            events.append(next(gen))
    except StopIteration as stop:
        return events, stop.value


# ------------------------------------------------------------------ 工具列表

def test_catalog_turns_tools_list_into_functions(hub, cloud):
    catalog = hub.catalog(lambda aud: "tok")
    (connector, tools), = catalog
    assert len(tools) == 14 and connector.instructions.startswith("LockCloud 是")
    apply = connector.find("cloud_apply")
    assert apply.destructive and apply.title == "执行草案"
    assert not connector.find("cloud_propose").destructive
    fn = connector.find("cloud_activities").function()
    assert fn["function"]["parameters"] == next(t["inputSchema"] for t in FIXTURE["tools"] if t["name"] == "cloud_activities")
    headers, _ = cloud.requests[0]
    assert headers["authorization"] == "Bearer tok" and headers["x-client-name"] == "LockAI"
    # 一小时内不再拉
    hub.catalog(lambda aud: "another")
    assert len(cloud.calls("tools/list")) == 1


def test_catalog_skips_service_when_unreachable_and_retries_later(hub, cloud):
    cloud.down = True
    assert hub.catalog(lambda aud: "tok") == []
    cloud.down = False
    assert hub.catalog(lambda aud: "tok") == []  # 2 分钟内不再试，聊天不被拖慢
    assert len(cloud.calls("initialize")) == 1
    connector = hub.connectors[0]
    connector._retry_after = 0
    assert len(hub.catalog(lambda aud: "tok")[0][1]) == 14


def test_bad_token_does_not_block_others(hub, cloud):
    assert hub.catalog(lambda aud: "bad") == []
    assert len(hub.catalog(lambda aud: "tok")[0][1]) == 14


def test_no_token_no_tools(hub, cloud):
    assert hub.catalog(lambda aud: "") == []
    assert cloud.requests == []


def test_tokens_are_exchanged_per_service_only_when_needed(hub, cloud):
    asked = []
    hub.catalog(lambda aud: asked.append(aud) or "tok")
    hub.catalog(lambda aud: asked.append(aud) or "tok")  # 工具列表有缓存，不再换令牌
    assert asked == ["lockcloud"]
    service = _service(hub)
    auth = FakeAuth()
    _drain(service._execute_tool_call(
        {"name": "cloud_overview", "arguments": {}}, tool_trace=[], assistant_message_id="m", user_id="1",
        session_id=None, current_user_images=[], current_user_message_id=None, turn={"auth": auth}))
    assert auth.audiences == ["lockcloud"]
    assert cloud.requests[-1][0]["authorization"] == "Bearer tok"
    trace: list = []
    _, text = _drain(service._execute_tool_call(
        {"name": "cloud_overview", "arguments": {}}, tool_trace=trace, assistant_message_id="m", user_id="1",
        session_id=None, current_user_images=[], current_user_message_id=None, turn={"auth": FakeAuth("")}))
    assert trace[0]["failure"] == "auth" and "重新登录" in text


# ------------------------------------------------------------------ 调用

def test_call_passes_text_errors_and_failures(hub, cloud):
    connector = hub.catalog(lambda aud: "tok")[0][0]
    ok = connector.call("tok", "cloud_activities", {"date_from": "2026-11-01"})
    assert not ok.is_error and ok.data["activities"][0]["name"] == "例训" and json.loads(ok.text) == ok.data
    sent = cloud.calls()[-1]
    assert sent["params"] == {"name": "cloud_activities", "arguments": {"date_from": "2026-11-01"}}
    missing = connector.call("tok", "cloud_file", {"file_id": 404})
    assert missing.is_error and missing.text == "没有这个文件" and not missing.failure
    expired = connector.call("bad", "cloud_overview", {})
    assert expired.failure == "auth" and expired.text == AUTH_EXPIRED
    cloud.down = True
    down = connector.call("tok", "cloud_overview", {})
    assert down.failure == "unavailable" and "暂时不可用" in down.text


# ------------------------------------------------------------------ 聊天里的流程

def test_read_tool_runs_and_leaves_card(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    events, text = _drain(service._execute_tool_call(
        {"name": "cloud_search", "arguments": {"query": "wave"}}, tool_trace=trace, assistant_message_id="m",
        user_id="1", session_id=None, current_user_images=[], current_user_message_id=None, turn={"auth": FakeAuth()}))
    assert [e["type"] for e in events] == ["connector_start", "connector_end"]
    assert events[0]["_append_marker"] and events[0]["title"] == "按画面和人搜索"
    card = trace[0]
    assert card["kind"] == "connector" and card["success"] and card["service"] == "LockCloud"
    # 图标名来自 connectors.json，卡片和事件里都带着
    assert card["icon"] == "cloud" and events[0]["icon"] == "cloud"
    assert [p["url"] for p in card["previews"]] == ["https://oss/a.jpg?sig", "https://oss/b.jpg"]
    assert json.loads(text)["results"][0]["name"] == "a.jpg"


def test_propose_becomes_draft_card_and_model_is_told_not_to_apply(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    _, text = _drain(service._execute_tool_call(
        {"name": "cloud_propose", "arguments": {"title": "整理例训", "ops": []}}, tool_trace=trace,
        assistant_message_id="m", user_id="1", session_id=None, current_user_images=[], current_user_message_id=None,
        turn={"auth": FakeAuth()}))
    assert trace[0]["draft"]["id"] == "c_1"
    assert "不要自己调用 cloud_apply" in text


def test_destructive_tool_is_not_executed_without_click(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = [{"kind": "connector", "draft": DRAFT}]
    events, text = _drain(service._execute_tool_call(
        {"name": "cloud_apply", "arguments": {"changeset_id": "c_1"}}, tool_trace=trace, assistant_message_id="m",
        user_id="1", session_id=None, current_user_images=[], current_user_message_id=None, turn={"auth": FakeAuth()}))
    assert cloud.calls() == []  # 没有发给 LockCloud
    card = trace[-1]
    assert card["confirm"] == {"tool": "cloud_apply"} and card["draft"]["title"] == "整理例训"
    assert events[-1]["confirm"] and "不要再调用" in text


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def get(self, key):
        return self.rows.get(key)

    def filter_by(self, **_):
        return self

    def order_by(self, *_):
        return self

    def limit(self, _):
        return list(self.rows.values())


def _with_message(monkeypatch, traces):
    message = types.SimpleNamespace(id="m0", session_id="s1", tool_trace=json.dumps(traces, ensure_ascii=False))
    monkeypatch.setattr(ai_module, "ChatMessage", types.SimpleNamespace(query=_Query({"m0": message}),
                                                                         created_at=types.SimpleNamespace(desc=lambda: 0)))
    monkeypatch.setattr(ai_module, "db", types.SimpleNamespace(session=types.SimpleNamespace(commit=lambda: None)))
    return message


def _click(service, choice, index=0):
    llm_messages: list = []
    trace: list = []
    content: list = []
    events, _ = _drain(service._run_card_action(
        {"message_id": "m0", "trace_index": index, "choice": choice}, session=types.SimpleNamespace(id="s1"),
        tool_trace=trace, assistant_message_id="m1", user_id="1", llm_messages=llm_messages, content_parts=content,
        turn={"auth": FakeAuth()}))
    return events, trace, llm_messages, content


def test_confirm_on_draft_card_applies_and_hands_result_to_model(hub, cloud, monkeypatch):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    message = _with_message(monkeypatch, [{"kind": "connector", "service": "LockCloud", "tool": "cloud_propose",
                                           "draft": DRAFT, "success": True}])
    events, trace, llm_messages, content = _click(service, "confirm")
    assert cloud.calls()[-1]["params"] == {"name": "cloud_apply", "arguments": {"changeset_id": "c_1"}}
    assert events[0] == {"type": "card_decided", "message_id": "m0", "trace_index": 0, "decision": "confirmed"}
    assert json.loads(message.tool_trace)[0]["decision"] == "confirmed"
    assert trace[0]["draft"]["status"] == "applied" and content == ["<!--tool:0-->"]
    # 按入口工具的写法记进对话
    fn = llm_messages[0]["tool_calls"][0]["function"]
    assert fn["name"] == "lockcloud"
    assert json.loads(fn["arguments"]) == {"tool": "cloud_apply", "arguments": {"changeset_id": "c_1"}}
    assert json.loads(llm_messages[1]["content"])["status"] == "applied"
    # 同一张卡片不能再点
    events, _, llm_messages, _ = _click(service, "confirm")
    assert events == [] and "已经处理过了" in llm_messages[0]["content"]


def test_cancel_on_draft_card_discards(hub, cloud, monkeypatch):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    _with_message(monkeypatch, [{"kind": "connector", "service": "LockCloud", "draft": DRAFT, "success": True}])
    _, trace, _, _ = _click(service, "cancel")
    assert cloud.calls()[-1]["params"]["name"] == "cloud_discard" and trace[0]["draft"]["status"] == "discarded"


def test_confirm_card_runs_the_held_call_and_cancel_runs_nothing(hub, cloud, monkeypatch):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    held = {"kind": "connector", "service": "LockCloud", "tool": "cloud_undo", "arguments": {"changeset_id": "c_1"},
            "confirm": {"tool": "cloud_undo"}, "success": True}
    _with_message(monkeypatch, [held, dict(held)])
    _click(service, "confirm", 0)
    assert cloud.calls()[-1]["params"] == {"name": "cloud_undo", "arguments": {"changeset_id": "c_1"}}
    before = len(cloud.calls())
    events, trace, llm_messages, _ = _click(service, "cancel", 1)
    assert len(cloud.calls()) == before and trace == [] and llm_messages == []
    assert events[0]["decision"] == "cancelled"


def test_card_from_another_session_is_ignored(hub, cloud, monkeypatch):
    service = _service(hub)
    message = _with_message(monkeypatch, [{"kind": "connector", "service": "LockCloud", "draft": DRAFT}])
    message.session_id = "someone-else"
    events, _, llm_messages, _ = _click(service, "confirm")
    assert events == [] and cloud.calls() == [] and "找不到" in llm_messages[0]["content"]


# ------------------------------------------------------------------ 历史和提示词

def test_history_lines_keep_draft_ids():
    line = history_line({"kind": "connector", "service": "LockCloud", "tool": "cloud_apply",
                         "arguments": {"changeset_id": "c_1"}, "success": True,
                         "draft": {**DRAFT, "status": "applied"}, "summary": "{...}"})
    assert "c_1" in line and "status=applied" in line
    held = history_line({"kind": "connector", "service": "LockCloud", "tool": "cloud_undo", "arguments": {},
                         "confirm": {"tool": "cloud_undo"}, "decision": "cancelled", "success": True})
    assert "用户取消了" in held


def test_prompt_includes_service_instructions_and_gate(hub, cloud):
    prompt = AIService._connector_prompt(hub.catalog(lambda aud: "tok"))
    assert prompt.startswith("可以查阅和整理团队的资料库 LockCloud。") and "cloud_propose" in prompt and "确认卡片" in prompt


def test_card_action_rules():
    drafts = SPEC["drafts"]
    assert card_action({"draft": DRAFT}, "confirm", drafts) == ("cloud_apply", {"changeset_id": "c_1"})
    with pytest.raises(ValueError):
        card_action({"draft": {**DRAFT, "status": "applied"}}, "confirm", drafts)
    assert collect_previews({"a": [{"preview_url": "ftp://x"}]}) == []


def test_connectors_json_entries_are_complete():
    """仓库里登记的每个外接服务：有地址、令牌接收方、草案的执行和放弃工具"""
    from services.connectors import load_specs
    specs = load_specs()
    assert {s["name"] for s in specs} >= {"LockCloud", "LockPlan", "LockMusic"}
    for spec in specs:
        assert spec["url"].startswith("https://") and spec["audience"] and spec["icon"]
        assert {"apply", "discard", "argument"} <= set(spec["drafts"])


# ------------------------------------------------------------------ 按需加载：每个服务一个入口

def _gateway_call(service, arguments, trace=None, confirmed=False):
    call = {"name": "lockcloud", "arguments": arguments}
    if confirmed:
        call["confirmed"] = True
    return _drain(service._execute_tool_call(
        call, tool_trace=trace if trace is not None else [], assistant_message_id="m", user_id="1",
        session_id=None, current_user_images=[], current_user_message_id=None, turn={"auth": FakeAuth()}))


def test_gateway_lists_operations_with_parameter_names_only(hub, cloud):
    from services.tokens import count_prompt
    (connector, tools), = hub.catalog(lambda aud: "tok")
    fn = connector.gateway(tools)["function"]
    assert fn["name"] == "lockcloud"
    assert fn["parameters"]["properties"]["tool"]["enum"] == [t["name"] for t in FIXTURE["tools"]]
    assert fn["parameters"]["required"] == ["tool"]
    for tool in tools:
        assert f"{tool.name}({tool.signature()})（{tool.title}）" in fn["description"]
    # 参数名都在，可选的带 ?；必填的不带
    assert "cloud_coverage(date_from, date_to, expected?, require?)" in fn["description"]
    assert "cloud_overview()（" in fn["description"]
    assert "cloud_apply(changeset_id)（执行草案）（要用户在卡片上确认）" in fn["description"]
    # 类型、说明这些完整定义不在工具列表里：比全量加载小得多
    full = count_prompt([], [t.function() for t in tools])
    lean = count_prompt([], [connector.gateway(tools)])
    assert lean * 3 < full


def test_wrong_or_missing_argument_names_are_sent_back_with_the_manual(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    # 猜错名字：不发请求、不出卡片，退回哪里不对和正确的参数名，附完整说明
    events, text = _gateway_call(service, {"tool": "cloud_activities", "arguments": {"start": "2026-12-08", "date_to": "2026-12-20"}}, trace)
    assert events == [] and trace == [] and cloud.calls() == []
    assert "不认识的参数 start" in text and "date_from?" in text and "还没有执行" in text
    # 缺必填
    events, text = _gateway_call(service, {"tool": "cloud_coverage", "arguments": {"date_from": "2026-12-01"}}, trace)
    assert events == [] and cloud.calls() == [] and "缺少必填参数 date_to" in text
    # 要确认的操作也一样：参数不对就不出确认卡片
    events, text = _gateway_call(service, {"tool": "cloud_apply", "arguments": {"id": "c1"}}, trace)
    assert events == [] and trace == [] and "不认识的参数 id" in text and "缺少必填参数 changeset_id" in text


def test_argument_check_follows_the_schema():
    from services.connectors import RemoteTool
    strict = RemoteTool(service="S", name="op", title="T", description="d",
                        schema={"type": "object", "properties": {"a": {}, "b": {}}, "required": ["a"]})
    assert strict.signature() == "a, b?"
    assert strict.check_arguments({"a": 1}) == "" and strict.check_arguments({"a": 1, "b": 2}) == ""
    assert "不认识的参数 c" in strict.check_arguments({"a": 1, "c": 3})
    # 定义里允许额外参数、或者根本没列参数的，只查必填
    loose = RemoteTool(service="S", name="op", title="T", description="d",
                       schema={"type": "object", "properties": {"a": {}}, "additionalProperties": True})
    assert loose.check_arguments({"a": 1, "x": 2}) == ""
    bare = RemoteTool(service="S", name="op", title="T", description="d", schema={"type": "object"})
    assert bare.check_arguments({"anything": 1}) == "" and bare.signature() == ""


def test_gateway_without_arguments_returns_the_manual_and_runs_nothing(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    events, text = _gateway_call(service, {"tool": "cloud_activities"}, trace)
    assert events == [] and trace == [] and cloud.calls() == []
    schema = next(t["inputSchema"] for t in FIXTURE["tools"] if t["name"] == "cloud_activities")
    assert json.dumps(schema, ensure_ascii=False, separators=(",", ":")) in text and "还没有执行" in text


def test_gateway_runs_the_operation_like_a_direct_tool(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    events, text = _gateway_call(service, {"tool": "cloud_search", "arguments": {"query": "wave"}}, trace)
    assert cloud.calls()[-1]["params"] == {"name": "cloud_search", "arguments": {"query": "wave"}}
    assert [e["type"] for e in events] == ["connector_start", "connector_end"]
    assert trace[0]["tool"] == "cloud_search" and trace[0]["service"] == "LockCloud"
    # 参数是 JSON 字符串、空对象也行
    _gateway_call(service, {"tool": "cloud_overview", "arguments": "{}"})
    assert cloud.calls()[-1]["params"] == {"name": "cloud_overview", "arguments": {}}


def test_gateway_keeps_the_confirm_gate_and_reports_bad_input(hub, cloud):
    service = _service(hub)
    hub.catalog(lambda aud: "tok")
    trace: list = []
    events, text = _gateway_call(service, {"tool": "cloud_apply", "arguments": {"changeset_id": "c_1"}}, trace)
    assert cloud.calls() == [] and trace[-1]["confirm"] == {"tool": "cloud_apply"} and "不要再调用" in text
    _, text = _gateway_call(service, {"tool": "cloud_nope", "arguments": {}})
    assert "没有「cloud_nope」" in text and "cloud_search" in text
    _, text = _gateway_call(service, {"tool": "cloud_search", "arguments": "{oops"})
    assert "不是合法的 JSON" in text and "参数（JSON Schema）" in text
    assert cloud.calls() == []


def test_chat_tool_list_has_one_entry_per_service(hub, cloud):
    (connector, tools), = hub.catalog(lambda aud: "tok")
    names = [t["function"]["name"] for t in [connector.gateway(tools)]]
    assert names == ["lockcloud"] and hub.by_tool_name("lockcloud") is connector
