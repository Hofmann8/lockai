"""Anthropic Messages API（/v1/messages，流式）和对话循环之间的转换。

对话循环（services/ai.py 的 _chat_with_stream）按 OpenAI 的格式组织消息、消费流事件。
这里把同一份消息和工具翻成 Messages API 的请求，再把流回来的事件翻成循环认的 delta：
正文 → content，思考 → reasoning_content，工具调用 → tool_calls（按序号分片），结束原因 → finish_reason。

思考块要原样传回（同一条回答里的工具轮次之间）：流结束时多发一个 anthropic_content 事件，带这一轮的
完整内容块（思考、正文、工具调用），循环把它挂在助手消息的 _anthropic_content 上，下一轮原样发回。
之前几轮对话从数据库重建，没有思考块，只发文字和工具记录。

用量换算成 OpenAI 的口径交给计费：prompt_tokens = 新输入 + 缓存读 + 缓存写，cached_tokens = 缓存读。
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Iterator

API_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 64000
EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}

_ID_RE = re.compile(r"[^A-Za-z0-9_-]")
_DATA_URL_RE = re.compile(r"^data:(image/[A-Za-z0-9.+-]+);base64,(.*)$", re.DOTALL)

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "stop",
}

REFUSAL_NOTE = "Claude 没有回答这个请求。可以换个说法，或者换个模型试试。"

# 原样传回时保留的内容块（别的类型不回传）
_REPLAY_TYPES = {"text", "thinking", "redacted_thinking", "tool_use"}


def messages_endpoint(api_base: str) -> str:
    base = (api_base or "").rstrip("/")
    if base.endswith("/v1/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def build_headers(api_key: str, betas: Iterable[str] | None = None) -> dict[str, str]:
    headers = {
        # bb-api 按 Claude Code 的 ANTHROPIC_AUTH_TOKEN 发 key：Bearer
        "Authorization": f"Bearer {api_key}",
        "anthropic-version": API_VERSION,
        "Content-Type": "application/json",
    }
    betas = [b for b in (betas or []) if b]
    if betas:
        headers["anthropic-beta"] = ",".join(betas)
    return headers


# ---------------------------------------------------------------- 请求

def _safe_id(value: Any) -> str:
    """工具调用 id 只能是字母数字、下划线、连字符（历史里别家的 id 可能带别的字符）"""
    return _ID_RE.sub("_", str(value or "")) or "call"


def _text_blocks(content: Any) -> list[dict[str, Any]]:
    """OpenAI 的 content（字符串或分段）→ 文字、图片块；空文字不要（API 不收空文字块）"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    blocks: list[dict[str, Any]] = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            text = part.get("text") or ""
            if text.strip():
                blocks.append({"type": "text", "text": text})
        elif part.get("type") == "image_url":
            image = part.get("image_url") if isinstance(part.get("image_url"), dict) else {}
            url = str(image.get("url") or "")
            match = _DATA_URL_RE.match(url)
            if match:
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": match.group(1),
                                                            "data": match.group(2)}})
            elif url.startswith("http"):
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        str(part.get("text") or "") for part in content or [] if isinstance(part, dict) and part.get("type") == "text"
    )


def _assistant_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    raw = message.get("_anthropic_content")
    if isinstance(raw, list) and raw:
        return [dict(block) for block in raw]
    blocks = _text_blocks(message.get("content"))
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        try:
            arguments = json.loads(fn.get("arguments") or "{}")
        except (TypeError, ValueError):
            arguments = {}
        blocks.append({
            "type": "tool_use",
            "id": _safe_id(call.get("id")),
            "name": str(fn.get("name") or ""),
            "input": arguments if isinstance(arguments, dict) else {},
        })
    return blocks


def convert_messages(
    messages: list[dict[str, Any]], breakpoint: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI 格式的消息 → (system, messages)。

    开头连续的 system 并成顶层 system；中途的 system（收尾提醒等）作为对话中的 system 消息，
    它只能跟在用户消息后面、后面只能接助手消息或结束：不满足时并进前一条 system，或改成一段用户文字。

    breakpoint：标了 _volatile 的消息（每轮会变的上下文）前面打一个缓存断点，
    下一条消息才能复用到这里为止的整段前缀（自动缓存的断点在末尾，含着会变的内容）。
    断点一共三个：系统提示词末尾（build_body）、这里、顶层自动缓存，上限是 4 个。
    """
    index = 0
    system_parts: list[str] = []
    while index < len(messages) and messages[index].get("role") == "system":
        text = _plain_text(messages[index].get("content"))
        if text.strip():
            system_parts.append(text)
        index += 1

    out: list[dict[str, Any]] = []
    for message in messages[index:]:
        role = message.get("role")
        if breakpoint and message.get("_volatile") and out and isinstance(out[-1]["content"], list) and out[-1]["content"]:
            out[-1]["content"][-1] = {**out[-1]["content"][-1], "cache_control": dict(breakpoint)}
        if role == "system":
            text = _plain_text(message.get("content"))
            if not text.strip():
                continue
            if out and out[-1]["role"] == "system":
                out[-1]["content"] += f"\n\n{text}"
            else:
                out.append({"role": "system", "content": text})
        elif role == "assistant":
            blocks = _assistant_blocks(message)
            if blocks:
                out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            result = message.get("content")
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            out.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": _safe_id(message.get("tool_call_id")),
                "content": text if text.strip() else "（无输出）",
            }]})
        else:
            blocks = _text_blocks(message.get("content"))
            if blocks:
                out.append({"role": "user", "content": blocks})

    # system 只能跟在用户消息后面、后面只能接助手消息：不合规的改成用户文字
    fixed: list[dict[str, Any]] = []
    for position, message in enumerate(out):
        if message["role"] == "system":
            prev_ok = bool(fixed) and fixed[-1]["role"] == "user"
            nxt = out[position + 1] if position + 1 < len(out) else None
            next_ok = nxt is None or nxt["role"] == "assistant"
            if not (prev_ok and next_ok):
                message = {"role": "user", "content": [{"type": "text", "text": message["content"]}]}
        fixed.append(message)

    # 同角色相邻的合并成一条（工具结果在前，补充的文字、截图在后）
    merged: list[dict[str, Any]] = []
    for message in fixed:
        if merged and merged[-1]["role"] == message["role"] and message["role"] in ("user", "assistant"):
            merged[-1]["content"] = list(merged[-1]["content"]) + list(message["content"])
        else:
            merged.append(message)
    if merged and merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": [{"type": "text", "text": "（继续）"}]})
    return "\n\n".join(system_parts), merged


def convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted = []
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        converted.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return converted


def build_body(
    cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None,
    effort: str | None,
    max_tokens: int | None,
) -> dict[str, Any]:
    cache = {"type": "ephemeral", **({"ttl": cfg["cache_ttl"]} if cfg.get("cache_ttl") else {})}
    system, converted = convert_messages(messages, breakpoint=cache)
    thinking: dict[str, Any] = {"type": "adaptive", "display": "summarized"}
    if cfg.get("thinking_block_binding"):
        # 压缩较早的工具记录会改动前缀：对不上的思考块丢掉，不报 400（需要 thinking-binding-controls beta）
        thinking["block_binding"] = {"prefix_mismatch_behavior": cfg["thinking_block_binding"]}
    body: dict[str, Any] = {
        "model": cfg["model"],
        "max_tokens": int(max_tokens or cfg.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "messages": converted,
        "stream": True,
        "thinking": thinking,
        # 自动缓存：同一条回答的工具轮次、同一段对话的下一轮都能命中前缀。
        # cache_ttl 配 1h 时，聊天中途停一会儿（5 分钟到 1 小时）再发也还能命中
        "cache_control": cache,
    }
    if effort in EFFORT_LEVELS:
        body["output_config"] = {"effort": effort}
    if system:
        # 系统提示词末尾一个断点：工具 + 系统提示词这段前缀所有人、所有新对话共用
        body["system"] = [{"type": "text", "text": system, "cache_control": dict(cache)}]
    converted_tools = convert_tools(tools)
    if converted_tools:
        body["tools"] = converted_tools
    extra = cfg.get("anthropic_extra")
    if isinstance(extra, dict):
        body.update(extra)
    return body


# ---------------------------------------------------------------- 流

def openai_usage(usage: dict[str, Any]) -> dict[str, Any]:
    fresh = int(usage.get("input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    prompt = fresh + read + write
    return {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
        "prompt_tokens_details": {"cached_tokens": read},
        "anthropic": dict(usage),
    }


def iter_sse(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """SSE 的 data 行 → 事件字典（事件类型在 data 的 type 里）"""
    for line in lines:
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def translate_stream(events: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Messages API 的流事件 → 对话循环认的事件（delta / usage / anthropic_content / error）"""
    blocks: dict[int, dict[str, Any]] = {}
    tool_slot: dict[int, int] = {}
    usage: dict[str, Any] = {}
    stop_reason = ""
    wrote_text = False

    for event in events:
        kind = event.get("type")
        if kind == "message_start":
            usage.update((event.get("message") or {}).get("usage") or {})
        elif kind == "content_block_start":
            index = int(event.get("index", len(blocks)))
            block = dict(event.get("content_block") or {})
            btype = block.get("type")
            if btype == "text":
                blocks[index] = {"type": "text", "text": block.get("text") or ""}
                if block.get("text"):
                    wrote_text = True
                    yield {"type": "delta", "delta": {"content": block["text"]}, "finish_reason": None}
            elif btype == "thinking":
                blocks[index] = {"type": "thinking", "thinking": block.get("thinking") or "",
                                 "signature": block.get("signature") or ""}
            elif btype == "tool_use":
                slot = len(tool_slot)
                tool_slot[index] = slot
                blocks[index] = {"type": "tool_use", "id": block.get("id") or "", "name": block.get("name") or "",
                                 "_json": ""}
                yield {"type": "delta", "finish_reason": None, "delta": {"tool_calls": [{
                    "index": slot, "id": block.get("id"),
                    "function": {"name": block.get("name") or "", "arguments": ""},
                }]}}
            else:
                blocks[index] = block
        elif kind == "content_block_delta":
            index = int(event.get("index", 0))
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            block = blocks.setdefault(index, {"type": "text", "text": ""})
            if dtype == "text_delta":
                text = delta.get("text") or ""
                block["text"] = block.get("text", "") + text
                if text:
                    wrote_text = True
                    yield {"type": "delta", "delta": {"content": text}, "finish_reason": None}
            elif dtype == "thinking_delta":
                text = delta.get("thinking") or ""
                block["thinking"] = block.get("thinking", "") + text
                if text:
                    yield {"type": "delta", "delta": {"reasoning_content": text}, "finish_reason": None}
            elif dtype == "signature_delta":
                block["signature"] = block.get("signature", "") + (delta.get("signature") or "")
            elif dtype == "input_json_delta":
                part = delta.get("partial_json") or ""
                block["_json"] = block.get("_json", "") + part
                if part and index in tool_slot:
                    yield {"type": "delta", "finish_reason": None, "delta": {"tool_calls": [{
                        "index": tool_slot[index], "function": {"arguments": part},
                    }]}}
        elif kind == "message_delta":
            usage.update(event.get("usage") or {})
            stop_reason = str((event.get("delta") or {}).get("stop_reason") or stop_reason)
        elif kind == "error":
            error = event.get("error") or {}
            etype = str(error.get("type") or "")
            status = 529 if etype == "overloaded_error" else 429 if etype == "rate_limit_error" else 500
            yield {"type": "error", "content": f"上游错误: {error.get('message') or etype or '未知'}", "status": status}
            return

    if stop_reason == "refusal" and not wrote_text:
        yield {"type": "delta", "delta": {"content": REFUSAL_NOTE}, "finish_reason": None}
    if stop_reason:
        yield {"type": "delta", "delta": {}, "finish_reason": FINISH_REASONS.get(stop_reason, "stop")}
    if usage:
        yield {"type": "usage", "usage": openai_usage(usage)}
    replay = []
    for index in sorted(blocks):
        block = blocks[index]
        btype = block.get("type")
        if btype not in _REPLAY_TYPES:
            continue
        if btype == "tool_use":
            try:
                arguments = json.loads(block.get("_json") or "{}")
            except (TypeError, ValueError):
                arguments = {}
            replay.append({"type": "tool_use", "id": block["id"], "name": block["name"],
                           "input": arguments if isinstance(arguments, dict) else {}})
        elif btype == "text":
            if (block.get("text") or "").strip():
                replay.append({"type": "text", "text": block["text"]})
        else:
            replay.append(block)
    if replay and stop_reason != "refusal":
        yield {"type": "anthropic_content", "content": replay}

