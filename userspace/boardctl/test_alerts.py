"""Alerts tests: one per rule, the wire shapes, the client, the loops, the vault reader, a flip check and a fuzz.
Fake transport, fake clock and a fake daemon on a temp socket. No vault, network or live path."""
import contextlib
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock

from userspace.tests.log_checks import Env

from . import alerts as al

BEARER = "tok-SECRET-123"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Transport:
    """The MCP endpoint. Knobs: fail (503 count), code (status of tools/call), sse, refuse (isError), boom (raises)."""

    def __init__(self, clock=None):
        self.clock, self.calls, self.attempts, self.sends = clock, [], [], []
        self.fail, self.code, self.sse, self.refuse, self.boom = 0, 200, False, False, False

    def __call__(self, payload, headers):
        self.calls.append((payload["method"], dict(headers)))
        if self.boom:
            raise OSError("connect failed")
        if payload["method"] == "initialize":
            self.attempts.append(self.clock() if self.clock else None)
            return 200, "sess-1", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})
        if payload["method"] == "notifications/initialized":
            return 202, None, ""
        if self.code != 200:
            return self.code, None, ""
        if self.fail:
            self.fail -= 1
            return 503, None, ""
        if self.refuse:
            return 200, None, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"isError": True}})
        self.sends.append(payload["params"]["arguments"])
        reply = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {}})
        return 200, None, f"event: message\ndata: {reply}\n\n" if self.sse else reply


def status(tripped=False, plugins=None, budget=None, gap=300, cfg=True):
    out = {"tripped": tripped, "plugins": plugins or {}, "budget": budget or {"state": "running", "reason": ""}}
    if cfg:
        out["clients"] = {"alerts": {"period_s": 15, "account_id": "acct", "group_id": "grp", "min_gap_s": gap,
                                     "session": "boardctl@ms02"}}
    return out


def make(transport=None, clock=None, bearer=BEARER):
    clock = clock or Clock()
    return al.Alerts(None, transport or Transport(clock), lambda: bearer, clock)


class RuleTests(unittest.TestCase):
    def test_first_loop_records_only(self):
        a = make()
        a.step(status(tripped=True, budget={"state": "frozen", "reason": "r"}))
        a.pump()
        self.assertEqual((a.queue, a.transport.sends), ([], []))

    def test_E1_trip_edge_only_false_to_true(self):
        a = make()
        a.step(status())
        a.step(status(tripped=True))
        a.step(status(tripped=True))
        self.assertEqual(a.queue, ["boardctl: over-temperature trip"])
        a.step(status())
        a.step(status(tripped=True))
        self.assertEqual(len(a.queue), 2)

    def test_E2_plugin_faulted_edge_text_cut_to_120(self):
        a = make()
        fault = {"state": "faulted", "error": "e" * 300}
        a.step(status(plugins={"nic": {"state": "off"}}))
        a.step(status(plugins={"nic": fault}))
        a.step(status(plugins={"nic": fault}))
        self.assertEqual(a.queue, [f"boardctl: plugin nic faulted: {'e' * 120}"])
        b = make()
        b.step(status())
        b.step(status(plugins={"z": {"state": "faulted", "error": "1"}, "a": {"state": "faulted", "error": "2"}}))
        self.assertEqual(b.queue, ["boardctl: plugin a faulted: 2", "boardctl: plugin z faulted: 1"])

    def test_E3_budget_edge_handed_back_or_frozen(self):
        a = make()
        a.step(status())
        a.step(status(budget={"state": "handed back", "reason": "r" * 200}))
        a.step(status(budget={"state": "handed back", "reason": "r"}))
        a.step(status(budget={"state": "frozen", "reason": "f"}))
        self.assertEqual(a.queue, ["boardctl: power budget handed back: " + "r" * 120, "boardctl: power budget frozen: f"])

    def test_R1_at_most_one_send_per_gap(self):
        c = Clock()
        a = make(clock=c)
        a.step(status())
        a.step(status(tripped=True))
        a.pump()
        c.t += 60
        a.step(status())
        a.step(status(tripped=True))
        a.pump()
        self.assertEqual(len(a.transport.attempts), 1)
        c.t += 240
        a.pump()
        self.assertEqual(len(a.transport.attempts), 2)

    def test_R2_gap_events_one_body_newest_last(self):
        c = Clock()
        a = make(clock=c)
        a.step(status())
        a.step(status(tripped=True))
        a.pump()
        c.t += 10
        a.step(status())
        a.step(status(tripped=True, plugins={"p": {"state": "faulted", "error": "bad"}}))
        a.pump()
        c.t += 290
        a.pump()
        self.assertEqual(a.transport.sends[1]["body"], "boardctl: over-temperature trip\nboardctl: plugin p faulted: bad")

    def test_R3_queue_holds_20_oldest_dropped_with_note(self):
        c = Clock()
        a = make(clock=c)
        a.step(status())
        a.step(status(tripped=True))
        a.pump()
        for i in range(25):
            a.step(status(plugins={f"p{i}": {"state": "faulted", "error": f"e{i}"}}))
            a.step(status())
        self.assertEqual((len(a.queue), a.dropped_total), (20, 5))
        c.t += 300
        a.pump()
        lines = a.transport.sends[1]["body"].split("\n")
        self.assertEqual((len(lines), lines[0], lines[-1]),
                         (21, "boardctl: plugin p5 faulted: e5", "(5 older alerts dropped)"))

    def test_R4_failed_send_keeps_queue_backs_off_60_doubling_to_3600(self):
        c = Clock()
        tr = Transport(c)
        tr.fail = 100
        a = make(tr, c)
        a.step(status(gap=0))
        a.step(status(tripped=True, gap=0))
        a.pump()
        self.assertEqual((a.queue, a.backoff_until), (["boardctl: over-temperature trip"], 1060))
        c.t = 1059
        a.pump()
        c.t = 1060
        a.pump()
        self.assertEqual((len(tr.attempts), a.backoff_until), (2, 1180))
        for _ in range(9):
            c.t = a.backoff_until
            a.pump()
        self.assertEqual(a.backoff_until - c.t, 3600)
        tr.fail = 0
        c.t = a.backoff_until
        a.pump()
        self.assertEqual((len(tr.sends), a.queue, a.fails), (1, [], 0))

    def test_R5_401_stops_sending_until_restart_logged_once(self):
        c = Clock()
        tr = Transport(c)
        tr.code = 401
        a = make(tr, c)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            a.step(status(gap=0))
            a.step(status(tripped=True, gap=0))
            a.pump()
            c.t += 3600
            a.step(status(gap=0))
            a.step(status(tripped=True, gap=0))
            a.pump()
        self.assertTrue(a.auth_stopped)
        self.assertEqual(sum(m == "tools/call" for m, _ in tr.calls), 1)
        self.assertEqual(buf.getvalue().count("sends stopped"), 1)

    def test_config_problems_send_nothing_log_each_once_queue_kept(self):
        c = Clock()
        a = make(clock=c)
        bad = status(gap=0)
        bad["clients"]["alerts"]["period_s"] = 3
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            a.step(status(cfg=False))
            a.step(status(tripped=True, cfg=False))
            a.pump()
            a.step(status(cfg=False))
            a.step(status(tripped=True, cfg=False))
            a.step(bad)
            a.pump()
            self.assertEqual((a.transport.calls, len(a.queue)), ([], 2))
            a.step(status())
            a.step(status(tripped=True))
            a.pump()
        self.assertEqual((buf.getvalue().count("no alerts config"), buf.getvalue().count("period_s must be")), (1, 1))
        self.assertEqual(a.transport.sends[0]["body"].count("\n"), 2)

    def test_check_config_values_and_period(self):
        good = {"period_s": 5, "min_gap_s": 0, "account_id": "a", "group_id": "g", "session": "s@h"}
        for patch in ({"period_s": True}, {"period_s": 4}, {"min_gap_s": -1}, {"min_gap_s": "300"},
                      {"account_id": ""}, {"group_id": None}, {"session": "no-at-sign"}):
            self.assertIsNone(al.check_config({"clients": {"alerts": dict(good, **patch)}})[0], patch)
        self.assertIsNone(al.check_config({"clients": {"alerts": "x"}})[0])
        self.assertEqual(al.check_config({"clients": {"alerts": good}})[0]["period_s"], 5)
        defaults = al.check_config({"clients": {"alerts": {"account_id": "a", "group_id": "g", "session": "s@h"}}})[0]
        self.assertEqual((defaults["period_s"], defaults["min_gap_s"]), (15, 300))
        a = make()
        self.assertEqual(a.period(), 15)
        a.cfg = {"period_s": 7}
        self.assertEqual(a.period(), 7)

    def test_missing_bearer_no_send_one_log_line_queue_kept(self):
        c = Clock()
        a = make(clock=c, bearer=None)
        a.step(status())
        a.step(status(tripped=True))
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            a.pump()
            c.t += 1000
            a.pump()
        self.assertEqual((a.transport.calls, len(a.queue), buf.getvalue().count("signal bearer")), ([], 1, 1))
        a.read_bearer = lambda: BEARER
        a.pump()
        self.assertEqual(len(a.transport.sends), 1)

    def test_pump_held_when_queued_and_not_due_idle_when_empty(self):
        c = Clock()
        tr = Transport(c)
        a = make(tr, c)
        a.step(status(gap=300))
        a.step(status(tripped=True, gap=300))
        a.last_sent_at = c.t
        self.assertEqual((a.pump(), tr.calls, len(a.queue)), ("held", [], 1))
        a.queue = []
        self.assertEqual(a.pump(), "idle")

    def test_pump_held_when_sends_stop_during_the_bearer_read(self):
        c = Clock()
        tr = Transport(c)
        a = make(tr, c)
        a.step(status(gap=300))
        a.step(status(tripped=True, gap=300))

        def read_and_stop():
            a.auth_stopped = True  # a stop that lands while the vault is read: the second due check sees it
            return "tok"
        a.read_bearer = read_and_stop
        self.assertEqual((a.pump(), tr.calls, len(a.queue)), ("held", [], 1))

    def test_JSON_and_SSE_replies_both_send(self):
        for sse in (False, True):
            tr = Transport()
            tr.sse = sse
            a = make(tr)
            a.step(status())
            a.step(status(tripped=True))
            a.pump()
            self.assertEqual((len(tr.sends), tr.sends[0]["confirmed"], a.queue), (1, True, []), sse)
        for bad in ("[1]", "nope", "[" * 200000 + "]" * 200000):
            with self.assertRaises(al.SendError):
                al._json_reply(bad)

    def test_refused_tool_call_keeps_the_events(self):
        tr = Transport()
        tr.refuse = True
        a = make(tr)
        a.step(status())
        a.step(status(tripped=True))
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            a.pump()
        self.assertEqual((a.queue, tr.sends), (["boardctl: over-temperature trip"], []))
        self.assertIn("signal refused the message", buf.getvalue())

    def test_session_must_be_name_at_host(self):
        good = {"period_s": 5, "min_gap_s": 0, "account_id": "a", "group_id": "g"}
        for session in ("no-at-sign", "a@b@c", 7):
            entry = dict(good, session=session)
            self.assertEqual(al.check_config({"clients": {"alerts": entry}})[1], "session must be name@host", session)
        self.assertEqual(al.check_config({"clients": {"alerts": dict(good, session="boardctl@ms-02")}})[0]["session"],
                         "boardctl@ms-02")
        self.assertEqual(al.check_config({"clients": {"alerts": good}})[1], "session must be name@host")

    def test_session_header_on_all_three_posts(self):
        w = Wire()
        make(w)._deliver(BEARER, al.check_config(status())[0], "hello")
        self.assertEqual([h["X-Isaac-Session"] for _, h in w.payloads], ["boardctl@ms02"] * 3)

    def test_refused_send_carries_server_text_unless_it_holds_the_bearer(self):
        def refuse(result=None, error=None):
            reply = {"jsonrpc": "2.0", "id": 2, "result": result} if error is None else \
                {"jsonrpc": "2.0", "id": 2, "error": error}
            return lambda p, h: (200, None, json.dumps(reply))
        cfg = al.check_config(status())[0]
        text = "session_binding refused THREAD:\nthe X-Isaac-Session header must be name@host"
        with self.assertRaisesRegex(al.SendError, r"^signal refused the message: session_binding refused THREAD: the "
                                    r"X-Isaac-Session header must be name@host$"):
            make(refuse({"isError": True, "content": [{"type": "text", "text": text}]}))._deliver(BEARER, cfg, "x")
        with self.assertRaises(al.SendError) as ctx:
            make(refuse({"isError": True, "content": [{"type": "text", "text": "y" * 300}]}))._deliver(BEARER, cfg, "x")
        self.assertEqual(str(ctx.exception), "signal refused the message: " + "y" * 200)
        with self.assertRaises(al.SendError) as ctx:
            make(refuse(error={"code": -1, "message": "boom"}))._deliver(BEARER, cfg, "x")
        self.assertEqual(str(ctx.exception), "signal refused the message: boom")
        with self.assertRaisesRegex(al.SendError, "^signal refused the message$"):
            make(refuse({"isError": True, "content": [{"type": "text", "text": "bad " + BEARER}]}))._deliver(BEARER, cfg, "x")

    def test_session_id_carried_after_initialize(self):
        a = make()
        a.step(status())
        a.step(status(tripped=True))
        a.pump()
        self.assertEqual([h.get("Mcp-Session-Id") for _, h in a.transport.calls], [None, "sess-1", "sess-1"])

    def test_bearer_never_in_logs_or_exception_text(self):
        texts, buf = [], io.StringIO()
        for knob, value in (("fail", 1), ("code", 401), ("boom", True)):
            tr = Transport()
            setattr(tr, knob, value)
            a = make(tr)
            with self.assertRaises(al.SendError) as ctx:
                a._deliver(BEARER, al.check_config(status())[0], "b")
            texts.append(str(ctx.exception))
            a.step(status())
            a.step(status(tripped=True))
            with contextlib.redirect_stderr(buf):
                a.pump()
        self.assertTrue(buf.getvalue())
        self.assertIn("signal HTTP 503", texts[0])
        self.assertFalse(any(BEARER in text for text in texts + [buf.getvalue()]))

    def test_serve_skips_a_failed_loop_and_goes_on(self):
        stop = threading.Event()
        a = make()
        a.period = lambda: 0
        calls = []

        class Fake:
            def call(self, req):
                calls.append(req)
                if len(calls) == 1:
                    raise al.ClientError("down")
                if len(calls) == 3:
                    stop.set()
                return status()

        a.client = Fake()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            al.serve(a, stop)
        self.assertEqual((len(calls), buf.getvalue().count("daemon: down")), (3, 1))

    def test_send_loop_pumps_and_survives_an_error(self):
        stop = threading.Event()
        a = make()
        n = []

        def pump():
            n.append(1)
            if len(n) == 1:
                raise ValueError("bad")
            stop.set()

        a.pump = pump
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            al.send_loop(a, stop)
        self.assertEqual((n, "send loop: ValueError" in buf.getvalue()), ([1, 1], True))


class FakeDaemon:
    """A daemon on a temp Unix socket: sends reply after one request line. A reply with no newline is held open."""

    def __init__(self, reply):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "d.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(1)
        threading.Thread(target=self._run, args=(reply,), daemon=True).start()

    def _run(self, reply):
        conn, _ = self.srv.accept()
        with conn:
            conn.makefile("rb").readline()
            try:
                conn.sendall(reply)
                if not reply.endswith(b"\n"):
                    time.sleep(6)
            except OSError:
                pass
        self.srv.close()

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class ClientTests(unittest.TestCase):
    def test_socket_client_replies_and_failures(self):
        cases = ((b'{"ok": true, "x": 1}\n', "ok"), (b'{"ok": false, "error": "nope"}\n', "nope"),
                 (b"not json\n", "malformed reply"), (b"[1]\n", "malformed reply"),
                 (b"x" * (al.REPLY_CAP + 10), "reply too long"), (b"", "unreachable"),
                 (b"[" * 200000 + b"]" * 200000 + b"\n", "malformed reply"))
        for reply, expect in cases:
            d = FakeDaemon(reply)
            try:
                if expect == "ok":
                    self.assertEqual(al.Client(d.path).call({"op": "status"})["x"], 1)
                else:
                    wait = al.TIMEOUT_S if reply else 0.3  # the empty reply is a silent daemon: the client waits it out
                    with mock.patch.object(al, "TIMEOUT_S", wait), self.assertRaisesRegex(al.ClientError, expect):
                        al.Client(d.path).call({"op": "status"})
            finally:
                d.close()
        with self.assertRaisesRegex(al.ClientError, "unreachable"):
            al.Client(os.path.join(tempfile.gettempdir(), "no-such-alerts.sock")).call({"op": "status"})

    def test_truthy_non_true_ok_is_a_failed_call(self):
        for reply in (b'{"ok": "false", "error": "x"}\n', b'{"ok": 1}\n'):
            d = FakeDaemon(reply)
            try:
                with self.assertRaises(al.ClientError):
                    al.Client(d.path).call({"op": "status"})
            finally:
                d.close()

    def test_non_strict_numbers_are_malformed_and_finite_floats_parse(self):
        for reply in (b'{"ok": true, "x": NaN}\n', b'{"ok": true, "x": Infinity}\n',
                      b'{"ok": true, "x": -Infinity}\n', b'{"ok": true, "x": 1e999}\n'):
            d = FakeDaemon(reply)
            try:
                with self.assertRaisesRegex(al.ClientError, "^malformed reply$"):
                    al.Client(d.path).call({"op": "status"})
            finally:
                d.close()
        d = FakeDaemon(b'{"ok": true, "x": 1.5}\n')
        try:
            self.assertEqual(al.Client(d.path).call({"op": "status"})["x"], 1.5)
        finally:
            d.close()

    def test_deep_daemon_reply_is_one_failed_loop_and_the_next_loop_runs(self):
        class Replies:
            """Sends each call to the next daemon in turn."""

            def __init__(self, *paths):
                self.paths = list(paths)

            def call(self, req):
                return al.Client(self.paths.pop(0)).call(req)

        deep = FakeDaemon(b"[" * 200000 + b"]" * 200000 + b"\n")
        good = FakeDaemon(json.dumps(dict(status(), ok=True)).encode() + b"\n")
        try:
            stop, buf = threading.Event(), io.StringIO()
            a = make()
            a.client, a.period = Replies(deep.path, good.path), lambda: 0
            a.step = mock.Mock(side_effect=lambda _: stop.set())
            with contextlib.redirect_stderr(buf):
                al.serve(a, stop)
            a.step.assert_called_once()
            self.assertIn("daemon: malformed reply", buf.getvalue())
        finally:
            deep.close()
            good.close()


class VaultFlipTests(unittest.TestCase):
    def test_bearer_read_in_process_refuses_another_store(self):
        core = types.ModuleType("vault_secrets.core")
        core.get_secret_value = lambda name: " tok \n" if name == "signal-mcp-bearer" else None
        modules = {"vault_secrets": types.ModuleType("vault_secrets"), "vault_secrets.core": core}
        with mock.patch.dict(sys.modules, modules), mock.patch.object(sys, "path", list(sys.path)), \
                mock.patch.dict(os.environ, {}):
            os.environ.pop("NVAULT_CONFIG", None)
            self.assertEqual(al._read_vault_raw(), "tok")
            self.assertEqual(os.environ["NVAULT_CONFIG"], al.VAULT_CONFIG)
            os.environ["NVAULT_CONFIG"] = "/other.json"
            self.assertIsNone(al._read_vault_raw())
            self.assertEqual(os.environ["NVAULT_CONFIG"], "/other.json")
            os.environ["NVAULT_CONFIG"] = al.VAULT_CONFIG
            core.get_secret_value = mock.Mock(side_effect=RuntimeError("boom"))
            self.assertIsNone(al._read_vault_raw())
            with mock.patch.object(al, "_VAULT_READ", mock.Mock(side_effect=TimeoutError("slow"))):
                self.assertIsNone(al.read_bearer())
            with mock.patch.object(al, "_VAULT_READ", mock.Mock(return_value="t")) as bound:
                self.assertEqual(al.read_bearer(), "t")
            bound.assert_called_once_with(0.5)
        self.assertEqual(al.BoundedCall(lambda: 7)(1), 7)
        calls = []
        slow = al.BoundedCall(lambda: (calls.append(1), time.sleep(0.5)))
        with self.assertRaises(TimeoutError):
            slow(0.01)
        with self.assertRaises(TimeoutError):
            slow(0.01)
        self.assertEqual(calls, [1])
        with self.assertRaises(ZeroDivisionError):
            al.BoundedCall(lambda: 1 / 0)(1)

    def test_post_mcp_status_session_and_no_redirect(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.status, resp.headers, resp.read.return_value = 200, {"Mcp-Session-Id": "s9"}, b"{}"
        with mock.patch.object(al, "_OPENER") as opener:
            opener.open.return_value = resp
            self.assertEqual(al.post_mcp({"a": 1}, {"h": "v"}), (200, "s9", "{}"))
            self.assertEqual(opener.open.call_args[0][0].full_url, al.SIGNAL_URL)
            self.assertEqual(opener.open.call_args[1]["timeout"], al.TIMEOUT_S)
            resp.read.assert_called_with(al.REPLY_CAP)
            opener.open.side_effect = urllib.error.HTTPError(al.SIGNAL_URL, 302, "moved", {}, None)
            self.assertEqual(al.post_mcp({}, {}), (302, None, ""))
        self.assertIsNone(al._NoRedirect().redirect_request(None, None, 302, "m", {}, "u"))

    def test_flip_imports_nothing_from_core_policy_or_plugins(self):
        with open(al.__file__) as f:
            imports = [line for line in f if line.startswith(("import ", "from "))]
        for line in imports:
            for word in ("core", "policy", "drift", "history", "mcp", "plugins"):
                self.assertNotIn(word, line)


def expected_edges(prev, s):
    """The edge count from the raw statuses, computed here independently of the module."""
    n = 0
    if s["tripped"] and not prev["tripped"]:
        n += 1
    for name, p in s["plugins"].items():
        if p["state"] == "faulted" and (prev["plugins"].get(name) or {}).get("state") != "faulted":
            n += 1
    state, before = s["budget"]["state"], prev["budget"]["state"]
    if state in ("handed back", "frozen") and state != before:
        n += 1
    return n


def fuzz_status(rng, gap):
    plugins = {name: {"state": rng.choice(["running", "faulted", "off"]),
                      "error": rng.choice([None, "boom", "x" * 150])}
               for name in rng.sample(["a", "b", "c"], rng.randint(0, 3))}
    budget = {"state": rng.choice(["running", "frozen", "handed back", "idle"]), "reason": rng.choice(["", "why"])}
    return {"tripped": rng.random() < 0.4, "plugins": plugins, "budget": budget,
            "clients": {"alerts": {"period_s": 15, "account_id": "a", "group_id": "g", "min_gap_s": gap,
                                   "session": "a@h"}}}


def run_seed(seed):
    rng = random.Random(seed)
    clock = Clock()
    tr = Transport(clock)
    a = al.Alerts(None, tr, lambda: BEARER, clock)
    gap = rng.choice([0, 60, 300])
    prev, expected = None, 0
    for _ in range(100):
        clock.t += rng.choice([0, 1, 7, 45, 300, 900])
        s = fuzz_status(rng, gap)
        if prev is not None:
            expected += expected_edges(prev, s)
        a.step(s)
        prev = s
        tr.fail = 1 if rng.random() < 0.3 else 0
        a.pump()
        assert len(a.queue) <= al.QUEUE_MAX, (seed, "R3")
    tr.fail = 0
    for _ in range(10):
        clock.t += 4000
        a.pump()
    assert a.queue == [], (seed, "drain")
    events = notes = 0
    for args in tr.sends:
        for line in args["body"].split("\n"):
            if line.startswith("("):
                notes += int(line.split()[0][1:])
            else:
                events += 1
    assert events + notes == expected, (seed, "accounting", events, notes, expected)
    assert all(later - earlier >= gap for earlier, later in zip(tr.attempts, tr.attempts[1:])), (seed, "R1")


class FuzzTests(unittest.TestCase):
    def test_300_seeds_by_100_loops(self):
        failing = []
        with contextlib.redirect_stderr(io.StringIO()):
            for seed in range(300):
                try:
                    run_seed(seed)
                except AssertionError as exc:
                    failing.append(str(exc))
        self.assertEqual(failing, [])

class Wire(Transport):
    def __init__(self, sid="sess-1"):
        super().__init__()
        self.payloads, self.sid = [], sid

    def __call__(self, payload, headers):
        self.payloads.append((payload, dict(headers)))
        if payload["method"] == "initialize":
            return 200, self.sid, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})
        return super().__call__(payload, headers)


class Stop:
    """is_set() is False for n calls, then True; wait() records the timeout it was given."""

    def __init__(self, n):
        self.n, self.waits = n, []

    def is_set(self):
        self.n -= 1
        return self.n < 0

    def wait(self, t):
        self.waits.append(t)


class SurvivorTests(unittest.TestCase):
    def test_shipped_constants(self):
        self.assertEqual((al.TIMEOUT_S, al.REPLY_CAP, al.VAULT_READ_BOUND_S), (5.0, 1 << 20, 0.5))
        self.assertEqual((al.DEFAULT_PERIOD_S, al.MIN_PERIOD_S, al.DEFAULT_GAP_S, al.QUEUE_MAX), (15, 5, 300, 20))
        self.assertEqual((al.BACKOFF_START_S, al.BACKOFF_MAX_S, al.TEXT_CAP), (60, 3600, 120))
        self.assertEqual((al.DEFAULT_SOCKET, al.SIGNAL_URL, al.PROTOCOL, al.BEARER_ENTRY, al.VAULT_PATH, al.VAULT_CONFIG),
                         ("/run/boardctl/boardctl.sock", "https://signal.shellware.com/mcp", "2025-06-18",
                          "signal-mcp-bearer", "/opt/node-vault-mcp/services", "/etc/boardctl/vault/config.json"))

    def test_reply_cap_boundary_and_refused_default(self):
        base = {"ok": True, "p": ""}
        for extra, accepted in ((0, True), (1, False)):
            pad = al.REPLY_CAP - len(json.dumps(base)) + extra  # the content, newline excluded, is REPLY_CAP + extra
            d = FakeDaemon(json.dumps(dict(base, p="x" * pad)).encode() + b"\n")
            try:
                if accepted:
                    self.assertEqual(len(al.Client(d.path).call({"op": "status"})["p"]), pad)
                else:
                    with self.assertRaisesRegex(al.ClientError, "reply too long"):
                        al.Client(d.path).call({"op": "status"})
            finally:
                d.close()
        d = FakeDaemon(b'{"ok": false}\n')
        with self.assertRaisesRegex(al.ClientError, "^refused$"):
            al.Client(d.path).call({"op": "status"})
        d.close()

    def test_check_config_shape_and_messages(self):
        good = {"period_s": 5, "min_gap_s": 0, "account_id": "a", "group_id": "g", "session": "s@h"}
        cfg = lambda **kw: al.check_config({"clients": {"alerts": dict(good, **kw)}})  # noqa: E731
        self.assertEqual(cfg(min_gap_s=7, group_id="G")[0], {"period_s": 5, "min_gap_s": 7, "account_id": "a",
                                                             "group_id": "G", "session": "s@h"})
        self.assertEqual(cfg(session="no-at-sign")[1], "session must be name@host")
        self.assertIsNone(cfg(min_gap_s=True)[0])
        self.assertIsNone(al.check_config({"clients": "x"})[0])
        self.assertEqual(cfg(period_s=4)[1], "period_s must be an integer from 5 to 86400")
        self.assertEqual(cfg(period_s=86401)[1], "period_s must be an integer from 5 to 86400")
        self.assertEqual(cfg(period_s=86400)[0]["period_s"], 86400)
        self.assertEqual(cfg(min_gap_s=-1)[1], "min_gap_s must be a non-negative integer")
        self.assertEqual(al.check_config({})[1], "no alerts config object in status clients")
        with contextlib.redirect_stderr(io.StringIO()) as buf:
            make().step({"tripped": False})
        self.assertIn("alerts: config: no alerts config object in status clients; nothing is sent", buf.getvalue())

    def test_edges_none_sections_order_and_text(self):
        none = {"tripped": False, "plugins": None, "budget": None}
        self.assertEqual(al._edges(none, none), [])
        self.assertEqual(al._edges({"plugins": {}, "budget": {}}, {"plugins": None, "budget": {"state": "running"}}), [])
        now = {"tripped": True, "plugins": {"p": {"state": "faulted", "error": "bad"}, "q": {"state": "faulted"}},
               "budget": {"state": "frozen"}}
        self.assertEqual(al._edges(none, now), ["boardctl: over-temperature trip", "boardctl: plugin p faulted: bad",
                                                "boardctl: plugin q faulted: ", "boardctl: power budget frozen: "])

    def test_first_send_gap_and_vault_reads_only_when_due(self):
        c = Clock(); c.t = 50.0  # inside the 300 s gap measured from time zero
        a = make(clock=c)
        a.step(status()); a.step(status(tripped=True)); a.pump()
        self.assertEqual(len(a.transport.sends), 1)
        c, reads = Clock(), []
        a = al.Alerts(None, Transport(c), lambda: reads.append(1) or BEARER, c)
        a.step(status()); a.pump()
        a.step(status(tripped=True)); a.pump()
        a.step(status()); a.step(status(tripped=True)); a.pump()
        self.assertEqual(len(reads), 1)

    def test_empty_bearer_and_config_lost_during_vault_read(self):
        a = make(bearer="")
        a.step(status()); a.step(status(tripped=True)); a.pump()
        self.assertEqual((a.transport.calls, len(a.queue)), ([], 1))
        a = make()
        a.step(status()); a.step(status(tripped=True))
        a.read_bearer = lambda: (a.step(status(cfg=False)), BEARER)[1]
        a.pump()
        self.assertEqual((a.transport.calls, len(a.queue)), ([], 1))

    def test_drop_count_reported_once(self):
        c = Clock(); a = make(clock=c)
        a.step(status()); a.step(status(tripped=True)); a.pump()
        for i in range(21):
            a.step(status(plugins={f"p{i}": {"state": "faulted", "error": "e"}})); a.step(status())
        c.t += 300
        a.pump()
        self.assertTrue(a.transport.sends[1]["body"].endswith("\n(1 older alerts dropped)"))
        a.step(status()); a.step(status(tripped=True))
        c.t += 300
        a.pump()
        self.assertEqual(a.transport.sends[2]["body"], "boardctl: over-temperature trip")

    def test_failed_send_keeps_drops_order_and_trims_mid_send_arrivals(self):
        c, box = Clock(), {}

        class Racing(Transport):
            raced = False

            def __call__(self, payload, headers):
                if payload["method"] == "tools/call" and not self.raced:
                    self.raced = True
                    for i in range(20):
                        box["a"].step(status(plugins={f"n{i}": {"state": "faulted", "error": "e"}}))
                        box["a"].step(status())
                    return 503, None, ""  # the first send fails after 20 events arrived mid-send
                return super().__call__(payload, headers)

        box["a"] = a = make(Racing(c), c)
        a.step(status())
        for i in range(21):
            a.step(status(plugins={f"p{i}": {"state": "faulted", "error": "e"}})); a.step(status())
        a.pump()
        self.assertEqual((a.dropped, a.dropped_total, len(a.queue), a.queue[0]),
                         (21, 21, 20, "boardctl: plugin n0 faulted: e"))

    def test_backoff_runs_from_send_start(self):
        c = Clock(); tr = Transport(c); tr.fail = 1; a = make(tr, c)
        a.step(status()); a.step(status(tripped=True))
        real = tr.__call__

        def slow(payload, headers):
            c.t += 2 if payload["method"] == "tools/call" else 0
            return real(payload, headers)

        a.transport = slow
        a.pump()
        self.assertEqual(a.backoff_until, 1060)

    def test_wire_payloads_headers_and_ids(self):
        cfg = al.check_config(status())[0]
        w = Wire()
        make(w)._deliver(BEARER, cfg, "hello")
        (init, h0), (note, _), (call, h2) = w.payloads
        self.assertEqual(init, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "boardctl-alerts", "version": "1"}}})
        self.assertEqual(note, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(call, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "signal_message_deliver", "arguments": {"account_id": "acct", "group_id": "grp", "body": "hello", "confirmed": True}}})
        self.assertEqual(h0, {"Authorization": "Bearer " + BEARER, "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "X-Isaac-Session": "boardctl@ms02"})
        self.assertEqual(h2["Mcp-Session-Id"], "sess-1")
        n = Wire(sid=None)
        make(n)._deliver(BEARER, cfg, "x")
        self.assertNotIn("Mcp-Session-Id", n.payloads[1][1])

    def test_json_reply_forms_and_refusals(self):
        self.assertEqual(al._json_reply('{"ok": true}'), {"ok": True})
        for bad in ("nope", "[1]", "[" * 200000 + "]" * 200000):
            with self.assertRaisesRegex(al.SendError, "^malformed signal reply$"): al._json_reply(bad)
        err = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -1}})
        with self.assertRaisesRegex(al.SendError, "^signal refused the message$"):
            make(lambda p, h: (200, None, err))._deliver(BEARER, al.check_config(status())[0], "x")

    def test_post_status_codes_and_transport_exceptions(self):
        a = make()
        for code, text in ((403, r"^signal refused the bearer \(HTTP 403\)$"), (300, "^signal HTTP 300$"), (503, "^signal HTTP 503$")):
            a.transport = lambda p, h, code=code: (code, None, "{}")
            with self.assertRaisesRegex(al.AuthError if code == 403 else al.SendError, text): a._post({}, {})
        a.transport = lambda p, h: (200, "sid", "body")
        self.assertEqual(a._post({}, {}), ("sid", "body"))
        a.transport = lambda p, h: 1 / 0
        with self.assertRaisesRegex(al.SendError, r"^signal unreachable \(ZeroDivisionError\)$"): a._post({}, {})

    def test_post_mcp_method_decode_and_no_redirect_opener(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.status, resp.headers, resp.read.return_value = 200, {}, b"ok\xff"
        with mock.patch.object(al, "_OPENER") as opener:
            opener.open.return_value = resp
            self.assertEqual(al.post_mcp({"a": 1}, {}), (200, None, "ok�"))
            self.assertEqual(opener.open.call_args[0][0].get_method(), "POST")
        self.assertTrue(any(isinstance(h, al._NoRedirect) for h in al._OPENER.handlers))

    def test_opener_ignores_proxy_environment(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        code = ("import urllib.request as r, userspace.boardctl.alerts as m; print(sorted(set().union("
                "*(h.proxies for h in m._OPENER.handlers if isinstance(h, r.ProxyHandler)))))")
        proxy = {"http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "all_proxy": "http://127.0.0.1:9"}
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=Env(os.environ, **proxy),
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")

    def test_vault_path_once_appended_failures_and_bounded_daemon(self):
        core = types.ModuleType("vault_secrets.core")
        core.get_secret_value = lambda name: None
        mods = {"vault_secrets": types.ModuleType("vault_secrets"), "vault_secrets.core": core}
        with mock.patch.dict(sys.modules, mods), mock.patch.object(sys, "path", list(sys.path)), mock.patch.dict(os.environ, {}):
            os.environ.pop("NVAULT_CONFIG", None)
            self.assertIsNone(al._read_vault_raw())
            self.assertIsNone(al._read_vault_raw())
            self.assertEqual((sys.path.count(al.VAULT_PATH), sys.path[-1]), (1, al.VAULT_PATH))
            core.get_secret_value = mock.Mock(side_effect=SystemExit(2))
            self.assertIsNone(al._read_vault_raw())
        bounded = al.BoundedCall(lambda: 1)
        self.assertEqual(bounded(1), 1)
        self.assertTrue(bounded.thread.daemon)

    def test_serve_and_send_loop_timing_and_logs(self):
        a = make()
        a.period = lambda: 7
        a.client = mock.Mock()
        a.client.call.return_value = status()
        st = Stop(1)
        al.serve(a, st)
        self.assertEqual((a.client.call.call_args_list, st.waits), ([mock.call({"op": "status"})], [7]))
        for exc, text in ((al.ClientError("down"), "alerts: daemon: down"),
                          (ValueError("odd"), "alerts: bad reply: ValueError: odd")):
            b = make()
            b.period = lambda: 0
            b.client = mock.Mock()
            b.client.call.side_effect = exc
            with contextlib.redirect_stderr(io.StringIO()) as buf:
                al.serve(b, Stop(1))
            self.assertIn(text, buf.getvalue())
        pumps = []

        def pump():
            pumps.append(1)
            if len(pumps) == 1:
                raise ValueError("bad")

        a.pump = pump
        st = Stop(2)
        with contextlib.redirect_stderr(io.StringIO()) as buf:
            al.send_loop(a, st)
        self.assertEqual((len(pumps), st.waits), (2, [1, 1]))
        self.assertIn("alerts: send loop: ValueError: bad", buf.getvalue())

    def test_main_once_and_daemon_paths(self):
        client = mock.Mock(); client.call.return_value = status()
        with mock.patch.object(al, "Client", return_value=client) as cls, mock.patch.object(al.time, "sleep"):
            self.assertEqual(al.main(["--once"]), 0)
            cls.assert_called_once_with("/run/boardctl/boardctl.sock")
            self.assertEqual(client.call.call_args_list, [mock.call({"op": "status"})] * 2)
            client.call.side_effect = al.ClientError("down")
            with contextlib.redirect_stderr(io.StringIO()) as buf:
                self.assertEqual(al.main(["--once"]), 1)
        self.assertIn("alerts: down", buf.getvalue())
        handlers = {}
        with mock.patch.object(al, "Client", return_value=client), mock.patch.object(al, "serve") as serve, \
                mock.patch.object(al, "send_loop") as loop, mock.patch.object(al.threading, "Thread") as thread, \
                mock.patch.object(al.signal, "signal", side_effect=lambda s, h: handlers.__setitem__(s, h)):
            self.assertEqual(al.main([]), 0)
        stop = serve.call_args[0][1]
        self.assertEqual((set(handlers), stop.is_set()), ({al.signal.SIGTERM, al.signal.SIGINT}, False))
        handlers[al.signal.SIGINT](None, None)
        self.assertTrue(stop.is_set())
        self.assertEqual((thread.call_args[1]["target"], thread.call_args[1]["daemon"]), (loop, True))
        thread.return_value.start.assert_called_once_with()


class OnceTests(unittest.TestCase):
    def run_once(self, first, second, bearer=BEARER, tr=None):
        client = mock.Mock()
        client.call.side_effect = [first, second]
        tr = tr or Transport()
        with mock.patch.object(al, "Client", return_value=client), mock.patch.object(al, "post_mcp", tr), \
                mock.patch.object(al, "read_bearer", lambda: bearer), mock.patch.object(al.time, "sleep") as sleep, \
                contextlib.redirect_stderr(io.StringIO()) as buf:
            code = al.main(["--once"])
        return code, tr, sleep, client, buf.getvalue()

    def test_once_exits_zero_with_nothing_queued_and_sends_nothing(self):
        code, tr, _, _, err = self.run_once(status(), status())
        self.assertEqual((code, tr.sends, tr.calls), (0, [], []))
        self.assertIn("alerts: nothing queued", err)

    def test_once_exits_one_when_the_send_fails(self):
        tr = Transport()
        tr.fail = 1
        code, tr, _, _, err = self.run_once(status(), status(tripped=True), tr=tr)
        self.assertEqual((code, tr.sends), (1, []))
        self.assertIn("send failed: signal HTTP 503", err)

    def test_once_exits_one_when_the_bearer_is_missing(self):
        code, tr, _, _, err = self.run_once(status(), status(tripped=True), bearer=None)
        self.assertEqual((code, tr.calls), (1, []))
        self.assertIn("the signal bearer is not in the vault", err)

    def test_once_exits_one_when_auth_stops_the_send(self):
        tr = Transport()
        tr.code = 401
        code, tr, _, _, err = self.run_once(status(), status(tripped=True), tr=tr)
        self.assertEqual((code, tr.sends), (1, []))
        self.assertIn("sends stopped until restart", err)

    def test_once_sends_exactly_one_batch_when_the_second_status_trips(self):
        code, tr, sleep, client, _ = self.run_once(status(), status(tripped=True))
        self.assertEqual((code, sleep.call_args_list, len(client.call.call_args_list)), (0, [mock.call(15)], 2))
        self.assertEqual([args["body"] for args in tr.sends], ["boardctl: over-temperature trip"])

    def test_once_without_config_exits_one_and_sends_nothing(self):
        code, tr, sleep, client, err = self.run_once(status(cfg=False), status(tripped=True, cfg=False))
        self.assertEqual((code, tr.sends, sleep.called, len(client.call.call_args_list)), (1, [], False, 1))
        self.assertIn("nothing is sent", err)

    def test_once_config_lost_on_second_read_exits_one_and_sends_nothing(self):
        code, tr, sleep, client, err = self.run_once(status(), status(tripped=True, cfg=False))
        self.assertEqual((code, tr.calls, tr.sends, sleep.called), (1, [], [], True))
        self.assertIn("no alerts config; nothing is sent", err)

    def test_once_queued_but_held_exits_one(self):
        with mock.patch.object(al.Alerts, "pump", return_value="held"):
            code, tr, _, _, err = self.run_once(status(), status(tripped=True))
        self.assertEqual((code, tr.sends), (1, []))
        self.assertIn("events queued but not sent", err)

    def test_once_sent_batch_exits_zero_and_logs_it(self):
        code, tr, _, _, err = self.run_once(status(), status(tripped=True))
        self.assertEqual(code, 0)
        self.assertIn("alerts: sent a batch", err)


class SectionSchemaTests(unittest.TestCase):
    """The clients.alerts section schema file and this module give the same verdict on every case (spec §4.3)."""

    def setUp(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alerts.schema.json")
        with open(path, encoding="utf-8") as handle:
            self.section = json.load(handle)

    def test_schema_cases_agree_with_this_module(self):
        for case in self.section["cases"]:
            with self.subTest(name=case["name"]):
                config, _problem = al.check_config({"clients": {"alerts": case["value"]}})
                self.assertEqual(config is not None, case["ok"])

    def test_schema_defaults_match_this_module(self):
        fields = self.section["schema"]["fields"]
        self.assertEqual(fields["period_s"]["default"], al.DEFAULT_PERIOD_S)
        self.assertEqual(fields["min_gap_s"]["default"], al.DEFAULT_GAP_S)


if __name__ == "__main__":
    unittest.main()
