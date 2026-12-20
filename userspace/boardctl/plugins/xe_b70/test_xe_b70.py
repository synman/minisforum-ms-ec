"""xe_b70 tests: fake sysfs trees and a fake restore runner, no real hardware."""
import builtins
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
import time
import unittest
from fractions import Fraction
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugins import xe_b70 as xe_mod
from userspace.boardctl.plugins.xe_b70 import XeB70Plugin

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PCI = os.path.join("sys", "bus", "pci", "devices", "0000:89:00.0")
FACTORY = ((35, 38), (50, 51), (64, 77), (69, 128), (74, 204), (78, 255), (84, 255), (90, 255), (94, 255), (95, 255))
RESTORE = "/data/b70-tune/fanapply.sh"


def factory_floor(temp):
    """Test-side reference for the fuzz: exact interpolation of the factory table, rounded up."""
    if temp <= FACTORY[0][0]:
        return FACTORY[0][1]
    if temp >= FACTORY[-1][0]:
        return FACTORY[-1][1]
    for (x0, y0), (x1, y1) in zip(FACTORY, FACTORY[1:]):
        if x0 <= temp <= x1:
            return math.ceil(y0 + Fraction(y1 - y0, x1 - x0) * (temp - x0))


def make_tree(root, hwmon="hwmon3", name="xe", temps=(60000, 55000), pwm=100):
    """A fake hwmon. The auto-point files hold values that would be wrong if they were ever used."""
    dev = os.path.join(root, PCI, "hwmon", hwmon)
    os.makedirs(dev)
    files = {"name": name, "temp2_input": temps[0], "temp3_input": temps[1], "fan1_input": 1200,
             "fan1_max": 4980, "pwm1_enable": 2, "pwm1": pwm, "pwm1_auto_point1_temp": 9999, "pwm1_auto_point1_pwm": 7}
    for key, value in files.items():
        write_file(dev, key, value)
    return dev


def write_file(dev, name, value):
    with open(os.path.join(dev, name), "w") as f:
        f.write(str(value))


def read_file(dev, name):
    with open(os.path.join(dev, name)) as f:
        return f.read().strip()


def feed_fan(dev, samples):
    """Sleep side effect: the first sample is in place before the first read, and each sleep moves fan1_input to the next one."""
    queue = list(samples)
    write_file(dev, "fan1_input", queue.pop(0))

    def sleep(_seconds):
        write_file(dev, "fan1_input", queue.pop(0))
    return sleep


def private_plugins(parent, *names):
    """A plugins_dir holding copies of only the named plugin directories, never the real one."""
    dest = os.path.join(parent, "plugins")
    for name in names:
        shutil.copytree(os.path.join(PLUGINS_DIR, name), os.path.join(dest, name),
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp, "xe_b70"), "journal": os.path.join(tmp, "journal.jsonl"),
           "socket": os.path.join(tmp, "boardctl.sock"), "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


class XeB70Tests(unittest.TestCase):
    def setUp(self):
        # the plugin's own time module is faked so no test really sleeps; its clock reads a fixed time unless a test passes one
        patcher = mock.patch.object(xe_mod, "time")
        self.fake_time = patcher.start()
        self.fake_time.monotonic.return_value = 100.0
        self.addCleanup(patcher.stop)

    def read_fan_series(self, series):
        """One read() per (clock seconds, fan1_input) pair, on one plugin; the readings of every read."""
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            dev = make_tree(root)
            now = [0.0]
            plugin = XeB70Plugin(root=root, clock=lambda: now[0])
            out = []
            for t, value in series:
                now[0] = t
                write_file(dev, "fan1_input", value)
                out.append(plugin.read())
            return out

    VRAM_MM = ("  use_type: 1\n  use_tt: 0\n  size: 34242297856\n  usage: 17121148928\n"
               "default_page_size: 4KiB\nman size:34242297856\n")

    def vram_tree(self, root, minor="0", unique="0000:89:00.0", vram_mm=None):
        base = os.path.join(root, "sys", "kernel", "debug", "dri", minor)
        os.makedirs(os.path.join(base, "tile0"), exist_ok=True)
        write_file(base, "name", f"xe dev={unique} unique={unique}")
        if vram_mm is not None:
            write_file(os.path.join(base, "tile0"), "vram_mm", vram_mm)

    def test_vram_reads_size_and_usage_of_this_cards_minor(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            make_tree(root)
            self.vram_tree(root, "1", "0000:00:02.0", "  size: 1048576\n  usage: 0\n")  # another card's minor
            self.vram_tree(root, "2", vram_mm=self.VRAM_MM)
            got = XeB70Plugin(root=root).read()
        self.assertEqual(got["vram_total_mib"], 32656)
        self.assertEqual(got["vram_used_mib"], 16328)

    def test_vram_is_none_without_a_minor_a_file_or_good_lines(self):
        for vram_mm in (None, "", "  size: 100\n", "  size: 100\n  usage: 200\n", "  size: 0\n  usage: 0\n",
                        "  size: abc\n  usage: 1\n"):
            with tempfile.TemporaryDirectory(prefix="xe") as root:
                make_tree(root)
                self.vram_tree(root, vram_mm=vram_mm)
                got = XeB70Plugin(root=root).read()
            self.assertIsNone(got["vram_used_mib"], vram_mm)
            self.assertIsNone(got["vram_total_mib"], vram_mm)
        with tempfile.TemporaryDirectory(prefix="xe") as root:  # no hwmon and no debugfs: every key is None
            got = XeB70Plugin(root=root).read()
        self.assertTrue(all(v is None for v in got.values()))
        self.assertIn("vram_used_mib", got)

    def test_fan_rpm_is_the_peak_of_the_window_and_zero_reads_counts_zeros(self):
        last = self.read_fan_series([(0, 0), (1, 953), (2, 0), (3, 78)])[-1]
        self.assertEqual(last["fan_rpm"], 953)
        self.assertEqual(last["fan_rpm_zero_reads"], 2)

    def test_a_read_older_than_the_window_drops_out(self):
        edge = xe_mod.FAN_PEAK_S
        reads = self.read_fan_series([(0, 5019), (edge, 55), (edge + 0.5, 0)])
        self.assertEqual(reads[1]["fan_rpm"], 5019)  # exactly FAN_PEAK_S old is still in the window
        self.assertEqual(reads[2]["fan_rpm"], 55)
        self.assertEqual(reads[2]["fan_rpm_zero_reads"], 1)

    def test_the_window_spans_several_six_second_polls(self):
        """The Ultra polls about every 6 s: a peak four polls back still counts."""
        last = self.read_fan_series([(0, 3390), (6, 0), (12, 30), (18, 0), (24, 55)])[-1]
        self.assertEqual(last["fan_rpm"], 3390)

    def test_all_zero_reads_give_zero_rpm(self):
        last = self.read_fan_series([(0, 0), (1, 0), (2, 0)])[-1]
        self.assertEqual(last["fan_rpm"], 0)
        self.assertEqual(last["fan_rpm_zero_reads"], 3)

    def test_all_unreadable_reads_give_none_for_both(self):
        last = self.read_fan_series([(0, "n/a"), (1, "n/a")])[-1]
        self.assertIsNone(last["fan_rpm"])
        self.assertIsNone(last["fan_rpm_zero_reads"])

    def test_an_unreadable_read_among_numbers_adds_nothing(self):
        last = self.read_fan_series([(0, 900), (1, "n/a"), (2, 700)])[-1]
        self.assertEqual(last["fan_rpm"], 900)
        self.assertEqual(last["fan_rpm_zero_reads"], 0)

    def test_one_fan_read_per_poll_and_no_sleep(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            make_tree(root)
            with mock.patch.object(xe_mod, "_num", wraps=xe_mod._num) as num:
                XeB70Plugin(root=root).read()
        fan_reads = [c for c in num.call_args_list if c.args[0].endswith("fan1_input")]
        self.assertEqual(len(fan_reads), 1)
        self.fake_time.sleep.assert_not_called()

    def test_absent_device_gives_none_and_forgets_the_window(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            dev = make_tree(root)
            now = [0.0]
            plugin = XeB70Plugin(root=root, clock=lambda: now[0])
            plugin.read()  # 1200 rpm, the tree's value
            shutil.rmtree(os.path.join(root, PCI))
            gone = plugin.read()
            os.makedirs(os.path.dirname(dev))
            dev = make_tree(root)
            write_file(dev, "fan1_input", 40)
            now[0] = 1.0
            back = plugin.read()
        self.assertIsNone(gone["fan_rpm"])
        self.assertIsNone(gone["fan_rpm_zero_reads"])
        self.assertEqual(back["fan_rpm"], 40)

    def test_floor_interpolates_factory_table(self):
        plugin = XeB70Plugin(root="/nonexistent")
        cases = [(30, 38), (35, 38), (42.5, 45), (50, 51), (57, 64), (64, 77), (66.5, 103), (69, 128),
                 (71.5, 166), (74, 204), (76, 230), (80, 255), (95, 255), (96, 255)]
        for temp, want in cases:
            with self.subTest(temp=temp):
                self.assertEqual(plugin.floor("fan", {"xe-b70/temp_pkg": temp, "xe-b70/temp_vram": temp}), want)

    def test_floor_uses_hotter_of_pkg_and_vram(self):
        plugin = XeB70Plugin(root="/nonexistent")
        self.assertEqual(plugin.floor("fan", {"xe-b70/temp_pkg": 50, "xe-b70/temp_vram": 64}), 77)
        self.assertEqual(plugin.floor("fan", {"xe-b70/temp_pkg": 64, "xe-b70/temp_vram": 50}), 77)
        self.assertEqual(plugin.floor("fan", {"xe-b70/temp_vram": 64}), 77)
        self.assertIsNone(plugin.floor("fan", {"xe-b70/temp_pkg": None, "xe-b70/temp_vram": None}))
        self.assertIsNone(plugin.floor("fan", {}))

    def test_never_opens_auto_point_attributes(self):
        real_open, opened = builtins.open, []

        def spy(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with tempfile.TemporaryDirectory(prefix="xe") as root:
            make_tree(root)
            plugin = XeB70Plugin(root=root, run=lambda argv: 0)
            with mock.patch("builtins.open", spy):
                readings = plugin.read()
                plugin.floor("fan", {"xe-b70/temp_pkg": 60, "xe-b70/temp_vram": 55})
                plugin.claim("fan")
                plugin.write("fan", 120)
                plugin.release("fan")
        self.assertEqual(readings["pwm1"], 100)
        self.assertEqual(readings["fan"], 100)
        self.assertTrue(opened)
        self.assertFalse([p for p in opened if "auto_point" in p])

    def test_picks_xe_not_xe_oc(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            make_tree(root, hwmon="hwmon2", name="xe_oc", temps=(99000, 98000), pwm=7)
            make_tree(root)
            readings = XeB70Plugin(root=root).read()
        self.assertEqual(readings["temp_pkg"], 60)
        self.assertEqual(readings["pwm1"], 100)
        self.assertEqual(readings["fan_rpm_max"], 4980)
        with tempfile.TemporaryDirectory(prefix="xe") as only_oc:
            make_tree(only_oc, name="xe_oc")
            self.assertIsNone(XeB70Plugin(root=only_oc).read()["temp_pkg"])
            self.assertIsNone(XeB70Plugin(root=only_oc).read()["fan_rpm_max"])
        self.assertIsNone(XeB70Plugin(root="/nonexistent").read()["fan_rpm_max"])

    def test_claim_writes_manual_and_write_sets_pwm1(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            dev = make_tree(root)
            plugin = XeB70Plugin(root=root)
            plugin.claim("fan")
            plugin.write("fan", 200)
            self.assertEqual(read_file(dev, "pwm1_enable"), "1")
            # 200 truncates to 78 %, so the smallest byte that runs at 79 % or more is 202.
            self.assertEqual(read_file(dev, "pwm1"), "202")

    def test_default_runner_passes_the_restore_timeout(self):
        with mock.patch.object(xe_mod.subprocess, "Popen") as popen:
            popen.return_value.wait.return_value = 0
            XeB70Plugin(root="/nonexistent").release("fan")
        self.assertEqual(xe_mod.RESTORE_TIMEOUT_S, 5)
        popen.assert_called_once_with(["/bin/bash", RESTORE], start_new_session=True)
        popen.return_value.wait.assert_called_once_with(timeout=xe_mod.RESTORE_TIMEOUT_S)

    def test_an_expired_restore_kills_its_children_and_raises_timeout_expired(self):
        tmp = tempfile.mkdtemp(prefix="xeb70-timeout")
        self.addCleanup(shutil.rmtree, tmp, True)
        pid_file = os.path.join(tmp, "child.pid")
        script = os.path.join(tmp, "slow-fanapply.sh")
        with open(script, "w") as f:
            f.write(f"sleep 30 &\necho $! > {pid_file}\nsleep 30\n")
        with mock.patch.object(xe_mod, "RESTORE", script), mock.patch.object(xe_mod, "RESTORE_TIMEOUT_S", 1.0):
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                XeB70Plugin(root="/nonexistent").release("fan")
            self.assertLess(time.monotonic() - started, 10)
        with open(pid_file) as f:
            child = int(f.read().strip())
        deadline = time.monotonic() + 2
        while True:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            self.assertLess(time.monotonic(), deadline, f"background sleep {child} survived the timeout")
            time.sleep(0.05)

    def test_a_group_that_will_not_die_still_fails_the_release_on_time(self):
        class Stuck:  # a bash stuck in a kernel write: SIGKILL stays pending, wait never returns
            pid = 999999

            def wait(self, timeout=None):
                if timeout is None:  # an unbounded wait would block for good on the live card
                    raise AssertionError("waited with no timeout")
                raise subprocess.TimeoutExpired("fanapply.sh", timeout)
        with mock.patch.object(xe_mod.subprocess, "Popen", return_value=Stuck()), \
                mock.patch.object(xe_mod.os, "killpg") as killpg:
            with self.assertRaises(subprocess.TimeoutExpired):
                XeB70Plugin(root="/nonexistent").release("fan")
        killpg.assert_called_once()

    def test_release_runs_fanapply_and_raises_on_failure(self):
        calls, rc = [], [0]
        plugin = XeB70Plugin(root="/nonexistent", run=lambda argv: calls.append(argv) or rc[0])
        plugin.release("fan")
        self.assertEqual(calls, [["/bin/bash", RESTORE]])
        rc[0] = 1
        with self.assertRaisesRegex(RuntimeError, "fanapply"):
            plugin.release("fan")

    def test_write_never_truncates_below_requested(self):
        with tempfile.TemporaryDirectory(prefix="xe") as root:
            dev = make_tree(root)
            plugin = XeB70Plugin(root=root)
            for v in range(256):
                with self.subTest(v=v):
                    plugin.write("fan", v)
                    w = int(read_file(dev, "pwm1"))
                    bound = Fraction(v * 100, 255)  # the driver truncates w to (w * 100) // 255 percent
                    self.assertGreaterEqual(w, v)
                    self.assertGreaterEqual(Fraction(w * 100 // 255), bound)
                    minimal = min(c for c in range(256) if c >= v and Fraction(c * 100 // 255) >= bound)
                    self.assertEqual(w, minimal)

    def test_core_writes_the_target_clamped_to_range_never_raised_to_the_floor(self):
        for seed in range(200):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="xe") as root, \
                    tempfile.TemporaryDirectory(prefix="xec") as tmp:
                dev = make_tree(root)
                core = Core(write_config(tmp, ["xe-b70/fan"], {"xe-b70/fan": 0}))  # ask for less than the floor
                core.plugins["xe-b70"] = XeB70Plugin(root=root, run=lambda argv: 0)
                for _ in range(12):
                    pkg, vram = rng.randint(20, 98), rng.randint(20, 98)
                    write_file(dev, "temp2_input", pkg * 1000)
                    write_file(dev, "temp3_input", vram * 1000)
                    core.tick()
                    self.assertEqual(core.floors["xe-b70/fan"], factory_floor(max(pkg, vram)))
                    self.assertEqual(read_file(dev, "pwm1_enable"), "1")
                    # the target 0 is clamped to the actuator range 0..255 and never raised to the factory floor
                    self.assertEqual(int(read_file(dev, "pwm1")), min(max(0, 0), 255))

    def test_core_tests_use_private_plugins_dir(self):
        seen = []
        real_init = Core.__init__

        def spy(obj, config_path, *args, **kwargs):
            with open(config_path) as f:
                seen.append(os.path.realpath(json.load(f).get("plugins_dir", PLUGINS_DIR)))
            return real_init(obj, config_path, *args, **kwargs)

        with mock.patch.object(Core, "__init__", spy):
            for name in unittest.TestLoader().getTestCaseNames(XeB70Tests):
                if name != "test_core_tests_use_private_plugins_dir":
                    XeB70Tests(name).run(unittest.TestResult())
        self.assertTrue(seen, "no Core was built, so the guard is vacuous")
        self.assertNotIn(os.path.realpath(PLUGINS_DIR), seen)


if __name__ == "__main__":
    unittest.main()
