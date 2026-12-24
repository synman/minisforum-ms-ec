"""boardctl nvbios plugin: swaps each RTX card's VBIOS image through the NVIDIA module override in modprobe.d.

Two actuators, blackwell_vbios_image and ada_vbios_image, each an integer index into that card's image list: the sorted
files in the library dir matching gpu0-*.bin (Blackwell) or gpu1-*.bin (Ada). A set refuses before any write when the
index is out of range, the file is missing or unreadable, a process holds a card, the CPU is at or over SWAP_CPU_MAX_C
or its reading fails, the other card is pending, a swap is already running, or the rewritten override file would hold a
Size that is not its image's size. Otherwise it backs the override file up, rewrites only that card's Size and Image
atomically, writes a swap conf, starts swap-live.sh as a transient unit and returns at once. A pending swap resolves on
the next read or set: the last result line after the swap's
recorded start decides as soon as it is logged, and a swap with no line counts as failed once
SWAP_LIMIT plus 30 s has passed since its start. SWAP-OK completes the swap. Any other result, or none, restores the backup, runs one reload of
the previous image and faults the key with the result line as its reason. Nothing is written at boot, and release
writes nothing. Off by default.
"""
import datetime
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile

from userspace.boardctl.plugin import Actuator, Plugin, Refused

log = logging.getLogger("boardctl.nvbios")

LIB_DIR = "/usr/lib/firmware/nvidia/615.71.10/vbios-override/"
OVERRIDE = "/etc/modprobe.d/nvidia-vbios-override.conf"
BACKUP_DIR = "/root/config-backups"
LOG = "/var/log/rtx-power.log"
STATE = "/var/lib/boardctl/nvbios/state.json"
SWAP_CONF = "/var/lib/boardctl/nvbios/swap.conf"
BASE_CONF = "/etc/rtx-power.conf"
PATTERNS = {"blackwell": "gpu0-*.bin", "ada": "gpu1-*.bin"}
ADDRESSES = {"blackwell": "0000:02:00.0", "ada": "0000:03:00.0"}
OPT_DWORDS = "options nvidia NVreg_RegistryDwordsPerDevice"
OPT_IMAGE = "options nvidia NVreg_RegistryBinaryFilePerDevice"
SIZE_KEY = "RmLinuxVbiosOverrideSize="
IMAGE_KEY = "RmLinuxVbiosOverrideImage="
SWAP_LIMIT = 180
RESULT_GRACE = 30
SWAP_DEADLINE = datetime.timedelta(seconds=SWAP_LIMIT + RESULT_GRACE)
SMI_TIMEOUT_S = 5  # a hung nvidia-smi must not hold the daemon tick
# The policy Requires boardctl, so it must be stopped and recorded first or the swap never restarts it (2026-12-05).
ADDED_STOP = ["boardctl-policy.service", "boardctl.service"]
# A swap stops fan control for about 35 s; on 2026-12-05 the CPU rose from about 78 C past the 86 C trip in that gap.
SWAP_CPU_MAX_C = 75
SWAP_LINE = re.compile(r"(\S+) swap: (SWAP-OK|SWAP-NOT-LIVE|SWAP-ROLLED-BACK|SWAP-ABORTED)")


def _now():
    return datetime.datetime.now().astimezone()


def _read(path):
    with open(path, newline="") as f:
        return f.read()


def _atomic_write(path, text):
    """Write text to a temp file in path's directory, fsync it, then rename it over path."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _option(lines, opt):
    """(line index, tokens) of the one option line for opt: its quoted value split on ';'."""
    hits = [i for i, line in enumerate(lines) if line.startswith(opt + "=")]
    if len(hits) != 1:
        raise ValueError(f"{opt} must be on exactly one line")
    m = re.fullmatch(re.escape(opt) + r'="([^"]*)"', lines[hits[0]].rstrip())
    if m is None:
        raise ValueError(f"{opt} is not one quoted value")
    return hits[0], m.group(1).split(";")


def _slot(tokens, addr, key):
    """Index of the one token starting with key inside the pci=<addr> section."""
    if f"pci={addr}" not in tokens:
        raise ValueError(f"no pci={addr} section")
    start = tokens.index(f"pci={addr}")
    end = start + 1
    while end < len(tokens) and not tokens[end].startswith("pci="):
        end += 1
    hits = [j for j in range(start + 1, end) if tokens[j].startswith(key)]
    if len(hits) != 1:
        raise ValueError(f"pci={addr} needs exactly one {key.rstrip('=')}")
    return hits[0]


def _pairs(text, addresses):
    """Each card's (Size, image file name) as the override file states them."""
    lines = text.split("\n")
    _, dwords = _option(lines, OPT_DWORDS)
    _, images = _option(lines, OPT_IMAGE)
    out = {}
    for card, addr in addresses.items():
        size = dwords[_slot(dwords, addr, SIZE_KEY)][len(SIZE_KEY):]
        image = images[_slot(images, addr, IMAGE_KEY)][len(IMAGE_KEY):]
        if not size.isdigit():
            raise ValueError(f"{card}: Size {size!r} is not a number")
        out[card] = (int(size), image.rsplit("/", 1)[-1])
    return out


def _with_card(text, addr, name, size):
    """The override text with only this card's Size and Image changed; every other line and token is kept."""
    lines = text.split("\n")
    i, dwords = _option(lines, OPT_DWORDS)
    dwords[_slot(dwords, addr, SIZE_KEY)] = f"{SIZE_KEY}{size}"
    lines[i] = f'{OPT_DWORDS}="{";".join(dwords)}"'
    j, images = _option(lines, OPT_IMAGE)
    k = _slot(images, addr, IMAGE_KEY)
    old = images[k][len(IMAGE_KEY):]
    folder = old.rsplit("/", 1)[0] + "/" if "/" in old else ""
    images[k] = IMAGE_KEY + folder + name
    lines[j] = f'{OPT_IMAGE}="{";".join(images)}"'
    return "\n".join(lines)


def _smi(args):
    log.debug("nvidia-smi call")
    return subprocess.run(["nvidia-smi", *args], capture_output=True, text=True, check=True,
                          timeout=SMI_TIMEOUT_S).stdout


def _smi_holders():
    """The PIDs holding either card, from the compute-apps query."""
    out = _smi(["--query-compute-apps=pid", "--format=csv,noheader"])
    return [line for line in out.splitlines() if line.strip().isdigit()]


class _NvidiaSmi:
    """NVML readings through nvidia-smi, one card matched by its PCI address."""

    def _row(self, addr):
        out = _smi(["--query-gpu=pci.bus_id,power.max_limit", "--format=csv,noheader,nounits"])
        for line in out.splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) == 2 and cols[0].lower().endswith(addr.lower()[4:]):
                return cols
        raise RuntimeError(f"no NVML card at {addr}")

    def power_max_limit_w(self, addr):
        return float(self._row(addr)[1])


def _run(argv):
    log.info("command run program=%s", os.path.basename(argv[0]))
    subprocess.run(argv, check=True, capture_output=True, text=True)


def _ms_ec_cpu_c(root="/sys/class/hwmon"):
    """The CPU temperature in C from temp1_input (millidegrees) of the hwmon device named ms_ec."""
    for dev in sorted(glob.glob(os.path.join(root, "hwmon*"))):
        try:
            if _read(os.path.join(dev, "name")).strip() == "ms_ec":
                return int(_read(os.path.join(dev, "temp1_input")).strip()) / 1000.0
        except OSError as err:
            log.debug("hwmon name not read error=%s", type(err).__name__)
            continue
    raise RuntimeError(f"no ms_ec hwmon device with temp1_input under {root}")


class NvbiosPlugin(Plugin):
    name = "nvbios"
    default_enabled = False

    def __init__(self, nvml=None, holders=None, runner=None, clock=None, cpu_temp=None):
        self.nvml = nvml or _NvidiaSmi()
        self._holders = holders or _smi_holders
        self._runner = runner or _run
        self.clock = clock or _now
        self._cpu_temp = cpu_temp or _ms_ec_cpu_c
        self.configure()

    def configure(self, lib_dir=LIB_DIR, override=OVERRIDE, backup_dir=BACKUP_DIR, log=LOG, state=STATE,
                  swap_conf=SWAP_CONF, base_conf=BASE_CONF, swap_script=None, addresses=None):
        self.lib_dir = lib_dir
        self.override_path = override
        self.backup_dir = backup_dir
        self.log_path = log
        self.state_path = state
        self.listing_path = os.path.join(os.path.dirname(state), "listing.json")
        self.swap_conf = swap_conf
        self.base_conf = base_conf
        self.swap_script = swap_script
        self.addresses = dict(ADDRESSES if addresses is None else addresses)

    def enabled(self, config):
        entry = config.get("plugins", {}).get(self.name)
        if isinstance(entry, dict) and isinstance(entry.get("paths"), dict):
            self.configure(**entry["paths"])
        return super().enabled(config)

    # Files and state

    def _names(self, card):
        return sorted(os.path.basename(p) for p in glob.glob(os.path.join(self.lib_dir, PATTERNS[card])))

    def _target(self, card):
        return _pairs(_read(self.override_path), self.addresses)[card][1]

    def _load(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except FileNotFoundError:
            log.debug("no saved state yet")
            return {"loaded": {}, "swap": None, "faulted": {}}

    def _save(self, state):
        _atomic_write(self.state_path, json.dumps(state, indent=1, sort_keys=True) + "\n")
        listing = {card: self._names(card) for card in self.addresses}
        _atomic_write(self.listing_path, json.dumps(listing, indent=1, sort_keys=True) + "\n")

    def _loaded(self, state, card):
        return state["loaded"][card] if card in state["loaded"] else self._target(card)

    def _pending(self, state, card):
        swap = state["swap"]
        if swap is not None and swap["card"] == card:
            return True
        return self._loaded(state, card) != self._target(card)

    def _checked(self, text):
        """The override pairs, each Size equal to its image's file size (V1)."""
        pairs = _pairs(text, self.addresses)
        for card, (size, image) in pairs.items():
            path = os.path.join(self.lib_dir, image)
            if not os.path.isfile(path) or os.path.getsize(path) != size:
                raise Refused(f"{card}: Size {size} does not match {image}")
        return pairs

    def _swap_conf_text(self):
        """The base conf with the three overrides: no container stopped, no health container, and the boardctl units
        added to STOP_SERVICES so the swap never stops a lane."""
        lines = _read(self.base_conf).split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        base = {}
        for line in lines:
            m = re.fullmatch(r"([A-Z_]+)=(.*)", line)
            if m:
                base[m.group(1)] = m.group(2).strip().strip('"')
        services = " ".join(dict.fromkeys(base.get("STOP_SERVICES", "").split() + ADDED_STOP))
        over = {"STOP_CONTAINERS": "", "HEALTH_CONTAINER": "", "STOP_SERVICES": services}
        out, seen = [], set()
        for line in lines:
            m = re.match(r"([A-Z_]+)=", line)
            if m and m.group(1) in over:
                out.append(f'{m.group(1)}="{over[m.group(1)]}"')
                seen.add(m.group(1))
            else:
                out.append(line)
        out += [f'{key}="{value}"' for key, value in over.items() if key not in seen]
        return "\n".join(out) + "\n"

    def _start_swap(self):
        _atomic_write(self.swap_conf, self._swap_conf_text())
        self._runner(["systemd-run", "--unit=nvbios-swap", "--collect", f"--property=RuntimeMaxSec={SWAP_LIMIT}",
                      self.swap_script, self.swap_conf])

    # Start: resolve a swap that a previous set started

    def _result(self, started):
        """The last swap result line after started, or None."""
        try:
            with open(self.log_path) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            log.debug("no swap log yet")
            return None
        start = datetime.datetime.fromisoformat(started)
        found = None
        for line in lines:
            m = SWAP_LINE.fullmatch(line)
            if m and datetime.datetime.fromisoformat(m.group(1)) > start:
                found = line
        return found

    def _resolve(self):
        state = self._load()
        swap = state["swap"]
        if swap is None:
            return
        card = swap["card"]
        line = self._result(swap["started"])
        if line is not None and line.split(" swap: ", 1)[1] == "SWAP-OK":
            state["loaded"][card] = swap["image"]
            if not swap["reload"]:
                state["faulted"].pop(card, None)
            state["swap"] = None
            self._save(state)
            return
        reason = line or f"{card}: no result line after {swap['started']}"
        state["swap"] = None
        if swap["reload"]:
            state["faulted"][card] = {"image": swap["failed"], "reason": reason}
            self._save(state)
            return
        state["faulted"][card] = {"image": swap["image"], "reason": reason}
        _atomic_write(self.override_path, _read(swap["backup"]))
        state["swap"] = {"card": card, "image": swap["previous"], "previous": swap["previous"],
                         "backup": swap["backup"], "started": self.clock().isoformat(), "reload": True,
                         "failed": swap["image"]}
        self._save(state)
        self._start_swap()

    def _resolve_due(self):
        """Resolves a pending swap once its result line is logged, or once SWAP_LIMIT plus 30 s has passed since its
        start with no result line (a missing line is a failure). Until then the swap stays pending."""
        swap = self._load()["swap"]
        if swap is None:
            return
        if self._result(swap["started"]) is None:
            if self.clock() - datetime.datetime.fromisoformat(swap["started"]) < SWAP_DEADLINE:
                return
        self._resolve()

    # Plugin contract

    def actuators(self):
        out = []
        for card in self.addresses:
            count = len(self._names(card))
            if count:
                out.append(Actuator(f"{card}_vbios_image", "index", 0, count - 1, "handback", "firmware"))
        return out

    def claim(self, actuator_id):
        self._resolve_due()

    def read(self):
        self._resolve_due()
        state = self._load()
        out = {}
        for card, addr in self.addresses.items():
            names = self._names(card)
            target = self._target(card)
            loaded = self._loaded(state, card)
            loaded_index = names.index(loaded) if loaded in names else None
            out[f"{card}_vbios_image"] = loaded_index
            out[f"{card}.target_index"] = names.index(target) if target in names else None
            out[f"{card}.loaded_index"] = loaded_index
            out[f"{card}.pending"] = int(self._pending(state, card))
            out[f"{card}.faulted"] = int(card in state["faulted"])
            out[f"{card}.power_max_limit_w"] = self.nvml.power_max_limit_w(addr)
        return out

    def write(self, actuator_id, value):
        card = actuator_id[: -len("_vbios_image")]
        if card not in self.addresses:
            raise ValueError(f"unknown actuator {actuator_id}")
        return self.set(card, value)

    def release(self, actuator_id):
        """Writes nothing: no file, no card, no state. It never clears a fault mark, since a shutdown, a plugin off and
        an operator clear all arrive as a release. A fault clears only when a set to another image of the card is
        accepted."""
        return None

    def set(self, card, index):
        self._resolve_due()  # a due or logged swap resolves before any new request
        if self.swap_script is None:
            raise Refused("no swap script is configured")
        state = self._load()
        names = self._names(card)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(names):
            raise Refused(f"{card}: index {index!r} is outside the {len(names)} images")
        name = names[index]
        fault = state["faulted"].get(card)
        if fault is not None and fault["image"] == name:
            raise Refused(f"{card}: {name} faulted ({fault['reason']}); set the loaded image "
                          f"{self._loaded(state, card)} first (accepted, it clears the fault), then set {name}")
        if state["swap"] is not None:
            raise Refused("a swap is already running")
        if name == self._target(card) == self._loaded(state, card):
            if fault is not None:  # an accepted set to another image clears the mark, even as a no-op
                del state["faulted"][card]
                self._save(state)
            return "already loaded"
        path = os.path.join(self.lib_dir, name)
        try:
            with open(path, "rb"):
                pass
        except OSError as exc:
            raise Refused(f"{card}: {name} is missing or unreadable: {exc}") from exc
        try:
            holders = self._holders()
        except Exception as exc:
            raise Refused(f"the holder check failed: {exc}: no swap") from exc
        if holders:
            raise Refused("a process holds an NVIDIA card: no swap")
        try:
            cpu = self._cpu_temp()
        except Exception as exc:
            raise Refused(f"the CPU reading failed: {exc}") from exc
        if cpu >= SWAP_CPU_MAX_C:
            raise Refused(f"CPU {cpu:.1f} C is at or over {SWAP_CPU_MAX_C} C: no swap")
        other = next(c for c in self.addresses if c != card)
        if self._pending(state, other):
            raise Refused(f"{other} is pending: no swap")
        original = _read(self.override_path)
        try:
            updated = _with_card(original, self.addresses[card], name, os.path.getsize(path))
            self._checked(updated)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        stamp = self.clock()
        loaded = {c: self._loaded(state, c) for c in self.addresses}
        backup = os.path.join(self.backup_dir, "nvidia-vbios-override.conf.pre-nvbios-"
                              + stamp.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        _atomic_write(backup, original)
        _atomic_write(self.override_path, updated)
        state["loaded"] = loaded
        prior_fault = state["faulted"].pop(card, None)  # an accepted set to another image clears the mark
        state["swap"] = {"card": card, "image": name, "previous": loaded[card], "backup": backup,
                         "started": stamp.isoformat(), "reload": False}
        self._save(state)
        try:
            self._start_swap()
        except Exception as exc:
            _atomic_write(self.override_path, original)
            state["swap"] = None
            if prior_fault is not None:
                state["faulted"][card] = prior_fault
            self._save(state)
            raise Refused(f"the swap did not start: {exc}") from exc
        return "swap started"


PLUGIN = NvbiosPlugin()
