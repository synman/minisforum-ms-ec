"""boardctl nvml_gpu plugin: the RTX cards' power limit, locked graphics clock and clock offsets through NVML (ctypes, no pynvml).

Per card (prefix blackwell_ or ada_): the readings vram_used_mib and vram_total_mib (nvmlDeviceGetMemoryInfo_v2, None while
NVML cannot answer), then power_limit_w, locked_gfx_max_mhz, gfx_offset_mhz, mem_offset_mhz, and the readings
offset_states_covered and offset_states_differ. An offset is written on every P-state the card answers (P0 and P2; the deprecated
pair alone when the versioned API is missing).
Each actuator is listed only when NVML states its bounds, and its floor is that minimum. power_limit_w is owned by
ultra-powerguard.service, so claim refuses while it runs. NVML has no getter for a locked clock, so
locked_gfx_max_mhz reads the last lock written, else the unlocked max; writing the max or releasing resets the lock. Saved prior values live in
memory and in var/lib/boardctl/nvml-gpu-saved.json under root. Each card's PCI address, learned from NVML while the card is
listed, is kept in var/lib/boardctl/nvml-gpu-bus-ids.json. A card NVML lists is never absent. R5: while a present NVIDIA display device sits at an address no card has saved, or
the sysfs devices cannot be read, no card is absent. R6: otherwise a card NVML does not list (every card when NVML cannot
enumerate) is absent when its saved PCI directory is missing, so a card out of the chassis at boot is still known to be gone;
a card with no saved address is never absent. S1: a listed card that takes another card's saved address removes it from that
card's entry, which is kept as vacated, so that card is gone. S2: a saved address whose device is not an NVIDIA display device
counts as missing, and an unreadable vendor or class file there counts as present.
"""
import ctypes
import json
import logging
import os
import re
import subprocess

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused, prior_goes_back
from userspace.boardctl.bootid import checked as _checked, stamped as _stamped

CARDS = {"blackwell_": "GPU-3e3d4d5f-96df-5440-d10d-92e8d160445c",
         "ada_": "GPU-f7d122fd-87e6-685d-cc1a-0bea2b70b169"}
# kind: (unit, owning service or None)
KINDS = {"power_limit_w": ("W", "ultra-powerguard.service"), "locked_gfx_max_mhz": ("MHz", None),
         "gfx_offset_mhz": ("MHz", None), "mem_offset_mhz": ("MHz", None)}
SYS_DEVICES = os.path.join("sys", "bus", "pci", "devices")
NVIDIA_VENDOR = "0x10de"
CLOCK_GRAPHICS, CLOCK_MEM = 0, 2
OFFSET_TYPE = {"gfx_offset_mhz": CLOCK_GRAPHICS, "mem_offset_mhz": CLOCK_MEM}
TYPE_DOMAIN = {CLOCK_GRAPHICS: "GpcClk", CLOCK_MEM: "MemClk"}  # the deprecated pair's domain for each clock type
PSTATES = (0, 2)  # the P-states an offset is written on, in order
NVML_NOT_SUPPORTED = 3
CLOCK_LIST_MAX = 512
POWER_STEP_W = 1
OFFSET_STEP_MHZ = 10  # the live card does not round-trip an offset exactly (3599 reads back 3598)
SAVED = os.path.join("var", "lib", "boardctl", "nvml-gpu-saved.json")  # StateDirectory: a restart keeps the first prior
BUS_IDS = os.path.join("var", "lib", "boardctl", "nvml-gpu-bus-ids.json")  # card uuid -> sysfs PCI address, kept across restarts
log = logging.getLogger("boardctl.nvml_gpu")
_SINGLE_STATE_LOGGED = set()  # card names logged once for the deprecated single-state pair
_NO_OVERLAP_LOGGED = set()  # actuator ids logged once for offset bounds that do not overlap
_NO_STATE_LOGGED = set()  # actuator ids logged once for a release that found no supported state


def _split(aid):
    for prefix, uuid in CARDS.items():
        if aid.startswith(prefix):
            return uuid, aid[len(prefix):]
    raise KeyError(f"no nvml_gpu card for {aid}")


def sysfs_address(bus_id):
    """NVML's busId (an 8-digit domain) in sysfs form, domain:bus:device.function with a 4-digit domain."""
    domain, rest = bus_id.split(":", 1)
    return f"{int(domain, 16):04x}:{rest.lower()}"


_ADDRESS = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")


def _read(path):
    with open(path) as f:
        return f.read().strip()


def _try(fn, *args):
    try:
        return fn(*args)
    except Exception as err:
        log.debug("NVML call failed error=%s", type(err).__name__)
        return None


SERVICE_TIMEOUT_S = 5  # a hung systemctl must not hold the daemon tick


def _service_active(unit):
    log.debug("systemctl is-active unit=%s", unit)
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=SERVICE_TIMEOUT_S).returncode == 0
    except subprocess.TimeoutExpired:
        log.debug("systemctl timed out, the owner counts as active unit=%s", unit)
        return True  # fail closed: an owner that cannot be ruled out counts as active


class NvmlError(RuntimeError):
    """An NVML call's nonzero return code, kept on rc so NOT_SUPPORTED can be told from any other failure."""

    def __init__(self, fn, rc):
        super().__init__(f"{fn} rc={rc}")
        self.rc = rc


class _ClockOffset(ctypes.Structure):
    """nvmlClockOffset_t: the versioned struct of nvmlDeviceGetClockOffsets and nvmlDeviceSetClockOffsets."""
    _fields_ = [("version", ctypes.c_uint), ("type", ctypes.c_int), ("pstate", ctypes.c_int),
                ("clockOffsetMHz", ctypes.c_int), ("minClockOffsetMHz", ctypes.c_int), ("maxClockOffsetMHz", ctypes.c_int)]


CLOCK_OFFSET_VERSION = ctypes.sizeof(_ClockOffset) | (1 << 24)


class _StateFault(Exception):
    """A state's get or put raised something other than NVML_ERROR_NOT_SUPPORTED."""

    def __init__(self, state, exc):
        super().__init__(f"state {state}")
        self.state = state
        self.name = type(exc).__name__


def _unsupported(exc):
    return isinstance(exc, NvmlError) and exc.rc == NVML_NOT_SUPPORTED


def _answers(state, probe):
    """Whether a state's get answers: NOT_SUPPORTED is no, and any other raise is a _StateFault."""
    try:
        probe()
    except Exception as exc:
        if _unsupported(exc):
            return False
        raise _StateFault(state, exc) from exc
    return True


def _priors(saved, states):
    """The saved claim priors of these states. A number is every state's prior. A dict is keyed by state: a "vf" entry is the
    one value for every versioned state, and a "0" or "2" entry gives the deprecated pair's "vf" its value."""
    if saved is None:
        return {}
    if not isinstance(saved, dict):
        return {state: saved for state in states}
    out = {}
    for state in states:
        if str(state) in saved:
            out[state] = saved[str(state)]
        elif "vf" in saved:
            out[state] = saved["vf"]
        elif state == "vf" and "0" in saved:
            out[state] = saved["0"]
    return out


class _CtypesNvml:
    """NVML over ctypes. The library loads on first use, so importing this module never fails.
    Every call raises RuntimeError on a nonzero return code."""

    def __init__(self):
        self._lib = None

    def _library(self):
        if self._lib is None:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            rc = lib.nvmlInit_v2()
            if rc != 0:
                raise OSError(f"nvmlInit_v2 rc={rc}")
            self._lib = lib
        return self._lib

    def _call(self, fn, *args):
        rc = getattr(self._library(), fn)(*args)
        if rc != 0:
            raise NvmlError(fn, rc)

    def _handle(self, uuid):
        handle = ctypes.c_void_p()
        self._call("nvmlDeviceGetHandleByUUID", uuid.encode(), ctypes.byref(handle))
        return handle

    def _out(self, fn, uuid, ctype, *args):
        value = ctype()
        self._call(fn, self._handle(uuid), *args, ctypes.byref(value))
        return value.value

    def _pair(self, fn, uuid, ctype):
        lo, hi = ctype(), ctype()
        self._call(fn, self._handle(uuid), ctypes.byref(lo), ctypes.byref(hi))
        return lo.value, hi.value

    class _PciInfo(ctypes.Structure):
        _fields_ = [("busIdLegacy", ctypes.c_char * 16), ("domain", ctypes.c_uint), ("bus", ctypes.c_uint),
                    ("device", ctypes.c_uint), ("pciDeviceId", ctypes.c_uint), ("pciSubSystemId", ctypes.c_uint),
                    ("busId", ctypes.c_char * 32)]

    def bus_id(self, uuid):
        """The card's NVML busId, e.g. 00000000:01:00.0."""
        info = self._PciInfo()
        self._call("nvmlDeviceGetPciInfo_v3", self._handle(uuid), ctypes.byref(info))
        return info.busId.decode()

    def device_uuids(self):
        """The UUIDs of every device NVML enumerates. An NVML error raises."""
        count = ctypes.c_uint()
        self._call("nvmlDeviceGetCount_v2", ctypes.byref(count))
        out = []
        for index in range(count.value):
            handle = ctypes.c_void_p()
            self._call("nvmlDeviceGetHandleByIndex_v2", ctypes.c_uint(index), ctypes.byref(handle))
            buf = ctypes.create_string_buffer(96)
            self._call("nvmlDeviceGetUUID", handle, buf, ctypes.c_uint(96))
            out.append(buf.value.decode())
        return out

    def power_limit_bounds_w(self, uuid):
        lo, hi = self._pair("nvmlDeviceGetPowerManagementLimitConstraints", uuid, ctypes.c_uint)
        return lo // 1000, hi // 1000

    def power_limit_w(self, uuid):
        return self._out("nvmlDeviceGetPowerManagementLimit", uuid, ctypes.c_uint) // 1000

    def set_power_limit_w(self, uuid, watts):
        self._call("nvmlDeviceSetPowerManagementLimit", self._handle(uuid), ctypes.c_uint(watts * 1000))

    def power_draw_w(self, uuid):
        return self._out("nvmlDeviceGetPowerUsage", uuid, ctypes.c_uint) / 1000

    class _Memory(ctypes.Structure):
        """nvmlMemory_v2_t: used leaves out the driver's reserved memory, so it matches nvidia-smi."""
        _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong), ("reserved", ctypes.c_ulonglong),
                    ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]

    def vram_mib(self, uuid):
        """(used, total) framebuffer memory in MiB, from nvmlDeviceGetMemoryInfo_v2."""
        info = self._Memory(version=ctypes.sizeof(self._Memory) | (2 << 24))
        self._call("nvmlDeviceGetMemoryInfo_v2", self._handle(uuid), ctypes.byref(info))
        return info.used // (1 << 20), info.total // (1 << 20)

    def clock_mhz(self, uuid, kind):
        return self._out("nvmlDeviceGetClockInfo", uuid, ctypes.c_uint, ctypes.c_uint(kind))

    def supported_clocks(self, uuid, fn, *args):
        count = ctypes.c_uint(CLOCK_LIST_MAX)
        clocks = (ctypes.c_uint * CLOCK_LIST_MAX)()
        self._call(fn, self._handle(uuid), *args, ctypes.byref(count), clocks)
        return list(clocks[:count.value])

    def set_locked_clocks(self, uuid, lo, hi):
        self._call("nvmlDeviceSetGpuLockedClocks", self._handle(uuid), ctypes.c_uint(lo), ctypes.c_uint(hi))

    def reset_locked_clocks(self, uuid):
        self._call("nvmlDeviceResetGpuLockedClocks", self._handle(uuid))

    def vf_offset(self, uuid, domain):
        return self._out(f"nvmlDeviceGet{domain}VfOffset", uuid, ctypes.c_int)

    def vf_offset_bounds(self, uuid, domain):
        return self._pair(f"nvmlDeviceGet{domain}MinMaxVfOffset", uuid, ctypes.c_int)

    def set_vf_offset(self, uuid, domain, mhz):
        self._call(f"nvmlDeviceSet{domain}VfOffset", self._handle(uuid), ctypes.c_int(mhz))

    def has_clock_offsets(self):
        lib = self._library()
        try:
            getattr(lib, "nvmlDeviceGetClockOffsets")
            getattr(lib, "nvmlDeviceSetClockOffsets")
        except AttributeError:
            log.debug("no versioned clock offset API")
            return False
        return True

    def clock_offset(self, uuid, type_, pstate):
        info = _ClockOffset(version=CLOCK_OFFSET_VERSION, type=type_, pstate=pstate)
        self._call("nvmlDeviceGetClockOffsets", self._handle(uuid), ctypes.byref(info))
        return info.clockOffsetMHz, info.minClockOffsetMHz, info.maxClockOffsetMHz

    def set_clock_offset(self, uuid, type_, pstate, mhz):
        info = _ClockOffset(version=CLOCK_OFFSET_VERSION, type=type_, pstate=pstate, clockOffsetMHz=mhz)
        self._call("nvmlDeviceSetClockOffsets", self._handle(uuid), ctypes.byref(info))


class NvmlGpuPlugin(Plugin):
    name = "nvml-gpu"
    default_enabled = False

    def __init__(self, nvml=None, service_active=_service_active, root="/"):
        self._nvml = nvml
        self._service_active = service_active
        self._root = root
        self._saved = {}  # prior values, by actuator id: the saved file's content while claimed
        self._locked = {}  # the last locked_gfx_max_mhz this plugin wrote, by actuator id
        self._bus_ids = self._load_bus_ids()  # card uuid -> its PCI address: the saved file, then learned from NVML while listed
        self._vacated = self._load_vacated()  # S1: card uuid -> the address a listed card took; that card is gone

    def _api(self):
        if self._nvml is None:
            self._nvml = _CtypesNvml()
        return self._nvml

    def _ask(self, method, *args):
        return _try(lambda: getattr(self._api(), method)(*args))

    def _limits(self, aid):
        """(min, max) that NVML states for aid, read now."""
        uuid, kind = _split(aid)
        api = self._api()
        if kind == "power_limit_w":
            return api.power_limit_bounds_w(uuid)
        if kind == "locked_gfx_max_mhz":
            mem = max(api.supported_clocks(uuid, "nvmlDeviceGetSupportedMemoryClocks"))
            gfx = api.supported_clocks(uuid, "nvmlDeviceGetSupportedGraphicsClocks", mem)
            return min(gfx), max(gfx)
        return self._offset_limits(aid, uuid, OFFSET_TYPE[kind])

    def _current(self, aid):
        uuid, kind = _split(aid)
        api = self._api()
        if kind == "power_limit_w":
            return api.power_limit_w(uuid)
        if kind == "locked_gfx_max_mhz":  # NVML has no lock getter: the last lock written, else the unlocked max
            return self._locked.get(aid, self._limits(aid)[1])
        states = self._supported_states(uuid, OFFSET_TYPE[kind])
        return self._read_state(uuid, OFFSET_TYPE[kind], states[0]) if states else None

    def _read_state(self, uuid, type_, state):
        api = self._api()
        if state == "vf":
            return api.vf_offset(uuid, TYPE_DOMAIN[type_])
        return api.clock_offset(uuid, type_, state)[0]

    def _put_state(self, uuid, type_, state, mhz):
        api = self._api()
        if state == "vf":
            api.set_vf_offset(uuid, TYPE_DOMAIN[type_], mhz)
        else:
            api.set_clock_offset(uuid, type_, state, mhz)

    def _supported_states(self, uuid, type_):
        """The states this domain answers, in PSTATES order; [] when none does. Without the versioned API the deprecated pair
        is the one state "vf". Any raise other than NOT_SUPPORTED is a _StateFault."""
        api = self._api()
        if api.has_clock_offsets():
            return [state for state in PSTATES if _answers(state, lambda state=state: api.clock_offset(uuid, type_, state))]
        name = next(card for card, card_uuid in CARDS.items() if card_uuid == uuid)[:-1]
        if name not in _SINGLE_STATE_LOGGED:
            _SINGLE_STATE_LOGGED.add(name)
            log.warning("nvml-gpu: %s has no versioned clock offset API; using the single-state VfOffset pair", name)
        return ["vf"] if _answers("vf", lambda: api.vf_offset(uuid, TYPE_DOMAIN[type_])) else []

    def _offset_states(self, aid, uuid, type_):
        try:
            return self._supported_states(uuid, type_)
        except _StateFault as fault:
            raise Refused(f"{aid} state {fault.state} {fault.name}") from fault

    def _offset_limits(self, aid, uuid, type_):
        """The bounds NVML states for this domain: the intersection over its supported states, or the deprecated pair's when
        the versioned API is missing. None when no state is supported, or when the bounds do not overlap (logged once)."""
        states = self._supported_states(uuid, type_)
        if not states:
            return None
        api = self._api()
        if api.has_clock_offsets():
            bounds = [api.clock_offset(uuid, type_, state)[1:] for state in states]
            lo, hi = max(b[0] for b in bounds), min(b[1] for b in bounds)
        else:
            lo, hi = api.vf_offset_bounds(uuid, TYPE_DOMAIN[type_])
        if lo > hi:
            if aid not in _NO_OVERLAP_LOGGED:
                _NO_OVERLAP_LOGGED.add(aid)
                log.warning("nvml-gpu: %s offset bounds of its P-states do not overlap; not listed", aid)
            return None
        return lo, hi

    def _covered(self, uuid):
        return len(self._supported_states(uuid, CLOCK_GRAPHICS))

    def _differ(self, uuid):
        """1 when two supported states of either domain read more than OFFSET_STEP_MHZ apart, else 0 (an int, never a bool)."""
        for type_ in (CLOCK_GRAPHICS, CLOCK_MEM):
            values = [self._read_state(uuid, type_, state) for state in self._supported_states(uuid, type_)]
            if values and max(values) - min(values) > OFFSET_STEP_MHZ:
                return 1
        return 0

    def _claim_offset(self, aid, uuid, type_, saved):
        """The claim prior of each supported state: a saved prior is kept, else the state is read now. A failed read raises
        RuntimeError and saves nothing for the key."""
        try:
            states = self._supported_states(uuid, type_)
            priors = _priors(saved, states)
            for state in states:
                if state not in priors:
                    priors[state] = self._read_state(uuid, type_, state)
        except Exception as exc:
            raise RuntimeError(f"cannot read the current value of {aid}") from exc
        if not states:
            raise RuntimeError(f"{aid} has no supported state")
        return {str(state): priors[state] for state in states}

    def _set_offset(self, aid, uuid, type_, value):
        states = self._offset_states(aid, uuid, type_)
        if not states or not self._send_states(aid, uuid, type_, {state: value for state in states}):
            raise Refused(f"{aid} no supported state")

    def _release_offset(self, aid, uuid, type_):
        """Item 4: each supported state is written back to its claim prior. A key with no supported state, or whose every
        pre-write get answers NOT_SUPPORTED, has nothing to restore: its priors are dropped without a raise."""
        states = self._offset_states(aid, uuid, type_)
        if states:
            priors = _priors(self._saved.get(aid), states)
            if any(state not in priors for state in states):
                raise RuntimeError(f"no saved value for {aid}")
            if self._send_states(aid, uuid, type_, {state: priors[state] for state in states}):
                return
        if aid not in _NO_STATE_LOGGED:
            _NO_STATE_LOGGED.add(aid)
            log.warning("nvml-gpu: %s has no supported state; claim priors dropped", aid)

    def _send_states(self, aid, uuid, type_, targets):
        """Item 2 (a) to (c): each state in turn reads its pre-write value, sends its target and reads it back. On a failure,
        each state sent is put back in reverse order when the prior rule calls for it, and Refused is raised. Returns False
        when every pre-write get answered NOT_SUPPORTED, so nothing was sent."""
        sent, failure, attempted = [], None, False
        for state, target in targets.items():
            try:
                pre = self._read_state(uuid, type_, state)
            except Exception as exc:
                log.debug("P-state not read before the write state=%s error=%s", state, type(exc).__name__)
                if _unsupported(exc):
                    continue
                failure = (state, type(exc).__name__)
                break
            attempted = True
            sent.append((state, pre, target))
            try:
                self._put_state(uuid, type_, state, target)
            except Exception as exc:
                log.debug("P-state offset not sent state=%s error=%s", state, type(exc).__name__)
                failure = (state, type(exc).__name__)
                break
            try:
                got = self._read_state(uuid, type_, state)
            except Exception as exc:
                log.debug("P-state not read back state=%s error=%s", state, type(exc).__name__)
                failure = (state, type(exc).__name__)
                break
            if abs(got - target) > OFFSET_STEP_MHZ:
                failure = (state, f"read back {got} after writing {target}")
                break
        if failure is None:
            return attempted
        notes = ""
        for state, pre, target in reversed(sent):
            try:
                got = self._read_state(uuid, type_, state)
            except Exception as err:
                log.debug("P-state not read again state=%s error=%s", state, type(err).__name__)
                notes += f"; state {state} re-read failed"
                got = target
            if prior_goes_back(pre, target, got, clamps=False):
                try:
                    self._put_state(uuid, type_, state, pre)
                except Exception as exc:
                    log.debug("P-state offset not put back state=%s error=%s", state, type(exc).__name__)
                    notes += f"; state {state} putting {pre} back failed: {type(exc).__name__}"
        raise Refused(f"{aid} state {failure[0]} {failure[1]}{notes}")

    def _bus_ids_path(self):
        return os.path.join(self._root, BUS_IDS)

    def _load_bus_ids(self):
        """The saved addresses; a missing, unreadable or malformed file means none are known (no card is then absent), and an
        entry whose address is not a sysfs PCI address is ignored."""
        return {u: a for u, a in self._read_bus_file().items() if u in CARDS.values() and isinstance(a, str) and _ADDRESS.match(a)}

    def _read_bus_file(self):
        """The saved bus-id file as a dict, or {} when it is missing, unreadable or not a JSON object."""
        try:
            with open(self._bus_ids_path()) as f:
                doc = json.load(f)
        except (OSError, ValueError) as err:
            log.debug("bus id file not read error=%s", type(err).__name__)
            return {}
        return doc if isinstance(doc, dict) else {}

    def _load_vacated(self):
        """S1: the cards whose saved address a listed card took. Their slot is held by another card, so they are gone."""
        vacated = self._read_bus_file().get("_vacated")
        if not isinstance(vacated, dict):
            return {}
        return {u: a for u, a in vacated.items() if u in CARDS.values() and isinstance(a, str) and _ADDRESS.match(a)}

    def _file_doc(self):
        return {**self._bus_ids, "_vacated": self._vacated} if self._vacated else dict(self._bus_ids)

    def _learn_bus_ids(self, uuids):
        """Read the address of each listed card again, replace a known one that differs, and save the file when it changed.
        A bus id that does not parse is no address learned."""
        learned = False
        for uuid in uuids:
            bus_id = self._ask("bus_id", uuid)
            if bus_id is None:
                continue
            try:
                address = sysfs_address(bus_id)
            except (ValueError, TypeError, AttributeError) as err:
                log.debug("bus id not parsed error=%s", type(err).__name__)
                continue
            if _ADDRESS.match(address) and self._bus_ids.get(uuid) != address:
                for other in [u for u, a in self._bus_ids.items() if a == address and u != uuid]:  # S1: one holder per address
                    del self._bus_ids[other]
                    self._vacated[other] = address
                self._bus_ids[uuid] = address
                self._vacated.pop(uuid, None)
                learned = True
        if learned:
            path = self._bus_ids_path()
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self._file_doc(), f, sort_keys=True)
                os.replace(tmp, path)
            except OSError as err:
                # the addresses stay known in memory; the next new address tries the file again
                log.debug("bus id file not saved error=%s", type(err).__name__)

    def actuators(self):
        self._learn_bus_ids(CARDS.values())
        out = []
        for prefix in CARDS:
            for kind, (unit, _owner) in KINDS.items():
                aid = prefix + kind
                bounds = _try(self._limits, aid)
                if bounds is not None:
                    out.append(Actuator(aid, unit, bounds[0], bounds[1], "handback", untargeted="hold"))
        return out

    def _unaccounted_nvidia_display(self):
        """R5: True when a present NVIDIA display device (vendor 0x10de, class 0x03) sits at an address no card has saved, or
        the devices cannot be read. A device whose vendor or class file is unreadable counts as unaccounted."""
        base = os.path.join(self._root, SYS_DEVICES)
        try:
            names = os.listdir(base)
        except OSError as err:
            log.debug("PCI folder not listed, a display counts as present error=%s", type(err).__name__)
            return True
        saved = set(self._bus_ids.values())
        for name in names:
            try:
                vendor = _read(os.path.join(base, name, "vendor"))
                cls = _read(os.path.join(base, name, "class"))
            except OSError as err:
                log.debug("PCI device not read, a display counts as present error=%s", type(err).__name__)
                return True
            if vendor == NVIDIA_VENDOR and cls.startswith("0x03") and name not in saved:
                return True
        return False

    def _names_a_card(self, address):
        """S2: whether a saved address still holds an NVIDIA display device. A missing directory, or a device that is not one,
        means the slot is gone; an unreadable vendor or class file counts as present (fail closed: not absent)."""
        path = os.path.join(self._root, SYS_DEVICES, address)
        if not os.path.isdir(path):
            return False
        try:
            vendor = _read(os.path.join(path, "vendor"))
            cls = _read(os.path.join(path, "class"))
        except OSError as err:
            log.debug("PCI device not read, it counts as a card error=%s", type(err).__name__)
            return True
        return vendor == NVIDIA_VENDOR and cls.startswith("0x03")

    def absent(self):
        """The actuators of each card that is out of the chassis. A card NVML lists on this probe is never absent, whatever
        a saved address says; its address is read again and replaced when it moved. R5: while a present NVIDIA display device
        sits at an address no card has saved, or the sysfs devices cannot be read, no card is absent. R6: otherwise a card NVML
        does not list (every card when NVML cannot enumerate) is absent when its saved PCI directory is missing; a card with no
        saved address is NOT absent and the budget group waits for it. S1: a listed card that takes another card's saved address
        vacates that card, which is then absent. S2: a saved address whose device is not an NVIDIA display device counts as missing;
        an unreadable vendor or class file there counts as present."""
        listed = self._ask("device_uuids")
        listed = set(listed) if isinstance(listed, list) else set()
        self._learn_bus_ids([u for u in CARDS.values() if u in listed])
        if self._unaccounted_nvidia_display():
            return []
        out = []
        for prefix, uuid in CARDS.items():
            address = self._bus_ids.get(uuid)
            if uuid in listed or (uuid not in self._vacated and (address is None or self._names_a_card(address))):
                continue
            out += [prefix + kind for kind in KINDS]
        return out

    def read(self):
        out = {}
        for prefix, uuid in CARDS.items():
            out[prefix + "power_draw_w"] = self._ask("power_draw_w", uuid)
            out[prefix + "gfx_clock_mhz"] = self._ask("clock_mhz", uuid, CLOCK_GRAPHICS)
            out[prefix + "mem_clock_mhz"] = self._ask("clock_mhz", uuid, CLOCK_MEM)
            vram = self._ask("vram_mib", uuid)
            out[prefix + "vram_used_mib"], out[prefix + "vram_total_mib"] = (None, None) if vram is None else vram
            for kind in KINDS:
                out[prefix + kind] = _try(self._current, prefix + kind)
            out[prefix + "offset_states_covered"] = _try(self._covered, uuid)
            out[prefix + "offset_states_differ"] = _try(self._differ, uuid)
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = _try(self._limits, aid)
        return None if bounds is None else bounds[0]

    def prior(self, aid):
        saved = self._load().get(aid)  # the first prior saved; a claim keeps it across restarts
        if isinstance(saved, dict):
            return next((saved[key] for key in ("0", "2", "vf") if key in saved), None)
        return saved

    def claim(self, aid):
        uuid, kind = _split(aid)
        owner = KINDS[kind][1]
        if owner and self._service_active(owner):
            raise OwnerActive(f"{owner} is active and owns {aid}; stop it before boardctl claims {aid}")
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if kind in OFFSET_TYPE:
            saved[aid] = self._claim_offset(aid, uuid, OFFSET_TYPE[kind], saved.get(aid))
        elif aid not in saved:
            prior = self._current(aid)
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)

    def write(self, aid, value):
        uuid, kind = _split(aid)
        api = self._api()
        if kind == "locked_gfx_max_mhz":
            lo, hi = self._limits(aid)
            if value >= hi:  # the unlocked state: a lock at the list max would cap the card's offset boost
                api.reset_locked_clocks(uuid)
                self._locked.pop(aid, None)
                return
            api.set_locked_clocks(uuid, lo, value)
            self._locked[aid] = value
            return
        if kind in OFFSET_TYPE:
            self._set_offset(aid, uuid, OFFSET_TYPE[kind], value)
            return
        read, send, step = (lambda: api.power_limit_w(uuid)), (lambda v: api.set_power_limit_w(uuid, v)), POWER_STEP_W
        prior = read()  # the reading just before the write
        send(value)
        got = read()
        if abs(got - value) > step:
            note = ""
            # nvmlDeviceSetPowerManagementLimit returns NVML_ERROR_INVALID_ARGUMENT for a limit out of range and does not clamp
            # (nvml.h, CUDA 13.4, on the Ultra, read 2026-11-30). nvmlDeviceSetGpcClkVfOffset and nvmlDeviceSetMemClkVfOffset document no
            # range behaviour (same header: INVALID_ARGUMENT only for a bad device), so a clamp is not ruled out; clamps=False is the
            # safe reading either way: a raise that lands short is undone, a lowering is never raised
            if prior_goes_back(prior, value, got, clamps=False):
                try:
                    send(prior)
                except Exception as exc:
                    log.debug("putting the prior back failed actuator=%s error=%s", aid, type(exc).__name__)
                    note = f"; putting {prior} back failed: {exc}"
            raise Refused(f"{aid} read back {got} after writing {value}{note}")

    def release(self, aid):
        uuid, kind = _split(aid)
        if kind == "locked_gfx_max_mhz":
            self._api().reset_locked_clocks(uuid)
            self._locked.pop(aid, None)
        elif kind in OFFSET_TYPE:
            self._release_offset(aid, uuid, OFFSET_TYPE[kind])
        else:
            if aid not in self._saved:
                raise RuntimeError(f"no saved value for {aid}")
            self.write(aid, self._saved[aid])
        self._saved.pop(aid, None)
        self._store(self._saved)

    def _path(self):
        return os.path.join(self._root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                doc = json.load(f)
        except FileNotFoundError:
            log.debug("no saved priors")
            return {}
        saved, stale = _checked(self._root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self._root, saved), f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = NvmlGpuPlugin()
