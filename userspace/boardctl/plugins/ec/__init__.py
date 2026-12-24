"""boardctl ec plugin: the MS-02 Ultra EC fans, driven through the ms_ec driver's hwmon files.

Actuators: pwm1 CPU, pwm2 SYS Fan 1, pwm3 SYS Fan 2 (full on fallback), pwm4 PCIE header
(no fan, handed back to firmware). With no target set, a managed fan stays on the EC firmware's
Auto curve: boardctl claims nothing. A `set` gives it a fixed duty, and a `clear` hands it back to
the firmware. The tables in this file are only the shown stock value, never a curve boardctl drives.
The EC 0.19 factory tables and floor math are ported from scratchpad/power/fanhold.py; that file is
not imported.
"""
import json
import logging
import math
import os
import re
import threading
import time

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

log = logging.getLogger("boardctl.ec")

HWMON = "sys/class/hwmon"
PARAMS = "sys/module/ms_ec/parameters"
XRAM = "sys/kernel/debug/ms_ec/xram"
DMI_EC = "sys/class/dmi/id/ec_firmware_release"
FLOOR_FILE = "run/ms-ec/floor.json"
WINDOWS = (0x0320, 0x0420, 0x0440, 0x0590, 0x05B0)
INPUT_WINDOWS = WINDOWS[:3]  # read on every call
TABLE_WINDOWS = WINDOWS[3:]  # PCIE table bytes, re-read at most every TABLE_TTL_S
TABLE_TTL_S = 60
EC_ADDRS = (0x032A, 0x032E, 0x0428, 0x0429, 0x042A, 0x042B, 0x0443) + tuple(range(0x0590, 0x0598)) + tuple(range(0x05B0, 0x05C0))
EC_NAMES = tuple(f"ec_{a:04x}" for a in EC_ADDRS)
ROW = re.compile(r"^([0-9A-Fa-f]{4}):((?: [0-9A-Fa-f]{2}){16})")
_XRAM_LOCK = threading.Lock()  # held around every XRAM window read

# (up, down, duty) per step, read from the EC 0.19 code ROM. Selector 0x032E ^ 0xB0 != 0 picks the _HI table.
CPU_HI = [(25, 0, 0), (44, 22, 32), (50, 42, 40), (68, 48, 60), (72, 63, 76), (81, 69, 90), (89, 78, 104), (93, 86, 112), (100, 92, 200)]
CPU_LO = [(25, 0, 0), (44, 22, 30), (50, 42, 30), (68, 48, 34), (72, 63, 40), (81, 69, 48), (89, 78, 52), (93, 86, 55), (100, 93, 200)]
SYS2_HI = [(25, 0, 0), (44, 22, 30), (50, 42, 34), (68, 48, 40), (72, 63, 50), (81, 69, 62), (86, 78, 76), (93, 83, 96), (100, 92, 200)]
SYS2_LO = [(25, 0, 0), (46, 22, 30), (56, 42, 34), (62, 53, 40), (72, 59, 48), (81, 69, 52), (86, 78, 56), (93, 83, 60), (100, 92, 200)]
SYS1 = [(25, 0, 0), (51, 20, 22), (55, 48, 34), (91, 52, 50), (100, 90, 66), (255, 90, 200)]

ACTUATORS = {
    # pwm1-pwm4 0-255: the 8-bit register width of the hwmon pwmN ABI (Linux Documentation/ABI/testing/sysfs-class-hwmon:
    # "pwmY ... Pulse width modulation fan control. Integer value in the range 0 to 255"). The device's width, not a tuning choice.
    "pwm1": Actuator("pwm1", "pwm", 0, 255, "full", untargeted="firmware"),
    "pwm2": Actuator("pwm2", "pwm", 0, 255, "full", untargeted="firmware"),
    "pwm3": Actuator("pwm3", "pwm", 0, 255, "full", untargeted="firmware"),
    "pwm4": Actuator("pwm4", "pwm", 0, 255, "handback", untargeted="firmware"),
}


def _edge(table, t):
    """Duty of the upper hysteresis edge: the highest step whose down threshold is at or below t."""
    k = max(i for i, (_, down, _) in enumerate(table) if down <= t)
    return table[k][2]


def _to_hw(ec):
    """EC 0-200 scale to the 0-255 hwmon scale."""
    p = (ec * 255 + 199) // 200
    while p < 255 and (p * 200 + 127) // 255 < ec:
        p += 1
    return min(p, 255)


class EcPlugin(Plugin):
    name = "ec"
    default_enabled = True
    fresh_read = True  # read() takes the hwmon files and XRAM now; its only kept state is the PCIE table cache, which a get may refresh early

    def __init__(self, root="/", clock=time.monotonic):
        self.root = root
        self.clock = clock
        self._tables = {}        # PCIE table rows from the last timed re-read
        self._tables_at = None   # clock reading of the last table re-read attempt
        self._memo = None        # (readings, copy of them, ec_ok, floors) for the readings being served

    def _p(self, rel):
        return os.path.join(self.root, rel)

    def _num(self, path):
        try:
            with open(path) as f:
                return int(f.read().strip())
        except (OSError, ValueError) as err:
            log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
            return None

    def _h(self, hwmon, rel):
        return self._num(os.path.join(hwmon, rel)) if hwmon else None

    def _hwmon(self):
        base = self._p(HWMON)
        try:
            names = sorted(os.listdir(base))
        except OSError as err:
            log.debug("no hwmon folder error=%s", type(err).__name__)
            return None
        for d in names:
            try:
                with open(os.path.join(base, d, "name")) as f:
                    if f.read().strip() == "ms_ec":
                        return os.path.join(base, d)
            except OSError as err:
                log.debug("hwmon name not read error=%s", type(err).__name__)
                continue
        return None

    def _xram_rows(self, windows):
        base_path = os.path.join(self._p(PARAMS), "xram_base")
        rows = {}
        try:
            for base in windows:
                with open(base_path, "w") as f:
                    f.write(hex(base))
                with open(self._p(XRAM)) as f:
                    for line in f:
                        m = ROW.match(line)
                        if m:
                            rows[int(m.group(1), 16)] = [int(x, 16) for x in m.group(2).split()]
        finally:
            with open(base_path, "w") as f:
                f.write("0x1900")
        return rows

    def _table_rows(self):
        """PCIE table rows, re-read at most once per TABLE_TTL_S; a failed re-read leaves them empty (None)."""
        now = self.clock()
        if self._tables_at is None or now - self._tables_at >= TABLE_TTL_S:
            self._tables_at = now
            try:
                self._tables = self._xram_rows(TABLE_WINDOWS)
            except OSError as err:
                log.debug("EC table not read error=%s", type(err).__name__)
                self._tables = {}
        return self._tables

    def _ec_values(self):
        try:
            with _XRAM_LOCK:
                rows = self._xram_rows(INPUT_WINDOWS)
                rows = {**self._table_rows(), **rows}
        except OSError as err:
            log.debug("EC values not read error=%s", type(err).__name__)
            rows = {}
        out = {}
        for a, name in zip(EC_ADDRS, EC_NAMES):
            row = rows.get(a & ~0xF)
            out[name] = None if row is None else row[a & 0xF]
        return out

    def read(self):
        h = self._hwmon()
        out = {}
        for label, n in (("temp_cpu", 1), ("temp_board", 2), ("temp_board2", 3)):
            v = self._h(h, f"temp{n}_input")
            out[label] = None if v is None else v / 1000
        for label, n in (("fan_cpu", 1), ("fan_sys1", 2), ("fan_sys2", 3)):
            out[label] = self._h(h, f"fan{n}_input")
        for i in range(1, 5):
            out[f"pwm{i}"] = self._h(h, f"pwm{i}")
            out[f"pwm{i}_enable"] = self._h(h, f"pwm{i}_enable")
        out.update(self._ec_values())
        return out

    def _ec_ok(self):
        try:
            with open(self._p(DMI_EC)) as f:
                return f.read().strip() == "0.19"
        except OSError as err:
            log.debug("EC firmware name not read error=%s", type(err).__name__)
            return False

    def _floors(self, readings):
        r = {k: readings.get(f"{self.name}/{k}") for k in EC_NAMES + ("temp_board", "temp_board2")}
        if any(v is None for v in r.values()):
            return None

        def e(a):
            return r[f"ec_{a:04x}"]

        hi = (e(0x032E) ^ 0xB0) != 0
        board = max(math.floor(r["temp_board"]), math.floor(r["temp_board2"]))
        d_cpu = _edge(CPU_HI if hi else CPU_LO, max(e(0x032A), e(0x0428)))
        d_sys1 = _edge(SYS1, max(e(0x0429), board))
        d_sys2 = _edge(SYS2_HI if hi else SYS2_LO, max(e(0x032A), e(0x042A)))
        pcie = [(e(0x05B0 + i), e(0x0590 + i - 1) if i else 0, e(0x05B8 + i - 1) if i else 0) for i in range(9)]
        d_pcie = _edge(pcie, max(e(0x032A), e(0x042B)))
        if e(0x0443) > 0:
            d_pcie = 0x28
        ec = {"pwm1": max(d_cpu, 0x1A) if d_cpu else 0,
              "pwm2": max(d_sys1, 0x16) if d_sys1 else 0,
              "pwm3": max(d_sys2, 0x1A) if d_sys2 else 0,
              "pwm4": max(d_pcie, 0x28) if d_pcie else 0}
        return {k: _to_hw(v) for k, v in ec.items()}

    def _publish(self, floors):
        path = self._p(FLOOR_FILE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({**floors, "ts": round(time.time(), 3)}, f)
        os.replace(tmp, path)

    def actuators(self):
        return list(ACTUATORS.values())

    def floor(self, actuator_id, readings):
        ok = self._ec_ok()
        memo = self._memo
        if memo is None or memo[0] is not readings or memo[1] != readings or memo[2] != ok:
            floors = self._floors(readings) if ok else None
            self._memo = (readings, dict(readings), ok, floors)
            self._publish(floors or {})  # an empty publish retracts every floor the live file held
        floors = self._memo[3]
        return None if floors is None else floors.get(actuator_id)

    def _pwm(self, actuator_id, suffix=""):
        if actuator_id not in ACTUATORS:
            raise KeyError(f"no ec actuator {actuator_id}")
        h = self._hwmon()
        if h is None:
            raise RuntimeError("no ms_ec hwmon device; is the module loaded?")
        return os.path.join(h, actuator_id + suffix)

    def claim(self, actuator_id):
        with open(os.path.join(self._p(PARAMS), "allow_write")) as f:
            if f.read().strip() != "Y":
                raise OwnerActive("ms_ec allow_write is off: set the allow_write parameter to Y to let boardctl claim it")
        with open(self._pwm(actuator_id, "_enable"), "w") as f:
            f.write("1")

    def write(self, actuator_id, value):
        with open(self._pwm(actuator_id), "w") as f:
            f.write(str(value))

    def release(self, actuator_id):
        with open(self._pwm(actuator_id, "_enable"), "w") as f:
            f.write("2")


PLUGIN = EcPlugin()
