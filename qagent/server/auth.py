"""内网共享 Token。未配置则开发模式放行。"""

from __future__ import annotations

import hmac
import os


def configured_token() -> str:
    return os.environ.get("QAGENT_TOKEN", "").strip()


def owner_from_headers(headers: dict[str, str]) -> str:
    return (
        headers.get("X-User")
        or headers.get("X-Feishu-User")
        or "anonymous"
    ).strip() or "anonymous"


def authorize(headers: dict[str, str]) -> tuple[bool, str]:
    expected = configured_token()
    if not expected:
        return True, owner_from_headers(headers)
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif headers.get("X-QAgent-Token"):
        token = headers["X-QAgent-Token"].strip()
    # 常量时间比较，避免逐字符计时侧信道；encode 兼容非 ASCII 输入
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        return False, ""
    return True, owner_from_headers(headers)
