"""igpu tests: fake sysfs trees only; no real device and no service."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import Refused
from userspace.boardctl.plugins import igpu as igpu_mod
from userspace.boardctl.plugins.igpu import B70_PCI, IgpuPlugin
from userspace.boardctl.seed_parts import in_parts

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PREFIX = "igpu/"  # keys are igpu/<actuator id>
KEYS = ["rps_min_mhz", "rps_max_mhz", "rps_boost_mhz"]
MANAGED = [PREFIX + key for key in KEYS]
# Bounds the fake sysfs states; the fuzz checks every journaled write against these.
BOUNDS = {key: (300, 2100) for key in KEYS}
REAL_WRITE = igpu_mod._write_file


def read_int(path):
    with open(path) as f:
        return int(f.read())


def kernel_pair(real):
    """The i915 driver rejects an rps min above max and an rps max below min, as the hardware does."""
    def write(path, value):
        name = os.path.basename(path)
        if name in ("rps_min_freq_mhz", "rps_max_freq_mhz"):
            low = name == "rps_min_freq_mhz"
            other = read_int(os.path.join(os.path.dirname(path), "rps_max_freq_mhz" if low else "rps_min_freq_mhz"))
            if (low and value > other) or (not low and value < other):
                raise OSError(22, "EINVAL: min and max cross")
        real(path, value)
    return write


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(str(text))


def build_tree(root):
    """Fake sysfs: card0 is the B70 (its device is 0000:89:00.0) with a decoy gt/gt0 that must be skipped;
    card2 is the i915 iGPU."""
    pci = os.path.join(root, "sys", "devices", "pci0000:00")
    b70 = os.path.join(pci, B70_PCI)
    igpu = os.path.join(pci, "0000:00:02.0")
    names = ("rps_min_freq_mhz", "rps_max_freq_mhz", "rps_boost_freq_mhz", "rps_RPn_freq_mhz", "rps_RP0_freq_mhz")
    decoy = {name: 999 for name in names}
    real = dict(zip(names, (300, 2100, 1100, 300, 2100)), act_freq_mhz=600)
    for card, dev, values in (("card0", b70, decoy), ("card2", igpu, real)):
        card_dir = os.path.join(root, "sys", "class", "drm", card)
        os.makedirs(card_dir)
        os.makedirs(dev, exist_ok=True)
        os.symlink(dev, os.path.join(card_dir, "device"))
        for name, text in values.items():
            put(os.path.join(card_dir, "gt", "gt0", name), text)
    return os.path.join(root, "sys", "class", "drm", "card2", "gt", "gt0")


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp), "journal": os.path.join(tmp, "journal.jsonl"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def private_plugins(parent):
    """A plugins_dir holding a copy of only the igpu directory, never the real one."""
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "igpu"), os.path.join(dest, "igpu"),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def journal_writes(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        entries = [json.loads(line) for line in f]
    return [e for e in entries if e["event"] == "write" and e["reason"] == "ok"]


class IgpuTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="igpu")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.gt = build_tree(self.root)
        self.plugin = IgpuPlugin(root=self.root)

    def value(self, name):
        with open(os.path.join(self.gt, name)) as f:
            return int(f.read())

    def saved(self):
        with open(os.path.join(self.root, "var", "lib", "boardctl", "igpu-saved.json")) as f:
            return json.load(f)

    def test_bounds_read_live_and_decoy_card_ignored(self):
        put(os.path.join(self.gt, "rps_RPn_freq_mhz"), 350)
        put(os.path.join(self.gt, "rps_RP0_freq_mhz"), 2000)
        acts = {a.id: (a.min, a.max, a.unit) for a in self.plugin.actuators()}
        self.assertEqual(acts, {"rps_min_mhz": (350, 2000, "MHz"), "rps_max_mhz": (350, 2000, "MHz"),
                                "rps_boost_mhz": (350, 2000, "MHz")})

    def test_no_actuators_without_an_igpu(self):
        bare = IgpuPlugin(root=os.path.join(self.root, "absent"))
        self.assertEqual(bare.actuators(), [])
        self.assertIsNone(bare.floor("rps_min_mhz", {"igpu/rps_min_mhz": 900}))

    def test_floor_is_hardware_minimum_and_none_when_unreadable(self):
        readings = {"igpu/rps_max_mhz": 1900, "igpu/rps_boost_mhz": 1100}
        self.assertEqual(self.plugin.floor("rps_max_mhz", readings), 300)
        self.assertIsNone(self.plugin.floor("rps_max_mhz", {"igpu/rps_max_mhz": None}))

    def test_claim_saves_and_release_restores(self):
        self.plugin.claim("rps_max_mhz")
        self.assertEqual(self.saved(), {"rps_max_mhz": 2100})
        self.plugin.write("rps_max_mhz", 1800)
        self.assertEqual(self.value("rps_max_freq_mhz"), 1800)
        self.plugin.release("rps_max_mhz")
        self.assertEqual(self.value("rps_max_freq_mhz"), 2100)
        self.assertEqual(self.saved(), {})

    def test_write_moves_partner_instead_of_refusing(self):
        self.plugin.claim("rps_min_mhz")
        self.plugin.claim("rps_max_mhz")
        self.plugin.write("rps_max_mhz", 1000)  # min 300 stays below it
        self.plugin.write("rps_min_mhz", 1500)  # crosses max 1000: max moves to 1500 first
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), (1500, 1500))
        self.plugin.write("rps_max_mhz", 300)  # crosses min 1500: min moves to 300 first
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), (300, 300))

    def test_claim_keeps_prior_across_a_restart(self):
        self.plugin.claim("rps_max_mhz")  # prior 2100
        self.plugin.write("rps_max_mhz", 1800)
        restarted = IgpuPlugin(root=self.root)
        restarted.claim("rps_max_mhz")  # must keep 2100, not save 1800
        restarted.release("rps_max_mhz")
        self.assertEqual(self.value("rps_max_freq_mhz"), 2100)

    def test_pair_lowered_and_raised_from_either_start_ends_on_hardware(self):
        patch = mock.patch.object(igpu_mod, "_write_file", side_effect=kernel_pair(REAL_WRITE))
        patch.start()
        self.addCleanup(patch.stop)
        keys = [PREFIX + "rps_min_mhz", PREFIX + "rps_max_mhz"]
        cases = [((1000, 2000), (400, 800)),  # lower both: max goes first and crosses the min
                 ((400, 800), (1200, 2000))]  # raise both
        for start, target in cases:
            with self.subTest(start=start, target=target):
                tmp = tempfile.mkdtemp(prefix="igpupair")
                self.addCleanup(shutil.rmtree, tmp, True)
                gt = build_tree(tmp)
                put(os.path.join(gt, "rps_min_freq_mhz"), start[0])
                put(os.path.join(gt, "rps_max_freq_mhz"), start[1])
                core = Core(write_config(tmp, keys, {keys[0]: target[0], keys[1]: target[1]}))
                core.plugins["igpu"] = IgpuPlugin(root=tmp)
                core.plugin_enable("igpu", True, "test")
                core.tick()
                self.assertEqual(core.status()["plugins"]["igpu"]["state"], "running")
                self.assertEqual(
                    (self.value_in(gt, "rps_min_freq_mhz"), self.value_in(gt, "rps_max_freq_mhz")), target)
                core.shutdown()
                self.assertEqual(
                    (self.value_in(gt, "rps_min_freq_mhz"), self.value_in(gt, "rps_max_freq_mhz")), start)

    def test_held_low_yields_to_overridden_high_and_returns(self):
        low, high = PREFIX + "rps_min_mhz", PREFIX + "rps_max_mhz"
        put(os.path.join(self.gt, "rps_min_freq_mhz"), 2000)
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 2000)
        now = [100.0]
        core = Core(write_config(self.root, [low, high]))
        core.plugins["igpu"] = IgpuPlugin(root=self.root)
        core.plugin_enable("igpu", True, "test")
        core.clock = lambda: now[0]
        core.tick()
        core.set(high, 1500, "test")
        before = len(journal_writes(self.root))
        for _ in range(3):
            now[0] += 6.0  # past refresh_s, so every tick would rewrite an unchanged value
            core.tick()
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), (1500, 1500))
        settled = {}
        for e in journal_writes(self.root)[before:]:
            settled.setdefault(e["key"], set()).add(e["new"])
        self.assertEqual(settled, {low: {1500}, high: {1500}})
        core.clear(high, "test")
        for _ in range(2):
            now[0] += 6.0
            core.tick()
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), (2000, 2000))

    def value_in(self, gt, name):
        with open(os.path.join(gt, name)) as f:
            return int(f.read())

    def test_readback_mismatch_raises(self):
        skewed = lambda path, value: REAL_WRITE(path, value + 200)
        with mock.patch.object(igpu_mod, "_write_file", side_effect=skewed):
            with self.assertRaisesRegex(RuntimeError, "read back 1900"):
                self.plugin.write("rps_boost_mhz", 1700)

    def test_readback_mismatch_is_refused_not_a_fault(self):
        skewed = lambda path, value: REAL_WRITE(path, value + 200)
        with mock.patch.object(igpu_mod, "_write_file", side_effect=skewed):
            with self.assertRaises(Refused) as ctx:
                self.plugin.write("rps_boost_mhz", 1700)
        self.assertIs(type(ctx.exception), Refused)

    def test_an_unreadable_key_after_a_failed_write_keeps_its_pushed_partner(self):
        for aid in ("rps_min_mhz", "rps_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)

        def unreadable(path, value):  # the min's file holds text after every write, so it reads back as nothing
            REAL_WRITE(path, "x" if os.path.basename(path) == "rps_min_freq_mhz" else value)
        with mock.patch.object(igpu_mod, "_write_file", unreadable), self.assertRaises(Refused) as ctx:
            self.plugin.write("rps_min_mhz", 1500)  # the max is pushed 1000 -> 1500 first
        self.assertIn("the partner push stays", "".join(ctx.exception.__notes__))
        self.assertEqual(self.value("rps_max_freq_mhz"), 1500)

    def test_a_key_with_no_prior_reading_keeps_its_pushed_partner(self):
        for aid in ("rps_min_mhz", "rps_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)
        put(os.path.join(self.gt, "rps_min_freq_mhz"), "x")  # unreadable before the write, so no prior is read

        def lands_then_fails(path, value):  # the min's write lands, then reports an error
            REAL_WRITE(path, value)
            if os.path.basename(path) == "rps_min_freq_mhz":
                raise OSError(5, "EIO")
        with mock.patch.object(igpu_mod, "_write_file", lands_then_fails), self.assertRaises(OSError) as ctx:
            self.plugin.write("rps_min_mhz", 1500)
        self.assertIn("the partner push stays", "".join(ctx.exception.__notes__))
        self.assertEqual(self.value("rps_max_freq_mhz"), 1500)

    def test_a_bad_readback_puts_the_prior_back_on_a_raise_and_never_raises_a_lowering(self):
        stores = lambda path, value: REAL_WRITE(path, {1700: 2000, 600: 50}.get(value, value))
        with mock.patch.object(igpu_mod, "_write_file", side_effect=stores):
            with self.assertRaisesRegex(RuntimeError, "read back 2000"):
                self.plugin.write("rps_boost_mhz", 1700)
            self.assertEqual(self.value("rps_boost_freq_mhz"), 1100)  # the prior is back
            with self.assertRaisesRegex(RuntimeError, "read back 50"):
                self.plugin.write("rps_boost_mhz", 600)
            self.assertEqual(self.value("rps_boost_freq_mhz"), 50)  # the 1100 is never written back

    def test_a_failed_key_write_puts_a_raised_partner_back_and_never_a_lowered_one(self):
        def failing(name):
            def write(path, value):
                if os.path.basename(path) == name:
                    raise OSError(5, "EIO")
                REAL_WRITE(path, value)
            return write
        for aid in ("rps_min_mhz", "rps_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)
        with mock.patch.object(igpu_mod, "_write_file", failing("rps_min_freq_mhz")), self.assertRaises(OSError):
            self.plugin.write("rps_min_mhz", 1500)  # the max is pushed 1000 -> 1500, then the min write fails
        self.assertEqual(self.value("rps_max_freq_mhz"), 1000)
        put(os.path.join(self.gt, "rps_min_freq_mhz"), 900)
        with mock.patch.object(igpu_mod, "_write_file", failing("rps_max_freq_mhz")), self.assertRaises(OSError):
            self.plugin.write("rps_max_mhz", 500)  # the min is pushed 900 -> 500, then the max write fails
        self.assertEqual(self.value("rps_min_freq_mhz"), 500)

    def test_a_key_that_cannot_go_back_keeps_its_pushed_partner(self):
        for aid in ("rps_min_mhz", "rps_max_mhz"):
            self.plugin.claim(aid)
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)
        prior = self.value("rps_min_freq_mhz")

        def write(path, value):  # the min's 1500 lands as 1200, and putting its prior back fails
            if os.path.basename(path) == "rps_min_freq_mhz":
                if value == prior:
                    raise OSError(5, "EIO")
                value = 1200 if value == 1500 else value
            REAL_WRITE(path, value)
        with mock.patch.object(igpu_mod, "_write_file", write), self.assertRaises(RuntimeError):
            self.plugin.write("rps_min_mhz", 1500)
        self.assertEqual((self.value("rps_max_freq_mhz"), self.value("rps_min_freq_mhz")), (1500, 1200))

    def test_core_run_lists_floors_and_claims_nothing(self):
        core = Core(write_config(self.root, []))
        core.plugins["igpu"] = self.plugin
        core.plugin_enable("igpu", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        self.assertEqual(listed["igpu/rps_min_mhz"]["floor"], 300)
        self.assertEqual(listed["igpu/rps_boost_mhz"]["floor"], 300)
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
            core.plugins["igpu"] = IgpuPlugin(root=tmp)
            core.plugin_enable("igpu", True, "fuzz")
            for _ in range(6):
                core.tick()
            core.shutdown()
            for entry in journal_writes(tmp):
                lo, hi = BOUNDS[entry["key"].split("/", 1)[1]]
                self.assertTrue(lo <= entry["new"] <= hi, entry)
                writes += 1
        self.assertGreater(writes, 0)

    def test_claimed_partner_moves_on_release_and_both_priors_return(self):
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)
        before = (self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz"))
        self.plugin.claim("rps_min_mhz")
        self.plugin.claim("rps_max_mhz")
        self.plugin.write("rps_min_mhz", 1200)  # the claimed max moves up with it
        self.plugin.release("rps_max_mhz")  # sorted order: max first; its prior needs the claimed min down
        self.plugin.release("rps_min_mhz")
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), before)
        self.assertEqual(self.plugin._claimed, set())

    def test_unclaimed_partner_is_never_moved_and_the_written_key_yields(self):
        put(os.path.join(self.gt, "rps_max_freq_mhz"), 1000)
        self.plugin.claim("rps_min_mhz")  # the max stays unclaimed
        self.plugin.write("rps_min_mhz", 1500)  # crosses the unclaimed max: min yields to it
        self.assertEqual((self.value("rps_min_freq_mhz"), self.value("rps_max_freq_mhz")), (1000, 1000))

    def write_boot(self, boot, doc):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        os.makedirs(proc, exist_ok=True)
        with open(os.path.join(proc, "boot_id"), "w") as f:
            f.write(boot)
        path = os.path.join(self.root, "var", "lib", "boardctl", "igpu-saved.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        self.write_boot("boot-now", {"_boot_id": "boot-before", "rps_max_mhz": 1500})
        self.plugin.claim("rps_max_mhz")
        self.assertEqual(self.saved()["rps_max_mhz"], 2100)  # the hardware value, not the stale prior of a gone boot
        self.assertEqual(self.saved()["_boot_id"], "boot-now")

    def test_a_saved_prior_from_the_same_boot_is_kept(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "rps_max_mhz": 1500})
        self.plugin.claim("rps_max_mhz")
        self.assertEqual(self.saved()["rps_max_mhz"], 1500)


if __name__ == "__main__":
    unittest.main()
