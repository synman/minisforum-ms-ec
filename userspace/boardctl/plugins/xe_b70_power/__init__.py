"""boardctl xe_b70_power plugin: the Arc B70 GT clock window and power cap through the patched xe driver's sysfs and hwmon files.

Actuators: gt_min_mhz and gt_max_mhz (bounds rpn_freq to rp0_freq, read live; min never above max) and power_cap_w
(the device's minimum cap to power1_crit, both read live). Floor is the hardware minimum. No service owns these, so claim never refuses.
Claim saves the prior values in memory and in var/lib/boardctl/xe-b70-power-saved.json (StateDirectory, so a restart
keeps the first prior); release writes them back. A pair partner is moved only when it is claimed; an unclaimed partner
is never moved, and the written key yields to it.
The fan (pwm*) belongs to the xe_b70 plugin and is never opened here.

Further actuators, listed only when their file exists and their bounds are known:
  gt<N>_power_profile  ENUM, one per tile0/gt<N>/freq0/power_profile (N from the directory name). The file reads
                       "[base]    power_saving": the bracketed name is current, the options are the tokens in file order.
                       Unit "enum:" + options, min 0, max len - 1, the value is the index; the saved prior is the NAME.
  mem_speed_mbps       tile0/gt0/oc/mem_speed, 14000..21500 Mbps.
  temp_limit_c         tile0/gt0/oc/temp_limit, 60..100 C.
  vf<idx>_mv           one per line of tile0/gt0/oc/vf_curve, 400..1200 mV; a write sends only the one line "<idx> <mv>".
OC read rule (state, not a refusal): mem_speed, temp_limit and vf_curve are read ONLY at the first use after start (the
first actuators() or read()), at claim, after each write (the readback) and at release; every other read() returns the
cached values, and a write equal to the cache does nothing. Each OC read and write is a PCODE mailbox transaction on a
card that may be running inference, so the refresh_s rewrite of a claimed key must not become a read.
Ownership: none. b70-preferred.service is a boot oneshot and does not block a claim.
A claim of mem_speed when the device reads nothing (EPROTO until a value is staged) raises: there is no prior to save.
"""
import glob
import json
import os
import re

from userspace.boardctl.plugin import Actuator, Plugin
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

PCI_NAME = "0000:89:00.0"
UNITS = {"gt_min_mhz": "MHz", "gt_max_mhz": "MHz", "power_cap_w": "W"}
GT_FILE = {"gt_min_mhz": "min_freq", "gt_max_mhz": "max_freq"}
PARTNER = {"gt_min_mhz": "gt_max_mhz", "gt_max_mhz": "gt_min_mhz"}
GT_STEP_MHZ = 50
POWER_STEP_W = 1
# Bounds of the OC files, from the patched xe driver's xe_gt_oc.c as built on the board (lines of that file):
OC_BOUNDS = {
    "mem_speed_mbps": (14000, 21500),  # OC_MEM_MIN_MBPS / OC_MEM_MAX_MBPS, lines 75-76; the store refuses outside, 217-218
    "temp_limit_c": (60, 100),  # OC_TEMP_MIN_C / OC_TEMP_MAX_C, lines 86-87; the store refuses outside, 263-264
}
VF_BOUNDS = (400, 1200)  # OC_VMIN_MV / OC_VMAX_MV, lines 61-62; the store clamps each point into it, 159-160
OC_FILE = {"mem_speed_mbps": "mem_speed", "temp_limit_c": "temp_limit"}
OC_UNITS = {"mem_speed_mbps": "Mbps", "temp_limit_c": "C"}
PROFILE_KEY = re.compile(r"gt(\d+)_power_profile")
VF_KEY = re.compile(r"vf(\d+)_mv")
SAVED = os.path.join("var", "lib", "boardctl", "xe-b70-power-saved.json")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _num(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError):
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


class XeB70PowerPlugin(Plugin):
    name = "xe-b70-power"
    default_enabled = False

    def __init__(self, root="/"):
        self.root = root
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved
        self._oc = {}  # cached OC values by key; refreshed only where the module docstring says
        self._oc_loaded = False

    def _gt(self):
        dev = _device(self.root)
        return None if dev is None else os.path.join(dev, "tile0", "gt0", "freq0")

    def _hwmon(self):
        dev = _device(self.root)
        if dev is None:
            return None
        for d in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*"))):
            if _read(os.path.join(d, "name")) == "xe":
                return d
        return None

    def _file(self, aid):
        """The sysfs file an actuator reads and writes, or None when the B70 is absent."""
        if aid == "power_cap_w":
            hw = self._hwmon()
            return None if hw is None else os.path.join(hw, "power1_cap")
        gt = self._gt()
        return None if gt is None else os.path.join(gt, GT_FILE[aid])

    def _cap_min(self, hw):
        """The device's minimum power cap in W: power1_cap_min, else power1_min, else 0 when neither is exposed."""
        for name in ("power1_cap_min", "power1_min"):
            uw = _num(os.path.join(hw, name))
            if uw is not None:
                return uw // 1000000
        return 0

    def _bounds(self, aid):
        kind = self._kind(aid)
        if kind == "profile":
            parsed = self._profile(aid)
            return None if parsed is None or not parsed[0] else (0, len(parsed[0]) - 1)
        if kind == "oc":
            if aid in OC_BOUNDS:
                oc = self._oc_dir()
                return OC_BOUNDS[aid] if oc is not None and os.path.isfile(os.path.join(oc, OC_FILE[aid])) else None
            return VF_BOUNDS if aid in self._oc else None
        if aid == "power_cap_w":
            hw = self._hwmon()
            crit = None if hw is None else _num(os.path.join(hw, "power1_crit"))
            return None if crit is None else (self._cap_min(hw), crit // 1000000)
        gt = self._gt()
        if gt is None:
            return None
        lo, hi = _num(os.path.join(gt, "rpn_freq")), _num(os.path.join(gt, "rp0_freq"))
        return None if lo is None or hi is None else (lo, hi)

    def _value(self, aid):
        kind = self._kind(aid)
        if kind == "profile":
            parsed = self._profile(aid)
            return None if parsed is None or parsed[1] not in parsed[0] else parsed[0].index(parsed[1])
        if kind == "oc":
            return self._oc.get(aid)
        path = self._file(aid)
        raw = None if path is None else _num(path)
        if raw is None:
            return None
        return raw // 1000000 if aid == "power_cap_w" else raw

    @staticmethod
    def _kind(aid):
        if PROFILE_KEY.fullmatch(aid):
            return "profile"
        return "oc" if aid in OC_FILE or VF_KEY.fullmatch(aid) else "gt"

    def _oc_dir(self):
        dev = _device(self.root)
        return None if dev is None else os.path.join(dev, "tile0", "gt0", "oc")

    def _profile_path(self, aid):
        dev = _device(self.root)
        m = PROFILE_KEY.fullmatch(aid)
        return None if dev is None or m is None else os.path.join(dev, "tile0", f"gt{m.group(1)}", "freq0", "power_profile")

    def _profile(self, aid):
        """(options in file order, current name or None) of a power_profile file, or None when it is unreadable."""
        path = self._profile_path(aid)
        text = None if path is None else _read(path)
        if text is None:
            return None
        tokens = text.split()
        names = [t.strip("[]") for t in tokens if t.strip("[]")]
        current = [t.strip("[]") for t in tokens if t.startswith("[") and t.endswith("]")]
        return names, (current[0] if current else None)

    def _profile_keys(self):
        """gt<N>_power_profile for every tile0/gt<N>/freq0/power_profile file, N from the directory name."""
        dev = _device(self.root)
        if dev is None:
            return []
        keys = []
        for path in glob.glob(os.path.join(dev, "tile0", "gt*", "freq0", "power_profile")):
            m = re.fullmatch(r"gt(\d+)", os.path.basename(os.path.dirname(os.path.dirname(path))))
            if m:
                keys.append(f"gt{int(m.group(1))}_power_profile")
        return sorted(keys, key=lambda k: int(PROFILE_KEY.fullmatch(k).group(1)))

    def _oc_refresh(self, aid):
        """Read the OC file behind aid (one PCODE transaction) into the cache; the whole curve for a vf key."""
        oc = self._oc_dir()
        if oc is None:
            return
        if aid in OC_FILE:
            self._oc[aid] = _num(os.path.join(oc, OC_FILE[aid]))
            return
        text = _read(os.path.join(oc, "vf_curve"))
        for key in [k for k in self._oc if VF_KEY.fullmatch(k)]:
            self._oc[key] = None  # a point the re-read does not list is unreadable now
        for line in (text or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                self._oc[f"vf{int(parts[0])}_mv"] = int(parts[1])

    def _oc_load(self):
        if self._oc_loaded:
            return
        self._oc_loaded = True
        for aid in OC_FILE:
            self._oc_refresh(aid)
        self._oc_refresh("vf0_mv")

    def actuators(self):
        self._oc_load()
        out = []
        for aid in self._profile_keys() + list(OC_FILE) + sorted((k for k in self._oc if VF_KEY.fullmatch(k)),
                                                                  key=lambda k: int(VF_KEY.fullmatch(k).group(1))):
            bounds = self._bounds(aid)
            if bounds is None:
                continue
            if self._kind(aid) == "profile":
                unit = "enum:" + ",".join(self._profile(aid)[0])
            else:
                unit = OC_UNITS.get(aid, "mV")
            out.append(Actuator(aid, unit, bounds[0], bounds[1], "handback", untargeted="hold"))
        for aid, unit in UNITS.items():
            bounds = self._bounds(aid)
            if bounds is not None:
                out.append(Actuator(aid, unit, bounds[0], bounds[1], "handback", untargeted="hold",
                                    below="gt_max_mhz" if aid == "gt_min_mhz" else ""))
        return out

    def read(self):
        out = {aid: self._value(aid) for aid in UNITS}
        gt = self._gt()
        out["gt_act_mhz"] = None if gt is None else _num(os.path.join(gt, "act_freq"))
        out["gt_cur_mhz"] = None if gt is None else _num(os.path.join(gt, "cur_freq"))
        self._oc_load()
        for aid in self._profile_keys() + list(OC_FILE) + [k for k in self._oc if VF_KEY.fullmatch(k)]:
            out[aid] = self._value(aid)
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        return None if bounds is None else bounds[0]

    def claim(self, aid):
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        kind = self._kind(aid)
        if kind == "oc":
            self._oc_refresh(aid)
        if aid not in saved:
            prior = self._value(aid)
            if kind == "profile" and prior is not None:
                prior = self._profile(aid)[0][prior]  # the NAME: the option list may be reordered before release
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)
        self._claimed.add(aid)

    def write(self, aid, value):
        kind = self._kind(aid)
        if kind == "gt":
            self._ordered(aid, value)
            return
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"{aid} is not present on the xe device")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) \
                or not bounds[0] <= value <= bounds[1]:
            raise ValueError(f"{aid} value {value!r} is outside {bounds[0]}..{bounds[1]}")
        if kind == "profile":
            self._put_profile(aid, self._profile(aid)[0][int(value)])
        else:
            self._put_oc(aid, int(value))

    def _put_profile(self, aid, name):
        """Write the option name; a name equal to the current one writes nothing; the readback must show it current."""
        parsed = self._profile(aid)
        if parsed is None or name not in parsed[0]:
            raise RuntimeError(f"{aid} has no option {name!r}")
        if parsed[1] == name:
            return
        _write_file(self._profile_path(aid), name)
        after = self._profile(aid)
        if after is None or after[1] != name:
            raise RuntimeError(f"{aid} read back {None if after is None else after[1]} after writing {name}")

    def _put_oc(self, aid, value):
        """Write one OC value; a value equal to the cache writes nothing; the readback (a re-read) must equal it."""
        if self._oc.get(aid) == value:
            return
        oc = self._oc_dir()
        if oc is None:
            raise RuntimeError("no xe device at 0000:89:00.0")
        if aid in OC_FILE:
            _write_file(os.path.join(oc, OC_FILE[aid]), value)
        else:
            _write_file(os.path.join(oc, "vf_curve"), f"{VF_KEY.fullmatch(aid).group(1)} {value}\n")  # lines 144-164
        self._oc_refresh(aid)
        if self._oc.get(aid) != value:
            raise RuntimeError(f"{aid} read back {self._oc.get(aid)} after writing {value}")

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner = PARTNER.get(aid)
        now = None if partner is None else self._value(partner)
        if now is not None and ((aid == "gt_min_mhz" and value > now) or (aid == "gt_max_mhz" and value < now)):
            if partner in self._claimed:
                self._put(partner, value)
            else:
                value = now  # an unclaimed partner is never moved: the written key yields to it
        self._put(aid, value)

    def _put(self, aid, value):
        path = self._file(aid)
        if path is None:
            raise RuntimeError("no xe device at 0000:89:00.0")
        _write_file(path, value * 1000000 if aid == "power_cap_w" else value)
        got = self._value(aid)
        step = POWER_STEP_W if aid == "power_cap_w" else GT_STEP_MHZ
        if got is None or abs(got - value) > step:
            raise RuntimeError(f"{aid} read back {got} after writing {value}")

    def release(self, aid):
        if aid not in self._saved:
            raise RuntimeError(f"no saved value for {aid}")
        kind = self._kind(aid)
        if kind == "profile":
            self._put_profile(aid, self._saved[aid])
        elif kind == "oc":
            self._oc_refresh(aid)  # a release reads the device, then writes the prior only when it differs
            self._put_oc(aid, self._saved[aid])  # the prior was the device's own value: no range check on the way back
        else:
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


PLUGIN = XeB70PowerPlugin()
