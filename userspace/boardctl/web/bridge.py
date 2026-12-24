"""boardctl web bridge: a loopback HTTP API over the daemon socket and the board-center passkey store.

Class Feature. Its switch is its own unit, packaging/boardctl-web-bridge.service, installed DISABLED; removable alone.
The module imports nothing from boardctl; run as a program it takes the shared log setup. It speaks the daemon's newline-delimited JSON socket protocol itself (client
pattern from mcp/server.py) and reads and writes the vault the way config.py VaultStore and alerts.py do.

Run: python3 -m userspace.boardctl.web.bridge [serve] [--socket P] [--token-file P] [--port 8791] [--history-dir P]
     python3 -m userspace.boardctl.web.bridge mint-link [--base URL]

HTTP API, 127.0.0.1 only, every request carries `Authorization: Bearer <token>`:
  POST /api                 body {"op": one of status, list, get, set, clear, plugin, config_put, ...}; forwarded to the
                            daemon socket as one line; the daemon's reply comes back with 200 (ok may be false);
                            socket failure 502; op not in the set 400, not forwarded.
  GET  /auth/credentials    200 {"credentials": [...]}
  POST /auth/enroll-check   {"enroll_token"} -> 200 {"valid": bool}; never consumes the token.
  POST /auth/credentials    {"enroll_token", "credential"} -> consumes the token and appends the credential with
                            `created`; 403 when the token is bad, expired or used (nothing stored).
  POST /auth/counter        {"id", "counter"} -> stores the counter only when greater: 200; 409 not greater; 404 unknown id.
  POST /history             {"keys": 1 to 32 strings, "since": unix seconds (default 0), "limit": 1 to 5000 (default 720)}
                            -> 200 {"ok": true, "rows": [{"t", "r"}, ...]}: the last limit rows with t >= since, in time
                            order, r filtered to keys; 400 for a bad field.
  Also: 400 malformed body, 401 bad bearer, 404 unknown path, 413 body over MAX_BODY (unread), 503 vault failure.

State model:
  - Bearer: secrets.token_hex(32), made at start, written to the token file, never changed.
  - Passkey document (vault entry boardctl-web-passkeys): {"credentials": [...]}.
  - Enroll document (vault entry boardctl-web-enroll): {"sha256", "expires"} after mint-link, {"consumed": true} after use.
  - Both documents are read from the store under the lock at each use, because mint-link runs in another process.
  - One threading.Lock covers every store call: every read, every read-modify-write and the config read. Store calls
    never overlap, so the single in-flight read guard in VaultStore holds. Enroll burns the token before it appends the
    credential, so a token is never reusable even if the second write fails.
  - Each request runs in its own thread; no other state is shared.

Invariants (each pinned by test_bridge.py):
  B1 no request without the right bearer reaches the socket or the store.
  B2 only the ops in OPS reach the socket, and the bytes sent equal json.dumps(body)+"\\n" of the parsed body.
  B3 an enroll token is accepted at most once, never after expires, and never when its sha256 does not match.
  B4 a stored counter never decreases.
  B5 the token, the bearer and any vault value never appear in a log line or an HTTP response; the one exception is the
     mint-link stdout line.
  B6 a socket or store failure, a malformed body, an oversize body or a client that hangs up never kills the server.
  B7 /history reads only the history directory, never writes it, and replies with at most limit rows of the requested keys,
     spread evenly over the window with the newest row kept.
"""
import argparse
import grp
import hashlib
import hmac
import importlib.machinery
import importlib.util
import http.server
import json
import logging
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time

log = logging.getLogger("boardctl.web.bridge")

HOST = "127.0.0.1"
PORT = 8791
DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
DEFAULT_TOKEN_FILE = "/run/boardctl-web/bridge-token"
DEFAULT_BASE = "https://board.shellware.com"
TOKEN_GROUP = "boardctl-web"
OPS = frozenset({
    "status", "list", "get", "journal", "set", "clear", "plugin", "config_put",
    "config_schema", "config_check", "config_defaults", "config_versions", "config_version",
})
MAX_BODY = 65536
REPLY_CAP = 1 << 20
SOCKET_TIMEOUT_S = 5.0
CLIENT_TIMEOUT_S = 10.0  # a handler socket that stalls is dropped, so a hung client never holds a thread forever
ENROLL_TTL_S = 900
PASSKEY_ENTRY = "boardctl-web-passkeys"
ENROLL_ENTRY = "boardctl-web-enroll"
VAULT_CONFIG = "/etc/boardctl/vault/config.json"  # NVAULT_CONFIG as in config.py and alerts.py
VAULT_LIB = "/opt/node-vault-mcp/services"  # vault_secrets.core is imported from here; secrets.py sits beside it
VAULT_ENV_OVERRIDES = ("NVAULT_VAULT_PATH", "NVAULT_MASTER_KEY_FILE")  # as config.py: either overrides the vault config
VAULT_READ_BOUND_S = 0.5  # a read past this is refused; the vault lock can block a read
VAULT_WRITE_TIMEOUT_S = 10.0
CRED_KEYS = ("id", "publicKey", "counter", "transports")
CONFIG_ENTRY = "boardctl-config"  # the board-center config entry, the same one config.py reads
HISTORY_DIR = "/var/lib/boardctl/history"  # the directory history.py writes; read here, never written (B7)
SEG_RE = re.compile(r"seg-(\d{12})\.jsonl$")  # copied from history.py: the bridge imports nothing from boardctl
HISTORY_KEYS_MAX = 32
HISTORY_LIMIT_DEFAULT = 720
HISTORY_LIMIT_MAX = 5000


class ClientError(Exception):
    """The daemon socket is unreachable, the reply is malformed or too long, or the daemon refused the request."""


class StoreError(Exception):
    """The vault could not be read or written. The message names the failure, never a value."""


class _Reject(Exception):
    """A request the bridge refuses before it reaches the daemon or the store."""

    def __init__(self, status, error):
        super().__init__(error)
        self.status, self.error = status, error


def _reject_constant(name):
    """NaN, Infinity and -Infinity are not JSON, so a body or reply carrying one is refused."""
    raise ValueError(f"non-JSON constant {name}")


_UNPARSED = object()


def _loads(text):
    """json.loads for client, reply or vault text. A parse error returns _UNPARSED instead of raising: the JSON error's
    .doc holds the whole text, and a raise inside an except block would chain it into __context__ (B5)."""
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as err:
        log.debug("text is not JSON error=%s", type(err).__name__)
        return _UNPARSED


def _text(value):
    return isinstance(value, str) and value != ""


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_credential(cred):
    """The credential as the store keeps it, or None when a field is missing or mistyped. created is set by the bridge."""
    if not isinstance(cred, dict) or not (_text(cred.get("id")) and _text(cred.get("publicKey"))):
        return None
    transports = cred.get("transports")
    if not (_is_count(cred.get("counter")) and isinstance(transports, list) and all(isinstance(t, str) for t in transports)):
        return None
    return {key: cred[key] for key in CRED_KEYS}


class VaultStore:
    """The two board-center entries. Reads run in process through vault_secrets.core on a worker thread, bounded at
    VAULT_READ_BOUND_S. Writes run secrets.py set with the JSON on stdin and --notes, never on argv."""

    def __init__(self, vault_config=VAULT_CONFIG, lib=VAULT_LIB, runner=subprocess.run):
        self.vault_config, self.lib, self.runner = vault_config, lib, runner
        self._reader = None  # the one read in flight: while it is blocked on the vault lock, no second read starts

    def _bind(self):
        """NVAULT_CONFIG is set only when absent. One that names another vault config refuses the call, and so does a
        vault config the library would not honour (copied from config.py VaultStore._check_vault_config): otherwise the
        library falls back to its own default vault, a different one. Messages name the config, never its content."""
        if os.environ.setdefault("NVAULT_CONFIG", self.vault_config) != self.vault_config:
            raise StoreError("NVAULT_CONFIG names another vault config; refused")
        try:
            with open(self.vault_config, encoding="utf-8") as handle:
                raw = handle.read()
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise StoreError(f"the vault config {self.vault_config} is missing or unreadable ({reason}); refused") from None
        data = _loads(raw)
        if data is _UNPARSED:
            raise StoreError(f"the vault config {self.vault_config} is not JSON; refused")
        if not isinstance(data, dict):
            raise StoreError(f"the vault config {self.vault_config} is not a JSON object; refused")
        for field in ("vault_path", "master_key_file"):
            if not (isinstance(data.get(field), str) and data[field]):
                raise StoreError(f"the vault config {self.vault_config} names no {field}; refused")
        data_file = os.path.expanduser(data["vault_path"])
        if not os.path.exists(data_file):  # a missing file reads as an empty vault, so the call is refused instead
            raise StoreError(f"the vault data file {data_file} named by {self.vault_config} is missing; refused")
        for name in VAULT_ENV_OVERRIDES:
            if name in os.environ:
                raise StoreError(f"{name} is set and overrides the vault config {self.vault_config}; refused")

    def read_text(self, entry):
        """The entry's exact text, or None when it is absent. One read; every failure raises StoreError."""
        self._bind()
        if self._reader is not None and self._reader.is_alive():
            raise StoreError("the vault read is still blocked on its lock")
        if self.lib not in sys.path:  # appended, never first: the vault's secrets.py CLI would shadow the stdlib module
            sys.path.append(self.lib)
        box = {}

        def read():
            try:
                # sys.path is searched in order and the library is appended, so an earlier vault_secrets would win.
                # Both specs are found without running any package code, so a foreign package is refused unrun.
                want = importlib.machinery.PathFinder.find_spec("vault_secrets", [self.lib])
                got = importlib.util.find_spec("vault_secrets")
                if want is None or got is None or got.origin is None or want.origin is None \
                        or os.path.realpath(got.origin) != os.path.realpath(want.origin):
                    box["error"] = "vault_secrets resolves outside the configured library"
                    return
                from vault_secrets import core
                box["text"] = core.get_secret_value(entry)
            except BaseException as exc:  # a library hard stop is SystemExit: it must not end the server
                log.debug("vault read failed error=%s", type(exc).__name__)
                box["error"] = type(exc).__name__

        self._reader = threading.Thread(target=read, daemon=True)
        self._reader.start()
        self._reader.join(VAULT_READ_BOUND_S)
        if self._reader.is_alive():
            raise StoreError(f"the vault read of {entry} did not finish in {VAULT_READ_BOUND_S:g} s")
        if "error" in box:
            raise StoreError(f"cannot read the {entry} vault entry: {box['error']}")
        return box.get("text")

    def load(self, entry):
        """The entry as parsed JSON, or None when it is absent. A text that is not JSON raises StoreError, with no
        chained cause: the raise sits outside any except block (B5)."""
        text = self.read_text(entry)
        if text is None:
            return None
        doc = _loads(text)
        if doc is _UNPARSED:
            raise StoreError(f"the {entry} vault entry is not valid JSON")
        return doc

    def save(self, entry, doc):
        self._bind()
        try:
            proc = self.runner(
                [sys.executable, os.path.join(self.lib, "secrets.py"), "set", entry,
                 "--notes", "boardctl web bridge (board-center vault)"],
                input=json.dumps(doc, sort_keys=True), text=True, capture_output=True,
                timeout=VAULT_WRITE_TIMEOUT_S, env={**os.environ, "NVAULT_CONFIG": self.vault_config})
        except subprocess.TimeoutExpired:
            raise StoreError(f"the vault write of {entry} timed out; nothing was stored") from None
        if proc.returncode != 0:
            raise StoreError(f"the vault write of {entry} exited {proc.returncode}; nothing was stored")


class Bridge:
    """The request logic. The store, the clock and the socket path are injected, so tests pass fakes."""

    def __init__(self, bearer, socket_path, store, clock=time.time, socket_timeout=SOCKET_TIMEOUT_S, history_dir=HISTORY_DIR):
        self.bearer, self.socket_path, self.store = bearer, socket_path, store
        self.clock, self.socket_timeout, self.history_dir = clock, socket_timeout, history_dir
        self.lock = threading.Lock()

    def bearer_ok(self, header):
        prefix = "Bearer "
        if not isinstance(header, str) or not header.startswith(prefix):
            return False
        return hmac.compare_digest(header[len(prefix):].encode(), self.bearer.encode())

    def forward(self, body):
        """One good /api request: the op check, the encoded line's cap, then the daemon socket. Returns (status, reply).
        The cap is on the encoded line, not the raw body: ensure_ascii expands non-ASCII text, and the daemon's
        readline(65536) cuts a longer line into a malformed request. Over the cap, nothing is forwarded (413)."""
        if body.get("op") not in OPS:
            return 400, {"ok": False, "error": "unknown op"}
        line = (json.dumps(body) + "\n").encode()
        if len(line) > MAX_BODY:
            return 413, {"ok": False, "error": "forwarded line is over the daemon request cap"}
        try:
            return 200, self._daemon_call(line)
        except ClientError as exc:
            return 502, {"ok": False, "error": str(exc)}

    def _daemon_call(self, line):
        """Derived from mcp/server.py daemon_call: one line out, one line back, 5 s timeout, reply capped."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                log.debug("daemon call bytes=%s", len(line))
                sock.settimeout(self.socket_timeout)
                sock.connect(self.socket_path)
                sock.sendall(line)
                with sock.makefile("rb") as stream:
                    reply_line = stream.readline(REPLY_CAP + 1)
        except OSError as exc:
            raise ClientError(f"socket {self.socket_path} unreachable: {exc.strerror or type(exc).__name__}") from None
        if len(reply_line) > REPLY_CAP:
            raise ClientError("reply too long")
        reply = _loads(reply_line)
        if not isinstance(reply, dict):
            raise ClientError("malformed reply")
        return reply

    def _passkeys(self):
        """The passkey document. Absent is an empty list; a malformed one raises, so nothing is ever written over it."""
        doc = self.store.load(PASSKEY_ENTRY)
        if doc is None:
            return {"credentials": []}
        if not (isinstance(doc, dict) and isinstance(doc.get("credentials"), list)):
            raise StoreError(f"the {PASSKEY_ENTRY} vault entry is malformed")
        return doc

    def _enroll_doc(self):
        """The enroll document. Absent means no token; a malformed one raises rather than reading as no token."""
        doc = self.store.load(ENROLL_ENTRY)
        if doc is None:
            return {}
        if not isinstance(doc, dict):
            raise StoreError(f"the {ENROLL_ENTRY} vault entry is malformed")
        return doc

    def _token_valid(self, doc, token):
        sha, expires = doc.get("sha256"), doc.get("expires")
        if doc.get("consumed") or not isinstance(sha, str) or not _is_time(expires):
            return False
        if self.clock() > expires:
            return False
        digest = hashlib.sha256(token.encode()).hexdigest()
        return hmac.compare_digest(digest.encode(), sha.encode())

    def list_credentials(self):
        with self.lock:
            return 200, {"credentials": self._passkeys()["credentials"]}

    def enroll_check(self, token):
        with self.lock:
            return 200, {"valid": self._token_valid(self._enroll_doc(), token)}

    def config(self):
        """The board-center config entry and its signature, from one read of its text. The signature is the one
        config.py VaultStore.signature gives: sha256 of the exact text. Absent gives nulls; not JSON raises StoreError."""
        with self.lock:  # every store call holds the lock: one serialized path to the vault, as the state model says
            text = self.store.read_text(CONFIG_ENTRY)
        if text is None:
            return 200, {"doc": None, "expect": None}
        doc = _loads(text)
        if doc is _UNPARSED:
            raise StoreError(f"the {CONFIG_ENTRY} vault entry is not valid JSON")
        return 200, {"doc": doc, "expect": hashlib.sha256(text.encode()).hexdigest()}

    def enroll(self, token, credential):
        with self.lock:
            if not self._token_valid(self._enroll_doc(), token):
                return 403, {"ok": False, "error": "enroll token is not valid"}
            passkeys = self._passkeys()  # read first: a malformed document refuses the enroll before anything is written
            self.store.save(ENROLL_ENTRY, {"consumed": True})  # burn the token before the credential is written
            passkeys["credentials"].append({**credential, "created": int(self.clock())})
            self.store.save(PASSKEY_ENTRY, passkeys)
            return 200, {"ok": True}

    def history_read(self, body):
        """POST /history. A stateless read: no lock, no shared state, nothing written (B7)."""
        keys, since, limit = _history_params(body)
        rows = _history_rows(self.history_dir, since, keys)
        return 200, {"ok": True, "rows": _thin(rows, limit)}

    def bump_counter(self, cred_id, counter):
        with self.lock:
            passkeys = self._passkeys()
            for cred in passkeys["credentials"]:
                if isinstance(cred, dict) and cred.get("id") == cred_id:
                    if not _is_count(cred.get("counter")):
                        raise StoreError(f"a stored credential in {PASSKEY_ENTRY} has a malformed counter")
                    if counter <= cred["counter"]:
                        return 409, {"ok": False, "error": "counter is not greater than the stored one"}
                    cred["counter"] = counter
                    self.store.save(PASSKEY_ENTRY, passkeys)
                    return 200, {"ok": True}
            return 404, {"ok": False, "error": "unknown credential"}


def _is_time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _history_params(body):
    """The /history fields, checked. Returns (keys set, since, limit) or raises _Reject 400."""
    keys = body.get("keys")
    if not (isinstance(keys, list) and 1 <= len(keys) <= HISTORY_KEYS_MAX and all(_text(k) for k in keys)):
        raise _Reject(400, f"keys must be a list of 1 to {HISTORY_KEYS_MAX} non-empty strings")
    since = body.get("since", 0)
    if not (_is_time(since) and math.isfinite(since)):
        raise _Reject(400, "since must be a finite number")
    limit = body.get("limit", HISTORY_LIMIT_DEFAULT)
    if not (isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= HISTORY_LIMIT_MAX):
        raise _Reject(400, f"limit must be an integer from 1 to {HISTORY_LIMIT_MAX}")
    return set(keys), since, limit


def _history_segments(directory):
    """Sorted (number, path) pairs of the segment files; empty when the directory is absent or unreadable."""
    try:
        names = os.listdir(directory)
    except OSError as err:
        log.debug("no history folder error=%s", type(err).__name__)
        return []
    found = []
    for name in names:
        match = SEG_RE.match(name)
        if match:
            found.append((int(match.group(1)), os.path.join(directory, name)))
    return sorted(found)


def _history_row(raw, since, keys):
    """One ring line as {"t", "r"} with r filtered to keys, or None for a torn or out-of-range line (H3)."""
    try:
        row = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as err:
        log.debug("torn history row skipped error=%s", type(err).__name__)
        return None
    if not isinstance(row, dict):
        return None
    t, r = row.get("t"), row.get("r")
    if not (_is_time(t) and math.isfinite(t)) or not isinstance(r, dict) or t < since:
        return None
    return {"t": t, "r": {k: v for k, v in r.items() if k in keys}}


T_PREFIX = re.compile(rb'\{"t":\s*(-?[0-9][0-9.eE+-]*)\s*,')  # the time history.py writes first on every line
TAIL_BYTES = 1 << 20  # how much of a segment's end is read to find its newest time; a line is about 22 KB


def _prefix_t(raw):
    """The time at the start of a ring line, read without parsing the line, or None when it has no readable one."""
    match = T_PREFIX.match(raw)
    if match is None:
        return None
    try:
        t = float(match.group(1))
    except ValueError:
        log.debug("history row holds no time")
        return None
    return t if math.isfinite(t) else None


def _newest_t(handle):
    """The time of the last line in a segment whose start can be read, or None when none can: the caller reads it all."""
    size = handle.seek(0, os.SEEK_END)
    start = max(size - TAIL_BYTES, 0)
    handle.seek(start)
    for raw in reversed(handle.read().split(b"\n")):  # a mid-line first piece never matches: JSON escapes its quotes
        t = _prefix_t(raw)
        if t is not None:
            return t
    return None


def _history_rows(directory, since, keys):
    """Rows in time order from every segment. A segment that cannot be read is skipped whole. A segment whose newest
    line is older than since is skipped unread, and a line whose leading time is older than since is never parsed,
    so a short window over a large ring stays cheap."""
    rows = []
    for _, path in _history_segments(directory):
        try:
            with open(path, "rb") as handle:
                newest = _newest_t(handle)
                if newest is not None and newest < since:
                    continue
                handle.seek(0)
                lines = handle.readlines()
        except OSError as err:
            log.debug("history file not read error=%s", type(err).__name__)
            continue
        for raw in lines:
            t = _prefix_t(raw)
            if t is not None and t < since:
                continue
            row = _history_row(raw, since, keys)
            if row is not None:
                rows.append(row)
    return rows


def _thin(rows, limit):
    """At most limit rows spread evenly over the whole window, the newest always kept, so a long window shows its
    whole span rather than only its last limit rows."""
    if len(rows) <= limit:
        return rows
    step = -(-len(rows) // limit)
    return rows[::-1][::step][::-1]


PATHS = ("/api", "/config", "/history", "/auth/credentials", "/auth/enroll-check", "/auth/counter")


def _known(path):
    """The path when it is one the bridge serves, else "other": a caller's own text never reaches a log line."""
    return path if path in PATHS else "other"


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = CLIENT_TIMEOUT_S

    def log_message(self, fmt, *args):  # no request lines reach the log: B5
        pass

    def log_error(self, fmt, *args):
        pass

    def do_GET(self):
        log.debug("GET request path=%s", _known(self.path))
        self._route("GET")

    def do_POST(self):
        log.debug("POST request path=%s", _known(self.path))
        self._route("POST")

    def _route(self, method):
        bridge = self.server.bridge
        if not bridge.bearer_ok(self.headers.get("Authorization")):
            log.info("request refused status=401 path=%s", _known(self.path))
            return self._send(401, {"ok": False, "error": "unauthorized"})
        try:
            status, obj = self._dispatch(bridge, method, self.path)
        except _Reject as exc:
            log.debug("request refused status=%s", exc.status)
            status, obj = exc.status, {"ok": False, "error": exc.error}
        except StoreError as exc:
            log.debug("vault entry not usable")
            status, obj = 503, {"ok": False, "error": str(exc)}
        except Exception as exc:  # a bug answers 500 and the server keeps serving
            log.debug("request failed error=%s", type(exc).__name__)
            status, obj = 500, {"ok": False, "error": "internal error"}
            print(f"bridge: request failed with {type(exc).__name__}", file=sys.stderr)
        log.log(logging.DEBUG if status < 400 else logging.INFO, "answered status=%s path=%s", status, _known(self.path))
        self._send(status, obj)

    def _dispatch(self, bridge, method, path):
        if method == "GET" and path == "/auth/credentials":
            return bridge.list_credentials()
        if method == "GET" and path == "/config":
            return bridge.config()
        if method != "POST":
            raise _Reject(404, "not found")
        if path == "/api":
            return bridge.forward(self._json_body())
        if path == "/auth/enroll-check":
            token = self._json_body().get("enroll_token")
            if not _text(token):
                raise _Reject(400, "enroll_token must be a non-empty string")
            return bridge.enroll_check(token)
        if path == "/auth/credentials":
            body = self._json_body()
            token, cred = body.get("enroll_token"), _parse_credential(body.get("credential"))
            if not _text(token) or cred is None:
                raise _Reject(400, "enroll_token and a complete credential are required")
            return bridge.enroll(token, cred)
        if path == "/auth/counter":
            body = self._json_body()
            cred_id, counter = body.get("id"), body.get("counter")
            if not _text(cred_id) or not _is_count(counter):
                raise _Reject(400, "id must be a string and counter a non-negative integer")
            return bridge.bump_counter(cred_id, counter)
        if path == "/history":
            return bridge.history_read(self._json_body())
        raise _Reject(404, "not found")

    def _json_body(self):
        """The parsed JSON object body. A body over MAX_BODY is refused unread."""
        declared = self.headers.get("Content-Length", "")
        if not (declared.isascii() and declared.isdecimal()):  # isdigit() takes "²", which int() refuses
            raise _Reject(400, "missing or bad Content-Length")
        length = int(declared)
        if length > MAX_BODY:
            raise _Reject(413, "body is over the size limit")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _Reject(400, "body ended early")
        obj = _loads(raw)
        if not isinstance(obj, dict):
            raise _Reject(400, "body is not a JSON object")
        return obj

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError as err:  # the client hung up before the answer; the server keeps serving
            log.debug("client hung up before the answer error=%s", type(err).__name__)
            self.close_connection = True


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, bridge, address=(HOST, PORT)):
        self.bridge = bridge
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        """A client that hangs up or sends garbage ends its own connection. Only the exception type is written: B5, B6."""
        exc_type = sys.exc_info()[0]
        print(f"bridge: a connection ended with {exc_type.__name__ if exc_type else 'unknown'}", file=sys.stderr)


def write_token_file(path, bearer):
    """The bearer, mode 0640, group boardctl-web when that group exists."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as handle:
        handle.write(bearer)
    os.chmod(path, 0o640)
    try:
        gid = grp.getgrnam(TOKEN_GROUP).gr_gid
    except KeyError:
        log.debug("token group is unknown, token file keeps its group")
        return
    os.chown(path, -1, gid)


def run_serve(socket_path, token_file, port, store, clock=time.time, history_dir=HISTORY_DIR):
    """Start the bridge. Returns the exit status: 2 when the vault cannot be read, since it never serves without it."""
    try:
        store.load(PASSKEY_ENTRY)
        store.load(ENROLL_ENTRY)
    except StoreError as exc:
        log.debug("vault not readable, not serving")
        print(f"bridge: {exc}; not serving", file=sys.stderr)
        return 2
    bearer = secrets.token_hex(32)
    write_token_file(token_file, bearer)
    server = Server(Bridge(bearer, socket_path, store, clock, history_dir=history_dir), (HOST, port))
    print(f"bridge: serving on {HOST}:{server.server_address[1]}", file=sys.stderr)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def mint_link(store, base, clock=time.time, out=None):
    """One enroll token: only its sha256 and expiry are stored, replacing any earlier token. The link is the only
    place the raw token appears. Returns 0, or 1 when the store refuses (no link is printed)."""
    out = out or sys.stdout
    token = secrets.token_urlsafe(32)
    try:
        store.save(ENROLL_ENTRY, {"sha256": hashlib.sha256(token.encode()).hexdigest(),
                                  "expires": int(clock()) + ENROLL_TTL_S})
    except StoreError as exc:
        log.debug("no enroll link was stored")
        print(f"bridge: {exc}; no link was made", file=sys.stderr)
        return 1
    print(f"{base.rstrip('/')}/enroll?t={token}", file=out)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["mint-link"]:
        parser = argparse.ArgumentParser(prog="bridge mint-link")
        parser.add_argument("--base", default=DEFAULT_BASE)
        args = parser.parse_args(argv[1:])
        return mint_link(VaultStore(), args.base)
    if argv[:1] == ["serve"]:
        argv = argv[1:]
    parser = argparse.ArgumentParser(prog="bridge serve")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--history-dir", default=HISTORY_DIR)
    args = parser.parse_args(argv)
    return run_serve(args.socket, args.token_file, args.port, VaultStore(), history_dir=args.history_dir)


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("web-bridge", daemon=True)
    sys.exit(main())
