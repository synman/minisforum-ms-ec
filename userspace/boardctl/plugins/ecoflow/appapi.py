"""boardctl ecoflow app-API client: the EcoFlow app account, over EcoFlow's app route, with no ecoflow-mcp hop.

The route is the one ecoflow-mcp (Go, src/ecoflow-mcp) uses, and the one the EcoFlow app uses. Sign-in and MQTT
certification are HTTPS (api.go); device state and settings go over MQTT (hub.go, commands.go). The official open
API refuses this model (code 1006), so it is not an option. The login is the board-center vault entry "ecoflow-app",
read in-process on every sign-in (vault_credentials). No secret is ever placed in an exception.

Pacing: every HTTPS request passes the limiter (api.go:244) and a 429 or 503 gets one bounded Retry-After wait
(api.go:298-309). One MQTT session is held open and reused by every read and set (hub.go:315-320); a failed session is
rebuilt only after a backoff that starts at 5 s, doubles, and stops at 300 s (hub.go:41-47 and 346-352).

Every ported rule cites its ecoflow-mcp file and line. Not ported: the server's pre-write checks (riversettings.go
Check functions) and the server's MQTT publish limiter (hub.go:152, 2 a second); the plugin planner keeps the pair
invariant before it sends, and the plugin publishes at most three MQTT messages per poll. The "/app/device/property/<sn>"
path named in the plugin brief does not exist in ecoflow-mcp: its reads are latestQuotas requests over MQTT
(hub.go:623-625), so this module reads that way.

Two stations are served, told apart by the serial: a DELTA 3 1500, in the JSON messages built here, and a DELTA 3 Classic,
in the protobuf messages of classic.py. The login, the session, the topics and the readback are the same for both.
"""
import base64
import itertools
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.ecoflow import classic, mqtt

log = logging.getLogger("boardctl.ecoflow.appapi")

APP_BASE = "https://api.ecoflow.com"  # main.go:42 defaultAPIBase (ECOFLOW_API_BASE overrides it in ecoflow-mcp)
APP_TIMEOUT_S = 10                    # every HTTPS request
CONNECT_TIMEOUT_S = 15                # mqtt.go:36 SetConnectTimeout
READ_TIMEOUT_S = 10                   # the reply wait for a latestQuotas request
WRITE_TIMEOUT_S = 15                  # the set_reply wait (a live release measured 4.6 s)
LIMIT_RPS = 1.0                       # api.go:244 rate.NewLimiter(rate.Limit(1), 3)
LIMIT_BURST = 3
RETRY_DEFAULT_S = 2                   # api.go:298-309: a 429 or 503 waits Retry-After, else 2 s, capped at 30 s
RETRY_CAP_S = 30
BACKOFF_START_S = 5                   # hub.go:46-47 connectBackoffBase and connectBackoffMax
BACKOFF_MAX_S = 300
LOGIN_BACKOFF_S = 60                  # a refused or failed sign-in: 60 s, doubling, capped at 1 h (the operator's rule)
LOGIN_BACKOFF_MAX_S = 3600
VAULT_READ_BOUND_S = 0.5              # a tick never waits longer than this on the vault, whose lock can block
CLIENT_FROM = "HomeAssistant"         # hub.go:37 clientFrom
MQTT_PORT = 8883                      # api.go:116: the only broker port accepted
READBACK_TRIES = 3                    # commands.go readBack: re-read until the sent value shows
VAULT_PATH = "/opt/node-vault-mcp/services"
VAULT_CONFIG = "/etc/boardctl/vault/config.json"
VAULT_ENTRY = "ecoflow-app"
VAULT_ENV_OVERRIDES = ("NVAULT_VAULT_PATH", "NVAULT_MASTER_KEY_FILE")  # copied from config.py so this plugin stays standalone
USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # api.go:58 userIDPattern
KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")      # sanitize.go quotaKeyPattern (keys kept, sanitize.go:70-93)
_IDS = itertools.count(1)                         # hub.go:305 nextID


class AppApiError(RuntimeError):
    """Any failure on the app route. The text names the step and the cause and never holds the login, the token,
    the MQTT password or a response body. auth is True when a fresh sign-in can help (HTTP 401 or 403)."""

    def __init__(self, message, auth=False):
        super().__init__(message)
        self.auth = auth


def _read_vault_raw():
    """The app login {"email", "password"} from the board-center vault, or None. Every failure reads as None.
    NVAULT_CONFIG is the core's own store selector: it is set only when absent, and a value naming another path
    raises OwnerActive rather than being overwritten."""
    current = os.environ.get("NVAULT_CONFIG")
    if current is None:
        os.environ["NVAULT_CONFIG"] = VAULT_CONFIG
    elif current != VAULT_CONFIG:
        raise OwnerActive(f"NVAULT_CONFIG names {current}, not {VAULT_CONFIG}: refusing to change the process's vault store")
    for name in VAULT_ENV_OVERRIDES:
        if name in os.environ:
            raise OwnerActive(f"{name} is set and overrides the vault config {VAULT_CONFIG}: refusing to read another vault")
    try:
        if VAULT_PATH not in sys.path:  # appended, never first: its secrets.py CLI would shadow the stdlib secrets module
            sys.path.append(VAULT_PATH)
        from vault_secrets.core import get_secret_value
        doc = json.loads(get_secret_value(VAULT_ENTRY) or "")
        email, password = doc.get("email"), doc.get("password")
        if isinstance(email, str) and isinstance(password, str) and email and password:
            return {"email": email, "password": password}
    except (Exception, SystemExit) as err:  # no vault, no entry, a vault CLI exit or bad JSON: refused by name, nothing logged
        log.debug("vault read failed error=%s", type(err).__name__)
        return None
    return None


class BoundedCall:
    """Runs fn in a worker thread and waits at most the bound. While a call is still blocked, the next call is refused
    at once: a second read is never stacked behind a blocked one, so a stuck vault costs one thread, not one per tick."""

    def __init__(self, fn):
        self.fn = fn
        self._thread = None

    def __call__(self, bound):
        if self._thread is not None and self._thread.is_alive():
            raise TimeoutError("a vault read is still blocked")
        box = {}

        def run():
            try:
                box["value"] = self.fn()
            except BaseException as exc:  # carried back to the caller and re-raised there
                log.debug("bounded call failed error=%s", type(exc).__name__)
                box["error"] = exc

        self._thread = threading.Thread(target=run, name="ecoflow-vault-read", daemon=True)
        self._thread.start()
        self._thread.join(bound)
        if self._thread.is_alive():
            raise TimeoutError("the vault read did not finish within its bound")
        if "error" in box:
            raise box["error"]
        return box.get("value")


_VAULT_READ = BoundedCall(lambda: _read_vault_raw())


def vault_credentials():
    """The app login from the vault, read with a bound of VAULT_READ_BOUND_S. A read that times out, or one still
    blocked from an earlier tick, is OwnerActive: the tick is never held by the vault."""
    try:
        return _VAULT_READ(VAULT_READ_BOUND_S)
    except TimeoutError:
        raise OwnerActive("the board-center vault read timed out; the EcoFlow login is not available this tick") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # api.go:76-84: a 3xx is returned as the failure it is, never followed


def _http(method, url, headers, body, timeout):
    """One HTTPS request. Returns (status, text, Retry-After header) for every HTTP status, error ones included."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        log.debug("server call bytes=%s", len(body or b""))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(1 << 20).decode("utf-8", "replace"), resp.headers.get("Retry-After")
    except urllib.error.HTTPError as exc:
        log.debug("server answered an HTTP error status=%s", exc.code)
        return exc.code, exc.read(1 << 20).decode("utf-8", "replace"), exc.headers.get("Retry-After")


def _retry_wait(value):
    """api.go:298-309: the Retry-After seconds (a positive integer) capped at RETRY_CAP_S, else RETRY_DEFAULT_S."""
    try:
        seconds = int(value)
    except (TypeError, ValueError) as err:
        log.debug("Retry-After is not a number error=%s", type(err).__name__)
        seconds = 0
    return min(seconds, RETRY_CAP_S) if seconds > 0 else RETRY_DEFAULT_S


def _is_ecoflow_host(host):
    """api.go:105-112 isEcoflowHost: a bare hostname under ecoflow.com, nothing that could carry userinfo or a port."""
    host = (host or "").lower().rstrip(".")
    suffix = ".ecoflow.com"
    return (len(host) > len(suffix) and host.endswith(suffix) and not host.startswith(".")
            and not any(c in host for c in "/@#?: \t\r\n"))


def _truthy(value):
    return value is True or value in (1, "1", "true", "True")


def _port(value):
    try:
        return int(value)
    except (TypeError, ValueError) as err:
        log.debug("broker port is not a number error=%s", type(err).__name__)
        return None


def _scalar(value):
    """A bool or a finite number, else None (strings are not readings here)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _flatten(quota_map):
    """The device's quotaMap as flat keys: an array of at most 16 scalars becomes key.0, key.1 (sanitize.go:70-93,
    a DELTA 3 1500 reports its grid bypass state as element 1 of pd.reserved)."""
    out = {}
    for key, value in quota_map.items():
        if not isinstance(key, str) or not KEY.match(key):
            continue
        if isinstance(value, list):
            if len(value) > 16:
                continue
            for i, item in enumerate(value):
                if _scalar(item) is not None and KEY.match(f"{key}.{i}"):
                    out[f"{key}.{i}"] = item
            continue
        if _scalar(value) is not None:
            out[key] = value
    return out


def _resend(quotas, key, lo, hi):
    """A field resent with the value the device reported in this session (riversettings.go current(), never a
    sentinel). Refused, not guessed, when the device did not report it inside lo..hi."""
    value = quotas.get(key)
    if isinstance(value, bool):
        value = int(value)
    if not isinstance(value, (int, float)) or value != int(value) or not lo <= int(value) <= hi:
        raise AppApiError(f"command refused: the device did not report {key} in {lo}-{hi}, so it cannot be resent")
    return int(value)


_AC_UNCHANGED = ("mppt.cfgAcOutVol", "mppt.cfgAcOutFreq")  # delta3settings.go:162: HA's markers are never sent

# setting: (moduleType, operateType, params builder, readback key, keys that must read back unchanged).
# The DELTA 3 1500 rows are the RIVER 2 Max rows that delta3settings.go keeps (delta3Lines, lines 73-77; the quietCfg
# op is renamed quietMode, delta3settings.go:132), with the AC output markers out_voltage -1 and out_freq 255 in place
# of the RIVER 2 millivolt and frequency fields (delta3settings.go:154-163).
COMMANDS = {
    # riversettings.go:79-86 charge limit (upsConfig), readback bms_emsStatus.maxChargeSoc (line 82)
    "max_charge_soc": (2, "upsConfig", lambda v, q: {"maxChgSoc": v}, "bms_emsStatus.maxChargeSoc", ()),
    # riversettings.go:88-93 discharge limit (dsgCfg), readback bms_emsStatus.minDsgSoc
    "min_discharge_soc": (2, "dsgCfg", lambda v, q: {"minDsgSoc": v}, "bms_emsStatus.minDsgSoc", ()),
    # riversettings.go:94-108 backup reserve (watthConfig): isConfig 1, the reserve, and both limits resent as reported
    "backup_reserve_soc": (1, "watthConfig", lambda v, q: {
        "isConfig": 1, "bpPowerSoc": v,
        "minDsgSoc": _resend(q, "bms_emsStatus.minDsgSoc", 0, 30),
        "minChgSoc": _resend(q, "bms_emsStatus.maxChargeSoc", 50, 100)},
        "pd.bpPowerSoc", ("bms_emsStatus.minDsgSoc", "bms_emsStatus.maxChargeSoc")),
    # riversettings.go:109-121 AC output (acOutCfg, module 5): enabled, X-Boost resent, markers in place of volts/Hz
    "ac_output": (5, "acOutCfg", lambda v, q: {
        "enabled": v, "xboost": _resend(q, "mppt.cfgAcXboost", 0, 1), "out_voltage": -1, "out_freq": 255},
        "mppt.cfgAcEnabled", ("mppt.cfgAcXboost",) + _AC_UNCHANGED),
    # riversettings.go:122-130 X-Boost (acOutCfg, module 5): xboost, AC enabled resent
    "xboost": (5, "acOutCfg", lambda v, q: {
        "xboost": v, "enabled": _resend(q, "mppt.cfgAcEnabled", 0, 1), "out_voltage": -1, "out_freq": 255},
        "mppt.cfgAcXboost", ("mppt.cfgAcEnabled",) + _AC_UNCHANGED),
    # riversettings.go:131-142 AC charging power (acChgCfg, module 5); delta3settings.go:151-153 steps 200-1500 W
    "ac_charge_watts": (5, "acChgCfg", lambda v, q: {
        "chgWatts": v, "chgPauseFlag": _resend(q, "mppt.chgPauseFlag", 0, 1)}, "mppt.cfgChgWatts", ()),
    # riversettings.go:143-144 car charger output (mpptCar, module 5), readback pd.carState
    "car_charger": (5, "mpptCar", lambda v, q: {"enabled": v}, "pd.carState", ()),
    # riversettings.go:145-146 DC output (dcOutCfg, module 1), readback pd.dcOutState
    "dc_output": (1, "dcOutCfg", lambda v, q: {"enabled": v}, "pd.dcOutState", ()),
    # riversettings.go:147-148 beeper quiet mode (module 5, renamed quietMode by delta3settings.go:132), 1 = quiet
    "quiet_mode": (5, "quietMode", lambda v, q: {"enabled": v}, "mppt.beepState", ()),
    # riversettings.go:151-152 car input current (dcChgCfg, module 5), allowed 4000/6000/8000 (gen1settings.go:35)
    "car_input_current_ma": (5, "dcChgCfg", lambda v, q: {"dcChgCfg": v}, "mppt.dcChgCurrent", ()),
    # delta3settings.go:97-100 grid bypass disabled (bypassBan, module 1): banBypassEn 1 = bypass disabled, read on pd.reserved.1
    "grid_bypass_disabled": (1, "bypassBan", lambda v, q: {"banBypassEn": v}, "pd.reserved.1", ()),
    # delta3settings.go:102-104 AC always on (acAutoOutConfig, module 1): minAcOutSoc resent as the device reported it
    "ac_always_on": (1, "acAutoOutConfig", lambda v, q: {
        "acAutoOutConfig": v, "minAcOutSoc": _resend(q, "pd.minAcoutSoc", 0, 100)},
        "pd.acAutoOutConfig", ()),
    # delta3settings.go:105-106 solar charge priority (pvChangePrio, module 1)
    "solar_charge_priority": (1, "pvChangePrio", lambda v, q: {"pvChangeSet": v}, "pd.pvChgPrioSet", ()),
    # delta3settings.go:107-115 backup reserve off (watthConfig, isConfig 0 only): the reserve and both limits resent
    "backup_reserve_enabled": (1, "watthConfig", lambda v, q: {
        "isConfig": v, "bpPowerSoc": _resend(q, "pd.bpPowerSoc", 5, 100),
        "minDsgSoc": _resend(q, "bms_emsStatus.minDsgSoc", 0, 30),
        "minChgSoc": _resend(q, "bms_emsStatus.maxChargeSoc", 50, 100)},
        "pd.watchIsConfig", ("bms_emsStatus.minDsgSoc", "bms_emsStatus.maxChargeSoc")),
    # delta3settings.go:116-122 screen timeout (lcdCfg, module 1): delayOff, brighLevel 255 marker, pd.brightLevel unchanged
    "screen_timeout_seconds": (1, "lcdCfg", lambda v, q: {"delayOff": v, "brighLevel": 255},
                               "pd.lcdOffSec", ("pd.brightLevel",)),
    # delta3settings.go:123-124 AC timeout (standbyTime, module 5)
    "ac_timeout_minutes": (5, "standbyTime", lambda v, q: {"standbyMins": v}, "mppt.acStandbyMins", ()),
    # delta3settings.go:125-126 car output timeout (carStandby, module 5)
    "car_timeout_minutes": (5, "carStandby", lambda v, q: {"standbyMins": v}, "mppt.carStandbyMin", ()),
    # delta3settings.go:127-128 and 322-329 unit timeout (standbyTime, module 1, standbyMin)
    "unit_timeout_minutes": (1, "standbyTime", lambda v, q: {"standbyMin": v}, "pd.standbyMin", ()),
}

# reading name -> raw quota key. The first block is devices.go:140-161 (the RIVER 2 family table, which the DELTA 3
# 1500 uses); the second block is the settings' own readings, each read back from the key its command writes.
READINGS = (
    ("soc_percent", "bms_emsStatus.lcdShowSoc"),
    ("main_battery_soc_percent", "bms_bmsStatus.soc"),
    ("input_watts", "pd.wattsInSum"),
    ("output_watts", "pd.wattsOutSum"),
    ("ac_input_watts", "inv.inputWatts"),
    ("ac_output_watts", "inv.outputWatts"),
    ("solar_input_watts", "mppt.inWatts"),
    ("car_output_watts", "pd.carWatts"),
    ("ac_output_enabled", "mppt.cfgAcEnabled"),
    ("car_output_enabled", "pd.carState"),
    ("dc_output_enabled", "pd.dcOutState"),
    ("remaining_minutes", "pd.remainTime"),
    ("charge_remaining_minutes", "bms_emsStatus.chgRemainTime"),
    ("discharge_remaining_minutes", "bms_emsStatus.dsgRemainTime"),
    ("max_charge_soc_percent", "bms_emsStatus.maxChargeSoc"),
    ("min_discharge_soc_percent", "bms_emsStatus.minDsgSoc"),
    ("backup_reserve_enabled", "pd.watchIsConfig"),
    ("backup_reserve_soc_percent", "pd.bpPowerSoc"),
    ("grid_bypass_disabled", "pd.reserved.1"),
    ("max_charge_soc", "bms_emsStatus.maxChargeSoc"),
    ("min_discharge_soc", "bms_emsStatus.minDsgSoc"),
    ("backup_reserve_soc", "pd.bpPowerSoc"),
    ("ac_output", "mppt.cfgAcEnabled"),
    ("xboost", "mppt.cfgAcXboost"),
    ("ac_charge_watts", "mppt.cfgChgWatts"),
    ("car_charger", "pd.carState"),
    ("dc_output", "pd.dcOutState"),
    ("quiet_mode", "mppt.beepState"),
    ("car_input_current_ma", "mppt.dcChgCurrent"),
    ("ac_always_on", "pd.acAutoOutConfig"),
    ("solar_charge_priority", "pd.pvChgPrioSet"),
    ("screen_timeout_seconds", "pd.lcdOffSec"),
    ("ac_timeout_minutes", "mppt.acStandbyMins"),
    ("car_timeout_minutes", "mppt.carStandbyMin"),
    ("unit_timeout_minutes", "pd.standbyMin"),
)


def device_readings(online, quotas):
    """The cached device record the plugin reads: online as 1 or 0, every reading name from its raw quota key, and
    None for every name while the device is offline."""
    out = {"online": 1 if online else 0, "data_age_seconds": 0}
    for name, key in READINGS:
        out[name] = quotas.get(key) if online else None
    return out


def setting_command(setting, value, quotas):
    """The MQTT command for one setting, in ecoflow-mcp's format (commands.go:593-613 sendJSON)."""
    if setting not in COMMANDS:
        raise AppApiError(f"no EcoFlow command for {setting}")
    module, op, build, readback, unchanged = COMMANDS[setting]
    params = build(value, quotas)
    for key in unchanged:
        if key not in quotas:
            raise AppApiError(f"command refused: {setting} needs the current {key}, which the device did not report")
    return {"moduleType": module, "operateType": op, "params": params, "readback": readback,
            "unchanged": {key: quotas[key] for key in unchanged}}


def _topic(uid, sn, leaf):
    return f"/app/{uid}/{sn}/thing/property/{leaf}"  # hub.go:416-418


def _envelope(version, module, op, params, mid):
    """One MQTT message body: hub.go:623-625 for a get, commands.go:610-613 for a set."""
    return json.dumps({"from": CLIENT_FROM, "id": mid, "version": version, "moduleType": module,
                       "operateType": op, "params": params}).encode()


class AppApi:
    """One EcoFlow app login: sign-in, token reuse, MQTT certification, one held MQTT session, and the two MQTT calls
    the plugin makes. Every call holds one lock, so the refresh thread and the send thread never talk to the route
    at once."""

    def __init__(self, credentials, http=_http, opener=mqtt.open_tls, base=APP_BASE,
                 readback_tries=READBACK_TRIES, readback_poll=2.0, clock=time.monotonic, sleep=time.sleep):
        self.credentials = credentials  # () -> {"email", "password"} or None
        self.http = http                # (method, url, headers, body, timeout) -> (status, text, Retry-After)
        self.opener = opener            # (host, port, timeout) -> a TLS socket
        self.base = base
        self.readback_tries = readback_tries
        self.readback_poll = readback_poll
        self.clock = clock
        self.sleep = sleep
        self._lock = threading.RLock()
        self._token = None
        self._uid = None
        self._broker = None
        self._bucket = float(LIMIT_BURST)  # api.go:244 token bucket state
        self._bucket_at = None
        self._session = None               # the held MQTT session (hub.go:315-320)
        self._failures = 0                 # consecutive failed connects or drops; sets the backoff
        self._retry_at = 0.0
        self._login_failures = 0           # refused or failed sign-ins in a row (see _login)
        self._login_retry_at = 0.0

    def has_login(self):
        return self.credentials() is not None

    def _pace(self):
        """api.go:244 rate.NewLimiter(rate.Limit(1), 3): one request a second, in bursts of three."""
        now = self.clock()
        if self._bucket_at is None:
            self._bucket_at = now
        self._bucket = min(float(LIMIT_BURST), self._bucket + (now - self._bucket_at) * LIMIT_RPS)
        self._bucket_at = now
        if self._bucket < 1:
            self.sleep((1 - self._bucket) / LIMIT_RPS)
            self._bucket_at = self.clock()
            self._bucket = 1.0
        self._bucket -= 1

    def _send(self, step, method, url, headers, body):
        self._pace()  # api.go:244: every request passes the limiter, a retry included
        try:
            return self.http(method, url, headers, body, APP_TIMEOUT_S)
        except Exception as exc:  # the text is not repeated: it may hold the request
            raise AppApiError(f"EcoFlow {step} unreachable ({type(exc).__name__})") from None

    def _request(self, step, method, path, query=None, body=None, token=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"lang": "en_US", "Content-Type": "application/json", "Accept": "application/json"}  # api.go:286-288
        if token:
            headers["Authorization"] = "Bearer " + token
        status, text, retry_after = self._send(step, method, url, headers, body)
        if status in (429, 503):  # api.go:298-309: one bounded wait, then one more try
            self.sleep(_retry_wait(retry_after))
            status, text, retry_after = self._send(step, method, url, headers, body)
        if status != 200:  # api.go:313-315
            raise AppApiError(f"EcoFlow {step} failed (HTTP {status})", auth=status in (401, 403))
        try:
            envelope = json.loads(text)
        except ValueError:
            log.debug("reply is not JSON")
            envelope = None
        if not isinstance(envelope, dict):
            raise AppApiError(f"EcoFlow {step}: unparseable response")
        code = "" if envelope.get("code") is None else str(envelope.get("code"))
        if code != "0" and str(envelope.get("message", "")).lower() != "success":  # api.go:322-324
            raise AppApiError(f"EcoFlow {step} failed (code {code})")
        data = envelope.get("data")
        return data if isinstance(data, dict) else {}

    def _login(self):
        """A refused or failed sign-in waits 60 s, doubling to 1 h, before the next one: ecoflow-mcp signs in with the
        same account, so a sign-in refused every 15 s is churn the account's owner would see."""
        if self.clock() < self._login_retry_at:
            raise AppApiError("EcoFlow sign-in is backing off after a refused sign-in")
        try:
            self._sign_in()
        except AppApiError:
            self._login_failures += 1
            self._login_retry_at = self.clock() + min(LOGIN_BACKOFF_S * 2 ** (self._login_failures - 1),
                                                      LOGIN_BACKOFF_MAX_S)
            raise
        self._login_failures = 0

    def _sign_in(self):
        creds = self.credentials()
        if creds is None:
            raise AppApiError("no EcoFlow app login in the board-center vault")
        body = json.dumps({  # api.go:333-338: the password travels base64-encoded, with scene IOT_APP
            "email": creds["email"], "password": base64.b64encode(creds["password"].encode()).decode(),
            "scene": "IOT_APP", "userType": "ECOFLOW"}).encode()
        data = self._request("sign-in", "POST", "/auth/login", body=body)
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        uid = "" if user.get("userId") is None else str(user.get("userId"))
        token = data.get("token")
        if not isinstance(token, str) or not token or not USER_ID.match(uid):  # api.go:353-359
            raise AppApiError("EcoFlow sign-in: response missing token or userId")
        self._token, self._uid, self._broker = token, uid, None

    def _authed(self, step, method, path, query=None, body=None):
        """api.go token reuse: the held token, and on an auth failure one fresh sign-in and one retry."""
        if self._token is None:
            self._login()
        try:
            return self._request(step, method, path, query, body, self._token)
        except AppApiError as exc:
            log.debug("request failed auth=%s", exc.auth)
            if not exc.auth:
                raise
        self._token = None
        self._login()
        return self._request(step, method, path, query, body, self._token)

    def _broker_info(self):
        """MQTT broker credentials from the certification call (api.go:364-383), kept until a connect fails."""
        if self._token is None:
            self._login()
        if self._broker is None:
            data = self._authed("MQTT certification", "GET", "/iot-auth/app/certification", {"userId": self._uid})
            host, port = data.get("url"), _port(data.get("port"))
            account, password = data.get("certificateAccount"), data.get("certificatePassword")
            if not (isinstance(host, str) and host and port is not None and isinstance(account, str) and account
                    and isinstance(password, str) and password):
                raise AppApiError("EcoFlow MQTT certification: response missing url, port or credentials")
            if not _is_ecoflow_host(host) or port != MQTT_PORT:  # api.go:115-120
                raise AppApiError("EcoFlow MQTT certification returned an unexpected broker")
            self._broker = {"host": host, "port": port, "username": account, "password": password,
                            "client_id": "ANDROID_" + secrets.token_hex(16).upper() + "_" + self._uid}  # hub.go:385, randomHexUpper at hub.go:307-311
        return self._broker

    def _close(self):
        if self._session is not None:
            self._session.close()
        self._session = None
        self._broker = None  # the next connect certifies again

    def _fail(self):
        """A failed connect or a dropped session: close it and wait before the next connect (hub.go:346-352)."""
        self._failures += 1
        self._retry_at = self.clock() + min(BACKOFF_START_S * 2 ** (self._failures - 1), BACKOFF_MAX_S)
        self._close()

    def _session_for(self, sn):
        """hub.go:315-320 ensureConn: a live session is reused by every call; a new one is dialled only when none is
        held, and not before the backoff has passed (hub.go:346-352)."""
        if self._session is not None:
            return self._session
        if self.clock() < self._retry_at:
            raise AppApiError("EcoFlow MQTT is backing off after a failed connect")
        session = None
        try:
            info = self._broker_info()
            session = mqtt.Session(self.opener(info["host"], info["port"], CONNECT_TIMEOUT_S), CONNECT_TIMEOUT_S)
            session.connect(info["client_id"], info["username"], info["password"])
            for leaf in ("get_reply", "set_reply"):  # hub.go:420-431 subscribeDevice
                session.subscribe(_topic(self._uid, sn, leaf))
        except (mqtt.MqttError, AppApiError) as exc:
            if session is not None:
                session.close()
            self._fail()
            raise AppApiError(f"EcoFlow MQTT connect failed: {exc}") from None
        self._failures = 0
        self._session = session
        return session

    def _latest(self, session, sn, timeout):
        """One status request and its get_reply: (online, quotas). hub.go:552-566 and hub.go:623-625. A DELTA 3 Classic
        that is offline sends no reply, so its read times out."""
        if classic.serves(sn):
            session.publish(_topic(self._uid, sn, "get"), classic.status_request())
            return True, session.wait_for(_topic(self._uid, sn, "get_reply"), bool, timeout, classic.status)
        mid = str(next(_IDS))
        session.publish(_topic(self._uid, sn, "get"), _envelope("1.1", 0, "latestQuotas", {}, mid))
        reply = session.wait_for(_topic(self._uid, sn, "get_reply"),
                                 lambda doc: doc.get("operateType") == "latestQuotas",
                                 timeout)  # matched by operateType as hub.go:552-553 does, never by the request id
        data = reply.get("data") if isinstance(reply.get("data"), dict) else {}
        online = _truthy(data.get("online"))  # hub.go:559-562: an offline reply invalidates everything cached
        quota_map = data.get("quotaMap") if isinstance(data.get("quotaMap"), dict) else {}
        return online, (_flatten(quota_map) if online else {})

    def read_quotas(self, sn, timeout=READ_TIMEOUT_S):
        """(online, quotas) for one device, read over the held MQTT session. Raises AppApiError."""
        with self._lock:
            session = self._session_for(sn)
            try:
                return self._latest(session, sn, timeout)
            except mqtt.MqttError as exc:
                self._fail()
                raise AppApiError(f"EcoFlow MQTT read failed: {exc}") from None

    def _publish_set(self, session, sn, setting, value, quotas, timeout):
        """Publish one set and wait for its set_reply: (acknowledged, note, readback key, the values that must stay)."""
        if classic.serves(sn):
            try:
                message, seq, readback = classic.set_request(sn, setting, value, quotas)
            except KeyError:
                raise AppApiError(f"no EcoFlow command for {setting} on this station") from None
            decode, unchanged = classic.set_reply, {}

            def mine(doc):
                return seq in doc

            def accepted(doc):
                return doc[seq]
        else:
            cmd, mid = setting_command(setting, value, quotas), str(next(_IDS))
            message = _envelope("1.0", cmd["moduleType"], cmd["operateType"], cmd["params"], mid)
            decode, readback, unchanged = mqtt.json_object, cmd["readback"], cmd["unchanged"]

            def mine(doc):
                return str(doc.get("id")) == mid

            def accepted(doc):
                data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
                return data.get("ack") is not None and str(data["ack"]) == "0"  # commands.go:626: ack 0 is success
        session.publish(_topic(self._uid, sn, "set"), message)
        try:
            reply = session.wait_for(_topic(self._uid, sn, "set_reply"), mine, timeout, decode)
        except mqtt.MqttTimeout:
            log.debug("no set_reply before the timeout")
            return False, "command sent but no set_reply within the timeout", readback, unchanged
        return accepted(reply), "", readback, unchanged

    def set_setting(self, sn, setting, value, timeout=WRITE_TIMEOUT_S):
        """Send one setting in ecoflow-mcp's format, wait for its set_reply, then read it back (commands.go:593-626
        sendJSON and readBack). Returns {"acknowledged", "confirmed", "observed", "note"}. Raises AppApiError when the
        send or the read fails; a missing reply is not a failure, the readback decides (commands.go:626-627)."""
        with self._lock:
            session = self._session_for(sn)
            try:
                online, quotas = self._latest(session, sn, READ_TIMEOUT_S)
                if not online:
                    raise AppApiError(f"EcoFlow device {sn} is offline")
                acknowledged, note, readback, unchanged = self._publish_set(session, sn, setting, value, quotas, timeout)
                confirmed, observed = False, None
                for attempt in range(self.readback_tries):
                    online, fresh = self._latest(session, sn, READ_TIMEOUT_S)
                    if not online:
                        note = "read-back got no online report"
                        break
                    observed = fresh.get(readback)
                    confirmed = observed == value and all(
                        fresh.get(key) == pre for key, pre in unchanged.items())
                    if confirmed or attempt + 1 == self.readback_tries:
                        break
                    time.sleep(self.readback_poll)
                return {"acknowledged": acknowledged, "confirmed": confirmed, "observed": observed, "note": note}
            except mqtt.MqttError as exc:
                self._fail()
                raise AppApiError(f"EcoFlow MQTT set failed: {exc}") from None

    def close(self):
        with self._lock:
            self._close()
