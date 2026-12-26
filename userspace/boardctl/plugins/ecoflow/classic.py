"""boardctl ecoflow DELTA 3 Classic messages: the protobuf bodies that station speaks on the same MQTT topics where a
DELTA 3 1500 speaks JSON. It does not answer the JSON latestQuotas request. Nothing here opens a socket or keeps state.

A status is given in the DELTA 3 1500's raw quota key names, so the readings and readbacks in appapi.py serve both
stations. No protobuf library: the frames hold a handful of scalar fields, read and written over the wire format.

Sources: ecoflow-mcp (Go) proto.go and delta3classic.go for the envelope and the status fields, read live from this
model; tolwi/hassio-ecoflow-cloud v1.9.0-beta1, devices/internal/delta3.py, delta3_classic.py and proto/ef_delta3.proto,
for the settings (Delta3SetCommand) and the fields named "HA" below.
"""
import base64
import binascii
import logging
import math
import secrets
import struct

log = logging.getLogger("boardctl.ecoflow.classic")

SERIAL_PREFIX = "P321"  # delta3classic.go isDelta3ClassicSerial
MAX_FRAME = 64 << 10    # proto.go maxDP3Frame
APP, STATION = 32, 2    # header src and dest codes
PROPERTY, STATUS, SET, SET_REPLY = 254, 21, 17, 18  # cmd_func, then the three cmd_id values this module uses
ON, OFF = (14,), (4, 0)  # flow codes: 14 on, 4 or 0 off; any other code is a passing state and reads as nothing

FLOATS = {  # DisplayPropertyUpload field -> raw quota key, fixed32
    3: "pd.wattsInSum", 4: "pd.wattsOutSum", 37: "pd.carWatts", 54: "inv.inputWatts", 242: "bms_bmsStatus.soc",
    262: "bms_emsStatus.lcdShowSoc", 361: "mppt.inWatts", 368: "inv.outputWatts"}
INTS = {  # the same, varint
    7: "pd.watchIsConfig", 8: "pd.bpPowerSoc", 17: "pd.standbyMin", 18: "pd.lcdOffSec", 19: "mppt.acStandbyMins",
    20: "mppt.carStandbyMin", 25: "mppt.cfgAcXboost", 146: "pd.reserved.1", 147: "pd.acAutoOutConfig",
    209: "mppt.cfgChgWatts", 268: "bms_emsStatus.dsgRemainTime", 269: "bms_emsStatus.chgRemainTime",
    270: "bms_emsStatus.maxChargeSoc", 271: "bms_emsStatus.minDsgSoc"}
BEEP = 195              # en_beep: 1 is a beeper that sounds, so quiet mode is its opposite
FLOW_12V, FLOW_AC = 33, 367
FLOW_USB = (13, 14, 15, 16)  # HA: the USB switch is on when any of its four ports reads on

# setting -> (Delta3SetCommand fields for a value, the raw key it reads back on). A list value is a nested message.
# car_input_current_ma and solar_charge_priority have no field on this model (HA delta3_classic.py), so they are absent.
SETTINGS = {
    "max_charge_soc": (lambda v, q: [(33, v)], "bms_emsStatus.maxChargeSoc"),
    "min_discharge_soc": (lambda v, q: [(34, v)], "bms_emsStatus.minDsgSoc"),
    "backup_reserve_soc": (lambda v, q: [(43, [(1, 1), (2, v)])], "pd.bpPowerSoc"),
    # off is the reserve resent with no enable field (HA _create_delta3_energy_backup_command)
    "backup_reserve_enabled": (lambda v, q: [(43, [(2, q["pd.bpPowerSoc"])])], "pd.watchIsConfig"),
    # field 125 = 0 (custom watts) goes with field 54: alone, 54 is acknowledged and not applied (HA)
    "ac_charge_watts": (lambda v, q: [(54, v), (125, 0)], "mppt.cfgChgWatts"),
    "ac_output": (lambda v, q: [(76, v)], "mppt.cfgAcEnabled"),
    "xboost": (lambda v, q: [(25, v)], "mppt.cfgAcXboost"),
    "car_charger": (lambda v, q: [(18, v)], "pd.carState"),
    "dc_output": (lambda v, q: [(19, v)], "pd.dcOutState"),
    "quiet_mode": (lambda v, q: [(9, 1 - v)], "mppt.beepState"),
    "grid_bypass_disabled": (lambda v, q: [(26, v)], "pd.reserved.1"),
    "ac_always_on": (lambda v, q: [(141, v)], "pd.acAutoOutConfig"),
    "screen_timeout_seconds": (lambda v, q: [(12, v)], "pd.lcdOffSec"),
    "ac_timeout_minutes": (lambda v, q: [(10, v)], "mppt.acStandbyMins"),
    "car_timeout_minutes": (lambda v, q: [(11, v)], "mppt.carStandbyMin"),
    "unit_timeout_minutes": (lambda v, q: [(13, v)], "pd.standbyMin"),
}


def serves(sn):
    """True for a station that speaks this module's messages."""
    return sn.startswith(SERIAL_PREFIX)


def _varint(n):
    out = bytearray()
    while True:
        out.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _read_varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
    raise ValueError("malformed varint")


def encode(fields):
    """One message from (field number, value) pairs: an int is a varint, bytes are bytes, a list is a nested message."""
    out = b""
    for num, value in fields:
        if isinstance(value, list):
            value = encode(value)
        if isinstance(value, bytes):
            out += _varint(num << 3 | 2) + _varint(len(value)) + value
        else:
            out += _varint(num << 3) + _varint(value)
    return out


def decode(data):
    """The (field number, value) pairs of one message. A fixed32 is read as a float: the only fixed32 fields here are
    floats. Raises ValueError on a malformed message."""
    fields, pos = [], 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        num, kind = key >> 3, key & 7
        if num == 0:
            raise ValueError("field number 0")
        if kind == 0:
            value, pos = _read_varint(data, pos)
        elif kind == 2:
            size, pos = _read_varint(data, pos)
            value, pos = data[pos:pos + size], pos + size
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            raw, pos = data[pos:pos + size], pos + size
            value = struct.unpack("<f", raw)[0] if kind == 5 and len(raw) == 4 else None
        else:
            raise ValueError(f"wire type {kind}")
        if pos > len(data):
            raise ValueError("the message ends inside a field")
        fields.append((num, value))
    return fields


def _bodies(payload, cmd_id):
    """(header, body) of every message with this cmd_id in a frame, its body unmasked. Raises ValueError when the
    payload is no frame."""
    if len(payload) > MAX_FRAME:
        raise ValueError("frame too long")
    try:
        payload = base64.b64decode(payload, validate=True) or payload  # some frames travel as base64 text
    except binascii.Error:
        log.debug("frame is not base64, read as it is bytes=%s", len(payload))  # the usual case
    out = []
    for num, raw in decode(payload):
        if num != 1 or not isinstance(raw, bytes):
            continue
        header = dict(decode(raw))
        body = header.get(1)
        if header.get(8) != PROPERTY or header.get(9) != cmd_id or not isinstance(body, bytes):
            continue
        if header.get(6) == 1 and header.get(2) != APP:  # enc_type 1 from a station: every byte XOR the low seq byte
            mask = header.get(14, 0) & 0xFF
            body = bytes(byte ^ mask for byte in body)
        out.append((header, decode(body)))
    return out


def _flow(codes):
    """1 when any code reads on, 0 when every code reads off, None for no code or a passing one."""
    if any(code in ON for code in codes):
        return 1
    return 0 if codes and all(code in OFF for code in codes) else None


def status(payload):
    """The status in a get_reply, as raw quota keys. Raises ValueError when it is not a full status: a frame without the
    charge limit is a partial report, never an answer to a status request."""
    quotas, flows = {}, {}
    for _, body in _bodies(payload, STATUS):
        for num, value in body:
            if num in FLOATS and isinstance(value, float) and math.isfinite(value):
                quotas[FLOATS[num]] = round(abs(value), 1)  # the station signs its AC output
            elif not isinstance(value, int):
                continue
            elif num in INTS:
                quotas[INTS[num]] = value
            elif num == BEEP:
                quotas["mppt.beepState"] = 0 if value else 1
            elif num in (FLOW_12V, FLOW_AC) + FLOW_USB:
                flows[num] = value
    for key, nums in (("pd.carState", (FLOW_12V,)), ("mppt.cfgAcEnabled", (FLOW_AC,)), ("pd.dcOutState", FLOW_USB)):
        state = _flow([flows[num] for num in nums if num in flows])
        if state is not None:
            quotas[key] = state
    if "bms_emsStatus.maxChargeSoc" not in quotas:
        raise ValueError("not a full status")
    return quotas


def _seq():
    return secrets.randbelow(2 ** 31 - 1) + 1  # an int32, unlike any other client's on this account


def status_request():
    """The get message that asks for a full status (proto.go encodeDP3LatestQuotas)."""
    return encode([(1, [(2, APP), (3, APP), (14, _seq()), (23, b"HomeAssistant")])])


def set_request(sn, setting, value, quotas):
    """(message, seq, readback key) for one setting. Raises KeyError for a setting this model does not have, or one
    that resends a value the station did not report."""
    build, readback = SETTINGS[setting]
    body, seq = encode(build(value, quotas)), _seq()
    header = [(1, body), (2, APP), (3, STATION), (4, 1), (5, 1), (8, PROPERTY), (9, SET), (10, len(body)), (11, 1),
              (14, seq), (15, 1), (16, 19), (17, 1), (25, sn.encode())]  # proto.go encodeDP3Frame
    return encode([(1, header)]), seq, readback


def set_reply(payload):
    """{seq: config_ok} of the set replies in a set_reply message."""
    return {header.get(14): dict(body).get(2) == 1 for header, body in _bodies(payload, SET_REPLY)}
