"""Config: defaults, whole-document validation, loading, and the board-center vault entry that holds it.

The config is one JSON object. Its source is either a file (load) or the vault entry VAULT_ENTRY (VaultStore).
"""
import copy
import glob
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading

from . import budget as budget_mod
from . import schema

log = logging.getLogger("boardctl.config")

DEFAULT_PATH = "/etc/boardctl/config.json"
TICK_CAP_S = 5.0  # the default tick_cap_s: a budget key is put back within one tick, so the tick is capped
VAULT_ENTRY = "boardctl-config"  # the board-center vault entry that holds the config
VAULT_LIB = "/opt/node-vault-mcp/services"  # vault_secrets.core is imported from here; secrets.py sits beside it
DEFAULT_VAULT_CONFIG = "/etc/boardctl/vault/config.json"  # NVAULT_CONFIG: the vault's signature is polled here
VAULT_ENV_OVERRIDES = ("NVAULT_VAULT_PATH", "NVAULT_MASTER_KEY_FILE")  # env vars that would override the named vault config
SECRET_WORDS = ("password", "token", "secret", "key")
# The vault takes a blocking file lock: a read or a write that waits on it must not hold the tick or the core lock.
READ_TIMEOUT_S = 0.5  # a read past this is refused, and the last good config stays
WRITE_TIMEOUT_S = 10.0  # a write past this is killed, and nothing is stored
CLIENTS_MAX_CHARS = 65536  # the whole clients object, compact json.dumps: a longer one is refused
DEFAULTS = {
    "tick_s": 1.0,
    "tick_cap_s": TICK_CAP_S,
    "vault_check_s": 60.0,  # the full vault check at most this often, between stat changes of the vault file
    "journal_max_bytes": 10485760,  # the journal becomes journal.1 (replacing an older one) once it reaches this size
    "budget_w": budget_mod.BUDGET_W,
    "budget_min_w": budget_mod.BUDGET_MIN_W,  # the floor budget_w may not go under
    "pl1_w": budget_mod.PL1_W,
    "pl2_min_w": budget_mod.PL2_MIN_W,
    "pl2_max_w": budget_mod.PL2_MAX_W,
    "split_w": None,  # None: the GPU split is read from the budget confs
    "refresh_s": 5.0,
    "plugins_dir": os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins"),
    "plugins": {},
    "manage": [],
    "targets": {},
    "overrides": {},  # budget keys only: a set on one is kept here, never in targets
    "inputs": {},
    "trips": {},
    "trip_hysteresis": 5,
    "trip_clear_ticks": 3,
    "socket": "/run/boardctl/boardctl.sock",
    "journal": "/var/lib/boardctl/journal.jsonl",
    "write_group": "boardctl",
    "clients": {},  # per-client settings: client name -> object; the core never reads inside a value
}


class ConfigError(Exception):
    pass


_SPLIT_NODE = {"type": "object", "null_ok": True, "required": [budget_mod.B_KEY, budget_mod.A_KEY],
               "extra": "refuse", "fields": {budget_mod.B_KEY: {"type": "number", "xmin": 0},
                                             budget_mod.A_KEY: {"type": "number", "xmin": 0}}}
SCHEMA = {"type": "object", "extra": "refuse", "fields": {
    "tick_s": {"type": "number", "min": 0.01, "label": "Tick", "help": "How often the daemon reads and drives the board.",
               "unit": "s", "kind": "daemon", "group": "daemon", "default": DEFAULTS["tick_s"]},
    "tick_cap_s": {"type": "number", "xmin": 0, "label": "Longest allowed tick",
                   "help": "The tick cannot be set over this. A budget key is put back within one tick.",
                   "unit": "s", "kind": "daemon", "group": "daemon", "default": DEFAULTS["tick_cap_s"]},
    "vault_check_s": {"type": "number", "xmin": 0, "label": "Full config check",
                      "help": "The stored config is decrypted and compared at most this often when its file has not changed.",
                      "unit": "s", "kind": "daemon", "group": "daemon", "default": DEFAULTS["vault_check_s"]},
    "journal_max_bytes": {"type": "integer", "xmin": 0, "label": "Journal size",
                          "help": "The journal rolls over to `journal.1` at this size.",
                          "unit": "bytes", "kind": "daemon", "group": "daemon", "default": DEFAULTS["journal_max_bytes"]},
    "budget_w": {"type": "number", "xmin": 0, "label": "Power budget",
                 "help": "The most the two RTX cards and the CPU may draw together: Blackwell + Ada + PL2.",
                 "unit": "W", "kind": "device", "group": "budget", "default": DEFAULTS["budget_w"]},
    "budget_min_w": {"type": "number", "xmin": 0, "label": "Lowest allowed budget",
                     "help": "The power budget cannot be set under this.",
                     "unit": "W", "kind": "device", "group": "budget", "default": DEFAULTS["budget_min_w"]},
    "pl1_w": {"type": "number", "xmin": 0, "label": "CPU long-term limit (PL1)",
              "help": "The CPU's sustained power limit. Held at or under PL2.",
              "unit": "W", "kind": "device", "group": "budget", "default": DEFAULTS["pl1_w"]},
    "pl2_min_w": {"type": "number", "xmin": 0, "label": "CPU short-term floor (PL2 min)",
                  "help": "PL2 never goes under this, even when the budget does not fit.",
                  "unit": "W", "kind": "device", "group": "budget", "default": DEFAULTS["pl2_min_w"]},
    "pl2_max_w": {"type": "number", "xmin": 0, "label": "CPU short-term ceiling (PL2 max)",
                  "help": "PL2 never goes over this.",
                  "unit": "W", "kind": "device", "group": "budget", "default": DEFAULTS["pl2_max_w"]},
    "split_w": dict(_SPLIT_NODE, label="GPU share of the budget",
                    help="Watts for each RTX card. Not set: the shares are read from `/etc/rtx-power.conf` and "
                         "`/etc/rtx-power-ada.conf`.",
                    unit="W", kind="device", group="budget", default=DEFAULTS["split_w"],
                    null_label="Read the shares from the rtx-power files"),
    "trips": {"type": "map", "keys": {"type": "string"}, "values": {"type": "number"}, "label": "Over-temperature trips",
              "help": "A reading at or over its limit trips the board: every managed cooling key goes to full and the power "
                      "budget is handed back.",
              "unit": "°C", "kind": "device", "group": "trips", "default": DEFAULTS["trips"]},
    "trip_hysteresis": {"type": "number", "min": 0, "label": "Trip clears this far below",
                        "help": "A trip clears only after the reading falls this many degrees under its limit.",
                        "unit": "°C", "kind": "device", "group": "trips", "default": DEFAULTS["trip_hysteresis"]},
    "trip_clear_ticks": {"type": "integer", "min": 1, "label": "Ticks below before a trip clears",
                         "help": "The reading must stay below for this many ticks in a row.",
                         "unit": "ticks", "kind": "device", "group": "trips", "default": DEFAULTS["trip_clear_ticks"]},
    "inputs": {"type": "map", "keys": {"type": "string"}, "values": {"type": "list", "items": {"type": "string"}},
               "label": "Readings a key depends on",
               "help": "For each managed key, the readings that must be readable. If one is missing the key goes to "
                       "its safe state.",
               "kind": "device", "group": "trips", "default": DEFAULTS["inputs"]},
    "manage": {"type": "list", "items": {"type": "string", "format": "key"}, "label": "Managed keys",
               "help": "Keys boardctl may drive. A key not listed here stays with its BIOS, firmware or driver. The "
                       "four power budget keys count only when all four are listed.",
               "kind": "device", "group": "managed", "default": DEFAULTS["manage"]},
    "targets": {"type": "map", "keys": {"type": "string"}, "values": {"type": "integer"}, "label": "Stored targets",
                "help": "The value boardctl holds each managed key at. A managed key with no target follows its curve, "
                        "floor or firmware.",
                "unit": "per key", "kind": "device", "group": "managed", "default": DEFAULTS["targets"]},
    "overrides": {"type": "map", "keys": {"type": "string"}, "values": {"type": "integer"}, "label": "Budget overrides",
                  "help": "A stored Set on a power budget key. Kept apart from targets because the budget split is the "
                          "request for those keys.",
                  "unit": "W", "kind": "device", "group": "managed", "default": DEFAULTS["overrides"]},
    "plugins": {"type": "map", "keys": {"type": "string"}, "values": {"type": "object", "extra": "keep"}, "label": "Plugins",
                "help": "One entry per plugin: on or off, plus that plugin's own settings.",
                "kind": "device", "group": "plugins", "default": DEFAULTS["plugins"]},
    "clients": {"type": "map", "keys": {"type": "string"}, "values": {"type": "object", "extra": "keep"}, "max_json_chars": CLIENTS_MAX_CHARS,
                "label": "Client sections",
                "help": "Settings of the programs that run beside the daemon. The daemon never reads inside them.",
                "kind": "device", "group": "clients", "default": DEFAULTS["clients"]},
    "plugins_dir": {"type": "string", "label": "Plugins folder",
                    "help": "The folder plugins are discovered in. Changing it releases every key and loads the plugins "
                            "found there.",
                    "unit": "path", "kind": "daemon", "group": "paths"},
    "journal": {"type": "string", "label": "Journal file",
                "help": "Where the daemon appends its journal. Applies at once.",
                "unit": "path", "kind": "daemon", "group": "paths", "default": DEFAULTS["journal"]},
    "socket": {"type": "string", "restart": True, "label": "Socket path",
               "help": "The Unix socket every client talks to. Applies when the daemon next starts. Every client must "
                       "then use the new path.",
               "unit": "path", "kind": "daemon", "group": "paths", "default": DEFAULTS["socket"]},
    "write_group": {"type": "string", "restart": True, "label": "Write group",
                    "help": "Members of this group may change the board. The membership check applies at once; the "
                            "socket file's group applies when the daemon next starts.",
                    "unit": "group", "kind": "daemon", "group": "paths", "default": DEFAULTS["write_group"]},
    "refresh_s": {"type": "number", "min": 0, "label": "Actuator table refresh",
                  "help": "How often a plugin's actuator table is read again.",
                  "unit": "s", "kind": "daemon", "group": "daemon", "default": DEFAULTS["refresh_s"]},
}, "rules": [{"rule": "le", "a": "tick_s", "b": "tick_cap_s"}, {"rule": "le", "a": "pl2_min_w", "b": "pl2_max_w"},
             {"rule": "le", "a": "budget_min_w", "b": "budget_w"}]}
SCHEMA["fields"] = {key: SCHEMA["fields"][key] for key in DEFAULTS}  # the checks run in DEFAULTS order, as check() always has
PLUGIN_ENTRY = {"type": "object", "extra": "keep", "fields": {"enabled": {"type": "boolean", "label": "On"}}}
CHECKS = {key: (lambda v, n=node, k=key: not schema.faults(n, v, [k])) for key, node in SCHEMA["fields"].items()}


def defaults():
    return copy.deepcopy(DEFAULTS)


def secret_paths(node, prefix=()):
    """Every key named like a secret (password, token, secret, key as a word of its name), as a list of path segments."""
    found = []
    if isinstance(node, dict):
        for name, value in node.items():
            path = prefix + (str(name),)
            if any(word in re.split(r"[^a-z0-9]+", str(name).lower()) for word in SECRET_WORDS):
                found.append(list(path))
            found += secret_paths(value, path)
    return found


def secret_names(node):
    """Dotted paths of every key named like a secret (password, token, secret, key as a word of its name)."""
    return [".".join(path) for path in secret_paths(node)]


def check(raw):
    """Validate a whole config document, from a file or the vault entry, and return the full config, or raise."""
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ConfigError("unknown key(s): " + ", ".join(unknown))
    secret = secret_names(raw)
    if secret:
        raise ConfigError("key(s) named like a secret: " + ", ".join(secret))
    cfg = defaults()
    cfg.update(raw)
    for key, ok in CHECKS.items():
        if not ok(cfg[key]):
            raise ConfigError(f"bad value for {key}")
    if cfg["tick_s"] > cfg["tick_cap_s"]:
        raise ConfigError(f"tick_s {cfg['tick_s']} is above the {cfg['tick_cap_s']:g} s cap (tick_cap_s): "
                          "a budget key is put back within one tick")
    if cfg["pl2_min_w"] > cfg["pl2_max_w"]:
        raise ConfigError(f"pl2_min_w {cfg['pl2_min_w']} is above pl2_max_w {cfg['pl2_max_w']}")
    if cfg["budget_w"] < cfg["budget_min_w"]:
        raise ConfigError(f"budget_w {cfg['budget_w']} is under budget_min_w {cfg['budget_min_w']}")
    return cfg


def faults(raw, sections=None):
    """Every fault of a whole config document, as {path, code, message} dicts. Never raises. sections is the found map
    of section schema files: when given, each clients entry and each plugin entry is checked against its section node."""
    if not isinstance(raw, dict):
        return [schema.fault([], "not_object")]
    out = [schema.fault([key], "unknown_key") for key in sorted(set(raw) - set(DEFAULTS))]
    out += [schema.fault(path, "secret_name") for path in secret_paths(raw)]
    known = {key: value for key, value in raw.items() if key in DEFAULTS}
    out += [f for f in schema.faults(SCHEMA, {**defaults(), **known}) if f["code"] != "extra"]
    if sections is not None:
        for seg0 in ("clients", "plugins"):
            entries = raw[seg0] if isinstance(raw.get(seg0), dict) else {}
            for seg1, value in entries.items():
                if not isinstance(value, dict):
                    continue
                own = sections[(seg0, seg1)]["schema"] if (seg0, seg1) in sections else None
                if seg0 == "plugins":  # a plugin entry always gets PLUGIN_ENTRY, merged with its section's fields
                    node = dict(PLUGIN_ENTRY) if own is None else {
                        "type": "object", "fields": {**own.get("fields", {}), "enabled": PLUGIN_ENTRY["fields"]["enabled"]},
                        **{k: own[k] for k in ("required", "extra", "rules") if k in own}}
                elif own is not None:
                    node = own
                else:
                    continue
                out += schema.faults(node, value, [seg0, seg1])
    return out


def blocking(old_raw, new_raw, sections):
    """The faults of new_raw that old_raw does not already have: a write may not add a fault (R3). old_raw None counts as {}."""
    old = {(tuple(f["path"]), f["code"]) for f in faults({} if old_raw is None else old_raw, sections)}
    return [f for f in faults(new_raw, sections) if (tuple(f["path"]), f["code"]) not in old]


def default_document(sections):
    """The system default document: defaults(), with each found section's non-null default at its path (R7, §5.3)."""
    doc = defaults()
    for (seg0, seg1), data in sorted(sections.items()):
        if data.get("default") is not None:
            doc.setdefault(seg0, {})[seg1] = copy.deepcopy(data["default"])
    return doc


SECTION_FIELDS = ("section", "title", "default", "schema")
SECTION_ROOTS = ("clients", "plugins")


def sections(plugins_dir, core_dir=None):
    """Read the section schema files: *.schema.json beside this module, then <plugins_dir>/*/config.schema.json. Returns
    (found, skipped): found maps (seg0, seg1) to the parsed file, skipped maps the file's name to the reason it was not
    used. A missing plugins_dir is not an error. Nothing is cached or written."""
    core_dir = core_dir or os.path.dirname(os.path.abspath(__file__))
    paths = [(path, core_dir) for path in sorted(glob.glob(os.path.join(glob.escape(core_dir), "*.schema.json")))]
    paths += [(path, plugins_dir) for path in
              sorted(glob.glob(os.path.join(glob.escape(plugins_dir), "*", "config.schema.json")))]
    found, skipped, origin = {}, {}, {}
    for path, root in paths:
        name = os.path.relpath(path, root)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as exc:
            log.debug("schema file not read section=%s error=%s", name, type(exc).__name__)
            skipped[name] = f"unreadable: {exc.strerror}"
            continue
        except ValueError:
            log.debug("schema file is not JSON section=%s", name)
            skipped[name] = "not JSON"
            continue
        missing = [field for field in SECTION_FIELDS if not isinstance(data, dict) or field not in data]
        if missing:
            skipped[name] = f"missing field {missing[0]}"
            continue
        section = data["section"]
        if not (isinstance(section, list) and len(section) == 2 and all(isinstance(s, str) for s in section)
                and section[0] in SECTION_ROOTS):
            skipped[name] = "bad section"
            continue
        key = (section[0], section[1])
        if key in found:
            skipped[name] = f"duplicate of {origin[key]}"
            continue
        reason = schema.check_node(data["schema"])
        if reason is not None:
            skipped[name] = f"bad schema: {reason}"
            continue
        found[key], origin[key] = data, name
    return found, skipped


def load(path):
    """Return a fully validated config from a file, or raise ConfigError. A missing file is an error here."""
    try:
        with open(path) as handle:
            raw = json.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise ConfigError(f"not valid JSON: {exc}") from exc
    return check(raw)


class VaultStore:
    """The boardctl-config vault entry. Reads go in-process through vault_secrets.core; writes run secrets.py with the
    JSON on stdin and --notes, never on argv. Tests pass a fake with the same methods; read_text is optional, since the
    CLI uses it only for an entry that is not JSON."""

    def __init__(self, vault_config=None, lib=VAULT_LIB, runner=subprocess.run):
        self.vault_config = vault_config or os.environ.get("NVAULT_CONFIG", DEFAULT_VAULT_CONFIG)
        os.environ.setdefault("NVAULT_CONFIG", self.vault_config)  # set only when absent: the vault library reads it per call
        self.lib = lib
        self.runner = runner
        self._reader = None  # the one read in flight: while it is blocked on the vault lock, no second read starts

    def _bind(self):
        """Every call addresses the vault this store names. NVAULT_CONFIG is set here only when absent; one that names
        another path refuses the call, so a read, a write and a signature can never reach different vaults."""
        env = os.environ.get("NVAULT_CONFIG")
        if env is not None and env != self.vault_config:
            raise ConfigError(f"NVAULT_CONFIG names {env}, not the boardctl vault {self.vault_config}; refused")
        self._check_vault_config()
        os.environ.setdefault("NVAULT_CONFIG", self.vault_config)

    def _check_vault_config(self):
        """The named vault config must read as a JSON object that names a vault_path whose file exists and a master_key_file,
        and no env var may override them. Otherwise the library falls back to its own default vault, a different one, so every call is
        refused here, before the library is imported. The message names the config and the check, never its content."""
        try:
            with open(self.vault_config, encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as exc:
            raise ConfigError(f"the vault config {self.vault_config} is missing or unreadable ({exc.strerror}); refused") from exc
        except ValueError as exc:
            raise ConfigError(f"the vault config {self.vault_config} is not JSON; refused") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"the vault config {self.vault_config} is not a JSON object; refused")
        if not (isinstance(data.get("vault_path"), str) and data["vault_path"]):
            raise ConfigError(f"the vault config {self.vault_config} names no vault_path; refused")
        if not (isinstance(data.get("master_key_file"), str) and data["master_key_file"]):
            raise ConfigError(f"the vault config {self.vault_config} names no master_key_file; refused")
        data_file = os.path.expanduser(data["vault_path"])
        if not os.path.exists(data_file):  # a missing file reads as an empty vault, so the call is refused instead
            raise ConfigError(f"the vault data file {data_file} named by {self.vault_config} is missing; refused")
        for name in VAULT_ENV_OVERRIDES:
            if name in os.environ:
                raise ConfigError(f"{name} is set and overrides the vault config {self.vault_config}; refused")

    def _entry_text(self):
        """The entry's text, read in process through vault_secrets.core from the vault this store names; None when absent.
        The read runs in a worker thread with a bound: the library hard-stops with SystemExit on an unreadable vault, and
        takes a blocking lock. A hard stop becomes ConfigError here (the daemon keeps running); a read past the bound is
        refused, and no second read starts while the first is still blocked."""
        self._bind()
        if self._reader is not None and self._reader.is_alive():
            raise ConfigError("the vault read is still blocked on its lock; keeping the last good config")
        if self.lib not in sys.path:  # appended, never first: the vault's services dir holds a secrets.py CLI that would
            sys.path.append(self.lib)   # shadow the stdlib secrets module for every later import in the daemon
        result = {}

        def read():
            try:
                from vault_secrets.core import get_secret_value
                result["text"] = get_secret_value(VAULT_ENTRY)
            except BaseException as exc:  # a library hard stop is SystemExit: it must not end the daemon
                log.debug("vault read failed error=%s", type(exc).__name__)
                result["error"] = exc

        self._reader = threading.Thread(target=read, daemon=True)
        self._reader.start()
        self._reader.join(READ_TIMEOUT_S)
        if self._reader.is_alive():
            raise ConfigError(f"the vault read did not finish in {READ_TIMEOUT_S:g} s (blocked on the vault lock?)")
        if "error" in result:  # the message names the failure, never a value
            raise ConfigError(f"cannot read the {VAULT_ENTRY} vault entry: {type(result['error']).__name__}")
        return result.get("text")

    def data_path(self):
        """The vault's data file, which the core's stat gate watches: the `vault_path` key of the vault config this store
        names (a flat JSON object of strings, vault_secrets.settings). None when the config cannot be read or names no
        vault_path, so the core checks the entry in full every tick."""
        try:
            with open(self.vault_config, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as err:
            log.debug("vault config not read error=%s", type(err).__name__)
            return None
        path = data.get("vault_path") if isinstance(data, dict) else None
        return os.path.expanduser(path) if isinstance(path, str) and path else None

    def signature(self):
        """A digest of the entry text, or None when the entry is absent. The digest is taken from the entry, not from a
        file: the config names the vault's data file, but a rewrite can keep that file's size and mtime, and only the
        entry's own text says whether the entry changed. The price is one in-process decrypt per call."""
        text = self._entry_text()
        return None if text is None else hashlib.sha256(text.encode()).hexdigest()

    def read_text(self):
        """The entry's raw text, or None when it is absent: what `config show` and `config edit` use for an entry that is
        not JSON, which read() refuses."""
        return self._entry_text()

    def read(self):
        """The entry as a dict, or None when it is absent. An unreadable entry raises ConfigError."""
        text = self._entry_text()
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ConfigError(f"the {VAULT_ENTRY} vault entry is not valid JSON") from exc

    def write(self, doc):
        self._bind()
        secret = secret_names(doc)
        if secret:
            raise ConfigError("key(s) named like a secret: " + ", ".join(secret))
        try:
            proc = self.runner([sys.executable, os.path.join(self.lib, "secrets.py"), "set", VAULT_ENTRY,
                                "--notes", "boardctl config (board-center vault)"],
                               input=json.dumps(doc, sort_keys=True), text=True, capture_output=True,
                               timeout=WRITE_TIMEOUT_S, env={**os.environ, "NVAULT_CONFIG": self.vault_config})
        except subprocess.TimeoutExpired as exc:  # secrets.py waits on the vault lock; a stuck write is killed
            raise ConfigError(f"the vault write did not finish in {WRITE_TIMEOUT_S:g} s; nothing was stored") from exc
        if proc.returncode != 0:
            raise ConfigError(f"the vault write exited {proc.returncode}; nothing was stored")
