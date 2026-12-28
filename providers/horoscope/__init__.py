"""星座运势内容源（id=horoscope）：十二星座每日运势推送与主动查询。

- 取数：ShowAPI 872-1 一次调用取回 日 / 明日 / 周 / 月 四段（计费 1 次）；
- 日期规则：日常 今日+明日 / 周日 今日+本周 / 月初 今日+本月 / 周日且月初 今日+本周+本月；
- 推送频率固定每天（声明 fixed_frequency，向导跳过频率与周几步骤，保留推送时间）；
- 主动查询 /星座（别名 星座运势 / 查星座）：四段全给，订阅门控 + 每日查询配额；
- 海报：唯一内置风格「十二星座专属」HTML 模板（750 宽手机竖屏适配、高度随内容自适应，12 套星座视觉与背景随星座自动切换）+ Chromium 截图，
  按推送场景展示全部段落（与文字消息同一套日期规则）；未装引擎或渲染失败返回 None，只发文字。
- 主动查询 /星座 按当前会话订阅项的 send_mode 决定消息形态：text 只回文字；
  both 返回文字 + 海报；image 只回海报（渲染失败 / 引擎不可用降级为纯文字）。
"""

from __future__ import annotations

import os
import tempfile
from datetime import date, datetime
from typing import Any

from astrbot.api import logger

from ...hub import htmlshot
from ...hub.commands import CommandReply
from ...hub.models import Capabilities, ConfigField, ParamSpec
from ...hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Health,
    ProviderError,
    Schedule,
)
from ...hub.state import ensure_provider_data_dir
from ...hub.subscription import active_items_for_actor, format_schedule
from . import content as content_utils
from . import poster, poster_html, schedule_rules, sources
from .params import (
    DEFAULT_GEN_STYLE_MODE,
    DEFAULT_GEN_STYLES,
    DEFAULT_STAR,
    GEN_STYLE_MODES,
    QUERY_DAILY_LIMIT_DEFAULT,
    QUERY_DAILY_LIMIT_MAX,
    QUERY_DAILY_LIMIT_MIN,
    SEND_MODE_BOTH,
    SEND_MODE_IMAGE,
    SEND_MODE_LABELS,
    SEND_MODE_OPTIONS,
    SEND_MODE_TEXT,
    SEND_MODES,
    STAR_CODES,
    STAR_LABELS,
    STAR_NAMES_BY_CODE,
)

_TRUE_TEXT = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_TEXT = frozenset({"0", "false", "no", "off", "n", ""})


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_TEXT:
            return True
        if text in _FALSE_TEXT:
            return False
        return True
    return bool(value)


def _as_int(value: Any, default: int) -> tuple[bool, int]:
    if isinstance(value, bool):
        return False, default
    if isinstance(value, int):
        return True, value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return True, int(text)
    return False, default


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


class HoroscopeProvider:
    """十二星座运势内容源（ShowAPI 872-1）。"""

    id = "horoscope"
    name = "星座运势"
    description = "十二星座每日运势推送与主动查询（ShowAPI 872-1）"
    capabilities = Capabilities(
        text=True,
        image=True,
        gen_prompt=False,
        instant_query=True,
        event_trigger=False,
    )
    # 声明固定推送频率：向导跳过「推送频率」「推送日」步骤，只保留「推送时间」，落库 daily
    fixed_frequency = "daily"
    params = [
        ParamSpec(
            name="star",
            label="星座",
            type="multiselect",
            options=list(STAR_LABELS),
            default=[DEFAULT_STAR],
            required=True,
            hint="可多选十二星座：直接回复星座名（如：狮子座 / 狮子），或回复序号",
            # 不分组：扁平展示 12 个星座，减少订阅向导点击次数（避免触发飞书回调频控）
        ),
        ParamSpec(
            name="send_mode",
            label="消息形态",
            type="select",
            options=[dict(item) for item in SEND_MODE_OPTIONS],
            default=SEND_MODE_BOTH,
            required=False,
            hint="每个订阅项可单独选择：文字 + 海报 / 仅文字 / 仅海报",
        ),
    ]
    default_schedule = Schedule(frequency="daily", time_hhmm="08:00")
    events: list[str] = []
    config_fields = [
        ConfigField(
            name="app_key",
            label="ShowAPI appKey",
            type="string",
            default="",
            secret=True,
            required=True,
            section="数据源",
            hint=(
                "必填；到 https://www.showapi.com/ 注册并创建应用后获取 appKey，"
                "掩码展示，不落日志与审计明文"
            ),
        ),
        ConfigField(
            name="query_daily_limit",
            label="每日查询上限",
            type="int",
            default=QUERY_DAILY_LIMIT_DEFAULT,
            minimum=QUERY_DAILY_LIMIT_MIN,
            maximum=QUERY_DAILY_LIMIT_MAX,
            section="数据源",
            hint=(
                "主动查询 /星座 每天允许的最大调用次数（0-1000）；0 表示不限制；"
                "查询成功后才计入次数，失败不消耗"
            ),
        ),        ConfigField(
            name="gen_styles",
            label="海报风格",
            type="objects",
            default=[dict(item) for item in DEFAULT_GEN_STYLES],
            section="海报",
            hint=(
                "内置唯一风格「十二星座专属」（一份模板内置 12 套星座视觉，随星座自动切换，高度随内容自适应）；"
                "支持上传自定义 HTML 模板；旧版 7 套风格已下线，残留旧名称会回退默认风格；"
                "修改后请点击保存配置生效"
            ),
        ),
        ConfigField(
            name="gen_style_mode",
            label="风格选择方式",
            type="select",
            default=DEFAULT_GEN_STYLE_MODE,
            options=list(GEN_STYLE_MODES),
            section="海报",
            hint=(
                "random 随机且不与上一次重复 / rotate 轮换启用的风格 / "
                "fixed 固定使用第一个启用的风格"
            ),
        ),    ]

    def __init__(self, context: Any = None) -> None:
        self.context = context
        self._last_error: str | None = None

    # ======================== 配置读取与校验 ========================

    def _config_section(self, data: Any) -> dict:
        """从单个配置字典取出本 provider 的覆盖键值（配置读取单一口径）。"""
        if not isinstance(data, dict):
            return {}
        providers = data.get("providers")
        if isinstance(providers, dict):
            section = providers.get(self.id)
            if isinstance(section, dict):
                return section
        field_names = {item.name for item in self.config_fields}
        if any(key in data for key in field_names):
            return data
        return {}

    def _merge_defaults(self, *layers: Any) -> dict:
        values = {field.name: field.default for field in self.config_fields}
        for layer in layers:
            section = self._config_section(layer)
            for key in values:
                if key in section:
                    values[key] = section[key]
        return values

    def _config_values(self) -> dict:
        context = self.context
        layers: list[Any] = []
        if isinstance(context, dict):
            layers.append(context)
        ctx_config = getattr(context, "config", None) if context is not None else None
        if isinstance(ctx_config, dict):
            layers.append(ctx_config)
        return self._merge_defaults(*layers)

    def _config_for(self, ctx: Any) -> dict:
        """配置读取：ctx.config（或扁平 dict ctx）优先，缺失回退 context 与默认。"""
        config = self._config_values()
        raw: Any = None
        if isinstance(ctx, dict):
            raw = ctx.get("config") if isinstance(ctx.get("config"), dict) else ctx
        elif ctx is not None:
            raw = getattr(ctx, "config", None)
        section = self._config_section(raw)
        for key in config:
            if key in section:
                config[key] = section[key]
        return config

    @staticmethod
    def _ctx_attr(ctx: Any, name: str, default: Any = None) -> Any:
        if ctx is None:
            return default
        if isinstance(ctx, dict):
            return ctx.get(name, default)
        return getattr(ctx, name, default)

    def health(self, config: Any = None) -> Health:
        values = self._config_values()
        if isinstance(config, dict):
            section = self._config_section(config)
            for key in values:
                if key in section:
                    values[key] = section[key]
        app_key = str(values.get("app_key") or "").strip()
        if not app_key:
            return Health(ready=False, detail="缺少配置：ShowAPI appKey")
        if self._last_error:
            return Health(ready=False, detail=f"最近一次调用失败：{self._last_error}")
        return Health(ready=True, detail="配置就绪")

    def validate_config(self, values: dict) -> tuple[dict, list[str]]:
        raw = values if isinstance(values, dict) else {}
        errors: list[str] = []
        clean: dict = {}

        clean["app_key"] = str(raw.get("app_key", "") or "")
        if not clean["app_key"].strip():
            errors.append("ShowAPI appKey：必填")

        limit_ok, limit = _as_int(
            raw.get("query_daily_limit", QUERY_DAILY_LIMIT_DEFAULT),
            QUERY_DAILY_LIMIT_DEFAULT,
        )
        if not limit_ok or limit < QUERY_DAILY_LIMIT_MIN or limit > QUERY_DAILY_LIMIT_MAX:
            errors.append("每日查询上限：应为 0-1000 的整数")
            limit = QUERY_DAILY_LIMIT_DEFAULT
        clean["query_daily_limit"] = limit

        canonical_name = str(DEFAULT_GEN_STYLES[0].get("name") or "").strip()
        raw_styles = raw.get("gen_styles", [dict(item) for item in DEFAULT_GEN_STYLES])
        if raw_styles is None:
            raw_styles = []
        if not isinstance(raw_styles, list):
            errors.append("海报风格：必须是对象列表")
            raw_styles = []
        styles: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in raw_styles:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            # 旧内置风格显示名 / key 归一为当前名称（兼容既有配置）
            if name in ("星夜鎏金", "starry_gold"):
                name = canonical_name
            if not name or not prompt or name in seen_names:
                continue
            seen_names.add(name)
            styles.append(
                {
                    "name": name,
                    "prompt": prompt,
                    "enabled": _as_bool(item.get("enabled", True), True),
                }
            )
        # 旧 7 套内置风格已下线：旧名称/ key 剔除；全部非法 / 留空时回退默认 1 套，避免空数组
        styles = [
            item for item in styles if not poster.is_legacy_style_name(item.get("name"))
        ]
        if not styles:
            styles = [
                {
                    "name": str(item.get("name") or "").strip(),
                    "prompt": str(item.get("prompt") or "").strip(),
                    "enabled": _as_bool(item.get("enabled", True), True),
                }
                for item in DEFAULT_GEN_STYLES
            ]
        clean["gen_styles"] = styles

        style_mode = str(raw.get("gen_style_mode", DEFAULT_GEN_STYLE_MODE) or "").strip()
        if style_mode not in GEN_STYLE_MODES:
            errors.append("风格选择方式：可选值为 random / rotate / fixed")
            style_mode = DEFAULT_GEN_STYLE_MODE
        clean["gen_style_mode"] = style_mode

        return clean, errors

    def normalize_config_values(self, values: dict) -> dict:
        """读取期归一化已存配置：旧版 7 套内置风格残留剔除、旧内置风格名归一。

        只影响配置读取 / 渲染使用的值，不改写已存配置；下次保存时按清洗结果落盘。
        """
        data = dict(values) if isinstance(values, dict) else {}
        clean, _errors = self.validate_config(data)
        styles = clean.get("gen_styles")
        if isinstance(styles, list):
            data["gen_styles"] = styles
        return data

    # ======================== 订阅向导多选展开 ========================

    @staticmethod
    def _as_values(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            items = [raw]
        values: list[str] = []
        for item in items:
            text = "" if item is None else str(item).strip()
            if text and text not in values:
                values.append(text)
        return values

    @classmethod
    def _resolve_star(cls, params: Any) -> str:
        data = params if isinstance(params, dict) else {}
        for value in cls._as_values(data.get("star")):
            if value in STAR_CODES:
                return value
        return DEFAULT_STAR

    @classmethod
    def option_input_forms(cls, text: str) -> list[str]:
        """向导输入匹配的额外形式：支持「狮子」与「狮子座」互相匹配。"""
        raw = "".join(str(text or "").split())
        if not raw:
            return []
        forms: list[str] = []
        if raw in STAR_CODES:
            short = raw[:-1]
            if short and short not in forms:
                forms.append(short)
        elif raw + "座" in STAR_CODES:
            forms.append(raw + "座")
        reverse = STAR_NAMES_BY_CODE.get(raw.lower())
        if reverse and reverse not in forms:
            forms.append(reverse)
        return forms

    @classmethod
    def _send_mode(cls, params: Any) -> str:
        """从订阅参数取消息形态；缺省 / 非法回退「文字 + 海报」（兼容旧订阅项）。"""
        data = params if isinstance(params, dict) else {}
        raw = str(data.get("send_mode") or "").strip()
        return raw if raw in SEND_MODES else SEND_MODE_BOTH

    def expand_subscribe_params(self, params: dict) -> list[dict]:
        """把向导多选的星座展开为「单值」参数变体（每个星座一个变体）。"""
        source = dict(params) if isinstance(params, dict) else {}
        raw_stars = self._as_values(source.get("star"))
        stars = [value for value in raw_stars if value in STAR_CODES]
        if not stars:
            stars = [DEFAULT_STAR]
        variants: list[dict] = []
        for star in stars:
            variant = dict(source)
            variant["star"] = star
            variants.append(variant)
        return variants

    def variant_summary(
        self,
        params: dict,
        frequency: str,
        weekdays: list[int] | None = None,
        time_hhmm: str = "",
    ) -> str | None:
        """确认页单条订阅项摘要：星座｜每天 HH:MM。"""
        data = params if isinstance(params, dict) else {}
        values = self._as_values(data.get("star"))
        if not values:
            return None
        star = values[0]
        mode = self._send_mode(data)
        mode_label = SEND_MODE_LABELS.get(mode, mode)
        schedule_text = format_schedule(self.fixed_frequency or frequency, [], time_hhmm)
        return f"· {star}｜{mode_label}｜{schedule_text}"

    # ======================== 取数（刷新点对齐缓存） ========================

    def _now(self) -> datetime:
        """当前时间（测试可覆盖以固定刷新点）。"""
        return datetime.now()

    async def _load_data(
        self,
        star: str,
        day: date,
        config: dict,
        ctx: Any,
        now: datetime,
        required: list[str] | tuple[str, ...] | None = None,
    ) -> sources.HoroscopeData:
        """取该星座四段运势：同一刷新周期优先读内容源状态缓存，未命中再经共享取数缓存请求。"""
        star_code = STAR_CODES.get(star) or ""
        if not star_code:
            raise ProviderError(f"不支持的星座：{star}")
        app_key = str(config.get("app_key") or "").strip()
        if not app_key:
            raise sources.SourceAuthError(
                "未配置 ShowAPI appKey：请在星座运势内容源配置 appKey"
            )
        required_keys = tuple(required or ())
        slot = schedule_rules.slot_key(now)
        state = self._ctx_attr(ctx, "state", None)
        state_key = f"data:{star}"
        if state is not None:
            try:
                saved = state.get(self.id, state_key)
            except Exception as exc:
                logger.warning(f"[推送中心][horoscope] 读取数据缓存失败 {state_key}: {exc}")
                saved = None
            if isinstance(saved, dict) and str(saved.get("slot") or "") == slot:
                cached = sources.HoroscopeData.from_dict(saved.get("data"))
                if cached.section("day") is not None and all(
                    cached.section(key) is not None for key in required_keys
                ):
                    return cached
        fetch_share = self._ctx_attr(ctx, "fetch_share", None)
        data = await sources.fetch_shared(
            fetch_share,
            sources.share_key(day, star_code, app_key, slot),
            sources.fetch_star,
            app_key,
            star_code,
        )
        # 写状态前校验：数据所属刷新点仍是当前点且所需段落齐全；
        # 缺段不落状态缓存，避免本 slot 内后续投递与重试直接失败而不再取数
        current_slot = schedule_rules.slot_key(self._now())
        complete = all(data.section(key) is not None for key in required_keys)
        if state is not None and current_slot == slot and complete:
            payload = {
                "star": star,
                "star_code": star_code,
                "slot": slot,
                "fetched_at": now.isoformat(timespec="seconds"),
                "app_key_fp": sources.app_key_fingerprint(app_key),
                "data": data.to_dict(),
            }
            try:
                state.set(self.id, state_key, payload)
            except Exception as exc:
                logger.warning(f"[推送中心][horoscope] 写入数据缓存失败 {state_key}: {exc}")
        return data

    async def build(self, ctx: BuildContext) -> Content | None:
        """按日期规则构建推送内容（一条消息只含一个星座）。

        内容键与标题均以接口返回的数据日期为准；同一刷新周期内「只调用一次接口」由
        内容源状态缓存（data:{star}，按刷新点 slot 复用）兜底，content_cache 由
        调度器投递路径统一维护。
        """
        config = self._config_for(ctx)
        star = self._resolve_star(ctx.params)
        date_obj = _coerce_date(ctx.date) or date.today()
        date_str = date_obj.isoformat()
        sections = schedule_rules.sections_for_date(date_obj)
        now = self._now()
        try:
            data = await self._load_data(
                star, date_obj, config, ctx, now, required=sections
            )
        except ProviderError:
            raise
        except sources.SourceError as exc:
            self._last_error = str(exc)
            raise ProviderError(str(exc)) from exc
        except Exception as exc:
            self._last_error = str(exc)
            raise ProviderError(f"星座运势取数失败：{exc}") from exc
        missing = [
            schedule_rules.SECTION_LABELS.get(key, key)
            for key in sections
            if data.section(key) is None
        ]
        if missing:
            message = f"接口未返回{'、'.join(missing)}数据"
            self._last_error = message
            raise ProviderError(message)
        self._last_error = None
        data_date = content_utils.data_date_text(data) or date_str
        text = content_utils.build_text(star, data_date, data, sections)
        content_key = f"horoscope:{star}:{data_date}"
        # 海报按推送场景展示全部段落（与文字消息同一套日期规则：日常 / 周日 / 月初 / 重叠）
        # 消息形态按订阅项参数 send_mode 决定：both / text / image（旧订阅项缺省 both）
        send_mode = self._send_mode(ctx.params)
        day_section = data.section(schedule_rules.SECTION_DAY)
        poster_payload = (
            poster.build_poster_data(star, data_date, data, sections)
            if day_section is not None
            else None
        )
        has_poster = poster_payload is not None
        if send_mode == SEND_MODE_TEXT:
            form = "text_only"
        elif send_mode == SEND_MODE_IMAGE:
            form = "image_only" if has_poster else "text_only"
        else:
            form = "text_then_image" if has_poster else "text_only"
        meta: dict[str, Any] = {
            "form": form,
            "star": star,
            "star_code": STAR_CODES.get(star, ""),
            "sections": list(sections),
            "data_date": data_date,
            "refresh_slot": schedule_rules.slot_key(now),
            "fetched_at": now.isoformat(timespec="seconds"),
            "send_mode": send_mode,
            "poster": poster_payload,
        }
        content = Content(
            provider_id=self.id,
            content_key=content_key,
            date=data_date,
            text=text,
            prompt=None,
            meta=meta,
        )
        return content

    def render_text(self, content: Content, ctx: Any = None) -> str:
        return content.text

    async def _render_horoscope_poster(
        self,
        meta: dict,
        *,
        data_dir: str,
        config: dict,
        state: Any,
    ) -> str | None:
        """星座运势海报（按场景展示全部段落）：选风格 → HTML/CSS 模板 + Chromium 截图。"""
        try:
            meta_dict = meta if isinstance(meta, dict) else {}
            config_dict = config if isinstance(config, dict) else {}
            raw_data = meta_dict.get("poster")
            if not isinstance(raw_data, dict) or not raw_data:
                return None
            day_text = poster.normalize_day(raw_data.get("date"))
            data_dict = dict(raw_data)
            data_dict["date"] = day_text

            # a. 选择风格（random 默认随机且排除上一次 / rotate / fixed）
            pool = poster.normalize_gen_styles(
                config_dict.get("gen_styles")
            ) or poster.normalize_gen_styles(DEFAULT_GEN_STYLES)
            style_mode = str(config_dict.get("gen_style_mode") or DEFAULT_GEN_STYLE_MODE)
            last_style = ""
            if state is not None:
                try:
                    last_style = str(state.get(self.id, "last_style", "") or "").strip()
                except Exception as exc:
                    logger.warning(f"[推送中心][horoscope] 读取上次海报风格失败: {exc}")
                    last_style = ""
            existing_style = str(meta_dict.get("poster_style") or "").strip()
            write_back = True
            selected: dict[str, Any] | None = None
            if existing_style:
                matched = [item for item in pool if item["name"] == existing_style]
                if matched:
                    selected = matched[0]
                    write_back = False
            if selected is None:
                selected = poster.pick_style(pool, style_mode, last_style)
            style_name = str(selected.get("name") or "").strip()
            if not style_name:
                style_name = str(DEFAULT_GEN_STYLES[0]["name"])
            meta_dict["poster_style"] = style_name
            if write_back and state is not None and style_name:
                try:
                    state.set(self.id, "last_style", style_name)
                except Exception as exc:
                    logger.warning(f"[推送中心][horoscope] 记录上次海报风格失败: {exc}")
            # b. provider 专属 posters/ 目录
            posters_dir = self._poster_output_dir(data_dir)
            if not posters_dir:
                return None

            # c. 背景由模板内 12 星座主题 CSS 生成（渐变 + 光晕 + 星点 + 星图），不调用 AI 生图
            # d. HTML/CSS 模板 + Chromium 截图；引擎不可用 / 渲染失败不再回退旧版 Pillow 海报，改为只发文字
            try:
                engine_ready = bool(htmlshot.engine_ready(data_dir))
            except Exception as exc:
                logger.warning(f"[推送中心][horoscope] 海报渲染引擎探测异常: {exc}")
                engine_ready = False
            logger.info(
                f"[推送中心][horoscope] 海报渲染：engine_ready={engine_ready} "
                f"data_dir={data_dir} style={style_name}"
            )
            if not engine_ready:
                logger.warning(
                    "[推送中心][horoscope] 海报渲染引擎不可用，本次不发海报"
                )
                return None
            try:
                html_path = await poster_html.render_poster_html(
                    data_dict,
                    out_dir=posters_dir,
                    style_name=style_name,
                    date_str=day_text,
                    data_dir=data_dir,
                )
            except Exception as exc:
                logger.warning(f"[推送中心][horoscope] HTML 海报渲染异常: {exc}")
                html_path = None
            if html_path and os.path.isfile(str(html_path)):
                return str(html_path)
            logger.warning("[推送中心][horoscope] HTML 海报渲染失败，本次不发海报")
            return None
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 海报渲染失败: {exc}")
            return None

    @staticmethod
    def _poster_output_dir(data_dir: Any) -> str:
        """provider 专属数据目录下 posters/（空目录回退临时目录并确保存在）。"""
        base = str(data_dir or "").strip()
        posters_dir = (
            os.path.join(base, "posters")
            if base
            else os.path.join(tempfile.gettempdir(), "push_hub_horoscope_posters")
        )
        try:
            os.makedirs(posters_dir, exist_ok=True)
            return posters_dir
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 创建海报输出目录失败: {exc}")
            fallback = os.path.join(tempfile.gettempdir(), "push_hub_horoscope_posters")
            try:
                os.makedirs(fallback, exist_ok=True)
                return fallback
            except Exception as exc:
                logger.warning(f"[推送中心][horoscope] 创建兜底海报目录失败: {exc}")
                return ""


    async def render_image(self, content: Content, ctx: Any = None) -> str | None:
        """星座运势海报：HTML+Chromium 渲染，失败返回 None（按消息形态决定是否发送）。"""
        meta = content.meta if isinstance(content.meta, dict) else {}
        try:
            config = self._config_for(ctx)
        except Exception:
            config = {}
        if str(meta.get("form") or "") not in ("text_then_image", "image_only"):
            return None
        if not isinstance(meta.get("poster"), dict) or not meta.get("poster"):
            return None
        try:
            data_dir = str(self._ctx_attr(ctx, "data_dir", "") or "")
            state = self._ctx_attr(ctx, "state", None)
            return await self._render_horoscope_poster(
                meta,
                data_dir=data_dir,
                config=config,
                state=state,
            )
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 海报渲染异常: {exc}")
            return None

    def build_prompt(self, content: Content, ctx: Any = None) -> str | None:
        return None

    async def poll_events(self, ctx: Any = None) -> list:
        return []

    # ======================== 指令（主动查询 + 配额） ========================

    def _command_settings(self, cctx: Any, event: Any = None) -> tuple[dict, Any, date]:
        config = self._config_for(cctx)
        state = self._ctx_attr(cctx, "state", None)
        today = _coerce_date(self._ctx_attr(cctx, "today", None)) or date.today()
        return config, state, today

    @staticmethod
    def _query_limit(config: dict) -> int:
        raw = config.get("query_daily_limit", QUERY_DAILY_LIMIT_DEFAULT)
        if isinstance(raw, bool):
            return QUERY_DAILY_LIMIT_DEFAULT
        if isinstance(raw, (int, float)):
            limit = int(raw)
        elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
            limit = int(raw.strip())
        else:
            return QUERY_DAILY_LIMIT_DEFAULT
        if limit < 0:
            return QUERY_DAILY_LIMIT_DEFAULT
        return min(limit, QUERY_DAILY_LIMIT_MAX)

    @staticmethod
    def _quota_actor(event: Any) -> str:
        """配额主体：{umo}|{sender}。"""
        umo = ""
        sender = ""
        if event is not None:
            umo = str(
                getattr(event, "unified_msg_origin", "") or getattr(event, "umo", "") or ""
            )
            getter = getattr(event, "get_sender_id", None)
            if callable(getter):
                try:
                    sender = str(getter() or "")
                except Exception as exc:
                    logger.warning(f"[推送中心][horoscope] 读取发送者 id 失败: {exc}")
                    sender = ""
            if not sender:
                sender = str(getattr(event, "sender_id", "") or "")
        return f"{umo}|{sender}"

    def _query_quota_bucket(self, state: Any, today: date) -> tuple[str, dict]:
        key = f"quota:{today.isoformat()}"
        try:
            bucket = state.get(self.id, key, {})
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 读取查询配额失败 {key}: {exc}")
            bucket = {}
        if not isinstance(bucket, dict):
            bucket = {}
        return key, bucket

    def _quota_exhausted(self, config: dict, state: Any, event: Any, today: date) -> bool:
        limit = self._query_limit(config)
        if limit <= 0 or state is None:
            return False
        actor = self._quota_actor(event)
        _key, bucket = self._query_quota_bucket(state, today)
        try:
            used = int(bucket.get(actor, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        return used >= limit

    def _consume_quota(self, config: dict, state: Any, event: Any, today: date) -> None:
        limit = self._query_limit(config)
        if limit <= 0 or state is None:
            return
        actor = self._quota_actor(event)
        key, bucket = self._query_quota_bucket(state, today)
        try:
            used = int(bucket.get(actor, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        bucket[actor] = used + 1
        try:
            state.set(self.id, key, bucket)
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 写入查询配额失败 {key}: {exc}")

    @staticmethod
    def _star_arg(args: Any) -> str | None:
        """解析命令星座参数：未传参返回 None，合法返回星座全称，非法返回空串。"""
        text = str(args or "").strip()
        if not text:
            return None
        token = text.split()[0].strip()
        for candidate in (token, f"{token}座"):
            if candidate in STAR_CODES:
                return candidate
        reverse = STAR_NAMES_BY_CODE.get(token.lower())
        if reverse:
            return reverse
        return ""

    def _active_query_items(self, cctx: Any) -> list[dict]:
        """读取当前会话 / 发送人对星座内容源的生效订阅项；缺失或异常返回 []。"""
        if cctx is None:
            return []
        if isinstance(cctx, dict):
            actor = cctx.get("actor")
            db = cctx.get("db")
        else:
            actor = getattr(cctx, "actor", None)
            db = getattr(cctx, "db", None)
        if actor is None or db is None:
            return []
        try:
            conn = db.connection
            return active_items_for_actor(conn, actor, self.id)
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 读取生效订阅项失败: {exc}")
            return []

    def _default_query_star(self, cctx: Any) -> str | None:
        for item in self._active_query_items(cctx):
            params = item.get("params") or {}
            for value in self._as_values(params.get("star")):
                if value in STAR_CODES:
                    return value
        return None

    def _query_send_mode(self, cctx: Any, star: str) -> str:
        """主动查询消息形态：优先取 params 含本次查询星座的生效订阅项，否则取第一条。

        无生效订阅项（免订阅放行场景）按 both 处理；缺失 / 非法 send_mode 归一为 both。
        """
        items = self._active_query_items(cctx)
        if not items:
            return SEND_MODE_BOTH
        matched = [
            item
            for item in items
            if star in self._as_values((item.get("params") or {}).get("star"))
        ]
        primary = (matched or items)[0]
        params = primary.get("params") if isinstance(primary, dict) else None
        return self._send_mode(params)

    async def _render_command_poster(
        self,
        meta: dict[str, Any],
        *,
        cctx: Any,
        config: dict,
        state: Any,
    ) -> str | None:
        """命令路径出图：provider 专属数据目录下的 posters/（取不到走临时目录兜底）。"""
        raw_data_dir = str(self._ctx_attr(cctx, "data_dir", "") or "")
        provider_dir = ensure_provider_data_dir(raw_data_dir, self.id)
        return await self._render_horoscope_poster(
            meta,
            data_dir=provider_dir,
            config=config,
            state=state,
        )

    async def _cmd_star(
        self, event: Any = None, args: str = "", cctx: Any = None
    ) -> str | CommandReply:
        config, state, today = self._command_settings(cctx, event)
        requested = self._star_arg(args)
        if requested == "":
            return "未找到该星座，请使用十二星座名称（如：狮子座 / 狮子）"
        if requested is None:
            star = self._default_query_star(cctx)
            if not star:
                return (
                    "还没有可查询的星座：请先订阅星座运势，或指定星座（如：/星座 狮子座）"
                )
        else:
            star = requested
        if self._quota_exhausted(config, state, event, today):
            return "今日查询次数已用完"
        now = self._now()
        try:
            data = await self._load_data(
                star, today, config, cctx, now, required=schedule_rules.ALL_SECTIONS
            )
        except Exception as exc:
            self._last_error = str(exc)
            return f"❌ 星座运势查询失败：{exc}"
        self._last_error = None
        self._consume_quota(config, state, event, today)
        data_date = content_utils.data_date_text(data) or today.isoformat()
        text = content_utils.build_query_text(star, data_date, data)
        send_mode = self._query_send_mode(cctx, star)
        if send_mode == SEND_MODE_TEXT:
            return text
        try:
            poster_payload = poster.build_poster_data(
                star, data_date, data, schedule_rules.ALL_SECTIONS
            )
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 主动查询海报数据装配失败: {exc}")
            poster_payload = None
        if not isinstance(poster_payload, dict) or not poster_payload:
            return text
        meta: dict[str, Any] = {
            "form": (
                "image_only" if send_mode == SEND_MODE_IMAGE else "text_then_image"
            ),
            "star": star,
            "star_code": STAR_CODES.get(star, ""),
            "sections": list(schedule_rules.ALL_SECTIONS),
            "data_date": data_date,
            "refresh_slot": schedule_rules.slot_key(now),
            "fetched_at": now.isoformat(timespec="seconds"),
            "send_mode": send_mode,
            "poster": poster_payload,
        }
        try:
            path = await self._render_command_poster(
                meta, cctx=cctx, config=config, state=state
            )
        except Exception as exc:
            logger.warning(f"[推送中心][horoscope] 主动查询海报渲染异常: {exc}")
            path = None
        if not path:
            return text
        if send_mode == SEND_MODE_IMAGE:
            return CommandReply(text="", image_path=str(path))
        return CommandReply(text=text, image_path=str(path))

    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                command="星座",
                aliases=["星座运势", "查星座"],
                handler=self._cmd_star,
                requires_subscription=True,
            )
        ]
