"""
LockAI 后端入口（FastAPI）。

开发：python app.py（读取 .env 的 PORT，DEV_RELOAD=true 时热重载）
生产：gunicorn -c gunicorn.conf.py asgi:app
接口文档：/docs
"""

import json
import re
import os
import tempfile
import time
import uuid
from urllib.parse import quote
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import httpx

from dotenv import load_dotenv
from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import Body, Depends, FastAPI, File, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import inspect, text
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from database import db
from desktop_routes import create_desktop_router
from models import ChatMessage, ChatSession, CreditGrant, GeneratedImage, WatermarkChoice
from schemas import (
    AddMessageBody,
    AdminCreditsBody,
    AdminTierBody,
    ChatBody,
    CreateSessionBody,
    GenerateTitleBody,
    NoteBody,
    StopRunBody,
    WatermarkBody,
    TruncateBody,
    UpdateSessionBody,
    SuggestionsBody,
    UploadDoneBody,
    UploadUrlBody,
)
from services import lockauth, quota_admin
from services.ai import AIService
from services.asr import ASRService, ASRServiceError, RealtimeASRSessionManager
from services.sandbox import guess_mime, safe_filename, safe_relpath
from services.storage import WATERMARK_KEY, StorageService
from sse import HEARTBEAT, StreamFailed, iterate_in_thread, poll_queue, sse_response
from services.runs import HEARTBEAT as RUNS_HEARTBEAT, MAX_PER_USER as RUNS_PER_USER, RunLimit, runs

load_dotenv()

CORS_ORIGINS = [
    "http://localhost:3001",
    "http://127.0.0.1:3001",
    "http://localhost:3003",
    "http://127.0.0.1:3003",
    "https://ai.funk-and.love",
]


# ============ 数据库初始化与轻量迁移（SQLite 无 migration 工具） ============

def init_database() -> None:
    db.init()
    with db.scope():
        db.create_all()
        inspector = inspect(db.engine)
        message_columns = [c['name'] for c in inspector.get_columns('chat_messages')]
        if 'images' not in message_columns:
            db.session.execute(text('ALTER TABLE chat_messages ADD COLUMN images TEXT'))
            db.session.commit()
            print("[DB] 已添加 chat_messages.images 列")
        if 'tool_trace' not in message_columns:
            db.session.execute(text('ALTER TABLE chat_messages ADD COLUMN tool_trace TEXT'))
            db.session.commit()
            print("[DB] 已添加 chat_messages.tool_trace 列")
        for column, ddl in (
            ('reasoning', 'ALTER TABLE chat_messages ADD COLUMN reasoning TEXT'),
            ('reasoning_seconds', 'ALTER TABLE chat_messages ADD COLUMN reasoning_seconds INTEGER'),
            ('reasoning_tokens', 'ALTER TABLE chat_messages ADD COLUMN reasoning_tokens INTEGER'),
            ('files', 'ALTER TABLE chat_messages ADD COLUMN files TEXT'),
            ('stopped', 'ALTER TABLE chat_messages ADD COLUMN stopped TEXT'),
            ('credits', 'ALTER TABLE chat_messages ADD COLUMN credits FLOAT'),
        ):
            if column not in message_columns:
                db.session.execute(text(ddl))
                db.session.commit()
                print(f"[DB] 已添加 chat_messages.{column} 列")
        session_columns = [c['name'] for c in inspector.get_columns('chat_sessions')]
        if 'model_id' not in session_columns:
            db.session.execute(text("ALTER TABLE chat_sessions ADD COLUMN model_id TEXT DEFAULT 'campbell'"))
            db.session.commit()
            print("[DB] 已添加 chat_sessions.model_id 列")
        if 'pinned' not in session_columns:
            db.session.execute(text("ALTER TABLE chat_sessions ADD COLUMN pinned BOOLEAN NOT NULL DEFAULT 0"))
            db.session.commit()
            print("[DB] 已添加 chat_sessions.pinned 列")
        if 'sandbox_id' not in session_columns:
            db.session.execute(text("ALTER TABLE chat_sessions ADD COLUMN sandbox_id TEXT"))
            db.session.commit()
            print("[DB] 已添加 chat_sessions.sandbox_id 列")
        usage_columns = [c['name'] for c in inspector.get_columns('campbell_usages')]
        for column, ddl in (
            ('new_input_units', 'ALTER TABLE campbell_usages ADD COLUMN new_input_units FLOAT DEFAULT 0'),
            ('cached_input_units', 'ALTER TABLE campbell_usages ADD COLUMN cached_input_units FLOAT DEFAULT 0'),
            ('output_units', 'ALTER TABLE campbell_usages ADD COLUMN output_units FLOAT DEFAULT 0'),
            ('floor_units', 'ALTER TABLE campbell_usages ADD COLUMN floor_units FLOAT DEFAULT 0'),
            ('estimated', 'ALTER TABLE campbell_usages ADD COLUMN estimated BOOLEAN DEFAULT 0'),
        ):
            if column not in usage_columns:
                db.session.execute(text(ddl))
                db.session.commit()
                print(f"[DB] 已添加 campbell_usages.{column} 列")
        quota_columns = [c['name'] for c in inspector.get_columns('campbell_quotas')]
        for column, ddl in (
            ('temp_tier', 'ALTER TABLE campbell_quotas ADD COLUMN temp_tier INTEGER'),
            ('temp_tier_until', 'ALTER TABLE campbell_quotas ADD COLUMN temp_tier_until DATETIME'),
        ):
            if column not in quota_columns:
                db.session.execute(text(ddl))
                db.session.commit()
                print(f"[DB] 已添加 campbell_quotas.{column} 列")

        for table in ('desktop_auth_requests', 'desktop_devices'):
            if 'user_avatar' not in [c['name'] for c in inspector.get_columns(table)]:
                db.session.execute(text(f'ALTER TABLE {table} ADD COLUMN user_avatar TEXT'))
                db.session.commit()
                print(f"[DB] 已添加 {table}.user_avatar 列")

        migrated = db.session.execute(text("UPDATE chat_sessions SET model_id = 'campbell' WHERE model_id = 'xiaosuolaoshi'"))
        db.session.commit()
        if (migrated.rowcount or 0) > 0:
            print(f"[DB] 已迁移 {migrated.rowcount} 条会话模型到 campbell")

        # Leo 已下线，历史会话并入 Scooby
        migrated_leo = db.session.execute(text("UPDATE chat_sessions SET model_id = 'scooby' WHERE model_id = 'leo'"))
        db.session.commit()
        if (migrated_leo.rowcount or 0) > 0:
            print(f"[DB] 已迁移 {migrated_leo.rowcount} 条会话模型到 scooby")


init_database()

ai_service = AIService()
asr_service = ASRService()
asr_session_manager = RealtimeASRSessionManager(asr_service)

storage_service = StorageService()


# ============ 应用与中间件 ============

class DatabaseScopeMiddleware:
    """每个 HTTP 请求一个数据库会话作用域，响应（含 SSE 流）发完后回收。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with db.scope():
            await self.app(scope, receive, send)


app = FastAPI(title="LockAI API", version="1.1.0")
app.add_middleware(DatabaseScopeMiddleware)
class _OAuthStateCookie:
    """登录跳转期间（去 LockAuth 再回来）存 state、nonce、PKCE 的签名 cookie，十分钟有效。
    Starlette 的 SessionMiddleware 只能在启动时定死加不加 Secure；这里按每个请求实际是不是 https
    选一个（和 lockai_session 一样看 X-Forwarded-Proto），线上加 Secure，本机 http 开发不加"""

    def __init__(self, app):
        options = {"secret_key": lockauth.middleware_secret(), "session_cookie": "lockai_oauth",
                   "max_age": 600, "same_site": "lax"}
        self.secure = SessionMiddleware(app, https_only=True, **options)
        self.plain = SessionMiddleware(app, **options)

    async def __call__(self, scope, receive, send):
        headers = dict(scope.get("headers") or [])
        proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").split(",")[0].strip()
        https = (proto or scope.get("scheme", "")) in ("https", "wss")
        await (self.secure if https else self.plain)(scope, receive, send)


app.add_middleware(_OAuthStateCookie)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _same_site_writes(request: Request, call_next):
    """凭登录 cookie 的写请求只收自己前端发来的（防跨站伪造请求；SameSite=Lax 之外再挡一层）"""
    if request.method not in ("GET", "HEAD", "OPTIONS") and lockauth.COOKIE in request.cookies:
        origin = request.headers.get("origin")
        if origin and origin not in CORS_ORIGINS:
            return JSONResponse({"error": "不允许的来源"}, status_code=403)
    return await call_next(request)


oauth = OAuth()
oauth.register(
    "lockauth",
    server_metadata_url=f"{lockauth.ISSUER}/.well-known/openid-configuration",
    client_id=lockauth.CLIENT_ID,
    client_secret=lockauth.client_secret(),
    client_kwargs={"scope": lockauth.SCOPE, "code_challenge_method": "S256",
                   "token_endpoint_auth_method": "client_secret_basic"},
)


def error(message: str, status: int, **extra) -> JSONResponse:
    """前端统一读 error 字段展示错误。"""
    return JSONResponse({"error": message, **extra}, status_code=status)


@app.exception_handler(RequestValidationError)
async def _on_validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse(
        {"error": "请求参数格式不正确", "code": "INVALID_REQUEST", "detail": jsonable_encoder(exc.errors())},
        status_code=400,
    )


@app.exception_handler(StarletteHTTPException)
async def _on_http_error(request: Request, exc: StarletteHTTPException):
    return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(Exception)
async def _on_unhandled_error(request: Request, exc: Exception):
    print(f"[API] 未处理异常 {request.method} {request.url.path}: {type(exc).__name__}: {exc}")
    return JSONResponse({"error": "服务器内部错误"}, status_code=500)


# LockAI Desktop：浏览器授权登录、OpenAI 兼容网关、联网搜索、强制更新策略
app.include_router(create_desktop_router(ai_service))


def _empty(body) -> bool:
    return body is None or body.is_empty()


# ============ 身份：LockAuth 登录（OIDC 授权码 + PKCE，在后端完成），之后凭 cookie 认人 ============

# 用户以登录会话为准，不信请求体、地址里的 user_id
User = Annotated[lockauth.AuthUser, Depends(lockauth.current_user)]


def _front(request: Request) -> str:
    return lockauth.SITES.get(lockauth.public_base(request) or "", "")


def _login_failed(request: Request, reason: str) -> RedirectResponse:
    print(f"[Auth] 登录没成功: {reason}")
    return RedirectResponse(f"{_front(request)}/?auth_error=1", status_code=302)


@app.get("/api/auth/login")
async def auth_login(request: Request, next: str | None = None):
    """去 LockAuth 登录；next 是登录后回到的前端路径"""
    base = lockauth.public_base(request)
    if not base:
        return error("不支持从这个地址登录", 400)
    request.session["lockai_next"] = lockauth.safe_next(next)
    return await oauth.lockauth.authorize_redirect(request, f"{base}/api/auth/callback")


@app.get("/api/auth/callback")
async def auth_callback(request: Request):
    """LockAuth 跳回来：用授权码换令牌、校验 ID 令牌（签名、iss、aud、nonce），建登录会话"""
    base = lockauth.public_base(request)
    if not base:
        return error("不支持从这个地址登录", 400)
    if request.query_params.get("error"):
        return _login_failed(request, str(request.query_params.get("error")))
    if request.query_params.get("iss") != lockauth.ISSUER:  # RFC 9207：确认是 LockAuth 发的授权码
        return _login_failed(request, f"iss 不对: {request.query_params.get('iss')}")
    try:
        token = await oauth.lockauth.authorize_access_token(request)
    except OAuthError as exc:
        return _login_failed(request, f"{exc.error}: {exc.description}")
    claims = token.get("userinfo") or {}
    if not claims.get("sub"):
        return _login_failed(request, "ID 令牌里没有 sub")
    cookie = await run_in_threadpool(lockauth.create_session, token, claims, request)
    target = lockauth.safe_next(request.session.pop("lockai_next", None))
    response = RedirectResponse(f"{lockauth.SITES[base]}{target}", status_code=302)
    response.set_cookie(
        lockauth.COOKIE, cookie, max_age=lockauth.SESSION_DAYS * 86400, path="/",
        httponly=True, secure=base.startswith("https://"), samesite="lax",
    )
    return response


@app.get("/api/auth/me")
def auth_me(user: User):
    return {"user": user.profile()}


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    """退出 LockAI：作废这个会话在 LockAuth 的续期令牌，删会话（LockAuth 本身的登录不动）"""
    lockauth.end_session(request.cookies.get(lockauth.COOKIE))
    response = JSONResponse({"success": True})
    response.delete_cookie(lockauth.COOKIE, path="/")
    return response


def _own_session(session_id: str | None, user: lockauth.AuthUser) -> ChatSession | None:
    """这个用户自己的会话；别人的当作不存在"""
    session = ChatSession.query.get(session_id) if session_id else None
    return session if session and str(session.user_id) == user.id else None


# ============ 模型与配额 ============

@app.get("/api/models")
def get_models(request: Request):
    """获取可用聊天模型列表。登录了的标上哪些模型这个人的档位还用不了（locked）"""
    user = lockauth.session_user(request.cookies.get(lockauth.COOKIE))
    models = ai_service.available_models()
    for model in models:
        need = model.get("min_tier") or 1
        model["locked"] = need > 1 and (not user or ai_service.usage.get_tier(user.id)["level"] < need)
        if model["locked"]:
            model["locked_note"] = f"{ai_service.usage.tier_name(need)}档位可用"
    return {"models": models}


_health_cache: dict[str, Any] = {"at": 0.0, "storage": None}


@app.get("/api/health")
def api_health():
    """运行状态，不用登录。storage：签一次名、到桶里取一次水印图，看私有桶的签名下载通不通（结果缓存 10 分钟）"""
    now = time.monotonic()
    if _health_cache["storage"] is None or now - _health_cache["at"] > 600:
        ok = False
        url = storage_service.sign_key(WATERMARK_KEY) if storage_service.available else None
        if url:
            try:
                # 签的是 GET（方法算在签名里，HEAD 会被拒），只取第一个字节
                with httpx.Client(timeout=10.0) as client:
                    ok = client.get(url, headers={"Range": "bytes=0-0"}).status_code in (200, 206)
            except Exception:
                ok = False
        _health_cache.update(at=now, storage="ok" if ok else "failed")
    return {"status": "ok", "storage": _health_cache["storage"]}


@app.get("/api/usage")
def get_usage(user: User):
    """获取 Campbell 配额用量"""
    return ai_service.usage.get_summary(user.id)


# ============ 管理面板：成员档位与额外 credits（LockAuth 管理员才能用） ============

def _require_admin(user: User) -> lockauth.AuthUser:
    # 管理员身份跟着 LockAuth：登录、每小时续期时同步，撤掉管理员最多 1 小时后生效
    if not user.is_admin:
        raise StarletteHTTPException(403, "只有管理员可以使用")
    return user


Admin = Annotated[lockauth.AuthUser, Depends(_require_admin)]


def _admin_call(fn, *args):
    try:
        return fn(*args)
    except quota_admin.AdminError as exc:
        return error(str(exc), exc.status)


@app.get("/api/admin/members")
def admin_members(admin: Admin):
    return quota_admin.list_members(ai_service.usage)


@app.get("/api/admin/members/{uid}")
def admin_member(uid: str, admin: Admin):
    return _admin_call(quota_admin.member_detail, ai_service.usage, uid)


def _admin_detail_after(fn, uid: str, *args):
    """改完返回最新的成员详情，前端直接刷新"""
    try:
        fn(ai_service.usage, *args)
        return quota_admin.member_detail(ai_service.usage, uid)
    except quota_admin.AdminError as exc:
        return error(str(exc), exc.status)


@app.put("/api/admin/members/{uid}/tier")
def admin_set_tier(uid: str, body: AdminTierBody, admin: Admin):
    return _admin_detail_after(quota_admin.set_tier, uid, admin, uid, body.tier, body.until)


@app.delete("/api/admin/members/{uid}/temp-tier")
def admin_end_temp_tier(uid: str, admin: Admin):
    return _admin_detail_after(quota_admin.end_temp_tier, uid, admin, uid)


@app.post("/api/admin/members/{uid}/credits")
def admin_grant_credits(uid: str, body: AdminCreditsBody, admin: Admin):
    return _admin_detail_after(quota_admin.grant_credits, uid, admin, uid, body.credits, body.until, body.note)


@app.delete("/api/admin/members/{uid}/credits/{grant_id}")
def admin_revoke_credits(uid: str, grant_id: int, admin: Admin):
    grant = db.session.get(CreditGrant, grant_id)
    if not grant or grant.user_id != str(uid):
        return error("没有这笔额度", 404)
    return _admin_detail_after(quota_admin.revoke_grant, uid, admin, grant_id)


@app.post("/api/settings/watermark")
def record_watermark_choice(request: Request, body: WatermarkBody, user: User):
    """记下用户开关图片水印（关闭前前端已经弹窗讲明标识义务，用户确认后才调这里）。记成功了前端才改设置"""
    if body.enabled is None:
        return error("缺少 enabled", 400)
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = (forwarded.split(",")[0].strip() or (request.client.host if request.client else "")) or None
    db.session.add(WatermarkChoice(
        user_id=user.id, enabled=body.enabled, ip=ip,
        user_agent=(request.headers.get("user-agent") or "")[:300] or None,
    ))
    db.session.commit()
    return {"enabled": body.enabled}


# ============ Session APIs ============

@app.get("/api/sessions")
def get_sessions(user: User):
    """获取用户的所有会话"""
    user_id = user.id
    sessions = (
        ChatSession.query.filter_by(user_id=user_id)
        .order_by(ChatSession.pinned.desc(), ChatSession.updated_at.desc())
        .limit(50)
        .all()
    )
    running = runs.running_sessions(user_id)
    return [{**s.to_dict(), "running": s.id in running} for s in sessions]


@app.post("/api/sessions")
def create_session(user: User, body: CreateSessionBody | None = None):
    """创建新会话"""
    body = body or CreateSessionBody()
    session = ChatSession(
        id=str(uuid.uuid4()),
        user_id=user.id,
        title=body.title,
        model_id=ai_service.normalize_chat_model_id(body.model_id),
    )
    db.session.add(session)
    db.session.commit()
    return JSONResponse(session.to_dict(), status_code=201)


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str, user: User):
    """获取会话详情（包含消息）"""
    session = _own_session(session_id, user)
    if not session:
        return error("会话不存在", 404)

    messages = ChatMessage.query.filter_by(session_id=session_id).order_by(ChatMessage.created_at).all()
    result = session.to_dict()
    result['messages'] = [m.to_dict() for m in messages]
    run = runs.get(session_id)
    result['running'] = bool(run and run.active)
    return result


@app.put("/api/sessions/{session_id}")
def update_session(session_id: str, user: User, body: UpdateSessionBody | None = None):
    """更新会话（标题 / 模型）"""
    session = _own_session(session_id, user)
    if not session:
        return error("会话不存在", 404)

    body = body or UpdateSessionBody()
    touched = False
    if 'title' in body.model_fields_set:
        session.title = body.title
        touched = True
    if body.model_id:
        session.model_id = ai_service.normalize_chat_model_id(body.model_id)
        touched = True
    if touched or body.pinned is None:
        session.updated_at = datetime.utcnow()
    db.session.commit()
    if body.pinned is not None:
        # 置顶不算"最近活跃"。updated_at 带 onupdate 钩子，必须在 SET 里显式写回原值才不会被刷新
        ChatSession.query.filter_by(id=session_id).update(
            {ChatSession.pinned: body.pinned, ChatSession.updated_at: ChatSession.updated_at},
            synchronize_session=False,
        )
        db.session.commit()
        db.session.refresh(session)
    return session.to_dict()


@app.post("/api/sessions/{session_id}/generate-title")
def generate_session_title(session_id: str, user: User, body: GenerateTitleBody | None = None):
    """用 AI 生成会话标题"""
    session = _own_session(session_id, user)
    if not session:
        return error("会话不存在", 404)

    body = body or GenerateTitleBody()
    if not body.user_message:
        return error("缺少消息内容", 400)

    title = ai_service.generate_title(body.user_message, body.assistant_message or "")
    session.title = title
    session.updated_at = datetime.utcnow()
    db.session.commit()
    return {"title": title}


def _session_only_image_keys(session: ChatSession) -> set[str]:
    """这个会话目录下的图片，加上它消息里引用的图片，去掉仍被其他会话（比如分支）引用的。

    用户上传的图不进 GeneratedImage，只按目录找才不会漏；分支会话直接沿用原会话的图片地址，
    所以删之前要确认没有别的会话在用。
    """
    keys = storage_service.list_keys(f"users/{session.user_id}/sessions/{session.id}/")
    keys |= {img.s3_key for img in GeneratedImage.query.filter_by(session_id=session.id)}
    for message in ChatMessage.query.filter_by(session_id=session.id):
        keys |= storage_service.keys_in(message.images, message.files, message.tool_trace, message.content)

    def used_elsewhere(key: str) -> bool:
        pattern = f"%{quote(key)}%"  # 消息里存的是编码后的地址
        return ChatMessage.query.filter(
            ChatMessage.session_id != session.id,
            (ChatMessage.images.like(pattern)) | (ChatMessage.files.like(pattern))
            | (ChatMessage.tool_trace.like(pattern)) | (ChatMessage.content.like(pattern)),
        ).first() is not None

    return {key for key in keys if not used_elsewhere(key)}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, user: User):
    """删除会话（同时清理只属于这个会话的图片）"""
    session = _own_session(session_id, user)
    if not session:
        return error("会话不存在", 404)

    try:
        for key in _session_only_image_keys(session):
            storage_service.delete_object(key)
    except Exception as e:
        print(f"[S3] 清理图片失败: {e}")
    # 还在回答的话先叫停，不再往要删掉的会话里写
    runs.stop(session.id, "deleted")
    ai_service.sandbox.forget_session(session.id, session.sandbox_id)

    GeneratedImage.query.filter_by(session_id=session_id).delete()
    db.session.delete(session)
    db.session.commit()
    return {"success": True}


@app.post("/api/sessions/{session_id}/branch")
def branch_session(session_id: str, user: User, body: TruncateBody | None = None):
    """
    从某条消息处分叉出一个新会话：复制这条消息及之前的全部消息，原会话不动。
    exclusive 时不含这条消息本身：重试 / 改写重发走这里，原来那条回答（可能做了一半的产物）留在原会话里。
    """
    source = _own_session(session_id, user)
    if not source:
        return error("会话不存在", 404)

    body = body or TruncateBody()
    message_id = body.message_id
    if not message_id:
        return error("缺少 message_id", 400)
    target = ChatMessage.query.get(message_id)
    if not target or target.session_id != session_id:
        return error("消息不存在", 404)

    history = (
        ChatMessage.query.filter(
            ChatMessage.session_id == session_id,
            ChatMessage.created_at < target.created_at if body.exclusive else ChatMessage.created_at <= target.created_at,
        )
        .order_by(ChatMessage.created_at)
        .all()
    )
    branch = ChatSession(
        id=str(uuid.uuid4()),
        user_id=source.user_id,
        title=f"{source.title or '新对话'} · {'重试' if body.exclusive else '分支'}"[:100],
        model_id=source.model_id,
    )
    db.session.add(branch)
    for item in history:
        db.session.add(ChatMessage(
            id=str(uuid.uuid4()),
            session_id=branch.id,
            role=item.role,
            content=item.content,
            images=item.images,
            files=item.files,
            tool_trace=item.tool_trace,
            reasoning=item.reasoning,
            reasoning_seconds=item.reasoning_seconds,
            reasoning_tokens=item.reasoning_tokens,
            stopped=item.stopped,
            created_at=item.created_at,
        ))
    db.session.commit()
    ai_service.sandbox.copy_workspace(source.id, branch.id)
    return JSONResponse(branch.to_dict(), status_code=201)


@app.get("/api/users/{user_id}/images")
def get_user_images(user_id: str, user: User):
    """获取用户的所有生成图片（只能看自己的）"""
    if user_id != user.id:
        return error("没有权限", 403)
    images = GeneratedImage.query.filter_by(user_id=user_id).order_by(GeneratedImage.created_at.desc()).limit(100).all()
    return [img.to_dict() for img in images]


@app.post("/api/sessions/{session_id}/truncate")
def truncate_messages(session_id: str, user: User, body: TruncateBody | None = None):
    """截断会话消息：删除指定消息及其之后的所有消息"""
    session = _own_session(session_id, user)
    if not session:
        return error("会话不存在", 404)

    message_id = (body or TruncateBody()).message_id
    if not message_id:
        return error("缺少 message_id", 400)

    target = ChatMessage.query.get(message_id)
    if not target or target.session_id != session_id:
        return error("消息不存在", 404)

    ChatMessage.query.filter(
        ChatMessage.session_id == session_id,
        ChatMessage.created_at >= target.created_at
    ).delete()
    session.updated_at = datetime.utcnow()
    db.session.commit()
    return {"success": True}


# 图片是直接给模型看的：前端会压到 2048px / 4MB 以内，GIF 原样传，这里兜底
UPLOAD_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_UPLOAD_IMAGE_BYTES = 12 * 1024 * 1024
# 每条消息直接进上下文的图片上限（要更多就作为文件上传，放进沙箱按需看）
MAX_MESSAGE_IMAGES = 8
# 附件不限数量，只防误操作把整个硬盘拖进来
MAX_MESSAGE_FILES = 2000


# 桶里大家都能读的目录（水印图）
_SHARED_FILE_PREFIXES = ("public/",)


def _own_file(url: str, user_id) -> bool:
    """本桶里的文件只认本人的（和公共文件）：交给模型、沙箱之前会签名，不能借别人的地址读到别人的文件"""
    key = storage_service.key_of(url)
    return key is None or key.startswith(f"users/{user_id}/") or key.startswith(_SHARED_FILE_PREFIXES)


def _foreign_files(user_id, *values) -> bool:
    """请求里有没有指向别人文件的地址（正文、历史、工具记录、图片、附件里都算）。
    这些地址之后可能被签名交给模型、中转站、沙箱，借别人的地址就能读到别人的文件，所以整条拒绝。"""
    text = "\n".join(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in values if v)
    return any(
        not (key.startswith(f"users/{user_id}/") or key.startswith(_SHARED_FILE_PREFIXES))
        for key in storage_service.keys_in(text)
    )


def _clean_images(raw: list | None, user_id) -> list[str]:
    """消息里的图片：外部网站的原样保留（模型自己去取），本桶的只认本人的"""
    return [
        u for u in (raw or []) if isinstance(u, str) and u.startswith("http") and _own_file(u, user_id)
    ][:MAX_MESSAGE_IMAGES]


MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024
UPLOAD_IMAGE_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
# 上传地址的有效期：够传完 100MB，又不至于长期可用
UPLOAD_URL_EXPIRES = 1800
_SESSION_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UPLOAD_KEY_RE = re.compile(
    r"^users/(?P<uid>[^/]+)/(?:sessions/[A-Za-z0-9_-]{1,64}/)?"
    r"(?:(?P<image>images/[0-9a-f]{32}\.(?:jpg|png|gif|webp))|uploads/[0-9a-f]{10}/(?P<rel>.+))$"
)


@app.post("/api/upload-url")
def upload_url(user: User, body: UploadUrlBody | None = None):
    """直传 OSS 的第一步：签一个限时 PUT 地址，浏览器拿它把文件直接传进桶，不经过服务器。

    kind=image 是直接给模型看的图片，kind=file 是给沙箱处理的附件；path 是上传文件夹时文件在文件夹里的
    相对路径（如 活动照片/day1/a.jpg），沙箱里按它还原目录结构。存放位置由这里定，PUT 时必须带返回的
    content_type。传完调 /api/upload-done 核对。
    """
    if _empty(body):
        return error("请求体不能为空", 400)
    if not storage_service.available:
        return error("存储未配置", 500)
    kind = body.kind if body.kind in ("image", "file") else None
    if not kind:
        return error("kind 只能是 image 或 file", 400)
    size = body.size if isinstance(body.size, int) and body.size >= 0 else None
    if size is None:
        return error("缺少文件大小", 400)
    session = body.session_id if body.session_id and _SESSION_SEGMENT_RE.match(body.session_id) else None
    folder = f"users/{user.id}/sessions/{session}" if session else f"users/{user.id}"

    if kind == "image":
        mime = (body.mime or "").strip().lower()
        if mime not in UPLOAD_IMAGE_TYPES:
            return error("只支持 JPG、PNG、GIF、WebP 图片", 400)
        if size > MAX_UPLOAD_IMAGE_BYTES:
            return error("图片超过 12MB", 413)
        key = f"{folder}/images/{uuid.uuid4().hex}{UPLOAD_IMAGE_EXT[mime]}"
    else:
        name = safe_filename(body.name or "")
        if not name:
            return error("文件名无效", 400)
        if size > MAX_UPLOAD_FILE_BYTES:
            return error("文件超过 100MB", 413)
        rel = safe_relpath(body.path or "") or name
        mime = (body.mime or "").strip()[:120] or guess_mime(name)
        if not session:
            folder = f"users/{user.id}/sessions/unsorted"
        key = f"{folder}/uploads/{uuid.uuid4().hex[:10]}/{rel}"

    put_url = storage_service.presign("PUT", key, expires=UPLOAD_URL_EXPIRES, content_type=mime)
    if not put_url:
        return error("无法开始上传，请稍后再试", 500)
    return {"upload_url": put_url, "key": key, "content_type": mime, "expires_in": UPLOAD_URL_EXPIRES}


@app.post("/api/upload-done")
def upload_done(user: User, body: UploadDoneBody | None = None):
    """直传 OSS 的第二步：确认对象已经在桶里，核对大小。

    签名只约束了存放位置和 Content-Type，管不住大小，所以超限的在这里作废。
    图片返回 {url}，附件返回 {name, path?, url, size, mime}。
    """
    key = (body.key if body else None) or ""
    match = _UPLOAD_KEY_RE.match(key)
    if not match or match.group("uid") != str(user.id) or ".." in key.split("/"):
        return error("上传凭据无效，请重新上传", 400)
    head = storage_service.head(key)
    if head is None:
        return error("文件还没有传完", 409)
    size, mime = head
    limit = MAX_UPLOAD_IMAGE_BYTES if match.group("image") else MAX_UPLOAD_FILE_BYTES
    if size > limit:
        storage_service.delete_object(key)
        return error("图片超过 12MB" if match.group("image") else "文件超过 100MB", 413)
    url = f"{storage_service.public_url}/{quote(key)}"
    if match.group("image"):
        return {"url": url}
    rel = match.group("rel")
    name = rel.rsplit("/", 1)[-1]
    result = {"name": name, "url": url, "size": size, "mime": mime or guess_mime(name)}
    if rel != name:
        result["path"] = rel
    return result


# 桶是私有的：文件的固定地址是这里，登录了、是自己的文件才跳转到 OSS 的限时地址，文件内容不经过服务器
# 跳转本身让浏览器缓存半小时：签名按整点取整，半小时里签出来的地址不变，图片缓存照样命中
FILE_REDIRECT_MAX_AGE = 1800


@app.api_route("/api/f/{key:path}", methods=["GET", "HEAD"])
def open_file(user: User, key: str, request: Request):
    """本桶文件的固定地址。图片处理参数（x-oss-process，如水印、模糊）一起签进跳转地址。"""
    if ".." in key.split("/") or not (key.startswith(f"users/{user.id}/") or key.startswith(_SHARED_FILE_PREFIXES)):
        return error("文件不存在", 404)
    url = storage_service.sign_key(key, request.query_params.get("x-oss-process") or None)
    if not url:
        return error("存储未配置", 500)
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": f"private, max-age={FILE_REDIRECT_MAX_AGE}"})


def _clean_attachments(raw: list | None, user_id) -> list[dict]:
    """只收本桶里的附件地址，字段收窄到前端需要的几个。"""
    cleaned = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        name = safe_filename(item.get("name") or "")
        if not name or storage_service.key_of(url) is None or not _own_file(url, user_id):
            continue
        entry = {
            "name": name,
            "url": url,
            "size": int(item.get("size") or 0),
            "mime": str(item.get("mime") or guess_mime(name))[:120],
        }
        rel = safe_relpath(item.get("path") or "")
        if rel and rel != name:
            entry["path"] = rel
        cleaned.append(entry)
    return cleaned[:MAX_MESSAGE_FILES]


# ============ ASR APIs ============

@app.post("/api/asr/transcribe")
def transcribe_audio(user: User, audio: UploadFile | None = File(default=None)):
    """上传音频并执行语音转写。"""
    if audio is None:
        return error("缺少 audio 文件", 400)

    audio_bytes = audio.file.read()
    if not audio_bytes:
        return error("音频内容不能为空", 400)

    suffix = Path(audio.filename or "").suffix.lower() or f".{asr_service.audio_format}"
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            temp_file.write(audio_bytes)
            temp_path = temp_file.name
        return asr_service.transcribe_file(temp_path)
    except ASRServiceError as exc:
        return error(str(exc), 503)
    except Exception as exc:
        print(f"[ASR] 转写失败: {type(exc).__name__}: {exc}")
        return error("语音转写失败", 500)
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.post("/api/asr/sessions")
def create_realtime_asr_session(user: User):
    """创建实时 ASR 会话。"""
    try:
        session = asr_session_manager.create()
        return JSONResponse({
            "session_id": session.id,
            "sample_rate": asr_service.sample_rate,
            "format": "pcm",
        }, status_code=201)
    except ASRServiceError as exc:
        return error(str(exc), 503)
    except Exception as exc:
        print(f"[ASR] 创建实时会话失败: {type(exc).__name__}: {exc}")
        return error("创建实时语音会话失败", 500)


@app.post("/api/asr/sessions/{session_id}/audio")
def push_realtime_asr_audio(
    session_id: str,
    audio: bytes = Body(default=b"", media_type="application/octet-stream"),
):
    """向实时 ASR 会话发送 PCM 音频分片（请求体是原始字节）。"""
    session = asr_session_manager.get(session_id)
    if not session:
        return error("语音会话不存在", 404)
    if not audio:
        return error("音频分片不能为空", 400)

    try:
        session.push_audio(audio)
        return {"ok": True}
    except ASRServiceError as exc:
        return error(str(exc), 409)
    except Exception as exc:
        print(f"[ASR] 推送音频失败: {type(exc).__name__}: {exc}")
        return error("推送音频失败", 500)


@app.post("/api/asr/sessions/{session_id}/stop")
def stop_realtime_asr_session(session_id: str):
    """结束实时 ASR 会话。"""
    session = asr_session_manager.get(session_id)
    if not session:
        return error("语音会话不存在", 404)

    session.request_stop()
    return {"ok": True, "text": session.text}


@app.post("/api/asr/sessions/{session_id}/cancel")
def cancel_realtime_asr_session(session_id: str):
    """立即截断并关闭实时 ASR 会话。"""
    session = asr_session_manager.get(session_id)
    if not session:
        return error("语音会话不存在", 404)

    text_so_far = session.text
    asr_session_manager.cancel(session_id)
    return {"ok": True, "text": text_so_far}


@app.get("/api/asr/sessions/{session_id}/stream")
def stream_realtime_asr_session(session_id: str, history: str = "1"):
    """SSE 订阅实时 ASR 文本更新。"""
    session = asr_session_manager.get(session_id)
    if not session:
        return error("语音会话不存在", 404)

    q = session.subscribe(include_history=history == "1")

    async def generate():
        try:
            async for event in poll_queue(q, heartbeat=15.0):
                if event is HEARTBEAT:
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") in {"complete", "error"}:
                    break
        finally:
            session.unsubscribe(q)
            if session.done_event.is_set():
                asr_session_manager.close(session_id)

    return sse_response(generate())


@app.post("/api/sessions/{session_id}/messages")
def add_message(session_id: str, user: User, body: AddMessageBody | None = None):
    """添加消息到会话"""
    print(f"[API] 收到添加消息请求: session_id={session_id}")
    session = _own_session(session_id, user)
    if not session:
        print(f"[API] 会话不存在: {session_id}")
        return error("会话不存在", 404)

    body = body or AddMessageBody()
    print(f"[API] 消息数据: role={body.role}, content={(body.content or '')[:50]}...")
    if not body.role:
        return error("缺少 role", 400)
    if _foreign_files(user.id, body.content, body.tool_trace, body.images, body.files):
        return error("消息里有不属于你的文件", 403)

    # images 此时已经是 S3 URL 列表
    image_urls = _clean_images(body.images, user.id) if body.role == "user" else body.images
    tool_trace = body.tool_trace
    content = body.content
    files = _clean_attachments(body.files, user.id)
    has_content = isinstance(content, str) and bool(content.strip())
    has_images = isinstance(image_urls, list) and len(image_urls) > 0
    has_tool_trace = isinstance(tool_trace, list) and len(tool_trace) > 0

    if not has_content and not has_images and not has_tool_trace and not files:
        return error("消息内容不能为空", 400)

    message = ChatMessage(
        id=body.id or str(uuid.uuid4()),
        session_id=session_id,
        role=body.role,
        content=content if isinstance(content, str) else '',
        images=json.dumps(image_urls) if has_images else None,
        files=json.dumps(files, ensure_ascii=False) if files else None,
        tool_trace=json.dumps(tool_trace, ensure_ascii=False) if has_tool_trace else None,
        reasoning=body.reasoning or None,
        reasoning_seconds=body.reasoning_seconds,
        reasoning_tokens=body.reasoning_tokens,
    )
    db.session.add(message)
    session.updated_at = datetime.utcnow()
    db.session.commit()
    print(f"[API] 消息保存成功: {message.id}")
    return JSONResponse(message.to_dict(), status_code=201)


# ============ Chat APIs ============

def _chat_kwargs(body: ChatBody, user: lockauth.AuthUser) -> dict:
    return {
        "model_id": body.model_id or body.ai_role or ai_service.get_default_model_id(),
        "user_id": user.id,
        "auth": user,
        "session_id": body.session_id,
        "thinking": body.thinking,
        "reasoning_effort": body.reasoning_effort,
        "current_message_id": body.current_message_id,
        "files": _clean_attachments(body.files, user.id),
        "action": body.action if body.session_id else None,
    }


@app.post("/api/chat")
def chat(user: User, body: ChatBody | None = None):
    """POST /api/chat (非流式，保留兼容)"""
    if _empty(body):
        return error("请求体不能为空", 400, code="INVALID_REQUEST")
    if not body.message or not body.message.strip():
        return error("消息内容不能为空", 400, code="INVALID_REQUEST")
    if body.session_id and not _own_session(body.session_id, user):
        return error("会话不存在", 404)
    if _foreign_files(user.id, body.message, body.history, body.images, body.files):
        return error("消息里有不属于你的文件", 403)

    result = ""
    for chunk in ai_service.chat_stream(
        body.message,
        body.history or [],
        images=_clean_images(body.images, user.id),
        **_chat_kwargs(body, user),
    ):
        if chunk["type"] == "error":
            return error(chunk["message"], 500)
        if chunk["type"] == "content_delta":
            result += chunk["delta"]
    return {"message": result}


async def _chat_sse(upstream):
    """上游事件转 SSE。每 10 秒没有事件就发一行注释做心跳，
    防止反向代理（nginx / Cloudflare）在长等待（比如高清出图）期间断开连接。"""
    async for item in iterate_in_thread(upstream, heartbeat=10.0):
        if item is HEARTBEAT:
            yield ": keepalive\n\n"
            continue
        if isinstance(item, StreamFailed):
            item = {"type": "error", "message": f"内部异常: {type(item.exc).__name__}: {item.exc}"}
        yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


async def _run_sse(run, *, resume: bool = False, notice: str | None = None):
    """转发一轮后台回答的事件。断开只是少一个观众，回答继续（见 services/runs.py）。"""
    if notice:
        yield f"data: {json.dumps({'type': 'notice', 'message': notice}, ensure_ascii=False)}\n\n"
    async for item in runs.follow(run, resume=resume):
        if item is RUNS_HEARTBEAT:
            yield ": keepalive\n\n"
            continue
        yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@app.post("/api/chat/stream")
def chat_stream(user: User, body: ChatBody | None = None):
    """POST /api/chat/stream (流式 SSE)。有会话的回答在后台跑，关掉页面也会做完。"""
    if _empty(body):
        return error("请求体不能为空", 400)
    if not body.message or not body.message.strip():
        return error("消息内容不能为空", 400)
    session = _own_session(body.session_id, user)
    if body.session_id and not session:
        return error("会话不存在", 404)
    if _foreign_files(user.id, body.message, body.history, body.images, body.files):
        return error("消息里有不属于你的文件", 403)

    def work(run=None):
        return ai_service.chat_stream(
            body.message,
            body.history or [],
            images=_clean_images(body.images, user.id),
            control=run,
            **_chat_kwargs(body, user),
        )

    if not session:
        return sse_response(_chat_sse(work()))

    try:
        run, evicted = runs.start(
            session_id=session.id, user_id=user.id, title=session.title or "", work=work, evict=body.evict,
        )
    except RunLimit as exc:
        return error(exc.message, 429)
    notice = None
    if evicted:
        notice = f"「{evicted.title or '新对话'}」已停下，做好的部分和工作区都保存了，回到那段对话发「继续」就能接着做"
    return sse_response(_run_sse(run, notice=notice))


@app.get("/api/chat/runs")
def running_chats(user: User):
    """这个用户正在后台回答的会话（跑得最久的在前），以及同时回答的上限"""
    user_id = user.id
    return {
        "limit": RUNS_PER_USER,
        "runs": [
            {"session_id": r.session_id, "title": r.title, "started_at": int(r.started_at * 1000)}
            for r in runs.running(user_id)
        ],
    }


@app.get("/api/chat/runs/{session_id}/events")
def resume_chat(session_id: str, user: User):
    """回到正在回答的会话：先重放已有的事件，再接着推实时的"""
    run = runs.get(session_id) if _own_session(session_id, user) else None
    if not run:
        return error("这段对话现在没有在回答", 404)
    return sse_response(_run_sse(run, resume=True))


@app.post("/api/chat/runs/{session_id}/stop")
def stop_chat(session_id: str, user: User, body: StopRunBody | None = None):
    """停止正在回答的会话。discard=True 时连已写的部分也不保存（重新生成、编辑前用）"""
    if not _own_session(session_id, user):
        return {"stopped": False}
    reason = "discard" if body and body.discard else "user"
    return {"stopped": runs.stop(session_id, reason)}


NOTE_MAX_CHARS = 8000


@app.post("/api/chat/runs/{session_id}/notes")
def add_note(session_id: str, user: User, body: NoteBody | None = None):
    """回答进行中直接发的补充：不打断，等回答在两次调用模型之间送达（services/ai.py 的 _deliver_notes）。
    这一轮已经在收尾时回 409，前端改成按新消息发"""
    text = (body.text if body else "").strip()
    if not text:
        return error("补充内容不能为空", 400)
    if len(text) > NOTE_MAX_CHARS:
        return error(f"补充太长了，超过 {NOTE_MAX_CHARS} 字就当新消息发", 413)
    run = runs.get(session_id) if _own_session(session_id, user) else None
    note = run.add_note(text) if run and run.active else None
    if not note:
        return error("这段对话的回答已经在收尾了", 409, code="RUN_CLOSED")
    return {"id": note["id"]}


@app.delete("/api/chat/runs/{session_id}/notes/{note_id}")
def withdraw_note(session_id: str, note_id: str, user: User):
    """撤回还没送达的补充；已经送达的撤不回"""
    run = runs.get(session_id) if _own_session(session_id, user) else None
    return {"withdrawn": bool(run and run.withdraw_note(note_id))}


@app.post("/api/chat/suggestions")
def chat_suggestions(user: User, body: SuggestionsBody | None = None):
    """根据最后一轮问答生成 3 条追问建议（走免费的小模型，失败时返回空列表）"""
    body = body or SuggestionsBody()
    if not (body.user_message or "").strip() or not (body.assistant_message or "").strip():
        return {"suggestions": []}
    return {"suggestions": ai_service.suggest_followups(body.user_message, body.assistant_message)}


@app.get("/health")
def health():
    """Health check endpoint"""
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 5003))
    reload = os.environ.get("DEV_RELOAD", os.environ.get("FLASK_DEBUG", "false")).lower() == "true"
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=reload)
