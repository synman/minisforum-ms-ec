"""Tests for the cpu plugin: keys and units, unreadable files, allowlisted opens, power from energy."""
import builtins
import errno
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from userspace.boardctl import core
from userspace.boardctl.plugins.cpu import CpuPlugin

REAL_OPEN = builtins.open
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
ALLOWED = (
    r"sys/class/powercap/intel-rapl:\d+(:\d+)?/(name|energy_uj|max_energy_range_uj)",
    r"sys/devices/system/cpu/cpufreq/policy\d+/scaling_cur_freq",
    r"sys/devices/system/cpu/cpu\d+/thermal_throttle/(core|package)_throttle_count",
    r"sys/devices/system/cpu/intel_pstate/(max_perf_pct|min_perf_pct|no_turbo)",
)
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.)", re.M)
ANCHOR = "        self._throttle(out)\n"  # planted probes go in read(), right after this line
WRITE_PLANT = '        with open(os.path.join(self._p(PSTATE), "no_turbo"), "w"):\n            pass\n'
DEV_PLANT = '        _text("/dev/null")\n'


def source():
    with REAL_OPEN(PLUGIN_SRC) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


class CpuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.t = 0.0
        self.plugin = CpuPlugin(root=self.root, clock=lambda: self.t)
        self.rapl("intel-rapl:0", "package-0", 1_000_000_000)
        self.rapl("intel-rapl:0:1", "core", 0)  # sub-zones sit flat, beside their parent
        self.rapl("intel-rapl-mmio:0", "mmio", 5)  # not a RAPL zone: must be skipped
        write(self.p("sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq"), "2400000\n")
        write(self.p("sys/devices/system/cpu/cpufreq/policy1/scaling_cur_freq"), "1800000\n")
        write(self.p("sys/devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq"), "5000000\n")
        for cpu, core_n in (("cpu0", 3), ("cpu1", 4)):
            base = self.p("sys/devices/system/cpu", cpu, "thermal_throttle")
            write(os.path.join(base, "core_throttle_count"), f"{core_n}\n")
            write(os.path.join(base, "package_throttle_count"), "5\n")
        write(self.p("sys/devices/system/cpu/cpuidle/current_driver"), "intel_idle\n")
        pstate = self.p("sys/devices/system/cpu/intel_pstate")
        write(os.path.join(pstate, "max_perf_pct"), "100\n")
        write(os.path.join(pstate, "min_perf_pct"), "20\n")
        write(os.path.join(pstate, "no_turbo"), "0\n")

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def rapl(self, zone, name, energy, max_uj=1 << 40):
        base = self.p("sys/class/powercap", zone)
        write(os.path.join(base, "name"), name + "\n")
        write(os.path.join(base, "energy_uj"), f"{energy}\n")
        write(os.path.join(base, "max_energy_range_uj"), f"{max_uj}\n")

    def set_energy(self, zone, energy):
        write(self.p("sys/class/powercap", zone, "energy_uj"), f"{energy}\n")

    def record_opens(self, plugin=None):
        opened = []
        real = builtins.open

        def recorder(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            if str(path).startswith("/dev"):
                return io.StringIO("")  # a /dev path never reaches a real device node
            return real(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=recorder):
            (plugin or self.plugin).read()
        return opened

    def test_keys_and_units(self):
        got = self.plugin.read()
        for key in ("rapl.package-0.energy_j", "rapl.package-0.power_w", "rapl.core.energy_j",
                    "rapl.core.power_w", "freq.policy0.cur_mhz", "freq.policy1.cur_mhz",
                    "throttle.core_count", "throttle.package_count",
                    "pstate.max_perf_pct", "pstate.min_perf_pct", "pstate.no_turbo"):
            self.assertIn(key, got)
        self.assertAlmostEqual(got["rapl.package-0.energy_j"], 1000.0)
        self.assertEqual(got["freq.policy0.cur_mhz"], 2400.0)
        self.assertEqual(got["throttle.core_count"], 7)
        self.assertEqual(got["throttle.package_count"], 5)
        self.assertEqual(got["pstate.min_perf_pct"], 20)
        self.assertFalse(any("mmio" in k or "cpuidle" in k or "cpuinfo" in k for k in got))

    def test_unreadable_file_is_none(self):
        bad = self.p("sys/devices/system/cpu/cpufreq/policy1/scaling_cur_freq")

        def opener(path, *args, **kwargs):
            if os.path.abspath(str(path)) == bad:
                raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
            return REAL_OPEN(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=opener):
            got = self.plugin.read()
        self.assertIsNone(got["freq.policy1.cur_mhz"])
        self.assertEqual(got["freq.policy0.cur_mhz"], 2400.0)

    def assert_opens_allowed(self, opened):
        self.assertTrue(opened)
        for path, mode in opened:
            rel = os.path.relpath(path, self.root)
            self.assertFalse(path.startswith("/dev"), path)
            self.assertEqual(mode, "r", path)
            self.assertTrue(any(re.fullmatch(p, rel) for p in ALLOWED), rel)

    def planted_opens(self, src):  # the planted module's read(), under the same recorder
        path = os.path.join(self.root, "planted_cpu.py")
        write(path, src)
        spec = importlib.util.spec_from_file_location("planted_cpu", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return self.record_opens(module.CpuPlugin(root=self.root, clock=lambda: self.t))

    def test_opens_only_allowlisted_paths(self):
        self.assert_opens_allowed(self.record_opens())

    def test_planted_write_or_dev_open_goes_red(self):
        for plant in (WRITE_PLANT, DEV_PLANT):
            with self.subTest(plant=plant):
                planted = source().replace(ANCHOR, ANCHOR + plant)
                self.assertIn(plant, planted)
                with self.assertRaises(AssertionError):
                    self.assert_opens_allowed(self.planted_opens(planted))

    def test_values_are_numbers_or_none(self):
        plugins = self.p("plugins", "cpu")
        src = source()
        self.assertIn("PLUGIN = CpuPlugin()", src)
        write(os.path.join(plugins, "__init__.py"),
              src.replace("PLUGIN = CpuPlugin()", f"PLUGIN = CpuPlugin(root={self.root!r})"))
        cfg = self.p("config.json")
        write(cfg, json.dumps({"plugins_dir": self.p("plugins"), "socket": self.p("b.sock"),
                               "journal": self.p("journal.jsonl")}))
        c = core.Core(cfg)
        c.tick()
        status = c.status()
        self.assertEqual(status["plugins"]["cpu"]["state"], "running")
        self.assertIsNone(status["plugins"]["cpu"]["error"])
        for value in c.readings.values():
            self.assertTrue(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)))
        self.assertTrue(any(v is not None for v in c.readings.values()))

    def test_never_imports_another_plugin(self):
        src = source()
        self.assertIsNone(FORBIDDEN_IMPORT.search(src))
        planted = src + "\nfrom ..nic import PLUGIN\n"  # a scratch copy with a cross-plugin import
        self.assertIsNotNone(FORBIDDEN_IMPORT.search(planted))

    def test_power_from_energy_delta(self):
        self.plugin.read()
        self.t = 2.0
        self.set_energy("intel-rapl:0", 1_500_000_000)  # +500 J over 2 s
        got = self.plugin.read()
        self.assertAlmostEqual(got["rapl.package-0.power_w"], 250.0)

    def test_power_handles_one_wrap(self):
        self.rapl("intel-rapl:0", "package-0", 900_000_000, max_uj=1_000_000_000)
        self.plugin.read()
        self.t = 2.0
        self.set_energy("intel-rapl:0", 100_000_000)  # wrapped: 200 J over 2 s
        got = self.plugin.read()
        self.assertAlmostEqual(got["rapl.package-0.power_w"], 100.0)

    def test_reset_is_not_read_as_wrap(self):
        self.rapl("intel-rapl:0", "package-0", 500_000_000, max_uj=1_000_000_000)
        self.plugin.read()
        self.t = 2.0
        self.set_energy("intel-rapl:0", 400_000_000)  # a reset: the wrap fix gives 900 J, over half the range
        self.assertIsNone(self.plugin.read()["rapl.package-0.power_w"])
        self.t = 4.0
        self.set_energy("intel-rapl:0", 600_000_000)  # the next sane read: 200 J over 2 s
        self.assertAlmostEqual(self.plugin.read()["rapl.package-0.power_w"], 100.0)

    def test_power_over_1000w_reads_none(self):
        self.plugin.read()  # zone range is 2**40 here, so no wrap is involved
        self.t = 1.0
        self.set_energy("intel-rapl:0", 2_500_000_000)  # 1500 J in 1 s
        self.assertIsNone(self.plugin.read()["rapl.package-0.power_w"])
        self.t = 2.0
        self.set_energy("intel-rapl:0", 3_400_000_000)  # 900 J in 1 s: under the cap
        self.assertAlmostEqual(self.plugin.read()["rapl.package-0.power_w"], 900.0)

    def test_two_zones_use_own_range(self):
        self.rapl("intel-rapl:0", "package-0", 900_000_000, max_uj=1_000_000_000)
        self.rapl("intel-rapl:0:1", "core", 1_900_000_000, max_uj=2_000_000_000)
        self.plugin.read()
        self.t = 2.0
        self.set_energy("intel-rapl:0", 100_000_000)  # wraps at 1e9: 200 J over 2 s
        self.set_energy("intel-rapl:0:1", 300_000_000)  # wraps at 2e9: 400 J over 2 s
        got = self.plugin.read()
        self.assertAlmostEqual(got["rapl.package-0.power_w"], 100.0)
        self.assertAlmostEqual(got["rapl.core.power_w"], 200.0)

    def test_power_none_on_first_read(self):
        got = self.plugin.read()
        self.assertIsNone(got["rapl.package-0.power_w"])
        self.assertIsNotNone(got["rapl.package-0.energy_j"])


if __name__ == "__main__":
    unittest.main()
