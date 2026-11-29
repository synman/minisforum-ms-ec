"""Config file: defaults, whole-file validation and loading."""
import copy
import json
import os

DEFAULT_PATH = "/etc/boardctl/config.json"
TICK_CAP_S = 5.0  # a budget key is put back within one tick, so the tick is capped: at most 5 s
DEFAULTS = {
    "tick_s": 1.0,
    "refresh_s": 5.0,
    "plugins_dir": os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins"),
    "plugins": {},
    "manage": [],
    "targets": {},
    "inputs": {},
    "trips": {},
    "trip_hysteresis": 5,
    "trip_clear_ticks": 3,
    "socket": "/run/boardctl/boardctl.sock",
    "journal": "/var/lib/boardctl/journal.jsonl",
    "write_group": "boardctl",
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
    "tick_s": lambda v: _is_num(v) and 0.01 <= v <= TICK_CAP_S,
    "refresh_s": lambda v: _is_num(v) and v >= 0,
    "plugins_dir": lambda v: isinstance(v, str),
    "plugins": lambda v: _all(v, lambda x: isinstance(x, dict)),
    "manage": lambda v: isinstance(v, list) and all(isinstance(k, str) and "/" in k for k in v),
    "targets": lambda v: _all(v, _is_int),
    "inputs": lambda v: _all(v, lambda x: isinstance(x, list) and all(isinstance(i, str) for i in x)),
    "trips": lambda v: _all(v, _is_num),
    "trip_hysteresis": lambda v: _is_num(v) and v >= 0,
    "trip_clear_ticks": lambda v: _is_int(v) and v >= 1,
    "socket": lambda v: isinstance(v, str),
    "journal": lambda v: isinstance(v, str),
    "write_group": lambda v: isinstance(v, str),
}


def defaults():
    return copy.deepcopy(DEFAULTS)


def load(path):
    """Return a fully validated config, or raise ConfigError. A missing file is an error here."""
    try:
        with open(path) as handle:
            raw = json.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise ConfigError(f"not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ConfigError("unknown key(s): " + ", ".join(unknown))
    cfg = defaults()
    cfg.update(raw)
    if _is_num(cfg["tick_s"]) and cfg["tick_s"] > TICK_CAP_S:
        raise ConfigError(f"tick_s {cfg['tick_s']} is above the {TICK_CAP_S:g} s cap: "
                          "a budget key is put back within one tick")
    for key, ok in CHECKS.items():
        if not ok(cfg[key]):
            raise ConfigError(f"bad value for {key}")
    return cfg
