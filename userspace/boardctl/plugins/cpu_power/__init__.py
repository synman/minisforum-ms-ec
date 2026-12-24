"""boardctl cpu-power plugin: the package power limits PL1 and PL2 through Intel RAPL sysfs (the MSR zone intel-rapl:0).

Actuators: pl1_w and pl2_w, watts, handed back to firmware on fallback. Each bound is read from the device on every call
(see _bounds). ultra-powerguard.service owns every limit here, so a claim is refused while it runs: there is never a
second writer. The MMIO mirror of these limits is the cpu-power-mmio plugin, so an MMIO write error cannot fault these
two budget keys.

constraint_N_max_power_uw is SHOWN, never enforced: the board takes PL1 90 W over a 55 W constraint_0_max_power_uw, so that
file is not the device's ceiling. It is reported as the readings pl1_w_constraint_max_w and pl2_w_constraint_max_w (None
when the file is absent or reads 0). powercap.rst: "constraint_X_max_power_uw(ro) Maximum allowed power in micro watts."
The max bound is UNBOUNDED_W, and max_power_range_uw does not bound a write (it ranges the zone's power reading).
"""
import json
import logging
import os
import subprocess

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused, near, prior_goes_back, rolled_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.cpu_power")

RAPL = "sys/class/powercap/intel-rapl:0"
OWNER = "ultra-powerguard.service"
SAVED = "var/lib/boardctl/cpu-power-saved.json"  # StateDirectory: a restart keeps the first prior
INDEX = {"pl1_w": 0, "pl2_w": 1}  # the constraint index, whose names the device states (long_term, short_term)
LIMIT = {aid: f"constraint_{INDEX[aid]}_power_limit_uw" for aid in INDEX}
WINDOW = {"pl1_window_s": "constraint_0_time_window_us", "pl2_window_s": "constraint_1_time_window_us"}
MIN_CONSTRAINT = {aid: f"constraint_{INDEX[aid]}_min_power_uw" for aid in INDEX}
# constraint_N_max_power_uw: the device's stated maximum for the constraint (kernel Documentation/power/powercap/powercap.rst); shown only
MAX_CONSTRAINT = {aid: f"constraint_{INDEX[aid]}_max_power_uw" for aid in INDEX}
# The max bound is UNBOUNDED_W: no powercap file states the range of the limit field. max_power_range_uw is not one: powercap.rst
# says "max_power_range_uw (ro) Range of the above power value in micro-watts", and the "above power value" is power_uw,
# the zone's power READING, so it bounds a measurement, never a limit. The write's own range is the only check.
# The field does have a width: drivers/powercap/intel_rapl_common.c rapl_write_data_raw does
# "bits = value / power_unit; bits <<= shift; bits &= mask;", so a limit past the field is silently masked (never clamped: a wrapped value can land between the prior and the request): at the usual
# 1/8 W unit the 15-bit PL1/PL2 field holds up to about 4095 W, and 4096 W is stored as 0 W. The unit lives in MSR 0x606,
# unreadable here (no msr module), so the max bound stays UNBOUNDED_W and _set puts the prior back after a bad readback.
UNBOUNDED_W = 10_000


SERVICE_TIMEOUT_S = 5  # a hung systemctl must not hold the daemon tick


def _service_active(unit):
    log.debug("systemctl is-active unit=%s", unit)
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=SERVICE_TIMEOUT_S).returncode == 0
    except subprocess.TimeoutExpired:
        log.debug("systemctl timed out, the owner counts as active unit=%s", unit)
        return True  # fail closed: an owner that cannot be ruled out counts as active


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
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
        return self._path(os.path.join(RAPL, LIMIT[aid]))

    def _watts(self, aid):
        uw = _num(self._limit_path(aid))
        return None if uw is None else uw // 1_000_000

    def _zone_w(self, rel):
        uw = _num(self._path(os.path.join(RAPL, rel)))
        return None if uw is None else uw // 1_000_000

    def _bounds(self, aid):
        """(min, max) watts for aid, read from the device each call.
        min: constraint_N_min_power_uw when present, else 0.
        max: UNBOUNDED_W always; max_power_range_uw ranges the power reading, and constraint_N_max_power_uw is shown only."""
        return self._zone_w(MIN_CONSTRAINT[aid]) or 0, UNBOUNDED_W

    def read(self):
        out = {aid: self._watts(aid) for aid in LIMIT}
        for aid in LIMIT:
            out[f"{aid}_constraint_max_w"] = self._zone_w(MAX_CONSTRAINT[aid]) or None  # shown, never enforced
        for key, rel in WINDOW.items():
            us = _num(self._path(os.path.join(RAPL, rel)))
            out[key] = None if us is None else us / 1_000_000
        return out

    def actuators(self):
        out = []
        for aid in LIMIT:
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
            log.debug("no saved priors")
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
        self._ordered(aid, value)

    def _set(self, aid, value):
        prior = self._watts(aid)  # the reading just before the write
        _put(self._limit_path(aid), str(value * 1_000_000))
        back = self._watts(aid)
        if back is None or abs(back - value) > 1:
            note = ""
            if prior_goes_back(prior, value, back, clamps=False):  # no third value: the prior goes back, a lowering never raises a key
                try:
                    _put(self._limit_path(aid), str(prior * 1_000_000))
                except OSError as exc:
                    log.debug("putting the prior back failed actuator=%s error=%s", aid, type(exc).__name__)
                    note = f"; putting {prior} W back failed: {exc}"
            raise Refused(f"{aid} reads back {back} W after writing {value} W{note}")

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current watts, first move the partner to value,
        so PL1 and PL2 lowered or raised in either order never fault."""
        pl1, pl2 = self._watts("pl1_w"), self._watts("pl2_w")
        if pl1 is None or pl2 is None:
            raise RuntimeError("cannot read PL1 and PL2; refusing to write")
        undo = None  # when the key's own write fails after a raised partner, the partner goes back (never a lowered one)
        if aid == "pl1_w" and value > pl2:
            if "pl2_w" in self._claimed:
                self._set("pl2_w", value)
                undo = lambda: self._set("pl2_w", pl2)
            else:
                value = pl2  # an unclaimed partner is never moved: the written key yields to it
        if aid == "pl2_w" and value < pl1:
            if "pl1_w" in self._claimed:
                self._set("pl1_w", value)  # a lowering of PL1: never put back up
            else:
                value = pl1
        rolled_back(lambda: self._set(aid, value), undo, near(lambda: self._watts(aid), pl1 if aid == "pl1_w" else pl2, 0))

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuPowerPlugin()
