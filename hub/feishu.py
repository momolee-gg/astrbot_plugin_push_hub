"""飞书群自定义机器人 webhook 客户端（由 oil_price/modules/feishu.py 迁入）。

仅保留 webhook 通道：目标串解析见 hub.targets；本模块负责加签、发送与脱敏展示。
外联一律经 hub.netguard.guarded_request（公网解析校验 + IP 直连防 rebinding）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.parse

from .netguard import NetGuardError, guarded_request

# 官方机器人 webhook 仅有的两个域（国内版 / 国际版），其余一律拒绝
HOOK_HOSTS = ("open.feishu.cn", "open.larksuite.com")
_HOOK_PATH = "/open-apis/bot/v2/hook/"
API_TIMEOUT = 20
USER_AGENT = "Mozilla/5.0"


class FeishuError(RuntimeError):
    """飞书推送失败（网络 / 平台错误 / 业务错误）。"""


def mask_target(target: dict) -> str:
    """目标脱敏展示：日志不落 webhook 地址与加签密钥。"""
    if not isinstance(target, dict):
        return "目标"
    if target.get("kind") == "webhook":
        return f"webhook(…{str(target.get('url', ''))[-4:]})"
    return f"{target.get('kind')}({str(target.get('id'))[:6]}…)"


def sign_secret(secret: str, timestamp: int) -> str:
    """官方加签算法：HMAC-SHA256，密钥 f"{timestamp}\n{secret}"、消息为空，再 base64。"""
    key = f"{timestamp}\n{secret}".encode("utf-8")
    return base64.b64encode(hmac.new(key, digestmod=hashlib.sha256).digest()).decode()


def _request(
    host: str,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    """白名单域请求 + JSON 解析；网络层异常与平台错误统一抛 FeishuError。"""
    if host not in HOOK_HOSTS:
        raise FeishuError(f"非飞书官方域名: {host}")
    try:
        status, raw = guarded_request(
            host, method, path, timeout=API_TIMEOUT, body=body, headers=headers
        )
    except NetGuardError as e:
        raise FeishuError(f"出网守卫拒绝: {e}") from e
    except Exception as e:
        raise FeishuError(f"网络请求失败: {e}") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise FeishuError(f"响应解析失败(HTTP {status}): {e}") from e
    code = data.get("code", data.get("StatusCode"))
    if code not in (0, None):
        raise FeishuError(
            f"飞书返回 {code}: {data.get('msg') or data.get('msgZh') or '未知错误'}"
        )
    return data


def send_webhook(target: dict, text: str) -> None:
    """群自定义机器人发文字消息；有加签密钥时按官方算法签名（timestamp+sign）。"""
    u = urllib.parse.urlsplit(target["url"])
    if u.hostname not in HOOK_HOSTS:
        raise FeishuError("webhook 须为 open.feishu.cn / open.larksuite.com 官方机器人地址")
    payload: dict = {"msg_type": "text", "content": {"text": text}}
    if target.get("secret"):
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = sign_secret(target["secret"], ts)
    _request(
        u.hostname,
        "POST",
        u.path,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
        },
    )
