"""调度器：周期 tick 处理新到期订阅项与失败重试。

设计（架构 §8）：tick 周期 30 秒；读取到期订阅项 → 生成批次计划 →
逐组构建内容（同组一次构建并共享缓存）→ 逐项幂等抢占 delivery_log →
渲染 → 投递 → 写回结果；随后处理失败重试并清理过期缓存。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any

from astrbot.api import logger

from . import settings as settings_module
from .cache import ContentCache
from .config import Prefs
from .db import now_iso
from .models import Subscription, SubscriptionItem
from .planner import (
    DueItem,
    Plan,
    RetryItem,
    build_plans,
    due_items,
    event_items,
    force_candidates,
    retry_items,
    variant_effective_schedule,
    variant_key as planner_variant_key,
)
from .provider import BuildContext, Content, Event
from .render import Renderer
from .state import ProviderState, ensure_provider_data_dir
from .targets import resolve_target

TICK_SECONDS = 30
RETRY_BACKOFF_MINUTES = 5
_ERROR_MAX_LEN = 500
_SNAPSHOT_TEXT_MAX_LEN = 4000
EVENT_POLL_DEFAULT_SECONDS = 600
EVENT_POLL_MIN_SECONDS = 60
EVENT_POLL_MAX_SECONDS = 3600
_EVENT_POLL_STATE_KEY = "__scheduler_event_poll_last_at"


def short_hash(text: Any) -> str:
    """稳定短哈希（用于带变体维度的 content_key）。"""
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:10]


class Scheduler:
    def __init__(
        self,
        db: Any = None,
        registry: Any = None,
        prefs: Any = None,
        *,
        config: Any = None,
        renderer: Any = None,
        delivery: Any = None,
        cache: Any = None,
        data_dir: str = "",
    ) -> None:
        self.db = db
        self.registry = registry
        self.data_dir = str(data_dir or "")
        if prefs is not None:
            self.prefs = prefs
        else:
            self.prefs = Prefs(config if isinstance(config, dict) else None)
        self.config = config
        if renderer is not None:
            self.renderer = renderer
        else:
            settings_getter = getattr(self.prefs, "image_settings", None)
            image_settings = settings_getter() if callable(settings_getter) else None
            self.renderer = Renderer(image_settings=image_settings)
        self.delivery = delivery
        self.cache = cache if cache is not None else ContentCache(db)
        self._stopped = False
        self._task: asyncio.Task | None = None

    # ======================== 配置 / 目标辅助 ========================

    def _provider_config(self, provider: Any) -> dict:
        if self.config is None:
            return settings_module.provider_defaults(provider)
        return settings_module.provider_values(provider, self.config)

    def _provider_enabled(self, provider: Any) -> bool:
        values = self._provider_config(provider)
        return bool(values.get("enable", True))

    @staticmethod
    def _delivery_umo(subscription: Subscription, item: SubscriptionItem) -> str:
        umo = subscription.umo or ""
        if item.visibility == "self_only" and item.owner_sender_id:
            platform = umo.split(":", 1)[0]
            if platform:
                return f"{platform}:FriendMessage:{item.owner_sender_id}"
        return umo

    @staticmethod
    def _content_payload(content: Content) -> dict:
        meta = content.meta if isinstance(content.meta, dict) else {}
        return {
            "content_key": content.content_key,
            "provider_id": content.provider_id,
            "date": content.date,
            "text": content.text,
            "image_path": content.image_path,
            "prompt": content.prompt,
            "meta": meta,
        }

    @staticmethod
    def _content_from_payload(payload: Any) -> Content | None:
        if not isinstance(payload, dict):
            return None
        content_key = payload.get("content_key")
        if not isinstance(content_key, str) or not content_key:
            return None
        meta = payload.get("meta")
        return Content(
            provider_id=str(payload.get("provider_id") or ""),
            content_key=content_key,
            date=str(payload.get("date") or ""),
            text=str(payload.get("text") or ""),
            image_path=payload.get("image_path"),
            prompt=payload.get("prompt"),
            meta=meta if isinstance(meta, dict) else {},
        )

    def _daily_limit_reached(self, subscription_id: Any, scheduled_date: str) -> bool:
        limit = int(getattr(self.prefs, "daily_delivery_limit", 0) or 0)
        if limit <= 0 or self.db is None:
            return False
        rows = self.db.query(
            "SELECT COUNT(*) AS cnt FROM delivery_log dl "
            "JOIN subscription_items i ON i.id = dl.item_id "
            "WHERE i.subscription_id = ? AND dl.scheduled_date = ? "
            "AND dl.status IN ('sent', 'pending')",
            (subscription_id, scheduled_date),
        )
        count = int(rows[0]["cnt"]) if rows else 0
        return count >= limit

    @staticmethod
    def _retry_at(now: datetime, attempts: int) -> str:
        minutes = RETRY_BACKOFF_MINUTES * max(int(attempts), 1)
        return (now + timedelta(minutes=minutes)).isoformat(timespec="seconds")

    @staticmethod
    def _end_of_day(now: datetime) -> str:
        return datetime.combine(now.date(), time(23, 59, 59)).isoformat(timespec="seconds")

    # ======================== 内容构建 ========================

    def _build_context(
        self,
        provider: Any,
        *,
        params: dict,
        date: str,
        frequency: str = "daily",
        time_hhmm: str = "08:00",
        weekdays: list[int] | None = None,
        event: Event | None = None,
        forced: bool = False,
    ) -> BuildContext:
        return BuildContext(
            params=params,
            date=date,
            config=self._provider_config(provider),
            frequency=frequency,
            time_hhmm=time_hhmm,
            weekdays=list(weekdays or []),
            cache=self.cache,
            state=ProviderState(self.db),
            data_dir=ensure_provider_data_dir(
                self.data_dir, str(getattr(provider, "id", "") or "")
            ),
            event=event,
            forced=forced,
        )

    async def _build_with_context(
        self, provider: Any, ctx: BuildContext
    ) -> tuple[Content | None, str, bool]:
        """调用 provider.build；返回 (content, error, skipped)。

        skipped=True 表示内容源主动返回 None：跳过本次计划，不写失败日志也不重试；
        抛异常时 skipped=False，由调用方按构建失败处理。
        """
        try:
            content = await provider.build(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[推送中心][scheduler] 内容构建异常 provider={provider.id} "
                f"date={ctx.date}: {exc}"
            )
            return None, f"内容构建失败: {exc}", False
        if content is None:
            return None, "内容源返回空内容", True
        return content, "", False

    def _context_for_item(
        self,
        provider: Any,
        item: SubscriptionItem,
        scheduled_date: str,
        *,
        variant_params: dict | None = None,
        event: Event | None = None,
        forced: bool = False,
    ) -> BuildContext:
        """按订阅项 + 变体参数构造一次构建/渲染共用的 BuildContext。"""
        if isinstance(variant_params, dict):
            params = dict(variant_params)
            v_freq, v_days, v_time = variant_effective_schedule(
                provider,
                params,
                item.frequency,
                item.weekdays,
                item.time_hhmm,
            )
        else:
            params = dict(item.params or {})
            v_freq = item.frequency
            v_days = list(item.weekdays or [])
            v_time = item.time_hhmm
        return self._build_context(
            provider,
            params=params,
            date=scheduled_date,
            frequency=v_freq or item.frequency,
            time_hhmm=v_time or item.time_hhmm,
            weekdays=list(v_days or []),
            event=event,
            forced=forced,
        )

    async def _build_content(
        self,
        provider: Any,
        item: SubscriptionItem,
        scheduled_date: str,
        event: Event | None = None,
        forced: bool = False,
        *,
        variant_params: dict | None = None,
    ) -> tuple[Content | None, str, bool, BuildContext]:
        ctx = self._context_for_item(
            provider,
            item,
            scheduled_date,
            variant_params=variant_params,
            event=event,
            forced=forced,
        )
        content, error, skipped = await self._build_with_context(provider, ctx)
        return content, error, skipped, ctx

    @staticmethod
    def _due_variant_key(due: DueItem) -> str:
        if due.variant_key:
            return due.variant_key
        if isinstance(due.variant, dict):
            return planner_variant_key(due.variant)
        return planner_variant_key(due.item.params or {})

    # ======================== delivery_log 写入 ========================

    @staticmethod
    def _build_error_key(
        provider_id: str, scheduled_date: str, variant_key: str = ""
    ) -> str:
        return (
            f"{provider_id}:build_error:{scheduled_date}:"
            f"{short_hash(variant_key)}"
        )

    def _log_build_failure(
        self, due: DueItem, error: str, next_retry_at: str | None
    ) -> None:
        vkey = self._due_variant_key(due)
        content_key = self._build_error_key(
            due.item.provider_id, due.scheduled_date, vkey
        )
        self.db.execute(
            "INSERT INTO delivery_log "
            "(item_id, provider_id, target_identity, content_key, scheduled_date, "
            "status, attempts, next_retry_at, error, variant_key) "
            "VALUES (?, ?, ?, ?, ?, 'failed', 1, ?, ?, ?) "
            "ON CONFLICT(item_id, content_key, scheduled_date) DO NOTHING",
            (
                due.item.id,
                due.item.provider_id,
                self._delivery_umo(due.subscription, due.item),
                content_key,
                due.scheduled_date,
                next_retry_at,
                (error or "内容构建失败")[:_ERROR_MAX_LEN],
                vkey,
            ),
        )

    def _claim_log(
        self,
        item_id: Any,
        provider_id: str,
        target_identity: str,
        content_key: str,
        scheduled_date: str,
        variant_key: str = "",
    ) -> int | None:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, scheduled_date, "
                "status, attempts, variant_key) "
                "VALUES (?, ?, ?, ?, ?, 'pending', 1, ?) "
                "ON CONFLICT(item_id, content_key, scheduled_date) DO NOTHING",
                (
                    item_id,
                    provider_id,
                    target_identity,
                    content_key,
                    scheduled_date,
                    variant_key,
                ),
            )
            if cursor.rowcount == 0:
                return None
            return int(cursor.lastrowid) if cursor.lastrowid is not None else None

    def _claim_retry(self, log_id: int) -> int | None:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE delivery_log SET status = 'pending', attempts = attempts + 1 "
                "WHERE id = ? AND status = 'failed'",
                (log_id,),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT attempts FROM delivery_log WHERE id = ?", (log_id,)
            ).fetchone()
            return int(row["attempts"]) if row is not None else None

    def _mark_sent(self, log_id: int) -> None:
        self.db.execute(
            "UPDATE delivery_log SET status = 'sent', sent_at = ?, "
            "error = NULL, next_retry_at = NULL WHERE id = ?",
            (now_iso(), log_id),
        )

    def _mark_failed(self, log_id: int, error: str, next_retry_at: str | None) -> None:
        self.db.execute(
            "UPDATE delivery_log SET status = 'failed', error = ?, next_retry_at = ? "
            "WHERE id = ?",
            ((error or "发送失败")[:_ERROR_MAX_LEN], next_retry_at, log_id),
        )

    def _store_snapshot(self, log_id: int, rendered: Any) -> None:
        """把渲染后的消息内容快照（文本 / 图片路径）写入投递日志，失败只告警。"""
        if self.db is None or log_id is None:
            return
        text = str(getattr(rendered, "text", "") or "")
        if len(text) > _SNAPSHOT_TEXT_MAX_LEN:
            text = text[:_SNAPSHOT_TEXT_MAX_LEN] + "…"
        raw_image = getattr(rendered, "image_path", None)
        image_path = str(raw_image) if raw_image else None
        try:
            self.db.execute(
                "UPDATE delivery_log SET content_text = ?, content_image_path = ? "
                "WHERE id = ?",
                (text, image_path, log_id),
            )
        except Exception as exc:
            logger.warning(
                f"[推送中心][scheduler] 写入投递内容快照失败 log_id={log_id}: {exc}"
            )

    def _retry_max(self) -> int:
        return int(getattr(self.prefs, "retry_max", 0) or 0)

    # ======================== 新到期投递 ========================

    async def _process_plan(
        self, plan: Plan, now: datetime, summary: dict, *, forced: bool = False
    ) -> None:
        provider = self.registry.get(plan.provider_id)
        if provider is None:
            logger.warning(
                f"[推送中心][scheduler] 内容源未注册，跳过 provider={plan.provider_id}"
            )
            summary["skipped"] += len(plan.items)
            return
        if not self._provider_enabled(provider):
            logger.info(
                f"[推送中心][scheduler] 内容源已停用，跳过 provider={plan.provider_id}"
            )
            summary["skipped"] += len(plan.items)
            return
        plan_items = list(plan.items)
        if forced:
            # 仅强制有效调度为 daily/weekly 的变体；event 变体由事件通道处理
            plan_items = [
                due
                for due in plan_items
                if (due.variant_frequency or due.item.frequency)
                in ("daily", "weekly")
            ]
            if not plan_items:
                return
        first = plan_items[0]
        variant_params = (
            dict(first.variant)
            if isinstance(first.variant, dict)
            else dict(first.item.params or {})
        )
        content, error, skipped, ctx = await self._build_content(
            provider,
            first.item,
            first.scheduled_date,
            forced=forced,
            variant_params=variant_params,
        )
        if content is None:
            if skipped:
                logger.info(
                    f"[推送中心][scheduler] 内容源主动跳过（build 返回 None） "
                    f"provider={plan.provider_id} items={len(plan_items)}"
                )
                summary["skipped"] += len(plan_items)
                return
            next_retry_at = self._retry_at(now, 1) if self._retry_max() > 0 else None
            for due in plan_items:
                self._log_build_failure(due, error, next_retry_at)
                summary["failed"] += 1
            return
        if self.cache is not None:
            self.cache.put(
                content.content_key,
                provider.id,
                self._content_payload(content),
                expires_at=self._end_of_day(now),
            )
        for due in plan_items:
            await self._deliver_due_item(provider, content, due, now, summary, ctx=ctx)

    async def _deliver_due_item(
        self,
        provider: Any,
        content: Content,
        due: DueItem,
        now: datetime,
        summary: dict,
        ctx: BuildContext | None = None,
    ) -> None:
        item = due.item
        subscription = due.subscription
        if self._daily_limit_reached(subscription.id, due.scheduled_date):
            summary["skipped"] += 1
            return
        delivery_umo = self._delivery_umo(subscription, item)
        log_id = self._claim_log(
            item.id,
            provider.id,
            delivery_umo,
            content.content_key,
            due.scheduled_date,
            variant_key=due.variant_key or "",
        )
        if log_id is None:
            summary["skipped"] += 1
            return
        try:
            target, err = resolve_target(delivery_umo)
            if target is None:
                self._mark_failed(log_id, err or "推送目标解析失败", None)
                summary["failed"] += 1
                return
            rendered = await self.renderer.render(provider, content, ctx)
            self._store_snapshot(log_id, rendered)
            result = await self.delivery.deliver(
                item=item,
                target=target,
                rendered=rendered,
                content_key=content.content_key,
                scheduled_date=due.scheduled_date,
            )
            if result.ok:
                self._mark_sent(log_id)
                summary["sent"] += 1
                return
            retry_max = self._retry_max()
            next_retry_at = (
                self._retry_at(now, 1) if result.retryable and 1 < retry_max else None
            )
            self._mark_failed(log_id, result.error or "发送失败", next_retry_at)
            summary["failed"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 单条投递异常 item={item.id}: {exc}")
            try:
                self._mark_failed(log_id, f"投递异常: {exc}", None)
            except Exception as log_exc:
                logger.warning(f"[推送中心][scheduler] 写入失败日志异常: {log_exc}")
            summary["failed"] += 1

    # ======================== 失败重试 ========================

    @staticmethod
    def _parse_variant_params(raw: Any) -> dict | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def _process_retry(self, retry: RetryItem, now: datetime, summary: dict) -> None:
        provider = self.registry.get(retry.item.provider_id)
        if provider is None:
            logger.warning(
                f"[推送中心][scheduler] 重试跳过：内容源未注册 "
                f"provider={retry.item.provider_id}"
            )
            summary["skipped"] += 1
            return
        if not self._provider_enabled(provider):
            summary["skipped"] += 1
            return
        new_attempts = self._claim_retry(retry.log_id)
        if new_attempts is None:
            summary["skipped"] += 1
            return
        retry_max = self._retry_max()
        try:
            variant_params = self._parse_variant_params(retry.variant_key)
            ctx = self._context_for_item(
                provider,
                retry.item,
                retry.scheduled_date,
                variant_params=variant_params,
            )
            content: Content | None = None
            if self.cache is not None:
                content = self._content_from_payload(self.cache.get(retry.content_key))
            if content is None:
                content, error, _skipped = await self._build_with_context(provider, ctx)
                if content is None:
                    next_retry_at = (
                        self._retry_at(now, new_attempts)
                        if new_attempts < retry_max
                        else None
                    )
                    self._mark_failed(retry.log_id, error, next_retry_at)
                    summary["failed"] += 1
                    return
                if self.cache is not None:
                    self.cache.put(
                        content.content_key,
                        provider.id,
                        self._content_payload(content),
                        expires_at=self._end_of_day(now),
                    )
            delivery_umo = self._delivery_umo(retry.subscription, retry.item)
            target, err = resolve_target(delivery_umo)
            if target is None:
                self._mark_failed(retry.log_id, err or "推送目标解析失败", None)
                summary["failed"] += 1
                return
            rendered = await self.renderer.render(provider, content, ctx)
            self._store_snapshot(retry.log_id, rendered)
            result = await self.delivery.deliver(
                item=retry.item,
                target=target,
                rendered=rendered,
                content_key=retry.content_key,
                scheduled_date=retry.scheduled_date,
            )
            if result.ok:
                self._mark_sent(retry.log_id)
                summary["sent"] += 1
                return
            next_retry_at = (
                self._retry_at(now, new_attempts)
                if result.retryable and new_attempts < retry_max
                else None
            )
            self._mark_failed(retry.log_id, result.error or "发送失败", next_retry_at)
            summary["failed"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 重试异常 log_id={retry.log_id}: {exc}")
            try:
                self._mark_failed(retry.log_id, f"重试异常: {exc}", None)
            except Exception as log_exc:
                logger.warning(f"[推送中心][scheduler] 写入重试失败日志异常: {log_exc}")
            summary["failed"] += 1

    async def retry_log(self, log_id: int, now: datetime | None = None) -> dict:
        """手动重试单条失败投递记录（Web 管理页）：立即执行一次投递，不等下个 tick。"""
        try:
            target_log_id = int(log_id)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "sent": False,
                "status": "",
                "error": "记录不存在",
                "attempts": 0,
                "code": 404,
            }
        rows = self.db.query("SELECT * FROM delivery_log WHERE id = ?", (target_log_id,))
        if not rows:
            return {
                "ok": False,
                "sent": False,
                "status": "",
                "error": "记录不存在",
                "attempts": 0,
                "code": 404,
            }
        row = rows[0]
        if row["status"] != "failed":
            return {
                "ok": False,
                "sent": False,
                "status": row["status"],
                "error": "仅失败的投递记录可重试",
                "attempts": int(row["attempts"] or 0),
                "code": 400,
            }
        now = now or datetime.now()
        new_attempts = self._claim_retry(target_log_id)
        if new_attempts is None:
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "记录状态已变化，请刷新后重试",
                "attempts": int(row["attempts"] or 0),
                "code": 400,
            }

        item_rows = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (row["item_id"],)
        )
        if not item_rows:
            self._mark_failed(target_log_id, "订阅项已不存在", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "订阅项已不存在",
                "attempts": new_attempts,
            }
        item = SubscriptionItem.from_row(item_rows[0])
        if item.cancelled_at:
            self._mark_failed(target_log_id, "订阅项已退订", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "订阅项已退订",
                "attempts": new_attempts,
            }
        sub_rows = self.db.query(
            "SELECT * FROM subscriptions WHERE id = ?", (item.subscription_id,)
        )
        if not sub_rows:
            self._mark_failed(target_log_id, "订阅项已不存在", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "订阅项已不存在",
                "attempts": new_attempts,
            }
        subscription = Subscription.from_row(sub_rows[0])

        provider = (
            self.registry.get(row["provider_id"]) if self.registry is not None else None
        )
        if provider is None:
            self._mark_failed(target_log_id, "内容源不存在", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "内容源不存在",
                "attempts": new_attempts,
            }
        if not self._provider_enabled(provider):
            self._mark_failed(target_log_id, "内容源已停用", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "内容源已停用",
                "attempts": new_attempts,
            }

        target_identity = row["target_identity"] or self._delivery_umo(subscription, item)
        target, target_error = resolve_target(target_identity)
        if target is None:
            message = target_error or "推送目标解析失败"
            self._mark_failed(target_log_id, message, None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": message,
                "attempts": new_attempts,
            }
        if self.delivery is None:
            self._mark_failed(target_log_id, "投递服务未就绪", None)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": "投递服务未就绪",
                "attempts": new_attempts,
            }

        try:
            variant_params = self._parse_variant_params(row["variant_key"])
            ctx = self._context_for_item(
                provider,
                item,
                row["scheduled_date"],
                variant_params=variant_params,
            )
            content: Content | None = None
            if self.cache is not None:
                content = self._content_from_payload(self.cache.get(row["content_key"]))
            if content is None:
                content, build_error, _skipped = await self._build_with_context(
                    provider, ctx
                )
                if content is None:
                    message = build_error or "内容构建失败"
                    self._mark_failed(target_log_id, message, None)
                    return {
                        "ok": False,
                        "sent": False,
                        "status": "failed",
                        "error": message,
                        "attempts": new_attempts,
                    }
                if self.cache is not None:
                    self.cache.put(
                        content.content_key,
                        provider.id,
                        self._content_payload(content),
                        expires_at=self._end_of_day(now),
                    )
            rendered = await self.renderer.render(provider, content, ctx)
            self._store_snapshot(target_log_id, rendered)
            result = await self.delivery.deliver(
                item=item,
                target=target,
                rendered=rendered,
                content_key=row["content_key"],
                scheduled_date=row["scheduled_date"],
            )
            if result.ok:
                self._mark_sent(target_log_id)
                return {
                    "ok": True,
                    "sent": True,
                    "status": "sent",
                    "error": "",
                    "attempts": new_attempts,
                }
            retry_max = self._retry_max()
            next_retry_at = (
                self._retry_at(now, new_attempts)
                if result.retryable and new_attempts < retry_max
                else None
            )
            message = result.error or "发送失败"
            self._mark_failed(target_log_id, message, next_retry_at)
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": message,
                "attempts": new_attempts,
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[推送中心][scheduler] 手动重试异常 log_id={target_log_id}: {exc}"
            )
            try:
                self._mark_failed(target_log_id, f"重试异常: {exc}", None)
            except Exception as log_exc:
                logger.warning(f"[推送中心][scheduler] 写入手动重试失败日志异常: {log_exc}")
            return {
                "ok": False,
                "sent": False,
                "status": "failed",
                "error": f"重试异常: {exc}",
                "attempts": new_attempts,
            }

    # ======================== 事件通道 ========================

    def _event_poll_seconds(self, provider: Any) -> int:
        raw_value: Any = None
        if isinstance(self.config, dict):
            try:
                raw_section = settings_module.provider_raw_section(
                    self.config, str(getattr(provider, "id", "") or "")
                )
                raw_value = raw_section.get("event_poll_seconds")
            except Exception:
                raw_value = None
        if raw_value is None:
            try:
                raw_value = self._provider_config(provider).get("event_poll_seconds")
            except Exception:
                raw_value = None
        if raw_value is None:
            return EVENT_POLL_DEFAULT_SECONDS
        try:
            seconds = int(raw_value)
        except (TypeError, ValueError):
            return EVENT_POLL_DEFAULT_SECONDS
        return max(EVENT_POLL_MIN_SECONDS, min(EVENT_POLL_MAX_SECONDS, seconds))

    def _event_poll_due(
        self, state: ProviderState, provider_id: str, now: datetime, interval: int
    ) -> bool:
        last = state.get(provider_id, _EVENT_POLL_STATE_KEY)
        if not last:
            return True
        try:
            last_at = datetime.fromisoformat(str(last))
        except (TypeError, ValueError):
            return True
        try:
            elapsed = (now - last_at).total_seconds()
        except TypeError:
            return True
        return elapsed >= float(interval)

    @staticmethod
    def _event_matches_item(params: Any, event_name: str) -> bool:
        if not isinstance(params, dict) or "event_types" not in params:
            return True
        types = params.get("event_types")
        if not isinstance(types, list):
            return True
        return event_name in {str(item) for item in types}

    async def _deliver_event(
        self, provider: Any, event: Any, now: datetime, summary: dict
    ) -> None:
        event_name = str(getattr(event, "name", "") or "")
        content_key = str(getattr(event, "content_key", "") or "")
        if not content_key:
            logger.warning(
                f"[推送中心][scheduler] 事件缺少 content_key，已忽略 "
                f"provider={provider.id} event={event_name}"
            )
            return
        scheduled_date = now.date().isoformat()
        try:
            dues = event_items(
                self.db, provider.id, now, self.prefs, registry=self.registry
            )
        except Exception as exc:
            logger.warning(
                f"[推送中心][scheduler] 查询事件订阅项失败 provider={provider.id}: {exc}"
            )
            return
        for due in dues:
            item = due.item
            if isinstance(due.variant, dict):
                params = due.variant
            else:
                params = item.params if isinstance(item.params, dict) else {}
            if not self._event_matches_item(params, event_name):
                continue
            if self._daily_limit_reached(due.subscription.id, scheduled_date):
                summary["skipped"] += 1
                continue
            existing = self.db.query(
                "SELECT 1 FROM delivery_log "
                "WHERE item_id = ? AND content_key = ? AND scheduled_date = ? LIMIT 1",
                (item.id, content_key, scheduled_date),
            )
            if existing:
                summary["skipped"] += 1
                continue
            v_freq, v_days, v_time = variant_effective_schedule(
                provider,
                params,
                item.frequency,
                item.weekdays,
                item.time_hhmm,
            )
            ctx = self._build_context(
                provider,
                params=dict(params),
                date=scheduled_date,
                frequency=v_freq,
                time_hhmm=v_time,
                weekdays=v_days,
                event=event,
            )
            content: Content | None = None
            if self.cache is not None:
                content = self._content_from_payload(self.cache.get(content_key))
            if content is None:
                content, error, skipped = await self._build_with_context(provider, ctx)
                if content is None:
                    if skipped:
                        summary["skipped"] += 1
                    else:
                        logger.warning(
                            f"[推送中心][scheduler] 事件内容构建失败 "
                            f"provider={provider.id} event={event_name} "
                            f"item={item.id}: {error}"
                        )
                        summary["failed"] += 1
                    continue
                content.provider_id = provider.id
                content.content_key = content_key
                if self.cache is not None:
                    self.cache.put(
                        content_key,
                        provider.id,
                        self._content_payload(content),
                        expires_at=self._end_of_day(now),
                    )
            else:
                content.provider_id = content.provider_id or provider.id
                content.content_key = content_key
            await self._deliver_due_item(provider, content, due, now, summary, ctx=ctx)

    async def _process_events(self, now: datetime, summary: dict) -> None:
        if self.db is None or self.registry is None:
            return
        state = ProviderState(self.db)
        for provider in self.registry.all():
            declared = getattr(provider, "events", None) or []
            if not declared:
                continue
            if not self._provider_enabled(provider):
                continue
            poll_fn = getattr(provider, "poll_events", None)
            if not callable(poll_fn):
                continue
            provider_id = str(getattr(provider, "id", "") or "")
            interval = self._event_poll_seconds(provider)
            if not self._event_poll_due(state, provider_id, now, interval):
                continue
            ctx = self._build_context(
                provider,
                params={},
                date=now.date().isoformat(),
                frequency="event",
                event=None,
            )
            try:
                events = await poll_fn(ctx)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    f"[推送中心][scheduler] 事件轮询异常 provider={provider_id}: {exc}"
                )
                events = []
            state.set(provider_id, _EVENT_POLL_STATE_KEY, now.isoformat(timespec="seconds"))
            if events is None:
                continue
            if not isinstance(events, (list, tuple)):
                logger.warning(
                    f"[推送中心][scheduler] 事件轮询返回值非列表，已忽略 "
                    f"provider={provider_id}"
                )
                continue
            for event in events:
                try:
                    await self._deliver_event(provider, event, now, summary)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][scheduler] 事件投递异常 provider={provider_id}: {exc}"
                    )

    # ======================== 窗口期强制触发 ========================

    async def _process_forced(self, now: datetime, summary: dict) -> None:
        """窗口期等特殊时点的强制每日触发（provider.force_due 返回 True 才投递）。"""
        if self.db is None or self.registry is None:
            return
        enabled_ids: set[str] = set()
        for provider in self.registry.all():
            if self._provider_enabled(provider):
                enabled_ids.add(str(getattr(provider, "id", "") or ""))
        try:
            candidates = force_candidates(
                self.db,
                now,
                self.prefs,
                provider_ids=enabled_ids,
                registry=self.registry,
            )
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 查询强制触发候选失败: {exc}")
            return
        date_text = now.date().isoformat()
        forced_due: list[DueItem] = []
        for due in candidates:
            provider = self.registry.get(due.item.provider_id)
            if provider is None or not self._provider_enabled(provider):
                continue
            force_fn = getattr(provider, "force_due", None)
            if not callable(force_fn):
                continue
            if hasattr(provider, "force_state"):
                provider.force_state = ProviderState(self.db)
            if hasattr(provider, "force_config"):
                provider.force_config = self._provider_config(provider)
            variant_params = (
                dict(due.variant)
                if isinstance(due.variant, dict)
                else dict(due.item.params or {})
            )
            variant_item = replace(due.item, params=variant_params)
            try:
                triggered = await force_fn(variant_item, date_text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    f"[推送中心][scheduler] 强制触发判断异常 "
                    f"provider={due.item.provider_id} item={due.item.id}: {exc}"
                )
                continue
            if not triggered:
                continue
            forced_due.append(
                DueItem(
                    item=due.item,
                    subscription=due.subscription,
                    scheduled_date=date_text,
                    scheduled_at=now,
                    variant=variant_params,
                    variant_key=due.variant_key or planner_variant_key(variant_params),
                    variant_frequency=due.variant_frequency,
                )
            )
        summary["forced"] = int(summary.get("forced", 0) or 0) + len(forced_due)
        for plan in build_plans(forced_due):
            await self._process_plan(plan, now, summary, forced=True)

    # ======================== 主循环 ========================

    async def tick(self, now: datetime | None = None) -> dict:
        now = now or datetime.now()
        if self.prefs.is_quiet(now):
            return {"sent": 0, "failed": 0, "skipped": 0, "quiet": True}
        if self.cache is not None:
            self.cache.purge_expired()
        summary: dict[str, Any] = {
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "quiet": False,
            "due": 0,
            "retried": 0,
            "forced": 0,
        }
        if self.db is None or self.registry is None or self.delivery is None:
            return summary
        due = due_items(self.db, now, self.prefs, registry=self.registry)
        summary["due"] = len(due)
        for plan in build_plans(due):
            await self._process_plan(plan, now, summary)
        if bool(getattr(self.prefs, "window_force_enable", True)):
            await self._process_forced(now, summary)
        retries = retry_items(self.db, now, self.prefs)
        summary["retried"] = len(retries)
        for retry in retries:
            await self._process_retry(retry, now, summary)
        await self._process_events(now, summary)
        return summary

    async def run_forever(self) -> None:
        while not self._stopped:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[推送中心][scheduler] tick 异常: {exc}")
            await asyncio.sleep(TICK_SECONDS)

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._stopped = False
            self._task = asyncio.get_running_loop().create_task(self.run_forever())
        return self._task

    async def stop(self) -> None:
        """停止调度循环（幂等：未启动或已停止时直接返回）。"""
        self._stopped = True
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 停止调度循环异常: {exc}")
