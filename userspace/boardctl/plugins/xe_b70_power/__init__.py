"""boardctl xe_b70_power plugin: the Arc B70 GT clock window and power cap through the patched xe driver's sysfs and hwmon files.

Actuators: gt_min_mhz and gt_max_mhz (bounds rpn_freq to rp0_freq, read live; min never above max) and power_cap_w
(the device's minimum cap to power1_crit, both read live). The floor is the lowest limit: the hardware minimum, except that power_cap_w has none (None) while its minimum is 0, which means
"cap off". No service owns these, so claim never refuses.
Claim saves the prior values in memory and in var/lib/boardctl/xe-b70-power-saved.json (StateDirectory, so a restart
keeps the first prior); release writes them back. A pair partner is moved only when it is claimed; an unclaimed partner
is never moved, and the written key yields to it.
The fan (pwm*) belongs to the xe_b70 plugin and is never opened here.
A power_cap_w of 0 disables the cap: Documentation/ABI/testing/sysfs-driver-intel-xe-hwmon, power1_cap: "A read value of 0
means that the PL2 power limit is disabled, writing 0 disables the limit." The bound is the device's own minimum (0 when
power1_cap_min and power1_min are absent), so 0 is accepted. The B70 is outside the packet budget.
Read key power_draw_w is the card's measured draw in W: the energy file whose energy<N>_label reads "card", delta energy over
delta clock between two reads, unrounded. It is None on the first read, when the energy file is unreadable, on a non-positive
time step, on a decreasing counter, and above MAX_DRAW_W. The B70 is outside the budget: it is never a budget sum.

Further actuator, listed only when its file exists and its bounds are known:
  gt<N>_power_profile  ENUM, one per tile0/gt<N>/freq0/power_profile (N from the directory name). The file reads
                       "[base]    power_saving": the bracketed name is current, the options are the tokens in file order.
                       Unit "enum:" + options, min 0, max len - 1, the value is the index; the saved prior is the NAME.
                       A device that refuses the write (an OSError) or shows another name after it raises Refused: the
                       core journals it once and retries, never a fault. A claim that cannot read its prior raises Refused.
The OC files (mem_speed, temp_limit, vf_curve) belong to the xe-b70-oc plugin, so their errors cannot fault these keys.
Ownership: none. b70-preferred.service is a boot oneshot and does not block a claim.
"""
import glob
import json
import logging
import os
import re
import time

from userspace.boardctl.plugin import Actuator, Plugin, near, Refused, prior_goes_back, rolled_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.xe_b70_power")

PCI_NAME = "0000:89:00.0"
MAX_DRAW_W = 1000  # above this, a delta is a bad sample, not a draw
UNITS = {"gt_min_mhz": "MHz", "gt_max_mhz": "MHz", "power_cap_w": "W"}
GT_FILE = {"gt_min_mhz": "min_freq", "gt_max_mhz": "max_freq"}
PARTNER = {"gt_min_mhz": "gt_max_mhz", "gt_max_mhz": "gt_min_mhz"}
GT_STEP_MHZ = 50
POWER_STEP_W = 1
PROFILE_KEY = re.compile(r"gt(\d+)_power_profile")
SAVED = os.path.join("var", "lib", "boardctl", "xe-b70-power-saved.json")
FDINFO_KINDS = {"drm-cycles-": "cycles", "drm-total-cycles-": "total", "drm-engine-capacity-": "capacity"}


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


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError) as err:
        log.debug("value is not a number error=%s", type(err).__name__)
        return None


def _card_energy(hw):
    """The energy<N>_input path whose energy<N>_label reads exactly card, or None."""
    for label in sorted(glob.glob(os.path.join(hw, "energy*_label"))):
        if _read(label) == "card":
            return label[: -len("_label")] + "_input"
    return None


def _b70_client(lines, pdev):
    """(client id, {kind: {class: int}}) when a fdinfo file belongs to a xe client on pdev, else None."""
    driver = seen_pdev = client = None
    counts = {kind: {} for kind in FDINFO_KINDS.values()}
    for line in lines:
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "drm-driver":
            driver = value
        elif key == "drm-pdev":
            seen_pdev = value
        elif key == "drm-client-id":
            client = value
        else:
            for prefix, kind in FDINFO_KINDS.items():
                number = _int(value) if key.startswith(prefix) else None
                if number is not None:
                    counts[kind][key[len(prefix):]] = number
    if driver != "xe" or seen_pdev != pdev or not client:
        return None
    return client, counts


def _scan_clients(root):
    """{client id: {"cycles", "total", "capacity"}} for every xe fdinfo of the B70 under root/proc; a vanished entry is skipped."""
    scan = {}
    proc = os.path.join(root, "proc")
    try:
        pids = os.listdir(proc)
    except OSError as err:
        log.debug("process folder not listed error=%s", type(err).__name__)
        return scan
    for pid in pids:
        if not re.fullmatch(r"[0-9]+", pid):
            continue
        fdinfo_dir = os.path.join(proc, pid, "fdinfo")
        try:
            fds = os.listdir(fdinfo_dir)
        except OSError as err:
            log.debug("process ended before its files were listed error=%s", type(err).__name__)
            continue
        for fd in fds:
            try:
                with open(os.path.join(fdinfo_dir, fd)) as f:
                    lines = f.read().splitlines()
            except OSError as err:
                log.debug("process file ended before it was read error=%s", type(err).__name__)
                continue
            found = _b70_client(lines, PCI_NAME)
            if found is not None:
                scan[found[0]] = found[1]  # one client in several fds or processes counts once; last read wins
    return scan


def _delta(now, before, kind, cls):
    if cls in now[kind] and cls in before[kind]:
        return now[kind][cls] - before[kind][cls]
    return None


def _busy_pct(prev, cur, both):
    """Busy share in percent over the clients in both scans; None when there are none, 0.0 when no class is measurable."""
    if not both:
        return None
    values = []
    classes = {cls for cid in both for cls in cur[cid]["cycles"]}
    for cls in sorted(classes):
        num = den = 0
        for cid in both:
            d = _delta(cur[cid], prev[cid], "cycles", cls)
            if d is not None:
                num += d
            t = _delta(cur[cid], prev[cid], "total", cls)
            if t is not None:
                den = max(den, t * cur[cid]["capacity"].get(cls, 1))
        if den > 0:
            values.append(100 * num / den)
    return round(max(values), 1) if values else 0.0


def _busy_rows(prev, cur, present):
    """(busy, busy_pct) of every row of the busy table that applies to this read."""
    if prev is None:
        return [(1, None)]  # first read after start
    rows = []
    if not present:
        rows.append((0, None))  # the B70 device is absent
    if not cur:
        rows.append((0, None))  # no B70 client in this scan
    both = [cid for cid in cur if cid in prev]
    if set(cur) != set(prev):
        rows.append((1, _busy_pct(prev, cur, both)))  # a client present in only one of the two scans
    back = any(cur[cid][kind][cls] < prev[cid][kind][cls]
               for cid in both for kind in ("cycles", "total") for cls in cur[cid][kind] if cls in prev[cid][kind])
    if back:
        rows.append((1, None))  # a counter went backwards
    blind = any(not cur[cid]["cycles"] or not prev[cid]["cycles"] for cid in both)
    if blind:
        rows.append((1, None))  # a client that prints no busy cycles cannot be judged idle
    moved = any((_delta(cur[cid], prev[cid], "cycles", cls) or 0) > 0 for cid in both for cls in cur[cid]["cycles"])
    if moved:
        rows.append((1, _busy_pct(prev, cur, both)))
    if cur and not back and not moved and set(cur) == set(prev):
        rows.append((0, 0.0))  # every client in both scans and no cycles moved
    return rows


class XeB70PowerPlugin(Plugin):
    name = "xe-b70-power"
    default_enabled = False

    def __init__(self, root="/", clock=time.monotonic):
        self.root = root
        self.clock = clock
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved
        self._prev_scan = None  # the last read's client scan: the window for busy is the time between two reads
        self._prev_draw = None  # (card energy_uj, clock seconds) of the last read: the window for power_draw_w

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
        if PROFILE_KEY.fullmatch(aid):
            parsed = self._profile(aid)
            return None if parsed is None or not parsed[0] else (0, len(parsed[0]) - 1)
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
        if PROFILE_KEY.fullmatch(aid):
            parsed = self._profile(aid)
            return None if parsed is None or parsed[1] not in parsed[0] else parsed[0].index(parsed[1])
        path = self._file(aid)
        raw = None if path is None else _num(path)
        if raw is None:
            return None
        return raw // 1000000 if aid == "power_cap_w" else raw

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

    def actuators(self):
        out = []
        for aid in self._profile_keys():
            bounds = self._bounds(aid)
            if bounds is not None:
                out.append(Actuator(aid, "enum:" + ",".join(self._profile(aid)[0]), bounds[0], bounds[1], "handback",
                                    untargeted="hold"))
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
        for aid in self._profile_keys():
            out[aid] = self._value(aid)
        out["busy"], out["busy_pct"] = self._busy()
        out["power_draw_w"] = self._draw()
        return out

    def _draw(self):
        """Card draw in W between this read and the previous good one; the stored sample is replaced on every read that has energy."""
        now = self.clock()
        hw = self._hwmon()
        path = None if hw is None else _card_energy(hw)
        energy = None if path is None else _num(path)
        if energy is None:
            self._prev_draw = None  # no card energy: the next good read is a first read
            return None
        prev, self._prev_draw = self._prev_draw, (energy, now)
        if prev is None:
            return None
        before, then = prev
        if now <= then or energy < before:
            return None
        watts = (energy - before) / 1e6 / (now - then)
        return watts if watts <= MAX_DRAW_W else None

    def _busy(self):
        """busy and busy_pct: this read's client scan against the previous read's, combined over the applicable rows."""
        cur = _scan_clients(self.root)
        rows = _busy_rows(self._prev_scan, cur, _device(self.root) is not None)
        self._prev_scan = cur
        busy = 1 if any(b for b, _ in rows) else 0
        pcts = [p for _, p in rows]
        return busy, None if any(p is None for p in pcts) else round(max(pcts), 1)

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        if bounds is None or (aid == "power_cap_w" and bounds[0] == 0):  # a cap of 0 is "off", not a limit
            return None
        return bounds[0]

    def claim(self, aid):
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            prior = self._value(aid)
            if PROFILE_KEY.fullmatch(aid) and prior is not None:
                prior = self._profile(aid)[0][prior]  # the NAME: the option list may be reordered before release
            if prior is None:
                raise Refused(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)
        self._claimed.add(aid)

    def write(self, aid, value):
        if not PROFILE_KEY.fullmatch(aid):
            self._ordered(aid, value)
            return
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"{aid} is not present on the xe device")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) \
                or not bounds[0] <= value <= bounds[1]:
            raise ValueError(f"{aid} value {value!r} is outside {bounds[0]}..{bounds[1]}")
        self._put_profile(aid, self._profile(aid)[0][int(value)])

    def _put_profile(self, aid, name):
        """Write the option name; a name equal to the current one writes nothing; the readback must show it current."""
        parsed = self._profile(aid)
        if parsed is None or name not in parsed[0]:
            raise RuntimeError(f"{aid} has no option {name!r}")
        if parsed[1] == name:
            return
        try:
            _write_file(self._profile_path(aid), name)
        except OSError as exc:
            raise Refused(f"{aid}: the device refused {name!r}: {exc}") from exc
        after = self._profile(aid)
        if after is None or after[1] != name:  # the device changed or clamped the value
            note = ""
            if parsed[1] is not None and (after is None or after[1] not in after[0]):  # outside the device's own list, or unreadable
                try:
                    _write_file(self._profile_path(aid), parsed[1])
                except OSError as exc:
                    log.debug("putting the profile back failed actuator=%s error=%s", aid, type(exc).__name__)
                    note = f"; putting {parsed[1]!r} back failed: {exc}"
            raise Refused(f"{aid} read back {None if after is None else after[1]} after writing {name}{note}")

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner = PARTNER.get(aid)
        now = None if partner is None else self._value(partner)
        undo = before = None
        if now is not None and ((aid == "gt_min_mhz" and value > now) or (aid == "gt_max_mhz" and value < now)):
            if partner in self._claimed:
                before = self._value(aid)  # read only when a partner is pushed: the key's prior, for the undo check
                self._put(partner, value)
                if now < value:  # a raised partner goes back when the key's own write fails; a lowered one never does
                    undo = lambda: self._put(partner, now)
            else:
                value = now  # an unclaimed partner is never moved: the written key yields to it
        rolled_back(lambda: self._put(aid, value), undo, near(lambda: self._value(aid), before, GT_STEP_MHZ))

    def _put(self, aid, value):
        path = self._file(aid)
        if path is None:
            raise RuntimeError("no xe device at 0000:89:00.0")
        unit = 1000000 if aid == "power_cap_w" else 1
        prior = self._value(aid)  # the reading just before the write
        _write_file(path, value * unit)
        got = self._value(aid)
        step = POWER_STEP_W if aid == "power_cap_w" else GT_STEP_MHZ
        if got is None or abs(got - value) > step:
            note = ""
            if prior_goes_back(prior, value, got, clamps=True):  # no third value: the prior goes back, a lowering never raises a key
                try:
                    _write_file(path, prior * unit)
                except OSError as exc:
                    log.debug("putting the prior back failed path=%s error=%s", path, type(exc).__name__)
                    note = f"; putting {prior} back failed: {exc}"
            raise Refused(f"{aid} read back {got} after writing {value}{note}")

    def release(self, aid):
        if aid not in self._saved:
            raise RuntimeError(f"no saved value for {aid}")
        if PROFILE_KEY.fullmatch(aid):
            self._put_profile(aid, self._saved[aid])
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


PLUGIN = XeB70PowerPlugin()
