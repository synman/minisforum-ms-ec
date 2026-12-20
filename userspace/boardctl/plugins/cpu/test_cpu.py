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
    r"proc/stat",
    r"proc/loadavg",
    r"proc/meminfo",
)
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.)", re.M)
ANCHOR = "        self._throttle(out)\n"  # planted probes go in read(), right after this line
WRITE_PLANT = '        with open(os.path.join(self._p(PSTATE), "no_turbo"), "w"):\n            pass\n'
DEV_PLANT = '        _text("/dev/null")\n'


MEMINFO_GOOD = "MemTotal:       131072000 kB\nMemFree:         1048576 kB\nMemAvailable:   26214400 kB\n"


def source():
    with REAL_OPEN(PLUGIN_SRC) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


def cpu_line(label, busy, idle):  # busy goes in the user field, idle in the idle field
    return f"{label} {busy} 0 0 {idle} 0 0 0 0"


def cpu_fields(label, *fields):  # user, nice, system, idle, iowait, irq, softirq, steal
    return " ".join([label, *map(str, fields)])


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
        self.set_stat(cpu_line("cpu", 100, 900), cpu_line("cpu0", 50, 450), cpu_line("cpu1", 50, 450))
        self.set_loadavg("0.52 0.58 0.59 1/345 6789")
        self.set_meminfo(MEMINFO_GOOD)

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def set_stat(self, *lines):
        write(self.p("proc/stat"), "".join(f"{line}\n" for line in lines))

    def set_loadavg(self, text):
        write(self.p("proc/loadavg"), f"{text}\n")

    def set_meminfo(self, text):
        write(self.p("proc/meminfo"), text)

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

    def test_U1_first_read_is_none(self):
        got = self.plugin.read()
        self.assertIn("util.total_pct", got)
        self.assertIsNone(got["util.total_pct"])
        self.assertIsNone(got["util.cpu0_pct"])

    def test_U2_busy_percent_from_delta(self):
        self.plugin.read()  # total 1000, idle 900
        self.set_stat(cpu_line("cpu", 300, 1100), cpu_line("cpu0", 150, 550), cpu_line("cpu1", 150, 550))
        got = self.plugin.read()  # total delta 400, idle delta 200, busy delta 200
        self.assertEqual(got["util.total_pct"], 50.0)
        self.assertEqual(got["util.cpu0_pct"], 50.0)

    def test_U2_iowait_counts_as_idle_and_steal_counts_as_total(self):
        self.set_stat(cpu_fields("cpu", 100, 0, 0, 800, 100, 0, 0, 0))  # total 1000, idle 900
        self.plugin.read()
        self.set_stat(cpu_fields("cpu", 200, 0, 0, 900, 200, 0, 0, 100))  # total 1400, idle 1100
        # total delta 400, idle delta 200 (iowait included), busy delta 200
        self.assertEqual(self.plugin.read()["util.total_pct"], 50.0)

    def test_U2_percent_is_rounded_to_one_decimal(self):
        self.plugin.read()  # total 1000, idle 900
        self.set_stat(cpu_line("cpu", 200, 1100), cpu_line("cpu0", 150, 550), cpu_line("cpu1", 150, 550))
        # total delta 300, idle delta 200, busy delta 100: 100 / 300 = 33.33 -> 33.3
        self.assertEqual(self.plugin.read()["util.total_pct"], 33.3)

    def test_U3_zero_total_delta_is_none_and_replaces(self):
        self.plugin.read()  # total 1000, idle 900
        self.assertIsNone(self.plugin.read()["util.total_pct"])  # identical sample: total delta 0
        self.set_stat(cpu_line("cpu", 200, 1000), cpu_line("cpu0", 100, 500), cpu_line("cpu1", 100, 500))
        self.assertEqual(self.plugin.read()["util.total_pct"], 50.0)  # measured from the replacing sample

    def test_U4_busy_delta_out_of_range_is_none_and_replaces(self):
        self.plugin.read()  # total 1000, idle 900
        self.set_stat(cpu_line("cpu", 50, 1000), cpu_line("cpu0", 25, 500), cpu_line("cpu1", 25, 500))
        self.assertIsNone(self.plugin.read()["util.total_pct"])  # busy delta -50 (total delta 50)
        self.set_stat(cpu_line("cpu", 200, 900), cpu_line("cpu0", 100, 450), cpu_line("cpu1", 100, 450))
        self.assertIsNone(self.plugin.read()["util.total_pct"])  # busy delta 150 over total delta 50: idle fell
        self.set_stat(cpu_line("cpu", 300, 900), cpu_line("cpu0", 150, 450), cpu_line("cpu1", 150, 450))
        self.assertEqual(self.plugin.read()["util.total_pct"], 100.0)  # busy delta 100 over total delta 100

    def test_U5_unreadable_or_malformed_stat_is_none_and_drops_sample(self):
        self.plugin.read()  # stores cpu (1000, 900), cpu0 (500, 450), cpu1 (500, 450)
        os.remove(self.p("proc/stat"))
        got = self.plugin.read()
        self.assertIsNone(got["util.total_pct"])
        self.assertIsNone(got["load.cpus"])
        for key in ("util.cpu0_pct", "util.cpu1_pct"):  # each known cpuN key reads None, never vanishes
            self.assertIn(key, got)
            self.assertIsNone(got[key])
        self.set_stat(cpu_line("cpu", 200, 1000), cpu_line("cpu0", 100, 500), cpu_line("cpu1", 100, 500))
        got = self.plugin.read()  # a good read after the unreadable one: the stored samples were dropped
        self.assertIsNone(got["util.total_pct"])
        self.assertIsNone(got["util.cpu0_pct"])
        self.assertIsNone(got["util.cpu1_pct"])
        # stores cpu0 (600, 500) above; a malformed cpu0 line must drop that sample
        self.set_stat(cpu_line("cpu", 300, 1100), "cpu0 100 0 0", cpu_line("cpu1", 200, 600))
        self.assertIsNone(self.plugin.read()["util.cpu0_pct"])  # fewer than 8 numeric fields
        self.set_stat(cpu_line("cpu", 400, 1200), cpu_line("cpu0", 100, 600), cpu_line("cpu1", 300, 700))
        self.assertIsNone(self.plugin.read()["util.cpu0_pct"])  # the malformed read dropped cpu0's sample
        # the good read above stored cpu (1600, 1200); a missing total line must drop it
        self.set_stat(cpu_line("cpu0", 100, 600), cpu_line("cpu1", 300, 700))
        self.assertIsNone(self.plugin.read()["util.total_pct"])
        self.set_stat(cpu_line("cpu", 500, 1300), cpu_line("cpu0", 100, 600), cpu_line("cpu1", 300, 700))
        self.assertIsNone(self.plugin.read()["util.total_pct"])  # the missing read dropped the total's sample

    def test_U6_gone_cpuN_line_has_no_key_and_drops_sample(self):
        self.plugin.read()
        self.set_stat(cpu_line("cpu", 200, 1000), cpu_line("cpu0", 100, 500))  # cpu1 is gone
        got = self.plugin.read()
        self.assertNotIn("util.cpu1_pct", got)
        self.assertEqual(got["util.cpu0_pct"], 50.0)
        self.set_stat(cpu_line("cpu", 300, 1100), cpu_line("cpu0", 150, 550), cpu_line("cpu1", 150, 550))
        self.assertIsNone(self.plugin.read()["util.cpu1_pct"])  # back again, but its sample was dropped

    def test_U7_new_cpuN_line_is_none_then_measured(self):
        self.plugin.read()
        self.set_stat(cpu_line("cpu", 200, 1000), cpu_line("cpu0", 100, 500), cpu_line("cpu1", 50, 450),
                      cpu_line("cpu2", 10, 90))
        got = self.plugin.read()
        self.assertIsNone(got["util.cpu2_pct"])
        self.set_stat(cpu_line("cpu", 300, 1100), cpu_line("cpu0", 150, 550), cpu_line("cpu1", 100, 500),
                      cpu_line("cpu2", 30, 170))
        got = self.plugin.read()
        self.assertEqual(got["util.cpu2_pct"], 20.0)  # total delta 100, idle delta 80, busy delta 20
        self.assertEqual(got["util.cpu1_pct"], 50.0)  # total delta 100, idle delta 50, busy delta 50

    def test_loadavg_good(self):
        got = self.plugin.read()
        self.assertEqual(got["load.1m"], 0.52)
        self.assertEqual(got["load.5m"], 0.58)
        self.assertEqual(got["load.15m"], 0.59)

    def test_loadavg_one_bad_field_is_none(self):
        self.set_loadavg("0.52 abc 0.59 1/345 6789")
        got = self.plugin.read()
        self.assertIsNone(got["load.5m"])
        self.assertEqual(got["load.1m"], 0.52)
        self.assertEqual(got["load.15m"], 0.59)

    def test_loadavg_inf_or_nan_field_is_none(self):
        self.set_loadavg("0.52 inf nan 1/345 6789")
        got = self.plugin.read()
        self.assertIsNone(got["load.5m"])
        self.assertIsNone(got["load.15m"])
        self.assertEqual(got["load.1m"], 0.52)

    def test_loadavg_missing_file_is_all_none(self):
        os.remove(self.p("proc/loadavg"))
        got = self.plugin.read()
        self.assertIsNone(got["load.1m"])
        self.assertIsNone(got["load.5m"])
        self.assertIsNone(got["load.15m"])

    def test_load_cpus_counts_cpuN_lines(self):
        self.assertEqual(self.plugin.read()["load.cpus"], 2)  # the aggregate cpu line is not counted
        os.remove(self.p("proc/stat"))
        self.assertIsNone(self.plugin.read()["load.cpus"])

    def test_meminfo_good(self):
        got = self.plugin.read()
        self.assertEqual(got["mem.total_gib"], 125.0)  # 131072000 kB
        self.assertEqual(got["mem.used_gib"], 100.0)  # total less MemAvailable, not less MemFree
        self.assertEqual(got["mem.used_pct"], 80.0)

    def test_meminfo_missing_file_is_all_none(self):
        os.remove(self.p("proc/meminfo"))
        got = self.plugin.read()
        for key in ("mem.total_gib", "mem.used_gib", "mem.used_pct"):
            self.assertIsNone(got[key])

    def test_meminfo_bad_values_are_all_none(self):
        for text in ("MemTotal: 0 kB\nMemAvailable: 0 kB\n", "MemTotal: 100 kB\nMemAvailable: 200 kB\n",
                     "MemTotal: 100 kB\nMemAvailable: -1 kB\n", "MemTotal: 100 kB\n",
                     "MemTotal: nan kB\nMemAvailable: 1 kB\n", "MemTotal: abc kB\nMemAvailable: 1 kB\n"):
            self.set_meminfo(text)
            got = self.plugin.read()
            self.assertIsNone(got["mem.used_pct"], text)
            self.assertIsNone(got["mem.total_gib"], text)


if __name__ == "__main__":
    unittest.main()
