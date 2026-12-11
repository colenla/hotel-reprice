from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from .errors import TransportError
from .model import ALLOWED_ENDPOINT, ALLOWED_REVERIFY_ENDPOINT


def live_poster(endpoint: str, token_file: Path):
    if endpoint != ALLOWED_ENDPOINT:
        raise TransportError("ENDPOINT", "只允许测试机本机既有接价地址。没有新开公网入口。")
    return _poster(endpoint, token_file)


def live_reverify_poster(endpoint: str, token_file: Path):
    if endpoint != ALLOWED_REVERIFY_ENDPOINT:
        raise TransportError("ENDPOINT", "复核只允许测试机本机既有地址。没有新开公网入口，也不会改走改价接口。")
    return _poster(endpoint, token_file)


def _poster(endpoint: str, token_file: Path):
    def post(raw: bytes) -> dict:
        token = _token(token_file)
        request = urllib.request.Request(
            endpoint,
            data=raw,
            method="POST",
            headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                body = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raise TransportError("HTTP_ERROR", f"接价返回 HTTP {exc.code}。价格保持 pending。") from exc
        except urllib.error.URLError as exc:
            raise TransportError("HTTP_ERROR", "接价连接失败。价格保持 pending。") from exc
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise TransportError("POST_RESPONSE", "接价响应不是 JSON。没有记 delivered。") from exc
        data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
        if not isinstance(data, dict):
            raise TransportError("POST_RESPONSE", "接价响应没有数据。没有记 delivered。")
        data = dict(data)
        data["_httpStatus"] = status
        return data
    return post


def _token(path: Path) -> str:
    if not path.is_file():
        raise TransportError("TOKEN_UNUSABLE", "VPS 本机没有接价凭据文件。没有读取共享目录里的凭据。")
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("KEYI_PRICING_PUSH_TOKEN="):
        text = text.split("=", 1)[1].strip().strip('"')
    if len(text) < 32 or "\n" in text:
        raise TransportError("TOKEN_UNUSABLE", "接价凭据不可用。没有把它写进 ACK。")
    return text
