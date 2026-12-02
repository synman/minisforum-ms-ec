"""Tests for the firmware drift guard: rules D1 to D5, config refusals, a seeded fuzz over the loop, and the flip test."""
import ast
import json
import os
import random
import shutil
import socketserver
import tempfile
import threading
import time
import unittest

from . import drift
from .drift import REASON_CAP, READ_CAP, Client, ClientError, Feature

HERE = os.path.dirname(os.path.abspath(__file__))
EXPECT = "550.54"
REGEX = r"version: (\S+)"
FUZZ_SEEDS, FUZZ_LOOPS = 300, 50
PLUGINS = ("cpu", "ecoflow", "amt")
BANNED = {"core", "policy", "api", "plugins", "config", "budget", "plugin"}


class FakeDaemon:
    """A boardctl stand-in on a temp Unix socket. It records every request and answers from its status and refusals."""

    def __init__(self, dir_):
        self.requests, self.refuse_plugins, self.status = [], False, {}
        self.path = os.path.join(dir_, "d.sock")
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                daemon.requests.append(req)
                self.wfile.write((json.dumps(daemon.answer(req)) + "\n").encode())

        self.server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, req):
        if req["op"] == "status":
            return {"ok": True, **self.status}
        if req["op"] == "plugin" and self.refuse_plugins:
            return {"ok": False, "error": "refused"}
        return {"ok": True}

    def ops(self, op):
        return [r for r in self.requests if r["op"] == op]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FuzzClient:
    """An in-memory daemon for the fuzz: a status reply, scripted socket failures, every attempt recorded."""

    def __init__(self):
        self.status, self.fail_on, self.attempts, self.failed_at = {}, set(), [], None

    def call(self, req):
        index = len(self.attempts)
        self.attempts.append(req)
        if index in self.fail_on:
            self.failed_at = index
            raise ClientError("injected socket failure")
        if req["op"] == "status":
            return {"ok": True, **self.status}
        return {"ok": True}


def imported_names(source):
    """Every module name a source file imports, relative dots included, with the names of from-imports."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {(node.module or "")} | {alias.name for alias in node.names}
    return names


def write_kind(path, rng):
    """Write one of six file states and return the outcome a correct guard must reach: (result, value)."""
    if os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)
    kind = rng.choice(("value_ok", "value_bad", "garbage", "missing", "oversize", "dir"))
    if kind == "missing":
        return "unreadable", None
    if kind == "dir":
        os.makedirs(path)
        return "unreadable", None
    if kind == "garbage":
        text = "nothing here\n"
    elif kind == "oversize":
        text = "a" * READ_CAP + "version: " + EXPECT + "\n"  # the match starts past the read cap
    else:
        value = EXPECT if kind == "value_ok" else rng.choice(["550.1", "x", "9" * 40])
        text = f"version: {value}\n"
        with open(path, "w") as handle:
            handle.write(text)
        return ("match" if value == EXPECT else "mismatch"), value
    with open(path, "w") as handle:
        handle.write(text)
    return "unreadable", None


def fuzz_seed(seed, root):
    """Run one seed of FUZZ_LOOPS loops. Returns a list of problems; empty means every rule held on every loop."""
    rng = random.Random(seed)
    checks = [
        {"name": f"c{i}", "path": os.path.join(root, f"s{seed}_c{i}"), "regex": REGEX, "expect": EXPECT,
         "plugins": rng.sample(PLUGINS, rng.randint(0, 3))}
        for i in range(rng.randint(1, 3))
    ]
    client = FuzzClient()
    feature = Feature(client, log=lambda msg: None)
    problems = []
    for loop in range(FUZZ_LOOPS):
        outcomes = {c["name"]: write_kind(c["path"], rng) for c in checks}
        listed = {p: s for p in PLUGINS if (s := rng.choice(["running", "off", "skipped", None])) is not None}
        malformed = rng.random() < 0.1
        drift_cfg = {"checks": "broken"} if malformed else {"period_s": 60, "checks": checks}
        client.status = {"plugins": {p: {"state": s} for p, s in listed.items()}, "clients": {"drift": drift_cfg}}
        client.attempts, client.failed_at = [], None
        client.fail_on = {i for i in range(10) if rng.random() < 0.05}
        expected = []
        if not malformed:
            for c in checks:
                outcome, value = outcomes[c["name"]]
                if outcome != "mismatch":
                    continue
                for p in c["plugins"]:
                    if p in listed and listed[p] != "off":
                        expected.append((p, f"drift: {c['name']} read {value}, recorded {EXPECT}"[:REASON_CAP]))
        try:
            feature.step()
        except Exception as exc:  # D4: a socket failure or a bad reply never crashes the loop
            problems.append(f"loop {loop}: step raised {exc!r}")
            break
        attempts = client.attempts
        plugin_reqs = [a for a in attempts if a["op"] == "plugin"]
        actual = [(a["name"], a["reason"]) for a in plugin_reqs]
        if attempts[0]["op"] != "status" or sum(a["op"] == "status" for a in attempts) != 1:  # D5
            problems.append(f"loop {loop}: not exactly one status read first")
        if any(a.get("enabled") is not False for a in plugin_reqs):  # D1
            problems.append(f"loop {loop}: a plugin request did not send enabled false")
        if client.failed_at is None:
            if actual != expected:  # D2, D3
                problems.append(f"loop {loop}: sent {actual}, expected {expected}")
        elif client.failed_at != len(attempts) - 1 or actual != expected[:len(actual)]:  # D4
            problems.append(f"loop {loop}: after a socket failure sent {actual}, expected prefix of {expected}")
    return problems


class DriftTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.daemon = FakeDaemon(self.dir)
        self.addCleanup(self.daemon.close)
        self.logs = []
        self.feature = Feature(Client(self.daemon.path), log=self.logs.append)

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    @staticmethod
    def check(name, path, plugins, expect=EXPECT):
        return {"name": name, "path": path, "regex": REGEX, "expect": expect, "plugins": plugins}

    def set_status(self, plugins, checks, period=60):
        self.daemon.status = {"plugins": {n: {"state": s} for n, s in plugins.items()},
                              "clients": {"drift": {"period_s": period, "checks": checks}}}

    def test_d1_never_sends_enabled_true(self):
        mismatch = self.write("m", "version: 550.1\n")
        match = self.write("ok", f"version: {EXPECT}\n")
        self.set_status({"cpu": "off", "amt": "running", "ecoflow": "off"},
                        [self.check("c1", mismatch, ["cpu", "amt"]), self.check("c2", match, ["ecoflow"])])
        self.feature.step()
        self.write("m", f"version: {EXPECT}\n")
        self.feature.step()
        self.assertEqual(len(self.daemon.ops("plugin")), 1)
        self.assertTrue(all(r["enabled"] is False for r in self.daemon.requests if r["op"] == "plugin"))

    def test_d2_mismatch_turns_off_exactly_the_named_running_plugins(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "running", "amt": "running", "ecoflow": "running"},
                        [self.check("c1", path, ["cpu", "amt"])])
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [
            {"op": "plugin", "name": "cpu", "enabled": False, "reason": "drift: c1 read 550.1, recorded 550.54"},
            {"op": "plugin", "name": "amt", "enabled": False, "reason": "drift: c1 read 550.1, recorded 550.54"},
        ])

    def test_d2_already_off_plugin_is_left_alone(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "off", "amt": "running"}, [self.check("c1", path, ["cpu", "amt"])])
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["amt"])

    def test_d2_reason_is_cut_to_200_characters(self):
        path = self.write("m", "version: " + "9" * 300 + "\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"])])
        self.feature.step()
        reason = self.daemon.ops("plugin")[0]["reason"]
        self.assertEqual(len(reason), REASON_CAP)
        self.assertEqual(reason, (f"drift: c1 read {'9' * 300}, recorded {EXPECT}")[:REASON_CAP])

    def test_d3_match_and_unreadable_send_nothing_and_unreadable_logs_once_per_change(self):
        match = self.write("ok", f"version: {EXPECT}\n")
        missing = os.path.join(self.dir, "missing")
        self.set_status({"cpu": "running"}, [self.check("c1", match, ["cpu"]), self.check("c2", missing, ["cpu"])])
        self.feature.step()
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(sum("unreadable" in line for line in self.logs), 1)
        self.write("missing", f"version: {EXPECT}\n")
        self.feature.step()
        os.remove(missing)
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(sum("unreadable" in line for line in self.logs), 2)

    def test_value_and_expect_are_compared_after_strip(self):
        padded = self.write("p", "version: 550.54   \n")
        plain = self.write("q", "version: 550.54\n")
        self.set_status({"cpu": "running"}, [
            self.check("c1", padded, ["cpu"]) | {"regex": r"version: (.+)"},
            self.check("c2", plain, ["cpu"], expect=" 550.54 "),
        ])
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])

    def test_d3_optional_group_that_did_not_participate_is_unreadable(self):
        path = self.write("m", "version\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"]) | {"regex": r"version(?: (\S+))?"}])
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(sum("unreadable" in line for line in self.logs), 1)

    def test_d4_socket_failure_ends_the_loop_and_the_next_loop_retries(self):
        path = self.write("m", "version: 550.1\n")
        self.feature.client = Client(os.path.join(self.dir, "no-daemon.sock"))
        self.assertEqual(self.feature.step(), drift.DEFAULT_PERIOD_S)
        self.assertTrue(any("unreachable" in line for line in self.logs))
        self.feature.client = Client(self.daemon.path)
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"])])
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["cpu"])

    def test_d4_ok_false_reply_ends_the_loop_and_the_process_keeps_going(self):
        first = self.write("a", "version: 550.1\n")
        second = self.write("b", "version: 550.1\n")
        self.set_status({"cpu": "running", "amt": "running"},
                        [self.check("c1", first, ["cpu"]), self.check("c2", second, ["amt"])])
        self.daemon.refuse_plugins = True
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["cpu"])
        self.assertTrue(any("off failed" in line for line in self.logs))
        self.daemon.refuse_plugins = False
        self.daemon.requests.clear()
        self.feature.step()
        self.assertEqual(sum(r["op"] == "status" for r in self.daemon.requests), 1)
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["cpu", "amt"])

    def test_d5_one_status_read_and_unlisted_plugin_skipped_and_logged_once(self):
        a = self.write("a", "version: 550.1\n")
        b = self.write("b", "version: 550.1\n")
        self.set_status({"cpu": "running"}, [self.check("c1", a, ["cpu", "ghost"]), self.check("c2", b, ["ghost"])])
        self.feature.step()
        self.feature.step()
        self.assertEqual(sum(r["op"] == "status" for r in self.daemon.requests), 2)
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["cpu", "cpu"])
        self.assertEqual(sum("ghost" in line for line in self.logs), 1)

    def test_malformed_config_does_nothing_and_logs_each_problem_once(self):
        path = self.write("m", "version: 550.1\n")
        self.daemon.status = {"plugins": {"cpu": {"state": "running"}}, "clients": {"drift": {"checks": "x"}}}
        self.feature.step()
        self.feature.step()
        self.daemon.status["clients"]["drift"] = {"period_s": 3, "checks": [self.check("c1", path, ["cpu"])]}
        self.feature.step()
        self.daemon.status["clients"]["drift"] = {"checks": [self.check("c1", path, ["cpu"], expect=EXPECT)
                                                              | {"regex": "(a)(b)"}]}
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(len(self.logs), 3)

    def test_regex_with_two_groups_is_refused_and_sends_nothing(self):
        path = self.write("m", "version: 550.1\n")
        self.daemon.status = {"plugins": {"cpu": {"state": "running"}}, "clients": {"drift": {
            "checks": [self.check("c1", path, ["cpu"]) | {"regex": r"(version): (\S+)"}]}}}
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(len(self.logs), 1)
        self.assertIn("exactly one group", self.logs[0])

    def test_read_is_bounded_to_64_KiB(self):
        path = self.write("m", "a" * READ_CAP + "version: 550.1\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"])])
        self.feature.step()
        self.assertEqual(self.daemon.ops("plugin"), [])
        self.assertEqual(sum("unreadable" in line for line in self.logs), 1)

    def test_period_defaults_to_60_and_refuses_below_10(self):
        self.assertEqual(drift.parse_config({"checks": []}), (60, []))
        self.assertEqual(drift.parse_config({"period_s": 10, "checks": []}), (10, []))
        with self.assertRaises(drift.ConfigError):
            drift.parse_config({"period_s": 9.5, "checks": []})

    def test_fuzz_300_seeds_by_50_loops_has_zero_failing_seeds(self):
        failing = []
        for seed in range(FUZZ_SEEDS):
            problems = fuzz_seed(seed, self.dir)
            if problems:
                failing.append((seed, problems[0]))
        self.assertEqual(failing, [])

    def test_flip_drift_imports_no_core_policy_api_or_plugins_and_the_check_catches_a_plant(self):
        with open(os.path.join(HERE, "drift.py")) as handle:
            source = handle.read()
        leaked = {n for n in imported_names(source) for part in n.split(".") if part in BANNED}
        self.assertEqual(leaked, set())
        planted = source + "\nfrom . import core\n"
        self.assertTrue(any(part in BANNED for n in imported_names(planted) for part in n.split(".")))


if __name__ == "__main__":
    unittest.main()


class BoundedReadTests(unittest.TestCase):
    def test_a_fifo_at_the_path_reads_unreadable_at_once(self):
        tmp = tempfile.mkdtemp(prefix="drift-fifo")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "fifo")
        os.mkfifo(path)
        start = time.monotonic()
        self.assertIsNone(drift.read_value({"path": path, "regex": "(x)"}))
        self.assertLess(time.monotonic() - start, 1.0)

    def test_a_reply_line_over_the_cap_is_refused(self):
        tmp = tempfile.mkdtemp(prefix="drift-long")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")

        class Long(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(b"x" * (drift.REPLY_CAP + 10))

        server = socketserver.ThreadingUnixStreamServer(path, Long)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaisesRegex(drift.ClientError, "reply too long"):
            drift.Client(path).call({"op": "status"})
