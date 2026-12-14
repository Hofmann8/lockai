"""请求体模型。

字段都给了默认值，业务上的必填校验仍在路由里做，这样错误提示和原来保持一致（前端直接展示 error 字段）。
类型不对的请求由 app.py 里的校验处理器统一转成 400 + error。
这些模型同时生成 /docs 里的接口文档。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class Body(BaseModel):
    def is_empty(self) -> bool:
        """对应原来的 `if not data`：请求体里一个字段都没给。"""
        return not self.model_fields_set


# ---------- 会话 ----------

class CreateSessionBody(Body):
    user_id: str | None = None
    title: str | None = "新对话"
    model_id: str | None = None


class UpdateSessionBody(Body):
    title: str | None = None
    model_id: str | None = None
    pinned: bool | None = None


class GenerateTitleBody(Body):
    user_message: str | None = ""
    assistant_message: str | None = ""


class WatermarkBody(Body):
    user_id: str | None = None
    enabled: bool | None = None


class TruncateBody(Body):
    message_id: str | None = None
    # 分支：True 时不含这条消息本身（重试 / 改写重发：从这条用户消息之前分出去，再重新发）
    exclusive: bool = False


class StopRunBody(Body):
    discard: bool = False


class NoteBody(Body):
    """回答进行中直接发的补充（只有文字；带附件的按新消息排队发）"""
    text: str = ""


class AddMessageBody(Body):
    id: str | None = None
    role: str | None = None
    content: str | None = None
    images: list[Any] | None = None
    files: list[Any] | None = None
    tool_trace: list[Any] | None = None
    reasoning: str | None = None
    reasoning_seconds: int | None = None
    reasoning_tokens: int | None = None


class UploadUrlBody(Body):
    kind: str | None = None
    name: str | None = None
    size: int | None = None
    mime: str | None = None
    session_id: str | None = None
    path: str | None = None


class UploadDoneBody(Body):
    key: str | None = None


# ---------- 聊天 ----------

class ChatBody(Body):
    message: str | None = None
    history: list[dict[str, Any]] | None = None
    model_id: str | None = None
    ai_role: str | None = None  # 旧字段名，兼容保留
    user_id: str | None = None
    session_id: str | None = None
    images: list[str] | None = None
    thinking: bool | None = None
    reasoning_effort: str | None = None
    current_message_id: str | None = None
    image_quality: str | None = None  # 已停用（只剩一个绘图模型）；旧前端还会发，收下不用
    files: list[dict[str, Any]] | None = None  # 当前这条消息的附件
    evict: str | None = None  # 同时回答已满时，用户选了要停下的那段对话（不填就停跑得最久的）
    # 用户在外接工具卡片上点了确认 / 放弃：{message_id, trace_index, choice: confirm|cancel}
    action: dict[str, Any] | None = None


class SuggestionsBody(Body):
    user_message: str | None = ""
    assistant_message: str | None = ""


# ---------- 管理面板 ----------

class AdminTierBody(Body):
    tier: int | None = None
    until: str | None = None  # YYYY-MM-DD（北京时间那天结束）；不填表示长期


class AdminCreditsBody(Body):
    credits: float | None = None
    until: str | None = None  # YYYY-MM-DD；不填表示长期有效
    note: str | None = None
