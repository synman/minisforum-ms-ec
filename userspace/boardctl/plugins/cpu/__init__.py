"""boardctl cpu plugin: RAPL energy and power, cpufreq, throttle counters and intel_pstate limits.

Read-only. It opens only the RAPL name, energy_uj and max_energy_range_uj files, cpufreq
scaling_cur_freq, the two thermal_throttle counters and the three intel_pstate knobs, and writes nothing.
Keys that are None by design: every rapl.<domain>.power_w on the first read after start, on a
non-positive time step, while the energy file is unreadable, above 1000 W, and when a counter reset
would read as a wrap (a delta over half the zone's max_energy_range_uj). Such keys must never be used
as a trips or inputs key.
"""
import os
import re
import time

from userspace.boardctl.plugin import Plugin

POWERCAP = "sys/class/powercap"
CPU = "sys/devices/system/cpu"
CPUFREQ = "sys/devices/system/cpu/cpufreq"
PSTATE = "sys/devices/system/cpu/intel_pstate"
RAPL_ZONE = re.compile(r"^intel-rapl:\d+(:\d+)?$")
POLICY = re.compile(r"^policy\d+$")
CPU_DIR = re.compile(r"^cpu\d+$")
PSTATE_KEYS = ("max_perf_pct", "min_perf_pct", "no_turbo")
MAX_POWER_W = 1000.0  # above this, a delta is a counter reset or a bad sample, not a power


# Read helpers are copied from hwmon_ro, not shared: a shared module would couple plugins that must turn off alone.
def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def _int(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError):
        return None


def _entries(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


class CpuPlugin(Plugin):
    name = "cpu"
    default_enabled = True

    def __init__(self, root="/", clock=time.monotonic):
        self.root = root
        self.clock = clock
        self.last = {}  # domain label -> (energy_uj, clock seconds) of the previous read

    def _p(self, rel):
        return os.path.join(self.root, rel)

    def read(self):
        out = {}
        self._rapl(out)
        self._freq(out)
        self._throttle(out)
        for key in PSTATE_KEYS:
            out[f"pstate.{key}"] = _int(os.path.join(self._p(PSTATE), key))
        return out

    def _rapl(self, out):
        base = self._p(POWERCAP)
        zones = [z for z in _entries(base) if RAPL_ZONE.match(z)]
        names = {z: _text(os.path.join(base, z, "name")) or z for z in zones}
        counts = {}
        for n in names.values():
            counts[n] = counts.get(n, 0) + 1
        now = self.clock()
        for z in zones:
            label = names[z] if counts[names[z]] == 1 else f"{names[z]}_{z}"
            zone = os.path.join(base, z)
            energy = _int(os.path.join(zone, "energy_uj"))
            out[f"rapl.{label}.energy_j"] = None if energy is None else energy / 1e6
            wrap = _int(os.path.join(zone, "max_energy_range_uj"))
            out[f"rapl.{label}.power_w"] = self._power(label, energy, wrap, now)

    def _power(self, label, energy, wrap, now):
        prev = self.last.pop(label, None)
        if energy is None:
            return None
        self.last[label] = (energy, now)
        if prev is None:
            return None
        before, then = prev
        if now <= then:
            return None
        delta = energy - before
        if delta < 0:
            if wrap is None:
                return None
            delta += wrap  # the counter wrapped once since the previous read
        if delta < 0:
            return None
        if wrap is not None and delta > wrap / 2:
            return None  # a counter reset reads as a wrap of nearly a full range, not as a power
        power = delta / 1e6 / (now - then)
        return power if power <= MAX_POWER_W else None

    def _freq(self, out):
        base = self._p(CPUFREQ)
        for pol in _entries(base):
            if POLICY.match(pol):
                khz = _int(os.path.join(base, pol, "scaling_cur_freq"))
                out[f"freq.{pol}.cur_mhz"] = None if khz is None else khz / 1000

    def _throttle(self, out):
        base = self._p(CPU)
        cpus = [c for c in _entries(base) if CPU_DIR.match(c)]
        counts = [_int(os.path.join(base, c, "thermal_throttle", "core_throttle_count")) for c in cpus]
        out["throttle.core_count"] = sum(counts) if counts and None not in counts else None
        out["throttle.package_count"] = _int(os.path.join(base, "cpu0", "thermal_throttle", "package_throttle_count"))


PLUGIN = CpuPlugin()
