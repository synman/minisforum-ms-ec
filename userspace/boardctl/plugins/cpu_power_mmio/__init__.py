"""boardctl cpu-power-mmio plugin: the package power limits through the MMIO mirror of Intel RAPL (intel-rapl-mmio:0).

Actuators: mmio_pl1_w, mmio_pl2_w and mmio_pl4_w (constraints 0, 1 and 2 of the zone, named long_term, short_term and
peak_power by the device), watts, handed back to firmware on fallback. An actuator is listed only when its limit file
exists. ultra-powerguard.service owns every limit, so a claim is refused while it runs.

A plugin of its own because a raise in any method faults the whole plugin and releases its other keys. These keys sit
beside the budget's pl1_w and pl2_w (the cpu-power plugin), so an MMIO write error must fail here alone. A device that
refuses a write or a release (an OSError), or reads back a value other than the one written, raises Refused: the core
journals it once and retries, never a fault. A claim that cannot read its prior raises Refused too.

The keys have no `below` pairing and join no budget group. Assumption, UNVERIFIED and to be checked live: the package
enforces the lower of the MSR and MMIO limits, so an MMIO key cannot lift power above the MSR limits the budget guard holds.

Bounds: min is constraint_N_min_power_uw read from the device on every call, else 0; max is UNBOUNDED_W, since no
powercap file states the limit field's range. max_power_range_uw does not bound a write: powercap.rst says
"max_power_range_uw (ro) Range of the above power value in micro-watts", and the "above power value" is power_uw, the
zone's power reading. constraint_N_max_power_uw ("Maximum allowed power in micro watts") is SHOWN, never enforced (the
board takes 90 W over a 55 W file): the readings <key>_constraint_max_w, None when absent or 0.
"""
import json
import logging
import os
import subprocess

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused, prior_goes_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.cpu_power_mmio")

ZONE = "sys/class/powercap/intel-rapl-mmio:0"
OWNER = "ultra-powerguard.service"
SAVED = "var/lib/boardctl/cpu-power-mmio-saved.json"  # StateDirectory: a restart keeps the first prior
# actuator -> its constraint index, whose names the device states (long_term, short_term, peak_power); the order is the
# powercap driver's, fixed across reboots.
INDEX = {"mmio_pl1_w": 0, "mmio_pl2_w": 1, "mmio_pl4_w": 2}
LIMIT = {aid: f"constraint_{i}_power_limit_uw" for aid, i in INDEX.items()}
MIN_CONSTRAINT = {aid: f"constraint_{i}_min_power_uw" for aid, i in INDEX.items()}
# constraint_N_max_power_uw: the device's stated maximum (kernel Documentation/power/powercap/powercap.rst); shown only
MAX_CONSTRAINT = {aid: f"constraint_{i}_max_power_uw" for aid, i in INDEX.items()}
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


class CpuPowerMmioPlugin(Plugin):
    name = "cpu-power-mmio"

    def __init__(self, root="/", service_active=_service_active):
        self.root = root
        self._service_active = service_active
        self._prior = {}  # memory copy of the saved prior values, watts by actuator id

    def _path(self, rel):
        return os.path.join(self.root, rel)

    def _limit_path(self, aid):
        return self._path(os.path.join(ZONE, LIMIT[aid]))

    def _zone_w(self, rel):
        uw = _num(self._path(os.path.join(ZONE, rel)))
        return None if uw is None else uw // 1_000_000

    def _watts(self, aid):
        return self._zone_w(LIMIT[aid])

    def _bounds(self, aid):
        return self._zone_w(MIN_CONSTRAINT[aid]) or 0, UNBOUNDED_W

    def read(self):
        out = {aid: self._watts(aid) for aid in LIMIT}
        for aid in LIMIT:
            out[f"{aid}_constraint_max_w"] = self._zone_w(MAX_CONSTRAINT[aid]) or None  # shown, never enforced
        return out

    def actuators(self):
        out = []
        for aid in LIMIT:
            if os.path.exists(self._limit_path(aid)):  # listed only when the device has the file
                lo, hi = self._bounds(aid)
                out.append(Actuator(aid, "W", lo, hi, "handback", untargeted="hold"))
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
                raise Refused(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved

    def write(self, aid, value):
        lo, hi = self._bounds(aid)
        if not lo <= value <= hi:
            raise RuntimeError(f"{value} W is outside {lo}-{hi} for {aid}")
        if self._watts(aid) != value:  # the core rewrites every claimed key each refresh_s: an unchanged value is no write
            self._set(aid, value)

    def _set(self, aid, value):
        prior = self._watts(aid)  # the reading just before the write
        try:
            _put(self._limit_path(aid), str(value * 1_000_000))
        except OSError as exc:
            raise Refused(f"{aid}: the device refused {value} W: {exc}") from exc
        back = self._watts(aid)
        if back != value:  # the device changed or clamped the value
            note = ""
            if prior_goes_back(prior, value, back, clamps=False):  # no third value: the prior goes back, a lowering never raises a key
                try:
                    _put(self._limit_path(aid), str(prior * 1_000_000))
                except OSError as exc:
                    log.debug("putting the prior back failed actuator=%s error=%s", aid, type(exc).__name__)
                    note = f"; putting {prior} W back failed: {exc}"
            raise Refused(f"{aid} reads back {back} W after writing {value} W{note}")

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        self._set(aid, self._prior[aid])
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuPowerMmioPlugin()
