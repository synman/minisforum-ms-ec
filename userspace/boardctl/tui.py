"""boardctl terminal dashboard: a btop-class view of the daemon, run by hand.

Class Feature. Its switch is run it or quit it. Nothing imports this module, and it imports nothing
from boardctl: Client and ClientError are copied from history.py, not imported.
Run: python3 -m userspace.boardctl.tui [--socket PATH] [--period 1.0]

It reads the daemon's Unix socket as the write-group user and never reads any vault. It sends only the
ops status, list, set, clear and plugin, and a write is sent only after an Enter in CONFIRM.

State model (one thread; the only timer is the curses input timeout of --period):
- BROWSE: the default. s opens SET_EDIT on the selected actuator and c opens CONFIRM with a clear
  request. On the plugins tab (2), p opens CONFIRM with a toggle for the selected plugin. / opens FILTER,
  ? opens HELP, q quits. Tab cycles the tabs, 1 2 3 pick one, up and down move the selection.
- FILTER: edits the actuator key filter. Enter keeps it; Esc clears it. Both return to BROWSE.
- SET_EDIT: a form with a value field, a persist checkbox and a reason field. The value field takes
  digits with one leading + or -, no dot, and parses to an int (the daemon's set takes ints only). Tab
  moves focus, Space toggles persist. Enter goes to CONFIRM when the value parses as an int, else shows
  an inline error. Esc returns to BROWSE with nothing sent.
- CONFIRM: shows the exact request as json.dumps(sort_keys=True). Enter sends that object once and
  returns to BROWSE. Esc returns to BROWSE with nothing sent.
- HELP: any key returns to BROWSE.
- Refresh: status and list are polled only when due(last_poll, now, period) holds, on the monotonic
  clock. Any other key between polls only re-renders, so a dead socket never stalls a keystroke.

Invariants (pinned by test_tui.py):
- T1 a write is produced only by an Enter in CONFIRM, one write per such Enter.
- T2 the object sent equals the object shown in CONFIRM, and a set value is an int.
- T3 only the status, list, set, clear and plugin ops are sent.
- T4 every actuator row and every set dialog shows the stock value (floor), or a dash.
- T5 rendering never raises for any status or list shape, at 40x12 and 200x60.
- T6 a socket failure never raises out of the loop; the last good data stays on screen.

The stock value is displayed and never used to refuse or clamp a value: the daemon owns range checks.
"""
import argparse
import curses
import fnmatch
import json
import math
import re
import socket
import time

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
OPS = frozenset({"status", "list", "set", "clear", "plugin"})
TAB, ESC, SPACE, UP, DOWN = 9, 27, 32, 259, 258
ENTER_KEYS = frozenset({10, 13, 343})
BACKSPACE_KEYS = frozenset({8, 127, 263})
UNKNOWN = -2
SPARK = "▁▂▃▄▅▆▇█"
PANEL_RULES = (
    ("thermals", lambda key: "temp" in key or key.endswith("_c")),
    ("fans", lambda key: any(word in key for word in ("rpm", "fan", "pwm"))),
    ("gpus", lambda key: key.startswith(("nvml-gpu/", "nvml-fan/", "xe-b70", "igpu/"))),
)
PREDICATES = dict(PANEL_RULES)
# A power-budget key -> where its draw comes from: a literal reading key, or a glob matched against
# reading keys (the first match wins). A key not in this table shows a dash for its draw.
POWER_DRAW = (
    ("nvml-gpu/blackwell_power_limit_w", "nvml-gpu/blackwell_power_draw_w"),
    ("nvml-gpu/ada_power_limit_w", "nvml-gpu/ada_power_draw_w"),
    ("cpu-power/pl1_w", "cpu/rapl.*package*.power_w"),
    ("cpu-power/pl2_w", "cpu/rapl.*package*.power_w"),
)
ACT_HEADER = ("KEY", "NOW", "TARGET", "STOCK", "RANGE", "OWNER", "SOURCE")
ACT_FIXED = (6, 6, 6, 10, 8, 8)  # NOW TARGET STOCK RANGE OWNER SOURCE; KEY takes the rest of the line
ACT_KEY_MIN = 16


def _act_cols(width):
    """Column widths for the actuators table: every column fits an 80-column terminal, and KEY grows with the width."""
    key = max(ACT_KEY_MIN, width - 2 - sum(ACT_FIXED) - len(ACT_FIXED))
    return (key,) + ACT_FIXED
PLUGIN_HEADER = ("NAME", "STATE", "KEYS", "ERROR")
PLUGIN_COLS = (16, 12, 6, 30)
FOOTERS = {
    BROWSE: "s set  c clear  p plugin  / filter  up/down select  tab panes  ? help  q quit",
    SET_EDIT: "Tab field  Space persist  Enter review  Esc cancel",
    CONFIRM: "Enter confirm  Esc cancel",
    FILTER: "type to filter  Enter keep  Esc clear",
    HELP: "any key returns",
}
HELP_LINES = (
    "BROWSE    s set  c clear  p plugin (on tab 2)  / filter  ? help  q quit",
    "          Tab or 1 2 3 pick a pane; up and down move the selection",
    "SET_EDIT  Tab next field  Space toggles persist  Enter review  Esc cancel",
    "CONFIRM   Enter sends the request shown, once  Esc cancels",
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


def _readings(model):
    return _items(_dict(model.get("list")).get("readings"))


def _actuator_items(model):
    return [(key, _dict(row)) for key, row in _items(_dict(model.get("list")).get("actuators"))]


def _plugins(model):
    return [(name, _dict(entry)) for name, entry in _items(_dict(model.get("status")).get("plugins"))]


def _requests(model):
    return _dict(_dict(model.get("status")).get("requests"))


def _visible(model, text):
    return [key for key, _ in _actuator_items(model) if text in key]


def _current(keys, selected):
    if selected in keys:
        return selected
    return keys[0] if keys else None


def _draw_for(key, readings):
    source = dict(POWER_DRAW).get(key)
    if source is None:
        return None
    for rkey, value in readings:
        if fnmatch.fnmatchcase(rkey, source):
            return _num(value)
    return None


def power_lines(model):
    """One power-budget line per split key: its limit, a bar of draw against it, and its draw."""
    split = _dict(_dict(model.get("status")).get("budget")).get("split")
    readings = _readings(model)
    return [_power_line(key, _num(watts), _draw_for(key, readings)) for key, watts in _items(split)]


def _spark(values):
    if not isinstance(values, list):
        return ""
    nums = [n for n in map(_num, values) if n is not None][-HISTORY_LEN:]
    if not nums:
        return ""
    lo, hi = min(nums), max(nums)
    top = len(SPARK) - 1
    return "".join(SPARK[0 if hi == lo else round((n - lo) / (hi - lo) * top)] for n in nums)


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
            "stale_s": None, "clock": "--:--:--", "host": host}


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
    if not errors:
        model["good_at"] = now
    model["error"] = "; ".join(errors) or None
    good_at = model["good_at"]
    model["stale_s"] = int(now - good_at) if errors and good_at is not None else None
    model["clock"] = time.strftime("%H:%M:%S", time.localtime(wall))
    return model


def due(last_poll, now, period):
    """True when a poll is owed: never polled, or period seconds have passed since the last poll."""
    return last_poll is None or now - last_poll >= period


# ---------------------------------------------------------------- state machine

def new_state():
    return {"mode": BROWSE, "tab": 0, "sel": None, "psel": None, "filter": "", "form": None,
            "confirm": None, "journal": [], "quit": False}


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
    state["sel"] = _current(_visible(model, state["filter"]), state["sel"])
    return state["sel"]


def _selected_plugin(state, model):
    state["psel"] = _current([name for name, _ in _plugins(model)], state["psel"])
    return state["psel"]


def _move(state, model, step):
    if state["tab"] == 1:
        names = [name for name, _ in _plugins(model)]
        slot = "psel"
    else:
        names = _visible(model, state["filter"])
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
        _close(state)
        return state, confirm["request"]
    if code == ESC or confirm is None:
        _close(state)
    return state, None


def _help(state, code):
    _close(state)
    return state, None


_MODE_HANDLERS = {FILTER: _filter, SET_EDIT: _set_edit, CONFIRM: _confirm, HELP: _help}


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


def send(client, request, state, clock):
    """Send one request and log its outcome to the journal. Never raises ClientError."""
    what = describe(request)
    try:
        reply = client.call(request)
    except ClientError as exc:
        add_journal(state, f"{clock} {what} {exc}")
        return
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
    return f" {title} ".ljust(width, "─")[:width]


def _rule(title, width):
    return "├" + _seg(title, width - 2) + "┤"


def _frame_row(text, width):
    return "│" + _pad(text, width - 2) + "│"


def _two_col(left_title, left, right_title, right, width):
    half = width // 2
    left_w, right_w = max(half - 1, 0), max(width - half - 2, 0)
    out = ["├" + _seg(left_title, left_w) + "┬" + _seg(right_title, right_w) + "┤"]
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


def _power_line(key, limit, draw):
    filled = 0
    if limit and draw is not None and limit > 0:
        filled = min(10, max(0, round(10 * draw / limit)))
    bar = "█" * filled + "░" * (10 - filled)
    return f"{key} {_show(limit)} W {bar} {_show(draw)} W"


def _panel_block(model, width):
    status = _dict(model.get("status"))
    budget = _dict(status.get("budget"))
    readings = _readings(model)
    history = _dict(model.get("history"))
    actuators = dict(_actuator_items(model))
    budget_lines = [f"{_show(budget.get('state'))} {_show(budget.get('reason'))}"] + power_lines(model)
    thermals, fans, gpus = [], [], []
    for key, value in readings:
        if PREDICATES["thermals"](key):
            unit = "°C" if _num(value) is not None else ""
            thermals.append(f"{key} {_show(value)}{unit} {_spark(history.get(key))}")
        if PREDICATES["fans"](key):
            row = actuators.get(key)
            tail = "" if row is None else f" pwm {_show(row.get('value'))} {_show(row.get('owner'))}"
            fans.append(f"{key} {_show(value)}{tail}")
        if PREDICATES["gpus"](key):
            gpus.append(f"{key} {_show(value)}")
    return (_two_col("power budget", budget_lines, "thermals", thermals, width)
            + _two_col("fans", fans, "GPUs", gpus, width))


def _journal_block(ui, count, width):
    lines = [_rule("journal", width)]
    lines += [_fit(line, width) for line in ui["journal"][-count:]] if count > 0 else []
    return lines


def _filter_title(ui):
    cursor = "_" if ui["mode"] == FILTER else ""
    return f"actuators (filter: {ui['filter']}{cursor})"


def _actuator_rows(model, ui, width):
    requests = _requests(model)
    keys = _visible(model, ui["filter"])
    selected = _current(keys, ui["sel"])
    rows, anchor = [], 0
    for key, row in _actuator_items(model):
        if ui["filter"] not in key:
            continue
        req = _dict(requests.get(key))
        cells = (key, _show(row.get("value")), _show(req.get("value")), _show(row.get("floor")),
                 f"{_show(row.get('min'))}..{_show(row.get('max'))}", _show(row.get("owner")),
                 _show(req.get("kind")))
        if key == selected:
            anchor = len(rows)
        rows.append(("▶ " if key == selected else "  ") + _columns(cells, _act_cols(width)))
    return rows, anchor


def _main_body(model, ui, width, avail):
    panels = _panel_block(model, width)
    journal = _journal_block(ui, 2, width)
    rows, anchor = _actuator_rows(model, ui, width)
    room = avail - len(panels) - 2 - len(journal)
    table = [_rule(_filter_title(ui), width), _fit("  " + _columns(ACT_HEADER, _act_cols(width)), width)]
    return panels + table + _window(rows, anchor, room) + journal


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
        cells = (name, _show(entry.get("state")), str(keys), _show(entry.get("error")))
        rows.append(("▶ " if name == selected else "  ") + _columns(cells, PLUGIN_COLS))
    head = [_rule("plugins", width), _fit("  " + _columns(PLUGIN_HEADER, PLUGIN_COLS), width)]
    return head + _window(rows, anchor, avail - len(head))


def _journal_tab(ui, width, avail):
    count = avail - 1
    lines = [_rule("journal", width)]
    if count > 0:
        lines += [_fit(line, width) for line in ui["journal"][-count:]]
    return lines


def _set_lines(form):
    focus = form.get("focus", 0)

    def mark(index):
        return "▶" if focus == index else " "

    lines = [f"now {form.get('now')}   stock {form.get('stock')}   range {form.get('range')}",
             f"{mark(0)} value  [{form.get('value', '')}_]",
             f"{mark(1)} [{'x' if form.get('persist') else ' '}] persist",
             f"{mark(2)} reason [{form.get('reason', '')}]"]
    if form.get("error"):
        lines.append(f"! {form['error']}")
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
        title, lines = f"set {form.get('key', '?')}", _set_lines(form)
    elif ui["mode"] == CONFIRM:
        title, lines = "confirm", _confirm_lines(ui["confirm"] or {}, width)
    else:
        title, lines = "help", list(HELP_LINES)
    return [_rule(title, width)] + [_frame_row(line, width) for line in lines]


def _head(model, ui):
    status = _dict(model.get("status"))
    plugins = _plugins(model)
    running = sum(1 for _, entry in plugins if entry.get("state") == "running")
    if model.get("error"):
        live = f"● stale {_show(model.get('stale_s'))}s: {model['error']}"
    elif model.get("status") is None:
        live = "○ no data yet"
    else:
        live = "● live"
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
    """The frame as plain lines, at most height lines, each at most width characters."""
    width, height = max(int(width), 1), max(int(height), 1)
    ui = model.get("ui")
    if not isinstance(ui, dict) or "mode" not in ui:
        ui = new_state()
    head = _head(model, ui)
    avail = height - len(head) - 1
    mode = ui["mode"]
    if mode in (SET_EDIT, CONFIRM, HELP):
        body = _overlay(ui, width)
    elif ui["tab"] == 1:
        body = _plugin_body(model, ui, width, avail)
    elif ui["tab"] == 2:
        body = _journal_tab(ui, width, avail)
    else:
        body = _main_body(model, ui, width, avail)
    lines = head + body[:max(avail, 0)] + [FOOTERS[mode]]
    return [_fit(line, width) for line in lines[:height]]


# ---------------------------------------------------------------- curses loop

def _run(stdscr, client, host, period):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(25)
    stdscr.timeout(max(1, int(period * 1000)))
    state, model = new_state(), new_model(host)
    last_poll = None
    while not state["quit"]:
        now = time.monotonic()
        if due(last_poll, now, period):
            poll(client, model, now, time.time())
            last_poll = now
        height, width = stdscr.getmaxyx()
        frame = render(dict(model, ui=state), width, height)
        stdscr.erase()
        for row, line in enumerate(frame):
            try:
                stdscr.addnstr(row, 0, line, max(width - 1, 0))
            except curses.error:
                pass
        stdscr.refresh()
        code = stdscr.getch()
        if code == -1:
            continue
        state, request = handle_key(state, code, model)
        if request is not None:
            send(client, request, state, model["clock"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="boardctl terminal dashboard")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--period", type=float, default=1.0)
    args = parser.parse_args(argv)
    if args.period <= 0:
        parser.error("--period must be positive")
    host = socket.gethostname().split(".")[0]
    curses.wrapper(_run, Client(args.socket), host, args.period)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
