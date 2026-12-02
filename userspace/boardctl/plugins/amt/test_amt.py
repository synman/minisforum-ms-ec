"""amt plugin tests: one per rule in the packet brief. No network, no vault, no live path."""
import ast
import json
import os
import pathlib
import sys
import time
import types
import unittest
import urllib.request
from unittest import mock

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

    def test_stop_joins_within_two_seconds(self):
        fake = FakeAmt()
        p = AmtPlugin(transport=fake, vault=lambda: TOKEN, threaded=True)
        p.read()
        self.assertIsNotNone(p._thread)
        t0 = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertFalse(p._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
