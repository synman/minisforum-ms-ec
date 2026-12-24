"""xe_b70_oc tests: fake sysfs trees only; no real device and no service."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import Refused
from userspace.boardctl.plugins import xe_b70_oc as oc_mod
from userspace.boardctl.plugins.xe_b70_oc import XeB70OcPlugin
from userspace.boardctl.seed_parts import in_parts

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PREFIX = "xe-b70-oc/"
REAL_WRITE = oc_mod._write_file


def read_int(path):
    with open(path) as f:
        return int(f.read())


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(str(text))


def build_tree(root):
    """Fake sysfs: the B70 at 0000:89:00.0 with its GT and hwmon files (the xe-b70-power plugin's, for the isolation test)."""
    dev = os.path.join(root, "sys", "bus", "pci", "devices", oc_mod.PCI_NAME)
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
    return gt, hw


def build_oc(root, curve=((0, 601), (1, 700), (2, 1035))):
    """Fake OC files under tile0/gt0/oc."""
    oc = os.path.join(root, "sys", "bus", "pci", "devices", oc_mod.PCI_NAME, "tile0", "gt0", "oc")
    put(os.path.join(oc, "mem_speed"), 21000)
    put(os.path.join(oc, "temp_limit"), 100)
    put(os.path.join(oc, "vf_curve"), "".join(f"{i} {v}\n" for i, v in curve))
    return os.path.dirname(os.path.dirname(oc)), oc


class Kernel:
    """xe_gt_oc.c store semantics on fake files: refuse out of range, clamp a vf point and keep the unlisted ones.
    skew makes the device store something else, so a readback must fail."""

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
        else:
            REAL_WRITE(path, value)
        self.log.append((name, text))


def private_plugins(parent, *dirs):
    """A plugins_dir holding copies of only the named plugin directories, never the real ones."""
    dest = os.path.join(parent, "plugins")
    for d in dirs:
        shutil.copytree(os.path.join(PLUGINS_DIR, d), os.path.join(dest, d), ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None, *dirs):
    doc = {"plugins_dir": private_plugins(tmp, *(dirs or ("xe_b70_oc",))), "journal": os.path.join(tmp, "journal.jsonl"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


class XeB70OcTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xeoc")
        self.addCleanup(shutil.rmtree, self.root, True)
        build_tree(self.root)
        self.dev, self.oc = build_oc(self.root)
        self.now = [100.0]
        self.plugin = XeB70OcPlugin(root=self.root, clock=lambda: self.now[0])
        self.use(Kernel())

    def use(self, kernel):
        self.kernel = kernel
        patch = mock.patch.object(oc_mod, "_write_file", side_effect=kernel)
        patch.start()
        self.addCleanup(patch.stop)

    def act(self, aid):
        return {a.id: a for a in self.plugin.actuators()}.get(aid)

    def text(self, path):
        with open(path) as f:
            return f.read()

    def saved(self):
        with open(os.path.join(self.root, "var", "lib", "boardctl", "xe-b70-oc-saved.json")) as f:
            return json.load(f)

    def spy_reads(self, name="vf_curve"):
        seen, real = [], oc_mod._read

        def spy(path):
            if os.path.basename(path) == name:
                seen.append(name)
            return real(path)
        patch = mock.patch.object(oc_mod, "_read", side_effect=spy)
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def test_actuators_are_listed_only_with_their_files_and_vf_keys_come_from_the_curve(self):
        accepted = {a: (self.act(a).unit, self.act(a).min, self.act(a).max, self.act(a).safe, self.act(a).untargeted)
                    for a in ("mem_speed_mbps", "temp_limit_c")}
        self.assertEqual(accepted, {"mem_speed_mbps": ("Mbps", 14000, 21500, "handback", "hold"),
                                    "temp_limit_c": ("C", 60, 100, "handback", "hold")})
        self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf1_mv", "vf2_mv"])
        self.assertEqual((self.act("vf1_mv").unit, self.act("vf1_mv").min, self.act("vf1_mv").max), ("mV", 400, 1200))
        bare = tempfile.mkdtemp(prefix="xebare")
        self.addCleanup(shutil.rmtree, bare, True)
        build_tree(bare)
        self.assertEqual(XeB70OcPlugin(root=bare).actuators(), [])
        sparse = tempfile.mkdtemp(prefix="xesparse")
        self.addCleanup(shutil.rmtree, sparse, True)
        build_tree(sparse)
        sdev, soc = build_oc(sparse, curve=((5, 800), (9, 900)))
        os.remove(os.path.join(soc, "temp_limit"))
        self.assertEqual([a.id for a in XeB70OcPlugin(root=sparse).actuators()], ["mem_speed_mbps", "vf5_mv", "vf9_mv"])

    def test_claim_saves_then_takes_and_release_restores_the_prior(self):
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

    def test_a_claim_keeps_the_first_prior_across_a_restart(self):
        self.plugin.claim("temp_limit_c")
        self.plugin.write("temp_limit_c", 70)
        restarted = XeB70OcPlugin(root=self.root)
        restarted.claim("temp_limit_c")  # must keep 100, not save 70
        restarted.release("temp_limit_c")
        self.assertEqual(read_int(os.path.join(self.oc, "temp_limit")), 100)

    def test_write_takes_the_full_range_and_raises_outside_it(self):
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

    def test_write_equal_to_the_current_value_makes_no_device_write(self):
        for aid, same in (("mem_speed_mbps", 21000), ("temp_limit_c", 100), ("vf0_mv", 601)):
            self.plugin.claim(aid)
            self.plugin.write(aid, same)
            self.plugin.write(aid, same)
        self.assertEqual(self.kernel.log, [])

    def test_a_readback_that_differs_raises_refused(self):
        self.use(Kernel(skew=True))  # the device stores something else
        self.plugin.actuators()  # the curve is read at first use, as the core does when it enables the plugin
        for aid, value in (("mem_speed_mbps", 20000), ("temp_limit_c", 80), ("vf0_mv", 650)):
            with self.assertRaisesRegex(Refused, f"{aid} read back"):
                self.plugin.write(aid, value)

    def test_an_oserror_on_a_write_and_an_unreadable_readback_raise_refused(self):
        def refuse(path, value):
            raise OSError(16, "EBUSY")
        self.plugin.actuators()
        with mock.patch.object(oc_mod, "_write_file", side_effect=refuse):
            for aid, value in (("mem_speed_mbps", 20000), ("temp_limit_c", 80), ("vf0_mv", 650)):
                with self.assertRaisesRegex(Refused, "device refused"):
                    self.plugin.write(aid, value)

        def eproto_after(path, value):  # the store works, then the read answers EPROTO (a directory here)
            os.remove(path)
            os.mkdir(path)
        with mock.patch.object(oc_mod, "_write_file", side_effect=eproto_after):
            with self.assertRaisesRegex(Refused, "mem_speed_mbps read back None"):
                self.plugin.write("mem_speed_mbps", 20000)

    def test_a_claim_that_cannot_read_its_prior_raises_refused_and_saves_nothing(self):
        os.remove(os.path.join(self.oc, "mem_speed"))
        os.mkdir(os.path.join(self.oc, "mem_speed"))  # reading a directory fails like the EPROTO of an unstaged read
        self.assertIsNone(self.plugin.read()["mem_speed_mbps"])
        with self.assertRaisesRegex(Refused, "cannot read"):
            self.plugin.claim("mem_speed_mbps")
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    def test_oc_files_are_read_only_at_first_use_claim_write_and_release(self):
        seen = []
        real = oc_mod._read

        def spy(path):
            seen.append(os.path.basename(path))
            return real(path)
        with mock.patch.object(oc_mod, "_read", side_effect=spy):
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

    def test_the_load_runs_again_while_the_oc_directory_is_absent(self):
        shutil.rmtree(self.oc)  # boardctl started before b70-preferred.service inserted the patched xe
        self.assertEqual(self.plugin.actuators(), [])
        self.assertEqual(set(self.plugin.read().values()), {None})
        self.assertFalse(self.plugin._oc_loaded)
        build_oc(self.root)  # the module is inserted
        self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf1_mv", "vf2_mv"])
        self.assertTrue(self.plugin._oc_loaded)
        self.assertEqual(self.plugin.read(), {"mem_speed_mbps": 21000, "temp_limit_c": 100, "vf0_mv": 601, "vf1_mv": 700, "vf2_mv": 1035})

    def fail_curve(self):
        curve = os.path.join(self.oc, "vf_curve")
        os.remove(curve)
        os.mkdir(curve)  # the curve read fails (EISDIR stands in for the PCODE error)
        return curve

    def heal_curve(self, curve):
        os.rmdir(curve)
        put(curve, "0 601\n1 700\n2 1035\n")  # the device answers

    def count_reads(self):
        seen = []
        real = oc_mod._read

        def spy(path):
            seen.append(os.path.basename(path))
            return real(path)
        patch = mock.patch.object(oc_mod, "_read", side_effect=spy)
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def test_a_failed_curve_read_is_retried_no_sooner_than_30_s_and_then_lists_the_vf_keys(self):
        curve = self.fail_curve()
        seen = self.count_reads()
        for dt in (0, 10, 19.9):  # ticks inside 30 s of the failed load
            self.now[0] = 100.0 + dt
            self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c"])
            self.plugin.read()
        self.assertEqual(seen.count("vf_curve"), 1)
        self.assertFalse(self.plugin._oc_loaded)
        self.now[0] = 130.0
        self.plugin.actuators()
        self.assertEqual(seen.count("vf_curve"), 2)  # one more after 30 s
        self.heal_curve(curve)
        self.now[0] = 159.9
        self.assertEqual(len(self.plugin.actuators()), 2)  # still inside the spacing
        self.now[0] = 160.0
        self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf1_mv", "vf2_mv"])
        self.assertTrue(self.plugin._oc_loaded)

    def test_an_empty_or_unparsable_curve_is_a_failed_read_retried_after_30_s(self):
        curve = os.path.join(self.oc, "vf_curve")
        for now, text in ((100.0, ""), (130.0, "junk\n")):
            put(curve, text)
            self.now[0] = now
            self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c"])
            self.assertFalse(self.plugin._oc_loaded)
        put(curve, "0 601\n1 700\n2 1035\n")
        self.now[0] = 160.0
        self.assertEqual([a.id for a in self.plugin.actuators()], ["mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf1_mv", "vf2_mv"])
        self.assertTrue(self.plugin._oc_loaded)

    def test_a_point_the_next_good_curve_read_no_longer_lists_reads_none_not_its_stale_value(self):
        self.assertEqual(self.plugin.read()["vf2_mv"], 1035)  # the first-use load caches points 0 to 2
        put(os.path.join(self.oc, "vf_curve"), "0 601\n1 700\n")  # the next good read lists only 0 and 1
        self.now[0] += 2.0  # past CURVE_TTL_S, so the claim reads the curve again
        self.plugin.claim("vf0_mv")
        readings = self.plugin.read()
        self.assertEqual((readings["vf0_mv"], readings["vf1_mv"], readings["vf2_mv"]), (601, 700, None))

    def test_a_retry_does_not_read_the_cached_mem_speed_and_temp_limit_again(self):
        self.fail_curve()
        seen = self.count_reads()
        for now in (100.0, 130.0, 160.0):
            self.now[0] = now
            self.plugin.actuators()
        self.assertEqual((seen.count("mem_speed"), seen.count("temp_limit"), seen.count("vf_curve")), (1, 1, 3))

    def test_claims_and_releases_of_many_vf_keys_share_one_curve_read(self):
        build_oc(self.root, curve=tuple((i, 500 + i) for i in range(84)))
        reads = self.spy_reads()
        plugin = XeB70OcPlugin(root=self.root, clock=lambda: self.now[0])
        keys = [a.id for a in plugin.actuators() if a.id.startswith("vf")]
        self.assertEqual(len(keys), 84)
        for key in keys:
            plugin.claim(key)
        self.assertEqual(len(reads), 1)  # the first-use load read the curve; 84 claims reused it
        for key in keys:
            plugin.release(key)  # each prior equals the cache: nothing is written
        self.assertEqual((len(reads), self.kernel.log), (1, []))
        self.now[0] += 1.5  # older than the 1 s the cache is valid
        plugin.claim(keys[0])
        plugin.claim(keys[1])
        self.assertEqual(len(reads), 2)  # one refresh for both
        plugin.write(keys[0], 900)  # a write's readback re-reads the curve
        self.assertEqual(len(reads), 3)
        plugin.claim(keys[2])  # and refreshed the cache
        self.assertEqual(len(reads), 3)

    def test_core_run_lists_the_keys_and_claims_nothing(self):
        core = Core(write_config(self.root, []))
        core.plugins["xe-b70-oc"] = self.plugin
        core.plugin_enable("xe-b70-oc", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        for key in ("mem_speed_mbps", "temp_limit_c", "vf0_mv", "vf2_mv"):
            self.assertIn(PREFIX + key, listed)
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(self.kernel.log, [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "var")))

    def test_an_oc_eproto_on_claim_is_a_retry_and_the_gt_keys_stay_claimed(self):
        if not os.path.isdir(os.path.join(PLUGINS_DIR, "xe_b70_power")):
            self.skipTest("the xe_b70_power plugin directory is absent: no sibling plugin to isolate from")
        from userspace.boardctl.plugins.xe_b70_power import XeB70PowerPlugin
        tmp = os.path.join(self.root, "iso")
        build_tree(tmp)
        _, oc = build_oc(tmp)
        gt, mem = "xe-b70-power/gt_max_mhz", PREFIX + "mem_speed_mbps"
        now = [100.0]
        core = Core(write_config(tmp, [gt, mem], {gt: 2000, mem: 20000}, "xe_b70_power", "xe_b70_oc"))
        core.plugins["xe-b70-power"] = XeB70PowerPlugin(root=tmp)
        core.plugins["xe-b70-oc"] = XeB70OcPlugin(root=tmp)
        core.clock = lambda: now[0]
        for name in ("xe-b70-power", "xe-b70-oc"):
            core.plugin_enable(name, True, "test")  # the first-use load reads the staged value
        os.remove(os.path.join(oc, "mem_speed"))
        os.mkdir(os.path.join(oc, "mem_speed"))  # the claim's own read now answers EPROTO
        for _ in range(3):
            core.tick()
            now[0] += 6.0
        plugins = core.status()["plugins"]
        self.assertEqual((plugins["xe-b70-power"]["state"], plugins["xe-b70-oc"]["state"]), ("running", "running"))
        self.assertEqual(sorted(core.status()["claims"]), [gt])  # the OC claim waits, the GT claim stands
        self.assertEqual(read_int(os.path.join(tmp, "sys", "bus", "pci", "devices", "0000:89:00.0", "tile0", "gt0", "freq0", "max_freq")), 2000)
        os.rmdir(os.path.join(oc, "mem_speed"))
        with open(os.path.join(oc, "mem_speed"), "w") as f:
            f.write("21000")  # the value is staged: the next tick claims and writes it
        now[0] += 6.0
        core.tick()
        self.assertEqual(sorted(core.status()["claims"]), sorted([gt, mem]))
        self.assertEqual(read_int(os.path.join(oc, "mem_speed")), 20000)

    def test_a_failed_read_keeps_the_cached_value_so_a_hold_only_key_is_claimed_once_the_device_answers(self):
        # Hold-only (no target): the core claims a key only while it has a reading to hold at, and the OC files are
        # read only at first use, claim, write and release. A failed claim read must leave the cached value, or the
        # reading turns None and the key is never claimed again.
        tmp = os.path.join(self.root, "holdonly")
        build_tree(tmp)
        _, oc = build_oc(tmp)
        mem = PREFIX + "mem_speed_mbps"
        now = [100.0]
        core = Core(write_config(tmp, [mem], None, "xe_b70_oc"))
        core.plugins["xe-b70-oc"] = XeB70OcPlugin(root=tmp)
        core.clock = lambda: now[0]
        core.plugin_enable("xe-b70-oc", True, "test")  # the first-use load caches the staged value
        os.remove(os.path.join(oc, "mem_speed"))
        os.mkdir(os.path.join(oc, "mem_speed"))  # the claim's own read now answers EPROTO
        core.tick()
        now[0] += 6.0
        self.assertEqual(core.status()["claims"], {})
        self.assertIsNotNone(core.readings.get(mem))  # the cached value still stands
        os.rmdir(os.path.join(oc, "mem_speed"))
        with open(os.path.join(oc, "mem_speed"), "w") as f:
            f.write("21000")
        core.tick()
        self.assertEqual(sorted(core.status()["claims"]), [mem])

    @in_parts(100, 2)
    def test_core_fuzz_every_device_write_lies_within_the_live_bounds_and_none_repeats_a_value(self, seeds):
        writes = 0
        ranges = {"mem_speed_mbps": (14000, 21500), "temp_limit_c": (60, 100),
                  "vf0_mv": (400, 1200), "vf1_mv": (400, 1200), "vf2_mv": (400, 1200)}
        for seed in seeds:
            rng = random.Random(seed)
            tmp = os.path.join(self.root, f"seed{seed}")
            build_tree(tmp)
            dev, oc = build_oc(tmp)
            kernel = Kernel()
            patch = mock.patch.object(oc_mod, "_write_file", side_effect=kernel)
            patch.start()
            self.addCleanup(patch.stop)
            targets = {PREFIX + k: (rng.randint(-5000, 30000) if rng.random() < 0.25 else rng.randint(lo - 3, hi + 3))
                       for k, (lo, hi) in ranges.items()}
            now = [100.0]
            core = Core(write_config(tmp, list(targets), targets))
            core.plugins["xe-b70-oc"] = XeB70OcPlugin(root=tmp)
            core.plugin_enable("xe-b70-oc", True, "fuzz")
            core.clock = lambda: now[0]
            for _ in range(6):
                now[0] += 6.0  # past refresh_s: every tick rewrites each claimed key
                core.tick()
            core.shutdown()
            patch.stop()
            self.assertEqual(kernel.dups, [], seed)
            for name, text in kernel.log:
                lo, hi = {"mem_speed": (14000, 21500), "temp_limit": (60, 100), "vf_curve": (400, 1200)}[name]
                self.assertTrue(lo <= int(text.split()[-1]) <= hi, (seed, name, text))
                writes += 1
            self.assertEqual((read_int(os.path.join(oc, "mem_speed")), read_int(os.path.join(oc, "temp_limit"))),
                             (21000, 100), seed)  # shutdown released every key to its prior
        self.assertGreater(writes, 0)


if __name__ == "__main__":
    unittest.main()
