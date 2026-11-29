"""Tests for the watchdog plugin: keys, timeleft presence, unreadable files, allowlisted opens, no /dev."""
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
from userspace.boardctl.plugins.watchdog import WatchdogPlugin

REAL_OPEN = builtins.open
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
ALLOWED = (r"sys/class/watchdog/watchdog\d+/(identity|timeout|timeleft|state)",)
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.)", re.M)
ANCHOR = "        base = os.path.join(self.root, WATCHDOG)\n"  # planted probes go in read(), right after this
WRITE_PLANT = '        with open(os.path.join(base, "watchdog0", "state"), "w"):\n            pass\n'
DEV_PLANT = '        _text("/dev/null")\n'


def source():
    with REAL_OPEN(PLUGIN_SRC) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        wd = os.path.join(self.root, "sys/class/watchdog")
        w0 = os.path.join(wd, "watchdog0")
        write(os.path.join(w0, "identity"), "iTCO_wdt\n")
        write(os.path.join(w0, "timeout"), "30\n")
        write(os.path.join(w0, "timeleft"), "25\n")
        write(os.path.join(w0, "state"), "active\n")
        w1 = os.path.join(wd, "watchdog1")  # identity has spaces; no timeleft file
        write(os.path.join(w1, "identity"), "Intel PCH watchdog\n")
        write(os.path.join(w1, "timeout"), "60\n")
        write(os.path.join(w1, "state"), "inactive\n")
        w2 = os.path.join(wd, "watchdog2")  # no identity file: falls back to the directory name
        write(os.path.join(w2, "timeout"), "45\n")
        write(os.path.join(w2, "state"), "active\n")

    def read(self):
        return WatchdogPlugin(root=self.root).read()

    def record_opens(self, plugin=None):
        opened = []
        real = builtins.open

        def recorder(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            if str(path).startswith("/dev"):
                return io.StringIO("")  # a /dev path never reaches a real device node
            return real(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=recorder):
            (plugin or WatchdogPlugin(root=self.root)).read()
        return opened

    def test_keys_and_units(self):
        got = self.read()
        self.assertEqual(got["watchdog.iTCO_wdt.timeout_s"], 30)
        self.assertEqual(got["watchdog.iTCO_wdt.timeleft_s"], 25)
        self.assertEqual(got["watchdog.iTCO_wdt.active"], 1)
        self.assertEqual(got["watchdog.Intel_PCH_watchdog.timeout_s"], 60)
        self.assertEqual(got["watchdog.Intel_PCH_watchdog.active"], 0)
        self.assertEqual(got["watchdog.watchdog2.timeout_s"], 45)

    def test_timeleft_only_when_present(self):
        got = self.read()
        self.assertIn("watchdog.iTCO_wdt.timeleft_s", got)
        self.assertNotIn("watchdog.Intel_PCH_watchdog.timeleft_s", got)
        self.assertNotIn("watchdog.watchdog2.timeleft_s", got)
        self.assertIn("watchdog.Intel_PCH_watchdog.timeout_s", got)

    def test_unreadable_file_is_none(self):
        bad = os.path.join(self.root, "sys/class/watchdog/watchdog0/state")
        real = REAL_OPEN

        def opener(path, *args, **kwargs):
            if os.path.abspath(str(path)) == bad:
                raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
            return real(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=opener):
            got = self.read()
        self.assertIsNone(got["watchdog.iTCO_wdt.active"])
        self.assertEqual(got["watchdog.iTCO_wdt.timeout_s"], 30)

    def assert_opens_allowed(self, opened):
        self.assertTrue(opened)
        for path, mode in opened:
            rel = os.path.relpath(path, self.root)
            self.assertFalse(path.startswith("/dev"), path)
            self.assertEqual(mode, "r", path)
            self.assertTrue(any(re.fullmatch(p, rel) for p in ALLOWED), rel)

    def planted_opens(self, src):  # the planted module's read(), under the same recorder
        path = os.path.join(self.root, "planted_watchdog.py")
        write(path, src)
        spec = importlib.util.spec_from_file_location("planted_watchdog", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return self.record_opens(module.WatchdogPlugin(root=self.root))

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
        plugins = os.path.join(self.root, "plugins", "watchdog")
        src = source()
        self.assertIn("PLUGIN = WatchdogPlugin()", src)
        write(os.path.join(plugins, "__init__.py"),
              src.replace("PLUGIN = WatchdogPlugin()", f"PLUGIN = WatchdogPlugin(root={self.root!r})"))
        cfg = os.path.join(self.root, "config.json")
        write(cfg, json.dumps({"plugins_dir": os.path.join(self.root, "plugins"),
                               "socket": os.path.join(self.root, "b.sock"),
                               "journal": os.path.join(self.root, "journal.jsonl")}))
        c = core.Core(cfg)
        c.tick()
        status = c.status()
        self.assertEqual(status["plugins"]["watchdog"]["state"], "running")
        self.assertIsNone(status["plugins"]["watchdog"]["error"])
        self.assertTrue(any(k.startswith("watchdog/watchdog.") for k in c.readings))
        for value in c.readings.values():
            self.assertTrue(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)))

    def test_never_imports_another_plugin(self):
        src = source()
        self.assertIsNone(FORBIDDEN_IMPORT.search(src))
        self.assertIsNotNone(FORBIDDEN_IMPORT.search(src + "\nfrom ..nic import PLUGIN\n"))


if __name__ == "__main__":
    unittest.main()
