"""登录：LockAuth 是 OIDC 提供方，LockAI 是它的机密客户端（client id `lockai`，密钥是 LockAuth 给的服务密钥）。

整个授权码流程（PKCE、state、nonce、ID 令牌校验）在后端完成，浏览器里不出现 LockAuth 的令牌：
1. 前端跳到 /api/auth/login，后端 302 到 LockAuth；
2. LockAuth 跳回 /api/auth/callback，后端用授权码换令牌、校验 ID 令牌，建一条登录会话（auth_sessions），
   给浏览器发 HttpOnly 的 `lockai_session` cookie，再跳回前端；
3. 之后每个请求凭 cookie 认人（current_user）。

会话里存着 LockAuth 的访问令牌和续期令牌（加密存储）：
- 访问令牌 1 小时过期，过期后下一次请求自动续期；续期失败（改密码、停用、在 LockAuth 退出这台设备）会话就结束，
  所以这些操作最多 1 小时后在 LockAI 生效；
- 代用户调别的服务（LockCloud）时，用访问令牌按 RFC 8693 换一张发给对方的令牌（token_for），不原样转发。

接口说明见 LockAuth 的 INTEGRATION.md（接入时放在 lockai/ 根目录）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request

from database import db
from models import AuthSession

ISSUER = os.getenv("LOCKAUTH_ISSUER", "https://auth.funk-and.love").rstrip("/")
CLIENT_ID = "lockai"
SCOPE = "openid profile email offline_access"
COOKIE = "lockai_session"
SESSION_DAYS = 90            # 和 LockAuth 一串续期令牌的最长寿命一致
REFRESH_EARLY = 60           # 访问令牌还剩这么多秒就提前续
SEEN_EVERY = 300             # 最近活跃时间多久写一次库
EXCHANGE_EARLY = 60

# 后端的公开地址 → 前端地址。登录回调地址从请求推出来（线上 nginx 带 Host 和 X-Forwarded-Proto），
# 只认这里列的，防止被人用伪造的 Host 把回调引到别处。回调地址要在 LockAuth 后台「回跳地址」里登记
SITES = {
    "https://ai.funk-and.love": "https://ai.funk-and.love",
    "http://localhost:5000": "http://localhost:3001",
    "http://127.0.0.1:5000": "http://127.0.0.1:3001",
}


def client_secret() -> str:
    return os.getenv("LOCKAUTH_SERVICE_KEY", "").strip()


def _session_secret() -> str:
    secret = os.getenv("LOCKAI_SESSION_SECRET", "").strip()
    if not secret:
        raise RuntimeError("backend/.env 缺少 LOCKAI_SESSION_SECRET")
    return secret


def middleware_secret() -> str:
    """登录跳转期间存 state / nonce / PKCE 的签名 cookie 用的密钥（和加密令牌的分开派生）"""
    return hashlib.sha256(f"oauth-state|{_session_secret()}".encode()).hexdigest()


def _fernet() -> Fernet:
    key = hashlib.sha256(f"token-at-rest|{_session_secret()}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _seal(value: str | None) -> str | None:
    return _fernet().encrypt(value.encode()).decode() if value else None


def _open(value: str | None) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


def _hash(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()


# ---------------------------------------------------------------- 地址

def public_base(request: Request) -> str | None:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("host") or request.url.netloc).strip()
    base = f"{proto}://{host}"
    return base if base in SITES else None


def safe_next(value: str | None) -> str:
    """登录后回到的前端路径：只收站内路径，防开放跳转"""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/chat"
    return value


# ---------------------------------------------------------------- 发现文档

_metadata: dict[str, Any] = {}
_metadata_at = 0.0


def metadata() -> dict[str, Any]:
    global _metadata, _metadata_at
    if _metadata and time.time() - _metadata_at < 3600:
        return _metadata
    response = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10.0)
    response.raise_for_status()
    _metadata, _metadata_at = response.json(), time.time()
    return _metadata


def _token_request(data: dict[str, str]) -> httpx.Response:
    return httpx.post(metadata()["token_endpoint"], data=data, auth=(CLIENT_ID, client_secret()), timeout=15.0)


# ---------------------------------------------------------------- 会话

@dataclass(frozen=True)
class AuthUser:
    id: str
    name: str = ""
    email: str = ""
    picture: str = ""
    is_admin: bool = False
    session_id: str = ""

    def profile(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "email": self.email, "avatarUrl": self.picture or None,
                "isAdmin": self.is_admin}

    def token_for(self, audience: str) -> str:
        """代这个用户调别的服务用的令牌（发给 audience）；拿不到返回空串"""
        return token_for(self.session_id, audience)


def _user_of(row: AuthSession) -> AuthUser:
    return AuthUser(id=row.user_id, name=row.name or "", email=row.email or "", picture=row.picture or "",
                    is_admin=bool(row.is_admin), session_id=row.id)


def create_session(token: dict[str, Any], claims: dict[str, Any], request: Request) -> str:
    """登录成功：建会话，返回要放进 cookie 的随机串（库里只存它的哈希）"""
    cookie = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    forwarded = request.headers.get("x-forwarded-for", "")
    row = AuthSession(
        id=_hash(cookie),
        user_id=str(claims["sub"]),
        name=str(claims.get("name") or "")[:100],
        email=str(claims.get("email") or "")[:200],
        picture=str(claims.get("picture") or "")[:500] or None,
        is_admin=bool(claims.get("is_admin")),
        lockauth_sid=str(claims.get("sid") or "")[:100] or None,
        access_token=_seal(token.get("access_token")),
        refresh_token=_seal(token.get("refresh_token")),
        access_expires_at=now + timedelta(seconds=int(token.get("expires_in") or 3600)),
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(days=SESSION_DAYS),
        ip=(forwarded.split(",")[0].strip() or (request.client.host if request.client else ""))[:64] or None,
        user_agent=(request.headers.get("user-agent") or "")[:300] or None,
    )
    db.session.add(row)
    db.session.commit()
    return cookie


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        if len(_locks) > 5000:
            _locks.clear()
        return _locks.setdefault(session_id, threading.Lock())


def _refresh(row: AuthSession) -> bool:
    """访问令牌快过期就续；续期令牌失效（invalid_grant）时结束会话并返回 False。
    LockAuth 暂时连不上时保留会话（LockAI 自己的登录态不受影响，只是暂时调不了别的服务）"""
    if row.access_expires_at and row.access_expires_at > datetime.utcnow() + timedelta(seconds=REFRESH_EARLY):
        return True
    with _lock(row.id):
        db.session.refresh(row)  # 别的请求可能刚续过（续期令牌每次轮换，不能用旧的再续一次）
        if row.access_expires_at and row.access_expires_at > datetime.utcnow() + timedelta(seconds=REFRESH_EARLY):
            return True
        refresh_token = _open(row.refresh_token)
        if not refresh_token:
            return _end(row)
        try:
            response = _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
            data = response.json()
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            print(f"[Auth] 续期请求失败，会话保留: {type(exc).__name__}: {exc}")
            return True
        if response.status_code != 200 or not data.get("access_token"):
            if data.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
                print(f"[Auth] 续期被拒（{data.get('error')}），结束会话 user={row.user_id}")
                return _end(row)
            print(f"[Auth] 续期失败 HTTP {response.status_code}，会话保留")
            return True
        row.access_token = _seal(data["access_token"])
        if data.get("refresh_token"):
            row.refresh_token = _seal(data["refresh_token"])
        row.access_expires_at = datetime.utcnow() + timedelta(seconds=int(data.get("expires_in") or 3600))
        row.exchanged = None
        _sync_profile(row, data["access_token"])
        db.session.commit()
        return True


def _sync_profile(row: AuthSession, access_token: str) -> None:
    """续期时顺带同步名字、头像（用户可能在 LockAuth 改过）；拿不到就沿用旧的"""
    endpoint = metadata().get("userinfo_endpoint")
    if not endpoint:
        return
    try:
        response = httpx.get(endpoint, headers={"Authorization": f"Bearer {access_token}"}, timeout=10.0)
        info = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        print(f"[Auth] 同步资料失败: {type(exc).__name__}: {exc}")
        return
    if not isinstance(info, dict) or str(info.get("sub")) != row.user_id:
        return
    row.name = str(info.get("name") or row.name or "")[:100]
    row.email = str(info.get("email") or row.email or "")[:200]
    row.picture = str(info.get("picture") or "")[:500] or None
    row.is_admin = bool(info.get("is_admin"))


def _end(row: AuthSession) -> bool:
    db.session.delete(row)
    db.session.commit()
    return False


def session_user(cookie: str | None) -> AuthUser | None:
    if not cookie:
        return None
    row = db.session.get(AuthSession, _hash(cookie))
    now = datetime.utcnow()
    if not row:
        return None
    if row.expires_at and row.expires_at <= now:
        _end(row)
        return None
    if not _refresh(row):
        return None
    if not row.last_seen_at or (now - row.last_seen_at).total_seconds() > SEEN_EVERY:
        row.last_seen_at = now
        db.session.commit()
    return _user_of(row)


def current_user(request: Request) -> AuthUser:
    """凭 `lockai_session` cookie 认人；没登录或会话已结束回 401"""
    user = session_user(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "请先登录", headers={"WWW-Authenticate": 'Bearer realm="LockAI"'})
    return user


def end_session(cookie: str | None) -> None:
    """退出：作废 LockAuth 发给这个会话的续期令牌，删掉会话"""
    row = db.session.get(AuthSession, _hash(cookie)) if cookie else None
    if not row:
        return
    refresh_token = _open(row.refresh_token)
    if refresh_token:
        try:
            httpx.post(metadata()["revocation_endpoint"], data={"token": refresh_token, "token_type_hint": "refresh_token"},
                       auth=(CLIENT_ID, client_secret()), timeout=10.0)
        except (httpx.HTTPError, KeyError) as exc:
            print(f"[Auth] 作废续期令牌失败: {type(exc).__name__}: {exc}")
    _end(row)


# ---------------------------------------------------------------- 换令牌

def token_for(session_id: str, audience: str) -> str:
    """RFC 8693：用这个会话的访问令牌换一张发给 audience 的令牌（带 act=lockai），缓存到快过期"""
    row = db.session.get(AuthSession, session_id) if session_id else None
    if not row or not _refresh(row):
        return ""
    cache = json.loads(_open(row.exchanged) or "{}")
    hit = cache.get(audience)
    if hit and hit.get("exp", 0) > time.time() + EXCHANGE_EARLY:
        return hit["token"]
    try:
        response = _token_request({
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": _open(row.access_token),
            "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "audience": audience,
        })
        data = response.json()
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        print(f"[Auth] 换令牌失败（{audience}）: {type(exc).__name__}: {exc}")
        return ""
    if response.status_code != 200 or not data.get("access_token"):
        print(f"[Auth] 换令牌被拒（{audience}）: HTTP {response.status_code} {data.get('error')} {data.get('error_description') or ''}")
        return ""
    cache[audience] = {"token": data["access_token"], "exp": time.time() + int(data.get("expires_in") or 300)}
    row.exchanged = _seal(json.dumps(cache))
    db.session.commit()
    return data["access_token"]
