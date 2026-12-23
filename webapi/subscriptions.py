"""Web API：订阅总览 / 订阅项读取 / 订阅管理。"""

from __future__ import annotations

import asyncio
import unicodedata

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..handlers.common import DEFAULT_TIME_HHMM
from ..hub import insights
from ..hub.flow import expand_subscribe_variants
from ..hub.lark_user import private_open_id, resolve_private_names
from ..hub.models import FREQUENCIES, SubscriptionItem
from ..hub.planner import variant_effective_schedule
from ..hub.planner import variant_key as planner_variant_key
from ..hub.sessions import resolve_session_names
from ..hub.subscription import (
    SubscriptionAlreadyExists,
    SubscriptionDenied,
    default_params,
    normalize_params,
)
from .common import _web_endpoint

# 采集会话名时等待 AstrBot 数据库的上限（秒）：超时按无名称退化，避免订阅列表页被拖住
_SESSION_NAMES_TIMEOUT = 5.0


class WebSubscriptionsMixin:
    def _validate_update_variants(
        self,
        provider: object,
        params: dict,
        frequency: str,
        weekdays: list[int],
        time_hhmm: str,
    ):
        """校验多选参数展开后的各变体调度（调度期 planner 按同一规则展开）。

        返回 (variants, 错误响应)；校验失败时 variants 为空。
        """
        schedule_hook = getattr(provider, "variant_schedule", None)
        variants: list[dict] = []
        seen_keys: set[str] = set()
        try:
            for raw_variant in expand_subscribe_variants(provider, params):
                variant_params = dict(raw_variant)
                vkey = planner_variant_key(variant_params)
                if vkey in seen_keys:
                    continue
                seen_keys.add(vkey)
                v_frequency, v_weekdays, v_time = variant_effective_schedule(
                    provider,
                    variant_params,
                    frequency,
                    list(weekdays),
                    time_hhmm,
                )
                v_frequency = str(v_frequency or "").strip().lower()
                if v_frequency not in FREQUENCIES:
                    return [], error_response("无效的推送频率", status_code=400)
                if v_frequency != "weekly":
                    v_weekdays = []
                else:
                    variant_days: set[int] = set()
                    for entry in v_weekdays:
                        if not self._is_int(entry) or entry < 1 or entry > 7:
                            return [], error_response("星期取值应为 1-7", status_code=400)
                        variant_days.add(entry)
                    if not variant_days:
                        return [], error_response("每周推送请至少选择一天", status_code=400)
                    v_weekdays = sorted(variant_days)
                if v_frequency == "event" and not getattr(provider, "events", None):
                    return [], error_response("该内容源不支持事件触发", status_code=400)
                normalized_time = self._normalize_time(v_time)
                if normalized_time is None:
                    return [], error_response("时间格式应为 HH:MM", status_code=400)
                variants.append(
                    {
                        "params": variant_params,
                        "variant_key": vkey,
                        "frequency": v_frequency,
                        "weekdays": v_weekdays,
                        "time_hhmm": normalized_time,
                    }
                )
        except SubscriptionDenied as exc:
            return [], error_response(str(exc) or "参数不合法", status_code=400)
        if not variants:
            return [], error_response("参数有误：未生成可订阅的内容", status_code=400)
        # 事件/暂停频率守卫：可调度类型不能被钩子静默保留为 event/off
        if callable(schedule_hook) and frequency in ("event", "off"):
            for variant in variants:
                if variant["frequency"] not in ("event", "off"):
                    continue
                base_freq = variant_effective_schedule(
                    provider,
                    variant["params"],
                    "daily",
                    [],
                    time_hhmm,
                )[0]
                if base_freq not in ("event", "off"):
                    return [], error_response(
                        "当前频率为「仅事件触发/暂停」，无法用于该播报类型，请选择每天或每周",
                        status_code=400,
                    )
        return variants, None

    async def _collect_session_names(self) -> dict[str, dict]:
        """为订阅主体采集会话显示名（只读）。

        名称数据仅供订阅总览展示；AstrBot DB / seen_sessions 任何异常只记 warning
        并退化为空名称，绝不让订阅列表接口因此报错。

        群聊名称同时读取 AstrBot umo_aliases（get_umo_aliases 按 UMO 精确查询，
        避免 get_umo_senders 按发送者去重后同一发送者所在多个群缺失别名）；
        飞书私聊始终尝试用通讯录 nickname 覆盖平台别名（auto_name 可能是企业显示名）。
        """
        umos: list[str] = []
        seen_rows: list = []
        try:
            for row in self.db.query("SELECT umo, identity FROM subscriptions"):
                umo = str(row["umo"] or row["identity"] or "")
                if umo and umo not in umos:
                    umos.append(umo)
            if umos:
                placeholders = ",".join("?" for _ in umos)
                try:
                    seen_rows = [
                        dict(row)
                        for row in self.db.query(
                            "SELECT umo, label, kind, group_name FROM seen_sessions "
                            f"WHERE umo IN ({placeholders})",
                            tuple(umos),
                        )
                    ]
                except Exception as exc:
                    # 旧库尚未迁移 v8（无 group_name 列）时退回旧列查询
                    logger.warning(
                        f"[推送中心][subscriptions] 读取 seen_sessions 含 group_name 失败，回退旧列: {exc}"
                    )
                    seen_rows = [
                        dict(row)
                        for row in self.db.query(
                            "SELECT umo, label, kind FROM seen_sessions "
                            f"WHERE umo IN ({placeholders})",
                            tuple(umos),
                        )
                    ]
        except Exception as exc:
            logger.warning(f"[推送中心][subscriptions] 读取 seen_sessions 失败: {exc}")
            seen_rows = []
        records: list = []
        alias_records: list = []
        db = None
        try:
            db = self.context.get_db()
        except Exception as exc:
            logger.warning(f"[推送中心][subscriptions] 获取 AstrBot 数据库失败: {exc}")
        if db is not None:
            if hasattr(db, "get_umo_senders"):
                try:
                    records = await asyncio.wait_for(
                        db.get_umo_senders("", 500), timeout=_SESSION_NAMES_TIMEOUT
                    )
                except Exception as exc:
                    logger.warning(f"[推送中心][subscriptions] 读取 UMO 发送者失败: {exc}")
                    records = []
            if umos and hasattr(db, "get_umo_aliases"):
                try:
                    alias_records = list(
                        await asyncio.wait_for(
                            db.get_umo_aliases(umos), timeout=_SESSION_NAMES_TIMEOUT
                        )
                        or []
                    )
                except Exception as exc:
                    logger.warning(f"[推送中心][subscriptions] 读取 UMO 别名失败: {exc}")
                    alias_records = []
        try:
            names = resolve_session_names(records, seen_rows, alias_records)
        except Exception as exc:
            logger.warning(f"[推送中心][subscriptions] 解析会话名称失败: {exc}")
            return {}
        # 飞书私聊：通讯录 nickname 优先于平台别名（auto_name 可能是企业显示名）
        try:
            private_targets = [
                umo
                for umo in umos
                if private_open_id(umo)
                and (names.get(umo) or {}).get("scope", "private") == "private"
            ]
            if private_targets:
                fetched = await resolve_private_names(self.context, private_targets)
                for umo, name in fetched.items():
                    entry = names.setdefault(
                        umo,
                        {
                            "name": "",
                            "source": "",
                            "members": [],
                            "member_count": 0,
                            "scope": "private",
                        },
                    )
                    entry["name"] = name
                    entry["source"] = "feishu"
        except Exception as exc:
            logger.warning(f"[推送中心][subscriptions] 查询飞书私聊昵称失败: {exc}")
        return names

    @_web_endpoint
    async def _web_subscriptions_list(self):
        """订阅总览（只读）：主体 + 订阅项 + 汇总 + 过滤。"""
        search = str(request.query.get("search", "") or "").strip()
        provider_id = str(request.query.get("provider_id", "") or "").strip()
        status = str(request.query.get("status", "all") or "all").strip().lower()
        if status not in ("all", "active", "paused", "blocked"):
            return error_response("无效的状态筛选", status_code=400)
        page = self._query_int(request.query.get("page", 1), 1)
        page_size = self._query_int(request.query.get("page_size", 10), 10)
        try:
            session_names = await self._collect_session_names()
        except Exception as exc:
            logger.warning(f"[推送中心][subscriptions] 采集会话名称失败: {exc}")
            session_names = {}
        try:
            result = insights.overview_subscriptions(
                self.db,
                self.registry,
                self.prefs,
                search=search,
                provider_id=provider_id,
                status=status,
                page=page,
                page_size=page_size,
                session_names=session_names,
            )
        except Exception as exc:
            return self._server_error("读取订阅列表失败", exc)
        return json_response({"ok": True, **result})

    @_web_endpoint
    async def _web_subscription_item_get(self):
        """订阅项配置读取（只读）：订阅项 + 内容源表单 schema + 订阅主体。"""
        raw_id = request.query.get("id")
        item_id: int | None = None
        if raw_id is not None and not isinstance(raw_id, bool):
            try:
                item_id = int(str(raw_id).strip())
            except (TypeError, ValueError):
                item_id = None
        if item_id is None:
            return error_response("缺少有效的订阅项 id", status_code=400)
        item = self.service.get_item(item_id)
        if item is None:
            return error_response(f"订阅项不存在: {item_id}", status_code=404)
        if item.cancelled_at:
            return error_response("订阅项已退订，无法修改配置", status_code=400)
        provider = self.registry.get(item.provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {item.provider_id}", status_code=404)
        subscription = self.service.get_subscription(item.subscription_id)
        payload = insights.build_item_detail(item, provider, subscription, self.prefs)
        return json_response({"ok": True, **payload})

    @_web_endpoint
    async def _web_subscriptions_manage(self):
        """订阅管理（POST）：暂停 / 恢复 / 批量改时间 / 批量删除 / 退订清理 / 修改配置 / 备注。"""
        payload, invalid = await self._read_json_object("无效的请求数据：缺少 action")
        if invalid is not None:
            return invalid
        raw_action = payload.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return error_response("无效的请求数据：缺少 action", status_code=400)
        action = raw_action.strip()
        username = getattr(request, "username", None)
        try:
            if action in ("pause_item", "resume_item"):
                raw_id = payload.get("item_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 item_id", status_code=400)
                item = self.service.get_item(raw_id)
                if item is None or item.cancelled_at:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                subscription = self.service.get_subscription(item.subscription_id)
                actor = self._web_actor(subscription, username)
                enabled = action == "resume_item"
                updated = self.service.set_item_enabled(raw_id, enabled, actor=actor)
                if updated is None:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "item_id": raw_id,
                        "enabled": bool(updated.enabled),
                    }
                )
            if action in ("pause_subscription", "resume_subscription"):
                raw_id = payload.get("subscription_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 subscription_id", status_code=400)
                subscription = self.service.get_subscription(raw_id)
                if subscription is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                actor = self._web_actor(subscription, username)
                new_status = "active" if action == "resume_subscription" else "paused"
                result = self.service.set_subscription_status(
                    raw_id, new_status, actor=actor
                )
                if result is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "subscription_id": raw_id,
                        "status": result.status,
                    }
                )
            if action == "rename_subscription":
                raw_id = payload.get("subscription_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 subscription_id", status_code=400)
                raw_name = payload.get("display_name")
                if raw_name is None:
                    raw_name = ""
                if not isinstance(raw_name, str):
                    return error_response("备注必须为文本", status_code=400)
                # 去掉控制字符并裁剪首尾空白；空串表示清除备注（写 NULL）
                cleaned = "".join(
                    ch for ch in raw_name if unicodedata.category(ch) != "Cc"
                ).strip()
                if len(cleaned) > 40:
                    return error_response("备注长度不能超过 40 个字", status_code=400)
                subscription = self.service.get_subscription(raw_id)
                if subscription is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                actor = self._web_actor(subscription, username)
                updated = self.service.set_subscription_display_name(
                    raw_id, cleaned, actor=actor
                )
                if updated is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "subscription_id": raw_id,
                        "display_name": updated.display_name,
                    }
                )
            if action in ("batch_pause", "batch_resume"):
                item_ids = self._parse_int_list(payload.get("item_ids"))
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                actor = self._web_batch_actor(item_ids)
                updated, missing = self.service.batch_set_item_enabled(
                    item_ids, action == "batch_resume", actor=actor
                )
                if updated == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "updated": updated,
                        "missing": missing,
                    }
                )
            if action == "batch_set_time":
                item_ids = self._parse_int_list(payload.get("item_ids"))
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                normalized_time = self._normalize_time(payload.get("time_hhmm"))
                if normalized_time is None:
                    return error_response("时间格式应为 HH:MM", status_code=400)
                actor = self._web_batch_actor(item_ids)
                updated, missing = self.service.batch_set_time(
                    item_ids, normalized_time, actor=actor
                )
                if updated == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "time_hhmm": normalized_time,
                        "updated": updated,
                        "missing": missing,
                    }
                )
            if action == "delete_items":
                raw_ids = payload.get("item_ids")
                if raw_ids is None and "item_id" in payload:
                    raw_ids = [payload.get("item_id")]
                item_ids = self._parse_int_list(raw_ids)
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                existing_ids: list[int] = []
                missing: list[int] = []
                seen: set[int] = set()
                for item_id in item_ids:
                    if item_id in seen:
                        continue
                    seen.add(item_id)
                    existing = self.service.get_item(item_id)
                    if existing is not None and not existing.cancelled_at:
                        existing_ids.append(item_id)
                    else:
                        missing.append(item_id)
                if not existing_ids:
                    return error_response("未找到对应的订阅项", status_code=404)
                actor = self._web_batch_actor(existing_ids)
                deleted = self.service.delete_items(existing_ids, actor=actor)
                if deleted == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "deleted": deleted,
                        "missing": missing,
                    }
                )
            if action == "purge_items":
                raw_ids = payload.get("item_ids")
                if raw_ids is None and "item_id" in payload:
                    raw_ids = [payload.get("item_id")]
                item_ids = self._parse_int_list(raw_ids)
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                actor = self._web_purge_actor(item_ids)
                deleted, missing = self.service.purge_cancelled_items(item_ids, actor=actor)
                if deleted == 0:
                    return error_response("未找到可删除的退订记录", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "deleted": deleted,
                        "missing": missing,
                    }
                )
            if action == "update_item":
                raw_id = payload.get("item_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 item_id", status_code=400)
                item = self.service.get_item(raw_id)
                if item is None:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                if item.cancelled_at:
                    return error_response("订阅项已退订，无法修改配置", status_code=400)
                provider = self.registry.get(item.provider_id)
                if provider is None:
                    return error_response("内容源不存在", status_code=404)

                raw_params = payload.get("params")
                if raw_params is None:
                    # 缺省 params 保留原参数（与 frequency / time_hhmm 的缺省语义一致）
                    source = (
                        dict(item.params)
                        if isinstance(item.params, dict)
                        else default_params(provider)
                    )
                elif not isinstance(raw_params, dict):
                    return error_response("params 必须是对象", status_code=400)
                else:
                    source = raw_params

                raw_frequency = payload.get("frequency")
                if raw_frequency is None:
                    frequency = item.frequency
                else:
                    if not isinstance(raw_frequency, str):
                        return error_response("无效的推送频率", status_code=400)
                    frequency = raw_frequency.strip().lower()
                    if frequency not in FREQUENCIES:
                        return error_response("无效的推送频率", status_code=400)
                if frequency == "event" and not getattr(provider, "events", None):
                    return error_response("该内容源不支持事件触发", status_code=400)

                if frequency != "weekly":
                    weekdays: list[int] = []
                else:
                    raw_weekdays = payload.get("weekdays")
                    if raw_weekdays is None:
                        raw_weekdays = []
                    if not isinstance(raw_weekdays, list):
                        return error_response("星期取值应为 1-7", status_code=400)
                    day_set: set[int] = set()
                    for entry in raw_weekdays:
                        if not self._is_int(entry) or entry < 1 or entry > 7:
                            return error_response("星期取值应为 1-7", status_code=400)
                        day_set.add(entry)
                    if not day_set:
                        return error_response("每周推送请至少选择一天", status_code=400)
                    weekdays = sorted(day_set)

                raw_time = payload.get("time_hhmm")
                if raw_time is None:
                    time_hhmm = (
                        self._normalize_time(item.time_hhmm)
                        or self._normalize_time(
                            getattr(
                                getattr(provider, "default_schedule", None),
                                "time_hhmm",
                                DEFAULT_TIME_HHMM,
                            )
                        )
                        or DEFAULT_TIME_HHMM
                    )
                else:
                    normalized_time = self._normalize_time(raw_time)
                    if normalized_time is None:
                        return error_response("时间格式应为 HH:MM", status_code=400)
                    time_hhmm = normalized_time

                try:
                    params, params_key = normalize_params(provider, source)
                except SubscriptionDenied as exc:
                    return error_response(str(exc) or "参数不合法", status_code=400)

                variants, invalid = self._validate_update_variants(
                    provider, params, frequency, weekdays, time_hhmm
                )
                if invalid is not None:
                    return invalid

                # 落库语义与 flow 一致：落库基础（多选）参数，调度期由 planner 按变体展开；
                # 仅当全部变体均为事件/暂停时落库该状态，其余保留用户选择的频率 / 星期
                scheduled_variants = [
                    variant
                    for variant in variants
                    if variant["frequency"] in ("daily", "weekly")
                ]
                if not scheduled_variants and variants[0]["frequency"] in (
                    "event",
                    "off",
                ):
                    stored_frequency = variants[0]["frequency"]
                    stored_weekdays = []
                else:
                    stored_frequency = frequency
                    stored_weekdays = list(weekdays) if frequency == "weekly" else []

                subscription = self.service.get_subscription(item.subscription_id)
                if subscription is None:
                    return error_response("订阅主体不存在", status_code=400)
                actor = self._web_actor(subscription, username)

                updated_item = SubscriptionItem(
                    id=item.id,
                    subscription_id=item.subscription_id,
                    provider_id=item.provider_id,
                    params=params,
                    params_key=params_key,
                    frequency=stored_frequency,
                    weekdays=stored_weekdays,
                    time_hhmm=time_hhmm,
                    enabled=item.enabled,
                    visibility=item.visibility,
                    owner_sender_id=item.owner_sender_id,
                )
                try:
                    saved = self.service.update_item(updated_item, actor=actor)
                except SubscriptionAlreadyExists as exc:
                    return error_response(
                        f"与已有订阅项重复（#{exc.item.id}），请修改参数或先退订已有项",
                        status_code=400,
                    )
                except SubscriptionDenied as exc:
                    return error_response(str(exc) or "操作失败", status_code=400)
                item_payload = insights.build_item_payload(saved, provider, subscription)
                return json_response({"ok": True, "action": action, "item": item_payload})
            return error_response(f"未知操作: {action}", status_code=400)
        except (SubscriptionDenied, ValueError) as exc:
            return error_response(str(exc) or "操作失败", status_code=400)
        except Exception as exc:
            logger.error(f"[推送中心][web] 订阅管理操作失败 action={action}: {exc}")
            return error_response("操作失败", status_code=500)
