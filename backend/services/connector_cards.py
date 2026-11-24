"""外接工具的结果怎么进卡片、怎么进历史。纯函数，不连网，不碰数据库。

卡片（tool_trace 里 kind=connector 的一项）：
- service / tool / title / arguments：哪个服务的哪个工具，标题取 annotations.title；
- draft：结果是一份草案（有 id、status、steps）时整份留着，界面画成带「确认」「放弃」的草案卡片；
- confirm：模型调了执行类（destructiveHint）的工具，没执行，等用户在卡片上点确认；
- decision：用户点过的（confirmed / cancelled），按钮随之消失；
- previews：结果里带的预览图（preview_url / frame_url），界面显示缩略图；
- summary：结果文字的开头，下一轮作为历史给模型看（草案 id 也在里面，「撤销刚才的」才找得到）。
"""
from __future__ import annotations

import json
from typing import Any

SUMMARY_CHARS = 1500
HISTORY_CHARS = 800
MAX_PREVIEWS = 12
PREVIEW_KEYS = ("preview_url", "frame_url")
LABEL_KEYS = ("name", "file_name", "title", "filename")

CONFIRM_REQUIRED = (
    "这一步需要用户确认：界面上已经给用户出了「{title}」的确认卡片，还没有执行。"
    "用户点「确认」后才会执行，结果会作为新消息发回给你。现在不要再调用它，简短告诉用户在卡片上确认即可。"
)
DRAFT_CARD_NOTE = (
    "\n\n（LockAI：这份草案已在界面上显示成卡片，带「确认」「放弃」按钮，用户点「确认」才会执行。"
    "把每一步告诉用户后，请用户在卡片上确认；不要自己调用 {apply}。）"
)
GATE_NOTE = "执行、撤销这类改动不会直接生效：你调用后界面会给用户一张确认卡片，用户点了才执行，结果会作为新消息发回给你。"


def is_draft(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and isinstance(data.get("id"), str)
        and isinstance(data.get("status"), str)
        and isinstance(data.get("steps"), list)
    )


def collect_previews(data: Any) -> list[dict[str, str]]:
    """结果里所有带预览图的条目：{url, link?, label?}"""
    found: list[dict[str, str]] = []

    def walk(node: Any) -> None:
        if len(found) >= MAX_PREVIEWS:
            return
        if isinstance(node, dict):
            url = next((node[k] for k in PREVIEW_KEYS if isinstance(node.get(k), str) and node[k].startswith("http")), "")
            if url:
                item = {"url": url}
                if isinstance(node.get("link"), str):
                    item["link"] = node["link"]
                label = next((node[k] for k in LABEL_KEYS if isinstance(node.get(k), str) and node[k]), "")
                if label:
                    item["label"] = label[:80]
                found.append(item)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return found


def shorten(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…"


def history_line(trace: dict[str, Any]) -> str:
    """一张外接工具卡片在历史里的样子"""
    args = json.dumps(trace.get("arguments") or {}, ensure_ascii=False)
    status = "成功" if trace.get("success") else "失败"
    head = f"- {trace.get('tool')}({shorten(args, 200)}) [{trace.get('service')}]"
    if trace.get("confirm"):
        state = {"confirmed": "用户已确认，结果见后面的消息", "cancelled": "用户取消了，没有执行"}.get(
            trace.get("decision") or "", "等用户在卡片上确认，还没有执行")
        return f"{head}: {state}"
    if not trace.get("success"):
        return f"{head}: 失败（{shorten(str(trace.get('error') or ''), 200)}）"
    draft = trace.get("draft")
    if isinstance(draft, dict):
        decided = {"confirmed": "；用户在卡片上点了确认", "cancelled": "；用户在卡片上点了放弃"}.get(trace.get("decision") or "", "")
        return (f"{head}: {status}；草案 {draft.get('id')}「{draft.get('title', '')}」status={draft.get('status')}{decided}；"
                f"{shorten(str(trace.get('summary') or ''), HISTORY_CHARS)}")
    return f"{head}: {status}；{shorten(str(trace.get('summary') or ''), HISTORY_CHARS)}"


def card_action(trace: dict[str, Any], choice: str, drafts: dict[str, str]) -> tuple[str, dict[str, Any]] | None:
    """用户在卡片上点了 choice（confirm / cancel）要调哪个工具；None 表示不用调（取消了一个等确认的操作）。
    卡片上没有能点的操作时抛 ValueError"""
    if trace.get("decision"):
        raise ValueError("这张卡片已经处理过了")
    if trace.get("confirm"):
        if choice != "confirm":
            return None
        return str(trace.get("tool") or ""), dict(trace.get("arguments") or {})
    draft = trace.get("draft")
    if isinstance(draft, dict) and draft.get("status") == "pending":
        name = drafts.get("apply" if choice == "confirm" else "discard")
        if name:
            return name, {drafts.get("argument") or "id": draft.get("id")}
    raise ValueError("这张卡片没有可以确认的操作")
