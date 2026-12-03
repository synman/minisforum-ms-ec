"""boardctl amt plugin: the Intel AMT power state of ms-02-ultra, read from amt-mcp over MCP streamable HTTP.

Two setters send one amt-mcp action each: power_cmd (amt_power) and next_boot_cmd (amt_set_next_boot). A command value
is seq * 100 + index, and an action fires at most once: the operator sends a sequence number not used before for that
key. The last value acted on is saved under root (var/lib/boardctl/amt-fired.json) BEFORE the send, so a refresh
re-write, a restart or a reboot never fires again. An unreadable record refuses every write. Release, claim, stop and
read send nothing. A daemon thread polls amt-mcp every 60 s: initialize, notifications/initialized, then tools/call
amt_status. The bearer is the board-center vault entry amt-mcp-bearer, read in-process and never logged or put in an
exception. Helpers are copied from the ecoflow plugin, not shared: each plugin must turn off alone.
"""
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused

log = logging.getLogger("boardctl.amt")

ENDPOINT = "https://amt.shellware.com/mcp"
DEVICE = "ms-02-ultra"
PROTOCOL = "2025-06-18"
TIMEOUT_S = 5                         # every request
BODY_MAX = 1 << 20                    # the reply body is read at most this far
PERIOD_S = 60                         # a successful poll's period, and the first backoff step
BACKOFF_MAX_S = 3600
STALE_S = 180                         # a reading older than this reads as None
JOIN_S = 2                            # stop() joins the poll thread at most this long
VAULT_READ_BOUND_S = 0.5              # a tick never waits longer than this on the vault
VAULT_PATH = "/opt/node-vault-mcp/services"
VAULT_CONFIG = "/etc/boardctl/vault/config.json"
VAULT_ENTRY = "amt-mcp-bearer"
KEYS = ("amt.reachable", "amt.power_state", "amt.age_s")
FIRED = "var/lib/boardctl/amt-fired.json"  # under root: the last command value acted on, per setter
POWER_ACTIONS = ("restart", "shutdown", "power_cycle", "shutdown_hard_graceful", "power_cycle_hard_graceful",
                 "power_on", "sleep_light", "sleep_deep", "hibernate", "immediate_power_cycle", "immediate_shutdown",
                 "hard_power_off", "hard_power_cycle", "hard_reset", "nmi")
BOOT_TARGETS = ("bios_setup", "pxe", "hard_disk", "cd_ider", "floppy_ider", "diagnostic", "clear")
CMD_MAX = 10**9 - 1
COMMANDS = {  # setter -> (its table, the amt-mcp tool, the tool's argument name)
    "power_cmd": (POWER_ACTIONS, "amt_power", "action"),
    "next_boot_cmd": (BOOT_TARGETS, "amt_set_next_boot", "target"),
}
ACTUATORS = (
    Actuator("power_cmd", "cmd:" + ",".join(POWER_ACTIONS), 0, CMD_MAX, "handback", untargeted="firmware"),
    Actuator("next_boot_cmd", "cmd:" + ",".join(BOOT_TARGETS), 0, CMD_MAX, "handback", untargeted="firmware"),
)
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "boardctl", "version": "1"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
STATUS = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
    "name": "amt_status", "arguments": {"device": DEVICE}}}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx is returned as the failure it is, never followed


def _post(url, headers, body, timeout):
    """One POST. Returns (status, text, Mcp-Session-Id or None) for every HTTP status, error ones included."""
    # An empty ProxyHandler stops build_opener adding one that reads http_proxy, so the bearer never reaches a proxy host.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(BODY_MAX).decode("utf-8", "replace"), resp.headers.get("Mcp-Session-Id")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(BODY_MAX).decode("utf-8", "replace"), exc.headers.get("Mcp-Session-Id")


def _json_reply(text):
    """The JSON of a reply: the first data: line of an SSE stream, else the whole body."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


def _read_vault_raw():
    """The amt bearer string from the board-center vault, or None. Every failure reads as None.
    NVAULT_CONFIG is the core's own store selector: it is set only when absent, and a value naming another path
    raises OwnerActive rather than being overwritten."""
    current = os.environ.get("NVAULT_CONFIG")
    if current is None:
        os.environ["NVAULT_CONFIG"] = VAULT_CONFIG
    elif current != VAULT_CONFIG:
        raise OwnerActive(f"NVAULT_CONFIG names {current}, not {VAULT_CONFIG}: refusing to change the process's vault store")
    try:
        if VAULT_PATH not in sys.path:  # appended, never first: its secrets.py CLI would shadow the stdlib secrets module
            sys.path.append(VAULT_PATH)
        from vault_secrets.core import get_secret_value
        token = get_secret_value(VAULT_ENTRY)
    except (Exception, SystemExit):  # no vault, no entry, a vault CLI exit: refused by name, nothing logged
        return None
    return token if isinstance(token, str) and token else None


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
                box["error"] = exc

        self._thread = threading.Thread(target=run, name="amt-vault-read", daemon=True)
        self._thread.start()
        self._thread.join(bound)
        if self._thread.is_alive():
            raise TimeoutError("the vault read did not finish within its bound")
        if "error" in box:
            raise box["error"]
        return box.get("value")


_VAULT_READ = BoundedCall(lambda: _read_vault_raw())


def vault_bearer():
    """The amt bearer from the vault, read with a bound of VAULT_READ_BOUND_S. A read that times out, or one still
    blocked from an earlier tick, is OwnerActive: the tick is never held by the vault."""
    try:
        return _VAULT_READ(VAULT_READ_BOUND_S)
    except TimeoutError:
        raise OwnerActive("the board-center vault read timed out; the amt bearer is not available this tick") from None


class _AuthRefused(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class AmtPlugin(Plugin):
    name = "amt"
    default_enabled = False

    def __init__(self, transport=_post, vault=vault_bearer, clock=time.monotonic, threaded=True, root="/"):
        self.transport = transport    # (url, headers, body, timeout) -> (status, text, session id or None)
        self.vault = vault            # () -> bearer string or None
        self.clock = clock
        self.root = root              # the filesystem root the fired record lives under
        self._threaded = threaded
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._reachable = None        # 1, 0, or None (no bearer, or nothing polled yet)
        self._power = None            # the AMT power state code when reachable
        self._at = None               # monotonic time of the last poll outcome
        self._ok_at = None            # monotonic time of the last successful poll
        self._failures = 0            # consecutive failed polls; sets the backoff
        self._next_at = 0.0           # monotonic time of the next poll
        self._auth_stopped = False    # a 401 or 403 stops polling until the plugin restarts
        self._logged = set()
        self._fired = None            # setter -> the last command value acted on; None until the record is loaded

    def actuators(self):
        return list(ACTUATORS)

    def read(self):
        self._ensure_thread()
        now = self.clock()
        with self._lock:
            reading = self._poll_reading(now)
        reading.update(self._fired_readings())
        return reading

    def _poll_reading(self, now):
        if self._at is None or now - self._at > STALE_S:
            return {key: None for key in KEYS}
        if self._reachable != 1:
            return {"amt.reachable": self._reachable, "amt.power_state": None, "amt.age_s": None}
        return {"amt.reachable": 1, "amt.power_state": self._power, "amt.age_s": int(now - self._ok_at)}

    def _fired_readings(self):
        try:
            fired = self._fired_now()
        except Refused:
            fired = {}  # an unreadable record reads as no value, and every write is refused
        return {"power_cmd": fired.get("power_cmd"), "next_boot_cmd": fired.get("next_boot_cmd")}

    def claim(self, actuator_id):
        self._fired_now()  # loads the record; sends nothing

    def write(self, actuator_id, value):
        if actuator_id not in COMMANDS:
            raise ValueError(f"amt has no actuator {actuator_id}")
        fired = self._fired_now()
        if value == fired.get(actuator_id):
            return  # the refresh re-write, or the re-write after a reboot: already acted on, nothing sent
        table, tool, arg = COMMANDS[actuator_id]
        if value // 100 < 1 or value % 100 >= len(table):
            raise Refused(f"amt {actuator_id} {value}: not a command (seq*100 + index)")
        used = fired.get(actuator_id, 0)
        if value // 100 <= used // 100:
            raise Refused(f"amt {actuator_id} {value}: sequence {used // 100} already used")
        updated = {**fired, actuator_id: value}
        try:
            self._store(updated)  # the record first: a command is spent before it can be sent
        except Exception as exc:
            raise Refused(f"amt fired-record not saved: {type(exc).__name__}") from None
        self._fired = updated
        try:
            bearer = self.vault()
        except Exception:  # OwnerActive or any vault failure: no bearer, the command stays spent
            bearer = None
        if bearer is None:
            raise Refused("no amt bearer")
        action = table[value % 100]
        try:
            self._send(bearer, tool, {"device": DEVICE, arg: action, "confirmed": True})
        except _AuthRefused as exc:
            with self._lock:
                self._auth_stopped = True
            raise Refused(f"amt {tool} refused the bearer (HTTP {exc.status})") from None
        except Exception as exc:  # the type name only: the text may hold the request or the reply
            raise Refused(f"amt {tool} failed: {type(exc).__name__}") from None
        log.info("amt: sent %s %s (cmd %d)", tool, action, value)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(JOIN_S)

    def poll_once(self, now):
        """One poll: the bearer, then the MCP calls. Sets the next poll time; never raises."""
        with self._lock:
            if self._auth_stopped:
                return
        bearer = self._bearer()
        if bearer is None:
            with self._lock:
                self._store_poll(None, None, now)
                self._next_at = now + PERIOD_S
            self._log_once("vault", f"amt: no bearer in the board-center vault entry {VAULT_ENTRY}; readings are None")
            return
        try:
            code = self._fetch(bearer)
        except _AuthRefused as exc:
            with self._lock:
                self._auth_stopped = True
                self._store_poll(0, None, now)
            self._log_once("auth", f"amt: amt-mcp refused the bearer (HTTP {exc.status}); polling stopped until the plugin restarts")
            return
        except Exception as exc:  # the type name only: the text may hold the request
            with self._lock:
                self._failures += 1
                delay = min(PERIOD_S * 2 ** (self._failures - 1), BACKOFF_MAX_S)
                self._store_poll(0, None, now)
                self._next_at = now + delay
            log.warning("amt: poll failed (%s); next poll in %d s", type(exc).__name__, delay)
            return
        with self._lock:
            self._failures = 0
            self._store_poll(1, code, now, ok=True)
            self._next_at = now + PERIOD_S

    def _store_poll(self, reachable, power, now, ok=False):
        self._reachable, self._power, self._at = reachable, power, now
        if ok:
            self._ok_at = now

    def _bearer(self):
        try:
            return self.vault()
        except Exception:  # OwnerActive or any vault failure: no bearer this tick, nothing logged
            return None

    def _log_once(self, key, message):
        if key not in self._logged:
            self._logged.add(key)
            log.warning(message)

    def _call(self, bearer, session, message):
        """One POST. Returns (reply or None for an empty reply, session id). A 401 or 403 raises _AuthRefused."""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": "Bearer " + bearer}
        if session:
            headers["Mcp-Session-Id"] = session
        status, text, new_session = self.transport(ENDPOINT, headers, json.dumps(message).encode(), TIMEOUT_S)
        if status in (401, 403):
            raise _AuthRefused(status)
        if not 200 <= status < 300:
            raise RuntimeError(f"HTTP {status}")
        session = new_session or session
        if not text.strip():
            return None, session
        return _json_reply(text), session

    def _open(self, bearer):
        """initialize then notifications/initialized. Returns the session id."""
        reply, session = self._call(bearer, None, INITIALIZE)
        if reply is None or "error" in reply:
            raise RuntimeError("initialize refused")
        _, session = self._call(bearer, session, INITIALIZED)
        return session

    def _fetch(self, bearer):
        session = self._open(bearer)
        reply, _ = self._call(bearer, session, STATUS)
        if reply is None or "error" in reply:
            raise RuntimeError("tools/call refused")
        result = reply.get("result")
        if not isinstance(result, dict) or result.get("isError"):
            raise RuntimeError("amt_status returned an error")
        content = result.get("content")
        if not isinstance(content, list) or not content or not isinstance(content[0], dict):
            raise RuntimeError("amt_status returned no content")
        doc = json.loads(content[0].get("text") or "")
        power = doc.get("power") if isinstance(doc, dict) else None
        code = power.get("code") if isinstance(power, dict) else None
        if not isinstance(code, int) or isinstance(code, bool):
            raise RuntimeError("amt_status has no integer power code")
        return code

    def _send(self, bearer, name, arguments):
        """One setter command: the handshake, then tools/call with confirmed=True. Any refusal raises."""
        session = self._open(bearer)
        reply, _ = self._call(bearer, session, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                "params": {"name": name, "arguments": arguments}})
        if reply is None or "error" in reply:
            raise RuntimeError("tools/call refused")
        result = reply.get("result")
        if not isinstance(result, dict) or result.get("isError"):
            raise RuntimeError("tool returned an error")

    def _fired_path(self):
        return os.path.join(self.root, FIRED)

    def _fired_now(self):
        """The fired record, loaded once. An unreadable record raises Refused on every call until the file is fixed."""
        if self._fired is None:
            self._fired = self._load_fired()
        return self._fired

    def _load_fired(self):
        try:
            with open(self._fired_path()) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as exc:  # the type name only: nothing from the file is put in the message
            raise Refused(f"amt fired-record unreadable: {type(exc).__name__}") from None
        if not isinstance(doc, dict) or not all(k in COMMANDS and type(v) is int for k, v in doc.items()):
            raise Refused("amt fired-record unreadable: not an object of setter to integer")
        return doc

    def _store(self, doc):
        """Atomic save: a tmp file, flushed and fsynced, then replaced, as nvml_gpu does."""
        path = self._fired_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _ensure_thread(self):
        if not self._threaded:
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="amt-poll", daemon=True)
                self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                if self._auth_stopped:
                    return
                due = self._next_at
            now = self.clock()
            if now >= due:
                self.poll_once(now)
                with self._lock:
                    due = self._next_at
            self._stop.wait(min(PERIOD_S, max(0.0, due - self.clock())))


PLUGIN = AmtPlugin()
