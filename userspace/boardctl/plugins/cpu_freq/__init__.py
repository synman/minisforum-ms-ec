"""boardctl cpu-freq plugin: Intel pstate percentages, the turbo and dynamic-boost switches, each cpufreq policy's MHz
limits, governor and energy performance preference.

Actuators: max_perf_pct and min_perf_pct (pct 0-100), no_turbo and hwp_dynamic_boost (0-1), per policy
policy<N>_max_mhz and policy<N>_min_mhz, bounded by that policy's cpuinfo limits (a policy without them is not
listed), and per policy the enums policy<N>_governor and policy<N>_epp (an index into the device's own available
list, read live; the saved prior is the name). No service owns these, so no claim is refused. All hand back to
firmware on fallback.
"""
import json
import os
import re
import time

from userspace.boardctl.plugin import Actuator, Plugin
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

PSTATE = "sys/devices/system/cpu/intel_pstate"
POLICIES = "sys/devices/system/cpu/cpufreq"
SAVED = "var/lib/boardctl/cpu-freq-saved.json"  # StateDirectory: a restart keeps the first prior
PSTATE_IDS = ("max_perf_pct", "min_perf_pct", "no_turbo")
POLICY_ID = re.compile(r"policy(\d+)_(max|min)_mhz$")
POLICY_DIR = re.compile(r"policy(\d+)$")
HWP_BOOST = "hwp_dynamic_boost"  # a pstate file, listed only when it exists
ENUM_ID = re.compile(r"policy(\d+)_(governor|epp)$")
# kind -> (file holding the current name, file listing the names the device accepts, in its own order)
ENUM_FILES = {"governor": ("scaling_governor", "scaling_available_governors"),
              "epp": ("energy_performance_preference", "energy_performance_available_preferences")}
READBACK_TRIES, READBACK_WAIT_S = 50, 0.01  # cpufreq applies a scaling limit through a work item, not at once


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _text(path):
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError:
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

    def _enum_files(self, aid):
        """(current-name file, available-list file) of an enum actuator, or None when aid is not one."""
        m = ENUM_ID.match(aid)
        if m is None:
            return None
        current, available = ENUM_FILES[m.group(2)]
        return self._policy_file(int(m.group(1)), current), self._policy_file(int(m.group(1)), available)

    def _enum_listed(self, aid):
        files = self._enum_files(aid)
        return files is not None and all(os.path.isfile(f) for f in files) and bool(self._options(aid))

    def _options(self, aid):
        """The device's names for an enum actuator, in the device's order, read now; None when unreadable."""
        text = _text(self._enum_files(aid)[1])
        return None if text is None else text.split()

    def _bounds(self, aid):
        if self._enum_files(aid) is not None:
            options = self._options(aid)
            return None if not options else (0, len(options) - 1)  # an index into the device's list
        if aid in ("no_turbo", HWP_BOOST):
            return (0, 1)  # boolean switch: the device's own 0/1 domain (see actuators)
        if aid in ("max_perf_pct", "min_perf_pct"):
            return (0, 100)  # intel_pstate percent domain, see actuators
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        return self._policy_bounds(int(m.group(1)))

    def _file(self, aid):
        """The sysfs file behind an actuator, and how many of its units make one kHz (1 for pstate files)."""
        if aid in PSTATE_IDS or aid == HWP_BOOST:
            return self._path(os.path.join(PSTATE, aid)), 1
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        field = "scaling_max_freq" if m.group(2) == "max" else "scaling_min_freq"
        return self._policy_file(int(m.group(1)), field), 1000

    def _name(self, aid):
        """An enum actuator's current name as the device states it; None when unreadable."""
        return _text(self._enum_files(aid)[0])

    def _get(self, aid):
        if self._enum_files(aid) is not None:
            options, name = self._options(aid), self._name(aid)
            return options.index(name) if options and name in options else None
        path, per_unit = self._file(aid)
        raw = _num(path)
        return None if raw is None else raw // per_unit

    def read(self):
        out = {aid: self._get(aid) for aid in PSTATE_IDS}
        if os.path.isfile(self._file(HWP_BOOST)[0]):
            out[HWP_BOOST] = self._get(HWP_BOOST)
        for n in self._policies():
            for kind in ("governor", "epp"):
                if self._enum_listed(f"policy{n}_{kind}"):
                    out[f"policy{n}_{kind}"] = self._get(f"policy{n}_{kind}")
            for kind in ("max", "min"):
                out[f"policy{n}_{kind}_mhz"] = self._get(f"policy{n}_{kind}_mhz")
            cur = _num(self._policy_file(n, "scaling_cur_freq"))
            out[f"policy{n}_cur_mhz"] = None if cur is None else cur // 1000
        return out

    def actuators(self):
        # max_perf_pct and min_perf_pct: 0-100 percent, the domain intel_pstate accepts for both
        # (Linux Documentation/admin-guide/pm/intel_pstate.rst, "max_perf_pct ... min_perf_pct").
        # no_turbo: the 0/1 boolean switch, the device's own domain (same document, no_turbo attribute).
        table = [Actuator("max_perf_pct", "pct", 0, 100, "handback", untargeted="hold"),
                 Actuator("min_perf_pct", "pct", 0, 100, "handback", untargeted="hold", below="max_perf_pct"),
                 Actuator("no_turbo", "flag", 0, 1, "handback", untargeted="hold")]
        if os.path.isfile(self._file(HWP_BOOST)[0]):
            # hwp_dynamic_boost: the 0/1 boolean domain (Linux Documentation/admin-guide/pm/intel_pstate.rst,
            # "hwp_dynamic_boost").
            table.append(Actuator(HWP_BOOST, "flag", 0, 1, "handback", untargeted="hold"))
        for n in self._policies():
            # Governor and EPP keys carry the policy number from the directory name (stable across reboots). The
            # bound is the length of the device's own available list, read live (scaling_available_governors and
            # energy_performance_available_preferences, Documentation/admin-guide/pm/cpufreq.rst and intel_pstate.rst).
            for kind in ("governor", "epp"):
                aid = f"policy{n}_{kind}"
                if self._enum_listed(aid):
                    options = self._options(aid)
                    table.append(Actuator(aid, "enum:" + ",".join(options), 0, len(options) - 1, "handback",
                                          untargeted="hold"))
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
            current = self._name(aid) if self._enum_files(aid) is not None else self._get(aid)  # an enum's prior is its name
            if current is None:
                raise RuntimeError(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved
        self._claimed.add(aid)

    def _set_name(self, aid, name):
        """Write an enum name unless the device holds it already, then read it back."""
        if self._name(aid) == name:
            return
        _put(self._enum_files(aid)[0], name)  # a device refusal (EBUSY for EPP under the performance governor) propagates
        for _ in range(READBACK_TRIES):
            back = self._name(aid)
            if back == name:
                return
            self._sleep(READBACK_WAIT_S)
        raise RuntimeError(f"{aid} reads back {back!r} after writing {name!r}")

    def write(self, aid, value):
        if self._enum_files(aid) is not None:
            options = self._options(aid)  # one read serves the bound and the index-to-name mapping
            if not options:
                raise RuntimeError(f"cannot read the bounds of {aid}")
            if not 0 <= value < len(options):
                raise RuntimeError(f"{value} is outside 0-{len(options) - 1} for {aid}")
            return self._set_name(aid, options[value])
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"cannot read the bounds of {aid}")
        if not bounds[0] <= value <= bounds[1]:
            raise RuntimeError(f"{value} is outside {bounds[0]}-{bounds[1]} for {aid}")
        if aid == HWP_BOOST and self._get(aid) == value:
            return
        self._ordered(aid, value)

    def _set(self, aid, value):
        path, per_unit = self._file(aid)
        _put(path, str(value * per_unit))
        tol = 0 if aid == HWP_BOOST else 1  # a flag reads back exactly; the others may round by one unit
        for _ in range(READBACK_TRIES):
            back = self._get(aid)
            if back is not None and abs(back - value) <= tol:
                return
            self._sleep(READBACK_WAIT_S)
        if back is None or abs(back - value) > tol:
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
        if self._enum_files(aid) is not None:
            self._set_name(aid, self._prior[aid])
        else:
            self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuFreqPlugin()
