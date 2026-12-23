"""推送目标解析与能力。

由 astrbot_plugin_oil_price/modules/pushtarget.py（及 feishu.parse_target）迁入，
保持原有识别顺序与文案：

  umo            AstrBot 统一会话源：纯数字 QQ 号/群号按 group 语义补 default: 前缀；
                 含冒号的任意平台完整 UMO 原样通过（必须先于飞书 ID 形态判断，
                 如微信 UMO 含 @im.wechat、会话 ID 可能以 ou_/oc_ 开头）。
  feishu_webhook 飞书群自定义机器人（https 官方域名 + /open-apis/bot/v2/hook/xxx，
                 可选 ##加签密钥），仅文字能力。

目标能力（caps）：umo = {text, image}；feishu_webhook = {text}。
"""

from __future__ import annotations

import re
import urllib.parse

from .models import Target

TARGET_UMO = "umo"
TARGET_FEISHU_WEBHOOK = "feishu_webhook"

# 纯数字 QQ 号/群号补前缀用
GROUP_TARGET_PREFIX = "default:GroupMessage:"
PRIVATE_TARGET_PREFIX = "default:FriendMessage:"

# 飞书官方机器人 webhook 仅有的两个域（国内版 / 国际版）
HOOK_HOSTS = ("open.feishu.cn", "open.larksuite.com")
_HOOK_PATH = "/open-apis/bot/v2/hook/"
# 中国大陆手机号（与纯数字 QQ 号无法互斥，按原实现归入飞书 ID 形态拒绝）
_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")


def _parse_feishu_webhook(raw: str) -> tuple[dict | None, str]:
    """单条目标串 → (webhook dict 或 None, 错误说明)。仅识别 webhook。"""
    t = str(raw or "").strip()
    if not t:
        return None, "目标为空"
    if "##" in t:
        t, _, secret = t.partition("##")
        t = t.strip()
    else:
        secret = ""
    if t.startswith(("http://", "https://")):
        u = urllib.parse.urlsplit(t)
        if u.scheme != "https" or u.hostname not in HOOK_HOSTS:
            return None, "webhook 须为 open.feishu.cn / open.larksuite.com 官方机器人地址"
        if not u.path.startswith(_HOOK_PATH) or len(u.path) <= len(_HOOK_PATH):
            return None, "webhook 路径不合法（应为 /open-apis/bot/v2/hook/xxx）"
        return {"kind": "webhook", "url": t, "secret": secret}, ""
    if t.startswith(("ou_", "oc_", "on_")) or "@" in t or t.isdigit():
        return None, "飞书个人/群消息请填完整 UMO（平台:类型:ID），可从会话选择器点选"
    return None, "无法识别（webhook 地址或完整 UMO）"


def _pack(
    kind: str,
    raw: str,
    *,
    umo: str | None = None,
    webhook: dict | None = None,
) -> Target:
    if kind == TARGET_UMO:
        identity = umo or ""
        caps = {"text", "image"}
    else:
        f = webhook or {}
        secret = f.get("secret") or ""
        identity = str(f.get("url") or "") + (f"##{secret}" if secret else "")
        caps = {"text"}
    return Target(
        kind=kind,
        identity=identity,
        raw=raw,
        umo=umo,
        webhook=webhook,
        caps=caps,
    )


def resolve_target(raw: str, group: bool = True) -> tuple[Target | None, str]:
    """通用目标串 → (Target 或 None, 错误说明)。

    group=True 群聊目标：QQ 群号 / 完整 UMO / 飞书 webhook；
    group=False 个人目标：QQ 号 / 完整 UMO。
    """
    t = str(raw or "").strip()
    if not t:
        return None, "目标为空"
    # 1) URL：仅认飞书官方 webhook
    if t.startswith(("http://", "https://")):
        f, err = _parse_feishu_webhook(t)
        if not f or f.get("kind") != "webhook":
            return None, err or "webhook 仅支持飞书官方自定义机器人地址"
        return _pack(TARGET_FEISHU_WEBHOOK, t, webhook=f), ""
    # 2) 显式 URL（任意 scheme://）：仅 http(s) 已在上面处理，其余一律拒绝
    if "://" in t:
        return None, "无法识别的地址协议（仅支持 http/https 链接或完整 UMO）"
    # 3) 完整 UMO：含冒号的非 URL 串原样通过（必须先于飞书 ID 形态判断）
    if ":" in t:
        return _pack(TARGET_UMO, t, umo=t), ""
    # 3) 飞书 ID 形态（ou_/oc_/on_/手机号/邮箱）：不再是目标，提示改用完整 UMO
    if t.startswith(("ou_", "oc_", "on_")) or "@" in t or _MOBILE_RE.match(t):
        return None, "飞书个人/群消息请填完整 UMO（平台:类型:ID），可从会话选择器点选"
    # 4) 纯数字：QQ 号/群号（按列表语义补前缀）；其余无法识别
    if t.isdigit():
        umo = (GROUP_TARGET_PREFIX if group else PRIVATE_TARGET_PREFIX) + t
        return _pack(TARGET_UMO, t, umo=umo), ""
    return None, "无法识别（QQ号/群号、完整UMO、飞书webhook）"


def target_capabilities(target: Target) -> set[str]:
    """目标能力集合（架构 §9.1：{text, image}）。"""
    if target.caps:
        return set(target.caps)
    if target.kind == TARGET_UMO:
        return {"text", "image"}
    return {"text"}


def mask_target(target: Target) -> str:
    """目标脱敏展示：日志与审计不落 webhook 地址、加签密钥等敏感信息。"""
    if target.kind == TARGET_FEISHU_WEBHOOK:
        url = str((target.webhook or {}).get("url") or "")
        tail = url[-4:] if url else ""
        return f"feishu_webhook(…{tail})"
    if target.kind == TARGET_UMO:
        return str(target.umo or target.identity or "umo")
    return f"{target.kind}({target.identity[:6]}…)"
