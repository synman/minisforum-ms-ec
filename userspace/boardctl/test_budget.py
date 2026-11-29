"""boardctl packet power budget tests: the split arithmetic, the budget confs, and the invariant fuzz."""
import os
import random
import shutil
import tempfile
import unittest

from . import budget as budget_mod
from .budget import A_KEY, B_KEY, FALLBACK, KEYS, P1_KEY, P2_KEY, Budget
from .core import Refused
from .test_core import BudgetRig, MANAGE, NVML_SPEC, CPU_SPEC, put_conf

BOUNDS = {B_KEY: (60, 200), A_KEY: (60, 200), P1_KEY: (15, 125), P2_KEY: (15, 125)}


class SplitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bs")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bud = Budget(self.tmp)

    def conf(self, b, a):
        put_conf(self.tmp, "rtx-power.conf", b)
        put_conf(self.tmp, "rtx-power-ada.conf", a)

    def test_split_arithmetic(self):
        self.conf(90, 95)
        split, why = self.bud.refresh(BOUNDS, False)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 90, A_KEY: 95, P1_KEY: 90, P2_KEY: 100})
        self.assertTrue(budget_mod.budget_ok(split))

    def test_pl2_is_capped_at_110(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False)
        self.assertEqual(split[P2_KEY], 110)

    def test_gpu_watts_clamp_to_the_card_max(self):
        self.conf(300, 60)
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (60, 120)}), False)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 120, A_KEY: 60, P1_KEY: 90, P2_KEY: 105})

    def test_refusal_below_pl2_min_keeps_the_last_good_split(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False)
        self.assertEqual(good[P2_KEY], 105)
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False)
        self.assertEqual(split, good)
        self.assertIn("PL2 85 W under 90 W", why)

    def test_fallback_before_any_good_split(self):
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False)
        self.assertEqual(split, dict(zip(KEYS, FALLBACK)))
        self.assertIsNotNone(why)

    def test_unreadable_conf_is_refused_and_keeps_the_last_good(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False)
        self.assertEqual(good[B_KEY], 90)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False)
        self.assertEqual(split, good)
        self.assertIn("POWER_LIMIT_W", why)

    def test_mtime_change_is_reread(self):
        self.conf(90, 90)
        self.bud.refresh(BOUNDS, False)
        self.conf(70, 70)
        split, why = self.bud.refresh(BOUNDS, False)
        self.assertIsNone(why)
        self.assertEqual(split[B_KEY], 70)


def _fuzz_one(tmp, rng):
    """One seed: random confs (some invalid), card maxes, overrides, write failures, faults, trips and reloads.
    The invariant is read after every hardware call by the fakes; returns (problems, writes)."""
    maxb, maxa = rng.randint(60, 200), rng.randint(60, 200)
    b = rng.randint(60, min(maxb, 135))
    a = rng.randint(60, min(maxa, 195 - b))
    p2 = rng.randint(90, min(110, 285 - a - b))
    nvml = dict(NVML_SPEC, acts=[["blackwell_power_limit_w", "W", 60, maxb, "handback", "hold"],
                                 ["ada_power_limit_w", "W", 60, maxa, "handback", "hold"]],
                hw={"blackwell_power_limit_w": b, "ada_power_limit_w": a})
    cpu = dict(CPU_SPEC, hw={"pl1_w": rng.randint(15, 90), "pl2_w": p2})
    rig = BudgetRig(tmp, nvml=nvml, cpu=cpu, b=rng.choice([None, rng.randint(0, 300)]),
                    a=rng.choice([None, rng.randint(0, 300)]))
    core = rig.core
    nv, cp = core.plugins["nvml-gpu"], core.plugins["cpu-power"]
    problems, steps = [], 0
    core.tick()  # a clean first claim, so every seed writes; the random steps follow
    for step in range(60):
        steps += 1
        op = rng.random()
        if op < 0.08:
            try:
                core.set(rng.choice(MANAGE), rng.randint(40, 210), "fuzz")
            except Refused:
                pass
        elif op < 0.12:
            core.clear(rng.choice(MANAGE), "fuzz")
        elif op < 0.20:
            put_conf(tmp, "rtx-power.conf", rng.choice([None, rng.randint(0, 300)]))
        elif op < 0.26:
            put_conf(tmp, "rtx-power-ada.conf", rng.choice([None, rng.randint(0, 300)]))
        elif op < 0.31:
            cp.hot = not cp.hot
        elif op < 0.38:
            plug = rng.choice([nv, cp])
            plug.faults ^= {rng.choice(["write", "release", "read", "claim"])}
        elif op < 0.41:
            rig.write(manage=rng.choice([MANAGE, MANAGE[:2], MANAGE[2:], [MANAGE[0]], []]),
                      targets={B_KEY: rng.randint(60, 200)})
        elif op < 0.43:
            core.plugin_enable(rng.choice(["nvml-gpu", "cpu-power"]), rng.random() < 0.7, "fuzz")
        core.tick()
        held = [k for k in MANAGE if k in core.claims]
        if len(held) not in (0, len(MANAGE)) and not core._frozen:  # a frozen group keeps the failed key claimed
            problems.append(f"step {step} group not all-or-none: {held}")
        if rig.violations:
            problems.append(f"step {step} packet invariant broken: {rig.violations[0]}")
            break
    writes = nv.attempts.get("write", 0) + cp.attempts.get("write", 0)
    if writes == 0:
        problems.append("no write happened")
    return problems, writes


class BudgetFuzzTests(unittest.TestCase):
    def test_fuzz_packet_invariant(self):
        seeds, writes, failing = 0, 0, []
        for seed in range(300):
            tmp = tempfile.mkdtemp(prefix="bz")
            try:
                problems, n = _fuzz_one(tmp, random.Random(seed))
            finally:
                shutil.rmtree(tmp, True)
            seeds += 1
            writes += n
            if problems:
                failing.append((seed, problems[:2]))
        print(f"\nfuzz_budget: {seeds} seeds, {writes} writes, {len(failing)} failing seeds")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")


if __name__ == "__main__":
    unittest.main()
