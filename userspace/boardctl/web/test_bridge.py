"""Tests for the web bridge. A real loopback server on an ephemeral port, a fake daemon on a real AF_UNIX socket, a fake
store and a fake clock. Nothing touches a live path: no /run, /etc, /var, real vault or live socket."""
import contextlib
import copy
import hashlib
import http.client
import io
import json
import os
import random
import secrets
import socket
import sys
import stat
import tempfile
import threading
import time
import traceback
import unittest
from collections import defaultdict
from unittest import mock

from . import bridge as b
from ..seed_parts import in_parts

DEFAULT_AUTH = object()  # req() sends the suite's good bearer unless a test passes auth explicitly, even None
CLIENT_TIMEOUT_S = 3.0  # every client socket is bounded: a bridge that stops answering fails the test within seconds
JOIN_TIMEOUT_S = 5.0  # every thread the tests wait on is bounded the same way
FUZZ_SEEDS, FUZZ_REQUESTS, FUZZ_THREADS = 300, 60, 4
FUZZ_KINDS = ("good", "bad-bearer", "bad-op", "oversize", "malformed", "enroll", "double-enroll", "expired",
              "counter-up", "counter-down")
ALLOWED_FUZZ_STATUS = {200, 400, 401, 403, 404, 409, 413}
SEED_CRED = {"id": "c1", "publicKey": "pk-1", "counter": 5, "transports": ["usb"], "created": 1}



def _write(tmp, name, text):
    path = os.path.join(tmp, name)
    with open(path, "w") as handle:
        handle.write(text)
    return path


def _vault_config(tmp):
    """A vault config the library would honour: a JSON object naming an existing data file and a master key file."""
    data = _write(tmp, "vault.bin", "")
    return _write(tmp, "config.json", json.dumps({"vault_path": data, "master_key_file": os.path.join(tmp, "master.key")}))


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FakeStore:
    """An in-memory vault. Every saved document is kept in history, so counter monotonicity can be checked (B4).
    Each call counts as in flight for `delay` seconds. A call that starts while another is in flight is an overlap, and
    the state model needs zero overlaps. The counter lock guards the bookkeeping only; it never serializes calls."""

    def __init__(self, docs=None):
        self.docs = copy.deepcopy(docs or {})
        self.raw = {}  # entries whose exact text is set directly (the config entry), for read_text
        self.history = defaultdict(list)
        self.loads, self.saves, self.reads = [], [], []
        self.fail = False
        self.delay = 0.0
        self.active = self.overlaps = 0
        self._meta = threading.Lock()

    @contextlib.contextmanager
    def _call(self, log, entry):
        with self._meta:
            log.append(entry)
            self.active += 1
            if self.active > 1:
                self.overlaps += 1
        try:
            if self.delay:
                time.sleep(self.delay)  # widen the window in which an unlocked call would overlap another
            if self.fail:
                raise b.StoreError("the fake vault is down")
            yield
        finally:
            with self._meta:
                self.active -= 1

    def load(self, entry):
        with self._call(self.loads, entry):
            return copy.deepcopy(self.docs.get(entry))

    def read_text(self, entry):
        with self._call(self.reads, entry):
            if entry in self.raw:
                return self.raw[entry]
            doc = self.docs.get(entry)
            return None if doc is None else json.dumps(doc, sort_keys=True)

    def save(self, entry, doc):
        snapshot = json.loads(json.dumps(doc))
        with self._call(self.saves, entry):
            self.docs[entry] = snapshot
            self.history[entry].append(snapshot)


class FakeDaemon:
    """The daemon socket on a real AF_UNIX path. Records each line it receives; replies ok unless reply= is set."""

    def __init__(self, path):
        self.path, self.lines, self.reply = path, [], None
        self._lock, self._stop = threading.Lock(), threading.Event()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(64)
        self.sock.settimeout(0.1)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve_one, args=(conn,), daemon=True).start()

    def _serve_one(self, conn):
        with conn:
            conn.settimeout(5)
            with conn.makefile("rb") as stream:
                line = stream.readline(1 << 22)
            with self._lock:
                self.lines.append(line)
            try:
                if self.reply is not None:
                    conn.sendall(self.reply)
                else:
                    conn.sendall((json.dumps({"ok": True, "echo": json.loads(line)}) + "\n").encode())
            except OSError:
                pass  # the bridge hung up first (an oversize reply); nothing to answer

    def close(self):
        self._stop.set()
        self.sock.close()


def _token_doc(token, expires):
    return {"sha256": hashlib.sha256(token.encode()).hexdigest(), "expires": expires}


def _exchange(port, method, path, auth, body=None, length=None):
    """One request on a fresh connection. Returns (status, body text). length overrides Content-Length (no body sent)."""
    conn = http.client.HTTPConnection(b.HOST, port, timeout=CLIENT_TIMEOUT_S)  # a regression goes red, never blocks
    headers = {}
    if auth is not None:
        headers["Authorization"] = auth
    if length is not None:
        headers["Content-Length"] = str(length)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read().decode(errors="replace")
    finally:
        conn.close()


class BridgeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bw", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.clock = FakeClock(1_000_000)
        self.store = FakeStore({b.PASSKEY_ENTRY: {"credentials": [copy.deepcopy(SEED_CRED)]}})
        self.sock_path = os.path.join(tmp.name, "d.sock")
        self.daemon = FakeDaemon(self.sock_path)
        self.addCleanup(self.daemon.close)
        self.bearer = secrets.token_hex(32)
        self.server = b.Server(b.Bridge(self.bearer, self.sock_path, self.store, clock=self.clock), (b.HOST, 0))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self._stop_server)
        self.port = self.server.server_address[1]
        self.auth = f"Bearer {self.bearer}"

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def req(self, method, path, body=None, auth=DEFAULT_AUTH, raw=None):
        """Returns (status, parsed JSON body)."""
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        status, text = _exchange(self.port, method, path, self.auth if auth is DEFAULT_AUTH else auth, body=data)
        return status, json.loads(text)

    def mint(self):
        out = io.StringIO()
        self.assertEqual(b.mint_link(self.store, "https://board.test", clock=self.clock, out=out), 0)
        self.store.saves.clear()  # the mint's own write is not a write by the request under test
        return out.getvalue().strip().split("t=", 1)[1]

    def assert_alive(self):
        status, _ = self.req("GET", "/auth/credentials")
        self.assertEqual(status, 200)


class ApiForwardTests(BridgeCase):
    def test_ops_are_the_thirteen(self):
        self.assertEqual(len(b.OPS), 13)
        for op in ("config_schema", "config_check", "config_defaults", "config_versions", "config_version"):
            self.assertIn(op, b.OPS)

    def test_every_op_is_forwarded_as_the_exact_bytes(self):
        for op in sorted(b.OPS):
            body = {"op": op, "key": "value", "n": 3}
            status, reply = self.req("POST", "/api", body)
            self.assertEqual(status, 200)
            self.assertTrue(reply["ok"])
        self.assertEqual(len(self.daemon.lines), len(b.OPS))
        for line, op in zip(self.daemon.lines, sorted(b.OPS)):
            self.assertEqual(line, (json.dumps({"op": op, "key": "value", "n": 3}) + "\n").encode())

    def test_journal_is_forwarded(self):
        status, reply = self.req("POST", "/api", {"op": "journal", "n": 5})
        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertEqual(self.daemon.lines, [(json.dumps({"op": "journal", "n": 5}) + "\n").encode()])

    def test_daemon_refusal_is_200_with_ok_false(self):
        self.daemon.reply = b'{"ok": false, "error": "no such key"}\n'
        status, reply = self.req("POST", "/api", {"op": "get", "key": "x"})
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"ok": False, "error": "no such key"})

    def test_socket_down_is_502(self):
        self.daemon.close()
        os.unlink(self.sock_path)
        status, reply = self.req("POST", "/api", {"op": "status"})
        self.assertEqual(status, 502)
        self.assertFalse(reply["ok"])

    def test_oversize_daemon_reply_is_502(self):
        self.daemon.reply = b"x" * (b.REPLY_CAP + 10) + b"\n"
        status, reply = self.req("POST", "/api", {"op": "status"})
        self.assertEqual(status, 502)
        self.assertEqual(reply["error"], "reply too long")

    def test_bad_op_is_400_and_not_forwarded(self):
        status, _ = self.req("POST", "/api", {"op": "shell"})
        self.assertEqual(status, 400)
        self.assertEqual(self.daemon.lines, [])


class AuthAndBodyTests(BridgeCase):
    def test_missing_or_wrong_bearer_is_401_and_reaches_nothing(self):
        for auth in (None, "Bearer wrong", f"Basic {self.bearer}", self.bearer):
            status, _ = self.req("POST", "/api", {"op": "status"}, auth=auth)
            self.assertEqual(status, 401, auth)
            status, _ = self.req("GET", "/auth/credentials", auth=auth)
            self.assertEqual(status, 401, auth)
        self.assertEqual(self.daemon.lines, [])
        self.assertEqual(self.store.loads, [])

    def test_malformed_body_is_400(self):
        for raw in (b"{not json", b"[1, 2]", b"\xff\xfe", b'{"op": NaN}'):
            status, _ = self.req("POST", "/api", raw=raw)
            self.assertEqual(status, 400, raw)
        self.assertEqual(self.daemon.lines, [])

    def test_oversize_body_is_413_and_unread(self):
        status, _ = _exchange(self.port, "POST", "/api", self.auth, length=b.MAX_BODY + 1)
        self.assertEqual(status, 413)
        self.assertEqual(self.daemon.lines, [])

    def test_unknown_path_is_404(self):
        self.assertEqual(self.req("GET", "/nope")[0], 404)
        self.assertEqual(self.req("POST", "/auth/nope", {})[0], 404)


class CredentialEndpointTests(BridgeCase):
    def test_list_credentials_is_200(self):
        status, body = self.req("GET", "/auth/credentials")
        self.assertEqual(status, 200)
        self.assertEqual(body["credentials"], [SEED_CRED])

    def test_enroll_check_reports_validity_and_never_consumes(self):
        token = self.mint()
        for _ in range(2):
            self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": token}), (200, {"valid": True}))
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": "nope"}), (200, {"valid": False}))
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": ""})[0], 400)

    def test_enroll_appends_with_created_then_token_is_spent(self):
        token = self.mint()
        new = {"id": "c2", "publicKey": "pk-2", "counter": 0, "transports": []}
        self.assertEqual(self.req("POST", "/auth/credentials", {"enroll_token": token, "credential": new})[0], 200)
        added = self.store.docs[b.PASSKEY_ENTRY]["credentials"][-1]
        self.assertEqual(added, {**new, "created": 1_000_000})
        self.assertEqual(self.req("POST", "/auth/credentials", {"enroll_token": token, "credential": new})[0], 403)
        self.assertEqual(len(self.store.docs[b.PASSKEY_ENTRY]["credentials"]), 2)

    def test_enroll_with_bad_token_is_403_and_stores_nothing(self):
        self.mint()
        new = {"id": "c2", "publicKey": "pk-2", "counter": 0, "transports": []}
        status, _ = self.req("POST", "/auth/credentials", {"enroll_token": "wrong", "credential": new})
        self.assertEqual(status, 403)
        self.assertEqual(self.store.saves, [])

    def test_enroll_malformed_is_400(self):
        token = self.mint()
        bad = [{"id": "c2", "publicKey": "pk", "counter": True, "transports": []},
               {"id": "c2", "publicKey": "pk", "counter": 1, "transports": "usb"},
               {"id": "", "publicKey": "pk", "counter": 1, "transports": []}]
        for cred in bad:
            self.assertEqual(self.req("POST", "/auth/credentials", {"enroll_token": token, "credential": cred})[0],
                             400)
        self.assertEqual(self.store.saves, [])

    def test_counter_up_is_200_down_or_equal_409_unknown_404(self):
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": 9})[0], 200)
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": 3})[0], 409)
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": 9})[0], 409)
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "zz", "counter": 99})[0], 404)
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": -1})[0], 400)
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": True})[0], 400)
        self.assertEqual(self.store.docs[b.PASSKEY_ENTRY]["credentials"][0]["counter"], 9)


class LifecycleTests(BridgeCase):
    def test_store_failure_is_503_and_server_keeps_serving(self):
        self.store.fail = True
        self.assertEqual(self.req("GET", "/auth/credentials")[0], 503)
        self.store.fail = False
        self.assert_alive()

    def test_hung_up_client_does_not_kill_server(self):
        with socket.create_connection((b.HOST, self.port), timeout=CLIENT_TIMEOUT_S) as sock:
            sock.sendall(b"POST /api HTTP/1.0\r\nAuthorization: " + self.auth.encode() + b"\r\nContent-Length: 100\r\n\r\n{")
        self.assert_alive()

    def test_non_decimal_content_length_is_400_not_500(self):
        """isdigit() accepts a superscript two, which int() refuses: the guard must use isdecimal on ASCII only."""
        for declared in ("\u00b2".encode("latin-1"), b"-1", b"1e3", b" "):
            with self.subTest(declared=declared), socket.create_connection((b.HOST, self.port), timeout=CLIENT_TIMEOUT_S) as sock:
                sock.sendall(b"POST /api HTTP/1.0\r\nAuthorization: " + self.auth.encode() + b"\r\nContent-Length: " + declared
                             + b"\r\n\r\n")
                reply = sock.recv(65536).split(b"\r\n", 1)[0]
                self.assertIn(b" 400 ", reply)
        self.assert_alive()

    def test_unit_keeps_the_token_directory_and_does_not_loop_on_an_unreadable_vault(self):
        """The container bind-mounts /run/boardctl-web: a stop must not remove it. Exit 2 is an unreadable vault."""
        unit = os.path.join(os.path.dirname(__file__), "..", "..", "..", "packaging", "boardctl-web-bridge.service")
        with open(unit) as handle:
            lines = {line.strip() for line in handle if line.strip() and not line.startswith("#")}
        self.assertIn("RuntimeDirectory=boardctl-web", lines)
        self.assertIn("RuntimeDirectoryPreserve=yes", lines)
        self.assertIn("RestartPreventExitStatus=2", lines)

    def test_mint_link_prints_once_expires_and_replaces_earlier(self):
        out = io.StringIO()
        self.assertEqual(b.mint_link(self.store, "https://board.test/", clock=self.clock, out=out), 0)
        line = out.getvalue()
        self.assertTrue(line.startswith("https://board.test/enroll?t="))
        token = line.strip().split("t=", 1)[1]
        self.assertNotIn(token, json.dumps(self.store.docs))
        self.assertEqual(self.store.docs[b.ENROLL_ENTRY]["expires"], 1_000_000 + 900)
        self.clock.now = 1_000_000 + 900
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": token})[1], {"valid": True})
        self.clock.now = 1_000_000 + 901
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": token})[1], {"valid": False})
        self.clock.now = 1_000_000
        old = self.mint()
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": token})[1], {"valid": False})
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": old})[1], {"valid": True})

    def test_mint_link_command_defaults_its_base_to_the_shipped_host(self):
        """mint-link with no --base links to https://board.shellware.com, the RP and origin the app ships with."""
        with mock.patch.object(b, "mint_link", return_value=0) as mint, mock.patch.object(b, "VaultStore"):
            self.assertEqual(b.main(["mint-link"]), 0)
        self.assertEqual(mint.call_args.args[1], "https://board.shellware.com")

    def test_mint_link_refused_by_store_prints_nothing(self):
        self.store.fail = True
        out = io.StringIO()
        self.assertEqual(b.mint_link(self.store, "https://board.test", clock=self.clock, out=out), 1)
        self.assertEqual(out.getvalue(), "")

    def test_serve_exits_2_when_vault_is_unreadable(self):
        self.store.fail = True
        with tempfile.TemporaryDirectory(prefix="bw", dir="/tmp") as tmp:
            token_file = os.path.join(tmp, "bridge-token")
            err, result = io.StringIO(), []
            # run_serve would block in serve_forever if it served: it runs on a daemon thread with a bounded join
            runner = threading.Thread(target=lambda: result.append(b.run_serve(self.sock_path, token_file, 0, self.store)),
                                      daemon=True)
            with contextlib.redirect_stderr(err):
                runner.start()
                runner.join(JOIN_TIMEOUT_S)
            self.assertFalse(runner.is_alive(), "run_serve kept serving with an unreadable vault")
            self.assertEqual(result, [2])
            self.assertFalse(os.path.exists(token_file))
            self.assertIn("not serving", err.getvalue())

    def test_token_file_is_mode_0640_with_the_bearer(self):
        with tempfile.TemporaryDirectory(prefix="bw", dir="/tmp") as tmp:
            path = os.path.join(tmp, "bridge-token")
            b.write_token_file(path, "abc123")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
            with open(path) as handle:
                self.assertEqual(handle.read(), "abc123")

    def test_vault_write_puts_the_document_on_stdin_not_argv(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess_result(0)

        with tempfile.TemporaryDirectory() as tmp:
            vault_config = _vault_config(tmp)
            store = b.VaultStore(vault_config=vault_config, lib="/nonexistent/lib", runner=runner)
            with mock.patch.dict(os.environ):  # save() sets NVAULT_CONFIG when absent; keep the test process environment clean
                for name in ("NVAULT_CONFIG",) + b.VAULT_ENV_OVERRIDES:
                    os.environ.pop(name, None)
                store.save(b.ENROLL_ENTRY, {"sha256": "deadbeef", "expires": 5})
        argv, kwargs = calls[0]
        self.assertNotIn("deadbeef", " ".join(argv))
        self.assertEqual(json.loads(kwargs["input"]), {"sha256": "deadbeef", "expires": 5})
        self.assertEqual(kwargs["env"]["NVAULT_CONFIG"], vault_config)

    def test_a_vault_library_found_outside_the_configured_one_is_refused(self):
        """sys.path order decides the import: a vault_secrets that is not under the configured lib refuses the read."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "foreign-ran")
            for where in ("other", "lib"):
                pkg = os.path.join(tmp, where, "vault_secrets")
                os.makedirs(pkg)
                _write(pkg, "__init__.py", f"open({marker!r}, 'w').close()\n" if where == "other" else "")
                _write(pkg, "core.py", "def get_secret_value(entry):\n    return '{}'\n")
            store = b.VaultStore(vault_config=_vault_config(tmp), lib=os.path.join(tmp, "lib"))
            with mock.patch.dict(os.environ), mock.patch.dict("sys.modules"), \
                    mock.patch.object(sys, "path", [os.path.join(tmp, "other")] + sys.path):
                for name in ("NVAULT_CONFIG",) + b.VAULT_ENV_OVERRIDES:
                    os.environ.pop(name, None)
                for name in [m for m in list(sys.modules) if m.startswith("vault_secrets")]:
                    del sys.modules[name]
                with self.assertRaisesRegex(b.StoreError, "outside the configured library"):
                    store.read_text(b.PASSKEY_ENTRY)
                self.assertFalse(os.path.exists(marker), "the foreign package ran before the refusal")

    def test_a_vault_read_blocked_past_its_bound_refuses_within_the_bound(self):
        """VAULT_READ_BOUND_S at its shipped 0.5 s: a library read that blocks is refused, and the call returns in time."""
        self.assertEqual(b.VAULT_READ_BOUND_S, 0.5)
        with tempfile.TemporaryDirectory() as tmp:
            pkg = os.path.join(tmp, "lib", "vault_secrets")
            os.makedirs(pkg)
            _write(pkg, "__init__.py", "")
            _write(pkg, "core.py", "import time\n\ndef get_secret_value(entry):\n    time.sleep(3)\n    return None\n")
            store = b.VaultStore(vault_config=_vault_config(tmp), lib=os.path.join(tmp, "lib"))
            lib = os.path.join(tmp, "lib")
            with mock.patch.dict(os.environ), mock.patch.dict("sys.modules"), \
                    mock.patch.object(sys, "path", [lib] + sys.path):
                for name in ("NVAULT_CONFIG",) + b.VAULT_ENV_OVERRIDES:
                    os.environ.pop(name, None)
                for name in [m for m in list(sys.modules) if m.startswith("vault_secrets")]:
                    del sys.modules[name]
                start = time.monotonic()
                with self.assertRaisesRegex(b.StoreError, "did not finish in 0.5 s"):
                    store.read_text(b.PASSKEY_ENTRY)
                self.assertLess(time.monotonic() - start, 1.5)
                with self.assertRaisesRegex(b.StoreError, "still blocked"):  # no second read starts meanwhile
                    store.read_text(b.PASSKEY_ENTRY)

    def test_vault_config_the_library_would_not_honour_refuses_before_any_vault_call(self):
        """As config.py: a missing, non-JSON or incomplete vault config, a missing data file, or an env override refuses."""
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess_result(0)

        with tempfile.TemporaryDirectory() as tmp:
            good = _vault_config(tmp)
            cases = {
                "missing": os.path.join(tmp, "absent.json"),
                "not JSON": _write(tmp, "bad.json", "{not json"),
                "not an object": _write(tmp, "list.json", "[]"),
                "no vault_path": _write(tmp, "novp.json", json.dumps({"master_key_file": "k"})),
                "no master_key_file": _write(tmp, "nokey.json", json.dumps({"vault_path": os.path.join(tmp, "vault.bin")})),
                "data file missing": _write(tmp, "nodata.json", json.dumps({"vault_path": os.path.join(tmp, "gone.bin"),
                                                                            "master_key_file": "k"})),
            }
            for label, path in cases.items():
                with self.subTest(label), mock.patch.dict(os.environ):
                    for name in ("NVAULT_CONFIG",) + b.VAULT_ENV_OVERRIDES:
                        os.environ.pop(name, None)
                    with self.assertRaisesRegex(b.StoreError, "vault config .* refused|vault data file .* refused"):
                        b.VaultStore(vault_config=path, lib="/nonexistent/lib", runner=runner).save(b.ENROLL_ENTRY, {})
            for name in b.VAULT_ENV_OVERRIDES:
                with self.subTest(name), mock.patch.dict(os.environ):
                    os.environ.pop("NVAULT_CONFIG", None)
                    os.environ[name] = "/elsewhere"
                    with self.assertRaisesRegex(b.StoreError, f"{name} is set and overrides"):
                        b.VaultStore(vault_config=good, lib="/nonexistent/lib", runner=runner).save(b.ENROLL_ENTRY, {})
        self.assertEqual(calls, [])


class ConfigAndMalformedTests(BridgeCase):
    """GET /config, the exception-chain rule (B5) and the malformed-document pins."""

    def setUp(self):
        super().setUp()
        self.text = '{"curves": [{"name": "cpu", "points": [[30, 20]]}]}'

    def test_config_absent_is_nulls(self):
        self.assertEqual(self.req("GET", "/config"), (200, {"doc": None, "expect": None}))

    def test_config_returns_doc_and_expect_from_one_read(self):
        self.store.raw[b.CONFIG_ENTRY] = self.text
        status, body = self.req("GET", "/config")
        self.assertEqual(status, 200)
        self.assertEqual(body["doc"], json.loads(self.text))
        self.assertEqual(body["expect"], hashlib.sha256(self.text.encode()).hexdigest())
        self.assertEqual(self.store.reads, [b.CONFIG_ENTRY])

    def test_config_expect_is_the_signature_config_py_gives(self):
        from userspace.boardctl import config as cfg
        with mock.patch.dict(os.environ), mock.patch.object(cfg.VaultStore, "_entry_text", return_value=self.text):
            os.environ.pop("NVAULT_CONFIG", None)
            signature = cfg.VaultStore(vault_config="/nonexistent/config.json").signature()
        self.store.raw[b.CONFIG_ENTRY] = self.text
        self.assertEqual(self.req("GET", "/config")[1]["expect"], signature)
        body = {"op": "config_put", "doc": json.loads(self.text), "expect": signature}
        self.assertEqual(self.req("POST", "/api", body)[0], 200)
        self.assertEqual(self.daemon.lines[-1], (json.dumps(body) + "\n").encode())

    def test_config_not_json_is_503_without_expect(self):
        self.store.raw[b.CONFIG_ENTRY] = "{not json"
        status, body = self.req("GET", "/config")
        self.assertEqual(status, 503)
        self.assertNotIn("expect", body)

    def test_config_store_failure_is_503(self):
        self.store.fail = True
        self.assertEqual(self.req("GET", "/config")[0], 503)

    def test_vault_parse_error_chains_no_vault_text(self):
        store = b.VaultStore(vault_config="/nonexistent/config.json", lib="/nonexistent/lib")
        with mock.patch.object(store, "read_text", return_value='{"vault": "TOPSECRET-VALUE",'):
            with self.assertRaisesRegex(b.StoreError, "is not valid JSON") as caught:
                store.load(b.PASSKEY_ENTRY)
        self._assert_no_chain(caught.exception)

    def test_config_parse_error_chains_no_vault_text(self):
        self.store.raw[b.CONFIG_ENTRY] = '{"vault": "TOPSECRET-VALUE",'
        with self.assertRaisesRegex(b.StoreError, "is not valid JSON") as caught:
            b.Bridge(self.bearer, self.sock_path, self.store).config()
        self._assert_no_chain(caught.exception)

    def _assert_no_chain(self, exc):
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        self.assertNotIn("TOPSECRET", "".join(traceback.format_exception(exc)))

    def test_malformed_passkey_document_is_503_and_nothing_is_written(self):
        token = self.mint()
        new = {"id": "c2", "publicKey": "pk-2", "counter": 0, "transports": []}
        for doc in ("garbage", {"credentials": "x"}, ["c1"]):
            self.store.docs[b.PASSKEY_ENTRY] = doc
            self.assertEqual(self.req("GET", "/auth/credentials")[0], 503)
            self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": 9})[0], 503)
            self.assertEqual(self.req("POST", "/auth/credentials", {"enroll_token": token, "credential": new})[0], 503)
            # the refused enroll must not burn the token: it is still valid once the document is readable again
            self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": token})[1], {"valid": True})
        self.assertEqual(self.store.saves, [])
        self.assertEqual(self.store.docs[b.PASSKEY_ENTRY], ["c1"])

    def test_malformed_enroll_document_is_503_on_enroll_check(self):
        self.store.docs[b.ENROLL_ENTRY] = "garbage"
        self.assertEqual(self.req("POST", "/auth/enroll-check", {"enroll_token": "x"})[0], 503)

    def test_malformed_stored_counter_is_503_and_nothing_is_written(self):
        self.store.docs[b.PASSKEY_ENTRY] = {"credentials": [{"id": "c1", "counter": "x"}]}
        self.assertEqual(self.req("POST", "/auth/counter", {"id": "c1", "counter": 9})[0], 503)
        self.assertEqual(self.store.saves, [])


class StoreSerializationTests(BridgeCase):
    """Every store call holds the bridge lock, so no two store calls ever overlap (state model)."""

    def test_concurrent_config_and_passkey_requests_never_overlap_a_store_call(self):
        self.store.delay = 0.003
        self.store.raw[b.CONFIG_ENTRY] = '{"curves": []}'
        outcomes = []

        def worker(k):
            for i in range(15):
                kind = (k + i) % 3
                try:
                    if kind == 0:
                        status, _ = self.req("GET", "/config")
                    elif kind == 1:
                        status, _ = self.req("GET", "/auth/credentials")
                    else:
                        status, _ = self.req("POST", "/auth/counter", {"id": "c1", "counter": 100 + 100 * k + i})
                    outcomes.append(status)
                except OSError as exc:
                    outcomes.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(k,), daemon=True) for k in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(JOIN_TIMEOUT_S * 4)
            self.assertFalse(t.is_alive(), "a request thread hung")
        self.assertTrue(all(o in (200, 409) for o in outcomes), outcomes)
        self.assertEqual(len(outcomes), 60)
        self.assertEqual(self.store.overlaps, 0)


class HistoryTests(BridgeCase):
    """POST /history reads the ring in a temp directory. BridgeCase's default history_dir is the live path, so each
    test here points the bridge at its own directory first."""

    def setUp(self):
        super().setUp()
        hist = tempfile.TemporaryDirectory(prefix="bh", dir="/tmp")
        self.addCleanup(hist.cleanup)
        self.hdir = hist.name
        self.server.bridge.history_dir = self.hdir

    def write_segment(self, number, lines):
        with open(os.path.join(self.hdir, f"seg-{number:012d}.jsonl"), "w") as handle:
            handle.write("".join(lines))

    @staticmethod
    def row(t, **r):
        return json.dumps({"t": t, "r": r}) + "\n"

    def history(self, body, auth=DEFAULT_AUTH):
        return self.req("POST", "/history", body, auth=auth)

    def test_wrong_or_missing_bearer_is_401_and_reads_no_file(self):
        self.write_segment(1, [self.row(10, a=1)])
        with mock.patch.object(b, "_history_rows") as rows:
            for auth in (None, "Bearer wrong", self.bearer):
                status, _ = self.history({"keys": ["a"]}, auth=auth)
                self.assertEqual(status, 401, auth)
            rows.assert_not_called()

    def test_since_drops_earlier_rows_and_keeps_time_order_across_segments(self):
        self.write_segment(1, [self.row(10, a=1), self.row(20, a=2)])
        self.write_segment(2, [self.row(30, a=3), self.row(40, a=4)])
        status, reply = self.history({"keys": ["a"], "since": 20})
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"ok": True, "rows": [
            {"t": 20, "r": {"a": 2}}, {"t": 30, "r": {"a": 3}}, {"t": 40, "r": {"a": 4}}]})

    def test_keys_filter_each_row_and_a_row_without_them_keeps_an_empty_r(self):
        self.write_segment(1, [self.row(10, a=1, b=2, c=3), self.row(20, c=9)])
        status, reply = self.history({"keys": ["a", "b"]})
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"ok": True, "rows": [{"t": 10, "r": {"a": 1, "b": 2}}, {"t": 20, "r": {}}]})

    def test_limit_spreads_rows_over_the_whole_window_and_keeps_the_newest(self):
        self.write_segment(1, [self.row(t, a=t) for t in range(1, 11)])
        status, reply = self.history({"keys": ["a"], "limit": 4})
        self.assertEqual(status, 200)
        self.assertEqual([row["t"] for row in reply["rows"]], [1, 4, 7, 10])
        status, reply = self.history({"keys": ["a"], "limit": 10})
        self.assertEqual([row["t"] for row in reply["rows"]], list(range(1, 11)))

    def test_a_segment_whose_newest_line_is_older_than_since_is_skipped_unread(self):
        # The middle line keeps its time last, so only a full read of segment 1 would find it.
        self.write_segment(1, [self.row(10, a=1), json.dumps({"r": {"a": 9}, "t": 50}) + "\n", self.row(20, a=2)])
        self.write_segment(2, [self.row(30, a=3), self.row(40, a=4)])
        status, reply = self.history({"keys": ["a"], "since": 30})
        self.assertEqual([row["t"] for row in reply["rows"]], [30, 40])

    def test_a_line_whose_leading_time_is_older_than_since_is_never_parsed(self):
        self.write_segment(1, [self.row(10, a=1), self.row(20, a=2), self.row(30, a=3), self.row(40, a=4)])
        with mock.patch.object(b, "_history_row", wraps=b._history_row) as parsed:
            status, reply = self.history({"keys": ["a"], "since": 30})
        self.assertEqual([row["t"] for row in reply["rows"]], [30, 40])
        self.assertEqual(parsed.call_count, 2)

    def test_a_segment_whose_end_cannot_be_read_is_still_read_whole(self):
        self.write_segment(1, [self.row(10, a=1), self.row(20, a=2), "not a row\n"])
        status, reply = self.history({"keys": ["a"], "since": 15})
        self.assertEqual([row["t"] for row in reply["rows"]], [20])
        self.write_segment(2, ["junk\n"])
        self.assertEqual([row["t"] for row in self.history({"keys": ["a"], "since": 15})[1]["rows"]], [20])

    def test_newest_t_reads_only_the_tail_of_a_long_segment(self):
        data = "".join(self.row(t, a="x" * 400) for t in range(1, 200)).encode()

        class Counting(io.BytesIO):
            got = 0

            def read(self, *args):
                out = super().read(*args)
                Counting.got += len(out)
                return out

        with mock.patch.object(b, "TAIL_BYTES", 1000):
            self.assertEqual(b._newest_t(Counting(data)), 199)
        self.assertEqual(Counting.got, 1000)

    def test_empty_or_absent_directory_is_200_with_no_rows(self):
        expected = (200, {"ok": True, "rows": []})
        self.assertEqual(self.history({"keys": ["a"]}), expected)
        self.server.bridge.history_dir = os.path.join(self.hdir, "absent")
        self.assertEqual(self.history({"keys": ["a"]}), expected)

    def test_torn_last_line_is_skipped_and_the_rest_returned(self):
        self.write_segment(1, [self.row(10, a=1), self.row(20, a=2), '{"t": 30, "r": {"a": 3'])
        status, reply = self.history({"keys": ["a"]})
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"ok": True, "rows": [{"t": 10, "r": {"a": 1}}, {"t": 20, "r": {"a": 2}}]})

    def test_each_bad_field_is_400(self):
        bad = [
            {},  # keys missing
            {"keys": []},  # keys empty
            {"keys": ["a"] * 33},  # keys over 32
            {"keys": [1]},  # non-string key
            {"keys": "a"},  # keys not a list
            {"keys": ["a"], "since": float("nan")},  # NaN is not JSON: refused at the body
            {"keys": ["a"], "since": float("inf")},  # infinity is not JSON: refused at the body
            {"keys": ["a"], "since": "10"},  # since not a number
            {"keys": ["a"], "limit": 0},
            {"keys": ["a"], "limit": 5001},
        ]
        for body in bad:
            status, reply = self.history(body)
            self.assertEqual(status, 400, body)
            self.assertFalse(reply["ok"], body)

    def test_since_must_be_finite_checked_in_the_params_function(self):
        """NaN and infinity never reach the body parser through HTTP, so the isfinite check is pinned by a direct call."""
        for since in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(since=since), self.assertRaises(b._Reject) as caught:
                b._history_params({"keys": ["a"], "since": since})
            self.assertEqual(caught.exception.status, 400)
        keys, since, limit = b._history_params({"keys": ["a"], "since": 5.5})
        self.assertEqual(keys, {"a"})
        self.assertEqual(since, 5.5)
        self.assertEqual(limit, b.HISTORY_LIMIT_DEFAULT)


class ForwardCapTests(BridgeCase):
    """The forwarded line, not the raw body, is capped at the daemon's readline(65536) (contract, amended 10:12 EST)."""

    def test_non_ascii_line_over_the_cap_is_413_and_forwards_nothing(self):
        body = {"op": "set", "v": "é" * 20000}  # 40000 raw UTF-8 bytes; 120000 once ensure_ascii escapes them
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.assertLessEqual(len(raw), b.MAX_BODY)
        self.assertGreater(len((json.dumps(body) + "\n").encode()), b.MAX_BODY)
        status, reply = self.req("POST", "/api", raw=raw)
        self.assertEqual(status, 413)
        self.assertFalse(reply["ok"])
        self.assertEqual(self.daemon.lines, [])

    def test_line_of_exactly_the_cap_is_forwarded_and_one_byte_more_is_413(self):
        overhead = len((json.dumps({"op": "set", "v": ""}) + "\n").encode())
        at_cap = {"op": "set", "v": "a" * (b.MAX_BODY - overhead)}
        self.assertEqual(self.req("POST", "/api", at_cap)[0], 200)
        self.assertEqual(len(self.daemon.lines), 1)
        self.assertEqual(len(self.daemon.lines[0]), b.MAX_BODY)
        over = {"op": "set", "v": "a" * (b.MAX_BODY - overhead + 1)}
        self.assertEqual(self.req("POST", "/api", over)[0], 413)
        self.assertEqual(len(self.daemon.lines), 1)


def subprocess_result(code):
    class Result:
        returncode = code
    return Result()


def _plan_seed(seed, token, wrong_token, expired):
    """The seeded request list. Each item says what it is and what it must not do."""
    rng = random.Random(seed)
    plan = []
    for i in range(FUZZ_REQUESTS):
        kind = rng.choice(FUZZ_KINDS)
        item = {"kind": kind, "i": i, "auth": f"Bearer {{bearer}}", "method": "POST", "path": "/api",
                "body": None, "length": None, "forward": False, "token_ok": False}
        if kind == "good":
            if rng.random() < 0.5:
                item.update(method="GET", path="/auth/credentials", forward=False)
            else:
                op = rng.choice(sorted(b.OPS))
                item.update(body={"op": op, "k": f"good-{seed}-{i}"}, forward=True)
        elif kind == "bad-bearer":
            item.update(auth="Bearer BADBEARER-%d-%d" % (seed, i), body={"op": "set", "k": "BADBEARER-%d-%d" % (seed, i)})
        elif kind == "bad-op":
            item.update(body={"op": "BADOP-%d-%d" % (seed, i)})
        elif kind == "oversize":
            item.update(length=b.MAX_BODY + 1)
        elif kind == "malformed":
            item.update(raw=b'{"op": "status", "BADJSON-%d-%d' % (seed, i))
        elif kind in ("enroll", "double-enroll", "expired"):
            ok = rng.random() < 0.8
            cred = {"id": "e%d-%d" % (seed, i), "publicKey": "pk", "counter": 0, "transports": []}
            item.update(method="POST", path="/auth/credentials",
                        body={"enroll_token": token if ok else wrong_token, "credential": cred},
                        token_ok=ok)
        else:  # counter-up, counter-down
            value = rng.randint(6, 30) if kind == "counter-up" else rng.randint(0, 5)
            item.update(method="POST", path="/auth/counter", body={"id": "c1", "counter": value})
        plan.append(item)
    return plan


def _run_seed(seed):
    """One seed: a fresh server, store and daemon. Returns the list of violated invariants (empty when it passes)."""
    rng = random.Random(seed * 7919 + 1)
    bearer = secrets.token_hex(32)
    token = secrets.token_urlsafe(16)
    wrong_token = token + "x"
    expired = rng.random() < 0.2
    clock = FakeClock(1_000_000)
    store = FakeStore({b.PASSKEY_ENTRY: {"credentials": [copy.deepcopy(SEED_CRED)]},
                       b.ENROLL_ENTRY: _token_doc(token, clock.now + (-1 if expired else 900))})
    plan = _plan_seed(seed, token, wrong_token, expired)
    violations, results, out_lock = [], [], threading.Lock()
    with tempfile.TemporaryDirectory(prefix="bw", dir="/tmp") as tmp:
        sock_path = os.path.join(tmp, "d.sock")
        daemon = FakeDaemon(sock_path)
        server = b.Server(b.Bridge(bearer, sock_path, store, clock=clock), (b.HOST, 0))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        port = server.server_address[1]
        err = io.StringIO()

        def send(item):
            auth = item.get("auth", "Bearer {bearer}").replace("{bearer}", bearer)
            body = json.dumps(item["body"]).encode() if item.get("body") is not None else item.get("raw")
            try:
                status, text = _exchange(port, item["method"], item["path"], auth, body=body, length=item.get("length"))
            except OSError as exc:
                status, text = None, repr(exc)
            with out_lock:
                results.append((item, status, text))

        try:
            with contextlib.redirect_stderr(err):
                work = [plan[k::FUZZ_THREADS] for k in range(FUZZ_THREADS)]
                threads = [threading.Thread(target=lambda chunk=chunk: [send(it) for it in chunk]) for chunk in work]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(JOIN_TIMEOUT_S * 4)
                    if t.is_alive():
                        violations.append("HANG a fuzz thread did not finish")
                send({"method": "GET", "path": "/auth/credentials", "kind": "final", "i": -1})
        finally:
            server.shutdown()
            server.server_close()
            daemon.close()

    # B6: every answer is a designed status and the last request was answered
    for item, status, text in results:
        if status not in ALLOWED_FUZZ_STATUS and item["kind"] != "final":
            violations.append(f"B6 unexpected status {status} for {item['kind']}")
    if not results or results[-1][1] != 200:
        violations.append("B6 server did not answer the final request")
    for item, status, text in results:
        if status is None:
            violations.append(f"B6 client error on {item['kind']}")

    # B1 and B2: only good-bearer, valid-op requests reach the socket, and the bytes are json.dumps of the body
    expected_forwards = sum(1 for item, _, _ in results if item["kind"] == "good" and item["forward"])
    if len(daemon.lines) != expected_forwards:
        violations.append(f"B1/B2 daemon saw {len(daemon.lines)} lines, expected {expected_forwards}")
    for line in daemon.lines:
        if b"BADBEARER" in line or b"BADOP" in line or b"BADJSON" in line:
            violations.append("B1/B2 a refused request reached the socket")
        parsed = json.loads(line)
        if parsed.get("op") not in b.OPS or line != (json.dumps(parsed) + "\n").encode():
            violations.append("B2 a forwarded line is not json.dumps of its body")
    for doc in store.history[b.PASSKEY_ENTRY] + store.history[b.ENROLL_ENTRY]:
        if "BADBEARER" in json.dumps(doc):
            violations.append("B1 a refused request reached the store")

    # B3: the enroll token is accepted at most once, never when expired, never on a wrong sha
    enroll_ok = [(item, s) for item, s, _ in results if item["kind"] in ("enroll", "double-enroll", "expired")]
    accepted = [1 for item, s in enroll_ok if s == 200]
    if len(accepted) > 1:
        violations.append(f"B3 enroll accepted {len(accepted)} times")
    if expired and accepted:
        violations.append("B3 enroll accepted after expiry")
    if any(s == 200 and not item["token_ok"] for item, s in enroll_ok):
        violations.append("B3 enroll accepted a wrong token")
    appended = [c for c in store.docs.get(b.PASSKEY_ENTRY, {}).get("credentials", []) if c["id"].startswith("e%d-" % seed)]
    if len(appended) != len(accepted):
        violations.append("B3 stored credentials do not match accepted enrolls")

    # B4: a stored counter never decreases, and no counter-down request succeeds
    seen = {}
    for doc in store.history[b.PASSKEY_ENTRY]:
        for c in doc["credentials"]:
            if c["id"] in seen and c["counter"] < seen[c["id"]]:
                violations.append("B4 a stored counter decreased")
            seen[c["id"]] = c["counter"]
    if any(s == 200 for item, s, _ in results if item["kind"] == "counter-down"):
        violations.append("B4 a counter-down request succeeded")

    # B5: no bearer, no enroll token, no token hash in any response body or log line
    secrets_seen = [bearer, token, wrong_token, hashlib.sha256(token.encode()).hexdigest()]
    surfaces = [text or "" for _, _, text in results] + [err.getvalue()]
    if any(secret in surface for secret in secrets_seen for surface in surfaces):
        violations.append("B5 a secret appeared in a response or log line")
    return violations


class FuzzTests(unittest.TestCase):
    @in_parts(FUZZ_SEEDS, 10)
    def test_fuzz_300_seeds_have_no_failing_seed(self, seeds):
        failing, ran = {}, 0
        for seed in seeds:
            found = _run_seed(seed)
            ran += 1
            if found:
                failing[seed] = found
                if any(v.startswith(("HANG", "B6 client error")) for v in found):
                    break  # a hung or dead connection: stop the sweep so a regression fails within seconds
        print(f"\nfuzz: {ran} of {len(seeds)} seeds x {FUZZ_REQUESTS} requests x {FUZZ_THREADS} threads, "
              f"failing seeds = {len(failing)}")
        self.assertEqual(failing, {}, "failing seeds: %s" % sorted(failing)[:10])


if __name__ == "__main__":
    unittest.main()
