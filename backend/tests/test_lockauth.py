"""LockAuth 登录（OIDC 授权码 + PKCE，在后端完成）和 LockAI 自己的登录会话。

走真的 Authlib 流程，不连网：自己生成一把 RSA 钥签 ID 令牌，LockAuth 的令牌端点用 httpx.MockTransport 扮演，
它会核对 PKCE（code_verifier 对得上 code_challenge）和客户端认证（Basic lockai:服务密钥）。
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import os
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from authlib.jose import JsonWebKey, jwt
from fastapi.testclient import TestClient

ISSUER = "https://auth.funk-and.love"
SECRET = "svc-key-for-tests"
KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "test-kid"})
METADATA = {
    "issuer": ISSUER,
    "authorization_endpoint": f"{ISSUER}/api/oauth/authorize",
    "token_endpoint": f"{ISSUER}/api/oauth/token",
    "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
    "revocation_endpoint": f"{ISSUER}/api/oauth/revoke",
    "userinfo_endpoint": f"{ISSUER}/api/oauth/userinfo",
    "id_token_signing_alg_values_supported": ["RS256"],
    "_loaded_at": time.time(),
    "jwks": {"keys": [KEY.as_dict(is_private=False)]},
}


class FakeLockAuth:
    """扮演 LockAuth 的令牌端点：授权码换令牌（核对 PKCE）、续期（每次轮换）、换令牌、作废"""

    def __init__(self):
        self.codes: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.refresh_valid = {"rt-1"}
        self.reject_refresh = False

    def issue_code(self, query: dict) -> str:
        code = f"code-{len(self.codes)}"
        self.codes[code] = query
        return code

    def id_token(self, nonce: str, sub: str = "42") -> str:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "lockai", "sub": sub, "iat": now, "exp": now + 300, "nonce": nonce,
                  "name": "小福", "email": "fu@example.com", "picture": "https://img/fu.png", "is_admin": False, "sid": "ls-1"}
        return jwt.encode({"alg": "RS256", "kid": "test-kid"}, claims, KEY).decode()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/userinfo"):
            ok = request.headers.get("authorization", "").startswith("Bearer at-")
            return httpx.Response(200, json={"sub": "42", "name": "小福（新名字）", "email": "fu@example.com",
                                             "picture": "https://img/fu-new.png"}) if ok else httpx.Response(401)
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append({"url": str(request.url), **form})
        basic = base64.b64encode(f"lockai:{SECRET}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {basic}":
            return httpx.Response(401, json={"error": "invalid_client"})
        if request.url.path.endswith("/revoke"):
            self.refresh_valid.discard(form.get("token"))
            return httpx.Response(200, json={})
        grant = form.get("grant_type")
        if grant == "authorization_code":
            query = self.codes.pop(form.get("code"), None)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
            if not query or challenge != query["code_challenge"] or form.get("redirect_uri") != query["redirect_uri"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at-1", "token_type": "Bearer", "expires_in": 3600,
                                             "refresh_token": "rt-1", "id_token": self.id_token(query["nonce"]),
                                             "scope": query["scope"]})
        if grant == "refresh_token":
            token = form.get("refresh_token")
            if self.reject_refresh or token not in self.refresh_valid:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refresh_valid.discard(token)
            new = f"rt-{len(self.calls)}"
            self.refresh_valid.add(new)
            return httpx.Response(200, json={"access_token": f"at-{len(self.calls)}", "expires_in": 3600, "refresh_token": new})
        if grant == "urn:ietf:params:oauth:grant-type:token-exchange":
            return httpx.Response(200, json={"access_token": f"x-{form['audience']}-{form['subject_token']}", "expires_in": 600,
                                             "issued_token_type": "urn:ietf:params:oauth:token-type:access_token"})
        return httpx.Response(400, json={"error": "unsupported_grant_type"})


@pytest.fixture
def lockauth_server():
    return FakeLockAuth()


@pytest.fixture
def app_module(monkeypatch, lockauth_server):
    db_path = os.path.join(tempfile.mkdtemp(prefix="lockai_auth_"), "auth.db")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + db_path.replace("\\", "/"))
    monkeypatch.setenv("LOCKAUTH_SERVICE_KEY", SECRET)
    for name in ("app", "asgi", "dev_routes"):
        sys.modules.pop(name, None)
    module = importlib.import_module("app")
    client_app = module.oauth.lockauth
    client_app.server_metadata.update(METADATA)
    client_app.client_kwargs["transport"] = httpx.MockTransport(lockauth_server.handle)
    from services import lockauth
    sync = httpx.Client(transport=httpx.MockTransport(lockauth_server.handle))
    monkeypatch.setattr(lockauth, "metadata", lambda: METADATA)
    monkeypatch.setattr(lockauth, "_token_request", lambda data: sync.post(
        METADATA["token_endpoint"], data=data, auth=(lockauth.CLIENT_ID, SECRET)))
    monkeypatch.setattr(lockauth.httpx, "post", lambda url, **kw: sync.post(url, **kw))
    monkeypatch.setattr(lockauth.httpx, "get", lambda url, **kw: sync.get(url, **kw))
    yield module
    sys.modules.pop("app", None)


@pytest.fixture
def client(app_module):
    return TestClient(app_module.app, base_url="http://localhost:5000", follow_redirects=False)


def _login(client, lockauth_server, next_path="/chat"):
    start = client.get("/api/auth/login", params={"next": next_path})
    assert start.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlparse(start.headers["location"]).query).items()}
    code = lockauth_server.issue_code(query)
    return query, client.get("/api/auth/callback", params={"code": code, "state": query["state"], "iss": ISSUER})


def _db(app_module):
    from database import db
    from models import AuthSession
    return db, AuthSession


def test_login_redirect_uses_pkce_state_nonce_and_offline_access(client, lockauth_server):
    start = client.get("/api/auth/login", params={"next": "/desktop/authorize?id=abc"})
    url = urlparse(start.headers["location"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == METADATA["authorization_endpoint"]
    assert query["client_id"] == "lockai" and query["response_type"] == "code"
    assert query["redirect_uri"] == "http://localhost:5000/api/auth/callback"
    assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) >= 43
    assert query["state"] and query["nonce"]
    assert set(query["scope"].split()) == {"openid", "profile", "email", "offline_access"}


def test_oauth_state_cookie_is_secure_only_over_https(app_module, client):
    """登录跳转用的临时 cookie：线上（nginx 转来的 https）带 Secure，本机 http 开发不带"""
    prod = TestClient(app_module.app, base_url="http://ai.funk-and.love", follow_redirects=False)
    start = prod.get("/api/auth/login", headers={"X-Forwarded-Proto": "https"})
    assert start.status_code == 302
    assert "redirect_uri=https%3A%2F%2Fai.funk-and.love%2Fapi%2Fauth%2Fcallback" in start.headers["location"]
    cookie = start.headers["set-cookie"]
    assert cookie.startswith("lockai_oauth=") and "secure" in cookie.lower()
    local = client.get("/api/auth/login")
    assert "secure" not in local.headers["set-cookie"].lower()


def test_unknown_host_cannot_start_login(app_module):
    evil = TestClient(app_module.app, base_url="http://evil.example", follow_redirects=False)
    assert evil.get("/api/auth/login").status_code == 400


def test_callback_creates_session_and_cookie(client, lockauth_server, app_module):
    _, done = _login(client, lockauth_server, "/desktop/authorize?id=abc")
    assert done.status_code == 302
    assert done.headers["location"] == "http://localhost:3001/desktop/authorize?id=abc"
    cookie = done.headers["set-cookie"]
    assert "lockai_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    me = client.get("/api/auth/me").json()["user"]
    assert me == {"id": "42", "name": "小福", "email": "fu@example.com", "avatarUrl": "https://img/fu.png", "isAdmin": False}
    db, AuthSession = _db(app_module)
    with db.scope():
        row = AuthSession.query.one()
        # 库里只有 cookie 的哈希，令牌是加密的
        assert row.id != client.cookies.get("lockai_session") and len(row.id) == 64
        assert "at-1" not in (row.access_token or "") and "rt-1" not in (row.refresh_token or "")
    # 用这个会话的身份照常用 LockAI
    assert client.post("/api/sessions", json={}).json()["user_id"] == "42"


def test_callback_rejects_wrong_state_iss_and_pkce(client, lockauth_server):
    query, _ = _login(client, lockauth_server)
    client.cookies.clear()
    start = client.get("/api/auth/login")
    query = {k: v[0] for k, v in parse_qs(urlparse(start.headers["location"]).query).items()}
    code = lockauth_server.issue_code(query)
    wrong_iss = client.get("/api/auth/callback", params={"code": code, "state": query["state"], "iss": "https://evil.example"})
    assert wrong_iss.headers["location"].endswith("/?auth_error=1")
    wrong_state = client.get("/api/auth/callback", params={"code": code, "state": "nope", "iss": ISSUER})
    assert wrong_state.headers["location"].endswith("/?auth_error=1")
    # 授权码被别人截走、拿自己的 code_verifier 来换：LockAuth 那边 PKCE 对不上
    lockauth_server.codes[code]["code_challenge"] = "x" * 43
    stolen = client.get("/api/auth/callback", params={"code": code, "state": query["state"], "iss": ISSUER})
    assert stolen.headers["location"].endswith("/?auth_error=1")
    assert client.get("/api/auth/me").status_code == 401


def test_open_redirect_is_blocked(client, lockauth_server):
    _, done = _login(client, lockauth_server, "//evil.example/x")
    assert done.headers["location"] == "http://localhost:3001/chat"


def _expire_access(app_module):
    db, AuthSession = _db(app_module)
    with db.scope():
        row = AuthSession.query.one()
        row.access_expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()


def test_expired_access_token_is_refreshed_and_rotated(client, lockauth_server, app_module):
    _login(client, lockauth_server)
    _expire_access(app_module)
    assert client.get("/api/auth/me").status_code == 200
    refresh = [c for c in lockauth_server.calls if c.get("grant_type") == "refresh_token"]
    assert len(refresh) == 1 and refresh[0]["refresh_token"] == "rt-1"
    assert "rt-1" not in lockauth_server.refresh_valid  # 旧的作废，新的存下了
    # 续期时顺带同步了在 LockAuth 改过的名字和头像
    me = client.get("/api/auth/me").json()["user"]
    assert me["name"] == "小福（新名字）" and me["avatarUrl"] == "https://img/fu-new.png"
    _expire_access(app_module)
    assert client.get("/api/auth/me").status_code == 200
    second = [c for c in lockauth_server.calls if c.get("grant_type") == "refresh_token"][-1]
    assert second["refresh_token"] != "rt-1"


def test_refresh_rejected_ends_session(client, lockauth_server, app_module):
    _login(client, lockauth_server)
    _expire_access(app_module)
    lockauth_server.reject_refresh = True  # 改了密码、被停用、在 LockAuth 退出了这台设备
    assert client.get("/api/auth/me").status_code == 401
    db, AuthSession = _db(app_module)
    with db.scope():
        assert AuthSession.query.count() == 0


def test_lockauth_unreachable_keeps_session(client, lockauth_server, app_module, monkeypatch):
    _login(client, lockauth_server)
    _expire_access(app_module)
    from services import lockauth

    def down(data):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(lockauth, "_token_request", down)
    assert client.get("/api/auth/me").status_code == 200


def test_token_exchange_per_audience_is_cached(client, lockauth_server, app_module):
    _login(client, lockauth_server)
    from services import lockauth
    db, AuthSession = _db(app_module)
    with db.scope():
        sid = AuthSession.query.one().id
        assert lockauth.token_for(sid, "lockcloud") == "x-lockcloud-at-1"
        assert lockauth.token_for(sid, "lockcloud") == "x-lockcloud-at-1"
    exchanges = [c for c in lockauth_server.calls if c.get("grant_type", "").endswith("token-exchange")]
    assert len(exchanges) == 1 and exchanges[0]["audience"] == "lockcloud"
    assert exchanges[0]["subject_token_type"] == "urn:ietf:params:oauth:token-type:access_token"


def test_logout_revokes_refresh_token_and_clears_cookie(client, lockauth_server, app_module):
    _login(client, lockauth_server)
    r = client.post("/api/auth/logout")
    assert r.status_code == 200 and 'lockai_session=""' in r.headers["set-cookie"]
    assert "rt-1" not in lockauth_server.refresh_valid
    assert client.get("/api/auth/me").status_code == 401
