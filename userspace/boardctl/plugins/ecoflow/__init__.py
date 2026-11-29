"""boardctl ecoflow plugin: the DELTA 3 1500 power station's charge, discharge and output settings through the operator's ecoflow-mcp server.

Actuators: max_charge_soc, min_discharge_soc and backup_reserve_soc, which keep min_discharge_soc + 5 <= backup_reserve_soc
<= max_charge_soc; ac_charge_watts; the 0/1 switches ac_output, xboost, car_charger, dc_output and quiet_mode; and
car_input_current_ma. Each setting reads its own readback key: ecoflow_get_status for the SOC limits and the three output
switches, ecoflow_get_quotas for xboost (mppt.cfgAcXboost), quiet_mode (mppt.beepState, 1 = quiet), ac_charge_watts
(mppt.cfgChgWatts) and car_input_current_ma (mppt.dcChgCurrent). Mapping read from the server's riversettings.go and
delta3settings.go: the DELTA 3 uses the RIVER 2 rows.

Threading: a daemon thread refreshes both calls every POLL_S seconds with a READ_TIMEOUT_S timeout per request. read()
only returns the last good result and makes no call; it goes None after STALE_S. write and release call the server
directly with a WRITE_TIMEOUT_S timeout. An unreachable or offline device is OwnerActive, a retry, never a fault.

Pairs: the low side yields. A discharge write is clamped to reserve - 5 and a reserve write to max charge. A claimed
partner may be moved to keep the pair; an unclaimed partner is never moved. Release restores the prior the same way,
moving a claimed partner up or down when the prior needs it, and that partner's own release restores its prior after.

A backup_reserve_soc write turns the device's energy management on. Release does not turn it off.

ac_output has floor 1, not the setting's 0: the DELTA 3 1500 feeds the Ultra, whose AC sockets power the Ultra itself,
so boardctl never switches them off.
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

SN = "D361ZAH59GCE1104"
URL = "https://ecoflow.shellware.com/mcp"
PROTOCOL = "2025-06-18"
READ_TIMEOUT_S = 10   # the refresh thread: up to four requests a refresh
WRITE_TIMEOUT_S = 5   # write and release run on the board's tick path
POLL_S = 15           # the cloud is slow and rate-limited: one refresh at most this often
STALE_S = 120         # a last good result older than this reads None
VAULT_PATH = "/opt/node-vault-mcp/services"
BEARER_KEY = "ecoflow-mcp-bearer"
SAVED = os.path.join("var", "lib", "boardctl", "ecoflow-saved.json")  # StateDirectory: a restart keeps the first prior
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
PAIR = (MIN_DISCHARGE, BACKUP, MAX_CHARGE)  # the order downs are written in; ups go in reverse
BELOW = {MIN_DISCHARGE: BACKUP, BACKUP: MAX_CHARGE}
# setting -> the status field that holds its current value (booleans read as 1 or 0)
STATUS_FIELD = {MAX_CHARGE: "max_charge_soc_percent", MIN_DISCHARGE: "min_discharge_soc_percent",
                BACKUP: "backup_reserve_soc_percent", "ac_output": "ac_output_enabled",
                "dc_output": "dc_output_enabled", "car_charger": "car_output_enabled"}
# setting -> the quota key that holds its current value, read by ecoflow_get_quotas
QUOTA_KEY = {"xboost": "mppt.cfgAcXboost", "quiet_mode": "mppt.beepState", "ac_charge_watts": "mppt.cfgChgWatts",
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
    """Streamable-HTTP MCP client: initialize once and reuse the session; re-initialize once on a stale session.
    One client is used by one thread: the refresh thread and the tick path each own a client and so a session."""

    def __init__(self, token, transport=_http):
        self.token = token
        self.transport = transport
        self.session = None
        self._ids = 0

    def _next_id(self):
        self._ids += 1
        return self._ids

    def _post(self, payload, bearer, timeout):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {bearer}"}
        if self.session is not None:
            headers["Mcp-Session-Id"] = self.session
        try:
            return self.transport(URL, headers, json.dumps(payload).encode(), timeout)
        except Exception as exc:  # the exception text is not repeated: it may hold request details
            raise McpError(f"ecoflow-mcp unreachable ({type(exc).__name__})") from None

    def _initialize(self, bearer, timeout):
        self.session = None
        req_id = self._next_id()
        status, headers, text = self._post({"jsonrpc": "2.0", "id": req_id, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "boardctl-ecoflow", "version": "1"}}}, bearer, timeout)
        if status >= 300:
            raise McpError(f"ecoflow-mcp initialize refused (HTTP {status})")
        if "error" in _rpc_reply(text, req_id):
            raise McpError("ecoflow-mcp initialize failed")
        self.session = _header(headers, "Mcp-Session-Id")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, bearer, timeout)

    def call(self, tool, arguments, timeout=READ_TIMEOUT_S):
        """Call one tool and return its JSON object. Raises McpError on transport, HTTP, RPC or isError failure."""
        bearer = self.token()
        if not bearer:
            raise McpError("no ecoflow-mcp bearer on this host")
        if self.session is None:
            self._initialize(bearer, timeout)
        reinitialized = False
        while True:
            req_id = self._next_id()
            status, _, text = self._post({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                                          "params": {"name": tool, "arguments": arguments}}, bearer, timeout)
            if status in (400, 404) and not reinitialized:  # a stale session: one fresh handshake, one retry
                reinitialized = True
                self._initialize(bearer, timeout)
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
    """Online, with device data no older than STALE_S. An offline or stale device reads None for every value."""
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

    def __init__(self, root="/", token=_vault_token, transport=_http, clock=time.monotonic, threaded=True):
        self.root = root
        self.token = token
        self.clock = clock
        self.reader = McpClient(token, transport)  # the refresh thread's own session
        self.writer = McpClient(token, transport)  # the tick path's own session: write and release
        self._threaded = threaded
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._dev = None      # the last good device record, every setting's live value merged in
        self._fetched = None  # clock time of the last good refresh
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def actuators(self):
        return [Actuator(aid, unit, lo, hi, "handback", untargeted="hold", below=BELOW.get(aid, ""))
                for aid, (lo, hi, unit) in SPEC.items()]

    def _ensure_thread(self):
        if not self._threaded:
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="ecoflow-refresh", daemon=True)
                self._thread.start()

    def _loop(self):
        while True:
            self.refresh()
            if self._stop.wait(POLL_S):
                return

    def stop(self):
        self._stop.set()

    def refresh(self):
        """One status and one quota fetch, both or neither. A failure keeps the last good result, which goes stale."""
        try:
            status = self.reader.call("ecoflow_get_status", {"sn": SN})
            quotas = self.reader.call("ecoflow_get_quotas", {"sn": SN, "keys": list(QUOTA_KEY.values())})
        except McpError:
            return False
        mine = next((d for d in status.get("devices") or [] if isinstance(d, dict) and d.get("sn") == SN), None)
        if mine is None:
            return False
        dev = dict(mine)
        for aid, field in STATUS_FIELD.items():
            dev[aid] = mine.get(field)
        values = quotas.get("quotas") or {}
        for aid, key in QUOTA_KEY.items():
            dev[aid] = values.get(key)
        with self._lock:
            self._dev = dev
            self._fetched = self.clock()
        return True

    def _cached(self):
        """The last good device record and its age, or (None, age) when it is older than STALE_S."""
        with self._lock:
            dev, fetched = self._dev, self._fetched
        if dev is None:
            return None, None
        age = self.clock() - fetched
        return (dev, age) if age <= STALE_S else (None, age)

    def read(self):
        self._ensure_thread()  # started by the first read, so a plugin that is off never polls the server
        dev, age = self._cached()
        out = {"online": 0, "age_s": None if age is None else round(age, 1)}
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
        dev, _ = self._cached()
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
        self._claimed.add(aid)

    def prior(self, aid):
        return self._saved.get(aid)

    def write(self, aid, value):
        self._move(aid, _coerce(aid, value), releasing=False)

    def release(self, aid):
        saved = self._load()
        if aid not in saved:
            raise RuntimeError(f"no saved value for {aid}")
        self._move(aid, _coerce(aid, saved[aid]), releasing=True)
        self._claimed.discard(aid)
        del saved[aid]
        self._saved = saved
        self._store(saved)

    def _move(self, aid, value, releasing):
        """Send the writes for one request. An unreachable or offline device is an owner's absence: OwnerActive."""
        try:
            dev, _ = self._cached()
            if dev is None or not _fresh(dev):
                raise OwnerActive(f"ecoflow device {SN} is offline or its data is stale")
            for key, target in self._plan(aid, value, releasing, dev):
                if _num(dev.get(key)) == target:
                    continue
                result = self.writer.call("ecoflow_set_delta3_setting",
                                          {"sn": SN, "setting": key, "value": target, "confirmed": True},
                                          timeout=WRITE_TIMEOUT_S)
                if result.get("confirmed") is not True:
                    raise RuntimeError(f"{key} = {target} was not confirmed by the device")
                with self._lock:
                    dev[key] = target
        except McpError as exc:
            raise OwnerActive(str(exc)) from None

    def _plan(self, aid, value, releasing, dev):
        """The (setting, value) writes for one request, in an order that keeps the pair consistent: downs first in
        PAIR order, then ups in reverse. A write never raises a partner; a release may move a claimed partner either way.
        An unclaimed partner is never moved, and the requested key yields to it."""
        if aid not in PAIR:
            return [(aid, value)]
        cur = {k: _num(dev.get(k)) for k in PAIR}
        if any(v is None for v in cur.values()):
            raise RuntimeError("no current reading of the discharge, reserve and charge limits")
        new = dict(cur)
        new[aid] = value

        def movable(key, up):
            return key != aid and key in self._claimed and (releasing or not up)

        for _ in range(3):
            if new[MIN_DISCHARGE] + 5 > new[BACKUP]:
                if movable(BACKUP, up=True):
                    new[BACKUP] = new[MIN_DISCHARGE] + 5
                elif movable(MIN_DISCHARGE, up=False) or aid == MIN_DISCHARGE:
                    new[MIN_DISCHARGE] = new[BACKUP] - 5
                else:
                    new[BACKUP] = new[MIN_DISCHARGE] + 5
            if new[BACKUP] > new[MAX_CHARGE]:
                if movable(MAX_CHARGE, up=True):
                    new[MAX_CHARGE] = new[BACKUP]
                elif movable(BACKUP, up=False) or aid == BACKUP:
                    new[BACKUP] = new[MAX_CHARGE]
                else:
                    new[MAX_CHARGE] = new[BACKUP]
        if not new[MIN_DISCHARGE] + 5 <= new[BACKUP] <= new[MAX_CHARGE]:
            raise RuntimeError("no order of writes keeps min discharge + 5 <= backup reserve <= max charge")
        keys = [k for k in PAIR if k == aid or new[k] != cur[k]]
        downs = [k for k in PAIR if k in keys and new[k] < cur[k]]
        ups = [k for k in reversed(PAIR) if k in keys and new[k] >= cur[k]]
        return [(k, new[k]) for k in downs + ups]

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
