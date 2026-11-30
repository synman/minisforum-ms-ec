"""xe_b70_power tests: fake sysfs trees only; no real device and no service."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugins import xe_b70_power as xe
from userspace.boardctl.plugins.xe_b70_power import PCI_NAME, XeB70PowerPlugin

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PREFIX = "xe-b70-power/"
KEYS = ["gt_min_mhz", "gt_max_mhz", "power_cap_w"]
MANAGED = [PREFIX + key for key in KEYS]
# Bounds the fake sysfs states; the fuzz checks every journaled write against these.
BOUNDS = {"gt_min_mhz": (400, 2800), "gt_max_mhz": (400, 2800), "power_cap_w": (0, 550)}  # no power1_cap_min: floor 0
REAL_WRITE = xe._write_file


def read_int(path):
    with open(path) as f:
        return int(f.read())


def kernel_pair(real):
    """The xe driver rejects a min above max and a max below min, as the hardware does."""
    def write(path, value):
        name = os.path.basename(path)
        if name in ("min_freq", "max_freq"):
            other = read_int(os.path.join(os.path.dirname(path), "max_freq" if name == "min_freq" else "min_freq"))
            if (name == "min_freq" and value > other) or (name == "max_freq" and value < other):
                raise OSError(22, "EINVAL: min and max cross")
        real(path, value)
    return write


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(str(text))


def build_tree(root):
    """Fake sysfs: the B70 at 0000:89:00.0, and a decoy hwmon named xe_oc that sorts first and must never be read."""
    dev = os.path.join(root, "sys", "bus", "pci", "devices", PCI_NAME)
    card = os.path.join(root, "sys", "class", "drm", "card1")
    os.makedirs(card)
    os.symlink(dev, os.path.join(card, "device"))
    gt = os.path.join(dev, "tile0", "gt0", "freq0")
    for name, text in (("rpn_freq", 400), ("rp0_freq", 2800), ("min_freq", 400), ("max_freq", 2800),
                       ("act_freq", 600), ("cur_freq", 900)):
        put(os.path.join(gt, name), text)
    hw = os.path.join(dev, "hwmon", "hwmon3")
    put(os.path.join(hw, "name"), "xe")
    put(os.path.join(hw, "power1_cap"), 275 * 1000000)
    put(os.path.join(hw, "power1_crit"), 550 * 1000000)
    put(os.path.join(hw, "pwm1"), 128)
    put(os.path.join(hw, "pwm1_auto_point1_pwm"), 40)
    put(os.path.join(dev, "hwmon", "hwmon2", "name"), "xe_oc")
    put(os.path.join(dev, "hwmon", "hwmon2", "power1_crit"), 1)
    return gt, hw


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp), "journal": os.path.join(tmp, "journal.jsonl"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def private_plugins(parent):
    """A plugins_dir holding a copy of only the xe_b70_power directory, never the real one."""
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "xe_b70_power"), os.path.join(dest, "xe_b70_power"),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def journal_writes(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        entries = [json.loads(line) for line in f]
    return [e for e in entries if e["event"] == "write" and e["reason"] == "ok"]


class XeB70PowerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xeb70")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.gt, self.hw = build_tree(self.root)
        self.plugin = XeB70PowerPlugin(root=self.root)

    def value(self, path):
        with open(path) as f:
            return int(f.read())

    def saved(self):
        with open(os.path.join(self.root, "var", "lib", "boardctl", "xe-b70-power-saved.json")) as f:
            return json.load(f)

    def test_bounds_read_live_and_decoy_hwmon_ignored(self):
        put(os.path.join(self.gt, "rpn_freq"), 300)
        put(os.path.join(self.gt, "rp0_freq"), 2600)
        put(os.path.join(self.hw, "power1_crit"), 500 * 1000000)
        acts = {a.id: (a.min, a.max, a.unit) for a in self.plugin.actuators()}
        self.assertEqual(acts, {"gt_min_mhz": (300, 2600, "MHz"), "gt_max_mhz": (300, 2600, "MHz"),
                                "power_cap_w": (0, 500, "W")})

    def test_power_cap_floor_is_the_device_minimum_and_the_setter_takes_40_W(self):
        put(os.path.join(self.hw, "power1_cap_min"), 30 * 1000000)
        acts = {a.id: a for a in self.plugin.actuators()}
        self.assertEqual((acts["power_cap_w"].min, acts["power_cap_w"].max), (30, 550))
        self.plugin.claim("power_cap_w")
        self.plugin.write("power_cap_w", 40)  # the old hardcoded 50 W floor refused 40 W
        self.assertEqual(self.value(os.path.join(self.hw, "power1_cap")), 40 * 1000000)

    def test_no_actuators_without_the_b70(self):
        bare = XeB70PowerPlugin(root=os.path.join(self.root, "absent"))
        self.assertEqual(bare.actuators(), [])
        self.assertIsNone(bare.floor("gt_min_mhz", {"xe-b70-power/gt_min_mhz": 900}))

    def test_floor_is_hardware_minimum_and_none_when_unreadable(self):
        readings = {"xe-b70-power/gt_max_mhz": 900, "xe-b70-power/power_cap_w": 275}
        self.assertEqual(self.plugin.floor("gt_max_mhz", readings), 400)
        self.assertEqual(self.plugin.floor("power_cap_w", readings), 0)
        self.assertIsNone(self.plugin.floor("gt_max_mhz", {"xe-b70-power/gt_max_mhz": None}))

    def test_claim_saves_and_release_restores(self):
        self.plugin.claim("gt_max_mhz")
        self.assertEqual(self.saved(), {"gt_max_mhz": 2800})
        self.plugin.write("gt_max_mhz", 2000)
        self.assertEqual(self.value(os.path.join(self.gt, "max_freq")), 2000)
        self.plugin.release("gt_max_mhz")
        self.assertEqual(self.value(os.path.join(self.gt, "max_freq")), 2800)
        self.assertEqual(self.saved(), {})

    def test_write_moves_partner_instead_of_refusing(self):
        self.plugin.claim("gt_min_mhz")
        self.plugin.claim("gt_max_mhz")
        mn, mx = os.path.join(self.gt, "min_freq"), os.path.join(self.gt, "max_freq")
        self.plugin.write("gt_max_mhz", 1000)  # min 400 stays below it
        self.plugin.write("gt_min_mhz", 1500)  # crosses max 1000: max moves to 1500 first
        self.assertEqual((self.value(mn), self.value(mx)), (1500, 1500))
        self.plugin.write("gt_max_mhz", 300)  # crosses min 1500: min moves to 300 first
        self.assertEqual((self.value(mn), self.value(mx)), (300, 300))

    def test_claim_keeps_prior_across_a_restart(self):
        self.plugin.claim("gt_max_mhz")  # prior 2800
        self.plugin.write("gt_max_mhz", 2000)
        restarted = XeB70PowerPlugin(root=self.root)
        restarted.claim("gt_max_mhz")  # must keep 2800, not save 2000
        restarted.release("gt_max_mhz")
        self.assertEqual(self.value(os.path.join(self.gt, "max_freq")), 2800)

    def test_pair_lowered_and_raised_from_either_start_ends_on_hardware(self):
        patch = mock.patch.object(xe, "_write_file", side_effect=kernel_pair(REAL_WRITE))
        patch.start()
        self.addCleanup(patch.stop)
        keys = [PREFIX + "gt_min_mhz", PREFIX + "gt_max_mhz"]
        cases = [((1000, 2000), (400, 800)),  # lower both: max goes first and crosses the min
                 ((300, 800), (1500, 2500))]  # raise both
        for start, target in cases:
            with self.subTest(start=start, target=target):
                tmp = tempfile.mkdtemp(prefix="xepair")
                self.addCleanup(shutil.rmtree, tmp, True)
                gt, _ = build_tree(tmp)
                put(os.path.join(gt, "min_freq"), start[0])
                put(os.path.join(gt, "max_freq"), start[1])
                core = Core(write_config(tmp, keys, {keys[0]: target[0], keys[1]: target[1]}))
                core.plugins["xe-b70-power"] = XeB70PowerPlugin(root=tmp)
                core.plugin_enable("xe-b70-power", True, "test")
                core.tick()
                self.assertEqual(core.status()["plugins"]["xe-b70-power"]["state"], "running")
                self.assertEqual((self.value(os.path.join(gt, "min_freq")), self.value(os.path.join(gt, "max_freq"))),
                                 target)
                core.shutdown()
                self.assertEqual((self.value(os.path.join(gt, "min_freq")), self.value(os.path.join(gt, "max_freq"))),
                                 start)

    def test_held_low_yields_to_overridden_high_and_returns(self):
        low, high = PREFIX + "gt_min_mhz", PREFIX + "gt_max_mhz"
        put(os.path.join(self.gt, "min_freq"), 2800)
        put(os.path.join(self.gt, "max_freq"), 2800)
        now = [100.0]
        core = Core(write_config(self.root, [low, high]))
        core.plugins["xe-b70-power"] = XeB70PowerPlugin(root=self.root)
        core.plugin_enable("xe-b70-power", True, "test")
        core.clock = lambda: now[0]
        core.tick()
        core.set(high, 2400, "test")
        before = len(journal_writes(self.root))
        for _ in range(3):
            now[0] += 6.0  # past refresh_s, so every tick would rewrite an unchanged value
            core.tick()
        self.assertEqual((self.value(os.path.join(self.gt, "min_freq")), self.value(os.path.join(self.gt, "max_freq"))),
                         (2400, 2400))
        settled = {}
        for e in journal_writes(self.root)[before:]:
            settled.setdefault(e["key"], set()).add(e["new"])
        self.assertEqual(settled, {low: {2400}, high: {2400}})
        core.clear(high, "test")
        for _ in range(2):
            now[0] += 6.0
            core.tick()
        self.assertEqual((self.value(os.path.join(self.gt, "min_freq")), self.value(os.path.join(self.gt, "max_freq"))),
                         (2800, 2800))

    def test_readback_mismatch_raises(self):
        skewed = lambda path, value: REAL_WRITE(path, value + 200)
        with mock.patch.object(xe, "_write_file", side_effect=skewed):
            with self.assertRaisesRegex(RuntimeError, "read back 2200"):
                self.plugin.write("gt_max_mhz", 2000)

    def test_power_cap_written_in_microwatts(self):
        self.plugin.write("power_cap_w", 300)
        self.assertEqual(self.value(os.path.join(self.hw, "power1_cap")), 300 * 1000000)
        self.assertEqual(self.plugin.read()["power_cap_w"], 300)

    def test_never_opens_fan_attributes(self):
        with mock.patch("builtins.open", wraps=open) as spy:
            self.plugin.read()
            self.plugin.claim("power_cap_w")
            self.plugin.write("power_cap_w", 300)
            self.plugin.release("power_cap_w")
        opened = [os.path.relpath(c.args[0], self.root) for c in spy.call_args_list]
        self.assertTrue(opened)
        self.assertFalse([p for p in opened if "pwm" in p or "fan" in p])

    def test_core_run_lists_floors_and_claims_nothing(self):
        core = Core(write_config(self.root, []))
        core.plugins["xe-b70-power"] = self.plugin
        core.plugin_enable("xe-b70-power", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        self.assertEqual(listed["xe-b70-power/gt_min_mhz"]["floor"], 400)
        self.assertEqual(listed["xe-b70-power/power_cap_w"]["floor"], 0)
        self.assertEqual(core.status()["claims"], {})
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    def test_core_writes_stay_inside_hardware_bounds(self):
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            tmp = os.path.join(self.root, f"seed{seed}")
            build_tree(tmp)
            targets = {PREFIX + key: rng.randint(-500, 5000) for key in KEYS}
            core = Core(write_config(tmp, MANAGED, targets))
            core.plugins["xe-b70-power"] = XeB70PowerPlugin(root=tmp)
            core.plugin_enable("xe-b70-power", True, "fuzz")
            for _ in range(6):
                core.tick()
            core.shutdown()
            for entry in journal_writes(tmp):
                lo, hi = BOUNDS[entry["key"].split("/", 1)[1]]
                self.assertTrue(lo <= entry["new"] <= hi, entry)
                writes += 1
        self.assertGreater(writes, 0)

    def test_claimed_partner_moves_on_release_and_both_priors_return(self):
        mn, mx = os.path.join(self.gt, "min_freq"), os.path.join(self.gt, "max_freq")
        put(mx, 1000)  # the prior max sits below the min the claim will raise it past
        self.plugin.claim("gt_min_mhz")
        self.plugin.claim("gt_max_mhz")
        self.plugin.write("gt_min_mhz", 1200)  # the claimed max moves up with it
        self.assertEqual((self.value(mn), self.value(mx)), (1200, 1200))
        self.plugin.release("gt_max_mhz")  # sorted order: max first; its prior 1000 needs the claimed min down
        self.plugin.release("gt_min_mhz")
        self.assertEqual((self.value(mn), self.value(mx)), (400, 1000))
        self.assertEqual(self.plugin._claimed, set())

    def test_unclaimed_partner_is_never_moved_and_the_written_key_yields(self):
        mn, mx = os.path.join(self.gt, "min_freq"), os.path.join(self.gt, "max_freq")
        put(mx, 1000)
        self.plugin.claim("gt_min_mhz")  # the max stays unclaimed
        self.plugin.write("gt_min_mhz", 1500)  # crosses the unclaimed max: min yields to it
        self.assertEqual((self.value(mn), self.value(mx)), (1000, 1000))

    def write_boot(self, boot, doc):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        os.makedirs(proc, exist_ok=True)
        with open(os.path.join(proc, "boot_id"), "w") as f:
            f.write(boot)
        path = os.path.join(self.root, "var", "lib", "boardctl", "xe-b70-power-saved.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        self.write_boot("boot-now", {"_boot_id": "boot-before", "gt_max_mhz": 1500})
        self.plugin.claim("gt_max_mhz")
        self.assertEqual(self.saved()["gt_max_mhz"], 2800)  # the hardware value, not the stale prior of a gone boot
        self.assertEqual(self.saved()["_boot_id"], "boot-now")

    def test_a_saved_prior_from_the_same_boot_is_kept(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "gt_max_mhz": 1500})
        self.plugin.claim("gt_max_mhz")
        self.assertEqual(self.saved()["gt_max_mhz"], 1500)


if __name__ == "__main__":
    unittest.main()
