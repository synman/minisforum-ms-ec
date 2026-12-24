"""Tests for the firmware drift guard: rules D1 to D5, config refusals, a seeded fuzz over the loop, and the flip test."""
import ast
import collections
import json
import os
import random
import re
import shutil
import socketserver
import tempfile
import threading
import time
import unittest

from . import drift
from .drift import REASON_CAP, READ_CAP, Client, ClientError, Feature, Refused
from .seed_parts import in_parts

HERE = os.path.dirname(os.path.abspath(__file__))
EXPECT = "550.54"
REGEX = r"version: (\S+)"
FUZZ_SEEDS, FUZZ_LOOPS = 300, 50
PLUGINS = ("cpu", "ecoflow", "amt")
BANNED = {"core", "policy", "api", "plugins", "config", "budget", "plugin"}
FAILURE_TEXT = {"socket": "injected socket failure", "refused": "injected refusal"}
BRANCHES = ("refused", "socket", "skipped", "off", "unlisted", "mismatch")


class FakeDaemon:
    """A boardctl stand-in on a temp Unix socket. It records every request and answers from its status and refusals."""

    def __init__(self, dir_):
        self.requests, self.refuse_names, self.status = [], set(), {}
        self.path = os.path.join(dir_, "d.sock")
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                daemon.requests.append(req)
                self.wfile.write((json.dumps(daemon.answer(req)) + "\n").encode())

        self.server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def answer(self, req):
        if req["op"] == "status":
            return {"ok": True, **self.status}
        if req["op"] == "plugin" and req["name"] in self.refuse_names:
            return {"ok": False, "error": "refused"}
        return {"ok": True}

    def ops(self, op):
        return [r for r in self.requests if r["op"] == op]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FuzzClient:
    """An in-memory daemon for the fuzz: a status reply, scripted socket failures and refusals, every attempt recorded."""

    def __init__(self):
        self.status, self.fail_on, self.attempts = {}, {}, []

    def call(self, req):
        index = len(self.attempts)
        self.attempts.append(req)
        kind = self.fail_on.get(index)
        if kind == "socket":
            raise ClientError(FAILURE_TEXT["socket"])
        if kind == "refused":
            raise Refused(FAILURE_TEXT["refused"])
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
        with open(path, "w") as handle:
            handle.write(f"version: {value}\n")
        return ("match" if value == EXPECT else "mismatch"), value
    with open(path, "w") as handle:
        handle.write(text)
    return "unreadable", None


def once(key, msg, seen):
    """The log lines a log-once key yields: the message the first time the key is seen while held, nothing after."""
    if key in seen:
        return []
    seen.add(key)
    return [msg]


def oracle_loop(checks, outcomes, listed, malformed, fails, seen, prev):
    """What one loop must do: the plugin requests in order (name, reason), the log lines it must write, and the
    branches it reaches (a set of BRANCHES names). seen and prev carry the log-once memory and the last result per
    check across loops, as the guard does."""
    hits = set()
    if 0 in fails:  # the status read itself failed: the loop ends with a log line
        hits.add(fails[0])
        return [], [f"drift: daemon: {FAILURE_TEXT[fails[0]]}"], hits
    if malformed:
        prev.clear()  # a loop with no valid config forgets every result, as the guard does
        return [], once("config", "drift: config: checks must be a list", seen), hits
    sends, logs, attempt = [], [], 1
    for c in checks:
        outcome, value = outcomes[c["name"]]
        if outcome == "unreadable" and prev.get(c["name"]) != "unreadable":
            logs.append(f"drift: {c['name']} unreadable at {c['path']}")
        prev[c["name"]] = outcome
        if outcome != "mismatch":
            continue
        hits.add("mismatch")
        for p in c["plugins"]:
            if p not in listed:
                hits.add("unlisted")
                logs += once(f"unlisted {p}", f"drift: plugin {p} is not in status; skipped", seen)
                continue
            if listed[p] == "skipped":
                hits.add("skipped")
                logs += once(f"skipped {p}", f"drift: plugin {p} is not loaded (state skipped); spared", seen)
                continue
            if listed[p] == "off":
                hits.add("off")
                continue
            sends.append((p, f"drift: {c['name']} read {value}, recorded {EXPECT}"[:REASON_CAP]))
            kind = fails.get(attempt)
            attempt += 1
            if kind:
                hits.add(kind)
            if kind is None:
                seen.discard(("refused", p))  # D4: a success re-arms this plugin's refusal log
            if kind == "socket":
                logs.append(f"drift: plugin {p} off failed: {FAILURE_TEXT['socket']}")
                return sends, logs, hits
            if kind == "refused":
                logs += once(("refused", p), f"drift: plugin {p} off refused: {FAILURE_TEXT['refused']}", seen)
    return sends, logs, hits


def fuzz_seed(seed, root):
    """Run one seed of FUZZ_LOOPS loops. Returns (problems, hits): problems is empty when every rule held on every
    loop; hits counts the loops that reached each branch."""
    rng = random.Random(seed)
    checks = [
        {"name": f"c{i}", "path": os.path.join(root, f"s{seed}_c{i}"), "regex": REGEX, "expect": EXPECT,
         "plugins": rng.sample(PLUGINS, rng.randint(0, 3))}
        for i in range(rng.randint(1, 3))
    ]
    client = FuzzClient()
    logged = []
    feature = Feature(client, log=logged.append)
    seen, prev, problems, hits = set(), {}, [], collections.Counter()
    for loop in range(FUZZ_LOOPS):
        outcomes = {c["name"]: write_kind(c["path"], rng) for c in checks}
        listed = {p: s for p in PLUGINS if (s := rng.choice(["running", "off", "skipped", None])) is not None}
        malformed = rng.random() < 0.1
        drift_cfg = {"checks": "broken"} if malformed else {"period_s": 60, "checks": checks}
        client.status = {"plugins": {p: {"state": s} for p, s in listed.items()}, "clients": {"drift": drift_cfg}}
        client.attempts = []
        client.fail_on = {i: rng.choice(("socket", "refused")) for i in range(12) if rng.random() < 0.06}
        expected_sends, expected_logs, loop_hits = oracle_loop(checks, outcomes, listed, malformed, client.fail_on,
                                                               seen, prev)
        hits.update(loop_hits)
        logged.clear()
        try:
            feature.step()
        except Exception as exc:  # D4: no socket failure or refusal crashes the loop
            problems.append(f"loop {loop}: step raised {exc!r}")
            break
        plugin_reqs = [a for a in client.attempts if a["op"] == "plugin"]
        if client.attempts[0]["op"] != "status" or sum(a["op"] == "status" for a in client.attempts) != 1:
            problems.append(f"loop {loop}: not exactly one status read first")  # D5
        if any(a.get("enabled") is not False for a in plugin_reqs):
            problems.append(f"loop {loop}: a plugin request did not send enabled false")  # D1
        actual_sends = [(a["name"], a["reason"]) for a in plugin_reqs]
        if actual_sends != expected_sends:  # D2, D3, D4 (a socket failure ends the sends, a refusal does not)
            problems.append(f"loop {loop}: sent {actual_sends}, expected {expected_sends}")
        if logged != expected_logs:  # D3 and D5 log-once, checked on every loop
            problems.append(f"loop {loop}: logged {logged}, expected {expected_logs}")
    return problems, hits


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
            {"op": "plugin", "name": "cpu", "enabled": False, "persist": False, "reason": "drift: c1 read 550.1, recorded 550.54"},
            {"op": "plugin", "name": "amt", "enabled": False, "persist": False, "reason": "drift: c1 read 550.1, recorded 550.54"},
        ])

    def test_d2_already_off_plugin_is_left_alone(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "off", "amt": "running"}, [self.check("c1", path, ["cpu", "amt"])])
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["amt"])

    def test_d2_skipped_plugin_listed_first_is_spared_and_logged_once(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "skipped", "amt": "running"}, [self.check("c1", path, ["cpu", "amt"])])
        self.feature.step()
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["amt", "amt"])
        self.assertEqual(sum("not loaded" in line for line in self.logs), 1)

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

    def test_a_check_removed_from_config_forgets_its_result(self):
        c1 = self.write("c1", f"version: {EXPECT}\n")
        missing = os.path.join(self.dir, "c2-missing")
        self.set_status({"cpu": "running"}, [self.check("c1", c1, ["cpu"]), self.check("c2", missing, ["cpu"])])
        self.feature.step()
        self.assertEqual(self.feature.last, {"c1": "match", "c2": "unreadable"})
        self.set_status({"cpu": "running"}, [self.check("c1", c1, ["cpu"])])
        self.feature.step()
        self.assertEqual(self.feature.last, {"c1": "match"})  # c2 was removed, so its result is pruned
        self.set_status({"cpu": "running"}, [self.check("c1", c1, ["cpu"]), self.check("c2", missing, ["cpu"])])
        self.logs.clear()
        self.feature.step()  # re-added: its first result is recorded and logged, not compared with the stale one
        self.assertEqual(self.feature.last["c2"], "unreadable")
        self.assertEqual(sum("c2 unreadable" in line for line in self.logs), 1)

    def test_a_repeated_check_name_is_a_config_error_and_no_unreadable_spam(self):
        match = self.write("ok", f"version: {EXPECT}\n")
        missing = os.path.join(self.dir, "missing")
        self.set_status({"cpu": "running"}, [self.check("c", missing, ["cpu"]), self.check("c", match, ["cpu"])])
        for _ in range(3):
            self.feature.step()
        self.assertEqual(len(self.logs), 1)  # one config line, and no unreadable line on any loop
        self.assertIn("appears twice", self.logs[0])
        self.assertEqual(self.daemon.ops("plugin"), [])

    def test_a_loop_without_a_valid_config_forgets_every_result(self):
        missing = os.path.join(self.dir, "c2-missing")
        self.set_status({"cpu": "running"}, [self.check("c2", missing, ["cpu"])])
        self.feature.step()
        self.daemon.status = {"plugins": {"cpu": {"state": "running"}}, "clients": {}}
        self.feature.step()
        self.assertEqual(self.feature.last, {})
        self.set_status({"cpu": "running"}, [self.check("c2", missing, ["cpu"])])
        self.logs.clear()
        self.feature.step()  # treated as new, so it logs unreadable again
        self.assertEqual(sum("c2 unreadable" in line for line in self.logs), 1)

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

    def test_d4_refused_op_does_not_stop_other_plugins_or_checks(self):
        first = self.write("a", "version: 550.1\n")
        second = self.write("b", "version: 550.1\n")
        self.set_status({"cpu": "running", "amt": "running", "ecoflow": "running"},
                        [self.check("c1", first, ["cpu", "ecoflow"]), self.check("c2", second, ["amt"])])
        self.daemon.refuse_names = {"cpu"}
        self.feature.step()
        self.assertEqual([r["name"] for r in self.daemon.ops("plugin")], ["cpu", "ecoflow", "amt"])
        self.assertEqual(sum("off refused" in line for line in self.logs), 1)
        self.assertEqual(sum("off failed" in line for line in self.logs), 0)

    def test_d4_the_same_refusal_over_five_loops_logs_once(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"])])
        self.daemon.refuse_names = {"cpu"}
        for _ in range(5):
            self.feature.step()
        self.assertEqual(len(self.daemon.ops("plugin")), 5)
        self.assertEqual(sum("off refused" in line for line in self.logs), 1)

    def test_d4_a_refusal_logs_again_after_that_plugin_recovers(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, ["cpu"])])
        self.daemon.refuse_names = {"cpu"}
        self.feature.step()
        self.feature.step()
        self.assertEqual(sum("off refused" in line for line in self.logs), 1)
        self.daemon.refuse_names = set()
        self.feature.step()  # the op succeeds and re-arms the refusal log
        self.daemon.refuse_names = {"cpu"}
        self.feature.step()
        self.assertEqual(sum("off refused" in line for line in self.logs), 2)

    def test_d4_problem_log_set_is_capped_at_256_with_oldest_dropped(self):
        path = self.write("m", "version: 550.1\n")
        self.set_status({"cpu": "running"}, [self.check("c1", path, [f"ghost{i}" for i in range(300)])])
        self.feature.step()
        self.assertEqual(sum("is not in status" in line for line in self.logs), 300)
        self.assertEqual(len(self.feature.logged), drift.LOG_CAP)
        self.assertNotIn("unlisted ghost0", self.feature.logged)  # the oldest key was dropped
        self.assertIn("unlisted ghost299", self.feature.logged)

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

    def test_a_regex_the_engine_cannot_build_is_a_config_error_and_does_nothing(self):
        path = self.write("m", "version: 550.1\n")
        cases = [("a{99999999999}", OverflowError), ("(", re.error), ("a{2,1}", re.error),
                 ("(?u)(?a)x", ValueError), ("(?a)(?u)(x)", ValueError),
                 ("(" * 1000 + ")" * 1000, (RecursionError, re.error))]  # the compile catch's types, each with an input
        for pattern, exc_types in cases:
            with self.subTest(pattern=pattern[:12]):
                with self.assertRaises(exc_types):  # 1000 nested parens: RecursionError on 3.12, version-dependent
                    re.compile(pattern)
                self.logs.clear()
                self.daemon.requests.clear()
                self.feature = Feature(Client(self.daemon.path), log=self.logs.append)
                self.daemon.status = {"plugins": {"cpu": {"state": "running"}}, "clients": {"drift": {
                    "checks": [self.check("c1", path, ["cpu"]) | {"regex": pattern}]}}}
                self.assertEqual(self.feature.step(), drift.DEFAULT_PERIOD_S)
                self.assertEqual(self.daemon.ops("plugin"), [])
                self.assertEqual(len(self.logs), 1)
                self.assertIn("regex does not compile", self.logs[0])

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
        self.assertEqual(drift.parse_config({"period_s": 86400, "checks": []}), (86400, []))
        with self.assertRaisesRegex(drift.ConfigError, r"^period_s must be an integer from 10 to 86400$"):
            drift.parse_config({"period_s": 86401, "checks": []})

    @in_parts(FUZZ_SEEDS, 4)
    def test_fuzz_300_seeds_by_50_loops_has_zero_failing_seeds_and_every_branch_is_hit(self, seeds):
        failing, hits = [], collections.Counter()
        for seed in seeds:
            problems, seed_hits = fuzz_seed(seed, self.dir)
            hits.update(seed_hits)
            if problems:
                failing.append((seed, problems[0]))
        print(f"\nfuzz branch counters ({len(seeds)} seeds x {FUZZ_LOOPS} loops, loops reaching each branch): "
              + ", ".join(f"{name}={hits[name]}" for name in BRANCHES), flush=True)
        self.assertEqual(failing, [])
        for name in BRANCHES:
            self.assertGreater(hits[name], 0, f"the fuzz never reached the {name} branch")

    def test_flip_drift_imports_no_core_policy_api_or_plugins_and_the_check_catches_a_plant(self):
        with open(os.path.join(HERE, "drift.py")) as handle:
            source = handle.read()
        leaked = {n for n in imported_names(source) for part in n.split(".") if part in BANNED}
        self.assertEqual(leaked, set())
        planted = source + "\nfrom . import core\n"
        self.assertTrue(any(part in BANNED for n in imported_names(planted) for part in n.split(".")))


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
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaisesRegex(drift.ClientError, "reply too long"):
            drift.Client(path).call({"op": "status"})

    def test_a_deeply_nested_reply_is_malformed_and_step_returns(self):
        tmp = tempfile.mkdtemp(prefix="drift-nest")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")

        class Nested(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(b"[" * 200000 + b"]" * 200000 + b"\n")

        server = socketserver.ThreadingUnixStreamServer(path, Nested)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        logs = []
        feature = Feature(Client(path), log=logs.append)
        self.assertEqual(feature.step(), drift.DEFAULT_PERIOD_S)  # D4: the loop ends, the process does not
        self.assertEqual(logs, ["drift: daemon: malformed reply"])

    def serve_raw(self, reply):
        tmp = tempfile.mkdtemp(prefix="drift-reply")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")

        class Fixed(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(reply)

        server = socketserver.ThreadingUnixStreamServer(path, Fixed)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return path

    def test_only_a_true_ok_is_success(self):
        self.assertEqual(drift.Client(self.serve_raw(b'{"ok": true}\n')).call({"op": "status"})["ok"], True)
        for reply in (b'{"ok": "false", "error": "x"}\n', b'{"ok": 1}\n'):
            with self.subTest(reply=reply):
                with self.assertRaises(drift.Refused):
                    drift.Client(self.serve_raw(reply)).call({"op": "status"})


class SectionSchemaTests(unittest.TestCase):
    """The clients.drift section schema file and this module give the same verdict on every case (spec §4.3)."""

    def setUp(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "drift.schema.json")
        with open(path, encoding="utf-8") as handle:
            self.section = json.load(handle)

    def test_schema_cases_agree_with_this_module(self):
        for case in self.section["cases"]:
            with self.subTest(name=case["name"]):
                try:
                    drift.parse_config(case["value"])
                    ok = True
                except drift.ConfigError:
                    ok = False
                self.assertEqual(ok, case["ok"])

    def test_schema_defaults_match_this_module(self):
        self.assertEqual(self.section["schema"]["fields"]["period_s"]["default"], drift.DEFAULT_PERIOD_S)


if __name__ == "__main__":
    unittest.main()
