"""飞书群自定义机器人 webhook 客户端（由 oil_price/modules/feishu.py 迁入）。

仅保留 webhook 通道：目标串解析见 hub.targets；本模块负责加签、发送与脱敏展示。
外联一律经 hub.netguard.guarded_request（公网解析校验 + IP 直连防 rebinding）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import time
import urllib.parse
from typing import Any

from .models import Target
from .netguard import NetGuardError, guarded_request
from .targets import TARGET_FEISHU_WEBHOOK
from .targets import mask_target as _targets_mask_target

# 官方机器人 webhook 仅有的两个域（国内版 / 国际版），其余一律拒绝
HOOK_HOSTS = ("open.feishu.cn", "open.larksuite.com")
_HOOK_PATH = "/open-apis/bot/v2/hook/"
API_TIMEOUT = 20
USER_AGENT = "Mozilla/5.0"


class FeishuError(RuntimeError):
    """飞书推送失败（网络 / 平台错误 / 业务错误）。"""


def mask_target(target: Any) -> str:
    """目标脱敏展示（复用 hub.targets.mask_target；兼容 dict 形态的 webhook 目标）。"""
    if isinstance(target, Target):
        return _targets_mask_target(target)
    if not isinstance(target, dict):
        return "目标"
    kind = str(target.get("kind") or "")
    webhook = target if kind == "webhook" else None
    return _targets_mask_target(
        Target(
            kind=TARGET_FEISHU_WEBHOOK if webhook is not None else kind,
            identity=str(target.get("id") or ""),
            raw="",
            webhook=webhook,
        )
    )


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
    except (OSError, http.client.HTTPException) as e:
        raise FeishuError(f"网络请求失败: {e}") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise FeishuError(f"响应解析失败(HTTP {status}): {e}") from e
    if not isinstance(data, dict):
        raise FeishuError(f"响应解析失败(HTTP {status}): 返回内容不是 JSON 对象")
    code = data.get("code", data.get("StatusCode"))
    if code not in (0, None):
        raise FeishuError(
            f"飞书返回 {code}: {data.get('msg') or data.get('msgZh') or '未知错误'}"
        )
    return data


def send_webhook(target: dict, text: str) -> None:
    """群自定义机器人发文字消息；有加签密钥时按官方算法签名（timestamp+sign）。"""
    u = urllib.parse.urlsplit(str(target["url"]))
    if u.scheme != "https" or u.hostname not in HOOK_HOSTS:
        raise FeishuError("webhook 须为 open.feishu.cn / open.larksuite.com 官方机器人地址")
    if not u.path.startswith(_HOOK_PATH) or len(u.path) <= len(_HOOK_PATH):
        raise FeishuError("webhook 路径不合法（应为 /open-apis/bot/v2/hook/xxx）")
    # query 原样保留（如有），避免丢弃机器人地址上的附加参数
    path = f"{u.path}?{u.query}" if u.query else u.path
    payload: dict = {"msg_type": "text", "content": {"text": text}}
    if target.get("secret"):
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = sign_secret(target["secret"], ts)
    _request(
        u.hostname,
        "POST",
        path,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
        },
    )
