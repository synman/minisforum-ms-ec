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
LIM = {"budget_w": 285, "pl1_w": 90, "pl2_min_w": 90, "pl2_max_w": 110, "split_w": None}  # the config defaults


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
        split, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 90, A_KEY: 95, P1_KEY: 90, P2_KEY: 100})
        self.assertTrue(budget_mod.budget_ok(split, 285))

    def test_pl2_is_capped_at_110(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(split[P2_KEY], 110)

    def test_gpu_watts_clamp_to_the_card_max(self):
        self.conf(300, 60)
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (60, 120)}), False, LIM)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 120, A_KEY: 60, P1_KEY: 90, P2_KEY: 105})

    def test_refusal_below_pl2_min_keeps_the_last_good_split(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(good[P2_KEY], 105)
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(split, good)
        self.assertIn("PL2 85 W under 90 W", why)

    def test_fallback_before_any_good_split(self):
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(split, dict(zip(KEYS, FALLBACK)))
        self.assertIsNotNone(why)

    def test_unreadable_conf_is_refused_and_keeps_the_last_good(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(good[B_KEY], 90)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(split, good)
        self.assertIn("POWER_LIMIT_W", why)

    def test_mtime_change_is_reread(self):
        self.conf(90, 90)
        self.bud.refresh(BOUNDS, False, LIM)
        self.conf(70, 70)
        split, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertIsNone(why)
        self.assertEqual(split[B_KEY], 70)

    def test_card_minimum_that_breaks_the_budget_keeps_the_last_passing_split(self):
        self.conf(80, 80)
        passed, _ = self.bud.refresh(BOUNDS, False, LIM)
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM)  # 150 + 80 + 110 > 285
        self.assertEqual(split, passed)
        self.assertIn("breaks the 285 W budget", why)

    def test_no_split_when_no_split_ever_passed(self):
        self.conf(80, 80)
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM)
        self.assertIsNone(split)
        self.assertIn("breaks the 285 W budget", why)
        fresh = Budget(self.tmp)
        put_conf(self.tmp, "rtx-power.conf", None)  # no good split, and the FALLBACK's clamp breaks too
        split, why = fresh.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM)
        self.assertIsNone(split)
        self.assertIsNotNone(why)

    def test_budget_w_from_limits_refuses_and_names_it(self):
        self.conf(90, 95)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=200))  # PL2 would be 15 W
        self.assertIsNone(split)
        self.assertIn("200 W", why)

    def test_pl2_limits_from_limits_shape_the_split(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=100))
        self.assertEqual(split[P2_KEY], 100)

    def test_pl1_w_from_limits_sets_pl1_held_at_or_under_pl2(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=70))
        self.assertEqual((split[P1_KEY], split[P2_KEY]), (70, 110))
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=120))  # above PL2: held at PL2
        self.assertEqual((split[P1_KEY], split[P2_KEY]), (110, 110))

    def test_split_w_overrides_the_confs_and_needs_no_conf_files(self):
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, split_w={B_KEY: 70, A_KEY: 75}))
        self.assertIsNone(why)  # no conf files exist under this root: split_w is never read from them
        self.assertEqual(split, {B_KEY: 70, A_KEY: 75, P1_KEY: 90, P2_KEY: 110})

    def test_split_w_overrides_present_confs(self):
        self.conf(90, 95)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, split_w={B_KEY: 70, A_KEY: 75}))
        self.assertEqual((split[B_KEY], split[A_KEY]), (70, 75))


def _enforcing(core):
    return all(k in core.claims for k in MANAGE) and not core._frozen


def _fuzz_one(tmp, rng):
    """One seed: random confs (some invalid), card maxes, a start with PL2 possibly under 90 W (so the claim pushes),
    overrides, write failures, faults, trips, config reloads, restarts and external writes that move a budget key
    behind boardctl's back, sometimes past the budget. The invariant is read after every hardware call by the fakes,
    except during the one tick that puts an external write back, where it is read at the tick's end.
    Returns (problems, post-claim counts of writes, releases, partner pushes and external writes)."""
    maxb, maxa = rng.randint(60, 200), rng.randint(60, 200)
    b = rng.randint(60, min(maxb, 135))
    a = rng.randint(60, min(maxa, 195 - b))
    p1 = rng.randint(15, 90)
    p2 = rng.randint(p1, min(110, 285 - a - b))
    nvml = dict(NVML_SPEC, acts=[["blackwell_power_limit_w", "W", 60, maxb, "handback", "hold"],
                                 ["ada_power_limit_w", "W", 60, maxa, "handback", "hold"]],
                hw={"blackwell_power_limit_w": b, "ada_power_limit_w": a})
    cpu = dict(CPU_SPEC, hw={"pl1_w": p1, "pl2_w": p2})
    rig = BudgetRig(tmp, nvml=nvml, cpu=cpu, b=rng.choice([None, rng.randint(0, 300)]),
                    a=rng.choice([None, rng.randint(0, 300)]), refresh_s=0.0)
    rig.core.tick()  # a clean first claim; the counts below start after it
    base = rig.stats_total()
    problems, externals = [], 0
    for step in range(60):
        core = rig.core
        nv, cp = core.plugins["nvml-gpu"], core.plugins["cpu-power"]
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
        elif op < 0.45:
            rig.restart()
        elif op < 0.48 and _enforcing(core) and not nv.faults and not cp.faults:
            key = rng.choice(MANAGE)
            plug = core.plugins[key.split("/", 1)[0]]
            aid = key.split("/", 1)[1]
            act = plug.acts[aid]
            value = min(max(plug.hw[aid] + rng.choice([-30, -5, 5, 20, 40]), act.min), act.max)
            rig.external(key, value)  # behind boardctl's back, sometimes past the budget
            rig.grace = True
            externals += 1
        rig.core.tick()
        core = rig.core
        if rig.grace:  # the first tick after an external write: the invariant must hold by its end
            rig.grace = False
            if not budget_mod.budget_ok(rig.watts(), rig.core.cfg["budget_w"]):
                problems.append(f"step {step} invariant broken one tick after an external write")
        held = [k for k in MANAGE if k in core.claims]
        if len(held) not in (0, len(MANAGE)) and not core._frozen:  # a frozen group keeps the failed key claimed
            problems.append(f"step {step} group not all-or-none: {held}")
        if rig.violations:
            problems.append(f"step {step} packet invariant broken: {rig.violations[0]}")
            break
    total = rig.stats_total()
    post = {k: total[k] - base[k] for k in total}
    post["external"] = externals
    return problems, post


class BudgetFuzzTests(unittest.TestCase):
    def test_fuzz_packet_invariant(self):
        seeds, failing = 0, []
        totals = {"write": 0, "release": 0, "push": 0, "external": 0}
        for seed in range(300):
            tmp = tempfile.mkdtemp(prefix="bz")
            try:
                problems, post = _fuzz_one(tmp, random.Random(seed))
            finally:
                shutil.rmtree(tmp, True)
            seeds += 1
            for k in totals:
                totals[k] += post[k]
            print(f"seed {seed}: post-claim writes {post['write']}, releases {post['release']}, "
                  f"partner pushes {post['push']}, external writes {post['external']}")
            if problems:
                failing.append((seed, problems[:2]))
        mean = totals["write"] / seeds
        print(f"fuzz_budget: {seeds} seeds, {totals['write']} post-claim writes (mean {mean:.1f} per seed), "
              f"{totals['release']} releases, {totals['push']} partner pushes, "
              f"{totals['external']} external writes, {len(failing)} failing seeds")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")
        self.assertGreaterEqual(mean, 20)
        self.assertGreater(totals["release"], 0)
        self.assertGreater(totals["push"], 0)
        self.assertGreater(totals["external"], 0)


if __name__ == "__main__":
    unittest.main()
