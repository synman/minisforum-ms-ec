"""cpu_power_mmio tests: fake RAPL trees and fake service checks only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins import cpu_power_mmio as mmio_mod
from userspace.boardctl.plugins.cpu_power_mmio import INDEX, OWNER, UNBOUNDED_W, CpuPowerMmioPlugin

NAME = "cpu-power-mmio"
MODULE = "userspace.boardctl.plugins.cpu_power_mmio"
REAL_PUT = mmio_mod._put
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MMIO = "sys/class/powercap/intel-rapl-mmio:0"
SAVED = "var/lib/boardctl/cpu-power-mmio-saved.json"
KEYS = tuple(INDEX)
RAPL = "sys/class/powercap/intel-rapl:0"


def make_tree(root, pl1=90, pl2=110, range_w=125):
    """A fake intel-rapl:0 (the cpu-power plugin's MSR zone) under root."""
    rapl = os.path.join(root, RAPL)
    os.makedirs(rapl, exist_ok=True)
    for name, value in {"constraint_0_power_limit_uw": pl1 * 1_000_000, "constraint_1_power_limit_uw": pl2 * 1_000_000,
                        "constraint_0_max_power_uw": 55_000_000, "max_power_range_uw": range_w * 1_000_000,
                        "constraint_0_time_window_us": 1_000_000, "constraint_1_time_window_us": 2440}.items():
        with open(os.path.join(rapl, name), "w") as f:
            f.write(f"{value}\n")
    return root


def limit(root, aid):
    name = {"pl1_w": "constraint_0_power_limit_uw", "pl2_w": "constraint_1_power_limit_uw"}[aid]
    with open(os.path.join(root, RAPL, name)) as f:
        return int(f.read()) // 1_000_000


def put_uw(root, name, uw):
    with open(os.path.join(root, MMIO, name), "w") as f:
        f.write(f"{uw}\n")


def make_mmio(root, limits=(90, 110, 230), maxes=(55, 0, 0), range_w=None):
    """A fake intel-rapl-mmio:0 shaped like the board's: a name file reading package-0, constraint_N_max_power_uw holding
    55 W then 0 W, no zone max_power_range_uw unless range_w is given, no min files. A limit of None leaves that
    constraint out."""
    os.makedirs(os.path.join(root, MMIO), exist_ok=True)
    with open(os.path.join(root, MMIO, "name"), "w") as f:
        f.write("package-0\n")
    for n, (lim, mx) in enumerate(zip(limits, maxes)):
        if lim is not None:
            put_uw(root, f"constraint_{n}_power_limit_uw", lim * 1_000_000)
            put_uw(root, f"constraint_{n}_max_power_uw", mx * 1_000_000)
    if range_w is not None:
        put_uw(root, "max_power_range_uw", range_w * 1_000_000)
    return root


def read_w(path):
    with open(path) as f:
        return int(f.read()) // 1_000_000


def mmio_limit(root, aid):
    return read_w(os.path.join(root, MMIO, f"constraint_{INDEX[aid]}_power_limit_uw"))


def saved(root):
    with open(os.path.join(root, SAVED)) as f:
        return json.load(f)


def fake(root, service_active=lambda unit: False):
    return CpuPowerMmioPlugin(root=root, service_active=service_active)


def private_plugins(parent, *dirs):
    """A plugins_dir holding copies of only the named plugins, never the real plugins directory."""
    dest = os.path.join(parent, "plugins")
    for d in dirs:
        shutil.copytree(os.path.join(PLUGINS_DIR, d), os.path.join(dest, d),
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp, "cpu_power_mmio"), "plugins": {NAME: {"enabled": True}},
           "journal": os.path.join(tmp, "journal.jsonl"), "socket": os.path.join(tmp, "boardctl.sock"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


class MmioTests(unittest.TestCase):
    """The MMIO zone's three limits: bounds, listing, claim, write, release, readings, and the Core."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpupower-mmio")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_mmio(self.tmp)

    def acts(self, root=None):
        return {a.id: a for a in fake(root or self.root).actuators()}

    def count_puts(self):
        calls = []

        def put(path, text):
            calls.append((os.path.basename(path), text))
            REAL_PUT(path, text)
        patch = mock.patch(f"{MODULE}._put", put)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def test_bounds_are_zero_to_unbounded_and_neither_range_nor_max_file_bounds(self):
        for a in self.acts().values():
            self.assertEqual((a.unit, a.min, a.max, a.safe, a.untargeted, a.below), ("W", 0, UNBOUNDED_W, "handback", "hold", ""))
        put_uw(self.root, "max_power_range_uw", 200_000_000)  # a range file appears: it ranges a reading and bounds nothing
        self.assertEqual({k: (a.min, a.max) for k, a in self.acts().items()}, {k: (0, UNBOUNDED_W) for k in KEYS})
        put_uw(self.root, "constraint_0_max_power_uw", 180_000_000)  # a max file never raises or lowers the bound
        put_uw(self.root, "constraint_0_min_power_uw", 20_000_000)
        acts = self.acts()
        self.assertEqual((acts["mmio_pl1_w"].min, acts["mmio_pl1_w"].max), (20, UNBOUNDED_W))
        self.assertEqual((acts["mmio_pl2_w"].min, acts["mmio_pl2_w"].max), (0, UNBOUNDED_W))

    def test_a_present_max_power_range_does_not_bound_a_write(self):
        put_uw(self.root, "max_power_range_uw", 125_000_000)
        p = fake(self.root)
        p.write("mmio_pl4_w", 126)  # above the range file
        p.write("mmio_pl1_w", 500)
        self.assertEqual((mmio_limit(self.root, "mmio_pl4_w"), mmio_limit(self.root, "mmio_pl1_w")), (126, 500))

    def test_a_value_above_the_constraint_file_is_accepted_and_the_file_is_a_reading(self):
        p = fake(self.root)
        out = p.read()  # constraint_0 max reads 55 W, constraint_1 and 2 read 0 W
        self.assertEqual((out["mmio_pl1_w_constraint_max_w"], out["mmio_pl2_w_constraint_max_w"],
                          out["mmio_pl4_w_constraint_max_w"]), (55, None, None))
        os.remove(os.path.join(self.root, MMIO, "constraint_2_max_power_uw"))
        self.assertIsNone(p.read()["mmio_pl4_w_constraint_max_w"])  # absent
        put_uw(self.root, "max_power_range_uw", 200_000_000)
        p.write("mmio_pl1_w", 120)  # the file says 55 W; the board takes 90 W over it
        self.assertEqual(mmio_limit(self.root, "mmio_pl1_w"), 120)
        self.assertEqual(p.read()["mmio_pl1_w_constraint_max_w"], 55)

    def test_a_key_is_listed_only_when_its_limit_file_exists(self):
        self.assertEqual(set(self.acts()), set(KEYS))
        os.remove(os.path.join(self.root, MMIO, "constraint_2_power_limit_uw"))
        self.assertEqual(set(self.acts()), {"mmio_pl1_w", "mmio_pl2_w"})
        shutil.rmtree(os.path.join(self.root, MMIO))
        self.assertEqual(self.acts(), {})

    def test_claim_saves_the_prior_then_release_restores_it(self):
        p = fake(self.root)
        for aid in KEYS:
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
        self.assertEqual(restarted.prior("mmio_pl1_w"), 90)
        restarted.claim("mmio_pl1_w")
        restarted.release("mmio_pl1_w")
        self.assertEqual(mmio_limit(self.root, "mmio_pl1_w"), 90)

    def test_claim_is_refused_while_the_owner_is_active(self):
        for aid in KEYS:
            with self.assertRaises(OwnerActive):
                fake(self.root, lambda unit: unit == OWNER).claim(aid)
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))
        fake(self.root).claim("mmio_pl2_w")  # owner down: allowed

    def test_a_claim_that_cannot_read_its_prior_raises_refused_and_saves_nothing(self):
        put_uw(self.root, "constraint_1_power_limit_uw", "not a number")
        with self.assertRaises(Refused):
            fake(self.root).claim("mmio_pl2_w")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    def test_a_readback_mismatch_raises_refused_on_write_and_on_release(self):
        p = fake(self.root)
        p.claim("mmio_pl2_w")
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the device drops every write
            with self.assertRaisesRegex(Refused, "reads back 110"):
                p.write("mmio_pl2_w", 60)
        p.write("mmio_pl2_w", 60)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            with self.assertRaisesRegex(Refused, "reads back 60"):
                p.release("mmio_pl2_w")
        self.assertEqual(saved(self.root), {"mmio_pl2_w": 110})  # a failed release keeps the prior
        p.release("mmio_pl2_w")
        self.assertEqual(mmio_limit(self.root, "mmio_pl2_w"), 110)

    def test_a_masked_write_puts_the_prior_back_instead_of_leaving_the_masked_value(self):
        def masked(path, text):  # rapl_write_data_raw at 1/8 W: bits = value / unit & 0x7FFF
            REAL_PUT(path, str((int(text) // 125000 & 0x7FFF) * 125000))
        for request, stored in ((4096, 0), (4300, 204), (9000, 808)):  # the wrap can land between prior and request
            with self.subTest(request=request):
                make_mmio(self.root)
                with mock.patch(f"{MODULE}._put", masked):
                    with self.assertRaisesRegex(Refused, f"reads back {stored} W after writing {request} W"):
                        fake(self.root).write("mmio_pl2_w", request)
                self.assertEqual(mmio_limit(self.root, "mmio_pl2_w"), 110)  # the prior, not the third value the mask stored

    def test_a_readback_other_than_the_request_is_a_third_value_and_the_prior_goes_back(self):
        def stores_150(path, text):  # RAPL masks and never clamps: 150 W is nobody's request
            REAL_PUT(path, str(min(int(text), 150_000_000)))
        with mock.patch(f"{MODULE}._put", stores_150):
            with self.assertRaisesRegex(Refused, "reads back 150 W after writing 200 W"):
                fake(self.root).write("mmio_pl2_w", 200)
        self.assertEqual(mmio_limit(self.root, "mmio_pl2_w"), 110)

    def test_a_lowering_never_goes_back_up_whatever_the_bad_readback(self):
        for stored in ("80_000_000", "x"):  # 80 W, and an unreadable file
            with self.subTest(stored=stored):
                make_mmio(self.root)
                puts = []
                with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, stored.replace("_", "") if text == "90000000" else text))):
                    with self.assertRaisesRegex(Refused, "reads back"):
                        fake(self.root).write("mmio_pl2_w", 90)
                self.assertEqual(puts, ["90000000"])  # the 110 W prior is not written back

    def test_an_unreadable_prior_is_never_written_back(self):
        os.remove(os.path.join(self.root, MMIO, "constraint_1_power_limit_uw"))
        puts = []
        with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, "0"))):
            with self.assertRaisesRegex(Refused, "reads back 0 W after writing 4096 W"):
                fake(self.root).write("mmio_pl2_w", 4096)
        self.assertEqual(len(puts), 1)  # the write only: there is no prior to put back

    def test_a_readback_one_watt_off_raises_refused(self):
        def off_by_one(path, text):
            REAL_PUT(path, str(int(text) + 1_000_000))
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", off_by_one):
            with self.assertRaisesRegex(Refused, "reads back 61"):
                p.write("mmio_pl1_w", 60)

    def test_an_oserror_from_the_device_raises_refused_on_write_and_on_release(self):
        def refuse(path, text):
            raise OSError(16, "EBUSY")
        p = fake(self.root)
        p.claim("mmio_pl1_w")
        with mock.patch(f"{MODULE}._put", refuse):
            with self.assertRaisesRegex(Refused, "refused 60 W"):
                p.write("mmio_pl1_w", 60)
        p.write("mmio_pl1_w", 60)
        with mock.patch(f"{MODULE}._put", refuse):
            with self.assertRaisesRegex(Refused, "refused 90 W"):
                p.release("mmio_pl1_w")
        self.assertEqual(saved(self.root), {"mmio_pl1_w": 90})  # the prior is kept for the retry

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
        put_uw(self.root, "constraint_1_min_power_uw", 20_000_000)
        calls = self.count_puts()
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
            p.write("mmio_pl4_w", UNBOUNDED_W + 1)
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
            p.write("mmio_pl4_w", -1)
        with self.assertRaisesRegex(RuntimeError, f"outside 20-{UNBOUNDED_W}"):
            p.write("mmio_pl2_w", 19)
        p.write("mmio_pl4_w", UNBOUNDED_W)  # the bounds themselves are in range
        p.write("mmio_pl2_w", 20)
        self.assertEqual(len(calls), 2)

    def test_an_unbounded_device_takes_the_whole_write_range(self):
        p = fake(self.root)  # only the sentinel bounds it
        with self.assertRaisesRegex(RuntimeError, f"outside 0-{UNBOUNDED_W}"):
            p.write("mmio_pl4_w", UNBOUNDED_W + 1)
        p.write("mmio_pl4_w", 500)
        self.assertEqual(mmio_limit(self.root, "mmio_pl4_w"), 500)

    def test_keys_are_independent_of_each_other(self):
        p = fake(self.root)
        for aid in KEYS:
            p.claim(aid)
        p.write("mmio_pl1_w", 200)  # above the mmio_pl2_w limit of 110 W: no pairing, nothing yields or moves
        p.write("mmio_pl2_w", 20)  # below mmio_pl1_w
        self.assertEqual([mmio_limit(self.root, a) for a in KEYS], [200, 20, 230])

    def test_readings_are_numbers_and_none_when_unreadable(self):
        out = fake(self.root).read()
        self.assertEqual({k: out[k] for k in KEYS}, {"mmio_pl1_w": 90, "mmio_pl2_w": 110, "mmio_pl4_w": 230})
        self.assertEqual(set(out), {*KEYS, *(f"{k}_constraint_max_w" for k in KEYS)})
        os.remove(os.path.join(self.root, MMIO, "constraint_2_power_limit_uw"))
        put_uw(self.root, "constraint_1_power_limit_uw", "not a number")
        out = fake(self.root).read()
        self.assertEqual({k: out[k] for k in KEYS}, {"mmio_pl1_w": 90, "mmio_pl2_w": None, "mmio_pl4_w": None})

    def test_floor_is_the_live_min_and_none_when_unreadable(self):
        put_uw(self.root, "constraint_2_min_power_uw", 15_000_000)
        p = fake(self.root)
        self.assertEqual(p.floor("mmio_pl4_w", {f"{NAME}/mmio_pl4_w": 230}), 15)
        self.assertEqual(p.floor("mmio_pl1_w", {f"{NAME}/mmio_pl1_w": 90}), 0)
        self.assertIsNone(p.floor("mmio_pl1_w", {f"{NAME}/mmio_pl1_w": None}))

    def test_core_with_nothing_managed_lists_the_keys_and_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))  # a private plugins dir holding only this plugin
        core.plugins[NAME] = fake(self.root)
        core._load_acts(NAME)  # the table the core read at start came from the real plugin on /
        core.tick()
        core.tick()
        actuators = core.listing()["actuators"]
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
        for aid in KEYS:
            self.assertEqual(actuators[f"{NAME}/{aid}"]["floor"], 0)
        self.assertEqual([mmio_limit(self.root, a) for a in KEYS], [90, 110, 230])

    def test_core_fuzz_every_device_write_lies_within_bounds_and_repeats_nothing(self):
        bad, total = [], 0
        keys = [f"{NAME}/{a}" for a in KEYS]
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpupower-mmiofuzz") as tmp:
                root = make_mmio(os.path.join(tmp, "root"), limits=tuple(rng.randint(1, 125) for _ in keys), range_w=125)  # a range file bounds nothing
                start = [mmio_limit(root, a) for a in KEYS]
                targets = {k: rng.choice((rng.randint(-50, 250), rng.randint(UNBOUNDED_W - 50, UNBOUNDED_W + 50)))
                           for k in keys if rng.random() < 0.7}  # in and out of 0-UNBOUNDED_W
                core = Core(write_config(tmp, manage=keys, targets=targets))
                core.plugins[NAME] = fake(root)
                now = [0.0]
                core.clock = lambda: now[0]

                def checked(path, text):
                    new = int(text) // 1_000_000
                    if not 0 <= new <= UNBOUNDED_W or new == read_w(path):  # a write outside the live bounds, or repeating the value
                        bad.append((seed, os.path.basename(path), new))
                    REAL_PUT(path, text)
                with mock.patch(f"{MODULE}._put", checked):
                    for _ in range(5):  # refresh_s elapses between ticks: every claimed key is rewritten each tick
                        core.tick()
                        now[0] += 60
                self.assertEqual(sorted(core.status()["claims"]), sorted(keys))
                for i, key in enumerate(keys):
                    want = min(max(targets[key], 0), UNBOUNDED_W) if key in targets else start[i]
                    self.assertEqual(mmio_limit(root, KEYS[i]), want)
                    total += 1
        self.assertEqual(bad, [])
        self.assertEqual(total, 300)


class IsolationTests(unittest.TestCase):
    """The MMIO plugin beside the budget's cpu-power plugin: an MMIO write error must fault neither of them."""

    def test_an_oserror_on_an_mmio_write_leaves_cpu_power_running_and_its_keys_claimed(self):
        if not os.path.isdir(os.path.join(PLUGINS_DIR, "cpu_power")):
            self.skipTest("the cpu_power plugin directory is absent: no sibling plugin to isolate from")
        from userspace.boardctl.plugins.cpu_power import CpuPowerPlugin
        from userspace.boardctl.test_core import MANAGE, NVML_SPEC, install_budget, put_conf  # test_core itself needs cpu_power
        tmp = tempfile.mkdtemp(prefix="mmioiso")
        self.addCleanup(shutil.rmtree, tmp, True)
        hw = make_mmio(make_tree(os.path.join(tmp, "hw")))
        pdir = private_plugins(tmp, "cpu_power", "cpu_power_mmio")
        install_budget(pdir, NVML_SPEC)  # the budget's GPU keys: it claims all four keys together
        put_conf(tmp, "rtx-power.conf", 80)
        put_conf(tmp, "rtx-power-ada.conf", 80)
        mkey = f"{NAME}/mmio_pl2_w"
        doc = {"plugins_dir": pdir, "plugins": {n: {"enabled": True} for n in ("nvml-gpu", "cpu-power", NAME)},
               "journal": os.path.join(tmp, "journal.jsonl"), "socket": os.path.join(tmp, "b.sock"),
               "manage": MANAGE + [mkey], "targets": {mkey: 60}}
        path = os.path.join(tmp, "config.json")
        with open(path, "w") as f:
            json.dump(doc, f)
        core = Core(path, root=tmp)
        core.plugins["cpu-power"] = CpuPowerPlugin(root=hw, service_active=lambda unit: False)
        core.plugins[NAME] = fake(hw)
        for name in ("cpu-power", NAME):
            core._load_acts(name)
        now = [100.0]
        core.clock = lambda: now[0]

        def refuse(path, text):
            raise OSError(16, "EBUSY")
        with mock.patch(f"{MODULE}._put", refuse):
            for _ in range(4):
                core.tick()
                now[0] += 6.0
        plugins = core.status()["plugins"]
        self.assertEqual((plugins["cpu-power"]["state"], plugins[NAME]["state"]), ("running", "running"))
        self.assertTrue({"cpu-power/pl1_w", "cpu-power/pl2_w", mkey} <= set(core.status()["claims"]), core.status()["claims"])
        self.assertEqual(mmio_limit(hw, "mmio_pl2_w"), 110)  # the device kept its value
        self.assertEqual(sorted(k for k in saved(hw) if not k.startswith("_")), ["mmio_pl2_w"])
        self.assertEqual(core.plugins["cpu-power"]._claimed, {"pl1_w", "pl2_w"})
        now[0] += 300.0  # past the longest refused-write backoff
        core.tick()  # the device accepts again: the write is retried, never lost
        now[0] += 6.0
        core.tick()
        self.assertEqual(mmio_limit(hw, "mmio_pl2_w"), 60)
        self.assertEqual(core.status()["plugins"]["cpu-power"]["state"], "running")
        self.assertEqual((limit(hw, "pl1_w"), limit(hw, "pl2_w")), (90, 110))  # the budget's split, untouched


class ServiceTimeoutTests(unittest.TestCase):
    def test_service_active_passes_the_timeout(self):
        with mock.patch.object(mmio_mod.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(mmio_mod._service_active("unit.service"))
        self.assertEqual(run.call_args.kwargs["timeout"], mmio_mod.SERVICE_TIMEOUT_S)

    def test_service_active_reads_a_timeout_as_active(self):
        with mock.patch.object(mmio_mod.subprocess, "run", side_effect=mmio_mod.subprocess.TimeoutExpired("systemctl", 5)):
            self.assertTrue(mmio_mod._service_active("unit.service"))


if __name__ == "__main__":
    unittest.main()
