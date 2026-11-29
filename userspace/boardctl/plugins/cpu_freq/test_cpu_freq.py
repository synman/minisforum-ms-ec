"""cpu_freq tests: fake pstate and cpufreq trees only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugins.cpu_freq import CpuFreqPlugin

NAME = "cpu-freq"
MODULE = "userspace.boardctl.plugins.cpu_freq"
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PSTATE = "sys/devices/system/cpu/intel_pstate"
POLICIES = "sys/devices/system/cpu/cpufreq"
SAVED = "run/boardctl/cpu-freq-saved.json"


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"{text}\n")


def make_tree(root):
    """pstate at 100/14/0; policy0 is a P core (cpuinfo 800000-5500000 kHz), policy16 an E core (to 4700000)."""
    put(os.path.join(root, PSTATE, "max_perf_pct"), 100)
    put(os.path.join(root, PSTATE, "min_perf_pct"), 14)
    put(os.path.join(root, PSTATE, "no_turbo"), 0)
    for n, hi in ((0, 5500000), (16, 4700000)):
        d = os.path.join(root, POLICIES, f"policy{n}")
        put(os.path.join(d, "cpuinfo_min_freq"), 800000)
        put(os.path.join(d, "cpuinfo_max_freq"), hi)
        put(os.path.join(d, "scaling_min_freq"), 800000)
        put(os.path.join(d, "scaling_max_freq"), hi)
        put(os.path.join(d, "scaling_cur_freq"), 4000000)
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
        self.assertEqual((acts["max_perf_pct"].min, acts["max_perf_pct"].max), (1, 100))
        self.assertEqual((acts["min_perf_pct"].min, acts["min_perf_pct"].max), (1, 100))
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
            "max_perf_pct": 100, "min_perf_pct": 14, "no_turbo": 0,
            "policy0_max_mhz": 5500, "policy0_min_mhz": 800, "policy0_cur_mhz": 4000,
            "policy16_max_mhz": 4700, "policy16_min_mhz": 800, "policy16_cur_mhz": 4000})

    def test_floor_is_min_and_none_when_unreadable(self):
        p = fake(self.root)
        self.assertEqual(p.floor("max_perf_pct", {"cpu-freq/max_perf_pct": 100}), 1)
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

    def test_write_readback_mismatch_raises(self):
        p = fake(self.root)
        with mock.patch(f"{MODULE}._put", lambda path, text: None):  # the write is silently dropped
            with self.assertRaisesRegex(RuntimeError, "reads back 5500"):
                p.write("policy0_max_mhz", 3000)
        p.write("policy0_max_mhz", 3000)
        self.assertEqual(scaling(self.root, 0, "max"), 3000000)

    def test_min_never_above_max_for_pstate_and_policy(self):
        p = fake(self.root)
        p.write("max_perf_pct", 50)
        with self.assertRaisesRegex(RuntimeError, "would cross min_perf_pct"):
            p.write("max_perf_pct", 10)  # min is 14
        with self.assertRaisesRegex(RuntimeError, "would cross max_perf_pct"):
            p.write("min_perf_pct", 60)  # max is 50
        p.write("min_perf_pct", 50)  # equal is allowed
        p.write("policy0_max_mhz", 1500)
        with self.assertRaisesRegex(RuntimeError, "would cross policy0_max_mhz"):
            p.write("policy0_min_mhz", 2000)
        p.write("policy0_max_mhz", 800)  # equal to the min is allowed

    def test_write_bounds_are_enforced(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 1-100"):
            p.write("max_perf_pct", 0)
        with self.assertRaisesRegex(RuntimeError, "outside 1-100"):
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
        self.assertEqual(actuators["cpu-freq/max_perf_pct"]["floor"], 1)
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


if __name__ == "__main__":
    unittest.main()
