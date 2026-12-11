"""nvml_fan tests: fakes only, no real NVML and no systemd."""
import ctypes
import json
import math
import os
import random
import shutil
import tempfile
import unittest
from fractions import Fraction
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.nvml_fan import NvmlFanPlugin
from userspace.boardctl.plugins import nvml_fan as fan_mod

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BLACKWELL = "GPU-3e3d4d5f-96df-5440-d10d-92e8d160445c"
ADA = "GPU-f7d122fd-87e6-685d-cc1a-0bea2b70b169"
UUID = {"blackwell_fan": BLACKWELL, "ada_fan": ADA}
TEMP_KEY = {"blackwell_fan": "blackwell_temp", "ada_fan": "ada_temp"}
# Independent expected values (temp C, floor pct), worked by hand from the service curves.
EXPECTED = {
    "blackwell_fan": [(35, 30), (40, 30), (42, 32), (45, 35), (50, 40), (55, 48), (60, 55), (62, 61),
                      (65, 70), (70, 85), (75, 100), (80, 100)],
    "ada_fan": [(35, 30), (40, 30), (45, 39), (50, 48), (55, 57), (60, 65), (62, 69), (65, 74),
                (67, 79), (70, 85), (72, 91), (75, 100), (90, 100)],
}
CURVES = {
    "blackwell_fan": ((40, 30), (50, 40), (60, 55), (65, 70), (70, 85), (75, 100)),
    "ada_fan": ((40, 30), (50, 48), (60, 65), (65, 74), (70, 85), (75, 100)),
}


def curve_floor(curve, temp):
    """Test-side reference for the fuzz: exact interpolation, rounded up."""
    if temp <= curve[0][0]:
        return curve[0][1]
    if temp >= curve[-1][0]:
        return curve[-1][1]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= temp <= x1:
            return math.ceil(y0 + Fraction(y1 - y0, x1 - x0) * (temp - x0))


class FakeNvml:
    """Stands in for the NVML wrapper. A table value that is an exception is raised instead."""

    def __init__(self, temps, fans, bounds=None, rpms=None):
        self.temps, self.fans = dict(temps), dict(fans)
        self.rpms = dict(rpms) if rpms is not None else {BLACKWELL: 4123, ADA: 1800}
        self.bounds = dict(bounds) if bounds is not None else {BLACKWELL: (30, 100), ADA: (30, 100)}
        self.sets, self.defaults = [], []
        self.set_rc = self.default_rc = 0

    @staticmethod
    def _get(table, uuid):
        value = table[uuid]
        if isinstance(value, BaseException):
            raise value
        return value

    def temperature(self, uuid):
        return self._get(self.temps, uuid)

    def fan_speed(self, uuid):
        return self._get(self.fans, uuid)

    def fan_speed_rpm(self, uuid):
        return self._get(self.rpms, uuid)

    def min_max_fan_speed(self, uuid):
        return self._get(self.bounds, uuid)

    def set_fan_speed(self, uuid, pct):
        self.sets.append((uuid, pct))
        return self.set_rc

    def set_default_fan_speed(self, uuid):
        self.defaults.append(uuid)
        return self.default_rc


def plugin_for(nvml, active=()):
    return NvmlFanPlugin(nvml=nvml, service_active=lambda unit: unit in active)


def private_plugins(parent, *names):
    """A plugins_dir holding copies of only the named plugin directories, never the real one."""
    dest = os.path.join(parent, "plugins")
    for name in names:
        shutil.copytree(os.path.join(PLUGINS_DIR, name), os.path.join(dest, name),
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp, "nvml_fan"), "journal": os.path.join(tmp, "journal.jsonl"),
           "socket": os.path.join(tmp, "boardctl.sock"), "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


class NvmlFanTests(unittest.TestCase):
    def test_floor_matches_service_curves(self):
        plugin = plugin_for(FakeNvml({}, {}))
        for aid, cases in EXPECTED.items():
            for temp, want in cases:
                with self.subTest(card=aid, temp=temp):
                    self.assertEqual(plugin.floor(aid, {f"nvml-fan/{TEMP_KEY[aid]}": temp}), want)

    def test_floor_none_without_temp(self):
        plugin = plugin_for(FakeNvml({}, {}))
        for aid in EXPECTED:
            self.assertIsNone(plugin.floor(aid, {}))
            self.assertIsNone(plugin.floor(aid, {f"nvml-fan/{TEMP_KEY[aid]}": None}))

    def test_claim_refused_while_service_active(self):
        with self.assertRaises(OwnerActive):
            plugin_for(FakeNvml({}, {}), ("rtx-fan-curve.service",)).claim("blackwell_fan")
        with self.assertRaisesRegex(RuntimeError, "rtx-fan-curve.service"):
            plugin_for(FakeNvml({}, {}), ("rtx-fan-curve.service",)).claim("blackwell_fan")
        with self.assertRaisesRegex(RuntimeError, "ada-fan-curve.service"):
            plugin_for(FakeNvml({}, {}), ("ada-fan-curve.service",)).claim("ada_fan")
        plugin_for(FakeNvml({}, {}), ("rtx-fan-curve.service",)).claim("ada_fan")  # its own unit is down

    def test_actuator_takes_the_bounds_nvml_states(self):
        nvml = FakeNvml({}, {}, bounds={BLACKWELL: (25, 100), ADA: (25, 100)})
        found = {a.id: (a.min, a.max) for a in plugin_for(nvml).actuators()}
        self.assertEqual(found, {"blackwell_fan": (25, 100), "ada_fan": (25, 100)})

    def test_failed_bounds_call_lists_no_actuator_for_that_card(self):
        gone = RuntimeError("nvmlDeviceGetMinMaxFanSpeed rc=3")
        nvml = FakeNvml({}, {}, bounds={BLACKWELL: gone, ADA: (25, 100)})
        self.assertEqual([a.id for a in plugin_for(nvml).actuators()], ["ada_fan"])

    def test_a_card_whose_bounds_fail_at_start_gets_its_actuator_once_the_call_succeeds(self):
        """A failed bounds call lists no actuator, so a managed fan is missing; the core re-reads a table that is short of
        a managed key every TABLE_RETRY_S, and the fan comes back once NVML states its range."""
        with tempfile.TemporaryDirectory(prefix="nvml") as tmp:
            core = Core(write_config(tmp, ["nvml-fan/blackwell_fan"]))
            now = [1000.0]
            core.clock = lambda: now[0]
            nvml = FakeNvml({BLACKWELL: 41, ADA: 50}, {BLACKWELL: 30, ADA: 48},
                            bounds={BLACKWELL: RuntimeError("nvmlDeviceGetMinMaxFanSpeed rc=3"), ADA: (30, 100)})
            core.plugins["nvml-fan"] = plugin_for(nvml)
            core._load_acts("nvml-fan")
            core.tick()
            self.assertNotIn("blackwell_fan", core.acts["nvml-fan"])
            nvml.bounds[BLACKWELL] = (30, 100)
            now[0] += 31  # a literal past the core's 30 s table retry, so a change to that constant shows here
            core.tick()
            self.assertIn("blackwell_fan", core.acts["nvml-fan"])
            self.assertEqual((core.acts["nvml-fan"]["blackwell_fan"].min, core.acts["nvml-fan"]["blackwell_fan"].max),
                             (30, 100))

    def test_write_and_release_call_nvml_and_raise_on_rc(self):
        nvml = FakeNvml({}, {})
        plugin = plugin_for(nvml)
        plugin.write("ada_fan", 57)
        plugin.release("blackwell_fan")
        self.assertEqual(nvml.sets, [(ADA, 57)])
        self.assertEqual(nvml.defaults, [BLACKWELL])
        nvml.set_rc = 4
        with self.assertRaisesRegex(RuntimeError, "rc=4"):
            plugin.write("ada_fan", 60)
        nvml.default_rc = 9
        with self.assertRaisesRegex(RuntimeError, "rc=9"):
            plugin.release("blackwell_fan")

    def test_rpm_reading_is_taken_from_nvml(self):
        nvml = FakeNvml({BLACKWELL: 41, ADA: 50}, {BLACKWELL: 30, ADA: 48}, rpms={BLACKWELL: 4123, ADA: 1800})
        readings = plugin_for(nvml).read()
        self.assertEqual(readings["blackwell_fan_rpm"], 4123)
        self.assertEqual(readings["ada_fan_rpm"], 1800)

    def test_failed_rpm_read_is_none_and_other_keys_still_read(self):
        nvml = FakeNvml({BLACKWELL: 41, ADA: 50}, {BLACKWELL: 30, ADA: 48},
                        rpms={BLACKWELL: RuntimeError("nvmlDeviceGetFanSpeedRPM rc=999"), ADA: 1800})
        readings = plugin_for(nvml).read()
        self.assertIsNone(readings["blackwell_fan_rpm"])
        self.assertEqual(readings["ada_fan_rpm"], 1800)
        self.assertEqual(readings["blackwell_fan"], 30)
        self.assertEqual(readings["blackwell_temp"], 41)

    def test_fan_speed_rpm_passes_version_and_fan_and_returns_speed(self):
        class Lib:
            def __init__(self):
                self.seen = None

            def nvmlDeviceGetHandleByUUID(self, uuid, handle):
                return 0

            def nvmlDeviceGetFanSpeedRPM(self, handle, info):
                self.seen = info
                info.speed = 5000
                return 0

        lib = Lib()
        api = fan_mod._CtypesNvml()
        api._lib = lib
        with mock.patch.object(fan_mod.ctypes, "byref", side_effect=lambda obj: obj):
            self.assertEqual(api.fan_speed_rpm(BLACKWELL), 5000)
        self.assertEqual(lib.seen.version, ctypes.sizeof(fan_mod._FanSpeedInfo) | (1 << 24))
        self.assertEqual(lib.seen.fan, 0)

    def test_fan_speed_rpm_raises_on_nonzero_rc(self):
        class Lib:
            def nvmlDeviceGetHandleByUUID(self, uuid, handle):
                return 0

            def nvmlDeviceGetFanSpeedRPM(self, handle, info):
                return 3

        api = fan_mod._CtypesNvml()
        api._lib = Lib()
        with self.assertRaisesRegex(RuntimeError, "rc=3"):
            api.fan_speed_rpm(BLACKWELL)

    def test_missing_library_reads_none_and_does_not_raise(self):
        none = {"blackwell_temp": None, "ada_temp": None, "blackwell_fan": None, "ada_fan": None,
                "blackwell_fan_rpm": None, "ada_fan_rpm": None}
        gone = OSError("no libnvidia-ml.so.1")
        self.assertEqual(plugin_for(FakeNvml({BLACKWELL: gone, ADA: gone}, {BLACKWELL: gone, ADA: gone},
                                             rpms={BLACKWELL: gone, ADA: gone})).read(), none)
        with mock.patch("ctypes.CDLL", side_effect=OSError("libnvidia-ml.so.1: cannot open")):
            self.assertEqual(NvmlFanPlugin().read(), none)  # the real default wrapper, library absent
        partial = FakeNvml({BLACKWELL: 41, ADA: RuntimeError("rc=999")}, {BLACKWELL: 33, ADA: 48})
        self.assertEqual(plugin_for(partial).read(),
                         {"blackwell_temp": 41, "ada_temp": None, "blackwell_fan": 33, "ada_fan": 48,
                          "blackwell_fan_rpm": 4123, "ada_fan_rpm": 1800})

    def test_runs_under_core_with_empty_manage(self):
        with tempfile.TemporaryDirectory(prefix="nvml") as tmp:
            core = Core(write_config(tmp, []))
            nvml = FakeNvml({BLACKWELL: 41, ADA: 50}, {BLACKWELL: 30, ADA: 48})
            core.plugins["nvml-fan"] = plugin_for(nvml)
            core._load_acts("nvml-fan")  # the table was read at Core init, from the real NVML wrapper: read it again
            core.tick()
            status, actuators = core.status(), core.listing()["actuators"]
        self.assertEqual(status["plugins"]["nvml-fan"]["state"], "running")
        self.assertEqual(status["claims"], {})
        self.assertEqual(actuators["nvml-fan/blackwell_fan"]["floor"], 31)
        self.assertEqual(actuators["nvml-fan/ada_fan"]["floor"], 48)
        self.assertEqual(nvml.sets + nvml.defaults, [])

    def test_owner_refusal_keeps_the_other_card_fan_claimed(self):
        active = {"rtx-fan-curve.service"}
        nvml = FakeNvml({BLACKWELL: 60, ADA: 60}, {BLACKWELL: 50, ADA: 50})
        with tempfile.TemporaryDirectory(prefix="nvmlfan") as tmp:
            core = Core(write_config(tmp, ["nvml-fan/blackwell_fan", "nvml-fan/ada_fan"]))
            core.plugins["nvml-fan"] = NvmlFanPlugin(nvml=nvml, service_active=lambda unit: unit in active)
            core.tick()
            core.tick()
            self.assertEqual(set(core.claims), {"nvml-fan/ada_fan"})  # the refused card waits; the other keeps its fan
            self.assertEqual(core.status()["plugins"]["nvml-fan"]["state"], "running")
            active.clear()
            core.tick()
            self.assertEqual(set(core.claims), {"nvml-fan/blackwell_fan", "nvml-fan/ada_fan"})

    def test_core_writes_the_target_clamped_to_range_never_raised_to_the_floor(self):
        for seed in range(200):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="nvml") as tmp:
                nvml = FakeNvml({}, {BLACKWELL: 30, ADA: 30})
                targets = {"nvml-fan/blackwell_fan": 0, "nvml-fan/ada_fan": 0}  # ask for less than the floor
                core = Core(write_config(tmp, ["nvml-fan/blackwell_fan", "nvml-fan/ada_fan"], targets))
                core.plugins["nvml-fan"] = plugin_for(nvml)
                for _ in range(12):
                    temps = {"blackwell_fan": rng.randint(20, 98), "ada_fan": rng.randint(20, 98)}
                    nvml.temps = {BLACKWELL: temps["blackwell_fan"], ADA: temps["ada_fan"]}
                    before = len(nvml.sets)
                    core.tick()
                    for aid in UUID:  # the stock curve computed for this tick's temperatures
                        self.assertEqual(core.floors[f"nvml-fan/{aid}"], curve_floor(CURVES[aid], temps[aid]))
                    for uuid, pct in nvml.sets[before:]:
                        # the target 0 is clamped to the actuator range the fake states, never raised to the curve floor
                        lo, hi = nvml.bounds[uuid]
                        self.assertEqual(pct, min(max(0, lo), hi))
                self.assertTrue(nvml.sets)

    def test_core_tests_use_private_plugins_dir(self):
        seen = []
        real_init = Core.__init__

        def spy(obj, config_path, *args, **kwargs):
            with open(config_path) as f:
                seen.append(os.path.realpath(json.load(f).get("plugins_dir", PLUGINS_DIR)))
            return real_init(obj, config_path, *args, **kwargs)

        with mock.patch.object(Core, "__init__", spy):
            for name in unittest.TestLoader().getTestCaseNames(NvmlFanTests):
                if name != "test_core_tests_use_private_plugins_dir":
                    NvmlFanTests(name).run(unittest.TestResult())
        self.assertTrue(seen, "no Core was built, so the guard is vacuous")
        self.assertNotIn(os.path.realpath(PLUGINS_DIR), seen)


class ServiceTimeoutTests(unittest.TestCase):
    def test_service_active_passes_the_timeout(self):
        with mock.patch.object(fan_mod.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(fan_mod._service_active("unit.service"))
        self.assertEqual(run.call_args.kwargs["timeout"], fan_mod.SERVICE_TIMEOUT_S)

    def test_service_active_reads_a_timeout_as_active(self):
        with mock.patch.object(fan_mod.subprocess, "run", side_effect=fan_mod.subprocess.TimeoutExpired("systemctl", 5)):
            self.assertTrue(fan_mod._service_active("unit.service"))


if __name__ == "__main__":
    unittest.main()
