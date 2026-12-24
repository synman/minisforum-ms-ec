"""boardctl cpu-freq plugin: Intel pstate percentages, the turbo and dynamic-boost switches, each cpufreq policy's MHz
limits, governor and energy performance preference.

Actuators: max_perf_pct and min_perf_pct (pct 0-100), no_turbo and hwp_dynamic_boost (0-1), per policy
policy<N>_max_mhz and policy<N>_min_mhz, bounded by that policy's cpuinfo limits (a policy without them is not
listed), and per policy the enums policy<N>_governor and policy<N>_epp (an index into the device's own available
list, read live; the saved prior is the name), and per policy policy<N>_epp_raw (the EPP file's number, 0-255). No
service owns these, so no claim is refused. A device refusal or a value the device changed raises Refused: the core
journals it once and retries, and it is no fault. All hand back to firmware on fallback.
"""
import json
import logging
import os
import re
import time

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused, near, prior_goes_back, rolled_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

log = logging.getLogger("boardctl.cpu_freq")

PSTATE = "sys/devices/system/cpu/intel_pstate"
POLICIES = "sys/devices/system/cpu/cpufreq"
SAVED = "var/lib/boardctl/cpu-freq-saved.json"  # StateDirectory: a restart keeps the first prior
PSTATE_IDS = ("max_perf_pct", "min_perf_pct", "no_turbo")
POLICY_ID = re.compile(r"policy(\d+)_(max|min)_mhz$")
POLICY_DIR = re.compile(r"policy(\d+)$")
HWP_BOOST = "hwp_dynamic_boost"  # a pstate file, listed only when it exists
ENUM_ID = re.compile(r"policy(\d+)_(governor|epp)$")
# kind -> (file holding the current name, file listing the names the device accepts, in its own order)
ENUM_FILES = {"governor": ("scaling_governor", "scaling_available_governors"),
              "epp": ("energy_performance_preference", "energy_performance_available_preferences")}
EPP_FILE = "energy_performance_preference"
EPP_RAW_ID = re.compile(r"policy(\d+)_epp_raw$")
# policy<N>_epp_raw: "It is also possible to write a positive integer value between 0 to 255, if the EPP feature is
# present" (Linux Documentation/admin-guide/pm/intel_pstate.rst, energy_performance_preference).
EPP_RAW_MIN, EPP_RAW_MAX = 0, 255
READBACK_TRIES, READBACK_WAIT_S = 50, 0.01  # cpufreq applies a scaling limit through a work item, not at once
RELEASE_TRIES = 2  # a release reads twice, with one READBACK_WAIT_S between the reads (see release)


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _text(path):
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _put(path, text):
    with open(path, "w") as f:
        f.write(text)


def _partner(aid):
    """The actuator bounding this one from the other side, and whether this one is the lower limit."""
    if aid in ("max_perf_pct", "min_perf_pct"):
        return ("max_perf_pct" if aid == "min_perf_pct" else "min_perf_pct"), aid == "min_perf_pct"
    m = POLICY_ID.match(aid)
    if m:
        return f"policy{m.group(1)}_{'min' if m.group(2) == 'max' else 'max'}_mhz", m.group(2) == "min"
    return None, False


class CpuFreqPlugin(Plugin):
    name = "cpu-freq"

    def __init__(self, root="/", sleep=time.sleep):
        self.root = root
        self._sleep = sleep
        self._tries = READBACK_TRIES  # a release runs on RELEASE_TRIES reads, see release
        self._prior = {}  # memory copy of the saved prior values, by actuator id
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved
        self._remembered = {}  # EPP keys: id -> (what was written, the text the file showed right after)

    def _path(self, rel):
        return os.path.join(self.root, rel)

    def _policies(self):
        try:
            names = os.listdir(self._path(POLICIES))
        except OSError as err:
            log.debug("no cpufreq policy folder error=%s", type(err).__name__)
            return []
        return sorted(int(m.group(1)) for m in map(POLICY_DIR.match, names) if m)

    def _policy_file(self, n, field):
        return self._path(os.path.join(POLICIES, f"policy{n}", field))

    def _policy_bounds(self, n):
        """MHz bounds from the policy's cpuinfo limits, or None when either cannot be read."""
        low = _num(self._policy_file(n, "cpuinfo_min_freq"))
        high = _num(self._policy_file(n, "cpuinfo_max_freq"))
        return None if low is None or high is None else (low // 1000, high // 1000)

    def _enum_files(self, aid):
        """(current-name file, available-list file) of an enum actuator, or None when aid is not one."""
        m = ENUM_ID.match(aid)
        if m is None:
            return None
        current, available = ENUM_FILES[m.group(2)]
        return self._policy_file(int(m.group(1)), current), self._policy_file(int(m.group(1)), available)

    def _enum_listed(self, aid):
        files = self._enum_files(aid)
        return files is not None and all(os.path.isfile(f) for f in files) and bool(self._options(aid))

    def _options(self, aid):
        """The device's names for an enum actuator, in the device's order, read now; None when unreadable."""
        text = _text(self._enum_files(aid)[1])
        return None if text is None else text.split()

    def _raw_n(self, aid):
        """The policy number of a raw EPP actuator, or None when aid is not one."""
        m = EPP_RAW_ID.match(aid)
        return None if m is None else int(m.group(1))

    def _twin(self, aid):
        """The key that writes the same file as aid: policy<N>_epp and policy<N>_epp_raw both write the EPP file. No
        other pair shares one (every other key has its own file); a max/min pair are two files."""
        if self._raw_n(aid) is not None:
            return f"policy{self._raw_n(aid)}_epp"
        m = ENUM_ID.match(aid)
        return f"policy{m.group(1)}_epp_raw" if m and m.group(2) == "epp" else None

    def _epp_path(self, n):
        return self._policy_file(n, EPP_FILE)

    def _raw_listed(self, n):
        return os.path.isfile(self._epp_path(n))

    def _bounds(self, aid):
        if self._raw_n(aid) is not None:
            return (EPP_RAW_MIN, EPP_RAW_MAX)  # see EPP_RAW_MAX
        if self._enum_files(aid) is not None:
            options = self._options(aid)
            return None if not options else (0, len(options) - 1)  # an index into the device's list
        if aid in ("no_turbo", HWP_BOOST):
            return (0, 1)  # boolean switch: the device's own 0/1 domain (see actuators)
        if aid in ("max_perf_pct", "min_perf_pct"):
            return (0, 100)  # intel_pstate percent domain, see actuators
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        return self._policy_bounds(int(m.group(1)))

    def _file(self, aid):
        """The sysfs file behind an actuator, and how many of its units make one kHz (1 for pstate files)."""
        if aid in PSTATE_IDS or aid == HWP_BOOST:
            return self._path(os.path.join(PSTATE, aid)), 1
        m = POLICY_ID.match(aid)
        if m is None:
            raise KeyError(f"no cpu-freq actuator {aid}")
        field = "scaling_max_freq" if m.group(2) == "max" else "scaling_min_freq"
        return self._policy_file(int(m.group(1)), field), 1000

    def _name(self, aid):
        """An enum actuator's current name as the device states it; None when unreadable."""
        return _text(self._enum_files(aid)[0])

    def _get(self, aid):
        if self._raw_n(aid) is not None:
            return _num(self._epp_path(self._raw_n(aid)))  # a name shown by the kernel reads as None
        if self._enum_files(aid) is not None:
            options, name = self._options(aid), self._name(aid)
            return options.index(name) if options and name in options else None
        path, per_unit = self._file(aid)
        raw = _num(path)
        return None if raw is None else raw // per_unit

    def read(self):
        out = {aid: self._get(aid) for aid in PSTATE_IDS}
        if os.path.isfile(self._file(HWP_BOOST)[0]):
            out[HWP_BOOST] = self._get(HWP_BOOST)
        for n in self._policies():
            for kind in ("governor", "epp"):
                if self._enum_listed(f"policy{n}_{kind}"):
                    out[f"policy{n}_{kind}"] = self._get(f"policy{n}_{kind}")
            if self._raw_listed(n):
                out[f"policy{n}_epp_raw"] = self._get(f"policy{n}_epp_raw")
            for kind in ("max", "min"):
                out[f"policy{n}_{kind}_mhz"] = self._get(f"policy{n}_{kind}_mhz")
            cur = _num(self._policy_file(n, "scaling_cur_freq"))
            out[f"policy{n}_cur_mhz"] = None if cur is None else cur // 1000
        return out

    def actuators(self):
        # max_perf_pct and min_perf_pct: 0-100 percent. intel_pstate store_max_perf_pct stores clamp(input, min_perf_pct,
        # 100) and store_min_perf_pct stores clamp(input, min_perf_pct_min(), max_perf_pct), where min_perf_pct_min() is
        # min_pstate * 100 / turbo_pstate (14 on the Ultra): 0-100 is accepted and clamped silently, so a clamped write
        # reads back the clamp (_set leaves a clamp toward the request in place).
        # no_turbo: the 0/1 boolean switch, the device's own domain (same document, no_turbo attribute).
        table = [Actuator("max_perf_pct", "pct", 0, 100, "handback", untargeted="hold"),
                 Actuator("min_perf_pct", "pct", 0, 100, "handback", untargeted="hold", below="max_perf_pct"),
                 Actuator("no_turbo", "flag", 0, 1, "handback", untargeted="hold")]
        if os.path.isfile(self._file(HWP_BOOST)[0]):
            # hwp_dynamic_boost: the 0/1 boolean domain (Linux Documentation/admin-guide/pm/intel_pstate.rst,
            # "hwp_dynamic_boost").
            table.append(Actuator(HWP_BOOST, "flag", 0, 1, "handback", untargeted="hold"))
        for n in self._policies():
            # Governor and EPP keys carry the policy number from the directory name (stable across reboots). The
            # bound is the length of the device's own available list, read live (scaling_available_governors and
            # energy_performance_available_preferences, Documentation/admin-guide/pm/cpufreq.rst and intel_pstate.rst).
            for kind in ("governor", "epp"):
                aid = f"policy{n}_{kind}"
                if self._enum_listed(aid):
                    options = self._options(aid)
                    table.append(Actuator(aid, "enum:" + ",".join(options), 0, len(options) - 1, "handback",
                                          untargeted="hold"))
            if self._raw_listed(n):  # the number form of the same EPP file, 0-255 (see EPP_RAW_MAX)
                table.append(Actuator(f"policy{n}_epp_raw", "epp", EPP_RAW_MIN, EPP_RAW_MAX, "handback",
                                      untargeted="hold"))
        for n in self._policies():
            bounds = self._policy_bounds(n)
            if bounds is None:
                continue
            table += [Actuator(f"policy{n}_{kind}_mhz", "MHz", bounds[0], bounds[1], "handback", untargeted="hold",
                               below=f"policy{n}_max_mhz" if kind == "min" else "")
                      for kind in ("max", "min")]
        return table

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        return None if bounds is None else bounds[0]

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

    def claim(self, aid):
        twin = self._twin(aid)
        if twin in self._claimed:  # two writers on one file would fight, and one's release would undo the other's hold
            raise OwnerActive(f"{aid} writes the file {twin} holds: it is claimed until {twin} is released")
        saved = self._load()  # an entry left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            if self._raw_n(aid) is not None:
                current = _text(self._epp_path(self._raw_n(aid)))  # the file's text: a name or a number
            elif self._enum_files(aid) is not None:
                current = self._name(aid)  # an enum's prior is its name
            else:
                current = self._get(aid)
            if current is None:
                raise Refused(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved
        self._claimed.add(aid)
        self._remembered.pop(aid, None)

    def _dev_put(self, aid, path, text):
        """A device write; the device refusing it (EBUSY for EPP under the performance governor, EINVAL) is Refused."""
        try:
            _put(path, text)
        except OSError as exc:
            raise Refused(f"{aid}: the device refused {text!r} ({exc.strerror or exc})") from exc

    def _put_back(self, aid, path, text):
        """Write the prior back after a bad readback; the note for the raised message when that write fails."""
        try:
            self._dev_put(aid, path, text)
            return ""
        except Refused as exc:
            return f"; putting {text!r} back failed: {exc}"

    def _is_hint(self, aid, back):
        """Whether back is what the firmware's hint resolves to: a name the device lists, or a number."""
        return back is not None and (back.isdigit() or back in (self._options(aid) or ()))

    def _set_name(self, aid, name):
        """Write an enum name unless the device holds it already, then read it back. EPP "default" "represents
        whatever hint value was set by the platform firmware" (Linux Documentation/admin-guide/pm/intel_pstate.rst):
        a write-only alias, so its readback is that hint, any listed name or a number. The plugin remembers it wrote
        "default" and does not write it again while the file still shows what it showed right after."""
        alias = name == "default" and aid.endswith("_epp")
        prior = self._name(aid)
        if prior == name or (alias and self._remembered.get(aid) == ("default", prior)):
            return
        self._dev_put(aid, self._enum_files(aid)[0], name)
        back = None
        for n in range(self._tries):
            if n:
                self._sleep(READBACK_WAIT_S)  # between reads only: no wait after the last one
            back = self._name(aid)
            if back == name or (alias and self._is_hint(aid, back)):
                if alias:
                    self._remembered[aid] = ("default", back)
                else:
                    self._remembered.pop(aid, None)
                return
        note = ""
        if prior is not None and (back is None or back not in (self._options(aid) or ())):  # outside the device's own list
            note = self._put_back(aid, self._enum_files(aid)[0], prior)
        raise Refused(f"{aid} reads back {back!r} after writing {name!r}{note}")

    def _set_raw(self, aid, text):
        """Write the EPP number (or a saved prior's text) and read it back: the file must read the text, or, when the
        kernel shows a name for it, the write is accepted and the reading stays None. Not rewritten while the file
        still shows what it showed right after the last write."""
        path = self._epp_path(self._raw_n(aid))
        current = _text(path)
        if current == text or self._remembered.get(aid) == (text, current):
            return
        self._dev_put(aid, path, text)
        back = None
        for n in range(self._tries):
            if n:
                self._sleep(READBACK_WAIT_S)  # between reads only: no wait after the last one
            back = _text(path)
            if back == text or (back is not None and not back.isdigit()):
                self._remembered[aid] = (text, back)
                return
        note = self._put_back(aid, path, current) if back is None and current is not None else ""  # unreadable: the prior goes back
        raise Refused(f"{aid} reads back {back!r} after writing {text!r}{note}")

    def write(self, aid, value):
        if self._raw_n(aid) is not None:
            if not EPP_RAW_MIN <= value <= EPP_RAW_MAX:
                raise RuntimeError(f"{value} is outside {EPP_RAW_MIN}-{EPP_RAW_MAX} for {aid}")
            return self._set_raw(aid, str(value))
        if self._enum_files(aid) is not None:
            options = self._options(aid)  # one read serves the bound and the index-to-name mapping
            if not options:
                raise RuntimeError(f"cannot read the bounds of {aid}")
            if not 0 <= value < len(options):
                raise RuntimeError(f"{value} is outside 0-{len(options) - 1} for {aid}")
            return self._set_name(aid, options[value])
        bounds = self._bounds(aid)
        if bounds is None:
            raise RuntimeError(f"cannot read the bounds of {aid}")
        if not bounds[0] <= value <= bounds[1]:
            raise RuntimeError(f"{value} is outside {bounds[0]}-{bounds[1]} for {aid}")
        if aid == HWP_BOOST and self._get(aid) == value:
            return
        self._ordered(aid, value)

    def _set(self, aid, value):
        path, per_unit = self._file(aid)
        prior = self._get(aid)  # the reading just before the write
        self._dev_put(aid, path, str(value * per_unit))
        tol = 0 if aid == HWP_BOOST else 1  # a flag reads back exactly; the others may round by one unit
        for n in range(self._tries):
            if n:
                self._sleep(READBACK_WAIT_S)  # between reads only: no wait after the last one
            back = self._get(aid)
            if back is not None and abs(back - value) <= tol:
                return
        if back is None or abs(back - value) > tol:
            note = ""
            if prior_goes_back(prior, value, back, clamps=True):  # no third value: the prior goes back, a lowering never raises a key
                note = self._put_back(aid, path, str(prior * per_unit))
            raise Refused(f"{aid} reads back {back} after writing {value}{note}")

    def _ordered(self, aid, value):
        """Write aid. When value would cross its partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner, is_low = _partner(aid)
        undo = before = None
        if partner is not None:
            other = self._get(partner)
            if other is None:
                raise RuntimeError(f"cannot read {partner}; refusing to write {aid}")
            if (is_low and value > other) or (not is_low and value < other):
                if partner in self._claimed:
                    before = self._get(aid)  # read only when a partner is pushed: the key's prior, for the undo check
                    self._set(partner, value)
                    if other < value:  # a raised partner goes back when the key's own write fails; a lowered one never does
                        undo = lambda: self._set(partner, other)
                else:
                    value = other  # an unclaimed partner is never moved: the written key yields to it
        rolled_back(lambda: self._set(aid, value), undo, near(lambda: self._get(aid), before, 1))

    def release(self, aid):
        """The shutdown pass releases every claimed key inside TimeoutStopSec=20. A release reads back RELEASE_TRIES (2)
        times with one READBACK_WAIT_S between them, so a limit that lands within that wait is seen; a later one is the
        next tick's. Shutdown arithmetic: one key's release sleeps at most three times (its pushed partner's write, its
        own write, and the undo of that partner when its own write fails), so the 24 policies' 5 keys and the 4 pstate
        keys (124) sleep at most 124 x 3 x 0.01 s = 3.72 s; the sysfs I/O between the sleeps is not bounded here."""
        self._tries = RELEASE_TRIES
        try:
            self._release(aid)
        finally:
            self._tries = READBACK_TRIES

    def _release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        if self._raw_n(aid) is not None:
            self._set_raw(aid, str(self._prior[aid]))
        elif self._enum_files(aid) is not None:
            self._set_name(aid, self._prior[aid])
        else:
            self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        self._remembered.pop(aid, None)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuFreqPlugin()
