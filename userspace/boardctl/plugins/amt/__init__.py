"""boardctl amt plugin: the Intel AMT power state of ms-02-ultra, read from amt-mcp over MCP streamable HTTP.

Two setters send one amt-mcp action each: power_cmd (amt_power) and next_boot_cmd (amt_set_next_boot). A command value
is seq * 100 + index, and an action fires at most once: the operator sends a sequence number not used before for that
key. write() first checks the value (a re-write of the last fired value is a no-op, a bad value or a used sequence is
refused), then reads the bearer before it records anything: with no bearer, or any vault failure, it refuses and
records nothing, so the same value sends once the vault works. Otherwise write() saves the value under root (var/lib/boardctl/amt-fired.json) BEFORE
it queues the send, so a refresh re-write, a restart or a reboot never fires again. A refused write is not a command:
it changes no reading, and the core journals the refusal. The core journals a write as ok when the command is queued;
the outcome readings report what happened after. A threaded plugin's daemon thread amt-send sends queued commands in
order, so write() never waits on the network. Each setter's outcome is read as power_cmd_ok and next_boot_cmd_ok from
the newest command queued for it. 1 only when amt-mcp's reply says the action was applied (amt_power: applied is
exactly true; amt_set_next_boot: target echoes the requested target). 2 when the command was sent and its outcome is
unknown: once the tools/call POST has been handed to the transport, every failure is 2 except a 401 or 403. That covers
a transport error, a non-2xx status, an empty, malformed or non-object body, a JSON-RPC error, every isError but a
named refusal (below), an amt_power reply whose applied is not true, and an amt_set_next_boot reply naming no target or another target.
An isError reads 2 even when AMT may have refused the action outright, such as a non-zero ReturnValue: the plugin
cannot tell that from a lost reply, and 2 asks for a check before a resend. 0 for every other outcome: a failure
before the tools/call POST (the handshake), a 401 or 403 (refused before dispatch), an isError naming one of amt-mcp's
refusals raised before the action request goes to AMT, though a read may have gone first (confirmation_required, power_state_not_available, unknown_device,
unknown_power_action, unknown_boot_option, boot_option_needs_, boot_target_not_allowed, or the bearer gate's
"nothing ran"), and a dropped command. None reads "no outcome known in this run: queued, in flight, or nothing sent since the plugin started". A 2
is logged as "sent, outcome unknown: check the host before resending", since a retry can repeat the action. The
setter's tools/call waits SEND_TIMEOUT_S, since amt_power reads the power state back about 8 s later; the status
poll's amt_status call waits STATUS_TIMEOUT_S, and the handshake requests wait TIMEOUT_S. release(setter) drops every
queued command for that setter unsent, with a WARNING and its
outcome 0. stop() waits at most JOIN_S for the sender, then drops every command still queued, with a WARNING and its
outcome 0: a dropped command is never sent. stop() returns a list the core journals as unconfirmed, then clears it:
"<setter> <value> dropped" for each command dropped unsent by a release within SHUTDOWN_WINDOW_S seconds before stop()
was called, or during stop(); "<setter> <value> outcome unknown" for each outcome that settled to 2 while stop() ran;
"<setter> <value> in flight" for a command still in flight when stop() returns. Older drops were logged when they
happened and are not listed. An unreadable record refuses every write. Claim and read send nothing. A daemon thread
polls amt-mcp every 60 s: initialize, notifications/initialized, then tools/call amt_status. The bearer is the
board-center vault entry amt-mcp-bearer, read in-process and never logged or put in an exception. Helpers are copied
from the ecoflow plugin, not shared: each plugin must turn off alone.
"""
import json
import logging
import os
import queue
import re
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
TIMEOUT_S = 5                         # every handshake request
SEND_TIMEOUT_S = 60                   # the setter's tools/call only: amt_power reads the power state back about 8 s later
STATUS_TIMEOUT_S = 30                 # the amt_status tools/call only, measured 9 s live 2026-12-04
BODY_MAX = 1 << 20                    # the reply body is read at most this far
PERIOD_S = 60                         # a successful poll's period, and the first backoff step
BACKOFF_MAX_S = 3600
STALE_S = 180                         # a reading older than this reads as None
JOIN_S = 2                            # stop() joins the poll thread and the sender at most this long
SHUTDOWN_WINDOW_S = 30                # stop() lists a release this many seconds before it, and every drop during it
SEND_POLL_S = 0.2                     # the idle sender checks for stop this often
VAULT_READ_BOUND_S = 0.5              # a tick never waits longer than this on the vault
VAULT_PATH = "/opt/node-vault-mcp/services"
VAULT_CONFIG = "/etc/boardctl/vault/config.json"
VAULT_ENTRY = "amt-mcp-bearer"
VAULT_ENV_OVERRIDES = ("NVAULT_VAULT_PATH", "NVAULT_MASTER_KEY_FILE")  # copied from config.py so this plugin stays standalone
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


def _tool_doc(result):
    """The tool's JSON object from a tools/call result: structuredContent when given, else the JSON in content[0].text.
    None when the text is not a JSON object."""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return None
    try:
        doc = json.loads(content[0].get("text") or "")
    except (TypeError, ValueError) as err:
        log.debug("tool reply is not JSON error=%s", type(err).__name__)
        return None
    return doc if isinstance(doc, dict) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx is returned as the failure it is, never followed


def _post(url, headers, body, timeout):
    """One POST. Returns (status, text, Mcp-Session-Id or None) for every HTTP status, error ones included."""
    # An empty ProxyHandler stops build_opener adding one that reads http_proxy, so the bearer never reaches a proxy host.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        log.debug("server call bytes=%s", len(body or b""))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(BODY_MAX).decode("utf-8", "replace"), resp.headers.get("Mcp-Session-Id")
    except urllib.error.HTTPError as exc:
        log.debug("server answered an HTTP error status=%s", exc.code)
        return exc.code, exc.read(BODY_MAX).decode("utf-8", "replace"), exc.headers.get("Mcp-Session-Id")


def _json_reply(text):
    """The JSON of a reply: the first data: line of an SSE stream, else the whole body."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


def _sent_reply(status, text):
    """The JSON object of a tools/call reply, read after the command was sent. Every failure raises _OutcomeUnknown
    with a fixed reason, never the reply text."""
    if not 200 <= status < 300:
        raise _OutcomeUnknown(f"HTTP {status}")
    if not text.strip():
        raise _OutcomeUnknown("empty reply")
    try:
        reply = _json_reply(text)
    except (TypeError, ValueError):
        raise _OutcomeUnknown("malformed reply") from None
    if not isinstance(reply, dict):
        raise _OutcomeUnknown("reply is not an object")
    if "error" in reply:
        raise _OutcomeUnknown("JSON-RPC error")
    return reply


PRE_SEND_REFUSAL = re.compile(r"\b(?:confirmation_required|power_state_not_available|unknown_device|unknown_power_action"
                              r"|unknown_boot_option|boot_option_needs_\w+|boot_target_not_allowed)\b|\bnothing ran\b")


def _refused_before_send(result):
    """True only when an isError's text names an amt-mcp refusal raised before the action request goes to AMT: the
    confirmation guard, the offered-states check, the device, action and boot-option validators (amt_write.py,
    amt_tools.py, amt_registry.py), or the bearer gate's "nothing ran" (amt_gate.py). Any other error text, including
    a transport or parse failure while AMT was being called, may follow a delivered request."""
    text = " ".join(str(item.get("text") or "") for item in (result.get("content") or []) if isinstance(item, dict))
    return PRE_SEND_REFUSAL.search(text) is not None


def _read_vault_raw():
    """The amt bearer string from the board-center vault, or None. Every failure reads as None.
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
        token = get_secret_value(VAULT_ENTRY)
    except (Exception, SystemExit) as err:  # no vault, no entry, a vault CLI exit: refused by name, nothing logged
        log.debug("vault read failed error=%s", type(err).__name__)
        return None
    return token if isinstance(token, str) and token else None


class BoundedCall:
    """Runs fn in a worker thread and waits at most the bound. While a call is still blocked, the next call is refused
    at once: a second read is never stacked behind a blocked one, so a stuck vault costs one thread, not one per tick."""

    def __init__(self, fn):
        self.fn = fn
        self._thread = None
        self._lock = threading.Lock()  # the poll thread and the core tick both call in: one handle at a time

    def __call__(self, bound):
        box = {}

        def run():
            try:
                box["value"] = self.fn()
            except BaseException as exc:  # carried back to the caller and re-raised there
                log.debug("bounded call failed error=%s", type(exc).__name__)
                box["error"] = exc

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise TimeoutError("a vault read is still blocked")
            self._thread = threading.Thread(target=run, name="amt-vault-read", daemon=True)
            self._thread.start()
            thread = self._thread
        thread.join(bound)
        if thread.is_alive():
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


class _OutcomeUnknown(Exception):
    """The command was sent and its outcome is unknown: amt-mcp may or may not have acted. str() is a fixed reason."""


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
        self._outbox = queue.Queue()  # commands queued for the sender, in order
        self._sender = None           # the amt-send thread, started lazily by the first queued command
        self._last = {}               # setter -> the newest command queued for it; only its outcome sets the reading
        self._ok = dict.fromkeys(COMMANDS)  # setter -> 1, 0, 2 (sent, outcome unknown) or None
        self._dropped = []            # (clock time, "<setter> <value> dropped") for each command dropped unsent
        self._unknown = []            # "<setter> <value> outcome unknown" for each outcome 2 settled while stop() runs
        self._in_flight = None        # the command the sender is delivering now

    def actuators(self):
        return list(ACTUATORS)

    def read(self):
        self._ensure_thread()
        now = self.clock()
        with self._lock:
            reading = self._poll_reading(now)
        reading.update(self._command_readings())
        return reading

    def _poll_reading(self, now):
        if self._at is None or now - self._at > STALE_S:
            return {key: None for key in KEYS}
        if self._reachable != 1:
            return {"amt.reachable": self._reachable, "amt.power_state": None, "amt.age_s": None}
        return {"amt.reachable": 1, "amt.power_state": self._power, "amt.age_s": int(now - self._ok_at)}

    def _command_readings(self):
        try:
            fired = self._fired_now()
        except Refused:
            log.debug("fired record not read")
            fired = {}  # an unreadable record reads as no value, and every write is refused
        with self._lock:
            ok = dict(self._ok)
        return {"power_cmd": fired.get("power_cmd"), "next_boot_cmd": fired.get("next_boot_cmd"),
                "power_cmd_ok": ok["power_cmd"], "next_boot_cmd_ok": ok["next_boot_cmd"]}

    def claim(self, actuator_id):
        self._fired_now()  # loads the record; sends nothing

    def write(self, actuator_id, value):
        if actuator_id not in COMMANDS:
            raise ValueError(f"amt has no actuator {actuator_id}")
        command = self._spend(actuator_id, value)  # a Refused propagates: a refused write is not a command
        if command is None:
            return  # the refresh re-write, or the re-write after a reboot: already acted on, nothing queued
        with self._lock:
            self._last[actuator_id] = command
            self._ok[actuator_id] = None
        if not self._threaded:
            failure = self._deliver(command)
            if failure is not None:
                raise failure from None
            return
        self._ensure_sender()
        self._outbox.put(command)
        if self._stop.is_set():
            self._drain()  # stopped: a command queued now would never be sent, so it is dropped here

    def _spend(self, actuator_id, value):
        """Checks the value and records it as fired. Returns the command to send, or None for a no-op re-write."""
        fired = self._fired_now()
        if value == fired.get(actuator_id):
            return None  # the refresh re-write, or the re-write after a reboot
        table, tool, arg = COMMANDS[actuator_id]
        if value // 100 < 1 or value % 100 >= len(table):
            raise Refused(f"amt {actuator_id} {value}: not a command (seq*100 + index)")
        used = fired.get(actuator_id, 0)
        if value // 100 <= used // 100:
            raise Refused(f"amt {actuator_id} {value}: sequence {used // 100} already used")
        try:
            bearer = self.vault()
        except Exception as err:  # OwnerActive or any vault failure: no bearer, so nothing is recorded or queued
            log.debug("no bearer, nothing is sent error=%s", type(err).__name__)
            bearer = None
        if bearer is None:
            raise Refused("no amt bearer")
        updated = {**fired, actuator_id: value}
        try:
            self._store(updated)  # the record before the send: a command is spent before it can be sent
        except Exception as exc:
            raise Refused(f"amt fired-record not saved: {type(exc).__name__}") from None
        self._fired = updated
        action = table[value % 100]
        return {"aid": actuator_id, "value": value, "action": action, "tool": tool, "bearer": bearer,
                "arguments": {"device": DEVICE, arg: action, "confirmed": True}}

    def _deliver(self, command):
        """Sends one command and settles its outcome. Returns the Refused for a failure that reads 0 (refused before
        dispatch, or before anything ran), or None: an outcome 2 is not a Refused, since the request was sent."""
        tool, value = command["tool"], command["value"]
        try:
            result = self._send(command["bearer"], tool, command["arguments"])
        except Exception as exc:  # the type name only: the text may hold the request or the reply
            if isinstance(exc, _OutcomeUnknown):
                log.warning("amt: %s %s (cmd %d) sent, outcome unknown: check the host before resending (%s)",
                            tool, command["action"], value, exc)
                self._outcome(command, 2)
                return None
            if isinstance(exc, _AuthRefused):
                with self._lock:
                    self._auth_stopped = True
                failure = Refused(f"amt {tool} refused the bearer (HTTP {exc.status})")
            else:
                failure = Refused(f"amt {tool} failed: {type(exc).__name__}")
            log.warning("amt: %s %s (cmd %d) failed (%s)", tool, command["action"], value, type(exc).__name__)
            self._outcome(command, 0)
            return failure
        log.info("amt: sent %s %s (cmd %d)", tool, command["action"], value)
        self._outcome(command, self._applied(command, result))
        return None

    def _applied(self, command, result):
        """1 only when amt-mcp's reply says the command was applied: amt_power's applied is exactly true, and
        amt_set_next_boot's target echoes the requested one. Any other amt_power applied, or an amt_set_next_boot reply
        naming no target or another target, is 2: the request was sent and its outcome is not confirmed."""
        doc = _tool_doc(result)
        if command["tool"] == "amt_power":
            if doc is not None and doc.get("applied") is True:
                return 1
            ret = doc.get("return_value", "unknown") if doc is not None else "unparseable"
            log.warning("amt: amt_power %s (cmd %d) sent, outcome unknown: check the host before resending "
                        "(return_value %s)", command["action"], command["value"], ret)
            return 2
        target = doc.get("target") if doc is not None else None
        if target == command["action"]:
            return 1
        # sent, but the reply does not confirm the requested target: the same unknown as amt_power's
        log.warning("amt: amt_set_next_boot %s (cmd %d) sent, outcome unknown: check the host before resending "
                    "(reply target %s)", command["action"], command["value"], target)
        return 2

    def _outcome(self, command, ok):
        """Sets the setter's reading, but only while this command is still the newest queued for it."""
        with self._lock:
            if self._in_flight is command:  # settled: no longer in flight, in the same hold that may list it below
                self._in_flight = None
            if self._last.get(command["aid"]) is command:
                self._ok[command["aid"]] = ok
            if ok == 2 and self._stop.is_set():
                self._unknown.append(f"{command['aid']} {command['value']} outcome unknown")

    def _ensure_sender(self):
        with self._lock:
            if self._sender is None:
                self._sender = threading.Thread(target=self._run_sender, name="amt-send", daemon=True)
                self._sender.start()

    def _run_sender(self):
        while not self._stop.is_set():
            try:
                command = self._outbox.get(timeout=SEND_POLL_S)
            except queue.Empty:
                continue  # five looks a second: a line for each would bury the rest
            if self._stop.is_set():
                self._drop(command, "plugin stopped")
                return
            with self._lock:
                self._in_flight = command
            try:
                self._deliver(command)
            finally:
                with self._lock:
                    self._in_flight = None

    def _drain(self):
        while True:
            try:
                command = self._outbox.get_nowait()
            except queue.Empty:
                log.debug("send queue is drained")
                return
            self._drop(command, "plugin stopped")

    def _drop(self, command, reason):
        with self._lock:
            self._dropped.append((self.clock(), f"{command['aid']} {command['value']} dropped"))
        self._outcome(command, 0)
        log.warning("amt: %s %d not sent (%s)", command["aid"], command["value"], reason)

    def release(self, actuator_id):
        """Drops every queued, not-yet-taken command for this setter: each is unsent, with outcome 0 and a WARNING.
        The record is not touched, so a released value stays spent and is never sent again. A command the sender
        has already taken cannot be recalled: it is still sent, and its outcome is set as usual."""
        kept = []
        while True:
            try:
                command = self._outbox.get_nowait()
            except queue.Empty:
                log.debug("send queue is drained at a release")
                break
            if command["aid"] == actuator_id:
                self._drop(command, "released")
            else:
                kept.append(command)
        for command in kept:  # back in their original order; only the sender takes from the queue
            self._outbox.put(command)

    def stop(self):
        """Waits at most JOIN_S for the sender, drops what is still queued, and returns the sends the core journals as
        unconfirmed, then clears the list: the drops by a release within SHUTDOWN_WINDOW_S before this call or during
        it, the outcomes 2 settled while it ran, then the command still in flight when it returns."""
        stop_at = self.clock()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(JOIN_S)
        if self._sender is not None:
            self._sender.join(JOIN_S)
        self._drain()
        cutoff = stop_at - SHUTDOWN_WINDOW_S
        with self._lock:
            reported = [text for at, text in self._dropped if at >= cutoff] + self._unknown
            self._dropped, self._unknown = [], []
            if self._in_flight is not None:
                reported.append(f"{self._in_flight['aid']} {self._in_flight['value']} in flight")
        return reported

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
        except Exception as err:  # OwnerActive or any vault failure: no bearer this tick
            log.debug("no bearer this tick error=%s", type(err).__name__)
            return None

    def _log_once(self, key, message):
        if key not in self._logged:
            self._logged.add(key)
            log.warning(message)

    def _call(self, bearer, session, message, timeout=TIMEOUT_S, sent=False):
        """One POST. Returns (reply or None for an empty reply, session id). A 401 or 403 raises _AuthRefused. With
        sent=True, every failure after the POST is handed to the transport raises _OutcomeUnknown (not a 401 or 403)."""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": "Bearer " + bearer}
        if session:
            headers["Mcp-Session-Id"] = session
        try:
            status, text, new_session = self.transport(ENDPOINT, headers, json.dumps(message).encode(), timeout)
        except Exception as exc:
            if not sent:
                raise
            raise _OutcomeUnknown(type(exc).__name__) from None
        if status in (401, 403):
            raise _AuthRefused(status)
        session = new_session or session
        if sent:
            return _sent_reply(status, text), session
        if not 200 <= status < 300:
            raise RuntimeError(f"HTTP {status}")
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
        reply, _ = self._call(bearer, session, STATUS, STATUS_TIMEOUT_S)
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
        """One setter command: the handshake, then tools/call with confirmed=True. A failure before the tools/call POST
        raises plainly (outcome 0); after it, every failure but a 401 or 403 or a named pre-send refusal is an
        _OutcomeUnknown. Returns the
        tools/call result, which _applied reads."""
        session = self._open(bearer)
        reply, _ = self._call(bearer, session, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                "params": {"name": name, "arguments": arguments}}, SEND_TIMEOUT_S,
                              sent=True)
        result = reply.get("result")
        if not isinstance(result, dict):
            raise _OutcomeUnknown("reply has no result")
        if result.get("isError"):
            if _refused_before_send(result):
                raise RuntimeError("tool refused before the action request went to AMT")
            raise _OutcomeUnknown("tool error not shown to precede the send")
        return result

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
            log.debug("no fired record yet")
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
