"""私有桶：固定地址 /api/f/<key>，交给外面时换成 OSS 限时地址。全部用假配置，签名不联网。"""

from services.provider_runtime import sign_image_parts
from services.storage import StorageService

BASE = "https://ai.example/api/f"


def _service(monkeypatch, sandbox_endpoint: str | None = "https://oss-cn-hangzhou-internal.aliyuncs.com"):
    monkeypatch.setenv("S3_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
    monkeypatch.setenv("S3_REGION", "cn-hangzhou")
    monkeypatch.setenv("S3_ACCESS_KEY", "test-key-id")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret")
    monkeypatch.setenv("S3_BUCKET", "lock-ai-hz")
    monkeypatch.setenv("FILE_URL_BASE", BASE)
    monkeypatch.delenv("S3_PUBLIC_URL", raising=False)
    if sandbox_endpoint:
        monkeypatch.setenv("S3_SANDBOX_ENDPOINT", sandbox_endpoint)
    else:
        monkeypatch.delenv("S3_SANDBOX_ENDPOINT", raising=False)
    # 读写客户端（boto3）不用，只测签名
    monkeypatch.setattr(StorageService, "_init_client", lambda self, endpoint=None: object())
    return StorageService()


def test_fixed_url_maps_to_key(monkeypatch):
    s = _service(monkeypatch)
    assert s.key_of(f"{BASE}/users/1/sessions/s/uploads/ab/%E7%85%A7%E7%89%87.jpg?x-oss-process=image/resize,w_40") == \
        "users/1/sessions/s/uploads/ab/照片.jpg"
    assert s.key_of("https://example.com/a.jpg") is None
    assert s.key_of(f"{BASE}/users/1/../2/a.jpg") is None
    assert s.process_of(f"{BASE}/users/1/a.jpg?x-oss-process=image/watermark,g_se/blur,r_30") == "image/watermark,g_se/blur,r_30"


def test_signed_url_is_stable_and_carries_processing(monkeypatch):
    s = _service(monkeypatch)
    url = f"{BASE}/users/1/a.jpg?x-oss-process=image/resize,w_40"
    first, second = s.signed_url(url), s.signed_url(url)
    assert first == second  # 同一小时里不变：浏览器缓存、提示词缓存都能命中
    assert first.startswith("https://lock-ai-hz.oss-cn-hangzhou.aliyuncs.com/users/1/a.jpg?")
    assert "x-oss-process=image%2Fresize%2Cw_40" in first and "x-oss-signature=" in first
    assert "x-oss-date=" in first and "0000Z" in first  # 签名时间取整到整点
    # 别处的地址原样返回
    assert s.signed_url("https://example.com/x.png") == "https://example.com/x.png"


def test_sandbox_gets_internal_signed_url(monkeypatch):
    s = _service(monkeypatch)
    url = s.sandbox_url(f"{BASE}/users/1/sessions/s/uploads/ab/a.pdf")
    assert url.startswith("https://lock-ai-hz.oss-cn-hangzhou-internal.aliyuncs.com/users/1/sessions/s/uploads/ab/a.pdf?")
    plain = _service(monkeypatch, None).sandbox_url(f"{BASE}/users/1/a.pdf")
    assert plain.startswith("https://lock-ai-hz.oss-cn-hangzhou.aliyuncs.com/")


def test_images_for_the_model_are_signed_without_touching_the_original(monkeypatch):
    s = _service(monkeypatch)
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image_url", "image_url": {"url": f"{BASE}/users/1/a.jpg"}},
            {"type": "image_url", "image_url": {"url": "https://example.com/b.jpg"}},
        ]},
        {"role": "assistant", "content": "好的"},
    ]
    signed = sign_image_parts(messages, s.signed_url)
    assert signed[0]["content"][1]["image_url"]["url"].startswith("https://lock-ai-hz.oss-cn-hangzhou.aliyuncs.com/")
    assert signed[0]["content"][2]["image_url"]["url"] == "https://example.com/b.jpg"
    assert messages[0]["content"][1]["image_url"]["url"] == f"{BASE}/users/1/a.jpg"
    assert sign_image_parts(messages, None) is messages
