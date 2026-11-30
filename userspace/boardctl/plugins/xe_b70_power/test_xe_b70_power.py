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
        with self.assertRaisesRegex(RuntimeError, "read back base after writing power_saving"):
            self.plugin.write("gt0_power_profile", 1)

    def test_oc_actuators_are_listed_only_with_their_files_and_vf_keys_come_from_the_curve(self):
        accepted = {a: (self.act(a).unit, self.act(a).min, self.act(a).max) for a in ("mem_speed_mbps", "temp_limit_c")}
        self.assertEqual(accepted, {"mem_speed_mbps": ("Mbps", 14000, 21500), "temp_limit_c": ("C", 60, 100)})
        self.assertEqual([a.id for a in self.plugin.actuators() if a.id.startswith("vf")], ["vf0_mv", "vf1_mv", "vf2_mv"])
        self.assertEqual((self.act("vf1_mv").unit, self.act("vf1_mv").min, self.act("vf1_mv").max), ("mV", 400, 1200))
        bare = tempfile.mkdtemp(prefix="xebare")
        self.addCleanup(shutil.rmtree, bare, True)
        build_tree(bare)
        ids = [a.id for a in XeB70PowerPlugin(root=bare).actuators()]
        self.assertEqual([i for i in ids if i.startswith(("vf", "mem", "temp", "gt0_power", "gt1_power"))], [])
        sparse = tempfile.mkdtemp(prefix="xesparse")
        self.addCleanup(shutil.rmtree, sparse, True)
        build_tree(sparse)
        build_oc(sparse, curve=((5, 800), (9, 900)))
        os.remove(os.path.join(dev_of(sparse), "tile0", "gt0", "oc", "temp_limit"))
        ids = [a.id for a in XeB70PowerPlugin(root=sparse).actuators()]
        self.assertEqual([i for i in ids if i.startswith(("vf", "temp"))], ["vf5_mv", "vf9_mv"])

    def test_oc_claim_saves_then_takes_and_release_restores_the_prior(self):
        for aid, path, new, old in (("mem_speed_mbps", "mem_speed", 14000, 21000), ("temp_limit_c", "temp_limit", 60, 100)):
            self.plugin.claim(aid)
            self.assertEqual(self.saved()[aid], old)
            self.plugin.write(aid, new)
            self.assertEqual(int(self.text(os.path.join(self.oc, path))), new)
            self.plugin.release(aid)
            self.assertEqual(int(self.text(os.path.join(self.oc, path))), old)
        self.plugin.claim("vf1_mv")
        self.plugin.write("vf1_mv", 1200)
        self.assertEqual(self.text(os.path.join(self.oc, "vf_curve")), "0 601\n1 1200\n2 1035\n")  # the others stay
        self.assertEqual(self.kernel.log[-1], ("vf_curve", "1 1200\n"))  # one line only
        self.plugin.release("vf1_mv")
        self.assertEqual(self.text(os.path.join(self.oc, "vf_curve")), "0 601\n1 700\n2 1035\n")
        self.assertEqual(self.saved(), {})

    def test_oc_write_takes_the_full_range_and_raises_outside_it(self):
        for aid, lo, hi in (("mem_speed_mbps", 14000, 21500), ("temp_limit_c", 60, 100), ("vf2_mv", 400, 1200)):
            self.plugin.claim(aid)
            for good in (lo, hi):
                self.plugin.write(aid, good)
                self.assertEqual(self.plugin.read()[aid], good)
            before = len(self.kernel.log)
            for bad in (lo - 1, hi + 1, 0, -5, True, 1.5):
                with self.assertRaises(ValueError, msg=(aid, bad)):
                    self.plugin.write(aid, bad)
            self.assertEqual(len(self.kernel.log), before)

    def test_oc_write_equal_to_the_current_value_makes_no_device_write(self):
        for aid, same in (("mem_speed_mbps", 21000), ("temp_limit_c", 100), ("vf0_mv", 601)):
            self.plugin.claim(aid)
            self.plugin.write(aid, same)
            self.plugin.write(aid, same)
        self.assertEqual(self.kernel.log, [])

    def test_oc_readback_mismatch_raises(self):
        self.use(Kernel(skew=True))
        self.plugin.actuators()  # the curve is read at first use, as the core does when it enables the plugin
        for aid, value in (("mem_speed_mbps", 20000), ("temp_limit_c", 80), ("vf0_mv", 650)):
            with self.assertRaisesRegex(RuntimeError, f"{aid} read back"):
                self.plugin.write(aid, value)

    def test_oc_files_are_read_only_at_first_use_claim_write_and_release(self):
        seen = []
        real = xe._read

        def spy(path):
            if os.sep + "oc" + os.sep in path:
                seen.append(os.path.basename(path))
            return real(path)
        with mock.patch.object(xe, "_read", side_effect=spy):
            self.plugin.read()
            self.assertEqual(sorted(seen), ["mem_speed", "temp_limit", "vf_curve"])  # once, at first use
            del seen[:]
            for _ in range(3):
                self.plugin.read()
            self.plugin.actuators()
            self.assertEqual(seen, [])
            self.plugin.claim("temp_limit_c")
            self.assertEqual(seen, ["temp_limit"])  # the claim
            self.plugin.write("temp_limit_c", 90)
            self.assertEqual(seen, ["temp_limit"] * 2)  # the readback
            self.plugin.release("temp_limit_c")
            self.assertEqual(seen, ["temp_limit"] * 4)  # the release read, then its readback
            del seen[:]
            self.plugin.read()
        self.assertEqual(seen, [])

    def test_an_unreadable_mem_speed_reads_none_and_a_claim_of_it_raises(self):
        os.remove(os.path.join(self.oc, "mem_speed"))
        os.mkdir(os.path.join(self.oc, "mem_speed"))  # reading a directory fails like the EPROTO of an unstaged read
        self.assertIsNone(self.plugin.read()["mem_speed_mbps"])
        with self.assertRaisesRegex(RuntimeError, "cannot read"):
            self.plugin.claim("mem_speed_mbps")

    def test_core_run_lists_the_new_keys_and_claims_nothing(self):
        core = Core(write_config(self.root, []))
        core.plugins["xe-b70-power"] = self.plugin
        core.plugin_enable("xe-b70-power", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        for key in ("gt0_power_profile", "gt1_power_profile", "mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf2_mv"):
            self.assertIn(PREFIX + key, listed)
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(self.kernel.log, [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    def test_core_fuzz_every_device_write_lies_within_the_live_bounds_and_none_repeats_a_value(self):
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            tmp = os.path.join(self.root, f"seed{seed}")
            build_tree(tmp)
            options = ["base", "power_saving", "perf", "x"][:rng.randint(2, 4)]
            dev, oc = build_oc(tmp, options=options)
            kernel = Kernel()
            patch = mock.patch.object(xe, "_write_file", side_effect=kernel)
            patch.start()
            self.addCleanup(patch.stop)
            ranges = {"gt0_power_profile": (0, len(options) - 1), "gt1_power_profile": (0, len(options) - 1),
                      "mem_speed_mbps": (14000, 21500), "temp_limit_c": (60, 100),
                      "vf0_mv": (400, 1200), "vf1_mv": (400, 1200), "vf2_mv": (400, 1200)}
            targets = {PREFIX + k: (rng.randint(-5000, 30000) if rng.random() < 0.25 else rng.randint(lo - 3, hi + 3))
                       for k, (lo, hi) in ranges.items()}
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
                if name == "power_profile":
                    self.assertIn(text, options)
                else:
                    lo, hi = {"mem_speed": (14000, 21500), "temp_limit": (60, 100), "vf_curve": (400, 1200)}[name]
                    value = int(text.split()[-1])
                    self.assertTrue(lo <= value <= hi, (seed, name, text))
                writes += 1
            self.assertEqual((read_int(os.path.join(oc, "mem_speed")), read_int(os.path.join(oc, "temp_limit"))),
                             (21000, 100), seed)  # shutdown released every key to its prior
        self.assertGreater(writes, 0)


if __name__ == "__main__":
    unittest.main()
