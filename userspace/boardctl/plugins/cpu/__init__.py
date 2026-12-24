"""boardctl cpu plugin: RAPL energy and power, cpufreq, throttle counters and intel_pstate limits.

Read-only. It opens only the RAPL name, energy_uj and max_energy_range_uj files, cpufreq
scaling_cur_freq, the two thermal_throttle counters, the three intel_pstate knobs, proc/stat, proc/loadavg and
proc/meminfo, and writes nothing.
Keys that are None by design: every rapl.<domain>.power_w on the first read after start, on a
non-positive time step, while the energy file is unreadable, above 1000 W, and when a counter reset
would read as a wrap (a delta over half the zone's max_energy_range_uj). Such keys must never be used
as a trips or inputs key. The util.* keys are None by design on the first read, on a counter reset (a total
delta of 0 or less, or a busy delta outside 0 to the total delta), and while /proc/stat is unreadable or its
line is malformed or missing; a util.cpuN key is absent while its line is gone. load.cpus is None while
/proc/stat is unreadable. Each load.* key is None when its /proc/loadavg field is missing, not a number, or
not finite. The mem.* keys are all None while /proc/meminfo is unreadable or lacks a finite MemTotal
above 0 or a finite MemAvailable from 0 to MemTotal; mem.used_gib counts what MemAvailable does not.
"""
import logging
import math
import os
import re
import time

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.cpu")

POWERCAP = "sys/class/powercap"
CPU = "sys/devices/system/cpu"
CPUFREQ = "sys/devices/system/cpu/cpufreq"
PSTATE = "sys/devices/system/cpu/intel_pstate"
RAPL_ZONE = re.compile(r"^intel-rapl:\d+(:\d+)?$")
POLICY = re.compile(r"^policy\d+$")
CPU_DIR = re.compile(r"^cpu\d+$")
PSTATE_KEYS = ("max_perf_pct", "min_perf_pct", "no_turbo")
MAX_POWER_W = 1000.0  # above this, a delta is a counter reset or a bad sample, not a power
STAT = "proc/stat"
LOADAVG = "proc/loadavg"
MEMINFO = "proc/meminfo"
KIB_PER_GIB = 1024 * 1024
STAT_CPU = re.compile(r"^cpu\d*$")  # the aggregate "cpu" line and each "cpuN" line
LOAD_KEYS = ("1m", "5m", "15m")


# Read helpers are copied from hwmon_ro, not shared: a shared module would couple plugins that must turn off alone.
def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError) as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _int(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _entries(path):
    try:
        return sorted(os.listdir(path))
    except OSError as err:
        log.debug("folder not listed path=%s error=%s", path, type(err).__name__)
        return []


def _finite(token):
    try:
        value = float(token)
    except (TypeError, ValueError) as err:
        log.debug("value is not a number error=%s", type(err).__name__)
        return None
    return value if math.isfinite(value) else None


def _jiffies(fields):
    """(total, idle) from the first 8 fields of a cpu line, idle counting iowait; None when malformed."""
    nums = fields[:8]
    if len(nums) < 8 or not all(f.isdigit() for f in nums):
        return None
    user, nice, system, idle, iowait, irq, softirq, steal = (int(f) for f in nums)
    total = user + nice + system + idle + iowait + irq + softirq + steal
    return total, idle + iowait


def _stat_lines(path):
    """{label: (total, idle) or None} for each cpu line of /proc/stat; None when the file is unreadable."""
    text = _text(path)
    if text is None:
        return None
    lines = {}
    for line in text.splitlines():
        parts = line.split()
        if parts and STAT_CPU.match(parts[0]):
            lines[parts[0]] = _jiffies(parts[1:])
    return lines


class CpuPlugin(Plugin):
    name = "cpu"
    default_enabled = True

    def __init__(self, root="/", clock=time.monotonic):
        self.root = root
        self.clock = clock
        self.last = {}  # domain label -> (energy_uj, clock seconds) of the previous read
        self.last_stat = {}  # /proc/stat line label -> (total, idle) jiffies of the previous read

    def _p(self, rel):
        return os.path.join(self.root, rel)

    def read(self):
        out = {}
        self._rapl(out)
        self._freq(out)
        self._throttle(out)
        self._cpu_stat(out)
        self._loadavg(out)
        self._meminfo(out)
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

    def _cpu_stat(self, out):
        stat = _stat_lines(self._p(STAT))
        if stat is None:  # unreadable: every known key reads None and its sample is dropped
            out["util.total_pct"] = None
            out["load.cpus"] = None
            for label in sorted(self.last_stat):
                del self.last_stat[label]
                if label != "cpu":
                    out[f"util.{label}_pct"] = None
            return
        out["load.cpus"] = sum(1 for label in stat if label != "cpu")
        for label in sorted(set(stat) | set(self.last_stat) | {"cpu"}):
            key = "util.total_pct" if label == "cpu" else f"util.{label}_pct"
            if label not in stat:  # line gone: the sample is dropped; a cpuN key is absent this read
                self.last_stat.pop(label, None)
                if label == "cpu":
                    out[key] = None
                continue
            out[key] = self._busy_pct(label, stat[label])

    def _busy_pct(self, label, sample):
        prev = self.last_stat.pop(label, None)
        if sample is None:  # malformed line: None, and no sample kept
            return None
        self.last_stat[label] = sample
        if prev is None:
            return None
        total_d = sample[0] - prev[0]
        busy_d = (sample[0] - sample[1]) - (prev[0] - prev[1])
        if total_d <= 0 or busy_d < 0 or busy_d > total_d:
            return None
        return round(100 * busy_d / total_d, 1)

    def _loadavg(self, out):
        parts = (_text(self._p(LOADAVG)) or "").split()
        for i, key in enumerate(LOAD_KEYS):
            out[f"load.{key}"] = _finite(parts[i]) if i < len(parts) else None

    def _meminfo(self, out):
        fields = {}
        for line in (_text(self._p(MEMINFO)) or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                fields[parts[0]] = _finite(parts[1])
        total, avail = fields.get("MemTotal:"), fields.get("MemAvailable:")
        if total is None or avail is None or total <= 0 or not 0 <= avail <= total:
            total = avail = None
        used = None if total is None else total - avail
        out["mem.total_gib"] = None if total is None else round(total / KIB_PER_GIB, 1)
        out["mem.used_gib"] = None if used is None else round(used / KIB_PER_GIB, 1)
        out["mem.used_pct"] = None if used is None else round(100 * used / total, 1)


PLUGIN = CpuPlugin()
