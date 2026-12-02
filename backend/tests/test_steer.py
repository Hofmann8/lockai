"""回答进行中直接发补充：不打断，在两次调用模型之间送达；历史里按送达的位置还原；被打断的回答在历史里标出来。"""

import json
import sys
import types

if "boto3" not in sys.modules:
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: None
    sys.modules["boto3"] = boto3

from services.ai import INTERRUPTED_HISTORY_NOTE, STEER_NOTE, AIService
from services.runs import Run
from services.tool_contracts import WORKER_TOOLS


def _call(name, args, cid):
    return {"delta": {"tool_calls": [{"index": 0, "id": cid, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]},
            "finish_reason": "tool_calls"}


class _ScriptLLM:
    """按轮次吐事先写好的回答；on_round(i) 在第 i 轮开始吐之前调用（模拟这时用户发来补充）"""

    def __init__(self, rounds, on_round=None):
        self.rounds = rounds
        self.on_round = on_round or (lambda i: None)
        self.calls = []

    def get_model_config(self, model_id):
        return {}

    def stream_chat_completion(self, messages, model=None, *, tools=None, **kwargs):
        index = len(self.calls)
        self.calls.append([dict(m) for m in messages])
        self.on_round(index)
        yield from self.rounds[index]


def _fake_shell(self, arguments, *, tool_trace, turn, **_):
    tool_trace.append({"kind": "shell", "id": f"s{len(tool_trace)}", "command": arguments["command"], "status": "done", "success": True})
    yield {"_append_marker": True, "type": "shell_start", "id": "s", "command": arguments["command"]}
    yield {"type": "shell_end", "id": "s", "success": True}
    return "exit_code=0"


def _run(rounds, on_round=None, *, steerable=True, control=None, monkeypatch=None):
    if monkeypatch:
        monkeypatch.setattr(AIService, "_run_shell", _fake_shell)
    service = AIService.__new__(AIService)
    service.llm = _ScriptLLM(rounds, on_round)
    service.max_tool_rounds = 10
    control = control or Run(session_id="s", user_id="u")
    content_parts, tool_trace = [], []
    turn = {"pending_images": [], "content_parts": content_parts, "control": control}
    events = list(service._chat_with_stream(
        llm_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "排一下 15 号的通知范围"}],
        model_id="campbell", effective_thinking=False, reasoning_effort=None, assistant_message_id="a1",
        user_id=None, session_id="s", current_user_images=[], current_user_message_id=None,
        tool_trace=tool_trace, content_parts=content_parts,
        reasoning_state={"parts": [], "started": None, "ended": None, "seconds": 0.0, "tokens": 0},
        turn=turn, tools=WORKER_TOOLS, steerable=steerable,
    ))
    return service, control, events, content_parts, tool_trace


# ------------------------------------------------------------------ 收补充

def test_run_accepts_notes_until_it_closes():
    run = Run(session_id="s", user_id="u")
    first = run.add_note("还有个乙烯")
    second = run.add_note("再加一个")
    assert run.withdraw_note(second["id"]) is True
    assert run.withdraw_note("nope") is False
    assert [n["text"] for n in run.take_notes()] == ["还有个乙烯"] and first["id"]
    # 回答要结束了：没有补充就此关门，之后发来的按新消息走
    assert run.take_notes(close=True) == []
    assert run.add_note("晚了") is None


def test_stopped_run_takes_no_notes_and_returns_the_undelivered():
    run = Run(session_id="s", user_id="u")
    run.add_note("等一下")
    assert [n["text"] for n in run.close_notes()] == ["等一下"]
    assert run.add_note("又一条") is None
    other = Run(session_id="s2", user_id="u")
    other.request_stop("user")
    assert other.add_note("停了还发") is None


# ------------------------------------------------------------------ 送达

def test_note_is_delivered_between_model_calls_without_restarting(monkeypatch):
    def on_round(i):
        if i == 0:
            control.add_note("还有个乙烯")

    control = Run(session_id="s", user_id="u")
    rounds = [
        [_call("shell", {"command": "查成员"}, "c1")],
        [{"delta": {"content": "名单加上乙烯了"}, "finish_reason": "stop"}],
    ]
    service, _, events, content_parts, tool_trace = _run(rounds, on_round, control=control, monkeypatch=monkeypatch)

    # 第一轮的工具结果还在，补充接在后面作为用户消息，没有从头再来
    second = service.llm.calls[1]
    assert [m["role"] for m in second[-3:]] == ["assistant", "tool", "user"]
    assert second[-1]["content"] == STEER_NOTE.format(text="还有个乙烯")
    assert len(service.llm.calls) == 2

    delivered = [e for e in events if e["type"] == "note_delivered"]
    assert delivered == [{"type": "note_delivered", "message_id": "a1", "id": delivered[0]["id"], "text": "还有个乙烯"}]
    assert [t["kind"] for t in tool_trace] == ["shell", "note"]
    # 界面在送达的位置显示这条补充
    assert "".join(content_parts) == "<!--tool:0--><!--tool:1-->名单加上乙烯了"


def test_note_arriving_during_the_final_answer_continues_the_same_turn(monkeypatch):
    def on_round(i):
        if i == 0:
            control.add_note("改成 12 点")

    control = Run(session_id="s", user_id="u")
    rounds = [
        [{"delta": {"content": "定在 11 点。"}, "finish_reason": "stop"}],
        [{"delta": {"content": "好，改成 12 点。"}, "finish_reason": "stop"}],
    ]
    service, _, events, content_parts, tool_trace = _run(rounds, on_round, control=control, monkeypatch=monkeypatch)

    second = service.llm.calls[1]
    assert second[-2] == {"role": "assistant", "content": "定在 11 点。"}
    assert second[-1]["role"] == "user" and "改成 12 点" in second[-1]["content"]
    assert "".join(content_parts) == "定在 11 点。<!--tool:0-->好，改成 12 点。"
    # 写完之后不再收补充
    assert control.add_note("再改") is None


def test_note_merges_into_a_user_message_right_before_it(monkeypatch):
    """上一轮刚给模型看过截图（用户消息）：补充并进去，不出现连着的两条用户消息"""
    service = AIService.__new__(AIService)
    messages = [{"role": "tool", "tool_call_id": "c1", "content": "ok"},
                {"role": "user", "content": [{"type": "text", "text": "[沙箱截图]"}]}]
    list(service._deliver_notes([{"id": "n1", "text": "颜色深一点"}], llm_messages=messages, tool_trace=[],
                                content_parts=[], assistant_message_id="a1"))
    assert len(messages) == 2
    assert messages[-1]["content"][-1] == {"type": "text", "text": STEER_NOTE.format(text="颜色深一点")}


def test_worker_layer_does_not_take_notes(monkeypatch):
    """执行助手的子任务不收补充：等回到面向用户的那一层再送达"""
    def on_round(i):
        control.add_note("补充")

    control = Run(session_id="s", user_id="u")
    rounds = [[_call("shell", {"command": "x"}, "c1")], [{"delta": {"content": "做完了"}, "finish_reason": "stop"}]]
    service, _, events, _, tool_trace = _run(rounds, on_round, steerable=False, control=control, monkeypatch=monkeypatch)
    assert not any(e["type"] == "note_delivered" for e in events)
    assert [n["text"] for n in control.take_notes()] == ["补充", "补充"]


def test_undelivered_notes_go_back_to_the_page():
    service = AIService.__new__(AIService)
    run = Run(session_id="s", user_id="u")
    run.add_note("来不及送达")
    events = list(service._return_notes(run, "a1"))
    assert events == [{"type": "notes_returned", "message_id": "a1", "notes": [{"id": events[0]["notes"][0]["id"], "text": "来不及送达"}]}]
    assert list(service._return_notes(run, "a1")) == []
    assert list(service._return_notes(None, "a1")) == []


# ------------------------------------------------------------------ 历史

def _history(service, items):
    out = []
    for item in items:
        for entry in service._assistant_history(item, item.get("tool_trace") or []):
            service._append_history(out, entry)
    return out


def test_history_restores_the_order_the_model_saw():
    service = AIService.__new__(AIService)
    trace = [
        {"kind": "shell", "command": "查成员", "status": "done", "success": True, "exitCode": 0},
        {"kind": "note", "id": "n1", "text": "还有个乙烯", "status": "done", "success": True},
        {"kind": "shell", "command": "改名单", "status": "done", "success": True, "exitCode": 0},
    ]
    item = {"role": "assistant", "content": "先查一下<!--tool:0--><!--tool:1--><!--tool:2-->改好了", "tool_trace": trace}
    out = _history(service, [item])
    assert [m["role"] for m in out] == ["assistant", "user", "assistant"]
    assert out[0]["content"].startswith("先查一下") and "查成员" in out[0]["content"] and "改名单" not in out[0]["content"]
    assert out[1]["content"] == STEER_NOTE.format(text="还有个乙烯")
    assert out[2]["content"].startswith("改好了") and "改名单" in out[2]["content"]


def test_history_without_notes_is_unchanged():
    service = AIService.__new__(AIService)
    trace = [{"kind": "shell", "command": "ls", "status": "done", "success": True, "exitCode": 0}]
    out = _history(service, [{"role": "assistant", "content": "<!--tool:0-->好了", "tool_trace": trace}])
    assert out == [{"role": "assistant", "content": "好了\n\n[工具执行记录]\n- shell: ls → exit 0"}]
    assert _history(service, [{"role": "assistant", "content": "", "silent": True}]) == [
        {"role": "assistant", "content": "[这条没有回复]"}]


def test_interrupted_answer_is_marked_in_history():
    service = AIService.__new__(AIService)
    trace = [{"kind": "connector", "tool": "plan_members", "service": "LockPlan", "success": True, "summary": "12 人"}]
    out = _history(service, [{"role": "assistant", "content": "<!--tool:0-->", "tool_trace": trace, "stopped": "user"}])
    assert len(out) == 1 and out[0]["content"].endswith(INTERRUPTED_HISTORY_NOTE)
    # 什么都还没写就被打断：单独一条说明
    assert _history(service, [{"role": "assistant", "content": "", "stopped": "user"}]) == [
        {"role": "assistant", "content": INTERRUPTED_HISTORY_NOTE}]
    # 超时、被挤掉的回答正文里已经有说明，不重复标
    assert _history(service, [{"role": "assistant", "content": "做了一半", "stopped": "timeout"}]) == [
        {"role": "assistant", "content": "做了一半"}]


def test_note_first_thing_in_an_answer_merges_with_the_question():
    """回答还没写任何东西补充就到了：和前面的提问并成一条用户消息"""
    service = AIService.__new__(AIService)
    out = [{"role": "user", "content": "排一下通知范围"}]
    item = {"role": "assistant", "content": "<!--tool:0-->好的",
            "tool_trace": [{"kind": "note", "id": "n1", "text": "还有个乙烯"}]}
    for entry in service._assistant_history(item, item["tool_trace"]):
        service._append_history(out, entry)
    assert [m["role"] for m in out] == ["user", "assistant"]
    assert out[0]["content"] == f"排一下通知范围\n\n{STEER_NOTE.format(text='还有个乙烯')}"
