"""Tests for the storage plugin: NVMe SMART keys, off-path refresh, parse rules, serial privacy."""
import builtins
import importlib.util
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from userspace.boardctl import core
from userspace.boardctl.plugins.storage import StoragePlugin

REAL_OPEN = builtins.open
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
ALLOWED = (r"sys/class/nvme/nvme\d+/(model|serial)",)
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.)", re.M)
ANCHOR = "    def read(self):\n        self._ensure_thread()\n"  # planted probes go in read(), right after this
WRITE_PLANT = "        with open(os.path.join(self.root, NVME, 'nvme0', 'model'), 'w'):\n            pass\n"
DEV_PLANT = "        _text('/dev/null')\n"
MODEL = "KINGSTON OM8PGP41024N-A0"
SERIAL = {"nvme0": "S5K0NX7QWERTY1ABCD", "nvme1": "S5K0NX7QWERTY2WXYZ"}
PFX0 = "nvme.KINGSTON_OM8PGP41024N-A0_ABCD."
PFX1 = "nvme.KINGSTON_OM8PGP41024N-A0_WXYZ."

# Captured on the Ultra 2026-11-29: `nvme smart-log /dev/<nvmeN> -o json` output, one block per controller.
SAMPLE = """== /dev/nvme0
{
  "critical_warning":0,
  "temperature":301,
  "avail_spare":100,
  "spare_thresh":5,
  "percent_used":0,
  "endurance_grp_critical_warning_summary":0,
  "data_units_read":10145629,
  "data_units_written":5487797,
  "host_read_commands":126766908,
  "host_write_commands":79990431,
  "controller_busy_time":89,
  "power_cycles":224,
  "power_on_hours":136,
  "unsafe_shutdowns":58,
  "media_errors":0,
  "num_err_log_entries":0,
  "warning_temp_time":0,
  "critical_comp_time":0,
  "temperature_sensor_1":301,
  "temperature_sensor_2":330,
  "thm_temp1_trans_count":0,
  "thm_temp2_trans_count":0,
  "thm_temp1_total_time":0,
  "thm_temp2_total_time":0
}
rc=0
== /dev/nvme1
{
  "critical_warning":0,
  "temperature":300,
  "avail_spare":100,
  "spare_thresh":10,
  "percent_used":0,
  "endurance_grp_critical_warning_summary":0,
  "data_units_read":25267016,
  "data_units_written":22372683,
  "host_read_commands":288783377,
  "host_write_commands":195145645,
  "controller_busy_time":172,
  "power_cycles":68,
  "power_on_hours":990,
  "unsafe_shutdowns":42,
  "media_errors":0,
  "num_err_log_entries":0,
  "warning_temp_time":0,
  "critical_comp_time":0,
  "temperature_sensor_1":304,
  "temperature_sensor_2":300,
  "thm_temp1_trans_count":0,
  "thm_temp2_trans_count":15,
  "thm_temp1_total_time":0,
  "thm_temp2_total_time":15
}
rc=0
nvme0
nvme1
KINGSTON OM8PGP41024N-A0
"""


def sample_blocks():
    found = re.findall(r"== (/dev/\S+)\n(\{.*?\})\nrc=(\d+)", SAMPLE, re.S)
    return [(dev.rsplit("/", 1)[1], int(rc), body) for dev, body, rc in found]


def source():
    with REAL_OPEN(PLUGIN_SRC) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


class FakeNvme:
    """Injected run(argv): answers per controller and records every argv."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return self.replies.get(argv[2].rsplit("/", 1)[-1], (1, ""))


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.t = 0.0
        for ctrl in ("nvme0", "nvme1"):
            base = os.path.join(self.root, "sys/class/nvme", ctrl)
            write(os.path.join(base, "model"), MODEL + "\n")
            write(os.path.join(base, "serial"), SERIAL[ctrl] + "\n")
        self.replies = {dev: (rc, body) for dev, rc, body in sample_blocks()}

    def plugin(self, run):
        return StoragePlugin(root=self.root, run=run, clock=lambda: self.t)

    def record_opens(self, plugin):
        opened = []
        real = builtins.open

        def recorder(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            if str(path).startswith("/dev"):
                return io.StringIO("")  # a /dev path never reaches a real device node
            return real(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=recorder):
            plugin._refresh_due()
            plugin.read()
        return opened

    def test_keys_and_units(self):
        plugin = self.plugin(FakeNvme(self.replies))
        plugin._refresh_due()
        got = plugin.read()
        self.assertEqual(got[PFX0 + "temp_c"], 28)
        self.assertEqual(got[PFX0 + "temp_sensor2_c"], 57)
        self.assertEqual(got[PFX1 + "temp_c"], 27)
        self.assertEqual(got[PFX1 + "thm_temp2_trans_count"], 15)
        self.assertEqual(got[PFX0 + "percent_used"], 0)

    def test_unreadable_file_is_none(self):
        bad = os.path.join(self.root, "sys/class/nvme/nvme0/model")
        real = REAL_OPEN

        def opener(path, *args, **kwargs):
            if os.path.abspath(str(path)) == bad:
                raise OSError("unreadable")
            return real(path, *args, **kwargs)

        plugin = self.plugin(FakeNvme(self.replies))
        plugin._refresh_due()
        with mock.patch("builtins.open", side_effect=opener):
            got = plugin.read()
        self.assertIn("nvme.nvme0_ABCD.temp_c", got)  # the model falls back to the controller name
        self.assertEqual(got["nvme.nvme0_ABCD.temp_c"], 28)

    def assert_opens_allowed(self, opened):
        self.assertTrue(opened)
        for path, mode in opened:
            rel = os.path.relpath(path, self.root)
            self.assertFalse(path.startswith("/dev"), path)
            self.assertEqual(mode, "r", path)
            self.assertTrue(any(re.fullmatch(p, rel) for p in ALLOWED), rel)

    def planted_opens(self, src):  # the planted module's read(), under the same recorder
        path = os.path.join(self.root, "planted_storage.py")
        write(path, src)
        spec = importlib.util.spec_from_file_location("planted_storage", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return self.record_opens(module.StoragePlugin(root=self.root, run=FakeNvme(self.replies),
                                                      clock=lambda: self.t))

    def test_opens_only_allowlisted_paths(self):
        run = FakeNvme(self.replies)
        plugin = self.plugin(run)
        self.assert_opens_allowed(self.record_opens(plugin))
        self.assertTrue(run.calls)
        for argv in run.calls:
            self.assertEqual(argv[:2], ["nvme", "smart-log"])
            self.assertIn("-o", argv)
            self.assertIn("json", argv)

    def test_planted_write_or_dev_open_goes_red(self):
        for plant in (WRITE_PLANT, DEV_PLANT):
            with self.subTest(plant=plant):
                planted = source().replace(ANCHOR, ANCHOR + plant)
                self.assertIn(plant, planted)
                with self.assertRaises(AssertionError):
                    self.assert_opens_allowed(self.planted_opens(planted))

    def test_values_are_numbers_or_none(self):
        plugins = os.path.join(self.root, "plugins", "storage")
        src = source()
        self.assertIn("PLUGIN = StoragePlugin()", src)
        patched = src.replace("PLUGIN = StoragePlugin()",
                              f"PLUGIN = StoragePlugin(root={self.root!r}, run=lambda argv: (None, ''))")
        write(os.path.join(plugins, "__init__.py"), patched)
        cfg = os.path.join(self.root, "config.json")
        write(cfg, json.dumps({"plugins_dir": os.path.join(self.root, "plugins"),
                               "socket": os.path.join(self.root, "b.sock"),
                               "journal": os.path.join(self.root, "journal.jsonl")}))
        c = core.Core(cfg)
        c.tick()
        status = c.status()
        self.assertEqual(status["plugins"]["storage"]["state"], "running")
        self.assertIsNone(status["plugins"]["storage"]["error"])
        self.assertTrue(any(k.startswith("storage/nvme.") for k in c.readings))
        for value in c.readings.values():
            self.assertTrue(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)))

    def test_never_imports_another_plugin(self):
        src = source()
        self.assertIsNone(FORBIDDEN_IMPORT.search(src))
        self.assertIsNotNone(FORBIDDEN_IMPORT.search(src + "\nfrom ..nic import PLUGIN\n"))

    def test_stale_smart_reads_none(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        calls = []

        def run(argv):
            calls.append(argv)
            if len(calls) <= 2:  # the first refresh answers both controllers
                return self.replies[argv[2].rsplit("/", 1)[-1]]
            gate.wait(10)  # then the nvme child hangs for good
            return 1, ""

        plugin = StoragePlugin(root=self.root, run=run, clock=lambda: self.t, interval_s=60)
        plugin._refresh_due()  # t=0: good data for both controllers
        self.t = 60.0
        self.assertEqual(plugin.read()[PFX0 + "temp_c"], 28)  # 60 s old: live; the next refresh hangs
        self.t = 121.0
        got = plugin.read()  # 121 s old, over 2 x 60 s: None, not the last good values
        self.assertTrue(got)
        self.assertTrue(all(v is None for v in got.values()))

    def test_read_never_blocks_on_nvme(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def blocking(argv):
            gate.wait(10)
            return 1, ""

        plugin = self.plugin(blocking)
        result = {}
        reader = threading.Thread(target=lambda: result.update(got=plugin.read()), daemon=True)
        reader.start()
        reader.join(2)
        self.assertFalse(reader.is_alive(), "read() waited on nvme smart-log")
        self.assertTrue(result["got"])
        self.assertTrue(all(v is None for v in result["got"].values()))

    def test_smart_refreshed_at_most_every_60s(self):
        run = FakeNvme(self.replies)
        plugin = self.plugin(run)
        for t in (0, 30, 59, 60, 119, 121):
            self.t = t
            plugin._refresh_due()
        self.assertEqual(len(run.calls), 6)  # two controllers, refreshed at t=0, 60 and 121 each
        self.assertEqual(sum(1 for a in run.calls if "/dev/nvme0" in a), 3)

    def test_bad_json_rc_or_missing_binary_gives_none(self):
        run = FakeNvme({"nvme0": (0, "{not json"), "nvme1": (1, self.replies["nvme1"][1])})
        plugin = self.plugin(run)
        plugin._refresh_due()
        got = plugin.read()
        self.assertTrue(all(v is None for k, v in got.items() if k.startswith(PFX0) or k.startswith(PFX1)))
        for exc in (FileNotFoundError("nvme"), subprocess.TimeoutExpired(["nvme"], 5)):
            with mock.patch("subprocess.run", side_effect=exc):
                plugin = StoragePlugin(root=self.root, clock=lambda: self.t)
                plugin._refresh_due()
                got = plugin.read()
            self.assertTrue(all(v is None for v in got.values()), exc)

    def test_string_field_coerced_or_none(self):
        body = json.dumps({"temperature": "301", "critical_warning": 1.5, "media_errors": True,
                           "percent_used": 4})
        plugin = self.plugin(FakeNvme({"nvme0": (0, body)}))
        plugin._refresh_due()
        got = plugin.read()
        self.assertIsNone(got[PFX0 + "temp_c"])
        self.assertIsNone(got[PFX0 + "critical_warning"])
        self.assertIsNone(got[PFX0 + "media_errors"])
        self.assertEqual(got[PFX0 + "percent_used"], 4)
        self.assertIsNone(got[PFX0 + "warning_temp_time"])

    def test_serial_never_exposed(self):
        plugin = self.plugin(FakeNvme(self.replies))
        plugin._refresh_due()
        got = plugin.read()
        for key, value in got.items():
            for serial in SERIAL.values():
                self.assertNotIn(serial, key)
                self.assertNotIn(serial[:10], key)
                self.assertNotIn(serial, str(value))
        self.assertIn(PFX0 + "temp_c", got)

    def test_parses_real_sample(self):
        self.assertEqual([dev for dev, _rc, _body in sample_blocks()], ["nvme0", "nvme1"])
        plugin = self.plugin(FakeNvme(self.replies))
        plugin._refresh_due()
        got = plugin.read()
        self.assertEqual(got[PFX0 + "temp_c"], 28)
        self.assertEqual(got[PFX0 + "temp_sensor1_c"], 28)
        self.assertEqual(got[PFX0 + "temp_sensor2_c"], 57)
        self.assertEqual(got[PFX1 + "temp_sensor1_c"], 31)
        self.assertEqual(got[PFX1 + "thm_temp2_trans_count"], 15)
        self.assertEqual(got[PFX1 + "thm_temp2_total_time"], 15)
        self.assertEqual(got[PFX0 + "critical_warning"], 0)
        self.assertIn(PFX0 + "media_errors", got)


if __name__ == "__main__":
    unittest.main()
