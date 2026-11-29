"""boardctl cpu-freq plugin: Intel pstate percentages, the turbo switch and each cpufreq policy's MHz limits.

Actuators: max_perf_pct and min_perf_pct (pct 1-100), no_turbo (0-1), and per policy policy<N>_max_mhz and
policy<N>_min_mhz, bounded by that policy's cpuinfo limits (a policy without them is not listed). No service
owns these, so no claim is refused. All hand back to firmware on fallback.
"""
import json
import os
import re
import time

from userspace.boardctl.plugin import Actuator, Plugin

PSTATE = "sys/devices/system/cpu/intel_pstate"
POLICIES = "sys/devices/system/cpu/cpufreq"
SAVED = "var/lib/boardctl/cpu-freq-saved.json"  # StateDirectory: a restart keeps the first prior
PSTATE_IDS = ("max_perf_pct", "min_perf_pct", "no_turbo")
POLICY_ID = re.compile(r"policy(\d+)_(max|min)_mhz$")
POLICY_DIR = re.compile(r"policy(\d+)$")
READBACK_TRIES, READBACK_WAIT_S = 50, 0.01  # cpufreq applies a scaling limit through a work item, not at once


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _put(path, text):
    with open(path, "w") as f:
        f.write(text)


def _partner(aid):
    """The actuator bounding this one from the other side, and whether this one is the lower limit."""
    if aid in ("max_perf_pct", "min_perf_pct"):
        return ("max_perf_pct" if aid == "min_perf_pct" else "min_perf_pct"), aid == "min_perf_pct"
    m = POLICY_ID.match(aid)
    if m:
        return f"policy{m.group(1)}_{'min' if m.group(2) == 'max' else 'max'}_mhz", m.group(2) == "min"
    return None, False


BOOT_ID = os.path.join("proc", "sys", "kernel", "random", "boot_id")
BOOT_KEY = "_boot_id"  # a saved file records the boot it was written in; a prior from another boot names a gone state


def _boot_id(root):
    try:
        with open(os.path.join(root, BOOT_ID)) as f:
            return f.read().strip()
    except OSError:
        return None


def _stamped(root, saved):
    boot = _boot_id(root)
    return saved if boot is None else {**saved, BOOT_KEY: boot}


def _checked(root, doc):
    boot = _boot_id(root)
    if boot is not None and doc.get(BOOT_KEY) != boot:
        return {}, True
    return {k: v for k, v in doc.items() if k != BOOT_KEY}, False

class CpuFreqPlugin(Plugin):
    name = "cpu-freq"

    def __init__(self, root="/", sleep=time.sleep):
        self.root = root
        self._sleep = sleep
        self._prior = {}  # memory copy of the saved prior values, by actuator id
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def _path(self, rel):
        return os.path.join(self.root, rel)

    def _policies(self):
        try:
            names = os.listdir(self._path(POLICIES))
        except OSError:
            return []
        return sorted(int(m.group(1)) for m in map(POLICY_DIR.match, names) if m)

    def _policy_file(self, n, field):
        return self._path(os.path.join(POLICIES, f"policy{n}", field))

    def _policy_bounds(self, n):
        """MHz bounds from the policy's cpuinfo limits, or None when either cannot be read."""
        low = _num(self._policy_file(n, "cpuinfo_min_freq"))
        high = _num(self._policy_file(n, "cpuinfo_max_freq"))
        return None if low is None or high is None else (low // 1000, high // 1000)

    def _bounds(self, aid):
        if aid == "no_turbo":
            return (0, 1)
        if aid in ("max_perf_pct", "min_perf_pct"):
            return (1, 100)
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        return self._policy_bounds(int(m.group(1)))

    def _file(self, aid):
        """The sysfs file behind an actuator, and how many of its units make one kHz (1 for pstate files)."""
        if aid in PSTATE_IDS:
            return self._path(os.path.join(PSTATE, aid)), 1
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        field = "scaling_max_freq" if m.group(2) == "max" else "scaling_min_freq"
        return self._policy_file(int(m.group(1)), field), 1000

    def _get(self, aid):
        path, per_unit = self._file(aid)
        raw = _num(path)
        return None if raw is None else raw // per_unit

    def read(self):
        out = {aid: self._get(aid) for aid in PSTATE_IDS}
        for n in self._policies():
            for kind in ("max", "min"):
                out[f"policy{n}_{kind}_mhz"] = self._get(f"policy{n}_{kind}_mhz")
            cur = _num(self._policy_file(n, "scaling_cur_freq"))
            out[f"policy{n}_cur_mhz"] = None if cur is None else cur // 1000
        return out

    def actuators(self):
        table = [Actuator("max_perf_pct", "pct", 1, 100, "handback", untargeted="hold"),
                 Actuator("min_perf_pct", "pct", 1, 100, "handback", untargeted="hold", below="max_perf_pct"),
                 Actuator("no_turbo", "flag", 0, 1, "handback", untargeted="hold")]
        for n in self._policies():
            bounds = self._policy_bounds(n)
            if bounds is None:
                continue
            table += [Actuator(f"policy{n}_{kind}_mhz", "MHz", bounds[0], bounds[1], "handback", untargeted="hold",
                               below=f"policy{n}_max_mhz" if kind == "min" else "")
                      for kind in ("max", "min")]
        return table

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        return None if bounds is None else bounds[0]

    def _load(self):
        try:
            with open(self._path(SAVED)) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return {}
        saved, stale = _checked(self.root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = self._path(SAVED)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self.root, saved), f)
        os.replace(tmp, path)

    def claim(self, aid):
        saved = self._load()  # an entry left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            current = self._get(aid)
            if current is None:
                raise RuntimeError(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved
        self._claimed.add(aid)

    def write(self, aid, value):
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"cannot read the bounds of {aid}")
        if not bounds[0] <= value <= bounds[1]:
            raise RuntimeError(f"{value} is outside {bounds[0]}-{bounds[1]} for {aid}")
        self._ordered(aid, value)

    def _set(self, aid, value):
        path, per_unit = self._file(aid)
        _put(path, str(value * per_unit))
        for _ in range(READBACK_TRIES):
            back = self._get(aid)
            if back is not None and abs(back - value) <= 1:
                return
            self._sleep(READBACK_WAIT_S)
        if back is None or abs(back - value) > 1:
            raise RuntimeError(f"{aid} reads back {back} after writing {value}")

    def _ordered(self, aid, value):
        """Write aid. When value would cross its partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner, is_low = _partner(aid)
        if partner is not None:
            other = self._get(partner)
            if other is None:
                raise RuntimeError(f"cannot read {partner}; refusing to write {aid}")
            if (is_low and value > other) or (not is_low and value < other):
                if partner in self._claimed:
                    self._set(partner, value)
                else:
                    value = other  # an unclaimed partner is never moved: the written key yields to it
        self._set(aid, value)

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuFreqPlugin()
