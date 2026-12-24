"""Alerts module: sends the daemon's edge events to the operator's Signal group through node-signal-mcp.

Class Alerts. Its switch is its own unit, which is not in this packet. Removable alone: nothing imports it.
Run: python3 -m userspace.boardctl.alerts [--socket PATH] [--once]
--once exits 0 after a sent batch or with nothing queued, and 1 when events are queued but not sent (not due, or
sends stopped), a send fails or the bearer is missing. A missing config, at either status read, exits 1 with nothing
sent, since nothing can be sent. A failed status read (a lost socket or a malformed daemon reply) exits 1.

State model (memory only, never persisted):
- prev: the previous status. The first loop records it and raises nothing.
- queue: unsent events, oldest first, at most 20. dropped: drops since the last send was taken, reported in the
  next body. dropped_total: every drop.
- last_sent_at: monotonic time of the last send attempt. fails and backoff_until: consecutive failed sends and the
  time before which no send is tried. auth_stopped: set by a 401 or 403, until restart.
- cfg: the config of the last loop, None while it is missing or malformed.

Invariants:
- R1: two send attempts are at least min_gap_s apart.
- R2: an event inside the gap waits; the next allowed send carries all of them in one body, newest last.
- R3: at most 20 queued. The oldest is dropped first, and the body ends "(N older alerts dropped)".
- R4: a failed send keeps its events and drop count and waits 60 s, doubling, capped at 3600 s.
- R5: a 401 or 403 stops sending until restart, logged once.
Edges, each queuing one event:
- E1: tripped goes false to true.
- E2: a plugin's state goes to "faulted" from any other state.
- E3: the budget state goes to "handed back" or "frozen" from any other value.
Every event is sent or counted in dropped_total. The status loop never waits on a send: the send thread runs pump().
A malformed or missing config sends nothing, but edges are still queued.
"""
import argparse
import json
import logging
import math
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("boardctl.alerts")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S, REPLY_CAP = 5.0, 1 << 20
SIGNAL_URL, PROTOCOL = "https://signal.shellware.com/mcp", "2025-06-18"
BEARER_ENTRY = "signal-mcp-bearer"
VAULT_PATH, VAULT_CONFIG = "/opt/node-vault-mcp/services", "/etc/boardctl/vault/config.json"  # as plugins/ecoflow/appapi.py
VAULT_READ_BOUND_S = 0.5
DEFAULT_PERIOD_S, MIN_PERIOD_S, DEFAULT_GAP_S = 15, 5, 300
MAX_PERIOD_S = 86400  # one day: a wait on a far larger period overflows and kills the loop
QUEUE_MAX, BACKOFF_START_S, BACKOFF_MAX_S, TEXT_CAP = 20, 60, 3600, 120


class ClientError(Exception):
    pass


class SendError(Exception):
    pass


class AuthError(SendError):
    pass


def _strict_constant(name):
    raise ValueError(f"non-finite constant {name}")


def _strict_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite float")
    return value


class Client:
    """One request, one reply, over the daemon's Unix socket (policy.py Client.call, with a 1 MiB reply cap)."""

    def __init__(self, path=DEFAULT_SOCKET):
        self.path = path

    def call(self, req):
        """Raises ClientError on a socket failure, a malformed or oversize reply, or ok false."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                log.debug("daemon call op=%s", req.get("op"))
                sock.settimeout(TIMEOUT_S)
                sock.connect(self.path)
                sock.sendall((json.dumps(req) + "\n").encode())
                with sock.makefile("rb") as stream:
                    line = stream.readline(REPLY_CAP + 2)
        except OSError as exc:
            raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
        body = line[:-1] if line.endswith(b"\n") else line
        if len(body) > REPLY_CAP:
            raise ClientError("reply too long")
        try:
            reply = json.loads(body, parse_constant=_strict_constant, parse_float=_strict_float)
        except (ValueError, RecursionError) as exc:
            raise ClientError("malformed reply") from exc
        if not isinstance(reply, dict):
            raise ClientError("malformed reply")
        if reply.get("ok") is not True:
            raise ClientError(str(reply.get("error", "refused")))
        return reply


def check_config(status):
    """(config, None) for a well-formed status["clients"]["alerts"], else (None, the problem)."""
    clients = status.get("clients")
    entry = clients.get("alerts") if isinstance(clients, dict) else None
    if not isinstance(entry, dict):
        return None, "no alerts config object in status clients"
    period, gap = entry.get("period_s", DEFAULT_PERIOD_S), entry.get("min_gap_s", DEFAULT_GAP_S)
    if type(period) is not int or not MIN_PERIOD_S <= period <= MAX_PERIOD_S:
        return None, f"period_s must be an integer from {MIN_PERIOD_S} to {MAX_PERIOD_S}"
    if type(gap) is not int or gap < 0:
        return None, "min_gap_s must be a non-negative integer"
    for key in ("account_id", "group_id"):
        if not isinstance(entry.get(key), str) or not entry[key]:
            return None, f"{key} must be a non-empty string"
    session = entry.get("session")
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+", session):
        return None, "session must be name@host"
    return {"period_s": period, "min_gap_s": gap, "account_id": entry["account_id"],
            "group_id": entry["group_id"], "session": session}, None


def _edges(prev, now):
    """The event texts for E1 to E3, in the order trip, plugins by name, budget."""
    out = []
    if now.get("tripped") and not prev.get("tripped"):
        out.append("boardctl: over-temperature trip")
    plugins, before = now.get("plugins") or {}, prev.get("plugins") or {}
    for name in sorted(plugins):
        if plugins[name].get("state") == "faulted" and (before.get(name) or {}).get("state") != "faulted":
            out.append(f"boardctl: plugin {name} faulted: {str(plugins[name].get('error') or '')[:TEXT_CAP]}")
    budget, was = now.get("budget") or {}, (prev.get("budget") or {}).get("state")
    if budget.get("state") in ("handed back", "frozen") and budget.get("state") != was:
        out.append(f"boardctl: power budget {budget['state']}: {str(budget.get('reason') or '')[:TEXT_CAP]}")
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # a 3xx is returned as the failure it is, never followed


# ProxyHandler({}) first: the default one reads http_proxy and https_proxy, which would carry the bearer to a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def post_mcp(payload, headers):
    """One POST to the Signal MCP endpoint, TLS verified: (status, Mcp-Session-Id, body read to 1 MiB)."""
    req = urllib.request.Request(SIGNAL_URL, json.dumps(payload).encode(), headers, method="POST")
    try:
        log.debug("signal call method=%s", payload.get("method"))
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            return resp.status, resp.headers.get("Mcp-Session-Id"), resp.read(REPLY_CAP).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        log.debug("signal answered an HTTP error status=%s", exc.code)
        return exc.code, None, ""


def _json_reply(text):
    """The first data: line of an SSE reply, else the whole body, as one JSON object."""
    data = next((line[5:].strip() for line in text.splitlines() if line.startswith("data:")), text)
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError) as err:
        log.debug("signal reply is not JSON error=%s", type(err).__name__)
        doc = None
    if not isinstance(doc, dict):
        raise SendError("malformed signal reply")
    return doc


def _refusal_detail(reply, token):
    """": " and the server's text, cut to 200 characters, or "" when there is none or it holds the bearer."""
    error, result = reply.get("error"), reply.get("result")
    content = result.get("content") if isinstance(result, dict) and isinstance(result.get("content"), list) else []
    found = [item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)]
    text = error.get("message") if isinstance(error, dict) else (found[0] if found else None)
    if not isinstance(text, str) or not text or token in text:
        return ""
    return ": " + text.replace("\n", " ")[:200]


class BoundedCall:
    """Runs fn in a worker thread and waits at most the bound. While a call is still blocked, the next is refused."""

    def __init__(self, fn):
        self.fn, self.thread = fn, None

    def __call__(self, bound):
        if self.thread is not None and self.thread.is_alive():
            raise TimeoutError("a vault read is still blocked")
        box = {}

        def run():
            try:
                box["value"] = self.fn()
            except Exception as exc:
                log.debug("bounded call failed error=%s", type(exc).__name__)
                box["error"] = exc

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.thread.join(bound)
        if self.thread.is_alive():
            raise TimeoutError("the vault read did not finish within its bound")
        if "error" in box:
            raise box["error"]
        return box.get("value")


def _read_vault_raw():
    """The bearer from the board-center vault, or None. NVAULT_CONFIG is set only when absent; another store is refused."""
    if os.environ.setdefault("NVAULT_CONFIG", VAULT_CONFIG) != VAULT_CONFIG:
        return None
    try:
        if VAULT_PATH not in sys.path:  # appended: its secrets.py CLI would shadow the stdlib secrets module
            sys.path.append(VAULT_PATH)
        from vault_secrets.core import get_secret_value
        return (get_secret_value(BEARER_ENTRY) or "").strip() or None
    except (Exception, SystemExit) as err:
        log.debug("vault read failed error=%s", type(err).__name__)
        return None


_VAULT_READ = BoundedCall(_read_vault_raw)


def read_bearer():
    """The bearer under a 0.5 s bound; None on any failure. The value is never logged."""
    try:
        return _VAULT_READ(VAULT_READ_BOUND_S)
    except Exception as err:
        log.debug("bearer read failed error=%s", type(err).__name__)
        return None


class Alerts:
    """The loop's state and rules. transport(payload, headers) -> (status, session id, text) and read_bearer() -> str
    or None are injected, so tests pass fakes."""

    def __init__(self, client, transport, read_bearer, clock=time.monotonic):
        self.client, self.transport, self.read_bearer, self.clock = client, transport, read_bearer, clock
        self.prev = self.cfg = None
        self.queue, self.dropped, self.dropped_total = [], 0, 0
        self.last_sent_at, self.fails, self.backoff_until, self.auth_stopped = None, 0, 0.0, False
        self._seen, self._lock = set(), threading.Lock()

    def log_once(self, msg):
        if msg not in self._seen:
            self._seen.add(msg)
            print(f"alerts: {msg}", file=sys.stderr)

    def period(self):
        return self.cfg["period_s"] if self.cfg else DEFAULT_PERIOD_S

    def step(self, status):
        """One status loop: read the config and queue each new edge. Never sends."""
        cfg, problem = check_config(status)
        if problem:
            self.log_once(f"config: {problem}; nothing is sent")
        with self._lock:
            self.cfg = cfg
            if self.prev is not None:
                self.queue.extend(_edges(self.prev, status))
                self._trim()
            self.prev = status

    def _trim(self):
        """R3: the oldest events go first, each counted as dropped."""
        while len(self.queue) > QUEUE_MAX:
            self.queue.pop(0)
            self.dropped += 1
            self.dropped_total += 1

    def _due(self, now):
        """R1 and R4: something is queued, sends are not stopped, the gap has passed and the backoff has ended."""
        if self.cfg is None or self.auth_stopped or not self.queue:
            return False
        if self.last_sent_at is not None and now - self.last_sent_at < self.cfg["min_gap_s"]:
            return False
        return now >= self.backoff_until

    def pump(self):
        """The send thread's step: at most one send, carrying everything queued. The vault is read only when due.
        Returns "idle" (nothing queued), "held" (queued, not sent: not due or sends stopped), "nobearer", "sent"
        or "failed"."""
        with self._lock:
            if not self._due(self.clock()):
                return "held" if self.queue else "idle"
        token = self.read_bearer()
        if not token:
            self.log_once("the signal bearer is not in the vault; nothing is sent")
            return "nobearer"
        with self._lock:
            now = self.clock()
            if not self._due(now):
                return "held" if self.queue else "idle"
            cfg, batch, lost = self.cfg, self.queue, self.dropped
            self.queue, self.dropped, self.last_sent_at = [], 0, now
        body = "\n".join(batch + ([f"({lost} older alerts dropped)"] if lost else []))
        try:
            self._deliver(token, cfg, body)
        except SendError as exc:
            log.debug("send failed, events kept")
            with self._lock:
                self.queue, self.dropped = batch + self.queue, self.dropped + lost  # R4: keep the events and the count
                self._trim()
                if isinstance(exc, AuthError):
                    self.auth_stopped = True
                else:
                    self.fails += 1
                    self.backoff_until = now + min(BACKOFF_START_S * 2 ** (self.fails - 1), BACKOFF_MAX_S)
            self.log_once(f"{exc}; sends stopped until restart" if isinstance(exc, AuthError) else f"send failed: {exc}")
            return "failed"
        with self._lock:
            self.fails, self.backoff_until = 0, 0.0
        log.info("alerts sent events=%s dropped=%s", len(batch), lost)
        return "sent"

    def _post(self, payload, headers):
        try:
            status, sid, text = self.transport(payload, headers)
        except Exception as exc:  # the text is not repeated: it may hold the request
            raise SendError(f"signal unreachable ({type(exc).__name__})") from None
        if status in (401, 403):
            raise AuthError(f"signal refused the bearer (HTTP {status})")
        if not 200 <= status < 300:
            raise SendError(f"signal HTTP {status}")
        return sid, text

    def _deliver(self, token, cfg, body):
        """initialize, notifications/initialized, then tools/call; the session id is carried after initialize."""
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "X-Isaac-Session": cfg["session"]}
        sid, _ = self._post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "boardctl-alerts", "version": "1"}}}, headers)
        if sid:
            headers["Mcp-Session-Id"] = sid
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, headers)
        _, text = self._post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "signal_message_deliver",
            "arguments": {"account_id": cfg["account_id"], "group_id": cfg["group_id"], "body": body,
                          "confirmed": True}}}, headers)
        reply = _json_reply(text)
        result = reply.get("result")
        if "error" in reply or (isinstance(result, dict) and result.get("isError")):
            raise SendError("signal refused the message" + _refusal_detail(reply, token))


def serve(alerts, stop):
    """The status loop until stop is set. A lost socket or a bad reply is logged once; the loop goes on."""
    while not stop.is_set():
        try:
            alerts.step(alerts.client.call({"op": "status"}))
        except ClientError as exc:
            log.debug("status read failed")
            alerts.log_once(f"daemon: {exc}")
        except Exception as exc:
            log.debug("status reply is malformed error=%s", type(exc).__name__)
            alerts.log_once(f"bad reply: {type(exc).__name__}: {exc}")
        stop.wait(alerts.period())


def send_loop(alerts, stop):
    """The send thread: pump once a second until stop is set."""
    while not stop.is_set():
        try:
            alerts.pump()
        except Exception as exc:
            log.debug("send loop fault error=%s", type(exc).__name__)
            alerts.log_once(f"send loop: {type(exc).__name__}: {exc}")
        stop.wait(1)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="alerts")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--once", action="store_true", help="two status loops period_s apart and one send step, then exit")
    args = parser.parse_args(argv)
    client = Client(args.socket)
    alerts = Alerts(client, post_mcp, read_bearer)
    if args.once:
        try:
            alerts.step(client.call({"op": "status"}))
            if alerts.cfg is None:
                print("alerts: no alerts config; nothing is sent", file=sys.stderr)
                return 1
            time.sleep(alerts.period())
            alerts.step(client.call({"op": "status"}))
            if alerts.cfg is None:
                print("alerts: no alerts config; nothing is sent", file=sys.stderr)
                return 1
        except ClientError as exc:
            log.debug("status read failed")
            print(f"alerts: {exc}", file=sys.stderr)
            return 1
        outcome = alerts.pump()
        if outcome == "idle":
            print("alerts: nothing queued", file=sys.stderr)
        elif outcome == "sent":
            print("alerts: sent a batch", file=sys.stderr)
        elif outcome == "held":
            print("alerts: events queued but not sent", file=sys.stderr)
        return 0 if outcome in ("sent", "idle") else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    threading.Thread(target=send_loop, args=(alerts, stop), daemon=True).start()
    serve(alerts, stop)
    return 0


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("alerts", daemon=True)
    sys.exit(main())
