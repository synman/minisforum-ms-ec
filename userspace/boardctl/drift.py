"""Firmware drift guard: reads a firmware string from a file, compares it with the recorded value, and turns
the plugins named by a mismatching check off.

Class Feature. Its one switch would be its own unit; no unit ships yet, so it runs only when started by hand. The module is removable alone: nothing
imports it, and it imports nothing from core, policy, api or plugins.
Run: python3 -m userspace.boardctl.drift [--socket PATH] [--once]

It is an API client of the boardctl daemon. Each loop it reads its config from status["clients"]["drift"]
and sends plugin ops only. In memory only, per check: last, the last result (match, mismatch, unreadable,
or None before the first read); and the set of problems already logged.

State model and invariants (the tests pin each one):
  D1 the guard never sends enabled true; it only turns plugins off, and the operator turns them back on.
  D2 on mismatch, each named plugin whose status state is neither "off" nor "skipped" gets op plugin,
     enabled false, and reason "drift: <name> read <value>, recorded <expect>" cut to 200 characters. An off
     plugin gets nothing. A plugin skipped this loop (state "skipped", not loaded; core refuses a plugin op
     for it) is spared and logged once.
  D3 match and unreadable send nothing. unreadable is logged once per check until its result changes.
  D4 a socket failure ends that loop with a log line. A refused op (ok false) is logged and the loop goes on
     to the next plugin and check, not the end of the loop. A refusal's log line re-arms when that plugin's
     next op succeeds. The problem-log set holds at most 256 keys, oldest dropped. The process never ends;
     the next loop retries from a fresh status.
  D5 one status read per loop, before any check. A plugin the status does not list is skipped and logged once.
Missing or malformed config: nothing is done that loop, and each distinct problem is logged once.
"""
import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import threading

log = logging.getLogger("boardctl.drift")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S = 5.0
REPLY_CAP = 1 << 20  # the longest daemon reply line read; a longer one is refused, never buffered
DEFAULT_PERIOD_S, MIN_PERIOD_S = 60, 10
MAX_PERIOD_S = 86400  # one day: a wait on a far larger period overflows and kills the loop
READ_CAP = 64 * 1024
REASON_CAP = 200
LOG_CAP = 256  # problem-log keys kept; the oldest is dropped beyond it
CHECK_FIELDS = {"name", "path", "regex", "expect", "plugins"}


class ClientError(Exception):
    """The socket is unreachable, the reply is malformed, or the daemon refused the request."""


class Refused(ClientError):
    """The daemon answered ok false to this one request. The socket is fine, so the loop goes on."""


class ConfigError(Exception):
    """A config the guard refuses; the message names the first fault."""


class Client:
    """One request, one reply, over the daemon's Unix socket. A copy of policy.Client.call, so the module stands alone."""

    def __init__(self, path=DEFAULT_SOCKET):
        self.path = path

    def call(self, req):
        """Raises Refused on ok false, and ClientError on a socket failure or a malformed reply."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                log.debug("daemon call op=%s", req.get("op"))
                sock.settimeout(TIMEOUT_S)
                sock.connect(self.path)
                sock.sendall((json.dumps(req) + "\n").encode())
                with sock.makefile("rb") as stream:
                    line = stream.readline(REPLY_CAP + 1)
        except OSError as exc:
            raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
        if len(line) > REPLY_CAP:
            raise ClientError("reply too long")
        try:
            reply = json.loads(line)
        except (ValueError, RecursionError) as exc:  # a deeply nested reply exhausts the parser's stack: malformed
            raise ClientError("malformed reply") from exc
        if not isinstance(reply, dict):
            raise ClientError("malformed reply")
        if reply.get("ok") is not True:  # only a literal true is success; anything else is a refusal
            raise Refused(str(reply.get("error", "refused")))
        return reply


def parse_config(raw):
    """Return (period_s, checks) for a valid config, else raise ConfigError naming the first fault."""
    if not isinstance(raw, dict):
        raise ConfigError("clients.drift is missing or not an object")
    period = raw.get("period_s", DEFAULT_PERIOD_S)
    if type(period) is not int or not MIN_PERIOD_S <= period <= MAX_PERIOD_S:
        raise ConfigError(f"period_s must be an integer from {MIN_PERIOD_S} to {MAX_PERIOD_S}")
    checks = raw.get("checks")
    if not isinstance(checks, list):
        raise ConfigError("checks must be a list")
    seen = set()
    for check in checks:
        _check_check(check)
        if check["name"] in seen:  # self.last is keyed by name, so two checks with one name would flip one entry
            raise ConfigError(f"check {check['name']} appears twice")
        seen.add(check["name"])
    return period, checks


def _check_check(check):
    if not isinstance(check, dict) or set(check) != CHECK_FIELDS:
        raise ConfigError(f"a check needs exactly the fields {sorted(CHECK_FIELDS)}")
    for field in ("name", "path", "regex", "expect"):
        if not isinstance(check[field], str):
            raise ConfigError(f"check field {field} must be a string")
    if not isinstance(check["plugins"], list) or not all(isinstance(p, str) for p in check["plugins"]):
        raise ConfigError(f"check {check['name']}: plugins must be a list of names")
    try:
        groups = re.compile(check["regex"]).groups
    except Exception as exc:  # any compile failure (re.error, OverflowError, RecursionError, ValueError) is a config fault
        raise ConfigError(f"check {check['name']}: regex does not compile: {exc}") from exc
    if groups != 1:
        raise ConfigError(f"check {check['name']}: regex must have exactly one group")


def read_value(check):
    """The regex's first group in the first 64 KiB of the file, stripped. None when unreadable."""
    try:  # a non-blocking open, so a FIFO at the path can never hold the loop
        fd = os.open(check["path"], os.O_RDONLY | os.O_NONBLOCK)
    except OSError as err:
        log.debug("checked file not opened error=%s", type(err).__name__)
        return None
    try:
        text = os.read(fd, READ_CAP).decode("utf-8", "replace")
    except OSError as err:
        log.debug("checked file not read error=%s", type(err).__name__)
        return None
    finally:
        os.close(fd)
    match = re.search(check["regex"], text)
    if match is None or match.group(1) is None:
        return None
    return match.group(1).strip()


class Feature:
    """The drift guard: one status read per loop, then one result per check."""

    def __init__(self, client, log=None):
        self.client = client
        self.log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.last = {}  # check name -> last result
        self.logged = {}  # problem key -> None, in insertion order; each problem logs once while its key is held

    def log_once(self, key, msg):
        if key in self.logged:
            return
        if len(self.logged) >= LOG_CAP:  # D4: the set stays at LOG_CAP keys, oldest dropped
            del self.logged[next(iter(self.logged))]
        self.logged[key] = None
        self.log(msg)

    def step(self):
        """One loop. Returns the seconds to wait before the next one."""
        try:
            status = self.client.call({"op": "status"})
        except ClientError as exc:  # D4
            log.debug("status read failed")
            self.log(f"drift: daemon: {exc}")
            return DEFAULT_PERIOD_S
        clients = status.get("clients")
        try:
            period, checks = parse_config(clients.get("drift") if isinstance(clients, dict) else None)
        except ConfigError as exc:
            log.debug("drift config is invalid")
            self.log_once(f"config: {exc}", f"drift: config: {exc}")
            self.last = {}  # a loop with no valid config forgets every result
            return DEFAULT_PERIOD_S
        names = {check["name"] for check in checks}
        self.last = {name: result for name, result in self.last.items() if name in names}  # a removed check forgets its result
        plugins = status.get("plugins")
        if not isinstance(plugins, dict):
            plugins = {}
        for check in checks:
            if not self.check(check, plugins):  # D4: a failed socket call ends the loop
                break
        return period

    def check(self, check, plugins):
        """Returns False when a socket call failed."""
        value = read_value(check)
        if value is None:
            result = "unreadable"
        else:
            result = "match" if value == check["expect"].strip() else "mismatch"
        if result == "unreadable" and self.last.get(check["name"]) != "unreadable":  # D3
            self.log(f"drift: {check['name']} unreadable at {check['path']}")
        self.last[check["name"]] = result
        if result != "mismatch":  # D3: match and unreadable send nothing
            return True
        for name in check["plugins"]:
            entry = plugins.get(name)
            if not isinstance(entry, dict):  # D5
                self.log_once(f"unlisted {name}", f"drift: plugin {name} is not in status; skipped")
                continue
            state = entry.get("state")
            if state == "skipped":  # D2: not loaded, and core refuses a plugin op for it
                self.log_once(f"skipped {name}", f"drift: plugin {name} is not loaded (state skipped); spared")
                continue
            if state == "off":  # D2
                continue
            reason = f"drift: {check['name']} read {value}, recorded {check['expect']}"[:REASON_CAP]
            try:
                self.client.call({"op": "plugin", "name": name, "enabled": False, "persist": False, "reason": reason})  # D1: memory only, a trip never rewrites the config
                self.logged.pop(("refused", name), None)  # D4: a success re-arms this plugin's refusal log
            except Refused as exc:  # D4: this one op; the other plugins and checks still run, logged once per refusal
                log.debug("plugin off refused plugin=%s", name)
                self.log_once(("refused", name), f"drift: plugin {name} off refused: {exc}")
            except ClientError as exc:  # D4: a socket failure ends the loop
                log.debug("plugin off failed plugin=%s", name)
                self.log(f"drift: plugin {name} off failed: {exc}")
                return False
        return True


def main(argv=None):
    parser = argparse.ArgumentParser(prog="drift")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--once", action="store_true", help="run one loop and exit")
    args = parser.parse_args(argv)
    feature = Feature(Client(args.socket))
    if args.once:
        feature.step()
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        stop.wait(feature.step())
    return 0


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("drift", daemon=True)
    sys.exit(main())
