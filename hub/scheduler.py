"""调度器：周期 tick 处理新到期订阅项与失败重试。

设计（架构 §8）：tick 周期 30 秒；读取到期订阅项 → 生成批次计划 →
逐组构建内容（同组一次构建并共享缓存）→ 逐项幂等抢占 delivery_log →
渲染 → 投递 → 写回结果；随后处理失败重试并清理过期缓存。

要点：
  - 内容源 build 返回 None（主动跳过）时写当日负缓存（按 item_id + variant_key +
    scheduled_date 精确，见 _mark_build_skipped），避免同一计划在补投窗口内每 tick 重复构建；
  - 自动重试（_process_retry）与手动重试（retry_log）共用 _delivery_precheck 前置校验，
    校验在 claim 之前执行，失败不改写投递行；claim 之后进入 try，异常一律落回 failed；
  - 重试重建事件类内容时按 content_key 从 provider.poll_events 恢复 ctx.event；
  - 重试判定统一为 attempts < retry_max（_should_schedule_retry）。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any

from astrbot.api import logger

from . import settings as settings_module
from .cache import ContentCache
from .config import Prefs
from .db import DELIVERY_SNAPSHOT_TEXT_MAX_LEN, now_iso
from .models import Subscription, SubscriptionItem
from .permissions import is_blocked
from .planner import (
    DueItem,
    Plan,
    RetryItem,
    build_plans,
    due_items,
    event_items,
    force_candidates,
    parse_variant_params,
    retry_items,
    variant_effective_schedule,
)
from .planner import variant_key as planner_variant_key
from .provider import BuildContext, Content, Event
from .render import Renderer
from .retention import purge_history
from .state import FetchShareCache, ProviderState, ensure_provider_data_dir
from .targets import resolve_target

# ======================== 调度常量（集中定义） ========================
# tick 周期（秒）与失败重试退避基数（分钟，第 n 次重试退避 = 基数 × n）
TICK_SECONDS = 30
RETRY_BACKOFF_MINUTES = 5
# 投递日志 error / 快照文本长度上限（快照上限与 db.DELIVERY_SNAPSHOT_TEXT_MAX_LEN 同源）
_ERROR_MAX_LEN = 500
_SNAPSHOT_TEXT_MAX_LEN = DELIVERY_SNAPSHOT_TEXT_MAX_LEN
# 事件通道轮询间隔（秒）：来源为内容源配置 providers.<id>.event_poll_seconds
# （字段声明由各内容源 provider 的 config_fields 提供，配置页可设置）；
# 未配置时取 EVENT_POLL_DEFAULT_SECONDS，越界按 [MIN, MAX] 截断。
EVENT_POLL_DEFAULT_SECONDS = 600
EVENT_POLL_MIN_SECONDS = 60
EVENT_POLL_MAX_SECONDS = 3600
_EVENT_POLL_STATE_KEY = "__scheduler_event_poll_last_at"
# pending 投递行超时回收阈值（秒）与回收错误文案
PENDING_STALE_SECONDS = 600
PENDING_STALE_ERROR = "投递中断（进程重启或异常）"
# 构建跳过负缓存（content_cache 键前缀；payload 带 skip 标记，按日过期）
_SKIP_MARKER_PREFIX = "__skip__"
_SKIP_EMPTY_ERROR = "内容源返回空内容"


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
        # 上次执行历史数据清理的日期（YYYY-MM-DD），用于每日只清理一次
        self._last_retention_date: str | None = None
        # 调度器实例级共享取数缓存（跨 tick 复用，惰性创建一次）
        self._fetch_share_cache_obj: FetchShareCache | None = None

    # ======================== 配置 / 目标辅助 ========================

    def _provider_config(self, provider: Any) -> dict:
        if self.config is None:
            return settings_module.provider_defaults(provider)
        return settings_module.provider_values(provider, self.config)

    def _provider_enabled(self, provider: Any) -> bool:
        values = self._provider_config(provider)
        return bool(values.get("enable", True))

    def _shared_fetch_cache(self) -> FetchShareCache:
        """调度器实例级共享取数缓存（跨 tick 复用，惰性创建一次）。

        键已带日期 / 窗口日（ShowAPI 含省份与 app_key 指纹），跨天自然失效；
        成功结果 TTL=FETCH_SHARE_TTL_SECONDS（5 分钟），明确不可重试失败用更短 TTL。
        """
        cache = self._fetch_share_cache_obj
        if cache is None:
            cache = FetchShareCache()
            self._fetch_share_cache_obj = cache
        return cache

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

    def _should_schedule_retry(self, attempts_done: int) -> bool:
        """统一重试判定：已尝试 attempts_done 次后是否还能排下一次自动重试。

        与 retry_items（SQL：dl.attempts < retry_max）口径一致：只有
        attempts_done < retry_max 才写 next_retry_at。retry_max=1 时首次失败
        （attempts=1）不再排重试也不残留 next_retry_at；retry_max=0 恒不重试。
        构建失败、发送失败、自动重试与手动重试共用本判定。
        """
        return int(attempts_done) < self._retry_max()

    # ======================== 构建跳过负缓存 ========================

    @staticmethod
    def _skip_marker_key(item_id: Any, scheduled_date: str, vkey: str) -> str:
        return f"{_SKIP_MARKER_PREFIX}{item_id}:{scheduled_date}:{short_hash(vkey)}"

    def _is_build_skipped(self, item_id: Any, scheduled_date: str, vkey: str) -> bool:
        """该 (item_id, variant_key, scheduled_date) 当日是否已因 provider 返回 None 跳过。"""
        if self.cache is None or item_id is None:
            return False
        payload = self.cache.get(self._skip_marker_key(item_id, scheduled_date, vkey))
        return isinstance(payload, dict) and bool(payload.get("skip"))

    def _mark_build_skipped(self, due: DueItem, now: datetime) -> None:
        """记录「内容源主动跳过」负缓存。

        键精确到 (item_id, variant_key, scheduled_date)，有效期到 now 当日结束
        （由 ContentCache.purge_expired 自动清理）。因此：
          - 同一订阅项同一变体同一排期日不再重复构建；
          - 新订阅（新 item_id）当天触发不受影响；
          - 其他排期日（含跨日补投的昨日排期）各用各的键，互不影响。
        """
        if self.cache is None or due.item.id is None:
            return
        vkey = self._due_variant_key(due)
        self.cache.put(
            self._skip_marker_key(due.item.id, due.scheduled_date, vkey),
            due.item.provider_id,
            {
                "skip": True,
                "item_id": due.item.id,
                "variant_key": vkey,
                "scheduled_date": due.scheduled_date,
                "marked_at": now.isoformat(timespec="seconds"),
            },
            expires_at=self._end_of_day(now),
        )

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
        fetch_share: Any = None,
    ) -> BuildContext:
        ctx = BuildContext(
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
            fetch_share=fetch_share,
        )
        return ctx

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
        fetch_share: Any = None,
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
            fetch_share=fetch_share,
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
        fetch_share: Any = None,
    ) -> tuple[Content | None, str, bool, BuildContext]:
        ctx = self._context_for_item(
            provider,
            item,
            scheduled_date,
            variant_params=variant_params,
            event=event,
            forced=forced,
            fetch_share=fetch_share,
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

    def _already_claimed(self, due: DueItem) -> bool:
        """build 前只读幂等预检：该 (item_id, 排期日, 变体) 是否已有投递行。

        判定口径与 planner._delivered_today 一致（变体精确匹配或旧行 variant_key=''），
        只读不写 delivery_log；真正的抢占仍由 _deliver_due_item 内的 _claim_log 完成。
        """
        if self.db is None or due.item.id is None:
            return False
        vkey = self._due_variant_key(due)
        rows = self.db.query(
            "SELECT 1 FROM delivery_log WHERE item_id = ? AND scheduled_date = ? "
            "AND (variant_key = ? OR variant_key = '') LIMIT 1",
            (due.item.id, due.scheduled_date, vkey),
        )
        return bool(rows)

    # ======================== delivery_log 写入 ========================

    @staticmethod
    def _build_error_key(
        provider_id: str, scheduled_date: str, variant_key: str = ""
    ) -> str:
        return f"{provider_id}:build_error:{scheduled_date}:{short_hash(variant_key)}"

    def _log_build_failure(
        self, due: DueItem, error: str, next_retry_at: str | None
    ) -> None:
        vkey = self._due_variant_key(due)
        content_key = self._build_error_key(due.item.provider_id, due.scheduled_date, vkey)
        self.db.execute(
            "INSERT INTO delivery_log "
            "(item_id, provider_id, target_identity, content_key, scheduled_date, "
            "status, attempts, next_retry_at, error, variant_key) "
            "VALUES (?, ?, ?, ?, ?, 'failed', 1, ?, ?, ?) "
            "ON CONFLICT(item_id, content_key, scheduled_date, variant_key) "
            "DO NOTHING",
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
        now: datetime | None = None,
    ) -> int | None:
        pending_at = (now or datetime.now()).isoformat(timespec="seconds")
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, scheduled_date, "
                "status, attempts, pending_at, variant_key) "
                "VALUES (?, ?, ?, ?, ?, 'pending', 1, ?, ?) "
                "ON CONFLICT(item_id, content_key, scheduled_date, variant_key) "
                "DO NOTHING",
                (
                    item_id,
                    provider_id,
                    target_identity,
                    content_key,
                    scheduled_date,
                    pending_at,
                    variant_key,
                ),
            )
            if cursor.rowcount == 0:
                self._warn_claim_conflict(
                    conn, item_id, content_key, scheduled_date, variant_key
                )
                return None
            return int(cursor.lastrowid) if cursor.lastrowid is not None else None

    @staticmethod
    def _warn_claim_conflict(
        conn: Any,
        item_id: Any,
        content_key: str,
        scheduled_date: str,
        variant_key: str,
    ) -> None:
        """_claim_log 幂等冲突诊断（不改表结构）。

        v6 起 delivery_log 唯一键为 (item_id, content_key, scheduled_date, variant_key)：
        正常冲突即同一变体重复抢占（幂等，静默返回）；仅当已存在行的 variant_key 与本次
        不符或读取不到时记录 warning 兜底排查（正常 v6 库不应出现）。
        """
        try:
            row = conn.execute(
                "SELECT variant_key FROM delivery_log WHERE item_id = ? "
                "AND content_key = ? AND scheduled_date = ? AND variant_key = ?",
                (item_id, content_key, scheduled_date, variant_key),
            ).fetchone()
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 读取投递幂等冲突行失败: {exc}")
            return
        if row is not None:
            existing = str(row["variant_key"] or "")
            if existing == str(variant_key or ""):
                return
        logger.warning(
            f"[推送中心][scheduler] 投递幂等冲突：同一 (item_id, content_key, "
            f"scheduled_date, variant_key) 已存在 item={item_id} "
            f"content_key={content_key} date={scheduled_date} "
            f"variant={variant_key or '<空>'}"
        )

    def _claim_retry(self, log_id: int, now: datetime | None = None) -> int | None:
        pending_at = (now or datetime.now()).isoformat(timespec="seconds")
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE delivery_log SET status = 'pending', attempts = attempts + 1, "
                "pending_at = ? WHERE id = ? AND status = 'failed'",
                (pending_at, log_id),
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
            "error = NULL, next_retry_at = NULL, pending_at = NULL WHERE id = ?",
            (now_iso(), log_id),
        )

    def _mark_failed(self, log_id: int, error: str, next_retry_at: str | None) -> None:
        self.db.execute(
            "UPDATE delivery_log SET status = 'failed', error = ?, next_retry_at = ?, "
            "pending_at = NULL WHERE id = ?",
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

    def _reconcile_stale_pending(self, now: datetime) -> int:
        """回收超过阈值仍停留在 pending 的投递行（进程重启/异常遗留学生），转为 failed。

        幂等：仅命中 status='pending' 且 pending_at 早于阈值的行；刚认领的行
        （pending_at 接近 now）不受影响。attempts 已计数，按现有策略排重试。
        """
        if self.db is None:
            return 0
        cutoff = (now - timedelta(seconds=PENDING_STALE_SECONDS)).isoformat(
            timespec="seconds"
        )
        now_text = now.isoformat(timespec="seconds")
        try:
            cursor = self.db.execute(
                "UPDATE delivery_log SET status = 'failed', error = ?, "
                "pending_at = NULL, next_retry_at = CASE WHEN attempts < ? THEN "
                "strftime('%Y-%m-%dT%H:%M:%S', ?, "
                "'+' || (MAX(attempts, 1) * ?) || ' minutes') ELSE NULL END "
                "WHERE status = 'pending' AND "
                "(pending_at IS NULL OR pending_at <= ?)",
                (
                    PENDING_STALE_ERROR,
                    self._retry_max(),
                    now_text,
                    RETRY_BACKOFF_MINUTES,
                    cutoff,
                ),
            )
            return int(cursor.rowcount or 0)
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 回收 pending 投递行失败: {exc}")
            return 0

    # ======================== 新到期投递 ========================

    async def _process_plan(
        self,
        plan: Plan,
        now: datetime,
        summary: dict,
        *,
        forced: bool = False,
        fetch_share: Any = None,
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
                if (due.variant_frequency or due.item.frequency) in ("daily", "weekly")
            ]
            if not plan_items:
                return
        # 当日负缓存：已因 provider 返回 None 跳过的 (item_id, variant_key, scheduled_date)
        # 不再重复构建（避免补投窗口内每 tick 反复触网 / 出图）
        fresh_items: list[DueItem] = []
        for due in plan_items:
            if self._is_build_skipped(
                due.item.id, due.scheduled_date, self._due_variant_key(due)
            ):
                summary["skipped"] += 1
            else:
                fresh_items.append(due)
        if not fresh_items:
            return
        plan_items = fresh_items
        if fetch_share is None:
            # 直接调用 _process_plan（非 tick 入口）时复用调度器实例级缓存
            fetch_share = self._shared_fetch_cache()
        # 构建前预检（只读）：
        # 1) 日限额已满：本次投递必然跳过，不再白做一次完整构建（含网络与海报）；
        # 2) 已被其他路径抢占（已有投递行）：_claim_log 也只会幂等冲突跳过。
        # 真正的抢占仍由 _deliver_due_item 的日限额复核 + _claim_log 完成，
        # 因此同计划内先投递一项后耗尽限额 / 并发抢占时的行为与改动前一致。
        eligible_items: list[DueItem] = []
        for due in plan_items:
            if self._daily_limit_reached(due.subscription.id, due.scheduled_date):
                summary["skipped"] += 1
                continue
            if self._already_claimed(due):
                summary["skipped"] += 1
                continue
            eligible_items.append(due)
        if not eligible_items:
            return
        plan_items = eligible_items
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
            fetch_share=fetch_share,
        )
        if content is None:
            if skipped:
                logger.info(
                    f"[推送中心][scheduler] 内容源主动跳过（build 返回 None） "
                    f"provider={plan.provider_id} items={len(plan_items)}"
                )
                for due in plan_items:
                    self._mark_build_skipped(due, now)
                summary["skipped"] += len(plan_items)
                return
            next_retry_at = (
                self._retry_at(now, 1) if self._should_schedule_retry(1) else None
            )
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
            now=now,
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
            next_retry_at = (
                self._retry_at(now, 1)
                if result.retryable and self._should_schedule_retry(1)
                else None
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

    # ======================== 投递前置校验（自动重试 / 手动重试共用） ========================

    # 兼容旧内部调用名：delivery_log.variant_key 解析的唯一实现在 planner.parse_variant_params
    _parse_variant_params = staticmethod(parse_variant_params)

    def _delivery_precheck(
        self,
        *,
        item: SubscriptionItem | None,
        subscription: Subscription | None,
        provider: Any,
        scheduled_date: str,
        now: datetime,
    ) -> str | None:
        """重试（自动 / 手动）前置校验；返回拒绝原因，None 表示可继续投递。

        校验集合与正常投递一致：订阅项存在且未退订 / 启用 → 订阅主体存在且 active →
        会话未被拉黑 → 非静默时段 → 内容源存在且启用 → 未达每日投递上限。
        目标解析与投递服务就绪由调用方在 claim 前另行校验。
        校验失败不改写投递行（保留原 status / attempts / next_retry_at）。
        """
        if item is None:
            return "订阅项已不存在"
        if item.cancelled_at:
            return "订阅项已退订"
        if not item.enabled:
            return "订阅项已停用"
        if subscription is None:
            return "订阅项已不存在"
        if str(subscription.status or "") != "active":
            return "订阅已暂停"
        if is_blocked(subscription.umo or "", self.prefs):
            return "会话已被加入黑名单"
        if self.prefs.is_quiet(now):
            return "静默时段内不可投递"
        if provider is None:
            return "内容源不存在"
        if not self._provider_enabled(provider):
            return "内容源已停用"
        if self._daily_limit_reached(subscription.id, scheduled_date):
            return "已达每日投递上限"
        return None

    async def _attach_event_context(
        self, provider: Any, ctx: BuildContext, content_key: str
    ) -> BuildContext:
        """事件类内容重试重建上下文：按 content_key 从 provider.poll_events 找回事件载荷。

        事件投递在 delivery_log 只保存 content_key；跨日缓存过期后重建时若 ctx.event
        为空，内容源会得到错误 / 空正文（如调价公告依赖 event.payload 的日期与幅度）。
        仅在有效调度频率为 event 且 ctx.event 缺失时调用 poll_events，按 content_key
        匹配后以 replace 写回 ctx.event；找不到或失败时保持原 ctx（不阻断重试）。
        """
        if getattr(ctx, "event", None) is not None or ctx.frequency != "event":
            return ctx
        poll_fn = getattr(provider, "poll_events", None)
        if not callable(poll_fn):
            return ctx
        try:
            events = await poll_fn(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[推送中心][scheduler] 重试恢复事件上下文失败 "
                f"provider={getattr(provider, 'id', '')}: {exc}"
            )
            return ctx
        if not isinstance(events, (list, tuple)):
            return ctx
        target_key = str(content_key or "")
        for event in events:
            if str(getattr(event, "content_key", "") or "") == target_key:
                return replace(ctx, event=event)
        return ctx

    # ======================== 失败重试 ========================

    async def _process_retry(self, retry: RetryItem, now: datetime, summary: dict) -> None:
        provider = (
            self.registry.get(retry.item.provider_id) if self.registry is not None else None
        )
        precheck_error = self._delivery_precheck(
            item=retry.item,
            subscription=retry.subscription,
            provider=provider,
            scheduled_date=retry.scheduled_date,
            now=now,
        )
        if precheck_error is not None:
            if provider is None:
                logger.warning(
                    f"[推送中心][scheduler] 重试跳过（{precheck_error}） "
                    f"provider={retry.item.provider_id}"
                )
            else:
                logger.info(
                    f"[推送中心][scheduler] 重试跳过（{precheck_error}） "
                    f"log_id={retry.log_id}"
                )
            summary["skipped"] += 1
            return
        new_attempts = self._claim_retry(retry.log_id, now)
        if new_attempts is None:
            summary["skipped"] += 1
            return
        try:
            variant_params = parse_variant_params(retry.variant_key)
            ctx = self._context_for_item(
                provider,
                retry.item,
                retry.scheduled_date,
                variant_params=variant_params,
            )
            ctx = await self._attach_event_context(provider, ctx, retry.content_key)
            content: Content | None = None
            if self.cache is not None:
                content = self._content_from_payload(self.cache.get(retry.content_key))
            if content is None:
                content, error, skipped = await self._build_with_context(provider, ctx)
                if content is None:
                    if skipped:
                        # 与首次 skip 语义一致：内容源主动返回 None 不排重试、不计失败；
                        # 行保持 failed 且 next_retry_at 置空，避免把 skip 当失败循环重试
                        self._mark_failed(retry.log_id, error or _SKIP_EMPTY_ERROR, None)
                        summary["skipped"] += 1
                        return
                    next_retry_at = (
                        self._retry_at(now, new_attempts)
                        if self._should_schedule_retry(new_attempts)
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
                if result.retryable and self._should_schedule_retry(new_attempts)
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
        """手动重试单条失败投递记录（Web 管理页）：立即执行一次投递，不等下个 tick。

        与正常投递共用 _delivery_precheck：前置校验（订阅主体状态、黑名单、静默时段、
        每日上限、订阅项启用 / 退订、内容源启用）在 _claim_retry 之前执行；校验失败
        拒绝本次重试但不改写投递行（保留原 status / attempts / next_retry_at），
        因此不会抹掉自动重试。claim 之后的所有步骤都在 try 内，异常一律落回 failed。
        """

        def _reject(
            error: str,
            *,
            attempts: int = 0,
            status: str = "",
            code: int = 0,
        ) -> dict:
            payload: dict[str, Any] = {
                "ok": False,
                "sent": False,
                "status": status,
                "error": error,
                "attempts": attempts,
            }
            if code:
                payload["code"] = code
            return payload

        try:
            target_log_id = int(log_id)
        except (TypeError, ValueError):
            return _reject("记录不存在", code=404)
        rows = self.db.query("SELECT * FROM delivery_log WHERE id = ?", (target_log_id,))
        if not rows:
            return _reject("记录不存在", code=404)
        row = rows[0]
        current_attempts = int(row["attempts"] or 0)
        if row["status"] != "failed":
            return _reject(
                "仅失败的投递记录可重试",
                status=row["status"],
                attempts=current_attempts,
                code=400,
            )
        now = now or datetime.now()
        item_rows = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (row["item_id"],)
        )
        item = SubscriptionItem.from_row(item_rows[0]) if item_rows else None
        sub_rows = (
            self.db.query(
                "SELECT * FROM subscriptions WHERE id = ?", (item.subscription_id,)
            )
            if item is not None
            else []
        )
        subscription = Subscription.from_row(sub_rows[0]) if sub_rows else None
        provider = (
            self.registry.get(row["provider_id"])
            if self.registry is not None and row["provider_id"]
            else None
        )
        precheck_error = self._delivery_precheck(
            item=item,
            subscription=subscription,
            provider=provider,
            scheduled_date=row["scheduled_date"],
            now=now,
        )
        if precheck_error is not None:
            # 前置校验失败：不改写投递行（不消耗 attempt、不抹掉 next_retry_at / 错误）
            return _reject(precheck_error, status="failed", attempts=current_attempts)
        assert item is not None and subscription is not None

        target_identity = row["target_identity"] or self._delivery_umo(subscription, item)
        target, target_error = resolve_target(target_identity)
        if target is None:
            return _reject(
                target_error or "推送目标解析失败",
                status="failed",
                attempts=current_attempts,
            )
        if self.delivery is None:
            return _reject("投递服务未就绪", status="failed", attempts=current_attempts)

        new_attempts = self._claim_retry(target_log_id, now)
        if new_attempts is None:
            return _reject(
                "记录状态已变化，请刷新后重试",
                status="failed",
                attempts=current_attempts,
                code=400,
            )

        try:
            variant_params = parse_variant_params(row["variant_key"])
            ctx = self._context_for_item(
                provider,
                item,
                row["scheduled_date"],
                variant_params=variant_params,
            )
            ctx = await self._attach_event_context(provider, ctx, row["content_key"])
            content: Content | None = None
            if self.cache is not None:
                content = self._content_from_payload(self.cache.get(row["content_key"]))
            if content is None:
                content, build_error, skipped = await self._build_with_context(
                    provider, ctx
                )
                if content is None:
                    message = build_error or "内容构建失败"
                    self._mark_failed(target_log_id, message, None)
                    if skipped:
                        logger.info(
                            f"[推送中心][scheduler] 手动重试：内容源主动跳过（build 返回 None） "
                            f"log_id={target_log_id}"
                        )
                    return _reject(message, status="failed", attempts=new_attempts)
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
            next_retry_at = (
                self._retry_at(now, new_attempts)
                if result.retryable and self._should_schedule_retry(new_attempts)
                else None
            )
            message = result.error or "发送失败"
            self._mark_failed(target_log_id, message, next_retry_at)
            return _reject(message, status="failed", attempts=new_attempts)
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
            return _reject(f"重试异常: {exc}", status="failed", attempts=new_attempts)

    # ======================== 事件通道 ========================

    def _event_poll_seconds(self, provider: Any) -> int:
        """事件轮询间隔（秒）：读 providers.<id>.event_poll_seconds。

        字段声明属内容源 provider 的 config_fields（配置页可设置），调度器只负责
        默认值（EVENT_POLL_DEFAULT_SECONDS）与上下限（EVENT_POLL_MIN/MAX_SECONDS）截断。
        """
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
            # 事件 content_key 本身唯一：按 (item_id, content_key) 判重，跨日
            # 也不重复投递（窗口日已发 -> 生效日跳过；窗口日漏发 -> 生效日补发）。
            existing = self.db.query(
                "SELECT 1 FROM delivery_log WHERE item_id = ? AND content_key = ? LIMIT 1",
                (item.id, content_key),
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

    @staticmethod
    def _force_due_accepts_fetch_share(force_fn: Any) -> bool:
        """force_due 是否接受 fetch_share 关键字参数（兼容仅两参的既有 provider）。"""
        try:
            params = inspect.signature(force_fn).parameters
        except (TypeError, ValueError):
            return False
        param = params.get("fetch_share")
        if param is not None:
            return param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        return any(item.kind is inspect.Parameter.VAR_KEYWORD for item in params.values())

    def _inject_force_context(
        self,
        provider: Any,
        *,
        state: Any = None,
        fetch_share: Any = None,
    ) -> None:
        """按「属性已存在才注入」约定写入 force_state / force_config / force_fetch_share。

        契约声明见 hub.provider.Provider（可选属性，不定义该属性的 provider 跳过注入）；
        用显式 getattr 哨兵判定代替 hasattr，避免重复动态探测。
        state 由调用方传入时在同一轮各候选间复用（ProviderState 仅持有 db 引用、
        无跨候选可变状态，复用安全）。
        """
        missing = object()
        shared_state = state if state is not None else ProviderState(self.db)
        if getattr(provider, "force_state", missing) is not missing:
            provider.force_state = shared_state
        if getattr(provider, "force_config", missing) is not missing:
            provider.force_config = self._provider_config(provider)
        if getattr(provider, "force_fetch_share", missing) is not missing:
            provider.force_fetch_share = fetch_share

    async def _process_forced(
        self, now: datetime, summary: dict, *, fetch_share: Any = None
    ) -> None:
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
        if fetch_share is None:
            fetch_share = self._shared_fetch_cache()
        # 同轮候选复用同一 ProviderState（仅持有 db 引用，无可变状态）
        shared_state = ProviderState(self.db)
        forced_due: list[DueItem] = []
        for due in candidates:
            provider = self.registry.get(due.item.provider_id)
            if provider is None or not self._provider_enabled(provider):
                continue
            force_fn = getattr(provider, "force_due", None)
            if not callable(force_fn):
                continue
            self._inject_force_context(
                provider, state=shared_state, fetch_share=fetch_share
            )
            variant_params = (
                dict(due.variant)
                if isinstance(due.variant, dict)
                else dict(due.item.params or {})
            )
            variant_item = replace(due.item, params=variant_params)
            try:
                if self._force_due_accepts_fetch_share(force_fn):
                    triggered = await force_fn(
                        variant_item, date_text, fetch_share=fetch_share
                    )
                else:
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
            await self._process_plan(
                plan, now, summary, forced=True, fetch_share=fetch_share
            )

    # ======================== 主循环 ========================

    def _maybe_purge_history(self, now: datetime) -> None:
        """每日执行一次历史数据清理；retention_days <= 0 时跳过。"""
        if self.db is None:
            return
        try:
            days = int(getattr(self.prefs, "retention_days", 90) or 0)
        except (TypeError, ValueError):
            days = 0
        if days <= 0:
            return
        today = now.date().isoformat()
        if self._last_retention_date == today:
            return
        self._last_retention_date = today
        try:
            result = purge_history(self.db, days=days, now=now)
        except Exception as exc:
            logger.warning(f"[推送中心][scheduler] 历史数据清理异常: {exc}")
            return
        logger.info(
            f"[推送中心][scheduler] 历史数据清理完成（保留 {days} 天）："
            f"投递日志 {result.get('delivery_log', 0)} 行，"
            f"审计日志 {result.get('audit_log', 0)} 行，"
            f"内容源状态 {result.get('provider_state', 0)} 行"
        )

    async def tick(self, now: datetime | None = None) -> dict:
        now = now or datetime.now()
        self._reconcile_stale_pending(now)
        if self.prefs.is_quiet(now):
            return {"sent": 0, "failed": 0, "skipped": 0, "quiet": True}
        if self.cache is not None:
            self.cache.purge_expired()
        self._maybe_purge_history(now)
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
        # 调度器实例级取数共享缓存（跨 tick 复用，惰性创建）：同轮/相邻 tick 的多省
        # 多类型变体共享与省份无关取数；键含日期（ShowAPI 另含省份与 app_key 指纹），
        # 跨天自然失效；成功结果 TTL 5 分钟，明确不可重试失败用更短 TTL。
        fetch_share = self._shared_fetch_cache()
        due = due_items(self.db, now, self.prefs, registry=self.registry)
        summary["due"] = len(due)
        for plan in build_plans(due):
            await self._process_plan(plan, now, summary, fetch_share=fetch_share)
        if bool(getattr(self.prefs, "window_force_enable", True)):
            await self._process_forced(now, summary, fetch_share=fetch_share)
        retries = retry_items(self.db, now, self.prefs)
        summary["retried"] = len(retries)
        for retry in retries:
            await self._process_retry(retry, now, summary)
        await self._process_events(now, summary)
        return summary

    async def run_forever(self) -> None:
        self._reconcile_stale_pending(datetime.now())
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
            self._reconcile_stale_pending(datetime.now())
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
