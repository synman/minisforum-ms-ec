"""boardctl packet power budget tests: the split arithmetic, the budget confs, and the invariant fuzz."""
import os
import random
import shutil
import tempfile
import unittest

from . import budget as budget_mod
from .budget import A_KEY, B_KEY, FALLBACK, KEYS, P1_KEY, P2_KEY, Budget
from .core import Refused
from .seed_parts import in_parts
from .test_core import BudgetRig, MANAGE, NVML_SPEC, CPU_SPEC, put_conf, set_card_min, drop_act, unlist_act, add_act

BOUNDS = {B_KEY: (60, 200), A_KEY: (60, 200), P1_KEY: (15, 125), P2_KEY: (15, 125)}
LIM = {"budget_w": 285, "pl1_w": 90, "pl2_min_w": 90, "pl2_max_w": 110, "split_w": None}  # the config defaults
HI = {B_KEY: 1000, A_KEY: 1000, P1_KEY: 1000, P2_KEY: 1000}  # readings that never cap a candidate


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
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 90, A_KEY: 95, P1_KEY: 90, P2_KEY: 100})
        self.assertTrue(budget_mod.budget_ok(split, 285))

    def test_an_absent_key_counts_zero_watts_in_the_split(self):
        self.conf(90, 95)
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI, absent={P1_KEY})  # PL1 has no actuator: its bounds are 0 to 0
        self.assertIsNone(why)
        self.assertEqual(split[P1_KEY], 0)

    def test_pl2_is_capped_at_110(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(split[P2_KEY], 110)

    def test_gpu_watts_clamp_to_the_card_max(self):
        self.conf(300, 60)
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (60, 120)}), False, LIM, HI)
        self.assertIsNone(why)
        self.assertEqual(split, {B_KEY: 120, A_KEY: 60, P1_KEY: 90, P2_KEY: 105})

    def test_refusal_below_pl2_min_keeps_the_last_good_split(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(good[P2_KEY], 105)
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(split, good)
        self.assertIn("PL2 85 W under 90 W", why)

    def test_fallback_before_any_good_split(self):
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(split, dict(zip(KEYS, FALLBACK)))
        self.assertIsNotNone(why)

    def test_unreadable_conf_is_refused_and_keeps_the_last_good(self):
        self.conf(90, 90)
        good, _ = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(good[B_KEY], 90)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(split, good)
        self.assertIn("POWER_LIMIT_W", why)

    def test_mtime_change_is_reread(self):
        self.conf(90, 90)
        self.bud.refresh(BOUNDS, False, LIM, HI)
        self.conf(70, 70)
        split, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertIsNone(why)
        self.assertEqual(split[B_KEY], 70)

    def test_card_minimum_that_breaks_the_budget_lowers_from_the_split_in_force(self):
        self.conf(80, 80)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 80, 80, PL1 90, PL2 110
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM, HI)  # 150 + 80 + 110 > 285
        # B is driven at its minimum 150 W; A gives its 20 W down to 60 W; PL2 holds its 90 W floor, a 15 W overrun
        self.assertEqual(split, {B_KEY: 150, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertTrue(self.bud.infeasible)
        self.assertIn("breaks the 285 W budget", why)

    def test_start_that_breaks_the_budget_lowers_from_the_readings_and_is_not_refused(self):
        # R2: no split ever passed. B's card minimum 150 W is forced; the lowering starts from the readings, so A and
        # PL2 come down and the only raise is B to its card minimum
        self.conf(80, 80)
        readings = {B_KEY: 80, A_KEY: 80, P1_KEY: 90, P2_KEY: 110}
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM, readings)
        self.assertEqual(split, {B_KEY: 150, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertTrue(self.bud.infeasible)
        self.assertIn("breaks the 285 W budget", why)
        fresh = Budget(self.tmp)
        put_conf(self.tmp, "rtx-power.conf", None)  # no good split: the FALLBACK candidate, still capped at the readings
        split, why = fresh.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM, readings)
        self.assertEqual(split, {B_KEY: 150, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertIsNotNone(why)

    def test_start_over_budget_lowers_from_the_readings_never_raising(self):
        readings = {B_KEY: 100, A_KEY: 100, P1_KEY: 90, P2_KEY: 110}
        put_conf(self.tmp, "rtx-power.conf", None)  # no good split: the FALLBACK candidate
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=240), readings)
        self.assertEqual(split, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 100})
        self.assertFalse(self.bud.infeasible)
        self.assertTrue(all(split[k] <= readings[k] for k in KEYS))

    def test_no_reading_and_no_split_ever_passed_returns_none(self):
        put_conf(self.tmp, "rtx-power.conf", None)  # refused: the FALLBACK candidate, which does not fit
        split, why = self.bud.refresh(dict(BOUNDS, **{B_KEY: (150, 200)}), False, LIM, dict(HI, **{A_KEY: None}))
        self.assertIsNone(split)
        self.assertIn("no reading", why)

    def test_budget_w_from_limits_refuses_and_names_it(self):
        self.conf(90, 95)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=200), HI)  # PL2 would be 15 W
        # no split ever passed: the lowest reachable split is driven, never refused, so a low budget_w never turns the guard off
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertTrue(self.bud.infeasible)
        self.assertIn("200 W", why)

    def test_pl2_limits_from_limits_shape_the_split(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=100), HI)
        self.assertEqual(split[P2_KEY], 100)

    def test_pl1_w_from_limits_sets_pl1_held_at_or_under_pl2(self):
        self.conf(60, 60)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=70), HI)
        self.assertEqual((split[P1_KEY], split[P2_KEY]), (70, 110))
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=120), HI)  # above PL2: held at PL2
        self.assertEqual((split[P1_KEY], split[P2_KEY]), (110, 110))

    def test_split_w_overrides_the_confs_and_needs_no_conf_files(self):
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, split_w={B_KEY: 70, A_KEY: 75}), HI)
        self.assertIsNone(why)  # no conf files exist under this root: split_w is never read from them
        self.assertEqual(split, {B_KEY: 70, A_KEY: 75, P1_KEY: 90, P2_KEY: 110})

    def test_split_w_overrides_present_confs(self):
        self.conf(90, 95)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, split_w={B_KEY: 70, A_KEY: 75}), HI)
        self.assertEqual((split[B_KEY], split[A_KEY]), (70, 75))

    def test_lowered_budget_w_lowers_the_split_in_force_and_raising_it_restores_it(self):
        self.conf(70, 70)
        passed, why = self.bud.refresh(BOUNDS, False, LIM, HI)
        self.assertEqual(passed, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110})
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=200), HI)
        # the PL2 floor 90 with the card minimums 60 + 60 needs 210 W: PL2 holds 90 W, infeasible, a 10 W overrun
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertTrue(self.bud.infeasible)
        self.assertIn("200 W", why)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=250), HI)
        self.assertEqual(split, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110})
        self.assertFalse(self.bud.infeasible)

    def test_lowering_never_raises_a_key_even_when_nothing_fits(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=90), HI)  # passed: 70, 70, 90, 90
        put_conf(self.tmp, "rtx-power.conf", None)  # unreadable: the last good split stays the candidate
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_min_w=95), HI)  # PL2 90 is under the 95 W floor
        self.assertEqual(split[P2_KEY], 90)  # PL2 may not rise to 110 W to reach the floor
        self.assertTrue(self.bud.infeasible)

    def test_lowering_takes_the_rest_from_b_when_a_is_at_its_card_minimum(self):
        self.conf(100, 62)
        passed, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=300), HI)
        self.assertEqual(passed, {B_KEY: 100, A_KEY: 62, P1_KEY: 90, P2_KEY: 110})
        put_conf(self.tmp, "rtx-power.conf", None)  # unreadable: the last good split is the candidate
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=230), HI)
        # excess 22 W: B gives 11, A gives only its 2 W above the card minimum 60, so B gives the other 9 W too
        self.assertEqual(split, {B_KEY: 80, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertFalse(self.bud.infeasible)

    def test_lowering_holds_pl1_under_a_pl1_w_lowered_below_the_split_in_force(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=220, pl1_w=60), HI)
        # the excess 10 W is 5 W from each card; PL2 90; PL1 follows pl1_w 60, not the 90 W it held
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 60, P2_KEY: 90})
        self.assertFalse(self.bud.infeasible)

    def test_held_b_under_a_risen_card_minimum_is_driven_at_the_minimum(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        rising = dict(BOUNDS, **{B_KEY: (80, 200)})  # the card minimum of B rose to 80 W, above the 70 W held
        split, _ = self.bud.refresh(rising, False, dict(LIM, budget_w=150), HI)
        self.assertTrue(self.bud.infeasible)
        self.assertEqual(split[B_KEY], 80)  # the device forces B to 80 W: the held value is clamped, never driven under

    def test_card_minimum_rise_lowers_from_the_clamped_split(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        rising = dict(BOUNDS, **{B_KEY: (80, 200)})  # B's minimum rose to 80 W; the split in force is clamped to it
        split, _ = self.bud.refresh(rising, False, dict(LIM, budget_w=235), HI)
        self.assertEqual(split, {B_KEY: 80, A_KEY: 65, P1_KEY: 90, P2_KEY: 90})
        self.assertTrue(budget_mod.budget_ok(split, 235))
        self.assertFalse(self.bud.infeasible)

    def test_lowering_rounds_an_odd_excess_up_on_b(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=225), HI)  # excess 5 W: B gives 3 W, A gives 2 W
        self.assertEqual(split, {B_KEY: 67, A_KEY: 68, P1_KEY: 90, P2_KEY: 90})

    def test_the_cpu_gives_first_then_the_gpus(self):
        """Held at 70, 70, PL1 90, PL2 110: at 240 W only PL2 gives (down to 100 W); at 225 W PL2 reaches its 90 W floor
        and B and A give the rest, B the rounded-up half."""
        for budget_w, want in ((240, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 100}),
                               (225, {B_KEY: 67, A_KEY: 68, P1_KEY: 90, P2_KEY: 90})):
            with self.subTest(budget_w=budget_w):
                bud = Budget(self.tmp)
                self.conf(70, 70)
                bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
                put_conf(self.tmp, "rtx-power.conf", None)
                put_conf(self.tmp, "rtx-power-ada.conf", None)
                split, _ = bud.refresh(BOUNDS, False, dict(LIM, budget_w=budget_w), HI)
                self.assertEqual(split, want)

    def test_lowering_keeps_pl2_at_its_card_minimum(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(dict(BOUNDS, **{P2_KEY: (100, 125)}), False, dict(LIM, budget_w=220), HI)
        # PL2's card minimum 100 W is the floor, so the excess 20 W falls on B and A: PL2 keeps 100 W
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 90, P2_KEY: 100})

    def test_lowering_never_raises_pl1_above_the_split_in_force(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=60), HI)  # passed: 70, 70, PL1 60, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=220, pl1_w=90), HI)
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 60, P2_KEY: 90})  # PL1 stays at 60 W, not raised to 90

    def test_infeasible_floor_never_raises_pl1_above_the_split_in_force(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, dict(LIM, pl1_w=60), HI)  # passed: 70, 70, PL1 60, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=200, pl1_w=90), HI)
        self.assertTrue(self.bud.infeasible)  # PL2 holds its 90 W floor; PL1 holds 60 W, not raised to pl1_w 90
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 60, P2_KEY: 90})

    def test_infeasible_floor_holds_pl2_at_90_and_reports_the_overrun(self):
        """The operator's ruling: when even the minimums break the budget, PL2 holds its 90 W floor and the overrun is reported."""
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=180), HI)  # 60 + 60 leave 60 W under the 90 W floor
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 90, P2_KEY: 90})
        self.assertLessEqual(split[P1_KEY], split[P2_KEY])
        self.assertTrue(self.bud.infeasible)
        self.assertIn("an overrun of 30 W", why)

    def test_infeasible_floor_never_raises_a_pl2_held_under_the_floor(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, dict(LIM, pl2_min_w=60, pl2_max_w=80), HI)  # passed: 70, 70, PL1 80, PL2 80
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=180, pl2_max_w=80), HI)  # floor 90, PL2 held at 80
        self.assertEqual(split[P2_KEY], 80)  # the floor is a lower bound for lowering, never a reason to raise
        self.assertEqual((split[B_KEY], split[A_KEY]), (60, 60))
        self.assertTrue(self.bud.infeasible)

    def test_infeasible_floor_caps_each_key_at_its_reading(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        readings = dict(HI, **{P2_KEY: 80})  # the hardware holds PL2 at 80 W, under the 90 W floor
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=180), readings)
        self.assertTrue(self.bud.infeasible)
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 80, P2_KEY: 80})

    def test_floor_split_never_puts_pl2_under_the_pl1_card_minimum(self):
        # PL1's card minimum 125 W is forced; PL2's reading 99 W would cap PL2 under it, so PL2 is raised to 125 W
        bounds = dict(BOUNDS, **{P1_KEY: (125, 125)})
        held = {B_KEY: 70, A_KEY: 70, P1_KEY: 125, P2_KEY: 110}
        readings = {B_KEY: 70, A_KEY: 70, P1_KEY: 125, P2_KEY: 99}
        split = budget_mod._floor(held, bounds, dict(LIM, pl2_max_w=90), readings)
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 125, P2_KEY: 125})
        self.assertLessEqual(split[P1_KEY], split[P2_KEY])

    def test_fits_refuses_a_split_with_pl1_above_pl1_w(self):
        limits = {"budget_w": 285, "pl1_w": 90, "pl2_min_w": 90, "pl2_max_w": 110}
        self.assertFalse(budget_mod.fits({B_KEY: 70, A_KEY: 70, P1_KEY: 100, P2_KEY: 110}, limits))
        self.assertTrue(budget_mod.fits({B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 110}, limits))

    def test_pl1_card_minimum_105_holds_pl1_and_pl2_and_lowers_b_and_a(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        bounds = dict(BOUNDS, **{P1_KEY: (105, 125)})  # PL1's card minimum is 105 W: the card forces it up
        split, why = self.bud.refresh(bounds, False, dict(LIM, budget_w=235), HI)
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 105, P2_KEY: 105})  # B and A give up the rest, PL2 follows PL1
        self.assertTrue(budget_mod.budget_ok(split, 235))
        self.assertFalse(self.bud.infeasible)
        self.assertIn("lowered", why)

    def test_pl1_card_minimum_105_under_a_tight_budget_reads_infeasible(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, PL1 90, PL2 110
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        bounds = dict(BOUNDS, **{P1_KEY: (105, 125)})
        split, _ = self.bud.refresh(bounds, False, dict(LIM, budget_w=200), HI)
        self.assertTrue(self.bud.infeasible)  # 105 W PL1 and PL2 and B and A at their minimums cannot fit 200 W
        self.assertEqual(split, {B_KEY: 60, A_KEY: 60, P1_KEY: 105, P2_KEY: 105})

    def test_a_lowered_split_is_the_split_in_force_for_the_next_lowering(self):
        self.conf(70, 70)
        self.bud.refresh(BOUNDS, False, LIM, HI)  # passed: 70, 70, 90, 110
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=220), HI)  # readable confs refuse: lowered
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 90, P2_KEY: 90})
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, _ = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=230), HI)  # 65 + 65 + 90 is in force: never raised
        self.assertEqual(split, {B_KEY: 65, A_KEY: 65, P1_KEY: 90, P2_KEY: 90})

    def test_pl2_min_w_of_100_shapes_the_refusal(self):
        self.conf(100, 100)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_min_w=100), HI)  # 110 - 25 = 85 W of PL2 under 100 W
        self.assertIn("leave PL2 85 W under 100 W", why)

    def test_unreadable_confs_lower_a_cached_split_that_breaks_pl2_max(self):
        self.conf(70, 70)
        good, _ = self.bud.refresh(BOUNDS, False, LIM, HI)
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, pl2_max_w=100), HI)  # cached P2 110 > 100
        self.assertEqual(split, {B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 100})
        self.assertIn("lowered to fit the 285 W budget", why)

    def test_unreadable_confs_keep_the_cached_split_when_budget_rises(self):
        self.conf(70, 70)
        good, _ = self.bud.refresh(BOUNDS, False, LIM, HI)
        put_conf(self.tmp, "rtx-power.conf", None)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        split, why = self.bud.refresh(BOUNDS, False, dict(LIM, budget_w=300), HI)
        self.assertEqual(split, good)
        self.assertIsNotNone(why)


def _gone(core, key):
    """A card out of the chassis: its plugin reports the key absent. Such a key counts 0 W."""
    return key.split("/", 1)[1] in core.plugins[key.split("/", 1)[0]].gone


def _present(core):
    """The budget keys not reported absent. An unlisted key is present: it counts its hardware value."""
    return [k for k in MANAGE if not _gone(core, k)]


def _live(core):
    """The budget keys whose plugin lists an actuator now, the table a test edits; _present reads it after a tick."""
    return [k for k in MANAGE if k.split("/", 1)[1] in core.plugins[k.split("/", 1)[0]].acts]


def _enforcing(core):
    return all(k in core.claims for k in _present(core)) and not core._frozen


def _held_covered(core, post):
    """A held, non-frozen group enforces the budget on the keys it still holds exactly when its claimed keys on running,
    unfaulted plugins have room to their floors (B and A to their card minimums, PL2 to max(pl2_min_w, its card minimum,
    PL1's card minimum)) to cover the overrun of the hardware over the budget in force."""
    if not core._held or core._frozen:
        return False
    # a present key with no actuator cannot be lowered: its room is nothing, so its floor is the hardware as it stands
    mins = {k: (core._act(k).min if core._act(k) is not None else post[k]) for k in _present(core)}
    mins[P2_KEY] = max(mins[P2_KEY], core.cfg["pl2_min_w"], mins[P1_KEY])
    if P1_KEY not in core.claims:
        mins[P2_KEY] = max(mins[P2_KEY], post[P1_KEY])  # the plugin yields PL2 to a free PL1: its reading is PL2's floor
    # A faulted plugin cannot be read: the core judges its keys from their last reading. Only a key whose hardware moved
    # after that reading (seed 175: PL2 92 W read, 110 W now, changed by the faulting call itself) is an overrun it cannot see.
    if any(core.state.get(k.split("/", 1)[0]) == "faulted" and post[k] != core._last_read.get(k)
           for k in (B_KEY, A_KEY, P2_KEY)):
        return False
    over = post[B_KEY] + post[A_KEY] + post[P2_KEY] - core.cfg["budget_w"]
    room = sum(max(0, post[k] - mins[k]) for k in (B_KEY, A_KEY, P2_KEY)
               if k in core.claims and core.state.get(k.split("/", 1)[0]) == "running"
               and not core.plugins[k.split("/", 1)[0]].faults)
    return over > 0 and room >= over


def _fuzz_one(tmp, rng, seed=0):
    """One seed: random confs (some invalid), card maxes, a start with PL2 possibly under 90 W (so the claim pushes),
    overrides, write failures, faults, trips, config reloads, restarts and external writes that move a budget key
    behind boardctl's back, sometimes past the budget, and limits changes (budget_w drawn from 150 to 320, refused whole
    under budget_min_w, PL2 and PL1 bounds). The budget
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
    problems, externals, limit_changes, absent_steps = [], 0, 0, 0
    removed = {}  # budget card key -> its actuator while the card is out of the chassis (reported absent)
    unlisted = {}  # budget card key -> its actuator while its plugin stops listing it, the card still there
    unlist_started, unlist_total, unlisted_steps = None, None, 0  # the sum when a key stopped being listed
    card_mins, infeasible_ticks, held_restarts, faulted_calls, free_pl1_floor = 0, 0, 0, 0, 0
    prev_limits = False  # the previous step wrote a limits change, which a tick may apply one tick late
    refused = 0  # budget writes or releases the plugins refused this seed (Refused, a readback mismatch)
    refused_down = 0  # of those, the refused writes whose target is below the key's reading
    refusals = random.Random(seed * 7919 + 1)
    for step in range(60):
        core = rig.core
        nv, cp = core.plugins["nvml-gpu"], core.plugins["cpu-power"]
        # a limits change that lets an earlier, withheld release finish is that release completing, not a new one (seed 38: all four keys held at 153 W, a raise to 174 W lets the Ada release finish)
        was_enforcing = _enforcing(core) and not core._held  # a release already held is retried, not begun here
        was_held = bool(core._held)
        op = rng.random()
        switched = False  # a manage edit or plugin switch this step: the post-tick claim check does not judge it
        limit_edit = None  # (config before the write, whether the drawn budget_w is refused, the drawn budget_w)
        # quiet: no set, trip, manage, enable or external write moves a key this step (conf, fault, restart, limit steps do)
        quiet = 0.12 <= op < 0.26 or 0.31 <= op < 0.38 or 0.43 <= op < 0.45 or op >= 0.50
        limits_only = False
        if rng.random() < 0.03:
            set_card_min(rig, rng.choice(_live(core)), rng.randint(15, 130))
            card_mins += 1
            quiet, op = False, 1.0  # a card-minimum change is the whole step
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
            switched = True
        elif op < 0.43:
            core.plugin_enable(rng.choice(["nvml-gpu", "cpu-power"]), rng.random() < 0.7, "fuzz")
            switched = True
        elif op < 0.45:
            held_restarts += bool(core._held)
            if rig.doc.get("budget_w", 285) < core.cfg["budget_min_w"]:  # a refused budget_w in the file would start on defaults
                rig.write(**{k: core.cfg[k] for k in ("budget_w", "pl1_w", "pl2_min_w", "pl2_max_w")})
            rig.restart()
            for card in removed:  # a restart lists every actuator again: the cards still out stay out, reported absent
                name, aid = card.split("/", 1)
                rig.core.plugins[name].acts.pop(aid, None)
                rig.core.plugins[name].gone.add(aid)
            for card in unlisted:  # and a key its plugin stopped listing is not listed after a restart either
                rig.core.plugins[card.split("/", 1)[0]].acts.pop(card.split("/", 1)[1], None)
            unlist_total = None
        elif op < 0.48 and _enforcing(core) and not nv.faults and not cp.faults:
            key = rng.choice(_live(core))
            plug = core.plugins[key.split("/", 1)[0]]
            aid = key.split("/", 1)[1]
            act = plug.acts[aid]
            value = min(max(plug.hw[aid] + rng.choice([-30, -5, 5, 20, 40]), act.min), act.max)
            rig.external(key, value)  # behind boardctl's back, sometimes past the budget
            rig.grace = True
            externals += 1
            quiet = False
        elif op < 0.50:
            limits = {"budget_w": rng.randint(150, 320), "pl2_max_w": rng.randint(90, 130), "pl1_w": rng.randint(40, 130)}
            limits["pl2_min_w"] = rng.randint(60, limits["pl2_max_w"])
            cfg_before = core.cfg
            rig.write(**limits)
            # a budget_w under budget_min_w (default 180) is refused whole: the config in force must not change
            limit_edit = (cfg_before, limits["budget_w"] < cfg_before["budget_min_w"], limits["budget_w"])
            rig.grace = True  # the tick that reads the new limits: per-call checks wait for its end
            limit_changes += 1
            limits_only = True
        elif op < 0.53:  # a card leaves the chassis, comes back, or its plugin stops listing it (unreadable) or lists it again
            card = rng.choice([B_KEY, A_KEY])
            if card in removed:  # a card returning adds its watts: the sum bound of an unlisted key does not span it
                add_act(rig, card, removed.pop(card))
                unlist_total = None
            elif card in unlisted:
                add_act(rig, card, unlisted.pop(card))
            elif rng.random() < 0.5:
                removed[card] = drop_act(rig, card)
                unlist_total = None
            else:
                unlisted[card] = unlist_act(rig, card)
                unlist_started = card
            quiet = False
            rig.grace = True  # the card's watts appear or vanish with no call: the tick's per-call checks wait for its end
            rig._total, rig._prev = None, {}
        if _enforcing(core) and not nv.faults and not cp.faults and rng.random() < 0.08:
            # a release started in the same step as an external write: it must judge the hardware reading, not the written value.
            # The write is set against the key's written value, so a judgement from the written values misses a raise the
            # hardware cannot take, and the budget breaks on the hardware (a stale judgement raises a key)
            key = rng.choice(_live(core))
            plug = core.plugins[key.split("/", 1)[0]]
            aid = key.split("/", 1)[1]
            act = plug.acts[aid]
            anchor = core.written[key][0] if key in core.written else plug.hw[aid]
            value = min(max(anchor + rng.choice([5, 20, 40, 60, 80]), act.min), act.max)  # up: the hardware sum leaves the written sum
            rig.external(key, value)
            externals += 1
            quiet = False
            if rng.random() < 0.5:
                rig.write(manage=[k for k in MANAGE if k != rng.choice(MANAGE)])
            else:
                core.plugin_enable(rng.choice(["nvml-gpu", "cpu-power"]), False, "fuzz")
            switched = True
        # a budget write or release that the plugin refuses this tick: a failed call, never a fault
        refuse = refusals.choice(["write", "release"]) if refusals.random() < 0.08 else None  # its own stream: the ops above are unchanged
        for plug in (nv, cp):
            plug.refuse = {refuse} if refuse else set()
        refused0 = nv.refused + cp.refused
        refdown0 = nv.refused_down + cp.refused_down
        pre = rig.watts()
        if unlist_started is not None:  # the bound while the key stays unlisted: the hardware sum when it stopped being listed
            unlist_total, unlist_started = sum(pre[k] for k in (B_KEY, A_KEY, P2_KEY)), None
        calls0 = rig.calls
        rig.core.tick()
        core = rig.core
        for plug in (nv, cp):
            plug.refuse = set()
        refused += nv.refused + cp.refused - refused0
        refused_step = nv.refused_down + cp.refused_down - refdown0  # the excuse: a refused decrease (see frozen_by_fault)
        refused_down += refused_step
        rig.grace = False
        post = rig.watts()
        absent_steps += bool(removed)
        unlisted_steps += bool(unlisted)
        waiting_now = [k for k in MANAGE if k in unlisted]  # a key that stopped listing: the group waits, nothing raised
        stuck = [k for k in MANAGE if _gone(core, k) and core.state.get(k.split("/", 1)[0]) == "running"
                 and (k in core._frozen or k in core._held)]
        if stuck:
            problems.append(f"step {step} absent key still frozen or held: {stuck}")
        # a fault, a refusal or a frozen or held group releases keys back to their priors, judged against budget_w: those
        # raises are the release rules, not the unlisted key, so the bound is read on the steps that release nothing
        calm = not (nv.faults or cp.faults or refused_step or core._frozen or core._held or core.state.get("nvml-gpu") != "running"
                    or core.state.get("cpu-power") != "running")
        # a lowering limits edit (not refused) keeps the bound: the sum may only come down across it
        lowers = limit_edit is not None and not limit_edit[1] and limit_edit[2] < limit_edit[0]["budget_w"]
        bound_quiet = quiet and not switched and calm and (limit_edit is None or lowers)
        if not unlisted:
            unlist_total = None
        elif unlist_total is not None and not bound_quiet:
            unlist_total = sum(post[k] for k in (B_KEY, A_KEY, P2_KEY))  # a step that moved the hardware by design: re-baseline
        if (waiting_now and unlist_total is not None and bound_quiet
                and sum(post[k] for k in (B_KEY, A_KEY, P2_KEY)) > unlist_total):
            problems.append(f"step {step} hardware sum rose above {unlist_total} W while a key was unlisted: {post}")
        if waiting_now and quiet and not switched and calm:  # U5: while a key is unlisted no key of the group is raised, limits edit or not
            card_lo = {k: (core._act(k).min if core._act(k) is not None else 0) for k in post}
            card_lo[P2_KEY] = max(card_lo[P2_KEY], card_lo[P1_KEY])  # a rise up to the card's own minimum is forced by the card
            rose = [k for k in post if post[k] > pre[k] and post[k] > card_lo[k]]
            if rose:
                problems.append(f"step {step} a key rose while {waiting_now} was unlisted: {pre} -> {post}")
        stale = [k for k in MANAGE if k in core.claims and _gone(core, k) and core.state.get(k.split("/", 1)[0]) == "running"]
        if stale:
            problems.append(f"step {step} absent key still claimed: {stale}")
        if (was_enforcing and limits_only and not switched and set(MANAGE) <= set(core.cfg["manage"])
                and not all(k in core.claims for k in _present(core))):
            problems.append(f"step {step} a limits change released the group: {sorted(core.claims)}")
        if limit_edit is not None:
            cfg_before, refused, drawn = limit_edit
            if refused and core.cfg is not cfg_before:
                problems.append(f"step {step} budget_w {drawn} under budget_min_w was applied")
            if not refused and core.cfg["budget_w"] != drawn:
                problems.append(f"step {step} budget_w {drawn} was not applied: {core.cfg['budget_w']}")
        # a group the config manages, whose plugins run clean and read, is claimed by the tick; a claim gate that refuses it
        # is caught here, since the checks above only run while the group is enforcing. Not on the tick a held release
        # finishes: its retry runs after the claim pass, so the group is claimed on the next tick, and the released keys
        # sit at priors the budget in force was checked to hold (seed 125: budget_w 192 to 298, claimed again a tick later)
        if (all(k in core.cfg["manage"] for k in MANAGE) and core.split and not switched and not prev_limits and not was_held
                and not nv.faults and not cp.faults
                and core.state.get("nvml-gpu") == "running" and core.state.get("cpu-power") == "running"
                and all(core.readings.get(k) is not None for k in _present(core))
                and not core.tripped and not core._frozen and not core._held and not waiting_now
                and not all(k in core.claims for k in _present(core))):
            problems.append(f"step {step} group claimable but not claimed: {sorted(core.claims)}")
        if _enforcing(core):
            if core.budget.infeasible:
                infeasible_ticks += 1
                # a faulted plugin cannot be written, so its keys cannot reach the floor: the floor is not asserted, the per-call check still runs
                faulted = bool(nv.faults or cp.faults or core.tripped or core._frozen or core._held or refused_step)
                if faulted:
                    faulted_calls += rig.calls - calls0
                if core.split and not faulted:  # the floor split, driven: no key rose during the lowering
                    # an operator override in force drives its key to the override, as core._request does, so the floor is checked against the request
                    want = {k: core.overrides[k][0] if k in core.overrides else v for k, v in core.split.items()}
                    if post != want:  # an operator override in force is what its key drives, as the request
                        problems.append(f"step {step} infeasible hardware {post} is not the floor {want}")
                    # the tick after a limits change may apply it (the reload is one tick late), so that tick is not quiet
                    # a rise up to a key's card minimum is forced by the card; PL2's minimum is max(PL2's, PL1's) card minimum
                    card_lo = {k: (core._act(k).min if core._act(k) else 0) for k in post}
                    card_lo[P2_KEY] = max(card_lo[P2_KEY], card_lo[P1_KEY])
                    if quiet and not prev_limits and any(post[k] > pre[k] and post[k] > card_lo[k] for k in post):
                        problems.append(f"step {step} a key rose during the infeasible lowering: {pre} -> {post}")
            else:
                # narrowed, with the reason: while a plugin faults the group is frozen in place, and when the card minimums
                # of B, A and PL2 alone break the budget in force no drive reaches it. The per-call R5 check still covers
                # every call of such a tick, so neither state is left unchecked.
                mins = {k: (core.plugins[k.split("/", 1)[0]].acts[k.split("/", 1)[1]].min if k in _live(core) else 0)
                        for k in (B_KEY, A_KEY, P1_KEY, P2_KEY)}
                card_floor = mins[B_KEY] + mins[A_KEY] + max(mins[P1_KEY], mins[P2_KEY])  # PL2 is never below PL1's minimum
                # a key whose plugin is faulted or off cannot be written by anyone, so a reading above its last write is not one this tick can take back
                stuck_high = any(core.state.get(k.split("/", 1)[0]) != "running" and k in core.written
                                 and post[k] > core.written[k][0] for k in post)
                # skip, traced seed 49: a card floor over budget_w (60+60+15 W on 133 W) with the split empty and a release held
                # the excuse: a refused budget write whose target is below its key's reading (a refused decrease). The device
                # keeps that key above its target, so the group stays over the budget this tick and no core change can lower the
                # refused key. Seeds 23, 39 and 255 are such ticks (round 1 trace: a refused write of B or A reading 110-130 W,
                # then "a budget decrease failed this tick" on every increase). Refused increases and refused releases are not
                # excused: a refused increase leaves the hardware under its target, which keeps the budget.
                frozen_by_fault = bool(nv.faults or cp.faults or stuck_high or refused_step)
                if card_floor <= core.cfg["budget_w"] and not frozen_by_fault and not budget_mod.budget_ok(post, core.cfg["budget_w"]):
                    problems.append(f"step {step} hardware breaks the budget in force: {post}")
                # an empty split is a group the config no longer manages (a withheld release can outlive that)
                if core.split and not budget_mod.fits(core.split, core.cfg, core._act(P1_KEY).min):
                    problems.append(f"step {step} split does not fit the config in force: {core.split}")
                # the limits written to the present keys (an absent card writes nothing and counts 0 W) stay within budget_w
                # whenever the bounds allow it: the fixed-point of this check is the split, read over the keys present
                written = {k: core.overrides[k][0] if k in core.overrides else core.split.get(k, 0) for k in (B_KEY, A_KEY, P2_KEY)}
                if (core.split and card_floor <= core.cfg["budget_w"] and not core.budget.infeasible
                        and sum(written.values()) > core.cfg["budget_w"]):
                    problems.append(f"step {step} limits written to present keys {written} exceed budget_w")
        elif _held_covered(core, post) and not budget_mod.budget_ok(post, core.cfg["budget_w"]):
            # a held group lowers the keys it still holds: the claimed keys could reach the budget, so it is not left over it
            problems.append(f"step {step} held group left the hardware over the budget in force: {post}")
        if core._held and P1_KEY not in core.claims and P2_KEY in core.claims:
            floor = max(core._act(P2_KEY).min, core.cfg["pl2_min_w"], post[P1_KEY])
            if post[P2_KEY] == floor:  # a held group with PL1 free and PL2 at its floor: the state the free-PL1 rule governs
                free_pl1_floor += 1
        held = [k for k in MANAGE if k in core.claims]
        # a frozen group keeps the failed key claimed; a withheld release keeps its increase claimed at the written value
        # a present key that joined late may wait unclaimed (its plugin is not running or it reads no value yet): the claimed
        # keys hold until it can join, so a partial claim is allowed only while such a key is waiting
        joining = bool(waiting_now) or any(k not in core.claims and (core.state.get(k.split("/", 1)[0]) != "running" or core.readings.get(k) is None
                                               or core._input_unsafe(k, core.readings) or k in waiting_now) for k in _present(core))
        if len(held) not in (0, len(_present(core))) and not core._frozen and not core._held and not joining:
            problems.append(f"step {step} group not all-or-none: {held}")
        if rig.violations:
            problems.append(f"step {step} packet invariant broken: {rig.violations[0]}")
            break
        prev_limits = limits_only
    total = rig.stats_total()
    post = {k: total[k] - base[k] for k in total}
    post["external"] = externals
    post["limits"] = limit_changes
    post["card_min"], post["infeasible"], post["held_restart"] = card_mins, infeasible_ticks, held_restarts
    post["faulted_calls"] = faulted_calls
    post["free_pl1_floor"] = free_pl1_floor
    post["absent_steps"] = absent_steps
    post["unlisted_steps"] = unlisted_steps
    post["refused"] = refused
    post["refused_down"] = refused_down
    return problems, post


class HeldGroupTests(unittest.TestCase):
    """Seed 111's shape: a held group still lowers the keys it holds when the hardware breaks the budget in force."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bh")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cpu = dict(CPU_SPEC, hw={"pl1_w": 80, "pl2_w": 91})
        self.rig = BudgetRig(self.tmp, cpu=cpu, b=70, a=70)
        self.core = self.rig.core
        self.core.tick()  # B and A claimed at 70, PL1 90, PL2 91: 231 W under the 285 W budget
        self.assertEqual(sorted(self.core.claims), sorted(MANAGE))

    def hold(self, budget_w):
        """PL2 released to its prior 91 W and a release of B withheld, under a lowered budget_w."""
        self.core._release_one(P2_KEY, "test")
        self.core.cfg = dict(self.core.cfg, budget_w=budget_w)
        self.core._held[B_KEY] = ("test", "release held: test")

    def test_the_claimed_keys_are_lowered_to_the_budget_in_force(self):
        self.hold(211)  # 70 + 70 + 91 = 231 W, and B and A can reach 60 + 60 + 91 = 211 W
        self.core.tick()
        watts = self.rig.watts()
        self.assertEqual((watts[B_KEY], watts[A_KEY], watts[P2_KEY]), (60, 60, 91))
        self.assertTrue(budget_mod.budget_ok(watts, 211))
        self.assertNotEqual(self.core.status()["budget"]["state"], "infeasible")

    def test_the_cpu_gives_first_and_a_key_is_never_raised(self):
        self.core.group_prior = {k: 120 for k in MANAGE}  # every release is an increase the budget in force withholds
        self.core._held[B_KEY] = ("test", "release held: test")
        self.core.cfg = dict(self.core.cfg, budget_w=225)  # 231 W, over by 6 W: PL2 (91 W, floor 90 W) gives 1 W, then B 3 W and A 2 W
        self.core.tick()
        self.assertEqual(sorted(self.core.claims), sorted(MANAGE))  # all four held
        watts = self.rig.watts()
        self.assertEqual((watts[P2_KEY], watts[B_KEY], watts[A_KEY], watts[P1_KEY]), (90, 67, 68, 90))  # PL1 stays at its claimed 90 W, never above PL2

    def lowering(self, budget_w, **cfg):
        """What the held lowering asks for B 70, A 70, PL1 90 and PL2 91 W under a lowered budget (all four claimed)."""
        self.core._held[B_KEY] = ("test", "release held: test")
        self.core.cfg = dict(self.core.cfg, budget_w=budget_w, **cfg)
        return self.core._held_lowering({B_KEY: 70, A_KEY: 70, P1_KEY: 90, P2_KEY: 91})

    def test_pl2_stops_at_the_operators_90_w_floor(self):
        out = self.lowering(225)  # 6 W over: PL2 may give 1 W only, to pl2_min_w 90 (not 6 W, to its card minimum)
        self.assertEqual(out[P2_KEY], 90)

    def test_pl1_is_pulled_down_with_a_lowered_pl2(self):
        out = self.lowering(224, pl2_min_w=80)  # PL2 gives 7 W, to 84 W: PL1 (90 W) may not sit above it
        self.assertEqual(out[P2_KEY], 84)
        self.assertEqual(out[P1_KEY], 84)

    def test_b_takes_the_rounded_up_half(self):
        out = self.lowering(225)  # 6 W over: PL2 gives 1 W, the 5 W left is B 3 W and A 2 W
        self.assertEqual((out[B_KEY], out[A_KEY]), (67, 68))

    def test_the_cpu_gives_before_the_gpus(self):
        out = self.lowering(229, pl2_min_w=80)  # 2 W over, and PL2 alone can give it
        self.assertEqual(out[P2_KEY], 89)
        self.assertNotIn(B_KEY, out)
        self.assertNotIn(A_KEY, out)

    def test_a_free_pl1_keeps_pl2_above_its_reading_and_the_rest_is_asked_of_a_or_reported(self):
        for key in (B_KEY, P1_KEY):
            self.core.claims.pop(key)  # A and PL2 held; B and PL1 free, PL1 reading 100 W
        self.core._held[A_KEY] = ("test", "release held: test")
        self.core.cfg = dict(self.core.cfg, budget_w=220, pl2_min_w=80)
        out = self.core._held_lowering({B_KEY: 70, A_KEY: 70, P1_KEY: 100, P2_KEY: 110})  # 250 W: 30 W over
        self.assertEqual(out[P2_KEY], 100)  # the plugin yields PL2 to a free PL1, so PL2 cannot go under it
        self.assertEqual(out[A_KEY], 60)
        self.assertIn("10 W over", self.core._held_infeasible)  # what neither can reach is reported

    def frozen_drive(self, split_p2, p2_hw, p2_written, p1_hw=90, free_p1=False):
        """Drive a frozen group's PL2 from a given hardware value, last write and split request; returns PL2's hardware.
        The frozen branch of _drive_all is called alone: the held lowering is not part of it, so these pin that branch."""
        core, plug = self.core, self.core.plugins["cpu-power"]
        plug.hw.update(pl1_w=p1_hw, pl2_w=p2_hw)
        core.written[P2_KEY] = (p2_written, core.clock())
        core.split = dict(core.split, **{P2_KEY: split_p2})
        core._frozen = {B_KEY}
        if free_p1:
            core.claims.pop(P1_KEY)
        readings = {B_KEY: 70, A_KEY: 70, P1_KEY: p1_hw, P2_KEY: p2_hw}
        core._drive_all(readings)
        return plug.hw["pl2_w"]

    def test_a_frozen_group_lowers_a_key_to_the_budget_split(self):
        self.assertEqual(self.frozen_drive(split_p2=100, p2_hw=110, p2_written=110), 100)

    def test_a_frozen_group_never_asks_a_key_under_a_free_partners_reading(self):
        self.assertEqual(self.frozen_drive(split_p2=90, p2_hw=110, p2_written=110, p1_hw=100, free_p1=True), 100)

    def test_a_frozen_group_records_the_budget_write_of_a_key_already_at_its_target(self):
        self.frozen_drive(split_p2=100, p2_hw=100, p2_written=110)  # reads 100 W, wrote 110 W, the split asks 100 W
        self.assertEqual(self.core.written[P2_KEY][0], 100)

    def test_a_frozen_group_no_longer_reads_infeasible(self):
        """Through _lower_held: the reason is cleared when the group is frozen. The status order is pinned below."""
        self.hold(200)
        self.core.tick()
        self.assertEqual(self.core.status()["budget"]["state"], "infeasible")
        self.core._frozen = {B_KEY}
        self.core._lower_held()
        self.assertEqual(self.core.status()["budget"]["state"], "frozen")
        self.assertIsNone(self.core._held_infeasible)  # no stale reason is kept

    def test_through_tick_a_failed_release_of_a_held_group_reads_frozen(self):
        self.hold(200)
        self.core.tick()
        self.assertEqual(self.core.status()["budget"]["state"], "infeasible")
        self.core.plugins[B_KEY.split("/", 1)[0]].faults = {"release"}
        self.core.cfg = dict(self.core.cfg, budget_w=285)  # the held release now fits, is tried, and fails
        self.core.tick()
        self.assertTrue(self.core._frozen)  # the first failed release of the pass freezes the group
        self.assertIn(B_KEY, self.core._held)  # still held: frozen outranks both infeasible and release held
        self.assertIsNone(self.core._held_infeasible)
        self.assertEqual(self.core.status()["budget"]["state"], "frozen")

    def test_through_tick_a_released_group_keeps_no_infeasible_reason(self):
        self.hold(200)
        self.core.tick()
        self.assertEqual(self.core.status()["budget"]["state"], "infeasible")
        self.core.cfg = dict(self.core.cfg, budget_w=285)  # the held release now fits and lands
        self.core.tick()
        self.assertEqual(self.core._held, {})
        self.assertIsNone(self.core._held_infeasible)
        self.assertNotEqual(self.core.status()["budget"]["state"], "infeasible")

    def test_frozen_outranks_infeasible_in_status(self):
        self.hold(200)
        self.core.tick()
        self.core._frozen = {B_KEY}  # frozen mid-tick, before the next lowering clears the reason
        self.assertIsNotNone(self.core._held_infeasible)
        self.assertEqual(self.core.status()["budget"]["state"], "frozen")

    def test_a_released_group_no_longer_reads_infeasible(self):
        self.hold(200)
        self.core.tick()
        self.assertEqual(self.core.status()["budget"]["state"], "infeasible")
        self.core._held.clear()
        self.core._lower_held()
        self.assertNotIn("a release is held", self.core.status()["budget"]["reason"])  # the held reason is not left behind
        self.assertIsNone(self.core._held_infeasible)

    def test_an_overrun_the_keys_cannot_reach_is_reported_as_infeasible(self):
        self.hold(200)  # 60 + 60 + 91 = 211 W is the lowest the claimed keys reach
        self.core.tick()
        watts = self.rig.watts()
        self.assertEqual((watts[B_KEY], watts[A_KEY]), (60, 60))
        self.assertEqual(self.core.status()["budget"]["state"], "infeasible")


class RefusedBudgetTests(unittest.TestCase):
    """Part B: a budget write or release that the plugin refuses (Refused, an OwnerActive on a readback mismatch) is a
    failed one, exactly as a faulted call is: a refused release freezes the group, a refused write skips the rest."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="br")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cpu = dict(CPU_SPEC, hw={"pl1_w": 80, "pl2_w": 91})
        self.rig = BudgetRig(self.tmp, cpu=cpu, b=70, a=70)
        self.core = self.rig.core
        self.core.tick()  # all four keys claimed at 70, 70, 90, 91 W
        self.assertEqual(sorted(self.core.claims), sorted(MANAGE))
        self.nv, self.cpu = self.core.plugins["nvml-gpu"], self.core.plugins["cpu-power"]

    def journal(self):
        with open(os.path.join(self.tmp, "journal.jsonl")) as handle:
            return handle.read()

    def test_a_refused_pl2_release_freezes_the_group_with_every_key_claimed(self):
        self.core._held[P2_KEY] = ("test", "release held: test")  # a withheld release, retried by tick()
        self.cpu.refuse = {"release"}  # every cpu-power release is refused: the first one the pass makes freezes the group
        self.core.tick()
        self.assertTrue(self.core._frozen)
        self.assertTrue(set(self.core._frozen) <= {P1_KEY, P2_KEY})
        self.assertEqual(sorted(self.core.claims), sorted(MANAGE))  # every key stays claimed
        self.assertEqual(self.core.status()["budget"]["state"], "frozen")

    def test_a_refused_budget_release_freezes_the_group_through_tick(self):
        self.core._held[B_KEY] = ("test", "release held: test")
        self.nv.refuse = {"release"}
        self.core.tick()
        self.assertTrue(self.core._frozen)  # the group's first refused release freezes it
        self.assertTrue(set(self.core._frozen) <= {B_KEY, A_KEY})
        for key in self.core._frozen:  # a frozen key is still claimed: keys the pass released before it stay released, as a fault leaves them
            self.assertIn(key, self.core.claims)
        self.assertIn("injected release refusal", self.journal())

    def test_a_frozen_key_asked_below_a_raised_card_minimum_is_lowered_to_that_minimum(self):
        self.core._held[B_KEY] = ("test", "release held: test")
        self.nv.refuse = {"release"}
        self.core.tick()
        self.assertTrue(self.core._frozen)
        self.assertEqual(self.rig.watts()[B_KEY], 70)
        self.core.set(B_KEY, 62, "test")  # inside the 60 W minimum of this moment
        set_card_min(self.rig, B_KEY, 65)  # the card's minimum rises before the tick that writes it
        self.core.tick()
        self.assertTrue(self.core._frozen)
        self.assertEqual(self.rig.watts()[B_KEY], 65)

    def test_a_refused_pl2_write_skips_the_tick_increases(self):
        self.core.set(P1_KEY, 80, "test")  # PL1 first: PL1 never sits above PL2
        self.core.set(P2_KEY, 80, "test")  # PL2 must come down, and its write is refused
        self.cpu.refuse = {"write"}
        self.nv.hw["blackwell_power_limit_w"] = 60  # B reads 10 W under its target: a raise that must wait for the decrease
        before = self.rig.watts()
        self.core.tick()
        self.assertEqual(self.rig.watts()[B_KEY], before[B_KEY])  # a refused decrease skips the increases of the tick
        self.assertIn("injected write refusal", self.journal())

    def test_a_persistent_budget_write_refusal_is_journaled_once_and_retried_each_tick(self):
        self.nv.refuse = {"write"}
        self.nv.hw["blackwell_power_limit_w"] = 60  # B's put-back is a write each tick, and each one is refused
        before = self.journal().count("injected write refusal")
        for _ in range(10):
            calls = self.nv.attempts.get("write", 0)
            self.core.tick()
            self.assertEqual(self.nv.attempts.get("write", 0) - calls, 1)  # one plugin call per tick
        self.assertEqual(self.journal().count("injected write refusal") - before, 1)  # one row for the run
        self.nv.refuse = set()
        self.core.tick()  # the write lands: the run ends
        self.assertEqual(self.nv.hw["blackwell_power_limit_w"], 70)

    def test_a_persistent_budget_release_refusal_is_journaled_once_and_retried_each_tick(self):
        self.core._held[B_KEY] = ("test", "release held: test")
        self.nv.refuse = {"release"}
        before = self.journal().count("injected release refusal")
        for _ in range(10):
            refused = self.nv.refused
            self.core.tick()
            self.assertEqual(self.nv.refused - refused, 1)  # the refused key is released once per tick
        self.assertEqual(self.journal().count("injected release refusal") - before, 1)  # one row for the run
        self.assertTrue(self.core._frozen)
        for key in self.core._frozen:
            self.assertIn(key, self.core.claims)  # a refused release keeps the claim


class RefusedRouteTests(unittest.TestCase):
    """A refused budget release on the routes that start one (the group leaves manage), and a key refused on both its
    write and its release: one group release call per tick, and one journal row per run of each refusal."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="brr")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.rig = BudgetRig(self.tmp, b=70, a=70)
        self.core = self.rig.core
        self.core.tick()
        self.nv = self.core.plugins["nvml-gpu"]

    def rows(self, word):
        with open(os.path.join(self.tmp, "journal.jsonl")) as handle:
            return handle.read().count(word)

    def ten_ticks(self):
        per = []
        for _ in range(10):
            before = self.nv.refused
            self.core.tick()
            per.append(self.nv.refused - before)
        return per

    def test_a_group_leaving_manage_with_a_refused_release_tries_once_per_tick(self):
        import json
        self.rig.doc["manage"] = []
        with open(self.rig.path, "w") as handle:
            json.dump(self.rig.doc, handle)
        self.nv.refuse = {"release"}
        self.assertEqual(self.ten_ticks(), [1] * 10)
        self.assertEqual(self.rows("injected release refusal"), 1)

    def test_a_key_refused_on_both_write_and_release_journals_each_run_once(self):
        self.core._held[B_KEY] = ("test", "release held: test")
        self.nv.refuse = {"release", "write"}
        self.rig.external(B_KEY, 95)  # off its split: the drive writes it every tick
        self.assertEqual(self.ten_ticks(), [2] * 10)  # one write and one release a tick
        self.assertEqual((self.rows("injected write refusal"), self.rows("injected release refusal")), (1, 1))


class BudgetFuzzTests(unittest.TestCase):
    @in_parts(300, 4)
    def test_fuzz_packet_invariant(self, seed_range):
        seeds, failing = 0, []
        totals = {"write": 0, "release": 0, "push": 0, "external": 0, "limits": 0,
                  "card_min": 0, "infeasible": 0, "held_restart": 0, "faulted_calls": 0, "free_pl1_floor": 0,
                  "refused": 0, "refused_down": 0, "absent_steps": 0, "unlisted_steps": 0}
        for seed in seed_range:
            tmp = tempfile.mkdtemp(prefix="bz")
            try:
                problems, post = _fuzz_one(tmp, random.Random(seed), seed)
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
        print(f"fuzz_budget_counts: {totals['card_min']} card-minimum changes, {totals['infeasible']} infeasible ticks, "
              f"{totals['held_restart']} restarts while a release was held, "
              f"{totals['faulted_calls']} R5-checked hardware calls in faulted infeasible ticks, "
              f"{totals['free_pl1_floor']} held ticks with PL1 free and PL2 at its floor, "
              f"{totals['refused']} refused budget writes or releases, {totals['refused_down']} of them refused decreases (the excuse), "
              f"{totals['absent_steps']} steps with a card out of the chassis, {totals['unlisted_steps']} steps with a key unlisted but present")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")
        self.assertGreaterEqual(mean, 20)
        self.assertGreater(totals["release"], 0)
        self.assertGreater(totals["push"], 0)
        self.assertGreater(totals["external"], 0)
        self.assertGreater(totals["limits"], 0)
        self.assertGreater(totals["card_min"], 0)
        self.assertGreater(totals["infeasible"], 0)
        self.assertGreater(totals["held_restart"], 0)
        self.assertGreater(totals["unlisted_steps"], 0)
        self.assertGreater(totals["faulted_calls"], 0)


if __name__ == "__main__":
    unittest.main()
