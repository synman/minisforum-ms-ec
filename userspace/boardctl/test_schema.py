"""Tests for schema.py: the node format of config-ui spec §2 (every code, the §2.5 worked examples, the leaf rules)."""
import ast
import os
import unittest

from . import schema

INF = float("inf")
CURVE = {"type": "object", "required": ["input", "points"], "extra": "refuse", "fields": {
    "input": {"type": "string", "format": "key", "label": "Input reading", "suggest": "readings"},
    "points": {"type": "list", "min_items": 2, "max_items": 16, "rising_by": 0, "control": "curve_points",
               "label": "Points", "items": {"type": "tuple", "items": [{"type": "number", "finite": True},
                                                                       {"type": "integer"}]}},
    "hysteresis": {"type": "number", "min": 0, "finite": True, "label": "Hysteresis", "default": 0},
    "hold_s": {"type": "number", "min": 0, "max": 3600, "label": "Hold before lowering", "unit": "s", "default": 0}}}

# (node, value, expected faults as (path, code)) for every row of §2 test_each_code
EACH_CODE = [
    ({"type": "number"}, True, [([], "type")]),
    ({"type": "integer"}, 1.0, [([], "type")]),
    ({"type": "string"}, 1, [([], "type")]),
    ({"type": "boolean"}, 0, [([], "type")]),
    ({"type": "object"}, [], [([], "type")]),
    ({"type": "list", "items": {"type": "string"}}, {}, [([], "type")]),
    ({"type": "tuple", "items": [{"type": "number"}, {"type": "integer"}]}, [1], [([], "type")]),
    ({"type": "number", "min": 1}, 0, [([], "min")]),
    ({"type": "number", "max": 1}, 2, [([], "max")]),
    ({"type": "number", "xmin": 0}, 0, [([], "xmin")]),
    ({"type": "number", "finite": True}, INF, [([], "finite")]),
    ({"type": "string", "min_len": 1}, "", [([], "min_len")]),
    ({"type": "string", "pattern": "[a-z]+@[a-z]+"}, "a@", [([], "pattern")]),
    ({"type": "string", "format": "key"}, "pwm1", [([], "format")]),
    ({"type": "string", "format": "abs_path"}, "x/y", [([], "format")]),
    ({"type": "string", "format": "lane_host"}, "10.0.0.5", [([], "format")]),
    ({"type": "string", "format": "lane_host"}, "localhost", []),
    ({"type": "string", "format": "lane_host"}, "127.0.0.1", []),
    ({"type": "string", "format": "lane_host"}, "172.30.88.20", []),
    ({"type": "string", "format": "regex_one_group"}, "(a)(b)", [([], "format")]),
    ({"type": "string", "format": "regex_one_group"}, "(", [([], "format")]),
    ({"type": "string", "format": "regex_one_group"}, "a", [([], "format")]),
    ({"type": "string", "format": "regex_one_group"}, "v(\\d+)", []),
    ({"type": "object", "required": ["a"], "fields": {"a": {"type": "number"}}}, {}, [(["a"], "required")]),
    ({"type": "object", "fields": {}}, {"b": 1}, [(["b"], "extra")]),
    ({"type": "object", "extra": "keep", "fields": {}}, {"b": 1}, []),
    ({"type": "list", "min_items": 2, "items": {"type": "number"}}, [1], [([], "min_items")]),
    ({"type": "list", "max_items": 1, "items": {"type": "number"}}, [1, 2], [([], "max_items")]),
    ({"type": "list", "unique_by": "name", "items": {"type": "object", "extra": "keep", "fields": {}}},
     [{"name": "a"}, {"name": "a"}], [([1], "unique")]),
    ({"type": "list", "rising_by": 0, "items": {"type": "tuple", "items": [{"type": "number"}, {"type": "number"}]}},
     [[2, 0], [1, 0]], [([1], "rising")]),
    ({"type": "any_of", "options": [{"type": "integer"}, {"type": "string"}]}, 1.5, [([], "no_option")]),
    ({"type": "any_of", "options": [{"type": "integer"}, {"type": "string"}]}, 1, []),
    ({"type": "any_of", "options": [{"type": "integer"}, {"type": "string"}]}, "a", []),
    ({"type": "map", "values": {"type": "number"}, "max_json_chars": 5}, {"abc": 1}, [([], "too_long")]),
    ({"type": "map", "keys": {"type": "string", "min_len": 1}, "values": {"type": "number"}}, {"": 1},
     [([""], "min_len")]),
    ({"type": "object", "fields": {"a": {"type": "number"}, "b": {"type": "number"}},
      "rules": [{"rule": "le", "a": "a", "b": "b"}]}, {"a": 2, "b": 1}, [(["a"], "le")]),
    ({"type": "object", "fields": {"a": {"type": "number"}, "b": {"type": "number"}},
      "rules": [{"rule": "le", "a": "a", "b": "b"}]}, {"a": "x", "b": 1}, [(["a"], "type")]),
    ({"type": "object", "fields": {"a": {"type": "number"}, "b": {"type": "number"}},
      "rules": [{"rule": "le", "a": "a", "b": "b"}]}, {"a": 2}, []),
    ({"type": "object", "fields": {"p": {"type": "string"}, "m": {"type": "map", "values": {"type": "json"}}},
      "rules": [{"rule": "key_of", "field": "p", "map": "m"}]}, {"p": "x", "m": {"y": 1}}, [(["p"], "key_of")]),
    ({"type": "number", "null_ok": True}, None, []),
    ({"type": "json"}, {"a": [1, "x", None]}, []),
]


def codes(faults):
    return [(f["path"], f["code"]) for f in faults]


class SchemaTests(unittest.TestCase):
    def test_each_code(self):
        for node, value, expected in EACH_CODE:
            with self.subTest(node=node, value=value):
                self.assertEqual(codes(schema.faults(node, value)), expected)

    def test_worked_examples(self):
        rows = [
            ({"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]]}, []),
            ({"input": "temp", "points": [[45, 77], [60, 128]]}, [(["input"], "format")]),
            ({"input": "ec/temp_cpu", "points": [[45, 77]]}, [(["points"], "min_items")]),
            ({"input": "ec/temp_cpu", "points": [[60, 77], [45, 128]]}, [(["points", 1], "rising")]),
            ({"input": "ec/temp_cpu", "points": [[45, 77.5], [60, 128]]}, [(["points", 0, 1], "type")]),
            ({"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "note": 1}, [(["note"], "extra")]),
            ({"points": [[45, 77], [60, 128]]}, [(["input"], "required")]),
        ]
        for value, expected in rows:
            with self.subTest(value=value):
                self.assertEqual(codes(schema.faults(CURVE, value)), expected)
        lane = {"type": "any_of", "options": [
            {"type": "integer", "min": 1, "max": 65535},
            {"type": "object", "required": ["host", "port"], "extra": "refuse", "fields": {
                "host": {"type": "string", "format": "lane_host"},
                "port": {"type": "integer", "min": 1, "max": 65535}}}]}
        self.assertEqual(schema.faults(lane, 8080), [])
        self.assertEqual(schema.faults(lane, {"host": "172.30.88.20", "port": 8080}), [])
        self.assertEqual(codes(schema.faults(lane, {"host": "10.0.0.5", "port": 8080})), [([], "no_option")])

    def test_message_text(self):
        node = {"type": "number"}
        faults = schema.faults(node, "x", ["clients", "policy", "period_s"])
        self.assertEqual(faults[0]["message"], "clients › policy › period_s: must be a number")
        self.assertEqual(schema.faults(node, "x", ())[0]["message"], "must be a number")

    def test_all_faults_are_collected(self):
        node = {"type": "object", "fields": {"a": {"type": "number"}, "b": {"type": "string"}}}
        self.assertEqual(codes(schema.faults(node, {"a": "x", "b": 1})), [(["a"], "type"), (["b"], "type")])

    def test_never_raises(self):
        values = [None, True, 1, "x", [], {}, [[1]], {"a": {"b": []}}]
        for node, _value, _expected in EACH_CODE:
            for value in values:
                with self.subTest(node=node, value=value):
                    self.assertIsInstance(schema.faults(node, value), list)

    def test_check_node(self):
        bad = [{}, {"type": "nope"}, {"type": "string", "format": "nope"},
               {"type": "object", "rules": [{"rule": "nope"}]}, {"type": "string", "pattern": "("},
               {"type": "object", "fields": {"a": {"type": "nope"}}}]
        for node in bad:
            with self.subTest(node=node):
                self.assertIsInstance(schema.check_node(node), str)
        self.assertIsNone(schema.check_node(CURVE))

    def test_leaf_imports_stdlib_only(self):
        path = os.path.join(os.path.dirname(os.path.abspath(schema.__file__)), "schema.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        allowed = {"re", "json", "logging", "math", "os", "os.path", "ipaddress"}
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                self.assertTrue({alias.name for alias in stmt.names} <= allowed)
            elif isinstance(stmt, ast.ImportFrom):
                self.fail("from-import in the leaf")
            elif isinstance(stmt, (ast.Assign, ast.FunctionDef, ast.Expr)):
                continue
            else:
                self.fail(f"top-level {type(stmt).__name__} in the leaf")


if __name__ == "__main__":
    unittest.main()
