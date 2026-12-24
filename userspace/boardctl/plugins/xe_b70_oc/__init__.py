"""boardctl xe_b70_oc plugin: the Arc B70 overclock files of the patched xe driver (tile0/gt0/oc), in a plugin of their own.

Actuators, listed only when their file exists and their bounds are known:
  mem_speed_mbps   tile0/gt0/oc/mem_speed, 14000..21500 Mbps.
  temp_limit_c     tile0/gt0/oc/temp_limit, 60..100 C.
  vf<idx>_mv       one per line of tile0/gt0/oc/vf_curve, 400..1200 mV; a write sends only the one line "<idx> <mv>".
A plugin of its own because a raise in any method faults the whole plugin and releases its other keys, and these files
answer ordinary errors (EPROTO when nothing is staged, a PCODE -71). A device that refuses a write (an OSError), an OC read
that fails during a claim or a write (any errno), or a readback that differs (the device changed or clamped the value) raises
Refused: the core journals it once and retries, never a fault. A claim that cannot read its prior raises Refused too.
The GT window, the power cap and the power profiles stay in xe-b70-power, which these errors cannot fault.
A bad readback is never written back here: these writes are PCODE commits on a card a commit once wedged.

Source facts. The cited source is /data/b70-oot/src as built on the board (xe_gt_oc.c; the lines named below are that
file's). The loaded module is /data/b70-oot/xe-preferred/xe.ko, which is NOT proven to be that build.
  temp_limit_show returns 100 when its PCODE read fails (lines 245-249), so a readback of 100 proves nothing.
  temp_limit_store ignores its commit result (line 271), so a store that returned success may not have taken effect.
OC read rule (state, not a refusal): mem_speed, temp_limit and vf_curve are read ONLY at the first use after the oc
directory exists (the first actuators() or read()), at claim, after each write (the readback) and at release; every other
read() returns the cached values, and a write equal to the cache does nothing. Each OC read and write is a PCODE mailbox
transaction on a card that may be running inference, so the refresh_s rewrite of a claimed key must not become a read.
Load retry: boardctl may start before b70-preferred.service inserts the patched xe, so the oc directory can be absent at
first use. While it is absent actuators() lists no OC key and the load runs again on the next call; it is marked loaded
only once the directory exists and the curve read has succeeded (a curve that parses no point is a failed read). A failed curve read is retried no sooner than LOAD_RETRY_S
(30 s, the core's retry spacing for an empty actuator table) on the plugin's clock, so a curve that never answers costs one read
per 30 s, not one per tick; a file already cached is not read again.
Cost of a vf point. One store of one point is one driver call that reads the whole curve (one PCODE read per point), then
begins, writes every point and ends (xe_gt_oc.c lines 144-182); our readback then reads the whole curve again. So a write
of one point costs about two curve reads and N+2 PCODE writes for N points. A claim or release of a vf key reads the curve
only when the cache is older than CURVE_TTL_S (1 s), so claims and releases of many vf keys share one curve read; every
write's readback re-reads the curve and refreshes the cache. A point changed by another writer within that second is not seen.
Ownership: none. b70-preferred.service is a boot oneshot and does not block a claim.
"""
import glob
import json
import logging
import os
import re
import time

from userspace.boardctl.plugin import Actuator, Plugin, Refused
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.xe_b70_oc")

PCI_NAME = "0000:89:00.0"
CURVE_TTL_S = 1.0
LOAD_RETRY_S = 30.0  # after a failed load the next attempt waits this long
# Bounds of the OC files, from the patched xe driver's xe_gt_oc.c as built on the board (lines of that file):
OC_BOUNDS = {
    "mem_speed_mbps": (14000, 21500),  # OC_MEM_MIN_MBPS / OC_MEM_MAX_MBPS, lines 75-76; the store refuses outside, 217-218
    "temp_limit_c": (60, 100),  # OC_TEMP_MIN_C / OC_TEMP_MAX_C, lines 86-87; the store refuses outside, 263-264
}
VF_BOUNDS = (400, 1200)  # OC_VMIN_MV / OC_VMAX_MV, lines 61-62; the store clamps each point into it, 159-160
OC_FILE = {"mem_speed_mbps": "mem_speed", "temp_limit_c": "temp_limit"}
OC_UNITS = {"mem_speed_mbps": "Mbps", "temp_limit_c": "C"}
VF_KEY = re.compile(r"vf(\d+)_mv")
SAVED = os.path.join("var", "lib", "boardctl", "xe-b70-oc-saved.json")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _num(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _write_file(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def _device(root):
    """Real path of the card whose device is 0000:89:00.0, or None."""
    for link in sorted(glob.glob(os.path.join(root, "sys", "class", "drm", "card*", "device"))):
        dev = os.path.realpath(link)
        if os.path.basename(dev) == PCI_NAME:
            return dev
    return None


class XeB70OcPlugin(Plugin):
    name = "xe-b70-oc"
    default_enabled = False

    def __init__(self, root="/", clock=time.monotonic):
        self.root = root
        self._clock = clock
        self._saved = {}
        self._oc = {}  # cached OC values by key; refreshed only where the module docstring says
        self._oc_loaded = False
        self._curve_at = None  # clock time of the last curve read
        self._load_failed_at = None  # clock time of the last failed load

    def _oc_dir(self):
        dev = _device(self.root)
        return None if dev is None else os.path.join(dev, "tile0", "gt0", "oc")

    def _bounds(self, aid):
        if aid in OC_BOUNDS:
            oc = self._oc_dir()
            return OC_BOUNDS[aid] if oc is not None and os.path.isfile(os.path.join(oc, OC_FILE[aid])) else None
        return VF_BOUNDS if aid in self._oc else None

    def _oc_refresh(self, aid, fresh=True):
        """Read the OC file behind aid (one PCODE transaction) into the cache; for a vf key the whole curve, and with
        fresh=False only when the cached curve is older than CURVE_TTL_S. Returns False when the device could not be
        read; a failed read leaves the cache as it was, so a retry after the device answers again finds the key claimable."""
        oc = self._oc_dir()
        if oc is None:
            return False
        if aid in OC_FILE:
            value = _num(os.path.join(oc, OC_FILE[aid]))
            if value is not None:
                self._oc[aid] = value
            return value is not None
        now = self._clock()
        if not fresh and self._curve_at is not None and now - self._curve_at < CURVE_TTL_S:
            return True
        text = _read(os.path.join(oc, "vf_curve"))
        if text is None:
            return False
        points = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                points[f"vf{int(parts[0])}_mv"] = int(parts[1])
        if not points:
            return False  # an empty or unparsable curve is a failed read: the cache stays as it was
        self._curve_at = now
        for key in [k for k in self._oc if VF_KEY.fullmatch(k)]:
            self._oc[key] = None  # a point the re-read does not list is unreadable now
        self._oc.update(points)
        return True

    def _oc_load(self):
        oc = self._oc_dir()
        if self._oc_loaded or oc is None or not os.path.isdir(oc):
            return  # the directory is absent: not loaded, so the next call tries again
        now = self._clock()
        if self._load_failed_at is not None and now - self._load_failed_at < LOAD_RETRY_S:
            return
        for aid in OC_FILE:
            if aid not in self._oc:  # read once: a retry after a failed curve read does not repeat these PCODE reads
                self._oc_refresh(aid)
        self._oc_loaded = self._oc_refresh("vf0_mv")  # loaded only once the curve read has succeeded
        self._load_failed_at = None if self._oc_loaded else now

    def _keys(self):
        return list(OC_FILE) + sorted((k for k in self._oc if VF_KEY.fullmatch(k)), key=lambda k: int(VF_KEY.fullmatch(k).group(1)))

    def actuators(self):
        self._oc_load()
        out = []
        for aid in self._keys():
            bounds = self._bounds(aid)
            if bounds is not None:
                out.append(Actuator(aid, OC_UNITS.get(aid, "mV"), bounds[0], bounds[1], "handback", untargeted="hold"))
        return out

    def read(self):
        self._oc_load()
        return {aid: self._oc.get(aid) for aid in self._keys()}

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        return None if bounds is None else bounds[0]

    def claim(self, aid):
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if not self._oc_refresh(aid, fresh=False):
            raise Refused(f"cannot read the current value of {aid}")
        if aid not in saved:
            prior = self._oc.get(aid)
            if prior is None:
                raise Refused(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)

    def write(self, aid, value):
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"{aid} is not present on the xe device")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) \
                or not bounds[0] <= value <= bounds[1]:
            raise ValueError(f"{aid} value {value!r} is outside {bounds[0]}..{bounds[1]}")
        self._put_oc(aid, int(value))

    def _put_oc(self, aid, value):
        """Write one OC value; a value equal to the cache writes nothing; the readback (a re-read) must equal it."""
        if self._oc.get(aid) == value:
            return
        oc = self._oc_dir()
        if oc is None:
            raise Refused("no xe device at 0000:89:00.0")
        try:
            if aid in OC_FILE:
                _write_file(os.path.join(oc, OC_FILE[aid]), value)
            else:
                _write_file(os.path.join(oc, "vf_curve"), f"{VF_KEY.fullmatch(aid).group(1)} {value}\n")  # lines 144-164
        except OSError as exc:
            raise Refused(f"{aid}: the device refused {value}: {exc}") from exc
        got = self._oc.get(aid) if self._oc_refresh(aid) else None
        if got != value:  # the device changed or clamped the value, or the readback failed
            raise Refused(f"{aid} read back {got} after writing {value}")

    def release(self, aid):
        if aid not in self._saved:
            raise RuntimeError(f"no saved value for {aid}")
        if not self._oc_refresh(aid, fresh=False):  # a release reads the device, then writes the prior only when it differs
            raise Refused(f"cannot read the current value of {aid}")
        self._put_oc(aid, self._saved[aid])  # the prior was the device's own value: no range check on the way back
        del self._saved[aid]
        self._store(self._saved)

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                doc = json.load(f)
        except FileNotFoundError:
            log.debug("no saved priors")
            return {}
        saved, stale = _checked(self.root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self.root, saved), f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = XeB70OcPlugin()
