"""boardctl thermal plugin: cooling-device states and writable trip points, read from sysfs.

Actuators: cdev_<type>_<ordinal>_state (a cooling device's cur_state, 0 to its max_state) and
<zone type>_trip<k>_mc (a trip temperature file the owner may write, in millidegrees Celsius). A cooling device
bound to a zone whose mode is enabled is also written by the kernel's thermal governor, so its claim is refused
with OwnerActive, also when a zone's binding or mode cannot be read. Trip points have no owner. All hand back to
the prior value on fallback. Ownership is checked at claim, at every write and at every release, since a zone's mode
can change at runtime: a bound device raises OwnerActive and nothing is written. A device refusal or a value the
device changed raises Refused. hwmon_ro stays read-only.
"""
import json
import logging
import os
import re
import stat

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused, prior_goes_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.thermal")

THERMAL = "sys/class/thermal"
SAVED = "var/lib/boardctl/thermal-saved.json"  # StateDirectory: a restart keeps the first prior
CDEV_DIR = re.compile(r"cooling_device(\d+)$")
ZONE_DIR = re.compile(r"thermal_zone(\d+)$")
TRIP_FILE = re.compile(r"trip_point_(\d+)_temp$")
CDEV_LINK = re.compile(r"cdev\d+$")
# trip_point_<k>_temp: "Unit: millidegree Celsius" (Linux Documentation/ABI/testing/sysfs-class-thermal,
# trip_point_Y_temp; fetched 2026-11-30). The ABI states no range, so the bound is a C int's width, the type the
# kernel's trip store parses into (drivers/thermal/thermal_sysfs.c trip_point_temp_store: kstrtoint, read 2026-11-30); cooling-device cur_state is
# "any integer numbers between 0 and max_state" (same document, cooling_deviceX/cur_state); a value the kernel driver does not take is refused by the device (Refused). The x86_pkg_temp driver
# (Linux drivers/thermal/intel/x86_pkg_temp_thermal.c, sys_set_trip_temp) takes THERMAL_TEMP_INVALID (-274000) as 0 and
# 0 as "disable the threshold", otherwise computes val = (tj_max - temp) / 1000 and refuses the write (-EINVAL) when
# val < 0 || val > 0x7f: outside tj_max - 127000 .. tj_max. The field width stays the bound; a prior of -274000 is
# written back as is, which the driver takes as 0 (disabled).
TRIP_MIN, TRIP_MAX = -2147483648, 2147483647


def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _num(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _put(path, text):
    with open(path, "w") as f:
        f.write(text)


def _slug(text):
    """Lowercase, each run of non-alphanumerics becomes one underscore, trimmed."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "unknown"


class ThermalPlugin(Plugin):
    name = "thermal"
    default_enabled = False

    def __init__(self, root="/"):
        self.root = root
        self._prior = {}  # memory copy of the saved prior values, by actuator id

    def _p(self, *parts):
        return os.path.join(self.root, THERMAL, *parts)

    def _numbered(self, pattern, strict=False):
        """Directory names matching pattern, by kernel number. A listing failure is [] unless strict, which raises."""
        try:
            names = os.listdir(self._p())
        except OSError as err:
            log.debug("thermal folder not listed error=%s", type(err).__name__)
            if strict:
                raise
            return []
        return [n for _, n in sorted((int(m.group(1)), n) for n, m in ((n, pattern.match(n)) for n in names) if m)]

    def _zones(self):
        """(directory, type or None when unreadable, key slug) per zone in kernel-number order. Only an order
        separates two zones of one type, so a repeated type slug gets _<n>, n counted from 0 by kernel number; a lone
        type keeps the bare slug."""
        zones = [(d, _text(self._p(d, "type"))) for d in self._numbered(ZONE_DIR)]
        slugs = [_slug(t or "") for _, t in zones]
        seen = {}
        out = []
        for (d, t), s in zip(zones, slugs):
            n = seen.get(s, 0)
            seen[s] = n + 1
            out.append((d, t, f"{s}_{n}" if slugs.count(s) > 1 else s))
        return out

    def _table(self):
        """Live table: id -> (file, low, high, cooling device directory or None)."""
        table = {}
        ordinal = {}
        cdevs = [(d, _text(self._p(d, "type"))) for d in self._numbered(CDEV_DIR)]
        if any(kind is None for _, kind in cdevs):
            cdevs = []  # a device of unknown type could shift every rank of its type: no key is stable, none is listed
        for d, kind in cdevs:
            # No sysfs file names a cooling device's rank among its type: only the kernel number orders them, so the
            # ordinal is the 0-based rank by kernel number (numeric, not by name) among devices of the same type.
            slug = _slug(kind)
            n = ordinal.get(slug, 0)
            ordinal[slug] = n + 1
            top = _num(self._p(d, "max_state"))
            if top is None or top < 0 or _num(self._p(d, "cur_state")) is None:
                continue
            table[f"cdev_{slug}_{n}_state"] = (self._p(d, "cur_state"), 0, top, d)
        zones = self._zones()
        if any(kind is None for _, kind, _ in zones):
            zones = []  # a zone of unknown type could be the twin of another: no trip key is stable, none is listed
        for d, _, slug in zones:
            try:
                names = os.listdir(self._p(d))
            except OSError as err:
                log.debug("cooling device not listed error=%s", type(err).__name__)
                continue
            for k, name in sorted((int(m.group(1)), n) for n, m in ((n, TRIP_FILE.match(n)) for n in names) if m):
                try:
                    writable = os.stat(self._p(d, name)).st_mode & stat.S_IWUSR
                except OSError as err:
                    log.debug("trip file has no stat error=%s", type(err).__name__)
                    continue
                if writable:
                    table[f"{slug}_trip{k}_mc"] = (self._p(d, name), TRIP_MIN, TRIP_MAX, None)
        return table

    def _entry(self, aid):
        entry = self._table().get(aid)
        if entry is None:
            raise KeyError(f"no thermal actuator {aid}")
        return entry

    def actuators(self):
        return [Actuator(aid, "state" if cdev else "mC", low, high, "handback", untargeted="hold")
                for aid, (_, low, high, cdev) in sorted(self._table().items())]

    def read(self):
        return {aid: _num(path) for aid, (path, _, _, _) in self._table().items()}

    def _check_owner(self, cdev):
        """Raise OwnerActive unless every zone is known not to be a live writer of this cooling device. Any zone whose
        binding or mode cannot be read is indeterminate, never allowed: a zone binding it must read mode disabled."""
        target = os.path.realpath(self._p(cdev))
        try:
            zones = self._numbered(ZONE_DIR, strict=True)
        except OSError as exc:
            raise OwnerActive(f"cannot list {THERMAL} ({exc.strerror}): whether a zone owns {cdev} is unknown")
        for d in zones:
            kind = _text(self._p(d, "type"))
            name = f"{d} ({kind})" if kind else d
            try:
                links = [n for n in os.listdir(self._p(d)) if CDEV_LINK.match(n)]
            except OSError as exc:
                raise OwnerActive(f"{name}: cannot list its directory ({exc.strerror}): whether it binds {cdev} is unknown")
            bound = False
            for n in links:
                try:
                    os.readlink(self._p(d, n))
                except OSError as exc:
                    raise OwnerActive(f"{name}: {n} cannot be read as a link ({exc.strerror}): whether it binds {cdev} is unknown")
                bound = bound or os.path.realpath(self._p(d, n)) == target
            mode = _text(self._p(d, "mode")) if bound else "disabled"
            if mode != "disabled":
                raise OwnerActive(f"{cdev} is bound to {name}, whose mode "
                                  f"{'cannot be read' if mode is None else 'reads ' + mode}: the kernel governor may write it")

    def _load(self):
        try:
            with open(os.path.join(self.root, SAVED)) as f:
                doc = json.load(f)
        except FileNotFoundError:
            log.debug("no saved priors")
            return {}
        saved, stale = _checked(self.root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = os.path.join(self.root, SAVED)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self.root, saved), f)
        os.replace(tmp, path)

    def claim(self, aid):
        path, _, _, cdev = self._entry(aid)
        if cdev is not None:
            self._check_owner(cdev)
        saved = self._load()  # an entry left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            current = _num(path)
            if current is None:
                raise RuntimeError(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved

    def _set(self, aid, path, value):
        """Write value unless the file already holds it, then read it back. The device refusing the write, or
        reading back another value, is Refused."""
        prior = _num(path)
        if prior == value:
            return
        try:
            _put(path, str(value))
        except OSError as exc:
            raise Refused(f"{aid}: the device refused {value} ({exc.strerror or exc})") from exc
        back = _num(path)
        if back != value:
            note = ""
            # thermal_sysfs.c cur_state_store refuses a state above max_state (-EINVAL), and trip_point_temp_store refuses or
            # passes to set_trip_temp (x86_pkg_temp_thermal.c sys_set_trip_temp: -EINVAL outside 0..0x7f below Tjmax); none
            # clamps (read 2026-11-30), so a bad readback is a third value: the
            # prior goes back, a lowering never raises
            if prior_goes_back(prior, value, back, clamps=False):
                try:
                    _put(path, str(prior))
                except OSError as exc:
                    log.debug("putting the prior back failed path=%s error=%s", path, type(exc).__name__)
                    note = f"; putting {prior} back failed: {exc}"
            raise Refused(f"{aid} reads back {back} after writing {value}{note}")

    def write(self, aid, value):
        path, low, high, cdev = self._entry(aid)
        if cdev is not None:
            self._check_owner(cdev)  # a zone's mode can change at runtime: ownership is judged at every write
        if not low <= value <= high:
            raise RuntimeError(f"{value} is outside {low}-{high} for {aid}")
        self._set(aid, path, value)

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        path, _, _, cdev = self._entry(aid)
        if cdev is not None:
            self._check_owner(cdev)  # the same OwnerActive as a claim: the core retries the release
        self._set(aid, path, self._prior[aid])
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = ThermalPlugin()
