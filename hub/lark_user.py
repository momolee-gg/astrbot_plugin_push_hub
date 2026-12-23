"""飞书私聊对方昵称解析（可选增强）。

私聊会话在 AstrBot 侧往往只有 open_id 片段（如 `ou_fd57d`），真实昵称只在飞书侧。
本模块复用运行中的飞书适配器客户端（`platform_insts[*].lark_api`，回退 `lark_client`）
按 open_id 异步查询一次用户基本信息（`contact.v3.user.aget`），结果做进程内缓存；
任何失败（无客户端 / 无权限 / 接口返回失败 / 超时）都只记一次 warning 并返回空，
由调用方回退到 UMO 展示。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api import logger

_CACHE: dict[str, tuple[str, float]] = {}
_NAME_TTL = 6 * 3600.0
_EMPTY_TTL = 600.0
_FETCH_TIMEOUT = 5.0


def private_open_id(umo: str) -> str:
    """从 UMO 取飞书私聊的 open_id（`平台:FriendMessage:ou_xxx`）；不匹配返回空串。"""
    parts = str(umo or "").split(":")
    if len(parts) < 3:
        return ""
    scope = parts[1].strip().lower()
    target = parts[2].strip()
    if scope != "friendmessage" or not target.startswith("ou_"):
        return ""
    return target


def _iter_lark_clients(context: Any):
    """运行中的飞书适配器客户端（优先 lark_api，回退 lark_client）。"""
    try:
        insts = (
            getattr(getattr(context, "platform_manager", None), "platform_insts", None)
            or []
        )
    except Exception:
        insts = []
    for inst in insts:
        client = getattr(inst, "lark_api", None)
        if client is None:
            client = getattr(inst, "lark_client", None)
        if client is None:
            continue
        try:
            meta = inst.meta()
            pid = str(getattr(meta, "id", "") or "").lower()
            pname = str(getattr(meta, "name", "") or "").lower()
        except Exception:
            pid = pname = ""
        if any(tag in pid or tag in pname for tag in ("lark", "feishu")):
            yield client


async def _fetch_user_name(client: Any, open_id: str) -> str:
    """异步调用飞书通讯录接口取用户昵称 nickname（需 contact 用户基本信息权限）。

    失败（加载失败 / 接口返回失败 / 异常 / 超时）返回空串并记一次 warning；
    日志只包含 open_id 与飞书返回的 code / msg 或异常类型，不打印任何凭据。
    """
    try:
        from lark_oapi.api.contact.v3 import GetUserRequest  # type: ignore
    except Exception as exc:
        logger.warning(
            f"[推送中心][lark_user] 加载飞书通讯录接口失败 open_id={open_id}: "
            f"{type(exc).__name__}"
        )
        return ""
    request = GetUserRequest.builder().user_id(open_id).user_id_type("open_id").build()
    try:
        response = await asyncio.wait_for(
            client.contact.v3.user.aget(request), timeout=_FETCH_TIMEOUT
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[推送中心][lark_user] 查询飞书昵称超时 open_id={open_id}（>{_FETCH_TIMEOUT}s）"
        )
        return ""
    except Exception as exc:
        logger.warning(
            f"[推送中心][lark_user] 查询飞书昵称异常 open_id={open_id}: "
            f"{type(exc).__name__}: {exc}"
        )
        return ""
    success = callable(getattr(response, "success", None)) and bool(response.success())
    data = getattr(response, "data", None)
    user = getattr(data, "user", None) if data is not None else None
    if not success or user is None:
        logger.warning(
            f"[推送中心][lark_user] 查询飞书昵称失败 open_id={open_id}: "
            f"code={getattr(response, 'code', None)} msg={getattr(response, 'msg', None)}"
        )
        return ""
    # 只取用户昵称（nickname）；不取企业内显示名（name），取不到就留空由前端回退 UMO。
    return str(getattr(user, "nickname", "") or "").strip()


async def resolve_private_names(context: Any, umos: Any) -> dict[str, str]:
    """为缺名的飞书私聊会话查对方昵称 → {umo: 昵称}；失败 / 无权限 / 超时一律不返回。"""
    result: dict[str, str] = {}
    targets: list[tuple[str, str]] = []
    now = time.monotonic()
    for umo in umos or []:
        open_id = private_open_id(umo)
        if not open_id:
            continue
        cached = _CACHE.get(umo)
        if cached and cached[1] > now:
            if cached[0]:
                result[umo] = cached[0]
            continue
        targets.append((umo, open_id))
    if not targets:
        return result
    clients = list(_iter_lark_clients(context))
    if not clients:
        logger.warning(
            f"[推送中心][lark_user] 未找到可用的飞书适配器客户端，跳过 {len(targets)} 个会话昵称查询"
        )
        return result
    for umo, open_id in targets:
        name = ""
        for client in clients:
            try:
                name = await _fetch_user_name(client, open_id)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][lark_user] 查询昵称失败 {umo}: {type(exc).__name__}: {exc}"
                )
                name = ""
            if name:
                break
        _CACHE[umo] = (name, now + (_NAME_TTL if name else _EMPTY_TTL))
        if name:
            result[umo] = name
    return result
