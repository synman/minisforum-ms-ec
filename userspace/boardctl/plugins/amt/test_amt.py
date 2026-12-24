"""amt plugin tests: one per rule in the packet brief. No network, no vault, no live path."""
import ast
import atexit
import json
import os
import pathlib
import random
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import userspace.boardctl.plugins.amt as amt_mod
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins.amt import (
    BODY_MAX, BOOT_TARGETS, CMD_MAX, DEVICE, ENDPOINT, FIRED, KEYS, POWER_ACTIONS, PROTOCOL, SEND_TIMEOUT_S, SHUTDOWN_WINDOW_S, STALE_S,
    STATUS_TIMEOUT_S, TIMEOUT_S, VAULT_CONFIG, VAULT_ENTRY, AmtPlugin, BoundedCall, _json_reply, _NoRedirect, _post, _read_vault_raw)

TOKEN = "SECRET-TOKEN-7f3a9c"
SRC = pathlib.Path(__file__).with_name("__init__.py")
TMP = tempfile.mkdtemp(prefix="amt-test-")  # every fired record lives under here, removed at exit
atexit.register(shutil.rmtree, TMP, True)
ALL_NONE = dict.fromkeys(KEYS + ("power_cmd", "next_boot_cmd", "power_cmd_ok", "next_boot_cmd_ok"))  # read(), no record


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeAmt:
    """Answers the three MCP calls. sse=True wraps the tools/call reply in an SSE event; session is returned on initialize."""

    def __init__(self, power=2, sse=False, status=200, session="sess-1"):
        self.power, self.sse, self.status, self.session = power, sse, status, session
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        msg = json.loads(body)
        self.calls.append({"url": url, "headers": dict(headers), "timeout": timeout, "method": msg["method"], "msg": msg})
        if self.status != 200:
            return self.status, "", None
        if msg["method"] == "initialize":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": PROTOCOL}}), self.session
        if msg["method"] == "notifications/initialized":
            return 202, "", None
        name = msg["params"].get("name")
        if name == "amt_power":
            inner = {"device": DEVICE, "applied": True, "return_value": 0}
        elif name == "amt_set_next_boot":
            inner = {"target": msg["params"]["arguments"]["target"]}
        else:
            inner = {"device": DEVICE, "power": {"state": "on", "code": self.power}}
        text = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": json.dumps(inner)}]}})
        if self.sse:
            text = "event: message\ndata: " + text + "\n\n"
        return 200, text, None


def make(fake=None, clock=None, vault=None, root=None):
    return AmtPlugin(transport=fake or FakeAmt(), vault=vault or (lambda: TOKEN),
                     clock=clock or Clock(), threaded=False, root=root or tempfile.mkdtemp(dir=TMP))


class ContractTests(unittest.TestCase):
    def test_default_off_and_two_setters(self):
        p = AmtPlugin(threaded=False)
        self.assertEqual(p.name, "amt")
        self.assertFalse(p.default_enabled)
        self.assertEqual([a.id for a in p.actuators()], ["power_cmd", "next_boot_cmd"])

    def test_read_before_any_poll_is_none(self):
        p = make()
        self.assertEqual(p.read(), ALL_NONE)

    def test_flip_imports_nothing_from_another_plugin_policy_or_client(self):
        tree = ast.parse(SRC.read_text())
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                mods.add(node.module or "")
        for m in mods:
            self.assertFalse(m.startswith("userspace.boardctl.plugins"), m)
            self.assertNotIn(m.split(".")[-1], ("policy", "client"), m)


class PollFlowTests(unittest.TestCase):
    def test_initialize_notify_then_status_call(self):
        fake, clk = FakeAmt(power=2), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        self.assertEqual([c["method"] for c in fake.calls], ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(fake.calls[2]["msg"]["params"], {"name": "amt_status", "arguments": {"device": "ms-02-ultra"}})
        self.assertEqual(fake.calls[0]["url"], ENDPOINT)
        self.assertEqual(fake.calls[0]["headers"]["Accept"], "application/json, text/event-stream")
        self.assertEqual(fake.calls[0]["headers"], {"Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream", "Authorization": "Bearer " + TOKEN})
        self.assertEqual(fake.calls[0]["headers"]["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(fake.calls[0]["msg"]["params"]["protocolVersion"], "2025-06-18")
        self.assertEqual(p.read(), {"amt.reachable": 1, "amt.power_state": 2, "amt.age_s": 0,
                                     "power_cmd": None, "next_boot_cmd": None,
                                     "power_cmd_ok": None, "next_boot_cmd_ok": None})

    def test_sse_reply_takes_first_data_line(self):
        fake, clk = FakeAmt(power=5, sse=True), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        self.assertEqual(p.read()["amt.power_state"], 5)

    def test_json_reply_takes_first_data_line_of_sse(self):
        self.assertEqual(_json_reply('event: m\ndata: {"a": 1}\ndata: {"a": 2}\n'), {"a": 1})
        self.assertEqual(_json_reply('{"a": 3}'), {"a": 3})

    def test_session_id_carried_after_initialize(self):
        fake, clk = FakeAmt(), Clock()
        make(fake, clk).poll_once(clk())
        self.assertNotIn("Mcp-Session-Id", fake.calls[0]["headers"])
        self.assertEqual(fake.calls[1]["headers"]["Mcp-Session-Id"], "sess-1")
        self.assertEqual(fake.calls[2]["headers"]["Mcp-Session-Id"], "sess-1")

    def test_handshake_waits_timeout_and_status_poll_waits_status_timeout(self):
        fake, clk = FakeAmt(), Clock()
        make(fake, clk).poll_once(clk())
        self.assertEqual([(c["method"], c["timeout"]) for c in fake.calls], [
            ("initialize", TIMEOUT_S), ("notifications/initialized", TIMEOUT_S), ("tools/call", STATUS_TIMEOUT_S)])
        self.assertEqual(TIMEOUT_S, 5)

    def test_power_code_must_be_an_integer(self):
        for bad in ("2", True, 2.0):
            fake, clk = FakeAmt(power=bad), Clock()
            p = make(fake, clk)
            p.poll_once(clk())
            self.assertEqual(p.read(), {"amt.reachable": 0, "amt.power_state": None, "amt.age_s": None,
                                         "power_cmd": None, "next_boot_cmd": None,
                                         "power_cmd_ok": None, "next_boot_cmd_ok": None}, repr(bad))

    def test_reply_body_read_capped_and_redirect_not_followed(self):
        self.assertEqual(BODY_MAX, 1 << 20)
        req = urllib.request.Request(ENDPOINT)
        self.assertIsNone(_NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://x.example/"))
        opener = mock.MagicMock()
        resp = opener.open.return_value.__enter__.return_value
        resp.status = 200
        resp.read.return_value = b"{}"
        resp.headers.get.return_value = "sess-9"
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            status, text, sid = _post(ENDPOINT, {"A": "b"}, b"{}", 5)
        resp.read.assert_called_with(BODY_MAX)
        self.assertEqual((status, text, sid), (200, "{}", "sess-9"))


class PacingTests(unittest.TestCase):
    def test_success_polls_every_60_seconds(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        self.assertEqual(p._next_at, clk() + 60)

    def test_failure_backoff_doubles_to_one_hour(self):
        fake, clk = FakeAmt(status=500), Clock()
        p = make(fake, clk)
        expected = [60, 120, 240, 480, 960, 1920, 3600, 3600]
        for want in expected:
            p.poll_once(clk())
            self.assertEqual(p._next_at - clk(), want)
            clk.now = p._next_at

    def test_success_after_failures_resets_backoff(self):
        fake, clk = FakeAmt(status=500), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        p.poll_once(clk())
        fake.status = 200
        clk.now = p._next_at
        p.poll_once(clk())
        self.assertEqual(p._next_at - clk(), 60)
        self.assertEqual(p.read()["amt.reachable"], 1)
        fake.status = 500
        clk.now = p._next_at
        p.poll_once(clk())
        self.assertEqual(p._next_at - clk(), 60)

    def test_401_stops_polling_until_restart_and_logs_once(self):
        fake, clk = FakeAmt(status=401), Clock()
        p = make(fake, clk)
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.poll_once(clk())
            self.assertEqual(p.read()["amt.reachable"], 0)
            clk.now += 10000
            p.poll_once(clk())
            clk.now += 10000
            p.poll_once(clk())
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("HTTP 401", cm.output[0])

    def test_403_also_stops_polling(self):
        fake, clk = FakeAmt(status=403), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        p.poll_once(clk() + 3600)
        self.assertEqual(len(fake.calls), 1)


class ReadTests(unittest.TestCase):
    def test_stale_after_180_seconds_reads_none(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        clk.now += STALE_S
        self.assertEqual(p.read()["amt.power_state"], 2)
        clk.now += 1
        self.assertEqual(p.read(), ALL_NONE)

    def test_age_counts_from_last_success(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        clk.now += 42
        self.assertEqual(p.read()["amt.age_s"], 42)

    def test_age_is_whole_seconds(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        clk.now += 42.7
        self.assertIs(type(p.read()["amt.age_s"]), int)

    def test_failure_reads_reachable_zero_others_none(self):
        fake, clk = FakeAmt(status=500), Clock()
        p = make(fake, clk)
        p.poll_once(clk())
        self.assertEqual(p.read(), {"amt.reachable": 0, "amt.power_state": None, "amt.age_s": None,
                                     "power_cmd": None, "next_boot_cmd": None,
                                     "power_cmd_ok": None, "next_boot_cmd_ok": None})

    def test_read_never_calls_network_or_vault(self):
        fake, clk = FakeAmt(), Clock()
        vault_calls = []
        p = make(fake, clk, vault=lambda: vault_calls.append(1) or TOKEN)
        p.read()
        self.assertEqual(fake.calls, [])
        self.assertEqual(vault_calls, [])


class VaultTests(unittest.TestCase):
    def test_missing_entry_reads_none_logs_once_and_is_not_a_fault(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk, vault=lambda: None)
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.poll_once(clk())
            clk.now += 60
            p.poll_once(clk())
        self.assertEqual(len(cm.records), 1)
        self.assertEqual(fake.calls, [])
        self.assertEqual(p.read(), ALL_NONE)

    def test_vault_owner_active_counts_as_missing(self):
        def refuse():
            raise OwnerActive("vault busy")
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk, vault=refuse)
        p.poll_once(clk())
        self.assertEqual(fake.calls, [])
        self.assertEqual(p.read(), ALL_NONE)

    def test_vault_reader_reads_entry_and_respects_store_selector(self):
        fake_core = types.ModuleType("vault_secrets.core")
        fake_core.get_secret_value = lambda name: TOKEN if name == VAULT_ENTRY else None
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NVAULT_CONFIG", None)
            with mock.patch.dict(sys.modules, {"vault_secrets": types.ModuleType("vault_secrets"),
                                               "vault_secrets.core": fake_core}), \
                    mock.patch.object(sys, "path", list(sys.path)):
                self.assertEqual(_read_vault_raw(), TOKEN)
                self.assertEqual(os.environ["NVAULT_CONFIG"], VAULT_CONFIG)
        with mock.patch.dict(os.environ, {"NVAULT_CONFIG": "/elsewhere.json"}):
            with self.assertRaises(OwnerActive):
                _read_vault_raw()

    def test_vault_missing_or_empty_value_reads_none(self):
        fake_core = types.ModuleType("vault_secrets.core")
        for value in (None, ""):
            fake_core.get_secret_value = lambda name, v=value: v
            with mock.patch.dict(os.environ, {"NVAULT_CONFIG": VAULT_CONFIG}), \
                    mock.patch.dict(sys.modules, {"vault_secrets": types.ModuleType("vault_secrets"),
                                                  "vault_secrets.core": fake_core}), \
                    mock.patch.object(sys, "path", list(sys.path)):
                self.assertIsNone(_read_vault_raw())

    def test_bounded_call_times_out(self):
        with self.assertRaises(TimeoutError):
            BoundedCall(lambda: time.sleep(1))(0.05)


class SecretHygieneTests(unittest.TestCase):
    def test_token_never_in_logs_or_read(self):
        def leaky(url, headers, body, timeout):
            raise RuntimeError("connect failed carrying " + TOKEN)
        fake, clk = FakeAmt(), Clock()
        p = AmtPlugin(transport=leaky, vault=lambda: TOKEN, clock=clk, threaded=False)
        with self.assertLogs("boardctl.amt", level="DEBUG") as cm:
            p.poll_once(clk())
            p.poll_once(clk() + 60)
        text = "\n".join(cm.output) + repr(p.read()) + repr(p.__dict__.get("_logged"))
        self.assertNotIn(TOKEN, text)
        self.assertIn("RuntimeError", "\n".join(cm.output))

    def test_token_never_in_auth_refusal_log(self):
        p = make(FakeAmt(status=401), Clock())
        with self.assertLogs("boardctl.amt", level="DEBUG") as cm:
            p.poll_once(1000.0)
        self.assertNotIn(TOKEN, "\n".join(cm.output))


class ThreadTests(unittest.TestCase):
    def test_unthreaded_plugin_never_starts_a_thread(self):
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk)
        p.read()
        self.assertIsNone(p._thread)
        self.assertEqual(fake.calls, [])

    def test_read_waits_for_the_state_lock(self):
        p = make()
        got = []
        with p._lock:
            t = threading.Thread(target=lambda: got.append(p.read()), daemon=True)
            t.start()
            t.join(0.2)
            blocked = t.is_alive()
        t.join(2)
        self.assertTrue(blocked)
        self.assertEqual(len(got), 1)

    def test_stop_without_a_thread_is_safe(self):
        AmtPlugin(threaded=False).stop()

    def test_stop_returns_within_the_join_bound_during_a_blocked_poll(self):
        entered, gate = threading.Event(), threading.Event()

        def blocked(url, headers, body, timeout):
            entered.set()
            gate.wait(3)
            return 500, "", None
        p = AmtPlugin(transport=blocked, vault=lambda: TOKEN, threaded=True)
        p.read()
        self.assertTrue(entered.wait(2))
        t0 = time.monotonic()
        p.stop()
        elapsed = time.monotonic() - t0
        gate.set()
        self.assertLess(elapsed, 2.5)

    def test_stop_joins_within_two_seconds(self):
        fake = FakeAmt()
        p = AmtPlugin(transport=fake, vault=lambda: TOKEN, threaded=True)
        p.read()
        self.assertIsNotNone(p._thread)
        self.assertTrue(p._thread.daemon)
        t0 = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertFalse(p._thread.is_alive())


class _Runaway(Clock):
    """A clock that raises once a loop has called it too often, so a mutant that never stops cannot hang the run."""

    def __init__(self, now):
        super().__init__(now)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls > 500:
            raise RuntimeError("runaway loop")
        return self.now


class _StopAfter(threading.Event):
    """The loop's stop event: it sets itself after n waits and raises if the loop keeps waiting."""

    def __init__(self, n):
        super().__init__()
        self.n, self.waits = n, []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self.n:
            self.set()
        if len(self.waits) > 20:
            raise RuntimeError("runaway loop")
        return self.is_set()


def scripted(result):
    """A transport whose tools/call reply carries the given result."""
    def transport(url, headers, body, timeout):
        method = json.loads(body)["method"]
        if method == "tools/call":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": result}), None
        if method == "initialize":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), None
        return 202, "", None
    return transport


GOOD = {"power": {"code": 2}}
MALFORMED = [  # (amt_status result, the exception type the failed poll logs)
    ({"isError": True, "content": [{"type": "text", "text": json.dumps(GOOD)}]}, "RuntimeError"),
    ({"content": []}, "RuntimeError"),
    ({"content": ["x"]}, "RuntimeError"),
    ({"content": [{"type": "text", "text": None}]}, "JSONDecodeError"),
    ({"content": [{"type": "text", "text": "[1]"}]}, "RuntimeError"),
    ({"content": [{"type": "text", "text": json.dumps({"power": "x"})}]}, "RuntimeError"),
    ({"content": [{"type": "text", "text": json.dumps({"power": {"code": True}})}]}, "RuntimeError"),
]


class ShippedValueTests(unittest.TestCase):
    """Shipped constants, request literals and plugin defaults, each pinned to its literal value."""

    def test_constants_at_shipped_values(self):
        self.assertEqual(SHUTDOWN_WINDOW_S, 30)
        m = amt_mod
        self.assertEqual(m.ENDPOINT, "https://amt.shellware.com/mcp")
        self.assertEqual(m.DEVICE, "ms-02-ultra")
        self.assertEqual(m.PROTOCOL, "2025-06-18")
        self.assertEqual(m.TIMEOUT_S, 5)
        self.assertEqual(m.STATUS_TIMEOUT_S, 30)
        self.assertEqual(m.SEND_TIMEOUT_S, 60)
        self.assertEqual(m.SEND_POLL_S, 0.2)
        self.assertEqual(m.BODY_MAX, 1 << 20)
        self.assertEqual(m.PERIOD_S, 60)
        self.assertEqual(m.BACKOFF_MAX_S, 3600)
        self.assertEqual(m.STALE_S, 180)
        self.assertEqual(m.JOIN_S, 2)
        self.assertEqual(m.VAULT_READ_BOUND_S, 0.5)
        self.assertEqual(m.VAULT_PATH, "/opt/node-vault-mcp/services")
        self.assertEqual(m.VAULT_CONFIG, "/etc/boardctl/vault/config.json")
        self.assertEqual(m.VAULT_ENTRY, "amt-mcp-bearer")
        self.assertEqual(m.KEYS, ("amt.reachable", "amt.power_state", "amt.age_s"))

    def test_request_bodies_exact(self):
        self.assertEqual(amt_mod.INITIALIZE, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "boardctl", "version": "1"}}})
        self.assertEqual(amt_mod.INITIALIZED, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(amt_mod.STATUS, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "amt_status", "arguments": {"device": "ms-02-ultra"}}})

    def test_plugin_defaults(self):
        d = AmtPlugin()
        self.assertTrue(d._threaded)
        self.assertIs(d.transport, amt_mod._post)
        self.assertIs(d.vault, amt_mod.vault_bearer)
        self.assertIs(d.clock, time.monotonic)
        self.assertTrue(amt_mod.PLUGIN._threaded)


class PostTests(unittest.TestCase):
    def _opener(self, read=b"{}", raises=None):
        opener = mock.MagicMock()
        resp = opener.open.return_value.__enter__.return_value
        resp.status = 200
        resp.read.return_value = read
        resp.headers.get.side_effect = lambda key: "sess-9" if key == "Mcp-Session-Id" else None
        if raises is not None:
            opener.open.side_effect = raises
        return opener

    def test_request_shape_timeout_and_reply(self):
        opener = self._opener(read=b"\xff{}")
        with mock.patch.object(urllib.request, "build_opener", return_value=opener) as build:
            out = _post(ENDPOINT, {"A": "b"}, b"{}", 5)
        self.assertIsInstance(build.call_args.args[0], urllib.request.ProxyHandler)
        self.assertIs(build.call_args.args[1], _NoRedirect)
        req = opener.open.call_args.args[0]
        self.assertEqual((req.get_method(), req.data, req.get_header("A")), ("POST", b"{}", "b"))
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 5})
        self.assertEqual(out, (200, "�{}", "sess-9"))

    def test_http_error_status_and_capped_body_are_returned(self):
        err = urllib.error.HTTPError(ENDPOINT, 401, "Unauthorized", {"Mcp-Session-Id": "s9"}, None)
        err.read = mock.Mock(return_value=b"nope")
        opener = mock.MagicMock()
        opener.open.side_effect = err
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            out = _post(ENDPOINT, {}, b"{}", 5)
        self.assertEqual(out, (401, "nope", "s9"))
        err.read.assert_called_once_with(BODY_MAX)

    def test_opener_ignores_proxy_environment(self):
        class _Built(Exception):
            pass
        built, real = [], urllib.request.build_opener

        def spy(*handlers):
            built.append(real(*handlers))
            raise _Built()
        env = {"http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "all_proxy": "http://127.0.0.1:9"}
        with mock.patch.dict(os.environ, env), mock.patch.object(urllib.request, "build_opener", side_effect=spy):
            with self.assertRaises(_Built):
                _post(ENDPOINT, {}, b"{}", 5)
        proxies = sorted(set().union(*(h.proxies for h in built[0].handlers if isinstance(h, urllib.request.ProxyHandler))))
        self.assertEqual(proxies, [])


class VaultPathTests(unittest.TestCase):
    def _run_reader(self, core, path):
        with mock.patch.dict(os.environ, {"NVAULT_CONFIG": VAULT_CONFIG}), \
                mock.patch.dict(sys.modules, {"vault_secrets": types.ModuleType("vault_secrets"),
                                              "vault_secrets.core": core}), \
                mock.patch.object(sys, "path", path):
            return _read_vault_raw()

    def test_vault_path_is_appended_last(self):
        core = types.ModuleType("vault_secrets.core")
        core.get_secret_value = lambda name: TOKEN
        path = list(sys.path)
        self.assertEqual(self._run_reader(core, path), TOKEN)
        self.assertIn(amt_mod.VAULT_PATH, path)
        self.assertEqual(path[-1], amt_mod.VAULT_PATH)

    def test_vault_failures_and_non_string_values_read_none(self):
        core = types.ModuleType("vault_secrets.core")
        for raised in (RuntimeError("boom"), SystemExit(1)):
            def fail(name, error=raised):
                raise error
            core.get_secret_value = fail
            self.assertIsNone(self._run_reader(core, list(sys.path)))
        core.get_secret_value = lambda name: 123
        self.assertIsNone(self._run_reader(core, list(sys.path)))


class BoundedCallTests(unittest.TestCase):
    def test_returns_the_value(self):
        self.assertEqual(BoundedCall(lambda: 7)(1), 7)

    def test_error_and_system_exit_are_reraised(self):
        def boom():
            raise ValueError("x")

        def leave():
            raise SystemExit(3)
        with self.assertRaises(ValueError):
            BoundedCall(boom)(1)
        with self.assertRaises(SystemExit):
            BoundedCall(leave)(1)

    def test_two_callers_at_once_start_one_read(self):
        """The lock covers the alive check and the start: without it, a second caller that arrives while the first
        thread is assigned but not yet started would start a second read."""
        real = threading.Thread

        class SlowStart(real):
            def start(self):
                time.sleep(0.2)  # widen the gap between assigning the handle and starting it
                super().start()
        calls, gate = [], threading.Event()
        call = BoundedCall(lambda: (calls.append(1), gate.wait(5)))
        refused = []

        def caller():
            try:
                call(0.05)
            except TimeoutError:
                refused.append(1)
        outer = [real(target=caller), real(target=caller)]
        with mock.patch.object(amt_mod.threading, "Thread", SlowStart):
            for t in outer:
                t.start()
            for t in outer:
                t.join(3)
        gate.set()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(refused), 2)

    def test_blocked_call_refuses_the_next_one_at_once(self):
        gate = threading.Event()
        bc = BoundedCall(lambda: gate.wait(5))
        with self.assertRaises(TimeoutError):
            bc(0.05)
        self.assertTrue(bc._thread.daemon)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            bc(2)
        self.assertLess(time.monotonic() - t0, 1)
        gate.set()


class VaultBearerTests(unittest.TestCase):
    def test_reads_with_the_shipped_bound(self):
        with mock.patch.object(amt_mod, "_VAULT_READ", return_value=TOKEN) as read:
            self.assertEqual(amt_mod.vault_bearer(), TOKEN)
        read.assert_called_once_with(0.5)

    def test_timeout_is_owner_active(self):
        with mock.patch.object(amt_mod, "_VAULT_READ", side_effect=TimeoutError("slow")):
            with self.assertRaises(OwnerActive):
                amt_mod.vault_bearer()

    def test_reads_through_the_vault_reader(self):
        with mock.patch.object(amt_mod, "_read_vault_raw", return_value=TOKEN):
            self.assertEqual(amt_mod.vault_bearer(), TOKEN)


class RunLoopTests(unittest.TestCase):
    def test_run_polls_when_due_and_waits_from_the_post_poll_time(self):
        fake, clk = FakeAmt(), _Runaway(0.0)

        def transport(*args):
            clk.now = 10.0
            return fake(*args)
        p = AmtPlugin(transport=transport, vault=lambda: TOKEN, clock=clk, threaded=False)
        p._stop = _StopAfter(2)
        p._run()
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(p._stop.waits, [50.0, 50.0])
        self.assertEqual(p._next_at, 60)

    def test_run_exits_at_once_after_an_auth_refusal(self):
        fake = FakeAmt()
        p = AmtPlugin(transport=fake, vault=lambda: TOKEN, clock=_Runaway(0.0), threaded=False)
        p._auth_stopped = True
        p._stop = _StopAfter(1)
        p._run()
        self.assertEqual((fake.calls, p._stop.waits), ([], []))

    def test_run_waits_at_most_one_period(self):
        fake = FakeAmt()
        p = AmtPlugin(transport=fake, vault=lambda: TOKEN, clock=_Runaway(0.0), threaded=False)
        p._next_at = 1000.0
        p._stop = _StopAfter(1)
        p._run()
        self.assertEqual((fake.calls, p._stop.waits), ([], [60]))


class MalformedReplyTests(unittest.TestCase):
    def test_malformed_status_reply_is_a_failed_poll(self):
        for result, logged in MALFORMED:
            with self.subTest(result=result), self.assertLogs("boardctl.amt", level="WARNING") as cm:
                p = AmtPlugin(transport=scripted(result), vault=lambda: TOKEN, clock=Clock(), threaded=False)
                p.poll_once(1000.0)
                self.assertEqual(p.read()["amt.reachable"], 0)
                self.assertIn(f"({logged})", cm.output[0])

    def test_unparseable_reply_is_a_failed_poll(self):
        p = AmtPlugin(transport=lambda *args: (200, "not json", None), vault=lambda: TOKEN,
                      clock=Clock(), threaded=False)
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.poll_once(1000.0)
        self.assertEqual(p.read()["amt.reachable"], 0)
        self.assertIn("(JSONDecodeError)", cm.output[0])

    def test_error_reply_to_initialize_stops_the_poll(self):
        calls = []

        def refuse(url, headers, body, timeout):
            calls.append(json.loads(body)["method"])
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "no"}}), None
        p = AmtPlugin(transport=refuse, vault=lambda: TOKEN, clock=Clock(), threaded=False)
        p.poll_once(1000.0)
        self.assertEqual(calls, ["initialize"])
        self.assertEqual(p.read()["amt.reachable"], 0)

    def test_refused_notification_stops_the_poll(self):
        calls = []

        def transport(url, headers, body, timeout):
            method = json.loads(body)["method"]
            calls.append(method)
            if method == "notifications/initialized":
                return 500, "", None
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), None
        p = AmtPlugin(transport=transport, vault=lambda: TOKEN, clock=Clock(), threaded=False)
        p.poll_once(1000.0)
        self.assertEqual(calls, ["initialize", "notifications/initialized"])
        self.assertEqual(p.read()["amt.reachable"], 0)

    def test_redirect_is_a_failure_even_with_a_valid_body(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 2,
                           "result": {"content": [{"type": "text", "text": json.dumps(GOOD)}]}})
        p = AmtPlugin(transport=lambda *args: (302, body, None), vault=lambda: TOKEN, clock=Clock(),
                      threaded=False)
        p.poll_once(1000.0)
        self.assertEqual(p.read()["amt.reachable"], 0)

    def test_request_body_is_bytes(self):
        seen = []
        p = AmtPlugin(transport=lambda url, headers, body, timeout: seen.append(body) or (500, "", None),
                      vault=lambda: TOKEN, clock=Clock(), threaded=False)
        p.poll_once(1000.0)
        self.assertIsInstance(seen[0], bytes)

    def test_missing_bearer_waits_a_full_period(self):
        clk = Clock()
        p = make(FakeAmt(), clk, vault=lambda: None)
        p.poll_once(clk())
        self.assertEqual(p._next_at, clk() + 60)


def sends(fake):
    return [c for c in fake.calls if c["method"] == "tools/call"]


def record(root):
    path = os.path.join(root, FIRED)
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def tool_reply(status, text):
    """A transport that answers the handshake and gives the tools/call reply as status and text."""
    def transport(url, headers, body, timeout):
        method = json.loads(body)["method"]
        if method == "tools/call":
            return status, text, None
        if method == "initialize":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), None
        return 202, "", None
    return transport


class CommandTests(unittest.TestCase):
    def test_each_power_action_and_boot_target_sends_once(self):
        for i, action in enumerate(POWER_ACTIONS):
            fake = FakeAmt()
            p = make(fake)
            p.write("power_cmd", 100 + i)
            self.assertEqual([c["msg"]["params"] for c in sends(fake)], [
                {"name": "amt_power", "arguments": {"device": DEVICE, "action": action, "confirmed": True}}], action)
            self.assertEqual(record(p.root), {"power_cmd": 100 + i})
        for i, target in enumerate(BOOT_TARGETS):
            fake = FakeAmt()
            p = make(fake)
            p.write("next_boot_cmd", 100 + i)
            self.assertEqual([c["msg"]["params"] for c in sends(fake)], [
                {"name": "amt_set_next_boot", "arguments": {"device": DEVICE, "target": target, "confirmed": True}}],
                target)
            self.assertEqual(record(p.root), {"next_boot_cmd": 100 + i})

    def test_same_value_again_sends_nothing(self):
        fake = FakeAmt()
        p = make(fake)
        p.write("power_cmd", 113)
        p.write("power_cmd", 113)
        self.assertEqual(len(sends(fake)), 1)

    def test_reboot_rewrite_sends_nothing(self):
        fake = FakeAmt()
        root = tempfile.mkdtemp(dir=TMP)
        make(fake, root=root).write("power_cmd", 113)
        again = make(fake, root=root)
        again.write("power_cmd", 113)
        self.assertEqual(len(sends(fake)), 1)
        self.assertEqual(again.read()["power_cmd"], 113)

    def test_sequence_must_grow(self):
        fake = FakeAmt()
        p = make(fake)
        p.write("power_cmd", 113)
        p.write("power_cmd", 213)
        self.assertEqual(len(sends(fake)), 2)
        with self.assertRaises(Refused) as cm:
            p.write("power_cmd", 113)
        self.assertIn("already used", str(cm.exception))
        self.assertEqual(len(sends(fake)), 2)
        self.assertEqual(record(p.root), {"power_cmd": 213})

    def test_bad_values_refused_and_record_unchanged(self):
        fake = FakeAmt()
        p = make(fake)
        for aid, value in (("power_cmd", 0), ("power_cmd", 99), ("power_cmd", 115), ("next_boot_cmd", 107)):
            with self.assertRaises(Refused):
                p.write(aid, value)
        self.assertEqual(sends(fake), [])
        self.assertEqual(record(p.root), {})

    def test_unreadable_record_refuses_every_write(self):
        for text in ("not json", "[1]", '"x"', '{"power_cmd": "113"}'):
            fake = FakeAmt()
            root = tempfile.mkdtemp(dir=TMP)
            os.makedirs(os.path.join(root, os.path.dirname(FIRED)))
            with open(os.path.join(root, FIRED), "w") as f:
                f.write(text)
            p = make(fake, root=root)
            for aid, value in (("power_cmd", 113), ("next_boot_cmd", 100), ("power_cmd", 213)):
                with self.assertRaises(Refused, msg=text):
                    p.write(aid, value)
            self.assertEqual(sends(fake), [], text)
            reading = p.read()
            self.assertIsNone(reading["power_cmd"], text)
            self.assertIsNone(reading["next_boot_cmd"], text)

    def test_claim_refuses_on_an_unreadable_record(self):
        root = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(root, os.path.dirname(FIRED)))
        with open(os.path.join(root, FIRED), "w") as f:
            f.write("not json")
        fake = FakeAmt()
        with self.assertRaises(Refused):
            make(fake, root=root).claim("power_cmd")
        self.assertEqual(sends(fake), [])

    def test_failed_save_refuses_and_sends_nothing(self):
        fake = FakeAmt()
        p = make(fake)
        with mock.patch.object(amt_mod.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(Refused):
                p.write("power_cmd", 113)
        self.assertEqual(sends(fake), [])
        self.assertEqual(record(p.root), {})
        self.assertIsNone(p.read()["power_cmd"])

    def test_no_bearer_refuses_and_records_nothing(self):
        fake = FakeAmt()
        p = make(fake, vault=lambda: None)
        with self.assertRaises(Refused) as cm:
            p.write("power_cmd", 113)
        self.assertIn("no amt bearer", str(cm.exception))
        self.assertEqual(record(p.root), {})
        self.assertIsNone(p.read()["power_cmd"])
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)
        self.assertEqual(sends(fake), [])

    def test_vault_none_or_failure_leaves_the_record_empty_and_the_same_value_sends_once_it_works(self):
        fake = FakeAmt()
        state = [OwnerActive("busy")]

        def vault():
            if isinstance(state[0], Exception):
                raise state[0]
            return state[0]
        p = make(fake, vault=vault)
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)  # a vault failure
        state[0] = None
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)  # no bearer
        self.assertEqual((record(p.root), sends(fake)), ({}, []))
        state[0] = TOKEN
        p.write("power_cmd", 113)
        self.assertEqual(len(sends(fake)), 1)
        self.assertEqual(record(p.root), {"power_cmd": 113})

    def test_failed_reply_refuses_without_reply_text(self):
        leak = "SECRET-REPLY-TEXT"
        replies = {
            "isError": tool_reply(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
                "isError": True, "content": [{"type": "text", "text": "unknown_device:" + leak}]}})),
        }
        for name, transport in replies.items():
            with self.subTest(name):
                p = make(transport)
                with self.assertRaises(Refused) as cm:
                    p.write("power_cmd", 113)
                self.assertNotIn(leak, str(cm.exception))
                self.assertNotIn(TOKEN, str(cm.exception))
                self.assertEqual(record(p.root), {"power_cmd": 113})

    def test_401_on_a_write_stops_polling(self):
        p = make(FakeAmt(status=401))
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)
        self.assertTrue(p._auth_stopped)
        self.assertEqual(record(p.root), {"power_cmd": 113})

    def test_release_claim_stop_and_read_send_nothing(self):
        fake = FakeAmt()
        fresh = make(fake)  # nothing fired yet: a mutant that sends here would show
        fresh.claim("power_cmd")
        fresh.release("power_cmd")
        fresh.release("next_boot_cmd")
        fresh.stop()
        fresh.read()
        self.assertEqual(sends(fake), [])
        p = make(fake)
        p.write("power_cmd", 113)
        p.claim("power_cmd")
        p.release("power_cmd")
        p.stop()
        self.assertEqual(len(sends(fake)), 1)
        self.assertEqual(record(p.root), {"power_cmd": 113})

    def test_read_returns_fired_values_and_both_setters_are_listed(self):
        p = make()
        p.write("power_cmd", 113)
        p.write("next_boot_cmd", 102)
        reading = p.read()
        self.assertEqual((reading["power_cmd"], reading["next_boot_cmd"]), (113, 102))
        acts = {a.id: a for a in p.actuators()}
        self.assertEqual(set(acts), {"power_cmd", "next_boot_cmd"})
        self.assertEqual(acts["power_cmd"].unit, "cmd:" + ",".join(POWER_ACTIONS))
        self.assertEqual(acts["next_boot_cmd"].unit, "cmd:" + ",".join(BOOT_TARGETS))
        for a in acts.values():
            self.assertEqual((a.min, a.max, a.safe, a.untargeted), (0, CMD_MAX, "handback", "firmware"))

    def test_bearer_never_in_logs_or_exceptions(self):
        def leaky(url, headers, body, timeout):
            raise RuntimeError("connect failed carrying " + TOKEN)
        ok, bad = make(), make(leaky)
        with self.assertLogs("boardctl.amt", level="DEBUG") as cm:
            ok.write("power_cmd", 113)
            with self.assertRaises(Refused) as exc:
                bad.write("next_boot_cmd", 100)
        text = "\n".join(cm.output) + str(exc.exception) + repr(ok.read()) + repr(bad.read())
        self.assertNotIn(TOKEN, text)
        self.assertIn("RuntimeError", str(exc.exception))

    def test_command_tables_and_record_pinned(self):
        self.assertEqual(POWER_ACTIONS, ("restart", "shutdown", "power_cycle", "shutdown_hard_graceful",
                                         "power_cycle_hard_graceful", "power_on", "sleep_light", "sleep_deep",
                                         "hibernate", "immediate_power_cycle", "immediate_shutdown",
                                         "hard_power_off", "hard_power_cycle", "hard_reset", "nmi"))
        self.assertEqual(BOOT_TARGETS, ("bios_setup", "pxe", "hard_disk", "cd_ider", "floppy_ider", "diagnostic",
                                        "clear"))
        self.assertEqual(CMD_MAX, 10**9 - 1)
        self.assertEqual(FIRED, "var/lib/boardctl/amt-fired.json")


def fuzz(seeds, steps):
    """Random writes (fresh, repeated, used, bad), releases, claims, restarts on the same root and stops, checked after
    every step against the model of I1 to I4. Returns the counts and the failing seeds."""
    stats = {"seeds": seeds, "steps": 0, "sent": 0, "refused": 0, "failing": []}
    for seed in range(seeds):
        rng = random.Random(seed)
        root = tempfile.mkdtemp(dir=TMP)
        fake = FakeAmt()
        p = make(fake, root=root)
        model, sent = {}, []
        try:
            for _ in range(steps):
                stats["steps"] += 1
                before = len(sends(fake))
                op = rng.random()
                if op < 0.6:
                    aid = rng.choice(("power_cmd", "next_boot_cmd"))
                    table, _, arg = amt_mod.COMMANDS[aid]
                    last = model.get(aid, 0)
                    kind = rng.choice(("fresh", "repeat", "used", "bad"))
                    if kind == "fresh":
                        value = (last // 100 + rng.randint(1, 3)) * 100 + rng.randrange(len(table))
                    elif kind == "repeat":
                        value = model.get(aid, 101)
                    elif kind == "used":
                        value = rng.randint(1, max(1, last // 100)) * 100 + rng.randrange(len(table))
                    else:
                        value = rng.choice((0, 99, -1, 107, 115))
                    if value == model.get(aid):
                        expect = "noop"
                    elif value // 100 < 1 or value % 100 >= len(table) or value // 100 <= last // 100:
                        expect = "refused"
                    else:
                        expect = "sent"
                    try:
                        p.write(aid, value)
                        outcome = "ok"
                    except Refused:
                        outcome = "refused"
                    new = len(sends(fake)) - before
                    if expect == "sent":
                        assert outcome == "ok" and new == 1, (aid, value, outcome, new)
                        assert sends(fake)[-1]["msg"]["params"]["arguments"][arg] == table[value % 100]
                        model[aid] = value
                        sent.append((aid, value))
                        stats["sent"] += 1
                    else:
                        assert new == 0 and outcome == ("ok" if expect == "noop" else "refused"), (aid, value, expect)
                        stats["refused"] += expect == "refused"
                elif op < 0.7:
                    p.release(rng.choice(("power_cmd", "next_boot_cmd")))
                elif op < 0.8:
                    p.claim(rng.choice(("power_cmd", "next_boot_cmd")))
                elif op < 0.9:
                    p = make(fake, root=root)  # a restart: a new instance on the same root
                else:
                    p.read()
                    p.stop()
                assert len(sends(fake)) - before == (1 if op < 0.6 and expect == "sent" else 0)
                assert record(root) == model, "record drifted from the model"
                assert len(set(sent)) == len(sent), "a command was sent twice"
        except Exception as exc:  # a failing seed is counted, never hidden
            stats["failing"].append((seed, type(exc).__name__))
    return stats


def reply_for(params):
    """The applied reply amt-mcp gives a setter command: amt_power applied, amt_set_next_boot with its target echoed."""
    args = params["arguments"]
    doc = {"applied": True, "return_value": 0} if params["name"] == "amt_power" else {"target": args["target"]}
    return 200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
        {"type": "text", "text": json.dumps(doc)}]}}), None


class Remote:
    """A fake amt-mcp for the sender tests. It answers the handshake and amt_status. A setter's tools/call waits at
    the gate, if one is given, and then gets setter()'s reply, or reply_for() when no setter is given. It records each
    setter call once it is past the gate."""

    def __init__(self, setter=None, gate=None):
        self.setter, self.gate, self.sent = setter, gate, []

    def __call__(self, url, headers, body, timeout):
        msg = json.loads(body)
        method = msg["method"]
        if method == "initialize":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), "sess-1"
        if method == "notifications/initialized":
            return 202, "", None
        if msg["params"]["name"] == "amt_status":
            return 200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
                {"type": "text", "text": json.dumps({"power": {"code": 2}})}]}}), None
        if self.gate is not None:
            self.gate.wait(5)
        self.sent.append(msg["params"])
        return self.setter() if self.setter is not None else reply_for(msg["params"])


def wait_until(pred, bound=3.0):
    end = time.monotonic() + bound
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class ThreadedSendTests(unittest.TestCase):
    def setUp(self):  # an idle sender sees stop() at its next look, so ten plugins in one test wait ten looks
        patch = mock.patch.object(amt_mod, "SEND_POLL_S", 0.02)
        patch.start()
        self.addCleanup(patch.stop)

    def _plugin(self, remote):
        p = AmtPlugin(transport=remote, vault=lambda: TOKEN, clock=Clock(), threaded=True,
                      root=tempfile.mkdtemp(dir=TMP))
        self.addCleanup(p.stop)
        return p

    def test_write_returns_before_the_send_and_the_send_follows_the_event(self):
        gate = threading.Event()
        remote = Remote(gate=gate)
        p = self._plugin(remote)
        self.addCleanup(gate.set)  # registered after stop, so it runs first
        t0 = time.monotonic()
        p.write("power_cmd", 113)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(remote.sent, [])
        gate.set()
        self.assertTrue(wait_until(lambda: len(remote.sent) == 1))
        self.assertEqual(remote.sent[0], {"name": "amt_power", "arguments": {
            "device": DEVICE, "action": "hard_reset", "confirmed": True}})

    def test_ok_is_none_while_in_flight_then_one(self):
        gate = threading.Event()
        p = self._plugin(Remote(gate=gate))
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)
        self.assertIsNone(p.read()["power_cmd_ok"])
        gate.set()
        self.assertTrue(wait_until(lambda: p.read()["power_cmd_ok"] == 1))
        self.assertIsNone(p.read()["next_boot_cmd_ok"])

    def test_each_failure_kind_settles_the_outcome(self):
        def boom():
            raise RuntimeError("socket reset")
        kinds = {  # kind -> (the tools/call's reply, the outcome it settles to)
            "transport error on the call": (boom, 2),
            "json-rpc error": (lambda: (200, json.dumps({"jsonrpc": "2.0", "id": 2,
                                                         "error": {"code": -1, "message": "no"}}), None), 2),
            "isError with no text": (lambda: (200, json.dumps({"jsonrpc": "2.0", "id": 2,
                                                               "result": {"isError": True}}), None), 2),
            "isError refused before the send": (lambda: (200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
                "isError": True, "content": [{"type": "text", "text": "power_state_not_available: x"}]}}), None), 0),
            "isError after a step": (lambda: (200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
                "isError": True, "content": [{"type": "text", "text": "power_failed:completed=put:x"}]}}), None), 2),
            "HTTP 500": (lambda: (500, "", None), 2),
            "empty body": (lambda: (200, "", None), 2), "malformed body": (lambda: (200, "not json", None), 2),
            "non-object body": (lambda: (200, "[1]", None), 2),
            "HTTP 401": (lambda: (401, "", None), 0),
        }
        for kind, (setter, settle) in kinds.items():
            with self.subTest(kind):
                remote = Remote(setter=setter)
                p = self._plugin(remote)
                p.write("power_cmd", 113)
                self.assertTrue(wait_until(lambda: p.read()["power_cmd_ok"] == settle))
                self.assertEqual(len(remote.sent), 1)
                self.assertEqual(p._auth_stopped, kind == "HTTP 401")

    def test_stop_drops_a_queued_command_unsent_and_reports_it_with_the_one_in_flight(self):
        gate = threading.Event()
        remote = Remote(gate=gate)
        p = self._plugin(remote)
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)  # in flight, held at the gate
        self.assertTrue(wait_until(lambda: p._in_flight is not None))
        p.write("power_cmd", 213)  # queued behind it
        with self.assertLogs("boardctl.amt", level="WARNING") as cm, mock.patch.object(amt_mod, "JOIN_S", 0.2):
            reported = p.stop()
        gate.set()
        p._sender.join(3)
        self.assertEqual([s["arguments"]["action"] for s in remote.sent], ["hard_reset"])
        self.assertEqual(p.read()["power_cmd_ok"], 0)
        self.assertIn("power_cmd 213", "\n".join(cm.output))
        self.assertEqual(reported, ["power_cmd 213 dropped", "power_cmd 113 in flight"])

    def test_stop_reports_released_and_in_flight_sends(self):
        gate = threading.Event()
        p = self._plugin(Remote(gate=gate))
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)  # in flight, held at the gate
        self.assertTrue(wait_until(lambda: p._in_flight is not None))
        p.write("power_cmd", 213)  # queued
        p.write("power_cmd", 313)  # queued
        self.assertTrue(wait_until(lambda: p._outbox.qsize() == 2))
        p.release("power_cmd")  # the core releases every key before stop()
        with mock.patch.object(amt_mod, "JOIN_S", 0.2):
            self.assertEqual(p.stop(), ["power_cmd 213 dropped", "power_cmd 313 dropped", "power_cmd 113 in flight"])

    def test_stop_lists_only_releases_inside_the_shutdown_window(self):
        gate = threading.Event()
        clock = Clock(900.0)
        p = AmtPlugin(transport=Remote(gate=gate), vault=lambda: TOKEN, clock=clock, threaded=True,
                      root=tempfile.mkdtemp(dir=TMP))
        self.addCleanup(p.stop)
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)  # in flight, held at the gate
        self.assertTrue(wait_until(lambda: p._in_flight is not None))
        p.write("power_cmd", 213)
        p.release("power_cmd")  # at 900: 100 s before the stop, outside the window
        clock.now = 980.0
        p.write("power_cmd", 313)
        p.release("power_cmd")  # at 980: 20 s before the stop, inside the window
        clock.now = 1000.0
        with mock.patch.object(amt_mod, "JOIN_S", 0.2):
            self.assertEqual(p.stop(), ["power_cmd 313 dropped", "power_cmd 113 in flight"])

    def test_stop_lists_an_outcome_unknown_settled_during_the_join(self):
        gate = threading.Event()

        def boom():
            raise RuntimeError("socket reset")
        p = self._plugin(Remote(setter=boom, gate=gate))
        p.write("power_cmd", 113)  # in flight, held at the gate
        self.assertTrue(wait_until(lambda: p._in_flight is not None))
        p.write("power_cmd", 213)  # queued behind it
        threading.Timer(0.3, gate.set).start()  # the send fails after stop() has begun
        self.assertEqual(p.stop(), ["power_cmd 213 dropped", "power_cmd 113 outcome unknown"])
        self.assertEqual(p.read()["power_cmd_ok"], 0)

    def test_stop_never_lists_a_settled_command_as_in_flight_too(self):
        gate = threading.Event()
        p = self._plugin(Remote(gate=gate))
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)  # in flight, held at the gate
        self.assertTrue(wait_until(lambda: p._in_flight is not None))
        p._stop.set()
        p._outcome(p._in_flight, 2)  # settled before the sender's finally runs, as when stop()'s join timed out
        with mock.patch.object(amt_mod, "JOIN_S", 0.2):
            self.assertEqual(p.stop(), ["power_cmd 113 outcome unknown"])

    def test_queued_commands_are_sent_in_order(self):
        remote = Remote()
        p = self._plugin(remote)
        p.write("power_cmd", 113)
        p.write("next_boot_cmd", 101)
        p.write("power_cmd", 213)
        self.assertTrue(wait_until(lambda: len(remote.sent) == 3))
        self.assertEqual([s["name"] for s in remote.sent], ["amt_power", "amt_set_next_boot", "amt_power"])

    def test_bearer_never_in_sender_logs(self):
        def leaky():
            raise RuntimeError("connect failed carrying " + TOKEN)
        for setter, settle in ((None, 1), (leaky, 2)):
            with self.subTest(settle=settle):
                p = self._plugin(Remote(setter=setter))
                with self.assertLogs("boardctl.amt", level="DEBUG") as cm:
                    p.write("power_cmd", 113)
                    self.assertTrue(wait_until(lambda: p.read()["power_cmd_ok"] == settle))
                text = "\n".join(cm.output) + repr(p.read())
                self.assertNotIn(TOKEN, text)
                if settle == 2:
                    self.assertIn("RuntimeError", "\n".join(cm.output))

    def test_a_newer_command_reads_none_while_in_flight_after_an_older_success(self):
        gate = threading.Event()
        gate.set()
        p = self._plugin(Remote(gate=gate))
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)
        self.assertTrue(wait_until(lambda: p.read()["power_cmd_ok"] == 1))
        gate.clear()
        p.write("power_cmd", 213)
        self.assertIsNone(p.read()["power_cmd_ok"])
        gate.set()
        self.assertTrue(wait_until(lambda: p.read()["power_cmd_ok"] == 1))

    def test_a_write_after_stop_is_dropped_unsent_and_reads_zero(self):
        remote = Remote()
        p = self._plugin(remote)
        p.stop()
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.write("power_cmd", 113)
        time.sleep(0.5)
        self.assertEqual(remote.sent, [])
        self.assertEqual(p.read()["power_cmd_ok"], 0)
        self.assertIn("power_cmd 113", "\n".join(cm.output))

    def test_the_sender_drops_a_command_it_takes_after_stop(self):
        remote = Remote()
        p = AmtPlugin(transport=remote, vault=lambda: TOKEN, clock=Clock(), threaded=False,
                      root=tempfile.mkdtemp(dir=TMP))
        command = p._spend("power_cmd", 113)
        p._last["power_cmd"] = command

        def take(timeout=None):
            p._stop.set()  # stop lands while the sender waits on the queue
            return command
        with mock.patch.object(p._outbox, "get", side_effect=take), self.assertLogs("boardctl.amt", level="WARNING"):
            p._run_sender()
        self.assertEqual(remote.sent, [])
        self.assertEqual(p.read()["power_cmd_ok"], 0)


class OutcomeTests(unittest.TestCase):
    def test_refusals_leave_the_reading_unchanged(self):
        p = make()
        p.write("power_cmd", 113)
        self.assertEqual(p.read()["power_cmd_ok"], 1)
        self.assertIsNone(p.read()["next_boot_cmd_ok"])
        with self.assertRaises(Refused):
            p.write("power_cmd", 115)  # bad index
        self.assertEqual(p.read()["power_cmd_ok"], 1)
        p.write("power_cmd", 213)
        self.assertEqual(p.read()["power_cmd_ok"], 1)
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)  # used sequence
        self.assertEqual(p.read()["power_cmd_ok"], 1)
        self.assertEqual(p._last["power_cmd"]["value"], 213)

    def test_refusals_before_a_send_leave_the_reading_none_and_an_http_error_after_it_reads_two(self):
        p = make(vault=lambda: None)
        with self.assertRaises(Refused):
            p.write("next_boot_cmd", 101)
        self.assertIsNone(p.read()["next_boot_cmd_ok"])
        p = make()
        with mock.patch.object(amt_mod.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(Refused):
                p.write("power_cmd", 113)
        self.assertIsNone(p.read()["power_cmd_ok"])
        p = make(tool_reply(500, ""))
        p.write("power_cmd", 113)  # sent: a 500 is an outcome unknown, not a Refused
        self.assertEqual(p.read()["power_cmd_ok"], 2)

    def test_transport_failure_before_the_send_reads_zero_and_on_the_call_reads_two(self):
        def dead_handshake(url, headers, body, timeout):
            raise TimeoutError("handshake")
        p = make(dead_handshake)
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)
        self.assertEqual(p.read()["power_cmd_ok"], 0)
        fake = FakeAmt()

        def dead_call(url, headers, body, timeout):
            if json.loads(body)["method"] == "tools/call":
                raise TimeoutError("sent")
            return fake(url, headers, body, timeout)
        p = make(dead_call)
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.write("power_cmd", 213)  # the request was sent: no Refused
        self.assertEqual(p.read()["power_cmd_ok"], 2)
        self.assertIn("sent, outcome unknown: check the host before resending", "\n".join(cm.output))
        self.assertEqual(record(p.root), {"power_cmd": 213})

    def test_isError_reads_zero_only_for_a_named_pre_send_refusal(self):
        cases = {
            "confirmation_required: this asks the host to restart. Nothing was done.": 0,
            "power_state_not_available: AMT does not offer restart now. Nothing was sent.": 0,
            "'unknown_device:nope'": 0,
            "unknown_power_action:'x'": 0,
            "unknown_boot_option:'x'": 0,
            "boot_option_needs_bool:bios_pause": 0,
            "boot_target_not_allowed:'usb'": 0,
            "missing or wrong bearer (Authorization: Bearer <token>); the call was refused and nothing ran": 0,
            "wsman_empty_body:CIM_PowerManagementService.RequestPowerStateChange": 2,
            "wsman_unreachable:TimeoutError": 2,
            "power_failed:completed=none:boom": 2,
            "boot_sequence_failed:completed=none:wsman_incomplete_read": 2,
            "boot_sequence_failed:completed=clear_boot_order,put:x": 2,
            "boot_readback_mismatch:pxe:completed=clear_boot_order,put,set_boot_config_role": 2,
            "wsman_return_value:CIM_BootService.SetBootConfigRole:5": 2,
        }
        for text, settle in cases.items():
            with self.subTest(text=text):
                p = make(tool_reply(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
                    "isError": True, "content": [{"type": "text", "text": text}]}})))
                if settle == 0:
                    with self.assertRaises(Refused):
                        p.write("power_cmd", 113)
                else:
                    p.write("power_cmd", 113)
                self.assertEqual(p.read()["power_cmd_ok"], settle)

    def test_docstring_says_a_journaled_ok_means_queued(self):
        self.assertIn("journals a write as ok when the command is queued", amt_mod.__doc__)

    def test_setter_call_waits_send_timeout_and_handshake_waits_timeout(self):
        self.assertEqual(SEND_TIMEOUT_S, 60)
        self.assertEqual(STATUS_TIMEOUT_S, 30)
        fake = FakeAmt()
        make(fake).write("power_cmd", 113)
        self.assertEqual([(c["method"], c["timeout"]) for c in fake.calls], [
            ("initialize", TIMEOUT_S), ("notifications/initialized", TIMEOUT_S), ("tools/call", SEND_TIMEOUT_S)])


class OutcomeParseTests(unittest.TestCase):
    """The outcome is read from amt-mcp's reply: 1 only for the tool's own applied or target echo."""

    def _settle(self, reply_doc, aid="power_cmd", value=113, structured=False):
        result = {"structuredContent": reply_doc, "content": []} if structured else {
            "content": [{"type": "text", "text": json.dumps(reply_doc) if reply_doc is not None else "not json"}]}
        p = make(tool_reply(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": result})))
        p.write(aid, value)  # unthreaded: the outcome is settled before write returns
        return p.read()[aid + "_ok"]

    def test_amt_power_applied_true_is_one_anything_else_is_unknown(self):
        self.assertEqual(self._settle({"applied": True, "return_value": 0}), 1)
        self.assertEqual(self._settle({"applied": True, "return_value": 0}, structured=True), 1)
        for doc in ({"applied": False, "return_value": 4096}, {"applied": "true"}, {"applied": 1},
                    {"applied": "unknown", "return_value": 4096}, {"return_value": 0}, None):
            with self.subTest(doc=doc):
                self.assertEqual(self._settle(doc), 2)

    def test_unknown_applied_logs_the_return_value_and_sends_no_refusal(self):
        p = make(tool_reply(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
            {"type": "text", "text": json.dumps({"applied": "unknown", "return_value": 4096})}]}})))
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.write("power_cmd", 113)  # the request was sent, so this is not a Refused
        self.assertIn("return_value 4096", "\n".join(cm.output))
        self.assertIn("sent, outcome unknown: check the host before resending", "\n".join(cm.output))
        self.assertEqual(p.read()["power_cmd_ok"], 2)

    def test_set_next_boot_outcome_is_the_target_echo(self):
        self.assertEqual(self._settle({"target": "pxe"}, aid="next_boot_cmd", value=101), 1)
        self.assertEqual(self._settle({"target": "clear"}, aid="next_boot_cmd", value=101), 2)
        self.assertEqual(self._settle({"applied": True}, aid="next_boot_cmd", value=101), 2)
        self.assertEqual(self._settle(None, aid="next_boot_cmd", value=101), 2)


class CrossThreadTests(unittest.TestCase):
    def test_blocked_poll_vault_read_refuses_the_write_then_the_same_value_sends(self):
        gate, started = threading.Event(), threading.Event()

        def blocked_read():
            started.set()
            gate.wait(5)
            return TOKEN
        bc = BoundedCall(blocked_read)
        remote = Remote()
        p = AmtPlugin(transport=remote, vault=lambda: bc(0.5), clock=Clock(), threaded=True,
                      root=tempfile.mkdtemp(dir=TMP))
        self.addCleanup(p.stop)
        self.addCleanup(gate.set)
        p.read()  # starts the poll thread, whose vault read blocks on the gate
        self.assertTrue(started.wait(2))
        with self.assertRaises(Refused):
            p.write("power_cmd", 113)  # the vault read is still blocked: refused, nothing recorded
        self.assertEqual(record(p.root), {})
        self.assertEqual(remote.sent, [])
        gate.set()
        self.assertTrue(wait_until(lambda: not bc._thread.is_alive()))
        p.write("power_cmd", 113)
        self.assertTrue(wait_until(lambda: len(remote.sent) == 1))
        self.assertEqual(remote.sent[0]["arguments"]["action"], "hard_reset")
        self.assertEqual(record(p.root), {"power_cmd": 113})

    def test_release_while_a_command_is_queued_behind_an_in_flight_one_never_sends_it(self):
        gate = threading.Event()
        remote = Remote(gate=gate)
        p = AmtPlugin(transport=remote, vault=lambda: TOKEN, clock=Clock(), threaded=True,
                      root=tempfile.mkdtemp(dir=TMP))
        self.addCleanup(p.stop)
        self.addCleanup(gate.set)
        p.write("power_cmd", 113)  # taken by the sender, held at the gate
        p.write("power_cmd", 213)  # queued behind it
        p.write("next_boot_cmd", 101)  # another setter's command, also queued: release keeps it
        self.assertTrue(wait_until(lambda: p._outbox.qsize() == 2))
        with self.assertLogs("boardctl.amt", level="WARNING") as cm:
            p.release("power_cmd")
        self.assertIn("power_cmd 213 not sent (released)", "\n".join(cm.output))
        self.assertEqual(record(p.root), {"power_cmd": 213, "next_boot_cmd": 101})
        gate.set()
        self.assertTrue(wait_until(lambda: len(remote.sent) == 2 and p._outbox.empty()))
        time.sleep(0.3)  # long enough for a wrongly kept command to be taken and sent
        self.assertEqual([s["arguments"].get("action", s["arguments"].get("target")) for s in remote.sent],
                         ["hard_reset", "pxe"])
        self.assertEqual(p.read()["power_cmd_ok"], 0)


class FuzzTests(unittest.TestCase):
    def test_invariants_hold_over_300_seeds_by_60_steps(self):
        stats = fuzz(300, 60)
        self.assertEqual(stats["failing"], [])


class VaultOverrideTests(unittest.TestCase):
    def run_read(self, extra, config=None):
        fake = types.ModuleType("vault_secrets.core")
        fake.get_secret_value = mock.Mock(return_value="tok")
        with mock.patch.dict(os.environ), mock.patch.dict(sys.modules, {"vault_secrets.core": fake}):
            os.environ.pop("NVAULT_CONFIG", None)
            if config is not None:
                os.environ["NVAULT_CONFIG"] = config
            os.environ.update(extra)
            with self.assertRaises(OwnerActive):
                amt_mod._read_vault_raw()
        fake.get_secret_value.assert_not_called()

    def test_vault_path_override_refused_with_config_unset(self):
        self.run_read({"NVAULT_VAULT_PATH": "/elsewhere"})

    def test_vault_path_override_refused_with_config_default(self):
        self.run_read({"NVAULT_VAULT_PATH": "/elsewhere"}, config=amt_mod.VAULT_CONFIG)

    def test_master_key_override_refused_with_config_unset(self):
        self.run_read({"NVAULT_MASTER_KEY_FILE": "/elsewhere.key"})

    def test_master_key_override_refused_with_config_default(self):
        self.run_read({"NVAULT_MASTER_KEY_FILE": "/elsewhere.key"}, config=amt_mod.VAULT_CONFIG)


if __name__ == "__main__":
    unittest.main()
