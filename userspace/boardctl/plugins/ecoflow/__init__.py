"""boardctl ecoflow plugin: the DELTA 3 1500 power station's charge, discharge and output settings through the operator's ecoflow-mcp server.

Actuators: max_charge_soc, min_discharge_soc and backup_reserve_soc, which keep min_discharge_soc + 5 <= backup_reserve_soc
<= max_charge_soc (the low side yields: a write is clamped, never pushes its partner up); ac_charge_watts; the 0/1
switches ac_output, xboost, car_charger, dc_output and quiet_mode; and car_input_current_ma. Each setting's current value
is read from the device's own field: ecoflow_get_status for the SOC limits and output switches, ecoflow_get_quotas for
the four keys status does not carry. One refresh makes both calls, and both share the POLL_S cache.

The integration basis is the operator's ecoflow-mcp server over streamable HTTP: never the EcoFlow cloud API, never Home
Assistant. No service owns these keys, so claim refuses only when the bearer is missing or the device is offline or stale.
Claim saves each prior in memory and in run/boardctl/ecoflow-saved.json; release writes it back.

ac_output has floor 1, not the setting's 0: the DELTA 3 1500 feeds the Ultra, whose AC sockets power the Ultra itself,
so boardctl never switches them off.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

SN = "D361ZAH59GCE1104"
URL = "https://ecoflow.shellware.com/mcp"
PROTOCOL = "2025-06-18"
TIMEOUT_S = 10
POLL_S = 15      # the cloud is slow and rate-limited: one status call at most this often
STALE_S = 120    # data older than this reads as stale
VAULT_PATH = "/opt/node-vault-mcp/services"
BEARER_KEY = "ecoflow-mcp-bearer"
SAVED = os.path.join("run", "boardctl", "ecoflow-saved.json")
SPEC = {  # setting: (min, max, unit)
    "max_charge_soc": (50, 100, "%"),
    "min_discharge_soc": (0, 30, "%"),
    "backup_reserve_soc": (5, 100, "%"),
    "ac_charge_watts": (200, 1500, "W"),
    "ac_output": (0, 1, ""),
    "xboost": (0, 1, ""),
    "car_charger": (0, 1, ""),
    "dc_output": (0, 1, ""),
    "quiet_mode": (0, 1, ""),
    "car_input_current_ma": (4000, 8000, "mA"),
}
CAR_CHOICES = (4000, 6000, 8000)
MAX_CHARGE, MIN_DISCHARGE, BACKUP = "max_charge_soc", "min_discharge_soc", "backup_reserve_soc"
BELOW = {MIN_DISCHARGE: BACKUP, BACKUP: MAX_CHARGE}
# setting -> the status field that holds its current value (booleans read as 1 or 0)
STATUS_FIELD = {MAX_CHARGE: "max_charge_soc_percent", MIN_DISCHARGE: "min_discharge_soc_percent",
                BACKUP: "backup_reserve_soc_percent", "ac_output": "ac_output_enabled",
                "dc_output": "dc_output_enabled", "car_charger": "car_output_enabled"}
# setting -> the quota key that holds its current value, read by ecoflow_get_quotas
QUOTA_KEY = {"xboost": "inv.cfgAcXboost", "quiet_mode": "pd.beepMode", "ac_charge_watts": "mppt.cfgChgWatts",
             "car_input_current_ma": "mppt.dcChgCurrent"}


class McpError(RuntimeError):
    """An ecoflow-mcp call that returned no result. Its message never carries the bearer."""


def _vault_token():
    """The bearer from the vault, or None when the vault or the entry is unavailable."""
    try:
        if VAULT_PATH not in sys.path:
            sys.path.insert(0, VAULT_PATH)
        from vault_secrets.core import get_secret_value
        return get_secret_value(BEARER_KEY) or None
    except Exception:  # no vault on this host: claim is refused by name; nothing is logged
        return None


def _http(url, headers, body, timeout):
    """POST one JSON-RPC body. Returns (status, headers, text) for every HTTP status, including errors."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8", "replace")


def _header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _rpc_reply(text, req_id):
    """The JSON-RPC reply with req_id, from a JSON body or an SSE body of data: lines."""
    text = text.strip()
    docs = [text] if text.startswith("{") else [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    for raw in docs:
        try:
            doc = json.loads(raw)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("id") == req_id and ("result" in doc or "error" in doc):
            return doc
    raise McpError("ecoflow-mcp sent no reply to the request")


def _payload(result, tool):
    """The tool's JSON object: structuredContent when present, else the first text item that parses as JSON."""
    content = result.get("structuredContent")
    if isinstance(content, dict):
        return content
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                value = json.loads(item.get("text", ""))
            except ValueError:
                break
            if isinstance(value, dict):
                return value
    raise McpError(f"{tool} returned no JSON object")


class McpClient:
    """Streamable-HTTP MCP client: initialize once and reuse the session; re-initialize once on a stale session."""

    def __init__(self, token, transport=_http):
        self.token = token
        self.transport = transport
        self.session = None
        self._ids = 0

    def _next_id(self):
        self._ids += 1
        return self._ids

    def _post(self, payload, bearer):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {bearer}"}
        if self.session is not None:
            headers["Mcp-Session-Id"] = self.session
        try:
            return self.transport(URL, headers, json.dumps(payload).encode(), TIMEOUT_S)
        except Exception as exc:  # the exception text is not repeated: it may hold request details
            raise McpError(f"ecoflow-mcp unreachable ({type(exc).__name__})") from None

    def _initialize(self, bearer):
        self.session = None
        req_id = self._next_id()
        status, headers, text = self._post({"jsonrpc": "2.0", "id": req_id, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "boardctl-ecoflow", "version": "1"}}}, bearer)
        if status >= 300:
            raise McpError(f"ecoflow-mcp initialize refused (HTTP {status})")
        if "error" in _rpc_reply(text, req_id):
            raise McpError("ecoflow-mcp initialize failed")
        self.session = _header(headers, "Mcp-Session-Id")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, bearer)

    def call(self, tool, arguments):
        """Call one tool and return its JSON object. Raises McpError on transport, HTTP, RPC or isError failure."""
        bearer = self.token()
        if not bearer:
            raise McpError("no ecoflow-mcp bearer on this host")
        if self.session is None:
            self._initialize(bearer)
        reinitialized = False
        while True:
            req_id = self._next_id()
            status, _, text = self._post({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                                          "params": {"name": tool, "arguments": arguments}}, bearer)
            if status in (400, 404) and not reinitialized:  # a stale session: one fresh handshake, one retry
                reinitialized = True
                self._initialize(bearer)
                continue
            if status >= 300:
                raise McpError(f"{tool} refused (HTTP {status})")
            break
        reply = _rpc_reply(text, req_id)
        if "error" in reply:
            raise McpError(f"{tool} failed (JSON-RPC error)")
        result = reply.get("result") or {}
        if result.get("isError"):
            raise McpError(f"{tool} returned an error")
        return _payload(result, tool)


def _num(value):
    """A number as a reading: bool becomes 0/1; anything else non-numeric is None."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    return None


def _fresh(dev):
    """Online, with data no older than STALE_S. An offline or stale device reads None for every value."""
    age = _num(dev.get("data_age_seconds"))
    return _num(dev.get("online")) == 1 and age is not None and age <= STALE_S


def _coerce(aid, value):
    """The value the device will be asked for: nearest allowed step, AC output held at 1 or more, then bounds."""
    if aid == "ac_charge_watts":
        value = (value + 50) // 100 * 100  # nearest 100 W, halves up
    elif aid == "car_input_current_ma":
        value = min(CAR_CHOICES, key=lambda c: (abs(c - value), c))  # nearest allowed, ties to the lower
    elif aid == "ac_output":
        value = max(value, 1)  # never 0: the AC sockets power the Ultra
    lo, hi, _ = SPEC[aid]
    if not lo <= value <= hi:
        raise ValueError(f"{aid} {value} is outside {lo}-{hi}")
    return value


class EcoFlowPlugin(Plugin):
    name = "ecoflow"
    default_enabled = False

    def __init__(self, root="/", token=_vault_token, transport=_http, clock=time.monotonic):
        self.root = root
        self.token = token
        self.clock = clock
        self.client = McpClient(token, transport)
        self._saved = {}
        self._dev = None      # the device record from the last status call
        self._fetched = None  # clock time of the last status call, whether it succeeded or not

    def actuators(self):
        return [Actuator(aid, unit, lo, hi, "handback", untargeted="hold", below=BELOW.get(aid, ""))
                for aid, (lo, hi, unit) in SPEC.items()]

    def _device(self):
        """The device record from the last refresh: the status device plus each setting's live value. A refresh makes
        both calls; none is made again within POLL_S seconds, whether the refresh succeeded or not."""
        now = self.clock()
        if self._fetched is None or now - self._fetched >= POLL_S:
            self._fetched = now
            self._dev = None
            status = self.client.call("ecoflow_get_status", {"sn": SN})
            quotas = self.client.call("ecoflow_get_quotas", {"sn": SN, "keys": list(QUOTA_KEY.values())})
            devices = status.get("devices") or []
            mine = next((d for d in devices if isinstance(d, dict) and d.get("sn") == SN), None)
            if mine is not None:
                dev = dict(mine)
                for aid, field in STATUS_FIELD.items():
                    dev[aid] = mine.get(field)
                values = quotas.get("quotas") or {}
                for aid, key in QUOTA_KEY.items():
                    dev[aid] = values.get(key)
                self._dev = dev
        return self._dev

    def read(self):
        try:
            dev = self._device()
        except McpError:
            dev = None  # unreachable: every value reads None, so the keys hand back to the firmware
        age = None if self._fetched is None else round(self.clock() - self._fetched, 1)
        out = {"online": 0, "age_s": age}
        if dev is None:
            out.update({aid: None for aid in SPEC})
            return out
        fresh = _fresh(dev)
        out["online"] = 1 if _num(dev.get("online")) == 1 else 0
        for key, value in dev.items():
            if key != "online" and _num(value) is not None:
                out[key] = _num(value) if fresh else None
        for aid in SPEC:
            out[aid] = _num(dev.get(aid)) if fresh else None
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        # ac_output: the AC sockets power the Ultra, so boardctl never switches them off (1, not the setting's 0)
        return 1 if aid == "ac_output" else SPEC[aid][0]

    def claim(self, aid):
        if not self.token():
            raise OwnerActive("no ecoflow-mcp bearer on this host")
        try:
            dev = self._device()
        except McpError as exc:
            raise OwnerActive(str(exc)) from None
        if dev is None or not _fresh(dev):
            raise OwnerActive(f"ecoflow device {SN} is offline or its data is stale")
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            prior = _num(dev.get(aid))
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)

    def prior(self, aid):
        return self._saved.get(aid)

    def write(self, aid, value):
        """Write aid and any partner it moves. An unreachable or offline device is an owner's absence: OwnerActive,
        which the core retries, never a fault."""
        try:
            dev = self._device()
            if dev is None or not _fresh(dev):
                raise OwnerActive(f"ecoflow device {SN} is offline or its data is stale")
            value = _coerce(aid, value)
            for key, target in self._plan(aid, value):
                self._set(key, target)
        except McpError as exc:
            raise OwnerActive(str(exc)) from None

    def release(self, aid):
        saved = self._load()
        if aid not in saved:
            raise RuntimeError(f"no saved value for {aid}")
        self.write(aid, saved[aid])
        del saved[aid]
        self._saved = saved
        self._store(saved)

    def _current(self, aid):
        dev = self._device()
        value = None if dev is None else _num(dev.get(aid))
        if value is None:
            raise RuntimeError(f"no current reading of {aid}")
        return value

    def _plan(self, aid, value):
        """The (setting, value) writes for one request. The low side yields and never pushes its partner up:
        a discharge limit is clamped to reserve - 5 and a reserve to max charge, so the pair settles. A high side
        lowered under the low side moves the low side down first."""
        if aid == MIN_DISCHARGE:
            return [(aid, min(value, self._current(BACKUP) - 5))]
        if aid == BACKUP:
            value = min(value, self._current(MAX_CHARGE))
            return self._lower_discharge(value) + [(aid, value)]
        if aid == MAX_CHARGE and value < self._current(BACKUP):
            # max charge is at least 50 and the discharge limit at most 30, so the discharge limit never moves here
            return [(BACKUP, value), (aid, value)]
        return [(aid, value)]

    def _lower_discharge(self, reserve):
        """The discharge write that keeps reserve - 5 >= discharge limit, or no write when it already holds."""
        low = self._current(MIN_DISCHARGE)
        return [(MIN_DISCHARGE, reserve - 5)] if low > reserve - 5 else []

    def _set(self, aid, value):
        """Send one setting unless the last status already shows it; an unconfirmed reply raises."""
        dev = self._device()
        if dev is None:
            raise RuntimeError("ecoflow device is not reporting")
        if _num(dev.get(aid)) == value:
            return
        result = self.client.call("ecoflow_set_delta3_setting",
                                  {"sn": SN, "setting": aid, "value": value, "confirmed": True})
        if result.get("confirmed") is not True:
            raise RuntimeError(f"{aid} = {value} was not confirmed by the device")
        dev[aid] = value

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(saved, f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = EcoFlowPlugin()
