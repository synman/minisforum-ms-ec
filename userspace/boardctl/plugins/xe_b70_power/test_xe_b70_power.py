"""xe_b70_power tests: fake sysfs trees only; no real device and no service."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import Refused
from userspace.boardctl.plugins import xe_b70_power as xe
from userspace.boardctl.plugins.xe_b70_power import PCI_NAME, XeB70PowerPlugin
from userspace.boardctl.seed_parts import in_parts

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
        self.assertIsNone(self.plugin.floor("power_cap_w", readings))  # a minimum of 0 means cap off: no known floor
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

    def test_readback_mismatch_is_refused_not_a_fault(self):
        skewed = lambda path, value: REAL_WRITE(path, value + 200)
        with mock.patch.object(xe, "_write_file", side_effect=skewed):
            with self.assertRaises(Refused) as ctx:
                self.plugin.write("gt_max_mhz", 2000)
        self.assertIs(type(ctx.exception), Refused)

    def test_readback_mismatch_raises(self):
        skewed = lambda path, value: REAL_WRITE(path, value + 200)
        with mock.patch.object(xe, "_write_file", side_effect=skewed):
            with self.assertRaisesRegex(RuntimeError, "read back 2200"):
                self.plugin.write("gt_max_mhz", 2000)

    def test_a_cap_stored_as_something_else_puts_the_prior_back(self):
        cap = os.path.join(self.hw, "power1_cap")
        with mock.patch.object(xe, "_write_file", lambda path, value: REAL_WRITE(path, 0 if value == 600 * 1000000 else value)):
            with self.assertRaisesRegex(RuntimeError, "read back 0 after writing 600"):
                self.plugin.write("power_cap_w", 600)
        self.assertEqual(self.value(cap), 275 * 1000000)  # the prior, not the 0 (cap disabled) the device stored

    def test_a_cap_clamped_to_crit_is_left_in_place_and_raises(self):
        cap = os.path.join(self.hw, "power1_cap")
        with mock.patch.object(xe, "_write_file", lambda path, value: REAL_WRITE(path, min(value, 550 * 1000000))):
            with self.assertRaisesRegex(RuntimeError, "read back 550 after writing 600"):
                self.plugin.write("power_cap_w", 600)
        self.assertEqual(self.value(cap), 550 * 1000000)  # between the prior 275 and the 600 written: a clamp, kept

    def test_an_unreadable_prior_is_never_written_back(self):
        os.remove(os.path.join(self.hw, "power1_cap"))
        puts = []
        with mock.patch.object(xe, "_write_file", lambda path, value: (puts.append(value), REAL_WRITE(path, 0))):
            with self.assertRaisesRegex(RuntimeError, "read back 0 after writing 600"):
                self.plugin.write("power_cap_w", 600)
        self.assertEqual(len(puts), 1)  # the write only: there is no prior to put back

    def test_a_lowering_never_goes_back_up_whatever_the_bad_readback(self):
        for stored in (150 * 1000000, "x"):  # 150 W, and an unreadable file
            with self.subTest(stored=stored):
                put(os.path.join(self.hw, "power1_cap"), 275 * 1000000)
                puts = []
                with mock.patch.object(xe, "_write_file", lambda path, value: (puts.append(value), REAL_WRITE(path, stored if value == 200 * 1000000 else value))):
                    with self.assertRaisesRegex(RuntimeError, "read back"):
                        self.plugin.write("power_cap_w", 200)
                self.assertEqual(puts, [200 * 1000000])  # the 275 W prior is not written back

    def test_the_power_cap_floor_is_the_device_minimum_and_none_when_that_is_0(self):
        self.plugin.claim("power_cap_w")
        readings = {"xe-b70-power/power_cap_w": 275}
        self.assertIsNone(self.plugin.floor("power_cap_w", readings))  # no power1_cap_min or power1_min: 0 means cap off
        put(os.path.join(self.hw, "power1_cap_min"), 50 * 1000000)
        self.assertEqual(self.plugin.floor("power_cap_w", readings), 50)
        self.assertEqual(self.plugin.floor("gt_max_mhz", {"xe-b70-power/gt_max_mhz": 2800}), 400)  # the other keys keep theirs

    def test_a_failed_key_write_puts_a_raised_partner_back_and_never_a_lowered_one(self):
        def failing(name):
            def write(path, value):
                if os.path.basename(path) == name:
                    raise OSError(5, "EIO")
                REAL_WRITE(path, value)
            return write
        for aid in ("gt_min_mhz", "gt_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "max_freq"), 1000)
        with mock.patch.object(xe, "_write_file", failing("min_freq")), self.assertRaises(OSError):
            self.plugin.write("gt_min_mhz", 1500)  # the max is pushed 1000 -> 1500, then the min write fails
        self.assertEqual(self.value(os.path.join(self.gt, "max_freq")), 1000)
        put(os.path.join(self.gt, "min_freq"), 900)
        with mock.patch.object(xe, "_write_file", failing("max_freq")), self.assertRaises(OSError):
            self.plugin.write("gt_max_mhz", 500)  # the min is pushed 900 -> 500, then the max write fails
        self.assertEqual(self.value(os.path.join(self.gt, "min_freq")), 500)

    def test_a_key_left_part_way_keeps_its_pushed_partner(self):
        for aid in ("gt_min_mhz", "gt_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "max_freq"), 1000)
        put(os.path.join(self.gt, "min_freq"), 300)
        clamp = lambda path, value: REAL_WRITE(path, 1200 if os.path.basename(path) == "min_freq" and value == 1500 else value)
        with mock.patch.object(xe, "_write_file", clamp), self.assertRaises(RuntimeError):
            self.plugin.write("gt_min_mhz", 1500)  # the max is pushed 1000 -> 1500; the min lands part way, at 1200
        self.assertEqual((self.value(os.path.join(self.gt, "max_freq")), self.value(os.path.join(self.gt, "min_freq"))), (1500, 1200))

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
        self.assertIsNone(listed["xe-b70-power/power_cap_w"]["floor"])  # no cap minimum on the fake: no known floor
        self.assertEqual(core.status()["claims"], {})
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    @in_parts(100, 2)
    def test_core_writes_stay_inside_hardware_bounds(self, seeds):
        writes = 0
        for seed in seeds:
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


def dev_of(root):
    return os.path.join(root, "sys", "bus", "pci", "devices", PCI_NAME)


def profile_text(options, current):
    return "    ".join(f"[{o}]" if o == current else o for o in options)


def build_oc(root, options=("base", "power_saving"), curve=((0, 601), (1, 700), (2, 1035))):
    """Fake OC files under tile0/gt0/oc and a power_profile file for gt0 and gt1."""
    dev = dev_of(root)
    for n in (0, 1):
        put(os.path.join(dev, "tile0", f"gt{n}", "freq0", "power_profile"), profile_text(options, options[0]))
    oc = os.path.join(dev, "tile0", "gt0", "oc")
    put(os.path.join(oc, "mem_speed"), 21000)
    put(os.path.join(oc, "temp_limit"), 100)
    put(os.path.join(oc, "vf_curve"), "".join(f"{i} {v}\n" for i, v in curve))
    return dev, oc


class Kernel:
    """xe_gt_oc.c store semantics on fake files: refuse out of range, clamp a vf point and keep the unlisted ones,
    bracket the written profile name. skew makes the device store something else, so a readback must fail."""

    def __init__(self, skew=False):
        self.log, self.dups, self.skew = [], [], skew

    def __call__(self, path, value):
        name, text = os.path.basename(path), str(value)
        if name in ("mem_speed", "temp_limit"):
            lo, hi = {"mem_speed": (14000, 21500), "temp_limit": (60, 100)}[name]
            if not lo <= int(text) <= hi:
                raise OSError(22, "EINVAL")
            if int(text) == read_int(path):
                self.dups.append((name, text))
            put(path, int(text) + (1 if self.skew else 0))
        elif name == "vf_curve":
            idx, mv = (int(p) for p in text.split())
            with open(path) as f:
                points = dict(tuple(int(p) for p in line.split()) for line in f.read().splitlines())
            if points.get(idx) == mv:
                self.dups.append((name, text))
            points[idx] = min(max(mv, 400), 1200) + (1 if self.skew else 0)
            put(path, "".join(f"{i} {v}\n" for i, v in sorted(points.items())))
        elif name == "power_profile":
            with open(path) as f:
                tokens = f.read().split()
            options = [t.strip("[]") for t in tokens]
            if text not in options:
                raise OSError(22, "EINVAL")
            if f"[{text}]" in tokens:
                self.dups.append((name, text))
            if not self.skew:
                put(path, profile_text(options, text))
        else:
            REAL_WRITE(path, value)
        self.log.append((name, text))


class XeB70SetterTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xeset")
        self.addCleanup(shutil.rmtree, self.root, True)
        build_tree(self.root)
        self.dev, self.oc = build_oc(self.root)
        self.plugin = XeB70PowerPlugin(root=self.root)
        self.use(Kernel())

    def use(self, kernel):
        self.kernel = kernel
        patch = mock.patch.object(xe, "_write_file", side_effect=kernel)
        patch.start()
        self.addCleanup(patch.stop)

    def act(self, aid):
        return {a.id: a for a in self.plugin.actuators()}.get(aid)

    def profile(self, n=0):
        return os.path.join(self.dev, "tile0", f"gt{n}", "freq0", "power_profile")

    def text(self, path):
        with open(path) as f:
            return f.read()

    def saved(self):
        with open(os.path.join(self.root, "var", "lib", "boardctl", "xe-b70-power-saved.json")) as f:
            return json.load(f)

    def test_profile_is_an_enum_listed_per_gt_with_the_bound_read_live(self):
        a = self.act("gt1_power_profile")
        self.assertEqual((a.unit, a.min, a.max, a.safe, a.untargeted), ("enum:base,power_saving", 0, 1, "handback", "hold"))
        put(self.profile(1), profile_text(["a", "b", "c"], "b"))  # change the fake: unit and bound follow
        a = self.act("gt1_power_profile")
        self.assertEqual((a.unit, a.min, a.max), ("enum:a,b,c", 0, 2))
        self.assertEqual(self.plugin.read()["gt1_power_profile"], 1)
        os.remove(self.profile(1))
        self.assertIsNone(self.act("gt1_power_profile"))
        self.assertIsNotNone(self.act("gt0_power_profile"))
        shutil.move(os.path.dirname(os.path.dirname(self.profile(0))), os.path.join(self.dev, "tile0", "gt7"))
        self.assertEqual(sorted(k for k in self.plugin.read() if k.endswith("_power_profile")), ["gt7_power_profile"])

    def test_profile_claim_saves_the_name_write_maps_the_index_and_release_restores(self):
        put(self.profile(0), profile_text(["base", "power_saving", "perf"], "power_saving"))
        self.plugin.claim("gt0_power_profile")
        self.assertEqual(self.saved()["gt0_power_profile"], "power_saving")  # the name, not index 1
        self.plugin.write("gt0_power_profile", 2)
        self.assertEqual(self.text(self.profile(0)).split(), ["base", "power_saving", "[perf]"])
        self.assertEqual(self.plugin.read()["gt0_power_profile"], 2)
        put(self.profile(0), profile_text(["perf", "base", "power_saving"], "perf"))  # the list was reordered
        self.plugin.release("gt0_power_profile")
        self.assertEqual(self.text(self.profile(0)).split(), ["perf", "base", "[power_saving]"])
        self.assertEqual(self.saved(), {})

    def test_a_profile_that_reads_back_unreadable_puts_the_prior_name_back(self):
        self.plugin.claim("gt0_power_profile")
        self.use(lambda path, value: put(path, "" if value == "power_saving" else profile_text(["base", "power_saving"], value)))
        with self.assertRaisesRegex(Refused, "read back None after writing power_saving"):
            self.plugin.write("gt0_power_profile", 1)
        self.assertEqual(self.text(self.profile(0)).split(), ["[base]", "power_saving"])  # the prior name is back

    def test_profile_write_equal_to_current_makes_no_device_write_and_out_of_range_raises(self):
        self.plugin.claim("gt0_power_profile")
        self.plugin.write("gt0_power_profile", 0)  # base is current
        self.assertEqual(self.kernel.log, [])
        for bad in (-1, 2, 0.5):
            with self.assertRaises(ValueError):
                self.plugin.write("gt0_power_profile", bad)
        self.assertEqual(self.kernel.log, [])
        self.plugin.write("gt0_power_profile", 1)
        self.assertEqual(self.kernel.log, [("power_profile", "power_saving")])

    def test_profile_readback_mismatch_raises(self):
        self.use(Kernel(skew=True))  # the device keeps the old name
        with self.assertRaisesRegex(Refused, "read back base after writing power_saving"):
            self.plugin.write("gt0_power_profile", 1)

    def test_profile_oserror_on_write_and_unreadable_prior_raise_refused(self):
        def refuse(path, value):
            raise OSError(16, "EBUSY")
        self.plugin.claim("gt0_power_profile")
        with mock.patch.object(xe, "_write_file", side_effect=refuse):
            with self.assertRaisesRegex(Refused, "refused 'power_saving'"):
                self.plugin.write("gt0_power_profile", 1)
            self.plugin.write("gt0_power_profile", 0)  # base is current: no device write, no refusal
        os.remove(self.profile(1))
        with self.assertRaises(Refused):
            self.plugin.claim("gt1_power_profile")
        self.assertNotIn("gt1_power_profile", self.saved())

    def test_core_run_lists_the_profile_keys_and_claims_nothing(self):
        core = Core(write_config(self.root, []))
        core.plugins["xe-b70-power"] = self.plugin
        core.plugin_enable("xe-b70-power", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        for key in ("gt0_power_profile", "gt1_power_profile"):
            self.assertIn(PREFIX + key, listed)
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(self.kernel.log, [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    @in_parts(100, 3)
    def test_core_fuzz_every_device_write_lies_within_the_live_bounds_and_none_repeats_a_value(self, seeds):
        writes = 0
        keys = ("gt0_power_profile", "gt1_power_profile")
        for seed in seeds:
            rng = random.Random(seed)
            tmp = os.path.join(self.root, f"seed{seed}")
            build_tree(tmp)
            options = ["base", "power_saving", "perf", "x"][:rng.randint(2, 4)]
            build_oc(tmp, options=options)
            kernel = Kernel()
            patch = mock.patch.object(xe, "_write_file", side_effect=kernel)
            patch.start()
            self.addCleanup(patch.stop)
            targets = {PREFIX + k: (rng.randint(-5000, 30000) if rng.random() < 0.25 else rng.randint(-1, len(options)))
                       for k in keys}  # in and out of 0..len(options)-1
            now = [100.0]
            core = Core(write_config(tmp, list(targets), targets))
            core.plugins["xe-b70-power"] = XeB70PowerPlugin(root=tmp)
            core.plugin_enable("xe-b70-power", True, "fuzz")
            core.clock = lambda: now[0]
            for _ in range(6):
                now[0] += 6.0  # past refresh_s: every tick rewrites each claimed key
                core.tick()
            core.shutdown()
            patch.stop()
            self.assertEqual(kernel.dups, [], seed)
            for name, text in kernel.log:
                self.assertEqual(name, "power_profile")
                self.assertIn(text, options)
                writes += 1
            after = XeB70PowerPlugin(root=tmp)
            self.assertEqual([after._profile(k)[1] for k in keys], ["base", "base"], seed)  # shutdown released every key
        self.assertGreater(writes, 0)


def fdinfo(root, pid, fd, driver="xe", pdev=PCI_NAME, client="1", cycles=None, total=None, capacity=None):
    """Write one fake /proc/<pid>/fdinfo/<fd> file for a DRM client."""
    lines = [f"drm-driver:\t{driver}", f"drm-pdev:\t{pdev}", f"drm-client-id:\t{client}"]
    for prefix, values in (("drm-cycles-", cycles), ("drm-total-cycles-", total), ("drm-engine-capacity-", capacity)):
        for cls, value in (values or {}).items():
            lines.append(f"{prefix}{cls}:\t{value}")
    put(os.path.join(root, "proc", str(pid), "fdinfo", str(fd)), "\n".join(lines) + "\n")


class XeB70BusyTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xeb70busy")
        self.addCleanup(shutil.rmtree, self.root, True)
        build_tree(self.root)
        self.plugin = XeB70PowerPlugin(root=self.root)

    def read_busy(self):
        out = self.plugin.read()
        return out["busy"], out["busy_pct"]

    def test_busy_first_read_is_1(self):
        self.assertEqual(self.read_busy(), (1, None))

    def test_busy_no_clients_is_0(self):
        self.read_busy()
        self.assertEqual(self.read_busy(), (0, None))

    def test_busy_idle_clients_is_0(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000}, capacity={"rcs": 1})
        self.read_busy()
        self.assertEqual(self.read_busy(), (0, 0.0))

    def test_busy_cycles_moved_is_1_and_pct(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000}, capacity={"rcs": 1})
        self.read_busy()
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 150}, total={"rcs": 2000}, capacity={"rcs": 1})
        self.assertEqual(self.read_busy(), (1, 5.0))

    def test_busy_client_in_one_scan_is_1(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000})
        self.assertEqual(self.read_busy(), (1, None))  # first read
        os.remove(os.path.join(self.root, "proc", "100", "fdinfo", "3"))
        self.assertEqual(self.read_busy(), (1, None))  # client gone: none in both scans
        fdinfo(self.root, 200, 5, client="8", cycles={"rcs": 10}, total={"rcs": 100})
        self.assertEqual(self.read_busy(), (1, None))  # client new: none in both scans

    def test_busy_one_scan_row_keeps_pct_of_shared_clients(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000})
        self.read_busy()
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 2000})  # in both reads, idle
        fdinfo(self.root, 200, 5, client="8", cycles={"rcs": 10}, total={"rcs": 100})  # new in this read
        self.assertEqual(self.read_busy(), (1, 0.0))

    def test_busy_client_without_cycles_lines_is_unclear(self):
        fdinfo(self.root, 100, 3, client="7")  # a client that prints no drm-cycles lines
        self.read_busy()
        self.assertEqual(self.read_busy(), (1, None))

    def test_busy_counter_backwards_is_1(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 500}, total={"rcs": 1000})
        self.read_busy()
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 400}, total={"rcs": 1100})
        self.assertEqual(self.read_busy(), (1, None))

    def test_busy_without_device_is_0(self):
        # No sys tree under absent: the B70 device is absent, yet its client is in both reads with no cycles moved,
        # so only the device-absent row can say busy_pct None (the idle row alone would give 0.0).
        absent = os.path.join(self.root, "absent")
        bare = XeB70PowerPlugin(root=absent)
        fdinfo(absent, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000})
        bare.read()  # first read: no previous scan
        out = bare.read()
        self.assertEqual((out["busy"], out["busy_pct"]), (0, None))

    def test_busy_ignores_other_pdev_and_other_driver(self):
        fdinfo(self.root, 100, 3, client="7", pdev="0000:00:02.0", cycles={"rcs": 100}, total={"rcs": 1000})
        fdinfo(self.root, 101, 4, client="8", driver="i915", cycles={"rcs": 100}, total={"rcs": 1000})
        self.assertEqual(self.read_busy(), (1, None))
        fdinfo(self.root, 100, 3, client="7", pdev="0000:00:02.0", cycles={"rcs": 900}, total={"rcs": 9000})
        fdinfo(self.root, 101, 4, client="8", driver="i915", cycles={"rcs": 900}, total={"rcs": 9000})
        self.assertEqual(self.read_busy(), (0, None))

    def test_busy_pct_formula(self):
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 100}, total={"rcs": 1000}, capacity={"rcs": 2})
        fdinfo(self.root, 101, 4, client="8", cycles={"rcs": 0}, total={"rcs": 1000})
        self.read_busy()
        fdinfo(self.root, 100, 3, client="7", cycles={"rcs": 300}, total={"rcs": 2000}, capacity={"rcs": 2})
        fdinfo(self.root, 101, 4, client="8", cycles={"rcs": 100}, total={"rcs": 1500})
        # num = 200 + 100 = 300; den = max(1000 * 2, 500 * 1) = 2000; 100 * 300 / 2000 = 15.0
        self.assertEqual(self.read_busy(), (1, 15.0))


class XeB70DrawTests(unittest.TestCase):
    """power_draw_w: the card energy file by label, against an injected clock."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xeb70draw")
        self.addCleanup(shutil.rmtree, self.root, True)
        _, self.hw = build_tree(self.root)
        self.now = [100.0]
        self.plugin = XeB70PowerPlugin(root=self.root, clock=lambda: self.now[0])
        # energy1 is pkg and energy2 is card: the label, not the index, picks the file
        self.set_energy(1, "pkg", 5000000)
        self.set_energy(2, "card", 1000000000)

    def set_energy(self, n, label, uj):
        put(os.path.join(self.hw, f"energy{n}_label"), label)
        put(os.path.join(self.hw, f"energy{n}_input"), uj)

    def draw(self):
        return self.plugin.read()["power_draw_w"]

    def test_first_read_is_none(self):
        self.assertIsNone(self.draw())

    def test_card_delta_over_clock_is_the_draw_and_pkg_is_ignored(self):
        self.draw()
        self.now[0] += 2.0
        self.set_energy(1, "pkg", 5000000 + 700000000)  # pkg would read 350 W
        self.set_energy(2, "card", 1000000000 + 100000000)
        self.assertEqual(self.draw(), 50.0)

    def test_no_b70_gives_none(self):
        bare = XeB70PowerPlugin(root=os.path.join(self.root, "absent"), clock=lambda: self.now[0])
        self.assertIsNone(bare.read()["power_draw_w"])

    def test_no_card_label_gives_none_on_every_read(self):
        os.remove(os.path.join(self.hw, "energy2_label"))
        put(os.path.join(self.hw, "energy1_label"), "pkg")
        for _ in range(3):
            self.now[0] += 2.0
            self.assertIsNone(self.draw())

    def test_only_a_pkg_label_gives_none_on_every_read(self):
        os.remove(os.path.join(self.hw, "energy2_label"))
        os.remove(os.path.join(self.hw, "energy2_input"))
        for _ in range(3):
            self.now[0] += 2.0
            self.assertIsNone(self.draw())

    def test_unreadable_card_energy_is_none_and_clears_the_previous(self):
        self.draw()
        self.now[0] += 2.0
        put(os.path.join(self.hw, "energy2_input"), "x")
        self.assertIsNone(self.draw())
        self.now[0] += 2.0
        self.set_energy(2, "card", 1000000000 + 100000000)
        self.assertIsNone(self.draw())  # the previous was cleared: this good read is a first read

    def test_same_clock_is_none_and_stores_this_sample(self):
        self.draw()
        self.set_energy(2, "card", 1000000000 + 100000000)
        self.assertIsNone(self.draw())
        # stored previous is now (1.1e9 uJ, 100 s): 1e8 uJ over 2 s is 50 W; keeping the old 1e9 sample would give 100 W
        self.now[0] += 2.0
        self.set_energy(2, "card", 1000000000 + 100000000 + 100000000)
        self.assertEqual(self.draw(), 50.0)

    def test_decreasing_energy_is_none_and_stores_this_sample(self):
        self.draw()
        self.now[0] += 2.0
        self.set_energy(2, "card", 999000000)
        self.assertIsNone(self.draw())
        # stored previous is now (9.99e8 uJ, 102 s): 1e8 uJ over 2 s is 50 W; keeping the old 1e9 sample would give 24.75 W
        self.now[0] += 2.0
        self.set_energy(2, "card", 999000000 + 100000000)
        self.assertEqual(self.draw(), 50.0)

    def test_draw_above_max_is_none_and_stores_this_sample(self):
        self.draw()
        self.now[0] += 2.0
        self.set_energy(2, "card", 1000000000 + 10000000000)  # 5000 W over 2 s
        self.assertIsNone(self.draw())
        # stored previous is now (1.1e10 uJ, 102 s): 1e8 uJ over 2 s is 50 W; keeping the old 1e9 sample would give 2525 W, above MAX_DRAW_W
        self.now[0] += 2.0
        self.set_energy(2, "card", 1000000000 + 10000000000 + 100000000)
        self.assertEqual(self.draw(), 50.0)


if __name__ == "__main__":
    unittest.main()
