"""外接服务：别的服务（LockCloud，以后还有 LockPlan）以 MCP 工具的形式接进来，模型像用自己的工具一样用。

对方是无状态的 MCP（Streamable HTTP，每个请求一问一答的 JSON），只用 initialize、tools/list、tools/call，
所以不引入 MCP SDK，用 httpx 发 JSON-RPC。服务登记在 backend/connectors.json。

- 身份：不转发用户的令牌。每个服务登记一个 audience（LockAuth 里它的 client id），调用前用用户的会话向 LockAuth
  换一张只对它有效的令牌（RFC 8693，services/lockauth.py 的 token_for），对方以这个人的权限执行。
- 工具列表对每个人都一样：第一次有人聊天时用他的令牌拉一次，缓存 1 小时；拉不到就先不提供，2 分钟后再试。
- 工具的 annotations.destructiveHint 为真的（执行、撤销这类）不让模型直接调用，要用户在界面上点确认（见 ai.py）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

CONFIG_PATH = Path(__file__).resolve().parent.parent / "connectors.json"
LIST_TTL = 3600
RETRY_AFTER_FAILURE = 120
LIST_TIMEOUT = 6.0
CALL_TIMEOUT = 60.0
PROTOCOL_VERSION = "2025-11-25"
CLIENT_NAME = "LockAI"

AUTH_EXPIRED = "登录已过期，请用户重新登录 LockAI 后再试。"

TokenFor = Callable[[str], str]


@dataclass(frozen=True)
class RemoteTool:
    service: str
    name: str
    title: str
    description: str
    schema: dict[str, Any]
    destructive: bool = False
    read_only: bool = False

    def function(self) -> dict[str, Any]:
        """转成模型的函数定义（和 tool_contracts.py 里的格式一样）"""
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.schema},
        }


@dataclass
class Outcome:
    """一次 tools/call 的结果。text 原样交给模型；failure 是调用本身出了问题（auth / unavailable）"""
    text: str
    is_error: bool = False
    data: dict[str, Any] | None = None
    failure: str = ""


class ConnectorError(Exception):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


@dataclass
class Connector:
    name: str
    url: str
    audience: str = ""
    prompt: str = ""
    # 卡片上的图标名（前端认的几种，见 ToolCards.tsx 的 CONNECTOR_ICONS；不认识的显示通用图标）
    icon: str = ""
    drafts: dict[str, str] = field(default_factory=dict)
    transport: httpx.BaseTransport | None = None

    def __post_init__(self) -> None:
        self.instructions = ""
        self._tools: list[RemoteTool] = []
        self._fresh_until = 0.0
        self._retry_after = 0.0
        self.last_error = ""
        self._lock = threading.Lock()
        self._client = httpx.Client(transport=self.transport) if self.transport else httpx.Client()

    # ------------------------------------------------------------ 协议

    def _rpc(self, token: str, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Client-Name": CLIENT_NAME,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            response = self._client.post(self.url, headers=headers, json=body, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ConnectorError("unavailable", f"{type(exc).__name__}: {exc}") from exc
        if response.status_code == 401:
            raise ConnectorError("auth")
        if response.status_code != 200:
            raise ConnectorError("unavailable", f"HTTP {response.status_code}")
        try:
            reply = response.json()
        except ValueError as exc:
            raise ConnectorError("unavailable", "返回的不是 JSON") from exc
        if not isinstance(reply, dict):
            raise ConnectorError("unavailable", "返回格式不对")
        if reply.get("error"):
            error = reply["error"] if isinstance(reply["error"], dict) else {}
            raise ConnectorError("rpc", str(error.get("message") or "调用出错"))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------ 工具列表

    def tools(self, token: Callable[[], str]) -> list[RemoteTool]:
        """当前可用的工具。缓存过期才重新拉（token 到那时才去取）；拉不到就用旧的（没有旧的就是空的，这一轮不提供）"""
        now = time.time()
        if now < self._fresh_until or now < self._retry_after:
            return self._tools
        with self._lock:
            if time.time() < self._fresh_until:
                return self._tools
            token = token()
            if not token:
                self.last_error = "没拿到访问令牌"
                return self._tools
            try:
                init = self._rpc(token, "initialize", {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": "1.1"},
                }, LIST_TIMEOUT)
                listed = self._rpc(token, "tools/list", {}, LIST_TIMEOUT)
            except ConnectorError as exc:
                if exc.kind != "auth":  # 令牌不行是这个人的事，不影响别人
                    self._retry_after = time.time() + RETRY_AFTER_FAILURE
                self.last_error = f"{exc.kind} {exc}"
                print(f"[Connector] {self.name} 拉工具列表失败: {self.last_error}")
                return self._tools
            self.instructions = str(init.get("instructions") or "").strip()
            self._tools = [t for t in (self._parse_tool(item) for item in listed.get("tools") or []) if t]
            self._fresh_until = time.time() + LIST_TTL
            self.last_error = ""
            print(f"[Connector] {self.name} 工具 {len(self._tools)} 个")
            return self._tools

    def _parse_tool(self, item: Any) -> RemoteTool | None:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            return None
        notes = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        schema = item.get("inputSchema") if isinstance(item.get("inputSchema"), dict) else {}
        return RemoteTool(
            service=self.name,
            name=item["name"].strip(),
            title=str(notes.get("title") or item.get("title") or item["name"]),
            description=str(item.get("description") or ""),
            schema=schema or {"type": "object", "properties": {}},
            destructive=bool(notes.get("destructiveHint")),
            read_only=bool(notes.get("readOnlyHint")),
        )

    def find(self, name: str) -> RemoteTool | None:
        return next((t for t in self._tools if t.name == name), None)

    # ------------------------------------------------------------ 调用

    def call(self, token: str, name: str, arguments: dict[str, Any]) -> Outcome:
        if not token:
            return Outcome(AUTH_EXPIRED, is_error=True, failure="auth")
        try:
            result = self._rpc(token, "tools/call", {"name": name, "arguments": arguments}, CALL_TIMEOUT)
        except ConnectorError as exc:
            print(f"[Connector] {self.name}.{name} 调用失败: {exc.kind} {exc}")
            if exc.kind == "auth":
                return Outcome(AUTH_EXPIRED, is_error=True, failure="auth")
            if exc.kind == "rpc":
                return Outcome(str(exc), is_error=True)
            return Outcome(f"{self.name} 暂时不可用，请稍后再试。", is_error=True, failure="unavailable")
        texts = [str(part.get("text") or "") for part in result.get("content") or []
                 if isinstance(part, dict) and part.get("type") == "text"]
        data = result.get("structuredContent")
        return Outcome(
            text="\n".join(t for t in texts if t) or (json.dumps(data, ensure_ascii=False) if data else "完成"),
            is_error=bool(result.get("isError")),
            data=data if isinstance(data, dict) else None,
        )


class ConnectorHub:
    """登记的外接服务。按工具名找到它属于哪个服务"""

    def __init__(self, specs: list[dict[str, Any]] | None = None, transport: httpx.BaseTransport | None = None):
        if specs is None:
            specs = load_specs()
        self.connectors: list[Connector] = []
        for spec in specs:
            if not isinstance(spec, dict) or spec.get("enabled") is False:
                continue
            url = str(os.getenv(spec.get("url_env") or "", "") or spec.get("url") or "").strip()
            if not url or not spec.get("name"):
                continue
            self.connectors.append(Connector(
                name=str(spec["name"]), url=url, audience=str(spec.get("audience") or ""),
                prompt=str(spec.get("prompt") or ""), icon=str(spec.get("icon") or ""),
                drafts=dict(spec.get("drafts") or {}), transport=transport,
            ))

    def catalog(self, token_for: TokenFor) -> list[tuple[Connector, list[RemoteTool]]]:
        """这个用户这一轮能用的外接工具（按服务分组）。token_for(audience) 给出发给那个服务的令牌"""
        return [(c, tools) for c in self.connectors if (tools := c.tools(lambda c=c: token_for(c.audience)))]

    def lookup(self, name: str) -> tuple[Connector, RemoteTool] | None:
        for connector in self.connectors:
            tool = connector.find(name)
            if tool:
                return connector, tool
        return None

    def by_name(self, service: str) -> Connector | None:
        return next((c for c in self.connectors if c.name == service), None)


def load_specs() -> list[dict[str, Any]]:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[Connector] 读不了 {CONFIG_PATH.name}: {exc}")
        return []
    return data if isinstance(data, list) else []
