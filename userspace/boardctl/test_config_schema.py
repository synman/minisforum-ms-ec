"""Tests for the core config schema (config-ui spec §1.1, §3, §5.1): SCHEMA, CHECKS, faults, the config_schema op, serving."""
import inspect
import json
import os
import shutil
import tempfile
import unittest

from . import api as api_mod
from . import config
from . import schema
from .core import Core
from .config import SCHEMA

GROUPS = {"managed", "budget", "trips", "daemon", "paths", "plugins", "clients"}
KINDS = {"device", "daemon", "display"}


class ConfigSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bc")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plugins = os.path.join(self.tmp, "plugins")
        os.makedirs(self.plugins)

    def _core(self):
        path = os.path.join(self.tmp, "config.json")
        doc = {"plugins_dir": self.plugins, "journal": os.path.join(self.tmp, "journal.jsonl"),
               "socket": os.path.join(self.tmp, "b.sock")}
        with open(path, "w") as handle:
            json.dump(doc, handle)
        return Core(path, root=self.tmp)

    def test_every_default_key_has_a_schema_field(self):
        self.assertEqual(set(config.DEFAULTS), set(SCHEMA["fields"]))
        self.assertEqual(len(SCHEMA["fields"]), 24)

    def test_checks_are_built_from_the_schema(self):
        probes = [None, "x", -1, 1.5, [], {}]
        for key in config.DEFAULTS:
            for value in [config.DEFAULTS[key]] + probes:
                with self.subTest(key=key, value=value):
                    expected = not schema.faults(SCHEMA["fields"][key], value, [key])
                    self.assertEqual(config.CHECKS[key](value), expected)
        self.assertNotIn("lambda v: _is_num", inspect.getsource(config))

    def test_defaults_pass(self):
        self.assertEqual(config.faults({}), [])
        self.assertEqual(config.faults(config.defaults()), [])

    def test_check_texts_unchanged(self):
        texts = {
            "config must be a JSON object": [],
            "unknown key(s): x": {"x": 1},
            "key(s) named like a secret: clients.ui.api_token": {"clients": {"ui": {"api_token": "x"}}},
            "bad value for tick_s": {"tick_s": "1"},
            "tick_s 9 is above the 5 s cap (tick_cap_s): a budget key is put back within one tick": {"tick_s": 9},
        }
        for text, doc in texts.items():
            with self.subTest(text=text):
                with self.assertRaises(config.ConfigError) as ctx:
                    config.check(doc)
                self.assertEqual(str(ctx.exception), text)

    def test_faults_order_and_codes(self):
        found = config.faults({"zz": 1, "tick_s": "1", "trip_clear_ticks": 0})
        self.assertEqual([(f["code"], f["path"]) for f in found],
                         [("unknown_key", ["zz"]), ("type", ["tick_s"]), ("min", ["trip_clear_ticks"])])

    def test_faults_not_object(self):
        found = config.faults([])
        self.assertEqual([(f["code"], f["path"]) for f in found], [("not_object", [])])

    def test_rules_see_defaults(self):
        found = config.faults({"tick_s": 9})
        self.assertEqual([(f["code"], f["path"]) for f in found], [("le", ["tick_s"])])

    def test_secret_paths(self):
        doc = {"clients": {"ui": {"api_token": "x"}}}
        self.assertEqual(config.secret_paths(doc), [["clients", "ui", "api_token"]])
        found = config.faults(doc)
        self.assertIn(["clients", "ui", "api_token"], [f["path"] for f in found if f["code"] == "secret_name"])

    def test_plugin_entry_checked_only_with_sections(self):
        doc = {"plugins": {"ec": {"enabled": "yes"}}}
        self.assertEqual(config.faults(doc, sections=None), [])
        found = config.faults(doc, sections={})
        self.assertEqual([(f["code"], f["path"]) for f in found], [("type", ["plugins", "ec", "enabled"])])

    def test_section_node_applied(self):
        doc = {"clients": {"x": {"n": "a"}}}
        sections = {("clients", "x"): {"section": ["clients", "x"],
                                       "schema": {"type": "object", "fields": {"n": {"type": "number"}}}}}
        found = config.faults(doc, sections=sections)
        self.assertEqual([(f["code"], f["path"]) for f in found], [("type", ["clients", "x", "n"])])

    def test_presentation_matches_census(self):
        for key, field in SCHEMA["fields"].items():
            with self.subTest(key=key):
                self.assertIn("label", field)
                self.assertIn("help", field)
                self.assertIn(field["kind"], KINDS)
                self.assertIn(field["group"], GROUPS)
                if key == "plugins_dir":
                    self.assertNotIn("default", field)
                else:
                    self.assertEqual(field["default"], config.DEFAULTS[key])
                if key in ("socket", "write_group"):
                    self.assertTrue(field["restart"])

    def test_config_schema_op(self):
        core = self._core()
        reply = api_mod.Api(core).reply(json.dumps({"op": "config_schema"}), 1000, 1000)
        self.assertTrue(reply["ok"])
        self.assertEqual(set(reply), {"ok", "core", "plugin_entry", "sections", "skipped", "fault_text", "defaults"})
        json.dumps(reply)

    def test_status_reports_serving(self):
        core = self._core()
        self.assertIsNone(core.status()["serving"])
        sock = os.path.join(self.tmp, "s.sock")
        core.cfg["socket"] = sock
        server = api_mod.serve(core)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(core.status()["serving"], {"socket": sock, "write_group": core.cfg["write_group"]})


if __name__ == "__main__":
    unittest.main()
