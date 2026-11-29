"""Tests for the nic plugin: keys and units, device-link filter, unreadable files, allowlisted opens."""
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
from userspace.boardctl.plugins.nic import NicPlugin

REAL_OPEN = builtins.open
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
ALLOWED = (r"sys/class/net/[^/]+/(speed|carrier|operstate|statistics/(rx|tx)_bytes)",)
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.)", re.M)
ANCHOR = "        base = os.path.join(self.root, NET)\n"  # planted probes go in read(), right after this
WRITE_PLANT = '        with open(os.path.join(base, "eth0", "carrier"), "w"):\n            pass\n'
DEV_PLANT = '        _text("/dev/null")\n'


def source():
    with REAL_OPEN(PLUGIN_SRC) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with REAL_OPEN(path, "w") as f:
        f.write(text)


class NicTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.net = os.path.join(self.root, "sys/class/net")
        pci = os.path.join(self.root, "devices/pci0000:00/0000:00:1f.6")
        os.makedirs(pci)
        self.nic("eth0", pci, speed="1000", carrier="1", state="up", rx="12345", tx="678")
        self.nic("enp3s0", pci, speed="-1", carrier="0", state="down", rx="0", tx="0")
        for virtual in ("lo", "br0", "docker0", "veth1a2b"):  # no device link: must be skipped
            write(os.path.join(self.net, virtual, "operstate"), "up\n")
            write(os.path.join(self.net, virtual, "statistics", "rx_bytes"), "9\n")

    def nic(self, name, pci, speed, carrier, state, rx, tx):
        base = os.path.join(self.net, name)
        os.makedirs(base, exist_ok=True)
        os.symlink(pci, os.path.join(base, "device"))
        write(os.path.join(base, "speed"), speed + "\n")
        write(os.path.join(base, "carrier"), carrier + "\n")
        write(os.path.join(base, "operstate"), state + "\n")
        write(os.path.join(base, "statistics", "rx_bytes"), rx + "\n")
        write(os.path.join(base, "statistics", "tx_bytes"), tx + "\n")

    def record_opens(self, plugin=None):
        opened = []
        real = builtins.open

        def recorder(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            if str(path).startswith("/dev"):
                return io.StringIO("")  # a /dev path never reaches a real device node
            return real(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=recorder):
            (plugin or NicPlugin(root=self.root)).read()
        return opened

    def test_keys_and_units(self):
        got = NicPlugin(root=self.root).read()
        self.assertEqual(got["nic.eth0.speed_mbps"], 1000)
        self.assertEqual(got["nic.eth0.carrier"], 1)
        self.assertEqual(got["nic.eth0.up"], 1)
        self.assertEqual(got["nic.eth0.rx_bytes"], 12345)
        self.assertEqual(got["nic.eth0.tx_bytes"], 678)
        self.assertIsNone(got["nic.enp3s0.speed_mbps"])
        self.assertEqual(got["nic.enp3s0.carrier"], 0)
        self.assertEqual(got["nic.enp3s0.up"], 0)

    def test_skips_interfaces_without_device(self):
        got = NicPlugin(root=self.root).read()
        self.assertFalse(any(k.startswith(("nic.lo.", "nic.br0.", "nic.docker0.", "nic.veth1a2b."))
                             for k in got))
        self.assertEqual({k.split(".")[1] for k in got}, {"eth0", "enp3s0"})

    def test_unreadable_file_is_none(self):
        bad = os.path.join(self.net, "eth0", "operstate")
        real = REAL_OPEN

        def opener(path, *args, **kwargs):
            if os.path.abspath(str(path)) == bad:
                raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
            return real(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=opener):
            got = NicPlugin(root=self.root).read()
        self.assertIsNone(got["nic.eth0.up"])
        self.assertEqual(got["nic.eth0.rx_bytes"], 12345)

    def assert_opens_allowed(self, opened):
        self.assertTrue(opened)
        for path, mode in opened:
            rel = os.path.relpath(path, self.root)
            self.assertFalse(path.startswith("/dev"), path)
            self.assertEqual(mode, "r", path)
            self.assertTrue(any(re.fullmatch(p, rel) for p in ALLOWED), rel)

    def planted_opens(self, src):  # the planted module's read(), under the same recorder
        path = os.path.join(self.root, "planted_nic.py")
        write(path, src)
        spec = importlib.util.spec_from_file_location("planted_nic", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return self.record_opens(module.NicPlugin(root=self.root))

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
        plugins = os.path.join(self.root, "plugins", "nic")
        src = source()
        self.assertIn("PLUGIN = NicPlugin()", src)
        write(os.path.join(plugins, "__init__.py"),
              src.replace("PLUGIN = NicPlugin()", f"PLUGIN = NicPlugin(root={self.root!r})"))
        cfg = os.path.join(self.root, "config.json")
        write(cfg, json.dumps({"plugins_dir": os.path.join(self.root, "plugins"),
                               "socket": os.path.join(self.root, "b.sock"),
                               "journal": os.path.join(self.root, "journal.jsonl")}))
        c = core.Core(cfg)
        c.tick()
        status = c.status()
        self.assertEqual(status["plugins"]["nic"]["state"], "running")
        self.assertIsNone(status["plugins"]["nic"]["error"])
        self.assertTrue(any(k.startswith("nic/nic.eth0.") for k in c.readings))
        for value in c.readings.values():
            self.assertTrue(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)))

    def test_never_imports_another_plugin(self):
        src = source()
        self.assertIsNone(FORBIDDEN_IMPORT.search(src))
        self.assertIsNotNone(FORBIDDEN_IMPORT.search(src + "\nfrom ..nic import PLUGIN\n"))


if __name__ == "__main__":
    unittest.main()
