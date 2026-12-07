"""Tests for the boardctl terminal dashboard (tui.py). Never starts curses, never touches a live path."""
import json
import os
import random
import socket
import tempfile
import threading
import unittest

from userspace.boardctl import tui

ENTER, ESC, TAB, SPACE, BACKSPACE, DOWN, UP = 10, 27, 9, 32, 127, 258, 259
UI_KEYS = [TAB, ord("s"), ord("c"), ord("p"), ord("/"), ord("?"), ord("q"), ENTER, ESC, SPACE,
           BACKSPACE, UP, DOWN, ord("1"), ord("2"), ord("3"), ord("+"), ord("-"), ord("."), ord("x")]
OPS = {"status", "list", "set", "clear", "plugin"}
FUZZ_SEEDS = 300
FUZZ_STEPS = 400


def fixture(floor=3.5):
    status = {
        "ok": True, "tripped": False,
        "plugins": {"ec": {"state": "running", "error": None, "retry_in_s": None},
                    "nvml_gpu": {"state": "faulted", "error": "no nvml", "retry_in_s": 5},
                    "cpu-power": {"state": "off", "error": None, "retry_in_s": None}},
        "claims": {"ec/pwm2": "ec"},
        "budget": {"state": "enforcing", "reason": "", "split": {"cpu-power/pl1_w": 65}},
        "requests": {"ec/pwm2": {"kind": "operator", "value": 120}},
        "transient": False, "waits": {},
    }
    listing = {
        "ok": True,
        "readings": {"ec/temp_cpu": 61.0, "ec/fan_cpu": 1450, "ec/pwm2": 120,
                     "nvml-gpu/ada_temp": 55, "cpu/rapl.package-0.power_w": 48.0},
        "actuators": {
            "cpu-power/pl1_w": {"unit": "W", "min": 20, "max": 95, "safe": "handback", "value": 65,
                                "floor": None, "owner": None},
            "ec/pwm1": {"unit": "pwm", "min": 0, "max": 255, "safe": "full", "value": 0,
                        "floor": 0, "owner": None},
            "ec/pwm2": {"unit": "pwm", "min": 0, "max": 255, "safe": "full", "value": 120,
                        "floor": floor, "owner": "ec"},
        },
    }
    return {"status": status, "list": listing, "history": {"ec/temp_cpu": [60.0, 61.0]},
            "error": None, "error_since": None, "stale_s": None, "clock": "12:00:00", "host": "ms02"}


MALFORMED = [
    {},
    {"status": None, "list": None},
    {"status": [], "list": "x"},
    {"status": {"plugins": None, "budget": None, "claims": None, "requests": None},
     "list": {"readings": [], "actuators": None}},
    {"status": {"plugins": {"p": "junk", "q": None, 3: {"state": 5}},
                "budget": {"state": ["x"], "split": {"k": None}}},
     "list": {"readings": {"k": "text", "temp": [1]}, "actuators": {"k": 5}}},
    {"status": {"requests": {"k": "bad"}, "tripped": "maybe"},
     "list": {"actuators": {"a/b": {"min": None, "max": "hi", "value": ["x"], "floor": {"n": 1}}}}},
    {"status": {"budget": {"split": "oops"}},
     "list": {"readings": {"x/cpu_w": float("nan"), "x/temp": 1e308, "x/big": 10 ** 400}}},
    {"status": {}, "list": {"actuators": {"z" * 200: {}}}, "error": "x" * 300, "stale_s": 3},
    {"error": None, "stale_s": None, "history": {"k": "notalist"}, "status": {}, "list": {}},
    {"status": {"plugins": {"ecw": {"state": "running", "error": "é°"}}},
     "list": {"actuators": {"ecw/a": {"value": 1, "min": 0, "max": 2, "floor": 0}}},
     "history": {"ecw/a": [1, None, "x"]}},
]
SEQUENCES = [[], [TAB], [TAB, TAB], [ord("/")], [ord("s")], [ord("c")], [ord("?")], [TAB, ord("p")],
             [TAB, TAB, ord("s")], [ord("s"), ord("1"), ENTER], [ord("s"), ord("1"), ENTER, ENTER]]
MODELS = [fixture(), fixture(floor=None)] + MALFORMED


class FakeClient:
    def __init__(self, status=None, listing=None, fail=()):
        self.replies = {"status": status, "list": listing}
        self.fail = set(fail)
        self.sent = []

    def call(self, request):
        self.sent.append(json.loads(json.dumps(request, sort_keys=True)))
        op = request.get("op")
        if op in self.fail:
            raise tui.ClientError("boom")
        if op in self.replies and self.replies[op] is not None:
            return self.replies[op]
        return {"ok": True, "saved": True}


def press(state, model, *keys):
    requests = []
    for key in keys:
        state, request = tui.handle_key(state, key, model)
        if request is not None:
            requests.append(request)
    return state, requests


def keys_of(text):
    return [ord(c) for c in text]


class TransitionTests(unittest.TestCase):
    def test_s_opens_set_dialog_on_selected_actuator(self):
        model = fixture()
        state, requests = press(tui.new_state(), model, DOWN, DOWN, ord("s"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertEqual(state["form"]["key"], "ec/pwm2")

    def test_enter_in_set_edit_goes_to_confirm_then_sends_shown_object_once(self):
        model = fixture()
        state, requests = press(tui.new_state(), model, DOWN, DOWN, ord("s"), *keys_of("120"), ENTER)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.CONFIRM)
        state, requests = press(state, model, ENTER)
        self.assertEqual(requests, [{"op": "set", "key": "ec/pwm2", "value": 120, "persist": True}])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_non_number_stays_in_set_edit_with_error(self):
        state, requests = press(tui.new_state(), fixture(), ord("s"), ord("-"), ord("."), ENTER)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertIsNotNone(state["form"]["error"])

    def test_value_field_accepts_one_leading_sign_and_no_dot(self):
        state, _ = press(tui.new_state(), fixture(), ord("s"), ord("-"), ord("1"), ord("-"),
                         ord("."), ord("5"))
        self.assertEqual(state["form"]["value"], "-15")

    def test_persist_toggle_and_reason_reach_the_request(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("s"), ord("5"), TAB, SPACE, TAB, *keys_of("ab"), ENTER)
        state, requests = press(state, model, ENTER)
        self.assertEqual(requests, [{"op": "set", "key": "cpu-power/pl1_w", "value": 5,
                                     "persist": False, "reason": "ab"}])

    def test_reason_is_capped_at_200_characters(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("s"), ord("5"), TAB, TAB, *keys_of("a" * 250), ENTER)
        state, requests = press(state, model, ENTER)
        self.assertEqual(len(requests[0]["reason"]), 200)

    def test_empty_reason_is_omitted_from_request(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("s"), ord("5"), ENTER)
        state, requests = press(state, model, ENTER)
        self.assertNotIn("reason", requests[0])

    def test_out_of_range_warns_but_still_sends_as_asked(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("s"), *keys_of("300"), ENTER)
        self.assertIsNotNone(state["confirm"]["warn"])
        state, requests = press(state, model, ENTER)
        self.assertEqual(requests[0]["value"], 300)

    def test_esc_in_set_edit_sends_nothing(self):
        state, requests = press(tui.new_state(), fixture(), ord("s"), ESC)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_esc_in_confirm_sends_nothing(self):
        state, requests = press(tui.new_state(), fixture(), ord("c"), ESC)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_clear_confirms_then_sends_clear(self):
        model = fixture()
        state, requests = press(tui.new_state(), model, DOWN, DOWN, ord("c"))
        self.assertEqual(requests, [])
        state, requests = press(state, model, ENTER)
        self.assertEqual(requests, [{"op": "clear", "key": "ec/pwm2", "persist": True}])

    def test_plugin_toggle_sends_on_only_for_off_and_skipped(self):
        for plugin_state, enabled in (("running", False), ("faulted", False), ("off", True),
                                      ("skipped", True), ("mystery", False)):
            model = {"status": {"plugins": {"p": {"state": plugin_state}}}, "list": {}}
            state, _ = press(tui.new_state(), model, ord("2"), ord("p"))
            self.assertEqual(state["confirm"]["request"], {"op": "plugin", "name": "p", "enabled": enabled},
                             plugin_state)
        state, requests = press(state, model, ENTER)
        self.assertEqual(requests, [{"op": "plugin", "name": "p", "enabled": False}])

    def test_p_does_nothing_off_the_plugins_tab(self):
        state, requests = press(tui.new_state(), fixture(), ord("p"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_filter_narrows_selection_and_enter_keeps_it(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("/"), *keys_of("pwm"), ENTER)
        self.assertEqual(state["mode"], tui.BROWSE)
        self.assertEqual(state["filter"], "pwm")
        state, _ = press(state, model, ord("s"))
        self.assertEqual(state["form"]["key"], "ec/pwm1")

    def test_filter_esc_clears(self):
        state, _ = press(tui.new_state(), fixture(), ord("/"), ord("x"), ESC)
        self.assertEqual(state["filter"], "")
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_help_returns_on_any_key(self):
        state, _ = press(tui.new_state(), fixture(), ord("?"))
        self.assertEqual(state["mode"], tui.HELP)
        state, _ = press(state, fixture(), ord("x"))
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_q_quits_without_a_request(self):
        state, requests = press(tui.new_state(), fixture(), ord("q"))
        self.assertTrue(state["quit"])
        self.assertEqual(requests, [])

    def test_tabs_cycle_and_pick(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, TAB)
        self.assertEqual(state["tab"], 1)
        state, _ = press(state, model, TAB, TAB)
        self.assertEqual(state["tab"], 0)
        state, _ = press(state, model, ord("3"))
        self.assertEqual(state["tab"], 2)


class RenderTests(unittest.TestCase):
    def test_t4_every_actuator_row_shows_stock_or_dash(self):
        for floor, expected in ((3.5, "3.5"), (None, "—")):
            lines = tui.render(dict(fixture(floor=floor), ui=tui.new_state()), 200, 60)
            rows = {key: [line for line in lines if key in line and ".." in line] for key in
                    ("cpu-power/pl1_w", "ec/pwm1", "ec/pwm2")}
            for key, matches in rows.items():
                self.assertEqual(len(matches), 1, key)
                if key == "ec/pwm2":
                    self.assertIn(expected, matches[0])
            if floor is None:
                self.assertIn("—", rows["ec/pwm2"][0])

    def test_every_actuator_column_fits_an_80_column_terminal(self):
        """At 80x24 the header shows SOURCE and each actuator row ends with its source, so nothing is cut off."""
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 80, 24)
        self.assertTrue(any("SOURCE" in line for line in lines))
        row = next(line for line in lines if "ec/pwm2" in line and "..255" in line)
        self.assertTrue(row.rstrip(" │").endswith("operator"), row)  # the row sits inside its frame
        self.assertTrue(all(len(line) <= 80 for line in lines))

    def test_t4_set_dialog_shows_stock_or_dash(self):
        for floor, expected in ((3.5, "stock 3.5"), (None, "stock —")):
            state, _ = press(tui.new_state(), fixture(floor=floor), DOWN, DOWN, ord("s"))
            lines = tui.render(dict(fixture(floor=floor), ui=state), 200, 60)
            self.assertTrue(any(expected in line for line in lines), expected)

    def test_t2_confirm_frame_shows_exact_request_json(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("s"), *keys_of("12"), ENTER)
        shown = json.dumps(state["confirm"]["request"], sort_keys=True)
        lines = tui.render(dict(model, ui=state), 300, 60)
        self.assertTrue(any(shown in line for line in lines))

    def test_narrow_and_wide_render_fit_their_box(self):
        for width, height in ((40, 12), (200, 60)):
            for sequence in SEQUENCES:
                state, model = tui.new_state(), fixture()
                state, _ = press(state, model, *sequence)
                lines = tui.render(dict(model, ui=state), width, height)
                self.assertLessEqual(len(lines), height)
                for line in lines:
                    self.assertLessEqual(len(line), width)


class MalformedTests(unittest.TestCase):
    def test_t5_no_shape_raises_at_either_size(self):
        for shape in MALFORMED:
            for width, height in ((40, 12), (200, 60)):
                for sequence in SEQUENCES:
                    model = dict(shape)
                    state, _ = press(tui.new_state(), model, *sequence)
                    lines = tui.render(dict(model, ui=state), width, height)
                    self.assertTrue(all(isinstance(line, str) for line in lines))
                    self.assertLessEqual(len(lines), height)
                    self.assertTrue(all(len(line) <= width for line in lines))


class ClientFailureTests(unittest.TestCase):
    def test_t6_poll_keeps_last_good_frame_and_shows_stale(self):
        good = fixture()
        client = FakeClient(status=good["status"], listing=good["list"])
        model = tui.new_model("ms02")
        tui.poll(client, model, 1000.0, 1000.0)
        failing = FakeClient(fail=("status", "list"))
        tui.poll(failing, model, 1007.0, 1007.0)
        self.assertEqual(model["status"], good["status"])
        self.assertEqual(model["stale_s"], 7)
        lines = tui.render(dict(model, ui=tui.new_state()), 200, 60)
        self.assertTrue(any("stale 7s" in line for line in lines))

    def test_send_failure_is_journaled_not_raised(self):
        state = tui.new_state()
        tui.send(FakeClient(fail=("set",)), {"op": "set", "key": "ec/pwm2", "value": 120, "persist": True},
                 state, "12:00:00")
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 120 boom"])

    def test_saved_false_is_journaled_with_reason(self):
        class Refusing(FakeClient):
            def call(self, request):
                return {"ok": True, "saved": False, "reason": "busy"}
        state = tui.new_state()
        tui.send(Refusing(), {"op": "clear", "key": "ec/pwm2", "persist": True}, state, "12:00:00")
        self.assertEqual(state["journal"], ["12:00:00 clear ec/pwm2 saved: false (busy)"])

    def test_history_is_capped(self):
        history = {}
        for value in range(100):
            tui.record_history(history, {"ec/temp_cpu": float(value)})
        self.assertEqual(len(history["ec/temp_cpu"]), tui.HISTORY_LEN)
        self.assertEqual(history["ec/temp_cpu"][-1], 99.0)

    def test_parse_int_takes_whole_numbers_only(self):
        self.assertEqual(tui.parse_int("+5"), 5)
        self.assertEqual(tui.parse_int("-12"), -12)
        for text in ("1.5", "-", "+", "", "1e3", "5 "):
            self.assertIsNone(tui.parse_int(text), text)
        self.assertIsNone(tui.parse_int("1" * 5000))


class ReworkTests(unittest.TestCase):
    def test_set_value_is_sent_as_int(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, DOWN, DOWN, ord("s"), *keys_of("120"), ENTER)
        state, requests = press(state, model, ENTER)
        self.assertIs(type(requests[0]["value"]), int)
        self.assertEqual(json.dumps(requests[0], sort_keys=True),
                         '{"key": "ec/pwm2", "op": "set", "persist": true, "value": 120}')

    def test_dotted_value_is_refused_in_set_edit_with_inline_error(self):
        state, _ = press(tui.new_state(), fixture(), ord("s"))
        state, _ = press(state, fixture(), ord("1"), ord("."), ord("5"))
        self.assertEqual(state["form"]["value"], "15")  # the field takes no dot
        state["form"]["value"] = "1.5"  # a dotted value can only arrive by other means
        state, requests = press(state, fixture(), ENTER)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertEqual(state["form"]["error"], "value must be a whole number")

    def test_power_rows_name_limit_draw_bar_and_sum(self):
        readings = {"nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/blackwell_power_draw_w": 96,
                    "cpu-power/pl1_w": 100, "cpu/rapl.package-0.power_w": 71, "ecoflow/input_watts": 312}
        rows = tui._power_rows(readings)
        self.assertEqual(rows[0], "Blackwell  110 W ████████████░░   96 W")
        self.assertEqual(rows[1], "Ada            —" + " " + "░" * 14 + "      —")  # Ada has no reading
        self.assertEqual(rows[2], "CPU PL1    100 W ██████████░░░░   71 W")  # 71 of 100 W fills 10 of 14 cells
        self.assertEqual(rows[-1], "sum 238 of — W · EcoFlow in 312 W")  # status reports no budget watts

    def test_due_polls_only_after_the_period(self):
        self.assertTrue(tui.due(None, 5.0, 1.0))
        self.assertFalse(tui.due(5.0, 5.5, 1.0))
        self.assertFalse(tui.due(5.0, 5.999, 1.0))
        self.assertTrue(tui.due(5.0, 6.0, 1.0))


class MainScreenTests(unittest.TestCase):
    def test_160x50_has_six_panes_every_line_160_wide_and_straight_joins(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)
        self.assertEqual({len(line) for line in lines}, {160})
        self.assertTrue(lines[0].startswith("┌ boardctl ─ ms02 ─ — ─ tick — ") and lines[0].endswith(" ┐"))
        self.assertTrue(lines[-1].startswith("└ s set") and lines[-1].endswith("─┘"))
        rules = [line for line in lines if line.startswith("├")]
        self.assertEqual([line[:line.index("─")] for line in rules],
                         ["├ power budget ", "├ fans ", "├ actuators (filter: all) ", "├ journal "])
        self.assertEqual(rules[0][80:], "┬" + " thermals ".ljust(78, "─") + "┤")
        self.assertEqual(rules[1][80], "┼")  # the fans rule continues the join above it
        self.assertEqual(rules[2][80], "┴")  # the actuators rule closes the join above it
        self.assertEqual(rules[3][1:], " journal ".ljust(158, "─") + "┤")
        for line in lines:
            if "░" in line[1:80]:  # a power row: the pane join runs straight through
                self.assertEqual((line[0], line[80], line[159]), ("│", "│", "│"))

    def test_sensor_names_values_and_sparklines_start_at_fixed_columns(self):
        readings = {"hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.0, "nvml-fan/blackwell_temp": 52.0,
                    "hwmon-ro/nvme.nvme0.temp1": 39.0, "nvml-fan/ada_temp": 48.0,
                    "hwmon-ro/xe.0000:89:00.0.temp1": 44.0, "ec/temp_board2": 41.0}
        history = {key: [float((i * (n + 3)) % 17) for i in range(60)] for n, key in enumerate(readings)}
        model = dict(fixture(), ui=tui.new_state())
        model["list"] = dict(model["list"], readings=readings)
        model["history"] = history
        lines = tui.render(model, 160, 50)
        rows = [line[81:] for line in lines if "°C" in line[81:]]  # the thermals pane, right of the join
        self.assertEqual(len(rows), 3)
        # Column one, then column two: each cell is name at 0, value at 10 to 14, sparkline at 16 to 27.
        left = [("CPU pkg", "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4", 61.0),
                ("Blackwell", "nvml-fan/blackwell_temp", 52.0), ("NVMe0", "hwmon-ro/nvme.nvme0.temp1", 39.0)]
        right = [("Ada", "nvml-fan/ada_temp", 48.0), ("B70", "hwmon-ro/xe.0000:89:00.0.temp1", 44.0),
                 ("EC sys2", "ec/temp_board2", 41.0)]
        for row, (lcell, rcell) in zip(rows, zip(left, right)):
            for offset, (name, key, value) in ((0, lcell), (30, rcell)):
                self.assertEqual(row[offset:offset + 10], f"{name:<10}")
                self.assertEqual(row[offset + 10:offset + 15], f"{round(value)}°C".rjust(5))
                self.assertEqual(row[offset + 15], " ")
                self.assertEqual(row[offset + 16:offset + 28], tui._spark(history[key]))
        fan_rows = [line for line in lines if line[1:11].strip() in ("CPU Fan", "SYS Fan 1", "SYS Fan 2", "PCIE")]
        self.assertEqual([line[1:11].strip() for line in fan_rows], ["CPU Fan", "SYS Fan 1", "SYS Fan 2", "PCIE"])
        self.assertEqual([line[22:25] for line in fan_rows], ["pwm"] * 4)  # the pwm column is fixed
        bar_rows = [line for line in lines if "░" in line[1:80] or "█" in line[1:80]]
        self.assertEqual([line[18:32] for line in bar_rows], ["░" * 14] * 4)  # no power readings: empty bars

    def test_status_line_is_exact_with_policy_derived_from_clients(self):
        def status_line(model):
            return tui.render(dict(model, ui=tui.new_state()), 160, 50)[1]

        self.assertEqual(status_line(fixture()),
                         ("│● live  plugins 1/3  budget — W enforcing  policy off  drift —  trip none").ljust(159) + "│")
        on_model = fixture()
        on_model["status"] = dict(on_model["status"], clients={"policy": {"period_s": 2}})
        self.assertEqual(status_line(on_model),
                         ("│● live  plugins 1/3  budget — W enforcing  policy on  drift —  trip none").ljust(159) + "│")

    def test_title_box_top_is_exact_with_dashes_for_unreported_fields(self):
        top = tui.render(dict(fixture(), zone="EST", ui=tui.new_state()), 160, 50)[0]
        left = "┌ boardctl ─ ms02 ─ — ─ tick — "  # 32 columns
        right = " 12:00:00 EST ┐"  # 15 columns
        self.assertEqual(top, left + "─" * (160 - len(left) - len(right)) + right)

    def test_actuator_key_column_fits_the_longest_visible_key_capped_at_44(self):
        self.assertEqual(tui._act_cols(["ec/pwm2", "cpu-power/pl1_w"]), (17, 6, 6, 6, 10, 8, 8))
        self.assertEqual(tui._act_cols(["k" * 80]), (44, 6, 6, 6, 10, 8, 8))
        self.assertEqual(tui._act_cols([]), (5, 6, 6, 6, 10, 8, 8))

    def test_actuator_columns_follow_the_key_column_directly(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)
        header = next(line for line in lines if "KEY" in line)
        self.assertEqual(header.index("NOW"), 1 + 2 + 17 + 1)  # frame bar, marker column, KEY width, one space
        self.assertEqual(header[21:24], "NOW")

    def test_empty_right_title_draws_a_plain_rule_at_the_join(self):
        rule = tui._split_rule("actuators", "", 160, "┴")
        self.assertEqual(rule, "├" + " actuators ".ljust(79, "─") + "┴" + "─" * 78 + "┤")

    def test_glob_sensor_history_is_the_max_across_keys_so_it_never_jumps(self):
        glob = "hwmon-ro/xe.0000:89:00.0.temp*"
        history = {"hwmon-ro/xe.0000:89:00.0.temp1": [1.0, 5.0, 2.0],
                   "hwmon-ro/xe.0000:89:00.0.temp2": [4.0, 1.0, 3.0]}
        self.assertEqual(tui._sensor_series(history, glob), [4.0, 5.0, 3.0])
        self.assertEqual(tui._sensor_value({"hwmon-ro/xe.0000:89:00.0.temp1": 44.0,
                                            "hwmon-ro/xe.0000:89:00.0.temp2": 40.0}, glob), 44.0)

    def test_missing_key_prints_a_dash_and_does_not_raise(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)  # the fixture has no thermal keys
        cpu = next(line for line in lines if "CPU pkg" in line)
        self.assertEqual(cpu[81:109], "CPU pkg".ljust(10) + "    —" + " " + " " * 12)


class SparklineTests(unittest.TestCase):
    def test_sixty_samples_scale_to_all_eight_levels(self):
        line = tui._spark([float(i) for i in range(60)], width=60)
        self.assertEqual(line, "".join(tui.SPARK[round(i / 59 * 7)] for i in range(60)))  # level = scaled min..max

    def test_constant_series_is_a_flat_line_not_an_error(self):
        self.assertEqual(tui._spark([5.0] * 60), tui.SPARK[0] * tui.SPARK_W)


def _fuzz_seed(seed):
    rng = random.Random(seed)
    state = tui.new_state()
    client = FakeClient()
    problems = []
    for step in range(FUZZ_STEPS):
        model = rng.choice(MODELS)
        key = rng.choice(UI_KEYS) if rng.random() < 0.8 else rng.randint(32, 126)
        pre_mode = state["mode"]
        pre = state["confirm"]["request"] if state["confirm"] else None
        if pre_mode == tui.CONFIRM and pre is not None:
            shown = json.dumps(pre, sort_keys=True)
            frame = tui.render(dict(model, ui=state), len(shown) + 10, 60)
            if not any(shown in line for line in frame):
                problems.append((step, "T2 frame does not show the request"))
        state, request = tui.handle_key(state, key, model)
        state["quit"] = False
        if request is None:
            if pre_mode == tui.CONFIRM and key == ENTER:
                problems.append((step, "T1 Enter in CONFIRM sent nothing"))
            continue
        if not (pre_mode == tui.CONFIRM and key == ENTER):
            problems.append((step, "T1 write outside Enter in CONFIRM"))
        if pre is None or json.dumps(request, sort_keys=True) != json.dumps(pre, sort_keys=True):
            problems.append((step, "T2 sent object differs from shown object"))
        if request.get("op") not in OPS:
            problems.append((step, "T3 op outside the allowed set"))
        if request.get("op") == "set" and type(request.get("value")) is not int:
            problems.append((step, "set value is not an int"))
        tui.send(client, request, state, "00:00:00")
    if any(sent.get("op") not in OPS for sent in client.sent):
        problems.append((FUZZ_STEPS, "T3 recorded op outside the allowed set"))
    return problems


class FuzzTests(unittest.TestCase):
    def test_t1_t2_t3_seeded_fuzz_has_no_failing_seed(self):
        failing = {seed: problems for seed in range(FUZZ_SEEDS) if (problems := _fuzz_seed(seed))}
        self.assertEqual(len(failing), 0, list(failing.items())[:3])


class SocketTests(unittest.TestCase):
    def test_copied_client_talks_to_a_real_unix_socket(self):
        replies = {"status": {"ok": True, "plugins": {"ec": {"state": "running"}}},
                   "list": {"ok": True, "readings": {"ec/temp_cpu": 60.5}, "actuators": {}},
                   "set": {"ok": True, "saved": True}}
        seen = []
        state = tui.new_state()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "b.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(path)
            server.listen(3)

            def serve():
                for _ in range(3):
                    conn, _ = server.accept()
                    with conn:
                        req = json.loads(conn.makefile("rb").readline())
                        seen.append(req["op"])
                        conn.sendall((json.dumps(replies[req["op"]]) + "\n").encode())

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            client = tui.Client(path)
            model = tui.new_model("test")
            tui.poll(client, model, 1000.0, 1000.0)
            tui.send(client, {"op": "set", "key": "ec/pwm2", "value": 120, "persist": True},
                     state, "12:00:00")
            worker.join(5)
        self.assertEqual(seen, ["status", "list", "set"])
        self.assertEqual(model["status"]["plugins"]["ec"]["state"], "running")
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 120 ok"])


if __name__ == "__main__":
    unittest.main()
