"""boardctl terminal dashboard: a btop-class view of the daemon, run by hand.

Class Feature. Its switch is run it or quit it. Nothing imports this module. It imports from boardctl only
config, to read the config entry read-only, and tui_kit, the pure drawing helpers: Client and ClientError are
copied from history.py, not imported.
Run: python3 -m userspace.boardctl.tui [--socket PATH] [--period SECONDS] [--no-color]
--period (at most 86400 s) overrides the starting refresh time; without it the first status reply's
clients.ui.tui_period_s sets it, capped at 30 s (1.0 until then, and when that setting is absent or malformed).

It reads the daemon's Unix socket as the write-group user. It sends only the ops status, list, set, clear,
plugin, journal and config_put (config_put only ahead of a set that takes control of an unmanaged key), and a
write is sent only after an Enter in CONFIRM.

State model (one thread; the only timer is the curses input timeout of the refresh time):
- BROWSE: the default. s opens SET_EDIT on the selected actuator and c opens CONFIRM with a clear
  request. On the plugins tab (2), p opens CONFIRM with a toggle for the selected plugin. / opens FILTER,
  a toggles all keys (the actuators show only claimed keys by default), ? opens HELP, q quits. Tab cycles
  the tabs. On the main tab 1 to 8 hide or show the numbered pane, as btop does; on the other tabs 1 2 3
  pick a tab. Up and down move the selection, and + and - step the refresh time along PERIODS.
- CURVE_VIEW: v on a selected actuator (BROWSE) opens it and reads the config store once. It shows the
  active policy profile's curve for that key, and "not driven" with the reason when the key has no request
  (not managed) or a request kind a curve cannot drive. e opens CURVE_EDIT when a profile exists and the
  store was read; Esc returns to BROWSE.
- CURVE_EDIT: four fields, input, hysteresis (blank = none), hold_s (blank = none, else 0 to 3600) and
  points (x:y pairs). Tab cycles the
  field, Backspace and printable keys edit it. Enter validates; a pass opens CONFIRM with one config_put.
  Esc returns to CURVE_VIEW with nothing sent.
- FILTER: edits the actuator key filter. Enter keeps it; Esc clears it. Both return to BROWSE.
- SET_EDIT: a form with a value field, a persist checkbox and a reason field. The value field takes
  digits with one leading + or -, no dot, and parses to an int (the daemon's set takes ints only). Tab
  moves focus, Space toggles persist. Enter goes to CONFIRM when the value parses as an int, else shows
  an inline error. Esc returns to BROWSE with nothing sent.
- CONFIRM: shows the exact request as json.dumps(sort_keys=True). Enter returns that object once and
  moves to SENDING. Esc returns to BROWSE with nothing sent.
- SENDING: the request is in flight; keys are ignored. send() then moves to BROWSE, or to ERROR when the
  socket call raises ClientError.
- ERROR: the error overlay. Enter or Esc returns to BROWSE; nothing is resent.
- HELP: any key returns to BROWSE.
- Refresh: status and list are polled only when due(last_poll, now, period) holds, with period the
  current refresh time, on the monotonic clock. Any other key between polls only re-renders, so a dead socket never stalls a keystroke.
- Process list: the btop screen shows a process list beside the actuators when there is room, read from /proc on each refresh.

Invariants (pinned by test_tui.py):
- T1 a write is produced only by an Enter in CONFIRM, one write per such Enter.
- T2 the object sent equals the object shown in CONFIRM, and a set value is an int. A curve write shows a
  one-line summary of its entry in CONFIRM; the whole doc it sends is not shown.
- T3 only the status, list, set, clear, plugin, journal and config_put ops are sent.
- T4 every actuator row and every set dialog shows the stock value (floor), or a dash.
- T5 rendering never raises for any status or list shape, at 40x12 and 200x60.
- T6 a socket failure never raises out of the loop; the last good data stays on screen.

The stock value is displayed and never used to refuse or clamp a value: the daemon owns range checks.
"""
import argparse
import copy
import curses
import fnmatch
import json
import logging
import math
import os
import re
import socket
import sys
import time
import unicodedata

from userspace.boardctl import config, procs, tui_kit

log = logging.getLogger("boardctl.tui")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S = 10.0
PERIODS = (0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0)
PERIOD_MAX_S = 86400  # the longest --period; a longer one overflows the curses input timeout
REPLY_CAP = 1 << 20
_INF = float("inf")

HISTORY_LEN = 600
BTOP_MIN_W, BTOP_MIN_H = 120, 36  # the btop-style main screen needs at least this; smaller terminals draw the compact one
PROC_MIN_W = 50  # the btop screen's process list needs at least this many columns, else the actuators keep the whole row
JOURNAL_LEN = 500
MAX_REASON = 200
MAX_FILTER = 80
TABS = ("main", "plugins", "journal")
BROWSE, FILTER, SET_EDIT, CONFIRM, HELP = "BROWSE", "FILTER", "SET_EDIT", "CONFIRM", "HELP"
CURVE_VIEW, CURVE_EDIT = "CURVE_VIEW", "CURVE_EDIT"
SENDING, ERROR = "SENDING", "ERROR"
CURVE_FIELDS = ("input", "hysteresis", "hold_s", "points")  # the curve fields the edit form owns; any other entry field is kept
DRIVEN_KINDS = ("none", "transient", "hold")  # policy.py: request kinds under which a curve drives its key
CURVE_MAX_POINTS = 16
STALE_CURVE = "the config changed since it was read; nothing was sent; press v to read it again"
OPS = frozenset({"status", "list", "set", "clear", "plugin", "journal", "config_put"})
# A budget key is managed only with the whole group in manage: the daemon manages none of them while it is partial.
BUDGET = ("nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl1_w", "cpu-power/pl2_w")
STALE_CONFIG = "the config entry changed since it was read"
JOURNAL_POLL = 50  # the daemon journal entries fetched on each poll
TAB, ESC, SPACE, UP, DOWN = 9, 27, 32, 259, 258
ENTER_KEYS = frozenset({10, 13, 343})
BACKSPACE_KEYS = frozenset({8, 127, 263})
UNKNOWN = -2
SPARK = "▁▂▃▄▅▆▇█"
SPARK_W = 12  # the sparkline cell; a series keeps HISTORY_LEN samples and scales to their min..max
BAR_W = 14
# The daemon's status does not report these yet, so the header and sum line show a dash, never a guessed field.
NOT_REPORTED = "—"
# The main screen's panes, each named by the reading or status key it shows. A key the reply lacks shows a dash.
THERMALS = (  # the left column of three, then the right column of three
    ("CPU pkg", "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4"),
    ("Blackwell", "nvml-fan/blackwell_temp"),
    ("NVMe0", "hwmon-ro/nvme.nvme0.temp1"),
    ("Ada", "nvml-fan/ada_temp"),
    ("B70", "hwmon-ro/xe.0000:89:00.0.temp*"),  # the glob's key that reads hottest now
    ("EC sys2", "ec/temp_board2"),
)
POWER = (  # name, limit key, draw key
    ("Blackwell", "nvml-gpu/blackwell_power_limit_w", "nvml-gpu/blackwell_power_draw_w"),
    ("Ada", "nvml-gpu/ada_power_limit_w", "nvml-gpu/ada_power_draw_w"),
    ("CPU PL1", "cpu-power/pl1_w", "cpu/rapl.package-0.power_w"),
    ("CPU PL2", "cpu-power/pl2_w", "cpu/rapl.package-0.power_w"),
    ("B70", "xe-b70-power/power_cap_w", "xe-b70-power/power_draw_w"),  # outside the budget: never in the sum
)
FANS = (  # name, rpm key (None when the fan reports none), duty key, duty unit, word when not claimed
    ("CPU Fan", "ec/fan_cpu", "ec/pwm1", "pwm", "bios"),
    ("SYS Fan 1", "ec/fan_sys1", "ec/pwm2", "pwm", "bios"),
    ("SYS Fan 2", "ec/fan_sys2", "ec/pwm3", "pwm", "bios"),
    ("PCIE", None, "ec/pwm4", "pwm", "bios"),
    ("B70", "xe-b70/fan_rpm", "xe-b70/fan", "pwm", "factory"),
    ("Blackwell", "nvml-fan/blackwell_fan_rpm", "nvml-fan/blackwell_fan", "pct", "service"),
    ("Ada", "nvml-fan/ada_fan_rpm", "nvml-fan/ada_fan", "pct", "service"),
)
GPUS = (  # name, gfx clock, mem clock, gfx offset, mem offset, offset states differ
    ("Blackwell", "nvml-gpu/blackwell_gfx_clock_mhz", "nvml-gpu/blackwell_mem_clock_mhz",
     "nvml-gpu/blackwell_gfx_offset_mhz", "nvml-gpu/blackwell_mem_offset_mhz",
     "nvml-gpu/blackwell_offset_states_differ"),
    ("Ada", "nvml-gpu/ada_gfx_clock_mhz", "nvml-gpu/ada_mem_clock_mhz",
     "nvml-gpu/ada_gfx_offset_mhz", "nvml-gpu/ada_mem_offset_mhz", "nvml-gpu/ada_offset_states_differ"),
)
ACT_HEADER = ("KEY", "NOW", "TARGET", "STOCK", "RANGE", "OWNER", "SOURCE")
ACT_KEY_CAP = 44  # KEY is as wide as the longest visible key plus 2, never wider than this


def _act_cols(rows):
    """Column widths for the actuators table, from the header and the visible rows' cells (see _actuator_cells).
    KEY is the only column that may cut text; every other column fits its longest cell plus 1."""
    key_longest = max([len(ACT_HEADER[0])] + [len(row[0]) for row in rows])
    widths = [min(ACT_KEY_CAP, key_longest + 2)]
    for index in range(1, len(ACT_HEADER)):
        widths.append(max([len(ACT_HEADER[index])] + [len(row[index]) for row in rows]) + 1)
    return tuple(widths)


PLUGIN_HEADER = ("NAME", "STATE", "KEYS", "ERROR", "SWITCH")
PLUGIN_COLS = (16, 12, 6, 30, 8)
FOOTERS = {
    BROWSE: "s set  c clear  p plugin  / filter  a all keys  ↑↓ select  1-8 panes  tab tabs  ? help  q quit",
    SET_EDIT: "Tab field  Space persist  Enter review  Esc cancel",
    CONFIRM: "Enter confirm  Esc cancel",
    FILTER: "type to filter  Enter keep  Esc clear",
    CURVE_VIEW: "e edit curve  Esc back",
    CURVE_EDIT: "Tab field  Enter review  Esc back",
    HELP: "any key returns",
    SENDING: "sending…",
    ERROR: "Enter or Esc close",
}
HELP_LINES = (
    "BROWSE    s set  c clear  v curve  p plugin (on tab 2)  / filter  a all keys  ? help  q quit",
    "          Tab cycles the tabs; on main 1 to 8 hide or show a pane, elsewhere 1 2 3 pick a tab",
    "          up and down move the selection",
    "          + - refresh time, slower or faster (0.5 to 30 s)",
    "SET_EDIT  Tab next field  Space toggles persist  Enter review  Esc cancel",
    "CURVE     e edits the active profile's curve; Enter in edit reviews the write; Esc backs out",
    "CONFIRM   Enter sends the request shown, once  Esc cancels",
    "SENDING   the request is in flight; keys are ignored until it answers",
    "ERROR     Enter or Esc close the error; nothing is resent",
    "Stock values are shown, never enforced: the daemon owns range checks",
)
_INT = re.compile(r"[+-]?[0-9]+\Z")


def _reject_constant(name):
    raise ValueError(f"non-strict JSON constant {name}")


def _finite_float(text):
    number = float(text)
    if number != number or number in (_INF, -_INF):
        raise ValueError("non-finite float")
    return number


class ClientError(Exception):
    """A socket failure, a malformed reply, or ok false."""


class Client:
    """One request, one reply, over the daemon's Unix socket."""

    def __init__(self, path=DEFAULT_SOCKET):
        self.path = path

    def call(self, req):
        """Raises ClientError on a socket failure, a malformed reply, or ok false."""
        deadline = time.monotonic() + TIMEOUT_S
        log.debug("daemon call op=%s", req.get("op"))
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(max(deadline - time.monotonic(), 0.001))
                sock.connect(self.path)
                break
            except BlockingIOError as exc:
                log.debug("daemon socket is busy, tried again")
                sock.close()
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
                time.sleep(min(0.05, left))
            except OSError as exc:
                sock.close()
                raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
        try:
            with sock:
                sock.settimeout(max(deadline - time.monotonic(), 0.001))
                sock.sendall((json.dumps(req) + "\n").encode())
                with sock.makefile("rb") as stream:
                    line = stream.readline(REPLY_CAP + 2)
        except OSError as exc:
            raise ClientError(f"socket {self.path} unreachable: {exc}") from exc
        if len(line.rstrip(b"\n")) > REPLY_CAP:
            raise ClientError("reply too long")
        try:
            reply = json.loads(line, parse_constant=_reject_constant, parse_float=_finite_float)
        except (ValueError, RecursionError) as exc:
            raise ClientError("malformed reply") from exc
        if not isinstance(reply, dict):
            raise ClientError("malformed reply")
        if reply.get("ok") is not True:
            raise ClientError(str(reply.get("error", "refused")))
        return reply


# ---------------------------------------------------------------- data helpers

def _dict(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return sorted(((str(key), item) for key, item in _dict(value).items()), key=lambda pair: pair[0])


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        log.debug("number is too large")
        return None
    return number if math.isfinite(number) else None


def _show(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    number = _num(value)
    if number is not None:
        return f"{number:g}"
    return value if isinstance(value, str) else "—"


def parse_int(text):
    """An int from the value field, or None. The daemon's set takes ints only."""
    if not _INT.match(text):
        return None
    try:
        return int(text)
    except ValueError:
        log.debug("value is not an integer")
        return None


def _journal_entries(model):
    """The daemon journal entries, oldest first, as last polled; an empty list when none is usable."""
    entries = model.get("journal")
    return entries if isinstance(entries, list) else []


def _readings(model):
    return _items(_dict(model.get("list")).get("readings"))


def _actuator_items(model):
    return [(key, _dict(row)) for key, row in _items(_dict(model.get("list")).get("actuators"))]


def _plugins(model):
    return [(name, _dict(entry)) for name, entry in _items(_dict(model.get("status")).get("plugins"))]


def _requests(model):
    return _dict(_dict(model.get("status")).get("requests"))


def _visible(model, text, all_keys):
    """The actuator keys shown: those containing text and, unless all_keys, only those with a request."""
    requested = _requests(model)
    return [key for key, _ in _actuator_items(model)
            if text in key and (all_keys or key in requested)]


def _current(keys, selected):
    if selected in keys:
        return selected
    return keys[0] if keys else None


def _sensor_value(readings, pattern):
    """The sensor's reading now: the exact key, or for a glob the highest matching reading."""
    nums = [num for key, value in readings.items() if fnmatch.fnmatchcase(key, pattern)
            for num in [_num(value)] if num is not None]
    return max(nums) if nums else None


def _sensor_series(history, pattern):
    """The sensor's history: for a glob, the max across its matching series at each sample, so it never jumps between keys."""
    series = [[num for num in map(_num, values) if num is not None] for key, values in history.items()
              if fnmatch.fnmatchcase(key, pattern) and isinstance(values, list)]
    if not series:
        return []
    length = min(len(values) for values in series)
    if length == 0:
        return []
    return [max(column) for column in zip(*(values[-length:] for values in series))]


def _spark(values, width=SPARK_W):
    """The last width samples as block levels, scaled to the min..max of the whole series."""
    if not isinstance(values, list):
        return ""
    nums = [n for n in map(_num, values) if n is not None][-HISTORY_LEN:]
    if not nums:
        return ""
    lo, hi = min(nums), max(nums)
    top = len(SPARK) - 1
    return "".join(SPARK[0 if hi == lo else round((n - lo) / (hi - lo) * top)] for n in nums[-width:])


def record_history(history, readings):
    """Append each numeric reading to its series, keeping the last HISTORY_LEN values."""
    for key, value in _items(readings):
        number = _num(value)
        if number is None:
            continue
        series = history.setdefault(key, [])
        series.append(number)
        del series[:-HISTORY_LEN]
    return history


def new_model(host="?"):
    return {"status": None, "list": None, "history": {}, "error": None, "good_at": None,
            "stale_s": None, "clock": "--:--:--", "host": host, "journal": [], "journal_error": None}


def poll(client, model, now, wall):
    """Fetch status and list. A failure keeps the last good reply on screen and sets the error.

    now is the monotonic clock, used for staleness; wall is the epoch time shown in the header."""
    errors = []
    for op in ("status", "list"):
        try:
            reply = client.call({"op": op})
        except ClientError as exc:
            log.debug("poll failed op=%s", op)
            errors.append(f"{op}: {exc}")
            continue
        model[op] = reply
        if op == "list":
            record_history(model["history"], _dict(reply).get("readings"))
    try:
        reply = client.call({"op": "journal", "n": JOURNAL_POLL})
    except ClientError as exc:
        log.debug("journal poll failed")
        model["journal_error"] = str(exc)  # never an error or stale mark: the last good entries stay
    else:
        entries = reply.get("entries")
        model["journal"] = entries if isinstance(entries, list) else []
        model["journal_error"] = None
    if not errors:
        model["good_at"] = now
    model["error"] = "; ".join(errors) or None
    good_at = model["good_at"]
    model["stale_s"] = int(now - good_at) if errors and good_at is not None else None
    model["clock"] = time.strftime("%H:%M:%S", time.localtime(wall))
    model["zone"] = time.strftime("%Z", time.localtime(wall))
    return model


def due(last_poll, now, period):
    """True when a poll is owed: never polled, or period seconds have passed since the last poll."""
    return last_poll is None or now - last_poll >= period


# ---------------------------------------------------------------- state machine

def new_state():
    return {"mode": BROWSE, "tab": 0, "sel": None, "psel": None, "filter": "", "all_keys": False,
            "form": None, "confirm": None, "curve": None, "pending": None, "error": None, "journal": [], "quit": False,
            "period": 1.0, "hidden": ()}


def _step_period(period, up):
    """The next rung of PERIODS above (up) or below period; period itself at either end."""
    if up:
        return next((p for p in PERIODS if p > period), period)
    return next((p for p in reversed(PERIODS) if p < period), period)


def _code(key):
    if isinstance(key, str):
        return ord(key) if len(key) == 1 else UNKNOWN
    if isinstance(key, int) and not isinstance(key, bool):
        return key
    return UNKNOWN


def _printable(code):
    return 32 <= code < 127


def _close(state):
    state["mode"] = BROWSE
    state["form"] = None
    state["confirm"] = None
    state["curve"] = None


def _open_confirm(state, request, warn=None):
    state["mode"] = CONFIRM
    state["confirm"] = {"request": request, "warn": warn}


def _selected_key(state, model):
    state["sel"] = _current(_visible(model, state["filter"], state["all_keys"]), state["sel"])
    return state["sel"]


def _selected_plugin(state, model):
    state["psel"] = _current([name for name, _ in _plugins(model)], state["psel"])
    return state["psel"]


def _move(state, model, step):
    if state["tab"] == 1:
        names = [name for name, _ in _plugins(model)]
        slot = "psel"
    else:
        names = _visible(model, state["filter"], state["all_keys"])
        slot = "sel"
    current = _current(names, state[slot])
    if current is None:
        return
    index = names.index(current) + step
    state[slot] = names[min(max(index, 0), len(names) - 1)]


def _open_set(state, key, model):
    row = dict(_actuator_items(model)).get(key, {})
    state["mode"] = SET_EDIT
    state["form"] = {
        "key": key, "value": "", "persist": True, "reason": "", "focus": 0, "error": None,
        "now": _show(row.get("value")), "stock": _show(row.get("floor")),
        "range": f"{_show(row.get('min'))}..{_show(row.get('max'))}",
        "lo": _num(row.get("min")), "hi": _num(row.get("max")),
    }


def take_control(doc, key):
    """The keys a Set on key must add to manage, or [] when none: a budget key takes the whole group."""
    if not isinstance(doc, dict):
        return []
    manage = doc.get("manage", [])
    if not isinstance(manage, list):
        return []
    if key in BUDGET:
        return [name for name in BUDGET if name not in manage]
    return [] if key in manage else [key]


def _store_doc(store):
    """(signature, doc) read from the config store, signature first; None when the store cannot be read."""
    try:
        sig = store.signature()
        doc = store.read()
    except (config.ConfigError, OSError) as err:
        log.debug("config store not read error=%s", type(err).__name__)
        return None
    return sig, doc


def _take_keys(store, key):
    """The take-control keys for a Set dialog on key: [] when managed, None when the store cannot be read."""
    loaded = _store_doc(store)
    return None if loaded is None else take_control(loaded[1], key)


def _policy_profile(doc):
    """(name, table) of the active policy profile, or (None, None) when none is named or its table is missing."""
    policy = _dict(_dict(_dict(doc).get("clients")).get("policy"))
    name = policy.get("profile")
    table = _dict(policy.get("profiles")).get(name) if isinstance(name, str) else None
    return (name, table) if isinstance(table, dict) else (None, None)


def _curve_entry(table, key):
    """The curve entry for key in a profile table, or None when there is none."""
    entry = _dict(table).get(key)
    return entry if isinstance(entry, dict) else None


def _curve_input_ok(entry):
    """True when an entry names an input, which is what makes it a curve (the web's policyCurveOf rule)."""
    return entry is not None and isinstance(entry.get("input"), str)


def _finite_number(text):
    """An int when text is a whole number, a float when it is another finite number, else None."""
    try:
        number = float(text)
    except ValueError:
        log.debug("value is not a number")
        return None
    if not math.isfinite(number):
        return None
    return int(number) if _INT.match(text) else number


def _parse_points(text, lo, hi):
    """(points, None) for 2 to 16 x:y pairs, x strictly increasing, y a whole number in lo..hi when both are known;
    else (None, the first problem)."""
    tokens = text.split()
    if not 2 <= len(tokens) <= CURVE_MAX_POINTS:
        return None, f"points need 2 to {CURVE_MAX_POINTS} x:y pairs"
    points = []
    for token in tokens:
        x_text, sep, y_text = token.partition(":")
        x = _finite_number(x_text) if sep else None
        if x is None or not _INT.match(y_text):
            return None, f"bad point {token}: write x:y with x a number and y a whole number"
        y = int(y_text)
        if lo is not None and hi is not None and not lo <= y <= hi:
            return None, f"y {y} is outside {_show(lo)}..{_show(hi)}"
        if points and x <= points[-1][0]:
            return None, "x must strictly increase"
        points.append([x, y])
    return points, None


def _curve_form(curve):
    """The edit form for a curve: prefilled from its entry, or the new-curve defaults from the actuator's range."""
    _, table = _policy_profile(curve["loaded"][1])
    entry = _curve_entry(table, curve["key"])
    if entry is not None:
        raw = entry.get("points")
        pairs = [p for p in raw if isinstance(p, list) and len(p) == 2] if isinstance(raw, list) else []
        hyst, hold = entry.get("hysteresis"), entry.get("hold_s")
        return {"input": entry["input"] if isinstance(entry.get("input"), str) else "",
                "hysteresis": "" if _num(hyst) is None else _show(hyst),
                "hold_s": "" if _num(hold) is None else _show(hold),
                "points": " ".join(f"{_show(x)}:{_show(y)}" for x, y in pairs),
                "focus": 0, "error": None}
    return {"input": "", "hysteresis": "", "hold_s": "", "points": f"40:{_show(curve['lo'])} 80:{_show(curve['hi'])}",
            "focus": 0, "error": None}


def _curve_enter(state):
    """Enter in CURVE_EDIT: validate the form; a pass opens CONFIRM with the whole config_put on a copy of the doc."""
    curve = state["curve"]
    form = curve["form"]
    text = form["input"].strip()
    hyst = form["hysteresis"].strip()
    hold_text = form["hold_s"].strip()
    hysteresis, hold_s, error, points = None, None, None, None
    if "/" not in text:
        error = "input must be plugin/reading"
    else:
        points, error = _parse_points(form["points"], curve["lo"], curve["hi"])
    if error is None and hyst:
        hysteresis = _finite_number(hyst)
        if hysteresis is None or hysteresis < 0:
            error = "hysteresis must be a number >= 0, or blank"
    if error is None and hold_text:
        hold_s = _finite_number(hold_text)
        if hold_s is None or not 0 <= hold_s <= 3600:
            error = "hold_s must be a number from 0 to 3600, or blank"
    if error is not None:
        form["error"] = error
        return
    sig, doc = curve["loaded"]
    profile, table = _policy_profile(doc)
    key = curve["key"]
    new = copy.deepcopy(doc)
    entry = {name: value for name, value in (_curve_entry(table, key) or {}).items() if name not in CURVE_FIELDS}
    entry.update({"input": text, "points": points})
    if hysteresis is not None:
        entry["hysteresis"] = hysteresis
    if hold_s is not None:
        entry["hold_s"] = hold_s
    new["clients"]["policy"]["profiles"][profile][key] = entry
    summary = f"will send config_put: profile {profile} key {key} = {json.dumps(entry, sort_keys=True)}"
    state["mode"] = CONFIRM
    state["curve"] = None
    state["confirm"] = {"request": {"op": "config_put", "doc": new, "expect": sig}, "warn": None,
                        "key": key, "summary": summary}


def _open_plugin(state, model, name):
    entry = dict(_plugins(model)).get(name, {})
    enabled = entry.get("state") in ("off", "skipped")
    _open_confirm(state, {"op": "plugin", "name": name, "enabled": enabled})


def _set_request(form, number):
    request = {"op": "set", "key": form["key"], "value": number, "persist": form["persist"]}
    if form["reason"]:
        request["reason"] = form["reason"]
    warn = None
    if form["lo"] is not None and form["hi"] is not None and not form["lo"] <= number <= form["hi"]:
        warn = f"outside range {form['range']}: sent as asked, the daemon owns range checks"
    return request, warn


def _value_accepts(text, ch):
    if ch in "0123456789":
        return True
    return ch in "+-" and text == ""


def _browse(state, code, model):
    if code == ord("q"):
        state["quit"] = True
    elif code == TAB:
        state["tab"] = (state["tab"] + 1) % len(TABS)
    elif state["tab"] == 0 and ord("1") <= code <= ord("8"):
        hidden = set(state.get("hidden", ()))
        hidden ^= {code - ord("0")}
        state["hidden"] = tuple(sorted(hidden))
    elif code in (ord("1"), ord("2"), ord("3")):
        state["tab"] = code - ord("1")
    elif code in (UP, DOWN):
        _move(state, model, -1 if code == UP else 1)
    elif code == ord("s"):
        key = _selected_key(state, model)
        if key is not None:
            _open_set(state, key, model)
    elif code == ord("c"):
        key = _selected_key(state, model)
        if key is not None:
            _open_confirm(state, {"op": "clear", "key": key, "persist": True})
    elif code == ord("p") and state["tab"] == 1:
        name = _selected_plugin(state, model)
        if name is not None:
            _open_plugin(state, model, name)
    elif code == ord("a"):
        state["all_keys"] = not state["all_keys"]
        _selected_key(state, model)
    elif code == ord("/"):
        state["mode"] = FILTER
    elif code in (ord("+"), ord("=")):
        state["period"] = _step_period(state["period"], up=True)
    elif code == ord("-"):
        state["period"] = _step_period(state["period"], up=False)
    elif code == ord("?"):
        state["mode"] = HELP
    elif code == ord("v"):
        key = _selected_key(state, model)
        if key is not None:
            row = dict(_actuator_items(model)).get(key, {})
            state["mode"] = CURVE_VIEW
            state["curve"] = {"key": key, "lo": _num(row.get("min")), "hi": _num(row.get("max")),
                              "read": False, "loaded": None, "form": None,
                              "not_driven": _not_driven(_requests(model).get(key))}
    return state, None


def _curve_view(state, code):
    curve = state["curve"]
    if code == ESC:
        state["mode"] = BROWSE
        state["curve"] = None
    elif code == ord("e") and curve["loaded"] is not None and _policy_profile(curve["loaded"][1])[0] is not None:
        state["mode"] = CURVE_EDIT
        curve["form"] = _curve_form(curve)
    return state, None


def _curve_edit(state, code):
    curve = state["curve"]
    form = curve["form"]
    field = CURVE_FIELDS[form["focus"]]
    if code == ESC:
        state["mode"] = CURVE_VIEW
        form["error"] = None
    elif code == TAB:
        form["focus"] = (form["focus"] + 1) % len(CURVE_FIELDS)
    elif code in ENTER_KEYS:
        _curve_enter(state)
    elif code in BACKSPACE_KEYS:
        form[field] = form[field][:-1]
        form["error"] = None
    elif _printable(code) and len(form[field]) < MAX_REASON:
        form[field] += chr(code)
        form["error"] = None
    return state, None


def _filter(state, code):
    if code in ENTER_KEYS:
        state["mode"] = BROWSE
    elif code == ESC:
        state["filter"] = ""
        state["mode"] = BROWSE
    elif code in BACKSPACE_KEYS:
        state["filter"] = state["filter"][:-1]
    elif _printable(code) and len(state["filter"]) < MAX_FILTER:
        state["filter"] += chr(code)
    return state, None


def _set_edit(state, code):
    form = state["form"]
    if code == ESC:
        _close(state)
    elif code == TAB:
        form["focus"] = (form["focus"] + 1) % 3
    elif code in ENTER_KEYS:
        number = parse_int(form["value"])
        if number is None:
            form["error"] = "value must be a whole number"
        else:
            request, warn = _set_request(form, number)
            _open_confirm(state, request, warn)
            state["form"] = None
    elif form["focus"] == 0:
        form["error"] = None
        if code in BACKSPACE_KEYS:
            form["value"] = form["value"][:-1]
        elif _printable(code) and _value_accepts(form["value"], chr(code)):
            form["value"] += chr(code)
    elif form["focus"] == 1:
        if code == SPACE:
            form["persist"] = not form["persist"]
    elif code in BACKSPACE_KEYS:
        form["reason"] = form["reason"][:-1]
    elif _printable(code) and len(form["reason"]) < MAX_REASON:
        form["reason"] += chr(code)
    return state, None


def _confirm(state, code):
    confirm = state["confirm"]
    if code in ENTER_KEYS and confirm is not None:
        state["mode"] = SENDING
        state["pending"] = describe(confirm["request"], confirm.get("key"))
        state["confirm"] = None
        return state, confirm["request"]
    if code == ESC or confirm is None:
        _close(state)
    return state, None


def _sending(state, code):
    return state, None


def _error(state, code):
    if code in ENTER_KEYS or code == ESC:
        state["mode"] = BROWSE
        state["error"] = None
    return state, None


def _help(state, code):
    _close(state)
    return state, None


_MODE_HANDLERS = {FILTER: _filter, SET_EDIT: _set_edit, CONFIRM: _confirm, HELP: _help,
                  SENDING: _sending, ERROR: _error, CURVE_VIEW: _curve_view, CURVE_EDIT: _curve_edit}


def handle_key(state, key, model):
    """Apply one key. Returns (state, request) where request is the object to send, or None."""
    code = _code(key)
    if state["mode"] == BROWSE:
        return _browse(state, code, model)
    return _MODE_HANDLERS[state["mode"]](state, code)


def describe(request, key=None):
    """One line naming the request. A curve write is named by its key, which the request itself does not carry."""
    op = request.get("op")
    if op == "set":
        return f"set {request.get('key')} {_show(request.get('value'))}"
    if op == "clear":
        return f"clear {request.get('key')}"
    if op == "plugin":
        return f"plugin {request.get('name')} {'on' if request.get('enabled') else 'off'}"
    if op == "config_put" and key is not None:
        return f"curve {key}"
    return str(op)


def add_journal(state, line):
    state["journal"].append(line)
    del state["journal"][:-JOURNAL_LEN]


def _take_control(client, request, state, clock, store, what):
    """Before a set: put its take-control keys into manage through config_put. True when the set must not be sent."""
    loaded = _store_doc(store)
    keys = take_control(loaded[1], request["key"]) if loaded else []
    if not keys:
        return False
    doc = loaded[1]
    new = copy.deepcopy(doc)
    new["manage"] = list(doc.get("manage", [])) + keys
    try:
        client.call({"op": "config_put", "doc": new, "expect": loaded[0]})
    except ClientError as exc:
        log.debug("take control refused")
        if STALE_CONFIG in str(exc):
            text = "the config changed since it was read; nothing was sent; it will be read again at the next Set"
        else:
            text = f"not sent: {exc}"
        add_journal(state, f"{clock} {what} {text}")
        state["mode"] = ERROR
        state["error"] = {"what": what, "text": text}
        return True
    add_journal(state, f"{clock} took control of {', '.join(keys)}")
    return False


def send(client, request, state, clock, store):
    """Send one request and log its outcome to the journal. Never raises ClientError."""
    curve_label = state.get("pending") if request.get("op") == "config_put" else None  # the request does not name its key
    what = curve_label or describe(request)
    state["pending"] = None
    if request.get("op") == "set" and _take_control(client, request, state, clock, store, what):
        return
    try:
        reply = client.call(request)
    except ClientError as exc:
        log.debug("request refused op=%s", request.get("op"))
        text = str(exc)
        if request.get("op") == "config_put" and STALE_CONFIG in text:
            text = STALE_CURVE
        add_journal(state, f"{clock} {what} {text}")
        state["mode"] = ERROR
        state["error"] = {"what": what, "text": text}
        return
    state["mode"] = BROWSE
    if reply.get("saved") is False:
        add_journal(state, f"{clock} {what} saved: false ({_show(reply.get('reason'))})")
    else:
        add_journal(state, f"{clock} {what} ok")


# ---------------------------------------------------------------- rendering

def _fit(text, width):
    return str(text).replace("\r", " ").replace("\n", " ")[:max(width, 0)]


def _pad(text, width):
    width = max(width, 0)
    return _fit(text, width).ljust(width)


def _columns(cells, widths):
    return " ".join(_pad(cell, width) for cell, width in zip(cells, widths))


def _seg(title, width):
    width = max(width, 0)
    if not title:
        return "─" * width
    return f" {title} ".ljust(width, "─")[:width]


def _rule(title, width):
    return "├" + _seg(title, width - 2) + "┤"


def _frame_row(text, width):
    return "│" + _pad(text, width - 2) + "│"


def _split_rule(left_title, right_title, width, mid, left_w):
    """A full-width rule with its join at the left column's edge; mid is the join drawn there."""
    return "├" + _seg(left_title, left_w) + mid + _seg(right_title, max(width - left_w - 3, 0)) + "┤"


def _pane_left(rows, width):
    """The left cell width both pane pairs share: the longest left row plus 1, never more than width // 2 - 1."""
    longest = max([len(row) for row in rows] + [0])
    return max(min(longest + 1, width // 2 - 1), 0)


def _two_col(left_title, left, right_title, right, width, left_w, mid="┬"):
    right_w = max(width - left_w - 3, 0)
    out = [_split_rule(left_title, right_title, width, mid, left_w)]
    for index in range(max(len(left), len(right), 1)):
        cell_l = left[index] if index < len(left) else ""
        cell_r = right[index] if index < len(right) else ""
        out.append("│" + _pad(cell_l, left_w) + "│" + _pad(cell_r, right_w) + "│")
    return out


def _window(rows, anchor, count):
    if count <= 0:
        return []
    if len(rows) <= count:
        return list(rows)
    start = min(max(anchor - count // 2, 0), len(rows) - count)
    return rows[start:start + count]


def _whole(value, unit=""):
    number = _num(value)
    return "—" if number is None else f"{round(number)}{unit}"


def _signed(value):
    number = _num(value)
    return "—" if number is None else f"{round(number):+d}"


def _offset_cell(value):
    """An offset in MHz with its sign: +180, 0, -300; a dash when missing."""
    number = _num(value)
    if number is None:
        return "—"
    whole = round(number)
    return "0" if whole == 0 else f"{whole:+d}"


def _sensor_cell(name, readings, history, pattern):
    """A fixed 28-character cell: name at 0, value ending at 14, sparkline from 16."""
    temp = _whole(_sensor_value(readings, pattern), "°C")
    return f"{name:<10}{temp:>5} {_spark(_sensor_series(history, pattern)):<{SPARK_W}}"


def _thermal_rows(readings, history, disp=None):
    """The compact thermals pane: the first six thermal sensors in two columns of three; a missing sensor is a blank cell."""
    disp = display({}) if disp is None else disp
    cells = [_sensor_cell(name, readings, history, pattern) for name, pattern in disp["tui_thermals"][:6]]
    cells += [_pad("", 28)] * (6 - len(cells))
    return [f"{cells[row]}  {cells[row + 3]}" for row in range(3)]


def _total(parts):
    """The sum of the parts, or None when any part is missing: a partial sum would read as a whole one."""
    return None if None in parts else sum(parts)


CPU_PACKAGE_POWER = re.compile(r"cpu/rapl\.package.*\.power_w\Z")  # the web's cpuPackageDraws pattern


def _cpu_package_draw(readings):
    """The CPU draw: every RAPL package summed, as the web does, or None when no package reads a number."""
    draws = [_num(value) for key, value in readings.items() if CPU_PACKAGE_POWER.match(key)]
    draws = [draw for draw in draws if draw is not None]
    return sum(draws) if draws else None


def _power_items(readings, disp=None):
    """Each tui_power row as (name, limit key, limit, draw); a CPU row's draw is the package sum, taken once for both CPU rows."""
    disp = display({}) if disp is None else disp
    cpu_draw = _cpu_package_draw(readings)
    return [(name, limit_key, _num(readings.get(limit_key)),
             cpu_draw if CPU_PACKAGE_POWER.match(draw_key) else _num(readings.get(draw_key)))
            for name, limit_key, draw_key in disp["tui_power"]]


def _ratio(part, whole):
    """part / whole, or None when either is missing or the whole is not positive."""
    if part is None or whole is None or whole <= 0:
        return None
    return part / whole


def _budget_totals(items):
    """(draw, limit) summed over the rows whose limit key is in _SUM_LIMITS (Blackwell, Ada and CPU PL2 by default):
    the budget rule in budget.py is Blackwell + Ada + PL2 <= budget_w. Either total is None when any of those rows is missing."""
    budget = [item for item in items if item[1] in _SUM_LIMITS]
    return _total([draw for _, _, _, draw in budget]), _total([limit for _, _, limit, _ in budget])


def _sum_line(items, readings, disp=None):
    disp = display({}) if disp is None else disp
    draw_total, limit_total = _budget_totals(items)
    return (f"sum {_whole(draw_total)} of {_whole(limit_total)} W · EcoFlow in "
            f"{_whole(readings.get(disp['tui_readings']['ecoflow_input']))} W")


def _power_rows(readings, disp=None):
    items = _power_items(readings, disp)
    rows = []
    for name, _, limit, draw in items:
        filled = 0
        if limit is not None and limit > 0 and draw is not None:
            filled = min(BAR_W, max(0, round(BAR_W * draw / limit)))
        bar = "█" * filled + "░" * (BAR_W - filled)
        rows.append(f"{name:<10}{_whole(limit, ' W'):>6} {bar} {_whole(draw, ' W'):>6}")
    rows.append(_sum_line(items, readings, disp))
    return rows


def _hidden_fans(status):
    """The duty keys the operator hid from the fans pane (clients.ui.hide_fans). Malformed parts hide nothing."""
    keys = _dict(_dict(status.get("clients")).get("ui")).get("hide_fans")
    if not isinstance(keys, list):
        return set()
    return {key for key in keys if isinstance(key, str)}


def _driven(duty_key, claims, curves, idle):
    """Who drives a fan: a claimed fan reads policy when the active profile has a curve for its duty key, else boardctl;
    an unclaimed fan reads its idle word."""
    if duty_key not in claims:
        return idle
    return "policy" if _curve_input_ok((curves or {}).get(duty_key)) else "boardctl"


def _series(history, key):
    """One history series as a list; a missing or malformed series is empty."""
    values = history.get(key)
    return values if isinstance(values, list) else []


def _rpm_cell(readings, rpm_key, duty_key, fan_rpm):
    """A fan's speed cell: <rpm>/<max> when clients.ui.fan_rpm gives its max and that fits 9 cells, else <rpm> rpm."""
    rpm = _num(readings.get(rpm_key)) if rpm_key is not None else None
    if rpm is None:
        return "—"
    top = _num(_dict(fan_rpm.get(duty_key)).get("max"))
    text = f"{round(rpm)}/{round(top)}" if top is not None else ""
    return text if 0 < len(text) <= 9 else f"{round(rpm)} rpm"


def _fan_rows(readings, claims, history, hidden=(), curves=None, disp=None):
    """One row per fan not in hidden, then blank rows, so the pane keeps the height of the tui_fans list."""
    disp = display({}) if disp is None else disp
    rows = []
    for name, rpm_key, duty_key, unit, idle in disp["tui_fans"]:
        if duty_key in hidden:
            continue
        driven = _driven(duty_key, claims, curves, idle)
        rpm = _rpm_cell(readings, rpm_key, duty_key, disp["fan_rpm"])
        duty = _whole(readings.get(duty_key), "%" if unit == "pct" else "")
        spark = _spark(history.get(rpm_key or duty_key))
        rows.append(f"{name:<10}{rpm:>9}  pwm {duty:>3}  {driven:<8} {spark:<{SPARK_W}}")
    return rows + [""] * (len(disp["tui_fans"]) - len(rows))


def _gpu_states(readings, differ_key):
    differs = _num(readings.get(differ_key))
    return "—" if differs is None else ("P0≠P2" if differs else "P0=P2")


def _fan_percent(readings, b70):
    """The B70 fan duty as a whole percent, or a dash when it is missing."""
    fan = _num(readings.get(b70["fan"]))
    fan_pct = None if fan is None else _num(fan * 100 / 255)  # _num drops an overflow to inf
    return "—" if fan_pct is None else f"{round(fan_pct)}%"


def _states_covered(readings, disp=None):
    disp = display({}) if disp is None else disp
    return f"offset states covered {_whole(readings.get(disp['tui_readings']['ada_states_covered']))}/2"


def _gpu_rows(readings, disp=None):
    disp = display({}) if disp is None else disp
    rows = []
    for _, _, _, _, (name, gfx, mem, gfx_off, mem_off, differ) in disp["tui_gpus"]:
        rows.append(f"{name:<10} gfx {_whole(readings.get(gfx)):>5} MHz  mem {_whole(readings.get(mem)):>5}"
                    f"  off {_signed(readings.get(gfx_off))}/{_signed(readings.get(mem_off))}  "
                    f"{_gpu_states(readings, differ)}")
    b70 = disp["tui_b70"]
    rows.append(f"{b70['label']:<10} gfx {_whole(readings.get(b70['gfx_clock'])):>5} MHz  cap "
                f"{_whole(readings.get(b70['cap']), ' W')}  fan {_fan_percent(readings, b70)}")
    rows.append(_states_covered(readings, disp))
    return rows


def _word(value):
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _clock(ts):
    number = _num(ts)
    if number is None:
        return "--:--:--"
    try:
        return time.strftime("%H:%M:%S", time.localtime(number))
    except (OverflowError, OSError, ValueError) as err:
        log.debug("time not shown error=%s", type(err).__name__)
        return "--:--:--"


def _journal_line(entry):
    """One daemon journal entry: time, event, key or name, old→new, (reason), source; single spaces."""
    entry = _dict(entry)
    key = entry.get("key") if entry.get("key") is not None else entry.get("name")
    old, new = entry.get("old"), entry.get("new")
    change = ""
    if old is not None or new is not None:
        change = ("" if old is None else _word(old)) + "→" + ("" if new is None else _word(new))
    reason, source, event = entry.get("reason"), entry.get("source"), entry.get("event")
    parts = [_clock(entry.get("ts")),
             "" if event is None else _word(event),
             "" if key is None else _word(key),
             change,
             "" if reason is None else f"({_word(reason)})",
             "" if source is None else _word(source)]
    return " ".join(part for part in parts if part)


def _journal_block(model, width, title="journal"):
    """The main screen's journal pane: the two newest daemon entries, newest first; the error when there are none."""
    entries = _journal_entries(model)
    if entries:
        lines = [_journal_line(entry) for entry in reversed(entries[-2:])]
    elif model.get("journal_error"):
        lines = [f"journal: {model['journal_error']}"]
    else:
        lines = []
    return [_rule(title, width)] + [_frame_row(line, width) for line in lines]


def _filter_title(ui):
    cursor = "_" if ui["mode"] == FILTER else ""
    scope = "all keys" if ui["all_keys"] else "claimed"
    return f"actuators (filter: {ui['filter'] or 'all'}{cursor} · {scope})"


def _actuator_cells(model, ui):
    """The visible actuator rows as (key, NOW, TARGET, STOCK, RANGE, OWNER, SOURCE) cells, each already formatted.
    An offset key (ending _offset_mhz) shows signed values; every other key shows values as _show does."""
    requests = _requests(model)
    keys = _visible(model, ui["filter"], ui["all_keys"])
    cells = []
    for key, row in _actuator_items(model):
        if key not in keys:
            continue
        req = _dict(requests.get(key))
        show = _offset_cell if key.endswith("_offset_mhz") else _show
        cells.append((key, show(row.get("value")), show(req.get("value")), show(row.get("floor")),
                      f"{show(row.get('min'))}..{show(row.get('max'))}", _show(row.get("owner")),
                      _show(req.get("kind"))))
    return cells


def _actuator_rows(cells, ui):
    selected = _current([cell[0] for cell in cells], ui["sel"])
    cols = _act_cols(cells)
    rows, anchor = [], 0
    for cell in cells:
        if cell[0] == selected:
            anchor = len(rows)
        rows.append(("▶ " if cell[0] == selected else "  ") + _columns(cell, cols))
    return rows, anchor


def _main_body(model, ui, width, avail, disp=None):
    status = _dict(model.get("status"))
    readings = dict(_readings(model))
    history = _dict(model.get("history"))
    power = _power_rows(readings, disp)
    _, curves = _policy_profile(status)
    fans = _fan_rows(readings, _dict(status.get("claims")), history, _hidden_fans(status), curves, disp)
    left_w = _pane_left(power + fans, width)
    panes = (_two_col("power budget", power, "thermals", _thermal_rows(readings, history, disp), width, left_w)
             + _two_col("fans", fans, "GPUs", _gpu_rows(readings, disp), width, left_w, mid="┼"))
    cells = _actuator_cells(model, ui)
    rows, anchor = _actuator_rows(cells, ui)
    table = [_split_rule(_filter_title(ui), "", width, "┴", left_w),
             _frame_row("  " + _columns(ACT_HEADER, _act_cols(cells)), width)]
    journal = _journal_block(model, width)
    room = avail - len(panes) - len(table) - len(journal)
    return panes + table + [_frame_row(row, width) for row in _window(rows, anchor, room)] + journal


CPU_CELL = 22  # one CPU cell: C<n>, busy percent, a 6-cell meter and GHz
_CPU_UTIL = re.compile(r"cpu/util\.cpu(\d+)_pct\Z")
_CPU_FREQ = re.compile(r"cpu/freq\.policy(\d+)\.cur_mhz\Z")
_BOARD_KEYS = ("nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w")
GPU_CARDS = (  # name, utilization key, temperature key, the POWER row and the GPUS row it reads
    ("Blackwell", "powerwatch/powerwatch.bw_util", "nvml-fan/blackwell_temp", POWER[0], GPUS[0]),
    ("Ada", "powerwatch/powerwatch.ada_util", "nvml-fan/ada_temp", POWER[1], GPUS[1]),
)
B70_LINE = {"label": "B70", "busy": "xe-b70-power/busy_pct", "temps": ["xe-b70/temp_pkg", "xe-b70/temp_vram"],
            "draw": "xe-b70-power/power_draw_w", "cap": "xe-b70-power/power_cap_w",
            "gfx_clock": "xe-b70-power/gt_act_mhz", "fan": "xe-b70/fan"}  # the tui_b70 defaults
TUI_READINGS = {"cpu_temp": "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4", "ecoflow_input": "ecoflow/input_watts",
                "ada_states_covered": "nvml-gpu/ada_offset_states_covered"}  # the tui_readings defaults
GPU_FIELDS = ("label", "util", "temp", "limit", "draw", "gfx_clock", "mem_clock", "gfx_offset", "mem_offset", "differ")
_SUM_LIMITS = ("nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl2_w")  # the sum line's rows
VRAM = {"Blackwell": ("nvml-gpu/blackwell_vram_used_mib", "nvml-gpu/blackwell_vram_total_mib"),
        "Ada": ("nvml-gpu/ada_vram_used_mib", "nvml-gpu/ada_vram_total_mib"),
        "B70": ("xe-b70/vram_used_mib", "xe-b70/vram_total_mib")}  # each card label's VRAM used and total keys, in MiB
BTOP_SENSORS = (("NVMe1", "hwmon-ro/nvme.nvme1.temp1"), ("DIMM max", "hwmon-ro/spd5118.*.temp1"))


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _table(value, fields):
    """A list setting of objects as a tuple of their fields, or None when it is not a list of objects that each hold
    every field as a string."""
    if not isinstance(value, list):
        return None
    rows = []
    for item in value:
        if not isinstance(item, dict) or not all(isinstance(item.get(field), str) for field in fields):
            return None
        rows.append(tuple(item[field] for field in fields))
    return tuple(rows)


def _fan_table(value):
    """tui_fans as FANS holds it: rpm may be absent or null, unit is pwm or pct, idle is bios, factory or service."""
    if not isinstance(value, list):
        return None
    rows = []
    for item in value:
        if not isinstance(item, dict) or not all(isinstance(item.get(field), str) for field in ("label", "duty")):
            return None
        rpm = item.get("rpm")
        if rpm is not None and not isinstance(rpm, str):
            return None
        if item.get("unit") not in ("pwm", "pct") or item.get("idle") not in ("bios", "factory", "service"):
            return None
        rows.append((item["label"], rpm, item["duty"], item["unit"], item["idle"]))
    return tuple(rows)


def _gpu_table(value):
    """tui_gpus as GPU_CARDS holds it: each card's label, utilization and temperature keys, its power row and its GPUS row."""
    cards = _table(value, GPU_FIELDS)
    if cards is None:
        return None
    return tuple((c[0], c[1], c[2], (c[0], c[3], c[4]), (c[0], c[5], c[6], c[7], c[8], c[9])) for c in cards)


def _merged(value, defaults):
    """An object setting read field by field over its defaults: a field is taken only with the default's type
    (a string, or a list of strings where the default is a list)."""
    out = dict(defaults)
    if isinstance(value, dict):
        for key, default in defaults.items():
            new = value.get(key)
            if isinstance(default, list):
                if isinstance(new, list) and all(isinstance(item, str) for item in new):
                    out[key] = new
            elif isinstance(new, str):
                out[key] = new
    return out


def _strings(value, default):
    return tuple(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else default


def _pick(ui, key, default, parse):
    """ui[key] through parse, which returns None for a malformed value; the default in that case."""
    value = parse(ui.get(key))
    return default if value is None else value


def display(status):
    """The terminal's display settings. Each is read from status["clients"]["ui"] when well formed, else it is the
    built-in value it replaces (config spec section 9.3). A malformed setting falls back whole, an object setting
    field by field. Never raises."""
    ui = _dict(_dict(_dict(status).get("clients")).get("ui"))
    return {
        # capped at the longest step of PERIODS: a huge value would overflow the curses timeout
        "tui_period_s": _pick(ui, "tui_period_s", 1.0, lambda v: min(v, PERIODS[-1]) if _number(v) and v > 0 else None),
        "tui_temp_warn_c": _pick(ui, "tui_temp_warn_c", TEMP_WARN_C, lambda v: v if _number(v) else None),
        "tui_temp_hot_c": _pick(ui, "tui_temp_hot_c", TEMP_HOT_C, lambda v: v if _number(v) else None),
        "tui_bar_warn": _pick(ui, "tui_bar_warn", BAR_WARN, lambda v: v if _number(v) else None),
        "tui_bar_hot": _pick(ui, "tui_bar_hot", BAR_HOT, lambda v: v if _number(v) else None),
        "tui_thermals": _pick(ui, "tui_thermals", THERMALS, lambda v: _table(v, ("label", "reading"))),
        "tui_sensors": _pick(ui, "tui_sensors", BTOP_SENSORS, lambda v: _table(v, ("label", "reading"))),
        "tui_power": _pick(ui, "tui_power", POWER, lambda v: _table(v, ("label", "limit", "draw"))),
        "tui_fans": _pick(ui, "tui_fans", FANS, _fan_table),
        "tui_gpus": _pick(ui, "tui_gpus", GPU_CARDS, _gpu_table),
        "tui_b70": _merged(ui.get("tui_b70"), B70_LINE),
        "tui_board_draw": _strings(ui.get("tui_board_draw"), _BOARD_KEYS),
        "tui_readings": _merged(ui.get("tui_readings"), TUI_READINGS),
        "fan_rpm": _dict(ui.get("fan_rpm")),
    }


def start_period(arg, status):
    """The refresh time at start: arg when it is given, else tui_period_s from status (1.0 when that is malformed)."""
    return arg if arg is not None else display(status)["tui_period_s"]


def _braille_row(values, width, lo, hi):
    """The first braille row of a one-row graph, or nothing when there is no room for one."""
    rows = tui_kit.braille_graph(values, width, 1, lo, hi)
    return rows[0] if rows else ""


def _fit_cells(cells, width, sep="  "):
    """The cells joined by sep, left to right, stopping before the first cell that would not fit whole in width."""
    text = ""
    for cell in cells:
        candidate = cell if not text else text + sep + cell
        if len(candidate) > width:
            break
        text = candidate
    return text


def _duty_percent(values, unit):
    """A fan's duty history on the 0..100 percent scale: pwm duty is over 255, pct duty already is a percent."""
    scale = 100 / 255 if unit == "pwm" else 1.0
    return [n * scale for n in map(_num, values) if n is not None]


def _hottest(readings, keys):
    return max([n for n in (_num(readings.get(key)) for key in keys) if n is not None], default=None)


def _cpu_numbers(readings):
    """The sorted CPU numbers the readings name, from their utilization and frequency keys."""
    found = set()
    for key in readings:
        match = _CPU_UTIL.match(key) or _CPU_FREQ.match(key)
        if match:
            found.add(int(match.group(1)))
    return sorted(found)


def _cpu_title(readings, room, disp=None):
    """The cpu rule's title: whole cells joined by ' ─ ', as many as fit in room characters."""
    disp = display({}) if disp is None else disp
    loads = " ".join("—" if n is None else f"{n:.2f}" for n in
                     (_num(readings.get(key)) for key in ("cpu/load.1m", "cpu/load.5m", "cpu/load.15m")))
    return _fit_cells(["cpu", _whole(readings.get("cpu/util.total_pct"), "%"), f"load {loads}",
                       _whole(readings.get(disp["tui_readings"]["cpu_temp"]), "°C"),
                       _whole(_cpu_package_draw(readings), " W"), _mem_cell(readings)], room, sep=" ─ ")


def _mem_cell(readings):
    """Host RAM in use: a 6-cell meter, then used over total in whole GiB; a dash while either is missing."""
    used, total = _num(readings.get("cpu/mem.used_gib")), _num(readings.get("cpu/mem.total_gib"))
    if used is None or total is None:
        return "mem —"
    return f"mem {tui_kit.meter(_ratio(used, total), 6)} {round(used)}/{round(total)}G"


def _cpu_cell(number, util, mhz):
    pct = "   —" if util is None else f"{round(util):>3}%"
    ghz = "—" if mhz is None else f"{mhz / 1000:.1f}G"
    return _pad(f"C{number:<3} {pct} {tui_kit.meter(_ratio(util, 100), 6)} {ghz:>5}", CPU_CELL)


def _cpu_grid(readings, numbers, cols):
    """Six rows of cols cells, filled column by column. Past cols * 6 CPUs the last cell counts the CPUs it hides."""
    slots = cols * 6
    rows = []
    for row in range(6):
        cells = []
        for col in range(cols):
            index = col * 6 + row
            if len(numbers) > slots and index == slots - 1:
                text = f"+{len(numbers) - slots + 1} more"
            elif index < len(numbers):
                number = numbers[index]
                text = _cpu_cell(number, _num(readings.get(f"cpu/util.cpu{number}_pct")),
                                 _num(readings.get(f"cpu/freq.policy{number}.cur_mhz")))
            else:
                text = ""
            cells.append(_pad(text, CPU_CELL))
        rows.append("  ".join(cells))
    return rows


def _cpu_cols(width):
    """The per-CPU grid's column count at this terminal width."""
    return max(0, min(4, (width - 2 - 40) // 24))


def _cpu_graph_width(width):
    """The CPU busy graph's width: the pane less the grid and its separator."""
    cols = _cpu_cols(width)
    return width - 2 - (24 * cols - 2) - 1 if cols else width - 2


def graph_blocks(ui, width, height):
    """The multi-row graphs on the frame render() draws, as (top, bottom, left, right) blocks for tui_kit.frame_spans.
    Only the btop main screen has one: the CPU busy graph, six rows under the two header lines and the cpu rule."""
    overlay = ui["mode"] in (SET_EDIT, CONFIRM, HELP, SENDING, ERROR, CURVE_VIEW, CURVE_EDIT)
    if ui["tab"] != 0 or overlay or width < BTOP_MIN_W or height < BTOP_MIN_H or 1 in ui.get("hidden", ()):
        return []
    return [(3, 8, 1, 1 + _cpu_graph_width(width))]


def _btop_cpu_rows(readings, history, width, disp=None):
    """The CPU pane: its rule, then six rows of a busy graph beside the per-CPU grid."""
    cols = _cpu_cols(width)
    grid = _cpu_grid(readings, _cpu_numbers(readings), cols) if cols else None
    graph_w = _cpu_graph_width(width)
    graph = tui_kit.braille_graph(_series(history, "cpu/util.total_pct"), graph_w, 6, 0, 100)
    rows = [tui_kit.box_mid(_cpu_title(readings, width - 5, disp), width, 1)]  # the rule's room: "─¹", the title, " "
    for row in range(6):
        rows.append(f"│{graph[row]}│{grid[row]}│" if cols else f"│{graph[row]}│")
    return rows


def _budget_board(history, keys=_BOARD_KEYS):
    """The per-sample sum of the board draw readings, aligned on their last samples."""
    series = [[n for n in map(_num, _series(history, key)) if n is not None] for key in keys]
    if not series:
        return []
    count = min(len(values) for values in series)
    if count == 0:
        return []
    return [sum(column) for column in zip(*(values[-count:] for values in series))]


def _btop_power_rows(readings, history, width, disp=None):
    """One row per power row, then the sum line with the budget draw graph after it."""
    disp = display({}) if disp is None else disp
    items = _power_items(readings, disp)
    rows = [f"{name:<10}{_whole(limit, ' W'):>6} {tui_kit.meter(_ratio(draw, limit), 14)} {_whole(draw, ' W'):>6}"
            for name, _, limit, draw in items]
    line = _sum_line(items, readings, disp)
    rest = width - len(line) - 2
    if rest >= 1:
        board = _budget_board(history, disp["tui_board_draw"])
        limit_total = _budget_totals(items)[1]
        hi = max(board, default=0) if limit_total is None else limit_total
        line += "  " + _braille_row(board, rest, 0, hi)
    return rows + [line]


def _btop_fan_rows(readings, status, history, width, disp=None):
    """One row per fan not hidden, each with a meter, the driver and a graph; blank rows keep the pane height."""
    disp = display({}) if disp is None else disp
    claims, hidden = _dict(status.get("claims")), _hidden_fans(status)
    _, curves = _policy_profile(status)
    rows = []
    for name, rpm_key, duty_key, unit, idle in disp["tui_fans"]:
        if duty_key in hidden:
            continue
        rpm = _rpm_cell(readings, rpm_key, duty_key, disp["fan_rpm"])
        frac = _ratio(_num(readings.get(duty_key)), 100 if unit == "pct" else 255)
        pct = "—" if frac is None else f"{round(frac * 100)}%"
        prefix = f"{name:<10}{rpm:>9} {tui_kit.meter(frac, 10)} {pct:>4} " \
                 f"{_driven(duty_key, claims, curves, idle):<8} "
        graph = _braille_row(_duty_percent(_series(history, duty_key), unit), width - len(prefix), 0, 100)
        rows.append(_pad(prefix + graph, width))
    return rows + [""] * (len(disp["tui_fans"]) - len(rows))


def _btop_thermal_rows(readings, history, width, disp=None):
    """Eight sensors, the thermal list then the extra list, in two columns of four, each a name, a whole-degree value
    and a graph of its history; a missing sensor is a blank cell."""
    disp = display({}) if disp is None else disp
    cw = (width - 2) // 2
    sensors = (disp["tui_thermals"] + disp["tui_sensors"])[:8]
    cells = [_pad(f"{name:<10}{_whole(_sensor_value(readings, pattern), '°C'):>5} "
                  + _braille_row(_sensor_series(history, pattern), cw - 16, 20, 100), cw)
             for name, pattern in sensors]
    cells += [_pad("", cw)] * (8 - len(cells))
    return [f"{cells[row]}  {cells[row + 4]}" for row in range(4)]


def _btop_gpu_rows(readings, history, width, disp=None):
    """The RTX cards and the B70: a stats row and a utilization graph row for each card."""
    disp = display({}) if disp is None else disp
    rows = []
    for name, util_key, temp_key, (_, limit_key, draw_key), (_, gfx_key, _, gfx_off, mem_off, differ) in disp["tui_gpus"]:
        util = _num(readings.get(util_key))
        cells = [f"{name:<10}util {_whole(util, '%'):>4} {tui_kit.meter(_ratio(util, 100), 8)}",
                 f"{_whole(readings.get(temp_key), '°C'):>5}",
                 f"{_whole(readings.get(draw_key))}/{_whole(readings.get(limit_key))} W",
                 f"gfx {_whole(readings.get(gfx_key)):>5} MHz",
                 f"off {_signed(readings.get(gfx_off))}/{_signed(readings.get(mem_off))}",
                 _gpu_states(readings, differ)]
        rows += [_fit_cells(cells, width), _vram_graph_row(readings, history, name, util_key, width)]
    b70 = disp["tui_b70"]
    busy = _num(readings.get(b70["busy"]))
    cells = [f"{b70['label']:<10}busy {_whole(busy, '%'):>4} {tui_kit.meter(_ratio(busy, 100), 8)}",
             f"{_whole(_hottest(readings, b70['temps']), '°C'):>5}",
             f"{_whole(readings.get(b70['draw']))}/{_whole(readings.get(b70['cap']))} W",
             f"gfx {_whole(readings.get(b70['gfx_clock'])):>5} MHz",
             f"fan {_fan_percent(readings, b70)}"]
    rows += [_fit_cells(cells, width), _vram_graph_row(readings, history, b70["label"], b70["busy"], width)]
    return rows


def _vram_cell(readings, label):
    """A card's VRAM in use under its stats row, in the stats row's columns: the percent under util, the meter under
    its meter, then used over total in GiB right-aligned in 11, so every card's graph starts in one column."""
    used, total = (_num(readings.get(key)) for key in VRAM.get(label, (None, None)))
    if used is None or total is None or total <= 0:
        return f"{'':<10}vram {'—':>4} {tui_kit.meter(None, 8)}  {'—':>11}"
    gib = f"{used / 1024:.1f}/{total / 1024:.1f}G"
    return f"{'':<10}vram {_whole(100 * used / total, '%'):>4} {tui_kit.meter(_ratio(used, total), 8)}  {gib:>11}"


def _vram_graph_row(readings, history, label, busy_key, width):
    """The VRAM cell, then the card's busy graph in the room left; the graph alone when the cell would not leave 8."""
    cell = _vram_cell(readings, label) + "  "
    if width - len(cell) < 8:
        return _braille_row(_series(history, busy_key), width, 0, 100)
    return cell + _braille_row(_series(history, busy_key), width - len(cell), 0, 100)


def _pct(value):
    """A percent for the process list: one decimal below 10, else whole."""
    return f"{value:.1f}" if value < 10 else f"{value:.0f}"


_MEM_UNITS = ("K", "M", "G", "T")


def _mem_human(nbytes):
    """Bytes as K, M, G or T in 1024 steps: one decimal below 10, else whole. A value that rounds to 1024 moves up a unit."""
    value, unit = nbytes / 1024, 0
    while True:
        text = f"{value:.1f}" if value < 10 else f"{value:.0f}"
        if float(text) < 1024 or unit == len(_MEM_UNITS) - 1:
            return f"{text}{_MEM_UNITS[unit]}"
        value, unit = value / 1024, unit + 1


def _proc_header(prog_w):
    return f"{'Pid':>7} {'Program':<{prog_w}} {'Thr':>4} {'User':<8} {'MemB':>5} {'':5} {'Cpu%':>5}"


def _thr_text(threads):
    """The thread count, or thousands with a K past 9999."""
    return str(threads) if threads <= 9999 else f"{threads // 1000}K"


def _proc_graph(hist):
    """The five-cell mini graph; a process that has used no cpu over its history shows a blank graph."""
    if all(value < 0.1 for value in hist):
        return "     "
    return tui_kit.braille_graph(hist, 5, 1, 0, 100)[0]


def _safe_cell(ch):
    """True when ch draws as exactly one terminal cell and is not the frame's own │."""
    return (ch.isprintable() and ch != "│" and unicodedata.east_asian_width(ch) not in ("W", "F")
            and not unicodedata.combining(ch))  # a zero-width format character is already not printable


def _safe_name(name):
    """A process or user name with every character that does not draw as one cell (non-printable, wide, combining or
    zero-width) and the frame's own │ replaced by ?, so it cannot shift or break the frame or the color match."""
    return "".join(ch if _safe_cell(ch) else "?" for ch in name)


def _proc_row(proc, prog_w):
    name = _safe_name(proc["name"])
    user = _safe_name(proc["user"])
    return (f"{proc['pid']:>7} {name[:prog_w]:<{prog_w}} {_thr_text(proc['threads']):>4} {user:<8} "
            f"{_mem_human(proc['rss']):>5} {_proc_graph(proc['hist'])} {_pct(proc['cpu']):>5}")


def _proc_split(model, cells, width, left_w):
    """(act_w, proc_w) when the process list gets its own cell beside the actuators, else None (the layout stays as it was).
    The actuator cell is as wide as the longest text the full-width table draws in it: the header or a row, rstripped."""
    if not isinstance(model.get("procs"), list):
        return None
    cols = _act_cols(cells)
    drawn = ["  " + _columns(ACT_HEADER, cols)] + ["  " + _columns(cell, cols) for cell in cells]
    act_w = max([left_w + 1] + [len(text.rstrip()) for text in drawn])
    proc_w = width - act_w - 3
    return (act_w, proc_w) if proc_w >= PROC_MIN_W else None


def _set_join(line, index, mark):
    """The line with mark at index when a plain rule dash sits there, so a join lines up with the rule above or below."""
    if 0 <= index < len(line) and line[index] == "─":
        return line[:index] + mark + line[index + 1:]
    return line


def _cell_row(left, act_w, right, proc_w):
    return "│" + _pad(left, act_w) + "│" + _pad(right, proc_w) + "│"


def _pane_pair(panes, width, left_w, split_above):
    """(lines, split) for a row of shown panes, each (number, title, rows at a width): two side by side, one across the
    whole width, or none. split says whether the lines end in a two-pane row; split_above, whether the lines above do."""
    if len(panes) == 2:
        (_, left_title, left), (_, right_title, right) = panes
        return _two_col(left_title, left(left_w), right_title, right(width - left_w - 3), width, left_w,
                        mid="┼" if split_above else "┬"), True
    if len(panes) == 1:
        _, title, rows = panes[0]
        rule = _split_rule(title, "", width, "┴" if split_above else "─", left_w)
        return [rule] + [_frame_row(row, width) for row in rows(width - 2)], False
    return [], split_above


def _procs_alone(model, width, room, under, left_w, hidden):
    """The rows under the panes when the actuators are hidden: the process list across the whole width when it is shown
    and the model has one, else blank frame rows; room lines either way."""
    if room <= 0:
        return []
    procs_list = model.get("procs")
    if 8 in hidden or not isinstance(procs_list, list) or room < 2:
        return [_split_rule("", "", width, under, left_w)] + [_frame_row("", width)] * (room - 1)
    prog_w = width - 2 - 40
    rows = [_proc_row(proc, prog_w) for proc in procs_list][:room - 2]
    rows += [""] * (room - 2 - len(rows))
    return ([_split_rule(f"⁸procs ─ {len(procs_list)} ─ by cpu", "", width, under, left_w),
             _frame_row(_proc_header(prog_w), width)] + [_frame_row(row, width) for row in rows])


def _stack_beside_procs(model, stack, width, room, left_w, hidden):
    """The rows under the CPU pane when the actuators are hidden and the process list is shown: the shown panes of
    2 to 5 stacked down the left column, each under its own title rule, and the process list down the right column,
    room lines in all. None when there is no list, no pane to stack, too little width, or the stack would not fit."""
    procs_list = model.get("procs")
    proc_w = width - left_w - 3
    if 8 in hidden or not isinstance(procs_list, list) or not stack or proc_w < PROC_MIN_W or room < 2:
        return None
    left = []  # (title or None, text): a title opens a pane under its own rule, None is one of its rows
    for _, title, rows in stack:
        left += [(title, "")] + [(None, row) for row in rows(left_w)]
    if len(left) > room:
        return None
    left += [(None, "")] * (room - len(left))
    prog_w = proc_w - 40
    right = [_proc_header(prog_w)] + [_proc_row(proc, prog_w) for proc in procs_list]
    lines = [_split_rule(left[0][0], f"⁸procs ─ {len(procs_list)} ─ by cpu", width, "┬", left_w)]
    for index, (title, text) in enumerate(left[1:]):
        cell_r = _pad(right[index] if index < len(right) else "", proc_w)
        if title is None:
            lines.append("│" + _pad(text, left_w) + "│" + cell_r + "│")
        else:
            lines.append("├" + _seg(title, left_w) + "┤" + cell_r + "│")
    return lines


def _btop_body(model, ui, width, avail, disp=None):
    """The btop-style main body: CPU, power | GPUs, fans | thermals, then actuators and the journal.
    The actuator rows take the room left, so the body is avail lines when the actuator list is short.
    With a process list in the model and room beside the actuators, the list fills the right cell of the actuator rows."""
    readings = dict(_readings(model))
    history, status = _dict(model.get("history")), _dict(model.get("status"))
    hidden = set(ui.get("hidden", ()))
    left_w = (width - 3) // 2
    panes = _btop_cpu_rows(readings, history, width, disp) if 1 not in hidden else []
    split_above = False  # whether the lines above end in a split pane pair, whose join the next rule must close
    pairs = (((2, "²power", lambda w: _btop_power_rows(readings, history, w, disp)),
              (3, "³gpus ─ " + _states_covered(readings, disp), lambda w: _btop_gpu_rows(readings, history, w, disp))),
             ((4, "⁴fans", lambda w: _btop_fan_rows(readings, status, history, w, disp)),
              (5, "⁵thermals", lambda w: _btop_thermal_rows(readings, history, w, disp))))
    journal = _journal_block(model, width, "⁷journal") if 7 not in hidden else []
    if 6 in hidden:  # 2 to 5 stack down the left beside the process list, when they fit; else the pairs as usual
        stack = [pane for pair in pairs for pane in pair if pane[0] not in hidden]
        stacked = _stack_beside_procs(model, stack, width, avail - len(panes) - len(journal), left_w, hidden)
        if stacked is not None:
            if journal:
                journal[0] = _set_join(journal[0], left_w + 1, "┴")
            return panes + stacked + journal
    for pair in pairs:
        lines, split_above = _pane_pair([pane for pane in pair if pane[0] not in hidden], width, left_w, split_above)
        panes += lines
    under = "┴" if split_above else "─"
    cells = _actuator_cells(model, ui)
    rows, anchor = _actuator_rows(cells, ui)
    split = _proc_split(model, cells, width, left_w) if 8 not in hidden else None
    if 6 in hidden:
        return panes + _procs_alone(model, width, avail - len(panes) - len(journal), under, left_w, hidden) + journal
    room = avail - len(panes) - 2 - len(journal)
    shown = _window(rows, anchor, room)
    shown += [""] * max(room - len(shown), 0)
    if split is None:
        table = [_split_rule("⁶" + _filter_title(ui), "", width, under, left_w),
                 _frame_row("  " + _columns(ACT_HEADER, _act_cols(cells)), width)]
        return panes + table + [_frame_row(row, width) for row in shown] + journal
    act_w, proc_w = split
    procs_list = model["procs"]
    prog_w = proc_w - 40
    rule = _split_rule("⁶" + _filter_title(ui), f"⁸procs ─ {len(procs_list)} ─ by cpu", width, "┬", act_w)
    table = [_set_join(rule, left_w + 1, under) if split_above else rule,
             _cell_row("  " + _columns(ACT_HEADER, _act_cols(cells)), act_w, _proc_header(prog_w), proc_w)]
    if journal:
        journal[0] = _set_join(journal[0], act_w + 1, "┴")
    proc_rows = [_proc_row(proc, prog_w) for proc in procs_list]
    body = [_cell_row(row, act_w, proc_rows[index] if index < len(proc_rows) else "", proc_w)
            for index, row in enumerate(shown)]
    return panes + table + body + journal


def _plugin_body(model, ui, width, avail):
    plugins = _plugins(model)
    names = [name for name, _ in plugins]
    selected = _current(names, ui["psel"])
    actuator_keys = [key for key, _ in _actuator_items(model)]
    rows, anchor = [], 0
    for name, entry in plugins:
        keys = sum(1 for key in actuator_keys if key.split("/", 1)[0] == name)
        if name == selected:
            anchor = len(rows)
        switch = "off" if entry.get("state") in ("off", "skipped") else "on"
        cells = (name, _show(entry.get("state")), str(keys), _show(entry.get("error")), switch)
        rows.append(("▶ " if name == selected else "  ") + _columns(cells, PLUGIN_COLS))
    head = [_rule("plugins", width), _fit("  " + _columns(PLUGIN_HEADER, PLUGIN_COLS), width)]
    return head + _window(rows, anchor, avail - len(head))


def _journal_tab(model, ui, width, avail):
    """The daemon journal newest first, then the this-session rule and this TUI's own lines. When the
    screen is short, the daemon lines give way first so the session section stays visible."""
    session = [_rule("this session", width)] + [_fit(line, width) for line in ui["journal"]]
    session = session[-avail:] if avail > 0 else []
    daemon = [_fit(_journal_line(entry), width) for entry in reversed(_journal_entries(model))]
    if not daemon and model.get("journal_error"):
        daemon = [_fit(f"journal: {model['journal_error']}", width)]
    return daemon[:max(avail - len(session), 0)] + session


def _set_lines(form, width):
    focus = form.get("focus", 0)

    def mark(index):
        return "▶" if focus == index else " "

    lines = [f"now {form.get('now')}   stock {form.get('stock')}   range {form.get('range')}",
             f"{mark(0)} value  [{form.get('value', '')}_]",
             f"{mark(1)} [{'x' if form.get('persist') else ' '}] persist",
             f"{mark(2)} reason [{form.get('reason', '')}]"]
    take = form.get("take")
    if isinstance(take, list) and take:  # the keys this Set adds to manage before it is sent
        text = f"this Set takes control: adds {', '.join(take)} to manage"
        lines[1:1] = [text[i:i + max(width - 4, 1)] for i in range(0, len(text), max(width - 4, 1))]
    if form.get("error"):
        lines.append(f"! {form['error']}")
    number = parse_int(form.get("value", ""))
    if number is not None:  # the live preview: exactly the request Enter would confirm
        request, _ = _set_request(form, number)
        text = "will send " + json.dumps(request, sort_keys=True)
        chunk = max(width - 4, 1)
        lines += [text[i:i + chunk] for i in range(0, len(text), chunk)]
        lines.append("[ Enter confirm ]  [ Esc ]")
    return lines


def _confirm_lines(confirm, width):
    summary = confirm.get("summary")  # a curve write shows its entry, never the whole doc
    text = summary or json.dumps(confirm.get("request", {}), sort_keys=True)
    chunk = max(width - 4, 1)
    head = [] if summary else ["will send:"]
    lines = head + [text[i:i + chunk] for i in range(0, len(text), chunk)]
    if confirm.get("warn"):
        lines.append(f"! {confirm['warn']}")
    lines.append("[ Enter confirm ]  [ Esc ]")
    return lines


def _not_driven(req):
    """Why the policy does not drive a curve on a key with this request, or None when it does. No request means the
    key is not managed (policy.py skips it); a kind outside DRIVEN_KINDS holds the key."""
    if not isinstance(req, dict):
        return "not driven: not managed"
    kind = req.get("kind")
    return None if kind in DRIVEN_KINDS else f"not driven: {kind}"


def _curve_view_lines(curve):
    """The curve view: the profile and this key's curve, or why there is none. Never raises on a malformed entry."""
    if curve.get("loaded") is None:
        return ["config unreadable"]
    profile, table = _policy_profile(curve["loaded"][1])
    if profile is None:
        return ["no active policy profile"]
    entry = _curve_entry(table, curve["key"])
    if not _curve_input_ok(entry):
        return [f"no curve for {curve['key']} in profile {profile}"] + _inert_lines(curve)
    raw = entry.get("points")
    pairs = [p for p in raw if isinstance(p, list) and len(p) == 2] if isinstance(raw, list) else []
    points = " ".join(f"{_show(x)}:{_show(y)}" for x, y in pairs) or "—"
    hyst, hold = entry.get("hysteresis"), entry.get("hold_s")
    return [f"profile {profile}", f"input {entry['input']}",
            f"hysteresis {'none' if _num(hyst) is None else _show(hyst)}",
            f"hold_s {'none' if _num(hold) is None else _show(hold)}", f"points {points}"] + _inert_lines(curve)


def _inert_lines(curve):
    """The not-driven warning under a curve view: a saved curve does nothing while it holds."""
    why = curve.get("not_driven")
    return [] if why is None else [f"! {why}: a saved curve does nothing until the key is managed and its request is none, transient or hold"]


def _curve_edit_lines(form):
    labels = (("input", "input"), ("hysteresis", "hysteresis (blank = none)"), ("hold_s", "hold_s (blank = none)"),
              ("points", "points x:y ..."))
    focus = form.get("focus", 0)
    lines = [f"{'▶' if focus == index else ' '} {label} [{form.get(field, '')}]"
             for index, (field, label) in enumerate(labels)]
    if form.get("error"):
        lines.append(f"! {form['error']}")
    lines.append("[ Enter review ]  [ Esc ]")
    return lines


def _overlay(ui, width):
    if ui["mode"] in (CURVE_VIEW, CURVE_EDIT):
        curve = ui.get("curve") or {}
        title = f"curve {curve.get('key', '?')}"
        lines = _curve_edit_lines(curve.get("form") or {}) if ui["mode"] == CURVE_EDIT else _curve_view_lines(curve)
    elif ui["mode"] == SET_EDIT:
        form = ui["form"] or {}
        title, lines = f"set {form.get('key', '?')}", _set_lines(form, width)
    elif ui["mode"] == CONFIRM:
        title, lines = "confirm", _confirm_lines(ui["confirm"] or {}, width)
    elif ui["mode"] == SENDING:
        title, lines = "sending", [f"sending {ui.get('pending') or '?'}"]
    elif ui["mode"] == ERROR:
        error = ui.get("error") or {}
        title = "error"
        lines = [f"{error.get('what', '?')} failed", str(error.get("text", "")), "[ Enter ]  [ Esc ]"]
    else:
        title, lines = "help", list(HELP_LINES)
    return [_rule(title, width)] + [_frame_row(line, width) for line in lines]


def _live(model):
    if model.get("error"):
        return f"● stale {_show(model.get('stale_s'))}s: {model['error']}"
    if model.get("status") is None:
        return "○ no data yet"
    return "● live"


def _trip(value):
    if value is None:
        return "—"
    return "yes" if value else "none"


def _main_head(model, width):
    """The main screen's two header lines: the title box top, then the status line."""
    status = _dict(model.get("status"))
    plugins = _plugins(model)
    running = sum(1 for _, entry in plugins if entry.get("state") == "running")
    budget = _dict(status.get("budget"))
    policy = "on" if "policy" in _dict(status.get("clients")) else "off"
    commit = status.get("commit")
    commit = commit[:7] if isinstance(commit, str) else NOT_REPORTED
    tick = status.get("tick_s")
    tick = NOT_REPORTED if tick is None else f"{_show(tick)}s"
    drift = "configured" if "drift" in _dict(status.get("clients")) else "absent"
    period = _dict(model.get("ui")).get("period", 1.0)
    refresh = f"{period:g}"
    left = f"╭ boardctl ─ {_show(model.get('host'))} ─ {commit} ─ tick {tick} ─ refresh {refresh}s "
    right = f" {_show(model.get('clock'))} {_show(model.get('zone'))} ╮"
    fill = max(width - len(left) - len(right), 0)
    line = (f"{_live(model)}  plugins {running}/{len(plugins)}  budget {_show(status.get('budget_w'))} W "
            f"{_show(budget.get('state'))}  policy {policy}  drift {drift}  "
            f"trip {_trip(status.get('tripped'))}")
    return [_pad(left + "─" * fill + right, width), _frame_row(line, width)]


def _key_bar(width):
    text = f"╰ {FOOTERS[BROWSE]} "
    return _pad(text + "─" * max(width - len(text) - 1, 0) + "╯", width)


def _head(model, ui):
    status = _dict(model.get("status"))
    plugins = _plugins(model)
    running = sum(1 for _, entry in plugins if entry.get("state") == "running")
    live = _live(model)
    budget = _dict(status.get("budget"))
    tabs = " ".join(f"[{i + 1} {name}]" if i == ui["tab"] else f" {i + 1} {name} "
                    for i, name in enumerate(TABS))
    return [
        f"╭ boardctl ─ {_show(model.get('host'))} ─ refresh {ui.get('period', 1.0):g}s ─ {_show(model.get('clock'))} ╮",
        f"│ {live}  plugins {running}/{len(plugins)}  budget {_show(budget.get('state'))}"
        f"  tripped {_show(status.get('tripped'))}",
        f"│ {tabs}",
    ]


def render(model, width, height):
    """The frame as plain lines, at most height lines, each exactly width characters."""
    width, height = max(int(width), 1), max(int(height), 1)
    ui = model.get("ui")
    if not isinstance(ui, dict) or "mode" not in ui:
        ui = new_state()
    mode = ui["mode"]
    overlay = mode in (SET_EDIT, CONFIRM, HELP, SENDING, ERROR, CURVE_VIEW, CURVE_EDIT)
    main = ui["tab"] == 0 and not overlay
    disp = display(model.get("status"))
    head = _main_head(model, width) if main else _head(model, ui)
    avail = height - len(head) - 1
    if overlay:
        body = _overlay(ui, width)
    elif ui["tab"] == 1:
        body = _plugin_body(model, ui, width, avail)
    elif ui["tab"] == 2:
        body = _journal_tab(model, ui, width, avail)
    elif width >= BTOP_MIN_W and height >= BTOP_MIN_H:
        body = _btop_body(model, ui, width, avail, disp)
    else:
        body = _main_body(model, ui, width, avail, disp)
    footer = _key_bar(width) if mode == BROWSE else FOOTERS[mode]
    lines = head + body[:max(avail, 0)] + [footer]
    return [_pad(line, width) for line in lines[:height]]


# ---------------------------------------------------------------- color

FRAME_CHARS = "┌┐└┘╭╮╰╯├┤│┬┴┼─"
ROLES = ("frame", "ok", "warn", "bad", "dim", "sel")
TEMP_WARN_C = 80
TEMP_HOT_C = 90
BAR_WARN = 0.7
BAR_HOT = 0.9
_TRIP = re.compile(r"trip (none|yes)")
_POLICY = re.compile(r"policy (on|off)")
_DRIFT = re.compile(r"drift (configured|absent)")
_BUDGET = re.compile(r"budget (\S+) W (\S+)")
_BAR_RUN = re.compile(r"(?<![█░])[█░]+(?![█░])")
_BAR_SHAPE = re.compile(r"█*░*")
_FAN = re.compile(r"(?:pwm +\S+|\d+%) +(policy|boardctl|bios|factory|service)")
_TEMP = re.compile(r"(\d+)°C(?: [▁▂▃▄▅▆▇█]+)?")
_JOURNAL_TS = re.compile(r"│(\d\d:\d\d:\d\d)")
_STALE = re.compile(r"● stale.*?(?=  |\Z)")
_COVERED = re.compile(r"offset states covered \S+")
_PROC_HEAD = f"{'Pid':>7} Program"  # the process list's header text, drawn inside its cell


def gradient_colors(ncolors):
    """The color of each braille, meter and process gradient role: 256-color codes, or the basic roles on a smaller palette."""
    if ncolors >= 256:
        return {"g0": 46, "g1": 118, "g2": 190, "g3": 226, "g4": 208, "g5": 196,
                "f0": 237, "f1": 239, "f2": 241, "f3": 243, "f4": 65, "f5": 71,
                "n0": 252, "n1": 250, "n2": 248, "n3": 246, "n4": 244, "n5": 242}
    return {"g0": "ok", "g1": "ok", "g2": "warn", "g3": "warn", "g4": "bad", "g5": "bad",
            "f0": "dim", "f1": "dim", "f2": "dim", "f3": "dim", "f4": "ok", "f5": "ok",
            "n0": "dim", "n1": "dim", "n2": "dim", "n3": "dim", "n4": "dim", "n5": "dim"}


def gradient_attrs(attrs, ncolors, init_pair, color_pair, number):
    """Give each gradient role an attr: its own color pair after pair `number` at 256 colors, else the basic role's."""
    for role, color in gradient_colors(ncolors).items():
        if isinstance(color, int):
            number += 1
            init_pair(number, color, -1)
            attrs[role] = color_pair(number)
        else:
            attrs[role] = attrs[color]
    return attrs


def _each(line, text, role):
    """A span for every place text occurs in line."""
    found = []
    at = line.find(text)
    while at >= 0:
        found.append((at, at + len(text), role))
        at = line.find(text, at + 1)
    return found


def _text_span(line, at, out):
    """The text between the frame chars around index at, trailing spaces excluded."""
    start = line.rfind("│", 0, at) + 1
    end = line.find("│", at)
    end = len(line) if end < 0 else end
    size = len(line[start:end].rstrip(" "))
    if size:
        out.append((start, start + size, "dim"))


def _bars(line, out, disp=None):
    disp = display({}) if disp is None else disp
    for match in _BAR_RUN.finditer(line):
        run = match.group()
        if len(run) != BAR_W or not _BAR_SHAPE.fullmatch(run):
            continue
        filled = run.count("█")
        if filled:
            frac = filled / BAR_W
            out.append((match.start(), match.start() + filled,
                        "ok" if frac < disp["tui_bar_warn"] else "warn" if frac < disp["tui_bar_hot"] else "bad"))
        if filled < BAR_W:
            out.append((match.start() + filled, match.end(), "dim"))


def _temps(line, out, disp=None):
    disp = display({}) if disp is None else disp
    for match in _TEMP.finditer(line):
        temp = float(match.group(1))
        out.append((match.start(), match.end(),
                    "ok" if temp < disp["tui_temp_warn_c"] else "warn" if temp < disp["tui_temp_hot_c"] else "bad"))


def _selected_row(line, out):
    first = next((i for i, ch in enumerate(line) if ch not in FRAME_CHARS), None)
    if first is None or line[first] != "▶":
        return
    bar = line.find("│", first)  # the selection ends at its own cell's edge, never in the cell beside it
    end = len((line[:bar] if bar >= 0 else line).rstrip(" "))
    if end > first:
        out.append((first, end, "sel"))


def spans(line, disp=None):
    """Color spans of one line of plain text as (start, end, role). Later spans win where they overlap."""
    out = [(i, i + 1, "frame") for i, ch in enumerate(line) if ch in FRAME_CHARS]
    out += _each(line, "—", "dim")
    out += _each(line, "● live", "ok")
    stale = _STALE.search(line)
    if stale:
        out.append((stale.start(), stale.end(), "bad"))
    out += _each(line, "○ no data yet", "dim")
    trip = _TRIP.search(line)
    if trip:
        out.append((trip.start(1), trip.end(1), "ok" if trip.group(1) == "none" else "bad"))
    policy = _POLICY.search(line)
    if policy:
        out.append((policy.start(1), policy.end(1), "ok" if policy.group(1) == "on" else "dim"))
    drift = _DRIFT.search(line)
    if drift:
        out.append((drift.start(1), drift.end(1), "ok" if drift.group(1) == "configured" else "dim"))
    budget = _BUDGET.search(line)
    if budget:
        out.append((budget.start(2), budget.end(2), "ok" if budget.group(2) == "enforcing" else "warn"))
    out += _each(line, "P0=P2", "ok") + _each(line, "P0≠P2", "warn")
    out += [(m.start(1), m.end(1), "frame" if m.group(1) == "policy" else "dim") for m in _FAN.finditer(line)]
    _bars(line, out, disp)
    _temps(line, out, disp)
    if line.startswith("│sum "):
        _text_span(line, 1, out)
    covered = _COVERED.search(line)
    if covered and "│" in line:
        _text_span(line, covered.start(), out)
    elif covered:                       # a rule title has no │ cell: dim the phrase only
        out.append((covered.start(), covered.end(), "dim"))
    out += [(m.start(1), m.end(1), "dim") for m in _JOURNAL_TS.finditer(line)]
    _selected_row(line, out)
    return out


def _fade(index, count):
    """How far down the process list row index sits: 0 at the top, up to 99 at the bottom."""
    return index * 100 // count


def _heat_role(value, fade):
    """btop's heat color for a 0..100 value on a row: the hot gradient when the value outruns the row's fade,
    else the dark fade gradient f0..f5."""
    val = min(value, 100) + 100 - fade
    if val >= 100:
        return tui_kit.level_role((val - 100) / 100)
    return f"f{min(5, val * 6 // 100)}"


def _plain_role(fade):
    """The pid and user shade: bright at the top of the list, dark at the bottom."""
    return f"n{min(5, fade * 6 // 100)}"


def _proc_spans(line, c0, prog_w, proc, fade):
    """The colored spans of one process row, whose cell starts at column c0 (the Pid column). Trailing and leading pad excluded."""
    thr_at = 9 + prog_w  # the Thr field's start; the layout is 8 + prog_w + 1 + 4 + 1 + 8 + 1 + 5 + 1 + 5 + 1 + 5
    user_at = thr_at + 5
    memb_at = user_at + 9
    graph_at = memb_at + 6
    cpu_at = graph_at + 6
    cpu = _heat_role(round(proc["cpu"]), fade)
    fields = ((0, 7, _plain_role(fade)), (8, prog_w, cpu),
              (thr_at, 4, _heat_role(proc["threads"] // 3, fade)),
              (user_at, 8, _plain_role(fade)), (memb_at, 5, _heat_role(round(proc["mem"]), fade)),
              (graph_at, 5, cpu), (cpu_at, 5, cpu))
    out = []
    for offset, width, role in fields:
        text = line[c0 + offset:c0 + offset + width]
        stripped = text.strip(" ")
        if stripped:
            begin = c0 + offset + len(text) - len(text.lstrip(" "))
            out.append((begin, begin + len(stripped), role))
    return out


def proc_spans(frame, procs):
    """One list of (start, end, role) spans per frame line, for the process rows the btop screen draws.
    The header row is found by its text; the rows below it are read in order, one per procs entry, while the cell
    still holds a process row. An empty procs, or a frame with no process header, gives an empty list per line."""
    out = [[] for _ in frame]
    head = next((i for i, line in enumerate(frame) if _PROC_HEAD in line), None)
    if head is None or not procs:
        return out
    c0 = frame[head].index(_PROC_HEAD)
    prog_w = frame[head].index("Thr", c0) - c0 - 10
    drawn = []  # (row, proc) for each process row the pane draws, in order
    for index, proc in enumerate(procs):
        row = head + 1 + index
        if row >= len(frame) or not frame[row][c0:c0 + 7].strip().isdigit():
            break
        drawn.append((row, proc))
    for index, (row, proc) in enumerate(drawn):
        out[row] = _proc_spans(frame[row], c0, prog_w, proc, _fade(index, len(drawn)))
    return out


# ---------------------------------------------------------------- curses loop

def _draw(stdscr, model, state, attrs=None):
    height, width = stdscr.getmaxyx()
    disp = display(model.get("status"))
    frame = render(dict(model, ui=state), width, height)
    graded = tui_kit.frame_spans(frame, graph_blocks(state, width, height)) if attrs else []
    procs_graded = proc_spans(frame, model.get("procs") or []) if attrs else []
    stdscr.erase()
    for row, line in enumerate(frame):
        try:
            stdscr.addnstr(row, 0, line, max(width - 1, 0))
            for start, end, role in (spans(line, disp) + graded[row] + procs_graded[row] if attrs else []):
                end = min(end, width - 1)
                if start < end and role in attrs:
                    stdscr.chgat(row, start, end - start, attrs[role])
        except curses.error:
            log.debug("row not drawn")
    stdscr.refresh()


def _run(stdscr, client, store, host, period, want_color=False):
    try:
        curses.curs_set(0)
    except curses.error:
        log.debug("cursor not hidden")
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(25)
    attrs = None
    if want_color and curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            log.debug("terminal has no default colors")
        attrs = {}
        colors = (("frame", curses.COLOR_CYAN), ("ok", curses.COLOR_GREEN), ("warn", curses.COLOR_YELLOW),
                  ("bad", curses.COLOR_RED), ("dim", curses.COLOR_WHITE), ("sel", curses.COLOR_YELLOW))
        for number, (role, fg) in enumerate(colors, start=1):
            curses.init_pair(number, fg, -1)
            attrs[role] = curses.color_pair(number)
        gradient_attrs(attrs, curses.COLORS, curses.init_pair, curses.color_pair, len(colors))
        attrs["dim"] |= curses.A_DIM
        attrs["sel"] |= curses.A_BOLD
    state, model = new_state(), new_model(host)
    state["period"] = 1.0 if period is None else period
    from_status = period is None  # the refresh time comes from the first status reply
    sampler = procs.Sampler()
    last_poll = None
    while not state["quit"]:
        now = time.monotonic()
        if due(last_poll, now, state["period"]):
            poll(client, model, now, time.time())
            model["procs"] = sampler.update()
            last_poll = now
            if from_status and isinstance(model.get("status"), dict):
                state["period"] = start_period(None, model["status"])
                from_status = False
        _draw(stdscr, model, state, attrs)
        stdscr.timeout(max(1, int(state["period"] * 1000)))
        code = stdscr.getch()
        if code == -1:
            continue
        state, request = handle_key(state, code, model)
        form = state["form"]
        if state["mode"] == SET_EDIT and form is not None and "take" not in form:
            form["take"] = _take_keys(store, form["key"])  # read once when the Set dialog opens
        curve = state.get("curve")
        if state["mode"] == CURVE_VIEW and curve is not None and not curve["read"]:
            curve["read"] = True  # the config store is read once when the curve view opens
            curve["loaded"] = _store_doc(store)
        if request is not None:
            _draw(stdscr, model, state, attrs)  # the SENDING frame is on screen before the send blocks
            send(client, request, state, model["clock"], store)


def main(argv=None):
    parser = argparse.ArgumentParser(description="boardctl terminal dashboard")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--period", type=float, default=None)
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args(argv)
    if args.period is not None and args.period <= 0:
        parser.error("--period must be positive")
    if args.period is not None and args.period > PERIOD_MAX_S:
        parser.error(f"--period must be at most {PERIOD_MAX_S} seconds")  # past it the curses timeout overflows
    host = socket.gethostname().split(".")[0]
    want_color = not args.no_color and not os.environ.get("NO_COLOR")
    curses.wrapper(_run, Client(args.socket), config.VaultStore(), host, args.period, want_color)
    return 0


if __name__ == "__main__":
    from userspace.boardctl import logs
    # A line on the terminal would spoil the screen, so lines go to stderr only when it is sent elsewhere (2>file).
    logs.start("tui", stream=open(os.devnull, "w") if sys.stderr.isatty() else None)
    raise SystemExit(main())
