"""Tests for the nvbios plugin: actuators, boot no-write, refusals (a) to (f), atomic rewrite, swap conf, result handling,
rollback and reload, and a seeded fuzz over sets, holders, results and restarts (V1, V2, V4, V5)."""
import datetime
import inspect
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.plugin import Refused
from userspace.boardctl.plugins import nvbios
from userspace.boardctl.plugins.nvbios import ADDRESSES, PLUGIN, NvbiosPlugin, _ms_ec_cpu_c, _pairs
from userspace.boardctl.seed_parts import in_parts

# Names from the live library listing (nvbios-facts.txt); the sizes are the live ones per family.
LIB_NAMES = [
    "gpu0-100w.bin", "gpu0-120w.bin", "gpu0-80w.bin", "gpu0-90w.bin", "gpu0-bw-100cap.bin",
    "gpu0-bw-100cap-fan10000.bin", "gpu0-bw-100cap-fan7600.bin", "gpu0-bw-100cap-fan9000.bin",
    "gpu0-bw-105cap.bin", "gpu0-bw-110cap.bin", "gpu0-bw-70cap.bin", "gpu0-bw-80cap.bin",
    "gpu0-bw-90cap.bin", "gpu0-bw-95cap.bin",
    "gpu1-ada-100w-def75-fan8000.bin", "gpu1-ada-100w-def80-fan8000.bin", "gpu1-ada-100w-def90.bin",
    "gpu1-ada-100w-def90-fan8000.bin", "gpu1-ada-100w-def90-fan9000.bin", "gpu1-ada-60cap-fan8000.bin",
    "gpu1-ada-65cap-fan8000.bin", "gpu1-ada-70cap-fan8000.bin", "gpu1-ada-75cap-fan8000.bin",
    "gpu1-ada-80cap-fan8000.bin", "gpu1-ada-85cap-fan8000.bin", "gpu1-ada-stock-fan8000.bin",
]
BW_SIZE = 1966080
ADA_SIZE = 560640

# The live override file (nvbios-facts.txt): Blackwell gpu0-bw-110cap.bin, Ada gpu1-ada-85cap-fan8000.bin.
OVERRIDE_TEXT = (
    "# Power mod persist at boot: 120 W VBIOS payload for the RTX PRO 4000 at 0000:02:00.0.\n"
    "# Only the patched module reads these keys; the stock module ignores them.\n"
    'options nvidia NVreg_RegistryDwordsPerDevice="pci=0000:02:00.0;RmLinuxVbiosOverride=2;'
    "RmLinuxVbiosOverrideSize=1966080;pci=0000:03:00.0;RmLinuxVbiosOverride=2;RmLinuxVbiosOverrideSize=560640\"\n"
    'options nvidia NVreg_RegistryBinaryFilePerDevice="pci=0000:02:00.0;'
    "RmLinuxVbiosOverrideImage=615.71.10/vbios-override/gpu0-bw-110cap.bin;pci=0000:03:00.0;"
    'RmLinuxVbiosOverrideImage=615.71.10/vbios-override/gpu1-ada-85cap-fan8000.bin"\n'
    "# 2026-12-01 21:2x EST operator 'keep 85w profile loaded but lock watts at 80': Ada gpu1-ada-85cap-fan8000.bin.\n"
)

# The live base conf (nvbios-facts.txt).
BASE_CONF_TEXT = (
    "GPU_INDEX=0\n"
    "POWER_LIMIT_W=110\n"
    "MEM_OFFSET=4199\n"
    "GFX_OFFSET=180\n"
    'STOP_CONTAINERS="qwen38-27b-rtx"\n'
    'STOP_SERVICES="rtx-fan-curve.service ada-fan-curve.service nvidia-persistenced.service btop-console.service"\n'
    'HEALTH_CONTAINER="qwen38-27b-rtx"\n'
    'KILL_COMMS="btop nvtop"\n'
    "LOG=/var/log/rtx-power.log\n"
)

# The last live swap lines (nvbios-facts.txt), all before the fixture clock.
LOG_TEXT = (
    "2026-11-28T03:53:28-05:00 swap: SWAP-OK\n"
    "2026-12-01T21:27:48-05:00 swap: SWAP-ABORTED\n"
    "2026-12-01T21:29:00-05:00 swap: SWAP-OK\n"
)
RESULTS = ["SWAP-OK", "SWAP-NOT-LIVE", "SWAP-ROLLED-BACK", "SWAP-ABORTED"]
EST = datetime.timezone(datetime.timedelta(hours=-5))


class Clock:
    """Each call returns the current time. Ticking clocks advance one minute per call, so every swap start is later
    than the last; the fuzz uses a still clock and advances it once per action instead."""

    def __init__(self, ticking=True):
        self.t = datetime.datetime(2026, 12, 4, 10, 0, tzinfo=EST)
        self.ticking = ticking

    def __call__(self):
        now = self.t
        if self.ticking:
            self.t += datetime.timedelta(minutes=1)
        return now


class Rig:
    def __init__(self, test, ticking=True):
        self.dir = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.dir, True)
        self.lib = os.path.join(self.dir, "lib") + "/"
        os.makedirs(self.lib)
        for name in LIB_NAMES:
            with open(os.path.join(self.lib, name), "wb") as f:
                f.truncate(BW_SIZE if name.startswith("gpu0") else ADA_SIZE)
        self.override = os.path.join(self.dir, "modprobe", "nvidia-vbios-override.conf")
        self._write(self.override, OVERRIDE_TEXT)
        self.base = os.path.join(self.dir, "rtx-power.conf")
        self._write(self.base, BASE_CONF_TEXT)
        self.log = os.path.join(self.dir, "rtx-power.log")
        self._write(self.log, LOG_TEXT)
        self.backups = os.path.join(self.dir, "backups")
        self.state = os.path.join(self.dir, "state", "state.json")
        self.swap_conf = os.path.join(self.dir, "state", "swap.conf")
        self.clock = Clock(ticking)
        self.runs = []
        self.holders = []
        self.fail_runner = False
        self.cpu_c = 50.0  # an Exception instance here makes the CPU reading fail
        self.nvml = FakeNvml()

    @staticmethod
    def _write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as f:
            f.write(text)

    def read(self, path):
        with open(path, newline="") as f:
            return f.read()

    def runner(self, argv):
        if self.fail_runner:
            raise RuntimeError("systemd-run refused")
        self.runs.append(argv)

    def read_cpu(self):
        if isinstance(self.cpu_c, Exception):
            raise self.cpu_c
        return self.cpu_c

    def make(self):
        plugin = NvbiosPlugin(nvml=self.nvml, holders=lambda: self.holders, runner=self.runner, clock=self.clock,
                              cpu_temp=lambda: self.read_cpu())
        plugin.configure(lib_dir=self.lib, override=self.override, backup_dir=self.backups, log=self.log,
                         state=self.state, swap_conf=self.swap_conf, base_conf=self.base,
                         swap_script="/opt/swap-live.sh")
        return plugin

    def state_doc(self):
        if not os.path.exists(self.state):
            return {"swap": None, "faulted": {}}
        with open(self.state) as f:
            return json.load(f)

    def expire(self):
        """Move the clock past the swap deadline: 211 s after the pending swap's start."""
        started = datetime.datetime.fromisoformat(self.state_doc()["swap"]["started"])
        self.clock.t = started + datetime.timedelta(seconds=211)

    def result(self, text):
        """Append a swap result line 30 s after the pending swap's recorded start."""
        started = datetime.datetime.fromisoformat(self.state_doc()["swap"]["started"])
        stamp = (started + datetime.timedelta(seconds=30)).isoformat()
        with open(self.log, "a") as f:
            f.write(f"{stamp} swap: {text}\n")


class FakeNvml:
    def power_max_limit_w(self, addr):
        return 110.0



class NvbiosTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.plugin = self.rig.make()

    def names(self, card):
        return self.plugin._names(card)

    def assert_untouched(self, before):
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertFalse(os.path.isdir(self.rig.backups))
        self.assertEqual(self.rig.runs, [])

    def test_actuators_are_indexes_with_handback_and_firmware(self):
        acts = {a.id: a for a in self.plugin.actuators()}
        self.assertEqual(set(acts), {"blackwell_vbios_image", "ada_vbios_image"})
        bw = acts["blackwell_vbios_image"]
        self.assertEqual((bw.unit, bw.min, bw.max, bw.safe, bw.untargeted),
                         ("index", 0, len(self.names("blackwell")) - 1, "handback", "firmware"))

    def test_boot_read_writes_nothing_and_loaded_is_the_file_target(self):
        before = self.rig.read(self.rig.override)
        reading = self.plugin.read()
        self.assertEqual(reading["blackwell.loaded_index"], self.names("blackwell").index("gpu0-bw-110cap.bin"))
        self.assertEqual(reading["blackwell.loaded_index"], reading["blackwell.target_index"])
        self.assertEqual(reading["ada.loaded_index"], reading["ada.target_index"])
        self.assertEqual((reading["blackwell.pending"], reading["ada.pending"], reading["ada.faulted"]), (0, 0, 0))
        self.assertEqual(reading["blackwell.power_max_limit_w"], 110.0)
        self.assertFalse(os.path.exists(self.rig.state))
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertEqual(self.rig.runs, [])

    def test_release_writes_nothing(self):
        before = self.rig.read(self.rig.override)
        self.assertIsNone(self.plugin.release("ada_vbios_image"))
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertFalse(os.path.exists(self.rig.state))

    def test_valid_set_backs_up_rewrites_only_this_card_and_starts_swap(self):
        before = self.rig.read(self.rig.override)
        index = self.names("blackwell").index("gpu0-bw-100cap.bin")
        self.assertEqual(self.plugin.set("blackwell", index), "swap started")
        backups = os.listdir(self.rig.backups)
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].startswith("nvidia-vbios-override.conf.pre-nvbios-"))
        self.assertEqual(self.rig.read(os.path.join(self.rig.backups, backups[0])), before)
        # Comments and the Ada fields stay byte-equal; only the Blackwell image name changes.
        self.assertEqual(self.rig.read(self.rig.override), before.replace("gpu0-bw-110cap.bin", "gpu0-bw-100cap.bin"))
        self.assertEqual(self.rig.runs, [["systemd-run", "--unit=nvbios-swap", "--collect", "--property=RuntimeMaxSec=180",
                                          "/opt/swap-live.sh", self.rig.swap_conf]])

    def test_size_follows_the_new_image_and_other_card_is_unchanged(self):
        self.rig._write(os.path.join(self.rig.lib, "gpu1-tiny.bin"), "")
        with open(os.path.join(self.rig.lib, "gpu1-tiny.bin"), "wb") as f:
            f.truncate(777)
        self.plugin.set("ada", self.names("ada").index("gpu1-tiny.bin"))
        pairs = _pairs(self.rig.read(self.rig.override), ADDRESSES)
        self.assertEqual(pairs["ada"], (777, "gpu1-tiny.bin"))
        self.assertEqual(pairs["blackwell"], (BW_SIZE, "gpu0-bw-110cap.bin"))

    def test_swap_conf_stops_no_container_and_adds_boardctl_units(self):
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        lines = self.rig.read(self.rig.swap_conf).splitlines()
        self.assertIn('STOP_CONTAINERS=""', lines)
        self.assertIn('HEALTH_CONTAINER=""', lines)
        self.assertIn('STOP_SERVICES="rtx-fan-curve.service ada-fan-curve.service nvidia-persistenced.service '
                      'btop-console.service boardctl-policy.service boardctl.service"', lines)
        for kept in ("GPU_INDEX=0", "POWER_LIMIT_W=110", "MEM_OFFSET=4199", 'KILL_COMMS="btop nvtop"'):
            self.assertIn(kept, lines)

    def test_refused_index_is_outside_the_list(self):
        before = self.rig.read(self.rig.override)
        count = len(self.names("blackwell"))
        for index in (count, -1, True, "1"):
            with self.subTest(index=index), self.assertRaises(Refused):
                self.plugin.set("blackwell", index)
            self.assert_untouched(before)

    def test_refused_when_the_chosen_file_is_missing(self):
        before = self.rig.read(self.rig.override)
        os.symlink(os.path.join(self.rig.dir, "gone.bin"), os.path.join(self.rig.lib, "gpu0-broken.bin"))
        with self.assertRaises(Refused):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-broken.bin"))
        self.assert_untouched(before)

    def test_refused_while_a_process_holds_a_card(self):
        before = self.rig.read(self.rig.override)
        self.rig.holders = ["4242"]
        with self.assertRaises(Refused):
            self.plugin.set("ada", self.names("ada").index("gpu1-ada-75cap-fan8000.bin"))
        self.assert_untouched(before)

    def test_refused_while_the_other_card_is_pending(self):
        before = self.rig.read(self.rig.override)
        self.rig._write(self.rig.state, json.dumps({"loaded": {"ada": "gpu1-ada-80cap-fan8000.bin"},
                                                    "swap": None, "faulted": {}}))
        with self.assertRaisesRegex(Refused, "ada is pending"):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assert_untouched(before)

    def test_refused_while_a_swap_is_running(self):
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        after_first = self.rig.read(self.rig.override)
        with self.assertRaisesRegex(Refused, "already running"):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-80cap.bin"))
        self.assertEqual(self.rig.read(self.rig.override), after_first)
        self.assertEqual(len(self.rig.runs), 1)

    def test_refused_when_the_cpu_is_at_or_over_the_limit_and_writes_nothing(self):
        before = self.rig.read(self.rig.override)
        for temp in (75.0, 80.0):
            with self.subTest(temp=temp):
                self.rig.cpu_c = temp
                with self.assertRaisesRegex(Refused, "at or over 75 C"):
                    self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
                self.assert_untouched(before)

    def test_set_accepted_just_under_the_cpu_limit(self):
        self.rig.cpu_c = 74.9
        self.assertEqual(self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin")),
                         "swap started")

    def test_refused_when_the_cpu_reading_fails_and_writes_nothing(self):
        before = self.rig.read(self.rig.override)
        self.rig.cpu_c = RuntimeError("no ms_ec device")
        with self.assertRaisesRegex(Refused, "no ms_ec device"):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assert_untouched(before)

    def test_loaded_image_noop_succeeds_even_when_the_cpu_is_hot(self):
        self.rig.cpu_c = 90.0
        self.assertEqual(self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-110cap.bin")),
                         "already loaded")
        self.assertEqual(self.rig.runs, [])

    def test_ms_ec_cpu_c_reads_millidegrees_of_the_ms_ec_device(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "hwmon0"))
        os.makedirs(os.path.join(root, "hwmon1"))
        with open(os.path.join(root, "hwmon0", "name"), "w") as f:
            f.write("acpitz\n")
        with open(os.path.join(root, "hwmon1", "name"), "w") as f:
            f.write("ms_ec\n")
        with open(os.path.join(root, "hwmon1", "temp1_input"), "w") as f:
            f.write("73500\n")
        self.assertEqual(_ms_ec_cpu_c(root), 73.5)

    def test_ms_ec_cpu_c_raises_when_no_ms_ec_device_exists(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "hwmon0"))
        with open(os.path.join(root, "hwmon0", "name"), "w") as f:
            f.write("acpitz\n")
        with self.assertRaises(RuntimeError):
            _ms_ec_cpu_c(root)

    def test_refused_when_the_rewritten_size_does_not_match_its_image(self):
        broken = OVERRIDE_TEXT.replace("RmLinuxVbiosOverrideSize=560640", "RmLinuxVbiosOverrideSize=999")
        self.rig._write(self.rig.override, broken)
        with self.assertRaisesRegex(Refused, "does not match"):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assertEqual(self.rig.read(self.rig.override), broken)
        self.assertFalse(os.path.isdir(self.rig.backups))

    def test_failed_swap_start_restores_the_file_and_raises(self):
        before = self.rig.read(self.rig.override)
        self.rig.fail_runner = True
        with self.assertRaisesRegex(Refused, "did not start"):
            self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertIsNone(self.rig.state_doc()["swap"])

    def test_swap_ok_after_the_start_completes_without_reload(self):
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.rig.result("SWAP-OK")
        reading = self.rig.make().read()
        self.assertEqual(reading["blackwell.loaded_index"], self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assertEqual((reading["blackwell.pending"], reading["blackwell.faulted"]), (0, 0))
        self.assertEqual(len(self.rig.runs), 1)

    def test_a_result_before_the_start_is_no_result(self):
        before = self.rig.read(self.rig.override)
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        early = (datetime.datetime.fromisoformat(self.rig.state_doc()["swap"]["started"])
                 - datetime.timedelta(minutes=1)).isoformat()
        with open(self.rig.log, "a") as f:
            f.write(f"{early} swap: SWAP-OK\n")
        self.rig.expire()
        reading = self.rig.make().read()
        self.assertEqual(reading["blackwell.faulted"], 1)
        self.assertEqual(self.rig.read(self.rig.override), before)

    def test_failed_results_roll_back_and_reload_the_previous_image(self):
        for line in RESULTS[1:] + [None]:
            with self.subTest(result=line):
                rig = Rig(self)
                plugin = rig.make()
                before = rig.read(rig.override)
                plugin.set("blackwell", plugin._names("blackwell").index("gpu0-bw-100cap.bin"))
                rig.result(line)
                if line is None:
                    rig.expire()
                reading = rig.make().read()
                self.assertEqual(rig.read(rig.override), before)
                self.assertEqual(reading["blackwell.faulted"], 1)
                faulted = rig.state_doc()["faulted"]["blackwell"]["reason"]
                if line is None:
                    self.assertIn("no result line", faulted)
                else:
                    self.assertTrue(faulted.endswith(" swap: " + line))
                self.assertEqual(reading["blackwell.loaded_index"], rig.make()._names("blackwell").index("gpu0-bw-110cap.bin"))
                self.assertEqual(len(rig.runs), 2)  # the new image is never retried on its own
                self.assertEqual(rig.state_doc()["swap"]["image"], "gpu0-bw-110cap.bin")
                self.assertTrue(rig.state_doc()["swap"]["reload"])

    def test_reload_result_settles_the_key(self):
        rig = Rig(self)
        plugin = rig.make()
        plugin.set("blackwell", plugin._names("blackwell").index("gpu0-bw-100cap.bin"))
        rig.result("SWAP-NOT-LIVE")
        rig.make().read()
        rig.result("SWAP-OK")
        reading = rig.make().read()
        self.assertEqual(reading["blackwell.loaded_index"], rig.make()._names("blackwell").index("gpu0-bw-110cap.bin"))
        self.assertEqual((reading["blackwell.pending"], reading["blackwell.faulted"]), (0, 1))
        self.assertEqual(len(rig.runs), 2)

    def test_reload_failure_leaves_the_key_faulted_with_its_line(self):
        rig = Rig(self)
        plugin = rig.make()
        plugin.set("blackwell", plugin._names("blackwell").index("gpu0-bw-100cap.bin"))
        rig.result("SWAP-NOT-LIVE")
        rig.make().read()
        rig.result("SWAP-ABORTED")
        reading = rig.make().read()
        self.assertEqual((reading["blackwell.pending"], reading["blackwell.faulted"]), (0, 1))
        self.assertTrue(rig.state_doc()["faulted"]["blackwell"]["reason"].endswith("SWAP-ABORTED"))
        self.assertEqual(len(rig.runs), 2)

    def test_swap_conf_is_refused_without_a_swap_script(self):
        self.plugin.configure(swap_script=None, lib_dir=self.rig.lib, override=self.rig.override,
                              backup_dir=self.rig.backups, state=self.rig.state, base_conf=self.rig.base)
        before = self.rig.read(self.rig.override)
        with self.assertRaisesRegex(Refused, "no swap script"):
            self.plugin.set("blackwell", 0)
        self.assert_untouched(before)

    def test_swap_aborted_with_no_restart_resolves_on_the_next_read(self):
        before = self.rig.read(self.rig.override)
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.rig.result("SWAP-ABORTED")
        reading = self.plugin.read()  # the same instance: no restart
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertTrue(self.rig.state_doc()["faulted"]["blackwell"]["reason"].endswith("SWAP-ABORTED"))
        self.assertEqual(reading["blackwell.faulted"], 1)
        self.assertEqual(len(self.rig.runs), 2)

    def test_missing_result_line_resolves_after_the_limit(self):
        before = self.rig.read(self.rig.override)
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        self.rig.expire()
        self.plugin.read()
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertIn("no result line", self.rig.state_doc()["faulted"]["blackwell"]["reason"])
        self.assertEqual(len(self.rig.runs), 2)

    def test_missing_result_line_before_the_limit_stays_pending(self):
        before = self.rig.read(self.rig.override)
        self.plugin.set("blackwell", self.names("blackwell").index("gpu0-bw-100cap.bin"))
        started = datetime.datetime.fromisoformat(self.rig.state_doc()["swap"]["started"])
        self.rig.clock.t = started + datetime.timedelta(seconds=200)
        reading = self.plugin.read()
        self.assertEqual((reading["blackwell.pending"], reading["blackwell.faulted"]), (1, 0))
        self.assertNotEqual(self.rig.read(self.rig.override), before)  # the new image stays in the file
        self.assertEqual(len(self.rig.runs), 1)
        with self.assertRaisesRegex(Refused, "already running"):
            self.plugin.set("ada", self.names("ada").index("gpu1-ada-75cap-fan8000.bin"))

    def test_repeated_write_of_the_held_image_writes_nothing(self):
        index = self.names("blackwell").index("gpu0-bw-100cap.bin")
        self.plugin.set("blackwell", index)
        self.rig.result("SWAP-OK")
        plugin = self.rig.make()
        plugin.read()
        before = self.rig.read(self.rig.override)
        state_before = self.rig.state_doc()
        self.assertEqual(plugin.write("blackwell_vbios_image", index), "already loaded")
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertEqual(self.rig.state_doc(), state_before)
        self.assertEqual(len(self.rig.runs), 1)

    def test_repeated_writes_across_restarts_start_one_swap(self):
        index = self.names("blackwell").index("gpu0-bw-100cap.bin")
        self.plugin.set("blackwell", index)
        self.rig.result("SWAP-OK")
        for _ in range(3):
            self.rig.make().write("blackwell_vbios_image", index)
        self.assertEqual(len(self.rig.runs), 1)

    def _fault_blackwell(self):
        """Swap the Blackwell card to gpu0-bw-100cap.bin, roll it back on SWAP-NOT-LIVE, and complete the reload."""
        index = self.names("blackwell").index("gpu0-bw-100cap.bin")
        self.plugin.set("blackwell", index)
        self.rig.result("SWAP-NOT-LIVE")
        self.rig.make().read()
        self.rig.result("SWAP-OK")
        return index

    def test_faulted_image_refuses_a_set_until_another_image_is_set(self):
        index = self._fault_blackwell()
        plugin = self.rig.make()
        before = self.rig.read(self.rig.override)
        with self.assertRaisesRegex(Refused, r"gpu0-bw-100cap\.bin faulted .*SWAP-NOT-LIVE.*gpu0-bw-110cap\.bin first"):
            plugin.write("blackwell_vbios_image", index)
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertEqual(len(self.rig.runs), 2)

    def test_shutdown_release_then_restart_then_core_write_is_refused(self):
        index = self._fault_blackwell()
        old = self.rig.make()
        old.read()
        state_before = self.rig.read(self.rig.state)
        old.release("blackwell_vbios_image")  # the shutdown release
        old.release("ada_vbios_image")
        self.assertEqual(self.rig.read(self.rig.state), state_before)
        restarted = self.rig.make()
        before = self.rig.read(self.rig.override)
        with self.assertRaisesRegex(Refused, "faulted"):
            restarted.write("blackwell_vbios_image", index)  # the core's write after the restart
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertEqual(len(self.rig.runs), 2)
        self.assertIn("blackwell", self.rig.state_doc()["faulted"])

    def test_release_writes_nothing_and_clears_no_mark(self):
        self._fault_blackwell()
        plugin = self.rig.make()
        plugin.read()
        state_before = self.rig.read(self.rig.state)
        override_before = self.rig.read(self.rig.override)
        plugin.release("blackwell_vbios_image")
        self.assertEqual(self.rig.read(self.rig.state), state_before)
        self.assertEqual(self.rig.read(self.rig.override), override_before)
        self.assertEqual(self.rig.state_doc()["faulted"]["blackwell"]["image"], "gpu0-bw-100cap.bin")

    def test_set_to_the_loaded_image_clears_the_mark_then_set_runs(self):
        index = self._fault_blackwell()
        plugin = self.rig.make()
        loaded = self.names("blackwell").index("gpu0-bw-110cap.bin")
        self.assertEqual(plugin.set("blackwell", loaded), "already loaded")
        self.assertNotIn("blackwell", self.rig.state_doc()["faulted"])
        self.assertEqual(plugin.set("blackwell", index), "swap started")
        self.assertEqual(len(self.rig.runs), 3)

    def test_set_to_another_image_runs_while_faulted(self):
        index = self.names("blackwell").index("gpu0-bw-100cap.bin")
        self.plugin.set("blackwell", index)
        self.rig.result("SWAP-ROLLED-BACK")
        self.rig.make().read()
        self.rig.result("SWAP-OK")
        plugin = self.rig.make()
        other = self.names("blackwell").index("gpu0-bw-80cap.bin")
        self.assertEqual(plugin.set("blackwell", other), "swap started")
        self.assertEqual(len(self.rig.runs), 3)
        self.assertNotIn("blackwell", self.rig.state_doc()["faulted"])

    def test_actuator_key_reads_the_loaded_index(self):
        reading = self.plugin.read()
        self.assertEqual(reading["blackwell_vbios_image"], self.names("blackwell").index("gpu0-bw-110cap.bin"))
        self.assertEqual(reading["ada_vbios_image"], self.names("ada").index("gpu1-ada-85cap-fan8000.bin"))
        self.rig._write(self.rig.state, json.dumps({"loaded": {"blackwell": "gone.bin"}, "swap": None,
                                                    "faulted": {}}))
        self.assertIsNone(self.rig.make().read()["blackwell_vbios_image"])

    @in_parts(300, 4)
    def test_fuzz_invariants_over_300_seeds(self, seeds):
        totals = {"distinct": 0, "swaps": 0, "held": 0, "faults": 0, "live": 0}
        for seed in seeds:
            with self.subTest(seed=seed):
                for key, value in self._fuzz(seed).items():
                    totals[key] += value
        # Non-vacuity: the run must reach swaps, repeated writes of a held image, faults, and swaps that resolved
        # without a restart.
        for key in ("swaps", "held", "faults", "live"):
            self.assertGreater(totals[key], 0, key)

    def _fuzz(self, seed):
        rnd = random.Random(seed)
        rig = Rig(self, ticking=False)
        plugin = rig.make()
        cards = ("blackwell", "ada")
        core = {c: rnd.randrange(len(plugin._names(c))) for c in cards}  # the core's target per card
        last = {c: None for c in cards}  # the image each card was last asked for
        blocked = {c: None for c in cards}  # the faulted image this run knows of, cleared by an accepted set
        counts = {"distinct": 0, "swaps": 0, "held": 0, "faults": 0, "live": 0}
        pre_set = rig.read(rig.override)

        def settle(read_fn, live):
            """One read on the instance. When it resolves a pending swap, judge the file and the fault marks."""
            nonlocal pre_set
            pending = rig.state_doc()["swap"]
            before = rig.read(rig.override)
            read_fn()
            after = rig.state_doc()["swap"]
            if pending is None or (after is not None and after["started"] == pending["started"]):
                return  # nothing resolved
            if live:
                counts["live"] += 1
            if not pending["reload"]:
                if pending["card"] in rig.state_doc()["faulted"]:
                    self.assertEqual(rig.read(rig.override), pre_set)  # V4: a failed swap ends with the previous file
                else:
                    self.assertEqual(rig.read(rig.override), before)  # a completed swap writes nothing at resolve
            for card in cards:
                fault = rig.state_doc()["faulted"].get(card)
                blocked[card] = fault["image"] if fault else None
                counts["faults"] += 1 if fault else 0

        def request(card, index, via):
            nonlocal pre_set
            settle(plugin.read, live=True)  # a due resolve lands before the request is judged
            names = plugin._names(card)
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(names):
                if names[index] != last[card]:
                    counts["distinct"] += 1  # a distinct requested change; repeats of the same image excluded
                    last[card] = names[index]
                name = names[index]
            else:
                name = None
            before = rig.read(rig.override)
            runs = len(rig.runs)
            try:
                result = via(card, index)
            except Refused:
                self.assertEqual(rig.read(rig.override), before)  # refused before any write
                self.assertEqual(len(rig.runs), runs)
                return None
            # A faulted image is never accepted again until another image of the card has been accepted.
            self.assertNotEqual(name, blocked[card])
            if result == "swap started":
                counts["swaps"] += 1
                self.assertEqual(len(rig.runs), runs + 1)
                self.assertEqual(rig.holders, [])  # V2: no swap while a card has a process
                other = "ada" if card == "blackwell" else "blackwell"
                self.assertEqual(_pairs(before, ADDRESSES)[other],  # V5: the other card is unchanged
                                 _pairs(rig.read(rig.override), ADDRESSES)[other])
                pre_set = before
            else:
                self.assertEqual(result, "already loaded")
                counts["held"] += 1
                self.assertEqual(rig.read(rig.override), before)
                self.assertEqual(len(rig.runs), runs)
            blocked[card] = None  # an accepted set to another image clears this card's mark
            self.assertLessEqual(counts["swaps"], counts["distinct"])  # swaps never exceed distinct changes
            return result

        def via_set(card, index):
            return plugin.set(card, index)

        def via_core(card, index):
            return plugin.write(f"{card}_vbios_image", index)

        for _ in range(14):
            action = rnd.choice(["set", "set", "holder", "result", "read", "tick", "restart", "retarget"])
            if action == "set":
                card = rnd.choice(cards)
                request(card, rnd.randint(-1, len(plugin._names(card))), via_set)
            elif action == "holder":
                rig.holders = rnd.choice([[], ["4242"]])
            elif action == "result":
                if rig.state_doc()["swap"] is not None:
                    rig.result(rnd.choice(["SWAP-OK"] * 3 + RESULTS + [None]))
            elif action == "read":
                settle(plugin.read, live=True)  # a swap can end with no restart
            elif action == "tick":
                rig.clock.t += datetime.timedelta(seconds=rnd.choice([30, 120, 240]))
            elif action == "retarget":
                card = rnd.choice(cards)
                core[card] = rnd.randrange(len(plugin._names(card)))
            else:  # restart: the old run's shutdown releases write nothing, then the new run reads and writes
                for card in cards:
                    state_before = rig.read(rig.state) if os.path.exists(rig.state) else None
                    override_before = rig.read(rig.override)
                    plugin.release(f"{card}_vbios_image")
                    self.assertEqual(rig.read(rig.state) if os.path.exists(rig.state) else None, state_before)
                    self.assertEqual(rig.read(rig.override), override_before)
                plugin = rig.make()
                settle(plugin.read, live=False)
                for card in cards:  # the core writes each claimed target again on every restart
                    request(card, core[card], via_core)
            rig.clock.t += datetime.timedelta(minutes=1)  # each action ends a minute later: swap starts stay distinct
            self._assert_v1(rig)
        return counts

    def _assert_v1(self, rig):
        for _, (size, image) in _pairs(rig.read(rig.override), ADDRESSES).items():
            self.assertEqual(size, os.path.getsize(os.path.join(rig.lib, image)))


class NvbiosGuardTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.plugin = self.rig.make()

    def test_smi_passes_the_timeout(self):
        with mock.patch.object(nvbios.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="")
            nvbios._smi(["--query"])
        self.assertEqual(run.call_args.kwargs["timeout"], nvbios.SMI_TIMEOUT_S)

    def test_set_refused_when_the_holder_check_raises(self):
        before = self.rig.read(self.rig.override)

        def holders_hang():
            raise RuntimeError("nvidia-smi hung")

        self.plugin._holders = holders_hang
        with self.assertRaises(Refused):
            self.plugin.set("blackwell", self.plugin._names("blackwell").index("gpu0-bw-100cap.bin"))
        self.assertEqual(self.rig.read(self.rig.override), before)
        self.assertFalse(os.path.isdir(self.rig.backups))
        self.assertEqual(self.rig.runs, [])


class SectionSchemaTests(unittest.TestCase):
    """The plugins.nvbios section schema file and this module give the same verdict on every case (spec §4.3)."""

    def test_schema_cases_agree_with_this_module(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.schema.json")
        with open(path, encoding="utf-8") as handle:
            section = json.load(handle)
        params = set(inspect.signature(NvbiosPlugin.configure).parameters) - {"self"}
        for case in section["cases"]:
            with self.subTest(name=case["name"]):
                self.assertEqual(set(case["value"].get("paths", {})) <= params, case["ok"])


if __name__ == "__main__":
    unittest.main()
