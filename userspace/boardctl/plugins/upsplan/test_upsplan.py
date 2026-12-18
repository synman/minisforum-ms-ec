"""Tests for the upsplan plugin: one test per row of the state model in its docstring, plus the poll and settings."""
import json
import os
import tempfile
import unittest

from userspace.boardctl.plugins import upsplan as mod
from userspace.boardctl.plugins.upsplan import UpsPlanPlugin, matches, settings_from

H = 3600
D = 86400
T0 = 1_800_000_000.0
POINT = "40.7128,-74.0060"


def reply(*events):
    return json.dumps({"type": "FeatureCollection",
                       "features": [{"properties": {"event": e}} for e in events]})


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class UpsPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.wall = Clock(T0)
        self.mono = Clock(100.0)
        self.hour = 2
        self.body = reply()
        self.urls = []

        def getter(url):
            self.urls.append(url)
            if isinstance(self.body, Exception):
                raise self.body
            return self.body

        self.getter = getter
        self.plugin = self.make()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        return UpsPlanPlugin(root=self.root, wall=self.wall, clock=self.mono, getter=self.getter,
                             local_hour=lambda t: self.hour, threaded=False)

    def configure(self, **entry):
        self.plugin.enabled({"plugins": {"upsplan": {"enabled": True, **entry}}})

    def saved(self):
        with open(os.path.join(self.root, mod.SAVED)) as handle:
            return json.load(handle)

    # ----- storm ---------------------------------------------------------

    def test_no_point_reads_storm_zero_and_never_polls(self):
        self.configure(point=None)
        self.body = reply("Tornado Warning")
        self.plugin.poll_once()
        reading = self.plugin.read()
        self.assertEqual((reading["storm"], reading["feed_age_s"]), (0, None))
        self.assertEqual(self.urls, [])

    def test_a_matching_alert_sets_storm_and_saves_last_seen(self):
        self.configure(point=POINT)
        self.body = reply("Winter Storm Warning")
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 1)
        self.assertEqual(self.plugin.read()["want_full"], 1)
        self.assertEqual(self.saved()["last_seen"], T0)
        self.assertEqual(self.urls, [mod.URL.format(point="40.7128,-74.0060")])

    def test_event_match_ignores_case_and_other_events(self):
        self.configure(point=POINT, events=["high wind warning"])
        self.body = reply("Frost Advisory")
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 0)
        self.body = reply("Frost Advisory", "High Wind Warning")
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 1)

    def test_storm_holds_for_exit_hold_after_the_alert_clears_then_ends(self):
        self.configure(point=POINT, exit_hold_h=12)
        self.body = reply("Tornado Watch")
        self.plugin.poll_once()
        self.body = reply()
        self.wall.t = T0 + 12 * H - 1
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 1)
        self.wall.t = T0 + 12 * H
        self.assertEqual(self.plugin.read()["storm"], 0)

    def test_a_failed_poll_never_starts_or_extends_a_storm(self):
        self.configure(point=POINT, exit_hold_h=1)
        self.body = OSError("feed down")
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 0)
        self.assertIsNone(self.plugin.read()["feed_age_s"])
        self.body = reply("Tornado Warning")
        self.plugin.poll_once()
        self.body = OSError("feed down")
        self.wall.t = T0 + H
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["storm"], 0)

    def test_a_malformed_reply_is_a_failed_poll_not_an_all_clear(self):
        self.configure(point=POINT)
        self.body = reply("Tornado Warning")
        self.plugin.poll_once()
        self.mono.t = 160.0
        self.body = "{\"features\": 3}"
        self.plugin.poll_once()
        self.assertEqual(self.plugin.read()["feed_age_s"], 60.0)  # the last good poll's age, not refreshed
        with self.assertRaises(ValueError):
            matches("[]", {"x"})

    def test_removing_the_point_ends_a_held_storm(self):
        self.configure(point=POINT)
        self.body = reply("Tornado Warning")
        self.plugin.poll_once()
        self.configure(point=None)
        self.assertEqual(self.plugin.read()["storm"], 0)

    def test_storm_hold_survives_a_restart(self):
        self.configure(point=POINT)
        self.body = reply("Tornado Warning")
        self.plugin.poll_once()
        self.plugin = self.make()
        self.configure(point=POINT)
        self.wall.t = T0 + H
        self.assertEqual(self.plugin.read()["storm"], 1)

    # ----- calibration ---------------------------------------------------

    def test_first_read_starts_the_clock_and_charges_nothing(self):
        self.configure()
        reading = self.plugin.read()
        self.assertEqual((reading["calibrating"], reading["want_full"]), (0, 0))
        self.assertEqual(self.saved()["last_start"], T0 - 6 * H)
        self.assertEqual(reading["next_calibration_h"], 30 * 24 - 6)

    def test_reads_after_install_charge_nothing(self):
        self.configure()
        self.plugin.read()
        for later in (1, 60, H, 6 * H, 29 * D):
            self.wall.t = T0 + later
            self.assertEqual(self.plugin.read()["want_full"], 0, later)

    def test_due_calibration_waits_for_its_start_hour(self):
        self.configure(calibrate_every_days=30, calibrate_start_hour=2)
        self.plugin.read()
        self.wall.t = T0 + 30 * D
        self.hour = 1
        self.assertEqual(self.plugin.read()["calibrating"], 0)
        self.hour = 2
        self.assertEqual(self.plugin.read()["calibrating"], 1)
        self.assertEqual(self.saved()["last_start"], T0 + 30 * D)

    def test_no_start_hour_starts_as_soon_as_due(self):
        self.configure(calibrate_every_days=30, calibrate_start_hour=None)
        self.plugin.read()
        self.hour = 17
        self.wall.t = T0 + 30 * D
        self.assertEqual(self.plugin.read()["want_full"], 1)

    def test_a_calibration_window_ends_after_calibrate_hours(self):
        self.configure(calibrate_every_days=30, calibrate_hours=6, calibrate_start_hour=None)
        self.plugin.read()
        self.wall.t = T0 + 30 * D
        self.plugin.read()
        self.wall.t = T0 + 30 * D + 6 * H - 1
        self.assertEqual(self.plugin.read()["calibrating"], 1)
        self.wall.t = T0 + 30 * D + 6 * H
        self.assertEqual(self.plugin.read()["calibrating"], 0)

    def test_calibration_off_never_starts(self):
        self.configure(calibrate_every_days=0)
        self.plugin.read()
        self.wall.t = T0 + 400 * D
        reading = self.plugin.read()
        self.assertEqual((reading["calibrating"], reading["next_calibration_h"]), (0, None))

    def test_calibration_clock_survives_a_restart(self):
        self.configure(calibrate_start_hour=None)
        self.plugin.read()
        self.wall.t = T0 + 30 * D
        self.plugin.read()
        self.plugin = self.make()
        self.configure(calibrate_start_hour=None)
        self.wall.t = T0 + 30 * D + H
        self.assertEqual(self.plugin.read()["calibrating"], 1)

    def test_a_bad_saved_file_starts_clocks_unknown(self):
        path = os.path.join(self.root, mod.SAVED)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as handle:
            handle.write("not json")
        self.configure(calibrate_start_hour=None)
        self.assertEqual(self.plugin.read()["want_full"], 0)

    # ----- settings ------------------------------------------------------

    def test_settings_take_defaults_for_bad_fields(self):
        s = settings_from({"point": "home", "events": "x", "exit_hold_h": -1, "poll_s": True,
                           "calibrate_every_days": 999, "calibrate_hours": 0, "calibrate_start_hour": 2.5})
        self.assertEqual(s["point"], None)
        self.assertIn("tornado warning", s["events"])
        self.assertEqual((s["exit_hold_h"], s["poll_s"], s["calibrate_every_days"], s["calibrate_hours"],
                          s["calibrate_start_hour"]), (12, 300, 30, 6, 2))

    def test_point_out_of_range_is_no_point(self):
        self.assertIsNone(settings_from({"point": "95,10"})["point"])
        self.assertEqual(settings_from({"point": " 40.7, -74 "})["point"], "40.7000,-74.0000")

    def test_off_by_default(self):
        self.assertFalse(UpsPlanPlugin().enabled({}))
        self.assertEqual(UpsPlanPlugin().actuators(), [])


if __name__ == "__main__":
    unittest.main()
