"""cpu_power tests: fake RAPL trees and fake service checks only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins import cpu_power as cpu_power_mod
from userspace.boardctl.plugins.cpu_power import OWNER, UNBOUNDED_W, CpuPowerPlugin

NAME = "cpu-power"
MODULE = "userspace.boardctl.plugins.cpu_power"
REAL_PUT = cpu_power_mod._put
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RAPL = "sys/class/powercap/intel-rapl:0"
SAVED = "var/lib/boardctl/cpu-power-saved.json"


def make_tree(root, pl1=90, pl2=110, rapl_max=55, range_w=125):
    """A fake intel-rapl:0 under root. rapl_max is the constraint_0_max_power_uw file: 55 W sits below the live PL1.
    range_w is max_power_range_uw, the range of the zone's power reading: it bounds nothing."""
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


def put_uw(root, name, uw):
    with open(os.path.join(root, RAPL, name), "w") as f:
        f.write(f"{uw}\n")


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

    def test_bounds_are_zero_to_unbounded_and_neither_range_nor_max_file_bounds(self):
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual(set(acts), {"pl1_w", "pl2_w"})
        self.assertEqual({a.id: a.below for a in acts.values()}, {"pl1_w": "pl2_w", "pl2_w": ""})
        for a in acts.values():  # the range file reads 125 W and the max file 55 W: neither is the bound
            self.assertEqual((a.unit, a.min, a.max, a.safe), ("W", 0, UNBOUNDED_W, "handback"))
        put_uw(self.root, "constraint_0_max_power_uw", 150_000_000)
        put_uw(self.root, "constraint_0_min_power_uw", 20_000_000)
        put_uw(self.root, "max_power_range_uw", 140_000_000)
        acts = {a.id: (a.min, a.max) for a in fake(self.root).actuators()}
        self.assertEqual(acts, {"pl1_w": (20, UNBOUNDED_W), "pl2_w": (0, UNBOUNDED_W)})
        os.remove(os.path.join(self.root, RAPL, "max_power_range_uw"))
        self.assertEqual({a.max for a in fake(self.root).actuators()}, {UNBOUNDED_W})

    def test_a_present_max_power_range_does_not_bound_a_write(self):
        p = fake(self.root)  # max_power_range_uw reads 125 W: a reading's range, not a limit's
        p.claim("pl1_w")
        p.claim("pl2_w")
        p.write("pl1_w", 130)  # above the range file
        p.write("pl2_w", 500)
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (130, 500))

    def test_a_value_above_the_constraint_file_is_accepted_and_the_file_is_a_reading(self):
        p = fake(self.root)  # constraint_0_max_power_uw reads 55 W under the live 90 W PL1
        self.assertEqual(p.read()["pl1_w_constraint_max_w"], 55)
        self.assertIsNone(p.read()["pl2_w_constraint_max_w"])  # no file
        put_uw(self.root, "constraint_1_max_power_uw", 0)
        self.assertIsNone(p.read()["pl2_w_constraint_max_w"])  # 0 W is no maximum
        p.claim("pl1_w")
        p.claim("pl2_w")
        p.write("pl1_w", 10)  # below the 55 W file, then far above it
        p.write("pl1_w", 120)
        self.assertEqual(limit(self.root, "pl1_w"), 120)
        self.assertEqual(p.read()["pl1_w_constraint_max_w"], 55)  # a reading, unchanged by the write

    def test_setter_takes_10_and_200_W_whatever_the_range_file_says(self):
        root = make_tree(tempfile.mkdtemp(prefix="cpupower-wide"), range_w=100)
        self.addCleanup(shutil.rmtree, root, True)
        p = fake(root)
        p.write("pl1_w", 10)  # the old fixed 15 W floor refused this
        self.assertEqual(limit(root, "pl1_w"), 10)
        p.write("pl2_w", 200)  # above the 100 W range file
        self.assertEqual(limit(root, "pl2_w"), 200)

    def test_readings(self):
        self.assertEqual(fake(self.root).read(),
                         {"pl1_w": 90, "pl2_w": 110, "pl1_w_constraint_max_w": 55, "pl2_w_constraint_max_w": None,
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

    def test_readback_mismatch_is_refused_not_a_fault(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the write is silently dropped
            with self.assertRaises(Refused) as ctx:
                p.write("pl1_w", 60)
        self.assertIs(type(ctx.exception), Refused)

    def test_write_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the write is silently dropped
            with self.assertRaisesRegex(RuntimeError, "reads back 90"):
                p.write("pl1_w", 60)
        p.write("pl1_w", 60)
        self.assertEqual(limit(self.root, "pl1_w"), 60)

    def test_a_masked_write_puts_the_prior_back_instead_of_leaving_the_masked_value(self):
        def masked(path, text):  # rapl_write_data_raw at 1/8 W: bits = value / unit & 0x7FFF
            REAL_PUT(path, str((int(text) // 125000 & 0x7FFF) * 125000))
        for request, stored in ((4096, 0), (4300, 204), (9000, 808)):  # the wrap can land between prior and request
            with self.subTest(request=request):
                make_tree(self.root)
                with mock.patch(f"{MODULE}._put", masked):
                    with self.assertRaisesRegex(RuntimeError, f"reads back {stored} W after writing {request} W"):
                        fake(self.root).write("pl2_w", request)
                self.assertEqual(limit(self.root, "pl2_w"), 110)  # the prior, not the third value the mask stored

    def test_a_readback_other_than_the_request_is_a_third_value_and_the_prior_goes_back(self):
        def stores_150(path, text):  # RAPL masks and never clamps: 150 W is nobody's request
            REAL_PUT(path, str(min(int(text), 150_000_000)))
        with mock.patch(f"{MODULE}._put", stores_150):
            with self.assertRaisesRegex(RuntimeError, "reads back 150 W after writing 200 W"):
                fake(self.root).write("pl2_w", 200)
        self.assertEqual(limit(self.root, "pl2_w"), 110)

    def test_a_lowering_never_goes_back_up_whatever_the_bad_readback(self):
        for stored in ("80_000_000", "x"):  # 80 W, and an unreadable file
            with self.subTest(stored=stored):
                make_tree(self.root)
                puts = []
                with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, stored.replace("_", "") if text == "90000000" else text))):
                    with self.assertRaisesRegex(RuntimeError, "reads back"):
                        fake(self.root).write("pl2_w", 90)
                self.assertEqual(puts, ["90000000"])  # the 110 W prior is not written back

    def test_a_failed_key_write_puts_a_raised_partner_back_and_never_a_lowered_one(self):
        def failing(name):
            def put(path, text):
                if os.path.basename(path) == name:
                    raise OSError(5, "EIO")
                REAL_PUT(path, text)
            return put
        p = fake(self.root)  # PL1 90, PL2 110
        p.claim("pl1_w")
        p.claim("pl2_w")
        with mock.patch(f"{MODULE}._put", failing("constraint_0_power_limit_uw")), self.assertRaises(OSError):
            p.write("pl1_w", 150)  # PL2 is pushed 110 -> 150, then PL1's write fails
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (90, 110))
        with mock.patch(f"{MODULE}._put", failing("constraint_1_power_limit_uw")), self.assertRaises(OSError):
            p.write("pl2_w", 60)  # PL1 is pushed 90 -> 60, then PL2's write fails
        self.assertEqual(limit(self.root, "pl1_w"), 60)

    def test_a_key_that_cannot_go_back_keeps_its_pushed_partner(self):
        def put(path, text):  # PL1's 150 W lands as 120 W, and putting its 90 W back fails
            if os.path.basename(path) == "constraint_0_power_limit_uw":
                if text == "90000000":
                    raise OSError(5, "EIO")
                text = "120000000" if text == "150000000" else text
            REAL_PUT(path, text)
        p = fake(self.root)  # PL1 90, PL2 110
        p.claim("pl1_w")
        p.claim("pl2_w")
        with mock.patch(f"{MODULE}._put", put), self.assertRaises(RuntimeError) as ctx:
            p.write("pl1_w", 150)
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (120, 150))  # PL2 stays above PL1
        self.assertIn("partner push stays", " ".join(getattr(ctx.exception, "__notes__", [])))

    def test_a_failed_undo_keeps_the_original_error_and_notes_the_undo(self):
        seen = []

        def put(path, text):  # PL2's push lands, PL1 fails, then PL2's undo fails
            name = os.path.basename(path)
            seen.append(name)
            if name == "constraint_0_power_limit_uw" or seen.count(name) > 1:
                raise OSError(5, f"EIO {name}")
            REAL_PUT(path, text)
        p = fake(self.root)  # PL1 90, PL2 110
        p.claim("pl1_w")
        p.claim("pl2_w")
        with mock.patch(f"{MODULE}._put", put), self.assertRaisesRegex(OSError, "EIO constraint_0") as ctx:
            p.write("pl1_w", 150)
        self.assertIn("could not be undone", " ".join(getattr(ctx.exception, "__notes__", [])))

    def test_an_unreadable_prior_is_never_written_back(self):
        os.remove(os.path.join(self.root, RAPL, "constraint_1_power_limit_uw"))
        puts = []
        with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, "0"))):
            with self.assertRaisesRegex(RuntimeError, "reads back 0 W after writing 4096 W"):
                fake(self.root)._set("pl2_w", 4096)
        self.assertEqual(len(puts), 1)  # the write only: there is no prior to put back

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
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
            p.write("pl2_w", UNBOUNDED_W + 1)
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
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
                        value = rng.choice((rng.randint(-50, 250), rng.randint(UNBOUNDED_W - 50, UNBOUNDED_W + 50)))  # in and out of 0-UNBOUNDED_W
                        if 0 <= value <= UNBOUNDED_W:
                            p.write(aid, value)
                            writes += 1
                            self.assertEqual(limit(root, aid), value)
                        else:
                            with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
                                p.write(aid, value)
                        self.assertTrue(all(0 <= limit(root, k) <= UNBOUNDED_W for k in ("pl1_w", "pl2_w")))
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


class ServiceTimeoutTests(unittest.TestCase):
    def test_service_active_passes_the_timeout(self):
        with mock.patch.object(cpu_power_mod.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(cpu_power_mod._service_active("unit.service"))
        self.assertEqual(run.call_args.kwargs["timeout"], cpu_power_mod.SERVICE_TIMEOUT_S)

    def test_service_active_reads_a_timeout_as_active(self):
        with mock.patch.object(cpu_power_mod.subprocess, "run", side_effect=cpu_power_mod.subprocess.TimeoutExpired("systemctl", 5)):
            self.assertTrue(cpu_power_mod._service_active("unit.service"))


if __name__ == "__main__":
    unittest.main()
