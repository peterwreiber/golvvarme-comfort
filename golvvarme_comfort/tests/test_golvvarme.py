import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402
import prices  # noqa: E402
from planner import (PlanError, apply_settings, build_plan, comfort_windows, effective, habit_coverage, learn_habits, learn_rates,  # noqa: E402
                     new_zone_id, next_change,
                     validate, validate_settings, zone_config)

TZ = ZoneInfo("Europe/Stockholm")
ENTITIES = {"climate_entity": "climate.golvvarme", "price_entity": "sensor.elpris",
            "conflict_automation": "automation.golvvarme_efter_elpris"}


def ts(text):
    return datetime.fromisoformat(text).replace(tzinfo=TZ).timestamp()


def flat_prices(day="2026-11-13", value=1.0, days=2, overrides=None):
    start = ts(f"{day}T00:00")
    prices = [(start + i * 900, value) for i in range(96 * days)]
    overrides = overrides or {}
    return [(t, overrides.get(t, v)) for t, v in prices]


def with_range(prices, a, b, value):
    return [(t, value if a <= t < b else v) for t, v in prices]


class PlannerTest(unittest.TestCase):
    def test_defaults_are_valid(self):
        config = validate({})
        self.assertFalse(config["enabled"])
        self.assertEqual(len(config["comfort_periods"]), 2)

    def test_validation_rejects_bad_order_and_times(self):
        with self.assertRaises(PlanError):
            validate({"economy_temp": 22})
        with self.assertRaises(PlanError):
            validate({"comfort_periods": [{"start": "25:00", "end": "06:00"}]})
        with self.assertRaises(PlanError):
            validate({"comfort_periods": [{"start": "05:00", "end": "06:00", "days": []}]})
        with self.assertRaises(PlanError):
            validate({"nope": 1})
        with self.assertRaises(PlanError):
            validate({"enabled": "yes"})

    def test_windows_cross_midnight_and_weekdays(self):
        config = validate({"comfort_periods": [{"start": "22:00", "end": "02:00", "days": [4]}]})  # fredag
        windows = comfort_windows(config, ts("2026-11-13T00:00"), ts("2026-11-15T00:00"), TZ)
        self.assertEqual(windows, [(ts("2026-11-13T22:00"), ts("2026-11-14T02:00"))])

    def test_windows_across_dst_change(self):
        config = validate({"comfort_periods": [{"start": "05:00", "end": "06:00"}]})
        windows = comfort_windows(config, ts("2026-10-24T12:00"), ts("2026-10-26T12:00"), TZ)
        self.assertIn((ts("2026-10-25T05:00"), ts("2026-10-25T06:00")), windows)
        self.assertEqual(windows[0][1] - windows[0][0], 3600)

    def test_flat_price_preheats_latest_possible(self):
        config = validate({})
        plan = build_plan(config, flat_prices(), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        # 21 - 18 = 3 °C at 1 °C/h -> 3 h before 16:30.
        self.assertEqual(plan["preheats"][0], {"start": ts("2026-11-13T13:30"), "comfort_start": ts("2026-11-13T16:30")})
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T13:15")]["target"], 17.0)
        self.assertEqual(row[ts("2026-11-13T13:30")]["target"], 21.0)
        self.assertTrue(row[ts("2026-11-13T13:30")]["reason"].startswith("Förvärmer inför 16:30"))
        self.assertEqual(row[ts("2026-11-13T21:00")]["target"], 17.0)

    def test_preheat_moves_earlier_into_cheap_hours(self):
        config = validate({"max_preheat_hours": 3, "heatup_rate": 2.0})  # needs 1.5 h from 18
        prices = flat_prices(value=2.0)
        prices = with_range(prices, ts("2026-11-13T13:30"), ts("2026-11-13T15:00"), 0.5)
        plan = build_plan(config, prices, ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T13:30"))

    def test_preheat_does_not_move_earlier_when_holding_costs_more(self):
        config = validate({"max_preheat_hours": 3, "heatup_rate": 2.0, "holding_share": 1.0, "cooldown_rate": 0})
        prices = with_range(flat_prices(value=2.0), ts("2026-11-13T13:30"), ts("2026-11-13T14:00"), 1.9)
        plan = build_plan(config, prices, ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T15:00"))

    def test_no_preheat_when_already_warm(self):
        plan = build_plan(validate({"cooldown_rate": 0}), flat_prices(), ts("2026-11-13T15:00"), TZ, current_temp=21.5)
        self.assertNotIn(ts("2026-11-13T16:30"), [p["comfort_start"] for p in plan["preheats"]])

    def test_cooling_floor_needs_preheat_later_in_the_day(self):
        # Warm at 08:00, but 8.5 h at 0.45 °C/h cools it to 17.7 °C by 16:30: 3.3 h of heating needed.
        plan = build_plan(validate({"max_preheat_hours": 5}), flat_prices(), ts("2026-11-13T08:00"), TZ, current_temp=21.5)
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T13:15"))

    def test_preheat_aims_at_reduced_comfort_target(self):
        prices = with_range(flat_prices(value=1.2), ts("2026-11-13T16:30"), ts("2026-11-13T19:00"), 3.0)
        plan = build_plan(validate({"cooldown_rate": 0}), prices, ts("2026-11-13T12:00"), TZ, current_temp=17.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T13:30"))
        self.assertEqual(row[ts("2026-11-13T14:00")]["target"], 20.0)

    EVENING = [{"start": "17:00", "end": "21:30"}]

    def expensive_afternoon(self):
        # 2026-11-17-like: afternoon dearest (12-17), evening 17-22 middling, night and late evening cheap.
        prices = with_range(flat_prices(value=1.5), ts("2026-11-13T12:00"), ts("2026-11-13T17:00"), 3.4)
        return with_range(prices, ts("2026-11-13T17:00"), ts("2026-11-13T22:00"), 2.0)

    def test_expensive_preheat_lowers_the_comfort_goal(self):
        config = validate({"comfort_periods": self.EVENING, "cooldown_rate": 0})
        plan = build_plan(config, self.expensive_afternoon(), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        # 20 instead of 21 °C: 2 h of heating at 3.4 kr instead of 3 h.
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T15:00"))
        self.assertEqual(row[ts("2026-11-13T15:00")]["target"], 20.0)
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 20.0)
        self.assertIn("dyr förvärmning", row[ts("2026-11-13T17:00")]["reason"])
        self.assertEqual(row[ts("2026-11-13T21:15")]["target"], 20.0)
        self.assertEqual(row[ts("2026-11-13T21:30")]["target"], 17.0)

    def test_expensive_preheat_rule_can_be_turned_off(self):
        config = validate({"comfort_periods": self.EVENING, "cooldown_rate": 0, "price_aware_preheat": False})
        plan = build_plan(config, self.expensive_afternoon(), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(plan["preheats"][0]["start"], ts("2026-11-13T14:00"))
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 21.0)

    def test_cheap_preheat_keeps_full_comfort(self):
        config = validate({"comfort_periods": self.EVENING, "cooldown_rate": 0})
        plan = build_plan(config, flat_prices(value=1.5), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 21.0)

    def test_period_temperature_is_validated(self):
        config = validate({"comfort_periods": [{"start": "06:00", "end": "07:00", "temp": 18.5}, {"start": "17:00", "end": "21:00"}]})
        self.assertEqual(config["comfort_periods"][0]["temp"], 18.5)
        self.assertNotIn("temp", config["comfort_periods"][1])
        self.assertNotIn("temp", validate({"comfort_periods": [{"start": "06:00", "end": "07:00", "temp": None}]})["comfort_periods"][0])
        with self.assertRaises(PlanError):
            validate({"comfort_periods": [{"start": "06:00", "end": "07:00", "temp": 16.5}]})  # below economy 17
        with self.assertRaises(PlanError):
            validate({"comfort_periods": [{"start": "06:00", "end": "07:00", "temp": "varm"}]})

    def test_each_period_keeps_its_own_temperature(self):
        config = validate({"comfort_periods": [{"start": "06:00", "end": "07:00", "temp": 18.0},
                                               {"start": "17:00", "end": "21:00"}], "cooldown_rate": 0})
        plan = build_plan(config, flat_prices(value=1.5), ts("2026-11-13T00:00"), TZ, current_temp=17.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T06:00")]["target"], 18.0)
        self.assertEqual(row[ts("2026-11-13T07:00")]["target"], 17.0)
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 21.0)
        # 1 °C to gain in the morning: one hour of preheating instead of the evening's four.
        starts = {p["comfort_start"]: p["start"] for p in plan["preheats"]}
        self.assertEqual(starts[ts("2026-11-13T06:00")], ts("2026-11-13T05:00"))
        self.assertEqual(row[ts("2026-11-13T05:00")]["target"], 18.0)
        self.assertEqual(row[ts("2026-11-13T04:45")]["target"], 17.0)

    def test_overlapping_periods_use_the_warmest(self):
        config = validate({"comfort_periods": [{"start": "17:00", "end": "21:00", "temp": 19.0},
                                               {"start": "18:00", "end": "19:00", "temp": 20.5}], "cooldown_rate": 0})
        plan = build_plan(config, flat_prices(value=1.5), ts("2026-11-13T12:00"), TZ, current_temp=19.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 19.0)
        self.assertEqual(row[ts("2026-11-13T18:00")]["target"], 20.5)
        self.assertEqual(row[ts("2026-11-13T19:00")]["target"], 19.0)

    def test_expensive_comfort_reduction_never_goes_below_economy(self):
        prices = with_range(flat_prices(value=1.5), ts("2026-11-13T06:00"), ts("2026-11-13T08:00"), 3.4)
        config = validate({"comfort_periods": [{"start": "06:00", "end": "08:00", "temp": 17.5}],
                           "comfort_reduction": 2.0, "expensive_mode": "absolute"})
        plan = build_plan(config, prices, ts("2026-11-13T06:00"), TZ, current_temp=17.5)
        self.assertEqual(plan["slots"][0]["target"], 17.0)

    def test_expensive_preheat_lowers_a_period_temperature(self):
        evening = [{"start": "17:00", "end": "21:30", "temp": 20.0}]
        config = validate({"comfort_periods": evening, "cooldown_rate": 0})
        plan = build_plan(config, self.expensive_afternoon(), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 19.0)
        self.assertIn("dyr förvärmning", row[ts("2026-11-13T17:00")]["reason"])

    def test_nobody_home_skips_preheat_and_comfort(self):
        config = validate({"comfort_periods": self.EVENING, "cooldown_rate": 0})
        now = ts("2026-11-13T12:00")
        plan = build_plan(config, flat_prices(), now, TZ, current_temp=18.0, away_since=now - 20 * 60)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(plan["preheats"], [])
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 17.0)
        self.assertIn("Ingen hemma", row[ts("2026-11-13T17:00")]["reason"])

    def test_short_absence_changes_nothing(self):
        config = validate({"comfort_periods": self.EVENING, "cooldown_rate": 0})
        now = ts("2026-11-13T12:00")
        home = build_plan(config, flat_prices(), now, TZ, current_temp=18.0)
        brief = build_plan(config, flat_prices(), now, TZ, current_temp=18.0, away_since=now - 10 * 60)
        self.assertEqual(home, brief)

    def test_long_absence_uses_setback(self):
        config = validate({"comfort_periods": self.EVENING})
        now = ts("2026-11-13T12:00")
        plan = build_plan(config, flat_prices(), now, TZ, current_temp=18.0, away_since=now - 5 * 3600)
        self.assertEqual({r["target"] for r in plan["slots"]}, {16.0})

    def test_presence_states_and_validation(self):
        from planner import presence_home
        self.assertTrue(presence_home("person.peter", "home"))
        self.assertFalse(presence_home("person.peter", "Jobb"))
        self.assertFalse(presence_home("person.peter", "not_home"))
        self.assertTrue(presence_home("zone.home", "2"))
        self.assertFalse(presence_home("zone.home", "0"))
        self.assertTrue(presence_home("binary_sensor.anyone_home", "on"))
        self.assertFalse(presence_home("binary_sensor.anyone_home", "off"))
        for state in ("unavailable", "unknown", None):
            self.assertIsNone(presence_home("binary_sensor.anyone_home", state))
        self.assertEqual(validate({"presence_entity": "zone.home"})["presence_entity"], "zone.home")
        with self.assertRaises(PlanError):
            validate({"presence_entity": "sensor.temperature"})

    def test_vacation_replaces_comfort_and_preheats_before_return(self):
        config = validate({"vacation": {"enabled": True, "start": "2026-11-13T10:00", "end": "2026-11-15T17:00", "temp": 12},
                           "cooldown_rate": 0})
        plan = build_plan(config, flat_prices(days=3), ts("2026-11-13T09:00"), TZ, current_temp=12.0, horizon_hours=72)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T09:45")]["target"], 17.0)
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 12.0)
        self.assertEqual(row[ts("2026-11-13T17:00")]["reason"], "Semester")
        self.assertEqual(row[ts("2026-11-14T05:30")]["target"], 12.0)
        # Home at 17:00 inside the 16:30-21:00 period: warm floor from then, preheated before.
        self.assertEqual(row[ts("2026-11-15T17:00")]["target"], 21.0)
        self.assertTrue(row[ts("2026-11-15T15:00")]["reason"].startswith("Förvärmer inför 17:00"))
        self.assertEqual(row[ts("2026-11-15T13:45")]["reason"], "Semester")

    def test_vacation_validation(self):
        with self.assertRaises(PlanError):
            validate({"vacation": {"enabled": True, "start": "2026-11-15T10:00", "end": "2026-11-14T10:00"}})
        with self.assertRaises(PlanError):
            validate({"vacation": {"enabled": True, "start": "igår", "end": "2026-11-14T10:00"}})
        with self.assertRaises(PlanError):
            validate({"vacation": {"enabled": False, "x": 1}})
        self.assertEqual(validate({"vacation": {"enabled": True, "start": "2026-11-13T10:00:30", "end": "2026-11-14T10:00"}})
                         ["vacation"]["start"], "2026-11-13T10:00")

    def test_expensive_relative_sets_back_outside_comfort_and_reduces_inside(self):
        config = validate({})
        prices = flat_prices(value=1.2)
        prices = with_range(prices, ts("2026-11-13T07:00"), ts("2026-11-13T09:00"), 3.0)
        prices = with_range(prices, ts("2026-11-13T17:00"), ts("2026-11-13T19:00"), 3.0)
        prices = with_range(prices, ts("2026-11-13T19:00"), ts("2026-11-13T21:00"), 2.5)
        plan = build_plan(config, prices, ts("2026-11-13T06:30"), TZ, current_temp=21.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T07:00")]["target"], 16.0)
        self.assertEqual(row[ts("2026-11-13T07:00")]["reason"], "Dyr el – sänkt")
        self.assertEqual(row[ts("2026-11-13T17:00")]["target"], 20.0)
        self.assertEqual(row[ts("2026-11-13T10:00")]["target"], 17.0)

    def test_relative_never_expensive_below_minimum_price(self):
        prices = with_range(flat_prices(value=0.3), ts("2026-11-13T07:00"), ts("2026-11-13T12:00"), 0.8)
        plan = build_plan(validate({}), prices, ts("2026-11-13T06:30"), TZ, current_temp=21.0)
        self.assertFalse(any(r["expensive"] for r in plan["slots"]))

    def test_absolute_mode_and_cheap_boost(self):
        config = validate({"expensive_mode": "absolute", "expensive_price": 2.8, "cheap_boost_below": 0.4})
        prices = with_range(flat_prices(value=1.0), ts("2026-11-13T09:00"), ts("2026-11-13T10:00"), 3.0)
        prices = with_range(prices, ts("2026-11-13T11:00"), ts("2026-11-13T12:00"), 0.2)
        plan = build_plan(config, prices, ts("2026-11-13T08:00"), TZ, current_temp=21.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T09:00")]["target"], 16.0)
        self.assertEqual(row[ts("2026-11-13T11:00")]["target"], 21.0)
        self.assertEqual(row[ts("2026-11-13T11:00")]["reason"], "Billig el – extra värme")

    def test_committed_preheat_is_kept(self):
        config = validate({})
        start = ts("2026-11-13T14:00")
        plan = build_plan(config, flat_prices(), ts("2026-11-13T15:00"), TZ, current_temp=20.9,
                          committed_preheat={ts("2026-11-13T16:30"): start})
        self.assertEqual(plan["slots"][0]["target"], 21.0)

    def test_missing_prices_fall_back_to_latest_start(self):
        prices = [p for p in flat_prices(days=1) if p[0] < ts("2026-11-13T12:00")]
        plan = build_plan(validate({}), prices, ts("2026-11-13T11:00"), TZ, current_temp=19.0)
        self.assertTrue(all(r["price"] is None for r in plan["slots"] if r["t"] >= ts("2026-11-13T12:00")))
        self.assertEqual(len(plan["slots"]), 24)  # minimum six hours even without future prices

    def test_hourly_prices_are_supported(self):
        start = ts("2026-11-13T00:00")
        prices = [(start + i * 3600, 1.0) for i in range(48)]
        plan = build_plan(validate({}), prices, ts("2026-11-13T12:10"), TZ, current_temp=18.0)
        self.assertTrue(all(r["price"] == 1.0 for r in plan["slots"]))
        self.assertEqual(plan["slots"][0]["t"], ts("2026-11-13T12:00"))

    def test_short_expensive_blips_are_ignored(self):
        prices = flat_prices(day="2026-11-12", value=1.2, days=3)
        prices = with_range(prices, ts("2026-11-13T00:00"), ts("2026-11-13T00:15"), 3.0)   # one quarter
        prices = with_range(prices, ts("2026-11-13T18:00"), ts("2026-11-13T18:30"), 3.0)   # inside comfort
        prices = with_range(prices, ts("2026-11-13T09:00"), ts("2026-11-13T10:00"), 3.0)   # a full hour
        plan = build_plan(validate({}), prices, ts("2026-11-12T23:30"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual((row[ts("2026-11-13T00:00")]["target"], row[ts("2026-11-13T00:00")]["expensive"]), (17.0, False))
        self.assertEqual(row[ts("2026-11-13T18:00")]["target"], 21.0)
        self.assertEqual(row[ts("2026-11-13T09:00")]["target"], 16.0)
        changes = [r["t"] for prev, r in zip(plan["slots"], plan["slots"][1:]) if r["target"] != prev["target"]]
        self.assertNotIn(ts("2026-11-13T18:00"), changes)

    def test_running_expensive_period_keeps_its_length_after_now(self):
        prices = with_range(flat_prices(value=1.2), ts("2026-11-13T09:00"), ts("2026-11-13T10:00"), 3.0)
        plan = build_plan(validate({}), prices, ts("2026-11-13T09:40"), TZ, current_temp=18.0)
        self.assertEqual((plan["slots"][0]["target"], plan["slots"][0]["expensive"]), (16.0, True))

    def test_expensive_run_at_end_of_known_prices_is_kept(self):
        prices = [p for p in flat_prices(value=1.2) if p[0] < ts("2026-11-14T00:00")]
        prices = with_range(prices, ts("2026-11-13T23:30"), ts("2026-11-14T00:00"), 3.0)
        plan = build_plan(validate({}), prices, ts("2026-11-13T20:00"), TZ, current_temp=18.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertTrue(row[ts("2026-11-13T23:30")]["expensive"])

    def test_short_cheap_boost_is_ignored(self):
        config = validate({"cheap_boost_below": 0.4})
        prices = with_range(flat_prices(value=1.0), ts("2026-11-13T11:00"), ts("2026-11-13T11:30"), 0.2)
        plan = build_plan(config, prices, ts("2026-11-13T08:00"), TZ, current_temp=21.0)
        row = {r["t"]: r for r in plan["slots"]}
        self.assertEqual(row[ts("2026-11-13T11:00")]["target"], 17.0)

    def test_next_change(self):
        plan = build_plan(validate({}), flat_prices(), ts("2026-11-13T12:00"), TZ, current_temp=18.0)
        self.assertEqual(next_change(plan)["t"], ts("2026-11-13T13:30"))


class FakeHA:
    def __init__(self, climate=None, prices=None, platform="tibber", price_attrs=None):
        self.climate = climate or {"entity_id": "climate.golvvarme", "state": "auto", "attributes": {
            "current_temperature": 18.0, "temperature": 17, "hvac_action": "idle", "hvac_modes": ["heat", "auto"],
            "min_temp": 5, "max_temp": 35}}
        self.prices = prices if prices is not None else flat_prices()
        self.platform = platform
        self.price_attrs = price_attrs or {"unit_of_measurement": "SEK/kWh"}
        self.calls = []
        self.automation_on = False
        self.fail_prices = False
        self.store_step = None  # thermostat that rounds stored setpoints to this step
        self.history_rows = []

    def history(self, entity_id, start, end):
        return self.history_rows

    def state(self, entity_id):
        if entity_id.startswith("automation."):
            return {"state": "on" if self.automation_on else "off", "attributes": {"friendly_name": "Gammal"}}
        if entity_id.startswith("sensor."):
            return {"entity_id": entity_id, "state": "1.0", "attributes": self.price_attrs}
        return self.climate

    def time_zone(self):
        return "Europe/Stockholm"

    def service(self, domain, name, data, response=False):
        tz = ZoneInfo("Europe/Stockholm")
        if domain in ("tibber", "nordpool") and self.fail_prices:
            raise app.HaError("Priser nere")
        if domain == "tibber":
            return {"service_response": {"prices": {"Hem": [
                {"start_time": datetime.fromtimestamp(t, tz).isoformat(), "price": v} for t, v in self.prices]}}}
        if domain == "nordpool":
            self.calls.append((domain, name, data))
            day = data["date"]
            rows = [{"start": datetime.fromtimestamp(t, tz).isoformat(), "end": datetime.fromtimestamp(t + 900, tz).isoformat(),
                     "price": v * 1000} for t, v in self.prices if datetime.fromtimestamp(t, tz).date().isoformat() == day]
            if not rows:
                raise app.HaError("Inga priser")
            return {"service_response": {data["areas"][0]: rows}}
        self.calls.append((domain, name, data))
        if domain == "climate" and name == "set_temperature":
            stored = data["temperature"]
            if self.store_step:
                stored = int(stored / self.store_step) * self.store_step
            self.climate = {**self.climate, "state": data.get("hvac_mode", self.climate["state"]),
                            "attributes": {**self.climate["attributes"], "temperature": stored}}
        if domain == "climate" and name == "set_hvac_mode":
            self.climate = {**self.climate, "state": data["hvac_mode"]}
        return []

    def request(self, path, data=None):
        if path == "/template":
            return {"platform": self.platform, "entry": "ENTRY1", "device": "SE3"}
        self.calls.append(("request", path, data))
        return {}

def run(start, minutes, temps, heating, target):
    """Readings every 15 minutes from start, linearly between temps[0] and temps[1]."""
    steps = minutes // 15
    return [{"t": start + k * 900, "current": round(temps[0] + (temps[1] - temps[0]) * k / steps, 1),
             "target": target, "heating": heating} for k in range(steps + 1)]


class LearnedRatesTest(unittest.TestCase):
    def history(self):
        points, t = [], 1_800_000_000
        for _ in range(4):
            points += run(t, 120, (17.0, 19.4), True, 21)      # 1.2 °C/h warm-up
            t += 120 * 60 + 60
            points += run(t, 240, (19.4, 17.6), False, 16)     # 0.45 °C/h cool-down
            t += 240 * 60 + 60
            for k in range(4):                                  # holding: short on/off cycles, flat floor
                points += run(t, 15, (17.6, 17.6), k % 2 == 0, 17.5)
                t += 15 * 60 + 60
        return points

    def test_rates_are_medians_of_real_warm_ups_and_cool_downs(self):
        learned = learn_rates(self.history())
        self.assertEqual((learned["heatup_rate"], learned["cooldown_rate"]), (1.2, 0.45))
        self.assertEqual((learned["heat_runs"], learned["cool_runs"]), (4, 4))

    def test_short_or_few_runs_teach_nothing(self):
        few = learn_rates(self.history()[:30])
        self.assertIsNone(few["heatup_rate"])
        self.assertIsNone(learn_rates(run(1_800_000_000, 30, (17, 19), True, 21))["heatup_rate"])
        # Idle with the target above the floor is not a cool-down (the thermostat would heat).
        self.assertIsNone(learn_rates(run(1_800_000_000, 240, (19, 17), False, 21) * 3)["cooldown_rate"])

    def test_learned_rates_only_used_when_chosen(self):
        config = validate({})
        learned = {"heatup_rate": 1.5, "cooldown_rate": None}
        self.assertIs(effective(config, learned), config)
        on = effective({**config, "learn_rates": True}, learned)
        self.assertEqual((on["heatup_rate"], on["cooldown_rate"]), (1.5, config["cooldown_rate"]))
        with self.assertRaises(PlanError):
            validate({"learn_rates": "ja"})


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ha = FakeHA()
        self.controller = app.Controller(self.ha, self.dir.name)
        self.controller.save_settings(ENTITIES)

    def tearDown(self):
        self.dir.cleanup()

    def writes(self):
        return [c for c in self.ha.calls if c[0] == "climate"]

    def test_presence_tracks_absence_and_unknown_counts_as_home(self):
        states = {"binary_sensor.anyone_home": "off"}
        original = self.ha.state
        self.ha.state = lambda e: {"entity_id": e, "state": states[e], "attributes": {}} if e in states else original(e)
        self.controller.save_settings({"presence_entity": "binary_sensor.anyone_home",
                                       "comfort_periods": [{"start": "17:00", "end": "21:30"}]})
        now = ts("2026-11-13T12:00")
        self.controller.tick(now)
        self.assertEqual(self.controller.away_since, now)
        self.controller.tick(now + 20 * 60)
        self.assertEqual(self.controller.plan["preheats"], [])
        self.assertIn("Ingen hemma", self.controller.status["reason"])
        self.assertIsNone(self.controller.status["next_change"], "Nobody home: economy for the whole plan")
        states["binary_sensor.anyone_home"] = "unavailable"
        self.controller.tick(now + 25 * 60)
        self.assertIsNone(self.controller.away_since, "Unknown presence never keeps the house cold")
        states["binary_sensor.anyone_home"] = "on"
        self.controller.tick(now + 26 * 60)
        self.assertEqual(self.controller.status["presence"]["home"], True)
        self.assertTrue(self.controller.plan["preheats"])

    def near_setup(self, peter):
        """zone.home empty; Peter at (lat, lon) or without GPS (None)."""
        home = {"entity_id": "zone.home", "state": "0", "attributes": {"latitude": 59.2327, "longitude": 18.1463}}
        person = {"entity_id": "person.peter", "state": "Jobb", "attributes": {"friendly_name": "Peter"}}
        if peter:
            person["attributes"].update(latitude=peter[0], longitude=peter[1])
        self.everything = [home, person, {"entity_id": "person.anne", "state": "not_home", "attributes": {}}]
        original = self.ha.state
        self.ha.state = lambda e: home if e == "zone.home" else original(e)
        self.ha.states = lambda: self.everything
        self.controller.save_settings({"presence_entity": "zone.home", "presence_near_km": 25,
                                       "comfort_periods": [{"start": "17:00", "end": "21:30"}]})

    def test_someone_near_home_keeps_preheating(self):
        self.near_setup((59.3643, 18.0179))  # work, about 16 km away
        now = ts("2026-11-13T12:00")
        self.controller.tick(now)
        self.controller.tick(now + 20 * 60)
        self.assertIsNone(self.controller.away_since)
        self.assertTrue(self.controller.plan["preheats"])
        near = self.controller.status["presence"]["near"]
        self.assertEqual(near["name"], "Peter")
        self.assertAlmostEqual(near["km"], 16, delta=1)
        messages = [e["message"] for e in self.controller.events.recent()]
        self.assertEqual(sum("16 km bort" in m for m in messages), 1)
        self.assertFalse(any("Ingen hemma enligt" in m for m in messages))

    def test_far_away_counts_as_away(self):
        self.near_setup((57.7089, 11.9746))  # Göteborg
        now = ts("2026-11-13T12:00")
        self.controller.tick(now)
        self.controller.tick(now + 20 * 60)
        self.assertEqual(self.controller.away_since, now)
        self.assertEqual(self.controller.plan["preheats"], [])
        self.assertIn("Ingen hemma", self.controller.status["reason"])
        # Driving back within range brings back the normal plan.
        self.everything[1]["attributes"].update(latitude=59.30, longitude=18.10)
        self.controller.tick(now + 30 * 60)
        self.assertIsNone(self.controller.away_since)
        self.assertTrue(self.controller.plan["preheats"])

    def test_no_gps_keeps_presence_working_and_ha_error_counts_as_home(self):
        self.near_setup(None)
        now = ts("2026-11-13T12:00")
        self.controller.tick(now)
        self.assertEqual(self.controller.away_since, now, "Without positions presence works as before")

        def broken():
            raise app.HaError("nere")
        self.ha.states = broken
        self.controller.tick(now + 20 * 60)
        self.assertIsNone(self.controller.away_since, "Unreadable positions never keep the house cold")
        self.assertEqual(self.controller.status["presence"]["near"], "error")

    def test_near_off_by_default(self):
        self.near_setup((59.3643, 18.0179))
        self.controller.save_settings({"presence_near_km": 0})
        now = ts("2026-11-13T12:00")
        self.controller.tick(now)
        self.assertEqual(self.controller.away_since, now)

    def test_distance_and_validation(self):
        from planner import distance_km, nearest_person
        self.assertAlmostEqual(distance_km((59.3293, 18.0686), (57.7089, 11.9746)), 398, delta=3)
        self.assertIsNone(nearest_person((59.0, 18.0), [{"entity_id": "person.x", "attributes": {}}]))
        self.assertEqual(validate({})["presence_near_km"], 0)
        with self.assertRaises(PlanError):
            validate({"presence_near_km": -1})

    def test_learned_rates_reach_the_status_and_the_plan(self):
        self.ha.history_rows = [{"last_changed": datetime.fromtimestamp(p["t"]).astimezone().isoformat(),
                                 "attributes": {"current_temperature": p["current"], "temperature": p["target"],
                                                "hvac_action": "heating" if p["heating"] else "idle"}}
                                for p in LearnedRatesTest().history()]
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.controller.status["learned_rates"]["heatup_rate"], 1.2)
        self.assertFalse(self.controller.status["learned_rates"]["in_use"])
        self.controller.save_settings({"learn_rates": True})
        self.controller.tick(ts("2026-11-13T14:01"))
        self.assertTrue(self.controller.status["learned_rates"]["in_use"])
        # Read again only after the refresh interval.
        self.ha.history_rows = []
        self.controller.tick(ts("2026-11-13T15:00"))
        self.assertEqual(self.controller.status["learned_rates"]["heatup_rate"], 1.2)

    def test_dry_run_never_writes(self):
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.controller.status["target"], 21.0)
        self.assertIn("bara plan", self.controller.status["message"])

    def test_enabled_writes_target_once_then_follows(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.writes(), [("climate", "set_temperature",
                                          {"entity_id": "climate.golvvarme", "hvac_mode": "heat", "temperature": 21.0})])
        self.controller.tick(ts("2026-11-13T14:01"))
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.controller.status["message"], "Termostaten följer planen")

    def test_rate_limit_between_writes(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T21:01"))
        self.ha.climate["attributes"]["temperature"] = 25  # someone changed it by hand
        self.controller.tick(ts("2026-11-13T21:03"))
        self.assertEqual(len(self.writes()), 1)
        self.controller.tick(ts("2026-11-13T21:07"))
        self.assertEqual(len(self.writes()), 2)

    def test_disabling_hands_back_to_program(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.controller.save_settings({"enabled": False})
        self.assertEqual(self.writes()[-1], ("climate", "set_hvac_mode", {"entity_id": "climate.golvvarme", "hvac_mode": "auto"}))

    def test_missing_prices_hand_back(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.ha.fail_prices = True
        self.controller.prices = []
        self.controller.tick(ts("2026-11-13T14:10"))
        self.assertEqual(self.writes()[-1][1], "set_hvac_mode")
        self.assertIn("Inga elpriser", self.controller.status["message"])

    def test_unavailable_thermostat_is_not_written(self):
        self.controller.save_settings({"enabled": True})
        self.ha.climate = {"state": "unavailable", "attributes": {}}
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.writes(), [])

    def test_thermostat_that_ignores_writes_backs_off(self):
        self.controller.save_settings({"enabled": True})
        real = self.ha.service

        def ignoring(domain, name, data, response=False):
            if domain != "climate":
                return real(domain, name, data, response)
            self.ha.calls.append((domain, name, data))  # accepted by HA, never stored by the thermostat
            return []
        self.ha.service = ignoring
        start = ts("2026-11-13T14:00")
        for minute in range(0, 60):
            self.controller.tick(start + minute * 60)
        # three tries five minutes apart (0, 5, 10), then only every 30 minutes (40)
        self.assertEqual(len(self.writes()), 4)
        self.assertIn("inte tagit emot 21,0", self.controller.status["error"])
        errors = [e for e in self.controller.events.rows if e["kind"] == "error"]
        self.assertEqual(len(errors), 1)
        self.ha.climate = {**self.ha.climate, "state": "heat",
                           "attributes": {**self.ha.climate["attributes"], "temperature": 21.0}}
        self.controller.tick(start + 3600)
        self.assertIsNone(self.controller.unconfirmed)
        self.assertNotIn("error", self.controller.status)

    def test_unreadable_thermostat_is_published(self):
        self.controller.tick(ts("2026-11-13T14:00"))
        self.ha.state = lambda entity_id: (_ for _ in ()).throw(app.HaError("nere"))
        self.ha.calls.clear()
        self.controller.tick(ts("2026-11-13T14:01"))
        published = {c[1]: c[2]["state"] for c in self.ha.calls if c[0] == "request"}
        self.assertEqual(published["/states/sensor.golvvarme_comfort_status"], "Väntar")

    def test_events_use_decimal_comma(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertTrue(self.controller.events.recent(1)[0]["message"].startswith("21,0 °C"))

    def test_too_large_request_is_rejected(self):
        import threading
        from http.server import ThreadingHTTPServer
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.handler_for(self.controller, open_access=True))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        body = json.dumps({"comfort_temp": 22.0, "x": "a" * 20000}).encode()
        request = Request(f"http://127.0.0.1:{server.server_port}/api/settings", data=body, method="POST",
                          headers={"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=3)
        self.assertEqual(caught.exception.code, 413)
        caught.exception.close()
        self.assertEqual(self.controller.config["comfort_temp"], 21.0)

    def test_conflict_reported(self):
        self.ha.automation_on = True
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.controller.status["conflict"]["entity_id"], "automation.golvvarme_efter_elpris")

    def test_preheat_committed_while_room_warms(self):
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.ha.climate["attributes"]["current_temperature"] = 20.8  # would now need only 0.2 h
        self.controller.tick(ts("2026-11-13T14:30"))
        self.assertEqual(self.controller.status["target"], 21.0)

    def test_settings_persist(self):
        self.controller.save_settings({"comfort_temp": 22.0})
        again = app.Controller(self.ha, self.dir.name)
        self.assertEqual(again.config["comfort_temp"], 22.0)
        self.assertEqual(json.loads((Path(self.dir.name) / "settings.json").read_text())["zones"][0]["comfort_temp"], 22.0)

    def test_heating_summary(self):
        rows = [{"last_changed": "2026-11-13T10:00:00+01:00", "attributes": {"hvac_action": "heating"}},
                {"last_changed": "2026-11-13T11:30:00+01:00", "attributes": {"hvac_action": "idle"}}]
        result = app.heating_summary(rows, flat_prices(value=2.0), 1.0, ts("2026-11-13T00:00"), ts("2026-11-13T12:00"))
        self.assertEqual({k: result[k] for k in ("hours", "kwh", "cost")}, {"hours": 1.5, "kwh": 1.5, "cost": 3.0})
        self.assertEqual(result["price_shift"]["difference"], 0)
        self.assertTrue(result["price_shift"]["complete"])

    def test_heating_summary_price_shift(self):
        # 1 kr before 06, 3 kr after: average 2 kr over 00-12. Heating 2 h at night saves 2 kr, 2 h by day costs 2 kr more.
        prices = [(ts("2026-11-13T00:00") + i * 3600, 1.0 if i < 6 else 3.0) for i in range(12)]
        night = [{"last_changed": "2026-11-13T02:00:00+01:00", "attributes": {"hvac_action": "heating"}},
                 {"last_changed": "2026-11-13T04:00:00+01:00", "attributes": {"hvac_action": "idle"}}]
        shift = app.heating_summary(night, prices, 1.0, ts("2026-11-13T00:00"), ts("2026-11-13T12:00"))["price_shift"]
        self.assertAlmostEqual(shift["average_price"], 2.0)
        self.assertAlmostEqual(shift["actual_price"], 1.0)
        self.assertAlmostEqual(shift["difference"], 2.0)
        day = [{"last_changed": "2026-11-13T08:00:00+01:00", "attributes": {"hvac_action": "heating"}},
               {"last_changed": "2026-11-13T10:00:00+01:00", "attributes": {"hvac_action": "idle"}}]
        self.assertAlmostEqual(app.heating_summary(day, prices, 1.0, ts("2026-11-13T00:00"), ts("2026-11-13T12:00"))["price_shift"]["difference"], -2.0)
        self.assertIsNone(app.heating_summary(night, [], 1.0, ts("2026-11-13T00:00"), ts("2026-11-13T12:00"))["price_shift"])

    def test_thermostat_without_auto_gets_fallback_temperature(self):
        self.ha.climate["attributes"]["hvac_modes"] = ["heat", "off"]
        self.controller.save_settings({"enabled": True, "fallback_temp": 19.0})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.controller.save_settings({"enabled": False})
        self.assertEqual(self.writes()[-1], ("climate", "set_temperature",
                                             {"entity_id": "climate.golvvarme", "temperature": 19.0, "hvac_mode": "heat"}))
        self.assertIn("fast 19,0", self.controller.fallback(app.thermostat_caps(self.ha.climate["attributes"])))

    def test_thermostat_without_heat_mode_gets_only_temperature(self):
        self.ha.climate = {"state": "auto", "attributes": {"hvac_modes": ["auto", "off"], "temperature": 17,
                                                            "current_temperature": 18}}
        self.controller.save_settings({"enabled": True})
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.writes(), [("climate", "set_temperature", {"entity_id": "climate.golvvarme", "temperature": 21.0})])
        self.controller.tick(ts("2026-11-13T14:10"))
        self.assertEqual(len(self.writes()), 1)

    def test_setpoint_respects_step_and_limits(self):
        caps = app.thermostat_caps({"target_temp_step": 1, "min_temp": 18, "max_temp": 20})
        self.assertEqual(app.setpoint(caps, 20.5), 20)
        self.assertEqual(app.setpoint(caps, 16.0), 18)
        caps = app.thermostat_caps({"target_temp_step": 1})
        self.assertEqual(app.setpoint(caps, 20.5), 21)
        self.assertEqual(app.setpoint(caps, 21.5), 22)
        self.assertEqual(app.setpoint(app.thermostat_caps({}), 20.3), 20.5)

    def test_thermostat_storing_other_step_does_not_loop(self):
        self.ha.store_step = 1  # advertises nothing but stores whole degrees
        self.controller.save_settings({"enabled": True, "comfort_reduction": 0, "comfort_temp": 20.5})
        self.controller.tick(ts("2026-11-13T17:00"))
        self.assertEqual(self.ha.climate["attributes"]["temperature"], 20)
        for minute in (6, 12, 18):
            self.controller.tick(ts(f"2026-11-13T17:{minute:02d}"))
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.controller.status["message"], "Termostaten följer planen")

    def test_official_nordpool_prices(self):
        self.ha.platform = "nordpool"
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertEqual(self.controller.status["price"], 1.0)
        self.assertEqual(self.controller.status["price_source"], "Nord Pool (spotpris)")
        calls = [c for c in self.ha.calls if c[0] == "nordpool"]
        self.assertEqual(calls[0][2]["areas"], ["SE3"])
        self.assertEqual(calls[0][2]["currency"], "SEK")

    def test_unknown_price_platform_is_reported(self):
        self.ha.platform = ""
        self.controller.tick(ts("2026-11-13T14:00"))
        self.assertIn("Tibber eller Nord Pool", self.controller.status["price_error"])


    def test_vacation_ends_by_itself(self):
        self.controller.save_settings({"vacation": {"enabled": True, "start": "2026-11-10T10:00", "end": "2026-11-13T12:00",
                                                    "temp": 12}})
        self.controller.tick(ts("2026-11-13T11:00"))
        self.assertTrue(self.controller.status["vacation"]["active"])
        self.assertEqual(self.controller.status["target"], 12.0)
        self.controller.tick(ts("2026-11-13T12:01"))
        self.assertFalse(self.controller.config["vacation"]["enabled"])
        self.assertFalse(self.controller.status["vacation"]["active"])
        self.assertIn("Semestern är slut", self.controller.events.rows[-1]["message"])

    def test_new_install_asks_for_entities(self):
        with tempfile.TemporaryDirectory() as folder:
            ha = FakeHA()
            controller = app.Controller(ha, folder)
            controller.tick(ts("2026-11-13T12:00"))
            self.assertTrue(controller.status["setup"])
            self.assertEqual([c for c in ha.calls if c[0] == "climate"], [])


class PricesTest(unittest.TestCase):
    def test_hacs_nordpool_attributes(self):
        tz = ZoneInfo("Europe/Stockholm")
        start = ts("2026-11-13T00:00")
        hour = lambda i, v: {"start": datetime.fromtimestamp(start + i * 3600, tz).isoformat(),
                             "end": datetime.fromtimestamp(start + (i + 1) * 3600, tz).isoformat(), "value": v}
        attrs = {"unit_of_measurement": "öre/kWh", "raw_today": [hour(i, 150) for i in range(24)],
                 "raw_tomorrow": [hour(24 + i, 90) for i in range(24)], "tomorrow_valid": False}
        result = prices.hacs_prices(attrs)
        self.assertEqual(len(result), 24)
        self.assertEqual(result[0], (start, 1.5))
        attrs["tomorrow_valid"] = True
        self.assertEqual(prices.hacs_prices(attrs)[-1], (start + 47 * 3600, 0.9))

    def test_hacs_nordpool_through_controller(self):
        tz = ZoneInfo("Europe/Stockholm")
        start = ts("2026-11-13T00:00")
        rows = [{"start": datetime.fromtimestamp(start + i * 900, tz).isoformat(),
                 "end": datetime.fromtimestamp(start + (i + 1) * 900, tz).isoformat(), "value": 0.8} for i in range(96)]
        with tempfile.TemporaryDirectory() as folder:
            ha = FakeHA(platform="nordpool", price_attrs={"unit_of_measurement": "SEK/kWh", "raw_today": rows})
            controller = app.Controller(ha, folder)
            controller.save_settings(ENTITIES)
            controller.tick(ts("2026-11-13T14:00"))
            self.assertEqual(controller.status["price"], 0.8)
            self.assertEqual(controller.status["price_source"], "Nord Pool (HACS)")

    def test_units_and_areas(self):
        self.assertEqual(prices.unit_factor("SEK/kWh"), 1)
        self.assertEqual(prices.unit_factor("EUR/MWh"), 0.001)
        self.assertEqual(prices.unit_factor("öre/kWh"), 0.01)
        with self.assertRaises(prices.PriceError):
            prices.unit_factor("kr")
        self.assertEqual(prices.nordpool_area("sensor.nord_pool_se4_current_price", None, {}), "SE4")
        self.assertEqual(prices.nordpool_area("sensor.current_price", "SE3", {}), "SE3")
        with self.assertRaises(prices.PriceError):
            prices.nordpool_area("sensor.current_price", "Nord Pool", {})

    def test_gaps_and_bad_rows_rejected(self):
        with self.assertRaises(prices.PriceError):
            prices.interval_prices([{"start": "2026-11-13T00:00:00", "end": "2026-11-13T01:00:00", "value": 1}], "value", 1, "X")
        with self.assertRaises(prices.PriceError):
            prices.tibber_prices({"service_response": {"prices": {"A": [], "B": []}}})


if __name__ == "__main__":
    unittest.main()


class ZoneSettingsTest(unittest.TestCase):
    OLD = {"enabled": True, "climate_entity": "climate.golvvarme", "price_entity": "sensor.elpris", "comfort_temp": 21.0,
           "economy_temp": 17.0, "setback_temp": 15.0, "comfort_reduction": 2.0, "max_preheat_hours": 2.0, "learn_rates": True,
           "expensive_mode": "absolute", "expensive_price": 2.5, "presence_entity": "binary_sensor.anyone_home",
           "presence_near_km": 25.0, "comfort_periods": [{"start": "06:00", "end": "07:30", "days": [0, 1, 2, 3, 4], "temp": 20.0}],
           "vacation": {"enabled": False, "start": "", "end": "", "temp": 14.0}}

    def shared(self):
        from planner import SHARED_KEYS
        return {k: v for k, v in self.OLD.items() if k in SHARED_KEYS}

    def test_flat_settings_migrate_to_main_zone(self):
        settings = validate_settings(self.OLD)
        self.assertEqual([z["id"] for z in settings["zones"]], ["main"])
        zone = settings["zones"][0]
        self.assertEqual((zone["name"], zone["enabled"], zone["climate_entity"], zone["comfort_reduction"]),
                         ("Golvvärme", True, "climate.golvvarme", 2.0))
        self.assertNotIn("price_entity", zone)
        self.assertEqual((settings["expensive_price"], settings["presence_near_km"], settings["vacation"]["temp"]), (2.5, 25.0, 14.0))
        self.assertNotIn("comfort_temp", settings)
        self.assertEqual(zone_config(settings, "main"), validate(self.OLD), "The main zone plans exactly as 0.6.2 did")

    def test_zone_config_merges_shared(self):
        settings = validate_settings({**self.shared(), "zones": [{"id": "main", "name": "Toa nere", "climate_entity": "climate.a"},
                                                            {"id": "toa_uppe", "name": "Toa uppe", "climate_entity": "climate.b",
                                                             "comfort_temp": 24.0}]})
        upstairs = zone_config(settings, "toa_uppe")
        self.assertEqual((upstairs["climate_entity"], upstairs["comfort_temp"], upstairs["price_entity"], upstairs["enabled"]),
                         ("climate.b", 24.0, "sensor.elpris", False))
        with self.assertRaises(KeyError):
            zone_config(settings, "nope")

    def test_duplicate_climate_rejected(self):
        with self.assertRaises(PlanError):
            validate_settings({"zones": [{"id": "a", "name": "A", "climate_entity": "climate.x"},
                                         {"id": "b", "name": "B", "climate_entity": "climate.x"}]})
        with self.assertRaises(PlanError):
            validate_settings({"zones": [{"id": "a", "name": "A"}, {"id": "a", "name": "B"}]})
        with self.assertRaisesRegex(PlanError, "Toa uppe"):
            validate_settings({"zones": [{"id": "a", "name": "Toa uppe", "comfort_temp": 99}]})
        with self.assertRaises(PlanError):
            validate_settings({"zones": [{"id": "a", "name": ""}]})
        with self.assertRaises(PlanError):
            validate_settings({"zones": [{"id": "a", "name": "A", "price_entity": "sensor.x"}]})

    def test_max_four_zones(self):
        zones = [{"id": f"z{i}", "name": f"Z{i}"} for i in range(5)]
        with self.assertRaises(PlanError):
            validate_settings({"zones": zones})
        with self.assertRaises(PlanError):
            validate_settings({"zones": []})
        self.assertEqual(len(validate_settings({"zones": zones[:4]})["zones"]), 4)

    def test_new_zone_id(self):
        self.assertEqual(new_zone_id("Toa uppe", {"main"}), "toa_uppe")
        self.assertEqual(new_zone_id("Toa uppe", {"main", "toa_uppe"}), "toa_uppe_2")
        self.assertEqual(new_zone_id("Övervåning", set()), "overvaning")
        self.assertEqual(new_zone_id("!!", set()), "zon")

    def test_flat_post_targets_zone(self):
        settings = validate_settings({**self.shared(), "zones": [{"id": "main", "name": "Toa nere"},
                                                            {"id": "toa_uppe", "name": "Toa uppe"}]})
        changed = apply_settings(settings, {"comfort_temp": 23.0, "zone": "toa_uppe", "name": "Övervåning"})
        self.assertEqual(changed["zones"][1]["name"], "Övervåning")
        self.assertEqual(changed["zones"][1]["id"], "toa_uppe", "Renaming keeps the id")
        self.assertEqual(zone_config(changed, "toa_uppe")["comfort_temp"], 23.0)
        self.assertEqual(zone_config(changed, "main")["comfort_temp"], 21.0)
        first = apply_settings(settings, {"comfort_temp": 19.0, "expensive_price": 3.0})
        self.assertEqual((zone_config(first, "main")["comfort_temp"], first["expensive_price"]), (19.0, 3.0))
        added = apply_settings(settings, {"zones": [*settings["zones"], {"name": "Toa uppe"}]})
        self.assertEqual([z["id"] for z in added["zones"]], ["main", "toa_uppe", "toa_uppe_2"])
        with self.assertRaises(PlanError):
            apply_settings(settings, {"comfort_temp": 20.0, "zone": "nope"})
        with self.assertRaises(PlanError):
            apply_settings(settings, {"zones": ["fel"]})
        with self.assertRaises(PlanError):
            apply_settings(settings, {"zones": "fel"})


class TwoThermostatHA(FakeHA):
    """FakeHA with a second thermostat climate.uppe (no auto mode, like a Matter thermostat)."""

    def __init__(self):
        super().__init__()
        self.climates = {"climate.golvvarme": self.climate,
                         "climate.uppe": {"entity_id": "climate.uppe", "state": "heat", "attributes": {
                             "current_temperature": 20.0, "temperature": 20, "hvac_action": "idle", "hvac_modes": ["off", "heat"],
                             "min_temp": 5, "max_temp": 35}}}
        self.broken = set()

    def state(self, entity_id):
        if entity_id in self.broken:
            raise app.HaError("Termostaten svarar inte")
        if entity_id == "climate.golvvarme":
            return self.climate
        return self.climates.get(entity_id) or super().state(entity_id)

    def service(self, domain, name, data, response=False):
        entity = data.get("entity_id") if isinstance(data, dict) else None
        if domain == "climate" and entity == "climate.uppe":
            self.calls.append((domain, name, data))
            c = self.climates["climate.uppe"]
            self.climates["climate.uppe"] = {**c, "state": data.get("hvac_mode", c["state"]),
                                             "attributes": {**c["attributes"], "temperature": data.get("temperature")}}
            return []
        return super().service(domain, name, data, response)


class MultiZoneTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ha = TwoThermostatHA()
        self.controller = app.Controller(self.ha, self.dir.name)
        self.controller.save_settings({"price_entity": "sensor.elpris", "zones": [
            {"id": "main", "name": "Toa nere", "enabled": True, "climate_entity": "climate.golvvarme",
             "comfort_periods": [{"start": "12:00", "end": "14:00"}]},
            {"id": "toa_uppe", "name": "Toa uppe", "enabled": True, "climate_entity": "climate.uppe",
             "comfort_periods": [{"start": "06:00", "end": "07:00"}]}]})

    def tearDown(self):
        self.dir.cleanup()

    def writes(self, entity):
        return [c[2]["temperature"] for c in self.ha.calls if c[0] == "climate" and c[1] == "set_temperature"
                and c[2]["entity_id"] == entity]

    def test_each_zone_writes_own_plan(self):
        self.controller.tick(ts("2026-11-13T12:30"))
        self.assertEqual(self.writes("climate.golvvarme"), [21.0], "Downstairs is in its comfort period")
        self.assertEqual(self.writes("climate.uppe"), [17.0], "Upstairs is on economy")
        self.assertEqual(self.controller.snapshot("toa_uppe")["target"], 17.0)
        self.assertEqual([z["id"] for z in self.controller.snapshot()["zones"]], ["main", "toa_uppe"])

    def test_failing_zone_does_not_stop_other(self):
        self.ha.broken.add("climate.golvvarme")
        self.controller.tick(ts("2026-11-13T12:30"))
        self.assertEqual(self.writes("climate.uppe"), [17.0])
        self.assertIn("Termostaten kunde inte läsas", self.controller.snapshot("main")["error"])
        original = self.controller.tick_zone
        self.controller.tick_zone = lambda z, n, s: (_ for _ in ()).throw(RuntimeError("boom")) if z == "main" else original(z, n, s)
        with self.assertLogs("golvvarme_comfort", level="ERROR"):
            self.controller.tick(ts("2026-11-13T12:40"))
        self.assertEqual(self.controller.snapshot("main")["message"], "Pausad")

    def test_write_spacing_per_zone(self):
        up = self.ha.climates["climate.uppe"]
        self.ha.climates["climate.uppe"] = {**up, "attributes": {**up["attributes"], "temperature": 17.0}}
        self.controller.tick(ts("2026-11-13T12:30"))
        self.assertEqual((self.writes("climate.golvvarme"), self.writes("climate.uppe")), ([21.0], []))
        # Two minutes later someone turns both thermostats up by hand.
        self.ha.climate = {**self.ha.climate, "attributes": {**self.ha.climate["attributes"], "temperature": 25}}
        up = self.ha.climates["climate.uppe"]
        self.ha.climates["climate.uppe"] = {**up, "attributes": {**up["attributes"], "temperature": 25}}
        self.controller.tick(ts("2026-11-13T12:32"))
        self.assertEqual(self.writes("climate.golvvarme"), [21.0], "Downstairs wrote 2 min ago: waits")
        self.assertIn("Väntar", self.controller.snapshot("main")["message"])
        self.assertEqual(self.writes("climate.uppe"), [17.0], "Upstairs has not written yet: corrects at once")

    def test_removed_zone_handed_back(self):
        self.controller.tick(ts("2026-11-13T12:30"))
        self.ha.calls.clear()
        self.controller.save_settings({"zones": [self.controller.settings["zones"][0]]})
        self.assertEqual(self.writes("climate.uppe"), [20.0], "No auto mode: back to the fallback temperature")
        self.assertEqual(self.writes("climate.golvvarme"), [])
        self.assertEqual(self.controller.zone_ids(), ["main"])
        self.assertNotIn("toa_uppe", self.controller.runtimes)

    def test_sensor_names(self):
        self.controller.tick(ts("2026-11-13T12:30"))
        published = {c[1] for c in self.ha.calls if c[0] == "request"}
        self.assertTrue({"/states/sensor.golvvarme_comfort_mal", "/states/sensor.golvvarme_comfort_status",
                         "/states/sensor.golvvarme_comfort_toa_uppe_mal", "/states/sensor.golvvarme_comfort_toa_uppe_status"} <= published)
        names = {c[1]: c[2]["attributes"]["friendly_name"] for c in self.ha.calls if c[0] == "request"}
        self.assertEqual(names["/states/sensor.golvvarme_comfort_toa_uppe_mal"], "Golvvärme Comfort Toa uppe mål")

    def test_events_per_zone(self):
        self.controller.events.rows.append({"t": 1, "kind": "change", "message": "gammal 0.6-händelse"})
        self.controller.events.add("info", "för hela huset")
        self.controller.tick(ts("2026-11-13T12:30"))
        upstairs = [e["message"] for e in self.controller.events.recent(zone="toa_uppe")]
        downstairs = [e["message"] for e in self.controller.events.recent(zone="main")]
        self.assertTrue(any(m.startswith("17,0 °C") for m in upstairs))
        self.assertFalse(any(m.startswith("21,0 °C") for m in upstairs))
        self.assertIn("för hela huset", upstairs)
        self.assertIn("gammal 0.6-händelse", downstairs)
        self.assertNotIn("gammal 0.6-händelse", upstairs)

    def test_old_settings_file_loads(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "settings.json").write_text(json.dumps({**ENTITIES, "enabled": True, "comfort_temp": 22.0}))
            controller = app.Controller(self.ha, folder)
            self.assertEqual(controller.zone_ids(), ["main"])
            self.assertEqual((controller.config["comfort_temp"], controller.config["enabled"]), (22.0, True))

    def test_unknown_zone(self):
        with self.assertRaises(KeyError):
            self.controller.snapshot("nope")

    def test_shutdown_hands_back_all(self):
        self.controller.tick(ts("2026-11-13T12:30"))
        self.ha.calls.clear()
        self.controller.hand_back_all("Tillägget stoppas")
        self.assertEqual(self.writes("climate.uppe"), [20.0])
        self.assertIn(("climate", "set_hvac_mode", {"entity_id": "climate.golvvarme", "hvac_mode": "auto"}), self.ha.calls)

    def test_api_zone_param(self):
        from http.server import ThreadingHTTPServer
        from urllib.request import urlopen, Request
        from urllib.error import HTTPError
        self.controller.tick(ts("2026-11-13T12:30"))
        self.controller.history = lambda zone=None: {"zone": self.controller.resolve(zone)}
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.handler_for(self.controller, open_access=True))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            get = lambda p: json.loads(urlopen(base + p, timeout=5).read())
            self.assertEqual(get("/api/status?zone=toa_uppe")["zone"], "toa_uppe")
            self.assertEqual(get("/api/status")["zone"], "main")
            self.assertEqual(get("/api/history?zone=toa_uppe")["zone"], "toa_uppe")
            self.assertEqual(len(get("/api/settings")["zones"]), 2)
            self.assertIn("comfort_temp", get("/api/defaults")["zone"])
            with self.assertRaises(HTTPError) as caught:
                urlopen(base + "/api/events?zone=nope", timeout=5)
            self.assertEqual(caught.exception.code, 404)
            body = json.dumps({"comfort_temp": 23.0, "zone": "toa_uppe"}).encode()
            saved = json.loads(urlopen(Request(base + "/api/settings", body, {"Content-Type": "application/json"}), timeout=5).read())
            self.assertEqual(saved["zones"][1]["comfort_temp"], 23.0)
        finally:
            server.shutdown()


def occupancy_rows(visits, start):
    """HA history rows: off at start, then on/off for each (on_iso, off_iso) pair (local time)."""
    iso = lambda t: datetime.fromtimestamp(t, ZoneInfo("UTC")).isoformat()
    rows = [{"state": "off", "last_changed": iso(start)}]
    for on, off in visits:
        rows.append({"state": "on", "last_changed": iso(ts(on))})
        if off:
            rows.append({"state": off[1] if isinstance(off, tuple) else "off", "last_changed": iso(ts(off[0] if isinstance(off, tuple) else off))})
    return rows


def every_day(first, count, times, days=range(7)):
    """[(on, off)] for each local day from first (YYYY-MM-DD) whose weekday is in days; times = [("HH:MM", "HH:MM")]."""
    start = datetime.fromisoformat(first)
    out = []
    for i in range(count):
        day = start + timedelta(days=i)
        if day.weekday() in days:
            out += [(f"{day:%Y-%m-%d}T{a}", f"{day:%Y-%m-%d}T{b}") for a, b in times]
    return out


class HabitTest(unittest.TestCase):
    # Window: 21 days back from Sun 2026-12-06 12:00 -> full days Mon 11-16 .. Sat 12-05 (20 days).

    def setUp(self):
        self.now = ts("2026-12-06T12:00")
        self.start = self.now - 21 * 86400

    def learn(self, visits):
        return learn_habits(occupancy_rows(visits, self.start), TZ, self.now)

    def test_visits_merge_short_gaps(self):
        h = self.learn([("2026-11-17T07:00", "2026-11-17T07:02"), ("2026-11-17T07:05", "2026-11-17T07:06"),
                        ("2026-11-17T08:00", "2026-11-17T08:01"), ("2026-12-06T11:00", None)])
        self.assertEqual(h["visits"], [[1, 420], [1, 480]])  # the ongoing visit today is not a full day
        self.assertEqual(h["days"], {"weekday": 15, "weekend": 5})
        self.assertAlmostEqual(h["visits_per_day"], 0.1)

    def test_unavailable_ends_visit(self):
        h = self.learn([("2026-11-17T07:00", ("2026-11-17T07:01", "unavailable")), ("2026-11-17T07:30", "2026-11-17T07:31")])
        self.assertEqual(h["visits"], [[1, 420], [1, 450]])

    def test_share_and_periods_weekday(self):
        h = self.learn(every_day("2026-11-16", 20, [("06:30", "06:33"), ("22:10", "22:12")], days=range(5)))
        self.assertEqual(h["weekday"]["share"][26], 1.0)
        self.assertEqual(h["weekday"]["share"][27], 0.0)
        self.assertEqual(h["weekday"]["periods"], [{"start": "06:15", "end": "06:45"}, {"start": "21:45", "end": "22:15"}])
        self.assertEqual(h["weekday"]["first_visit"], "06:30")
        self.assertEqual(h["weekend"]["periods"], [])
        self.assertIsNone(h["weekend"]["first_visit"])
        self.assertEqual(len(h["weekend"]["share"]), 96)

    def test_gap_under_hour_is_filled(self):
        h = self.learn(every_day("2026-11-16", 20, [("07:00", "07:01"), ("07:45", "07:46")], days=range(5)))
        self.assertEqual(h["weekday"]["periods"], [{"start": "06:45", "end": "08:00"}])
        h = self.learn(every_day("2026-11-16", 20, [("07:00", "07:01"), ("08:15", "08:16")], days=range(5)))
        self.assertEqual(len(h["weekday"]["periods"]), 2)

    def test_half_the_days_is_enough_but_less_is_not(self):
        h = self.learn(every_day("2026-11-16", 20, [("10:00", "10:05")], days=[5]))  # Saturdays only = 3 of 5 weekend days
        self.assertEqual(h["weekend"]["periods"], [{"start": "09:45", "end": "10:15"}])
        h = self.learn(every_day("2026-11-16", 20, [("10:00", "10:05")], days=[6]))  # Sundays = 2 of 5
        self.assertEqual(h["weekend"]["periods"], [])

    def test_period_through_midnight(self):
        h = self.learn(every_day("2026-11-16", 20, [("23:50", "23:59")], days=[4, 5]) +
                       every_day("2026-11-17", 20, [("00:05", "00:10")], days=[5, 6]))
        self.assertEqual(h["weekend"]["periods"], [{"start": "23:30", "end": "00:15"}])

    def test_too_few_days_gives_no_suggestion(self):
        self.now = ts("2026-11-18T12:00")
        rows = occupancy_rows(every_day("2026-11-16", 3, [("06:30", "06:35")]), ts("2026-11-15T23:00"))
        h = learn_habits(rows, TZ, self.now)
        self.assertEqual(h["days"]["weekday"], 2)  # the sensor is new: history starts Sun 23:00, so only Mon and Tue are full
        self.assertEqual(h["weekday"]["periods"], [])

    def test_coverage_handles_midnight(self):
        periods = [{"start": "22:00", "end": "00:30", "days": [4]}, {"start": "06:00", "end": "07:30", "days": [0]}]
        self.assertEqual(habit_coverage([[5, 10], [4, 1380], [0, 400], [0, 460], [1, 400]], periods), 0.6)
        self.assertIsNone(habit_coverage([], periods))

    def test_occupancy_entity_validated(self):
        self.assertEqual(validate({"occupancy_entity": "binary_sensor.toa"})["occupancy_entity"], "binary_sensor.toa")
        self.assertEqual(validate({})["occupancy_entity"], "")
        with self.assertRaises(PlanError):
            validate({"occupancy_entity": "sensor.toa"})


class HabitControllerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ha = FakeHA()
        self.now = ts("2026-12-06T12:00")
        self.rows = {"binary_sensor.toa": occupancy_rows(every_day("2026-11-16", 20, [("06:30", "06:35")], days=range(5)), self.now - 21 * 86400)}
        self.asked = []

        def history(entity_id, start, end):
            self.asked.append(entity_id)
            if entity_id == "binary_sensor.trasig":
                raise app.HaError("borta")
            return self.rows.get(entity_id, [])
        self.ha.history = history
        self.controller = app.Controller(self.ha, self.dir.name)
        self.controller.save_settings({**ENTITIES, "comfort_periods": [{"start": "06:00", "end": "07:30", "days": [0, 1, 2, 3, 4]}]})

    def tearDown(self):
        self.dir.cleanup()

    def test_no_sensor_no_habits(self):
        self.controller.tick(self.now)
        self.assertIsNone(self.controller.snapshot()["habits"])
        self.assertNotIn("binary_sensor.toa", self.asked)

    def test_habits_reach_snapshot(self):
        self.controller.save_settings({"occupancy_entity": "binary_sensor.toa"})
        self.controller.tick(self.now)
        habits = self.controller.snapshot()["habits"]
        self.assertEqual(habits["entity"], "binary_sensor.toa")
        self.assertEqual(len(habits["weekday"]["share"]), 96)
        self.assertEqual(habits["weekday"]["periods"], [{"start": "06:15", "end": "06:45"}])
        self.assertEqual(habits["coverage"], 1.0)
        self.assertNotIn("visits", habits)
        # Coverage follows the current comfort times without waiting for the next history read.
        self.controller.save_settings({"comfort_periods": [{"start": "19:00", "end": "21:00", "days": [0, 1, 2, 3, 4]}]})
        self.assertEqual(self.controller.snapshot()["habits"]["coverage"], 0.0)
        self.assertEqual(self.controller.plan is not None, True, "Habits never stop the plan")

    def test_habits_refresh_every_six_hours(self):
        self.controller.save_settings({"occupancy_entity": "binary_sensor.toa"})
        self.controller.tick(self.now)
        self.controller.tick(self.now + 3600)
        self.assertEqual(self.asked.count("binary_sensor.toa"), 1)
        self.controller.tick(self.now + 6 * 3600)
        self.assertEqual(self.asked.count("binary_sensor.toa"), 2)

    def test_habits_follow_entity_change(self):
        self.controller.save_settings({"occupancy_entity": "binary_sensor.toa"})
        self.controller.tick(self.now)
        self.controller.save_settings({"occupancy_entity": "binary_sensor.annan"})
        self.assertIsNone(self.controller.snapshot()["habits"], "Old sensor's habits are not shown for the new one")
        self.controller.tick(self.now + 60)
        self.assertEqual(self.controller.snapshot()["habits"]["entity"], "binary_sensor.annan")

    def test_habit_errors_retry_later(self):
        self.controller.save_settings({"occupancy_entity": "binary_sensor.trasig"})
        self.controller.tick(self.now)
        self.assertIsNone(self.controller.snapshot()["habits"])
        self.controller.tick(self.now + 600)
        self.assertEqual(self.asked.count("binary_sensor.trasig"), 1)
        self.controller.tick(self.now + 1800)
        self.assertEqual(self.asked.count("binary_sensor.trasig"), 2)

    def test_occupancy_sensors_are_listed(self):
        self.ha.states = lambda: [
            {"entity_id": "binary_sensor.toa", "state": "off", "attributes": {"device_class": "occupancy", "friendly_name": "Toa"}},
            {"entity_id": "binary_sensor.rorelse", "state": "off", "attributes": {"device_class": "motion", "friendly_name": "Rörelse"}},
            {"entity_id": "binary_sensor.dorr", "state": "off", "attributes": {"device_class": "door", "friendly_name": "Dörr"}}]
        self.assertEqual([e["id"] for e in self.controller.entities()["occupancy"]], ["binary_sensor.rorelse", "binary_sensor.toa"])
