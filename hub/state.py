"""Provider 持久化状态（provider_state 表）与数据目录辅助。

- 基于 `provider_state(provider_id, key, value_json, updated_at)` 提供 JSON 读写；
- db 缺失或异常时安全降级（get 返回默认值、set/delete 为空操作并告警）；
- `ensure_provider_data_dir` 按 `<data_dir>/provider_data/<provider_id>` 准备目录，
  创建失败降级为空串并告警，不阻断内容构建。
"""

from __future__ import annotations

import json
import os
from typing import Any

from astrbot.api import logger

from .db import now_iso


class ProviderState:
    """内容源键值状态访问器（JSON 编解码，updated_at 使用 ISO 时间）。"""

    def __init__(self, db: Any = None) -> None:
        self.db = db

    def get(self, provider_id: str, key: str, default: Any = None) -> Any:
        if self.db is None:
            return default
        try:
            rows = self.db.query(
                "SELECT value_json FROM provider_state WHERE provider_id = ? AND key = ?",
                (str(provider_id), str(key)),
            )
        except Exception as exc:
            logger.warning(
                f"[推送中心][state] 读取内容源状态失败 "
                f"provider={provider_id} key={key}: {exc}"
            )
            return default
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value_json"])
        except Exception:
            logger.warning(
                f"[推送中心][state] 内容源状态非法 JSON，已忽略 "
                f"provider={provider_id} key={key}"
            )
            return default

    def set(self, provider_id: str, key: str, value: Any) -> None:
        if self.db is None:
            return
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            logger.warning(
                f"[推送中心][state] 内容源状态序列化失败 "
                f"provider={provider_id} key={key}: {exc}"
            )
            return
        try:
            self.db.execute(
                "INSERT INTO provider_state (provider_id, key, value_json, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(provider_id, key) DO UPDATE SET "
                "value_json = excluded.value_json, updated_at = excluded.updated_at",
                (str(provider_id), str(key), payload, now_iso()),
            )
        except Exception as exc:
            logger.warning(
                f"[推送中心][state] 写入内容源状态失败 "
                f"provider={provider_id} key={key}: {exc}"
            )

    def delete(self, provider_id: str, key: str) -> None:
        if self.db is None:
            return
        try:
            self.db.execute(
                "DELETE FROM provider_state WHERE provider_id = ? AND key = ?",
                (str(provider_id), str(key)),
            )
        except Exception as exc:
            logger.warning(
                f"[推送中心][state] 删除内容源状态失败 "
                f"provider={provider_id} key={key}: {exc}"
            )


def ensure_provider_data_dir(base_dir: str, provider_id: str) -> str:
    """确保内容源数据目录存在并返回路径；基础目录为空或创建失败返回空串。"""
    base = str(base_dir or "").strip()
    pid = str(provider_id or "").strip()
    if not base or not pid:
        return ""
    path = os.path.join(base, "provider_data", pid)
    try:
        os.makedirs(path, exist_ok=True)
    except Exception as exc:
        logger.warning(
            f"[推送中心][state] 创建内容源数据目录失败 provider={pid} path={path}: {exc}"
        )
        return ""
    return path
