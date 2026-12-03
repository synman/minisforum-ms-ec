"""amt plugin tests: one per rule in the packet brief. No network, no vault, no live path."""
import ast
import json
import os
import pathlib
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import userspace.boardctl.plugins.amt as amt_mod
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.amt import (
    BODY_MAX, DEVICE, ENDPOINT, KEYS, PROTOCOL, STALE_S, TIMEOUT_S, VAULT_CONFIG, VAULT_ENTRY, AmtPlugin,
    BoundedCall, _json_reply, _NoRedirect, _post, _read_vault_raw)

TOKEN = "SECRET-TOKEN-7f3a9c"
SRC = pathlib.Path(__file__).with_name("__init__.py")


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
        inner = {"device": DEVICE, "power": {"state": "on", "code": self.power}}
        text = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": json.dumps(inner)}]}})
        if self.sse:
            text = "event: message\ndata: " + text + "\n\n"
        return 200, text, None


def make(fake=None, clock=None, vault=None):
    return AmtPlugin(transport=fake or FakeAmt(), vault=vault or (lambda: TOKEN),
                     clock=clock or Clock(), threaded=False)


class ContractTests(unittest.TestCase):
    def test_read_only_default_off_no_actuator(self):
        p = AmtPlugin(threaded=False)
        self.assertEqual(p.name, "amt")
        self.assertFalse(p.default_enabled)
        self.assertEqual(p.actuators(), [])

    def test_read_before_any_poll_is_none(self):
        p = make()
        self.assertEqual(p.read(), {k: None for k in KEYS})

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
        self.assertEqual(p.read(), {"amt.reachable": 1, "amt.power_state": 2, "amt.age_s": 0})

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

    def test_five_second_timeout_on_every_request(self):
        fake, clk = FakeAmt(), Clock()
        make(fake, clk).poll_once(clk())
        self.assertEqual({c["timeout"] for c in fake.calls}, {TIMEOUT_S})
        self.assertEqual(TIMEOUT_S, 5)

    def test_power_code_must_be_an_integer(self):
        for bad in ("2", True, 2.0):
            fake, clk = FakeAmt(power=bad), Clock()
            p = make(fake, clk)
            p.poll_once(clk())
            self.assertEqual(p.read(), {"amt.reachable": 0, "amt.power_state": None, "amt.age_s": None}, repr(bad))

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
        with self.assertLogs("boardctl.amt", level="DEBUG") as cm:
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
        self.assertEqual(p.read(), {k: None for k in KEYS})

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
        self.assertEqual(p.read(), {"amt.reachable": 0, "amt.power_state": None, "amt.age_s": None})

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
        self.assertEqual(p.read(), {k: None for k in KEYS})

    def test_vault_owner_active_counts_as_missing(self):
        def refuse():
            raise OwnerActive("vault busy")
        fake, clk = FakeAmt(), Clock()
        p = make(fake, clk, vault=refuse)
        p.poll_once(clk())
        self.assertEqual(fake.calls, [])
        self.assertEqual(p.read(), {k: None for k in KEYS})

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
        m = amt_mod
        self.assertEqual(m.ENDPOINT, "https://amt.shellware.com/mcp")
        self.assertEqual(m.DEVICE, "ms-02-ultra")
        self.assertEqual(m.PROTOCOL, "2025-06-18")
        self.assertEqual(m.TIMEOUT_S, 5)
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


if __name__ == "__main__":
    unittest.main()
