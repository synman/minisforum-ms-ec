"""boardctl cpu-power plugin: the package power limits PL1 and PL2 through Intel RAPL sysfs, and the MMIO mirror.

Actuators: pl1_w and pl2_w (the MSR zone intel-rapl:0), and mmio_pl1_w, mmio_pl2_w and mmio_pl4_w (constraints 0, 1
and 2 of the MMIO zone intel-rapl-mmio:0, named long_term, short_term and peak_power by the device), watts, handed
back to firmware on fallback. Each bound is read from the device on every call (see _bounds). ultra-powerguard.service
owns every limit here, so a claim is refused while it runs: there is never a second writer. An mmio key is listed only
when its limit file exists.

The mmio keys have no `below` pairing and join no budget group: the budget guard governs the MSR keys only. Assumption,
UNVERIFIED and to be checked live: the package enforces the lower of the MSR and MMIO limits, so an MMIO key cannot lift
power above the MSR limits the budget guard holds.
"""
import json
import os
import subprocess

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

RAPL = "sys/class/powercap/intel-rapl:0"
MMIO = "sys/class/powercap/intel-rapl-mmio:0"
OWNER = "ultra-powerguard.service"
SAVED = "var/lib/boardctl/cpu-power-saved.json"  # StateDirectory: a restart keeps the first prior
# actuator -> its zone and constraint index. The mmio keys follow the constraint index, whose names the device states
# (constraint_N_name: long_term, short_term, peak_power); the order is the powercap driver's, fixed across reboots.
ZONE = {"pl1_w": RAPL, "pl2_w": RAPL, "mmio_pl1_w": MMIO, "mmio_pl2_w": MMIO, "mmio_pl4_w": MMIO}
INDEX = {"pl1_w": 0, "pl2_w": 1, "mmio_pl1_w": 0, "mmio_pl2_w": 1, "mmio_pl4_w": 2}
MMIO_KEYS = ("mmio_pl1_w", "mmio_pl2_w", "mmio_pl4_w")
LIMIT = {aid: f"constraint_{INDEX[aid]}_power_limit_uw" for aid in ZONE}
WINDOW = {"pl1_window_s": "constraint_0_time_window_us", "pl2_window_s": "constraint_1_time_window_us"}
MIN_CONSTRAINT = {aid: f"constraint_{INDEX[aid]}_min_power_uw" for aid in ZONE}
# constraint_N_max_power_uw: the device's maximum power for the constraint (kernel Documentation/power/powercap/powercap.rst)
MAX_CONSTRAINT = {aid: f"constraint_{INDEX[aid]}_max_power_uw" for aid in ZONE}
ZONE_RANGE = "max_power_range_uw"  # the zone's limit-field width: the device's own ceiling when no constraint max fits
UNBOUNDED_W = 10_000  # sentinel: the device exposes no maximum at all, so the write's own range is the only check


def _service_active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _put(path, text):
    with open(path, "w") as f:
        f.write(text)


class CpuPowerPlugin(Plugin):
    name = "cpu-power"

    def __init__(self, root="/", service_active=_service_active):
        self.root = root
        self._service_active = service_active
        self._prior = {}  # memory copy of the saved prior values, watts by actuator id
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def _path(self, rel):
        return os.path.join(self.root, rel)

    def _limit_path(self, aid):
        return self._path(os.path.join(ZONE[aid], LIMIT[aid]))

    def _watts(self, aid):
        uw = _num(self._limit_path(aid))
        return None if uw is None else uw // 1_000_000

    def _rapl_w(self, zone, rel):
        uw = _num(self._path(os.path.join(zone, rel)))
        return None if uw is None else uw // 1_000_000

    def _bounds(self, aid):
        """(min, max) watts for aid, read from the device each call.
        min: constraint_N_min_power_uw when present, else 0.
        max: constraint_N_max_power_uw when present and at or above the limit the device had before boardctl wrote
        (the saved prior of a claim, else the live limit; each zone reads its own files): the file reads 55 W on a live 90 W PL1, so it is used
        only when it does not sit below the limit it bounds. The reference is the prior, not the live limit, so a
        write below the file's value cannot make the file the ceiling mid-claim. Else the zone's max_power_range_uw
        (the limit field's width: Intel RAPL PKG_POWER_LIMIT is a 15-bit power field in units of
        MSR_RAPL_POWER_UNIT, which powercap does not expose); else UNBOUNDED_W."""
        zone = ZONE[aid]
        lo = self._rapl_w(zone, MIN_CONSTRAINT[aid]) or 0
        ref = self._load().get(aid)
        if ref is None:
            ref = self._watts(aid)
        hi = self._rapl_w(zone, MAX_CONSTRAINT[aid])
        if hi is None or ref is None or hi < ref:
            hi = self._rapl_w(zone, ZONE_RANGE)
        return lo, UNBOUNDED_W if hi is None else hi

    def read(self):
        out = {aid: self._watts(aid) for aid in LIMIT}
        for key, rel in WINDOW.items():
            us = _num(self._path(os.path.join(RAPL, rel)))
            out[key] = None if us is None else us / 1_000_000
        return out

    def actuators(self):
        out = []
        for aid in LIMIT:
            if aid in MMIO_KEYS and not os.path.exists(self._limit_path(aid)):
                continue  # listed only when the device has the file
            lo, hi = self._bounds(aid)
            out.append(Actuator(aid, "W", lo, hi, "handback", untargeted="hold", below="pl2_w" if aid == "pl1_w" else ""))
        return out

    def floor(self, aid, readings):
        return None if readings.get(f"{self.name}/{aid}") is None else self._bounds(aid)[0]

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

    def prior(self, aid):
        return self._load().get(aid)  # the first prior saved; a claim keeps it across restarts

    def claim(self, aid):
        if self._service_active(OWNER):
            raise OwnerActive(f"{OWNER} is active; it owns the CPU power limits, so boardctl cannot claim {aid}")
        saved = self._load()  # an entry left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            current = self._watts(aid)
            if current is None:
                raise RuntimeError(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved
        self._claimed.add(aid)

    def write(self, aid, value):
        lo, hi = self._bounds(aid)
        if not lo <= value <= hi:
            raise RuntimeError(f"{value} W is outside {lo}-{hi} for {aid}")
        if aid in MMIO_KEYS:
            if self._watts(aid) != value:  # the core rewrites every claimed key each refresh_s: an unchanged value is no write
                self._set(aid, value, 0)
            return
        self._ordered(aid, value)

    def _set(self, aid, value, tolerance=1):
        _put(self._limit_path(aid), str(value * 1_000_000))
        back = self._watts(aid)
        if back is None or abs(back - value) > tolerance:
            raise RuntimeError(f"{aid} reads back {back} W after writing {value} W")

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current watts, first move the partner to value,
        so PL1 and PL2 lowered or raised in either order never fault."""
        pl1, pl2 = self._watts("pl1_w"), self._watts("pl2_w")
        if pl1 is None or pl2 is None:
            raise RuntimeError("cannot read PL1 and PL2; refusing to write")
        if aid == "pl1_w" and value > pl2:
            if "pl2_w" in self._claimed:
                self._set("pl2_w", value)
            else:
                value = pl2  # an unclaimed partner is never moved: the written key yields to it
        if aid == "pl2_w" and value < pl1:
            if "pl1_w" in self._claimed:
                self._set("pl1_w", value)
            else:
                value = pl1
        self._set(aid, value)

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        if aid in MMIO_KEYS:
            self._set(aid, self._prior[aid], 0)
        else:
            self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuPowerPlugin()
