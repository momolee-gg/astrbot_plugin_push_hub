"""历史数据保留策略：按保留天数清理投递日志、审计日志与按日内容源状态键。

设计要点（性能优化清单 P7）：
  - 保留最近 days 天，边界当天保留（严格早于 cutoff 才删）；days <= 0 表示关闭清理；
  - 按 batch_size 分批删除、每批单独提交，避免长时间占用写锁；
  - 只处理 delivery_log / audit_log / provider_state；content_cache 由
    ContentCache.purge_expired 负责（expires_at IS NULL 的永久行一律不动）；
  - 任一步失败仅记 warning 并返回已完成计数，不影响调度与投递。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any

from astrbot.api import logger

from .state import ProviderState

# provider_state 键中的严格日期段（YYYY-MM-DD，前后不能再紧邻数字）
_STATE_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)")

_DELIVERY_DELETE_SQL = (
    "DELETE FROM delivery_log "
    "WHERE id IN (SELECT id FROM delivery_log WHERE scheduled_date < ? LIMIT ?)"
)
_AUDIT_DELETE_SQL = (
    "DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log WHERE ts < ? LIMIT ?)"
)


def _empty_result() -> dict[str, int]:
    return {"delivery_log": 0, "audit_log": 0, "provider_state": 0}


def _batch_delete(db: Any, sql: str, params: tuple, batch_size: int) -> int:
    """按批删除并逐批提交（db.execute 在自动提交模式下每条语句单独提交）。"""
    deleted = 0
    while True:
        cursor = db.execute(sql, params + (batch_size,))
        count = max(int(cursor.rowcount or 0), 0)
        deleted += count
        if count < batch_size:
            break
    return deleted


def _state_key_dates(key: Any) -> list[date]:
    """提取键中所有合法 YYYY-MM-DD 日期段；无日期/非法日期返回空列表。"""
    dates: list[date] = []
    for matched in _STATE_DATE_RE.finditer(str(key)):
        try:
            dates.append(
                date(
                    int(matched.group(1)),
                    int(matched.group(2)),
                    int(matched.group(3)),
                )
            )
        except ValueError:
            continue
    return dates


def _purge_provider_state(db: Any, cutoff_day: date, batch_size: int) -> int:
    """只删键中含 YYYY-MM-DD 且所有日期段都早于 cutoff_day 的状态键。

    固定键（history:<province>、last_style、__scheduler_event_poll_last_at 等
    不含日期段的键）不会命中正则，一律保留。
    """
    rows = db.query("SELECT provider_id, key FROM provider_state")
    stale: list[tuple[str, str]] = []
    for row in rows:
        key = str(row["key"])
        dates = _state_key_dates(key)
        if dates and max(dates) < cutoff_day:
            stale.append((str(row["provider_id"]), key))
    if not stale:
        return 0
    state = ProviderState(db)
    deleted = 0
    for start in range(0, len(stale), batch_size):
        chunk = stale[start : start + batch_size]
        with db.transaction():
            for provider_id, key in chunk:
                state.delete(provider_id, key)
        deleted += len(chunk)
    return deleted


def purge_history(
    db: Any,
    *,
    days: int,
    now: datetime | None = None,
    batch_size: int = 2000,
) -> dict[str, int]:
    """按保留天数清理历史数据，返回每类删除行数。

    - days <= 0 或 db 为 None：直接返回全 0，不删除任何数据；
    - delivery_log 按 scheduled_date < cutoff_date 删除（cutoff 当天保留）；
    - audit_log 按 ts < cutoff_date T00:00:00 删除（与 now_iso 写入格式一致，cutoff 当天保留）；
    - provider_state 只删键中含过期日期段的按日键，固定键不动；
    - 全程 try/except：失败只记 warning，绝不抛出影响调度与投递。
    """
    result = _empty_result()
    try:
        days_value = int(days)
    except (TypeError, ValueError):
        return result
    if db is None or days_value <= 0:
        return result
    try:
        batch = max(int(batch_size), 1)
    except (TypeError, ValueError):
        batch = 2000
    current = now if isinstance(now, datetime) else datetime.now()
    cutoff_day = current.date() - timedelta(days=days_value)
    cutoff_date = cutoff_day.isoformat()
    cutoff_ts = datetime.combine(cutoff_day, time.min).isoformat(timespec="seconds")

    try:
        result["delivery_log"] = _batch_delete(
            db, _DELIVERY_DELETE_SQL, (cutoff_date,), batch
        )
    except Exception as exc:
        logger.warning(f"[推送中心][retention] 清理投递日志失败: {exc}")
    try:
        result["audit_log"] = _batch_delete(db, _AUDIT_DELETE_SQL, (cutoff_ts,), batch)
    except Exception as exc:
        logger.warning(f"[推送中心][retention] 清理审计日志失败: {exc}")
    try:
        result["provider_state"] = _purge_provider_state(db, cutoff_day, batch)
    except Exception as exc:
        logger.warning(f"[推送中心][retention] 清理内容源状态失败: {exc}")
    return result
