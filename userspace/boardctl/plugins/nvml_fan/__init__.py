"""boardctl nvml_fan plugin: the two RTX cards' fans through NVML (ctypes, no pynvml).

Actuators: blackwell_fan and ada_fan, pct over the range NVML states for each card (nvmlDeviceGetMinMaxFanSpeed),
full on fallback. A card with no stated range is listed with no actuator. A card is claimed only
while its rtx-fan-curve or ada-fan-curve service is inactive, so there is one writer.
Readings: blackwell_fan_rpm and ada_fan_rpm are the measured fan speeds in rpm (nvmlDeviceGetFanSpeedRPM), read only.
"""
import ctypes
import logging
import math
import subprocess
from fractions import Fraction

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

log = logging.getLogger("boardctl.nvml_fan")

# One row per actuator. The curve is the one the card's service runs today: the interim floor
# (End State). It is replaced by the driver/VBIOS auto curve once the NVIDIA auto-curve capture
# records that curve.
CARDS = {
    "blackwell_fan": {"temp": "blackwell_temp", "uuid": "GPU-3e3d4d5f-96df-5440-d10d-92e8d160445c",
                      "unit": "rtx-fan-curve.service",
                      "curve": ((40, 30), (50, 40), (60, 55), (65, 70), (70, 85), (75, 100))},
    "ada_fan": {"temp": "ada_temp", "uuid": "GPU-f7d122fd-87e6-685d-cc1a-0bea2b70b169",
                "unit": "ada-fan-curve.service",
                "curve": ((40, 30), (50, 48), (60, 65), (65, 74), (70, 85), (75, 100))},
}


def _curve_floor(curve, temp):
    """Linear between points, the end values outside them, rounded up to an int."""
    if temp <= curve[0][0]:
        return curve[0][1]
    if temp >= curve[-1][0]:
        return curve[-1][1]
    t = Fraction(temp)
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= t <= x1:
            return math.ceil(y0 + (y1 - y0) * (t - x0) / (x1 - x0))


class _FanSpeedInfo(ctypes.Structure):
    """nvmlFanSpeedInfo_t: the version field is set by the caller before the call."""
    _fields_ = [("version", ctypes.c_uint), ("fan", ctypes.c_uint), ("speed", ctypes.c_uint)]


def _try(fn):
    """An NVML error or a missing library reads as None for that key; read never raises."""
    try:
        return fn()
    except Exception as err:
        log.debug("NVML call failed error=%s", type(err).__name__)
        return None


class _CtypesNvml:
    """NVML over ctypes. The library loads on first call, so importing this module never fails."""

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

    def _handle(self, uuid):
        handle = ctypes.c_void_p()
        rc = self._library().nvmlDeviceGetHandleByUUID(uuid.encode(), ctypes.byref(handle))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetHandleByUUID rc={rc}")
        return handle

    def temperature(self, uuid):
        value = ctypes.c_uint()
        rc = self._library().nvmlDeviceGetTemperature(self._handle(uuid), 0, ctypes.byref(value))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetTemperature rc={rc}")
        return value.value

    def fan_speed(self, uuid):
        lib, handle, value = self._library(), self._handle(uuid), ctypes.c_uint()
        if hasattr(lib, "nvmlDeviceGetFanSpeed_v2"):
            rc = lib.nvmlDeviceGetFanSpeed_v2(handle, 0, ctypes.byref(value))
        else:
            rc = lib.nvmlDeviceGetFanSpeed(handle, ctypes.byref(value))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetFanSpeed rc={rc}")
        return value.value

    def fan_speed_rpm(self, uuid):
        lib, handle, info = self._library(), self._handle(uuid), _FanSpeedInfo()
        info.fan = 0
        info.version = ctypes.sizeof(info) | (1 << 24)
        rc = lib.nvmlDeviceGetFanSpeedRPM(handle, ctypes.byref(info))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetFanSpeedRPM rc={rc}")
        return info.speed

    def min_max_fan_speed(self, uuid):
        lib, handle = self._library(), self._handle(uuid)
        low, high = ctypes.c_uint(), ctypes.c_uint()
        rc = lib.nvmlDeviceGetMinMaxFanSpeed(handle, ctypes.byref(low), ctypes.byref(high))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetMinMaxFanSpeed rc={rc}")
        return low.value, high.value

    def set_fan_speed(self, uuid, pct):
        return self._library().nvmlDeviceSetFanSpeed_v2(self._handle(uuid), 0, pct)

    def set_default_fan_speed(self, uuid):
        return self._library().nvmlDeviceSetDefaultFanSpeed_v2(self._handle(uuid), 0)


SERVICE_TIMEOUT_S = 5  # a hung systemctl must not hold the daemon tick


def _service_active(unit):
    log.debug("systemctl is-active unit=%s", unit)
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=SERVICE_TIMEOUT_S).returncode == 0
    except subprocess.TimeoutExpired:
        log.debug("systemctl timed out, the owner counts as active unit=%s", unit)
        return True  # fail closed: an owner that cannot be ruled out counts as active


class NvmlFanPlugin(Plugin):
    name = "nvml-fan"
    default_enabled = True

    def __init__(self, nvml=None, service_active=_service_active):
        self._nvml = nvml
        self._service_active = service_active

    def _api(self):
        if self._nvml is None:
            self._nvml = _CtypesNvml()
        return self._nvml

    def actuators(self):
        out = []
        for aid, card in CARDS.items():
            bounds = _try(lambda: self._api().min_max_fan_speed(card["uuid"]))
            if bounds is not None:
                out.append(Actuator(aid, "pct", bounds[0], bounds[1], "full"))
        return out

    def read(self):
        out = {}
        for aid, card in CARDS.items():
            out[card["temp"]] = _try(lambda: self._api().temperature(card["uuid"]))
            out[aid] = _try(lambda: self._api().fan_speed(card["uuid"]))
            out[f"{aid}_rpm"] = _try(lambda: self._api().fan_speed_rpm(card["uuid"]))
        return out

    def floor(self, aid, readings):
        card = CARDS[aid]
        temp = readings.get(f"{self.name}/{card['temp']}")
        return None if temp is None else _curve_floor(card["curve"], temp)

    def claim(self, aid):
        unit = CARDS[aid]["unit"]
        if self._service_active(unit):
            raise OwnerActive(f"{unit} is active; stop it before boardctl claims {aid}")

    def write(self, aid, value):
        rc = self._api().set_fan_speed(CARDS[aid]["uuid"], value)
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceSetFanSpeed_v2 rc={rc} for {aid}")

    def release(self, aid):
        rc = self._api().set_default_fan_speed(CARDS[aid]["uuid"])
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceSetDefaultFanSpeed_v2 rc={rc} for {aid}")


PLUGIN = NvmlFanPlugin()
