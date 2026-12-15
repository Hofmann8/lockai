"""HTTP 契约测试：覆盖前端实际调用的每一条路由。

这套测试只看"前端能观察到的行为"：状态码、JSON 结构、错误信息里的 error 字段、SSE 帧格式、CORS。
框架从 Flask 换到 FastAPI 时，同一套测试必须原样通过，才算行为没变。
不打任何外部服务：聊天、标题、规划对话的上游调用都在这里替换成桩。
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import sys
import tempfile
import types
import uuid

import pytest

from services.storage import StorageService


# ------------------------------------------------------------------
# 夹具：用临时 SQLite 起一个真实 app，并把 Flask / FastAPI 的测试客户端抹平
# ------------------------------------------------------------------

class _Resp:
    def __init__(self, status: int, headers, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


class _Client:
    """同一套调用方式，底下接 Flask test_client 或 Starlette TestClient。

    像登录了的浏览器一样带登录 cookie：请求里出现 user_id 就换成这个人（测试里 cookie 的值就是用户 id，见 app_module），
    之后没写 user_id 的请求沿用上一个人；anonymous=True 不带 cookie。
    """

    def __init__(self, app):
        self._flask = hasattr(app, "test_client")
        self.user = "contract-default"
        if self._flask:
            self._c = app.test_client()
        else:
            from fastapi.testclient import TestClient
            self._c = TestClient(app)

    def call(self, method, path, *, json_body=None, content=None, params=None, headers=None, files=None, data=None,
             anonymous=False, follow_redirects=True):
        headers = dict(headers or {})
        for source in (params, json_body, data):
            if isinstance(source, dict) and source.get("user_id"):
                self.user = str(source["user_id"])
        if not anonymous:
            headers.setdefault("Cookie", f"lockai_session={self.user}")
        if self._flask:
            kwargs = {"method": method, "headers": headers, "query_string": params}
            if json_body is not None:
                kwargs["json"] = json_body
            elif files is not None:
                import io
                kwargs["data"] = {**(data or {}), **{k: (io.BytesIO(v[1]), v[0]) for k, v in files.items()}}
                kwargs["content_type"] = "multipart/form-data"
            elif content is not None:
                kwargs["data"] = content
            r = self._c.open(path, **kwargs)
            return _Resp(r.status_code, r.headers, r.get_data())
        kwargs = {"headers": headers, "params": params, "follow_redirects": follow_redirects}
        if json_body is not None:
            kwargs["json"] = json_body
        elif files is not None:
            kwargs["files"] = files
            if data:
                kwargs["data"] = data
        elif content is not None:
            kwargs["content"] = content
        r = self._c.request(method, path, **kwargs)
        return _Resp(r.status_code, r.headers, r.content)

    def get(self, path, **kw):
        return self.call("GET", path, **kw)

    def post(self, path, **kw):
        return self.call("POST", path, **kw)

    def put(self, path, **kw):
        return self.call("PUT", path, **kw)

    def delete(self, path, **kw):
        return self.call("DELETE", path, **kw)

    def options(self, path, **kw):
        return self.call("OPTIONS", path, **kw)


@pytest.fixture(scope="module")
def app_module():
    db_path = os.path.join(tempfile.mkdtemp(prefix="lockai_contract_"), "contract.db")
    os.environ["DATABASE_URL"] = "sqlite:///" + db_path.replace("\\", "/")
    for name in ("app", "asgi", "dev_routes"):
        sys.modules.pop(name, None)
    from services import lockauth

    def fake_session_user(cookie):
        if not cookie or cookie == "expired":
            return None
        # admin- 开头的是 LockAuth 管理员
        return lockauth.AuthUser(id=cookie, name="测试", session_id=f"s-{cookie}", is_admin=cookie.startswith("admin-"))

    real = lockauth.session_user
    lockauth.session_user = fake_session_user
    module = importlib.import_module("app")
    yield module
    lockauth.session_user = real
    os.environ.pop("DATABASE_URL", None)


@pytest.fixture(scope="module")
def client(app_module):
    return _Client(app_module.app)


def _uid() -> str:
    return f"contract-{uuid.uuid4().hex[:8]}"


def _sse_frames(text: str) -> list[str]:
    return [frame for frame in text.split("\n\n") if frame.strip()]


# ------------------------------------------------------------------
# 基础
# ------------------------------------------------------------------

def test_health(client):
    r = client.get("/health")
    assert r.status == 200
    assert r.json() == {"status": "ok"}


def test_models_lists_visible_chat_models(client):
    r = client.get("/api/models")
    assert r.status == 200
    ids = [m["id"] for m in r.json()["models"]]
    assert ids == ["opus", "astra", "campbell", "scooby"]


def test_user_routes_require_login(client):
    for method, path in (
        ("GET", "/api/usage"), ("GET", "/api/sessions"), ("POST", "/api/sessions"), ("GET", "/api/chat/runs"),
        ("POST", "/api/chat/stream"), ("POST", "/api/chat"), ("POST", "/api/upload-url"), ("POST", "/api/upload-done"),
        ("POST", "/api/settings/watermark"), ("POST", "/api/chat/suggestions"),
    ):
        r = client.call(method, path, json_body={"message": "嗨"}, anonymous=True)
        assert r.status == 401, (method, path)
        assert r.json()["error"] == "请先登录"
        assert r.headers.get("www-authenticate", "").startswith("Bearer")
    expired = client.get("/api/sessions", headers={"Cookie": "lockai_session=expired"})
    assert expired.status == 401


def test_sessions_of_other_users_are_invisible(client, app_module, monkeypatch):
    owner, other = _uid(), _uid()
    sid = client.post("/api/sessions", json_body={"user_id": owner}).json()["id"]
    client.post(f"/api/sessions/{sid}/messages", json_body={"role": "user", "content": "我的"})
    as_other = {"Cookie": f"lockai_session={other}"}
    for method, path in (
        ("GET", f"/api/sessions/{sid}"), ("PUT", f"/api/sessions/{sid}"), ("DELETE", f"/api/sessions/{sid}"),
        ("POST", f"/api/sessions/{sid}/messages"), ("POST", f"/api/sessions/{sid}/truncate"),
        ("POST", f"/api/sessions/{sid}/branch"), ("POST", f"/api/sessions/{sid}/generate-title"),
        ("GET", f"/api/chat/runs/{sid}/events"),
    ):
        r = client.call(method, path, json_body={"role": "user", "content": "x", "message_id": "m"}, headers=as_other)
        assert r.status == 404, (method, path)
    monkeypatch.setattr(app_module.ai_service, "chat_stream", lambda *a, **k: iter(()))
    r = client.post("/api/chat/stream", json_body={"message": "嗨", "session_id": sid}, headers=as_other)
    assert r.status == 404
    assert client.get("/api/sessions", headers=as_other).json() == []
    # 地址里冒充别人的 user_id 不管用：以登录会话为准
    assert client.get("/api/sessions", params={"user_id": owner}, headers=as_other).json() == []
    assert client.get(f"/api/sessions/{sid}", headers={"Cookie": f"lockai_session={owner}"}).status == 200


def test_chat_stream_passes_token_user_to_ai(client, app_module, monkeypatch):
    captured = {}

    def fake_stream(message, history, **kwargs):
        captured.update(kwargs)
        yield {"type": "message_end", "message_id": "a1"}

    monkeypatch.setattr(app_module.ai_service, "chat_stream", fake_stream)
    client.post("/api/chat/stream", json_body={"message": "嗨", "user_id": "someone-else"},
                headers={"Cookie": "lockai_session=real-user"})
    assert captured["user_id"] == "real-user"
    assert captured["auth"].id == "real-user" and captured["auth"].session_id == "s-real-user"


def test_cookie_writes_from_other_sites_are_refused(client):
    r = client.post("/api/sessions", json_body={}, headers={"Origin": "https://evil.example"})
    assert r.status == 403
    ok = client.post("/api/sessions", json_body={}, headers={"Origin": "http://localhost:3001"})
    assert ok.status == 201


def test_me_and_cors_credentials(client):
    r = client.get("/api/auth/me", headers={"Cookie": "lockai_session=me-user"})
    assert r.status == 200 and r.json()["user"]["id"] == "me-user"
    assert client.get("/api/auth/me", anonymous=True).status == 401
    pre = client.options("/api/sessions", headers={"Origin": "http://localhost:3001", "Access-Control-Request-Method": "POST"})
    assert pre.headers.get("access-control-allow-credentials") == "true"


def test_usage_summary_shape(client):
    r = client.get("/api/usage", params={"user_id": _uid()})
    assert r.status == 200
    body = r.json()
    assert {"today", "month", "limits"} <= set(body)
    assert body["today"]["credits"] == 0


def test_watermark_choice_is_recorded(client, app_module):
    uid = _uid()
    assert client.post("/api/settings/watermark", json_body={"user_id": uid}).status == 400
    r = client.post("/api/settings/watermark", json_body={"user_id": uid, "enabled": False},
                    headers={"User-Agent": "contract-test", "X-Forwarded-For": "1.2.3.4, 10.0.0.1"})
    assert r.status == 200 and r.json() == {"enabled": False}
    client.post("/api/settings/watermark", json_body={"user_id": uid, "enabled": True})
    from database import db
    from models import WatermarkChoice
    with db.scope():
        rows = WatermarkChoice.query.filter_by(user_id=uid).order_by(WatermarkChoice.id).all()
        assert [(r.enabled, r.ip, r.user_agent) for r in rows][0] == (False, "1.2.3.4", "contract-test")
        assert [r.enabled for r in rows] == [False, True]


def test_cors_allows_dev_origin_only(client):
    ok = client.options(
        "/api/models",
        headers={"Origin": "http://localhost:3001", "Access-Control-Request-Method": "GET"},
    )
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3001"
    bad = client.options(
        "/api/models",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert bad.headers.get("access-control-allow-origin") is None


# ------------------------------------------------------------------
# 会话
# ------------------------------------------------------------------

def test_session_lifecycle(client):
    uid = _uid()
    created = client.post("/api/sessions", json_body={"user_id": uid, "model_id": "leo"})
    assert created.status == 201
    session = created.json()
    assert session["model_id"] == "scooby"  # Leo 下线后归并到 Scooby
    assert session["title"] == "新对话"
    sid = session["id"]

    listed = client.get("/api/sessions", params={"user_id": uid})
    assert listed.status == 200
    assert [s["id"] for s in listed.json()] == [sid]

    updated = client.put(f"/api/sessions/{sid}", json_body={"title": "改过的标题", "model_id": "campbell"})
    assert updated.status == 200
    assert updated.json()["title"] == "改过的标题"
    assert updated.json()["model_id"] == "campbell"

    detail = client.get(f"/api/sessions/{sid}")
    assert detail.status == 200
    assert detail.json()["messages"] == []

    deleted = client.delete(f"/api/sessions/{sid}")
    assert deleted.status == 200
    assert deleted.json() == {"success": True}
    assert client.get(f"/api/sessions/{sid}").status == 404


def test_notes_go_to_the_running_answer_until_it_wraps_up(client, app_module):
    """回答进行中直接发的补充：交给正在跑的那一轮；撤回没送达的；收尾后 409，前端改成按新消息发"""
    import threading
    import time

    sid = client.post("/api/sessions", json_body={}).json()["id"]
    assert client.post(f"/api/chat/runs/{sid}/notes", json_body={"text": "还有个乙烯"}).status == 409

    gate = threading.Event()

    def work(run):
        yield {"type": "message_start", "message_id": "m"}
        gate.wait(3)

    run, _ = app_module.runs.start(session_id=sid, user_id="u", title="t", work=work)
    added = client.post(f"/api/chat/runs/{sid}/notes", json_body={"text": " 还有个乙烯 "})
    assert added.status == 200
    note_id = added.json()["id"]
    assert [n["text"] for n in run.notes] == ["还有个乙烯"]
    assert client.post(f"/api/chat/runs/{sid}/notes", json_body={"text": "  "}).status == 400
    assert client.delete(f"/api/chat/runs/{sid}/notes/{note_id}").json() == {"withdrawn": True}
    assert client.delete(f"/api/chat/runs/{sid}/notes/{note_id}").json() == {"withdrawn": False}

    gate.set()
    deadline = time.time() + 3
    while not run.done and time.time() < deadline:
        time.sleep(0.01)
    closed = client.post(f"/api/chat/runs/{sid}/notes", json_body={"text": "晚了"})
    assert closed.status == 409 and closed.json()["code"] == "RUN_CLOSED"


def test_session_404s(client):
    missing = f"missing-{uuid.uuid4().hex}"
    for method, path in (
        ("GET", f"/api/sessions/{missing}"),
        ("PUT", f"/api/sessions/{missing}"),
        ("DELETE", f"/api/sessions/{missing}"),
        ("POST", f"/api/sessions/{missing}/messages"),
        ("POST", f"/api/sessions/{missing}/truncate"),
        ("POST", f"/api/sessions/{missing}/generate-title"),
    ):
        r = client.call(method, path, json_body={"role": "user", "content": "x", "message_id": "m", "user_message": "x"})
        assert r.status == 404, (method, path)
        assert r.json()["error"] == "会话不存在"


def test_messages_validation_and_truncate(client):
    uid = _uid()
    sid = client.post("/api/sessions", json_body={"user_id": uid}).json()["id"]

    no_role = client.post(f"/api/sessions/{sid}/messages", json_body={"content": "hi"})
    assert no_role.status == 400
    assert no_role.json()["error"] == "缺少 role"

    empty = client.post(f"/api/sessions/{sid}/messages", json_body={"role": "user", "content": "  "})
    assert empty.status == 400
    assert empty.json()["error"] == "消息内容不能为空"

    first = client.post(f"/api/sessions/{sid}/messages", json_body={"id": "m1", "role": "user", "content": "第一条"})
    assert first.status == 201
    assert first.json()["id"] == "m1"
    assert first.json()["content"] == "第一条"

    with_image = client.post(
        f"/api/sessions/{sid}/messages",
        json_body={"id": "m2", "role": "user", "content": "", "images": ["https://example.com/a.png"]},
    )
    assert with_image.status == 201
    assert with_image.json()["images"] == ["https://example.com/a.png"]

    dup = client.post(f"/api/sessions/{sid}/messages", json_body={"role": "assistant", "content": "回复"})
    assert dup.status == 201

    messages = client.get(f"/api/sessions/{sid}").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "user", "assistant"]

    missing_id = client.post(f"/api/sessions/{sid}/truncate", json_body={})
    assert missing_id.status == 400
    assert missing_id.json()["error"] == "缺少 message_id"

    wrong_id = client.post(f"/api/sessions/{sid}/truncate", json_body={"message_id": "nope"})
    assert wrong_id.status == 404
    assert wrong_id.json()["error"] == "消息不存在"

    ok = client.post(f"/api/sessions/{sid}/truncate", json_body={"message_id": "m2"})
    assert ok.status == 200
    assert ok.json() == {"success": True}
    remaining = client.get(f"/api/sessions/{sid}").json()["messages"]
    assert [m["id"] for m in remaining] == ["m1"]


def test_generate_title(client, app_module, monkeypatch):
    sid = client.post("/api/sessions", json_body={"user_id": _uid()}).json()["id"]

    missing = client.post(f"/api/sessions/{sid}/generate-title", json_body={})
    assert missing.status == 400
    assert missing.json()["error"] == "缺少消息内容"

    monkeypatch.setattr(app_module.ai_service, "generate_title", lambda user_message, assistant_message="": "街舞历史")
    r = client.post(f"/api/sessions/{sid}/generate-title", json_body={"user_message": "讲讲街舞历史"})
    assert r.status == 200
    assert r.json() == {"title": "街舞历史"}
    assert client.get(f"/api/sessions/{sid}").json()["title"] == "街舞历史"


def test_user_images_empty(client):
    uid = _uid()
    r = client.get(f"/api/users/{uid}/images", params={"user_id": uid})
    assert r.status == 200
    assert r.json() == []
    assert client.get(f"/api/users/{_uid()}/images").status == 403


class _FakeStorage(StorageService):
    """真的地址规则（key_of、keys_in、signed_url），假的读写和签名"""
    available = True
    bucket = "b"
    public_url = "https://b.example"
    sandbox_endpoint = ""

    def __init__(self):
        self.objects = {}
        self.signed = []
        self.deleted = []

    def sign_key(self, key, process=None, internal=False):
        return f"https://oss.example/{key}?signed=1" + (f"&x-oss-process={process}" if process else "")

    def presign(self, method, key, expires=900, content_type=None):
        self.signed.append((method, key, content_type))
        return f"https://b.example/{key}?signature=x"

    def head(self, key):
        return self.objects.get(key)

    def delete_object(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)
        return True


def test_upload_url_validation(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "storage_service", _FakeStorage())
    assert client.post("/api/upload-url", json_body={}).status == 400
    assert client.post("/api/upload-url", json_body={"kind": "zip", "size": 1}).status == 400
    assert client.post("/api/upload-url", json_body={"kind": "file", "name": "a.pdf"}).status == 400
    svg = client.post("/api/upload-url", json_body={"kind": "image", "mime": "image/svg+xml", "size": 10})
    assert svg.status == 400
    big = client.post("/api/upload-url", json_body={"kind": "image", "mime": "image/png", "size": 12 * 1024 * 1024 + 1})
    assert big.status == 413
    huge = client.post("/api/upload-url", json_body={"kind": "file", "name": "a.mp4", "size": 100 * 1024 * 1024 + 1})
    assert huge.status == 413


def test_direct_upload_file_keeps_folder_path(client, app_module, monkeypatch):
    storage = _FakeStorage()
    monkeypatch.setattr(app_module, "storage_service", storage)
    r = client.post("/api/upload-url", json_body={
        "kind": "file", "name": "a.jpg", "size": 3, "mime": "image/jpeg", "session_id": "s1", "path": "../活动照片/day1/a.jpg",
    })
    assert r.status == 200
    ticket = r.json()
    key = ticket["key"]
    assert key.startswith("users/") and "/sessions/s1/uploads/" in key
    assert key.endswith("/活动照片/day1/a.jpg") and ".." not in key
    assert ticket["content_type"] == "image/jpeg" and storage.signed[-1] == ("PUT", key, "image/jpeg")

    # 还没传上去
    assert client.post("/api/upload-done", json_body={"key": key}).status == 409
    storage.objects[key] = (3, "image/jpeg")
    body = client.post("/api/upload-done", json_body={"key": key}).json()
    assert body["name"] == "a.jpg" and body["path"] == "活动照片/day1/a.jpg" and body["size"] == 3
    assert body["url"].startswith("https://b.example/users/") and "%E6%B4%BB" in body["url"]

    plain = client.post("/api/upload-url", json_body={"kind": "file", "name": "b.pdf", "size": 3}).json()
    assert "/sessions/unsorted/uploads/" in plain["key"]
    storage.objects[plain["key"]] = (3, "application/pdf")
    assert "path" not in client.post("/api/upload-done", json_body={"key": plain["key"]}).json()


def test_direct_upload_rejects_foreign_and_oversized(client, app_module, monkeypatch):
    storage = _FakeStorage()
    monkeypatch.setattr(app_module, "storage_service", storage)
    ticket = client.post("/api/upload-url", json_body={"kind": "file", "name": "a.bin", "size": 3, "session_id": "a/b"}).json()
    key = ticket["key"]
    assert "/sessions/unsorted/" in key  # 不合规的会话号不进路径
    uid = key.split("/")[1]
    other = key.replace(f"users/{uid}/", "users/someone-else/", 1)
    storage.objects[other] = (3, "")
    assert client.post("/api/upload-done", json_body={"key": other}).status == 400
    assert client.post("/api/upload-done", json_body={"key": f"users/{uid}/../x"}).status == 400
    assert client.post("/api/upload-done", json_body={"key": f"users/{uid}/secrets.txt"}).status == 400

    # 签名管不住大小：传上来的超限就作废
    storage.objects[key] = (100 * 1024 * 1024 + 1, "")
    r = client.post("/api/upload-done", json_body={"key": key})
    assert r.status == 413 and storage.deleted == [key]


def test_direct_upload_image(client, app_module, monkeypatch):
    storage = _FakeStorage()
    monkeypatch.setattr(app_module, "storage_service", storage)
    ticket = client.post("/api/upload-url", json_body={"kind": "image", "mime": "image/webp", "size": 5, "session_id": "s9"}).json()
    assert "/sessions/s9/images/" in ticket["key"] and ticket["key"].endswith(".webp")
    storage.objects[ticket["key"]] = (5, "image/webp")
    done = client.post("/api/upload-done", json_body={"key": ticket["key"]}).json()
    assert done == {"url": f"https://b.example/{ticket['key']}"}


def test_file_links_need_login_and_ownership(client, app_module, monkeypatch):
    storage = _FakeStorage()
    monkeypatch.setattr(app_module, "storage_service", storage)
    uid = client.post("/api/upload-url", json_body={"kind": "file", "name": "a.pdf", "size": 1}).json()["key"].split("/")[1]

    own = client.get(f"/api/f/users/{uid}/sessions/s/images/a.png?x-oss-process=image/resize,w_40", follow_redirects=False)
    assert own.status == 302
    assert own.headers["location"] == f"https://oss.example/users/{uid}/sessions/s/images/a.png?signed=1&x-oss-process=image/resize,w_40"
    assert "private" in own.headers.get("cache-control", "")
    assert client.get("/api/f/public/watermark.png", follow_redirects=False).status == 302
    # 别人的、越界的、没登录的都不给
    assert client.get("/api/f/users/someone-else/a.png", follow_redirects=False).status == 404
    assert client.get(f"/api/f/users/{uid}/../x/a.png", follow_redirects=False).status in (404, 400)
    assert client.call("GET", f"/api/f/users/{uid}/a.png", anonymous=True).status == 401


def test_requests_with_other_peoples_files_are_refused(client, app_module, monkeypatch):
    storage = _FakeStorage()
    monkeypatch.setattr(app_module, "storage_service", storage)
    uid = client.post("/api/upload-url", json_body={"kind": "file", "name": "a.pdf", "size": 1}).json()["key"].split("/")[1]
    sid = client.post("/api/sessions", json_body={"user_id": uid}).json()["id"]
    theirs = "https://b.example/users/someone-else/sessions/x/images/secret.png"
    mine = f"https://b.example/users/{uid}/sessions/{sid}/images/mine.png"

    # 历史、正文、工具记录里藏一个别人的地址：整条拒绝（这些地址之后会被签名交给模型）
    r = client.post("/api/chat/stream", json_body={"message": "看看", "history": [{"role": "user", "content": "x", "images": [theirs]}]})
    assert r.status == 403
    assert client.post("/api/chat/stream", json_body={"message": f"![]({theirs})"}).status == 403
    bad = client.post(f"/api/sessions/{sid}/messages", json_body={"role": "assistant", "content": "ok", "tool_trace": [{"kind": "image_gen", "url": theirs}]})
    assert bad.status == 403
    ok = client.post(f"/api/sessions/{sid}/messages", json_body={"role": "user", "content": "看图", "images": [mine, "https://example.com/x.png"]})
    assert ok.status == 201


def test_messages_keep_many_attachments_and_cap_images(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "storage_service", _FakeStorage())
    uid = _uid()
    sid = client.post("/api/sessions", json_body={"user_id": uid}).json()["id"]
    files = [{"name": f"{i}.jpg", "path": f"照片/{i}.jpg", "url": f"https://b.example/users/{uid}/u/{i}.jpg", "size": 1} for i in range(150)]
    images = [f"https://b.example/users/{uid}/img{i}.png" for i in range(12)]
    r = client.post(f"/api/sessions/{sid}/messages", json_body={"role": "user", "content": "挑图", "files": files, "images": images})
    assert r.status == 201
    stored = client.get(f"/api/sessions/{sid}").json()["messages"][0]
    assert len(stored["files"]) == 150 and stored["files"][3]["path"] == "照片/3.jpg"
    assert len(stored["images"]) == 8


# ------------------------------------------------------------------
# 聊天
# ------------------------------------------------------------------

def test_chat_stream_validation(client):
    empty = client.post("/api/chat/stream", json_body={})
    assert empty.status == 400
    assert "error" in empty.json()
    blank = client.post("/api/chat/stream", json_body={"message": "   "})
    assert blank.status == 400
    assert blank.json()["error"] == "消息内容不能为空"


def test_chat_stream_sse_frames(client, app_module, monkeypatch):
    captured = {}

    def fake_stream(message, history, **kwargs):
        captured["message"] = message
        captured.update(kwargs)
        yield {"type": "message_start", "message_id": "a1"}
        yield {"type": "content_delta", "delta": "你好"}
        yield {"type": "message_end", "message_id": "a1"}

    monkeypatch.setattr(app_module.ai_service, "chat_stream", fake_stream)
    r = client.post(
        "/api/chat/stream",
        json_body={"message": "嗨", "model_id": "scooby", "user_id": "u1", "session_id": None, "thinking": False},
    )
    assert r.status == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers.get("x-accel-buffering") == "no"
    frames = _sse_frames(r.text)
    assert frames[-1] == "data: [DONE]"
    events = [json.loads(f[len("data: "):]) for f in frames[:-1] if f.startswith("data: ")]
    assert [e["type"] for e in events] == ["message_start", "content_delta", "message_end"]
    assert events[1]["delta"] == "你好"
    assert captured["message"] == "嗨"
    assert captured["model_id"] == "scooby"
    assert captured["thinking"] is False


def test_chat_stream_turns_exceptions_into_error_event(client, app_module, monkeypatch):
    def broken_stream(message, history, **kwargs):
        yield {"type": "message_start", "message_id": "a1"}
        raise RuntimeError("炸了")

    monkeypatch.setattr(app_module.ai_service, "chat_stream", broken_stream)
    r = client.post("/api/chat/stream", json_body={"message": "嗨"})
    frames = _sse_frames(r.text)
    assert frames[-1] == "data: [DONE]"
    last = json.loads(frames[-2][len("data: "):])
    assert last["type"] == "error"
    assert "RuntimeError" in last["message"]


def test_chat_non_stream(client, app_module, monkeypatch):
    def fake_stream(message, history, **kwargs):
        yield {"type": "content_delta", "delta": "一"}
        yield {"type": "content_delta", "delta": "二"}

    monkeypatch.setattr(app_module.ai_service, "chat_stream", fake_stream)
    r = client.post("/api/chat", json_body={"message": "数数"})
    assert r.status == 200
    assert r.json() == {"message": "一二"}

    bad = client.post("/api/chat", json_body={"message": ""})
    assert bad.status == 400
    assert bad.json()["code"] == "INVALID_REQUEST"


# ------------------------------------------------------------------
# 语音
# ------------------------------------------------------------------

def test_asr_missing_session_404(client):
    missing = uuid.uuid4().hex
    for method, path in (
        ("POST", f"/api/asr/sessions/{missing}/stop"),
        ("POST", f"/api/asr/sessions/{missing}/cancel"),
        ("GET", f"/api/asr/sessions/{missing}/stream"),
    ):
        r = client.call(method, path)
        assert r.status == 404, path
        assert r.json()["error"] == "语音会话不存在"
    audio = client.post(
        f"/api/asr/sessions/{missing}/audio",
        content=b"\x00\x01",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert audio.status == 404


def test_asr_transcribe_requires_file(client):
    r = client.post("/api/asr/transcribe", files={"other": ("a.txt", b"x")})
    assert r.status == 400
    assert r.json()["error"] == "缺少 audio 文件"


def test_asr_transcribe_rejects_empty_audio(client):
    r = client.post("/api/asr/transcribe", files={"audio": ("a.wav", b"")})
    assert r.status == 400
    assert r.json()["error"] == "音频内容不能为空"


# ------------------------------------------------------------------
# 论文板块已下线
# ------------------------------------------------------------------

def test_paper_and_dev_monitor_routes_are_gone(client):
    assert client.post("/api/paper/create", json_body={"topic": "x"}).status == 404
    assert client.get("/api/papers", params={"user_id": "u"}).status == 404
    assert client.get("/dev/papers").status == 404


# ------------------------------------------------------------------
# 0.9 新增：置顶、分支、思考过程、追问建议
# ------------------------------------------------------------------

def test_pin_sorts_first_without_bumping_recency(client):
    uid = _uid()
    older = client.post("/api/sessions", json_body={"user_id": uid, "title": "旧的"}).json()
    newer = client.post("/api/sessions", json_body={"user_id": uid, "title": "新的"}).json()
    before = client.get(f"/api/sessions/{older['id']}").json()["updated_at"]

    pinned = client.put(f"/api/sessions/{older['id']}", json_body={"pinned": True})
    assert pinned.status == 200
    assert pinned.json()["pinned"] is True
    assert pinned.json()["updated_at"] == before

    order = [s["id"] for s in client.get("/api/sessions", params={"user_id": uid}).json()]
    assert order == [older["id"], newer["id"]]

    client.put(f"/api/sessions/{older['id']}", json_body={"pinned": False})
    order = [s["id"] for s in client.get("/api/sessions", params={"user_id": uid}).json()]
    assert order == [newer["id"], older["id"]]


def test_reasoning_round_trips_through_messages(client):
    sid = client.post("/api/sessions", json_body={"user_id": _uid()}).json()["id"]
    r = client.post(
        f"/api/sessions/{sid}/messages",
        json_body={"role": "assistant", "content": "答案", "reasoning": "先想一想", "reasoning_seconds": 3, "reasoning_tokens": 120},
    )
    assert r.status == 201
    stored = client.get(f"/api/sessions/{sid}").json()["messages"][0]
    # 思考文字只存库不下发，界面只要用时和 token 数
    assert "reasoning" not in stored
    assert stored["reasoning_seconds"] == 3
    assert stored["reasoning_tokens"] == 120


def test_branch_copies_history_up_to_message(client):
    uid = _uid()
    sid = client.post("/api/sessions", json_body={"user_id": uid, "title": "原对话"}).json()["id"]
    for i, role in enumerate(["user", "assistant", "user", "assistant"]):
        client.post(f"/api/sessions/{sid}/messages", json_body={"id": f"b{i}-{sid[:6]}", "role": role, "content": f"第{i}条"})

    missing = client.post(f"/api/sessions/{sid}/branch", json_body={})
    assert missing.status == 400
    r = client.post(f"/api/sessions/{sid}/branch", json_body={"message_id": f"b1-{sid[:6]}"})
    assert r.status == 201
    branch = r.json()
    assert branch["title"] == "原对话 · 分支"
    copied = client.get(f"/api/sessions/{branch['id']}").json()["messages"]
    assert [m["content"] for m in copied] == ["第0条", "第1条"]
    assert len(client.get(f"/api/sessions/{sid}").json()["messages"]) == 4


def test_retry_branch_leaves_out_the_question_and_keeps_the_original(client):
    uid = _uid()
    sid = client.post("/api/sessions", json_body={"user_id": uid, "title": "原对话"}).json()["id"]
    for i, role in enumerate(["user", "assistant", "user", "assistant"]):
        client.post(f"/api/sessions/{sid}/messages", json_body={"id": f"r{i}-{sid[:6]}", "role": role, "content": f"第{i}条"})

    r = client.post(f"/api/sessions/{sid}/branch", json_body={"message_id": f"r2-{sid[:6]}", "exclusive": True})
    assert r.status == 201
    branch = r.json()
    assert branch["title"] == "原对话 · 重试"
    copied = client.get(f"/api/sessions/{branch['id']}").json()["messages"]
    assert [m["content"] for m in copied] == ["第0条", "第1条"]
    # 原来那条（可能做了一半的）回答还在原对话里
    assert [m["content"] for m in client.get(f"/api/sessions/{sid}").json()["messages"]] == ["第0条", "第1条", "第2条", "第3条"]


def test_suggestions_skip_empty_input(client):
    r = client.post("/api/chat/suggestions", json_body={"user_message": "", "assistant_message": "x"})
    assert r.status == 200
    assert r.json() == {"suggestions": []}


def test_suggestions_use_service(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module.ai_service, "suggest_followups", lambda q, a: ["再简单点", "举个例子"])
    r = client.post("/api/chat/suggestions", json_body={"user_message": "问", "assistant_message": "答"})
    assert r.json() == {"suggestions": ["再简单点", "举个例子"]}


def test_delete_session_keeps_images_shared_with_branches(client, app_module, monkeypatch):
    from services.storage import StorageService

    monkeypatch.setenv("S3_PUBLIC_URL", "https://bucket.example.com")
    storage = StorageService()
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key) or True)
    uid = _uid()
    base = f"users/{uid}/sessions"

    sid = client.post("/api/sessions", json_body={"user_id": uid, "title": "原对话"}).json()["id"]
    shared, own, orphan = (f"{base}/{sid}/images/{name}.png" for name in ("shared", "own", "orphan"))
    monkeypatch.setattr(storage, "list_keys", lambda prefix: {orphan} if prefix == f"{base}/{sid}/" else set())
    monkeypatch.setattr(app_module, "storage_service", storage)

    client.post(f"/api/sessions/{sid}/messages", json_body={
        "id": f"s0-{sid[:6]}", "role": "user", "content": "看图", "images": [f"https://bucket.example.com/{shared}"],
    })
    client.post(f"/api/sessions/{sid}/messages", json_body={
        "id": f"s1-{sid[:6]}", "role": "assistant", "content": f"![](https://bucket.example.com/{own}?x-oss-process=image/blur,r_30,s_30)",
    })
    client.post(f"/api/sessions/{sid}/branch", json_body={"message_id": f"s0-{sid[:6]}"})

    assert client.delete(f"/api/sessions/{sid}").status == 200
    assert sorted(deleted) == sorted([own, orphan])


# ---------------- 管理面板 ----------------

@pytest.fixture()
def team(monkeypatch):
    """LockAuth 成员名单：一个管理员（畅用）、两个队员"""
    from services import quota_admin
    from models import CampbellQuota
    from database import db

    admin, member, other = f"admin-{_uid()}", _uid(), _uid()
    users = [
        {"id": admin, "name": "管理员", "email": "a@x", "is_admin": True, "is_active": True},
        {"id": member, "name": "队员", "email": "m@x", "is_admin": False, "is_active": True},
        {"id": other, "name": "队员二", "email": "o@x", "is_admin": False, "is_active": True},
    ]
    monkeypatch.setattr(quota_admin, "_fetch_lockauth_members", lambda: users)
    db.session.merge(CampbellQuota(user_id=admin, tier=3, window_units=0.0))
    db.session.commit()
    return types.SimpleNamespace(admin=admin, member=member, other=other)


def test_admin_endpoints_need_an_admin(client, team):
    for method, path in (("get", "/api/admin/members"), ("put", f"/api/admin/members/{team.member}/tier"),
                         ("post", f"/api/admin/members/{team.member}/credits")):
        res = getattr(client, method)(path, json_body={"tier": 2, "credits": 10} if method != "get" else None,
                                      headers={"Cookie": f"lockai_session={team.member}"})
        assert res.status == 403, path


def test_admin_lists_members_with_tiers(client, team):
    res = client.get("/api/admin/members", headers={"Cookie": f"lockai_session={team.admin}"})
    assert res.status == 200
    data = res.json()
    by_id = {m["id"]: m for m in data["members"]}
    assert data["complete"] is True
    assert by_id[team.admin]["tier"]["name"] == "畅用" and by_id[team.admin]["tier"]["editable"] is False
    assert by_id[team.member]["tier"]["name"] == "标准" and by_id[team.member]["tier"]["editable"] is True
    assert [t["level"] for t in data["grantable_tiers"]] == [1, 2]


def test_admin_temp_tier_then_end_it(client, team):
    cookie = {"Cookie": f"lockai_session={team.admin}"}
    res = client.put(f"/api/admin/members/{team.member}/tier", json_body={"tier": 2, "until": "2099-01-01"}, headers=cookie)
    assert res.status == 400 and "两年" in res.json()["error"]
    from datetime import date, timedelta
    until = (date.today() + timedelta(days=7)).isoformat()
    res = client.put(f"/api/admin/members/{team.member}/tier", json_body={"tier": 2, "until": until}, headers=cookie)
    assert res.status == 200
    detail = res.json()
    assert detail["tier"]["name"] == "加量" and detail["tier"]["until"] and detail["tier"]["base"]["name"] == "标准"
    assert detail["events"][0]["summary"].startswith("临时「加量」至 ")
    # 队员自己看到的也是加量
    usage = client.get("/api/usage", headers={"Cookie": f"lockai_session={team.member}"}).json()
    assert usage["tier"]["weekly"] == 1000 and usage["tier"]["until"]
    res = client.delete(f"/api/admin/members/{team.member}/temp-tier", headers=cookie)
    assert res.status == 200 and res.json()["tier"]["name"] == "标准"
    assert res.json()["events"][0]["summary"] == "提前结束临时「加量」"


def test_admin_cannot_grant_or_touch_unlimited(client, team):
    cookie = {"Cookie": f"lockai_session={team.admin}"}
    res = client.put(f"/api/admin/members/{team.member}/tier", json_body={"tier": 3}, headers=cookie)
    assert res.status == 400
    res = client.put(f"/api/admin/members/{team.admin}/tier", json_body={"tier": 1}, headers=cookie)
    assert res.status == 400
    res = client.put(f"/api/admin/members/nobody-{_uid()}/tier", json_body={"tier": 2}, headers=cookie)
    assert res.status == 404


def test_admin_long_term_tier(client, team):
    cookie = {"Cookie": f"lockai_session={team.admin}"}
    res = client.put(f"/api/admin/members/{team.other}/tier", json_body={"tier": 2}, headers=cookie)
    assert res.status == 200 and res.json()["tier"]["name"] == "加量" and res.json()["tier"]["until"] is None
    assert res.json()["events"][0]["summary"] == "长期档位改为「加量」"
    res = client.put(f"/api/admin/members/{team.other}/tier", json_body={"tier": 2}, headers=cookie)
    assert res.status == 400


def test_admin_grants_and_revokes_credits(client, team):
    cookie = {"Cookie": f"lockai_session={team.admin}"}
    res = client.post(f"/api/admin/members/{team.member}/credits", json_body={"credits": 0}, headers=cookie)
    assert res.status == 400
    res = client.post(f"/api/admin/members/{team.member}/credits",
                      json_body={"credits": 300, "note": "演出周"}, headers=cookie)
    assert res.status == 200
    detail = res.json()
    assert detail["extra"] == 300
    grant = detail["grants"][0]
    assert grant["status"] == "active" and grant["expires_at"] is None and grant["granted_by"] == "测试"
    assert detail["events"][0]["summary"] == "发放 300 credits，长期有效（演出周）"
    usage = client.get("/api/usage", headers={"Cookie": f"lockai_session={team.member}"}).json()
    assert usage["extra"]["balance"] == 300
    # 别人名下的这笔不能从别的成员地址收回
    res = client.delete(f"/api/admin/members/{team.other}/credits/{grant['id']}", headers=cookie)
    assert res.status == 404
    res = client.delete(f"/api/admin/members/{team.member}/credits/{grant['id']}", headers=cookie)
    assert res.status == 200
    detail = res.json()
    assert detail["extra"] == 0 and detail["grants"][0]["status"] == "revoked"
    assert detail["events"][0]["summary"] == "收回 300 credits（剩余 300 作废）"


# ---------------- Opus 只对加量开放 ----------------

def test_models_mark_opus_locked_by_tier(client, team):
    from models import CampbellQuota
    from database import db

    db.session.merge(CampbellQuota(user_id=team.other, tier=2, window_units=0.0))
    db.session.commit()

    def opus_for(cookie=None):
        res = client.get("/api/models", headers={"Cookie": f"lockai_session={cookie}"} if cookie else None,
                         anonymous=cookie is None)
        return next(m for m in res.json()["models"] if m["id"] == "opus")

    assert opus_for(team.member)["locked"] is True and opus_for(team.member)["locked_note"] == "加量档位可用"
    assert opus_for(team.other)["locked"] is False
    assert opus_for(team.admin)["locked"] is False  # 畅用也能用
    assert opus_for()["locked"] is True
    # Campbell 不受影响
    campbell = next(m for m in client.get("/api/models", headers={"Cookie": f"lockai_session={team.member}"})
                    .json()["models"] if m["id"] == "campbell")
    assert campbell["locked"] is False


def test_locked_model_is_refused_before_calling_upstream(app_module, team, monkeypatch):
    service = app_module.ai_service

    def boom(*args, **kwargs):
        raise AssertionError("不该请求上游")

    monkeypatch.setattr(service.llm, "stream_chat_completion", boom)
    events = list(service.chat_stream("你好", model_id="opus", user_id=team.member))
    assert events[-1]["type"] == "error" and events[-1]["code"] == "model_locked"
    assert "加量" in events[-1]["message"]
    # 临时加量也算
    from datetime import datetime, timedelta
    service.usage.set_temp_tier(team.member, 2, datetime.utcnow() + timedelta(days=1))
    assert service.model_locked(service.llm.get_model_config("opus"), team.member) is False


# ---------------- 派活：能派活的模型带 delegate 工具和分工说明 ----------------

def test_delegating_models_get_the_tool_and_the_division_of_work(app_module, monkeypatch):
    from services.tool_contracts import DELEGATE_INSTRUCTION

    service = app_module.ai_service
    calls = []

    def fake_stream(messages, model=None, *, tools=None, **kwargs):
        calls.append({"tools": [t["function"]["name"] for t in tools or []], "system": messages[0]["content"]})
        yield {"type": "delta", "delta": {"content": "好"}, "finish_reason": "stop"}

    monkeypatch.setattr(service.llm, "stream_chat_completion", fake_stream)
    monkeypatch.setattr(service, "_sandbox_ready", lambda: True)
    list(service.chat_stream("做个表", model_id="campbell", user_id=f"u-{_uid()}"))
    list(service.chat_stream("做个表", model_id="scooby", user_id=f"u-{_uid()}"))
    campbell, scooby = calls
    assert "delegate" in campbell["tools"] and DELEGATE_INSTRUCTION in campbell["system"]
    # 执行助手自己不派活
    assert "delegate" not in scooby["tools"] and DELEGATE_INSTRUCTION not in scooby["system"]
    # 分工按「做得好坏靠不靠水平」，不按活多活少
    assert "靠不靠水平" in DELEGATE_INSTRUCTION and "反复调试的活交给" not in DELEGATE_INSTRUCTION


def test_models_report_cost_multiplier(client):
    models = {m["id"]: m for m in client.get("/api/models").json()["models"]}
    assert (models["opus"]["cost_multiplier"], models["campbell"]["cost_multiplier"], models["scooby"]["cost_multiplier"]) == (5, 1, 0)
    assert all("can_delegate" not in m for m in models.values())


def test_old_clients_sending_ultra_are_not_rejected(client, app_module, monkeypatch):
    seen = {}

    def fake_chat_stream(*args, **kwargs):
        seen.update(kwargs)
        yield {"type": "message_start", "message_id": "m"}

    monkeypatch.setattr(app_module.ai_service, "chat_stream", fake_chat_stream)
    response = client.post("/api/chat/stream", json_body={"message": "嗨", "ultra": True})
    assert response.status == 200 and "ultra" not in seen


# ---------------- 系统提示词不随消息变：前缀缓存才能跨消息命中 ----------------

def test_system_prompt_is_stable_and_turn_context_goes_last(app_module, monkeypatch):
    import re
    service = app_module.ai_service
    monkeypatch.setattr(service.image, "build_asset_catalog_message", lambda *a, **k: "会话资源清单：assetId=img-1")
    messages = service._build_messages(message="今天跳什么", history=[{"role": "user", "content": "早"},
                                                                    {"role": "assistant", "content": "早上好"}],
                                       model_id="opus", session_id=None, images=[], current_user_message_id=None)
    system = messages[0]["content"]
    assert "现在是北京时间" not in system and not re.search(r"\d{2}:\d{2}（北京时间）", system), "系统提示词里不能有精确时间"
    assert "assetId=img-1" not in system and "今天是" in system
    tail = messages[-1]
    assert tail["role"] == "system" and tail["_volatile"] is True
    assert re.search(r"现在是北京时间 \d{2}:\d{2}", tail["content"]) and "assetId=img-1" in tail["content"]
    assert messages[-2] == {"role": "user", "content": "今天跳什么"}
    # 隔一分钟再建一次，系统提示词不变
    again = service._build_messages(message="再问", history=[], model_id="opus", session_id=None, images=[],
                                    current_user_message_id=None)
    assert again[0]["content"] == system
    # 交付格式不按人设置：系统提示词写死默认（Word + PDF、可编辑 PPTX），每轮附带的只有时间和图片清单
    monkeypatch.setattr(service, "_sandbox_ready", lambda: True)
    report = service._build_messages(message="写份报告", history=[], model_id="opus", session_id=None, images=[],
                                     current_user_message_id=None)
    assert "做成 Word 交付" in report[0]["content"] and "交付偏好" not in report[0]["content"]
    assert "LaTeX" not in report[-1]["content"] and "pptxgenjs" not in report[-1]["content"]
