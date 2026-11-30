"""cpu_power tests: fake RAPL trees and fake service checks only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins import cpu_power as cpu_power_mod
from userspace.boardctl.plugins.cpu_power import MMIO_KEYS, OWNER, UNBOUNDED_W, CpuPowerPlugin

NAME = "cpu-power"
MODULE = "userspace.boardctl.plugins.cpu_power"
REAL_PUT = cpu_power_mod._put
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RAPL = "sys/class/powercap/intel-rapl:0"
SAVED = "var/lib/boardctl/cpu-power-saved.json"
MMIO = "sys/class/powercap/intel-rapl-mmio:0"


def make_tree(root, pl1=90, pl2=110, rapl_max=55, range_w=125):
    """A fake intel-rapl:0 under root. rapl_max is the constraint_0_max_power_uw file: 55 W sits below the live PL1,
    so the bound falls back to the zone's max_power_range_uw, which is range_w."""
    rapl = os.path.join(root, RAPL)
    os.makedirs(rapl, exist_ok=True)
    files = {"constraint_0_power_limit_uw": pl1 * 1_000_000, "constraint_1_power_limit_uw": pl2 * 1_000_000,
             "constraint_0_max_power_uw": rapl_max * 1_000_000, "max_power_range_uw": range_w * 1_000_000,
             "constraint_0_time_window_us": 1_000_000, "constraint_1_time_window_us": 2440}
    for name, value in files.items():
        with open(os.path.join(rapl, name), "w") as f:
            f.write(f"{value}\n")
    return root


def kernel_pair(real):
    """RAPL has no order check of its own; this fake refuses PL1 above PL2 and PL2 below PL1, as the pair requires."""
    def put(path, text):
        name = os.path.basename(path)
        if name in ("constraint_0_power_limit_uw", "constraint_1_power_limit_uw"):
            pl1 = read_w(os.path.join(os.path.dirname(path), "constraint_0_power_limit_uw"))
            pl2 = read_w(os.path.join(os.path.dirname(path), "constraint_1_power_limit_uw"))
            new = int(text) // 1_000_000
            if (name.startswith("constraint_0") and new > pl2) or (name.startswith("constraint_1") and new < pl1):
                raise OSError(22, "EINVAL: PL1 and PL2 cross")
        real(path, text)
    return put


def read_w(path):
    with open(path) as f:
        return int(f.read()) // 1_000_000


def limit(root, aid):
    name = {"pl1_w": "constraint_0_power_limit_uw", "pl2_w": "constraint_1_power_limit_uw"}[aid]
    with open(os.path.join(root, RAPL, name)) as f:
        return int(f.read()) // 1_000_000


def saved(root):
    with open(os.path.join(root, SAVED)) as f:
        return json.load(f)


def make_mmio(root, limits=(90, 110, 230), maxes=(55, 0, 0), range_w=None):
    """A fake intel-rapl-mmio:0 shaped like the board's: constraint_N_max_power_uw holds 55 W then 0 W, no zone
    max_power_range_uw unless range_w is given, no min files. A limit of None leaves that constraint out."""
    zone = os.path.join(root, MMIO)
    os.makedirs(zone, exist_ok=True)
    for n, (lim, mx) in enumerate(zip(limits, maxes)):
        if lim is not None:
            put_uw(root, f"constraint_{n}_power_limit_uw", lim * 1_000_000)
            put_uw(root, f"constraint_{n}_max_power_uw", mx * 1_000_000)
    if range_w is not None:
        put_uw(root, "max_power_range_uw", range_w * 1_000_000)
    return root


def put_uw(root, name, uw, zone=MMIO):
    with open(os.path.join(root, zone, name), "w") as f:
        f.write(f"{uw}\n")


def mmio_limit(root, aid):
    return read_w(os.path.join(root, MMIO, f"constraint_{MMIO_KEYS.index(aid)}_power_limit_uw"))


def fake(root, service_active=lambda unit: False):
    return CpuPowerPlugin(root=root, service_active=service_active)


def private_plugins(parent):
    """A plugins_dir holding a copy of only this plugin, never the real plugins directory."""
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "cpu_power"), os.path.join(dest, "cpu_power"),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp), "plugins": {NAME: {"enabled": True}},
           "journal": os.path.join(tmp, "journal.jsonl"), "socket": os.path.join(tmp, "boardctl.sock"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def journal_events(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        return [json.loads(line) for line in f if line.strip()]


class CpuPowerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpupower")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def test_bounds_are_read_from_the_device_and_the_rapl_max_file_is_ignored(self):
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual(set(acts), {"pl1_w", "pl2_w"})
        self.assertEqual({a.id: a.below for a in acts.values()}, {"pl1_w": "pl2_w", "pl2_w": ""})
        for a in acts.values():  # the max file reads 55 W, below the live 90 W: the zone range 125 W bounds it
            self.assertEqual((a.unit, a.min, a.max, a.safe), ("W", 0, 125, "handback"))

    def test_constraint_max_at_or_above_the_limit_bounds_the_setter(self):
        for name, watts in (("constraint_0_max_power_uw", 150), ("constraint_0_min_power_uw", 20)):
            with open(os.path.join(self.root, RAPL, name), "w") as f:  # 150 W is at or above the live 90 W PL1
                f.write(f"{watts * 1_000_000}\n")
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual((acts["pl1_w"].min, acts["pl1_w"].max), (20, 150))
        self.assertEqual((acts["pl2_w"].min, acts["pl2_w"].max), (0, 125))  # no pl2 constraint max: zone range

    def test_writing_below_the_constraint_max_does_not_make_it_the_ceiling(self):
        with open(os.path.join(self.root, RAPL, "constraint_0_max_power_uw"), "w") as f:
            f.write(f"{55 * 1_000_000}\n")  # 55 W is below the 90 W prior: the zone range 125 W stays the ceiling
        p = fake(self.root)
        p.claim("pl1_w")
        p.claim("pl2_w")
        p.write("pl1_w", 10)  # the live limit now sits below the 55 W file; the ceiling must not follow it
        p.write("pl1_w", 120)
        self.assertEqual(limit(self.root, "pl1_w"), 120)

    def test_setter_takes_10_and_200_W_when_the_device_allows_them(self):
        root = make_tree(tempfile.mkdtemp(prefix="cpupower-wide"), range_w=200)
        self.addCleanup(shutil.rmtree, root, True)
        p = fake(root)
        p.write("pl1_w", 10)  # the old fixed 15 W floor refused this
        self.assertEqual(limit(root, "pl1_w"), 10)
        p.write("pl2_w", 200)  # the old fixed 125 W ceiling refused this
        self.assertEqual(limit(root, "pl2_w"), 200)

    def test_readings(self):
        self.assertEqual(fake(self.root).read(),
                         {"pl1_w": 90, "pl2_w": 110, "mmio_pl1_w": None, "mmio_pl2_w": None, "mmio_pl4_w": None,
                          "pl1_window_s": 1.0, "pl2_window_s": 0.00244})

    def test_floor_is_min_and_none_when_unreadable(self):
        p = fake(self.root)
        self.assertEqual(p.floor("pl1_w", {"cpu-power/pl1_w": 90}), 0)
        self.assertIsNone(p.floor("pl1_w", {"cpu-power/pl1_w": None}))
        self.assertIsNone(p.floor("pl2_w", {}))

    def test_claim_saves_prior_and_release_restores_it(self):
        p = fake(self.root)
        p.claim("pl1_w")
        p.claim("pl2_w")
        self.assertEqual(saved(self.root), {"pl1_w": 90, "pl2_w": 110})
        self.assertEqual(limit(self.root, "pl1_w"), 90)  # claim takes nothing itself; the core writes next
        p.write("pl1_w", 60)
        p.release("pl1_w")
        self.assertEqual(limit(self.root, "pl1_w"), 90)
        self.assertEqual(saved(self.root), {"pl2_w": 110})

    def test_claim_keeps_the_original_prior_across_a_restart(self):
        fake(self.root).claim("pl1_w")
        fake(self.root).write("pl1_w", 60)
        restarted = fake(self.root)
        restarted.claim("pl1_w")  # must keep 90 from the first claim, not save 60
        restarted.release("pl1_w")
        self.assertEqual(limit(self.root, "pl1_w"), 90)

    def test_claim_refused_while_powerguard_is_active(self):
        with self.assertRaisesRegex(RuntimeError, "ultra-powerguard.service"):
            fake(self.root, lambda unit: unit == OWNER).claim("pl2_w")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))
        fake(self.root, lambda unit: False).claim("pl2_w")  # owner down: the claim is allowed

    def test_write_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the write is silently dropped
            with self.assertRaisesRegex(RuntimeError, "reads back 90"):
                p.write("pl1_w", 60)
        p.write("pl1_w", 60)
        self.assertEqual(limit(self.root, "pl1_w"), 60)

    def test_pair_write_moves_partner_instead_of_refusing(self):
        p = fake(self.root)  # PL1 90, PL2 110
        p.claim("pl1_w")
        p.claim("pl2_w")
        p.write("pl1_w", 120)  # above PL2: PL2 moves to 120 first
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (120, 120))
        p.write("pl2_w", 80)  # below PL1 120: PL1 moves to 80 first
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (80, 80))

    def test_pair_lowered_and_raised_from_either_start_ends_on_hardware(self):
        patch = mock.patch(f"{MODULE}._put", side_effect=kernel_pair(REAL_PUT))
        patch.start()
        self.addCleanup(patch.stop)
        cases = [((40, 60), (100, 120)),  # raise both: PL1 goes first and crosses PL2
                 ((100, 120), (40, 60))]  # lower both
        for start, target in cases:
            with self.subTest(start=start, target=target):
                tmp = tempfile.mkdtemp(prefix="cpupower-pair")
                self.addCleanup(shutil.rmtree, tmp, True)
                root = make_tree(tmp, pl1=start[0], pl2=start[1], rapl_max=125)  # a device max at or above both starts
                p = fake(root)
                p.claim("pl1_w")
                p.claim("pl2_w")
                p.write("pl1_w", target[0])
                p.write("pl2_w", target[1])
                self.assertEqual((limit(root, "pl1_w"), limit(root, "pl2_w")), target)
                p.release("pl1_w")
                p.release("pl2_w")
                self.assertEqual((limit(root, "pl1_w"), limit(root, "pl2_w")), start)

    def test_write_bounds_and_unreadable_pair_refuse(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 0-125"):
            p.write("pl2_w", 130)
        with self.assertRaisesRegex(RuntimeError, "outside 0-125"):
            p.write("pl1_w", -1)
        os.remove(os.path.join(self.root, RAPL, "constraint_1_power_limit_uw"))
        with self.assertRaisesRegex(RuntimeError, "cannot read PL1 and PL2"):
            p.write("pl1_w", 60)

    def test_release_without_a_saved_value_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no saved prior value"):
            fake(self.root).release("pl1_w")

    def test_core_lists_floors_and_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))
        core.plugins[NAME] = fake(self.root)  # the real plugin reads /; the test reads its own tree
        core.tick()
        status, actuators = core.status(), core.listing()["actuators"]
        self.assertEqual(status["plugins"][NAME]["state"], "running")
        self.assertEqual(status["claims"], {})
        self.assertEqual(actuators["cpu-power/pl1_w"]["floor"], 0)
        self.assertEqual(actuators["cpu-power/pl2_w"]["floor"], 0)
        self.assertEqual(limit(self.root, "pl1_w"), 90)
        self.assertEqual(limit(self.root, "pl2_w"), 110)

    def test_fuzz_every_plugin_write_lies_within_bounds(self):
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpupower-fuzz") as tmp:
                root = make_tree(tmp)
                p = fake(root)
                p.claim("pl1_w")
                p.claim("pl2_w")
                for _ in range(4):
                    for aid in ("pl1_w", "pl2_w"):
                        value = rng.randint(-50, 250)  # in and out of the device's 0-125 W range
                        if 0 <= value <= 125:
                            p.write(aid, value)
                            writes += 1
                            self.assertEqual(limit(root, aid), value)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "outside 0-125"):
                                p.write(aid, value)
                        self.assertTrue(all(0 <= limit(root, k) <= 125 for k in ("pl1_w", "pl2_w")))
        self.assertGreaterEqual(writes, 100)

    def test_owner_active_raises_owner_active_and_claims_nothing(self):
        with self.assertRaises(OwnerActive):
            fake(self.root, lambda unit: unit == OWNER).claim("pl1_w")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    def test_prior_is_the_first_saved_prior_across_a_restart(self):
        self.assertIsNone(fake(self.root).prior("pl1_w"))
        fake(self.root).claim("pl1_w")  # saves 90
        fake(self.root).write("pl1_w", 60)
        restarted = fake(self.root)
        self.assertEqual(restarted.prior("pl1_w"), 90)  # not the 60 W it was written to
        self.assertIsNone(restarted.prior("pl2_w"))

    def test_core_managing_only_the_pair_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=["cpu-power/pl1_w", "cpu-power/pl2_w"]))
        core.plugins[NAME] = fake(self.root)
        core.tick()
        core.tick()
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (90, 110))
        self.assertTrue(any("budget needs all four keys" in e.get("reason", "") for e in journal_events(self.tmp)))

    def test_claimed_partner_moves_on_release_and_both_priors_return(self):
        p = fake(self.root)
        p.claim("pl1_w")
        p.claim("pl2_w")
        p.write("pl2_w", 60)  # the claimed PL1 moves down with it
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (60, 60))
        p.release("pl1_w")  # sorted order: PL1 first; its prior 90 needs the claimed PL2 up
        p.release("pl2_w")
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (90, 110))
        self.assertEqual(p._claimed, set())

    def test_unclaimed_partner_is_never_moved(self):
        p = fake(self.root)
        p.claim("pl1_w")  # PL2 stays unclaimed
        p.write("pl1_w", 120)  # above the unclaimed PL2 at 110: PL1 yields to it
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (110, 110))

    def write_boot(self, boot, doc):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        os.makedirs(proc, exist_ok=True)
        with open(os.path.join(proc, "boot_id"), "w") as f:
            f.write(boot)
        path = os.path.join(self.root, "var", "lib", "boardctl", "cpu-power-saved.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        self.write_boot("boot-now", {"_boot_id": "boot-before", "pl1_w": 70})
        p = fake(self.root)
        p.claim("pl1_w")
        self.assertEqual(saved(self.root)["pl1_w"], 90)  # the hardware value, not the stale prior of a gone boot
        self.assertEqual(saved(self.root)["_boot_id"], "boot-now")

    def test_a_saved_prior_from_the_same_boot_is_kept(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "pl1_w": 70})
        p = fake(self.root)
        p.claim("pl1_w")
        self.assertEqual(saved(self.root)["pl1_w"], 70)


class MmioTests(unittest.TestCase):
    """The MMIO zone's three limits: bounds, listing, claim, write, release, readings, and the Core."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpupower-mmio")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_mmio(make_tree(self.tmp))  # the MSR zone beside it, with its own range of 125 W

    def acts(self, root=None):
        return {a.id: a for a in fake(root or self.root).actuators() if a.id in MMIO_KEYS}

    def count_puts(self):
        calls = []

        def put(path, text):
            calls.append((os.path.basename(path), text))
            REAL_PUT(path, text)
        patch = mock.patch(f"{MODULE}._put", put)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def test_bounds_are_read_live_from_the_mmio_zone(self):
        for a in self.acts().values():  # max file 55 W or 0 W below the prior, no zone range: only the sentinel is left
            self.assertEqual((a.unit, a.min, a.max, a.safe, a.untargeted, a.below), ("W", 0, UNBOUNDED_W, "handback", "hold", ""))
        put_uw(self.root, "max_power_range_uw", 200_000_000)  # the zone range appears: the bound follows the fake
        self.assertEqual({k: (a.min, a.max) for k, a in self.acts().items()}, {k: (0, 200) for k in MMIO_KEYS})
        put_uw(self.root, "max_power_range_uw", 150_000_000)
        self.assertEqual({a.max for a in self.acts().values()}, {150})
        put_uw(self.root, "constraint_0_max_power_uw", 180_000_000)  # at or above the live 90 W: it bounds mmio_pl1_w
        put_uw(self.root, "constraint_0_min_power_uw", 20_000_000)
        acts = self.acts()
        self.assertEqual((acts["mmio_pl1_w"].min, acts["mmio_pl1_w"].max), (20, 180))
        self.assertEqual((acts["mmio_pl2_w"].min, acts["mmio_pl2_w"].max), (0, 150))  # constraint_1 max file reads 0 W
        self.assertEqual((acts["mmio_pl4_w"].min, acts["mmio_pl4_w"].max), (0, 150))

    def test_each_zone_reads_its_own_files(self):
        put_uw(self.root, "max_power_range_uw", 200_000_000)
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual((acts["pl1_w"].max, acts["mmio_pl1_w"].max), (125, 200))  # MSR range 125 W, MMIO range 200 W

    def test_a_key_is_listed_only_when_its_limit_file_exists(self):
        self.assertEqual(set(self.acts()), set(MMIO_KEYS))
        os.remove(os.path.join(self.root, MMIO, "constraint_2_power_limit_uw"))
        self.assertEqual(set(self.acts()), {"mmio_pl1_w", "mmio_pl2_w"})
        shutil.rmtree(os.path.join(self.root, MMIO))
        self.assertEqual(self.acts(), {})
        self.assertEqual({a.id for a in fake(self.root).actuators()}, {"pl1_w", "pl2_w"})

    def test_claim_saves_the_prior_then_release_restores_it(self):
        p = fake(self.root)
        for aid in MMIO_KEYS:
            p.claim(aid)
        self.assertEqual(saved(self.root), {"mmio_pl1_w": 90, "mmio_pl2_w": 110, "mmio_pl4_w": 230})
        self.assertEqual(mmio_limit(self.root, "mmio_pl4_w"), 230)  # claim takes nothing itself
        p.write("mmio_pl4_w", 60)
        p.write("mmio_pl1_w", 40)
        self.assertEqual((mmio_limit(self.root, "mmio_pl1_w"), mmio_limit(self.root, "mmio_pl4_w")), (40, 60))
        p.release("mmio_pl4_w")
        self.assertEqual(mmio_limit(self.root, "mmio_pl4_w"), 230)
        self.assertEqual(saved(self.root), {"mmio_pl1_w": 90, "mmio_pl2_w": 110})
        restarted = fake(self.root)  # the first prior survives a restart: a second claim keeps 90, not the 40 written
        restarted.claim("mmio_pl1_w")
        restarted.release("mmio_pl1_w")
        self.assertEqual(mmio_limit(self.root, "mmio_pl1_w"), 90)

    def test_claim_is_refused_while_the_owner_is_active(self):
        for aid in MMIO_KEYS:
            with self.assertRaises(OwnerActive):
                fake(self.root, lambda unit: unit == OWNER).claim(aid)
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))
        fake(self.root).claim("mmio_pl2_w")  # owner down: allowed

    def test_a_readback_mismatch_raises_on_write_and_on_release(self):
        p = fake(self.root)
        p.claim("mmio_pl2_w")
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the device drops every write
            with self.assertRaisesRegex(RuntimeError, "reads back 110"):
                p.write("mmio_pl2_w", 60)
        p.write("mmio_pl2_w", 60)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            with self.assertRaisesRegex(RuntimeError, "reads back 60"):
                p.release("mmio_pl2_w")
        self.assertEqual(saved(self.root), {"mmio_pl2_w": 110})  # a failed release keeps the prior
        p.release("mmio_pl2_w")
        self.assertEqual(mmio_limit(self.root, "mmio_pl2_w"), 110)

    def test_a_readback_one_watt_off_raises(self):
        def off_by_one(path, text):
            REAL_PUT(path, str(int(text) + 1_000_000))
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", off_by_one):
            with self.assertRaisesRegex(RuntimeError, "reads back 61"):
                p.write("mmio_pl1_w", 60)

    def test_a_write_equal_to_the_current_value_makes_no_device_write(self):
        calls = self.count_puts()
        p = fake(self.root)
        p.claim("mmio_pl1_w")
        p.write("mmio_pl1_w", 90)  # the live limit already
        self.assertEqual(calls, [])
        p.write("mmio_pl1_w", 70)
        p.write("mmio_pl1_w", 70)
        p.write("mmio_pl1_w", 70)
        self.assertEqual(calls, [("constraint_0_power_limit_uw", "70000000")])
        p.write("mmio_pl1_w", 90)
        self.assertEqual(len(calls), 2)

    def test_a_value_outside_the_live_bounds_raises_and_writes_nothing(self):
        put_uw(self.root, "max_power_range_uw", 125_000_000)
        put_uw(self.root, "constraint_1_min_power_uw", 20_000_000)
        calls = self.count_puts()
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 0-125"):
            p.write("mmio_pl4_w", 126)
        with self.assertRaisesRegex(RuntimeError, "outside 0-125"):
            p.write("mmio_pl4_w", -1)
        with self.assertRaisesRegex(RuntimeError, "outside 20-125"):
            p.write("mmio_pl2_w", 19)
        p.write("mmio_pl4_w", 125)  # the bounds themselves are in range
        p.write("mmio_pl2_w", 20)
        self.assertEqual(len(calls), 2)

    def test_an_unbounded_device_takes_the_whole_write_range(self):
        p = fake(self.root)  # no zone range and a constraint max below the limit: only the sentinel bounds it
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
            p.write("mmio_pl4_w", UNBOUNDED_W + 1)
        p.write("mmio_pl4_w", 500)  # far above the 125 W of the MSR zone: nothing narrows it
        self.assertEqual(mmio_limit(self.root, "mmio_pl4_w"), 500)

    def test_mmio_keys_move_no_partner_and_no_msr_key(self):
        p = fake(self.root)
        for aid in MMIO_KEYS:
            p.claim(aid)
        p.write("mmio_pl1_w", 200)  # above the mmio_pl2_w limit of 110 W: no pairing, nothing yields or moves
        p.write("mmio_pl2_w", 20)  # below mmio_pl1_w
        self.assertEqual([mmio_limit(self.root, a) for a in MMIO_KEYS], [200, 20, 230])
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (90, 110))

    def test_readings_are_numbers_and_none_when_unreadable(self):
        out = fake(self.root).read()
        self.assertEqual({k: out[k] for k in MMIO_KEYS}, {"mmio_pl1_w": 90, "mmio_pl2_w": 110, "mmio_pl4_w": 230})
        self.assertEqual(set(out), {"pl1_w", "pl2_w", "pl1_window_s", "pl2_window_s", *MMIO_KEYS})
        os.remove(os.path.join(self.root, MMIO, "constraint_2_power_limit_uw"))
        with open(os.path.join(self.root, MMIO, "constraint_1_power_limit_uw"), "w") as f:
            f.write("not a number\n")
        out = fake(self.root).read()
        self.assertEqual({k: out[k] for k in MMIO_KEYS}, {"mmio_pl1_w": 90, "mmio_pl2_w": None, "mmio_pl4_w": None})

    def test_floor_is_the_live_min_and_none_when_unreadable(self):
        put_uw(self.root, "constraint_2_min_power_uw", 15_000_000)
        p = fake(self.root)
        self.assertEqual(p.floor("mmio_pl4_w", {"cpu-power/mmio_pl4_w": 230}), 15)
        self.assertEqual(p.floor("mmio_pl1_w", {"cpu-power/mmio_pl1_w": 90}), 0)
        self.assertIsNone(p.floor("mmio_pl1_w", {"cpu-power/mmio_pl1_w": None}))

    def test_core_with_nothing_managed_lists_the_keys_and_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))  # a private plugins dir holding only this plugin
        core.plugins[NAME] = fake(self.root)
        core._load_acts(NAME)  # the table the core read at start came from the real plugin on /
        core.tick()
        core.tick()
        actuators = core.listing()["actuators"]
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
        for aid in MMIO_KEYS:
            self.assertEqual(actuators[f"{NAME}/{aid}"]["floor"], 0)
        self.assertEqual([mmio_limit(self.root, a) for a in MMIO_KEYS], [90, 110, 230])
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (90, 110))

    def test_core_fuzz_every_device_write_lies_within_bounds_and_repeats_nothing(self):
        bad, total = [], 0
        keys = [f"{NAME}/{a}" for a in MMIO_KEYS]
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpupower-mmiofuzz") as tmp:
                root = make_mmio(os.path.join(tmp, "root"), limits=tuple(rng.randint(1, 125) for _ in keys), range_w=125)
                start = [mmio_limit(root, a) for a in MMIO_KEYS]
                # the live bound: constraint_0's max file (55 W) when it is at or above the starting limit, else the 125 W range
                hi = [55 if start[0] <= 55 else 125, 125, 125]
                targets = {k: rng.randint(-50, 250) for k in keys if rng.random() < 0.7}  # in and out of 0-125 W
                core = Core(write_config(tmp, manage=keys, targets=targets))
                core.plugins[NAME] = fake(root)
                now = [0.0]
                core.clock = lambda: now[0]

                def checked(path, text):
                    new = int(text) // 1_000_000
                    n = int(os.path.basename(path).split("_")[1])
                    if not 0 <= new <= hi[n] or new == read_w(path):  # a write outside the live bounds, or repeating the value
                        bad.append((seed, os.path.basename(path), new))
                    REAL_PUT(path, text)
                with mock.patch(f"{MODULE}._put", checked):
                    for _ in range(5):  # refresh_s elapses between ticks: every claimed key is rewritten each tick
                        core.tick()
                        now[0] += 60
                self.assertEqual(sorted(core.status()["claims"]), sorted(keys))
                for i, key in enumerate(keys):
                    want = min(max(targets[key], 0), hi[i]) if key in targets else start[i]
                    self.assertEqual(mmio_limit(root, MMIO_KEYS[i]), want)
                    total += 1
        self.assertEqual(bad, [])
        self.assertEqual(total, 300)


if __name__ == "__main__":
    unittest.main()
