"""cpu_freq tests: fake pstate and cpufreq trees only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins import cpu_freq as cpu_freq_mod
from userspace.boardctl.plugins.cpu_freq import CpuFreqPlugin

NAME = "cpu-freq"
MODULE = "userspace.boardctl.plugins.cpu_freq"
REAL_PUT = cpu_freq_mod._put
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PSTATE = "sys/devices/system/cpu/intel_pstate"
POLICIES = "sys/devices/system/cpu/cpufreq"
SAVED = "var/lib/boardctl/cpu-freq-saved.json"


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"{text}\n")


def read_int(path):
    with open(path) as f:
        return int(f.read())


def kernel_pair(real):
    """cpufreq and intel_pstate refuse a min above max and a max below min; this fake does the same."""
    def put(path, text):
        name = os.path.basename(path)
        if "max" in name or "min" in name:
            low = "min" in name
            partner = name.replace("min", "max") if low else name.replace("max", "min")
            other = read_int(os.path.join(os.path.dirname(path), partner))
            new = int(text)
            if (low and new > other) or (not low and new < other):
                raise OSError(22, "EINVAL: min and max cross")
        real(path, text)
    return put


def make_tree(root):
    """pstate at 100/14/0; policy0 is a P core (cpuinfo 800000-5500000 kHz), policy16 an E core (to 4700000)."""
    put(os.path.join(root, PSTATE, "max_perf_pct"), 100)
    put(os.path.join(root, PSTATE, "min_perf_pct"), 14)
    put(os.path.join(root, PSTATE, "no_turbo"), 0)
    put(os.path.join(root, PSTATE, "hwp_dynamic_boost"), 0)
    put(os.path.join(root, PSTATE, "status"), "active")
    for n, hi in ((0, 5500000), (16, 4700000)):
        d = os.path.join(root, POLICIES, f"policy{n}")
        put(os.path.join(d, "cpuinfo_min_freq"), 800000)
        put(os.path.join(d, "cpuinfo_max_freq"), hi)
        put(os.path.join(d, "scaling_min_freq"), 800000)
        put(os.path.join(d, "scaling_max_freq"), hi)
        put(os.path.join(d, "scaling_cur_freq"), 4000000)
        put(os.path.join(d, "scaling_governor"), "powersave")
        put(os.path.join(d, "scaling_available_governors"), "performance powersave")
        put(os.path.join(d, "energy_performance_preference"), "balance_performance")
        put(os.path.join(d, "energy_performance_available_preferences"),
            "default performance balance_performance balance_power power")
    return root


def pstate(root, aid):
    with open(os.path.join(root, PSTATE, aid)) as f:
        return int(f.read())


def scaling(root, n, kind):
    with open(os.path.join(root, POLICIES, f"policy{n}", f"scaling_{kind}_freq")) as f:
        return int(f.read())


def saved(root):
    with open(os.path.join(root, SAVED)) as f:
        return json.load(f)


def set_start(root, values):
    """Overwrite the tree with (pstate max, pstate min, policy0 max MHz, policy0 min MHz)."""
    pmax, pmin, smax, smin = values
    put(os.path.join(root, PSTATE, "max_perf_pct"), pmax)
    put(os.path.join(root, PSTATE, "min_perf_pct"), pmin)
    put(os.path.join(root, POLICIES, "policy0", "scaling_max_freq"), smax * 1000)
    put(os.path.join(root, POLICIES, "policy0", "scaling_min_freq"), smin * 1000)


def hardware(root):
    return (pstate(root, "max_perf_pct"), pstate(root, "min_perf_pct"),
            scaling(root, 0, "max") // 1000, scaling(root, 0, "min") // 1000)


def fake(root):
    return CpuFreqPlugin(root=root)


def private_plugins(parent):
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "cpu_freq"), os.path.join(dest, "cpu_freq"),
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


class CpuFreqTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpufreq")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def test_bounds_are_read_live_from_each_policy(self):
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual((acts["max_perf_pct"].min, acts["max_perf_pct"].max), (0, 100))
        self.assertEqual((acts["min_perf_pct"].min, acts["min_perf_pct"].max), (0, 100))
        self.assertEqual((acts["no_turbo"].min, acts["no_turbo"].max), (0, 1))
        self.assertEqual((acts["policy0_max_mhz"].min, acts["policy0_max_mhz"].max), (800, 5500))
        self.assertEqual((acts["policy16_min_mhz"].min, acts["policy16_min_mhz"].max), (800, 4700))
        put(os.path.join(self.root, POLICIES, "policy16", "cpuinfo_max_freq"), 4600000)
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual(acts["policy16_max_mhz"].max, 4600)

    def test_policy_without_cpuinfo_is_not_listed(self):
        os.remove(os.path.join(self.root, POLICIES, "policy16", "cpuinfo_max_freq"))
        ids = {a.id for a in fake(self.root).actuators()}
        self.assertIn("policy0_max_mhz", ids)
        self.assertFalse({"policy16_max_mhz", "policy16_min_mhz"} & ids)

    def test_readings(self):
        self.assertEqual(fake(self.root).read(), {
            "max_perf_pct": 100, "min_perf_pct": 14, "no_turbo": 0, "hwp_dynamic_boost": 0,
            "policy0_governor": 1, "policy0_epp": 2, "policy0_epp_raw": None,
            "policy0_max_mhz": 5500, "policy0_min_mhz": 800, "policy0_cur_mhz": 4000,
            "policy16_governor": 1, "policy16_epp": 2, "policy16_epp_raw": None,
            "policy16_max_mhz": 4700, "policy16_min_mhz": 800, "policy16_cur_mhz": 4000})

    def test_floor_is_min_and_none_when_unreadable(self):
        p = fake(self.root)
        self.assertEqual(p.floor("max_perf_pct", {"cpu-freq/max_perf_pct": 100}), 0)
        self.assertEqual(p.floor("no_turbo", {"cpu-freq/no_turbo": 0}), 0)
        self.assertEqual(p.floor("policy0_max_mhz", {"cpu-freq/policy0_max_mhz": 5500}), 800)
        self.assertIsNone(p.floor("max_perf_pct", {"cpu-freq/max_perf_pct": None}))
        self.assertIsNone(p.floor("policy0_max_mhz", {}))

    def test_claim_saves_prior_and_release_restores_it(self):
        p = fake(self.root)
        p.claim("policy0_max_mhz")
        self.assertEqual(saved(self.root), {"policy0_max_mhz": 5500})
        self.assertEqual(scaling(self.root, 0, "max"), 5500000)  # claim takes nothing itself
        p.write("policy0_max_mhz", 3000)
        self.assertEqual(scaling(self.root, 0, "max"), 3000000)
        p.release("policy0_max_mhz")
        self.assertEqual(scaling(self.root, 0, "max"), 5500000)
        self.assertEqual(saved(self.root), {})

    def test_claim_keeps_the_original_prior_across_a_restart(self):
        fake(self.root).claim("max_perf_pct")
        fake(self.root).write("max_perf_pct", 60)
        restarted = fake(self.root)
        restarted.claim("max_perf_pct")  # must keep 100 from the first claim, not save 60
        restarted.release("max_perf_pct")
        self.assertEqual(pstate(self.root, "max_perf_pct"), 100)

    def test_percent_setter_takes_zero_which_the_old_floor_refused(self):
        p = fake(self.root)
        p.claim("min_perf_pct")
        p.write("min_perf_pct", 0)  # the old bound was 1-100: 0 is in intel_pstate's 0-100 domain
        self.assertEqual(pstate(self.root, "min_perf_pct"), 0)

    def test_write_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the write is silently dropped
            with self.assertRaisesRegex(RuntimeError, "reads back 5500"):
                p.write("policy0_max_mhz", 3000)
        p.write("policy0_max_mhz", 3000)
        self.assertEqual(scaling(self.root, 0, "max"), 3000000)

    def test_pair_write_moves_partner_instead_of_refusing(self):
        p = fake(self.root)  # pstate 100/14, policy0 800-5500
        p.claim("max_perf_pct")
        p.claim("min_perf_pct")
        p.claim("policy0_max_mhz")
        p.claim("policy0_min_mhz")
        p.write("max_perf_pct", 10)  # below min 14: min moves to 10 first
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (10, 10))
        p.write("min_perf_pct", 60)  # above max 10: max moves to 60 first
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (60, 60))
        p.write("policy0_max_mhz", 1500)
        p.write("policy0_min_mhz", 2000)  # above max 1500: max moves to 2000 first
        self.assertEqual((scaling(self.root, 0, "max"), scaling(self.root, 0, "min")), (2000000, 2000000))

    def test_pair_lowered_and_raised_from_either_start_ends_on_hardware(self):
        patch = mock.patch(f"{MODULE}._put", side_effect=kernel_pair(REAL_PUT))
        patch.start()
        self.addCleanup(patch.stop)
        keys = ["cpu-freq/max_perf_pct", "cpu-freq/min_perf_pct",
                "cpu-freq/policy0_max_mhz", "cpu-freq/policy0_min_mhz"]
        # start and target, each (pstate max, pstate min, policy0 max MHz, policy0 min MHz)
        cases = [((100, 14, 4000, 3000), (10, 5, 1500, 1000)),  # lower both: max goes first and crosses min
                 ((10, 5, 1500, 1000), (90, 80, 4000, 3000))]  # raise both
        for start, target in cases:
            with self.subTest(start=start, target=target):
                tmp = tempfile.mkdtemp(prefix="cpufreq-pair")
                self.addCleanup(shutil.rmtree, tmp, True)
                root = make_tree(tmp)
                set_start(root, start)
                core = Core(write_config(tmp, keys, dict(zip(keys, target))))
                core.plugins[NAME] = fake(root)
                core.plugin_enable(NAME, True, "test")
                core.tick()
                self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
                self.assertEqual(hardware(root), target)
                core.shutdown()
                self.assertEqual(hardware(root), start)

    def test_held_low_yields_to_overridden_high_and_returns(self):
        keys = ["cpu-freq/min_perf_pct", "cpu-freq/max_perf_pct"]
        set_start(self.root, (60, 60, 4000, 4000))
        now = [100.0]
        core = Core(write_config(self.tmp, keys))
        core.plugins[NAME] = fake(self.root)
        core.plugin_enable(NAME, True, "test")
        core.clock = lambda: now[0]
        core.tick()
        core.set("cpu-freq/max_perf_pct", 40, "test")
        before = len([e for e in journal_events(self.tmp) if e["event"] == "write"])
        for _ in range(3):
            now[0] += 6.0  # past refresh_s, so every tick would rewrite an unchanged value
            core.tick()
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (40, 40))
        settled = {}
        for e in [e for e in journal_events(self.tmp) if e["event"] == "write"][before:]:
            settled.setdefault(e["key"], set()).add(e["new"])
        self.assertEqual(settled, {keys[0]: {40}, keys[1]: {40}})
        core.clear("cpu-freq/max_perf_pct", "test")
        for _ in range(2):
            now[0] += 6.0
            core.tick()
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (60, 60))

    def test_write_bounds_are_enforced(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 0-100"):
            p.write("max_perf_pct", -1)
        with self.assertRaisesRegex(RuntimeError, "outside 0-100"):
            p.write("min_perf_pct", 101)
        with self.assertRaisesRegex(RuntimeError, "outside 0-1"):
            p.write("no_turbo", 2)
        with self.assertRaisesRegex(RuntimeError, "outside 800-5500"):
            p.write("policy0_max_mhz", 6000)

    def test_release_without_a_saved_value_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no saved prior value"):
            fake(self.root).release("no_turbo")

    def test_core_lists_floors_and_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))
        core.plugins[NAME] = fake(self.root)  # the real plugin reads /; the test reads its own tree
        self.assertTrue(core._load_acts(NAME))  # re-read the table from the fake, as a config change would
        core.tick()
        status, actuators = core.status(), core.listing()["actuators"]
        self.assertEqual(status["plugins"][NAME]["state"], "running")
        self.assertEqual(status["claims"], {})
        self.assertEqual(actuators["cpu-freq/policy0_max_mhz"]["floor"], 800)
        self.assertEqual(actuators["cpu-freq/max_perf_pct"]["floor"], 0)
        self.assertEqual(pstate(self.root, "max_perf_pct"), 100)
        self.assertEqual(scaling(self.root, 0, "max"), 5500000)

    def test_core_fuzz_every_write_lies_within_bounds(self):
        keys = ["cpu-freq/max_perf_pct", "cpu-freq/min_perf_pct", "cpu-freq/no_turbo",
                "cpu-freq/policy0_max_mhz", "cpu-freq/policy0_min_mhz"]
        bounds = {a.id: (a.min, a.max) for a in fake(self.root).actuators()}
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpufreq-fuzz") as tmp:
                make_tree(tmp)
                targets = {key: rng.randint(-50, 6000) for key in keys}  # in and out of range
                core = Core(write_config(tmp, keys, targets))
                core.plugins[NAME] = fake(tmp)
                for _ in range(4):
                    core.tick()
                for event in journal_events(tmp):
                    if event["event"] == "write":
                        writes += 1
                        aid = event["key"].split("/", 1)[1]
                        low, high = bounds[aid]
                        self.assertTrue(low <= event["new"] <= high, event)
        self.assertGreaterEqual(writes, 100)

    def test_readback_waits_for_a_late_cpufreq_update(self):
        sleeps = []
        p = CpuFreqPlugin(root=self.root, sleep=sleeps.append)
        real, stale = p._get, {"left": 4}  # the first stale read is the prior, taken just before the write

        def late(aid):  # the live kernel shows the old limit for a moment after the write
            if aid == "policy0_max_mhz" and stale["left"]:
                stale["left"] -= 1
                return 5500
            return real(aid)
        p.claim("policy0_max_mhz")
        p._get = late
        p.write("policy0_max_mhz", 4000)
        self.assertEqual(real("policy0_max_mhz"), 4000)
        self.assertEqual(len(sleeps), 3)

    def test_readback_that_never_lands_still_raises(self):
        sleeps = []
        p = CpuFreqPlugin(root=self.root, sleep=sleeps.append)
        p._get = lambda aid: 5500 if aid == "policy0_max_mhz" else 800
        with self.assertRaisesRegex(RuntimeError, "reads back 5500"):
            p.write("policy0_max_mhz", 4000)
        self.assertGreater(len(sleeps), 0)
    def test_claimed_pair_moves_both_ways_and_releases_to_both_priors_in_sorted_order(self):
        p = fake(self.root)
        before = (pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct"))
        p.claim("max_perf_pct")
        p.claim("min_perf_pct")
        p.write("max_perf_pct", 10)  # the claimed min moves down with it
        p.write("min_perf_pct", 40)  # the claimed max moves up with it
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (40, 40))
        p.release("max_perf_pct")  # sorted order
        p.release("min_perf_pct")
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), before)
        self.assertEqual(p._claimed, set())

    def test_unclaimed_pct_partner_is_never_moved(self):
        p = fake(self.root)
        p.claim("max_perf_pct")  # the min stays unclaimed at 14
        p.write("max_perf_pct", 10)  # below the unclaimed min: max yields to it
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (14, 14))

    def write_boot(self, boot, doc):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        os.makedirs(proc, exist_ok=True)
        with open(os.path.join(proc, "boot_id"), "w") as f:
            f.write(boot)
        path = os.path.join(self.root, "var", "lib", "boardctl", "cpu-freq-saved.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        self.write_boot("boot-now", {"_boot_id": "boot-before", "max_perf_pct": 70})
        p = fake(self.root)
        p.claim("max_perf_pct")
        self.assertEqual(saved(self.root)["max_perf_pct"], 100)  # the hardware value, not the stale prior of a gone boot
        self.assertEqual(saved(self.root)["_boot_id"], "boot-now")

    def test_a_saved_prior_from_the_same_boot_is_kept(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "max_perf_pct": 70})
        p = fake(self.root)
        p.claim("max_perf_pct")
        self.assertEqual(saved(self.root)["max_perf_pct"], 70)


HWP = os.path.join(PSTATE, "hwp_dynamic_boost")
ENUM_KEYS = ["policy0_governor", "policy0_epp", "policy16_governor", "policy16_epp"]
ENUM_FILES = {"governor": ("scaling_governor", "scaling_available_governors"),
              "epp": ("energy_performance_preference", "energy_performance_available_preferences")}


def enum_paths(root, n, kind):
    cur, avail = ENUM_FILES[kind]
    return (os.path.join(root, POLICIES, f"policy{n}", cur), os.path.join(root, POLICIES, f"policy{n}", avail))


def text_of(path):
    with open(path) as f:
        return f.read().strip()


class CountedPuts:
    """Patch the plugin's _put: record every device write with the file's content just before it."""

    def __init__(self, case):
        self.writes = []
        self.case = case

    def __enter__(self):
        def counted(path, text):
            before = text_of(path) if os.path.exists(path) else None
            self.writes.append((path, text, before))
            REAL_PUT(path, text)
        patch = mock.patch(f"{MODULE}._put", side_effect=counted)
        patch.start()
        self.case.addCleanup(patch.stop)
        return self

    def __exit__(self, *exc):
        return False


class SetterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpufreq-set")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def acts(self):
        return {a.id: a for a in fake(self.root).actuators()}

    def test_hwp_dynamic_boost_is_listed_only_when_its_file_exists(self):
        a = self.acts()["hwp_dynamic_boost"]
        self.assertEqual((a.unit, a.min, a.max, a.safe, a.untargeted), ("flag", 0, 1, "handback", "hold"))
        os.remove(os.path.join(self.root, HWP))
        self.assertNotIn("hwp_dynamic_boost", self.acts())
        self.assertNotIn("hwp_dynamic_boost", fake(self.root).read())

    def test_hwp_dynamic_boost_claim_write_release_and_bounds(self):
        p = fake(self.root)
        p.claim("hwp_dynamic_boost")
        self.assertEqual(saved(self.root), {"hwp_dynamic_boost": 0})
        self.assertEqual(pstate(self.root, "hwp_dynamic_boost"), 0)  # claim takes nothing itself
        p.write("hwp_dynamic_boost", 1)
        self.assertEqual(pstate(self.root, "hwp_dynamic_boost"), 1)
        self.assertEqual(p.read()["hwp_dynamic_boost"], 1)
        for bad in (2, -1):
            with self.assertRaisesRegex(RuntimeError, "outside 0-1"):
                p.write("hwp_dynamic_boost", bad)
        p.release("hwp_dynamic_boost")
        self.assertEqual(pstate(self.root, "hwp_dynamic_boost"), 0)

    def test_hwp_dynamic_boost_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            with self.assertRaisesRegex(RuntimeError, "reads back 0"):
                p.write("hwp_dynamic_boost", 1)

    def test_hwp_dynamic_boost_write_equal_to_the_device_writes_nothing(self):
        p = fake(self.root)
        with CountedPuts(self) as puts:
            p.write("hwp_dynamic_boost", 0)
            self.assertEqual(puts.writes, [])
            p.write("hwp_dynamic_boost", 1)
            p.write("hwp_dynamic_boost", 1)
            self.assertEqual(len(puts.writes), 1)

    def test_enums_are_listed_only_when_both_files_exist_and_bounds_follow_the_fake(self):
        acts = self.acts()
        self.assertEqual(acts["policy0_governor"].unit, "enum:performance,powersave")
        self.assertEqual((acts["policy0_governor"].min, acts["policy0_governor"].max), (0, 1))
        self.assertEqual(acts["policy16_epp"].unit,
                         "enum:default,performance,balance_performance,balance_power,power")
        self.assertEqual((acts["policy16_epp"].min, acts["policy16_epp"].max), (0, 4))
        for key in ENUM_KEYS:
            self.assertEqual((acts[key].safe, acts[key].untargeted), ("handback", "hold"))
        put(enum_paths(self.root, 0, "governor")[1], "performance powersave schedutil")
        a = self.acts()["policy0_governor"]
        self.assertEqual((a.unit, a.max), ("enum:performance,powersave,schedutil", 2))
        os.remove(enum_paths(self.root, 16, "epp")[1])  # the list is missing: not listed, the current-name file alone is not enough
        os.remove(enum_paths(self.root, 0, "governor")[0])  # the current-name file is missing
        ids = set(self.acts())
        self.assertFalse({"policy16_epp", "policy0_governor"} & ids)
        self.assertTrue({"policy0_epp", "policy16_governor"} <= ids)
        self.assertNotIn("policy16_epp", fake(self.root).read())

    def test_enum_reading_is_the_index_or_none(self):
        p = fake(self.root)
        self.assertEqual((p.read()["policy0_governor"], p.read()["policy0_epp"]), (1, 2))
        put(enum_paths(self.root, 0, "governor")[0], "schedutil")  # not in the list
        self.assertIsNone(fake(self.root).read()["policy0_governor"])
        put(enum_paths(self.root, 0, "epp")[0], "")  # unreadable
        self.assertIsNone(fake(self.root).read()["policy0_epp"])

    def test_enum_claim_saves_the_name_then_write_maps_index_to_name_and_release_restores(self):
        p = fake(self.root)
        p.claim("policy0_epp")
        self.assertEqual(saved(self.root), {"policy0_epp": "balance_performance"})  # the name, not index 2
        self.assertEqual(text_of(enum_paths(self.root, 0, "epp")[0]), "balance_performance")
        p.write("policy0_epp", 4)
        self.assertEqual(text_of(enum_paths(self.root, 0, "epp")[0]), "power")
        p.write("policy0_epp", 0)  # the alias the device lists is written as stated
        self.assertEqual(text_of(enum_paths(self.root, 0, "epp")[0]), "default")
        p.release("policy0_epp")
        self.assertEqual(text_of(enum_paths(self.root, 0, "epp")[0]), "balance_performance")
        self.assertEqual(saved(self.root), {})

    def test_enum_release_after_the_list_was_reordered_restores_the_right_name(self):
        p = fake(self.root)
        p.claim("policy0_governor")
        self.assertEqual(saved(self.root), {"policy0_governor": "powersave"})
        p.write("policy0_governor", 0)  # performance
        put(enum_paths(self.root, 0, "governor")[1], "schedutil powersave performance")  # reordered, grown
        p.release("policy0_governor")
        self.assertEqual(text_of(enum_paths(self.root, 0, "governor")[0]), "powersave")
        self.assertEqual(p._get("policy0_governor"), 1)  # powersave is now index 1 of the new list

    def test_enum_write_uses_the_list_read_at_that_moment(self):
        p = fake(self.root)
        put(enum_paths(self.root, 0, "governor")[1], "schedutil performance powersave")
        p.write("policy0_governor", 0)
        self.assertEqual(text_of(enum_paths(self.root, 0, "governor")[0]), "schedutil")

    def test_enum_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            with self.assertRaisesRegex(RuntimeError, "reads back 'powersave'"):
                p.write("policy0_governor", 0)

    def test_enum_write_equal_to_the_device_writes_nothing(self):
        p = fake(self.root)
        with CountedPuts(self) as puts:
            p.write("policy0_governor", 1)  # powersave already
            p.write("policy0_epp", 2)
            self.assertEqual(puts.writes, [])
            p.write("policy0_epp", 3)
            p.write("policy0_epp", 3)
            self.assertEqual(len(puts.writes), 1)

    def test_enum_out_of_range_write_raises(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 0-1"):
            p.write("policy0_governor", 2)
        with self.assertRaisesRegex(RuntimeError, "outside 0-4"):
            p.write("policy0_epp", -1)
        self.assertEqual(text_of(enum_paths(self.root, 0, "governor")[0]), "powersave")

    def test_a_device_refusal_is_reported_never_pre_empted(self):
        p = fake(self.root)

        def refuse(path, text):
            raise OSError(16, "EBUSY")
        with mock.patch(f"{MODULE}._put", refuse):
            with self.assertRaises(Refused):
                p.write("policy0_epp", 4)

    def test_floor_of_the_new_keys(self):
        p = fake(self.root)
        self.assertEqual(p.floor("policy0_epp", {"cpu-freq/policy0_epp": 2}), 0)
        self.assertEqual(p.floor("hwp_dynamic_boost", {"cpu-freq/hwp_dynamic_boost": 0}), 0)
        self.assertIsNone(p.floor("policy0_epp", {"cpu-freq/policy0_epp": None}))
        self.assertEqual((p._bounds("policy0_epp"), p._bounds("policy0_governor")), ((0, 4), (0, 1)))
        put(enum_paths(self.root, 0, "epp")[1], "performance power")
        self.assertEqual(p._bounds("policy0_epp"), (0, 1))
        os.remove(enum_paths(self.root, 0, "epp")[1])
        self.assertIsNone(p._bounds("policy0_epp"))

    def test_core_with_nothing_managed_claims_and_writes_nothing_of_the_new_keys(self):
        core = Core(write_config(self.tmp, manage=[]))
        core.plugins[NAME] = fake(self.root)
        self.assertTrue(core._load_acts(NAME))
        with CountedPuts(self) as puts:
            core.tick()
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(puts.writes, [])
        listing = core.listing()["actuators"]
        for key in ENUM_KEYS + ["hwp_dynamic_boost"]:
            self.assertIn(f"cpu-freq/{key}", listing)
        self.assertEqual(text_of(enum_paths(self.root, 0, "governor")[0]), "powersave")

    def test_core_fuzz_new_keys_write_within_live_bounds_and_never_repeat_a_value(self):
        keys = ["cpu-freq/hwp_dynamic_boost"] + [f"cpu-freq/{k}" for k in ENUM_KEYS]
        bounds = {a.id: (a.min, a.max) for a in fake(self.root).actuators()}
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpufreq-fuzz-set") as tmp:
                make_tree(tmp)
                targets = {key: rng.randint(-3, 8) for key in keys}  # in and out of range
                core = Core(write_config(tmp, keys, targets))
                core.plugins[NAME] = fake(tmp)
                with CountedPuts(self) as puts:
                    for _ in range(4):
                        core.tick()
                for path, text, before in puts.writes:
                    self.assertNotEqual(text, before, (path, text))  # a device write never repeats an unchanged value
                for event in journal_events(tmp):
                    if event["event"] == "write":
                        writes += 1
                        low, high = bounds[event["key"].split("/", 1)[1]]
                        self.assertTrue(low <= event["new"] <= high, event)
        self.assertGreaterEqual(writes, 100)


EPP = "energy_performance_preference"


def epp_file(root, n=0):
    return os.path.join(root, POLICIES, f"policy{n}", EPP)


def quick(root):
    return CpuFreqPlugin(root=root, sleep=lambda seconds: None)


def kernel_epp(hint="balance_performance"):
    """The kernel's EPP file: a write of "default" lands as the firmware's hint, any other text as written."""
    def put_(path, text):
        REAL_PUT(path, hint if os.path.basename(path) == EPP and text == "default" else text)
    return put_


def refuse(path, text):
    raise OSError(16, "EBUSY")


def spy_puts(case, behave=REAL_PUT):
    puts = []

    def spy(path, text):
        puts.append(text)
        behave(path, text)
    patch = mock.patch(f"{MODULE}._put", side_effect=spy)
    patch.start()
    case.addCleanup(patch.stop)
    return puts


class RefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpufreq-ref")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def test_a_device_oserror_is_refused_for_every_kind_of_key(self):
        p = quick(self.root)
        for aid, value in (("policy0_epp", 4), ("policy0_governor", 0), ("max_perf_pct", 50),
                           ("policy0_max_mhz", 3000), ("policy0_epp_raw", 10)):
            with self.subTest(aid=aid), mock.patch(f"{MODULE}._put", refuse):
                with self.assertRaises(Refused) as ctx:
                    p.write(aid, value)
                self.assertIs(type(ctx.exception), Refused)

    def test_a_release_the_device_refuses_is_refused_and_keeps_the_claim(self):
        p = quick(self.root)
        p.claim("policy0_epp")
        p.write("policy0_epp", 4)
        with mock.patch(f"{MODULE}._put", refuse):
            with self.assertRaises(Refused):
                p.release("policy0_epp")
        self.assertIn("policy0_epp", p._claimed)
        self.assertEqual(saved(self.root), {"policy0_epp": "balance_performance"})
        p.release("policy0_epp")
        self.assertEqual(text_of(epp_file(self.root)), "balance_performance")

    def test_a_readback_that_differs_is_refused(self):
        p = quick(self.root)

        def clamp(path, text):  # the driver raises a percent to its floor
            REAL_PUT(path, "30" if os.path.basename(path) == "min_perf_pct" else text)
        with mock.patch(f"{MODULE}._put", clamp):
            with self.assertRaises(Refused):
                p.write("min_perf_pct", 10)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            for aid, value in (("policy0_governor", 0), ("policy0_epp", 4), ("policy0_max_mhz", 3000)):
                with self.subTest(aid=aid), self.assertRaises(Refused):
                    p.write(aid, value)

    def test_a_write_the_device_stores_as_something_else_puts_the_prior_back(self):
        put(os.path.join(self.root, PSTATE, "max_perf_pct"), 50)
        p = quick(self.root)  # a raise from 50 to 60
        with mock.patch(f"{MODULE}._put", lambda path, text: REAL_PUT(path, "0" if text == "60" else text)):
            with self.assertRaisesRegex(Refused, "reads back 0 after writing 60"):
                p.write("max_perf_pct", 60)
        self.assertEqual(pstate(self.root, "max_perf_pct"), 50)  # the prior, not the 0 the device stored

    def test_a_raise_clamped_toward_the_request_is_left_in_place_and_raises(self):
        put(os.path.join(self.root, POLICIES, "policy0", "scaling_max_freq"), 3000000)
        with mock.patch(f"{MODULE}._put", lambda path, text: REAL_PUT(path, "4000000" if text == "5000000" else text)):
            with self.assertRaisesRegex(Refused, "reads back 4000 after writing 5000"):
                quick(self.root).write("policy0_max_mhz", 5000)
        self.assertEqual(scaling(self.root, 0, "max"), 4000000)  # between the prior 3000 and the 5000 written: kept

    def test_a_failed_key_write_puts_a_raised_partner_back_and_never_a_lowered_one(self):
        def failing(name):
            def put_(path, text):
                if os.path.basename(path) == name:
                    raise OSError(5, "EIO")
                REAL_PUT(path, text)
            return put_
        put(os.path.join(self.root, PSTATE, "max_perf_pct"), 50)
        p = quick(self.root)
        p.claim("max_perf_pct")
        p.claim("min_perf_pct")
        with mock.patch(f"{MODULE}._put", failing("min_perf_pct")), self.assertRaises(Refused):
            p.write("min_perf_pct", 70)  # the max is pushed 50 -> 70, then the min write fails
        self.assertEqual(pstate(self.root, "max_perf_pct"), 50)
        put(os.path.join(self.root, PSTATE, "min_perf_pct"), 40)
        with mock.patch(f"{MODULE}._put", failing("max_perf_pct")), self.assertRaises(Refused):
            p.write("max_perf_pct", 20)  # the min is pushed 40 -> 20, then the max write fails
        self.assertEqual(pstate(self.root, "min_perf_pct"), 20)

    def test_a_key_left_part_way_keeps_its_pushed_partner(self):
        put(os.path.join(self.root, PSTATE, "max_perf_pct"), 50)
        put(os.path.join(self.root, PSTATE, "min_perf_pct"), 20)
        p = quick(self.root)
        p.claim("max_perf_pct")
        p.claim("min_perf_pct")
        clamp = lambda path, text: REAL_PUT(path, "60" if os.path.basename(path) == "min_perf_pct" and text == "70" else text)
        with mock.patch(f"{MODULE}._put", clamp), self.assertRaises(Refused):
            p.write("min_perf_pct", 70)  # the max is pushed 50 -> 70; the min lands part way, at 60, and is left there
        self.assertEqual((pstate(self.root, "max_perf_pct"), pstate(self.root, "min_perf_pct")), (70, 60))  # never crossed

    def test_a_name_or_number_that_reads_back_outside_the_list_or_unreadable_puts_the_prior_back(self):
        gov, epp = (os.path.join(self.root, POLICIES, "policy0", n) for n in ("scaling_governor", "energy_performance_preference"))
        for shown in ("x", ""):  # a name outside the available list, and an unreadable file
            with self.subTest(shown=shown):
                with mock.patch(f"{MODULE}._put", lambda path, text: REAL_PUT(path, shown if text in ("performance", "10") else text)):
                    with self.assertRaises(Refused):
                        quick(self.root).write("policy0_governor", 0)  # powersave -> performance
                    self.assertEqual(open(gov).read().strip(), "powersave")
                    if not shown:  # only an unreadable raw EPP goes back: a name or number is a valid reading
                        with self.assertRaises(Refused):
                            quick(self.root).write("policy0_epp_raw", 10)
                        self.assertEqual(open(epp).read().strip(), "balance_performance")

    def test_a_release_reads_back_twice_and_a_write_keeps_the_full_wait(self):
        sleeps = []
        p = CpuFreqPlugin(root=self.root, sleep=sleeps.append)
        p.claim("policy0_max_mhz")
        p.write("policy0_max_mhz", 3000)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # every write is dropped
            with self.assertRaises(Refused):
                p.write("policy0_max_mhz", 2000)
            self.assertEqual(len(sleeps), 49)  # 50 reads, a wait between each pair: none after the last
            del sleeps[:]
            with self.assertRaises(Refused):
                p.release("policy0_max_mhz")
        self.assertEqual((len(sleeps), p._tries), (1, 50))  # two reads in a release, one wait between: the full tries restored

    def test_a_release_whose_limit_lands_within_its_wait_is_seen(self):
        limit_file = os.path.join(self.root, POLICIES, "policy0", "scaling_max_freq")
        p = CpuFreqPlugin(root=self.root, sleep=lambda seconds: REAL_PUT(limit_file, "5500000"))  # the kernel applies it in the wait
        p.claim("policy0_max_mhz")
        p.write("policy0_max_mhz", 3000)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the release's own write is dropped
            p.release("policy0_max_mhz")
        self.assertEqual(scaling(self.root, 0, "max"), 5500000)

    def test_a_release_seen_within_its_wait_with_a_pushed_partner_ends_uncrossed(self):
        max_file = os.path.join(self.root, POLICIES, "policy0", "scaling_max_freq")
        put(max_file, 1000000)
        p = CpuFreqPlugin(root=self.root, sleep=lambda seconds: REAL_PUT(max_file, "1000000"))
        p.claim("policy0_max_mhz")
        p.claim("policy0_min_mhz")
        p.write("policy0_min_mhz", 1500)  # the max is pushed 1000 -> 1500 with it

        def drop_max(path, text):  # the release's write to the max limit is dropped; the kernel applies it in the wait
            if path != max_file:
                REAL_PUT(path, text)
        with mock.patch(f"{MODULE}._put", drop_max):
            p.release("policy0_max_mhz")
        # the min is lowered with the release and a lowering is never put back: the pair ends at 1000 and 1000
        self.assertEqual((scaling(self.root, 0, "min"), scaling(self.root, 0, "max")), (1000000, 1000000))

    def test_a_lowering_never_goes_back_up_whatever_the_bad_readback(self):
        for stored in ("2000000", "x"):  # 2000 MHz, and an unreadable file
            with self.subTest(stored=stored):
                put(os.path.join(self.root, POLICIES, "policy0", "scaling_max_freq"), 4000000)
                puts = []
                with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, stored if text == "3000000" else text))):
                    with self.assertRaisesRegex(Refused, "reads back"):
                        quick(self.root).write("policy0_max_mhz", 3000)
                self.assertEqual(puts, ["3000000"])  # the 4000 MHz prior is not written back

    def test_a_percent_clamped_toward_the_request_is_left_in_place_and_raises(self):
        # store_min_perf_pct stores clamp(input, min_perf_pct_min(), max_perf_pct); min_perf_pct_min() is 14 on the Ultra
        def clamp(path, text):
            REAL_PUT(path, str(max(int(text), 14)) if os.path.basename(path) == "min_perf_pct" else text)
        put(os.path.join(self.root, PSTATE, "min_perf_pct"), 30)
        p = quick(self.root)
        with mock.patch(f"{MODULE}._put", clamp):
            with self.assertRaisesRegex(Refused, "reads back 14 after writing 5"):
                p.write("min_perf_pct", 5)
        self.assertEqual(pstate(self.root, "min_perf_pct"), 14)  # between the prior 30 and the 5 written: a clamp, kept

    def test_an_unreadable_prior_is_never_written_back(self):
        os.remove(os.path.join(self.root, PSTATE, "max_perf_pct"))
        puts = []
        with mock.patch(f"{MODULE}._put", lambda path, text: (puts.append(text), REAL_PUT(path, "0"))):
            with self.assertRaisesRegex(Refused, "reads back 0 after writing 60"):
                quick(self.root).write("max_perf_pct", 60)
        self.assertEqual(len(puts), 1)  # the write only: there is no prior to put back

    def test_a_claim_that_cannot_read_a_prior_is_refused(self):
        os.remove(epp_file(self.root))
        os.remove(os.path.join(self.root, PSTATE, "no_turbo"))
        for aid in ("policy0_epp", "policy0_epp_raw", "no_turbo"):
            with self.subTest(aid=aid), self.assertRaises(Refused):
                quick(self.root).claim(aid)
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    def test_default_is_a_write_only_alias_for_the_firmware_hint(self):
        put(epp_file(self.root), "power")
        p = quick(self.root)
        p.claim("policy0_epp")
        puts = spy_puts(self, kernel_epp())
        p.write("policy0_epp", 0)  # "default"
        self.assertEqual(text_of(epp_file(self.root)), "balance_performance")
        p.write("policy0_epp", 0)  # the file still shows what it showed right after: nothing is written
        self.assertEqual(puts, ["default"])
        put(epp_file(self.root), "power")  # the device changed since
        p.write("policy0_epp", 0)
        self.assertEqual(puts, ["default", "default"])
        p.release("policy0_epp")
        self.assertEqual(text_of(epp_file(self.root)), "power")

    def test_default_accepts_a_numeric_hint_and_only_a_listed_name_or_number(self):
        with mock.patch(f"{MODULE}._put", kernel_epp("128")):
            quick(self.root).write("policy0_epp", 0)
        self.assertEqual(text_of(epp_file(self.root)), "128")
        with mock.patch(f"{MODULE}._put", kernel_epp("not_a_name")):
            with self.assertRaises(Refused):
                quick(self.root).write("policy0_epp", 0)

    def test_the_default_alias_does_not_excuse_another_name_that_lands_wrong(self):
        with mock.patch(f"{MODULE}._put", lambda path, text: REAL_PUT(path, "performance")):
            with self.assertRaises(Refused):
                quick(self.root).write("policy0_epp", 4)

    def test_raw_epp_is_listed_only_when_the_epp_file_exists(self):
        a = {x.id: x for x in quick(self.root).actuators()}["policy0_epp_raw"]
        self.assertEqual((a.unit, a.min, a.max, a.safe, a.untargeted), ("epp", 0, 255, "handback", "hold"))
        os.remove(epp_file(self.root, 16))
        self.assertNotIn("policy16_epp_raw", {x.id for x in quick(self.root).actuators()})
        self.assertNotIn("policy16_epp_raw", quick(self.root).read())
        self.assertIn("policy0_epp_raw", quick(self.root).read())

    def test_raw_epp_takes_0_to_255_and_refuses_outside(self):
        p = quick(self.root)
        for value in (0, 255, 128):
            p.write("policy0_epp_raw", value)
            self.assertEqual(text_of(epp_file(self.root)), str(value))
            self.assertEqual(p.read()["policy0_epp_raw"], value)
        for value in (-1, 256):
            with self.assertRaisesRegex(RuntimeError, "outside 0-255"):
                p.write("policy0_epp_raw", value)
        self.assertEqual(text_of(epp_file(self.root)), "128")

    def test_raw_epp_shown_as_a_name_is_accepted_reads_none_and_is_not_rewritten(self):
        p = quick(self.root)
        puts = spy_puts(self, lambda path, text: REAL_PUT(path, "balance_power"))
        p.write("policy0_epp_raw", 100)
        self.assertIsNone(p.read()["policy0_epp_raw"])
        p.write("policy0_epp_raw", 100)
        self.assertEqual(puts, ["100"])
        p.write("policy0_epp_raw", 101)
        self.assertEqual(puts, ["100", "101"])

    def test_raw_epp_readback_that_differs_is_refused(self):
        put(epp_file(self.root), 100)
        p = quick(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: REAL_PUT(path, "40")):
            with self.assertRaises(Refused):
                p.write("policy0_epp_raw", 50)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):
            with self.assertRaises(Refused):
                p.write("policy0_epp_raw", 60)

    def test_raw_epp_prior_is_the_files_text_and_is_written_back_as_text(self):
        for start in ("power", "33"):
            with self.subTest(start=start):
                put(epp_file(self.root), start)
                p = quick(self.root)
                p.claim("policy0_epp_raw")
                self.assertEqual(saved(self.root)["policy0_epp_raw"], start)
                with mock.patch(f"{MODULE}._put", side_effect=REAL_PUT) as puts:
                    p.write("policy0_epp_raw", 77)
                    p.release("policy0_epp_raw")
                self.assertEqual([c.args[1] for c in puts.call_args_list], ["77", start])
                self.assertEqual(text_of(epp_file(self.root)), start)
                self.assertNotIn("policy0_epp_raw", saved(self.root))

    def test_a_claim_of_either_epp_key_is_refused_while_its_twin_is_claimed(self):
        for first, second in (("policy0_epp", "policy0_epp_raw"), ("policy0_epp_raw", "policy0_epp")):
            with self.subTest(first=first):
                p = quick(self.root)
                p.claim(first)
                with self.assertRaisesRegex(OwnerActive, first) as ctx:
                    p.claim(second)
                self.assertIs(type(ctx.exception), OwnerActive)
                self.assertEqual(set(saved(self.root)), {first})
                p.claim("policy16_epp")  # another policy's file is another file
                p.release(first)
                p.claim(second)
                p.release(second)
                p.release("policy16_epp")

    def test_core_with_both_epp_keys_managed_claims_one_and_hands_the_file_to_the_twin(self):
        epp, raw = "cpu-freq/policy0_epp", "cpu-freq/policy0_epp_raw"
        core = Core(write_config(self.tmp, [epp, raw], {epp: 4, raw: 77}))
        core.plugins[NAME] = quick(self.root)
        now = [100.0]
        core.clock = lambda: now[0]
        core.plugin_enable(NAME, True, "test")
        puts = spy_puts(self)
        for _ in range(3):
            now[0] += 6.0
            core.tick()
        held = set(core.status()["claims"])
        self.assertEqual(len(held), 1)
        first = held.pop()
        expect = {epp: "power", raw: "77"}
        self.assertEqual(set(puts), {expect[first]})  # the file sees only the claimed key's writes
        self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
        twin = raw if first == epp else epp
        core._release(first, "test")
        core.cfg["manage"].remove(first)  # the released key is no longer managed, so the twin may take the file
        del puts[:]
        now[0] += 6.0
        core.tick()
        self.assertIn(twin, core.status()["claims"])

    def test_core_with_nothing_managed_lists_the_raw_keys_and_writes_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))
        core.plugins[NAME] = quick(self.root)
        self.assertTrue(core._load_acts(NAME))
        puts = spy_puts(self)
        core.tick()
        self.assertEqual((core.status()["claims"], puts), ({}, []))
        listing = core.listing()["actuators"]
        self.assertIn("cpu-freq/policy0_epp_raw", listing)
        self.assertIn("cpu-freq/policy16_epp_raw", listing)

    def test_core_treats_a_refused_write_as_no_fault_and_retries_it(self):
        key = "cpu-freq/policy0_epp"
        core = Core(write_config(self.tmp, [key], {key: 4}))
        core.plugins[NAME] = quick(self.root)
        now = [100.0]
        core.clock = lambda: now[0]
        core.plugin_enable(NAME, True, "test")
        with mock.patch(f"{MODULE}._put", refuse):
            core.tick()
            self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
        self.assertEqual(text_of(epp_file(self.root)), "balance_performance")
        now[0] += 6.0
        core.tick()
        self.assertEqual(text_of(epp_file(self.root)), "power")
        core.shutdown()
        self.assertEqual(text_of(epp_file(self.root)), "balance_performance")

    def test_core_fuzz_raw_epp_writes_within_bounds_and_never_repeats_a_value(self):
        keys = ["cpu-freq/policy0_epp_raw", "cpu-freq/policy16_epp_raw"]
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpufreq-fuzz-raw") as tmp:
                make_tree(tmp)
                targets = {key: rng.randint(-5, 300) for key in keys}  # in and out of range
                core = Core(write_config(tmp, keys, targets))
                core.plugins[NAME] = quick(tmp)
                now = [100.0]
                core.clock = lambda: now[0]
                with CountedPuts(self) as puts:
                    for _ in range(4):
                        now[0] += 6.0  # past refresh_s: every tick asks again for each unchanged value
                        core.tick()
                for path, text, before in puts.writes:
                    self.assertNotEqual(text, before, (path, text))
                for event in journal_events(tmp):
                    if event["event"] == "write":
                        writes += 1
                        self.assertTrue(0 <= event["new"] <= 255, event)
        self.assertGreaterEqual(writes, 100)
        print(f"fuzz cpu_freq raw epp: 100 seeds, {writes} journaled writes, 0 failing seeds")

if __name__ == "__main__":
    unittest.main()
