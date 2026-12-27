"""The shared log setup: a live level, quiet ticks, aged journals and no caller text in a line."""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

from userspace.tests.log_checks import Env

from . import core as core_mod
from .test_core import Rig, put
from .web import bridge

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PROGRAMS = ("alerts.py", "cli.py", "core.py", "drift.py", "ecoflow_follow.py", "history.py", "policy.py", "tui.py", "mcp/server.py",
            "web/bridge.py", "../ms_ec_ctl.py")
RUNNING = """
import logging, sys, time
from userspace.boardctl import logs
logs.CHECK_S = 0.02
logs.start("probe", daemon=True)
while True:
    logging.getLogger("boardctl.probe").debug("fine line")
    logging.getLogger("other").info("library line")
    time.sleep(0.02)
"""


class LiveSwitchTests(unittest.TestCase):
    def test_one_file_moves_a_running_daemon_and_removing_it_moves_it_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            switch, out = os.path.join(tmp, "switch"), os.path.join(tmp, "out")
            env = Env(os.environ, BOARDCTL_LOG_SWITCH=switch)
            env.pop("BOARDCTL_LOG_LEVEL", None)
            with open(out, "w") as sink:
                proc = subprocess.Popen([sys.executable, "-c", RUNNING], cwd=REPO, env=env, stderr=sink, stdout=sink)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)

            def text():
                with open(out) as handle:
                    return handle.read()

            def until(ready):
                end = time.monotonic() + 20
                while not ready():
                    self.assertLess(time.monotonic(), end, text()[-500:])
                    time.sleep(0.02)

            until(lambda: "start program=probe" in text())
            self.assertNotIn("fine line", text())
            put(switch, "DEBUG\n")
            until(lambda: "fine line" in text())
            os.remove(switch)
            until(lambda: text().count("log level changed") == 2)
            time.sleep(0.1)
            settled = text().count("fine line")
            time.sleep(0.2)
            self.assertEqual(text().count("fine line"), settled)
            self.assertNotIn("library line", text())

    def test_every_program_starts_logging_in_its_guard_only(self):
        for name in PROGRAMS:
            with self.subTest(program=name), open(os.path.join(HERE, name), encoding="utf-8") as handle:
                before, guard = handle.read().split('if __name__ == "__main__":')
                self.assertIn("logs.start(", guard)
                self.assertNotIn("logs.start(", before)

    def test_every_unit_names_the_same_switch_file(self):
        folder = os.path.join(REPO, "packaging")
        units = sorted(n for n in os.listdir(folder) if n.endswith(".service"))
        self.assertEqual(len(units), 5)
        for name in units:
            with self.subTest(unit=name), open(os.path.join(folder, name), encoding="utf-8") as handle:
                self.assertIn("\nEnvironment=BOARDCTL_LOG_SWITCH=/etc/boardctl/log-switch\n", handle.read())


class CoreLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_a_tick_that_changes_nothing_writes_no_line_at_info(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], targets={"fan/pwm1": 90})
        rig.core.tick()
        with self.assertNoLogs("boardctl", level="INFO"):
            for _ in range(5):
                rig.core.tick()

    def test_a_set_and_its_write_are_debug_and_a_plugin_switch_is_info(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], targets={"fan/pwm1": 90})
        rig.core.tick()
        with self.assertLogs("boardctl.core", level="DEBUG") as logs:
            rig.core.set("fan/pwm1", 120, "test")
            rig.core.tick()
            rig.core.plugin_enable("fan", False, "test")
        levels = {event: r.levelno for r in logs.records for event in re.findall(r"^journal event=(\w+)", r.getMessage())}
        self.assertEqual((levels["set"], levels["write"]), (logging.DEBUG, logging.DEBUG))
        self.assertEqual(levels["plugin"], logging.INFO)

    def test_a_refused_key_cannot_forge_or_flood_a_line(self):
        rig = Rig(self.tmp)
        with self.assertLogs("boardctl.core", level="INFO") as logs, self.assertRaises(core_mod.Refused):
            rig.core.set("fan/x\nforged line" + "y" * 500, 1, "test")
        line = logs.records[-1].getMessage()
        self.assertNotIn("\n", line)
        self.assertLess(len(line), 250)

    def test_the_rotated_journal_is_deleted_by_age_and_looked_at_once_an_hour(self):
        rig = Rig(self.tmp)
        old = rig.doc["journal"] + ".1"
        now = [1000.0]
        rig.core.clock = lambda: now[0]

        def age(days):
            put(old, "{}\n")
            stamp = time.time() - days * 86400
            os.utime(old, (stamp, stamp))

        age(89)
        rig.core.tick()
        self.assertTrue(os.path.exists(old))
        age(91)
        now[0] += 3599
        rig.core.tick()
        self.assertTrue(os.path.exists(old))  # looked at once an hour
        now[0] += 1
        rig.core.tick()
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(rig.doc["journal"]))
        self.assertEqual(core_mod.JOURNAL_KEEP_S, 90 * 86400)


class CallerTextTests(unittest.TestCase):
    def test_a_path_the_bridge_does_not_serve_is_never_logged(self):
        for path in bridge.PATHS:
            self.assertEqual(bridge._known(path), path)
        for path in ("/enroll?t=hidden", "/api?x=hidden", "/history\nforged line"):
            self.assertEqual(bridge._known(path), "other")

    def test_an_api_request_logs_its_result_and_none_of_its_text(self):
        from .api import Api

        with tempfile.TemporaryDirectory() as tmp:
            api = Api(Rig(tmp).core, may_write=lambda uid, gid: True)
            with self.assertLogs("boardctl", level="DEBUG") as logs:
                api.reply(json.dumps({"op": "hidden-op", "key": "hidden-key"}), 1000, 1000)
                api.reply('{"hidden', 1000, 1000)
        self.assertIn("request uid=1000 ok=False", " ".join(r.getMessage() for r in logs.records))
        self.assertNotIn("hidden", " ".join(logs.output))


if __name__ == "__main__":
    unittest.main()
