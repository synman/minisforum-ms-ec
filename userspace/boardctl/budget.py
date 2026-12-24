"""boardctl packet power budget: the RTX pair and the CPU package limits as one group.

Rule: B + A + P2 <= budget_w, and P1 <= P2, at every step. B and A are the Blackwell and Ada power limits, P1 and P2
the package PL1 and PL2. The four keys are one group: the core manages all four or none, claims them together and
releases them together. The split below is the request for each key. The limits (budget_w, pl2_min_w, pl2_max_w) and
the GPU split (split_w) come from the config; when split_w is absent the GPU watts come from /etc/rtx-power.conf and
/etc/rtx-power-ada.conf, which stay the single source of truth for ultra-powerguard. A candidate that breaks a lowered limit is lowered
from the split in force, never raised; when no split fits, B and A go to their card minimums and PL2 holds its floor
(pl2_min_w, or its card minimum if higher): by the operator's ruling the 90 W floor holds when nothing fits, the split
may exceed budget_w, and the overrun is reported as infeasible (`status()` reads `infeasible`).
The CPU gives first: when the budget falls, PL2 comes down to its floor (pl2_min_w, or its card minimum if higher) before B
and A give up any watts. B and A are lowered only once PL2 is at that floor, B taking the rounded-up half of the excess.
budget_w itself may not go under budget_min_w (config, default 180: Blackwell 60 + Ada 30 + CPU 90); the config refuses it.

This guard has no off switch: no pref, config key or flag disables the rule while the group is managed. It is inactive
only when the plugins are disabled, when `manage` lacks one of the four keys, when a missing input of a budget key hands
the group back, and while a failed release freezes it; `status()` reports which as `budget`. It replaces ultra-powerguard.service, which
kept the same limits, because the box's 350 W supply tripped twice on 2026-11-24 without a guard in place.
"""
import logging
import os
import re

log = logging.getLogger("boardctl.budget")

BUDGET_W = 285  # the default budget_w: the config value the guard reads
BUDGET_MIN_W = 180  # the default budget_min_w: the floor budget_w may not go under (Blackwell 60 + Ada 30 + CPU 90)
PL1_W = 90  # the default pl1_w
PL2_MAX_W = 110  # the default pl2_max_w
PL2_MIN_W = 90  # the default pl2_min_w
FALLBACK = (70, 70, 90, 110)  # (B, A, P1, P2) before any good split exists
B_KEY, A_KEY = "nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w"
P1_KEY, P2_KEY = "cpu-power/pl1_w", "cpu-power/pl2_w"
KEYS = (B_KEY, A_KEY, P1_KEY, P2_KEY)
CONF = {B_KEY: os.path.join("etc", "rtx-power.conf"), A_KEY: os.path.join("etc", "rtx-power-ada.conf")}
_LINE = re.compile(r"^POWER_LIMIT_W=(\d{1,4})\s*$", re.M)


def budget_ok(watts, budget_w):
    """True when the four watts (key -> watts) keep the packet budget of budget_w."""
    return watts[B_KEY] + watts[A_KEY] + watts[P2_KEY] <= budget_w and watts[P1_KEY] <= watts[P2_KEY]


def fits(split, limits, p1_min=0):
    """True when the split keeps the packet rule under limits: the budget, PL2 within pl2_min_w..pl2_max_w, PL1 at or
    under min(pl1_w, PL2) unless its card minimum p1_min forces it higher, and PL1 never below p1_min. limits is the
    config's budget_w, pl1_w, pl2_min_w and pl2_max_w."""
    p2, p1 = split[P2_KEY], split[P1_KEY]
    return (budget_ok(split, limits["budget_w"]) and limits["pl2_min_w"] <= p2 <= limits["pl2_max_w"]
            and p1_min <= p1 <= max(min(limits["pl1_w"], p2), p1_min))


def _misfit(split, limits, p1_min=0):
    """Why a split does not fit limits: the budget first, then PL2's range, then PL1."""
    budget_w, p2 = limits["budget_w"], split[P2_KEY]
    if split[B_KEY] + split[A_KEY] + p2 > budget_w:
        return f"the split {split} breaks the {budget_w} W budget under the current config"
    if not limits["pl2_min_w"] <= p2 <= limits["pl2_max_w"]:
        return f"PL2 {p2} W is outside {limits['pl2_min_w']}..{limits['pl2_max_w']} W under the current config"
    return (f"PL1 {split[P1_KEY]} W breaks min(pl1_w {limits['pl1_w']} W, PL2 {p2} W) or its card minimum {p1_min} W "
            "under the current config")


def _clamp(key, watts, bounds):
    lo, hi = bounds.get(key, (0, 1 << 30))
    return min(max(watts, lo), hi)


def _parse(path):
    try:
        with open(path) as handle:
            found = _LINE.findall(handle.read())
    except OSError as exc:
        log.debug("budget conf not read path=%s error=%s", path, type(exc).__name__)
        return None, f"cannot read {path}: {exc.strerror}"
    if len(found) != 1:
        return None, f"{path} must hold one POWER_LIMIT_W=<watts> line"
    return int(found[0]), None


def _lower(held, bounds, limits):
    """Rule 1 of the fallback: the split in force, lowered to the budget and never raised. B and A give up the excess
    (B the rounded-up half), each not below its card minimum, the rest from the other key; PL2 and PL1 follow."""
    budget_w = limits["budget_w"]
    b_min = bounds.get(B_KEY, (held[B_KEY],))[0]
    a_min = bounds.get(A_KEY, (held[A_KEY],))[0]
    p1_min = bounds.get(P1_KEY, (0,))[0]
    p2_floor = max(limits["pl2_min_w"], bounds.get(P2_KEY, (0,))[0], p1_min)
    excess = held[B_KEY] + held[A_KEY] - (budget_w - p2_floor)
    b, a = held[B_KEY], held[A_KEY]
    if excess > 0:
        from_b = min(-(-excess // 2), max(0, b - b_min))
        from_a = min(excess - from_b, max(0, a - a_min))
        from_b += min(excess - from_b - from_a, max(0, b - b_min - from_b))
        b, a = b - from_b, a - from_a
    p2 = max(p1_min, min(held[P2_KEY], limits["pl2_max_w"], budget_w - b - a))
    return {B_KEY: b, A_KEY: a, P1_KEY: max(p1_min, min(held[P1_KEY], limits["pl1_w"], p2)), P2_KEY: p2}


def _floor(held, bounds, limits, readings):
    """Rule 2 of the fallback: when no split fits, B and A at their card minimums (held is already clamped to the bounds,
    so a held key is never below its minimum) and PL2 at the budget's room under them, aimed at the PL2 floor of _lower,
    max(pl2_min_w, PL2 card minimum, PL1 card minimum). By the operator's ruling the 90 W floor (pl2_min_w) holds when
    nothing fits; the overrun is reported by the caller, not absorbed by PL2. Each key is capped at its reading when one
    exists and held at its card minimum (which the card forces anyway), so a key whose reading is under the floor is not
    raised to it. The one raise past a reading is PL2 up to PL1's card minimum, since PL2 never sits under PL1. PL1
    follows, never above PL2."""
    def capped(key, watts):
        reading = readings.get(key)
        return watts if reading is None else max(bounds.get(key, (0,))[0], min(watts, reading))

    b = capped(B_KEY, bounds.get(B_KEY, (held[B_KEY],))[0])
    a = capped(A_KEY, bounds.get(A_KEY, (held[A_KEY],))[0])
    p1_min = bounds.get(P1_KEY, (0,))[0]
    p2_floor = max(limits["pl2_min_w"], bounds.get(P2_KEY, (0,))[0], p1_min)
    p2 = max(p1_min, capped(P2_KEY, max(p1_min, min(held[P2_KEY], max(p2_floor, limits["budget_w"] - b - a)))))
    return {B_KEY: b, A_KEY: a, P1_KEY: capped(P1_KEY, max(p1_min, min(held[P1_KEY], limits["pl1_w"], p2))), P2_KEY: p2}


class Budget:
    def __init__(self, root="/"):
        self.root = root
        self._conf = {}   # conf key -> (file signature, watts or None, reason or None), reread on a signature change
        self.good = None  # the last good split, key -> watts
        self.passed = None  # the last split that fit the limits in force when it was set: the split in force
        self.infeasible = False  # the last read found no split that fits: the lowest reachable one is returned

    def _read(self, key, reload):
        path = os.path.join(self.root, CONF[key])
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError as err:
            log.debug("budget conf not found path=%s error=%s", path, type(err).__name__)
            sig = None
        cached = self._conf.get(key)
        if reload or cached is None or cached[0] != sig:
            cached = (sig, *_parse(path))
            self._conf[key] = cached
        return cached[1], cached[2]

    def refresh(self, bounds, reload, limits, readings, absent=()):
        """Return (split, refusal). split is the request for each key, clamped to bounds (key -> (min, max) watts
        the actuator takes now). refusal is why this read was refused, or None when it was accepted. A refused read
        keeps the last good split; before any good split exists the split is FALLBACK. limits is the config's
        budget_w, pl1_w, pl2_min_w, pl2_max_w and split_w (PL1 is pl1_w, held at or under PL2): a split_w of None means the GPU watts are read from the confs.
        readings is key -> the watts the hardware reads now, or None. With no split ever passed and a candidate that
        does not fit, the split lowered from is the candidate, never above its reading (a start never raises a key);
        None is returned only then when a reading is missing. absent is the keys with no actuator now: each counts 0 W
        (bounds 0 to 0, reading 0), and its conf is not read."""
        absent = set(absent)
        bounds = dict(bounds, **{k: (0, 0) for k in absent})
        readings = dict(readings, **{k: 0 for k in absent})
        budget_w, pl2_hi, pl1 = limits["budget_w"], limits["pl2_max_w"], limits["pl1_w"]
        p1_min = bounds.get(P1_KEY, (0,))[0]  # PL1's card minimum: the card forces PL1 up to it, and PL2 never sits under PL1
        pl2_lo = max(limits["pl2_min_w"], bounds.get(P2_KEY, (0,))[0], p1_min)
        raw, reasons = {}, []
        if limits["split_w"] is None:
            for key in (B_KEY, A_KEY):
                if key in absent:
                    continue
                raw[key], reason = self._read(key, reload)
                if reason:
                    reasons.append(reason)
        else:
            raw = dict(limits["split_w"])
        for key in absent:
            raw[key] = 0
        refusal = "; ".join(reasons) or None
        if refusal is None:
            b, a = _clamp(B_KEY, raw[B_KEY], bounds), _clamp(A_KEY, raw[A_KEY], bounds)
            p2 = min(pl2_hi, budget_w - b - a)
            if p2 >= pl2_lo:
                self.good = {B_KEY: b, A_KEY: a, P1_KEY: max(p1_min, min(pl1, p2)), P2_KEY: p2}
            else:
                refusal = f"B {b} W + A {a} W leave PL2 {p2} W under {pl2_lo} W of the {budget_w} W budget"
        clamped = {k: _clamp(k, v, bounds) for k, v in (self.good or dict(zip(KEYS, FALLBACK))).items()}
        self.infeasible = False
        if fits(clamped, limits, p1_min):
            self.passed = clamped
            return dict(clamped), refusal
        why = "; ".join(x for x in (refusal, _misfit(clamped, limits, p1_min)) if x)
        # the split in force, at the bounds the device takes now: a key under its card minimum is driven at that minimum,
        # so the lowering starts from what the hardware will hold and never raises a key
        if self.passed is None and any(readings.get(k) is None for k in KEYS):
            return None, f"{why}; no reading for every budget key, so nothing is claimed"
        held = {k: _clamp(k, v, bounds) for k, v in (self.passed or clamped).items()}
        if self.passed is None:  # a start never raises a key: the candidate stops at the reading it starts from
            held = {k: _clamp(k, min(v, readings[k]), bounds) for k, v in held.items()}
        lowered = _lower(held, bounds, limits)
        if fits(lowered, limits, p1_min):
            self.passed = lowered
            return dict(lowered), f"{why}; lowered to fit the {budget_w} W budget"
        floor = _floor(held, bounds, limits, readings)
        self.infeasible = True
        total = floor[B_KEY] + floor[A_KEY] + floor[P2_KEY]
        note = (f"budget_w {budget_w} W is under the lowest split reachable without raising a key: "
                f"B {floor[B_KEY]} W + A {floor[A_KEY]} W + PL2 {floor[P2_KEY]} W = {total} W, "
                f"an overrun of {total - budget_w} W (PL2 holds its floor); {why}")
        return dict(floor), note
