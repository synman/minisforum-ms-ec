"""boardctl packet power budget: the RTX pair and the CPU package limits as one group.

Rule: B + A + P2 <= budget_w, and P1 <= P2, at every step. B and A are the Blackwell and Ada power limits, P1 and P2
the package PL1 and PL2. The four keys are one group: the core manages all four or none, claims them together and
releases them together. The split below is the request for each key. The limits (budget_w, pl2_min_w, pl2_max_w) and
the GPU split (split_w) come from the config; when split_w is absent the GPU watts come from /etc/rtx-power.conf and
/etc/rtx-power-ada.conf, which stay the single source of truth for ultra-powerguard. A refused split keeps the last good
one.

This guard has no off switch: no pref, config key or flag disables the rule while the group is managed. It is inactive
only when the plugins are disabled, when `manage` lacks one of the four keys, when a missing input of a budget key hands
the group back, and while a failed release freezes it; `status()` reports which as `budget`. It replaces ultra-powerguard.service, which
kept the same limits, because the box's 350 W supply tripped twice on 2026-11-24 without a guard in place.
"""
import os
import re

BUDGET_W = 285  # the default budget_w: the config value the guard reads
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


def _clamp(key, watts, bounds):
    lo, hi = bounds.get(key, (0, 1 << 30))
    return min(max(watts, lo), hi)


def _parse(path):
    try:
        with open(path) as handle:
            found = _LINE.findall(handle.read())
    except OSError as exc:
        return None, f"cannot read {path}: {exc.strerror}"
    if len(found) != 1:
        return None, f"{path} must hold one POWER_LIMIT_W=<watts> line"
    return int(found[0]), None


class Budget:
    def __init__(self, root="/"):
        self.root = root
        self._conf = {}   # conf key -> (file signature, watts or None, reason or None), reread on a signature change
        self.good = None  # the last good split, key -> watts
        self.passed = None  # the last split that passed the budget after the card minimums were applied

    def _read(self, key, reload):
        path = os.path.join(self.root, CONF[key])
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        cached = self._conf.get(key)
        if reload or cached is None or cached[0] != sig:
            cached = (sig, *_parse(path))
            self._conf[key] = cached
        return cached[1], cached[2]

    def refresh(self, bounds, reload, limits):
        """Return (split, refusal). split is the request for each key, clamped to bounds (key -> (min, max) watts
        the actuator takes now). refusal is why this read was refused, or None when it was accepted. A refused read
        keeps the last good split; before any good split exists the split is FALLBACK. limits is the config's
        budget_w, pl1_w, pl2_min_w, pl2_max_w and split_w (PL1 is pl1_w, held at or under PL2): a split_w of None means the GPU watts are read from the confs."""
        budget_w, pl2_lo, pl2_hi, pl1 = limits["budget_w"], limits["pl2_min_w"], limits["pl2_max_w"], limits["pl1_w"]
        raw, reasons = {}, []
        if limits["split_w"] is None:
            for key in (B_KEY, A_KEY):
                raw[key], reason = self._read(key, reload)
                if reason:
                    reasons.append(reason)
        else:
            raw = dict(limits["split_w"])
        refusal = "; ".join(reasons) or None
        if refusal is None:
            b, a = _clamp(B_KEY, raw[B_KEY], bounds), _clamp(A_KEY, raw[A_KEY], bounds)
            p2 = min(pl2_hi, budget_w - b - a)
            if p2 >= pl2_lo:
                self.good = {B_KEY: b, A_KEY: a, P1_KEY: min(pl1, p2), P2_KEY: p2}
            else:
                refusal = f"B {b} W + A {a} W leave PL2 {p2} W under {pl2_lo} W of the {budget_w} W budget"
        clamped = {k: _clamp(k, v, bounds) for k, v in (self.good or dict(zip(KEYS, FALLBACK))).items()}
        if budget_ok(clamped, budget_w):
            self.passed = clamped
            return dict(clamped), refusal
        refusal = f"the split {clamped} breaks the {budget_w} W budget once the card minimums are applied"
        return (dict(self.passed) if self.passed else None), refusal
