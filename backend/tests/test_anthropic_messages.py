"""Messages API 转换：OpenAI 格式的消息 → 请求体，流事件 → 对话循环认的事件。不发真实请求。"""
from __future__ import annotations

import json

from services import anthropic_messages as am
from services.context import compact_message

OPUS = {"id": "opus", "model": "claude-opus-5-5", "max_tokens": 64000, "thinking_block_binding": "drop_block",
        "cache_ttl": "1h", "anthropic_extra": {"fallbacks": "default"}}


def test_leading_system_becomes_top_level_and_mid_system_stays_after_user():
    messages = [
        {"role": "system", "content": "你是 Claude"},
        {"role": "user", "content": "看看这个"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "shell", "arguments": '{"cmd": "ls"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
        {"role": "system", "content": "快收尾"},
    ]
    system, out = am.convert_messages(messages)
    assert system == "你是 Claude"
    assert [m["role"] for m in out] == ["user", "assistant", "user", "system"]
    assert out[1]["content"] == [{"type": "tool_use", "id": "call_1", "name": "shell", "input": {"cmd": "ls"}}]
    assert out[2]["content"][0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "a.txt"}
    assert out[3] == {"role": "system", "content": "快收尾"}


def test_misplaced_system_turns_into_user_text_and_same_roles_merge():
    messages = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "在"},
        {"role": "system", "content": "提醒"},
        {"role": "user", "content": "继续"},
    ]
    _, out = am.convert_messages(messages)
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert out[2]["content"] == [{"type": "text", "text": "提醒"}, {"type": "text", "text": "继续"}]


def test_tool_results_come_before_follow_up_images():
    messages = [
        {"role": "user", "content": "截图"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c-1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c-1", "content": ""},
        {"role": "user", "content": [
            {"type": "text", "text": "[沙箱截图]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            {"type": "image_url", "image_url": {"url": "https://x/a.png?sig=1"}},
        ]},
    ]
    _, out = am.convert_messages(messages)
    last = out[-1]["content"]
    assert last[0]["type"] == "tool_result" and last[0]["content"] == "（无输出）"
    assert last[2]["source"] == {"type": "base64", "media_type": "image/png", "data": "AAAA"}
    assert last[3]["source"] == {"type": "url", "url": "https://x/a.png?sig=1"}


def test_raw_blocks_replayed_verbatim_and_ids_sanitized():
    raw = [{"type": "thinking", "thinking": "想", "signature": "sig"},
           {"type": "tool_use", "id": "toolu_1", "name": "shell", "input": {}}]
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "toolu_1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}],
         "_anthropic_content": raw},
        {"role": "tool", "tool_call_id": "call.weird:id", "content": "ok"},
    ]
    _, out = am.convert_messages(messages)
    assert out[1]["content"] == raw
    assert out[2]["content"][0]["tool_use_id"] == "call_weird_id"


def test_compaction_drops_raw_blocks_when_it_shortens_arguments():
    long_arg = json.dumps({"script": "x" * 2000})
    message = {"role": "assistant", "content": None, "_anthropic_content": [{"type": "thinking"}],
               "tool_calls": [{"id": "1", "type": "function", "function": {"name": "shell", "arguments": long_arg}}]}
    compacted = compact_message(message)
    assert "_anthropic_content" not in compacted
    short = {**message, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}]}
    assert compact_message(short) is short


def test_body_has_adaptive_thinking_effort_cache_and_no_sampling():
    body = am.build_body(OPUS, [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
                         tools=[{"type": "function", "function": {"name": "web_search", "description": "d",
                                                                   "parameters": {"type": "object"}}}],
                         effort="medium", max_tokens=None)
    assert body["thinking"] == {"type": "adaptive", "display": "summarized",
                                "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert body["output_config"] == {"effort": "medium"}
    assert body["max_tokens"] == 64000 and body["stream"] is True
    assert body["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert am.build_body({"model": "m"}, [{"role": "user", "content": "hi"}], tools=None, effort=None,
                         max_tokens=None)["cache_control"] == {"type": "ephemeral"}
    assert body["fallbacks"] == "default"
    assert body["tools"] == [{"name": "web_search", "description": "d", "input_schema": {"type": "object"}}]
    assert "temperature" not in body and "tool_choice" not in body


def test_headers_use_bearer_and_join_betas():
    headers = am.build_headers("k", ["a", "b"])
    assert headers["Authorization"] == "Bearer k" and headers["anthropic-beta"] == "a,b"
    assert am.messages_endpoint("https://www.bb-api.com") == "https://www.bb-api.com/v1/messages"


def _sse(events):
    return [f"data: {json.dumps(e)}" for e in events]


def test_stream_translates_text_thinking_tools_and_usage():
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 90,
                                                        "cache_creation_input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "先看"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "SIG"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "我查一下"}},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "toolu_9", "name": "web_search", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"q":'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"舞"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 42}},
        {"type": "message_stop"},
    ]
    out = list(am.translate_stream(am.iter_sse(_sse(events))))
    deltas = [e["delta"] for e in out if e["type"] == "delta" and e["delta"]]
    assert deltas[0] == {"reasoning_content": "先看"}
    assert deltas[1] == {"content": "我查一下"}
    assert deltas[2]["tool_calls"][0] == {"index": 0, "id": "toolu_9", "function": {"name": "web_search", "arguments": ""}}
    args = "".join(d["tool_calls"][0]["function"]["arguments"] for d in deltas[2:])
    assert json.loads(args) == {"q": "舞"}
    assert [e["finish_reason"] for e in out if e.get("finish_reason")] == ["tool_calls"]
    usage = next(e["usage"] for e in out if e["type"] == "usage")
    assert usage["prompt_tokens"] == 105 and usage["prompt_tokens_details"]["cached_tokens"] == 90
    assert usage["completion_tokens"] == 42
    replay = next(e["content"] for e in out if e["type"] == "anthropic_content")
    assert replay == [
        {"type": "thinking", "thinking": "先看", "signature": "SIG"},
        {"type": "text", "text": "我查一下"},
        {"type": "tool_use", "id": "toolu_9", "name": "web_search", "input": {"q": "舞"}},
    ]


def test_refusal_says_so_and_is_not_replayed():
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "message_delta", "delta": {"stop_reason": "refusal"}, "usage": {"output_tokens": 0}},
    ]
    out = list(am.translate_stream(events))
    assert out[0]["delta"]["content"] == am.REFUSAL_NOTE
    assert not any(e["type"] == "anthropic_content" for e in out)


def test_stream_error_event_carries_a_status():
    out = list(am.translate_stream([{"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}]))
    assert out == [{"type": "error", "content": "上游错误: busy", "status": 529}]


def test_opus_billing_is_five_times_campbell():
    from services.usage import cost_multiplier, units_of, weights_of
    import json as _json
    from pathlib import Path

    models = {m["id"]: m for m in _json.loads(Path(__file__).resolve().parent.parent.joinpath("models.json")
                                             .read_text(encoding="utf-8"))}
    campbell, opus = weights_of(models["campbell"]), weights_of(models["opus"])
    assert {k: opus[k] / campbell[k] for k in opus} == {"input": 5, "cached_input": 5, "output": 5}
    assert cost_multiplier(models["opus"]) == 5 and cost_multiplier(models["campbell"]) == 1
    assert models["opus"]["min_tier"] == 2
    usage = {"new_input": 100, "cached_input": 1000, "output": 10}
    assert sum(units_of(usage, opus).values()) == 5 * sum(units_of(usage, campbell).values())


def test_breakpoint_goes_right_before_the_volatile_turn_context():
    messages = [
        {"role": "system", "content": "稳定的系统提示词"},
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": [{"type": "text", "text": "这一问"},
                                     {"type": "image_url", "image_url": {"url": "https://x/a.png"}}]},
        {"role": "system", "content": "现在是北京时间 14:37。", "_volatile": True},
    ]
    body = am.build_body(OPUS, messages, tools=None, effort="medium", max_tokens=None)
    user = body["messages"][2]
    assert user["content"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "cache_control" not in user["content"][0]
    assert body["messages"][3] == {"role": "system", "content": "现在是北京时间 14:37。"}
    # 前面的消息不打断点
    assert all("cache_control" not in b for m in body["messages"][:2] for b in m["content"])
    assert body["system"] == [{"type": "text", "text": "稳定的系统提示词",
                               "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    # 断点：系统提示词末尾、易变内容之前、顶层自动缓存，不超过 4 个
    marks = json.dumps(body, ensure_ascii=False).count('"cache_control"')
    assert marks == 3


def test_volatile_note_followed_by_a_user_note_still_keeps_the_breakpoint():
    messages = [
        {"role": "user", "content": "问"},
        {"role": "system", "content": "时间", "_volatile": True},
        {"role": "user", "content": "补充"},
    ]
    _, out = am.convert_messages(messages, breakpoint={"type": "ephemeral"})
    assert out == [{"role": "user", "content": [
        {"type": "text", "text": "问", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "时间"},
        {"type": "text", "text": "补充"},
    ]}]

