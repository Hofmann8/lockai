"""
对象存储服务（阿里云 OSS）。读写走 S3 兼容接口（boto3），给外面用的下载地址用 OSS 原生 V4 签名（oss2）。

桶是私有的。文件的固定地址是 LockAI 自己的 `/api/f/<key>`（FILE_URL_BASE），数据库里存的、浏览器拿到的都是它：
浏览器打开时后端查登录和归属，再跳转到 OSS 的限时地址，文件内容不经过服务器。
交给模型、中转站、沙箱的地址在交出去的那一刻换成 OSS 限时地址（signed_url），它们没有登录态。
"""

import base64
import os
import re
import time
import uuid
import boto3
import oss2
from oss2.auth import _param_to_quoted_query
from botocore.config import Config
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import unquote, urlsplit


# 水印是桶里的一张白色透明 PNG（OSS 只能用同桶里的位图做水印）
WATERMARK_KEY = "public/watermark.png"
WATERMARK_WIDTH_PCT = 15      # 水印宽度占原图的百分比
WATERMARK_OPACITY = 40
WATERMARK_MARGIN = 0.03       # 距右下角的边距，按原图尺寸的比例
WATERMARK_FALLBACK_MARGIN_PX = 24
BLUR = "r_30,s_30"


def strip_image_processing(url: str) -> str:
    """去掉水印 / 模糊之类的图片处理参数，得到原图地址。"""
    if not url or "?" not in url:
        return url
    base, query = url.split("?", 1)
    return base if "x-oss-process=" in query else url


def _oss_base64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


# 签名时间取整到整点：同一小时里同一个对象签出来的地址不变，浏览器缓存、模型的提示词缓存都能命中。
# 有效期 3 小时，任何时刻签的地址都至少还能用 2 小时
SIGN_WINDOW_SECONDS = 3600
SIGN_EXPIRES_SECONDS = 3 * 3600


class _StableAuthV4(oss2.AuthV4):
    """oss2.AuthV4 的签名地址，只是签名时间取整到时段起点（oss2 固定 2.19.1，内部方法名按这个版本）"""

    def _sign_url(self, req, bucket_name, key, expires, in_additional_headers=None):
        credentials = self.credentials_provider.get_credentials()
        if credentials.get_security_token():
            req.params["x-oss-security-token"] = credentials.get_security_token()
        additional = self._ProviderAuthV4__get_additional_headers(req, in_additional_headers or set())
        additional = self._ProviderAuthV4__get_additional_signed_headers(additional)
        now = int(time.time())
        stamp = datetime.fromtimestamp(now - now % SIGN_WINDOW_SECONDS, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        req.params["x-oss-date"] = stamp
        req.params["x-oss-expires"] = str(expires)
        req.params["x-oss-signature-version"] = "OSS4-HMAC-SHA256"
        req.params["x-oss-credential"] = credentials.get_access_key_id() + "/" + self._ProviderAuthV4__get_scope(stamp[:8], req)
        if additional:
            req.params["x-oss-additional-headers"] = self._ProviderAuthV4__get_canonical_additional_signed_headers(additional)
        req.params["x-oss-signature"] = self._ProviderAuthV4__make_signature(req, bucket_name, key, additional, credentials, stamp)
        return req.url + "?" + "&".join(_param_to_quoted_query(k, v) for k, v in req.params.items())


class StorageService:
    """S3 兼容存储服务"""

    def __init__(self):
        self._client = self._init_client()
        self.bucket = os.environ.get("S3_BUCKET")
        # 文件的固定地址前缀（LockAI 自己的 /api/f），老配置里叫 S3_PUBLIC_URL
        self.public_url = (os.environ.get("FILE_URL_BASE") or os.environ.get("S3_PUBLIC_URL", "")).rstrip("/")
        # 云沙箱和桶在同一地域时，交给沙箱的地址走内网（不收流量费、更快）；不配就和浏览器用同一个地址
        self.sandbox_endpoint = os.environ.get("S3_SANDBOX_ENDPOINT", "").rstrip("/")
        self._sandbox_client = self._init_client(self.sandbox_endpoint) if self.sandbox_endpoint else self._client
        self._signers: dict[bool, oss2.Bucket] = {}

    def _init_client(self, endpoint: str | None = None):
        """初始化 S3 客户端"""
        endpoint = endpoint or os.environ.get("S3_ENDPOINT")
        access_key = os.environ.get("S3_ACCESS_KEY")
        secret_key = os.environ.get("S3_SECRET_KEY")

        if not all([endpoint, access_key, secret_key]):
            print("[S3] 未配置 S3 存储，图片将无法保存")
            return None

        return boto3.client(
            's3',
            endpoint_url=endpoint,
            region_name=os.environ.get("S3_REGION") or None,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            # OSS 只认虚拟主机风格；新版 boto3 默认附带的 CRC 校验头 OSS 不支持
            config=Config(
                s3={"addressing_style": "virtual"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    @property
    def available(self) -> bool:
        return self._client is not None and self.bucket is not None

    def upload_image(
        self, image_data: bytes, user_id: str = None, session_id: str = None, content_type: str = "image/png",
        image_id: str | None = None,
    ) -> Optional[dict]:
        """上传图片到 S3，返回 URL 和 key。image_id 不给就新生成一个（同时是文件名）"""
        if not self.available:
            return None

        image_id = image_id or uuid.uuid4().hex

        # 根据 content_type 确定文件扩展名
        ext_map = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
        }
        ext = ext_map.get(content_type, ".png")

        if user_id and session_id:
            s3_key = f"users/{user_id}/sessions/{session_id}/images/{image_id}{ext}"
        elif user_id:
            s3_key = f"users/{user_id}/images/{image_id}{ext}"
        else:
            date_prefix = datetime.now().strftime("%Y/%m/%d")
            s3_key = f"ai-images/{date_prefix}/{image_id}{ext}"

        try:
            # 公开读由桶策略按目录放行（users/、public/），对象本身不设 ACL
            self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=image_data,
                ContentType=content_type,
            )
            url = f"{self.public_url}/{s3_key}"
            print(f"[S3] 上传成功: {url}")
            return {"url": url, "s3_key": s3_key, "id": image_id}
        except Exception as e:
            print(f"[S3] 上传失败: {e}")
            return None

    def keys_in(self, *texts: str | None) -> set[str]:
        """从消息正文 / 图片列表 / 工具记录里找出指向本桶的对象 key。"""
        if not self.public_url:
            return set()
        pattern = re.compile(re.escape(self.public_url) + r"/([^\s\"'()?<>\]]+)")
        # 地址里的中文文件名是百分号编码的，对象 key 是原文
        return {unquote(key) for text in texts if text for key in pattern.findall(text)}

    def list_keys(self, prefix: str) -> set[str]:
        if not self.available:
            return set()
        keys = set()
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            keys.update(item["Key"] for item in page.get("Contents", []))
        return keys

    def watermarked_url(self, url: str, width: int | None = None, height: int | None = None, blur: bool = False) -> str:
        """给图片地址加上水印（可选再模糊），由 OSS 实时处理，原图不变。"""
        mark = _oss_base64(f"{WATERMARK_KEY}?x-oss-process=image/resize,P_{WATERMARK_WIDTH_PCT}")
        margin_x = round(width * WATERMARK_MARGIN) if width else WATERMARK_FALLBACK_MARGIN_PX
        margin_y = round(height * WATERMARK_MARGIN) if height else WATERMARK_FALLBACK_MARGIN_PX
        process = f"image/watermark,image_{mark},g_se,x_{margin_x},y_{margin_y},t_{WATERMARK_OPACITY}"
        if blur:
            process += f"/blur,{BLUR}"
        return f"{strip_image_processing(url)}?x-oss-process={process}"

    def upload_bytes(self, data: bytes, s3_key: str, content_type: str = "application/octet-stream") -> dict | None:
        """Upload raw bytes to S3"""
        if not self.available:
            return None
        self._client.put_object(
            Bucket=self.bucket,
            Key=s3_key,
            Body=data,
            ContentType=content_type,
        )
        url = f"{self.public_url}/{s3_key}"
        return {"url": url, "s3_key": s3_key}

    def download_bytes(self, s3_key: str) -> bytes | None:
        """Download raw bytes from S3"""
        if not self.available:
            return None
        response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
        return response['Body'].read()

    def presign(
        self, method: str, s3_key: str, expires: int = 900, content_type: str | None = None, for_sandbox: bool = False,
    ) -> str | None:
        """临时读写地址：浏览器直传，或交给沙箱用 curl 直接上传 / 下载，密钥不进沙箱。
        for_sandbox 时签内网地址（配了 S3_SANDBOX_ENDPOINT 的话）"""
        if not self.available:
            return None
        operation = {"GET": "get_object", "PUT": "put_object"}[method.upper()]
        params = {"Bucket": self.bucket, "Key": s3_key}
        if content_type:
            params["ContentType"] = content_type
        client = self._sandbox_client if for_sandbox else self._client
        return client.generate_presigned_url(operation, Params=params, ExpiresIn=expires)

    # ------------------------------------------------------------------ 固定地址和签名

    def key_of(self, url: str | None) -> str | None:
        """本桶文件的固定地址 → 对象 key（去掉查询参数、还原百分号编码）；别的地址 None"""
        if not url or not self.public_url or not url.startswith(self.public_url + "/"):
            return None
        path = url[len(self.public_url) + 1:].split("#", 1)[0].split("?", 1)[0]
        key = unquote(path)
        if not key or ".." in key.split("/"):
            return None
        return key

    @staticmethod
    def process_of(url: str | None) -> str | None:
        """地址里的图片处理参数（x-oss-process），原样取出，不解码"""
        query = urlsplit(url or "").query
        for param in query.split("&"):
            if param.startswith("x-oss-process="):
                return unquote(param[len("x-oss-process="):]) or None
        return None

    def _signer(self, internal: bool) -> oss2.Bucket | None:
        endpoint = (self.sandbox_endpoint if internal else "") or os.environ.get("S3_ENDPOINT", "")
        key_id, secret = os.environ.get("S3_ACCESS_KEY"), os.environ.get("S3_SECRET_KEY")
        if not (endpoint and key_id and secret and self.bucket):
            return None
        if internal not in self._signers:
            self._signers[internal] = oss2.Bucket(
                _StableAuthV4(key_id, secret), endpoint, self.bucket, region=os.environ.get("S3_REGION") or None,
            )
        return self._signers[internal]

    def sign_key(self, key: str, process: str | None = None, internal: bool = False) -> str | None:
        """对象的 OSS 限时下载地址，图片处理参数一起签进去。internal 签内网地址（给沙箱）"""
        signer = self._signer(internal)
        if not signer:
            return None
        params = {"x-oss-process": process} if process else None
        return signer.sign_url("GET", key, SIGN_EXPIRES_SECONDS, params=params, slash_safe=True)

    def signed_url(self, url: str, internal: bool = False) -> str:
        """交给外面（模型、中转站、沙箱）之前用：本桶的固定地址换成 OSS 限时地址；别的地址原样返回"""
        key = self.key_of(url)
        if not key:
            return url
        return self.sign_key(key, self.process_of(url), internal=internal) or url

    def sandbox_url(self, url: str) -> str:
        """交给沙箱下载的地址：本桶文件签内网限时地址（没配内网就签外网）；别的地址原样返回"""
        return self.signed_url(strip_image_processing(url), internal=True)

    def file_url(self, s3_key: str) -> str:
        """对象 key → 固定地址"""
        from urllib.parse import quote
        return f"{self.public_url}/{quote(s3_key)}"

    def head(self, s3_key: str) -> tuple[int, str] | None:
        """对象的大小和 Content-Type；不存在或查不到时 None"""
        if not self.available:
            return None
        try:
            meta = self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return int(meta.get("ContentLength") or 0), str(meta.get("ContentType") or "")
        except Exception:
            return None

    def exists(self, s3_key: str) -> bool:
        if not self.available:
            return False
        try:
            self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return True
        except Exception:
            return False

    def copy_object(self, source_key: str, target_key: str) -> bool:
        if not self.available:
            return False
        try:
            self._client.copy_object(Bucket=self.bucket, Key=target_key, CopySource={"Bucket": self.bucket, "Key": source_key})
            return True
        except Exception as e:
            print(f"[S3] 复制失败: {e}")
            return False

    def delete_object(self, s3_key: str) -> bool:
        """删除 S3 对象"""
        if not self.available:
            return False

        try:
            self._client.delete_object(Bucket=self.bucket, Key=s3_key)
            print(f"[S3] 删除成功: {s3_key}")
            return True
        except Exception as e:
            print(f"[S3] 删除失败: {e}")
            return False
