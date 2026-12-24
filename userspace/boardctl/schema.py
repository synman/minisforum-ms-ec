"""Schema nodes: one JSON format for the core config table and every section data file.

A frozen leaf: stdlib only, no I/O, no state. The browser's config-schema.ts evaluates the same nodes.
"""
import ipaddress
import json
import logging
import math
import os
import re

log = logging.getLogger("boardctl.schema")

TYPES = ("number", "integer", "string", "boolean", "object", "map", "list", "tuple", "any_of", "json")
FORMATS = ("key", "abs_path", "lane_host", "regex_one_group")
RULES = ("le", "key_of")

FAULT_TEXT = {
    "type": "must be {type}",
    "min": "must be at least {min}",
    "max": "must be at most {max}",
    "xmin": "must be more than {xmin}",
    "finite": "must be a finite number",
    "min_len": "must not be empty",
    "pattern": "does not have the form {pattern}",
    "required": "is required",
    "extra": "is not a setting of this section",
    "min_items": "needs at least {min_items} entries",
    "max_items": "takes at most {max_items} entries",
    "unique": 'repeats the {unique_by} "{value}"',
    "rising": "must be higher than the entry before it",
    "no_option": "matches none of the allowed forms",
    "too_long": "is longer than {max_json_chars} characters",
    "le": "must not be more than {b}",
    "key_of": "must name one of {map}",
    "unknown_key": "is not a config key",
    "secret_name": "is named like a secret; secrets stay in the vault",
    "not_object": "the config must be a JSON object",
    "format:key": "must be a key like plugin/name",
    "format:abs_path": "must be an absolute path",
    "format:lane_host": "must be localhost or an address in 127.0.0.0/8 or 172.16.0.0/12",
    "format:regex_one_group": "must be a regular expression with exactly one group",
}

TYPE_WORDS = {
    "number": "a number",
    "integer": "a whole number",
    "string": "text",
    "boolean": "true or false",
    "object": "an object",
    "map": "an object",
    "list": "a list",
    "tuple": "a list of {n} items",
}


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


TYPE_TESTS = {
    "number": _is_num,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "map": lambda v: isinstance(v, dict),
    "list": lambda v: isinstance(v, list),
}


def path_text(path):
    """The path segments joined with a space, U+203A and a space, each through str."""
    return " › ".join(str(seg) for seg in path)


def fault(path, code, **fill):
    """One fault: {path, code, message}. The template is FAULT_TEXT[code], or "format:<name>" for code format."""
    key = "format:" + fill["format"] if code == "format" else code
    text = FAULT_TEXT[key].format(**fill)
    message = f"{path_text(path)}: {text}" if path else text
    return {"path": list(path), "code": code, "message": message}


def _matches(pattern, value):
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:
        log.debug("pattern does not compile")
        return False


def _format_ok(name, value):
    if name == "key":
        return "/" in value
    if name == "abs_path":
        return os.path.isabs(value)
    if name == "lane_host":
        if value == "localhost":
            return True
        try:
            addr = ipaddress.IPv4Address(value)
        except ValueError:
            log.debug("value is not an IPv4 address")
            return False
        return addr.is_loopback or addr in ipaddress.IPv4Network("172.16.0.0/12")
    if name == "regex_one_group":
        try:
            return re.compile(value).groups == 1
        except Exception as err:  # any compile error fails the check
            log.debug("value is not a pattern error=%s", type(err).__name__)
            return False
    return True


def _type_fault(node, value, path):
    """The type fault, or None. A type fault ends the node."""
    kind = node.get("type")
    if kind == "tuple":
        items = node.get("items") if isinstance(node.get("items"), list) else []
        if isinstance(value, list) and len(value) == len(items):
            return None
        return fault(path, "type", type=TYPE_WORDS["tuple"].format(n=len(items)))
    if kind not in TYPE_TESTS or TYPE_TESTS[kind](value):
        return None
    return fault(path, "type", type=TYPE_WORDS[kind])


def _element(item, index):
    """The number at index of a list item, or None when the item is not a list long enough or holds no number."""
    if isinstance(item, list) and len(item) > index and _is_num(item[index]):
        return item[index]
    return None


def _bounds(node, value, path):
    """The node's own bounds, in the order of §2.2: number, string, object, list, map."""
    kind, out = node.get("type"), []
    if kind in ("number", "integer"):
        if "min" in node and not value >= node["min"]:
            out.append(fault(path, "min", min=node["min"]))
        if "max" in node and not value <= node["max"]:
            out.append(fault(path, "max", max=node["max"]))
        if "xmin" in node and not value > node["xmin"]:
            out.append(fault(path, "xmin", xmin=node["xmin"]))
        if node.get("finite") and isinstance(value, float) and not math.isfinite(value):
            out.append(fault(path, "finite"))
    elif kind == "string":
        if "min_len" in node and len(value) < node["min_len"]:
            out.append(fault(path, "min_len"))
        if "pattern" in node and not _matches(node["pattern"], value):
            out.append(fault(path, "pattern", pattern=node["pattern"]))
        if "format" in node and not _format_ok(node["format"], value):
            out.append(fault(path, "format", format=node["format"]))
    elif kind == "object":
        for name in node.get("required", []):
            if name not in value:
                out.append(fault(path + [name], "required"))
        if node.get("extra", "refuse") == "refuse":
            for name in value:
                if name not in node.get("fields", {}):
                    out.append(fault(path + [name], "extra"))
    elif kind == "list":
        if "min_items" in node and len(value) < node["min_items"]:
            out.append(fault(path, "min_items", min_items=node["min_items"]))
        if "max_items" in node and len(value) > node["max_items"]:
            out.append(fault(path, "max_items", max_items=node["max_items"]))
        if "unique_by" in node:
            seen, field = [], node["unique_by"]
            for index, item in enumerate(value):
                if isinstance(item, dict) and field in item:
                    if item[field] in seen:
                        out.append(fault(path + [index], "unique", unique_by=field, value=item[field]))
                    else:
                        seen.append(item[field])
        if "rising_by" in node:
            prev, index = None, node["rising_by"]
            for position, item in enumerate(value):
                cur = _element(item, index)
                if cur is None:
                    continue
                if prev is not None and not cur > prev:
                    out.append(fault(path + [position], "rising"))
                prev = cur
    elif kind == "map":
        if "max_json_chars" in node and len(json.dumps(value, separators=(",", ":"))) > node["max_json_chars"]:
            out.append(fault(path, "too_long", max_json_chars=node["max_json_chars"]))
    return out


def _children(node, value, path):
    """The child faults, in document order: object fields, map keys then values, list items, tuple items."""
    kind, out = node.get("type"), []
    if kind == "object":
        fields = node.get("fields", {})
        for name in value:
            if name in fields:
                out += faults(fields[name], value[name], path + [name])
    elif kind == "map":
        for name, item in value.items():
            if "keys" in node:
                out += faults(node["keys"], name, path + [name])
            if "values" in node:
                out += faults(node["values"], item, path + [name])
    elif kind == "list" and isinstance(node.get("items"), dict):
        for index, item in enumerate(value):
            out += faults(node["items"], item, path + [index])
    elif kind == "tuple":
        for index, (sub, item) in enumerate(zip(node.get("items", []), value)):
            out += faults(sub, item, path + [index])
    return out


def _rules(node, value, path, failed):
    """The cross-field rules of an object node. failed holds the field names that already have a fault."""
    out = []
    for rule in node.get("rules", []):
        if rule.get("rule") == "le":
            a, b = rule.get("a"), rule.get("b")
            if a in value and b in value and a not in failed and b not in failed:
                try:
                    too_big = value[a] > value[b]
                except TypeError:
                    log.debug("values have no order")
                    too_big = False
                if too_big:
                    out.append(fault(path + [a], "le", b=value[b]))
        elif rule.get("rule") == "key_of":
            field, mp = rule.get("field"), rule.get("map")
            if (field in value and mp in value and isinstance(value[field], str)
                    and isinstance(value[mp], dict) and value[field] not in value[mp]):
                out.append(fault(path + [field], "key_of", map=", ".join(sorted(value[mp]))))
    return out


def faults(node, value, path=()):
    """Every fault of value against node, as a list of {path, code, message}. Never raises on a JSON value."""
    path = list(path)
    if node.get("null_ok") and value is None:
        return []
    bad = _type_fault(node, value, path)
    if bad is not None:
        return [bad]
    if node.get("type") == "any_of":
        if any(not faults(option, value, path) for option in node.get("options", [])):
            return []
        return [fault(path, "no_option")]
    out = _bounds(node, value, path)
    children = _children(node, value, path)
    out += children
    if node.get("type") == "object":
        failed = {f["path"][len(path)] for f in children if len(f["path"]) > len(path)}
        out += _rules(node, value, path, failed)
    return out


def check_node(node):
    """None when the node is well formed, else a reason string."""
    if not isinstance(node, dict):
        return "a node must be an object"
    kind = node.get("type")
    if kind not in TYPES:
        return "type must be one of " + ", ".join(TYPES)
    if "format" in node and node["format"] not in FORMATS:
        return "format must be one of " + ", ".join(FORMATS)
    if "pattern" in node:
        try:
            re.compile(node["pattern"])
        except (re.error, TypeError) as err:
            log.debug("pattern does not compile error=%s", type(err).__name__)
            return "pattern does not compile"
    if "rules" in node:
        if not isinstance(node["rules"], list):
            return "rules must be a list"
        for rule in node["rules"]:
            if not isinstance(rule, dict) or rule.get("rule") not in RULES:
                return "rules entry must be le or key_of"
    if "fields" in node and not isinstance(node["fields"], dict):
        return "fields must be an object"
    if "options" in node and not isinstance(node["options"], list):
        return "options must be a list"
    kids = []
    if isinstance(node.get("fields"), dict):
        kids += [("fields", child) for child in node["fields"].values()]
    for label in ("keys", "values"):
        if label in node:
            kids.append((label, node[label]))
    if kind == "tuple":
        if not isinstance(node.get("items"), list):
            return "tuple items must be a list of nodes"
        kids += [("items", child) for child in node["items"]]
    elif "items" in node:
        kids.append(("items", node["items"]))
    if isinstance(node.get("options"), list):
        kids += [("options", child) for child in node["options"]]
    for label, child in kids:
        reason = check_node(child)
        if reason is not None:
            return f"{label}: {reason}"
    return None
