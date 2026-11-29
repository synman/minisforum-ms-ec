"""cpu_power tests: fake RAPL trees and fake service checks only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugins.cpu_power import OWNER, CpuPowerPlugin

NAME = "cpu-power"
MODULE = "userspace.boardctl.plugins.cpu_power"
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RAPL = "sys/class/powercap/intel-rapl:0"
SAVED = "run/boardctl/cpu-power-saved.json"


def make_tree(root, pl1=90, pl2=110, rapl_max=55):
    """A fake intel-rapl:0 under root. rapl_max is the constraint_0_max_power_uw file, which must be ignored."""
    rapl = os.path.join(root, RAPL)
    os.makedirs(rapl, exist_ok=True)
    files = {"constraint_0_power_limit_uw": pl1 * 1_000_000, "constraint_1_power_limit_uw": pl2 * 1_000_000,
             "constraint_0_max_power_uw": rapl_max * 1_000_000,
             "constraint_0_time_window_us": 1_000_000, "constraint_1_time_window_us": 2440}
    for name, value in files.items():
        with open(os.path.join(rapl, name), "w") as f:
            f.write(f"{value}\n")
    return root


def limit(root, aid):
    name = {"pl1_w": "constraint_0_power_limit_uw", "pl2_w": "constraint_1_power_limit_uw"}[aid]
    with open(os.path.join(root, RAPL, name)) as f:
        return int(f.read()) // 1_000_000


def saved(root):
    with open(os.path.join(root, SAVED)) as f:
        return json.load(f)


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

    def test_bounds_are_fixed_and_the_rapl_max_file_is_ignored(self):
        acts = {a.id: a for a in fake(self.root).actuators()}
        self.assertEqual(set(acts), {"pl1_w", "pl2_w"})
        for a in acts.values():  # the max file reads 55 W here; the bound stays 125
            self.assertEqual((a.unit, a.min, a.max, a.safe), ("W", 15, 125, "handback"))

    def test_readings(self):
        self.assertEqual(fake(self.root).read(),
                         {"pl1_w": 90, "pl2_w": 110, "pl1_window_s": 1.0, "pl2_window_s": 0.00244})

    def test_floor_is_min_and_none_when_unreadable(self):
        p = fake(self.root)
        self.assertEqual(p.floor("pl1_w", {"cpu-power/pl1_w": 90}), 15)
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

    def test_pl1_never_above_pl2(self):
        p = fake(self.root)  # PL1 90, PL2 110
        with self.assertRaisesRegex(RuntimeError, "above the current PL2"):
            p.write("pl1_w", 120)
        with self.assertRaisesRegex(RuntimeError, "below the current PL1"):
            p.write("pl2_w", 80)
        p.write("pl1_w", 110)
        p.write("pl2_w", 110)  # equal is allowed
        self.assertEqual((limit(self.root, "pl1_w"), limit(self.root, "pl2_w")), (110, 110))

    def test_write_bounds_and_unreadable_pair_refuse(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 15-125"):
            p.write("pl2_w", 130)
        with self.assertRaisesRegex(RuntimeError, "outside 15-125"):
            p.write("pl1_w", 14)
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
        self.assertEqual(actuators["cpu-power/pl1_w"]["floor"], 15)
        self.assertEqual(actuators["cpu-power/pl2_w"]["floor"], 15)
        self.assertEqual(limit(self.root, "pl1_w"), 90)
        self.assertEqual(limit(self.root, "pl2_w"), 110)

    def test_core_fuzz_every_write_lies_within_bounds(self):
        keys = ["cpu-power/pl1_w", "cpu-power/pl2_w"]
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="cpupower-fuzz") as tmp:
                make_tree(tmp)
                targets = {key: rng.randint(-50, 250) for key in keys}  # in and out of range
                core = Core(write_config(tmp, keys, targets))
                core.plugins[NAME] = fake(tmp)
                for _ in range(4):
                    core.tick()
                for event in journal_events(tmp):
                    if event["event"] == "write":
                        writes += 1
                        self.assertTrue(15 <= event["new"] <= 125, event)
        self.assertGreaterEqual(writes, 100)


if __name__ == "__main__":
    unittest.main()
