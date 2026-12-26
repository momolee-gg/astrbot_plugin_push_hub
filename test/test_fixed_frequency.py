import json
import unittest
from types import SimpleNamespace

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.flow import SubscriptionFlow
from astrbot_plugin_push_hub.hub.models import SubscriptionItem
from astrbot_plugin_push_hub.hub.provider import ProviderRegistry, build_default_registry
from astrbot_plugin_push_hub.hub.subscription import (
    SubscriptionDenied,
    SubscriptionService,
    _declared_fixed_frequency,
    default_params,
    normalize_params,
)


class FixedFrequencyWriteGuardTest(unittest.TestCase):
    """内容源声明 fixed_frequency 时，写层强制频率，兜底 WebUI 等旁路。"""

    def setUp(self):
        self.db = Database(":memory:")
        self.db.connect()
        self.db.migrate()
        self.registry = build_default_registry()
        self.config = {
            "hub": {},
            "providers": {"oil_price": {"app_key": "k"}, "horoscope": {}},
        }
        self.prefs = Prefs(self.config)
        self.service = SubscriptionService(
            self.db, self.registry, self.prefs, config=self.config
        )

    def tearDown(self):
        self.db.close()

    def _item(self, sub, provider_id, params=None, **overrides):
        provider = self.registry.get(provider_id)
        raw_params = params if params is not None else default_params(provider)
        normalized, key = normalize_params(provider, raw_params)
        data = {
            "subscription_id": sub.id if sub and sub.id else 0,
            "provider_id": provider_id,
            "params": normalized,
            "params_key": key,
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "08:00",
            "enabled": True,
            "visibility": "group",
            "owner_sender_id": None,
        }
        data.update(overrides)
        return SubscriptionItem(**data)

    def _row(self, item_id):
        rows = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (int(item_id),)
        )
        return rows[0]

    def _star(self, star):
        return {"star": [star]}

    def test_create_item_forces_declared_daily(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(
            sub,
            self._item(
                sub,
                "horoscope",
                self._star("狮子座"),
                frequency="weekly",
                weekdays=[1, 3],
                time_hhmm="7:30",
            ),
        )
        self.assertEqual(created.frequency, "daily")
        self.assertEqual(created.weekdays, [])
        self.assertEqual(created.time_hhmm, "07:30")
        stored = self.service.get_item(created.id)
        self.assertEqual(stored.frequency, "daily")
        self.assertEqual(stored.weekdays, [])
        row = self._row(created.id)
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(json.loads(row["weekdays_json"]), [])
        self.assertEqual(row["time_hhmm"], "07:30")

        event_item = self.service.create_item(
            sub,
            self._item(
                sub,
                "horoscope",
                self._star("白羊座"),
                frequency="event",
                time_hhmm="09:00",
            ),
        )
        self.assertEqual(event_item.frequency, "daily")
        self.assertEqual(event_item.weekdays, [])

        # 每周无周几的写请求也被吸收为 daily，不因周几校验被拒
        weekly_no_days = self.service.create_item(
            sub,
            self._item(
                sub,
                "horoscope",
                self._star("金牛座"),
                frequency="weekly",
                weekdays=[],
            ),
        )
        self.assertEqual(weekly_no_days.frequency, "daily")

    def test_create_item_keeps_off_for_declared_provider(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(
            sub,
            self._item(
                sub,
                "horoscope",
                self._star("狮子座"),
                frequency="off",
                weekdays=[1],
                time_hhmm="08:30",
            ),
        )
        self.assertEqual(created.frequency, "off")
        self.assertEqual(created.weekdays, [])
        row = self._row(created.id)
        self.assertEqual(row["frequency"], "off")
        self.assertEqual(json.loads(row["weekdays_json"]), [])

    def test_update_item_forces_declared_daily(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(
            sub, self._item(sub, "horoscope", self._star("狮子座"))
        )
        self.assertEqual(created.frequency, "daily")

        item = self.service.get_item(created.id)
        item.frequency = "weekly"
        item.weekdays = [2, 4]
        item.time_hhmm = "09:15"
        updated = self.service.update_item(item)
        self.assertEqual(updated.frequency, "daily")
        self.assertEqual(updated.weekdays, [])
        self.assertEqual(updated.time_hhmm, "09:15")
        stored = self.service.get_item(created.id)
        self.assertEqual(stored.frequency, "daily")
        self.assertEqual(stored.weekdays, [])
        row = self._row(created.id)
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(json.loads(row["weekdays_json"]), [])
        self.assertEqual(row["time_hhmm"], "09:15")

        item = self.service.get_item(created.id)
        item.frequency = "event"
        updated = self.service.update_item(item)
        self.assertEqual(updated.frequency, "daily")
        self.assertEqual(self.service.get_item(created.id).frequency, "daily")

        # 暂停（off）保留
        item = self.service.get_item(created.id)
        item.frequency = "off"
        item.weekdays = [1]
        updated = self.service.update_item(item)
        self.assertEqual(updated.frequency, "off")
        self.assertEqual(updated.weekdays, [])
        self.assertEqual(self.service.get_item(created.id).frequency, "off")

        # 从 off 再改回 weekly 仍强制 daily
        item = self.service.get_item(created.id)
        item.frequency = "weekly"
        item.weekdays = [5]
        updated = self.service.update_item(item)
        self.assertEqual(updated.frequency, "daily")
        self.assertEqual(self.service.get_item(created.id).frequency, "daily")

    def test_fixed_provider_still_validates_time(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(
                sub,
                self._item(
                    sub,
                    "horoscope",
                    self._star("狮子座"),
                    frequency="weekly",
                    weekdays=[1],
                    time_hhmm="25:00",
                ),
            )
        created = self.service.create_item(
            sub, self._item(sub, "horoscope", self._star("狮子座"))
        )
        item = self.service.get_item(created.id)
        item.frequency = "weekly"
        item.weekdays = [1]
        item.time_hhmm = "8:5"
        with self.assertRaises(SubscriptionDenied):
            self.service.update_item(item)
        self.assertEqual(self.service.get_item(created.id).time_hhmm, "08:00")

    def test_undeclared_providers_unchanged(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        for provider_id in ("demo", "oil_price"):
            created = self.service.create_item(
                sub,
                self._item(
                    sub,
                    provider_id,
                    frequency="weekly",
                    weekdays=[3, 1, 3],
                    time_hhmm="07:30",
                ),
            )
            self.assertEqual(created.frequency, "weekly", provider_id)
            self.assertEqual(created.weekdays, [1, 3], provider_id)
            row = self._row(created.id)
            self.assertEqual(row["frequency"], "weekly")
            self.assertEqual(json.loads(row["weekdays_json"]), [1, 3])

            item = self.service.get_item(created.id)
            item.frequency = "event"
            item.weekdays = []
            updated = self.service.update_item(item)
            self.assertEqual(updated.frequency, "event", provider_id)

    def test_registry_none_or_missing_provider_does_not_interfere(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        normalized, key = normalize_params(
            self.registry.get("horoscope"), self._star("狮子座")
        )
        service = SubscriptionService(self.db, None, self.prefs)
        created = service.create_item(
            sub,
            SubscriptionItem(
                subscription_id=sub.id,
                provider_id="horoscope",
                params=normalized,
                params_key=key,
                frequency="weekly",
                weekdays=[2],
                time_hhmm="08:00",
            ),
        )
        self.assertEqual(created.frequency, "weekly")
        self.assertEqual(created.weekdays, [2])
        self.assertEqual(self._row(created.id)["frequency"], "weekly")

        item = service.get_item(created.id)
        item.frequency = "event"
        item.weekdays = []
        updated = service.update_item(item)
        self.assertEqual(updated.frequency, "event")

    def test_registry_missing_provider_does_not_interfere(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(
            sub,
            SubscriptionItem(
                subscription_id=sub.id,
                provider_id="ghost",
                params={},
                params_key="{}",
                frequency="weekly",
                weekdays=[2],
                time_hhmm="08:00",
            ),
        )
        self.assertEqual(created.frequency, "weekly")
        self.assertEqual(created.weekdays, [2])
        item = self.service.get_item(created.id)
        item.frequency = "off"
        item.weekdays = []
        updated = self.service.update_item(item)
        self.assertEqual(updated.frequency, "off")


class FixedFrequencyDeclarationTest(unittest.TestCase):
    """固定频率契约只接受 daily / weekly；off / event / 未知值按未声明处理。"""

    def test_only_daily_and_weekly_accepted(self):
        for value in ("off", "event", "hourly", "", None):
            provider = SimpleNamespace(fixed_frequency=value)
            self.assertEqual(SubscriptionFlow._fixed_frequency(provider), "", value)
            self.assertEqual(_declared_fixed_frequency(provider), "", value)
        for value in ("daily", "weekly", " DAILY "):
            provider = SimpleNamespace(fixed_frequency=value)
            expected = value.strip().lower()
            self.assertEqual(SubscriptionFlow._fixed_frequency(provider), expected)
            self.assertEqual(_declared_fixed_frequency(provider), expected)

    def test_invalid_declared_value_does_not_force_schedule_in_write_guard(self):
        db = Database(":memory:")
        db.connect()
        db.migrate()
        try:
            for index, value in enumerate(("off", "event", "hourly")):
                registry = ProviderRegistry()
                provider_id = f"fake_{index}"
                registry.register(SimpleNamespace(id=provider_id, fixed_frequency=value))
                prefs = Prefs({"hub": {}, "providers": {provider_id: {}}})
                service = SubscriptionService(db, registry, prefs, config={})
                sub = service.ensure_subscription(umo=f"g:GroupMessage:{index}")
                created = service.create_item(
                    sub,
                    SubscriptionItem(
                        subscription_id=sub.id,
                        provider_id=provider_id,
                        params={},
                        params_key="{}",
                        frequency="weekly",
                        weekdays=[1, 3],
                        time_hhmm="08:00",
                    ),
                )
                self.assertEqual(created.frequency, "weekly", value)
                self.assertEqual(created.weekdays, [1, 3], value)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
