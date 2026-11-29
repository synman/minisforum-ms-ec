"""boardctl igpu plugin: the Intel iGPU's GT frequency window and boost through the i915 card's sysfs files.

Actuators: rps_min_mhz, rps_max_mhz and rps_boost_mhz, each bounded by rps_RPn_freq_mhz to rps_RP0_freq_mhz read live,
with min never above max. The iGPU is the card that has gt/gt0 and whose device is not 0000:89:00.0 (the B70).
No service owns these, so claim never refuses. Floor is RPn. Claim saves prior values in memory and in
var/lib/boardctl/igpu-saved.json (StateDirectory: a restart keeps the first prior); release writes them back.
A pair partner is moved only when it is claimed; an unclaimed partner is never moved, and the written key yields to it.
"""
import glob
import json
import os

from userspace.boardctl.plugin import Actuator, Plugin

B70_PCI = "0000:89:00.0"
FILES = {"rps_min_mhz": "rps_min_freq_mhz", "rps_max_mhz": "rps_max_freq_mhz", "rps_boost_mhz": "rps_boost_freq_mhz"}
PARTNER = {"rps_min_mhz": "rps_max_mhz", "rps_max_mhz": "rps_min_mhz"}
GT_STEP_MHZ = 50
SAVED = os.path.join("var", "lib", "boardctl", "igpu-saved.json")


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_file(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def _gt(root):
    """gt/gt0 of the iGPU card, or None."""
    for card in sorted(glob.glob(os.path.join(root, "sys", "class", "drm", "card[0-9]*"))):
        gt = os.path.join(card, "gt", "gt0")
        device = os.path.realpath(os.path.join(card, "device"))
        if os.path.isdir(gt) and os.path.basename(device) != B70_PCI:
            return gt
    return None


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

class IgpuPlugin(Plugin):
    name = "igpu"
    default_enabled = False

    def __init__(self, root="/"):
        self.root = root
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def _file(self, aid):
        gt = _gt(self.root)
        return None if gt is None else os.path.join(gt, FILES[aid])

    def _value(self, aid):
        path = self._file(aid)
        return None if path is None else _num(path)

    def _bounds(self):
        gt = _gt(self.root)
        if gt is None:
            return None
        lo, hi = _num(os.path.join(gt, "rps_RPn_freq_mhz")), _num(os.path.join(gt, "rps_RP0_freq_mhz"))
        return None if lo is None or hi is None else (lo, hi)

    def actuators(self):
        bounds = self._bounds()
        if bounds is None:
            return []
        return [Actuator(aid, "MHz", bounds[0], bounds[1], "handback", untargeted="hold",
                         below="rps_max_mhz" if aid == "rps_min_mhz" else "") for aid in FILES]

    def read(self):
        out = {aid: self._value(aid) for aid in FILES}
        gt = _gt(self.root)
        out["act_freq_mhz"] = None if gt is None else _num(os.path.join(gt, "act_freq_mhz"))
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds()
        return None if bounds is None else bounds[0]

    def claim(self, aid):
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            prior = self._value(aid)
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)
        self._claimed.add(aid)

    def write(self, aid, value):
        self._ordered(aid, value)

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner = PARTNER.get(aid)
        now = None if partner is None else self._value(partner)
        if now is not None and ((aid == "rps_min_mhz" and value > now) or (aid == "rps_max_mhz" and value < now)):
            if partner in self._claimed:
                self._put(partner, value)
            else:
                value = now  # an unclaimed partner is never moved: the written key yields to it
        self._put(aid, value)

    def _put(self, aid, value):
        path = self._file(aid)
        if path is None:
            raise RuntimeError("no iGPU card with gt/gt0 outside the B70")
        _write_file(path, value)
        got = self._value(aid)
        if got is None or abs(got - value) > GT_STEP_MHZ:
            raise RuntimeError(f"{aid} read back {got} after writing {value}")

    def release(self, aid):
        if aid not in self._saved:
            raise RuntimeError(f"no saved value for {aid}")
        self._ordered(aid, self._saved[aid])
        self._claimed.discard(aid)
        del self._saved[aid]
        self._store(self._saved)

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                doc = json.load(f)
        except FileNotFoundError:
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


PLUGIN = IgpuPlugin()
