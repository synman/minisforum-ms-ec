"""Tests for the hwmon-ro plugin, the boardctl CLI and the core/API round trip."""
import builtins
import contextlib
import errno
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl import api, cli, core
from userspace.boardctl.plugins.hwmon_ro import INPUT, HwmonRoPlugin

REAL_OPEN = builtins.open
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
FAKE_PLUGIN = '''from userspace.boardctl.plugin import Actuator, Plugin


class Fake(Plugin):
    name = "fake"
    default_enabled = True

    def actuators(self):
        return [Actuator("pwm1", "pwm", 0, 255, "full")]

    def floor(self, actuator_id, readings):
        return 100


PLUGIN = Fake()
'''


def private_plugins(parent, *names):
    """A plugins_dir holding copies of only the named plugin directories, never the real one."""
    dest = os.path.join(parent, "plugins")
    for name in names:
        shutil.copytree(os.path.join(PLUGINS_DIR, name), os.path.join(dest, name),
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


class _Unreadable:
    """Opens fine, then raises ENODATA on read, as iwlwifi does."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))


class HwmonRoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.hw = os.path.join(self.root, "sys/class/hwmon")
        self.th = os.path.join(self.root, "sys/class/thermal")
        devices = os.path.join(self.root, "devices")

        def device(name):
            os.makedirs(os.path.join(devices, name), exist_ok=True)
            return os.path.join(devices, name)

        def hwmon(n, name, link=None):
            d = os.path.join(self.hw, f"hwmon{n}")
            _write(os.path.join(d, "name"), name + "\n")
            if link:
                os.symlink(device(link), os.path.join(d, "device"))
            return d

        cpu = hwmon(0, "coretemp", "0000:00:1f.6")
        _write(os.path.join(cpu, "temp1_input"), "45000\n")
        _write(os.path.join(cpu, "temp2_input"), "47000\n")
        _write(os.path.join(cpu, "fan1_input"), "1200\n")
        nvme = hwmon(1, "nvme")
        _write(os.path.join(nvme, "temp1_input"), "38000\n")
        _write(os.path.join(nvme, "temp2_input"), "n/a\n")
        _write(os.path.join(nvme, "in0_input"), "1100\n")
        xe = hwmon(2, "xe", "0000:03:00.0")
        _write(os.path.join(xe, "power1_input"), "12000000\n")
        _write(os.path.join(xe, "freq1_input"), "2400000000\n")
        _write(os.path.join(xe, "pwm1"), "128\n")
        _write(os.path.join(xe, "pwm1_auto_point1_temp"), "60000\n")
        wifi = hwmon(3, "iwlwifi", "0000:00:14.3")
        _write(os.path.join(wifi, "temp1_input"), "40000\n")
        for n, kind, temp in ((0, "x86_pkg_temp", "48000"), (1, "acpitz", "41000")):
            zone = os.path.join(self.th, f"thermal_zone{n}")
            _write(os.path.join(zone, "type"), kind + "\n")
            _write(os.path.join(zone, "temp"), temp + "\n")

    def read(self):
        return HwmonRoPlugin(root=self.root).read()

    def record_opens(self):
        opened = []
        real = builtins.open

        def recorder(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            return real(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=recorder):
            self.read()
        return opened

    def test_keys_use_name_and_device(self):
        got = self.read()
        for key in ("coretemp.0000:00:1f.6.temp1", "coretemp.0000:00:1f.6.fan1",
                    "nvme.virtual.temp1", "nvme.virtual.in0", "xe.0000:03:00.0.power1",
                    "iwlwifi.0000:00:14.3.temp1",
                    "thermal.x86_pkg_temp.thermal_zone0", "thermal.acpitz.thermal_zone1"):
            self.assertIn(key, got)
        self.assertNotIn("coretemp.virtual.temp1", got)

    def test_units_converted(self):
        got = self.read()
        self.assertAlmostEqual(got["coretemp.0000:00:1f.6.temp1"], 45.0)
        self.assertEqual(got["coretemp.0000:00:1f.6.fan1"], 1200)
        self.assertAlmostEqual(got["nvme.virtual.in0"], 1.1)
        self.assertAlmostEqual(got["xe.0000:03:00.0.power1"], 12.0)
        self.assertAlmostEqual(got["xe.0000:03:00.0.freq1"], 2400.0)
        self.assertAlmostEqual(got["thermal.x86_pkg_temp.thermal_zone0"], 48.0)

    def test_unreadable_file_is_none(self):
        real = builtins.open

        def opener(path, *args, **kwargs):
            if str(path).endswith(os.path.join("hwmon3", "temp1_input")):
                return _Unreadable()
            return real(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=opener):
            got = self.read()
        self.assertIsNone(got["iwlwifi.0000:00:14.3.temp1"])
        self.assertIsNone(got["nvme.virtual.temp2"])
        self.assertAlmostEqual(got["nvme.virtual.temp1"], 38.0)

    def test_never_opens_non_input_attributes(self):
        opened = self.record_opens()
        self.assertTrue(opened)
        for path, _mode in opened:
            base = os.path.basename(path)
            self.assertTrue(INPUT.match(base) or base in ("name", "temp", "type"), path)
        self.assertFalse(any("pwm1_auto_point" in path for path, _ in opened))

    def test_never_writes(self):
        opened = self.record_opens()
        self.assertTrue(opened)
        self.assertTrue(all(mode == "r" for _path, mode in opened), opened)

    def test_runs_under_core(self):
        cfg_path = os.path.join(self.root, "config.json")
        _write(cfg_path, json.dumps({
            "plugins_dir": private_plugins(self.root, "hwmon_ro"),
            "socket": os.path.join(self.root, "b.sock"),
            "journal": os.path.join(self.root, "journal.jsonl"),
        }))
        status = core.Core(cfg_path).status()
        self.assertEqual(status["plugins"]["hwmon-ro"]["state"], "running")
        self.assertEqual(status["claims"], {})
        self.assertIsNone(status["config_error"])

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_roundtrip(self):
        _write(os.path.join(self.root, "fakeplugins", "fake", "__init__.py"), FAKE_PLUGIN)
        sock = os.path.join(self.root, "b.sock")
        cfg_path = os.path.join(self.root, "fake-config.json")
        _write(cfg_path, json.dumps({
            "plugins_dir": os.path.join(self.root, "fakeplugins"),
            "socket": sock,
            "journal": os.path.join(self.root, "journal2.jsonl"),
            "manage": ["fake/pwm1"],
        }))
        c = core.Core(cfg_path)
        c.tick()
        server = api.serve(c, may_write=lambda uid, gid: True)
        try:
            code, out, _ = self.run_cli("--socket", sock, "status")
            self.assertEqual(code, 0)
            self.assertIn("plugin fake: running", out)
            code, out, _ = self.run_cli("--socket", sock, "list")
            self.assertEqual(code, 0)
            self.assertIn("fake/pwm1 none 100 fake", out)
            code, out, _ = self.run_cli("--socket", sock, "get", "fake/pwm1")
            self.assertEqual(code, 0)
            self.assertIn("fake/pwm1 none 100 fake", out)
            code, _, err = self.run_cli("--socket", sock, "set", "fake/pwm1", "50")
            self.assertEqual(code, 1)
            self.assertIn("below the factory floor 100", err)
            code, _, _ = self.run_cli("--socket", sock, "set", "fake/pwm1", "150")
            self.assertEqual(code, 0)
            missing = os.path.join(self.root, "none.sock")
            code, _, err = self.run_cli("--socket", missing, "status")
            self.assertEqual(code, 2)
            self.assertIn(missing, err)
        finally:
            api.close(server)
            c.shutdown()

    def test_core_tests_use_private_plugins_dir(self):
        seen = []
        real_init = core.Core.__init__

        def spy(obj, config_path, *args, **kwargs):
            with open(config_path) as f:
                seen.append(os.path.realpath(json.load(f).get("plugins_dir", PLUGINS_DIR)))
            return real_init(obj, config_path, *args, **kwargs)

        with mock.patch.object(core.Core, "__init__", spy):
            for name in unittest.TestLoader().getTestCaseNames(HwmonRoTests):
                if name != "test_core_tests_use_private_plugins_dir":
                    HwmonRoTests(name).run(unittest.TestResult())
        self.assertTrue(seen, "no Core was built, so the guard is vacuous")
        self.assertNotIn(os.path.realpath(PLUGINS_DIR), seen)


if __name__ == "__main__":
    unittest.main()
