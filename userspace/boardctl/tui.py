"""boardctl terminal dashboard: a btop-class view of the daemon, run by hand.

Class Feature. Its switch is run it or quit it. Nothing imports this module. It imports from boardctl only
config, to read the config entry read-only: Client and ClientError are copied from history.py, not imported.
Run: python3 -m userspace.boardctl.tui [--socket PATH] [--period 1.0] [--no-color]

It reads the daemon's Unix socket as the write-group user. It sends only the ops status, list, set, clear,
plugin, journal and config_put (config_put only ahead of a set that takes control of an unmanaged key), and a
write is sent only after an Enter in CONFIRM.

State model (one thread; the only timer is the curses input timeout of --period):
- BROWSE: the default. s opens SET_EDIT on the selected actuator and c opens CONFIRM with a clear
  request. On the plugins tab (2), p opens CONFIRM with a toggle for the selected plugin. / opens FILTER,
  a toggles all keys (the actuators show only claimed keys by default), ? opens HELP, q quits. Tab cycles
  the tabs, 1 2 3 pick one, up and down move the selection.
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
- Refresh: status and list are polled only when due(last_poll, now, period) holds, on the monotonic
  clock. Any other key between polls only re-renders, so a dead socket never stalls a keystroke.

Invariants (pinned by test_tui.py):
- T1 a write is produced only by an Enter in CONFIRM, one write per such Enter.
- T2 the object sent equals the object shown in CONFIRM, and a set value is an int.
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
import math
import os
import re
import socket
import time

from userspace.boardctl import config

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S = 2.0
REPLY_CAP = 1 << 20
_INF = float("inf")

HISTORY_LEN = 60
JOURNAL_LEN = 500
MAX_REASON = 200
MAX_FILTER = 80
TABS = ("main", "plugins", "journal")
BROWSE, FILTER, SET_EDIT, CONFIRM, HELP = "BROWSE", "FILTER", "SET_EDIT", "CONFIRM", "HELP"
SENDING, ERROR = "SENDING", "ERROR"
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
    ("B70", "xe-b70/fan_rpm", "xe-b70/fan", "pwm", "driver"),
    ("Blackwell", "nvml-fan/blackwell_fan_rpm", "nvml-fan/blackwell_fan", "pct", "driver"),
    ("Ada", "nvml-fan/ada_fan_rpm", "nvml-fan/ada_fan", "pct", "driver"),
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
    BROWSE: "s set  c clear  p plugin  / filter  a all keys  ↑↓ select  tab panes  ? help  q quit",
    SET_EDIT: "Tab field  Space persist  Enter review  Esc cancel",
    CONFIRM: "Enter confirm  Esc cancel",
    FILTER: "type to filter  Enter keep  Esc clear",
    HELP: "any key returns",
    SENDING: "sending…",
    ERROR: "Enter or Esc close",
}
HELP_LINES = (
    "BROWSE    s set  c clear  p plugin (on tab 2)  / filter  a all keys  ? help  q quit",
    "          Tab or 1 2 3 pick a pane; up and down move the selection",
    "SET_EDIT  Tab next field  Space toggles persist  Enter review  Esc cancel",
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
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(TIMEOUT_S)
                sock.connect(self.path)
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
            errors.append(f"{op}: {exc}")
            continue
        model[op] = reply
        if op == "list":
            record_history(model["history"], _dict(reply).get("readings"))
    try:
        reply = client.call({"op": "journal", "n": JOURNAL_POLL})
    except ClientError as exc:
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
            "form": None, "confirm": None, "pending": None, "error": None, "journal": [], "quit": False}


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
    except (config.ConfigError, OSError):
        return None
    return sig, doc


def _take_keys(store, key):
    """The take-control keys for a Set dialog on key: [] when managed, None when the store cannot be read."""
    loaded = _store_doc(store)
    return None if loaded is None else take_control(loaded[1], key)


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
    elif code == ord("?"):
        state["mode"] = HELP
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
        state["pending"] = describe(confirm["request"])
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
                  SENDING: _sending, ERROR: _error}


def handle_key(state, key, model):
    """Apply one key. Returns (state, request) where request is the object to send, or None."""
    code = _code(key)
    if state["mode"] == BROWSE:
        return _browse(state, code, model)
    return _MODE_HANDLERS[state["mode"]](state, code)


def describe(request):
    op = request.get("op")
    if op == "set":
        return f"set {request.get('key')} {_show(request.get('value'))}"
    if op == "clear":
        return f"clear {request.get('key')}"
    if op == "plugin":
        return f"plugin {request.get('name')} {'on' if request.get('enabled') else 'off'}"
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
    what = describe(request)
    state["pending"] = None
    if request.get("op") == "set" and _take_control(client, request, state, clock, store, what):
        return
    try:
        reply = client.call(request)
    except ClientError as exc:
        add_journal(state, f"{clock} {what} {exc}")
        state["mode"] = ERROR
        state["error"] = {"what": what, "text": str(exc)}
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


def _thermal_rows(readings, history):
    cells = [_sensor_cell(name, readings, history, pattern) for name, pattern in THERMALS]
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


def _power_rows(readings):
    rows, values = [], {}
    cpu_draw = _cpu_package_draw(readings)
    for name, limit_key, draw_key in POWER:
        limit = _num(readings.get(limit_key))
        draw = cpu_draw if CPU_PACKAGE_POWER.match(draw_key) else _num(readings.get(draw_key))
        filled = 0
        if limit is not None and limit > 0 and draw is not None:
            filled = min(BAR_W, max(0, round(BAR_W * draw / limit)))
        bar = "█" * filled + "░" * (BAR_W - filled)
        rows.append(f"{name:<10}{_whole(limit, ' W'):>6} {bar} {_whole(draw, ' W'):>6}")
        values[name] = (limit, draw)
    # The budget rule in budget.py is Blackwell + Ada + PL2 <= budget_w, so the limit sums those three.
    # CPU PL1 and PL2 read the same package draw, so the draw takes it once.
    limit_total = _total([values[name][0] for name in ("Blackwell", "Ada", "CPU PL2")])
    draw_total = _total([values[name][1] for name in ("Blackwell", "Ada", "CPU PL2")])
    rows.append(f"sum {_whole(draw_total)} of {_whole(limit_total)} W · EcoFlow in "
                f"{_whole(readings.get('ecoflow/input_watts'))} W")
    return rows


def _hidden_fans(status):
    """The duty keys the operator hid from the fans pane (clients.ui.hide_fans). Malformed parts hide nothing."""
    keys = _dict(_dict(status.get("clients")).get("ui")).get("hide_fans")
    if not isinstance(keys, list):
        return set()
    return {key for key in keys if isinstance(key, str)}


def _fan_rows(readings, claims, history, hidden=()):
    """One row per fan not in hidden, then blank rows, so the pane keeps its height for every fan in FANS."""
    rows = []
    for name, rpm_key, duty_key, unit, idle in FANS:
        if duty_key in hidden:
            continue
        driven = "policy" if duty_key in claims else idle
        rpm = "—" if rpm_key is None else _whole(readings.get(rpm_key), " rpm")
        duty = _whole(readings.get(duty_key), "%" if unit == "pct" else "")
        spark = _spark(history.get(rpm_key or duty_key))
        rows.append(f"{name:<10}{rpm:>9}  pwm {duty:>3}  {driven:<6} {spark:<{SPARK_W}}")
    return rows + [""] * (len(FANS) - len(rows))


def _gpu_rows(readings):
    rows = []
    for name, gfx, mem, gfx_off, mem_off, differ in GPUS:
        differs = _num(readings.get(differ))
        states = "—" if differs is None else ("P0≠P2" if differs else "P0=P2")
        rows.append(f"{name:<10} gfx {_whole(readings.get(gfx)):>5} MHz  mem {_whole(readings.get(mem)):>5}"
                    f"  off {_signed(readings.get(gfx_off))}/{_signed(readings.get(mem_off))}  {states}")
    fan = _num(readings.get("xe-b70/fan"))
    fan_pct = None if fan is None else _num(fan * 100 / 255)  # _num drops an overflow to inf
    fan_cell = "—" if fan_pct is None else f"{round(fan_pct)}%"
    rows.append(f"{'B70':<10} gfx {_whole(readings.get('xe-b70-power/gt_act_mhz')):>5} MHz  cap "
                f"{_whole(readings.get('xe-b70-power/power_cap_w'), ' W')}  fan {fan_cell}")
    rows.append(f"offset states covered {_whole(readings.get('nvml-gpu/ada_offset_states_covered'))}/2")
    return rows


def _word(value):
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _clock(ts):
    number = _num(ts)
    if number is None:
        return "--:--:--"
    try:
        return time.strftime("%H:%M:%S", time.localtime(number))
    except (OverflowError, OSError, ValueError):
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


def _journal_block(model, width):
    """The main screen's journal pane: the two newest daemon entries, newest first; the error when there are none."""
    entries = _journal_entries(model)
    if entries:
        lines = [_journal_line(entry) for entry in reversed(entries[-2:])]
    elif model.get("journal_error"):
        lines = [f"journal: {model['journal_error']}"]
    else:
        lines = []
    return [_rule("journal", width)] + [_frame_row(line, width) for line in lines]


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


def _main_body(model, ui, width, avail):
    status = _dict(model.get("status"))
    readings = dict(_readings(model))
    history = _dict(model.get("history"))
    power = _power_rows(readings)
    fans = _fan_rows(readings, _dict(status.get("claims")), history, _hidden_fans(status))
    left_w = _pane_left(power + fans, width)
    panes = (_two_col("power budget", power, "thermals", _thermal_rows(readings, history), width, left_w)
             + _two_col("fans", fans, "GPUs", _gpu_rows(readings), width, left_w, mid="┼"))
    cells = _actuator_cells(model, ui)
    rows, anchor = _actuator_rows(cells, ui)
    table = [_split_rule(_filter_title(ui), "", width, "┴", left_w),
             _frame_row("  " + _columns(ACT_HEADER, _act_cols(cells)), width)]
    journal = _journal_block(model, width)
    room = avail - len(panes) - len(table) - len(journal)
    return panes + table + [_frame_row(row, width) for row in _window(rows, anchor, room)] + journal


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
    text = json.dumps(confirm.get("request", {}), sort_keys=True)
    chunk = max(width - 4, 1)
    lines = ["will send:"] + [text[i:i + chunk] for i in range(0, len(text), chunk)]
    if confirm.get("warn"):
        lines.append(f"! {confirm['warn']}")
    lines.append("[ Enter confirm ]  [ Esc ]")
    return lines


def _overlay(ui, width):
    if ui["mode"] == SET_EDIT:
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
    left = f"┌ boardctl ─ {_show(model.get('host'))} ─ {commit} ─ tick {tick} "
    right = f" {_show(model.get('clock'))} {_show(model.get('zone'))} ┐"
    fill = max(width - len(left) - len(right), 0)
    line = (f"{_live(model)}  plugins {running}/{len(plugins)}  budget {_show(status.get('budget_w'))} W "
            f"{_show(budget.get('state'))}  policy {policy}  drift {drift}  "
            f"trip {_trip(status.get('tripped'))}")
    return [_pad(left + "─" * fill + right, width), _frame_row(line, width)]


def _key_bar(width):
    text = f"└ {FOOTERS[BROWSE]} "
    return _pad(text + "─" * max(width - len(text) - 1, 0) + "┘", width)


def _head(model, ui):
    status = _dict(model.get("status"))
    plugins = _plugins(model)
    running = sum(1 for _, entry in plugins if entry.get("state") == "running")
    live = _live(model)
    budget = _dict(status.get("budget"))
    tabs = " ".join(f"[{i + 1} {name}]" if i == ui["tab"] else f" {i + 1} {name} "
                    for i, name in enumerate(TABS))
    return [
        f"┌ boardctl ─ {_show(model.get('host'))} ─ {_show(model.get('clock'))} ┐",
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
    overlay = mode in (SET_EDIT, CONFIRM, HELP, SENDING, ERROR)
    main = ui["tab"] == 0 and not overlay
    head = _main_head(model, width) if main else _head(model, ui)
    avail = height - len(head) - 1
    if overlay:
        body = _overlay(ui, width)
    elif ui["tab"] == 1:
        body = _plugin_body(model, ui, width, avail)
    elif ui["tab"] == 2:
        body = _journal_tab(model, ui, width, avail)
    else:
        body = _main_body(model, ui, width, avail)
    footer = _key_bar(width) if mode == BROWSE else FOOTERS[mode]
    lines = head + body[:max(avail, 0)] + [footer]
    return [_pad(line, width) for line in lines[:height]]


# ---------------------------------------------------------------- color

FRAME_CHARS = "┌┐└┘├┤│┬┴┼─"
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
_FAN = re.compile(r"pwm +\S+ +(policy|bios|driver)")
_TEMP = re.compile(r"(\d+)°C ([▁▂▃▄▅▆▇█]+)")
_JOURNAL_TS = re.compile(r"│(\d\d:\d\d:\d\d)")
_STALE = re.compile(r"● stale.*?(?=  |\Z)")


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


def _bars(line, out):
    for match in _BAR_RUN.finditer(line):
        run = match.group()
        if len(run) != BAR_W or not _BAR_SHAPE.fullmatch(run):
            continue
        filled = run.count("█")
        if filled:
            frac = filled / BAR_W
            out.append((match.start(), match.start() + filled,
                        "ok" if frac < BAR_WARN else "warn" if frac < BAR_HOT else "bad"))
        if filled < BAR_W:
            out.append((match.start() + filled, match.end(), "dim"))


def _temps(line, out):
    for match in _TEMP.finditer(line):
        temp = float(match.group(1))
        out.append((match.start(), match.end(2),
                    "ok" if temp < TEMP_WARN_C else "warn" if temp < TEMP_HOT_C else "bad"))


def _selected_row(line, out):
    first = next((i for i, ch in enumerate(line) if ch not in FRAME_CHARS), None)
    if first is None or line[first] != "▶":
        return
    text = line.rstrip(" ")
    end = len(text)
    if text.endswith("│") and len(text) - 1 > first:
        end = len(text[:-1].rstrip(" "))
    if end > first:
        out.append((first, end, "sel"))


def spans(line):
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
    _bars(line, out)
    _temps(line, out)
    if line.startswith("│sum "):
        _text_span(line, 1, out)
    at = line.find("offset states covered")
    if at >= 0:
        _text_span(line, at, out)
    out += [(m.start(1), m.end(1), "dim") for m in _JOURNAL_TS.finditer(line)]
    _selected_row(line, out)
    return out


# ---------------------------------------------------------------- curses loop

def _draw(stdscr, model, state, attrs=None):
    height, width = stdscr.getmaxyx()
    frame = render(dict(model, ui=state), width, height)
    stdscr.erase()
    for row, line in enumerate(frame):
        try:
            stdscr.addnstr(row, 0, line, max(width - 1, 0))
            for start, end, role in (spans(line) if attrs else []):
                end = min(end, width - 1)
                if start < end:
                    stdscr.chgat(row, start, end - start, attrs[role])
        except curses.error:
            pass
    stdscr.refresh()


def _run(stdscr, client, store, host, period, want_color=False):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(25)
    stdscr.timeout(max(1, int(period * 1000)))
    attrs = None
    if want_color and curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        attrs = {}
        colors = (("frame", curses.COLOR_CYAN), ("ok", curses.COLOR_GREEN), ("warn", curses.COLOR_YELLOW),
                  ("bad", curses.COLOR_RED), ("dim", curses.COLOR_WHITE), ("sel", curses.COLOR_YELLOW))
        for number, (role, fg) in enumerate(colors, start=1):
            curses.init_pair(number, fg, -1)
            attrs[role] = curses.color_pair(number)
        attrs["dim"] |= curses.A_DIM
        attrs["sel"] |= curses.A_BOLD
    state, model = new_state(), new_model(host)
    last_poll = None
    while not state["quit"]:
        now = time.monotonic()
        if due(last_poll, now, period):
            poll(client, model, now, time.time())
            last_poll = now
        _draw(stdscr, model, state, attrs)
        code = stdscr.getch()
        if code == -1:
            continue
        state, request = handle_key(state, code, model)
        form = state["form"]
        if state["mode"] == SET_EDIT and form is not None and "take" not in form:
            form["take"] = _take_keys(store, form["key"])  # read once when the Set dialog opens
        if request is not None:
            _draw(stdscr, model, state, attrs)  # the SENDING frame is on screen before the send blocks
            send(client, request, state, model["clock"], store)


def main(argv=None):
    parser = argparse.ArgumentParser(description="boardctl terminal dashboard")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--period", type=float, default=1.0)
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args(argv)
    if args.period <= 0:
        parser.error("--period must be positive")
    host = socket.gethostname().split(".")[0]
    want_color = not args.no_color and not os.environ.get("NO_COLOR")
    curses.wrapper(_run, Client(args.socket), config.VaultStore(), host, args.period, want_color)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
