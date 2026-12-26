"""配置服务：平台设置（hub.*）与内容源配置（providers.<id>.*）的读取、校验、保存与脱敏。

设计要点（详见设置页设计 v1.1 / ADR-006 / ADR-008）：
  - 平台级配置：HUB_FIELDS 声明字段元信息，settings/get 与 settings/save 使用同一套校验；
  - 内容源级配置：provider 声明 ConfigField schema，内核负责类型校验、secret 掩码（留空保留原值）、
    默认值合并与持久化；providers.<id>.* 不写入 _conf_schema.json 扁平表单；
  - 本模块不直接访问数据库/审计，由 Web handler 在保存成功后写 audit_log。
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

from .config import _QUIET_RE, HUB_FIELDS, Prefs
from .provider import ProviderRegistry

SECRET_MASK = "********"

_CAPABILITY_KEYS = ("text", "image", "gen_prompt", "instant_query", "event_trigger")


def _persist(config: Any) -> str:
    save = getattr(config, "save_config", None)
    if callable(save):
        try:
            save()
        except Exception as exc:
            return f"配置写入失败: {exc}"
    return ""


def _option_values(options: Any) -> list[Any]:
    out: list[Any] = []
    for opt in options or []:
        if isinstance(opt, dict):
            out.append(opt.get("value"))
        else:
            out.append(opt)
    return out


def _validate_field(
    meta: dict,
    raw: Any,
    *,
    lower: bool = False,
    extra_allowed: list[Any] | None = None,
) -> tuple[bool, Any, str]:
    """按字段声明的类型校验并清洗单个值；返回 (ok, 清洗后的值, 错误说明)。

    extra_allowed：列表字段带 options 时，额外允许的既有取值（避免旧配置无法保存）。
    """
    typ = meta.get("type", "string")
    if typ == "bool":
        if not isinstance(raw, bool):
            return False, None, "必须是布尔值"
        return True, raw, ""
    if typ == "int":
        if isinstance(raw, bool) or not isinstance(raw, int):
            return False, None, "必须是整数"
        minimum = meta.get("minimum")
        maximum = meta.get("maximum")
        if minimum is not None and raw < minimum:
            return False, None, f"不能小于 {minimum}"
        if maximum is not None and raw > maximum:
            return False, None, f"不能大于 {maximum}"
        return True, raw, ""
    if typ == "select":
        opts = _option_values(meta.get("options"))
        if not isinstance(raw, str):
            return False, None, "必须是选项值"
        value = raw.strip()
        if value not in opts:
            low = {str(o).lower(): o for o in opts}
            if value.lower() in low:
                value = low[value.lower()]
            else:
                joined = " / ".join(str(o) for o in opts)
                return False, None, f"可选值：{joined}"
        return True, value, ""
    if typ in ("list", "priority"):
        if not isinstance(raw, list):
            return False, None, "必须是列表"
        items: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                return False, None, "列表项必须是字符串"
            text = item.strip()
            if not text:
                continue
            items.append(text.lower() if lower else text)
        items = list(dict.fromkeys(items))
        if meta.get("non_empty") and not items:
            return False, None, "不能为空"
        options = _option_values(meta.get("options"))
        if options:
            allowed = {str(item) for item in options}
            allowed |= {str(item).lower() for item in options}
            if extra_allowed:
                allowed |= {str(item) for item in extra_allowed}
                allowed |= {str(item).lower() for item in extra_allowed}
            if meta.get("widget") == "priority_list" or typ == "priority":
                # 有序多选：去重并保留提交顺序，过滤未知项；全空回退字段默认顺序
                items = [item for item in items if item in allowed]
                if not items:
                    fallback = meta.get("default")
                    if isinstance(fallback, list):
                        items = [str(item) for item in fallback]
                return True, items, ""
            unknown = [item for item in items if item not in allowed]
            if unknown:
                return False, None, f"包含未登记的选项：{'、'.join(unknown)}"
        return True, items, ""
    if typ == "textarea":
        if not isinstance(raw, str):
            return False, None, "必须是文本"
        return True, raw.strip(), ""
    if typ == "objects":
        if not isinstance(raw, list):
            return False, None, "必须是对象列表"
        items: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            if not name or not prompt or name in seen_names:
                continue
            seen_names.add(name)
            enabled = item.get("enabled", True)
            if isinstance(enabled, bool):
                flag = enabled
            elif isinstance(enabled, str):
                flag = enabled.strip().lower() in ("1", "true", "yes", "on", "y")
            else:
                flag = bool(enabled)
            items.append({"name": name, "prompt": prompt, "enabled": flag})
        return True, items, ""
    # 默认 string
    if not isinstance(raw, str):
        return False, None, "必须是字符串"
    value = raw.strip()
    if meta.get("non_empty") and not value:
        return False, None, "不能为空"
    if meta.get("name") == "quiet_hours":
        if value.lower() == "off":
            return True, "off", ""
        if not _QUIET_RE.match(value):
            return False, None, "格式应为 HH:MM-HH:MM 或 off"
    return True, value, ""


# ======================== 平台级配置（hub.*） ========================


def _hub_fields(platform_options: list[dict] | None = None) -> list[dict]:
    """HUB_FIELDS 副本；button_platforms 的候选平台由运行时注册表注入。"""
    fields: list[dict] = []
    for meta in HUB_FIELDS:
        data = dict(meta)
        if data["name"] == "button_platforms" and platform_options:
            data["options"] = [dict(item) for item in platform_options]
        fields.append(data)
    return fields


def hub_payload(prefs: Prefs, platform_options: list[dict] | None = None) -> dict:
    """settings/get 返回：字段元信息 + 当前值。"""
    return {
        "ok": True,
        "fields": _hub_fields(platform_options),
        "values": prefs.hub_values(),
    }


def apply_hub_update(
    config: Any, values: Any, platform_options: list[dict] | None = None
) -> tuple[Prefs | None, list[str], list[str]]:
    """校验并保存 hub.*；返回 (新 Prefs | None, 错误列表, 变化字段名列表)。"""
    if not isinstance(values, dict):
        return None, ["请求数据无效：values 必须是对象"], []
    if not isinstance(config, dict):
        return None, ["配置对象不可写"], []
    old_prefs = Prefs(config)
    old_values = old_prefs.hub_values()
    merged = dict(old_values)
    errors: list[str] = []
    for meta in _hub_fields(platform_options):
        name = meta["name"]
        if name not in values:
            continue
        existing = old_values.get(name)
        ok, clean, msg = _validate_field(
            meta,
            values[name],
            lower=bool(meta.get("lower")),
            extra_allowed=existing if isinstance(existing, list) else None,
        )
        if not ok:
            errors.append(f"{meta['label']}：{msg}")
        else:
            merged[name] = clean
    if merged["flow_max_seconds"] < merged["flow_step_timeout"]:
        errors.append("流程最长时长：不能小于单步超时")
    if errors:
        return None, errors, []
    changed = [name for name in merged if merged[name] != old_values.get(name)]
    if not changed:
        return old_prefs, [], []
    old_hub = config.get("hub")
    config["hub"] = merged
    persist_err = _persist(config)
    if persist_err:
        if old_hub is None:
            config.pop("hub", None)
        else:
            config["hub"] = old_hub
        return None, [persist_err], []
    return Prefs(config), [], changed


# ======================== 内容源级配置（providers.<id>.*） ========================


def _field_to_dict(field: Any) -> dict:
    if isinstance(field, dict):
        data = dict(field)
    elif is_dataclass(field):
        data = asdict(field)
    else:
        data = {
            "name": getattr(field, "name", ""),
            "label": getattr(field, "label", ""),
            "type": getattr(field, "type", "string"),
            "default": getattr(field, "default", None),
            "options": getattr(field, "options", []),
            "secret": getattr(field, "secret", False),
            "required": getattr(field, "required", False),
            "section": getattr(field, "section", "基础"),
            "hint": getattr(field, "hint", ""),
            "minimum": getattr(field, "minimum", None),
            "maximum": getattr(field, "maximum", None),
            "widget": getattr(field, "widget", ""),
        }
    data.setdefault("type", "string")
    data.setdefault("default", None)
    data.setdefault("options", [])
    data.setdefault("secret", False)
    data.setdefault("required", False)
    data.setdefault("section", "基础")
    data.setdefault("hint", "")
    data.setdefault("minimum", None)
    data.setdefault("maximum", None)
    data.setdefault("label", data.get("name", ""))
    data.setdefault("widget", "")
    return data


def _enable_field() -> dict:
    return {
        "name": "enable",
        "label": "启用内容源",
        "type": "bool",
        "default": True,
        "options": [],
        "secret": False,
        "required": False,
        "section": "基础",
        "hint": "停用后不出现在订阅菜单；已有订阅保留但调度跳过",
        "minimum": None,
        "maximum": None,
    }


def provider_fields(provider: Any) -> list[dict]:
    """内容源配置字段（schema）：保证包含标准 enable 字段。"""
    raw = getattr(provider, "config_fields", None) or []
    fields = [_field_to_dict(item) for item in raw]
    fields = [item for item in fields if item.get("name")]
    if not any(item["name"] == "enable" for item in fields):
        fields.insert(0, _enable_field())
    return fields


def provider_defaults(provider: Any) -> dict:
    return {item["name"]: item.get("default") for item in provider_fields(provider)}


def provider_raw_section(config: Any, provider_id: str) -> dict:
    providers = config.get("providers") if isinstance(config, dict) else None
    section = providers.get(provider_id) if isinstance(providers, dict) else None
    return dict(section) if isinstance(section, dict) else {}


def _provider_values_raw(provider: Any, config: Any) -> dict:
    raw = provider_raw_section(config, provider.id)
    values: dict = {}
    for field_meta in provider_fields(provider):
        name = field_meta["name"]
        values[name] = raw.get(name, field_meta.get("default"))
    return values


def _normalize_provider_values(provider: Any, values: dict) -> dict:
    """内容源读取期归一化（可选钩子 normalize_config_values）：不改写已存配置。"""
    normalize = getattr(provider, "normalize_config_values", None)
    if not callable(normalize):
        return values
    try:
        cleaned = normalize(dict(values))
    except Exception:
        return values
    return cleaned if isinstance(cleaned, dict) else values


def provider_values(provider: Any, config: Any) -> dict:
    """当前生效值（默认值合并 raw section，secret 不掩码；仅供服务端内部使用）。"""
    return _normalize_provider_values(provider, _provider_values_raw(provider, config))


def provider_values_masked(provider: Any, config: Any) -> dict:
    """当前值（secret 字段非空时返回掩码 SECRET_MASK）。"""
    values = _normalize_provider_values(provider, _provider_values_raw(provider, config))
    for field_meta in provider_fields(provider):
        name = field_meta["name"]
        if field_meta.get("secret") and values.get(name) not in (None, ""):
            values[name] = SECRET_MASK
    return values


def provider_health(provider: Any, config: Any = None) -> dict:
    """内容源健康状态；把当前生效配置传给 provider.health(config)（兼容无参 health）。"""
    try:
        health = None
        if config is not None:
            try:
                values = provider_values(provider, config)
            except Exception:
                values = None
            if values is not None:
                try:
                    health = provider.health(values)
                except TypeError:
                    health = None
        if health is None:
            health = provider.health()
        return {
            "ready": bool(getattr(health, "ready", False)),
            "detail": str(getattr(health, "detail", "") or ""),
        }
    except Exception as exc:
        return {"ready": False, "detail": f"健康检查失败: {exc}"}


def _capabilities(provider: Any) -> dict:
    caps = getattr(provider, "capabilities", None)
    if is_dataclass(caps):
        return asdict(caps)
    if isinstance(caps, dict):
        return {key: bool(caps.get(key, False)) for key in _CAPABILITY_KEYS}
    return {key: bool(getattr(caps, key, False)) for key in _CAPABILITY_KEYS}


def provider_describe(provider: Any, config: Any) -> dict:
    raw = provider_raw_section(config, provider.id)
    return {
        "id": provider.id,
        "name": provider.name,
        "description": str(getattr(provider, "description", "") or ""),
        "enabled": bool(raw.get("enable", True)),
        "health": provider_health(provider, config),
        "capabilities": _capabilities(provider),
        "config_field_count": len(provider_fields(provider)),
    }


def list_providers(registry: ProviderRegistry, config: Any) -> list[dict]:
    return [provider_describe(provider, config) for provider in registry.all()]


def provider_config_payload(provider: Any, config: Any) -> dict:
    raw = provider_raw_section(config, provider.id)
    return {
        "ok": True,
        "provider": {
            "id": provider.id,
            "name": provider.name,
            "description": str(getattr(provider, "description", "") or ""),
        },
        "fields": provider_fields(provider),
        "values": provider_values_masked(provider, config),
        "defaults": provider_defaults(provider),
        "health": provider_health(provider, config),
        "enabled": bool(raw.get("enable", True)),
    }


def apply_provider_update(
    config: Any, provider: Any, values: Any
) -> tuple[dict | None, list[str], list[str]]:
    """校验并保存 providers.<id>.*；secret 留空 / 掩码表示保留原值。"""
    if not isinstance(values, dict):
        return None, ["请求数据无效：values 必须是对象"], []
    if not isinstance(config, dict):
        return None, ["配置对象不可写"], []
    provider_id = provider.id
    fields = provider_fields(provider)
    field_map = {item["name"]: item for item in fields}
    raw_prev = provider_raw_section(config, provider_id)
    merged = dict(provider_defaults(provider))
    merged.update({key: value for key, value in raw_prev.items() if key in field_map})
    errors: list[str] = []
    for name, raw_value in values.items():
        meta = field_map.get(name)
        if meta is None:
            continue
        # secret 留空 / 仅空白 / 掩码：保留原值（必须先 strip 再判空，避免空白串覆盖密钥）
        if meta.get("secret") and (
            raw_value is None
            or (isinstance(raw_value, str) and raw_value.strip() in ("", SECRET_MASK))
        ):
            existing = raw_prev.get(name, meta.get("default", ""))
            merged[name] = "" if existing is None else existing
            continue
        existing = raw_prev.get(name)
        ok, clean, msg = _validate_field(
            meta,
            raw_value,
            lower=bool(meta.get("lower")),
            extra_allowed=existing if isinstance(existing, list) else None,
        )
        if not ok:
            errors.append(f"{meta['label']}：{msg}")
        else:
            merged[name] = clean
    if errors:
        return None, errors, []
    validator = getattr(provider, "validate_config", None)
    if callable(validator):
        try:
            clean_values, provider_errors = validator(dict(merged))
        except Exception as exc:
            return None, [f"内容源配置校验异常: {exc}"], []
        if provider_errors:
            return None, [str(item) for item in provider_errors], []
        if isinstance(clean_values, dict):
            merged = clean_values
    final: dict = {}
    for field_meta in fields:
        name = field_meta["name"]
        final[name] = merged.get(name, field_meta.get("default"))
    for key, value in raw_prev.items():
        if key not in field_map:
            final[key] = value
    changed: list[str] = []
    for name in field_map:
        before = raw_prev.get(name, field_map[name].get("default"))
        after = final.get(name)
        if after != before:
            changed.append(name)
    providers = config.get("providers")
    if not isinstance(providers, dict):
        providers = {}
        config["providers"] = providers
    old_section = providers.get(provider_id)
    providers[provider_id] = final
    persist_err = _persist(config)
    if persist_err:
        if old_section is None:
            providers.pop(provider_id, None)
        else:
            providers[provider_id] = old_section
        return None, [persist_err], []
    return final, [], changed


def toggle_provider(
    config: Any, provider: Any, enabled: Any
) -> tuple[dict | None, list[str], list[str]]:
    if not isinstance(enabled, bool):
        return None, ["enabled 必须是布尔值"], []
    if not isinstance(config, dict):
        return None, ["配置对象不可写"], []
    provider_id = provider.id
    raw = provider_raw_section(config, provider_id)
    before = bool(raw.get("enable", True))
    raw["enable"] = enabled
    providers = config.get("providers")
    if not isinstance(providers, dict):
        providers = {}
        config["providers"] = providers
    old_section = providers.get(provider_id)
    providers[provider_id] = raw
    persist_err = _persist(config)
    if persist_err:
        if old_section is None:
            providers.pop(provider_id, None)
        else:
            providers[provider_id] = old_section
        return None, [persist_err], []
    changed = ["enable"] if before != enabled else []
    return provider_describe(provider, config), [], changed
