"""SQLite 连接、迁移与事务封装。

设计依据：架构设计 §5.1（表结构）与 §5.2（关键约束）。
- 每个连接启用 WAL、busy_timeout、foreign_keys=ON；
- 事务使用 BEGIN IMMEDIATE 并通过进程内锁串行化写，嵌套事务用 SAVEPOINT；
- schema_migrations 记录已应用版本，迁移可重复执行。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

PLUGIN_NAME = "astrbot_plugin_push_hub"

# 投递内容快照（delivery_log.content_text）的文本截断上限集中定义：
#   - DELIVERY_SNAPSHOT_TEXT_MAX_LEN：入库快照上限（Scheduler._store_snapshot）
#   - DELIVERY_CONTENT_TEXT_MAX_LEN：日志页 / 统计摘要展示上限（insights），须 <= 入库上限
DELIVERY_SNAPSHOT_TEXT_MAX_LEN = 4000
DELIVERY_CONTENT_TEXT_MAX_LEN = 2000

_STATEMENTS_V1 = [
    """
    CREATE TABLE subscriptions (
      id            INTEGER PRIMARY KEY,
      target_kind   TEXT NOT NULL,
      identity      TEXT NOT NULL,
      umo           TEXT,
      scope         TEXT NOT NULL,
      display_name  TEXT,
      status        TEXT NOT NULL DEFAULT 'active',
      created_by    TEXT,
      created_at    TEXT NOT NULL,
      updated_at    TEXT NOT NULL,
      UNIQUE (identity)
    )
    """,
    """
    CREATE TABLE subscription_items (
      id              INTEGER PRIMARY KEY,
      subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
      provider_id     TEXT NOT NULL,
      params_json     TEXT NOT NULL DEFAULT '{}',
      params_key      TEXT NOT NULL,
      frequency       TEXT NOT NULL DEFAULT 'daily',
      weekdays_json   TEXT NOT NULL DEFAULT '[]',
      time_hhmm       TEXT NOT NULL DEFAULT '08:00',
      enabled         INTEGER NOT NULL DEFAULT 1,
      created_at      TEXT NOT NULL,
      updated_at      TEXT NOT NULL,
      UNIQUE (subscription_id, provider_id, params_key)
    )
    """,
    """
    CREATE TABLE delivery_log (
      id              INTEGER PRIMARY KEY,
      item_id         INTEGER NOT NULL,
      provider_id     TEXT NOT NULL,
      target_identity TEXT NOT NULL,
      content_key     TEXT NOT NULL,
      scheduled_date  TEXT NOT NULL,
      status          TEXT NOT NULL,
      attempts        INTEGER NOT NULL DEFAULT 0,
      next_retry_at   TEXT,
      error           TEXT,
      sent_at         TEXT,
      UNIQUE (item_id, content_key, scheduled_date)
    )
    """,
    """
    CREATE TABLE content_cache (
      content_key  TEXT PRIMARY KEY,
      provider_id  TEXT NOT NULL,
      payload_json TEXT NOT NULL,
      created_at   TEXT NOT NULL,
      expires_at   TEXT
    )
    """,
    """
    CREATE TABLE provider_state (
      provider_id TEXT NOT NULL,
      key         TEXT NOT NULL,
      value_json  TEXT NOT NULL,
      updated_at  TEXT NOT NULL,
      PRIMARY KEY (provider_id, key)
    )
    """,
    """
    CREATE TABLE audit_log (
      id          INTEGER PRIMARY KEY,
      ts          TEXT NOT NULL,
      actor_umo   TEXT,
      actor_id    TEXT,
      action      TEXT NOT NULL,
      target      TEXT,
      detail_json TEXT
    )
    """,
    """
    CREATE TABLE seen_sessions (
      umo        TEXT PRIMARY KEY,
      label      TEXT,
      kind       TEXT,
      first_seen TEXT,
      last_seen  TEXT
    )
    """,
    """
    CREATE TABLE flow_sessions (
      umo        TEXT NOT NULL,
      sender_id  TEXT NOT NULL,
      flow_type  TEXT NOT NULL,
      step_key   TEXT NOT NULL,
      draft_json TEXT NOT NULL,
      mode       TEXT NOT NULL,
      created_at TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      PRIMARY KEY (umo, sender_id)
    )
    """,
    "CREATE INDEX idx_items_subscription ON subscription_items(subscription_id)",
    "CREATE INDEX idx_delivery_item_date ON delivery_log(item_id, scheduled_date)",
    "CREATE INDEX idx_audit_ts ON audit_log(ts)",
]

# v2：subscription_items 增加 visibility / owner_sender_id 与部分唯一索引；移除 quota 表。
# 采用重建表方式兼容已应用 v1 的数据库（旧数据统一回填 visibility='group'）。
_STATEMENTS_V2 = [
    """
    CREATE TABLE subscription_items_v2 (
      id              INTEGER PRIMARY KEY,
      subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
      provider_id     TEXT NOT NULL,
      params_json     TEXT NOT NULL DEFAULT '{}',
      params_key      TEXT NOT NULL,
      frequency       TEXT NOT NULL DEFAULT 'daily',
      weekdays_json   TEXT NOT NULL DEFAULT '[]',
      time_hhmm       TEXT NOT NULL DEFAULT '08:00',
      enabled         INTEGER NOT NULL DEFAULT 1,
      created_at      TEXT NOT NULL,
      updated_at      TEXT NOT NULL,
      visibility      TEXT NOT NULL DEFAULT 'group'
                      CHECK (visibility IN ('group', 'self_only')),
      owner_sender_id TEXT,
      CHECK (
        (visibility = 'group' AND owner_sender_id IS NULL)
        OR (
          visibility = 'self_only'
          AND owner_sender_id IS NOT NULL
          AND owner_sender_id <> ''
        )
      )
    )
    """,
    """
    INSERT INTO subscription_items_v2 (
      id, subscription_id, provider_id, params_json, params_key, frequency,
      weekdays_json, time_hhmm, enabled, created_at, updated_at,
      visibility, owner_sender_id
    )
    SELECT
      id, subscription_id, provider_id, params_json, params_key, frequency,
      weekdays_json, time_hhmm, enabled, created_at, updated_at,
      'group', NULL
    FROM subscription_items
    """,
    "DROP TABLE subscription_items",
    "ALTER TABLE subscription_items_v2 RENAME TO subscription_items",
    "CREATE INDEX idx_items_subscription ON subscription_items(subscription_id)",
    "CREATE UNIQUE INDEX ux_subscription_items_group "
    "ON subscription_items(subscription_id, provider_id, params_key) "
    "WHERE visibility = 'group'",
    "CREATE UNIQUE INDEX ux_subscription_items_self_only "
    "ON subscription_items(subscription_id, provider_id, params_key, owner_sender_id) "
    "WHERE visibility = 'self_only'",
    "DROP TABLE IF EXISTS quota",
]

# v3：退订改为软删除——subscription_items 增加 cancelled_at；部分唯一索引只约束未退订项，
# 已退订项不再占用唯一约束，可按相同参数重新订阅生成新行。
_STATEMENTS_V3 = [
    "ALTER TABLE subscription_items ADD COLUMN cancelled_at TEXT",
    "DROP INDEX IF EXISTS ux_subscription_items_group",
    "CREATE UNIQUE INDEX ux_subscription_items_group "
    "ON subscription_items(subscription_id, provider_id, params_key) "
    "WHERE visibility = 'group' AND cancelled_at IS NULL",
    "DROP INDEX IF EXISTS ux_subscription_items_self_only",
    "CREATE UNIQUE INDEX ux_subscription_items_self_only "
    "ON subscription_items(subscription_id, provider_id, params_key, owner_sender_id) "
    "WHERE visibility = 'self_only' AND cancelled_at IS NULL",
]

# v4：delivery_log 增加投递内容快照（文本 / 图片路径），供投递日志摘要与详情展示。
_STATEMENTS_V4 = [
    "ALTER TABLE delivery_log ADD COLUMN content_text TEXT",
    "ALTER TABLE delivery_log ADD COLUMN content_image_path TEXT",
]

# v5：多选订阅项按「类型 × 省份」在调度期展开为多个变体，delivery_log 增加 variant_key
# 记录变体维度，供失败重试按变体参数重建与冲突诊断使用。
# 注意：v5 时唯一键仍是 (item_id, content_key, scheduled_date)，不含 variant_key——
# 同日多变体去重依赖 content_key 自身带变体维度；v6 起唯一键加入 variant_key。
# 默认值为 ''：v5 之前的旧行没有变体维度，按「该订阅项当日已投递」兼容处理。
_STATEMENTS_V5 = [
    "ALTER TABLE delivery_log ADD COLUMN variant_key TEXT NOT NULL DEFAULT ''",
    "CREATE INDEX idx_delivery_item_date_variant "
    "ON delivery_log(item_id, scheduled_date, variant_key)",
]

# v6：delivery_log 唯一键加入 variant_key——v5 的唯一键 (item_id, content_key,
# scheduled_date) 不含变体维度，provider 的 content_key 未含变体时同日第二变体会被
# 误判为重复投递。按 SQLite 重建表标准步骤（建新表 → INSERT SELECT → DROP 旧表 →
# RENAME → 建索引）重建，保留全部旧行（含 v4 快照列与运行时补列 pending_at）。
# 注意：pending_at 由 _ensure_delivery_pending_at 幂等补列，执行 v6 前需先确保存在。
_STATEMENTS_V6 = [
    """
    CREATE TABLE delivery_log_v6 (
      id                 INTEGER PRIMARY KEY,
      item_id            INTEGER NOT NULL,
      provider_id        TEXT NOT NULL,
      target_identity    TEXT NOT NULL,
      content_key        TEXT NOT NULL,
      scheduled_date     TEXT NOT NULL,
      status             TEXT NOT NULL,
      attempts           INTEGER NOT NULL DEFAULT 0,
      next_retry_at      TEXT,
      error              TEXT,
      sent_at            TEXT,
      content_text       TEXT,
      content_image_path TEXT,
      variant_key        TEXT NOT NULL DEFAULT '',
      pending_at         TEXT,
      UNIQUE (item_id, content_key, scheduled_date, variant_key)
    )
    """,
    """
    INSERT INTO delivery_log_v6 (
      id, item_id, provider_id, target_identity, content_key, scheduled_date,
      status, attempts, next_retry_at, error, sent_at,
      content_text, content_image_path, variant_key, pending_at
    )
    SELECT
      id, item_id, provider_id, target_identity, content_key, scheduled_date,
      status, attempts, next_retry_at, error, sent_at,
      content_text, content_image_path, variant_key, pending_at
    FROM delivery_log
    """,
    "DROP TABLE delivery_log",
    "ALTER TABLE delivery_log_v6 RENAME TO delivery_log",
    "CREATE INDEX idx_delivery_item_date ON delivery_log(item_id, scheduled_date)",
    "CREATE INDEX idx_delivery_item_date_variant "
    "ON delivery_log(item_id, scheduled_date, variant_key)",
]

# v7：查询性能优化——为调度重试、缓存过期清理、日志分页排序与状态/内容源筛选补充索引。
# 语句全部使用 CREATE INDEX IF NOT EXISTS，保证重复执行幂等；不删除任何既有索引
# （idx_delivery_item_date 虽被 idx_delivery_item_date_variant 左前缀覆盖，仍有测试依赖）。
_STATEMENTS_V7 = [
    "CREATE INDEX IF NOT EXISTS idx_delivery_status_retry "
    "ON delivery_log(status, next_retry_at)",
    "CREATE INDEX IF NOT EXISTS idx_content_cache_expires ON content_cache(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_delivery_date_id ON delivery_log(scheduled_date, id)",
    "CREATE INDEX IF NOT EXISTS idx_delivery_status_date "
    "ON delivery_log(status, scheduled_date)",
    "CREATE INDEX IF NOT EXISTS idx_delivery_provider ON delivery_log(provider_id)",
]

# v8：seen_sessions 增加 group_name（群会话显示名，由事件群对象尽力提取；私聊为空串），
# 供订阅管理展示群名；旧库缺该列时 Web 层查询会退回旧列（名称退化为别名 / 成员提示）。
_STATEMENTS_V8 = [
    "ALTER TABLE seen_sessions ADD COLUMN group_name TEXT",
]

MIGRATIONS: list[tuple[int, list[str]]] = [
    (1, _STATEMENTS_V1),
    (2, _STATEMENTS_V2),
    (3, _STATEMENTS_V3),
    (4, _STATEMENTS_V4),
    (5, _STATEMENTS_V5),
    (6, _STATEMENTS_V6),
    (7, _STATEMENTS_V7),
    (8, _STATEMENTS_V8),
]


def _py_lower(value: Any) -> Any:
    """SQLite 自定义函数 py_lower：用 Python str.lower 做 Unicode 安全小写。

    SQLite 内置 lower() / LIKE 只对 ASCII 大小写不敏感；日志搜索下推需要与 Python
    `str.lower()` 一致的语义，故注册此函数供 insights 的 SQL 预过滤使用。
    """
    if value is None:
        return None
    return str(value).lower()


def now_iso() -> str:
    """本地时间 ISO 字符串（秒精度），用于所有 *_at / ts 字段。"""
    return datetime.now().isoformat(timespec="seconds")


def default_db_path() -> str:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path

    return os.path.join(get_astrbot_data_path(), "plugin_data", PLUGIN_NAME, "hub.db")


class Database:
    """SQLite 访问封装：一个实例持有单连接，线程安全（RLock 串行化）。"""

    def __init__(self, path: str, *, busy_timeout_ms: int = 5000) -> None:
        self.path = path
        self.busy_timeout_ms = int(busy_timeout_ms)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._tx_depth = 0

    def connect(self) -> "Database":
        with self._lock:
            if self._conn is not None:
                return self
            if self.path != ":memory:":
                parent = os.path.dirname(os.path.abspath(self.path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(
                self.path,
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.create_function("py_lower", 1, _py_lower, deterministic=True)
            self._conn = conn
            return self

    @property
    def connection(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.connect()
            assert self._conn is not None
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._tx_depth = 0

    def query(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.connection.execute(sql, params).fetchall()

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.connection.execute(sql, params)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常结束提交，异常整体回滚；支持嵌套 savepoint。"""
        with self._lock:
            conn = self.connection
            depth = self._tx_depth
            if depth == 0:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute(f"SAVEPOINT sp_{depth}")
            self._tx_depth = depth + 1
            try:
                yield conn
            except BaseException:
                self._tx_depth = depth
                if depth == 0:
                    conn.execute("ROLLBACK")
                else:
                    conn.execute(f"ROLLBACK TO sp_{depth}")
                    conn.execute(f"RELEASE sp_{depth}")
                raise
            else:
                self._tx_depth = depth
                if depth == 0:
                    conn.execute("COMMIT")
                else:
                    conn.execute(f"RELEASE sp_{depth}")

    def migrate(self) -> list[int]:
        """应用尚未执行的迁移，返回本次应用的版本号列表（幂等）。"""
        applied_now: list[int] = []
        with self.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
            done = {int(row[0]) for row in rows}
            for version, statements in MIGRATIONS:
                if version in done:
                    continue
                if version == 6:
                    # v6 重建表显式复制 pending_at，先幂等补齐该运行时列（旧库可能尚未创建）。
                    self._ensure_delivery_pending_at(conn)
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, now_iso()),
                )
                applied_now.append(version)
            self._ensure_delivery_pending_at(conn)
        return applied_now

    @staticmethod
    def _ensure_delivery_pending_at(conn: sqlite3.Connection) -> None:
        """幂等补充 delivery_log.pending_at（不新增迁移版本号，供 pending 回收判定超时）。"""
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(delivery_log)").fetchall()
        }
        if "pending_at" not in columns:
            conn.execute("ALTER TABLE delivery_log ADD COLUMN pending_at TEXT")
