"""Policy module: turns sensor readings into fan values with curves and sends them as transient sets.

Class Feature. Its one switch is its own unit, packaging/boardctl-policy.service, installed disabled.
The module is removable alone: the core does not know it exists and nothing imports it.
Run: python3 -m userspace.boardctl.policy [--socket PATH] [--clear]

It is an API client of the boardctl daemon. It reads its config from status["clients"]["policy"] every
loop and sends transient sets only, never persisted ones. Per driven key it keeps in memory only:
e (the effective input), sent (the last value sent), changed_at (monotonic time of the last sent
change), below_since (when the target first went below sent, unbroken, for the curve's hold_s), and the set of owed clears (a clear that was refused or lost, retried every loop until it
lands). A key is driven only while its request kind is none, transient or hold (the core's own claim). Rules P1 to P7 are in
README.md, section "Policy module".
"""
import argparse
import json
import logging
import math
import os
import signal
import socket
import sys
import threading
import time

log = logging.getLogger("boardctl.policy")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S = 5.0
DEFAULT_PERIOD_S, DEFAULT_DWELL_S = 2, 10
DRIVEN_KINDS = ("none", "transient", "hold")
CURVE_FIELDS = {"input", "points", "hysteresis", "hold_s"}
LOG_CAP = 256  # the most distinct log lines remembered; the oldest is forgotten first
WATCHDOG_SLICE_S = 10  # a wait is cut into slices no longer than this, each one a WATCHDOG ping (the unit's WatchdogSec is 30)


class ConfigError(Exception):
    """A config the module refuses (P1)."""


class ClientError(Exception):
    """The socket is unreachable, the reply is malformed, or the daemon refused the request."""


def _kind(req):
    """The kind of one request entry, None for an entry that is not an object (a broken daemon reply)."""
    return req.get("kind") if isinstance(req, dict) else None


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_curve(name, key, curve):
    where = f"profile {name} {key}"
    if not isinstance(key, str) or "/" not in key:
        raise ConfigError(f"{where}: an actuator key must contain '/'")
    if not isinstance(curve, dict) or not {"input", "points"} <= set(curve) <= CURVE_FIELDS:
        raise ConfigError(f"{where}: a curve needs input and points, and no other field")
    if not isinstance(curve["input"], str) or "/" not in curve["input"]:
        raise ConfigError(f"{where}: input must be a key containing '/'")
    points = curve["points"]
    if not isinstance(points, list) or not 2 <= len(points) <= 16:
        raise ConfigError(f"{where}: points must be 2 to 16 pairs")
    if not all(isinstance(p, list) and len(p) == 2 and _num(p[0]) and math.isfinite(p[0]) and isinstance(p[1], int) and not isinstance(p[1], bool)
               for p in points):
        raise ConfigError(f"{where}: each point is [x number, y int]")
    xs = [p[0] for p in points]
    if any(b <= a for a, b in zip(xs, xs[1:])):
        raise ConfigError(f"{where}: x must strictly increase")
    hyst = curve.get("hysteresis", 0)
    if not _num(hyst) or not math.isfinite(hyst) or hyst < 0:
        raise ConfigError(f"{where}: hysteresis must be a number >= 0")
    hold = curve.get("hold_s", 0)
    if not _num(hold) or not 0 <= hold <= 3600:
        raise ConfigError(f"{where}: hold_s must be a number from 0 to 3600")


def check_config(cfg):
    """P1: return cfg when it is valid, else raise ConfigError naming the first fault."""
    try:
        return _check_config(cfg)
    except (OverflowError, TypeError, ValueError) as exc:  # e.g. an integer too large for a float: a refusal, never a crash
        raise ConfigError(f"config value not usable: {type(exc).__name__}: {exc}") from exc


def _check_config(cfg):
    if not isinstance(cfg, dict):
        raise ConfigError("config must be an object")
    period = cfg.get("period_s", DEFAULT_PERIOD_S)
    dwell = cfg.get("dwell_s", DEFAULT_DWELL_S)
    if not _num(period) or not math.isfinite(period) or not 0.5 <= period <= 60:
        raise ConfigError("period_s must be a number from 0.5 to 60")
    if not _num(dwell) or not math.isfinite(dwell) or not 0 <= dwell <= 600:
        raise ConfigError("dwell_s must be a number from 0 to 600")
    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict):
        raise ConfigError("profiles must be an object")
    if not isinstance(cfg.get("profile"), str) or cfg["profile"] not in profiles:
        raise ConfigError("profile must name a key of profiles")
    for name, curves in profiles.items():
        if not isinstance(curves, dict):
            raise ConfigError(f"profile {name} must map actuator keys to curves")
        for key, curve in curves.items():
            _check_curve(name, key, curve)
    return cfg


def curve_value(points, x):
    """C1: the straight line between the points, rounded up; first y below the first x, last y above the last."""
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= x <= x1:
            return math.ceil(y0 + (y1 - y0) * (x - x0) / (x1 - x0))


class Client:
    """One request, one reply, over the daemon's Unix socket."""

    def __init__(self, path=DEFAULT_SOCKET):
        self.path = path

    def call(self, req):
        """Raises ClientError on a socket failure, a malformed reply, or ok false."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                log.debug("daemon call op=%s", req.get("op"))
                sock.settimeout(TIMEOUT_S)
                sock.connect(self.path)
                sock.sendall((json.dumps(req) + "\n").encode())
                with sock.makefile("rb") as stream:
                    line = stream.readline()
        except OSError as exc:
            raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
        try:
            reply = json.loads(line)
        except ValueError as exc:
            raise ClientError("malformed reply") from exc
        if not isinstance(reply, dict):
            raise ClientError("malformed reply")
        if not reply.get("ok"):
            raise ClientError(str(reply.get("error", "refused")))
        return reply


class Policy:
    """The loop's state and rules. The client needs only call(req); tests pass a fake."""

    def __init__(self, client, clock=time.monotonic):
        self.client = client
        self.clock = clock
        self.good = None  # the last config that passed P1
        self.state = {}  # key -> {"e", "sent", "changed_at", "below_since"}, only for keys this run drives
        self.owed = set()  # keys whose clear was refused or lost: retried every loop until it lands (F1)
        self.logged = {}  # the log lines printed, oldest first, at most LOG_CAP
        self.reason = "policy"
        self.requests = {}  # this loop's request view, read by _drop

    def log_once(self, line):
        if line in self.logged:
            return
        self.logged[line] = None
        if len(self.logged) > LOG_CAP:
            del self.logged[next(iter(self.logged))]
        print(line, file=sys.stderr)

    def period(self):
        return self.good.get("period_s", DEFAULT_PERIOD_S) if self.good else DEFAULT_PERIOD_S

    def step(self, status, listing):
        """One loop over the daemon's status and list replies."""
        raw = (status.get("clients") or {}).get("policy")
        if raw is None:
            self.log_once("policy: clients.policy is absent; driving nothing")
            self.good = None
        else:
            try:
                self.good = check_config(raw)
            except ConfigError as exc:
                log.debug("config refused, last good one kept")
                self.log_once(f"policy: config refused, keeping the last good one: {exc}")
        if status.get("tripped"):
            return  # R2: the core's trip owns the fans
        requests = status.get("requests") or {}
        self.requests = requests
        self._retry_owed(requests)
        if self.good is None:
            for key in list(self.state):
                self._drop(key)
            self._sweep(requests, {})
            return
        profile = self.good["profile"]
        self.reason = f"policy {profile}"
        curves = self.good["profiles"][profile]
        for key in list(self.state):
            if key not in curves:
                self._drop(key)  # R4: no longer in the active profile
        self._sweep(requests, curves)
        for key, curve in curves.items():
            try:
                self._drive(key, curve, requests, listing)
            except Exception as exc:  # one bad key never stops the others; its value is handed back
                log.debug("curve failed, the fan is handed back key=%s error=%s", key, type(exc).__name__)
                self.log_once(f"policy: {key}: {type(exc).__name__}: {exc}")
                self._drop(key)

    def _sweep(self, requests, curves):
        """A transient on a key outside the active profile that this run does not track (left by an earlier run whose
        stop clear failed) is cleared every loop; only the policy makes transient sets today."""
        for key, req in requests.items():
            if _kind(req) == "transient" and key not in curves and key not in self.state and key not in self.owed:
                self._write(key, None)

    def _retry_owed(self, requests):
        """F1: every clear still owed is retried first, each loop. A key whose request is no longer transient leaves the
        set with no send: the core no longer holds this run's value for it."""
        for key in sorted(self.owed):
            if _kind(requests.get(key)) == "transient":
                self._write(key, None)
            else:
                self.owed.discard(key)

    def _drive(self, key, curve, requests, listing):
        if key in self.owed:
            return  # its clear has not landed: nothing new is driven on the key until it does
        req = requests.get(key)
        if _kind(req) not in DRIVEN_KINDS:
            if req is None:
                self.log_once(f"policy: {key} is not managed; skipped")
            self.state.pop(key, None)  # C4: never clear a set that someone else asked for; a hold is the core's own claim, driven above
            return
        kind = req["kind"]
        act = listing.get("actuators", {}).get(key)
        if act is None:
            self.log_once(f"policy: {key} has no actuator; skipped")
            self._drop(key)
            return
        x = listing.get("readings", {}).get(curve["input"])
        if not _num(x) or not math.isfinite(x):  # R1: a missing input is never a guessed value
            self.log_once(f"policy: {key}: input {curve['input']} missing; handing the fan back")
            self._drop(key)
            return
        st = self.state.setdefault(key, {"e": None, "sent": None, "changed_at": None, "below_since": None})
        if st["e"] is None or x >= st["e"] or x <= st["e"] - curve.get("hysteresis", 0):  # C2
            st["e"] = x
        target = min(max(curve_value(curve["points"], st["e"]), act["min"]), act["max"])  # C1, clamp
        now, sent = self.clock(), st["sent"]
        if sent is None or target >= sent:  # the hold timer runs only while the target stays below the sent value
            st["below_since"] = None
        elif st["below_since"] is None:
            st["below_since"] = now
        dwell = self.good.get("dwell_s", DEFAULT_DWELL_S)
        hold = curve.get("hold_s", 0)
        reassert = sent is not None and (kind in ("none", "hold") or req.get("value") != sent)  # R3
        if sent is None or target > sent or (target < sent and now - st["changed_at"] >= dwell
                                             and now - st["below_since"] >= hold):  # C3
            value = target
        else:
            value = sent  # a lower target waits out the dwell and the hold
        if value == sent and not reassert:
            return
        if self._write(key, value):
            if value != sent:
                st["changed_at"] = now
                st["below_since"] = None
            st["sent"] = value

    def _drop(self, key):
        """Forget a key this run drives; a value this run set is cleared first, and a clear that fails is owed."""
        st = self.state.pop(key, None)
        transient = _kind(self.requests.get(key)) == "transient"
        if (st is not None and st["sent"] is not None) or transient:  # a set whose reply was lost still shows as transient
            self._write(key, None)

    def _write(self, key, value):
        """A transient set (value) or clear (None). R5: a refusal or a lost socket is logged once per key and reason.
        A failed set keeps the key's state, so its sent value and dwell memory stand and the next loop retries it. A
        failed clear is owed (F1). Returns True when the core took it."""
        verb = "clear" if value is None else "set"
        req = {"op": verb, "key": key, "persist": False, "reason": self.reason}
        if value is not None:
            req["value"] = value
        try:
            self.client.call(req)
        except ClientError as exc:
            log.debug("daemon refused op=%s key=%s", verb, key)
            self.log_once(f"policy: {verb} {key} refused: {exc}")
            if value is None:
                self.owed.add(key)
            return False
        if value is None:
            self.owed.discard(key)
        return True


def notify(state, report):
    """sd_notify with the stdlib: a datagram to $NOTIFY_SOCKET, which systemd sets for a Type=notify unit. A send that
    fails is reported through report and never ends the loop."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode(), addr)
    except OSError as exc:
        log.debug("systemd not notified error=%s", type(exc).__name__)
        report(f"policy: notify {state} failed: {exc}")


def serve(policy, stop):
    """Loop until stop is set. R5: a lost socket or a malformed reply is logged once and retried after period_s. The
    wait is cut into slices, each one a WATCHDOG ping, so a long period never looks like a stalled loop."""
    notify("READY=1", policy.log_once)
    while not stop.is_set():
        try:
            policy.step(policy.client.call({"op": "status"}), policy.client.call({"op": "list"}))
        except ClientError as exc:
            log.debug("daemon not reached")
            policy.log_once(f"policy: daemon: {exc}")
        except Exception as exc:  # R5: a malformed reply shape never ends the loop
            log.debug("daemon reply is malformed error=%s", type(exc).__name__)
            policy.log_once(f"policy: bad reply: {type(exc).__name__}: {exc}")
        left = policy.period()
        while left > 0 and not stop.is_set():
            notify("WATCHDOG=1", policy.log_once)
            step = min(left, WATCHDOG_SLICE_S)
            stop.wait(step)
            left -= step


def clear_transient(client):
    """P7: a transient clear for every key whose request kind is transient. Returns False when one was refused."""
    ok = True
    for key, req in (client.call({"op": "status"}).get("requests") or {}).items():
        if _kind(req) == "transient":
            for attempt in range(3):  # a stop clear is retried before giving up; a new run's sweep clears what is left
                try:
                    client.call({"op": "clear", "key": key, "persist": False, "reason": "policy stop"})
                    break
                except ClientError as exc:
                    log.debug("clear refused key=%s try=%s", key, attempt + 1)
                    print(f"policy: clear {key} refused (try {attempt + 1}): {exc}", file=sys.stderr)
                    if attempt == 2:
                        ok = False
                    else:
                        time.sleep(1)
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(prog="policy")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--clear", action="store_true", help="clear the transient keys and exit (P7)")
    args = parser.parse_args(argv)
    client = Client(args.socket)
    if not args.clear:
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        serve(Policy(client), stop)
    try:
        return 0 if clear_transient(client) else 1
    except ClientError as exc:
        log.debug("clear failed")
        print(f"policy: clear failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("policy", daemon=True)
    sys.exit(main())
