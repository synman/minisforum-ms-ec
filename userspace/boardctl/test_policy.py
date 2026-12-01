"""Policy module tests: one test per rule, and a seeded fuzz. All in process, against a fake daemon."""
import contextlib
import copy
import io
import os
import random
import socket
import tempfile
import unittest
from unittest import mock

from . import policy as pol
from .policy import ClientError, ConfigError, Policy, check_config, clear_transient, curve_value, serve

CFG = {"profile": "balanced", "period_s": 2, "dwell_s": 10, "profiles": {
    "quiet": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[50, 51], [70, 102], [85, 179], [95, 255]],
                          "hysteresis": 4}},
    "balanced": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128], [72, 191], [82, 255]],
                             "hysteresis": 4}},
    "max": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[0, 255], [1, 255]], "hysteresis": 0}}}}


class FakeDaemon:
    """Stands in for the daemon: readings, actuators, requests, clients, tripped. Records each accepted write as
    (op, key, value, kind at write, tripped at write, readings at write). A refusal or a lost socket raises ClientError,
    as Client does, and the write is not recorded."""

    def __init__(self):
        self.readings = {"ec/temp_cpu": 60, "ec/temp_gpu": 60}
        self.actuators = {"ec/pwm1": {"min": 0, "max": 255}, "ec/pwm2": {"min": 20, "max": 200}}
        self.requests = {"ec/pwm1": {"kind": "none", "value": None}}  # a key absent here is not managed
        self.clients = {"policy": copy.deepcopy(CFG)}
        self.tripped = False
        self.refuse = set()
        self.lost = set()  # keys whose set or clear loses the socket
        self.down = False
        self.writes = []

    def call(self, req):
        if self.down:
            raise ClientError("socket unreachable")
        op = req["op"]
        if op == "status":
            return {"ok": True, "tripped": self.tripped, "requests": copy.deepcopy(self.requests),
                    "clients": copy.deepcopy(self.clients)}
        if op == "list":
            return {"ok": True, "readings": dict(self.readings), "actuators": copy.deepcopy(self.actuators)}
        key = req["key"]
        if key in self.refuse:
            raise ClientError("refused: test")
        if key in self.lost:
            raise ClientError("socket lost: test")
        self.writes.append((op, key, req.get("value"), self.requests.get(key, {}).get("kind"), self.tripped,
                            dict(self.readings)))
        if op == "set":
            self.requests[key] = {"kind": "transient", "value": req["value"]}
        elif self.requests.get(key, {}).get("kind") == "transient":
            self.requests[key] = {"kind": "none", "value": None}
        return {"ok": True}


class StopAfter:
    """A stop event that is set after n waits, recording each wait."""

    def __init__(self, n):
        self.n, self.waits = n, []

    def is_set(self):
        return self.n <= 0

    def wait(self, secs):
        self.waits.append(secs)
        self.n -= 1


class Rig(unittest.TestCase):
    def setUp(self):
        self.d = FakeDaemon()
        self.t = [0.0]
        self.p = Policy(self.d, clock=lambda: self.t[0])

    def loop(self):
        self.p.step(self.d.call({"op": "status"}), self.d.call({"op": "list"}))

    def sets(self):
        return [(w[1], w[2]) for w in self.d.writes if w[0] == "set"]


class P1Config(Rig):
    def test_P1_refusal_keeps_last_good_config(self):
        bad_edits = {
            "profile missing": lambda c: c.update(profile="nope"),
            "profile not a string": lambda c: c.update(profile=["balanced"]),
            "period_s too small": lambda c: c.update(period_s=0.1),
            "dwell_s negative": lambda c: c.update(dwell_s=-1),
            "profiles not an object": lambda c: c.update(profiles=[]),
            "one point": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(points=[[45, 77]]),
            "x not increasing": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(points=[[45, 77], [45, 128]]),
            "y not int": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(points=[[45, 77.5], [60, 128]]),
            "hysteresis negative": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(hysteresis=-1),
            "extra curve field": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(gain=2),
            "key without slash": lambda c: c["profiles"]["balanced"].update(pwm1=c["profiles"]["balanced"].pop("ec/pwm1")),
            "input without slash": lambda c: c["profiles"]["balanced"]["ec/pwm1"].update(input="temp_cpu"),
        }
        for name, edit in bad_edits.items():
            with self.subTest(name):
                self.setUp()
                self.loop()  # 128
                self.d.readings["ec/temp_cpu"] = 80
                self.loop()  # 243
                cfg = copy.deepcopy(CFG)
                edit(cfg)
                with self.assertRaises(ConfigError):
                    check_config(cfg)
                self.d.clients["policy"] = cfg
                self.t[0] = 100
                self.d.readings["ec/temp_cpu"] = 50
                with contextlib.redirect_stderr(io.StringIO()):
                    self.loop()  # the last good config still drives: 94
                self.assertEqual(self.p.good["profile"], "balanced")
                self.assertEqual(self.sets()[-1], ("ec/pwm1", 94))

    def test_P1_absent_config_drives_nothing_and_clears_ours(self):
        del self.d.clients["policy"]
        self.loop()
        self.assertEqual(self.d.writes, [])
        self.d.clients["policy"] = copy.deepcopy(CFG)
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 128)])
        del self.d.clients["policy"]
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))


class C1Curve(Rig):
    POINTS = [[45, 77], [60, 128], [72, 191], [82, 255]]

    def test_C1_below_first_between_above_at_point(self):
        self.assertEqual(curve_value(self.POINTS, 40), 77)
        self.assertEqual(curve_value(self.POINTS, 90), 255)
        self.assertEqual(curve_value(self.POINTS, 60), 128)
        self.assertEqual(curve_value(self.POINTS, 50), 94)  # 77 + 51 * 5 / 15, exact

    def test_C1_between_rounds_up_to_exact_int(self):
        value = curve_value(self.POINTS, 46)  # 77 + 51 / 15 = 80.4, rounded up
        self.assertEqual(value, 81)
        self.assertIsInstance(value, int)
        self.d.readings["ec/temp_cpu"] = 46
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 81)])

    def test_C1_clamped_to_actuator_max(self):
        self.d.actuators["ec/pwm1"]["max"] = 200
        self.d.readings["ec/temp_cpu"] = 90  # the curve says 255
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 200)])


class C2Hysteresis(Rig):
    def test_C2_rise_at_once_small_fall_held_big_fall_lowers(self):
        self.d.clients["policy"]["dwell_s"] = 0
        self.loop()  # 60 -> 128
        self.d.readings["ec/temp_cpu"] = 64  # rise: e = 64, 149
        self.loop()
        self.d.readings["ec/temp_cpu"] = 62  # fall of 2 is under hysteresis 4: e holds at 64, value unchanged
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 128), ("ec/pwm1", 149)])
        self.d.readings["ec/temp_cpu"] = 59  # fall of 5: e = 59, 77 + 14 * 51 / 15 = 124.6 -> 125
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 125))


class C3Dwell(Rig):
    def test_C3_lower_held_until_dwell_raise_at_once(self):
        self.loop()  # t=0: 128
        self.d.readings["ec/temp_cpu"] = 50  # e = 50, target 94, lower
        self.t[0] = 5
        self.loop()
        self.assertEqual(len(self.d.writes), 1)
        self.t[0] = 10
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 94))
        self.d.readings["ec/temp_cpu"] = 80  # target 243, a raise goes at once
        self.t[0] = 11
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 243))


class C4WhoseKey(Rig):
    def test_C4_foreign_kind_left_alone_and_never_cleared(self):
        self.loop()  # 128
        for kind in ("override", "target", "hold", "budget"):
            with self.subTest(kind=kind):
                n = len(self.d.writes)
                self.d.requests["ec/pwm1"] = {"kind": kind, "value": 200}
                self.d.readings["ec/temp_cpu"] = 90  # would drive 255
                self.loop()
                self.assertEqual(len(self.d.writes), n)
        self.assertNotIn("clear", [w[0] for w in self.d.writes])
        self.d.requests["ec/pwm1"] = {"kind": "none", "value": None}  # returning to none resumes
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 255))

    def test_C4_unmanaged_key_skipped_and_logged_once(self):
        del self.d.requests["ec/pwm1"]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.loop()
            self.loop()
        self.assertEqual(self.d.writes, [])
        self.assertEqual(err.getvalue().count("not managed"), 1)


class R1StaleInput(Rig):
    def test_R1_missing_input_clears_and_never_guesses(self):
        self.loop()  # 128
        self.d.readings["ec/temp_cpu"] = None
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        n = len(self.d.writes)
        for bad in ("59", True, None):
            self.d.readings["ec/temp_cpu"] = bad
            self.loop()
        self.assertEqual(len(self.d.writes), n)
        self.d.readings["ec/temp_cpu"] = 60
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 128))


class R2Trip(Rig):
    def test_R2_trip_sends_nothing(self):
        self.loop()  # 128
        self.d.tripped = True
        n = len(self.d.writes)
        self.d.readings["ec/temp_cpu"] = 90
        self.loop()
        self.loop()
        self.assertEqual(len(self.d.writes), n)
        self.d.tripped = False
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 255))


class R3Reassert(Rig):
    def test_R3_dropped_set_is_sent_again(self):
        self.loop()  # 128
        self.d.requests["ec/pwm1"] = {"kind": "none", "value": None}  # a release dropped our set
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 128), ("ec/pwm1", 128)])
        self.d.requests["ec/pwm1"] = {"kind": "transient", "value": 200}  # someone else's transient replaced ours
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 128))


class R4Profile(Rig):
    def test_R4_profile_switch_and_key_removal(self):
        self.loop()  # balanced: 128
        self.d.clients["policy"]["profile"] = "max"
        self.loop()
        self.assertEqual(self.sets()[-1], ("ec/pwm1", 255))
        self.d.clients["policy"]["profiles"]["empty"] = {}
        self.d.clients["policy"]["profile"] = "empty"
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        self.assertEqual(self.p.state, {})


class R5Errors(Rig):
    def test_R5_refusal_logged_once_and_retried(self):
        self.d.refuse.add("ec/pwm1")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.loop()
            self.loop()
        self.assertEqual(len(err.getvalue().splitlines()), 1)  # one line, however many loops refused
        self.assertEqual(self.d.writes, [])
        self.d.refuse.clear()
        self.loop()
        self.assertEqual(self.sets(), [("ec/pwm1", 128)])

    def test_R5_unreachable_socket_does_not_crash_the_loop(self):
        self.d.down = True
        stop, err = StopAfter(3), io.StringIO()
        with contextlib.redirect_stderr(err):
            serve(self.p, stop)
        self.assertEqual(err.getvalue().count("unreachable"), 1)
        self.assertEqual(stop.waits, [2, 2, 2])
        self.d.down = False
        serve(self.p, StopAfter(1))
        self.assertEqual(self.sets(), [("ec/pwm1", 128)])


class F1Owed(Rig):
    """F1 and F2: a refused or lost clear is owed and retried each loop until it lands."""

    def test_R1_refused_clear_is_retried_and_lands_next_loop(self):
        self.loop()  # 128
        self.d.readings["ec/temp_cpu"] = None
        self.d.refuse.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.loop()
        self.assertEqual(self.p.owed, {"ec/pwm1"})
        self.d.refuse.clear()
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        self.assertEqual(self.p.owed, set())
        self.assertEqual(self.d.requests["ec/pwm1"]["kind"], "none")

    def test_R1_lost_clear_is_retried_and_lands_next_loop(self):
        self.loop()  # 128
        self.d.readings["ec/temp_cpu"] = None
        self.d.lost.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.loop()
        self.assertEqual(self.p.owed, {"ec/pwm1"})
        self.d.lost.clear()
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        self.assertEqual(self.p.owed, set())

    def test_R4_refused_clear_on_profile_removal_is_retried_and_lands(self):
        self.loop()  # 128
        self.d.clients["policy"]["profiles"]["empty"] = {}
        self.d.clients["policy"]["profile"] = "empty"
        self.d.refuse.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.loop()
        self.assertEqual(self.p.owed, {"ec/pwm1"})
        self.d.refuse.clear()
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        self.assertEqual(self.p.owed, set())

    def test_P1_refused_clear_on_config_removal_is_retried_and_lands(self):
        self.loop()  # 128
        del self.d.clients["policy"]
        self.d.refuse.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.loop()
        self.assertEqual(self.p.owed, {"ec/pwm1"})
        self.d.refuse.clear()
        self.loop()
        self.assertEqual(self.d.writes[-1][:2], ("clear", "ec/pwm1"))
        self.assertEqual(self.p.owed, set())

    def test_F1_an_owed_key_whose_kind_left_transient_leaves_owed_without_a_send(self):
        self.loop()  # 128
        self.d.readings["ec/temp_cpu"] = None
        self.d.refuse.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.loop()
        self.d.refuse.clear()
        self.d.requests["ec/pwm1"] = {"kind": "override", "value": 200}
        n = len(self.d.writes)
        self.loop()
        self.assertEqual(len(self.d.writes), n)
        self.assertEqual(self.p.owed, set())


class P7CleanStop(Rig):
    def test_P7_clears_only_transient_keys(self):
        self.d.requests = {"ec/pwm1": {"kind": "transient", "value": 128},
                           "ec/pwm2": {"kind": "override", "value": 200},
                           "ec/pwm3": {"kind": "none", "value": None}}
        self.assertTrue(clear_transient(self.d))
        self.assertEqual([(w[0], w[1]) for w in self.d.writes], [("clear", "ec/pwm1")])

    def test_P7_refused_clear_is_reported(self):
        self.d.requests = {"ec/pwm1": {"kind": "transient", "value": 128}}
        self.d.refuse.add("ec/pwm1")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(clear_transient(self.d))


FUZZ_SEEDS, FUZZ_LOOPS = 300, 60
FOREIGN_OR_DRIVEN = ("none", "transient", "override", "target", "hold", "budget")
PROFILE_CHOICES = ("balanced", "quiet", "max", "gone")


def fuzz_config():
    def curves(a, b):
        return {"ec/pwm1": {"input": "ec/temp_cpu", "points": a, "hysteresis": 4},
                "ec/pwm2": {"input": "ec/temp_gpu", "points": b, "hysteresis": 2}}
    return {"profile": "balanced", "period_s": 2, "dwell_s": 10, "profiles": {
        "quiet": curves([[50, 51], [70, 102], [85, 179], [95, 255]], [[50, 30], [90, 200]]),
        "balanced": curves([[45, 77], [60, 128], [72, 191], [82, 255]], [[40, 25], [80, 180]]),
        "max": curves([[0, 255], [1, 255]], [[0, 200], [1, 200]])}}


def fuzz_readings(rng, current):
    r = rng.random()
    if r < 0.6:
        return rng.randint(20, 100)
    if r < 0.7:
        return round(rng.uniform(20, 100), 1)
    if r < 0.8:
        return None
    if r < 0.85:
        return rng.choice(["hot", True])
    return current


def fuzz_seed(seed):
    """Runs one seed; returns its loop count. Raises AssertionError on any invariant break."""
    rng = random.Random(seed)
    d = FakeDaemon()
    d.actuators = {"ec/pwm1": {"min": 0, "max": 255}, "ec/pwm2": {"min": 20, "max": 200}}
    d.requests = {"ec/pwm1": {"kind": "none", "value": None}, "ec/pwm2": {"kind": "none", "value": None}}
    d.clients["policy"] = fuzz_config()
    t = [0.0]
    p = Policy(d, clock=lambda: t[0])
    dwell_in_force = 10
    inputs = {"ec/pwm1": "ec/temp_cpu", "ec/pwm2": "ec/temp_gpu"}
    for loop in range(FUZZ_LOOPS):
        n0 = len(d.writes)
        before = {k: dict(v) for k, v in p.state.items()}  # the dwell memory the policy holds entering this loop
        d.readings = {k: fuzz_readings(rng, v) for k, v in d.readings.items()}
        for key in d.actuators:
            kind = rng.choice(FOREIGN_OR_DRIVEN + (None,))
            if kind is None:
                d.requests.pop(key, None)
            else:
                d.requests[key] = {"kind": kind, "value": None if kind == "none" else rng.randint(0, 255)}
        d.tripped = rng.random() < 0.1
        r = rng.random()
        if r < 0.1:
            d.clients.setdefault("policy", fuzz_config())["profile"] = rng.choice(PROFILE_CHOICES)
        elif r < 0.15:
            d.clients.pop("policy", None)
        elif r < 0.25:
            d.clients["policy"] = fuzz_config()
        elif r < 0.3:
            d.clients.setdefault("policy", fuzz_config())["period_s"] = 0.1
        elif r < 0.35:
            d.clients.setdefault("policy", fuzz_config())["dwell_s"] = rng.randint(0, 20)
        if (r := rng.random()) < 0.05:
            d.refuse.add(rng.choice(list(d.actuators)))
        elif r < 0.3:
            d.refuse.clear()
        if (r := rng.random()) < 0.08:  # F2: a socket lost on a set or a clear
            d.lost.add(rng.choice(list(d.actuators)))
        elif r < 0.3:
            d.lost.clear()
        t[0] += rng.choice([0, 0.5, 1, 3, 7])
        try:
            raw = d.clients.get("policy")
            if raw is not None:
                dwell_in_force = check_config(raw).get("dwell_s", 10)  # mirrors the policy's last good config
        except ConfigError:
            pass
        p.step(d.call({"op": "status"}), d.call({"op": "list"}))
        loop_writes = d.writes[n0:]
        g = p.good
        curves = g["profiles"][g["profile"]] if g else {}
        for op, key, value, kind, tripped, readings in loop_writes:
            where = f"seed {seed} loop {loop} {op} {key} {value}"
            if op == "clear":
                continue
            assert kind in ("none", "transient"), f"{where}: set on a foreign kind {kind}"
            assert not tripped, f"{where}: set while tripped"
            assert pol._num(readings[inputs[key]]), f"{where}: set with a missing input"
            act = d.actuators[key]
            assert act["min"] <= value <= act["max"], f"{where}: outside the actuator range"
            prev = before.get(key)
            held_high = prev["sent"] if prev else None
            if held_high is not None and value < held_high:
                assert t[0] - prev["changed_at"] >= dwell_in_force, f"{where}: lowered before the dwell passed"
            # F3: the value is the target the curve gives at the policy's kept e, or, while a lower waits out the dwell,
            # the held value above it
            target = min(max(pol.curve_value(curves[key]["points"], p.state[key]["e"]), act["min"]), act["max"])
            assert value == target or (value == held_high and held_high is not None and held_high > target), \
                f"{where}: value is neither the target {target} nor a held higher value"
        # F1 and F2: a held key, or an owed one, whose policy is driving now and not tripped is cleared or owed
        held = {k for k, v in before.items() if v["sent"] is not None}  # a key the policy held a value for entering the loop
        for key in sorted(held):
            kind = (d.requests.get(key) or {}).get("kind")
            if d.tripped or kind not in ("none", "transient"):
                continue  # R2 sends nothing while tripped; a foreign kind is left alone (C4)
            where = f"seed {seed} loop {loop} {key}"
            cleared = any(w[0] == "clear" and w[1] == key for w in loop_writes)
            unsafe = g is None or key not in curves or not pol._num(d.readings.get(inputs[key]))
            if unsafe:
                assert cleared or key in p.owed, f"{where}: no good config, curve or input, yet neither cleared nor owed"
        for key in sorted(p.owed):  # an owed clear exists only because the daemon refused or lost it this loop
            assert key in d.refuse or key in d.lost or d.tripped, f"seed {seed} loop {loop} {key}: owed while the daemon accepts"
    return FUZZ_LOOPS


class Fuzz(unittest.TestCase):
    def test_fuzz_invariants_over_seeds(self):
        failing, loops = [], 0
        for seed in range(FUZZ_SEEDS):
            try:
                loops += fuzz_seed(seed)
            except AssertionError as exc:
                failing.append(f"{exc}")
        print(f"\nfuzz_policy: {FUZZ_SEEDS} seeds, {loops} loops, {len(failing)} failing seeds")
        self.assertEqual(failing, [], failing[:3])


class ReviewFixTests(unittest.TestCase):
    """Main-agent review round 1: a curve with no hysteresis field, a NaN reading and a bad reply shape."""

    def test_c2_a_curve_without_hysteresis_uses_zero(self):
        from userspace.boardctl import policy as P
        cfg = {"profile": "b", "dwell_s": 0, "profiles": {"b": {"ec/pwm1": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        sent = []
        class C:
            def call(self, req):
                sent.append(req); return {"ok": True}
        pol = P.Policy(C(), clock=lambda: 0.0)
        acts = {"ec/pwm1": {"min": 0, "max": 255}}
        pol.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "none", "value": None}}, "tripped": False},
                 {"readings": {"ec/t": 60}, "actuators": acts})
        pol.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "transient", "value": 150}}, "tripped": False},
                 {"readings": {"ec/t": 59}, "actuators": acts})  # a fall with no hysteresis field lowers at once
        self.assertEqual([r.get("value") for r in sent if r["op"] == "set"], [150, 145])

    def test_r1_a_nan_reading_is_a_missing_input(self):
        from userspace.boardctl import policy as P
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm1": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        sent = []
        class C:
            def call(self, req):
                sent.append(req); return {"ok": True}
        pol = P.Policy(C(), clock=lambda: 0.0)
        status = {"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "none", "value": None}}, "tripped": False}
        pol.step(status, {"readings": {"ec/t": float("nan")}, "actuators": {"ec/pwm1": {"min": 0, "max": 255}}})
        self.assertEqual([r for r in sent if r["op"] == "set"], [])

    def test_r5_a_bad_reply_shape_does_not_end_the_loop(self):
        from userspace.boardctl import policy as P
        calls = []
        class C:
            def call(self, req):
                calls.append(req)
                return {"ok": True, "clients": "not an object"}
        class StopAfterTwoLoops:  # a stop that is set once two loops have asked the daemon twice each; no thread, no sleep
            def is_set(self):
                return len(calls) >= 4
            def wait(self, secs):
                pass
        with contextlib.redirect_stderr(io.StringIO()):
            P.serve(P.Policy(C()), StopAfterTwoLoops())
        self.assertEqual(len(calls), 4)

    def test_F9_log_once_is_capped_and_forgets_the_oldest_line(self):
        p = Policy(FakeDaemon())
        with contextlib.redirect_stderr(io.StringIO()):
            for i in range(300):
                p.log_once(f"line {i}")
        self.assertEqual(len(p.logged), 256)
        self.assertNotIn("line 0", p.logged)
        self.assertIn("line 299", p.logged)


class F7Notify(unittest.TestCase):
    def test_F7_notify_sends_to_the_notify_socket(self):
        tmp = tempfile.mkdtemp(prefix="pol-n")
        self.addCleanup(os.rmdir, tmp)
        path = os.path.join(tmp, "n.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(srv.close)
        srv.bind(path)
        self.addCleanup(os.unlink, path)
        reported = []
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
            pol.notify("READY=1", reported.append)
        self.assertEqual(srv.recv(64), b"READY=1")
        self.assertEqual(reported, [])

    def test_F7_a_failed_notify_is_reported_and_never_raises(self):
        reported = []
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "/nonexistent-dir-for-test/n.sock"}):
            pol.notify("WATCHDOG=1", reported.append)
        self.assertEqual(len(reported), 1)


class Round3Tests(unittest.TestCase):
    """Final review round 2: a set whose reply was lost is still handed back; NaN never passes P1."""

    def test_r1_a_lost_set_reply_is_still_cleared_when_the_input_vanishes(self):
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm1": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        calls = []
        class C:
            def call(self, req):
                calls.append((req["op"], req.get("value")))
                if req["op"] == "set":
                    raise ClientError("timed out")  # the core took it, the reply was lost
                return {"ok": True}
        p = Policy(C(), clock=lambda: 0.0)
        acts = {"ec/pwm1": {"min": 0, "max": 255}}
        p.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "none", "value": None}}, "tripped": False},
               {"readings": {"ec/t": 72}, "actuators": acts})
        p.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "transient", "value": 210}}, "tripped": False},
               {"readings": {}, "actuators": acts})
        self.assertIn(("clear", None), calls)

    def test_p1_refuses_a_nan_point_or_hysteresis(self):
        nan = float("nan")
        for curve in ({"input": "ec/t", "points": [[nan, 64], [60, 255]]},
                      {"input": "ec/t", "points": [[40, 64], [60, 255]], "hysteresis": nan}):
            with self.assertRaises(ConfigError):
                check_config({"profile": "b", "profiles": {"b": {"ec/pwm1": curve}}})


class Round4Tests(unittest.TestCase):
    """Final review round 3: huge ints refused, an orphan transient swept, stop clears retried, one bad key isolated."""

    class C:
        def __init__(self, fail_clears=0):
            self.calls, self.fail = [], fail_clears
        def call(self, req):
            self.calls.append((req["op"], req.get("key"), req.get("value")))
            if req["op"] == "clear" and self.fail:
                self.fail -= 1
                raise ClientError("busy")
            if req["op"] == "status":
                return {"ok": True, "requests": {"ec/pwm1": {"kind": "transient", "value": 104}}}
            return {"ok": True}

    def test_p1_an_integer_too_large_for_a_float_is_a_refusal(self):
        with self.assertRaises(ConfigError):
            check_config({"profile": "b", "profiles": {"b": {"ec/pwm1": {"input": "ec/t", "points": [[10 ** 400, 64], [10 ** 401, 255]]}}}})

    def test_an_orphan_transient_outside_the_profile_is_cleared(self):
        c = self.C()
        p = Policy(c, clock=lambda: 0.0)
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm2": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        p.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "transient", "value": 104},
                                                         "ec/pwm2": {"kind": "none", "value": None}}, "tripped": False},
               {"readings": {"ec/t": 50}, "actuators": {"ec/pwm2": {"min": 0, "max": 255}}})
        self.assertIn(("clear", "ec/pwm1", None), c.calls)

    def test_an_orphan_transient_is_cleared_with_no_config(self):
        c = self.C()
        Policy(c).step({"clients": {}, "requests": {"ec/pwm1": {"kind": "transient", "value": 104}}, "tripped": False}, {})
        self.assertIn(("clear", "ec/pwm1", None), c.calls)

    def test_p7_a_refused_stop_clear_is_retried(self):
        c = self.C(fail_clears=2)
        self.assertTrue(clear_transient(c))
        self.assertEqual([x for x in c.calls if x[0] == "clear"], [("clear", "ec/pwm1", None)] * 3)

    def test_one_bad_key_does_not_stop_the_others(self):
        c = self.C()
        p = Policy(c, clock=lambda: 0.0)
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm1": {"input": "ec/t", "points": [[40, 50], [80, 250]]},
                                                  "ec/pwm2": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        p.step({"clients": {"policy": cfg}, "requests": {"ec/pwm1": {"kind": "none", "value": None},
                                                         "ec/pwm2": {"kind": "none", "value": None}}, "tripped": False},
               {"readings": {"ec/t": 60}, "actuators": {"ec/pwm1": {}, "ec/pwm2": {"min": 0, "max": 255}}})
        self.assertIn(("set", "ec/pwm2", 150), c.calls)


class Round6Tests(unittest.TestCase):
    """Final review round 5: a request entry that is not an object never aborts a loop or the stop clear."""

    def test_a_non_object_request_entry_is_skipped_in_step_and_the_rest_still_runs(self):
        calls = []
        class C:
            def call(self, req):
                calls.append((req["op"], req.get("key"))); return {"ok": True}
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm2": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        Policy(C(), clock=lambda: 0.0).step(
            {"clients": {"policy": cfg}, "requests": {"ec/pwm0": "junk", "ec/pwm1": {"kind": "transient", "value": 9},
                                                      "ec/pwm2": {"kind": "none", "value": None}}, "tripped": False},
            {"readings": {"ec/t": 60}, "actuators": {"ec/pwm2": {"min": 0, "max": 255}}})
        self.assertIn(("clear", "ec/pwm1"), calls)
        self.assertIn(("set", "ec/pwm2"), calls)

    def test_p7_a_non_object_request_entry_does_not_stop_the_other_clears(self):
        calls = []
        class C:
            def call(self, req):
                calls.append((req["op"], req.get("key")))
                if req["op"] == "status":
                    return {"ok": True, "requests": {"ec/pwm0": "junk", "ec/pwm1": {"kind": "transient", "value": 9}}}
                return {"ok": True}
        self.assertTrue(clear_transient(C()))
        self.assertIn(("clear", "ec/pwm1"), calls)

    def test_r1_a_lost_input_is_logged(self):
        class C:
            def call(self, req):
                return {"ok": True}
        p = Policy(C(), clock=lambda: 0.0)
        cfg = {"profile": "b", "profiles": {"b": {"ec/pwm2": {"input": "ec/t", "points": [[40, 50], [80, 250]]}}}}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            p.step({"clients": {"policy": cfg}, "requests": {"ec/pwm2": {"kind": "none", "value": None}}, "tripped": False},
                   {"readings": {}, "actuators": {"ec/pwm2": {"min": 0, "max": 255}}})
        self.assertIn("input ec/t missing", err.getvalue())
