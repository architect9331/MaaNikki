"""Pure Pear-Pal public map protocol constants, HTTP request, and raw Snappy decoder.

Endpoint/coordinate conventions and raw Snappy decoding adapted from Whimbox
2a75df8 (GPL-3.0); see THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

import json
import urllib.request

SERVERS = {
    "cn": {
        "api": "https://myl-api.nuanpaper.com",
        "page": "https://myl.nuanpaper.com/tools/map",
        "js_hosts": {"myl.nuanpaper.com", "assets.papegames.com"},
        "client_key": "nikki5CN",
        "default_client_id": 1106,
        "cache_name": "public.json",
    },
    "global": {
        "api": "https://pearpal-api.infoldgames.com",
        "page": "https://pearpal.infoldgames.com/tools/map",
        "js_hosts": {"pearpal.infoldgames.com", "assets.infoldgames.com"},
        "client_key": "nikki5Other",
        "default_client_id": 1116,
        "cache_name": "public_global.json",
    },
}
API = SERVERS["cn"]["api"]
PAGE = SERVERS["cn"]["page"]
CICIA_STAGE = "12000043"
WORLDS = {
    "1": "miraland",
    # This Cicia stage has world-space coordinates but no overworld entrance.
    CICIA_STAGE: "miraland",
    "4020034": "wanxiang",
    "10000001": "firework",
    "10000002": "serenity",
    "10000010": "danqing",
}
LIMIT = 32 * 1024 * 1024


class DataError(ValueError):
    pass


class AuthError(DataError):
    """Explicit authentication/session expiry returned by PearPal or unreadable credentials."""


def _is_auth_failure(value: dict) -> bool:
    code = value.get("code")
    if code in (None, 0):
        return False
    if code in (401, 1801, "401", "1801"):
        return True
    text = str(value.get("info") or value.get("msg") or value.get("message") or "").lower()
    if not text:
        return False
    has_auth = any(word in text for word in ("token", "登录", "登陆", "身份", "鉴权", "认证", "auth", "openid"))
    has_invalid = any(
        word in text
        for word in ("过期", "无效", "失效", "失败", "错误", "invalid", "expired", "unauthorized", "fail")
    )
    return (
        (has_auth and has_invalid)
        or "未登录" in text
        or "请先登录" in text
        or "请重新登录" in text
        or "not logged" in text
        or "need login" in text
        or "login required" in text
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DataError("美鸭梨接口地址发生变化，请稍后重试。")


def request(url, payload=None, *, accept="application/json"):
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    headers = {"User-Agent": "MaaNikki-Map/1.0", "Accept": accept}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as response:
            raw = response.read(LIMIT + 1)
    except DataError:
        raise
    except Exception as error:
        # urllib exceptions can include request details; keep credentials out of diagnostics.
        raise DataError(f"美鸭梨连接失败（{type(error).__name__}）。") from None
    if len(raw) > LIMIT:
        raise DataError("美鸭梨地图数据过大。")
    return raw


def decode(raw):
    if raw.lstrip().startswith((b"{", b"[")):
        value = json.loads(raw)
    else:
        index, length, shift = 0, 0, 0
        while True:
            if index >= len(raw) or shift > 28:
                raise DataError("地图压缩数据无效。")
            byte = raw[index]
            index += 1
            length |= (byte & 127) << shift
            if byte < 128:
                break
            shift += 7
        if length > LIMIT:
            raise DataError("地图解压数据过大。")
        output = bytearray()
        while index < len(raw):
            tag = raw[index]
            index += 1
            kind = tag & 3
            count = tag >> 2
            if kind == 0:
                if count >= 60:
                    size = count - 59
                    if index + size > len(raw):
                        raise DataError("地图压缩数据不完整。")
                    count = int.from_bytes(raw[index:index + size], "little")
                    index += size
                count += 1
                if index + count > len(raw) or len(output) + count > length:
                    raise DataError("地图压缩数据不完整。")
                output.extend(raw[index:index + count])
                index += count
            else:
                size = {1: 1, 2: 2, 3: 4}[kind]
                if index + size > len(raw):
                    raise DataError("地图压缩数据不完整。")
                offset = int.from_bytes(raw[index:index + size], "little")
                index += size
                if kind == 1:
                    offset |= (tag & 224) << 3
                    count = 4 + ((tag >> 2) & 7)
                else:
                    count += 1
                if offset <= 0 or offset > len(output) or len(output) + count > length:
                    raise DataError("地图压缩数据无效。")
                block = bytes(output[-offset:])
                output.extend((block * ((count + offset - 1) // offset))[:count])
        if len(output) != length:
            raise DataError("地图解压长度无效。")
        value = json.loads(output)
    if not isinstance(value, dict):
        raise DataError("美鸭梨接口返回格式无效，稍后重试。")
    if value.get("code") not in (None, 0):
        if _is_auth_failure(value):
            raise AuthError("美鸭梨登录已过期，请重新登录。")
        raise DataError("美鸭梨接口暂不可用，稍后自动重试。")
    return value


def localized_text(value):
    for _ in range(2):
        if isinstance(value, str) and value.strip().startswith(("\"", "[", "{")):
            try:
                value = json.loads(value)
            except ValueError:
                break
    if isinstance(value, list):
        for entry in value:
            if isinstance(entry, dict) and str(entry.get("lang", "")).lower() == "zh-cn":
                return str(entry.get("text") or "").strip()
        for entry in value:
            if isinstance(entry, dict) and entry.get("text"):
                return str(entry["text"]).strip()
        return ""
    return str(value).strip() if isinstance(value, str) else ""
