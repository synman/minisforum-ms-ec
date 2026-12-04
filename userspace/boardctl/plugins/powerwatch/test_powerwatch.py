"""Tests for the powerwatch plugin: newest file by mtime, 4 KiB bounds, value types, short lines, staleness,
file-name dates, midnight rollover and fail-closed ages."""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone

from userspace.boardctl.plugins.powerwatch import (
    CHUNK, LOG_DIR, PATTERN, PLUGIN, STALE_S, TIME_FMT, PowerwatchPlugin, _epoch, _file_start, _last_line, _newest,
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
DAY = datetime.fromtimestamp(NOW).strftime("%Y%m%d")
NAME = "power-%s-0000.csv" % DAY  # real shape: the file's start date and -HHMM
DAY_FILE = "power-%s.csv" % DAY  # real shape: the day-only name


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
        with open(os.path.join(alt, NAME), "w") as f:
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
        self.put(NAME, "")
        self.assertEqual(self.plugin.read(), {})

    def test_header_only_returns_empty(self):
        self.put(NAME, HEADER + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_header_without_newline_in_4kib_returns_empty(self):
        self.put(NAME, "x" * 5000 + "\n" + row(5) + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_short_last_line_returns_empty(self):
        self.put(NAME, HEADER + "\n" + stamp(5) + ",12.5,20\n")
        self.assertEqual(self.plugin.read(), {})

    def test_incomplete_final_fragment_is_ignored(self):
        self.put(NAME, HEADER + "\n" + row(5, bw_w="7") + "\n" + row(2, bw_w="99"))
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 7)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_row_values_int_float_and_non_numeric(self):
        self.put(NAME, HEADER + "\n" + row(5, bw_w="12.5", bw_limit="20", bw_util="n/a") + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertIsInstance(out["powerwatch.bw_w"], float)
        self.assertEqual(out["powerwatch.bw_limit"], 20)
        self.assertIsInstance(out["powerwatch.bw_limit"], int)
        self.assertIsNone(out["powerwatch.bw_util"])

    def test_non_finite_text_reads_as_none(self):
        for bad in ("nan", "NaN", "inf", "-inf", "Infinity", "1e999", "-1e999"):
            with self.subTest(bad=bad):
                self.put(NAME, HEADER + "\n" + row(5, bw_w=bad, bw_limit="20") + "\n")
                out = self.plugin.read()
                self.assertIsNone(out["powerwatch.bw_w"])
                self.assertEqual(out["powerwatch.bw_limit"], 20)

    def test_non_finite_readings_serialize_as_strict_json(self):
        self.put(NAME, HEADER + "\n" + row(5, bw_w="nan", bw_limit="-inf", bw_util="inf", ada_w="1e999") + "\n")
        out = self.plugin.read()
        for key in ("powerwatch.bw_w", "powerwatch.bw_limit", "powerwatch.bw_util", "powerwatch.ada_w"):
            self.assertIsNone(out[key], key)
        json.dumps(out, allow_nan=False)

    def test_every_column_but_time_is_a_key(self):
        self.put(NAME, HEADER + "\n" + row(5) + "\n")
        out = self.plugin.read()
        self.assertEqual({k for k in out if k != "powerwatch.age_s"}, {f"powerwatch.{c}" for c in COLUMNS if c != "time"})
        self.assertNotIn("powerwatch.time", out)
        self.assertEqual(len(COLUMNS), 25)

    def test_newest_file_chosen_by_mtime_not_name(self):
        self.put(DAY_FILE, HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.put(NAME, HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 2)

    def test_one_mib_file_reads_last_row_fast(self):
        body = (HEADER + "\n") + "".join(row(0, bw_w=str(i)) + "\n" for i in range(20000))
        body = body + row(5, bw_w="314") + "\n"
        self.assertGreater(len(body), 1024 * 1024)
        self.put(NAME, body)
        start = time.monotonic()
        out = self.plugin.read()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(out["powerwatch.bw_w"], 314)
        self.assertEqual(out["powerwatch.age_s"], 5)
        self.assertEqual(out["powerwatch.fan1_rpm"], 1)

    def test_age_is_whole_seconds_since_row_time(self):
        self.put(NAME, HEADER + "\n" + row(7) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.age_s"], 7)

    def test_unparseable_time_reads_all_none(self):
        self.put(NAME, HEADER + "\n" + row(5, time="yesterday") + "\n")
        out = self.plugin.read()
        self.assertTrue(all(v is None for v in out.values()))
        self.assertEqual(len(out), 25)

    def test_row_older_than_30s_blanks_all_but_age(self):
        self.put(NAME, HEADER + "\n" + row(STALE_S + 1) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.age_s"], STALE_S + 1)
        self.assertTrue(all(v is None for k, v in out.items() if k != "powerwatch.age_s"))
        self.assertEqual(len(out), 25)

    def test_row_exactly_30s_old_is_not_stale(self):
        self.put(NAME, HEADER + "\n" + row(STALE_S) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)

    def test_row_30s_in_future_reads_values(self):
        self.put(NAME, HEADER + "\n" + row(-STALE_S) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], -STALE_S)

    def test_row_31s_in_future_blanks_all_but_age(self):
        self.put(NAME, HEADER + "\n" + row(-STALE_S - 1) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.age_s"], -STALE_S - 1)
        self.assertTrue(all(v is None for k, v in out.items() if k != "powerwatch.age_s"))
        self.assertEqual(len(out), 25)

    def test_row_at_exact_file_start_is_same_day(self):
        self.put("power-20261203-0800.csv", HEADER + "\n" + row(5, time="08:00:00") + "\n")
        plugin = PowerwatchPlugin(root=self.root, clock=lambda: datetime(2026, 12, 3, 8, 0, 5).timestamp())
        out = plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_window_starting_on_a_line_start_keeps_that_row(self):
        base = row(5)
        full = row(5, bw_c="1" * (1 + 4095 - len(base)))
        self.assertEqual(len(full), 4095)
        self.put(NAME, HEADER + "\n" + full + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_line_longer_than_window_is_not_read(self):
        self.put(NAME, "bw_w\n" + "1" * 5000 + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_non_utf8_bytes_read_as_none(self):
        text = HEADER + "\n" + row(5, bw_util="ÿ") + "\n"
        with open(os.path.join(self.dir, NAME), "wb") as f:
            f.write(text.encode("latin-1"))
        out = self.plugin.read()
        self.assertIsNone(out["powerwatch.bw_util"])
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_no_time_column_gives_none_age(self):
        self.put(NAME, "bw_w,bw_limit\n12.5,20\n")
        self.assertEqual(self.plugin.read(), {"powerwatch.bw_w": None, "powerwatch.bw_limit": None, "powerwatch.age_s": None})

    def test_age_truncates_to_whole_seconds(self):
        plugin = PowerwatchPlugin(root=self.root, clock=lambda: NOW + 0.5)
        self.put(NAME, HEADER + "\n" + row(7) + "\n")
        self.assertEqual(plugin.read()["powerwatch.age_s"], 7)

    def test_unreadable_candidate_returns_empty(self):
        os.makedirs(os.path.join(self.dir, NAME))
        self.assertEqual(self.plugin.read(), {})

    def test_unconvertible_file_date_gives_all_none(self):
        self.put("power-00010101-0000.csv", HEADER + "\n" + row(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(len(out), 25)
        self.assertTrue(all(v is None for v in out.values()))

    def test_flip_plugin_imports_nothing_from_other_plugins_or_clients(self):
        with open(PLUGIN_SRC) as f:
            self.assertIsNone(FORBIDDEN_IMPORT.search(f.read()))

    def test_shipped_constants_hold_their_values(self):
        self.assertEqual(LOG_DIR, "var/log/ultra-power")
        self.assertEqual(PATTERN, "power-*.csv")
        self.assertEqual(CHUNK, 4096)
        self.assertEqual(STALE_S, 30)
        self.assertEqual(TIME_FMT, "%H:%M:%S")

    def test_shipped_stale_window_at_literal_ages(self):
        self.put(NAME, HEADER + "\n" + row(30) + "\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)
        self.put(NAME, HEADER + "\n" + row(31) + "\n")
        out = self.plugin.read()
        self.assertIsNone(out["powerwatch.bw_w"])
        self.assertEqual(out["powerwatch.age_s"], 31)

    def test_pattern_matches_only_power_dash_csv(self):
        self.put(NAME, HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.put("powerX.csv", HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 1)

    def test_newest_by_mtime_not_creation_order(self):
        self.put(NAME, HEADER + "\n" + row(5, bw_w="2") + "\n", mtime=NOW - 10)
        self.put(DAY_FILE, HEADER + "\n" + row(5, bw_w="1") + "\n", mtime=NOW - 100)
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 2)

    def test_newest_direct_none_for_empty_dir_and_newest_path(self):
        self.assertIsNone(_newest(self.dir))
        self.put(NAME, "x", mtime=NOW - 100)
        self.put(DAY_FILE, "x", mtime=NOW - 10)
        self.assertEqual(_newest(self.dir), os.path.join(self.dir, DAY_FILE))

    def test_epoch_combines_file_date_and_needs_time_column(self):
        start = datetime(2026, 12, 3)
        self.assertEqual(_epoch(start, ["time", "x"], ["08:00:00", "1"], 0), datetime(2026, 12, 3, 8).timestamp())
        self.assertIsNone(_epoch(start, ["x"], ["08:00:00"], 0))
        self.assertIsNone(_epoch(None, ["time"], ["08:00:00"], 0))

    def _tz(self, name):
        old = os.environ.get("TZ")

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

        os.environ["TZ"] = name
        time.tzset()
        self.addCleanup(restore)

    def _fall_back_read(self, written, now):
        self._tz("America/New_York")
        self.put("power-20261101-0000.csv", HEADER + "\n" + row(0, time="01:30:10") + "\n", mtime=written)
        return PowerwatchPlugin(root=self.root, clock=lambda: now).read()

    def test_fall_back_row_written_first_pass_reads_none_when_stale_in_second_pass(self):
        written = datetime(2026, 11, 1, 5, 30, 10, tzinfo=timezone.utc).timestamp()  # 01:30:10 EDT, first pass
        out = self._fall_back_read(written, written + 3605)  # 01:30:15 EST, second pass
        self.assertEqual(out["powerwatch.age_s"], 3605)
        self.assertTrue(all(v is None for k, v in out.items() if k != "powerwatch.age_s"))
        self.assertEqual(len(out), 25)

    def test_second_pass_row_before_a_first_pass_start_is_not_moved_a_day(self):
        self._tz("America/New_York")
        written = datetime(2026, 11, 1, 6, 10, 0, tzinfo=timezone.utc).timestamp()  # 01:10:00 EST, second pass
        self.put("power-20261101-0130.csv", HEADER + "\n" + row(0, time="01:10:00") + "\n", mtime=written)
        out = PowerwatchPlugin(root=self.root, clock=lambda: written + 5).read()  # started 01:30 EDT, first pass
        self.assertEqual(out["powerwatch.age_s"], 5)
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_fall_back_row_written_and_read_in_first_pass_reads_age_5(self):
        written = datetime(2026, 11, 1, 5, 30, 10, tzinfo=timezone.utc).timestamp()  # 01:30:10 EDT
        out = self._fall_back_read(written, written + 5)  # 01:30:15 EDT
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_fall_back_row_written_in_second_pass_reads_age_5(self):
        written = datetime(2026, 11, 1, 6, 30, 10, tzinfo=timezone.utc).timestamp()  # 01:30:10 EST
        out = self._fall_back_read(written, written + 5)  # 01:30:15 EST
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_spring_forward_row_reads_age_5(self):
        self._tz("America/New_York")
        self.put("power-20260308-0000.csv", HEADER + "\n" + row(0, time="03:00:00") + "\n")
        now = datetime(2026, 3, 8, 7, 0, 5, tzinfo=timezone.utc).timestamp()  # 03:00:05 EDT
        out = PowerwatchPlugin(root=self.root, clock=lambda: now).read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_header_newline_at_last_byte_of_first_chunk_is_found(self):
        head = "time,bw_w," + "x" * (CHUNK - 1 - len("time,bw_w,"))
        self.assertEqual(len(head), CHUNK - 1)
        self.put(NAME, head + "\n" + stamp(5) + ",12.5,1\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_non_utf8_header_does_not_raise(self):
        with open(os.path.join(self.dir, NAME), "wb") as f:
            f.write(b"time,bw_w,b\xffx\n" + row(5).encode() + b"\n")
        self.assertEqual(self.plugin.read()["powerwatch.bw_w"], 12.5)

    def test_line_one_byte_over_window_is_not_read(self):
        full = row(5, bw_c="1" * (1 + CHUNK - len(row(5))))
        self.assertEqual(len(full), CHUNK)
        self.put(NAME, HEADER + "\n" + full + "\n")
        self.assertEqual(self.plugin.read(), {})

    def test_last_line_direct_file_exactly_window_size(self):
        path = self.put(NAME, "a" * 4095 + "\n")
        self.assertEqual(os.path.getsize(path), CHUNK)
        self.assertEqual(_last_line(path), "a" * 4095)

    def test_time_column_need_not_be_first(self):
        self.put(NAME, "bw_w,time\n12.5," + stamp(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.age_s"], 5)
        self.assertEqual(out["powerwatch.bw_w"], 12.5)

    def test_padded_header_and_row_are_stripped(self):
        self.put(NAME, "bw_w, time\n12.5, " + stamp(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 5)

    def test_row_10s_old_reads_values(self):
        self.put(NAME, HEADER + "\n" + row(10) + "\n")
        out = self.plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 10)

    def test_real_name_shapes_read_and_parse(self):
        day = datetime.strptime(DAY, "%Y%m%d")
        self.assertEqual(_file_start(os.path.join(self.dir, "power-%s-0800.csv" % DAY)), day.replace(hour=8))
        self.assertEqual(_file_start(os.path.join(self.dir, DAY_FILE)), day)
        self.assertIsNone(_file_start(os.path.join(self.dir, "power-x.csv")))
        for name in ("power-%s-0800.csv" % DAY, DAY_FILE):
            with self.subTest(name=name):
                path = self.put(name, HEADER + "\n" + row(5) + "\n")
                out = self.plugin.read()
                os.remove(path)
                self.assertEqual(out["powerwatch.bw_w"], 12.5)
                self.assertEqual(out["powerwatch.age_s"], 5)

    def test_unparseable_name_gives_all_none(self):
        for name in ("power-x.csv", "power-20261340.csv", "power-%s-08.csv" % DAY):
            with self.subTest(name=name):
                path = self.put(name, HEADER + "\n" + row(5) + "\n")
                out = self.plugin.read()
                os.remove(path)
                self.assertEqual(len(out), 25)
                self.assertTrue(all(v is None for v in out.values()))

    def test_name_with_embedded_date_gives_all_none(self):
        self.put("power-x-power-20261203.csv", HEADER + "\n" + row(5) + "\n")
        out = self.plugin.read()
        self.assertEqual(len(out), 25)
        self.assertTrue(all(v is None for v in out.values()))

    def test_row_after_midnight_in_file_started_2359(self):
        self.put("power-20261231-2359.csv", HEADER + "\n" + row(0, time="00:00:10") + "\n")
        plugin = PowerwatchPlugin(root=self.root, clock=lambda: datetime(2027, 1, 1, 0, 0, 20).timestamp())
        out = plugin.read()
        self.assertEqual(out["powerwatch.bw_w"], 12.5)
        self.assertEqual(out["powerwatch.age_s"], 10)

    def test_plugin_singleton_is_the_powerwatch_plugin(self):
        self.assertIsInstance(PLUGIN, PowerwatchPlugin)
        self.assertEqual(PLUGIN.name, "powerwatch")


if __name__ == "__main__":
    unittest.main()
