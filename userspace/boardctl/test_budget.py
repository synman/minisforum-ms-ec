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

    def test_lowered_budget_w_lowers_the_split_in_force_and_raising_it_restores_it(self):
        self.conf(70, 70)
        passed, why = self.bud.refresh(BOUNDS, False, LIM)
        self.assertEqual(passed, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110})
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=200))
        # the PL2 floor 90 with the card minimums 60 + 60 needs 210 W: the lowest reachable split, infeasible
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 80, P2_KEY: 80})
        self.assertTrue(self.bud.infeasible)
        self.assertIn("200 W", why)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=250))
        self.assertEqual(split, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110})
        self.assertFalse(self.bud.infeasible)

    def test_lowering_never_raises_a_key_even_when_nothing_fits(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=90))  # passed: 70, 70, 90, 90
        put_conf(self.tmp, "rtx-power.conf", None)  # unreadable: the last good split stays the candidate
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_min_w=95))  # PL2 90 is under the 95 W floor
        self.assertEqual(split[P2_KEY], 90)  # PL2 may not rise to 110 W to reach the floor
        self.assertTrue(self.bud.infeasible)

    def test_lowering_takes_the_rest_from_b_when_a_is_at_its_card_minimum(self):
        self.conf(100, 62)
        passed, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=300))
        self.assertEqual(passed, {B_KEY: 100, A_KEY: 62, P1_KEY: 90, P2_KEY: 110})
        put_conf(self.tmp, "rtx-power.conf", None)  # unreadable: the last good split is the candidate
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=230))
        # excess 22 W: B gives 11, A gives only its 2 W above the card minimum 60, so B gives the other 9 W too
        self.assertEqual(split, {B_KEY: 80, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertFalse(self.bud.infeasible)

    def test_lowering_holds_pl1_under_a_pl1_w_lowered_below_the_split_in_force(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=220, pl1_w=60))
        # the excess 10 W is 5 W from each card; PL2 90; PL1 follows pl1_w 60, not the 90 W it held
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 60, P2_KEY: 90})
        self.assertFalse(self.bud.infeasible)

    def test_infeasible_floor_never_raises_a_held_b_under_a_risen_card_minimum(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        rising = dict(BOUNDS, **{B_KEY: (80, 200)})  # the card minimum of B rose to 80 W, above the 70 W held
        split, _ = self.bud.refresh(rising, False, dict(LIM, budget_w=150))
        self.assertTrue(self.bud.infeasible)
        self.assertEqual(split[B_KEY], 70)  # the floor keeps B at the 70 W held: it never raises a key

    def test_fits_refuses_a_split_with_pl1_above_pl1_w(self):
        limits = {"budget_w": 285, "pl1_w": 90, "pl2_min_w": 90, "pl2_max_w": 110}
        self.assertFalse(budget_mod.fits({B_KEY: 70, A_KEY: 70, P1_KEY: 100, P2_KEY: 110}, limits))
        self.assertTrue(budget_mod.fits({B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110}, limits))

    def test_a_lowered_split_is_the_split_in_force_for_the_next_lowering(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM)  # passed: 70, 70, 90, 110
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=220))  # readable confs refuse: lowered
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 90, P2_KEY: 90})
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=230))  # 65 + 65 + 90 is in force: never raised
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 90, P2_KEY: 90})

    def test_pl2_min_w_of_100_shapes_the_refusal(self):
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_min_w=100))  # 110 - 25 = 85 W of PL2 under 100 W
        self.assertIn("leave PL2 85 W under 100 W", why)

    def test_unreadable_confs_lower_a_cached_split_that_breaks_pl2_max(self):
        self.conf(70, 70)
        good, _ = self.bud.refresh(BOUNDS, False, LIM)
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=100))  # cached P2 110 > 100
        self.assertEqual(split, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 100})
        self.assertIn("lowered to fit the 285 W budget", why)

    def test_unreadable_confs_keep_the_cached_split_when_budget_rises(self):
        self.conf(70, 70)
        good, _ = self.bud.refresh(BOUNDS, False, LIM)
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=300))
        self.assertEqual(split, good)
        self.assertIsNotNone(why)


def _enforcing(core):
    return all(k in core.claims for k in MANAGE) and not core._frozen


def _fuzz_one(tmp, rng):
    """One seed: random confs (some invalid), card maxes, a start with PL2 possibly under 90 W (so the claim pushes),
    overrides, write failures, faults, trips, config reloads, restarts and external writes that move a budget key
    behind boardctl's back, sometimes past the budget, and limits changes (budget_w, PL2 and PL1 bounds). The budget
    invariant is read after every hardware call by the fakes, against the config in force at that call, except during
    the one tick after an external write or a limits change, which is read at the tick's end. After every tick while
    the group is enforced, the split must fit the config in force.
    Returns (problems, post-claim counts of writes, releases, partner pushes, external writes and limits changes)."""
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
    problems, externals, limit_changes = [], 0, 0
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
        elif op < 0.50:
            limits = {"budget_w": rng.randint(150, 320), "pl2_max_w": rng.randint(90, 130), "pl1_w": rng.randint(40, 130)}
            limits["pl2_min_w"] = rng.randint(60, limits["pl2_max_w"])
            rig.write(**limits)
            rig.grace = True  # the tick that reads the new limits: per-call checks wait for its end
            limit_changes += 1
        rig.core.tick()
        core = rig.core
        rig.grace = False
        if _enforcing(core) and not core.budget.infeasible:  # infeasible: no split reaches the budget, so nothing is checked
            if not budget_mod.budget_ok(rig.watts(), core.cfg["budget_w"]):
                problems.append(f"step {step} hardware breaks the budget in force: {rig.watts()}")
            # an empty split is a group the config no longer manages (a withheld release can outlive that): no split in force
            if core.split and not budget_mod.fits(core.split, core.cfg):
                problems.append(f"step {step} split does not fit the config in force: {core.split}")
        held = [k for k in MANAGE if k in core.claims]
        # a frozen group keeps the failed key claimed; a withheld release keeps its increase claimed at the written value
        if len(held) not in (0, len(MANAGE)) and not core._frozen and not core._held:
            problems.append(f"step {step} group not all-or-none: {held}")
        if rig.violations:
            problems.append(f"step {step} packet invariant broken: {rig.violations[0]}")
            break
    total = rig.stats_total()
    post = {k: total[k] - base[k] for k in total}
    post["external"] = externals
    post["limits"] = limit_changes
    return problems, post


class BudgetFuzzTests(unittest.TestCase):
    def test_fuzz_packet_invariant(self):
        seeds, failing = 0, []
        totals = {"write": 0, "release": 0, "push": 0, "external": 0, "limits": 0}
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
              f"{totals['external']} external writes, {totals['limits']} limits-change events, "
              f"{len(failing)} failing seeds")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")
        self.assertGreaterEqual(mean, 20)
        self.assertGreater(totals["release"], 0)
        self.assertGreater(totals["push"], 0)
        self.assertGreater(totals["external"], 0)
        self.assertGreater(totals["limits"], 0)


if __name__ == "__main__":
    unittest.main()
