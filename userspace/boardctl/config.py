"""Config: defaults, whole-document validation, loading, and the board-center vault entry that holds it.

The config is one JSON object. Its source is either a file (load) or the vault entry VAULT_ENTRY (VaultStore).
"""
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import threading

from . import budget as budget_mod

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


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _all(v, pred):
    return isinstance(v, dict) and all(isinstance(k, str) and pred(x) for k, x in v.items())


CHECKS = {
    "tick_s": lambda v: _is_num(v) and v >= 0.01,
    "tick_cap_s": lambda v: _is_num(v) and v > 0,
    "vault_check_s": lambda v: _is_num(v) and v > 0,
    "journal_max_bytes": lambda v: _is_int(v) and v > 0,
    "budget_w": lambda v: _is_num(v) and v > 0,
    "budget_min_w": lambda v: _is_num(v) and v > 0,
    "pl1_w": lambda v: _is_num(v) and v > 0,
    "pl2_min_w": lambda v: _is_num(v) and v > 0,
    "pl2_max_w": lambda v: _is_num(v) and v > 0,
    "split_w": lambda v: v is None or (isinstance(v, dict) and set(v) == {budget_mod.B_KEY, budget_mod.A_KEY}
                                       and all(_is_num(x) and x > 0 for x in v.values())),
    "refresh_s": lambda v: _is_num(v) and v >= 0,
    "plugins_dir": lambda v: isinstance(v, str),
    "plugins": lambda v: _all(v, lambda x: isinstance(x, dict)),
    "manage": lambda v: isinstance(v, list) and all(isinstance(k, str) and "/" in k for k in v),
    "targets": lambda v: _all(v, _is_int),
    "overrides": lambda v: _all(v, _is_int),
    "inputs": lambda v: _all(v, lambda x: isinstance(x, list) and all(isinstance(i, str) for i in x)),
    "trips": lambda v: _all(v, _is_num),
    "trip_hysteresis": lambda v: _is_num(v) and v >= 0,
    "trip_clear_ticks": lambda v: _is_int(v) and v >= 1,
    "socket": lambda v: isinstance(v, str),
    "journal": lambda v: isinstance(v, str),
    "write_group": lambda v: isinstance(v, str),
    "clients": lambda v: _all(v, lambda x: isinstance(x, dict)) and len(json.dumps(v, separators=(",", ":"))) <= CLIENTS_MAX_CHARS,
}


def defaults():
    return copy.deepcopy(DEFAULTS)


def secret_names(node, prefix=""):
    """Dotted paths of every key named like a secret (password, token, secret, key as a word of its name)."""
    found = []
    if isinstance(node, dict):
        for name, value in node.items():
            path = prefix + str(name)
            if any(word in re.split(r"[^a-z0-9]+", str(name).lower()) for word in SECRET_WORDS):
                found.append(path)
            found += secret_names(value, path + ".")
    return found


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
        except (OSError, ValueError):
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
