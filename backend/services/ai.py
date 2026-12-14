"""
AI Service - 主服务入口
整合 LLM、搜索、图像生成等功能
"""

from __future__ import annotations

import json
import os
import posixpath
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Generator
from urllib.parse import unquote, urlsplit

from models import (
    db,
    ChatMessage,
    ChatSession,
    GeneratedImage,
    sanitize_assistant_content,
    strip_assistant_reasoning,
)

from .image import ImageService
from .llm import LLMService, is_anthropic_messages, thinking_level
from .usage import cost_multiplier
from .music import (
    ACTION_TASKS,
    EDIT_ACTIONS,
    POLL_SECONDS as MUSIC_POLL_SECONDS,
    TIMEOUT_SECONDS as MUSIC_TIMEOUT_SECONDS,
    MusicError,
    MusicService,
    build_edit_body,
    build_reference_body,
    build_submit_body,
    clip_from_url,
    full_stems,
    media_kind,
    normalize_edit_args,
    normalize_music_args,
    normalize_separate_args,
    normalize_sound_args,
    notes_to_midi,
    stem_label,
)
from .prompts import (
    current_date_context,
    current_time_note,
    get_identity_reminder,
    get_system_prompt,
)
from .runs import MAX_PER_USER as MAX_RUNS_PER_USER, MAX_SECONDS as MAX_RUN_SECONDS
from .sandbox import INPUTS_DIR, SandboxService, input_relpath, safe_filename
from .search import SearchService, engine_label, normalize_search_args
from .storage import StorageService, strip_image_processing
from .context import compact_turn
from .connector_cards import (
    CONFIRM_REQUIRED,
    DRAFT_CARD_NOTE,
    GATE_NOTE,
    SUMMARY_CHARS,
    card_action,
    collect_previews,
    history_line,
    is_draft,
    shorten,
)
from .connectors import Connector, ConnectorHub, RemoteTool
from .video import (
    POLL_SECONDS as VIDEO_POLL_SECONDS,
    TIMEOUT_SECONDS as VIDEO_TIMEOUT_SECONDS,
    VideoError,
    VideoService,
    normalize_video_args,
)
from .tokens import count_prompt, count_text, reasoning_tokens_of, strip_injected
from .tool_contracts import (
    CHAT_TOOLS,
    CHAT_TOOLS_WITH_SHELL,
    DELEGATE_INSTRUCTION,
    DELEGATE_TOOL,
    MUSIC_TOOLS,
    VIDEO_TOOL,
    SANDBOX_INSTRUCTION,
    WORKER_INSTRUCTION,
    WORKER_TOOLS,
)
from .title import TitleService


# 一次回答里最多搜几次。超过后不再真的去搜，而是告诉模型"够了，直接答"。
MAX_SEARCHES_PER_ANSWER = 4
# 同一轮里紧挨着工具调用的一小段话（"我去查一下…"）算作这一步的说明：从正文收走，挂到工具卡片上。
# 只看结构不看措辞：够短、没分段才收；长篇正文（先讲一段再去画图之类）照常留在回答里。
PREAMBLE_MAX_CHARS = 200
SEARCH_BUDGET_EXHAUSTED = (
    "本次回答已经搜索过多次，不要再调用 web_search。"
    "请基于已经拿到的搜索结果直接回答用户；信息确实不足就如实说明缺了什么。"
)
FINAL_ROUND_NUDGE = (
    "工具调用次数已用完。现在请直接用已有的信息回答用户的问题，"
    "不要再尝试调用任何工具，也不要提到工具次数。"
)
# 快到轮数 / 时间上限时提醒一次：先把做好的交付出去，别等到被截停时手里还是半成品
WRAP_UP_ROUNDS = 6
WRAP_UP_SECONDS = 5 * 60
WRAP_UP_NUDGE = (
    "这条回答能用的{budget}快用完了。现在开始收尾：不要再开新的大块工作，"
    "先把已经做好的成品整理交付（该打包的打包、该写说明的写说明），"
    "再用几句话告诉用户哪些做完了、哪些还没做；没做完的部分用户回一句「继续」就能接着做。"
)
# 计费模型按额度收尾：用最近几轮的平均花费估算剩下的额度还够几轮。
# 够 QUOTA_WRAP_ROUNDS 轮时提醒收尾；只够一轮时这一轮不给工具，直接写回复（最多比额度多花这一轮，换来用户一定收到回答）
QUOTA_WRAP_ROUNDS = 3
QUOTA_AVERAGE_OVER = 3
QUOTA_FINAL_NUDGE = (
    "这条回答能用的额度快用完了，这是最后一次回复。现在不要再调用工具，用已有的结果直接回答用户："
    "说清哪些做完了（已经交付的文件）、哪些还没做；没做完的部分之后回一句「继续」就能接着做。"
)
# 每条回答的预算（计费模型）：按档位的软预算告诉模型（models.json 的 answer_budget），每轮报一次用了多少；
# 单条回答最多花本周额度的 ANSWER_SHARE_OF_WEEK，也不超过剩余额度。模型看得到预算，才会按预算定做多大、查多深
ANSWER_SHARE_OF_WEEK = 0.3
BUDGET_START_NOTE = (
    "这条回答的预算约 {budget:g} credits。每次调用模型都按用量扣，思考和写出来的字都算。"
    "照这个规模安排：先做出能交付的版本，预算紧就把范围收小，在回复里说明还能怎么扩展；不要在一处细节上反复打磨。"
)
BUDGET_STATUS_NOTE = "预算：这条回答已用 {spent:g} / {budget:g} credits{tail}。"
CAP_STOP_NOTE = "\n\n> 这条回答用到了单条回答的额度上限（本周额度的 30%），先停在这里，做到一半的进度都保存了。发一句「继续」就能接着做。"
# 输出被上游截断（finish_reason=length）时的补救：只想没写就关掉思考重来；写了一半就接着写
MAX_CONTINUATIONS = 3
CONTINUE_NUDGE = "（输出在上面断开了。紧接着断开处继续写完，不要重复已经写过的内容，不要加开场白或说明。）"
DIRECT_ANSWER_NUDGE = "思考已经足够了。现在不要再思考，直接输出给用户的完整回答。"
# 没写正文也没调工具：正常结束（finish_reason=stop 且有用量）是模型自己选择不回复，原样存空；其余按原因补一句说明
EMPTY_ANSWER_FALLBACK = "（这次没能生成回答，可能是思考太长把篇幅用完了。可以直接重试，或切换到「快速」再试。）"
EMPTY_ANSWER_CUT = "（连接中途断开，这次没有收到回答。可以直接重试。）"
EMPTY_ANSWER_OTHER = "（这次没能生成回答，可以直接重试。）"
# 历史里选择不回复的那条：空消息会被跳过，模型下一轮就不知道自己上次没说话
SILENT_HISTORY_NOTE = "[这条没有回复]"
# 回答进行中用户直接发来的补充：不打断，在两次调用模型之间作为用户消息交给模型（历史里按同样的样子还原）
STEER_NOTE = "（这是用户在你回答过程中发来的补充，结合它继续当前的工作。）\n\n{text}"
# 用户点停止打断的回答：历史里标出来，下一轮模型才知道上次没做完
INTERRUPTED_HISTORY_NOTE = "[这条回答被用户中途打断，没有写完]"
TOOL_LIMIT_FALLBACK = "\n\n（这次查了很多资料还没理清，可以换个问法或把问题拆小一点再试。）"

# 统筹模型派给执行助手的一块工作：最多这么多轮（执行助手是免费的 Scooby，不计费）
WORKER_MAX_ROUNDS = 50

# 回答被中途停下（services/runs.py）：_chat_with_stream 返回这个值
STOPPED = "stopped"
# 不是用户自己停的，要在回答末尾说清楚为什么停、怎么接着做
STOP_NOTES = {
    "evicted": f"\n\n> 同时在回答的对话超过了 {MAX_RUNS_PER_USER} 个，这条先停在这里，已经做好的部分都保存了。发一句「继续」就能接着做。",
    "timeout": f"\n\n> 这条回答已经做了 {MAX_RUN_SECONDS // 60} 分钟，先停在这里，已经做好的部分都保存了。发一句「继续」就能接着做。",
}
# 中途出错（额度用完、上游报错）：做到一半的照样存下来，不然重试之前就什么都没了
FAIL_NOTES = {
    "quota": "\n\n> 额度用完了，这条先停在这里，做到一半的进度都保存了。额度恢复后发一句「继续」就能接着做。",
    "error": "\n\n> 回答中途出错（{message}），已经做好的部分都保存了。发一句「继续」就能接着做。",
}

TOOL_MARKER_RE = re.compile(r"<!--tool:\d+-->")
# 同一个标记，带出工具记录的下标
TOOL_MARKER_INDEX_RE = re.compile(r"<!--tool:(\d+)-->")

# shell 输出：给模型看的保留头尾，给界面看的只留结尾
SHELL_OUTPUT_FOR_MODEL = 8000
SHELL_OUTPUT_HEAD = 2000
SHELL_OUTPUT_FOR_UI = 6000
SHELL_STREAM_INTERVAL = 0.3


class AIService:
    """AI 服务主入口。"""

    # 没配沙箱时的默认值（测试里也会绕过 __init__ 直接构造）
    tools = CHAT_TOOLS
    sandbox: SandboxService | None = None
    music: MusicService | None = None
    video: VideoService | None = None
    connectors: ConnectorHub | None = None

    def __init__(self):
        self.llm = LLMService()
        self.storage = StorageService()
        self.llm.url_signer = self.storage.signed_url
        self.search = SearchService(self.llm)
        self.image = ImageService(self.llm, self.storage)
        self.title = TitleService(self.llm)
        self.sandbox = SandboxService(self.storage)
        self.tools = CHAT_TOOLS_WITH_SHELL if self.sandbox.available else CHAT_TOOLS
        self.music = MusicService(self.llm, self.storage)
        if self.music.available:
            self.tools = self.tools + MUSIC_TOOLS
        self.video = VideoService(self.llm, self.storage)
        if self.video.available:
            self.tools = self.tools + [VIDEO_TOOL]
        from .usage import UsageService
        self.usage = UsageService()
        # 外接服务（connectors.json）：工具按用户的令牌拉，每轮回答临时并进来
        self.connectors = ConnectorHub()
        # 沙箱任务一步一个命令，做个 PPT 要十几轮，一次要一整套物料的能到八九十轮。
        # 这是没在 models.json 里单独配 max_tool_rounds 的模型的默认值（免费的 Scooby 配得更多）；
        # 较早的轮次会压缩（services/context.py），快到上限前提醒模型收尾，兜底的是单条回答的时间上限（runs.py）和额度
        self.max_tool_rounds = max(1, int(self._safe_env("CHAT_TOOL_MAX_ROUNDS", "80")))

    def _external_url(self, url: str) -> str:
        """交给中转站自己去取的地址：私有桶的文件换成限时地址，别的原样"""
        storage = getattr(self, "storage", None)
        return storage.signed_url(url) if storage else url

    def available_models(self) -> list[dict[str, Any]]:
        result = []
        for cfg in self.llm.get_chat_models():
            result.append({
                "id": cfg["id"],
                "name": cfg.get("name", cfg["id"]),
                "description": cfg.get("description", ""),
                "available": cfg.get("available", True),
                "is_default": cfg.get("is_default", False),
                "thinking_mode": cfg.get("thinking_mode", "never"),
                "default_thinking": cfg.get("default_thinking", False),
                "tags": cfg.get("tags", []),
                "supports_reasoning_effort": cfg.get("thinking_mode", "never") != "never",
                "min_tier": self.min_tier(cfg),
                # 相对 Campbell 的计费倍数（免费模型为 0）
                "cost_multiplier": cost_multiplier(cfg) if cfg.get("billable") else 0,
            })
        return result

    @staticmethod
    def min_tier(cfg: dict[str, Any]) -> int:
        """用这个模型至少要哪个档位（models.json 的 min_tier；临时档位也算）"""
        try:
            return max(1, int(cfg.get("min_tier") or 1))
        except (TypeError, ValueError):
            return 1

    def model_locked(self, cfg: dict[str, Any], user_id: str | None) -> bool:
        need = self.min_tier(cfg)
        return need > 1 and (not user_id or self.usage.get_tier(user_id)["level"] < need)

    def _model_cfg(self, model_id: str) -> dict[str, Any]:
        lookup = getattr(self.llm, "get_model_config", None)
        return lookup(model_id) if lookup else {}

    def chat_cost(self, cfg: dict[str, Any]) -> float:
        """发请求前预检的最小开销：一轮的中位值，按这个模型的计费倍数放大"""
        return self.usage.CHAT_COST * cost_multiplier(cfg)

    def get_default_model_id(self) -> str:
        return self.llm.get_default_chat_model_id()

    def normalize_chat_model_id(self, model_id: str | None = None) -> str:
        return self.llm.normalize_chat_model_id(model_id)

    def generate_title(self, user_message: str, assistant_message: str = "") -> str:
        return self.title.generate(user_message)

    def suggest_followups(self, user_message: str, assistant_message: str) -> list[str]:
        return self.title.suggest_followups(user_message, assistant_message)

    def chat_stream(
        self,
        message: str,
        history: list | None = None,
        model_id: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        images: list | None = None,
        thinking: bool | None = None,
        reasoning_effort: str | None = None,
        current_message_id: str | None = None,
        files: list | None = None,
        control: Any = None,
        auth: Any = None,
        action: dict | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """control：后台运行的这一轮（services/runs.py 的 Run），有 should_stop() 和 stop_reason。
        auth：登录的用户（services/lockauth.py 的 AuthUser），调外接服务时用 auth.token_for(服务) 换令牌。
        action：用户在外接工具卡片上点了确认 / 放弃（{message_id, trace_index, choice}），先执行再让模型总结"""
        requested_model_id = self.normalize_chat_model_id(model_id)
        runtime_model_id = requested_model_id
        session = ChatSession.query.get(session_id) if session_id else None
        if session_id and not session:
            yield {"type": "error", "message": "会话不存在"}
            return
        if session and session.model_id != requested_model_id:
            session.model_id = requested_model_id
            session.updated_at = datetime.utcnow()
            db.session.commit()

        cfg = self.llm.get_model_config(runtime_model_id)

        effective_thinking = self._resolve_thinking(cfg, thinking)
        assistant_message_id = str(uuid.uuid4())

        billable = self._is_billable_chat(cfg)

        if self.model_locked(cfg, user_id):
            need = self.usage.tier_name(self.min_tier(cfg))
            yield {"type": "message_start", "message_id": assistant_message_id}
            yield {"type": "error", "code": "model_locked",
                   "message": f"{cfg.get('name') or runtime_model_id} 需要「{need}」档位，可以换个模型继续。"}
            return

        if billable and user_id:
            ok, scope, quota_msg = self.usage.check(user_id, self.chat_cost(cfg))
            if not ok:
                yield {"type": "message_start", "message_id": assistant_message_id}
                yield {"type": "error", "code": f"quota_{scope}", "message": quota_msg}
                return

        yield {"type": "message_start", "message_id": assistant_message_id}

        content_parts: list[str] = []
        tool_trace: list[dict[str, Any]] = []
        # 外接服务的工具按这个用户的令牌拉（有缓存）；每个服务只并进一个入口工具，参数说明用到时再查
        catalog = self._connector_catalog(auth)
        chat_tools = self.tools + [connector.gateway(tools) for connector, tools in catalog]
        # 这一轮回答里跨工具调用共享的东西：沙箱连接、当前附件、等着给模型看的图片
        turn: dict[str, Any] = {
            "session": session, "files": files or [], "images": images or [], "sandbox": None, "pending_images": [],
            "control": control, "auth": auth,
            # 派活（delegate）用：执行助手是哪个模型、用户原话、回答正文（执行助手的步骤标记要插进来）
            "delegate_to": self._delegate_target(cfg),
            "user_message": message, "content_parts": content_parts,
        }
        # 思考：上游给的思考文字（有的只给小标题）照旧落库；界面只显示思考用时和 token 数
        reasoning_state: dict[str, Any] = {"parts": [], "started": None, "ended": None, "seconds": 0.0, "tokens": 0}
        llm_messages = self._build_messages(
            message=message,
            history=history or [],
            model_id=runtime_model_id,
            session_id=session_id,
            images=images or [],
            current_user_message_id=current_message_id,
            files=files or [],
            extra_system=self._connector_prompt(catalog),
        )
        llm_messages = self._preprocess_vision_if_blind(llm_messages, cfg)

        try:
            if action and session:
                yield from self._run_card_action(
                    action,
                    session=session,
                    tool_trace=tool_trace,
                    assistant_message_id=assistant_message_id,
                    user_id=user_id,
                    llm_messages=llm_messages,
                    content_parts=content_parts,
                    turn=turn,
                )
            if self._should_stream_chat(cfg):
                completed = yield from self._noting_errors(turn, self._chat_with_stream(
                    reasoning_state=reasoning_state,
                    tools=chat_tools + [DELEGATE_TOOL] if turn["delegate_to"] else chat_tools,
                    llm_messages=llm_messages,
                    model_id=runtime_model_id,
                    effective_thinking=effective_thinking,
                    reasoning_effort=reasoning_effort,
                    assistant_message_id=assistant_message_id,
                    user_id=user_id,
                    session_id=session_id,
                    current_user_images=images or [],
                    current_user_message_id=current_message_id,
                    tool_trace=tool_trace,
                    content_parts=content_parts,
                    billable=billable,
                    turn=turn,
                    steerable=True,
                ))
            else:
                completed = yield from self._noting_errors(turn, self._chat_with_complete(
                    llm_messages=llm_messages,
                    model_id=runtime_model_id,
                    effective_thinking=effective_thinking,
                    reasoning_effort=reasoning_effort,
                    assistant_message_id=assistant_message_id,
                    user_id=user_id,
                    session_id=session_id,
                    current_user_images=images or [],
                    current_user_message_id=current_message_id,
                    tool_trace=tool_trace,
                    content_parts=content_parts,
                    billable=billable,
                    turn=turn,
                    tools=chat_tools,
                ))
            yield from self._return_notes(control, assistant_message_id)
            if completed == STOPPED:
                yield from self._finish_stopped(
                    reason=getattr(control, "stop_reason", None) or "user",
                    assistant_message_id=assistant_message_id,
                    session=session,
                    content_parts=content_parts,
                    tool_trace=tool_trace,
                    reasoning_state=reasoning_state,
                )
                return
            if completed is False:
                self._save_partial(
                    self._fail_note(turn.get("failure")),
                    assistant_message_id=assistant_message_id,
                    session=session,
                    content_parts=content_parts,
                    tool_trace=tool_trace,
                    reasoning_state=reasoning_state,
                )
                return

            self._save_assistant_message(
                assistant_message_id=assistant_message_id,
                session=session,
                content="".join(content_parts),
                tool_trace=tool_trace,
                reasoning="".join(reasoning_state["parts"]),
                reasoning_seconds=self._reasoning_seconds(reasoning_state),
                reasoning_tokens=reasoning_state.get("tokens") or None,
                credits=reasoning_state.get("credits"),
            )

            end: dict[str, Any] = {"type": "message_end", "message_id": assistant_message_id}
            if turn.get("silent"):
                end["silent"] = True
            yield end

            if session and session.title == "新对话":
                title = self.title.generate(message)
                if title:
                    session.title = title
                    session.updated_at = datetime.utcnow()
                    db.session.commit()
                    yield {"type": "title_update", "title": title}
        except Exception as exc:
            print(f"[Chat] 异常: {type(exc).__name__}: {exc}")
            db.session.rollback()
            yield from self._return_notes(control, assistant_message_id)
            yield {"type": "error", "message": f"聊天失败: {exc}"}
            try:
                self._save_partial(
                    self._fail_note({"message": str(exc)}),
                    assistant_message_id=assistant_message_id,
                    session=session,
                    content_parts=content_parts,
                    tool_trace=tool_trace,
                    reasoning_state=reasoning_state,
                )
            except Exception as save_exc:
                db.session.rollback()
                print(f"[Chat] 保存半截回答失败: {type(save_exc).__name__}: {save_exc}")
        finally:
            # 被新回答挤掉 / 超时的：存好快照就把沙箱释放掉，不再空等回收
            self._snapshot_later(turn, release=getattr(control, "stop_reason", None) in ("evicted", "timeout"))

    def _delegate_target(self, cfg: dict[str, Any]) -> str:
        """这个模型能派活给谁（models.json 的 delegate_to）；没配、或者没有沙箱就不派"""
        target = str((cfg or {}).get("delegate_to") or "").strip()
        return target if target and self._sandbox_ready() else ""

    def _run_delegate(
        self,
        arguments: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        turn: dict[str, Any],
    ) -> Generator[dict[str, Any], None, str]:
        """
        统筹模型派的一块活：执行助手（免费的 Scooby）在同一个沙箱里用自己的一套上下文把它做完。
        它的每一步照常进回答的工具记录（带 taskId），界面上收在这块工作的卡片里；它的思考和正文不给用户看，
        正文就是交回给统筹模型的报告。
        """
        title = str(arguments.get("title") or "").strip()[:40] or "执行任务"
        task = str(arguments.get("task") or "").strip()
        worker_id = str(turn.get("delegate_to") or "")
        worker_cfg = self.llm.get_model_config(worker_id) or {}
        task_id = uuid.uuid4().hex[:8]
        trace: dict[str, Any] = {
            "kind": "task", "id": task_id, "title": title, "task": task, "status": "running",
            "model": worker_cfg.get("name") or worker_id,
        }
        tool_trace.append(trace)
        started = time.monotonic()
        yield {
            "_append_marker": True, "type": "task_start", "message_id": assistant_message_id,
            "id": task_id, "title": title, "task": task, "model": trace["model"],
        }

        def finish(success: bool, report: str) -> dict[str, Any]:
            seconds = round(time.monotonic() - started, 1)
            trace.update({"status": "done", "success": success, "report": report, "seconds": seconds})
            return {"type": "task_end", "message_id": assistant_message_id, "id": task_id,
                    "success": success, "report": report, "seconds": seconds}

        if not task:
            yield finish(False, "没有任务说明")
            return "task 为空：写清这块工作的目标、输入、产出文件名、规格和验收标准再派。"

        parent_parts: list[str] = turn.get("content_parts") if isinstance(turn.get("content_parts"), list) else []
        worker_parts: list[str] = []
        messages = [
            {"role": "system", "content": f"{WORKER_INSTRUCTION}\n\n{current_date_context()}\n\n{SANDBOX_INSTRUCTION}"},
            {"role": "user", "content": f"{task}\n\n---\n用户的原话（仅供参考，以上面的任务说明为准）：\n{turn.get('user_message') or ''}"},
        ]
        first_step = len(tool_trace)
        # 执行助手有自己的截图队列；统筹模型这一轮之前要看的图先收起来，做完放回去
        saved_images = turn.get("pending_images") or []
        turn["pending_images"] = []
        turn["task_id"] = task_id
        result: Any = None
        error = ""
        try:
            worker = self._chat_with_stream(
                llm_messages=messages,
                model_id=worker_id,
                effective_thinking=self._resolve_thinking(worker_cfg, None),
                reasoning_effort=None,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session_id,
                current_user_images=[],
                current_user_message_id=None,
                tool_trace=tool_trace,
                content_parts=worker_parts,
                billable=False,
                reasoning_state={"parts": [], "started": None, "ended": None, "seconds": 0.0, "tokens": 0},
                turn=turn,
                tools=WORKER_TOOLS,
                max_rounds=WORKER_MAX_ROUNDS,
            )
            while True:
                try:
                    event = next(worker)
                except StopIteration as stop:
                    result = stop.value
                    break
                kind = event.get("type")
                if kind == "shell_start":
                    # 步骤卡片的位置标记插进回答正文（执行助手自己的正文不给用户看）
                    idx = next((i for i, t in enumerate(tool_trace) if t.get("kind") == "shell" and t.get("id") == event.get("id")), -1)
                    if idx >= 0:
                        parent_parts.append(f"<!--tool:{idx}-->")
                    yield event
                elif kind in ("shell_output", "shell_end", "shell_env"):
                    yield event
                elif kind == "error":
                    error = str(event.get("message") or "执行出错")
        finally:
            turn["task_id"] = None
            turn["pending_images"] = saved_images

        report = TOOL_MARKER_RE.sub("", "".join(worker_parts)).strip()
        steps = [t for t in tool_trace[first_step:] if t.get("kind") == "shell"]
        failed = sum(1 for t in steps if t.get("success") is False)
        delivered: dict[str, dict[str, Any]] = {}
        for step in steps:
            for f in step.get("files") or []:
                if f.get("url"):
                    delivered[f.get("path") or f.get("name")] = f
        if result == STOPPED:
            yield finish(False, report or "这块工作做到一半被停下了")
            return "回答被停下了（用户停止或超时），不要再派活。"
        success = result is True and not error
        if not report:
            report = error or "执行助手没有写报告"
        yield finish(success, report)
        lines = [f"执行助手的报告（{len(steps)} 步，{failed} 步出错）：", report]
        if delivered:
            lines.append("这块工作交付的文件：" + "、".join(f"{f.get('path') or f.get('name')}（{_human_size(f.get('size') or 0)}）" for f in delivered.values()))
        if error:
            lines.append(f"执行中断：{error}")
        return "\n".join(lines)

    def _max_rounds(self, model_id: str) -> int:
        """一条回答最多几轮工具调用：models.json 里按模型配（免费的 Scooby 给得多），没配用 CHAT_TOOL_MAX_ROUNDS"""
        getter = getattr(self.llm, "get_model_config", None)
        cfg = getter(model_id) if callable(getter) else {}
        try:
            return max(1, int((cfg or {}).get("max_tool_rounds") or self.max_tool_rounds))
        except (TypeError, ValueError):
            return self.max_tool_rounds

    def _available(self, user_id: str | None) -> float | None:
        """这个人现在还能花多少 credits；查不到返回 None"""
        available = getattr(self.usage, "available", None)
        if not user_id or not callable(available):
            return None
        try:
            return float(available(user_id))
        except Exception as exc:
            print(f"[Usage] 查询剩余额度失败: {type(exc).__name__}: {exc}")
            return None

    def _rounds_for(self, left: float, model_cfg: dict[str, Any], costs: list[float]) -> int | None:
        """left 这么多 credits 大约还够几轮：按最近几轮的平均花费估算（不低于一轮的预检下限）。还没花过返回 None"""
        if not costs:
            return None
        recent = costs[-QUOTA_AVERAGE_OVER:]
        per_round = max(self.chat_cost(model_cfg), sum(recent) / len(recent))
        return int(max(0.0, left) // per_round)

    def _answer_budget(
        self, user_id: str | None, model_cfg: dict[str, Any], effective_thinking: bool, reasoning_effort: str | None,
    ) -> dict[str, float] | None:
        """这条回答的预算：soft 是按档位告诉模型的目标，cap 是单条回答最多能花的（本周额度的一定比例）。
        都还要再和剩余额度取小（每轮现查）。查不到周额度返回 None"""
        weekly_limit = getattr(self.usage, "weekly_limit", None)
        if not user_id or not callable(weekly_limit):
            return None
        try:
            cap = float(weekly_limit(user_id)) * ANSWER_SHARE_OF_WEEK
        except Exception as exc:
            print(f"[Usage] 查询周额度失败: {type(exc).__name__}: {exc}")
            return None
        level = thinking_level(effective_thinking, reasoning_effort)
        soft = (model_cfg.get("answer_budget") or {}).get(level)
        try:
            soft = min(float(soft), cap) if soft else cap
        except (TypeError, ValueError):
            soft = cap
        return {"soft": soft, "cap": cap}

    @staticmethod
    def _budget_running_out(
        turn: dict[str, Any] | None, *, rounds_left: int, quota_rounds: int | None = None, budget_rounds: int | None = None,
    ) -> str:
        """轮数、额度、预算或时间快用完时返回提醒里的说法（"操作次数（还剩 5 次）"），还够就返回空"""
        if quota_rounds is not None and quota_rounds <= QUOTA_WRAP_ROUNDS:
            return f"额度（大约还够 {max(1, quota_rounds)} 次操作）"
        if budget_rounds is not None and budget_rounds <= QUOTA_WRAP_ROUNDS:
            return f"预算（大约还够 {max(1, budget_rounds)} 次操作）"
        if rounds_left <= WRAP_UP_ROUNDS:
            return f"操作次数（还剩 {rounds_left} 次）"
        started = getattr((turn or {}).get("control"), "started_at", None)
        if isinstance(started, (int, float)):
            left = MAX_RUN_SECONDS - (time.time() - started)
            if left <= WRAP_UP_SECONDS:
                return f"时间（还剩约 {max(1, round(left / 60))} 分钟）"
        return ""

    @staticmethod
    def _stopped(turn: dict[str, Any] | None) -> bool:
        control = (turn or {}).get("control")
        return bool(control and control.should_stop())

    @staticmethod
    def _take_notes(turn: dict[str, Any] | None, *, close: bool = False) -> list[dict[str, Any]]:
        """取走用户在回答进行中发来的补充（services/runs.py）；没在后台跑的回答没有补充"""
        take = getattr((turn or {}).get("control"), "take_notes", None)
        return take(close=close) if take else []

    @staticmethod
    def _close_notes(control: Any) -> list[dict[str, Any]]:
        """回答结束：不再收补充，交回没来得及送达的（前端放回待发队列）"""
        close = getattr(control, "close_notes", None)
        return close() if close else []

    def _return_notes(self, control: Any, assistant_message_id: str) -> Generator[dict[str, Any], None, None]:
        left = self._close_notes(control)
        if left:
            print(f"[Chat] 回答结束时还有 {len(left)} 条补充没送达，交回前端")
            yield {"type": "notes_returned", "message_id": assistant_message_id,
                   "notes": [{"id": n["id"], "text": n["text"]} for n in left]}

    @staticmethod
    def _deliver_notes(
        notes: list[dict[str, Any]],
        *,
        llm_messages: list[dict[str, Any]],
        tool_trace: list[dict[str, Any]],
        content_parts: list[str],
        assistant_message_id: str,
    ) -> Generator[dict[str, Any], None, None]:
        """把补充交给模型：作为一条用户消息接在已有的上下文后面；回答里在送达的位置留一个标记，界面在那里显示这条补充"""
        if not notes:
            return
        for note in notes:
            tool_trace.append({"kind": "note", "id": note["id"], "text": note["text"], "status": "done", "success": True})
            content_parts.append(f"<!--tool:{len(tool_trace) - 1}-->")
            yield {"type": "note_delivered", "message_id": assistant_message_id, "id": note["id"], "text": note["text"]}
        text = STEER_NOTE.format(text="\n\n".join(note["text"] for note in notes))
        last = llm_messages[-1] if llm_messages else None
        if last and last.get("role") == "user":
            # 有的上游不收连着的两条用户消息（比如上一轮刚给模型看过截图）：并进同一条
            if isinstance(last.get("content"), list):
                last["content"] = [*last["content"], {"type": "text", "text": text}]
            else:
                last["content"] = f"{last.get('content') or ''}\n\n{text}".strip()
        else:
            llm_messages.append({"role": "user", "content": text})
        print(f"[Chat] 送达用户补充 {len(notes)} 条")

    def _finish_stopped(
        self,
        *,
        reason: str,
        assistant_message_id: str,
        session: ChatSession | None,
        content_parts: list[str],
        tool_trace: list[dict[str, Any]],
        reasoning_state: dict[str, Any],
    ) -> Generator[dict[str, Any], None, None]:
        """中途停下：已经写出来的和做完的步骤照常保存（丢弃 / 会话已删除的除外）"""
        note = STOP_NOTES.get(reason)
        if note:
            content_parts.append(note)
            yield {"type": "content_delta", "delta": note}
        if reason not in ("discard", "deleted"):
            self._save_partial(
                "",
                assistant_message_id=assistant_message_id,
                session=session,
                content_parts=content_parts,
                tool_trace=tool_trace,
                reasoning_state=reasoning_state,
                stopped=reason,
            )
        print(f"[Chat] 回答中途停止（{reason}）")
        yield {"type": "message_end", "message_id": assistant_message_id, "stopped": reason}

    def _save_partial(
        self,
        note: str,
        *,
        assistant_message_id: str,
        session: ChatSession | None,
        content_parts: list[str],
        tool_trace: list[dict[str, Any]],
        reasoning_state: dict[str, Any],
        stopped: str | None = None,
    ) -> None:
        """做到一半的回答（停下 / 出错）：写出来的正文和做过的步骤存下来，末尾附一句说明；什么都还没做就不存。
        stopped：停下的原因（runs.py 的 stop_reason），历史里据此告诉模型上次没做完"""
        for item in tool_trace:
            if item.get("status") == "running":
                item.update({"status": "done", "success": False})
        if not session or not ("".join(content_parts).strip() or tool_trace):
            return
        live = db.session.get(ChatSession, session.id)
        if not live:
            return
        self._save_assistant_message(
            assistant_message_id=assistant_message_id,
            session=live,
            content="".join(content_parts) + note,
            tool_trace=tool_trace,
            reasoning="".join(reasoning_state["parts"]),
            reasoning_seconds=self._reasoning_seconds(reasoning_state),
            reasoning_tokens=reasoning_state.get("tokens") or None,
            stopped=stopped,
            credits=reasoning_state.get("credits"),
        )

    @staticmethod
    def _fail_note(failure: dict[str, Any] | None) -> str:
        failure = failure or {}
        if str(failure.get("code") or "").startswith("quota_"):
            return FAIL_NOTES["quota"]
        message = str(failure.get("message") or "未知错误").strip()[:80]
        return FAIL_NOTES["error"].format(message=message)

    @staticmethod
    def _noting_errors(turn: dict[str, Any], events: Generator[dict[str, Any], None, Any]) -> Generator[dict[str, Any], None, Any]:
        """原样转发一轮回答的事件，顺手记下报过的错（出错收尾时要用它写说明）"""
        try:
            while True:
                try:
                    event = next(events)
                except StopIteration as stop:
                    return stop.value
                if event.get("type") == "error":
                    turn["failure"] = event
                yield event
        finally:
            events.close()

    @staticmethod
    def _empty_answer_note(finish_reason: str, usage: dict[str, Any] | None) -> str:
        """空回答的说明：正常结束且有用量是模型主动不回复（返回空），其余是意外"""
        if finish_reason == "stop" and usage:
            return ""
        if finish_reason == "length":
            return EMPTY_ANSWER_FALLBACK
        if not finish_reason:
            return EMPTY_ANSWER_CUT
        return EMPTY_ANSWER_OTHER

    def _should_stream_chat(self, cfg: dict[str, Any]) -> bool:
        transport = str(cfg.get("transport") or cfg.get("provider") or "").strip().lower()
        if transport.startswith("anthropic") and not is_anthropic_messages(cfg):
            return False
        return True

    def _record_chat_usage(
        self, user_id: str, raw_usage: dict[str, Any] | None, model_id: str, own_prompt: int | None = None,
    ) -> float:
        """记账，返回这一轮扣了多少 credits（记账失败返回 0）"""
        try:
            cfg = self.llm.get_model_config(model_id)
            # 中转站塞进来的 instructions 不算用户的
            billed = strip_injected(raw_usage, own_prompt)
            spent = self.usage.record_chat_call(user_id, billed, cfg)
            injected = (billed or {}).get("injected_tokens") if isinstance(billed, dict) else None
            note = f"，扣除中转注入 {injected}" if injected else ""
            print(f"[Usage] chat {model_id} 扣 {spent:g} credits{note} (usage={raw_usage})")
            return float(spent or 0)
        except Exception as exc:
            print(f"[Usage] record_chat_call failed: {type(exc).__name__}: {exc}")
            return 0.0

    def _record_image_usage(self, user_id: str, raw_usage: dict[str, Any] | None) -> None:
        try:
            cfg = self.llm.get_model_config("image_generator")
            spent = self.usage.record_image_call(user_id, raw_usage, cfg)
            print(f"[Usage] image {cfg.get('model')} 扣 {spent:g} credits (usage={raw_usage})")
        except Exception as exc:
            print(f"[Usage] record_image_call failed: {type(exc).__name__}: {exc}")

    def _is_billable_chat(self, cfg: dict[str, Any]) -> bool:
        """models.json 里标记 billable 的模型走 Campbell 配额；其他模型免费。"""
        return bool(cfg.get("billable"))

    def _chat_with_stream(
        self,
        *,
        llm_messages: list[dict[str, Any]],
        model_id: str,
        effective_thinking: bool,
        reasoning_effort: str | None,
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        current_user_images: list[str],
        current_user_message_id: str | None,
        tool_trace: list[dict[str, Any]],
        content_parts: list[str],
        billable: bool = False,
        reasoning_state: dict[str, Any] | None = None,
        turn: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        max_rounds: int | None = None,
        steerable: bool = False,
    ) -> Generator[dict[str, Any], None, None]:
        """steerable：这一层收用户的补充（只有面向用户的那一层；执行助手的子任务不收，补充等回到这一层再送达）"""
        turn = turn if turn is not None else {"pending_images": []}
        tools = tools if tools is not None else self.tools
        continuations = 0
        round_thinking = effective_thinking
        max_rounds = max_rounds or self._max_rounds(model_id)
        # 收尾提醒只给在动手干活（调过工具）的回答
        used_tools = wrap_up_sent = quota_final = capped = False
        # 这条回答每一轮扣的 credits，用来估算剩下的额度还够几轮
        round_costs: list[float] = []
        # 这条回答自己产生的消息从这里开始；较早的工具轮次攒够一批就压缩（services/context.py）
        turn_start = compacted = len(llm_messages)
        model_cfg = self._model_cfg(model_id)
        # 计费模型给这条回答定预算，开头告诉模型（只往后追加，前缀不变）
        budget = self._answer_budget(user_id, model_cfg, effective_thinking, reasoning_effort) if billable else None
        if budget and tools:
            available = self._available(user_id)
            if available is not None:
                budget["soft"] = min(budget["soft"], available)
            llm_messages.append({"role": "system", "content": BUDGET_START_NOTE.format(budget=round(budget["soft"]))})
        # 中转注入的扣除按 OpenAI 的分词估算，Messages API 的分词不同，不扣
        strip_relay = not is_anthropic_messages(model_cfg)
        for _round in range(max_rounds):
            if self._stopped(turn):
                return STOPPED
            if steerable:
                # 上一轮的工具结果都接上了，这是插进用户补充的安全间隙
                yield from self._deliver_notes(
                    self._take_notes(turn), llm_messages=llm_messages, tool_trace=tool_trace,
                    content_parts=content_parts, assistant_message_id=assistant_message_id,
                )
            # 额度和预算还够几轮：硬上限是剩余额度和单条回答上限里小的那个，软的是告诉模型的预算
            quota_rounds = budget_rounds = None
            if billable and used_tools and not quota_final:
                spent = sum(round_costs)
                available = self._available(user_id)
                if available is not None:
                    hard_left = available
                    if budget:
                        capped = budget["cap"] - spent < available
                        hard_left = min(available, budget["cap"] - spent)
                    quota_rounds = self._rounds_for(hard_left, model_cfg, round_costs)
                if budget:
                    budget_rounds = self._rounds_for(budget["soft"] - spent, model_cfg, round_costs)
                    tail = ("，已经超出预算" if spent > budget["soft"]
                            else f"，照最近的用量大约还够 {budget_rounds} 次操作" if budget_rounds is not None else "")
                    llm_messages.append({"role": "system", "content": BUDGET_STATUS_NOTE.format(
                        spent=round(spent), budget=round(budget["soft"]), tail=tail)})
            last_paid_round = quota_rounds is not None and quota_rounds <= 1
            if used_tools and not wrap_up_sent and not last_paid_round:
                running_out = self._budget_running_out(
                    turn, rounds_left=max_rounds - _round - 1, quota_rounds=quota_rounds, budget_rounds=budget_rounds,
                )
                if running_out:
                    llm_messages.append({"role": "system", "content": WRAP_UP_NUDGE.format(budget=running_out)})
                    wrap_up_sent = True
            before = compacted
            compacted = compact_turn(llm_messages, turn_start, compacted)
            if compacted != before:
                print(f"[Chat] 第 {_round + 1} 轮压缩较早的工具记录，上下文约 {count_prompt(llm_messages, tools)} token")

            # 额度（或单条回答的上限）只够这一轮：提示模型不再调工具，直接写回复
            if last_paid_round:
                quota_final = True
                llm_messages.append({"role": "system", "content": QUOTA_FINAL_NUDGE})
                print(f"[Chat] 第 {_round + 1} 轮{'到了单条回答的上限' if capped else '额度'}只够这一轮，直接回答")
            if _round > 0 and billable and user_id:
                # 收尾那一轮只要额度还没花光就放行
                ok, scope, quota_msg = self.usage.check(user_id, 0.01 if quota_final else self.chat_cost(model_cfg))
                if not ok:
                    yield {"type": "error", "code": f"quota_{scope}", "message": quota_msg}
                    return False

            round_content = ""
            # Messages API 这一轮的完整内容块（含思考块），下一轮原样发回
            round_blocks: list[dict[str, Any]] | None = None
            parsed_calls = []
            round_usage: dict[str, Any] | None = None
            tool_call_accumulators: dict[int, dict[str, Any]] = {}

            # 收尾轮（到了轮数上限，或额度只够这一轮）：靠提示让模型用手里已有的结果直接作答。
            # 请求照常带工具：工具定义在缓存前缀最前面，拿掉它整段上下文都读不到缓存，收尾这一轮反而最贵。
            # 模型要是还调工具，不执行，直接结束（见下面）
            final_round = _round == max_rounds - 1
            if final_round and _round > 0 and not quota_final:
                llm_messages.append({"role": "system", "content": FINAL_ROUND_NUDGE})
            closing_round = quota_final or (final_round and _round > 0)
            round_tools = tools
            round_start = len(content_parts)
            finish_reason = ""
            own_prompt = count_prompt(llm_messages, round_tools) if billable and user_id and strip_relay else None
            # 这一轮从发出请求到开始出正文 / 调工具，就是模型在想的时间
            round_began = time.monotonic()
            round_output_at: float | None = None
            round_reasoning: list[str] = []

            upstream = self.llm.stream_chat_completion(
                llm_messages,
                model=model_id,
                tools=round_tools,
                enable_thinking=round_thinking,
                reasoning_effort=reasoning_effort,
            )
            for chunk in upstream:
                if self._stopped(turn):
                    # 用户停止 / 被挤掉：断开上游，不再为这一轮付 token
                    close = getattr(upstream, "close", None)
                    if close:
                        close()
                    break
                if chunk.get("finish_reason"):
                    finish_reason = str(chunk["finish_reason"])
                if chunk.get("type") == "error":
                    yield {"type": "error", "message": chunk.get("content", "请求失败")}
                    return False

                if chunk.get("type") == "usage":
                    round_usage = chunk.get("usage")
                    continue
                if chunk.get("type") == "anthropic_content":
                    round_blocks = chunk.get("content")
                    continue

                delta = chunk.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if isinstance(reasoning, str) and reasoning:
                    round_reasoning.append(reasoning)
                    if reasoning_state is not None:
                        now = time.monotonic()
                        if reasoning_state["started"] is None:
                            reasoning_state["started"] = now
                        reasoning_state["ended"] = now
                        reasoning_state["parts"].append(reasoning)
                    yield {"type": "reasoning_delta", "delta": reasoning}
                content = delta.get("content") or ""
                if (content or delta.get("tool_calls")) and round_output_at is None:
                    round_output_at = time.monotonic()
                if content:
                    round_content += content
                    content_parts.append(content)
                    yield {"type": "content_delta", "delta": content}

                for tc_delta in delta.get("tool_calls") or []:
                    idx = int(tc_delta.get("index", 0))
                    if idx not in tool_call_accumulators:
                        tool_call_accumulators[idx] = {
                            "id": tc_delta.get("id") or str(uuid.uuid4()),
                            "name": "",
                            "arguments": "",
                        }
                    accumulator = tool_call_accumulators[idx]
                    if tc_delta.get("id"):
                        accumulator["id"] = tc_delta["id"]
                    fn = tc_delta.get("function") or {}
                    if fn.get("name"):
                        accumulator["name"] = fn["name"]
                    if fn.get("arguments"):
                        accumulator["arguments"] += fn["arguments"]

            if billable and user_id:
                round_costs.append(self._record_chat_usage(user_id, round_usage, model_id, own_prompt))
                if reasoning_state is not None:
                    # 这条回答一共扣了多少，存在消息上（之后按档位统计花费分布，定预算用）
                    reasoning_state["credits"] = round(float(reasoning_state.get("credits") or 0) + round_costs[-1], 2)

            round_ended = time.monotonic()
            round_think = self._thinking_seconds(round_began, round_output_at, round_ended, round_usage)
            stats = self._account_reasoning(
                reasoning_state,
                usage=round_usage,
                seconds=round_think,
                reasoning_text="".join(round_reasoning),
            )
            if stats:
                yield stats
            else:
                # 这一轮没有思考：从发请求到出结果的时间全算在写出来的内容上
                round_think = 0.0
            if self._stopped(turn):
                # 停在半截的工具调用不执行
                return STOPPED

            for idx in sorted(tool_call_accumulators.keys()):
                call = tool_call_accumulators[idx]
                try:
                    arguments = json.loads(call["arguments"]) if call["arguments"] else {}
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                parsed_calls.append({
                    "id": call["id"],
                    "name": call["name"],
                    "arguments": arguments,
                    "raw_arguments": call["arguments"],
                })
            self._attach_prep(
                parsed_calls,
                seconds=round_ended - round_began - round_think,
                usage=round_usage,
            )

            if closing_round and parsed_calls:
                print(f"[Chat] 收尾轮仍要调用工具（{'、'.join(c['name'] for c in parsed_calls)}），不执行，直接结束")
                note = (CAP_STOP_NOTE if capped else FAIL_NOTES["quota"]) if quota_final else TOOL_LIMIT_FALLBACK
                content_parts.append(note)
                yield {"type": "content_delta", "delta": note}
                return True

            if not parsed_calls:
                if finish_reason == "length" and continuations < MAX_CONTINUATIONS:
                    continuations += 1
                    print(f"[Chat] 输出被截断（{'正文为空' if not round_content else f'已写 {len(round_content)} 字'}），第 {continuations} 次补救")
                    if round_content:
                        llm_messages.append(self._assistant_turn(round_content, round_blocks))
                        llm_messages.append({"role": "user", "content": CONTINUE_NUDGE})
                    else:
                        # 篇幅全花在思考上：关掉思考，让它直接写
                        round_thinking = False
                        llm_messages.append({"role": "system", "content": DIRECT_ANSWER_NUDGE})
                    continue
                if steerable:
                    # 写最终回答的时候用户补充了：这段回答照留，带着补充接着做，不用用户再发一遍
                    late = self._take_notes(turn, close=True)
                    if late:
                        if round_content:
                            llm_messages.append(self._assistant_turn(round_content, round_blocks))
                        yield from self._deliver_notes(
                            late, llm_messages=llm_messages, tool_trace=tool_trace,
                            content_parts=content_parts, assistant_message_id=assistant_message_id,
                        )
                        continue
                if not "".join(content_parts).strip() and not tool_trace:
                    note = self._empty_answer_note(finish_reason, round_usage)
                    if not note:
                        print("[Chat] 模型选择不回复")
                        content_parts.clear()
                        turn["silent"] = True
                        return True
                    print(f"[Chat] 空回答（finish_reason={finish_reason or '无'}，用量{'有' if round_usage else '无'}）")
                    content_parts.append(note)
                    yield {"type": "content_delta", "delta": note}
                return True

            used_tools = True
            preamble = self._take_preamble(round_content, content_parts, round_start)
            llm_messages.append(self._assistant_turn(
                round_content or None, round_blocks, tool_calls=self._build_tool_calls_for_history(parsed_calls),
            ))

            for position, call in enumerate(parsed_calls):
                if self._stopped(turn):
                    return STOPPED
                yield from self._yield_tool_call_events(
                    preamble=preamble if position == 0 else "",
                    call=call,
                    tool_trace=tool_trace,
                    assistant_message_id=assistant_message_id,
                    user_id=user_id,
                    session_id=session_id,
                    current_user_images=current_user_images,
                    current_user_message_id=current_user_message_id,
                    llm_messages=llm_messages,
                    content_parts=content_parts,
                    turn=turn,
                )
            # shell 的 show：工具结果只能是文字，图片放在这一轮所有工具结果之后单独给模型看
            if turn.get("pending_images"):
                parts: list[dict[str, Any]] = [{"type": "text", "text": "[沙箱截图] 以下是 shell 的 show 参数要求查看的图片，检查后继续。"}]
                for data_url in turn["pending_images"]:
                    parts.append({"type": "image_url", "image_url": {"url": data_url}})
                llm_messages.append({"role": "user", "content": parts})
                turn["pending_images"] = []

        limit_text = TOOL_LIMIT_FALLBACK
        content_parts.append(limit_text)
        yield {"type": "content_delta", "delta": limit_text}
        return True

    @staticmethod
    def _assistant_turn(content: str | None, blocks: list[dict[str, Any]] | None,
                        tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """这一轮的助手消息；Messages API 的内容块（思考块要原样回传）挂在 _anthropic_content 上"""
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        if blocks:
            message["_anthropic_content"] = blocks
        return message

    def _chat_with_complete(
        self,
        *,
        llm_messages: list[dict[str, Any]],
        model_id: str,
        effective_thinking: bool,
        reasoning_effort: str | None,
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        current_user_images: list[str],
        current_user_message_id: str | None,
        tool_trace: list[dict[str, Any]],
        content_parts: list[str],
        billable: bool = False,
        turn: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        turn = turn if turn is not None else {"pending_images": []}
        runtime = self.llm.provider_runtime.build_state(
            messages=llm_messages,
            model_id=model_id,
            tools=tools if tools is not None else self.tools,
            enable_thinking=effective_thinking,
            reasoning_effort=reasoning_effort,
        )
        if not runtime:
            yield {"type": "error", "message": "API 密钥未配置"}
            return False

        print(f"[Chat] runtime transport: {runtime.get('kind')} model={model_id}")

        for _round in range(self._max_rounds(model_id)):
            if self._stopped(turn):
                return STOPPED
            if _round > 0 and billable and user_id:
                ok, scope, quota_msg = self.usage.check(user_id, self.chat_cost(self._model_cfg(model_id)))
                if not ok:
                    yield {"type": "error", "code": f"quota_{scope}", "message": quota_msg}
                    return False

            response = self.llm.provider_runtime.request_turn(runtime)
            if response is None:
                yield {"type": "error", "message": "请求失败"}
                return False

            if billable and user_id:
                self._record_chat_usage(user_id, response.get("usage"), model_id)

            content_text = strip_assistant_reasoning(response.get("content") or "")
            parsed_calls = response.get("tool_calls") or []

            if content_text:
                content_parts.append(content_text)
                yield {"type": "content_delta", "delta": content_text}

            if not parsed_calls:
                if not content_text.strip():
                    yield {"type": "error", "message": "模型返回空响应，请重试"}
                    return False
                return True

            self.llm.provider_runtime.append_assistant_history(
                runtime,
                response.get("assistant_history_item"),
                parsed_calls=parsed_calls,
                content_text=content_text,
            )

            tool_results: list[dict[str, Any]] = []
            for call in parsed_calls:
                tool_content = yield from self._stream_tool_call_result(
                    call=call,
                    tool_trace=tool_trace,
                    assistant_message_id=assistant_message_id,
                    user_id=user_id,
                    session_id=session_id,
                    current_user_images=current_user_images,
                    current_user_message_id=current_user_message_id,
                    content_parts=content_parts,
                    turn=turn,
                )
                turn["pending_images"] = []  # 这条通道的工具结果只收文字
                tool_results.append({
                    "id": call["id"],
                    "name": call["name"],
                    "content": tool_content,
                })

            self.llm.provider_runtime.append_tool_results(runtime, tool_results)

        limit_text = TOOL_LIMIT_FALLBACK
        content_parts.append(limit_text)
        yield {"type": "content_delta", "delta": limit_text}
        return True

    @staticmethod
    def _take_preamble(round_content: str, content_parts: list[str], round_start: int) -> str:
        """这一轮在工具调用前说的话够短，就当作这一步的说明收走：从正文删掉，交给第一个工具卡片。"""
        text = round_content.strip()
        if not text or len(text) > PREAMBLE_MAX_CHARS or "\n\n" in text:
            return ""
        del content_parts[round_start:]
        return text

    def _yield_tool_call_events(
        self,
        *,
        preamble: str = "",
        call: dict[str, Any],
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        current_user_images: list[str],
        current_user_message_id: str | None,
        llm_messages: list[dict[str, Any]],
        content_parts: list[str],
        turn: dict[str, Any] | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        tool_response = self._execute_tool_call(
            call,
            tool_trace=tool_trace,
            assistant_message_id=assistant_message_id,
            user_id=user_id,
            session_id=session_id,
            current_user_images=current_user_images,
            current_user_message_id=current_user_message_id,
            turn=turn,
        )
        while True:
            try:
                event = next(tool_response)
                if isinstance(event, dict):
                    marker = event.pop("_append_marker", False)
                    if marker:
                        content_parts.append(f"<!--tool:{len(tool_trace) - 1}-->")
                        if preamble:
                            # 前端据此把刚显示过的这句话从正文收进卡片
                            tool_trace[-1]["preamble"] = preamble
                            event["preamble"] = preamble
                            preamble = ""
                    yield event
            except StopIteration as stop:
                llm_messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": stop.value or "工具执行完成",
                })
                return

    def _stream_tool_call_result(
        self,
        *,
        call: dict[str, Any],
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        current_user_images: list[str],
        current_user_message_id: str | None,
        content_parts: list[str],
        turn: dict[str, Any] | None = None,
    ) -> Generator[dict[str, Any], None, str]:
        tool_response = self._execute_tool_call(
            call,
            tool_trace=tool_trace,
            assistant_message_id=assistant_message_id,
            user_id=user_id,
            session_id=session_id,
            current_user_images=current_user_images,
            current_user_message_id=current_user_message_id,
            turn=turn,
        )
        while True:
            try:
                event = next(tool_response)
                if not isinstance(event, dict):
                    continue
                marker = event.pop("_append_marker", False)
                if marker:
                    content_parts.append(f"<!--tool:{len(tool_trace) - 1}-->")
                yield event
            except StopIteration as stop:
                return stop.value or "工具执行完成"

    def _execute_tool_call(
        self,
        call: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        current_user_images: list[str],
        current_user_message_id: str | None,
        turn: dict[str, Any] | None = None,
    ):
        name = str(call.get("name") or "").strip()
        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        print(f"[Chat] tool_call: {name}({json.dumps(arguments, ensure_ascii=False)[:300]})")

        gateway = self.connectors.by_tool_name(name) if self.connectors else None
        if gateway:
            return (yield from self._run_gateway(
                gateway, arguments,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                turn=turn if turn is not None else {},
                confirmed=bool(call.get("confirmed")),
            ))

        # 直接用操作名调用的（旧对话里的写法）也照样转发
        remote = self.connectors.lookup(name) if self.connectors else None
        if remote:
            return (yield from self._run_connector(
                remote[0], remote[1], arguments,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                turn=turn if turn is not None else {},
                confirmed=bool(call.get("confirmed")),
            ))

        if name == "shell":
            return (yield from self._run_shell(
                arguments,
                prep=call.get("prep"),
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session_id,
                turn=turn if turn is not None else {"pending_images": []},
            ))

        if name == "delegate" and turn is not None and turn.get("delegate_to"):
            return (yield from self._run_delegate(
                arguments,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session_id,
                turn=turn,
            ))

        if name == "generate_video":
            return (yield from self._run_video(
                arguments,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session_id,
                turn=turn if turn is not None else {},
                current_user_images=current_user_images,
                current_user_message_id=current_user_message_id,
            ))

        if name in MUSIC_TOOL_NAMES:
            return (yield from self._run_music(
                arguments,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session_id,
                turn=turn if turn is not None else {},
                tool=name,
            ))

        if name == "web_search":
            search_args = normalize_search_args(arguments)
            query = search_args["query"]
            searches_done = sum(1 for item in tool_trace if item.get("kind") == "search")
            if searches_done >= MAX_SEARCHES_PER_ANSWER:
                print(f"[Chat] 搜索次数已达 {searches_done}，跳过: {query}")
                return SEARCH_BUDGET_EXHAUSTED
            trace = {"kind": "search", "query": query, "status": "running"}
            label = engine_label(search_args["engine"])
            if label:
                trace["engine"] = label
            tool_trace.append(trace)
            yield {
                "_append_marker": True,
                "type": "search_start",
                "message_id": assistant_message_id,
                "query": query,
                "engine": label,
            }
            options = {k: v for k, v in search_args.items() if k != "query"}
            result, sources = self.search.search_with_sources(query, **options) if query else ("", [])
            trace["status"] = "done"
            trace["success"] = bool(result and not result.startswith("搜索失败"))
            if sources:
                trace["sources"] = sources
            yield {
                "type": "search_end",
                "message_id": assistant_message_id,
                "query": query,
                "success": trace["success"],
                "sources": sources,
            }
            return result or "搜索失败，请基于已有知识继续回答。"

        if name == "generate_image":
            request = self.image._normalize_image_request(arguments)
            prompt = self.image.build_request_prompt(arguments) or request.get("subject") or "生成图片"
            asset_id = self.image.build_conversation_asset_id("latest_tool_image", assistant_message_id, len(tool_trace) + 1)
            current_model_label = self.image.model_label()
            trace = {
                "kind": "image_gen",
                "assetId": asset_id,
                "mode": "generate",
                "prompt": prompt,
                "status": "running",
                "request": request,
                "modelLabel": current_model_label,
            }
            tool_trace.append(trace)
            yield {
                "_append_marker": True,
                "type": "image_gen_start",
                "message_id": assistant_message_id,
                "prompt": prompt,
                "mode": "generate",
                "assetId": asset_id,
                "request": request,
                "modelLabel": current_model_label,
            }
            if user_id:
                ok, _scope, quota_msg = self.usage.check(user_id, self.usage.IMAGE_COST)
                if not ok:
                    trace["status"] = "done"
                    trace["success"] = False
                    yield {
                        "type": "image_gen_end",
                        "message_id": assistant_message_id,
                        "prompt": prompt,
                        "mode": "generate",
                        "success": False,
                        "assetId": asset_id,
                        "request": request,
                        "modelLabel": current_model_label,
                        "error": quota_msg,
                    }
                    return json.dumps({
                        "status": "error",
                        "tool": "generate_image",
                        "mode": "generate",
                        "assetId": asset_id,
                        "message": quota_msg,
                        "assistantInstruction": "请用中文向用户说明 Campbell 本周额度已用完（错误信息里有重置时间），或先用文字回答。不要再尝试调用 generate_image。",
                        "error": quota_msg,
                    }, ensure_ascii=False)
            result = self.image.generate(
                arguments,
                user_id=user_id,
                session_id=session_id,
                current_user_image_urls=current_user_images,
                current_user_message_id=current_user_message_id,
            )
            success = bool(result.get("success") and result.get("image"))
            trace["status"] = "done"
            trace["success"] = success
            trace["url"] = result.get("image")
            trace["blurredUrl"] = result.get("blurred_image")
            trace["assetId"] = asset_id
            if success and result.get("prompt"):
                trace["prompt"] = result["prompt"]
            if result.get("output_width"):
                trace["outputWidth"] = result["output_width"]
            if result.get("output_height"):
                trace["outputHeight"] = result["output_height"]
            if result.get("output_aspect_ratio"):
                trace["outputAspectRatio"] = result["output_aspect_ratio"]
            if success and result.get("image"):
                self._save_generated_image(
                    result=result,
                    user_id=user_id,
                    session_id=session_id,
                    assistant_message_id=assistant_message_id,
                )
                if user_id:
                    try:
                        self._record_image_usage(user_id, result.get("usage"))
                    except Exception as exc:
                        print(f"[Usage] record_image_call failed: {type(exc).__name__}: {exc}")
            yield {
                "type": "image_gen_end",
                "message_id": assistant_message_id,
                "prompt": trace["prompt"],
                "mode": "generate",
                "success": success,
                "assetId": asset_id,
                "url": result.get("image"),
                "blurredUrl": result.get("blurred_image"),
                "request": request,
                "outputWidth": result.get("output_width"),
                "outputHeight": result.get("output_height"),
                "outputAspectRatio": result.get("output_aspect_ratio"),
                "modelLabel": current_model_label,
            }
            error_message = result.get("error") or "图片生成失败，请稍后重试。"
            return json.dumps({
                "status": "ok" if success else "error",
                "tool": "generate_image",
                "mode": "generate",
                "assetId": asset_id,
                "prompt": trace["prompt"],
                "url": result.get("image", ""),
                "outputWidth": result.get("output_width"),
                "outputHeight": result.get("output_height"),
                "outputAspectRatio": result.get("output_aspect_ratio"),
                "message": (
                    "Image generated successfully and already shown to the user."
                    if success else error_message
                ),
                "assistantInstruction": (
                    "请用中文简短确认图片已生成完成，并提示用户可以继续提出修改要求；不要重复输出原始 URL。"
                    if success else "请用中文简短说明图片生成失败，并询问用户是否要重试或调整提示词。"
                ),
                "error": "" if success else error_message,
            }, ensure_ascii=False)

        if name == "edit_image":
            request = self.image._normalize_image_edit_request(arguments)
            prompt = self.image.build_edit_prompt(arguments) or request.get("instruction") or "编辑图片"
            asset_id = self.image.build_conversation_asset_id("latest_tool_image", assistant_message_id, len(tool_trace) + 1)
            current_model_label = self.image.model_label()
            trace = {
                "kind": "image_gen",
                "assetId": asset_id,
                "mode": "edit",
                "prompt": prompt,
                "status": "running",
                "editRequest": request,
                "modelLabel": current_model_label,
            }
            tool_trace.append(trace)
            yield {
                "_append_marker": True,
                "type": "image_gen_start",
                "message_id": assistant_message_id,
                "prompt": prompt,
                "mode": "edit",
                "assetId": asset_id,
                "editRequest": request,
                "modelLabel": current_model_label,
            }
            if user_id:
                ok, _scope, quota_msg = self.usage.check(user_id, self.usage.IMAGE_COST)
                if not ok:
                    trace["status"] = "done"
                    trace["success"] = False
                    yield {
                        "type": "image_gen_end",
                        "message_id": assistant_message_id,
                        "prompt": prompt,
                        "mode": "edit",
                        "success": False,
                        "assetId": asset_id,
                        "editRequest": request,
                        "modelLabel": current_model_label,
                        "error": quota_msg,
                    }
                    return json.dumps({
                        "status": "error",
                        "tool": "edit_image",
                        "mode": "edit",
                        "assetId": asset_id,
                        "message": quota_msg,
                        "assistantInstruction": "请用中文向用户说明 Campbell 本周额度已用完（错误信息里有重置时间）。不要再尝试调用 edit_image。",
                        "error": quota_msg,
                    }, ensure_ascii=False)
            result = self.image.edit(
                arguments,
                user_id=user_id,
                session_id=session_id,
                current_user_image_urls=current_user_images,
                current_user_message_id=current_user_message_id,
            )
            success = bool(result.get("success") and result.get("image"))
            trace["status"] = "done"
            trace["success"] = success
            trace["url"] = result.get("image")
            trace["blurredUrl"] = result.get("blurred_image")
            trace["assetId"] = asset_id
            if result.get("source_image_id"):
                trace["sourceImageId"] = result["source_image_id"]
            if result.get("source_image_url"):
                trace["sourceImageUrl"] = result["source_image_url"]
            if result.get("source_label"):
                trace["sourceLabel"] = result["source_label"]
            if success and result.get("prompt"):
                trace["prompt"] = result["prompt"]
            if result.get("resolved_edit_request"):
                trace["resolvedEditRequest"] = result["resolved_edit_request"]
            if result.get("output_width"):
                trace["outputWidth"] = result["output_width"]
            if result.get("output_height"):
                trace["outputHeight"] = result["output_height"]
            if result.get("output_aspect_ratio"):
                trace["outputAspectRatio"] = result["output_aspect_ratio"]
            if success and result.get("image"):
                self._save_generated_image(
                    result=result,
                    user_id=user_id,
                    session_id=session_id,
                    assistant_message_id=assistant_message_id,
                )
                if user_id:
                    try:
                        self._record_image_usage(user_id, result.get("usage"))
                    except Exception as exc:
                        print(f"[Usage] record_image_call failed: {type(exc).__name__}: {exc}")
            yield {
                "type": "image_gen_end",
                "message_id": assistant_message_id,
                "prompt": trace["prompt"],
                "mode": "edit",
                "success": success,
                "assetId": asset_id,
                "url": result.get("image"),
                "blurredUrl": result.get("blurred_image"),
                "editRequest": request,
                "resolvedEditRequest": result.get("resolved_edit_request"),
                "sourceImageId": result.get("source_image_id"),
                "sourceImageUrl": result.get("source_image_url"),
                "sourceLabel": result.get("source_label"),
                "outputWidth": result.get("output_width"),
                "outputHeight": result.get("output_height"),
                "outputAspectRatio": result.get("output_aspect_ratio"),
                "modelLabel": current_model_label,
            }
            error_message = result.get("error") or "图片编辑失败，请稍后重试。"
            return json.dumps({
                "status": "ok" if success else "error",
                "tool": "edit_image",
                "mode": "edit",
                "assetId": asset_id,
                "prompt": trace["prompt"],
                "url": result.get("image", ""),
                "sourceImageId": result.get("source_image_id"),
                "sourceLabel": result.get("source_label"),
                "resolvedEditRequest": result.get("resolved_edit_request"),
                "outputWidth": result.get("output_width"),
                "outputHeight": result.get("output_height"),
                "outputAspectRatio": result.get("output_aspect_ratio"),
                "message": (
                    "Image edited successfully and already shown to the user."
                    if success else error_message
                ),
                "assistantInstruction": (
                    "请用中文简短确认图片已编辑完成，并提示用户可以继续提出局部修改；不要重复输出原始 URL。"
                    if success else "请用中文简短说明图片编辑失败，并询问用户是否要重试或调整修改要求。"
                ),
                "error": "" if success else error_message,
            }, ensure_ascii=False)

        return "不支持的工具调用。"

    # ------------------------------------------------------------------
    # 外接服务（LockCloud 等，services/connectors.py）
    # ------------------------------------------------------------------

    def _connector_catalog(self, auth: Any) -> list[tuple[Connector, list[RemoteTool]]]:
        if not self.connectors or not auth:
            return []
        try:
            catalog = self.connectors.catalog(auth.token_for)
        except Exception as exc:
            print(f"[Connector] 取工具列表异常: {type(exc).__name__}: {exc}")
            return []
        offered = {c.name: len(tools) for c, tools in catalog}
        for c in self.connectors.connectors:
            if c.name not in offered:
                print(f"[Connector] 这一轮没有 {c.name} 的工具（{c.last_error or '还没拉到'}）")
        return catalog

    @staticmethod
    def _connector_prompt(catalog: list[tuple[Connector, list[RemoteTool]]]) -> str:
        """系统提示词里关于外接服务的部分：一句介绍 + 对方给的使用说明（initialize 的 instructions）"""
        parts = []
        for connector, tools in catalog:
            block = "\n".join(x for x in (connector.prompt, connector.instructions) if x)
            if any(t.destructive for t in tools):
                block = f"{block}\n{GATE_NOTE}" if block else GATE_NOTE
            if block:
                parts.append(block)
        return "\n\n".join(parts)

    def _run_gateway(
        self,
        connector: Connector,
        arguments: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        turn: dict[str, Any],
        confirmed: bool = False,
    ):
        """服务的入口工具：arguments 里的 tool 是要用的操作。没传参数时只返回这个操作的参数说明，不执行、不出卡片"""
        op = str(arguments.get("tool") or "").strip()
        tool = connector.find(op)
        auth = turn.get("auth")
        if tool is None and op and auth:
            connector.tools(lambda: auth.token_for(connector.audience))
            tool = connector.find(op)
        if tool is None:
            names = "、".join(t.name for t in connector._tools) or "（暂时拉不到操作列表）"
            return f"{connector.name} 没有「{op}」这个操作。可用的有：{names}"
        params = arguments.get("arguments")
        if isinstance(params, str):
            try:
                params = json.loads(params) if params.strip() else None
            except ValueError:
                return f"arguments 不是合法的 JSON。\n\n{connector.manual(tool)}"
        if params is None:
            return connector.manual(tool)
        if not isinstance(params, dict):
            return f"arguments 要是一个对象。\n\n{connector.manual(tool)}"
        return (yield from self._run_connector(
            connector, tool, params,
            tool_trace=tool_trace, assistant_message_id=assistant_message_id, turn=turn, confirmed=confirmed,
        ))

    def _run_connector(
        self,
        connector: Connector,
        tool: RemoteTool,
        arguments: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        turn: dict[str, Any],
        confirmed: bool = False,
    ):
        """转发一次 tools/call，结果原样交给模型。执行类（destructiveHint）的工具，模型调用时不执行，
        只出确认卡片；用户点了确认才走到这里的 confirmed=True"""
        # 参数名不对就不发请求、不出卡片，把完整参数说明退给模型改
        problem = tool.check_arguments(arguments)
        if problem:
            print(f"[Connector] {connector.name}.{tool.name} {problem}")
            return f"{problem}\n\n{connector.manual(tool)}"
        trace: dict[str, Any] = {
            "kind": "connector",
            "id": f"cn-{uuid.uuid4().hex[:10]}",
            "service": connector.name,
            "icon": connector.icon,
            "tool": tool.name,
            "title": tool.title,
            "arguments": arguments,
            "status": "running",
        }
        tool_trace.append(trace)
        yield {
            "_append_marker": True,
            "type": "connector_start",
            "message_id": assistant_message_id,
            "id": trace["id"],
            "service": connector.name,
            "icon": connector.icon,
            "tool": tool.name,
            "title": tool.title,
            "arguments": arguments,
        }

        if tool.destructive and not confirmed:
            trace.update(status="done", success=True, confirm={"tool": tool.name})
            draft = self._known_draft(connector, arguments, tool_trace, turn)
            if draft:
                trace["draft"] = draft
            yield self._connector_end(trace, assistant_message_id)
            return CONFIRM_REQUIRED.format(title=tool.title)

        auth = turn.get("auth")
        outcome = connector.call(auth.token_for(connector.audience) if auth else "", tool.name, arguments)
        trace["status"] = "done"
        trace["success"] = not outcome.is_error
        trace["summary"] = shorten(outcome.text, SUMMARY_CHARS)
        if outcome.is_error:
            trace["error"] = shorten(outcome.text, 300)
            if outcome.failure:
                trace["failure"] = outcome.failure
        if is_draft(outcome.data):
            trace["draft"] = outcome.data
        previews = collect_previews(outcome.data)
        if previews:
            trace["previews"] = previews
        yield self._connector_end(trace, assistant_message_id)

        text = outcome.text
        draft = trace.get("draft")
        if draft and draft.get("status") == "pending" and connector.drafts.get("apply"):
            text += DRAFT_CARD_NOTE.format(apply=connector.drafts["apply"])
        return text

    @staticmethod
    def _connector_end(trace: dict[str, Any], assistant_message_id: str) -> dict[str, Any]:
        event = {"type": "connector_end", "message_id": assistant_message_id, "id": trace["id"],
                 "success": bool(trace.get("success"))}
        for key in ("error", "failure", "draft", "previews", "confirm"):
            if trace.get(key):
                event[key] = trace[key]
        return event

    def _known_draft(
        self, connector: Connector, arguments: dict[str, Any], tool_trace: list[dict[str, Any]], turn: dict[str, Any],
    ) -> dict[str, Any] | None:
        """要执行 / 撤销的那份草案之前出现过的话，把它的内容带进确认卡片（先看这条回答，再往前翻会话）"""
        draft_id = arguments.get(connector.drafts.get("argument") or "id")
        if not draft_id:
            return None

        def match(traces: list[Any]) -> dict[str, Any] | None:
            for item in reversed(traces):
                draft = item.get("draft") if isinstance(item, dict) else None
                if isinstance(draft, dict) and draft.get("id") == draft_id:
                    return draft
            return None

        found = match(tool_trace)
        session = turn.get("session")
        if found or not session:
            return found
        for message in (ChatMessage.query.filter_by(session_id=session.id, role="assistant")
                        .order_by(ChatMessage.created_at.desc()).limit(30)):
            try:
                found = match(json.loads(message.tool_trace or "[]"))
            except ValueError:
                continue
            if found:
                return found
        return None

    def _run_card_action(
        self,
        action: dict[str, Any],
        *,
        session: ChatSession,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        llm_messages: list[dict[str, Any]],
        content_parts: list[str],
        turn: dict[str, Any],
    ):
        """用户在外接工具的卡片上点了确认 / 放弃：不经过模型，直接执行；执行结果作为这条回答的第一张卡片，
        同时以工具调用的形式交给模型，由它接着总结"""
        message_id = str(action.get("message_id") or "")
        choice = "confirm" if action.get("choice") == "confirm" else "cancel"
        target = ChatMessage.query.get(message_id) if message_id else None
        try:
            traces = json.loads(target.tool_trace or "[]") if target and target.session_id == session.id else []
        except ValueError:
            traces = []
        index = action.get("trace_index")
        trace = traces[index] if isinstance(index, int) and 0 <= index < len(traces) else None
        connector = self.connectors.by_name(str(trace.get("service"))) if trace and self.connectors else None
        if not trace or trace.get("kind") != "connector" or not connector:
            llm_messages.append({"role": "system", "content": "用户点的卡片已经找不到了，什么都没有执行。"})
            return
        try:
            planned = card_action(trace, choice, connector.drafts)
        except ValueError as exc:
            llm_messages.append({"role": "system", "content": f"{exc}，这次什么都没有执行。"})
            return

        # 先记下决定：卡片上的按钮随之消失，刷新也不会再出来
        trace["decision"] = "confirmed" if choice == "confirm" else "cancelled"
        target.tool_trace = json.dumps(traces, ensure_ascii=False)
        db.session.commit()
        yield {"type": "card_decided", "message_id": message_id, "trace_index": index, "decision": trace["decision"]}
        if planned is None:
            return

        name, arguments = planned
        auth = turn.get("auth")
        if not connector.find(name) and auth:
            connector.tools(lambda: auth.token_for(connector.audience))
        # 按入口工具的写法记进对话：模型的工具列表里只有入口工具
        call = {"id": f"call_card_{uuid.uuid4().hex[:12]}", "name": connector.tool_name,
                "arguments": {"tool": name, "arguments": arguments}, "confirmed": True}
        llm_messages.append({"role": "assistant", "content": None, "tool_calls": self._build_tool_calls_for_history([call])})
        if not connector.find(name):
            result = f"{connector.name} 暂时不可用，没有执行。"
        else:
            result = yield from self._stream_tool_call_result(
                call=call,
                tool_trace=tool_trace,
                assistant_message_id=assistant_message_id,
                user_id=user_id,
                session_id=session.id,
                current_user_images=[],
                current_user_message_id=None,
                content_parts=content_parts,
                turn=turn,
            )
        llm_messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})

    # ------------------------------------------------------------------
    # 音乐（Suno）：作曲、编辑、分轨、音效共用一套流程
    # ------------------------------------------------------------------

    def _run_music(
        self,
        arguments: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        turn: dict[str, Any],
        tool: str = "generate_music",
    ):
        """
        提交给 Suno → 轮询各版本的进度推给前端 → 完成后转存 OSS、放进会话沙箱的 inputs/music/ → 按动作计费。
        编辑、分轨要先把源音频变成 Suno 的 clip：生成的歌直接用存下的 clipId，用户上传的先（免费）上传一次。
        失败、停止都不扣费。
        """
        args = arguments if isinstance(arguments, dict) else {}
        if tool == "edit_music":
            request = normalize_edit_args(args)
            action = request["action"]
        elif tool == "separate_music":
            request = normalize_separate_args(args)
            action = "stems_all" if request["full"] else "stems"
        elif tool == "generate_sound":
            request = normalize_sound_args(args)
            action = "sound"
        else:
            request = normalize_music_args(args)
            action = "generate"
        billing = action if action in ("sound", "stems", "stems_all") else "generate"
        tool_label = MUSIC_TOOL_LABELS.get(tool, tool)

        # 先在本地（数据库、这一轮的附件）找到要用的文件：不联网，找不到就直接报错
        error = ""
        source = second = reference = None
        candidates = self._music_candidates(session_id, turn, tool_trace) if (
            request.get("source") or request.get("reference")) else []
        if request.get("source"):
            source = _match_session_file(candidates, request["source"])
            if source is None:
                error = f"找不到文件 {request['source']}"
        if not error and request.get("second_source"):
            second = _match_session_file(candidates, request["second_source"])
            if second is None:
                error = f"找不到文件 {request['second_source']}"
        if not error and request.get("reference"):
            reference = _match_session_file(candidates, request["reference"])
            if reference is None:
                error = f"找不到文件 {request['reference']}"
            elif media_kind(reference) not in ("image", "video"):
                error = "参考文件要是图片或视频"
        for item in (source, second):
            if not error and item is not None and media_kind(item) != "audio":
                error = f"{item.get('name')} 不是音频，可以先用 shell 里的 ffmpeg 提取音轨到 outputs/ 再用"

        source_meta = _music_meta(source) if source is not None else {}
        if action in EDIT_ACTIONS:
            if not request["title"]:
                request["title"] = f"{source_meta.get('title') or '未命名'}（{EDIT_ACTIONS[action]}）"
            if not request["style"] and action != "hum_to_song":
                request["style"] = source_meta.get("style") or ""
            if not request["instrumental_given"] and action not in ("add_vocals", "add_backing", "hum_to_song"):
                request["instrumental"] = bool(source_meta.get("instrumental"))
        elif action in ("stems", "stems_all"):
            request["title"] = source_meta.get("title") or "未命名"

        step_id = uuid.uuid4().hex[:8]
        label = self.music.model_label() if self.music else "Campbell Music"
        trace: dict[str, Any] = {
            "kind": "music", "id": step_id, "action": action, "title": request["title"] or "未命名",
            "style": request["style"], "instrumental": request["instrumental"], "status": "running", "tracks": [],
            "modelLabel": label,
        }
        if source is not None:
            trace["source"] = input_relpath(source)
        tool_trace.append(trace)
        yield {"_append_marker": True, "type": "music_start", "message_id": assistant_message_id, "id": step_id,
               "action": action, "title": trace["title"], "style": request["style"],
               "instrumental": request["instrumental"], "modelLabel": label,
               **({"source": trace["source"]} if source is not None else {})}

        def finish(success: bool, error: str = "", files: list[dict[str, Any]] | None = None) -> dict[str, Any]:
            trace.pop("phase", None)
            trace.update({"status": "done", "success": success})
            if error:
                trace["error"] = error
            if files:
                trace["files"] = files
            return {"type": "music_end", "message_id": assistant_message_id, "id": step_id, "success": success,
                    "tracks": trace["tracks"], **({"error": error} if error else {}), **({"files": files} if files else {})}

        def phase(text: str) -> dict[str, Any]:
            trace["phase"] = text
            return {"type": "music_progress", "message_id": assistant_message_id, "id": step_id,
                    "tracks": trace["tracks"], "phase": text}

        if self.music is None or not self.music.available:
            yield finish(False, "音乐功能暂不可用")
            return f"音乐功能暂不可用，请告诉用户稍后再试，不要再调用 {tool}。"
        if sum(1 for item in tool_trace if item.get("kind") == "music") > MAX_MUSIC_JOBS_PER_ANSWER:
            yield finish(False, "这次回答的音乐任务已到上限")
            return (f"这次回答已经做了 {MAX_MUSIC_JOBS_PER_ANSWER} 个音乐任务，不要再调用音乐工具；"
                    "请让用户先听已有的结果，需要继续再说。")
        # 起止时间在上传之前补：上传的音频不知道时长时直接让模型先量，免得白等半分钟上传
        invalid = _music_args_problem(tool, action, request) or error or (
            _fill_edit_times(request, source_meta) if action in EDIT_ACTIONS else "")
        if invalid:
            yield finish(False, invalid)
            return f"{tool} 没有执行：{invalid}。请修正参数后重试，或如实告诉用户。"

        units = self.music.units_for(billing)
        cost = self.usage.credits_of(units)
        if user_id and units > 0:
            ok, _scope, quota_msg = self.usage.check(user_id, cost)
            if not ok:
                yield finish(False, quota_msg or "额度不足")
                return f"{tool_label}需要 {cost:g} credits，额度不够：{quota_msg}。请如实告诉用户，不要再调用音乐工具。"

        try:
            # 1. 源音频 → Suno clip
            src = sec = None
            if source is not None:
                src = yield from self._music_clip(source, turn, phase)
                if isinstance(src, str):
                    yield finish(False, src)
                    return f"{tool_label}失败：{src}。请如实告诉用户。"
            if second is not None:
                sec = yield from self._music_clip(second, turn, phase)
                if isinstance(sec, str):
                    yield finish(False, sec)
                    return f"{tool_label}失败：{sec}。请如实告诉用户。"

            # 2. 组装提交参数
            if action in EDIT_ACTIONS:
                persona_id = ""
                if action == "same_voice":
                    yield phase("正在提取歌手音色")
                    state = yield from self._music_wait(self.music.persona(
                        src["clipId"], request["style"] or src.get("style") or "", request["start"], request["end"],
                    ), trace, step_id, assistant_message_id, turn, report=False)
                    persona_id = str((state.get("result") or {}).get("persona_id") or "")
                    if state["state"] == "stopped":
                        yield finish(False, "已停止")
                        return "音乐任务被中止（回答已停止）。"
                    if not persona_id:
                        error = state.get("error") or "没能提取歌手音色"
                        yield finish(False, error)
                        return f"沿用歌手失败：{error}。请如实告诉用户，可以换一段人声更清楚的时间段（start / end）再试。"
                body = build_edit_body(request, src, self.music.model_for(ACTION_TASKS[action]),
                                       second=sec, persona_id=persona_id)
            elif action in ("stems", "stems_all"):
                body = None
            elif action == "sound":
                body = None
            elif reference is not None:
                kind = media_kind(reference)
                body = build_reference_body(request, self.music.model_for(f"{kind}_to_song"), kind, self._external_url(str(reference["url"])))
            else:
                body = build_submit_body(request, self.music.model_for())

            # 3. 提交并等结果
            trace.pop("phase", None)
            if action in ("stems", "stems_all"):
                task_id = self.music.stems(src["clipId"], full=action == "stems_all")
            elif action == "sound":
                task_id = self.music.sound(request["description"], request["loop"])
            else:
                task_id = self.music.submit_body(body)
            state = yield from self._music_wait(task_id, trace, step_id, assistant_message_id, turn)
        except MusicError as exc:
            yield finish(False, str(exc))
            return f"{tool_label}失败：{exc}。请告诉用户稍后再试。"

        if state["state"] == "stopped":
            yield finish(False, "已停止")
            return "音乐任务被中止（回答已停止）。"
        if state["state"] != "success":
            error = state.get("error") or "生成失败"
            yield finish(False, error)
            return f"{tool_label}失败：{error}。请如实告诉用户，可以建议调整描述再试。"

        tracks = state["tracks"]
        notes: list[str] = []
        # 续写只给接上的那一段：各自拼回原曲（免费）
        if action == "extend":
            yield phase("正在拼成完整一首")
            tracks, joined = yield from self._music_concat(tracks, trace, step_id, assistant_message_id, turn)
            if tracks is None:
                yield finish(False, "已停止")
                return "音乐任务被中止（回答已停止）。"
            if not joined:
                notes.append("没能拼成完整一首，交付的是接上的那一段")

        # 4. 转存
        taken = {rel for rel, _ in candidates} | {
            str(f.get("path")) for t in tool_trace if t.get("kind") == "music" for f in t.get("files") or [] if f.get("path")}
        if action in ("stems", "stems_all", "sound"):
            yield phase("正在保存")
            files = self._music_save_plain(action, state, tracks, request, src, task_id, user_id, session_id, taken, notes)
        else:
            extra = {"edit": action} if action in EDIT_ACTIONS else None
            files = self.music.save(tracks, request, user_id, session_id, task_id=task_id, taken=taken, extra=extra)
        saved = [f for f in files if f.get("url")]
        if not saved:
            yield finish(False, "保存失败", files)
            return "音乐做好了但保存失败，请告诉用户稍后再试。"

        if user_id and units > 0:
            try:
                spent = self.usage.record_fixed_call(user_id, units)
                print(f"[Usage] music {action} 扣 {spent:g} credits")
            except Exception as exc:
                print(f"[Usage] record music failed: {type(exc).__name__}: {exc}")

        # 放进会话沙箱：这一轮已经开着就立刻同步，之后再开沙箱时由 _session_attachments 带上
        inputs = [{key: f[key] for key in ("name", "path", "url", "size", "mime", "music", "clipId", "duration") if key in f}
                  for f in saved]
        turn.setdefault("generated_inputs", []).extend(inputs)
        sandbox = turn.get("sandbox")
        if sandbox is not None and self.sandbox is not None:
            try:
                self.sandbox.sync_inputs(sandbox, inputs)
            except Exception as exc:
                print(f"[Music] 放进沙箱失败: {type(exc).__name__}: {exc}")

        yield finish(True, files=files)
        lines = []
        for f in saved:
            seconds = (f.get("music") or {}).get("duration") or f.get("duration")
            length = f"，{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else ""
            lines.append(f"- {f['name']}{length}，沙箱路径 {INPUTS_DIR}/{f['path']}")
        head = {
            "generate": f"已生成 {len(saved)} 个版本",
            "stems": "已分离出人声和伴奏",
            "stems_all": f"已分离出 {len(saved)} 个文件（各分轨和一份合并的 MIDI）",
            "sound": f"已生成 {len(saved)} 段音效",
        }.get(action, f"已{EDIT_ACTIONS.get(action, '编辑')}，出了 {len(saved)} 个版本")
        tail = (
            "用一两句话介绍结果，不要贴链接；用户要剪辑、调速、混音、配视频时用 shell 处理上面的文件，"
            "要继续改这首歌时用 edit_music，source 填上面的路径。"
        )
        return f"{head}，以音频卡片展示给用户：\n" + "\n".join(lines) + ("\n" + "；".join(notes) if notes else "") + "\n" + tail

    def _music_wait(
        self, task_id: str, trace: dict[str, Any], step_id: str, assistant_message_id: str, turn: dict[str, Any],
        *, report: bool = True,
    ):
        """轮询一个 Suno 任务直到结束。report 时把各版本的进度推给前端。
        返回 parse_fetch 的结果；用户点了停止时 state 是 stopped。"""
        deadline = time.monotonic() + MUSIC_TIMEOUT_SECONDS
        last_sent: list[tuple[int, bool]] = []
        state: dict[str, Any] = {"state": "running", "tracks": [], "error": "", "result": {}}
        failures = 0
        while True:
            try:
                state = self.music.fetch(task_id)
                failures = 0
            except MusicError as exc:
                failures += 1
                print(f"[Music] 查询失败（第 {failures} 次）: {exc}")
                if failures >= 5:
                    return {"state": "failed", "error": str(exc), "tracks": [], "result": {}}
            if report and state["tracks"]:
                trace["tracks"] = [{"progress": t["progress"], "done": t["done"], **({"duration": t["duration"]} if t.get("duration") else {})}
                                   for t in state["tracks"]]
                snapshot = [(t["progress"], t["done"]) for t in trace["tracks"]]
                if snapshot != last_sent:
                    last_sent = snapshot
                    yield {"type": "music_progress", "message_id": assistant_message_id, "id": step_id, "tracks": trace["tracks"]}
            if state["state"] != "running":
                return state
            if time.monotonic() > deadline:
                return {"state": "failed", "error": "等待超时", "tracks": state["tracks"], "result": {}}
            # 分段睡，用户点停止时最多晚半秒响应
            wake = time.monotonic() + MUSIC_POLL_SECONDS
            while time.monotonic() < wake:
                if self._stopped(turn):
                    return {"state": "stopped", "error": "已停止", "tracks": [], "result": {}}
                time.sleep(0.5)

    def _music_clip(self, item: dict[str, Any], turn: dict[str, Any], phase):
        """会话里的一个音频文件 → {clipId, uploaded, duration, lyrics, title, style, instrumental}；失败返回错误文字。
        生成的歌直接用 clipId；用户上传的、沙箱里做出来的先上传给 Suno（免费，约半分钟），同一个地址只传一次。"""
        meta = _music_meta(item)
        if meta.get("clipId"):
            return {**meta, "uploaded": False}
        url = str(item.get("url") or "")
        clip = self.music.uploaded.get(url)
        if not clip:
            yield phase("正在读取音频")
            try:
                task_id = self.music.upload(url, posixpath.splitext(str(item.get("name") or "audio"))[0])
            except MusicError as exc:
                return f"音频上传失败：{exc}"
            state = yield from self._music_wait(task_id, {}, "", "", turn, report=False)
            if state["state"] == "stopped":
                return "已停止"
            clip = next((t["clipId"] for t in state["tracks"] if t.get("clipId")), "") if state["state"] == "success" else ""
            if not clip:
                return f"音频上传失败：{state.get('error') or '没有拿到结果'}"
            self.music.uploaded[url] = clip
        return {**meta, "clipId": clip, "uploaded": True}

    def _music_concat(self, tracks, trace, step_id, assistant_message_id, turn):
        """续写的各版本拼回原曲：一起提交、一起等（上游排队时一次拼接要几分钟，挨个等会翻倍）。
        返回 (tracks, 是否全部拼成)；用户停止时 tracks 为 None。"""
        pending: dict[int, str] = {}
        results: dict[int, dict[str, Any]] = {}
        for index, track in enumerate(tracks):
            try:
                pending[index] = self.music.concat(track["clipId"])
            except MusicError as exc:
                print(f"[Music] 拼接提交失败 {track['clipId']}: {exc}")
        deadline = time.monotonic() + MUSIC_TIMEOUT_SECONDS
        failures: dict[int, int] = {}
        while pending:
            for index, task_id in list(pending.items()):
                try:
                    state = self.music.fetch(task_id)
                except MusicError as exc:
                    failures[index] = failures.get(index, 0) + 1
                    print(f"[Music] 拼接查询失败（第 {failures[index]} 次）: {exc}")
                    if failures[index] >= 5:
                        pending.pop(index)
                    continue
                if state["state"] != "running":
                    pending.pop(index)
                    if state["state"] == "success" and state["tracks"]:
                        results[index] = state["tracks"][0]
                    else:
                        print(f"[Music] 拼接失败 {tracks[index]['clipId']}: {state.get('error')}")
            if not pending or time.monotonic() > deadline:
                break
            wake = time.monotonic() + MUSIC_POLL_SECONDS
            while time.monotonic() < wake:
                if self._stopped(turn):
                    return None, False
                time.sleep(0.5)
            yield from ()
        joined = []
        for index, track in enumerate(tracks):
            whole = results.get(index)
            joined.append({**whole, "coverUrl": whole.get("coverUrl") or track.get("coverUrl")} if whole else track)
        return joined, len(results) == len(tracks)

    def _music_save_plain(self, action, state, tracks, request, src, task_id, user_id, session_id, taken, notes):
        """分轨、音效：普通音频文件；全轨分离再附一份合并各分轨的 MIDI。"""
        if action == "sound":
            items = [{"label": str(i), "url": t["audioUrl"], "clipId": t["clipId"], "duration": t.get("duration")}
                     for i, t in enumerate(tracks, 1)]
            return self.music.save_plain(items, request["title"] or "音效", user_id, session_id, f"sound-{task_id}", taken=taken)
        base = (src or {}).get("title") or request["title"] or "分轨"
        if action == "stems":
            items = [{"label": stem_label(t.get("title") or ""), "url": t["audioUrl"], "clipId": t["clipId"],
                      "duration": t.get("duration")} for t in tracks]
            return self.music.save_plain(items, base, user_id, session_id, f"stems-{task_id}", taken=taken)
        stems = full_stems(state.get("result") or {})
        if not stems:
            notes.append("分离结果里没有分轨")
            return []
        files = self.music.save_plain(stems, base, user_id, session_id, f"stems-{task_id}", taken=taken)
        stems_clip = next((t["clipId"] for t in tracks if t.get("clipId")), "")
        instruments = []

        def one(stem):
            try:
                data = self.music.midi(stems_clip, stem["id"])
            except MusicError as exc:
                print(f"[Music] MIDI {stem['label']} 失败: {exc}")
                return []
            found = []
            for inst in data.get("instruments") or []:
                if isinstance(inst, dict) and inst.get("notes"):
                    found.append({**inst, "name": f"{stem['label']} {inst.get('name') or ''}".strip()})
            return found

        with ThreadPoolExecutor(max_workers=4) as pool:
            for found in pool.map(one, [s for s in stems if s.get("id")]):
                instruments += found
        if instruments:
            midi = self.music.save_bytes(notes_to_midi(instruments), f"{base}-MIDI", ".mid", "audio/midi",
                                         user_id, session_id, f"stems-{task_id}", taken=taken)
            files.append(midi)
        else:
            notes.append("没有提取到 MIDI")
        return files

    def _music_candidates(self, session_id: str | None, turn: dict[str, Any], tool_trace: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
        """会话里能拿来做音乐的文件：(沙箱里的路径, 文件)。inputs/ 下的写相对路径，outputs/ 下的带 outputs/ 前缀。"""
        if session_id:
            attachments = self._session_attachments(session_id, turn.get("files"), turn.get("images"), turn.get("generated_inputs"))
        else:
            attachments = list(turn.get("files") or []) + _image_attachments(turn.get("images")) + list(turn.get("generated_inputs") or [])
        found = [(input_relpath(item), item) for item in attachments if isinstance(item, dict) and item.get("url")]
        traces: list[dict[str, Any]] = []
        if session_id:
            for m in (ChatMessage.query
                      .filter(ChatMessage.session_id == session_id, ChatMessage.role == "assistant")
                      .filter(ChatMessage.tool_trace.like('%"shell"%')).all()):
                traces += [t for t in m.to_dict().get("tool_trace") or [] if isinstance(t, dict)]
        traces += tool_trace
        for t in traces:
            if t.get("kind") == "shell":
                found += [(f"outputs/{f['path']}", f) for f in t.get("files") or []
                          if isinstance(f, dict) and f.get("url") and f.get("path")]
        return found

    # ------------------------------------------------------------------
    # 视频（Grok Imagine）
    # ------------------------------------------------------------------

    def _video_image(
        self, ref: str, session_id: str | None, turn: dict[str, Any], tool_trace: list[dict[str, Any]],
        current_user_images: list[str], current_user_message_id: str | None,
    ) -> tuple[str, str]:
        """图生视频的那张图 → (地址, 错误)。认会话资源清单的 assetId，也认沙箱里的图片路径"""
        try:
            assets = self.image._collect_edit_source_candidates(
                session_id, current_user_images or [], current_user_message_id=current_user_message_id,
            )
        except Exception as exc:
            print(f"[Video] 读资源清单失败: {type(exc).__name__}: {exc}")
            assets = []
        for asset in assets:
            if asset.get("assetId") == ref and asset.get("url"):
                return strip_image_processing(str(asset["url"])), ""
        item = _match_session_file(self._music_candidates(session_id, turn, tool_trace), ref)
        if item is None:
            return "", f"找不到图片 {ref}"
        if media_kind(item) != "image":
            return "", f"{item.get('name')} 不是图片"
        return strip_image_processing(str(item.get("url") or "")), ""

    def _run_video(
        self,
        arguments: dict[str, Any],
        *,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        turn: dict[str, Any],
        current_user_images: list[str],
        current_user_message_id: str | None,
    ):
        """
        提交前按分辨率、时长估算额度，不够就不提交，把差多少和更省的做法告诉模型；
        提交后轮询进度推给前端，完成后转存 OSS、放进沙箱 inputs/videos/，按估算扣费。失败、停止不扣。
        """
        request = normalize_video_args(arguments)
        step_id = uuid.uuid4().hex[:8]
        label = self.video.model_label() if self.video else "Campbell Video"
        trace: dict[str, Any] = {
            "kind": "video", "id": step_id, "title": request["title"], "prompt": request["prompt"],
            "resolution": request["resolution"], "aspectRatio": request["aspect_ratio"], "duration": request["duration"],
            "status": "running", "progress": 0, "modelLabel": label,
        }
        tool_trace.append(trace)
        yield {"_append_marker": True, "type": "video_start", "message_id": assistant_message_id, "id": step_id,
               "title": request["title"], "prompt": request["prompt"], "resolution": request["resolution"],
               "aspectRatio": request["aspect_ratio"], "duration": request["duration"], "modelLabel": label}

        def finish(success: bool, error: str = "", files: list[dict[str, Any]] | None = None) -> dict[str, Any]:
            trace.update({"status": "done", "success": success})
            if error:
                trace["error"] = error
            if files:
                trace["files"] = files
            return {"type": "video_end", "message_id": assistant_message_id, "id": step_id, "success": success,
                    "progress": trace["progress"], **({"error": error} if error else {}), **({"files": files} if files else {})}

        if self.video is None or not self.video.available:
            yield finish(False, "视频生成暂不可用")
            return "视频生成暂不可用，请告诉用户稍后再试，不要再调用 generate_video。"
        if sum(1 for item in tool_trace if item.get("kind") == "video") > MAX_VIDEOS_PER_ANSWER:
            yield finish(False, "这次回答的视频已到上限")
            return f"这次回答已经生成了 {MAX_VIDEOS_PER_ANSWER} 个视频，不要再调用 generate_video；请让用户先看已有的结果。"
        if not request["prompt"]:
            yield finish(False, "缺少画面描述")
            return "generate_video 需要 prompt（画面描述），请补全后重试。"

        image_url = ""
        if request["image"]:
            image_url, problem = self._video_image(request["image"], session_id, turn, tool_trace,
                                                   current_user_images, current_user_message_id)
            if problem:
                yield finish(False, problem)
                return f"generate_video 没有执行：{problem}。请换成会话资源清单里的 assetId 或沙箱里的图片路径。"
            trace["image"] = request["image"]

        # 先估算：额度不够就不提交
        units = self.video.units_for(request, bool(image_url))
        cost = self.usage.credits_of(units)
        trace["credits"] = cost
        if user_id and units > 0:
            ok, _scope, quota_msg = self.usage.check(user_id, cost)
            if not ok:
                remaining = self._weekly_remaining(user_id)
                options = []
                for resolution in ("720p", "480p"):
                    for seconds in (request["duration"], 6, 3):
                        alt = {**request, "resolution": resolution, "duration": min(seconds, request["duration"])}
                        alt_cost = self.usage.credits_of(self.video.units_for(alt, bool(image_url)))
                        text = f"{resolution} {alt['duration']} 秒约 {alt_cost:g} credits"
                        if alt_cost <= remaining and alt_cost < cost and text not in options:
                            options.append(text)
                hint = f"放得下的做法：{'；'.join(options[:3])}。" if options else "本周剩余额度连最短的视频都不够。"
                error = f"额度不够：这个视频约需 {cost:g} credits，本周还剩 {remaining:g}"
                yield finish(False, error)
                return (
                    f"generate_video 没有提交：按 {request['resolution']}、{request['duration']} 秒"
                    f"{'、图生视频' if image_url else ''}估算约需 {cost:g} credits，本周 Campbell 额度只剩 {remaining:g}"
                    f"（{quota_msg}）。{hint}请把这些如实告诉用户，由用户决定，不要自己换参数重试。"
                )

        try:
            task_id = self.video.submit(request, image_url)
        except VideoError as exc:
            yield finish(False, str(exc))
            return f"视频提交失败：{exc}。请如实告诉用户。"

        deadline = time.monotonic() + VIDEO_TIMEOUT_SECONDS
        state: dict[str, Any] = {"state": "running", "progress": 0, "url": "", "error": ""}
        failures = 0
        while True:
            try:
                state = self.video.fetch(task_id)
                failures = 0
            except VideoError as exc:
                failures += 1
                print(f"[Video] 查询失败（第 {failures} 次）: {exc}")
                if failures >= 5:
                    state = {"state": "failed", "progress": trace["progress"], "url": "", "error": str(exc)}
            if state["progress"] != trace["progress"]:
                trace["progress"] = state["progress"]
                yield {"type": "video_progress", "message_id": assistant_message_id, "id": step_id, "progress": state["progress"]}
            if state["state"] != "running":
                break
            if time.monotonic() > deadline:
                state = {"state": "failed", "progress": trace["progress"], "url": "", "error": "等待超时"}
                break
            wake = time.monotonic() + VIDEO_POLL_SECONDS
            while time.monotonic() < wake:
                if self._stopped(turn):
                    yield finish(False, "已停止")
                    return "视频生成被中止（回答已停止）。"
                time.sleep(0.5)

        if state["state"] != "success":
            error = state.get("error") or "生成失败"
            yield finish(False, error)
            return f"视频生成失败：{error}。请如实告诉用户，可以建议调整画面描述再试。"

        taken = {rel for rel, _ in self._music_candidates(session_id, turn, tool_trace)}
        try:
            saved = self.video.save(state["url"], request, user_id, session_id, taken=taken)
        except Exception as exc:
            print(f"[Video] 转存失败: {type(exc).__name__}: {exc}")
            yield finish(False, "保存失败")
            return "视频生成好了但保存失败，请告诉用户稍后再试。"

        if user_id and units > 0:
            try:
                spent = self.usage.record_fixed_call(user_id, units)
                print(f"[Usage] video 扣 {spent:g} credits")
            except Exception as exc:
                print(f"[Usage] record video failed: {type(exc).__name__}: {exc}")

        inputs = [{key: saved[key] for key in ("name", "path", "url", "size", "mime") if key in saved}]
        turn.setdefault("generated_inputs", []).extend(inputs)
        sandbox = turn.get("sandbox")
        if sandbox is not None and self.sandbox is not None:
            try:
                self.sandbox.sync_inputs(sandbox, inputs)
            except Exception as exc:
                print(f"[Video] 放进沙箱失败: {type(exc).__name__}: {exc}")

        yield finish(True, files=[saved])
        return (
            f"视频已生成（{request['resolution']}、{request['duration']} 秒、{request['aspect_ratio']}，有声音），"
            f"以视频卡片展示给用户，沙箱路径 {INPUTS_DIR}/{saved['path']}。用一两句话介绍，不要贴链接；"
            "用户要剪辑、拼接、加字幕、配乐时用 shell 里的 ffmpeg 处理这个文件。"
        )

    def _weekly_remaining(self, user_id: str) -> float:
        try:
            return float(self.usage.get_summary(user_id)["remaining"]["weekly"])
        except Exception:
            return 0.0

    def _run_shell(
        self,
        arguments: dict[str, Any],
        *,
        prep: dict[str, Any] | None = None,
        tool_trace: list[dict[str, Any]],
        assistant_message_id: str,
        user_id: str | None,
        session_id: str | None,
        turn: dict[str, Any],
    ):
        command = str(arguments.get("command") or "").strip()
        title = str(arguments.get("title") or "").strip()[:60]
        background = bool(arguments.get("background"))
        port = arguments.get("port") if isinstance(arguments.get("port"), int) else None
        show = [str(p) for p in arguments.get("show") or [] if str(p).strip()] if isinstance(arguments.get("show"), list) else []
        step_id = uuid.uuid4().hex[:8]
        trace: dict[str, Any] = {"kind": "shell", "id": step_id, "command": command, "status": "running"}
        if title:
            trace["title"] = title
        # 执行助手做的步骤：记下属于哪一块工作，界面上收在那张子任务卡片里
        task_id = turn.get("task_id")
        if task_id:
            trace["taskId"] = task_id
        if background:
            trace["background"] = True
        # 模型写这一步花的时间和 token（见 _attach_prep）
        prep_fields = {"prepSeconds": prep["seconds"], "prepTokens": prep["tokens"]} if prep else {}
        trace.update(prep_fields)
        tool_trace.append(trace)
        yield {
            "_append_marker": True,
            "type": "shell_start",
            "message_id": assistant_message_id,
            "id": step_id,
            "command": command,
            **({"title": title} if title else {}),
            **({"taskId": task_id} if task_id else {}),
            "background": background,
            **prep_fields,
        }

        def finish(success: bool, output: str, **extra) -> dict[str, Any]:
            trace.update({"status": "done", "success": success, "output": output[-SHELL_OUTPUT_FOR_UI:], **extra})
            return {"type": "shell_end", "message_id": assistant_message_id, "id": step_id, "success": success,
                    "output": trace["output"], **extra}

        session = turn.get("session")
        if not command:
            yield finish(False, "没有命令")
            return "command 为空，请给出要执行的命令。"
        if not self._sandbox_ready() or not session:
            yield finish(False, "沙箱不可用")
            return "沙箱暂时不可用，请直接用文字回答用户，并说明这次没法实际执行。"

        try:
            sandbox = turn.get("sandbox")
            if sandbox is None:
                sandbox, env_state = self.sandbox.acquire(session, self._session_attachments(
                    session.id, turn.get("files"), turn.get("images"), turn.get("generated_inputs"),
                ))
                turn["sandbox"] = sandbox
                if env_state != "reused":
                    trace["env"] = env_state
                    yield {"type": "shell_env", "message_id": assistant_message_id, "id": step_id, "state": env_state}
        except Exception as exc:
            print(f"[Sandbox] 准备环境失败: {type(exc).__name__}: {exc}")
            yield finish(False, f"环境没有准备好：{type(exc).__name__}")
            return "沙箱启动失败，请稍后重试；这次先用文字回答用户，并说明没能实际执行。"

        # 命令在后台线程里跑，输出边出边推给前端
        chunks: "queue.Queue[str]" = queue.Queue()
        box: dict[str, Any] = {}

        def work():
            try:
                box["result"] = self.sandbox.run(
                    sandbox, command, timeout=arguments.get("timeout"), background=background, on_output=chunks.put,
                )
            except Exception as exc:  # 网络断开之类
                box["error"] = exc

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        pending = ""
        last_push = time.monotonic()
        interrupted = False
        seen: list[str] = []
        while worker.is_alive() or not chunks.empty():
            if not interrupted and self._stopped(turn):
                # 回答被停下：不等命令自己跑完，直接掐掉
                interrupted = True
                interrupted_at = time.monotonic()
                threading.Thread(target=self.sandbox.interrupt, args=(sandbox,), daemon=True).start()
            if interrupted and time.monotonic() - interrupted_at > 5:
                break
            try:
                chunk = chunks.get(timeout=0.1)
                pending += chunk
                seen.append(chunk)
            except queue.Empty:
                pass
            if pending and (time.monotonic() - last_push >= SHELL_STREAM_INTERVAL or not worker.is_alive()):
                yield {"type": "shell_output", "message_id": assistant_message_id, "id": step_id, "delta": pending}
                pending = ""
                last_push = time.monotonic()
        if interrupted and worker.is_alive():
            if pending:
                yield {"type": "shell_output", "message_id": assistant_message_id, "id": step_id, "delta": pending}
            yield finish(False, "".join(seen) + "\n[回答停下了，命令被中止]")
            return "命令被中止（回答已停止）。"
        worker.join()

        if "error" in box:
            exc = box["error"]
            print(f"[Sandbox] 执行异常: {type(exc).__name__}: {exc}")
            turn["sandbox"] = None  # 下次重新连
            yield finish(False, f"执行中断：{type(exc).__name__}")
            return f"命令执行中断（{type(exc).__name__}: {str(exc)[:200]}）。可以重试一次；反复失败就告诉用户环境出了问题。"

        result = box["result"]
        output = result.get("output") or ""
        exit_code = result.get("exit_code")
        success = background or (exit_code == 0 and not result.get("timed_out"))
        if interrupted:
            output = output.rstrip() + "\n[回答停下了，命令被中止]"
            success = False
        extra: dict[str, Any] = {"seconds": result.get("seconds")}
        if exit_code is not None:
            extra["exitCode"] = exit_code

        files: list[dict[str, Any]] = []
        try:
            files = self.sandbox.collect_outputs(sandbox, user_id, session.id)
        except Exception as exc:
            print(f"[Sandbox] 收集成品失败: {type(exc).__name__}: {exc}")
        if files:
            extra["files"] = [{k: v for k, v in f.items() if k != "key"} for f in files]
        if background and port:
            try:
                extra["previewUrl"] = self.sandbox.preview_url(sandbox, port)
            except Exception as exc:
                print(f"[Sandbox] 预览地址失败: {exc}")

        shown: list[str] = []
        show_problems: list[str] = []
        if show:
            shown, show_problems = self.sandbox.read_images(sandbox, show)
            turn.setdefault("pending_images", []).extend(shown)
            if shown:
                extra["shown"] = len(shown)

        yield finish(success, output, **extra)
        return self._format_shell_result(result, files, extra.get("previewUrl"), len(shown), show_problems)

    @staticmethod
    def _format_shell_result(
        result: dict[str, Any],
        files: list[dict[str, Any]],
        preview_url: str | None,
        shown: int,
        show_problems: list[str],
    ) -> str:
        output = result.get("output") or ""
        if len(output) > SHELL_OUTPUT_FOR_MODEL:
            tail = SHELL_OUTPUT_FOR_MODEL - SHELL_OUTPUT_HEAD
            output = f"{output[:SHELL_OUTPUT_HEAD]}\n…（中间省略 {len(output) - SHELL_OUTPUT_FOR_MODEL} 字，需要时用 grep / sed 看具体部分）…\n{output[-tail:]}"
        if result.get("background"):
            head = f"已在后台运行（pid {result.get('pid')}），以下是前几秒的输出"
        elif result.get("timed_out"):
            head = "超时被中止"
        else:
            head = f"exit_code={result.get('exit_code')}，用时 {result.get('seconds')}s"
        lines = [head, output.strip() or "（没有输出）"]
        delivered = [f for f in files if f.get("url")]
        if delivered:
            lines.append("已交付给用户：" + "、".join(f"{f['path']}（{_human_size(f['size'])}）" for f in delivered))
        failed = [f for f in files if f.get("error")]
        if failed:
            lines.append("没能交付：" + "、".join(f"{f['path']}（{f['error']}）" for f in failed))
        if preview_url:
            lines.append(f"预览地址（沙箱回收前有效）：{preview_url}")
        if shown:
            lines.append(f"已附上 {shown} 张图片，在下一条消息里。")
        lines.extend(show_problems)
        return "\n".join(lines)

    def _session_attachments(
        self, session_id: str, current: list | None, current_images: list | None = None,
        generated: list | None = None,
    ) -> list[dict[str, Any]]:
        """会话里用户上传过的所有附件和图片，加上作曲生成的音乐（沙箱重建时要重新放进 inputs/）。
        generated：这一轮刚生成、还没落库的（turn["generated_inputs"]）。"""
        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        messages = (
            ChatMessage.query
            .filter(ChatMessage.session_id == session_id, ChatMessage.role == "user")
            .filter(ChatMessage.files.isnot(None) | ChatMessage.images.isnot(None))
            .all()
        )
        candidates: list[dict[str, Any]] = []
        for m in messages:
            candidates += m.files_list() + _image_attachments(m.to_dict().get("images"))
        music_messages = (
            ChatMessage.query
            .filter(ChatMessage.session_id == session_id, ChatMessage.role == "assistant")
            .filter(ChatMessage.tool_trace.like('%"music"%') | ChatMessage.tool_trace.like('%"video"%'))
            .all()
        )
        for m in music_messages:
            for trace in m.to_dict().get("tool_trace") or []:
                if isinstance(trace, dict) and trace.get("kind") == "video":
                    candidates += [f for f in trace.get("files") or [] if isinstance(f, dict) and f.get("url")]
                if isinstance(trace, dict) and trace.get("kind") == "music":
                    candidates += [_with_legacy_music(f, trace, i) for i, f in enumerate(trace.get("files") or [])
                                   if isinstance(f, dict) and f.get("url")]
        candidates += list(current or []) + _image_attachments(current_images) + list(generated or [])
        for item in candidates:
            url = str(item.get("url") or "")
            if url and url not in seen:
                seen.add(url)
                items.append(item)
        return items

    def _sandbox_ready(self) -> bool:
        return self.sandbox is not None and self.sandbox.available

    def _snapshot_later(self, turn: dict[str, Any], release: bool = False) -> None:
        """用过沙箱的回答结束后，后台把工作区存一份到 OSS；release 时存完就把沙箱关掉。"""
        sandbox = turn.get("sandbox")
        session = turn.get("session")
        if sandbox is None or session is None:
            return
        sandbox_id, session_id = sandbox.sandbox_id, session.id

        def job() -> None:
            saved = self.sandbox.snapshot(sandbox_id, session_id)
            # 快照确实落到 OSS 才释放；没存上就留着沙箱等空闲回收，下次还能接着用
            if release and saved:
                self.sandbox.kill(sandbox_id)
                print(f"[Sandbox] 已释放 {sandbox_id}（{session_id} 的回答被停下，工作区已存快照）")

        threading.Thread(target=job, daemon=True).start()

    def _build_messages(
        self,
        *,
        message: str,
        history: list[dict[str, Any]],
        model_id: str,
        session_id: str | None,
        images: list[str],
        current_user_message_id: str | None,
        files: list[dict[str, Any]] | None = None,
        extra_system: str = "",
    ) -> list[dict[str, Any]]:
        cfg = self.llm.get_model_config(model_id)
        prompt_id = str(cfg.get("prompt_id") or model_id)
        # 系统提示词只放所有人都一样、不常变的内容（日期到天），工具 + 系统提示词这段前缀才能
        # 跨消息、跨对话、跨用户命中缓存；按轮变的（精确时间、会话图片清单）
        # 放在本轮用户消息后面，见下面的 turn_context
        system_prompt = f"{get_system_prompt(prompt_id)}\n\n{current_date_context()}"
        if extra_system:
            system_prompt = f"{system_prompt}\n\n{extra_system}"
        if self._sandbox_ready():
            system_prompt = f"{system_prompt}\n\n{SANDBOX_INSTRUCTION}"
            if self._delegate_target(cfg):
                system_prompt = f"{system_prompt}\n\n{DELEGATE_INSTRUCTION}"
        asset_catalog = self.image.build_asset_catalog_message(
            session_id,
            images,
            current_user_message_id=current_user_message_id,
        )
        turn_context = "\n\n".join(part for part in (current_time_note(), asset_catalog) if part)

        messages = [{"role": "system", "content": system_prompt}]
        # 历史里的图片每轮都要重发给模型：只让最近几条带图的用户消息保留原图，
        # 更早的只留一行"原图在 inputs/images/…"，需要时用 show 回看（没有沙箱就回看不了，只能全带着）
        inline_from = 0
        if self._sandbox_ready():
            with_images = [i for i, it in enumerate(history) if it.get("role") != "assistant" and it.get("images")]
            keep = max(0, HISTORY_IMAGE_MESSAGES - (1 if images else 0))
            if not keep:
                inline_from = len(history)
            elif len(with_images) > keep:
                inline_from = with_images[-keep]
        for index, item in enumerate(history):
            role = "assistant" if item.get("role") == "assistant" else "user"
            item_images = item.get("images") or []
            if role == "user" and item_images and index < inline_from:
                user_text = self._with_attachments(item.get("content", ""), item.get("files"), item_images, images_inline=False)
                messages.append({"role": "user", "content": user_text})
                continue
            tool_trace = item.get("tool_trace") if isinstance(item.get("tool_trace"), list) else []
            user_text = self._with_attachments(item.get("content", ""), item.get("files"), item_images) if role == "user" else ""
            if role == "user" and item_images:
                parts = [{"type": "text", "text": user_text}]
                for image_url in item_images:
                    if image_url:
                        parts.append({"type": "image_url", "image_url": {"url": image_url}})
                messages.append({"role": "user", "content": parts})
            elif role == "assistant":
                for entry in self._assistant_history(item, tool_trace):
                    self._append_history(messages, entry)
            else:
                messages.append({"role": role, "content": user_text})

        message = self._with_attachments(message, files, images)
        if images:
            parts = [{"type": "text", "text": message}]
            for image_url in images:
                if image_url:
                    parts.append({"type": "image_url", "image_url": {"url": image_url}})
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": "user", "content": message})
        # 本轮才有的上下文：每轮都会变，放在缓存之后（_volatile：Messages API 在它前面打缓存断点）
        messages.append({"role": "system", "content": turn_context, "_volatile": True})

        # 上游通道会在更早的位置注入自己的产品人设，开头的身份提示词压不住它。
        # 实测在消息列表末尾再锚一次身份，中英文越权提问才不会泄露底层模型。
        if cfg.get("identity_guard"):
            series = prompt_id.capitalize() if prompt_id else None
            messages.append({"role": "system", "content": get_identity_reminder(series)})
        return messages

    def _with_attachments(
        self, text: str, files: list | None, images: list | None = None, *, images_inline: bool = True,
    ) -> str:
        """用户附件写进消息文字里，告诉模型它们在沙箱的哪个位置（没有沙箱时给下载地址）。

        上传整个文件夹时可能有几百个文件：文件多了就按目录汇总（几个文件、多大），细节让模型自己 ls / find。
        """
        in_sandbox = self._sandbox_ready()
        entries = []
        for item in files or []:
            if isinstance(item, dict) and (rel := input_relpath(item)):
                entries.append((rel, int(item.get("size") or 0), item.get("url")))
        lines = []
        if not in_sandbox:
            lines = [f"- {rel}（{_human_size(size)}）：{url}" for rel, size, url in entries]
        elif len(entries) <= LIST_ALL_ATTACHMENTS:
            lines = [f"- {INPUTS_DIR}/{rel}（{_human_size(size)}）" for rel, size, _ in entries]
        else:
            groups: dict[str, list[int]] = {}
            loose = []
            for rel, size, _ in entries:
                if "/" in rel:
                    groups.setdefault(rel.split("/", 1)[0], []).append(size)
                else:
                    loose.append((rel, size))
            for folder, sizes in groups.items():
                lines.append(f"- {INPUTS_DIR}/{folder}/ 文件夹：{len(sizes)} 个文件，共 {_human_size(sum(sizes))}")
            lines += [f"- {INPUTS_DIR}/{rel}（{_human_size(size)}）" for rel, size in loose[:LIST_ALL_ATTACHMENTS]]
            if len(loose) > LIST_ALL_ATTACHMENTS:
                lines.append(f"- 另有 {len(loose) - LIST_ALL_ATTACHMENTS} 个文件直接在 {INPUTS_DIR}/ 下")
            lines.append(f"（共 {len(entries)} 个文件，用 ls / find 看具体内容）")
        # 图片模型本来就看得到；也放进 inputs/images/，既能在沙箱里处理原图，上下文压缩后也能回看
        image_items = _image_attachments(images) if in_sandbox else []
        if image_items:
            paths = "、".join(f"{INPUTS_DIR}/{input_relpath(it)}" for it in image_items)
            if images_inline:
                lines.append(f"- 这条消息里的 {len(image_items)} 张图片（你能直接看到）→ {paths}")
            else:
                lines.append(f"- 这条消息里的 {len(image_items)} 张图片已不在上下文里，原图在 {paths}，需要时用 shell 的 show 再看")
        if not lines:
            return text
        title = "[用户上传的附件，已放在沙箱里]" if in_sandbox else "[用户上传的附件]"
        return f"{text}\n\n{title}\n" + "\n".join(lines)

    def _assistant_history(self, item: dict[str, Any], tool_trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        历史里的一条回答还原成给模型的消息。
        回答进行中送达的用户补充把它切成几段：回答 → 补充（用户消息）→ 回答，和当时模型看到的顺序一致；
        被用户点停止打断的，末尾标一句，模型下一轮才知道上次没做完。
        """
        content = str(item.get("content") or "")
        pieces: list[tuple[str, str, list[dict[str, Any]]]] = []
        if any(isinstance(t, dict) and t.get("kind") == "note" for t in tool_trace):
            used: set[int] = set()
            text: list[str] = []
            traces: list[dict[str, Any]] = []
            pos = 0
            for match in TOOL_MARKER_INDEX_RE.finditer(content):
                text.append(content[pos:match.start()])
                pos = match.end()
                index = int(match.group(1))
                entry = tool_trace[index] if 0 <= index < len(tool_trace) and isinstance(tool_trace[index], dict) else None
                if entry is None:
                    continue
                used.add(index)
                if entry.get("kind") == "note":
                    pieces.append(("assistant", "".join(text), traces))
                    pieces.append(("user", str(entry.get("text") or ""), []))
                    text, traces = [], []
                else:
                    traces.append(entry)
            text.append(content[pos:])
            # 没有标记的步骤（老数据）归到最后一段
            traces += [t for i, t in enumerate(tool_trace) if i not in used and isinstance(t, dict) and t.get("kind") != "note"]
            pieces.append(("assistant", "".join(text), traces))
        else:
            pieces.append(("assistant", content, tool_trace))

        out: list[dict[str, Any]] = []
        for role, text, traces in pieces:
            if role == "user":
                if text.strip():
                    out.append({"role": "user", "content": STEER_NOTE.format(text=text)})
                continue
            body = self._strip_tool_markers(text)
            summary = self._format_tool_trace_summary(traces)
            if summary:
                body = f"{body}\n\n[工具执行记录]\n{summary}".strip() if body else f"[工具执行记录]\n{summary}"
            if body:
                out.append({"role": "assistant", "content": body})

        if item.get("stopped") == "user":
            if out and out[-1]["role"] == "assistant":
                out[-1] = {"role": "assistant", "content": f"{out[-1]['content']}\n\n{INTERRUPTED_HISTORY_NOTE}"}
            else:
                out.append({"role": "assistant", "content": INTERRUPTED_HISTORY_NOTE})
        elif not out and item.get("silent"):
            out.append({"role": "assistant", "content": SILENT_HISTORY_NOTE})
        return out

    @staticmethod
    def _append_history(messages: list[dict[str, Any]], entry: dict[str, Any]) -> None:
        """接在历史后面；和上一条都是纯文字的用户消息时并成一条（有的上游不收连着的两条用户消息）"""
        last = messages[-1] if messages else None
        if (
            last and entry["role"] == "user" and last.get("role") == "user"
            and isinstance(last.get("content"), str) and isinstance(entry.get("content"), str)
        ):
            last["content"] = f"{last['content']}\n\n{entry['content']}"
            return
        messages.append(entry)

    def _strip_tool_markers(self, content: str) -> str:
        return TOOL_MARKER_RE.sub("", content or "").strip()

    def _is_vision_blind_transport(self, cfg: dict[str, Any]) -> bool:
        # models.json 里显式写了 vision 就以它为准；deepseek-flash 现在能直接看图
        if "vision" in cfg:
            return not bool(cfg.get("vision"))
        transport = str(cfg.get("transport") or cfg.get("provider") or "").strip().lower()
        return transport.startswith("deepseek")

    def _preprocess_vision_if_blind(
        self,
        messages: list[dict[str, Any]],
        cfg: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if not self._is_vision_blind_transport(cfg):
            return messages
        return self._describe_image_parts(messages)

    def _describe_image_parts(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        transformed: list[dict[str, Any]] = []
        cache: dict[str, str] = {}
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                transformed.append(msg)
                continue

            new_parts: list[dict[str, Any]] = []
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image_url":
                    new_parts.append(part)
                    continue
                image_url = str((part.get("image_url") or {}).get("url") or "").strip()
                if not image_url:
                    continue
                if image_url not in cache:
                    cache[image_url] = self._describe_single_image(image_url)
                new_parts.append({
                    "type": "text",
                    "text": f"[用户上传的图片，由视觉模型识别得到的描述]\n{cache[image_url]}",
                })
            transformed.append({**msg, "content": new_parts})
        return transformed

    def _describe_single_image(self, image_url: str) -> str:
        prompt = (
            "请用中文详细描述这张图片的内容，目标是让一个不支持视觉的语言模型能基于你的描述理解图片。"
            "请涵盖：主体/人物/物体、可见文字、布局结构、风格氛围、关键细节。"
            "直接输出描述，不要前缀。"
        )
        try:
            description = self.llm.complete(
                [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }],
                model="image_describer",
                enable_thinking=False,
            )
        except Exception as exc:
            print(f"[vision-preprocess] 描述失败: {type(exc).__name__}: {exc}")
            return "[图片识别失败，请基于用户的文字提问继续回答]"
        text = strip_assistant_reasoning(str(description or "")).strip()
        return text or "[图片识别失败，请基于用户的文字提问继续回答]"

    def _format_tool_trace_summary(self, tool_trace: list[dict[str, Any]]) -> str:
        if not tool_trace:
            return ""

        lines: list[str] = []
        for item in tool_trace:
            kind = item.get("kind")
            status = "成功" if item.get("success", item.get("status") == "done") else "失败"

            if kind == "search":
                query = str(item.get("query") or "").strip()
                summary = f"- web_search(query={json.dumps(query, ensure_ascii=False)}): {status}（结果未保留，追问需要具体数据时重新搜索）"
                lines.append(summary)
                continue

            if kind == "task":
                report = " ".join(str(item.get("report") or "").split())
                if len(report) > 300:
                    report = report[:300] + "…"
                lines.append(f"- delegate(「{item.get('title') or ''}」): {status}{'；报告：' + report if report else ''}")
                continue

            if kind == "shell":
                command = " ".join(str(item.get("command") or "").split())
                if len(command) > 120:
                    command = command[:120] + "…"
                files = [f.get("path") or f.get("name") for f in item.get("files") or [] if f.get("url")]
                code = item.get("exitCode")
                result = "后台运行" if item.get("background") else (f"exit {code}" if code is not None else status)
                suffix = f"；交付 {', '.join(files)}" if files else ""
                lines.append(f"- shell: {command} → {result}{suffix}")
                continue

            if kind == "connector":
                lines.append(history_line(item))
                continue

            if kind == "video":
                files = [f.get("path") or f.get("name") for f in item.get("files") or [] if f.get("url")]
                where = f"；沙箱 {INPUTS_DIR}/ 下的 {', '.join(files)}" if files else ""
                lines.append(f"- generate_video(prompt={json.dumps(item.get('prompt') or '', ensure_ascii=False)[:160]}, "
                             f"resolution={item.get('resolution')}, duration={item.get('duration')}): {status}{where}")
                continue

            if kind == "music":
                files = [f.get("path") or f.get("name") for f in item.get("files") or [] if f.get("url")]
                where = f"；沙箱 {INPUTS_DIR}/ 下的 {', '.join(files)}" if files else ""
                action = item.get("action") or "generate"
                title = json.dumps(item.get("title") or "", ensure_ascii=False)
                source = json.dumps(item.get("source") or "", ensure_ascii=False)
                if action in EDIT_ACTIONS:
                    call = f"edit_music(action={action}, source={source}, title={title})"
                elif action in ("stems", "stems_all"):
                    call = f"separate_music(source={source}{', full=true' if action == 'stems_all' else ''})"
                elif action == "sound":
                    call = f"generate_sound(description={json.dumps(item.get('style') or '', ensure_ascii=False)})"
                else:
                    call = f"generate_music(title={title}, style={json.dumps(item.get('style') or '', ensure_ascii=False)})"
                lines.append(f"- {call}: {status}{where}")
                continue

            if kind == "image_gen":
                mode = "edit_image" if item.get("mode") == "edit" else "generate_image"
                prompt = str(item.get("prompt") or "").strip()
                extra = []
                if item.get("sourceImageId"):
                    extra.append(f"sourceImageId={item['sourceImageId']}")
                if item.get("assetId"):
                    extra.append(f"assetId={item['assetId']}")
                if item.get("outputAspectRatio"):
                    extra.append(f"outputAspectRatio={item['outputAspectRatio']}")
                if item.get("url"):
                    extra.append("image_ready=true")
                suffix = f" ({', '.join(extra)})" if extra else ""
                lines.append(f"- {mode}(prompt={json.dumps(prompt, ensure_ascii=False)}): {status}{suffix}")

        return "\n".join(lines)

    def _build_tool_calls_for_history(self, parsed_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        tool_calls = []
        for call in parsed_calls:
            tool_calls.append({
                "id": call["id"],
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                },
            })
        return tool_calls

    def _resolve_thinking(self, cfg: dict[str, Any], thinking: bool | None) -> bool:
        mode = str(cfg.get("thinking_mode") or "never")
        if mode == "always":
            return True
        if mode == "optional":
            if thinking is None:
                return bool(cfg.get("default_thinking", False))
            return bool(thinking)
        return False

    @staticmethod
    def _attach_prep(calls: list[dict[str, Any]], *, seconds: float, usage: dict[str, Any] | None) -> None:
        """
        一轮里除去思考的时间和输出 token，记到这一轮写出来的工具调用头上。

        模型把整篇论文写进一条命令时，界面上既不涨思考也不涨工具时间，其实它在"写这一步"；
        这笔账归给写出来的那一步（按参数长度分给同一轮的几个调用），思考只算真正在想的部分。
        """
        if not calls:
            return
        weights = [max(1, len(c.get("raw_arguments") or "")) for c in calls]
        total_weight = sum(weights)
        completion = int((usage or {}).get("completion_tokens") or 0)
        reasoning = reasoning_tokens_of(usage) or 0
        if completion > reasoning:
            tokens = completion - reasoning
        else:
            tokens = sum(count_text(c.get("raw_arguments") or "") for c in calls)
        seconds = max(0.0, seconds)
        for call, weight in zip(calls, weights):
            share = weight / total_weight
            call["prep"] = {"seconds": round(seconds * share, 1), "tokens": int(round(tokens * share))}

    @staticmethod
    def _thinking_seconds(
        began: float,
        output_at: float | None,
        ended: float,
        usage: dict[str, Any] | None,
    ) -> float:
        """
        一轮里模型想了多久。

        正文 / 工具参数是一点点流出来的，到第一段输出的时间就是思考时间。
        但中转会把工具调用攒到最后一次性吐出来，这时"到第一段输出"其实是整轮生成的时间，
        就按思考 token 占全部输出 token 的比例折算。
        """
        first = output_at if output_at is not None else ended
        seconds = first - began
        reasoning = reasoning_tokens_of(usage)
        completion = int((usage or {}).get("completion_tokens") or 0)
        burst = ended - first < 0.5
        if burst and reasoning is not None and completion > reasoning:
            seconds = min(seconds, (ended - began) * reasoning / completion)
        return max(0.0, seconds)

    @staticmethod
    def _account_reasoning(
        state: dict[str, Any] | None,
        *,
        usage: dict[str, Any] | None,
        seconds: float,
        reasoning_text: str,
    ) -> dict[str, Any] | None:
        """
        一轮结束后把这轮的思考用时 / token 累加进去，有变化就返回一条 reasoning_stats 事件。

        token 优先用上游报的；上游没报（非流式通道之类）就按思考文字数一下。
        只有真的想了（有思考 token 或思考文字）才算用时，不然就只是网络等待。
        """
        if state is None:
            return None
        tokens = reasoning_tokens_of(usage)
        if tokens is None:
            tokens = count_text(reasoning_text) if reasoning_text else 0
        if tokens <= 0 and not reasoning_text:
            return None
        state["tokens"] = int(state.get("tokens") or 0) + max(0, tokens)
        state["seconds"] = float(state.get("seconds") or 0.0) + max(0.0, seconds)
        return {
            "type": "reasoning_stats",
            "seconds": max(1, round(state["seconds"])),
            "tokens": state["tokens"],
        }

    @staticmethod
    def _reasoning_seconds(state: dict[str, Any]) -> int | None:
        if state.get("seconds"):
            return max(1, round(state["seconds"]))
        if state.get("started") is None or state.get("ended") is None:
            return None
        return max(1, round(state["ended"] - state["started"]))

    def _save_assistant_message(
        self,
        *,
        assistant_message_id: str,
        session: ChatSession | None,
        content: str,
        tool_trace: list[dict[str, Any]],
        reasoning: str = "",
        reasoning_seconds: int | None = None,
        reasoning_tokens: int | None = None,
        stopped: str | None = None,
        credits: float | None = None,
    ) -> None:
        if not session:
            return

        stored_content = sanitize_assistant_content(content, tool_trace)
        assistant_message = ChatMessage(
            id=assistant_message_id,
            session_id=session.id,
            role="assistant",
            content=stored_content,
            tool_trace=json.dumps(tool_trace, ensure_ascii=False) if tool_trace else None,
            reasoning=reasoning or None,
            reasoning_seconds=reasoning_seconds if (reasoning or reasoning_tokens) else None,
            reasoning_tokens=reasoning_tokens or None,
            stopped=stopped or None,
            credits=credits or None,
        )
        db.session.add(assistant_message)
        session.updated_at = datetime.utcnow()
        db.session.commit()

    def _save_generated_image(
        self,
        *,
        result: dict[str, Any],
        user_id: str | None,
        session_id: str | None,
        assistant_message_id: str,
    ) -> None:
        if not user_id or not session_id or not result.get("s3_key") or not result.get("image"):
            return

        image_record = GeneratedImage(
            id=result.get("image_id", uuid.uuid4().hex),
            user_id=user_id,
            session_id=session_id,
            message_id=assistant_message_id,
            prompt=result.get("prompt"),
            s3_key=result["s3_key"],
            url=result["image"],
        )
        db.session.add(image_record)
        db.session.commit()

    def _safe_env(self, name: str, default: str) -> int:
        try:
            return int(os.environ.get(name, default))
        except Exception:
            return int(default)


# 历史里保留原图的最近几条带图用户消息（含当前这条）
HISTORY_IMAGE_MESSAGES = 2
# 附件不超过这么多就逐个列出路径，再多按目录汇总
LIST_ALL_ATTACHMENTS = 30


def _image_attachments(urls: list | None) -> list[dict[str, Any]]:
    """用户发的图片也当附件放进沙箱的 inputs/images/，文件名取地址里的原名。"""
    items = []
    for url in urls or []:
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        clean = strip_image_processing(url)
        name = safe_filename(unquote(urlsplit(clean).path.rsplit("/", 1)[-1]))
        if name:
            items.append({"name": name, "path": f"images/{name}", "url": clean, "size": 0})
    return items


def _human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


# ------------------------------------------------------------------
# 音乐工具的小工具
# ------------------------------------------------------------------

MUSIC_TOOL_NAMES = ("generate_music", "edit_music", "separate_music", "generate_sound")
MUSIC_TOOL_LABELS = {"generate_music": "作曲", "edit_music": "编辑音乐", "separate_music": "分轨", "generate_sound": "生成音效"}
# 一次回答里最多几个音乐任务（作曲、编辑、分轨、音效都算）：都要几分钟、都花额度
MAX_MUSIC_JOBS_PER_ANSWER = 2
# 一次回答最多生成几个视频
MAX_VIDEOS_PER_ANSWER = 2
MEASURE_HINT = "先用 shell 跑 ffprobe 量出这段音频的时长（秒），再把它填进 {field}"


def _match_session_file(candidates: list[tuple[str, dict[str, Any]]], source: str) -> dict[str, Any] | None:
    """模型给的路径 → 会话里的文件。认 /home/user/inputs/x、inputs/x、x、outputs/x，最后按文件名找；同名取最新的。"""
    wanted = source.strip().replace("\\", "/")
    for prefix in (f"{INPUTS_DIR}/", "/home/user/", "inputs/", "./"):
        if wanted.startswith(prefix):
            wanted = wanted[len(prefix):]
    exact = [item for rel, item in candidates if rel == wanted]
    if exact:
        return exact[-1]
    name = posixpath.basename(wanted)
    same = [item for rel, item in candidates if posixpath.basename(rel) == name]
    return same[-1] if same else None


def _music_meta(item: dict[str, Any]) -> dict[str, Any]:
    """文件上能拿来编辑的信息：生成的歌在 music 里；分轨、音效的 clipId 在文件上；早期的歌只能从 OSS 路径认 clipId。"""
    meta = item.get("music") if isinstance(item.get("music"), dict) else {}
    name = str(item.get("name") or "")
    return {
        "clipId": str(meta.get("clipId") or item.get("clipId") or clip_from_url(str(item.get("url") or ""))),
        "duration": meta.get("duration") or item.get("duration"),
        "lyrics": str(meta.get("lyrics") or ""),
        "title": str(meta.get("title") or posixpath.splitext(name)[0] or "未命名"),
        "style": str(meta.get("style") or ""),
        "instrumental": bool(meta.get("instrumental")),
    }


def _music_args_problem(tool: str, action: str, request: dict[str, Any]) -> str:
    if tool == "generate_music":
        return "" if request["title"] and request["style"] else "缺少歌名或风格"
    if tool == "generate_sound":
        return "" if request["description"] else "缺少音效描述"
    if not request.get("source"):
        return "缺少 source（要处理的音频路径）"
    if tool != "edit_music":
        return ""
    if action not in EDIT_ACTIONS:
        return f"action 只能是 {', '.join(EDIT_ACTIONS)}"
    if action == "mashup" and not request["second_source"]:
        return "混搭需要 second_source（第二首的路径）"
    if action == "replace_section":
        start, end = request["start"], request["end"]
        if start is None or end is None or end <= start:
            return "局部重写需要 start 和 end（秒），且 end 大于 start"
    if action == "same_voice" and not (request["lyrics"] or request["style"]):
        return "沿用歌手需要新歌的歌词或风格"
    return ""


def _fill_edit_times(request: dict[str, Any], src: dict[str, Any]) -> str:
    """补齐编辑要的起止时间（秒），不能补时返回原因。上传的音频不知道时长，要模型先量。"""
    try:
        duration = float(src.get("duration")) if src.get("duration") else None
    except (TypeError, ValueError):
        duration = None
    action, start, end = request["action"], request["start"], request["end"]
    if action == "extend":
        start = duration if start is None else start
        if start is None:
            return "不知道从哪一秒接着写：" + MEASURE_HINT.format(field="start")
        if duration:
            start = min(start, duration)
    elif action in ("add_vocals", "add_backing"):
        start = start or 0.0
        end = duration if end is None else end
        if end is None:
            return "不知道音频多长：" + MEASURE_HINT.format(field="end")
    elif action == "same_voice":
        start = start or 0.0
        end = start + 30 if end is None else end
    if duration and end is not None:
        end = min(end, duration)
    if end is not None and start is not None and end <= start:
        return "end 要大于 start"
    request["start"], request["end"] = start, end
    return ""


def _with_legacy_music(item: dict[str, Any], trace: dict[str, Any], index: int) -> dict[str, Any]:
    """2026-11 之前作曲的文件没有 music：歌名、风格从卡片上取，时长从 tracks 按顺序取（分轨、音效不补）。"""
    if item.get("music") or trace.get("action", "generate") != "generate" or not clip_from_url(str(item.get("url") or "")):
        return item
    tracks = trace.get("tracks") or []
    duration = tracks[index].get("duration") if index < len(tracks) and isinstance(tracks[index], dict) else None
    meta = {"title": trace.get("title") or "", "style": trace.get("style") or "", "instrumental": bool(trace.get("instrumental"))}
    if duration:
        meta["duration"] = duration
    return {**item, "music": meta}
