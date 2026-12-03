"""Tests for the powerwatch plugin: newest file by mtime, 4 KiB bounds, value types, short lines, staleness."""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

from userspace.boardctl.plugins.powerwatch import (
    CHUNK, LOG_DIR, PATTERN, PLUGIN, STALE_S, TIME_FMT, PowerwatchPlugin, _epoch, _last_line, _newest,
)

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.|from\s+\S*policy\b|from\s+\S*client\b)", re.M)
NOW = 1798761600.0  # fixed epoch for the injected clock
HEADER = (
    "time,bw_w,bw_limit,bw_util,bw_c,ada_w,ada_limit,ada_util,ada_c,cpu_w,b70_w,inbox_w,cpu_c,b70_c,"
    "b70_vram_c,nvme0_c,nvme1_c,dimm_max_c,nic_c,acpi_c,board_c,fan1_rpm,fan2_rpm,fan3_rpm,ec13_c"
)
COLUMNS = HEADER.split(",")


def stamp(age):
    return datetime.fromtimestamp(NOW - age).strftime(TIME_FMT)


def row(age, bw_w="12.5", bw_limit="20", **over):
    vals = {c: "1" for c in COLUMNS}
    vals.update(time=stamp(age), bw_w=bw_w, bw_limit=bw_limit)
    vals.update(over)
    return ",".join(vals[c] for c in COLUMNS)


class PowerwatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.dir = os.path.join(self.root, "var", "log", "ultra-power")
        os.makedirs(self.dir)
        self.plugin = PowerwatchPlugin(root=self.root, clock=lambda: NOW)

    def put(self, name, text, mtime=None):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(text)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_defaults_name_disabled_and_constructor_path(self):
        self.assertEqual(PowerwatchPlugin.name, "powerwatch")
        self.assertFalse(PowerwatchPlugin.default_enabled)
        self.assertEqual(PowerwatchPlugin().dir, os.path.join("/", "var/log/ultra-power"))

    def test_custom_log_dir_is_read_under_root(self):
        alt = os.path.join(self.root, "alt", "logs")
        os.makedirs(alt)
        with open(os.path.join(alt, "power-1.csv"), "w") as f:
            f.write(HEADER + "\n" + row(5, bw_w="3") + "\n")
        plugin = PowerwatchPlugin(root=self.root, log_dir=os.path.join("alt", "logs"), clock=lambda: NOW)
        self.assertEqual(plugin.read()["powerwatch.bw_w"], 3)

    def test_missing_dir_returns_empty(self):
        os.rmdir(self.dir)
        self.assertEqual(self.plugin.read(), {})

    def test_no_power_file_returns_empty(self):
        self.put("other.csv", HEADER + "\n" + row(5) + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_empty_file_returns_empty(self):
        self.put("power-1.csv", "")
        self.assertEqual(self.plugin.read(), {})

    def test_header_only_returns_empty(self):
        self.put("power-1.csv", HEADER + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_header_without_newline_in_4kib_returns_empty(self):
        self.put("power-1.csv", "x" * 5000 + "\n" + row(5) + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_short_last_line_returns_empty(self):
        self.put("power-1.csv", HEADER + "\n" + stamp(5) + ",12.5,20\n")
        self.assertEqual(self.plugin.read(), {})

    def test_incomplete_final_fragment_is_ignored(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="7") + "\n" + row(2, bw_w="99"))
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 7)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_row_values_int_float_and_non_numeric(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="12.5", bw_limit="20", bw_util="n/a") + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertIsInstance(out["powerwatch.bw_w"], float)
        self.assertEqual(out["powerwatch.bw_limit"], 20)
        self.assertIsInstance(out["powerwatch.bw_limit"], int)
        self.assertIsNone(out["powerwatch.bw_util"])

    def test_non_finite_text_reads_as_none(self):
        for bad in ("nan", "NaN", "inf", "-inf", "Infinity", "1e999", "-1e999"):
            with self.subTest(bad=bad):
                self.put("power-1.csv", HEADER + "\n" + row(5, bw_w=bad, bw_limit="20") + "\n")
                out = self.plugin.read()
                self.assertIsNone(out["powerwatch.bw_w"])
                self.assertEqual(out["powerwatch.bw_limit"], 20)

    def test_non_finite_readings_serialize_as_strict_json(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="nan", bw_limit="-inf", bw_util="inf", ada_w="1e999") + "\n")
        out = self.plugin.read()
        for key in ("powerwatch.bw_w", "powerwatch.bw_limit", "powerwatch.bw_util", "powerwatch.ada_w"):
            self.assertIsNone(out[key], key)
        json.dumps(out, allow_nan=False)

    def test_every_column_but_time_is_a_key(self):
        self.put("power-1.csv", HEADER + "\n" + row(5) + "\n")
        out = self.plugin.read()
        self.assertEqual({k for k in out if k != "powerwatch.age_s"}, {f"powerwatch.{c}" for c in COLUMNS if c != "time"})
        self.assertNotIn("powerwatch.time", out)
        self.assertEqual(len(COLUMNS), 25)

    def test_newest_file_chosen_by_mtime_not_name(self):
        self.put("power-9.csv", HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 2)

    def test_one_mib_file_reads_last_row_fast(self):
        body = (HEADER + "\n") + "".join(row(0, bw_w=str(i)) + "\n" for i in range(15000))
        body = body + row(5, bw_w="314") + "\n"
        self.assertGreater(len(body), 1024 * 1024)
        self.put("power-1.csv", body)
        start = time.monotonic()
        out = self.plugin.read()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(out["powerwatch.bw_w"], 314)
        self.assertEqual(out["powerwatch.age_s"], 5)
        self.assertEqual(out["powerwatch.fan1_rpm"], 1)

    def test_age_is_whole_seconds_since_row_time(self):
        self.put("power-1.csv", HEADER + "\n" + row(7) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.age_s"], 7)

    def test_unparseable_time_gives_none_age_and_keeps_values(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, time="yesterday") + "\n")
        out = self.plugin.read()
        self.assertIsNone(out["powerwatch.age_s"])
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_row_older_than_30s_blanks_all_but_age(self):
        self.put("power-1.csv", HEADER + "\n" + row(STALE_S + 1) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.age_s"], STALE_S + 1)
        self.assertTrue(all(v is None for k, v in out.items() if k != "powerwatch.age_s"))
        self.assertEqual(len(out), 25)

    def test_row_exactly_30s_old_is_not_stale(self):
        self.put("power-1.csv", HEADER + "\n" + row(STALE_S) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)

    def test_window_starting_on_a_line_start_keeps_that_row(self):
        base = row(5)
        full = row(5, bw_c="1" * (1 + 4095 - len(base)))
        self.assertEqual(len(full), 4095)
        self.put("power-1.csv", HEADER + "\n" + full + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_line_longer_than_window_is_not_read(self):
        self.put("power-1.csv", "bw_w\n" + "1" * 5000 + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_non_utf8_bytes_read_as_none(self):
        text = HEADER + "\n" + row(5, bw_util="ÿ") + "\n"
        with open(os.path.join(self.dir, "power-1.csv"), "wb") as f:
            f.write(text.encode("latin-1"))
        out = self.plugin.read()
        self.assertIsNone(out["powerwatch.bw_util"])
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_no_time_column_gives_none_age(self):
        self.put("power-1.csv", "bw_w,bw_limit\n12.5,20\n")
        self.assertEqual(self.plugin.read(), {"powerwatch.bw_w": 12.5, "powerwatch.bw_limit": 20, "powerwatch.age_s": None})

    def test_age_truncates_to_whole_seconds(self):
        plugin = PowerwatchPlugin(root=self.root, clock=lambda: NOW + 0.5)
        self.put("power-1.csv", HEADER + "\n" + row(7) + "\n")
        self.assertEqual(plugin.read()["powerwatch.age_s"], 7)

    def test_unreadable_candidate_returns_empty(self):
        os.makedirs(os.path.join(self.dir, "power-1.csv"))
        self.assertEqual(self.plugin.read(), {})

    def test_timestamp_conversion_failure_gives_none_age(self):
        self.put("power-1.csv", HEADER + "\n" + row(5) + "\n")
        for exc in (OverflowError, OSError):
            with self.subTest(exc=exc.__name__), mock.patch("userspace.boardctl.plugins.powerwatch.datetime") as dt:
                dt.strptime.return_value.timestamp.side_effect = exc("out of range")
                out = self.plugin.read()
                self.assertIsNone(out["powerwatch.age_s"])
                self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_flip_plugin_imports_nothing_from_other_plugins_or_clients(self):
        with open(PLUGIN_SRC) as f:
            self.assertIsNone(FORBIDDEN_IMPORT.search(f.read()))

    def test_shipped_constants_hold_their_values(self):
        self.assertEqual(LOG_DIR, "var/log/ultra-power")
        self.assertEqual(PATTERN, "power-*.csv")
        self.assertEqual(CHUNK, 4096)
        self.assertEqual(STALE_S, 30)
        self.assertEqual(TIME_FMT, "%Y-%m-%d %H:%M:%S")

    def test_shipped_stale_window_at_literal_ages(self):
        self.put("power-1.csv", HEADER + "\n" + row(30) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)
        self.put("power-1.csv", HEADER + "\n" + row(31) + "\n")
        out = self.plugin.read()
        self.assertIsNone(out["powerwatch.bw_w"])
        self.assertEqual(out["powerwatch.age_s"], 31)

    def test_pattern_matches_only_power_dash_csv(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.put("powerX.csv", HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 1)

    def test_newest_by_mtime_not_creation_order(self):
        self.put("power-1.csv", HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.put("power-9.csv", HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 2)

    def test_newest_direct_none_for_empty_dir_and_newest_path(self):
        self.assertIsNone(_newest(self.dir))
        self.put("power-1.csv", "x", mtime=NOW - 100)
        self.put("power-2.csv", "x", mtime=NOW - 10)
        self.assertEqual(_newest(self.dir), os.path.join(self.dir, "power-2.csv"))

    def test_epoch_parses_shipped_format_and_needs_time_column(self):
        self.assertEqual(_epoch(["time", "x"], ["2026-12-03 08:00:00", "1"]),
                         datetime(2026, 12, 3, 8, 0, 0).timestamp())
        self.assertIsNone(_epoch(["x"], ["2026-12-03 08:00:00"]))

    def test_header_newline_at_last_byte_of_first_chunk_is_found(self):
        head = "time,bw_w," + "x" * (CHUNK - 1 - len("time,bw_w,"))
        self.assertEqual(len(head), CHUNK - 1)
        self.put("power-1.csv", head + "\n" + stamp(5) + ",12.5,1\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_non_utf8_header_does_not_raise(self):
        with open(os.path.join(self.dir, "power-1.csv"), "wb") as f:
            f.write(b"time,bw_w,b\xffx\n" + row(5).encode() + b"\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)

    def test_line_one_byte_over_window_is_not_read(self):
        full = row(5, bw_c="1" * (1 + CHUNK - len(row(5))))
        self.assertEqual(len(full), CHUNK)
        self.put("power-1.csv", HEADER + "\n" + full + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_last_line_direct_file_exactly_window_size(self):
        path = self.put("power-1.csv", "a" * 4095 + "\n")
        self.assertEqual(os.path.getsize(path), CHUNK)
        self.assertEqual(_last_line(path), "a" * 4095)

    def test_time_column_need_not_be_first(self):
        self.put("power-1.csv", "bw_w,time\n12.5," + stamp(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.age_s"], 5)
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_padded_header_and_row_are_stripped(self):
        self.put("power-1.csv", "bw_w, time\n12.5, " + stamp(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_plugin_singleton_is_the_powerwatch_plugin(self):
        self.assertIsInstance(PLUGIN, PowerwatchPlugin)
        self.assertEqual(PLUGIN.name, "powerwatch")


if __name__ == "__main__":
    unittest.main()
