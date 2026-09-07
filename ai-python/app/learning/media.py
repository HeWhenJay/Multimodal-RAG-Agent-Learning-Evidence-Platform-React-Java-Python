"""短期签名的学习视频播放地址。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time


_PROCESS_SECRET = secrets.token_bytes(32)
DEFAULT_TTL_SECONDS = 60 * 60


def issue_learning_media_ticket(
    material_id: int,
    user_id: str,
    *,
    now: int | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    """签发只允许读取一份用户资料的短期票据，不在 URL 中暴露登录令牌。"""
    issued_at = int(time.time() if now is None else now)
    payload = json.dumps(
        {"materialId": int(material_id), "userId": str(user_id), "expiresAt": issued_at + ttl_seconds},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded = _base64url_encode(payload)
    signature = hmac.new(_signing_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_base64url_encode(signature)}"


def verify_learning_media_ticket(ticket: str, material_id: int, *, now: int | None = None) -> str:
    """校验签名、资料 ID 和有效期，返回票据绑定的用户 ID。"""
    encoded, separator, encoded_signature = str(ticket or "").partition(".")
    if not separator or not encoded or not encoded_signature:
        raise ValueError("invalid learning media ticket")
    expected = hmac.new(_signing_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
    try:
        actual = _base64url_decode(encoded_signature)
        payload = json.loads(_base64url_decode(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid learning media ticket") from exc
    if not hmac.compare_digest(expected, actual) or not isinstance(payload, dict):
        raise ValueError("invalid learning media ticket")
    current = int(time.time() if now is None else now)
    try:
        ticket_material_id = int(payload["materialId"])
        expires_at = int(payload["expiresAt"])
        user_id = str(payload["userId"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid learning media ticket") from exc
    if ticket_material_id != material_id or expires_at < current or not user_id:
        raise ValueError("expired or mismatched learning media ticket")
    return user_id


def _signing_secret() -> bytes:
    configured = os.getenv("LEARNING_MEDIA_SIGNING_SECRET", "").strip()
    return configured.encode("utf-8") if configured else _PROCESS_SECRET


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _base64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.b64decode(value + padding, altchars=b"-_", validate=True)
