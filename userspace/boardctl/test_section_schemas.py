"""Tests for the section schema files (config-ui spec §4): discovery, the six files and their cases, the core op, and the
core's imports. The module tests (test_policy, test_alerts, test_drift, plugins/lanes, plugins/nvbios) read the same files."""
import ast
import json
import os
import shutil
import tempfile
import unittest

from . import config
from . import schema
from .core import Core

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS_DIR = config.DEFAULTS["plugins_dir"]
SECTIONS = {("clients", "policy"), ("clients", "alerts"), ("clients", "drift"), ("clients", "ui"),
            ("plugins", "ecoflow"), ("plugins", "lanes"), ("plugins", "nvbios"), ("plugins", "upsplan")}
CORE_SECTIONS = {("clients", "policy"), ("clients", "alerts"), ("clients", "drift"), ("clients", "ui")}
CORE_FILES = ("policy.schema.json", "alerts.schema.json", "drift.schema.json", "ui.schema.json")
TUI = ["tui_period_s", "tui_temp_warn_c", "tui_temp_hot_c", "tui_bar_warn", "tui_bar_hot", "tui_thermals",
       "tui_sensors", "tui_power", "tui_fans", "tui_gpus", "tui_b70", "tui_board_draw", "tui_readings"]
FILE_KEYS = {"section", "title", "owner", "default", "schema", "cases"}
BANNED = {"policy", "alerts", "drift", "tui", "history", "web", "plugins"}
ALLOWED_NAMES = {"*.schema.json", "config.schema.json"}


def _walk_keys(node):
    """Every dict key at any depth of a JSON value."""
    if isinstance(node, dict):
        for name, value in node.items():
            yield name
            yield from _walk_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_keys(item)


class SectionSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bc")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.empty_plugins = os.path.join(self.tmp, "plugins")
        os.makedirs(self.empty_plugins)

    def _core_dir(self, names):
        """A temp core folder holding a copy of the named core-side schema files."""
        folder = os.path.join(self.tmp, "core")
        os.makedirs(folder, exist_ok=True)
        for name in names:
            shutil.copy(os.path.join(HERE, name), folder)
        return folder

    def _write(self, name, text):
        folder = os.path.join(self.tmp, "core")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
            handle.write(text)
        return folder

    def test_every_section_file_is_found(self):
        found, skipped = config.sections(PLUGINS_DIR)
        self.assertEqual(set(found), SECTIONS)
        self.assertEqual(skipped, {})

    def test_cases_match_the_schema_verdict(self):
        found, _ = config.sections(PLUGINS_DIR)
        for key, section in found.items():
            oks = [case["ok"] for case in section["cases"]]
            self.assertIn(True, oks, key)
            self.assertIn(False, oks, key)
            for case in section["cases"]:
                with self.subTest(section=key, name=case["name"]):
                    self.assertEqual(case["ok"], not schema.faults(section["schema"], case["value"], []))

    def test_defaults_pass_their_schema(self):
        found, _ = config.sections(PLUGINS_DIR)
        for key, section in found.items():
            if section["default"] is not None:
                with self.subTest(section=key):
                    self.assertEqual(schema.faults(section["schema"], section["default"], []), [])

    def test_schema_file_shape(self):
        found, _ = config.sections(PLUGINS_DIR)
        for key, section in found.items():
            with self.subTest(section=key):
                self.assertLessEqual(set(section), FILE_KEYS)
                self.assertIn(section["section"][0], ("clients", "plugins"))
                self.assertEqual(len(section["section"]), 2)
                self.assertIsNone(schema.check_node(section["schema"]))

    def test_ui_file_holds_the_tui_fields(self):
        found, _ = config.sections(PLUGINS_DIR)
        fields = found[("clients", "ui")]["schema"]["fields"]
        self.assertEqual(list(fields), ["hide_fans", "fan_rpm"] + TUI)

    def test_no_field_is_named_like_a_secret(self):
        found, _ = config.sections(PLUGINS_DIR)
        for key, section in found.items():
            for name in _walk_keys(section):
                with self.subTest(section=key, name=name):
                    self.assertEqual(config.secret_names({name: 1}), [])

    def test_broken_files_are_skipped_and_named(self):
        folder = self._core_dir(())
        self._write("a.schema.json", "{")
        self._write("b.schema.json", json.dumps({"section": ["clients", "b"], "title": "B", "default": None}))
        self._write("c.schema.json", json.dumps({"section": ["x"], "title": "C", "default": None,
                                                 "schema": {"type": "object"}}))
        d = {"section": ["clients", "d"], "title": "D", "default": None, "schema": {"type": "object"}}
        self._write("d.schema.json", json.dumps(d))
        self._write("e.schema.json", json.dumps(d))
        self._write("f.schema.json", json.dumps({"section": ["clients", "f"], "title": "F", "default": None,
                                                 "schema": {"type": "nope"}}))
        found, skipped = config.sections(self.empty_plugins, core_dir=folder)
        self.assertEqual(set(found), {("clients", "d")})
        self.assertEqual(skipped, {
            "a.schema.json": "not JSON",
            "b.schema.json": "missing field schema",
            "c.schema.json": "bad section",
            "e.schema.json": "duplicate of d.schema.json",
            "f.schema.json": "bad schema: type must be one of " + ", ".join(schema.TYPES),
        })

    def test_missing_plugins_dir_is_not_an_error(self):
        found, skipped = config.sections("/nonexistent")
        self.assertEqual(set(found), CORE_SECTIONS)
        self.assertEqual(skipped, {})

    def test_removing_a_file_removes_only_its_section(self):
        folder = self._core_dir(tuple(name for name in CORE_FILES if name != "policy.schema.json"))
        found, _ = config.sections(self.empty_plugins, core_dir=folder)
        self.assertEqual(set(found), {("clients", "alerts"), ("clients", "drift"), ("clients", "ui")})
        self.assertEqual(config.faults({"clients": {"policy": {"period_s": "x"}}}, found), [])

    def test_plugin_file_merges_with_enabled(self):
        found, _ = config.sections(PLUGINS_DIR)
        faults = config.faults({"plugins": {"nvbios": {"enabled": "x", "paths": {"nope": "/a"}}}}, found)
        self.assertCountEqual([(f["path"], f["code"]) for f in faults], [
            (["plugins", "nvbios", "enabled"], "type"),
            (["plugins", "nvbios", "paths", "nope"], "extra"),
        ])

    def test_config_schema_op_lists_sections(self):
        path = os.path.join(self.tmp, "config.json")
        doc = {"plugins_dir": PLUGINS_DIR, "journal": os.path.join(self.tmp, "journal.jsonl"),
               "socket": os.path.join(self.tmp, "b.sock")}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        out = Core(path, root=self.tmp).config_schema()
        self.assertEqual([s["section"] for s in out["sections"]], [list(k) for k in sorted(SECTIONS)])
        for section in out["sections"]:
            self.assertNotIn("cases", section)
        self.assertEqual(out["skipped"], {})
        json.dumps(out)

    def test_core_imports_no_module(self):
        for name in ("config.py", "core.py", "api.py", "schema.py"):
            with open(os.path.join(HERE, name), encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                          if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef))
                          and node.body and isinstance(node.body[0], ast.Expr)
                          and isinstance(node.body[0].value, ast.Constant)}
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    tokens = [part for alias in node.names for part in alias.name.split(".")]
                elif isinstance(node, ast.ImportFrom):
                    tokens = (node.module or "").split(".") + [alias.name for alias in node.names]
                else:
                    tokens = []
                if set(tokens) & BANNED:  # a subtest per clean node would be 26,000 reports
                    with self.subTest(file=name, line=node.lineno):
                        self.assertEqual(set(tokens) & BANNED, set())
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                    if "schema.json" in node.value:
                        with self.subTest(file=name, value=node.value):
                            self.assertIn(node.value, ALLOWED_NAMES)


if __name__ == "__main__":
    unittest.main()
