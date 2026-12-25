"""Tests for the boardctl terminal dashboard (tui.py). Never starts curses, never touches a live path."""
import contextlib
import copy
import io
import json
import os
import random
import re
import socket
import string
import tempfile
import threading
import time
import unittest
from functools import lru_cache
from unittest import mock

from userspace.boardctl import config, tui, tui_kit
from userspace.boardctl.seed_parts import in_parts

ENTER, ESC, TAB, SPACE, BACKSPACE, DOWN, UP = 10, 27, 9, 32, 127, 258, 259
UI_KEYS = [TAB, ord("s"), ord("c"), ord("p"), ord("/"), ord("?"), ord("q"), ENTER, ESC, SPACE,
           BACKSPACE, UP, DOWN, ord("1"), ord("2"), ord("3"), ord("+"), ord("-"), ord("."), ord("x"), ord("a"),
           ord("v"), ord("e")]
OPS = {"status", "list", "set", "clear", "plugin", "journal", "config_put"}
BUDGET = tui.BUDGET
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
                     "nvml-gpu/ada_temp": 55, "cpu/rapl.package-0.power_w": 48.0,
                     "xe-b70-power/power_cap_w": 275, "xe-b70-power/power_draw_w": 140.0},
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
    {"journal": [{"ts": 1e308, "event": 5, "old": {"a": 1}}, "junk"], "journal_error": "y" * 300},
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


class FakeStore:
    """The methods of config.VaultStore over a fixed doc, never the vault. error is raised by both reads."""

    def __init__(self, doc=None, error=None):
        self.doc, self.error, self.calls = doc, error, 0

    def signature(self):
        self.calls += 1
        if self.error:
            raise self.error
        return "sig0"

    def read(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.doc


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
        self.assertEqual(state["mode"], tui.SENDING)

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
        state, _ = press(tui.new_state(), model, ord("a"), ord("s"), ord("5"), TAB, SPACE, TAB, *keys_of("ab"),
                         ENTER)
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
            state, _ = press(tui.new_state(), model, TAB, ord("p"))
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
        state, _ = press(tui.new_state(), model, ord("a"), ord("/"), *keys_of("pwm"), ENTER)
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
        state, _ = press(state, model, ord("3"))  # on main, 3 toggles the gpus pane, not the tab
        self.assertEqual((state["tab"], state["hidden"]), (0, (3,)))
        state, _ = press(state, model, TAB, ord("3"))  # off main, 3 picks the journal tab
        self.assertEqual(state["tab"], 2)


class StateTableTests(unittest.TestCase):
    """One test per row of the state table in the packet brief."""

    def test_row_1_s_on_selected_actuator_opens_set_edit(self):
        state, requests = press(tui.new_state(), fixture(), ord("a"), ord("s"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertEqual(state["form"]["key"], "cpu-power/pl1_w")

    def test_row_2_s_or_c_with_nothing_selected_stays_browse(self):
        empty = {"status": None, "list": None}
        state, requests = press(tui.new_state(), empty, ord("s"), ord("c"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_row_3_c_on_selected_actuator_opens_clear_confirm(self):
        state, requests = press(tui.new_state(), fixture(), ord("a"), ord("c"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.CONFIRM)
        self.assertEqual(state["confirm"]["request"], {"op": "clear", "key": "cpu-power/pl1_w", "persist": True})

    def test_row_4_p_on_plugins_tab_opens_plugin_confirm(self):
        state, requests = press(tui.new_state(), fixture(), TAB, ord("p"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.CONFIRM)
        self.assertEqual(state["confirm"]["request"],
                         {"op": "plugin", "name": "cpu-power", "enabled": True})

    def test_row_5_p_off_the_plugins_tab_stays_browse(self):
        state, requests = press(tui.new_state(), fixture(), ord("p"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.BROWSE)

    def test_row_6_slash_opens_filter(self):
        state, requests = press(tui.new_state(), fixture(), ord("/"))
        self.assertEqual((state["mode"], requests), (tui.FILTER, []))

    def test_row_7_question_mark_opens_help(self):
        state, requests = press(tui.new_state(), fixture(), ord("?"))
        self.assertEqual((state["mode"], requests), (tui.HELP, []))

    def test_digits_on_main_toggle_their_pane(self):
        state, _ = press(tui.new_state(), fixture(), ord("2"), ord("6"), ord("8"), ord("2"))
        self.assertEqual((state["tab"], state["hidden"]), (0, (6, 8)))
        state, _ = press(state, fixture(), ord("9"))
        self.assertEqual(state["hidden"], (6, 8))

    def test_row_8_tab_and_digits_change_the_tab(self):
        state, requests = press(tui.new_state(), fixture(), TAB)
        self.assertEqual((state["mode"], state["tab"], requests), (tui.BROWSE, 1, []))
        state, _ = press(state, fixture(), ord("3"))
        self.assertEqual((state["mode"], state["tab"]), (tui.BROWSE, 2))
        state, _ = press(state, fixture(), ord("1"))
        self.assertEqual(state["tab"], 0)

    def test_row_9_q_sets_quit_and_stays_browse(self):
        state, requests = press(tui.new_state(), fixture(), ord("q"))
        self.assertEqual((state["mode"], state["quit"], requests), (tui.BROWSE, True, []))

    def test_row_10_filter_takes_printable_and_backspace_and_caps(self):
        state, _ = press(tui.new_state(), fixture(), ord("/"), ord("a"), ord("b"), BACKSPACE)
        self.assertEqual((state["mode"], state["filter"]), (tui.FILTER, "a"))
        state, _ = press(state, fixture(), *keys_of("x" * 100))
        self.assertEqual(len(state["filter"]), tui.MAX_FILTER)

    def test_row_11_filter_enter_keeps_the_filter(self):
        state, requests = press(tui.new_state(), fixture(), ord("/"), *keys_of("pwm"), ENTER)
        self.assertEqual((state["mode"], state["filter"], requests), (tui.BROWSE, "pwm", []))

    def test_row_12_filter_esc_clears_the_filter(self):
        state, requests = press(tui.new_state(), fixture(), ord("/"), ord("x"), ESC)
        self.assertEqual((state["mode"], state["filter"], requests), (tui.BROWSE, "", []))

    def test_row_13_set_edit_keys_tab_space_and_reason_edit_the_form(self):
        state, requests = press(tui.new_state(), fixture(), ord("s"), ord("5"), TAB, SPACE, TAB,
                                *keys_of("ab"))
        self.assertEqual((state["mode"], requests), (tui.SET_EDIT, []))
        self.assertEqual((state["form"]["value"], state["form"]["persist"], state["form"]["reason"]),
                         ("5", False, "ab"))

    def test_row_14_set_edit_enter_on_whole_number_goes_to_confirm(self):
        state, requests = press(tui.new_state(), fixture(), ord("a"), ord("s"), *keys_of("50"), ENTER)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.CONFIRM)
        self.assertEqual(state["confirm"]["request"],
                         {"op": "set", "key": "cpu-power/pl1_w", "value": 50, "persist": True})
        self.assertIsNone(state["confirm"]["warn"])

    def test_row_15_set_edit_enter_on_non_number_shows_inline_error(self):
        state, requests = press(tui.new_state(), fixture(), ord("s"), ord("-"), ENTER)
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertEqual(state["form"]["error"], "value must be a whole number")

    def test_row_16_set_edit_esc_drops_the_form(self):
        state, requests = press(tui.new_state(), fixture(), ord("s"), ord("5"), ESC)
        self.assertEqual((state["mode"], state["form"], requests), (tui.BROWSE, None, []))

    def test_row_17_confirm_enter_returns_request_once_and_moves_to_sending(self):
        state, _ = press(tui.new_state(), fixture(), ord("a"), ord("c"))
        state, requests = press(state, fixture(), ENTER)
        self.assertEqual(requests, [{"op": "clear", "key": "cpu-power/pl1_w", "persist": True}])
        self.assertEqual(state["mode"], tui.SENDING)
        self.assertIsNone(state["confirm"])
        state, again = press(state, fixture(), ENTER)
        self.assertEqual(again, [])

    def test_row_18_confirm_esc_sends_nothing(self):
        state, requests = press(tui.new_state(), fixture(), ord("c"), ESC)
        self.assertEqual((state["mode"], requests), (tui.BROWSE, []))

    def test_row_19_confirm_other_key_stays_in_confirm(self):
        state, requests = press(tui.new_state(), fixture(), ord("c"), ord("x"))
        self.assertEqual((state["mode"], requests), (tui.CONFIRM, []))
        self.assertIsNotNone(state["confirm"])

    def test_row_20_successful_send_journals_ok_and_returns_to_browse(self):
        state, _ = press(tui.new_state(), fixture(), ord("c"), ENTER)
        tui.send(FakeClient(), {"op": "clear", "key": "cpu-power/pl1_w", "persist": True}, state, "12:00:00", FakeStore())
        self.assertEqual((state["mode"], state["journal"]),
                         (tui.BROWSE, ["12:00:00 clear cpu-power/pl1_w ok"]))

    def test_row_20_saved_false_is_journaled_and_returns_to_browse(self):
        class Refusing(FakeClient):
            def call(self, request):
                return {"ok": True, "saved": False, "reason": "busy"}
        state, _ = press(tui.new_state(), fixture(), ord("c"), ENTER)
        tui.send(Refusing(), {"op": "clear", "key": "cpu-power/pl1_w", "persist": True}, state, "12:00:00", FakeStore())
        self.assertEqual((state["mode"], state["journal"]),
                         (tui.BROWSE, ["12:00:00 clear cpu-power/pl1_w saved: false (busy)"]))

    def test_row_21_client_error_journals_and_enters_error_with_overlay(self):
        model = fixture()
        state, requests = press(tui.new_state(), model, ord("a"), ord("c"), ENTER)
        tui.send(FakeClient(fail=("clear",)), requests[0], state, "12:00:00", FakeStore())
        self.assertEqual(state["mode"], tui.ERROR)
        self.assertEqual(state["journal"], ["12:00:00 clear cpu-power/pl1_w boom"])
        lines = tui.render(dict(model, ui=state), 100, 30)
        self.assertTrue(any("clear cpu-power/pl1_w failed" in line for line in lines))
        self.assertTrue(any("boom" in line for line in lines))

    def test_row_22_sending_ignores_every_key(self):
        state, _ = press(tui.new_state(), fixture(), ord("c"), ENTER)
        state, requests = press(state, fixture(), ord("x"), ESC, ENTER, TAB)
        self.assertEqual((state["mode"], requests), (tui.SENDING, []))

    def test_row_23_error_enter_or_esc_returns_to_browse_without_resending(self):
        for close_key in (ENTER, ESC):
            state, requests = press(tui.new_state(), fixture(), ord("c"), ENTER)
            tui.send(FakeClient(fail=("clear",)), requests[0], state, "12:00:00", FakeStore())
            state, resent = press(state, fixture(), close_key)
            self.assertEqual((state["mode"], state["error"], resent), (tui.BROWSE, None, []))

    def test_row_24_error_other_key_changes_nothing(self):
        state, requests = press(tui.new_state(), fixture(), ord("c"), ENTER)
        tui.send(FakeClient(fail=("clear",)), requests[0], state, "12:00:00", FakeStore())
        state, resent = press(state, fixture(), ord("x"))
        self.assertEqual((state["mode"], state["error"] is not None, resent), (tui.ERROR, True, []))

    def test_row_25_help_any_key_returns_to_browse(self):
        state, _ = press(tui.new_state(), fixture(), ord("?"))
        state, requests = press(state, fixture(), ord("x"))
        self.assertEqual((state["mode"], requests), (tui.BROWSE, []))

    def test_row_26_a_toggles_all_keys(self):
        state, requests = press(tui.new_state(), fixture(), ord("a"))
        self.assertEqual((state["mode"], state["all_keys"], requests), (tui.BROWSE, True, []))
        self.assertEqual(state["sel"], "cpu-power/pl1_w")
        state, requests = press(state, fixture(), ord("a"))
        self.assertEqual((state["mode"], state["all_keys"], requests), (tui.BROWSE, False, []))
        self.assertEqual(state["sel"], "ec/pwm2")  # the old selection is hidden, so the first claimed key takes it

    def test_s_on_default_view_opens_the_requested_key_never_a_hidden_one(self):
        state, _ = press(tui.new_state(), fixture(), ord("s"))
        self.assertEqual(state["form"]["key"], "ec/pwm2")

    def test_set_dialog_live_preview_shows_the_request_json(self):
        model = fixture()
        state, _ = press(tui.new_state(), model, ord("a"), ord("s"), *keys_of("150"))
        shown = json.dumps({"op": "set", "key": "cpu-power/pl1_w", "value": 150, "persist": True},
                           sort_keys=True)
        lines = tui.render(dict(model, ui=state), 160, 50)
        self.assertTrue(any("will send " + shown in line for line in lines))
        self.assertTrue(any("[ Enter confirm ]  [ Esc ]" in line for line in lines))
        state, _ = press(tui.new_state(), model, ord("s"), ord("-"))
        lines = tui.render(dict(model, ui=state), 160, 50)
        self.assertFalse(any("will send" in line for line in lines))

    def test_plugins_switch_column_is_on_for_running_and_off_for_off(self):
        state, _ = press(tui.new_state(), fixture(), TAB)
        lines = [line.rstrip() for line in tui.render(dict(fixture(), ui=state), 120, 30)]
        ec_row = next(line for line in lines if line.lstrip("▶ ").startswith("ec "))
        cpu_row = next(line for line in lines if line.lstrip("▶ ").startswith("cpu-power"))
        self.assertTrue(ec_row.endswith("on"), ec_row)
        self.assertTrue(cpu_row.endswith("off"), cpu_row)

    def test_key_bar_in_browse_is_the_wireframe_text(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)
        self.assertTrue(lines[-1].startswith(
            "╰ s set  c clear  p plugin  / filter  a all keys  ↑↓ select  1-8 panes  tab tabs  ? help  q quit ─"), lines[-1])

    def test_power_sum_counts_the_cpu_package_once_and_sums_limits(self):
        readings = {"nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/blackwell_power_draw_w": 96,
                    "nvml-gpu/ada_power_limit_w": 80, "nvml-gpu/ada_power_draw_w": 62,
                    "cpu-power/pl1_w": 100, "cpu-power/pl2_w": 170,
                    "cpu/rapl.package-0.power_w": 40}
        self.assertEqual(tui._power_rows(readings)[-1], "sum 198 of 360 W · EcoFlow in — W")

    def test_power_cpu_draw_sums_every_rapl_package_like_the_web(self):
        readings = {"nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/blackwell_power_draw_w": 96,
                    "nvml-gpu/ada_power_limit_w": 80, "nvml-gpu/ada_power_draw_w": 62,
                    "cpu-power/pl1_w": 100, "cpu-power/pl2_w": 170,
                    "cpu/rapl.package-0.power_w": 30, "cpu/rapl.package-1.power_w": 20}
        rows = tui._power_rows(readings)
        self.assertTrue(rows[2].endswith("   50 W"), rows[2])
        self.assertTrue(rows[3].endswith("   50 W"), rows[3])
        self.assertEqual(rows[-1], "sum 208 of 360 W · EcoFlow in — W")

    def test_b70_power_row_is_outside_the_sum(self):
        base = {"nvml-gpu/blackwell_power_limit_w": 110, "nvml-gpu/blackwell_power_draw_w": 96,
                "nvml-gpu/ada_power_limit_w": 80, "nvml-gpu/ada_power_draw_w": 62,
                "cpu-power/pl1_w": 100, "cpu-power/pl2_w": 170, "cpu/rapl.package-0.power_w": 40}
        with_b70 = dict(base, **{"xe-b70-power/power_cap_w": 275, "xe-b70-power/power_draw_w": 140.0})
        rows = tui._power_rows(with_b70)
        self.assertEqual(rows[4], "B70        275 W ███████░░░░░░░  140 W")
        self.assertEqual(rows[-1], tui._power_rows(base)[-1])
        self.assertEqual(rows[-1], "sum 198 of 360 W · EcoFlow in — W")

    def test_compact_119x50_render_has_the_b70_power_row_every_line_119_wide(self):
        model = fixture()
        lines = tui.render(dict(model, ui=tui.new_state()), 119, 50)
        self.assertEqual({len(line) for line in lines}, {119})
        self.assertTrue(any("B70        275 W ███████░░░░░░░  140 W" in line for line in lines))


class RenderTests(unittest.TestCase):
    def test_t4_every_actuator_row_shows_stock_or_dash(self):
        for floor, expected in ((3.5, "3.5"), (None, "—")):
            state, _ = press(tui.new_state(), fixture(floor=floor), ord("a"))
            lines = tui.render(dict(fixture(floor=floor), ui=state), 200, 60)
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

    def test_actuators_show_claimed_keys_by_default_and_every_key_after_a(self):
        model = fixture()
        lines = tui.render(dict(model, ui=tui.new_state()), 160, 60)
        self.assertTrue(any("ec/pwm2" in line and ".." in line for line in lines))
        self.assertFalse(any("cpu-power/pl1_w" in line for line in lines))
        self.assertFalse(any("ec/pwm1" in line for line in lines))
        self.assertTrue(any("actuators (filter: all · claimed)" in line for line in lines))
        state, _ = press(tui.new_state(), model, ord("a"))
        lines = tui.render(dict(model, ui=state), 160, 60)
        for key in ("cpu-power/pl1_w", "ec/pwm1", "ec/pwm2"):
            self.assertTrue(any(key in line and ".." in line for line in lines), key)
        self.assertTrue(any("actuators (filter: all · all keys)" in line for line in lines))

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
                 state, "12:00:00", FakeStore())
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 120 boom"])

    def test_saved_false_is_journaled_with_reason(self):
        class Refusing(FakeClient):
            def call(self, request):
                return {"ok": True, "saved": False, "reason": "busy"}
        state = tui.new_state()
        tui.send(Refusing(), {"op": "clear", "key": "ec/pwm2", "persist": True}, state, "12:00:00", FakeStore())
        self.assertEqual(state["journal"], ["12:00:00 clear ec/pwm2 saved: false (busy)"])

    def test_history_is_capped(self):
        history = {}
        for value in range(tui.HISTORY_LEN + 40):
            tui.record_history(history, {"ec/temp_cpu": float(value)})
        self.assertEqual(len(history["ec/temp_cpu"]), tui.HISTORY_LEN)
        self.assertEqual(history["ec/temp_cpu"][0], 40.0)
        self.assertEqual(history["ec/temp_cpu"][-1], float(tui.HISTORY_LEN + 39))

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
        # Ada has no reading, so both totals are a dash; the CPU package draw is never counted twice.
        self.assertEqual(rows[-1], "sum — of — W · EcoFlow in 312 W")

    def test_due_polls_only_after_the_period(self):
        self.assertTrue(tui.due(None, 5.0, 1.0))
        self.assertFalse(tui.due(5.0, 5.5, 1.0))
        self.assertFalse(tui.due(5.0, 5.999, 1.0))
        self.assertTrue(tui.due(5.0, 6.0, 1.0))


class MainScreenTests(unittest.TestCase):
    def test_compact_119x50_has_six_panes_every_line_119_wide_and_straight_joins(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 119, 50)
        self.assertEqual({len(line) for line in lines}, {119})
        self.assertTrue(lines[0].startswith("╭ boardctl ─ ms02 ─ — ─ tick — ") and lines[0].endswith(" ╮"))
        self.assertTrue(lines[-1].startswith("╰ s set") and lines[-1].endswith("─╯"))
        rules = [line for line in lines if line.startswith("├")]
        self.assertEqual([line[:line.index("─")] for line in rules],
                         ["├ power budget ", "├ fans ", "├ actuators (filter: all · claimed) ", "├ journal "])
        readings = dict(tui._readings(fixture()))
        left_rows = tui._power_rows(readings) + tui._fan_rows(readings, fixture()["status"]["claims"], {})
        join = 1 + tui._pane_left(left_rows, 119)  # the left column is only as wide as its longest row
        self.assertEqual(rules[0].index("┬"), join)
        self.assertEqual(rules[0][join:], "┬" + " thermals ".ljust(119 - join - 2, "─") + "┤")
        self.assertEqual(rules[1][join], "┼")  # the fans rule continues the join above it
        self.assertEqual(rules[2][join], "┴")  # the actuators rule closes the join above it
        self.assertEqual(rules[3][1:], " journal ".ljust(117, "─") + "┤")
        for line in lines:
            if "░" in line[1:join]:  # a power row: the pane join runs straight through
                self.assertEqual((line[0], line[join], line[118]), ("│", "│", "│"))

    def test_sensor_names_values_and_sparklines_start_at_fixed_columns(self):
        readings = {"hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.0, "nvml-fan/blackwell_temp": 52.0,
                    "hwmon-ro/nvme.nvme0.temp1": 39.0, "nvml-fan/ada_temp": 48.0,
                    "hwmon-ro/xe.0000:89:00.0.temp1": 44.0, "ec/temp_board2": 41.0}
        history = {key: [float((i * (n + 3)) % 17) for i in range(60)] for n, key in enumerate(readings)}
        model = dict(fixture(), ui=tui.new_state())
        model["list"] = dict(model["list"], readings=readings)
        model["history"] = history
        lines = tui.render(model, 119, 50)
        join = next(line for line in lines if line.startswith("├ power budget")).index("┬")
        rows = [line[join + 1:] for line in lines if "°C" in line[join + 1:]]  # the thermals pane, right of the join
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
        fan_rows = [line for line in lines if "pwm " in line[1:join]]  # the fans pane, left of the join
        self.assertEqual([line[1:11].strip() for line in fan_rows],
                         ["CPU Fan", "SYS Fan 1", "SYS Fan 2", "PCIE", "B70", "Blackwell", "Ada"])
        self.assertEqual([line[22:25] for line in fan_rows], ["pwm"] * 7)  # the pwm column is fixed
        bar_rows = [line for line in lines if "░" in line[1:join] or "█" in line[1:join]]
        self.assertEqual([line[18:32] for line in bar_rows], ["░" * 14] * 5)  # no power readings: empty bars, B70 row included

    def test_fan_rows_start_with_exact_text_for_rpm_pct_and_no_rpm_rows(self):
        readings = {"ec/fan_cpu": 1840, "ec/pwm1": 120, "nvml-fan/blackwell_fan": 30,
                    "nvml-fan/ada_fan": 35, "xe-b70/fan": 51, "xe-b70/fan_rpm": 0}
        rows = tui._fan_rows(readings, {"ec/pwm1": "ec"}, {})
        self.assertTrue(rows[0].startswith("CPU Fan    1840 rpm  pwm 120  boardctl"))
        self.assertTrue(rows[4].startswith("B70" + " " * 11 + "0 rpm  pwm  51  factory"))
        self.assertTrue(rows[5].startswith("Blackwell         —  pwm 30%  service"))

    def test_fan_rows_sparkline_follows_rpm_or_duty_history(self):
        rising = {"ec/fan_cpu": [float(i) for i in range(1, 13)]}
        rows = tui._fan_rows({}, {}, rising)
        self.assertTrue(rows[0].rstrip().endswith("█"))
        duty = {"ec/pwm4": [10.0, 20.0, 30.0]}  # PCIE reports no rpm, so its sparkline falls back to duty
        rows = tui._fan_rows({}, {}, duty)
        self.assertTrue(rows[3].rstrip().endswith("█"))

    def test_fan_word_service_is_dim_on_the_blackwell_row(self):
        row = tui._fan_rows({"nvml-fan/blackwell_fan": 30}, {}, {})[5]
        at = row.index("service")
        self.assertIn((at, at + 7, "dim"), tui.spans(row))

    def test_status_line_is_exact_with_policy_derived_from_clients(self):
        def status_line(model):
            return tui.render(dict(model, ui=tui.new_state()), 160, 50)[1]

        self.assertEqual(status_line(fixture()),
                         ("│● live  plugins 1/3  budget — W enforcing  policy off  drift absent  trip none").ljust(159) + "│")
        on_model = fixture()
        on_model["status"] = dict(on_model["status"], clients={"policy": {"period_s": 2}})
        self.assertEqual(status_line(on_model),
                         ("│● live  plugins 1/3  budget — W enforcing  policy on  drift absent  trip none").ljust(159) + "│")

    def test_title_box_and_status_line_show_commit_tick_budget_and_drift_when_present(self):
        model = fixture()
        model["status"] = dict(model["status"], tick_s=1.0, budget_w=285,
                               commit="9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6", clients={"drift": {}})
        top, line = tui.render(dict(model, zone="EST", ui=tui.new_state()), 160, 50)[:2]
        left = "╭ boardctl ─ ms02 ─ 9f3c2ab ─ tick 1s ─ refresh 1s "
        right = " 12:00:00 EST ╮"
        self.assertEqual(top, left + "─" * (160 - len(left) - len(right)) + right)
        self.assertEqual(line, ("│● live  plugins 1/3  budget 285 W enforcing  policy off  drift configured  trip none")
                         .ljust(159) + "│")

    def test_title_box_top_is_exact_with_dashes_for_unreported_fields(self):
        top = tui.render(dict(fixture(), zone="EST", ui=tui.new_state()), 160, 50)[0]
        left = "╭ boardctl ─ ms02 ─ — ─ tick — ─ refresh 1s "  # the refresh time follows the tick (operator 2026-12-12)
        right = " 12:00:00 EST ╮"  # 15 columns
        self.assertEqual(top, left + "─" * (160 - len(left) - len(right)) + right)

    def test_actuator_key_column_fits_the_longest_visible_key_capped_at_44(self):
        def row(key):
            return (key, "1", "1", "0", "0..1", "o", "s")
        # Each non-KEY column is its header or longest cell, plus 1: NOW 4, TARGET 7, STOCK 6, RANGE 6, OWNER 6, SOURCE 7.
        self.assertEqual(tui._act_cols([row("ec/pwm2"), row("cpu-power/pl1_w")]), (17, 4, 7, 6, 6, 6, 7))
        self.assertEqual(tui._act_cols([row("k" * 80)]), (44, 4, 7, 6, 6, 6, 7))
        self.assertEqual(tui._act_cols([]), (5, 4, 7, 6, 6, 6, 7))

    def test_actuator_cells_never_cut_a_value_and_columns_line_up(self):
        model = fixture()
        model["list"]["actuators"]["cpu-power/pl1_w"].update(min=-1000, max=1000, owner="cpu-power")
        model["status"]["requests"]["cpu-power/pl1_w"] = {"kind": "transient", "value": 5}
        state = tui.new_state()
        state["all_keys"] = True
        lines = tui.render(dict(model, ui=state), 160, 50)
        header = next(line for line in lines if "KEY" in line)
        row = next(line for line in lines if "cpu-power/pl1_w" in line)
        self.assertIn("-1000..1000", row)
        self.assertEqual(header.index("RANGE"), row.index("-1000..1000"))
        self.assertEqual(header.index("OWNER"), row.index("cpu-power", row.index("-1000..1000")))
        self.assertEqual(header.index("SOURCE"), row.index("transient"))

    def test_offset_keys_show_signed_cells_and_other_keys_plain(self):
        model = fixture()
        model["list"]["actuators"]["nvml-gpu/blackwell_gfx_offset_mhz"] = {
            "min": -300, "max": 200, "value": 180, "floor": 0, "owner": None}
        model["list"]["actuators"]["ec/other"] = {"min": 0, "max": 255, "value": 120, "floor": 0, "owner": None}
        model["status"]["requests"]["nvml-gpu/blackwell_gfx_offset_mhz"] = {"kind": "operator", "value": 180}
        state = tui.new_state()
        state["all_keys"] = True
        cells = {cell[0]: cell for cell in tui._actuator_cells(model, state)}
        self.assertEqual(cells["nvml-gpu/blackwell_gfx_offset_mhz"][1:5],
                         ("+180", "+180", "0", "-300..+200"))
        self.assertEqual(cells["ec/other"][1], "120")

    def test_b70_fan_percent_ends_its_gpu_row_or_shows_a_dash(self):
        self.assertTrue(tui._gpu_rows({"xe-b70/fan": 51})[2].endswith("fan 20%"))
        self.assertTrue(tui._gpu_rows({})[2].endswith("fan —"))

    def test_actuator_columns_follow_the_key_column_directly(self):
        state, _ = press(tui.new_state(), fixture(), ord("a"))
        lines = tui.render(dict(fixture(), ui=state), 160, 50)
        header = next(line for line in lines if "KEY" in line)
        self.assertEqual(header.index("NOW"), 1 + 2 + 17 + 1)  # frame bar, marker column, KEY width, one space
        self.assertEqual(header[21:24], "NOW")

    def test_empty_right_title_draws_a_plain_rule_at_the_join(self):
        rule = tui._split_rule("actuators", "", 160, "┴", 79)
        self.assertEqual(rule, "├" + " actuators ".ljust(79, "─") + "┴" + "─" * 78 + "┤")

    def test_glob_sensor_history_is_the_max_across_keys_so_it_never_jumps(self):
        glob = "hwmon-ro/xe.0000:89:00.0.temp*"
        history = {"hwmon-ro/xe.0000:89:00.0.temp1": [1.0, 5.0, 2.0],
                   "hwmon-ro/xe.0000:89:00.0.temp2": [4.0, 1.0, 3.0]}
        self.assertEqual(tui._sensor_series(history, glob), [4.0, 5.0, 3.0])
        self.assertEqual(tui._sensor_value({"hwmon-ro/xe.0000:89:00.0.temp1": 44.0,
                                            "hwmon-ro/xe.0000:89:00.0.temp2": 40.0}, glob), 44.0)

    def test_missing_key_prints_a_dash_and_does_not_raise(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 119, 50)  # the fixture has no thermal keys
        join = next(line for line in lines if line.startswith("├ power budget")).index("┬")
        cpu = next(line for line in lines if "CPU pkg" in line)
        self.assertEqual(cpu[join + 1:join + 29], "CPU pkg".ljust(10) + "    —" + " " + " " * 12)


    def test_hide_fans_drops_the_pcie_row_and_keeps_every_pane_height(self):
        shown = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)
        hidden_model = fixture()
        hidden_model["status"]["clients"] = {"ui": {"hide_fans": ["ec/pwm4"]}}
        hidden = tui.render(dict(hidden_model, ui=tui.new_state()), 160, 50)
        self.assertEqual(len(hidden), len(shown))
        self.assertFalse(any("PCIE" in line for line in hidden))
        self.assertTrue(any("PCIE" in line for line in shown))
        self.assertEqual([i for i, line in enumerate(hidden) if line.startswith("├")],
                         [i for i, line in enumerate(shown) if line.startswith("├")])
        self.assertEqual(hidden[-1], shown[-1])

    def test_malformed_hide_fans_hides_nothing_and_never_raises(self):
        shown = tui.render(dict(fixture(), ui=tui.new_state()), 160, 50)
        for value in ("ec/pwm4", {"ec/pwm4": True}, [5]):
            with self.subTest(value=value):
                model = fixture()
                model["status"]["clients"] = {"ui": {"hide_fans": value}}
                self.assertEqual(tui._hidden_fans(model["status"]), set())
                self.assertEqual(tui.render(dict(model, ui=tui.new_state()), 160, 50), shown)
        for clients in ("ui", ["ui"], {"ui": "ec/pwm4"}):
            with self.subTest(clients=clients):
                self.assertEqual(tui._hidden_fans({"clients": clients}), set())

    def test_blackwell_rpm_reading_is_drawn_in_its_row(self):
        row = tui._fan_rows({"nvml-fan/blackwell_fan_rpm": 5123}, {}, {})[5]
        self.assertTrue(row.startswith("Blackwell " + "5123 rpm".rjust(9)))

class SparklineTests(unittest.TestCase):
    def test_sixty_samples_scale_to_all_eight_levels(self):
        line = tui._spark([float(i) for i in range(60)], width=60)
        self.assertEqual(line, "".join(tui.SPARK[round(i / 59 * 7)] for i in range(60)))  # level = scaled min..max

    def test_constant_series_is_a_flat_line_not_an_error(self):
        self.assertEqual(tui._spark([5.0] * 60), tui.SPARK[0] * tui.SPARK_W)


class JournalAndLayoutTests(unittest.TestCase):
    EXAMPLE = {"ts": 1765131598, "event": "set", "key": "ec/pwm2", "old": 118, "new": 120,
               "reason": "cpu curve", "source": "policy"}

    def test_journal_line_is_the_wireframe_text(self):
        expected = time.strftime("%H:%M:%S", time.localtime(1765131598)) + " set ec/pwm2 118→120 (cpu curve) policy"
        self.assertEqual(tui._journal_line(self.EXAMPLE), expected)
        self.assertEqual(tui._journal_line({"ts": "x", "name": "ec"}), "--:--:-- ec")

    def test_journal_failure_keeps_the_screen_and_sets_journal_error(self):
        good = fixture()
        client = FakeClient(status=good["status"], listing=good["list"], fail=("journal",))
        model = tui.new_model("ms02")
        tui.poll(client, model, 1000.0, 1000.0)
        self.assertIsNone(model["error"])
        self.assertEqual(model["journal_error"], "boom")
        self.assertIsNone(model["stale_s"])

    def test_main_pane_shows_the_two_newest_entries_newest_first(self):
        older = dict(self.EXAMPLE, event="older")
        newer = dict(self.EXAMPLE, event="newer")
        model = dict(fixture(), journal=[dict(self.EXAMPLE, event="oldest"), older, newer], ui=tui.new_state())
        lines = tui.render(model, 160, 50)
        at_newer = next(i for i, line in enumerate(lines) if tui._journal_line(newer) in line)
        at_older = next(i for i, line in enumerate(lines) if tui._journal_line(older) in line)
        self.assertLess(at_newer, at_older)
        self.assertFalse(any("oldest" in line for line in lines))

    def test_main_pane_shows_the_journal_error_when_there_are_no_entries(self):
        model = dict(fixture(), journal=[], journal_error="boom", ui=tui.new_state())
        self.assertTrue(any(line.startswith("│journal: boom") for line in tui.render(model, 160, 50)))

    def test_journal_tab_shows_the_journal_error_when_there_are_no_entries(self):
        model = tui.new_model()
        model["journal_error"] = "unknown op 'journal'"
        model["ui"] = tui.new_state()
        model["ui"]["tab"] = 2
        lines = [line.rstrip() for line in tui.render(model, 100, 20)]
        self.assertTrue(any("journal: unknown op 'journal'" in line for line in lines), lines)

    def test_journal_tab_shows_daemon_entries_then_this_session_rule(self):
        state, _ = press(tui.new_state(), fixture(), TAB, TAB)
        model = dict(fixture(), journal=[self.EXAMPLE], ui=state)
        lines = tui.render(model, 160, 50)
        daemon = next(i for i, line in enumerate(lines) if tui._journal_line(self.EXAMPLE) in line)
        session = next(i for i, line in enumerate(lines) if line.startswith("├ this session "))
        self.assertLess(daemon, session)

    def test_journal_tab_lists_the_newer_daemon_entry_on_the_line_above_the_older(self):
        older = dict(self.EXAMPLE, event="older", ts=1765131598)
        newer = dict(self.EXAMPLE, event="newer", ts=1765131600)
        state, _ = press(tui.new_state(), fixture(), TAB, TAB)
        model = dict(fixture(), journal=[older, newer], ui=state)
        lines = tui.render(model, 160, 50)
        at_newer = next(i for i, line in enumerate(lines) if tui._journal_line(newer) in line)
        at_older = next(i for i, line in enumerate(lines) if tui._journal_line(older) in line)
        self.assertEqual(at_older, at_newer + 1)

    def test_journal_line_missing_side_and_non_string_values(self):
        clock = time.strftime("%H:%M:%S", time.localtime(1765131598))
        self.assertEqual(tui._journal_line({"ts": 1765131598, "event": "set", "key": "k", "new": 120}),
                         clock + " set k →120")
        self.assertEqual(tui._journal_line({"ts": 1765131598, "event": 5, "name": "x", "source": ["a"]}),
                         clock + " 5 x [\"a\"]")
        self.assertEqual(tui._clock(1e308), "--:--:--")

    def test_poll_keeps_last_good_journal_entries_and_rejects_a_non_list(self):
        good = fixture()
        client = FakeClient(status=good["status"], listing=good["list"])
        client.replies["journal"] = {"ok": True, "entries": [self.EXAMPLE]}
        model = tui.new_model("ms02")
        tui.poll(client, model, 1000.0, 1000.0)
        client.fail.add("journal")
        tui.poll(client, model, 1001.0, 1001.0)
        self.assertEqual(model["journal"], [self.EXAMPLE])
        self.assertEqual(model["journal_error"], "boom")
        client.fail.discard("journal")
        client.replies["journal"] = {"ok": True, "entries": "x"}
        tui.poll(client, model, 1002.0, 1002.0)
        self.assertEqual(model["journal"], [])
        self.assertIsNone(model["journal_error"])

    def test_offset_cell_dash_for_missing_and_pane_width_cap(self):
        self.assertEqual(tui._offset_cell(None), "—")
        self.assertEqual(tui._offset_cell(-300), "-300")
        self.assertEqual(tui._pane_left(["x" * 100], 160), 79)
        self.assertEqual(tui._pane_left([], 160), 1)

    def test_compact_119x50_join_sits_at_the_left_width_for_power_and_fans(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 119, 50)
        self.assertEqual({len(line) for line in lines}, {119})
        self.assertTrue(any("B70        275 W ███████░░░░░░░  140 W" in line for line in lines))
        readings = dict(tui._readings(fixture()))
        left = tui._power_rows(readings) + tui._fan_rows(readings, fixture()["status"]["claims"], {})
        join = 1 + max(len(row) for row in left) + 1
        self.assertEqual(next(l for l in lines if l.startswith("├ power budget")).index("┬"), join)
        self.assertEqual(next(l for l in lines if l.startswith("├ fans")).index("┼"), join)


MODES = {tui.BROWSE, tui.FILTER, tui.SET_EDIT, tui.CONFIRM, tui.SENDING, tui.ERROR, tui.HELP,
         tui.CURVE_VIEW, tui.CURVE_EDIT}


def _fuzz_seed(seed):
    rng = random.Random(seed)
    state = tui.new_state()
    # Odd seeds fail every write, so the ERROR path runs; even seeds never fail.
    client = FakeClient(fail=("set", "clear", "plugin") if seed % 2 else ())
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
            if pre_mode == tui.CONFIRM and key in tui.ENTER_KEYS:
                problems.append((step, "T1 Enter in CONFIRM sent nothing"))
        else:
            # (a) a request is returned only by row 17: an Enter in CONFIRM, moving to SENDING.
            if not (pre_mode == tui.CONFIRM and key in tui.ENTER_KEYS and state["mode"] == tui.SENDING):
                problems.append((step, "a request returned outside row 17"))
            # (b) the Enter returns the shown request once, and the confirm is cleared.
            if pre is None or json.dumps(request, sort_keys=True) != json.dumps(pre, sort_keys=True):
                problems.append((step, "T2 sent object differs from shown object"))
            if state["confirm"] is not None:
                problems.append((step, "(b) confirm not cleared after its Enter"))
            if request.get("op") not in OPS:
                problems.append((step, "T3 op outside the allowed set"))
            if request.get("op") == "set" and type(request.get("value")) is not int:
                problems.append((step, "set value is not an int"))
            tui.send(client, request, state, "00:00:00", FakeStore())
            if state["mode"] == tui.ERROR and client.sent[-1]["op"] not in client.fail:
                problems.append((step, "(e) ERROR without a ClientError from the send"))
        # (c) Esc never returns a request.
        if key == ESC and request is not None:
            problems.append((step, "(c) Esc returned a request"))
        # (d) the mode is always one of the seven.
        if state["mode"] not in MODES:
            problems.append((step, "(d) mode outside the seven"))
        # (f) render at 160x50 and 80x24 never raises and every line is exactly the width.
        for width, height in ((160, 50), (80, 24)):
            try:
                lines = tui.render(dict(model, ui=state), width, height)
            except Exception as exc:  # any render failure is a finding, not a crash of the fuzz
                problems.append((step, f"(f) render raised {exc!r}"))
                continue
            if any(len(line) != width for line in lines):
                problems.append((step, f"(f) a line is not {width} wide"))
    if any(sent.get("op") not in OPS for sent in client.sent):
        problems.append((FUZZ_STEPS, "T3 recorded op outside the allowed set"))
    return problems


class FuzzTests(unittest.TestCase):
    def setUp(self):
        # The fuzz draws the same few graphs 840,000 times. Each distinct graph is drawn once by the real function.
        real = tui_kit.braille_graph
        drawn = lru_cache(maxsize=None)(lambda values, *rest: tuple(real(values, *rest)))
        patch = mock.patch.object(tui_kit, "braille_graph", lambda values, *rest: list(drawn(tuple(values), *rest)))
        patch.start()
        self.addCleanup(patch.stop)

    @in_parts(FUZZ_SEEDS, 12)
    def test_t1_t2_t3_seeded_fuzz_has_no_failing_seed(self, seeds):
        failing = {seed: problems for seed in seeds if (problems := _fuzz_seed(seed))}
        self.assertEqual(len(failing), 0, list(failing.items())[:3])


class SocketTests(unittest.TestCase):
    def test_copied_client_talks_to_a_real_unix_socket(self):
        replies = {"status": {"ok": True, "plugins": {"ec": {"state": "running"}}},
                   "list": {"ok": True, "readings": {"ec/temp_cpu": 60.5}, "actuators": {}},
                   "journal": {"ok": True, "entries": [], "skipped": 0},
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
                for _ in range(4):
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
                     state, "12:00:00", FakeStore())
            worker.join(5)
        self.assertEqual(seen, ["status", "list", "journal", "set"])
        self.assertEqual(model["status"]["plugins"]["ec"]["state"], "running")
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 120 ok"])

    @staticmethod
    def _counting_factory(fails, calls):
        """A socket factory whose first `fails` connects raise BlockingIOError, the rest reach the real socket."""
        real = socket.socket

        class Flaky(real):
            def connect(self, address):
                calls.append(address)
                if len(calls) <= fails:
                    raise BlockingIOError(11, "Resource temporarily unavailable")
                return super().connect(address)

        return lambda *args, **kwargs: Flaky(*args, **kwargs)

    def _serve(self, path, delay=0.0):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(path)
        server.listen(3)

        def serve():
            conn, _ = server.accept()
            with conn:
                conn.makefile("rb").readline()
                time.sleep(delay)
                try:
                    conn.sendall(b'{"ok": true}\n')
                except OSError:
                    pass  # the client gave up first

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)

    def test_connect_retries_a_full_backlog_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "b.sock")
            self._serve(path)
            calls = []
            with mock.patch.object(tui.socket, "socket", self._counting_factory(2, calls)):
                reply = tui.Client(path).call({"op": "status"})
        self.assertEqual(reply, {"ok": True})
        self.assertEqual(len(calls), 3)

    def test_connect_gives_up_at_the_deadline(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(tui, "TIMEOUT_S", 0.3), \
                mock.patch.object(tui.socket, "socket", self._counting_factory(10 ** 6, calls)):
            start = time.monotonic()
            with self.assertRaises(tui.ClientError) as ctx:
                tui.Client(os.path.join(tmp, "b.sock")).call({"op": "status"})
            elapsed = time.monotonic() - start
        self.assertIn("unreachable", str(ctx.exception))
        self.assertLess(elapsed, 2.0)

    def test_missing_socket_fails_at_once(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(tui.socket, "socket", self._counting_factory(0, calls)):
            start = time.monotonic()
            with self.assertRaises(tui.ClientError):
                tui.Client(os.path.join(tmp, "missing.sock")).call({"op": "status"})
            elapsed = time.monotonic() - start
        self.assertEqual(len(calls), 1)
        self.assertLess(elapsed, 0.5)

    def test_a_slow_reply_inside_the_deadline_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "b.sock")
            self._serve(path, delay=2.5)
            reply = tui.Client(path).call({"op": "status"})
        self.assertEqual(reply, {"ok": True})

    def test_a_reply_slower_than_the_deadline_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "b.sock")
            self._serve(path, delay=1.0)
            with mock.patch.object(tui, "TIMEOUT_S", 0.3):
                with self.assertRaises(tui.ClientError):
                    tui.Client(path).call({"op": "status"})


class ColorSpanTests(unittest.TestCase):
    def test_row_1_box_chars_are_frame(self):
        self.assertEqual(tui.spans("┌─┐"), [(0, 1, "frame"), (1, 2, "frame"), (2, 3, "frame")])

    def test_row_2_em_dash_is_dim(self):
        self.assertEqual(tui.spans("┌─┐ —"), [(0, 1, "frame"), (1, 2, "frame"), (2, 3, "frame"), (4, 5, "dim")])

    def test_row_3_live_is_ok(self):
        self.assertEqual(tui.spans("● live  plugins"), [(0, 6, "ok")])

    def test_row_4_stale_phrase_is_bad_up_to_two_spaces(self):
        self.assertEqual(tui.spans("● stale 7s: boom  x"), [(0, 16, "bad")])

    def test_row_5_no_data_is_dim(self):
        self.assertEqual(tui.spans("○ no data yet"), [(0, 13, "dim")])

    def test_row_6_trip_word_ok_or_bad(self):
        self.assertEqual(tui.spans("x trip none"), [(7, 11, "ok")])
        self.assertEqual(tui.spans("trip yes"), [(5, 8, "bad")])

    def test_row_7_policy_word_ok_or_dim(self):
        self.assertEqual(tui.spans("policy on"), [(7, 9, "ok")])
        self.assertEqual(tui.spans("policy off"), [(7, 10, "dim")])

    def test_row_8_drift_word_ok_or_dim(self):
        self.assertEqual(tui.spans("drift configured"), [(6, 16, "ok")])
        self.assertEqual(tui.spans("drift absent"), [(6, 12, "dim")])

    def test_row_9_budget_state_enforcing_ok_else_warn(self):
        self.assertEqual(tui.spans("budget 285 W enforcing"), [(13, 22, "ok")])
        self.assertEqual(tui.spans("budget — W drifting"), [(7, 8, "dim"), (11, 19, "warn")])

    def test_row_10_p0_equals_p2_ok_and_p0_differs_p2_warn(self):
        self.assertEqual(tui.spans("P0=P2 x P0≠P2"), [(0, 5, "ok"), (8, 13, "warn")])

    def test_row_11_fan_word_frame_for_policy_dim_for_bios(self):
        self.assertIn((18, 24, "frame"), tui.spans("│CPU Fan pwm 120  policy   │"))
        self.assertIn((18, 22, "dim"), tui.spans("│CPU Fan pwm 120  bios   │"))
        self.assertIn((9, 15, "frame"), tui.spans("x pwm 0  policy y"))  # wherever it sits in the line

    def test_fan_word_colored_on_a_live_frame(self):
        lines = tui.render(dict(fixture(), ui=tui.new_state()), 119, 50)
        fan = [line for line in lines if "pwm " in line]
        self.assertEqual(len(fan), 7)
        for line in fan:
            word = next(w for w in ("policy", "boardctl", "bios", "factory", "service") if w in line)
            role = "frame" if word == "policy" else "dim"
            self.assertIn((line.index(word), line.index(word) + len(word), role), tui.spans(line))

    def test_row_12_bar_bands_and_dim_empty_cells(self):
        self.assertEqual(tui.spans("x" + "█" * 9 + "░" * 5 + "y"), [(1, 10, "ok"), (10, 15, "dim")])
        self.assertEqual(tui.spans("x" + "█" * 11 + "░" * 3 + "y"), [(1, 12, "warn"), (12, 15, "dim")])
        self.assertEqual(tui.spans("x" + "█" * 13 + "░" * 1 + "y"), [(1, 14, "bad"), (14, 15, "dim")])
        self.assertEqual(tui.spans("x" + "░" * 14 + "y"), [(1, 15, "dim")])  # 0 of 14: one dim span
        self.assertEqual(tui.spans("x" + "█" * 14 + "y"), [(1, 15, "bad")])  # 14 of 14: one bad span

    def test_row_13_temperature_bands(self):
        self.assertEqual(tui.spans("x79°C ▁▂"), [(1, 8, "ok")])
        self.assertEqual(tui.spans("x80°C ▁▂"), [(1, 8, "warn")])
        self.assertEqual(tui.spans("x89°C ▁▂"), [(1, 8, "warn")])
        self.assertEqual(tui.spans("x90°C ▁▂"), [(1, 8, "bad")])

    def test_row_14_sum_and_offset_text_is_dim(self):
        self.assertIn((1, 8, "dim"), tui.spans("│sum 9 W  │"))
        self.assertIn((1, 27, "dim"), tui.spans("│ offset states covered 1/2 │"))

    def test_row_15_journal_timestamp_is_dim(self):
        self.assertIn((1, 9, "dim"), tui.spans("│12:00:01 x"))

    def test_row_16_selected_row_is_sel(self):
        self.assertIn((1, 10, "sel"), tui.spans("│▶ ec/pwm2  │"))

    def test_empty_line_has_no_spans(self):
        self.assertEqual(tui.spans(""), [])

    def test_render_lines_have_valid_spans(self):
        model = dict(fixture(), ui=tui.new_state())
        for line in tui.render(model, 160, 50):
            for start, end, role in tui.spans(line):
                self.assertTrue(0 <= start < end <= len(line), (line, start, end))
                self.assertIn(role, tui.ROLES)

    def test_fuzz_2000_seeded_strings_never_raise_and_stay_in_bounds(self):
        rng = random.Random(20261207)
        alphabet = tui.FRAME_CHARS + "—●○▶█░▁▂▃▄▅▆▇≠°" + string.digits + string.ascii_letters + " :/=%+-"
        bad = []
        for _ in range(2000):
            line = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
            for start, end, role in tui.spans(line):
                if not (0 <= start < end <= len(line) and role in tui.ROLES):
                    bad.append((line, start, end, role))
                    break
        self.assertEqual(bad, [])

    def test_no_color_flag_turns_color_off(self):
        with mock.patch.dict(os.environ), mock.patch.object(tui.curses, "wrapper") as wrapper:  # main binds NVAULT_CONFIG
            tui.main(["--no-color"])
        self.assertIs(wrapper.call_args[0][5], False)

    def test_no_color_env_turns_color_off(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}), mock.patch.object(tui.curses, "wrapper") as wrapper:
            tui.main([])
        self.assertIs(wrapper.call_args[0][5], False)

    def test_color_is_on_with_no_flag_and_no_color_unset_or_empty(self):
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        for extra in ({}, {"NO_COLOR": ""}):
            with mock.patch.dict(os.environ, dict(env, **extra), clear=True), \
                    mock.patch.object(tui.curses, "wrapper") as wrapper:
                tui.main([])
            self.assertIs(wrapper.call_args[0][5], True, extra)


class _Screen:
    """A recording stand-in for the curses window _draw writes to."""

    def __init__(self, height, width):
        self.size, self.chgat_calls = (height, width), []

    def getmaxyx(self):
        return self.size

    def erase(self):
        pass

    def refresh(self):
        pass

    def addnstr(self, row, col, text, count):
        pass

    def chgat(self, row, col, count, attr):
        self.chgat_calls.append((row, col, count, attr))


class DrawColorTests(unittest.TestCase):
    ATTRS = {role: index for index, role in enumerate(tui.ROLES, start=1)}

    def test_draw_applies_every_span_clipped_to_width_minus_one(self):
        width = 60
        screen = _Screen(12, width)
        model = fixture()
        tui._draw(screen, model, tui.new_state(), self.ATTRS)
        want = []
        for row, line in enumerate(tui.render(dict(model, ui=tui.new_state()), width, 12)):
            for start, end, role in tui.spans(line):
                end = min(end, width - 1)
                if start < end:
                    want.append((row, start, end - start, self.ATTRS[role]))
        self.assertEqual(screen.chgat_calls, want)
        self.assertTrue(want)
        self.assertTrue(all(col + count <= width - 1 for _, col, count, _ in screen.chgat_calls))
        self.assertTrue(any(col + count == width - 1 for _, col, count, _ in screen.chgat_calls))

    def test_draw_without_attrs_applies_no_color(self):
        screen = _Screen(12, 60)
        tui._draw(screen, fixture(), tui.new_state(), None)
        self.assertEqual(screen.chgat_calls, [])


class ConfigRefusing(FakeClient):
    """Refuses config_put with the given daemon error; every other op answers as FakeClient does."""

    def __init__(self, text):
        super().__init__()
        self.text = text

    def call(self, request):
        if request.get("op") == "config_put":
            self.sent.append(request)
            raise tui.ClientError(self.text)
        return super().call(request)


class OrderStore(FakeStore):
    """A FakeStore that records the order of its reads."""

    def __init__(self, doc=None):
        super().__init__(doc)
        self.order = []

    def signature(self):
        self.order.append("signature")
        return super().signature()

    def read(self):
        self.order.append("read")
        return super().read()


class KeyScreen(_Screen):
    """A window that replays keys through getch and records every line it draws."""

    def __init__(self, keys):
        super().__init__(40, 120)
        self.keys, self.drawn, self.timeouts = list(keys), [], []

    def timeout(self, ms):
        self.timeouts.append(ms)

    def getch(self):
        return self.keys.pop(0) if self.keys else ord("q")

    def addnstr(self, row, col, text, count):
        self.drawn.append(text)


class TakeControlTests(unittest.TestCase):
    """Take control: the pure rule, the set path through config_put, and the dialog's takes-control line."""
    SET = {"op": "set", "key": "ec/pwm2", "value": 5, "persist": True}

    def run_set(self, doc, key="ec/pwm2", client=None, store=None):
        client, store = client or FakeClient(), store or FakeStore(doc)
        state = tui.new_state()
        tui.send(client, dict(self.SET, key=key), state, "12:00:00", store)
        return client, state, store

    def ops(self, client):
        return [request["op"] for request in client.sent]

    def form(self, key, take):
        return {"key": key, "value": "5", "persist": True, "reason": "", "focus": 0,
                "lo": None, "hi": None, "range": "", "take": take}

    def test_take_control_rules(self):
        self.assertEqual(tui.take_control(None, "ec/pwm1"), [])
        self.assertEqual(tui.take_control({"manage": "ec/pwm1"}, "ec/pwm1"), [])
        self.assertEqual(tui.take_control({}, "ec/pwm1"), ["ec/pwm1"])
        self.assertEqual(tui.take_control({"manage": ["ec/pwm1"]}, "ec/pwm1"), [])
        self.assertEqual(tui.take_control({"manage": [BUDGET[0]]}, BUDGET[2]), list(BUDGET[1:]))

    def test_row_1_managed_key_sends_only_the_set(self):
        client, state, _ = self.run_set({"manage": ["ec/pwm2"]})
        self.assertEqual(self.ops(client), ["set"])
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 5 ok"])

    def test_row_2_unmanaged_key_puts_config_then_sets(self):
        client, state, _ = self.run_set({"manage": ["ec/pwm1"]})
        self.assertEqual(self.ops(client), ["config_put", "set"])
        put = client.sent[0]
        self.assertEqual((put["doc"]["manage"], put["expect"]), (["ec/pwm1", "ec/pwm2"], "sig0"))
        self.assertEqual(state["journal"], ["12:00:00 took control of ec/pwm2",
                                            "12:00:00 set ec/pwm2 5 ok"])

    def test_row_3_partial_budget_group_appends_missing_keys_in_budget_order(self):
        client, _, _ = self.run_set({"manage": [BUDGET[0], BUDGET[2]]}, key=BUDGET[1])
        self.assertEqual(self.ops(client), ["config_put", "set"])
        self.assertEqual(client.sent[0]["doc"]["manage"], [BUDGET[0], BUDGET[2], BUDGET[1], BUDGET[3]])

    def test_row_4_whole_budget_group_sends_only_the_set(self):
        client, _, _ = self.run_set({"manage": list(BUDGET)}, key=BUDGET[1])
        self.assertEqual(self.ops(client), ["set"])

    def test_row_5_stale_config_put_sends_no_set_and_says_it_will_reread(self):
        client = ConfigRefusing("the config entry changed since it was read; nothing was written, read it again")
        _, state, _ = self.run_set({"manage": []}, client=client)
        self.assertEqual(self.ops(client), ["config_put"])
        self.assertEqual(state["mode"], tui.ERROR)
        self.assertIn("the config changed since it was read", state["error"]["text"])
        self.assertIn("it will be read again at the next Set", state["error"]["text"])
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 5 " + state["error"]["text"]])

    def test_row_6_other_config_put_error_sends_no_set(self):
        client = ConfigRefusing("disk full")
        _, state, _ = self.run_set({"manage": []}, client=client)
        self.assertEqual(self.ops(client), ["config_put"])
        self.assertEqual((state["mode"], state["error"]["text"]), (tui.ERROR, "not sent: disk full"))
        self.assertEqual(state["journal"], ["12:00:00 set ec/pwm2 5 not sent: disk full"])

    def test_row_7_unreadable_or_absent_store_sends_the_set_alone(self):
        for store in (FakeStore(error=config.ConfigError("x")), FakeStore(error=OSError("x")), FakeStore(None)):
            client, _, _ = self.run_set(None, store=store)
            self.assertEqual(self.ops(client), ["set"])

    def test_row_8_non_dict_doc_or_non_list_manage_sends_the_set_alone(self):
        for doc in (["ec/pwm2"], {"manage": "ec/pwm2"}):
            client, _, _ = self.run_set(doc)
            self.assertEqual(self.ops(client), ["set"])

    def test_row_9_clear_and_plugin_never_read_the_store(self):
        for request in ({"op": "clear", "key": "ec/pwm2", "persist": True},
                        {"op": "plugin", "name": "ec", "enabled": True}):
            client, store = FakeClient(), FakeStore({"manage": []})
            tui.send(client, request, tui.new_state(), "12:00:00", store)
            self.assertEqual((store.calls, self.ops(client)), (0, [request["op"]]))

    def test_row_10_dialog_on_unmanaged_budget_key_names_all_four(self):
        self.assertEqual(tui._take_keys(FakeStore({"manage": []}), BUDGET[0]), list(BUDGET))
        lines = tui._set_lines(self.form(BUDGET[0], list(BUDGET)), 200)
        self.assertIn("this Set takes control: adds " + ", ".join(BUDGET) + " to manage", lines)
        self.assertIn("this Set takes control: adds ec/pwm1 to manage",
                      tui._set_lines(self.form("ec/pwm1", ["ec/pwm1"]), 200))

    def test_row_11_managed_key_or_store_error_shows_no_takes_control_line(self):
        for take in ([], None):
            lines = tui._set_lines(self.form("ec/pwm1", take), 200)
            self.assertFalse(any("takes control" in line for line in lines))
        self.assertIsNone(tui._take_keys(FakeStore(error=config.ConfigError("x")), "ec/pwm1"))
        self.assertEqual(tui._take_keys(FakeStore({"manage": ["ec/pwm1"]}), "ec/pwm1"), [])

    def test_row_12_config_put_is_a_copy_and_the_store_doc_is_unchanged(self):
        doc = {"manage": ["ec/pwm1"], "clients": {"ui": {"hide_fans": []}}}
        before = copy.deepcopy(doc)
        client, _, store = self.run_set(doc)
        self.assertEqual(store.doc, before)
        self.assertEqual(client.sent[0]["doc"]["manage"], ["ec/pwm1", "ec/pwm2"])

    def test_ops_allow_config_put_and_the_set_path_sends_only_allowed_ops(self):
        self.assertIn("config_put", tui.OPS)
        client, _, _ = self.run_set({"manage": []})
        self.assertLessEqual(set(self.ops(client)), tui.OPS)

    def test_signature_is_read_before_the_doc_in_the_dialog_and_the_set_path(self):
        store = OrderStore({"manage": []})
        tui._take_keys(store, "ec/pwm2")
        self.assertEqual(store.order, ["signature", "read"])
        store = OrderStore({"manage": []})
        tui.send(FakeClient(), dict(self.SET, key="ec/pwm2"), tui.new_state(), "12:00:00", store)
        self.assertEqual(store.order, ["signature", "read"])

    def test_run_reads_the_store_once_when_the_set_dialog_opens(self):
        store, screen = FakeStore({"manage": []}), KeyScreen([ord("s"), ord("x"), ESC, ord("q")])
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), store, "ms02", 1.0)
        self.assertEqual(store.calls, 2)  # one signature and one read, on the s that opened the dialog
        self.assertTrue(any("this Set takes control: adds ec/pwm2 to manage" in line for line in screen.drawn))

    def test_main_hands_run_a_vault_store(self):
        with mock.patch.dict(os.environ, {}), mock.patch.object(tui.curses, "wrapper") as wrapper:
            tui.main([])
        self.assertIsInstance(wrapper.call_args[0][2], config.VaultStore)


def curve_doc(hold_s=None, hysteresis=None, entry=True, profile="daily"):
    """A config doc whose active profile has a curve for ec/pwm2 (the fixture's claimed key) unless entry is False."""
    curve = {"input": "ec/temp_cpu", "points": [[40, 0], [80, 255]]}
    if hysteresis is not None:
        curve["hysteresis"] = hysteresis
    if hold_s is not None:
        curve["hold_s"] = hold_s
    table = {"ec/pwm2": curve} if entry else {}
    return {"manage": [], "clients": {"policy": {"profile": profile, "profiles": {profile: table}}}}


class CurveTests(unittest.TestCase):
    """The curve view and edit: state-model rows 1 to 14 of the terminal curve packet."""

    def open_view(self, doc=None, error=None, model=None):
        """v on the selected actuator, then the config store read the way _run reads it when the view opens."""
        model = model or fixture()
        state, _ = press(tui.new_state(), model, ord("v"))
        state["curve"].update(read=True, loaded=tui._store_doc(FakeStore(doc, error)))
        return state

    def open_edit(self, doc=None):
        state = self.open_view(doc or curve_doc())
        state, _ = press(state, fixture(), ord("e"))
        return state

    def valid_edit(self, doc, points="40:0 90:200", hysteresis=""):
        state = self.open_edit(doc)
        state["curve"]["form"].update(points=points, hysteresis=hysteresis)
        state, requests = press(state, fixture(), ENTER)
        self.assertEqual(requests, [])
        return state

    def ops(self, client):
        return [request["op"] for request in client.sent]

    def test_row_1_v_on_selected_actuator_opens_view_and_run_reads_the_store_once(self):
        store, screen = FakeStore(curve_doc()), KeyScreen([ord("v"), ord("x"), ESC, ord("q")])
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), store, "ms02", 1.0)
        self.assertEqual(store.calls, 2)  # one signature and one read, on the v; the x after it reads nothing
        self.assertTrue(any("profile daily" in line for line in screen.drawn))

    def test_row_2_v_with_no_actuator_selected_stays_browse(self):
        model = fixture()
        model["list"]["actuators"] = {}
        state, requests = press(tui.new_state(), model, ord("v"))
        self.assertEqual((state["mode"], state["curve"], requests), (tui.BROWSE, None, []))

    def test_row_3_view_lines_show_profile_input_hysteresis_hold_s_and_points(self):
        state = self.open_view(curve_doc(hold_s=30, hysteresis=2))
        self.assertEqual(tui._curve_view_lines(state["curve"]),
                         ["profile daily", "input ec/temp_cpu", "hysteresis 2", "hold_s 30", "points 40:0 80:255",
                          "! not driven: operator: a saved curve does nothing until the key is managed and its request is none, transient or hold"])

    def test_row_4_view_lines_name_the_missing_curve_profile_or_unreadable_store(self):
        no_curve = self.open_view(curve_doc(entry=False))
        self.assertEqual(tui._curve_view_lines(no_curve["curve"]), ["no curve for ec/pwm2 in profile daily", "! not driven: operator: a saved curve does nothing until the key is managed and its request is none, transient or hold"])
        no_profile = self.open_view({"clients": {"policy": {"profiles": {}}}})
        self.assertEqual(tui._curve_view_lines(no_profile["curve"]), ["no active policy profile"])
        unreadable = self.open_view(error=config.ConfigError("unreadable"))
        self.assertEqual(tui._curve_view_lines(unreadable["curve"]), ["config unreadable"])

    def test_row_5_e_opens_edit_prefilled_from_the_curve_or_with_new_curve_defaults(self):
        state = self.open_edit(curve_doc(hysteresis=2))
        form = state["curve"]["form"]
        self.assertEqual((state["mode"], form["input"], form["hysteresis"], form["points"]),
                         (tui.CURVE_EDIT, "ec/temp_cpu", "2", "40:0 80:255"))
        fresh = self.open_edit(curve_doc(entry=False))
        self.assertEqual((fresh["mode"], fresh["curve"]["form"]["input"], fresh["curve"]["form"]["points"]),
                         (tui.CURVE_EDIT, "", "40:0 80:255"))  # points 40:<min> 80:<max> from the actuator row

    def test_row_6_e_without_a_profile_or_a_readable_store_stays_in_view(self):
        for state in (self.open_view({"clients": {"policy": {"profiles": {}}}}),
                      self.open_view(error=config.ConfigError("unreadable"))):
            state, requests = press(state, fixture(), ord("e"))
            self.assertEqual((state["mode"], requests), (tui.CURVE_VIEW, []))

    def test_row_7_tab_cycles_focus_and_backspace_and_printable_edit_the_focused_field(self):
        state = self.open_edit(curve_doc())
        state, _ = press(state, fixture(), TAB, ord("5"), BACKSPACE, ord("7"))
        form = state["curve"]["form"]
        self.assertEqual((form["focus"], form["hysteresis"], form["input"]), (1, "7", "ec/temp_cpu"))
        state, _ = press(state, fixture(), TAB, BACKSPACE, ord("9"))
        self.assertEqual((state["curve"]["form"]["focus"], state["curve"]["form"]["hold_s"]), (2, "9"))
        state, _ = press(state, fixture(), TAB, BACKSPACE, ord("9"))
        self.assertEqual((state["curve"]["form"]["focus"], state["curve"]["form"]["points"]), (3, "40:0 80:259"))
        state, _ = press(state, fixture(), TAB)
        self.assertEqual(state["curve"]["form"]["focus"], 0)

    def test_row_8_enter_with_a_bad_field_stays_in_edit_with_the_message(self):
        cases = [("ec.temp", "40:0 80:255", "", "input must be plugin/reading"),
                 ("ec/temp", "40:0", "", "points need 2 to 16 x:y pairs"),
                 ("ec/temp", "80:0 40:255", "", "x must strictly increase"),
                 ("ec/temp", "40:77 40:128", "", "x must strictly increase"),  # equal x is refused, not only decreasing
                 ("ec/temp", "40:0 80:300", "", "y 300 is outside 0..255"),
                 ("ec/temp", "40:0 80:1.5", "", "bad point 80:1.5: write x:y with x a number and y a whole number"),
                 ("ec/temp", "40:0 80:255", "-1", "hysteresis must be a number >= 0, or blank")]
        for text, points, hysteresis, message in cases:
            state = self.open_edit(curve_doc())
            state["curve"]["form"].update(input=text, points=points, hysteresis=hysteresis)
            state, requests = press(state, fixture(), ENTER)
            self.assertEqual((state["mode"], state["curve"]["form"]["error"], requests),
                             (tui.CURVE_EDIT, message, []), message)
        for hold in ("-1", "3601", "x"):
            state = self.open_edit(curve_doc())
            state["curve"]["form"].update(hold_s=hold)
            state, requests = press(state, fixture(), ENTER)
            message = "hold_s must be a number from 0 to 3600, or blank"
            self.assertEqual((state["mode"], state["curve"]["form"]["error"], requests),
                             (tui.CURVE_EDIT, message, []), hold)

    def test_row_9_enter_valid_confirms_exactly_one_config_put_and_keeps_hold_s(self):
        doc = curve_doc(hold_s=30, hysteresis=2)
        original = copy.deepcopy(doc)
        state = self.valid_edit(doc)
        self.assertEqual(state["mode"], tui.CONFIRM)
        request = state["confirm"]["request"]
        self.assertEqual(set(request), {"op", "doc", "expect"})
        entry = request["doc"]["clients"]["policy"]["profiles"]["daily"]["ec/pwm2"]
        self.assertEqual(entry, {"input": "ec/temp_cpu", "points": [[40, 0], [90, 200]], "hold_s": 30})
        self.assertEqual((request["op"], request["expect"]), ("config_put", "sig0"))
        self.assertEqual(doc, original)  # the store's doc is not mutated
        self.assertTrue(tui._confirm_lines(state["confirm"], 120)[0].startswith("will send config_put: profile daily"))

    def test_row_9b_hold_s_is_prefilled_written_when_changed_and_removed_when_blank(self):
        state = self.open_edit(curve_doc(hold_s=30))
        self.assertEqual(state["curve"]["form"]["hold_s"], "30")
        for hold, expected in (("3600", 3600), ("0", 0), ("", None)):
            state = self.open_edit(curve_doc(hold_s=30))
            state["curve"]["form"].update(hold_s=hold)
            state, _ = press(state, fixture(), ENTER)
            entry = state["confirm"]["request"]["doc"]["clients"]["policy"]["profiles"]["daily"]["ec/pwm2"]
            self.assertEqual(entry.get("hold_s"), expected, hold)
            self.assertEqual("hold_s" in entry, expected is not None, hold)

    def test_row_3b_view_says_why_a_curve_is_not_driven_and_says_nothing_when_it_is(self):
        driven = fixture()
        driven["status"]["requests"]["ec/pwm2"]["kind"] = "transient"
        state = self.open_view(curve_doc(), model=driven)
        self.assertFalse(any("not driven" in line for line in tui._curve_view_lines(state["curve"])))
        unmanaged = fixture()
        unmanaged["status"]["requests"] = {}
        state, _ = press(tui.new_state(), unmanaged, ord("a"), ord("v"))  # a: show unclaimed keys too
        state["curve"].update(read=True, loaded=tui._store_doc(FakeStore(curve_doc())))
        self.assertIn("! not driven: not managed: a saved curve does nothing until the key is managed and its request"
                      " is none, transient or hold", tui._curve_view_lines(state["curve"]))

    def test_row_10_confirm_enter_sends_the_one_config_put_and_nothing_else(self):
        state = self.valid_edit(curve_doc())
        state, requests = press(state, fixture(), ENTER)
        self.assertEqual((state["mode"], len(requests)), (tui.SENDING, 1))
        client = FakeClient()
        tui.send(client, requests[0], state, "12:00:00", FakeStore(curve_doc()))
        self.assertEqual(self.ops(client), ["config_put"])

    def test_row_11_config_put_ok_returns_to_browse_and_journals_curve_key_ok(self):
        state = self.valid_edit(curve_doc())
        state, requests = press(state, fixture(), ENTER)
        tui.send(FakeClient(), requests[0], state, "12:00:00", FakeStore(curve_doc()))
        self.assertEqual((state["mode"], state["journal"]), (tui.BROWSE, ["12:00:00 curve ec/pwm2 ok"]))

    def test_row_12_config_put_stale_goes_to_error_with_the_stale_text_and_no_other_request(self):
        state = self.valid_edit(curve_doc())
        state, requests = press(state, fixture(), ENTER)
        client = ConfigRefusing(tui.STALE_CONFIG)
        tui.send(client, requests[0], state, "12:00:00", FakeStore(curve_doc()))
        self.assertEqual((state["mode"], state["error"]["text"]), (tui.ERROR, tui.STALE_CURVE))
        self.assertIn("press v to read it again", state["error"]["text"])
        self.assertEqual(self.ops(client), ["config_put"])
        other = self.valid_edit(curve_doc())
        other, requests = press(other, fixture(), ENTER)
        tui.send(ConfigRefusing("not allowed"), requests[0], other, "12:00:00", FakeStore(curve_doc()))
        self.assertEqual((other["mode"], other["error"]["text"]), (tui.ERROR, "not allowed"))

    def test_row_13_esc_in_edit_returns_to_view_and_esc_in_view_returns_to_browse_sending_nothing(self):
        state = self.open_edit(curve_doc())
        state, requests = press(state, fixture(), ESC)
        self.assertEqual((state["mode"], requests), (tui.CURVE_VIEW, []))
        state, requests = press(state, fixture(), ESC)
        self.assertEqual((state["mode"], state["curve"], requests), (tui.BROWSE, None, []))

    def test_row_14_fan_words_are_factory_service_bios_policy_or_boardctl(self):
        claims = {"xe-b70/fan": "x", "nvml-fan/blackwell_fan": "x", "nvml-fan/ada_fan": "x", "ec/pwm1": "ec"}
        curve = {"input": "ec/temp_cpu", "points": [[40, 0], [80, 255]]}
        words = ("policy", "boardctl", "bios", "factory", "service")

        def fan_words(claimed, curves=None):
            rows = tui._fan_rows({}, claimed, {}, (), curves)
            return {name: next(w for w in words if w in rows[index].split())
                    for name, index in (("cpu", 0), ("b70", 4), ("blackwell", 5), ("ada", 6))}

        self.assertEqual(fan_words({}), {"cpu": "bios", "b70": "factory", "blackwell": "service", "ada": "service"})
        self.assertEqual(fan_words(claims),
                         {"cpu": "boardctl", "b70": "boardctl", "blackwell": "boardctl", "ada": "boardctl"})
        self.assertEqual(fan_words(claims, {"ec/pwm1": curve, "xe-b70/fan": curve}),
                         {"cpu": "policy", "b70": "policy", "blackwell": "boardctl", "ada": "boardctl"})


BRAILLE = frozenset(chr(code) for code in range(0x2800, 0x2900))
BTOP_NAMES = ("CPU pkg", "Blackwell", "NVMe0", "Ada", "B70", "EC sys2", "NVMe1", "DIMM max")


def btop_fixture():
    """A 160x50 main-screen fixture with every key the btop layout reads: 24 CPUs, the load and package power,
    the GPU and B70 readings, both NVMe and two spd5118 DIMM temps, and rising histories."""
    model = fixture()
    readings = dict(model["list"]["readings"])
    readings.update({
        "cpu/util.total_pct": 37.4, "cpu/load.1m": 0.52, "cpu/load.5m": 0.48, "cpu/load.15m": 0.40,
        "cpu/load.cpus": 24, "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 61.2,
        "cpu/mem.used_gib": 100.4, "cpu/mem.total_gib": 125.0,
        "nvml-gpu/blackwell_vram_used_mib": 22095, "nvml-gpu/blackwell_vram_total_mib": 24467,
        "nvml-gpu/ada_vram_used_mib": 10240, "nvml-gpu/ada_vram_total_mib": 20475,
        "xe-b70/vram_used_mib": 32655, "xe-b70/vram_total_mib": 32656,
        "cpu/rapl.package-0.power_w": 48.2, "cpu-power/pl1_w": 65,
        "nvml-gpu/blackwell_power_limit_w": 100, "nvml-gpu/blackwell_power_draw_w": 50,
        "nvml-gpu/ada_power_limit_w": 100, "nvml-gpu/ada_power_draw_w": 40,
        "nvml-gpu/blackwell_gfx_clock_mhz": 1800, "nvml-gpu/blackwell_mem_clock_mhz": 9000,
        "nvml-gpu/blackwell_gfx_offset_mhz": 180, "nvml-gpu/blackwell_mem_offset_mhz": -300,
        "nvml-gpu/blackwell_offset_states_differ": 1,
        "nvml-gpu/ada_gfx_clock_mhz": 2400, "nvml-gpu/ada_mem_clock_mhz": 10000,
        "nvml-gpu/ada_gfx_offset_mhz": 0, "nvml-gpu/ada_mem_offset_mhz": 0,
        "nvml-gpu/ada_offset_states_differ": 0, "nvml-gpu/ada_offset_states_covered": 2,
        "nvml-fan/blackwell_temp": 61, "nvml-fan/ada_temp": 55,
        "nvml-fan/blackwell_fan_rpm": 1500, "nvml-fan/blackwell_fan": 40,
        "nvml-fan/ada_fan_rpm": 900, "nvml-fan/ada_fan": 30,
        "powerwatch/powerwatch.bw_util": 37.0, "powerwatch/powerwatch.ada_util": 20.0,
        "xe-b70-power/busy_pct": 50.0, "xe-b70-power/gt_act_mhz": 1200,
        "xe-b70/temp_pkg": 70.0, "xe-b70/temp_vram": 66.0, "xe-b70/fan": 128, "xe-b70/fan_rpm": 800,
        "ec/fan_sys1": 1200, "ec/pwm1": 90, "ec/pwm3": 60, "ec/pwm4": 30,
        "ec/temp_board2": 41.0, "hwmon-ro/nvme.nvme0.temp1": 39.0, "hwmon-ro/nvme.nvme1.temp1": 37.0,
        "hwmon-ro/spd5118.a.temp1": 38.0, "hwmon-ro/spd5118.b.temp1": 44.0,
    })
    for n in range(24):
        readings[f"cpu/util.cpu{n}_pct"] = float(n * 4)
        readings[f"cpu/freq.policy{n}.cur_mhz"] = 2400
    rising = [float(i) for i in range(80)]
    model["list"] = dict(model["list"], readings=readings)
    model["history"] = {"cpu/util.total_pct": rising, "powerwatch/powerwatch.bw_util": rising,
                        "powerwatch/powerwatch.ada_util": rising, "xe-b70-power/busy_pct": rising,
                        "cpu/rapl.package-0.power_w": [40.0] * 80,
                        "nvml-gpu/blackwell_power_draw_w": [50.0] * 80,
                        "nvml-gpu/ada_power_draw_w": [40.0] * 80}
    return model


def btop_lines(width=160, height=50, model=None):
    model = btop_fixture() if model is None else model
    return tui.render(dict(model, ui=tui.new_state()), width, height)


def _roles(line):
    """The role each column ends with, later spans winning, as _draw paints them."""
    role = [None] * len(line)
    for start, end, r in tui.spans(line):
        for i in range(start, min(end, len(line))):
            role[i] = r
    return role


class RefreshKeyTests(unittest.TestCase):
    """+ and - step the refresh time along PERIODS in BROWSE; the header shows it and _run polls at it."""
    ROWS = ((1.0, "+", 2.0), (1.0, "=", 2.0), (1.0, "-", 0.5), (0.5, "-", 0.5),
            (30.0, "+", 30.0), (1.5, "+", 2.0), (1.5, "-", 1.0))

    def test_each_state_row_steps_the_period(self):
        for before, key, after in self.ROWS:
            with self.subTest(before=before, key=key):
                state = tui.new_state()
                state["period"] = before
                state, requests = press(state, fixture(), ord(key))
                self.assertEqual(requests, [])
                self.assertEqual(state["period"], after)

    def test_minus_in_set_edit_goes_into_the_value_field_and_keeps_the_period(self):
        state = tui.new_state()
        state, requests = press(state, fixture(), ord("a"), ord("s"), ord("-"))
        self.assertEqual(requests, [])
        self.assertEqual(state["mode"], tui.SET_EDIT)
        self.assertEqual(state["period"], 1.0)
        self.assertEqual(state["form"]["value"], "-")

    def test_header_shows_the_refresh_time_and_every_line_keeps_the_width(self):
        state, _ = press(tui.new_state(), fixture(), ord("+"))
        for width in (160, 119):
            lines = tui.render(dict(fixture(), ui=state), width, 50)
            self.assertIn("refresh 2s", lines[0])
            self.assertEqual({len(line) for line in lines}, {width})
        state, _ = press(tui.new_state(), fixture(), ord("-"))
        self.assertIn("refresh 0.5s", tui.render(dict(fixture(), ui=state), 160, 50)[0])

    def test_tabs_header_shows_the_refresh_time(self):
        state = tui.new_state()
        state["tab"] = 1
        self.assertIn("refresh 1s", tui.render(dict(fixture(), ui=state), 119, 50)[0])

    def test_run_times_out_at_the_state_period(self):
        screen = KeyScreen([ord("+"), ord("q")])
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), FakeStore({"manage": []}),
                     "ms02", 1.0)
        self.assertEqual(screen.timeouts, [1000, 2000])

    def test_run_starts_at_the_period_flag(self):
        screen = KeyScreen([ord("q")])
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), FakeStore({"manage": []}),
                     "ms02", 3.0)
        self.assertEqual(screen.timeouts, [3000])


class BtopSpanTests(unittest.TestCase):
    def _hot_lines(self):
        model = btop_fixture()
        readings = dict(model["list"]["readings"], **{"hwmon-ro/thermal.x86_pkg_temp.thermal_zone4": 95.0,
                                                       "nvml-fan/blackwell_temp": 92, "nvml-fan/ada_temp": 85})
        model["list"] = dict(model["list"], readings=readings)
        return btop_lines(model=model)

    def test_btop_temperatures_take_their_band_in_every_pane(self):
        lines = self._hot_lines()
        for text, role, least in (("95°C", "bad", 2), ("92°C", "bad", 2), ("85°C", "warn", 2)):
            seen = 0
            for line in lines:
                at = line.find(text)
                while at >= 0:
                    self.assertEqual(_roles(line)[at:at + len(text)], [role] * len(text), (text, line))
                    seen += 1
                    at = line.find(text, at + 1)
            self.assertGreaterEqual(seen, least, text)   # cpu title + thermals, gpus + thermals

    def test_btop_cool_temperature_is_ok(self):
        title = next(line for line in btop_lines() if "¹cpu" in line)
        at = title.index("61°C")
        self.assertEqual(_roles(title)[at:at + 4], ["ok"] * 4)

    def test_btop_fan_words_take_their_role(self):
        lines = btop_lines()
        top = next(i for i, line in enumerate(lines) if "⁴fans" in line)
        end = next(i for i, line in enumerate(lines) if "⁶actuators" in line)
        fan = [line for line in lines[top + 1:end] if line[1:20].strip()]
        self.assertEqual(len(fan), 7)   # all seven fans: the fixture hides none
        for line in fan:
            word = next(w for w in ("policy", "boardctl", "bios", "factory", "service") if w in line)
            at = line.index(word)
            role = "frame" if word == "policy" else "dim"
            self.assertEqual(_roles(line)[at:at + len(word)], [role] * len(word), line)

    def test_gpus_rule_dims_only_the_covered_text(self):
        rule = next(line for line in btop_lines() if "³gpus" in line)
        at = rule.index("offset states covered")
        end = rule.index(" ", at + len("offset states covered "))
        roles = _roles(rule)
        self.assertEqual(roles[at:end], ["dim"] * (end - at))
        for i, ch in enumerate(rule):
            if ch in tui.FRAME_CHARS:
                self.assertEqual(roles[i], "frame", (i, ch))


class BtopSourceTests(unittest.TestCase):
    """Each btop pane reads its own key and draws on its own fixed scale."""

    def test_nvme1_cell_reads_the_nvme1_sensor(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"hwmon-ro/nvme.nvme1.temp1": 57.0}))
        self.assertTrue(any(re.search(r"NVMe1 +57°C", line) for line in btop_lines(model=model)))

    def test_b70_row_shows_draw_over_cap(self):
        readings = dict(btop_fixture()["list"]["readings"],
                        **{"xe-b70-power/power_draw_w": 12.0, "xe-b70-power/power_cap_w": 275.0})
        rows = tui._btop_gpu_rows(readings, {}, 79)
        self.assertIn("12/275 W", rows[4])

    def test_gpu_graphs_read_their_own_series_on_0_to_100(self):
        history = {"powerwatch/powerwatch.bw_util": [float(i) for i in range(80)],
                   "powerwatch/powerwatch.ada_util": [float(80 - i) for i in range(80)],
                   "xe-b70-power/busy_pct": [float((i * 7) % 100) for i in range(80)]}
        readings = btop_fixture()["list"]["readings"]
        rows = tui._btop_gpu_rows(readings, history, 79)
        for row, key, label in ((1, "powerwatch/powerwatch.bw_util", "Blackwell"),
                                (3, "powerwatch/powerwatch.ada_util", "Ada"), (5, "xe-b70-power/busy_pct", "B70")):
            cell = tui._vram_cell(readings, label) + "  "  # the graph shares its row with the card's VRAM cell
            self.assertEqual(rows[row], cell + tui_kit.braille_graph(history[key], 79 - len(cell), 1, 0, 100)[0], key)

    def test_cpu_graph_is_busy_percent_on_0_to_100(self):
        history = {"cpu/util.total_pct": [float(i) for i in range(80)]}
        readings = btop_fixture()["list"]["readings"]
        graph_w = tui._cpu_graph_width(158)
        want = tui_kit.braille_graph(history["cpu/util.total_pct"], graph_w, 6, 0, 100)
        rows = tui._btop_cpu_rows(readings, history, 158)
        self.assertEqual([row[1:1 + graph_w] for row in rows[1:7]], want)

    def test_board_graph_sums_three_draws_on_the_budget_limit(self):
        readings = dict(btop_fixture()["list"]["readings"], **{"cpu-power/pl2_w": 170})
        history = {"nvml-gpu/blackwell_power_draw_w": [50.0] * 80, "nvml-gpu/ada_power_draw_w": [40.0] * 80,
                   "cpu/rapl.package-0.power_w": [float(i) for i in range(80)]}
        board = [90.0 + i for i in range(80)]
        limit = tui._budget_totals(tui._power_items(readings))[1]
        self.assertIsNotNone(limit)
        self.assertGreater(limit, max(board))   # a self-scaled graph would read full at its peak
        line = tui._btop_power_rows(readings, history, 79)[-1]
        graph = line[line.rindex("  ") + 2:]   # the sum line, two spaces, then the graph
        self.assertGreater(len(graph), 10)
        self.assertEqual(graph, tui_kit.braille_graph(board, len(graph), 1, 0, limit)[0])


class GradientAttrTests(unittest.TestCase):
    BASE = {"frame": 1 << 8, "ok": 2 << 8, "warn": 3 << 8, "bad": 4 << 8, "dim": 5 << 8, "sel": 6 << 8}

    def test_256_colors_give_each_gradient_role_its_own_pair(self):
        pairs = []
        attrs = tui.gradient_attrs(dict(self.BASE), 256, lambda n, fg, bg: pairs.append((n, fg, bg)), lambda n: n << 8, 6)
        self.assertEqual(pairs, [(7, 46, -1), (8, 118, -1), (9, 190, -1), (10, 226, -1), (11, 208, -1), (12, 196, -1),
                                 (13, 237, -1), (14, 239, -1), (15, 241, -1), (16, 243, -1), (17, 65, -1), (18, 71, -1),
                                 (19, 252, -1), (20, 250, -1), (21, 248, -1), (22, 246, -1), (23, 244, -1), (24, 242, -1)])
        self.assertEqual([attrs[f"g{i}"] for i in range(6)], [n << 8 for n in range(7, 13)])
        self.assertEqual([attrs[f"f{i}"] for i in range(6)], [n << 8 for n in range(13, 19)])
        self.assertEqual([attrs[f"n{i}"] for i in range(6)], [n << 8 for n in range(19, 25)])

    def test_8_colors_reuse_the_basic_role_attrs_and_add_no_pair(self):
        pairs = []
        attrs = tui.gradient_attrs(dict(self.BASE), 8, lambda *a: pairs.append(a), lambda n: n << 8, 6)
        self.assertEqual(pairs, [])
        self.assertEqual([attrs[f"g{i}"] for i in range(6)],
                         [self.BASE[r] for r in ("ok", "ok", "warn", "warn", "bad", "bad")])


class BtopSumLineTests(unittest.TestCase):
    def test_btop_sum_line_carries_the_budget_sum_and_ecoflow_input(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"],
                                                          **{"cpu-power/pl2_w": 170, "ecoflow/input_watts": 96.0}))
        line = next(line for line in btop_lines(model=model) if line.startswith("│sum "))
        self.assertTrue(line.startswith("│sum 138 of 370 W · EcoFlow in 96 W  "), line)


class BtopLayoutTests(unittest.TestCase):
    def test_160x50_render_is_50_lines_every_line_160_wide(self):
        lines = btop_lines()
        self.assertEqual(len(lines), 50)
        self.assertEqual({len(line) for line in lines}, {160})

    def test_rule_titles_appear_in_order(self):
        text = "\n".join(btop_lines())
        positions = [text.index(mark) for mark in ("¹cpu", "²power", "⁴fans", "⁶actuators", "⁷journal")]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(len(set(positions)), 5)

    def test_cpu_title_is_exact_with_values(self):
        self.assertTrue(btop_lines()[2].startswith(
            "├─¹cpu ─ 37% ─ load 0.52 0.48 0.40 ─ 61°C ─ 48 W ─ mem ■■■■■□ 100/125G "), btop_lines()[2])

    def test_vram_row_sits_under_each_card_at_160_and_120(self):
        for width in (160, 120):
            text = "\n".join(btop_lines(width, 50))
            for cell in ("vram  90% ■■■■■■■□   21.6/23.9G", "vram  50% ■■■■□□□□   10.0/20.0G", "vram 100% ■■■■■■■■   31.9/31.9G"):
                self.assertIn(cell, text, width)

    def test_vram_row_lines_up_with_its_stats_row_and_every_graph_starts_in_one_column(self):
        lines = btop_lines(160, 50)
        starts = set()
        for i, line in enumerate(lines):
            if "vram " not in line:
                continue
            left = line.index("vram ") - 10  # the GPU pane may sit right of another pane
            stats, vram = lines[i - 1][left:], line[left:]
            self.assertEqual(stats.index("%"), vram.index("%"), (stats, vram))
            self.assertEqual(min(stats.index(c) for c in "■□" if c in stats),
                             min(vram.index(c) for c in "■□" if c in vram), (stats, vram))
            starts.add(vram.index("G") + 3)
        self.assertEqual(len(starts), 1, starts)
        self.assertEqual(tui._vram_cell({}, "Ada").index("□"), tui._vram_cell(
            {"nvml-gpu/ada_vram_used_mib": 1, "nvml-gpu/ada_vram_total_mib": 2}, "Ada").index("■"))

    def test_vram_cell_shows_a_dash_while_a_reading_is_missing(self):
        self.assertEqual(tui._vram_cell({}, "Ada").strip(), "vram    — □□□□□□□□            —")
        self.assertEqual(tui._vram_cell({"xe-b70/vram_used_mib": 5}, "B70").strip(), "vram    — □□□□□□□□            —")
        self.assertEqual(tui._vram_cell({}, "Unknown card").strip(), "vram    — □□□□□□□□            —")

    def test_vram_row_is_the_graph_alone_when_too_narrow(self):
        row = tui._vram_graph_row({}, {}, "Ada", "x", 30)
        self.assertNotIn("vram", row)
        self.assertEqual(len(row), 30)

    def test_mem_cell_shows_a_dash_while_a_reading_is_missing(self):
        self.assertEqual(tui._mem_cell({"cpu/mem.used_gib": 4.0}), "mem —")
        self.assertEqual(tui._mem_cell({"cpu/mem.total_gib": 8.0}), "mem —")
        self.assertEqual(tui._mem_cell({"cpu/mem.used_gib": 4.0, "cpu/mem.total_gib": 0}), "mem □□□□□□ 4/0G")

    def test_cpu_title_shows_dashes_without_units_when_missing(self):
        model = fixture()
        model["list"] = dict(model["list"], readings={})
        line = btop_lines(model=model)[2]
        self.assertTrue(line.startswith("├─¹cpu ─ — ─ load — — — ─ — ─ — "), line)

    def test_grid_columns_at_160_120_and_130(self):
        readings = btop_fixture()["list"]["readings"]
        for width, cols in ((160, 4), (120, 3), (130, 3)):
            row = tui._btop_cpu_rows(readings, {}, width)[1]
            self.assertEqual(len(row), width)
            self.assertEqual(len(re.findall(r"C\d+ ", row)), cols, width)

    def test_cpu_cell_text_with_pct_and_clock_is_exact(self):
        row = tui._btop_cpu_rows({"cpu/util.cpu3_pct": 42.0, "cpu/freq.policy3.cur_mhz": 2400}, {}, 160)[1]
        cell = "C3  " + " " + " 42%" + " " + "■■■□□□" + " " + " 2.4G"
        self.assertEqual(len(cell), 22)
        self.assertEqual(row[65:87], cell)

    def test_cpu_cell_text_with_both_values_missing_is_exact(self):
        row = tui._btop_cpu_rows({"cpu/util.cpu5_pct": None, "cpu/freq.policy5.cur_mhz": None}, {}, 160)[1]
        cell = "C5  " + " " + "   —" + " " + "□" * 6 + " " + "    —"
        self.assertEqual(row[65:87], cell)

    def test_thirty_cpus_at_130_end_in_a_more_cell(self):
        readings = {f"cpu/util.cpu{n}_pct": 10.0 for n in range(30)}
        rows = tui._btop_cpu_rows(readings, {}, 130)
        self.assertTrue(rows[6][59:-1].endswith("+13 more".ljust(22)), rows[6])
        self.assertEqual(sum(len(re.findall(r"C\d+ ", row)) for row in rows[1:]), 17)

    def test_grid_fills_column_by_column(self):
        readings = {f"cpu/util.cpu{n}_pct": 1.0 for n in range(24)}
        rows = tui._btop_cpu_rows(readings, {}, 160)
        firsts = [re.findall(r"C(\d+)", row[65:-1]) for row in rows[1:]]
        self.assertEqual(firsts[0], ["0", "6", "12", "18"])
        self.assertEqual(firsts[1], ["1", "7", "13", "19"])

    def test_cpu_graph_is_63_wide_at_160(self):
        row = tui._btop_cpu_rows({}, {"cpu/util.total_pct": [1.0, 2.0]}, 160)[1]
        self.assertEqual(row.index("│", 1) - 1, 63)

    def test_power_row_meter_is_14_cells_of_squares_and_blocks(self):
        row = next(line for line in btop_lines() if line.startswith("│Blackwell"))
        self.assertEqual(re.search(r"[■□]+", row[1:79]).group(), "■" * 7 + "□" * 7)

    def test_gpu_stats_rows_start_exactly_and_graph_rows_are_braille(self):
        lines = btop_lines()
        right = lambda line: line[80:159]
        expected = {"Blackwell util": "Blackwell util  37% ■■■□□□□□   61°C",
                    "Ada       util": "Ada       util  20% ■■□□□□□□   55°C",
                    "B70       busy": "B70       busy  50% ■■■■□□□□   70°C"}
        for marker, start in expected.items():
            index = next(i for i, line in enumerate(lines) if marker in right(line))
            self.assertTrue(right(lines[index]).startswith(start), right(lines[index]))
            graph_row = right(lines[index + 1])
            self.assertTrue(graph_row.startswith(" " * 10 + "vram "), graph_row)
            self.assertTrue(set(graph_row[graph_row.index("G  ") + 3:]) <= BRAILLE, graph_row)

    def test_fan_row_meter_is_10_cells_with_percent(self):
        left = next(line for line in btop_lines() if line.startswith("│SYS Fan 1"))[1:79]
        self.assertEqual(re.search(r"[■□]+", left).group(), "■" * 5 + "□" * 5)
        self.assertIn("■■■■■□□□□□  47%", left)

    def test_thermals_show_eight_sensors_and_dimm_max_is_the_hottest_match(self):
        readings = btop_fixture()["list"]["readings"]
        rows = tui._btop_thermal_rows(readings, btop_fixture()["history"], 79)
        text = "\n".join(rows)
        for name in BTOP_NAMES:
            self.assertEqual(text.count(name), 1, name)
        dimm = next(row for row in rows if "DIMM max" in row)
        self.assertLess(dimm.index("DIMM max"), dimm.index("44°C"))

    def test_119x50_and_160x35_draw_the_compact_layout(self):
        for width, height in ((119, 50), (160, 35)):
            lines = btop_lines(width, height)
            self.assertLessEqual(len(lines), height)
            self.assertEqual({len(line) for line in lines}, {width})
            text = "\n".join(lines)
            self.assertIn("├ power budget", text, (width, height))
            self.assertNotIn("¹cpu", text, (width, height))

    def test_gradient_colors_at_256_and_8(self):
        self.assertEqual(tui.gradient_colors(256),
                         {"g0": 46, "g1": 118, "g2": 190, "g3": 226, "g4": 208, "g5": 196,
                          "f0": 237, "f1": 239, "f2": 241, "f3": 243, "f4": 65, "f5": 71,
                          "n0": 252, "n1": 250, "n2": 248, "n3": 246, "n4": 244, "n5": 242})
        self.assertEqual(tui.gradient_colors(8),
                         {"g0": "ok", "g1": "ok", "g2": "warn", "g3": "warn", "g4": "bad", "g5": "bad",
                          "f0": "dim", "f1": "dim", "f2": "dim", "f3": "dim", "f4": "ok", "f5": "ok",
                          "n0": "dim", "n1": "dim", "n2": "dim", "n3": "dim", "n4": "dim", "n5": "dim"})

    def test_draw_with_attrs_applies_a_gradient_role_to_a_braille_cell(self):
        attrs = {role: index for index, role in enumerate(tui.ROLES, start=1)}
        attrs.update({f"g{i}": 100 + i for i in range(6)})
        screen = _Screen(50, 160)
        model = btop_fixture()
        tui._draw(screen, model, tui.new_state(), attrs)
        frame = tui.render(dict(model, ui=tui.new_state()), 160, 50)
        row, col = next((r, c) for r, line in enumerate(frame) for c, ch in enumerate(line)
                        if ch in BRAILLE and ch != chr(0x2800))
        covering = [attr for r, start, count, attr in screen.chgat_calls if r == row and start <= col < start + count]
        self.assertTrue(any(100 <= attr <= 105 for attr in covering), covering)

    def test_graph_blocks_name_only_the_cpu_graph_on_the_btop_screen(self):
        state = tui.new_state()
        frame = btop_lines()
        blocks = tui.graph_blocks(state, 160, 50)
        self.assertEqual(blocks, [(3, 8, 1, 1 + tui._cpu_graph_width(160))])
        top, bottom, left, right = blocks[0]
        for row in range(top, bottom + 1):  # every cell of the block is braille, and the cell after it is the separator
            self.assertTrue(all(0x2800 <= ord(ch) <= 0x28FF for ch in frame[row][left:right]), row)
            self.assertEqual(frame[row][right], "│")
        self.assertNotIn(chr(0x2800), frame[top - 1][left:right])  # the rule above is not part of the graph
        self.assertEqual(tui.graph_blocks(state, 119, 50), [])
        self.assertEqual(tui.graph_blocks(state, 160, 35), [])
        self.assertEqual(tui.graph_blocks(dict(state, tab=1), 160, 50), [])
        self.assertEqual(tui.graph_blocks(dict(state, mode=tui.HELP), 160, 50), [])

    def test_stacked_fan_graphs_take_the_color_of_their_own_level(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"ec/pwm1": 255, "ec/pwm3": 0}))
        model["history"] = dict(model["history"], **{"ec/pwm1": [255.0] * 300, "ec/pwm3": [0.0] * 300})
        frame = btop_lines(model=model)
        spans = tui_kit.frame_spans(frame, tui.graph_blocks(tui.new_state(), 160, 50))
        roles = {}
        for marker in ("│CPU Fan", "│SYS Fan 2"):
            row = next(i for i, line in enumerate(frame) if line.startswith(marker))
            col = next(c for c in range(78, 0, -1) if 0x2800 < ord(frame[row][c]) <= 0x28FF)
            roles[marker] = next(role for start, end, role in spans[row] if start == col)
        self.assertEqual(roles, {"│CPU Fan": "g5", "│SYS Fan 2": "g1"})

    def test_draw_colors_stacked_fan_graphs_by_their_own_level(self):
        attrs = {role: index for index, role in enumerate(tui.ROLES, start=1)}
        attrs.update({f"g{i}": 100 + i for i in range(6)})
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"ec/pwm1": 255, "ec/pwm3": 0}))
        model["history"] = dict(model["history"], **{"ec/pwm1": [255.0] * 300, "ec/pwm3": [0.0] * 300})
        screen = _Screen(50, 160)
        tui._draw(screen, model, tui.new_state(), attrs)
        frame = tui.render(dict(model, ui=tui.new_state()), 160, 50)
        got = {}
        for marker in ("│CPU Fan", "│SYS Fan 2"):
            row = next(i for i, line in enumerate(frame) if line.startswith(marker))
            col = next(c for c in range(78, 0, -1) if 0x2800 < ord(frame[row][c]) <= 0x28FF)
            got[marker] = [attr for r, start, count, attr in screen.chgat_calls
                           if r == row and start <= col < start + count and 100 <= attr <= 105]
        self.assertEqual(got, {"│CPU Fan": [105], "│SYS Fan 2": [101]})

    def test_power_graph_with_no_budget_limits_scales_to_its_own_peak(self):
        model = btop_fixture()
        readings = {k: v for k, v in model["list"]["readings"].items()
                    if k not in ("nvml-gpu/blackwell_power_limit_w", "nvml-gpu/ada_power_limit_w", "cpu-power/pl2_w")}
        model["list"] = dict(model["list"], readings=readings)
        model["history"] = dict(model["history"], **{key: [20.0] * 300 for key in tui._BOARD_KEYS})
        line = next(line for line in btop_lines(model=model) if line.startswith("│sum "))
        graph = line[1:79].rstrip(" ").split("  ")[-1]
        # a flat 60 W board with no limit total reads full on its own scale, not 60 percent of 100
        self.assertTrue(graph and set(graph) == {"⣿"}, line)

    def test_pwm_254_fan_reads_100_percent_of_255(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"ec/pwm1": 254}))
        row = next(line for line in btop_lines(model=model) if line.startswith("│CPU Fan"))
        self.assertIn(" 100% ", row)

    def test_draw_skips_a_role_the_attrs_do_not_carry(self):
        screen = _Screen(50, 160)
        tui._draw(screen, btop_fixture(), tui.new_state(), {"frame": 7})
        self.assertTrue(screen.chgat_calls)
        self.assertEqual({attr for _, _, _, attr in screen.chgat_calls}, {7})

    def test_draw_lets_a_gradient_span_win_over_the_line_span_on_the_same_cell(self):
        attrs = {role: index for index, role in enumerate(tui.ROLES, start=1)}
        attrs.update({f"g{i}": 100 + i for i in range(6)})
        screen = _Screen(50, 160)
        model = btop_fixture()
        tui._draw(screen, model, tui.new_state(), attrs)
        frame = tui.render(dict(model, ui=tui.new_state()), 160, 50)
        row = next(i for i, line in enumerate(frame) if line.startswith("│sum "))
        col = next(c for c in range(78, 0, -1) if 0x2800 < ord(frame[row][c]) <= 0x28FF)
        covering = [attr for r, start, count, attr in screen.chgat_calls if r == row and start <= col < start + count]
        # the sum line's text span is dim over its graph too; the gradient is drawn after it, so it wins
        self.assertIn(attrs["dim"], covering)
        self.assertTrue(100 <= covering[-1] <= 105, covering)

    def test_fan_graph_is_duty_percent_on_a_fixed_scale_for_tach_and_no_tach_fans(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"ec/pwm1": 51, "ec/pwm4": 51}))
        model["history"] = dict(model["history"], **{"ec/pwm1": [51.0] * 300, "ec/pwm4": [51.0] * 300})
        lines = btop_lines(model=model)
        for marker in ("│CPU Fan", "│PCIE"):
            left = next(line for line in lines if line.startswith(marker))[1:79]
            # 51 of 255 is 20 percent: one dot row of four, so each cell is the bottom pair, not a full block
            self.assertTrue(left.endswith("⣀" * 33), left)
            self.assertNotIn("⣿", left)

    def test_blackwell_row_at_160_ends_whole_or_not_at_all(self):
        lines = btop_lines(160, 50)
        right = next(line for line in lines if "Blackwell util" in line)[80:159]
        self.assertTrue(right.rstrip().endswith("P0=P2") or "P0" not in right, right)

    def test_b70_row_at_120_has_no_cut_fan_cell(self):
        lines = btop_lines(120, 50)
        right = next(line for line in lines if "B70       busy" in line)[60:119]
        self.assertNotIn("fan", right, right)

    def test_cpu_title_keeps_whole_cells_within_a_narrow_rule(self):
        rows = tui._btop_cpu_rows(btop_fixture()["list"]["readings"], {}, 40)
        self.assertTrue(rows[0].startswith("├─¹cpu ─ 37% ─ load 0.52 0.48 0.40 "), rows[0])
        self.assertNotIn("61", rows[0])

    def test_cpu_grid_is_capped_at_four_columns_on_a_wide_screen(self):
        model = btop_fixture()
        readings = dict(model["list"]["readings"], **{f"cpu/util.cpu{n}_pct": 10.0 for n in range(40)})
        model["list"] = dict(model["list"], readings=readings)
        lines = btop_lines(220, 50, model)
        self.assertEqual(len(re.findall(r"C\d+ ", lines[3])), 4, lines[3])

    def test_pct_fan_duty_is_a_percent_not_over_255(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"], **{"nvml-fan/blackwell_fan": 30}))
        left = next(line for line in btop_lines(model=model)
                    if line.startswith("│Blackwell") and "%" in line[1:79])[1:79]
        self.assertEqual(re.search(r"[■□]+", left).group(), "■■■□□□□□□□")
        self.assertIn("■■■□□□□□□□  30%", left)

    def test_thermal_graph_scale_is_fixed_20_to_100_c(self):
        # one dot row is 1 of 4: 40 C is round((40-20)/80*4) = 1 dot row, 60 C is 2; a 0..100 scale gives 2 for 40 C
        for temp, glyph in ((60.0, "⣤"), (40.0, "⣀")):
            rows = tui._btop_thermal_rows({"nvml-fan/blackwell_temp": temp},
                                          {"nvml-fan/blackwell_temp": [temp] * 80}, 79)
            self.assertTrue(rows[1][:38].endswith(glyph * 22), rows[1])

    def test_b70_row_shows_temp_vram_when_it_is_the_hotter(self):
        model = btop_fixture()
        model["list"] = dict(model["list"], readings=dict(model["list"]["readings"],
                                                          **{"xe-b70/temp_pkg": 60.0, "xe-b70/temp_vram": 75.0}))
        right = next(line for line in btop_lines(model=model) if "B70       busy" in line)[80:159]
        self.assertIn(" 75°C", right)

    def test_history_len_is_600(self):
        self.assertEqual(tui.HISTORY_LEN, 600)


class ProcPaneTests(unittest.TestCase):
    """The btop screen's process list beside the actuators. Built on btop_fixture, the 160x50 main-screen model."""

    def proc_model(self):
        model = btop_fixture()
        model["procs"] = [  # sorted by cpu, highest first, as procs.Sampler returns them
            {"pid": 22, "name": "hotproc", "user": "shell", "rss": 512 * 1024 ** 2, "mem": 6.25, "cpu": 47.0,
             "hist": [10.0, 47.0], "threads": 52},
            {"pid": 33, "name": "midproc", "user": "shell", "rss": 4096, "mem": 0.01, "cpu": 12.5, "hist": [12.5], "threads": 4},
            {"pid": 11, "name": "lowproc", "user": "root", "rss": 2 * 1024 ** 2, "mem": 1.5, "cpu": 2.0, "hist": [0.0, 2.0], "threads": 1},
        ]
        return model

    def split(self, model, width=160):
        cells = tui._actuator_cells(model, tui.new_state())
        return tui._proc_split(model, cells, width, (width - 3) // 2)

    def test_every_line_is_160_wide_and_the_screen_is_50_lines(self):
        lines = btop_lines(model=self.proc_model())
        self.assertEqual(len(lines), 50)
        self.assertEqual({len(line) for line in lines}, {160})

    def test_rule_titles_the_list_and_joins_both_panes(self):
        act_w, _ = self.split(self.proc_model())
        rule = next(line for line in btop_lines(model=self.proc_model()) if "⁸procs" in line)
        self.assertIn("┬ ⁸procs ─ 3 ─ by cpu", rule)
        self.assertEqual(rule[(160 - 3) // 2 + 1], "┴")
        self.assertEqual(rule[act_w + 1], "┬")

    def test_journal_rule_joins_the_actuator_cell(self):
        act_w, _ = self.split(self.proc_model())
        journal = next(line for line in btop_lines(model=self.proc_model()) if "⁷journal" in line)
        self.assertEqual(journal[act_w + 1], "┴")

    def test_header_and_rows_sit_in_the_right_cell_highest_cpu_first(self):
        model = self.proc_model()
        act_w, proc_w = self.split(model)
        lines = btop_lines(model=model)
        cells = [line[act_w + 2:160 - 1] for line in lines]
        header = next(i for i, cell in enumerate(cells) if "Program" in cell)
        hot, mid, low = (next(i for i, cell in enumerate(cells) if name in cell)
                         for name in ("hotproc", "midproc", "lowproc"))
        self.assertLess(header, hot)
        self.assertLess(hot, mid)
        self.assertLess(mid, low)
        self.assertEqual(cells[hot].rstrip(), tui._proc_row(model["procs"][0], proc_w - 40).rstrip())

    def test_none_renders_like_no_key(self):
        self.assertEqual(btop_lines(model=dict(btop_fixture(), procs=None)), btop_lines(model=btop_fixture()))

    def test_narrow_process_cell_renders_like_no_key(self):
        # A 40-character actuator key makes the actuator cell at least 80 wide, so at 120 columns the list has under 50.
        model = self.proc_model()
        actuators = dict(model["list"]["actuators"], **{"x" * 40: {"value": 1, "floor": 0, "min": 0, "max": 9, "owner": "t"}})
        model["list"] = dict(model["list"], actuators=actuators)
        ui = tui.new_state()
        ui["all_keys"] = True
        self.assertIsNone(tui._proc_split(model, tui._actuator_cells(model, ui), 120, 58))
        self.assertEqual(tui.render(dict(model, ui=ui), 120, 50),
                         tui.render(dict(model, procs=None, ui=ui), 120, 50))

    def test_short_actuator_keys_keep_both_joins_at_the_pane_edges(self):
        # Two-character keys make 2 + sum of the actuator columns about 43, below left_w + 1 = 79: the floor must hold.
        model = self.proc_model()
        model["list"] = dict(model["list"], actuators={"a/b": {"value": 1, "floor": 0, "min": 0, "max": 9, "owner": "t"}})
        ui = tui.new_state()
        ui["all_keys"] = True
        left_w = (160 - 3) // 2
        self.assertEqual(tui._proc_split(model, tui._actuator_cells(model, ui), 160, left_w), (left_w + 1, 160 - (left_w + 1) - 3))
        lines = tui.render(dict(model, ui=ui), 160, 50)
        rule = next(line for line in lines if "⁸procs" in line)
        journal = next(line for line in lines if "⁷journal" in line)
        self.assertEqual(rule[left_w + 1], "┴")
        self.assertEqual(rule[left_w + 2], "┬")
        self.assertEqual(journal[left_w + 2], "┴")

    def test_process_name_with_tab_and_frame_bar_is_drawn_safely(self):
        self.assertEqual(tui._safe_name("tab\there│x\n"), "tab?here?x?")
        model = self.proc_model()
        model["procs"][0] = dict(model["procs"][0], name="tab\there│x")
        lines = btop_lines(model=model)
        self.assertEqual({len(line) for line in lines}, {160})
        self.assertTrue(any("tab?here?x" in line for line in lines))

    def test_wide_combining_and_zero_width_names_draw_one_cell_each(self):
        self.assertEqual(tui._safe_name("进程a\u0301b\u200b"), "??a?b?")
        model = self.proc_model()
        model["procs"][0] = dict(model["procs"][0], name="进程名", user="ro│t\x1b")
        model["procs"][1] = dict(model["procs"][1], name="a\u0301b")
        lines = btop_lines(model=model)
        self.assertEqual({len(line) for line in lines}, {160})
        rows = [line for line in lines if "???" in line or "a?b" in line]
        self.assertTrue(any("???" in line and "ro?t?" in line for line in rows))
        self.assertTrue(any("a?b" in line for line in rows))

    def test_actuator_text_stays_whole_in_the_left_cell_with_a_process_list(self):
        # Rows as wide as the live Ultra's: the drawn text is about 86 characters, wider than 2 + the column sum.
        model = self.proc_model()
        actuators = {
            "nvml-gpu/blackwell_power_limit_w": {"value": 400, "floor": 300, "min": 100, "max": 600, "owner": "boardctl"},
            "cpu-power/pl1_w": {"value": 65, "floor": 45, "min": 15, "max": 90, "owner": "boardctl"},
            "ec/pwm1": {"value": 90, "floor": 0, "min": 0, "max": 255, "owner": "bios"},
        }
        model["list"] = dict(model["list"], actuators=actuators)
        model["status"] = dict(model["status"], requests={
            "nvml-gpu/blackwell_power_limit_w": {"kind": "transient", "value": 450},
            "ec/pwm1": {"kind": "hold", "value": 120}})
        ui = tui.new_state()
        ui["all_keys"] = True
        act_w, proc_w = tui._proc_split(model, tui._actuator_cells(model, ui), 160, (160 - 3) // 2)
        plain = tui.render(dict(model, procs=None, ui=ui), 160, 50)
        split = tui.render(dict(model, ui=ui), 160, 50)
        rows = [i for i, line in enumerate(plain) if "SOURCE" in line or any(key in line for key in actuators)]
        self.assertEqual(len(rows), 4)  # the header and the three actuator rows
        for index in rows:
            self.assertEqual(split[index][1:1 + act_w].rstrip(), plain[index][1:-1].rstrip())
            self.assertEqual(split[index][1 + act_w], "│")
        self.assertEqual(len(tui._proc_row(model["procs"][0], proc_w - 40)), proc_w)

    def test_selected_actuator_highlight_stops_at_the_process_cell(self):
        model = self.proc_model()
        ui = tui.new_state()
        frame = tui.render(dict(model, ui=ui), 160, 50)
        selected = [line for line in frame if "▶" in line]
        self.assertEqual(len(selected), 1)
        line = selected[0]
        divider = line.index("│", line.index("▶"))
        sel = [span for span in tui.spans(line) if span[2] == "sel"]
        self.assertEqual(len(sel), 1)
        self.assertLessEqual(sel[0][1], divider)
        self.assertEqual(sel[0][1], len(line[:divider].rstrip(" ")))

    def test_pct_formats_one_decimal_below_ten_else_whole(self):
        self.assertEqual(tui._pct(2.345), "2.3")
        self.assertEqual(tui._pct(47.2), "47")

    def test_mem_human_steps_and_rolls_over(self):
        self.assertEqual(tui._mem_human(4096), "4.0K")
        self.assertEqual(tui._mem_human(512 * 1024 ** 2), "512M")
        self.assertEqual(tui._mem_human(int(1.25 * 1024 ** 3)), "1.2G")
        self.assertEqual(tui._mem_human(int(1023.96 * 1024)), "1.0M")

    def test_proc_spans_color_each_field_by_its_heat(self):
        # hotproc is row 0 of 3 (fade 0): cpu 47 -> g2, mem 6 -> g0, threads 52 // 3 = 17 -> g1; pid and user shade n0.
        model = self.proc_model()
        lines = btop_lines(model=model)
        row = next(i for i, line in enumerate(lines) if "hotproc" in line)
        got = {lines[row][s:e]: role for s, e, role in tui.proc_spans(lines, model["procs"])[row]}
        self.assertEqual(got, {"22": "n0", "hotproc": "g2", "52": "g1", "shell": "n0",
                               "512M": "g0", "47": "g2", tui._proc_graph([10.0, 47.0]): "g2"})

    def test_proc_spans_stop_at_the_last_process_row_and_skip_the_header(self):
        model = self.proc_model()
        lines = btop_lines(model=model)
        spans = tui.proc_spans(lines, model["procs"])
        header = next(i for i, line in enumerate(lines) if "Program" in line)
        self.assertEqual(spans[header], [])
        last = next(i for i, line in enumerate(lines) if "lowproc" in line)
        self.assertTrue(spans[last])
        self.assertEqual(spans[last + 1], [])

    def test_fade_counts_the_rows_drawn_so_the_bottom_row_darkens(self):
        # 60 processes read, far more than the pane shows: the fade must span the drawn rows, not all 60.
        model = self.proc_model()
        model["procs"] = [{"pid": 1000 + i, "name": f"idle{i:02d}", "user": "root", "rss": 4096, "mem": 0.0,
                           "cpu": 0.0, "hist": [0.0], "threads": 1} for i in range(60)]
        lines = btop_lines(model=model)
        drawn = [i for i, line in enumerate(lines) if "idle" in line]
        self.assertLess(len(drawn), 60)
        last = drawn[-1]
        last_index = len(drawn) - 1
        got = {lines[last][s:e]: role for s, e, role in tui.proc_spans(lines, model["procs"])[last]}
        self.assertEqual(got[str(1000 + last_index)], "n5")
        self.assertIn(got[f"idle{last_index:02d}"], ("f0", "f1"))

    def test_proc_spans_are_empty_without_procs_or_without_the_pane(self):
        model = self.proc_model()
        lines = btop_lines(model=model)
        self.assertEqual(tui.proc_spans(lines, []), [[] for _ in lines])
        plain = tui.render(dict(model, procs=None, ui=tui.new_state()), 160, 50)
        self.assertEqual(tui.proc_spans(plain, model["procs"]), [[] for _ in plain])

    def test_heat_role_follows_the_btop_table(self):
        cases = [((0, 0), "g0"), ((0, 100), "g5"), ((50, 0), "f3"), ((50, 60), "g0"),
                 ((90, 0), "f0"), ((90, 100), "g0"), ((0, 250), "g5"), ((90, 250), "g0")]
        for (fade, value), role in cases:
            self.assertEqual(tui._heat_role(value, fade), role, (fade, value))

    def test_fade_and_plain_shade_follow_the_row(self):
        self.assertEqual([tui._fade(i, 10) for i in (0, 5, 9)], [0, 50, 90])
        self.assertEqual([tui._plain_role(tui._fade(i, 10)) for i in (0, 5, 9)], ["n0", "n3", "n5"])

    def test_graph_is_blank_below_a_tenth_and_light_use_draws_as_five(self):
        self.assertEqual(tui._proc_graph([0.0, 0.05]), "     ")
        self.assertEqual(tui._proc_graph([0.0, 2.0]), tui_kit.braille_graph([0.0, 2.0], 5, 1, 0, 100)[0])
        self.assertEqual(tui._proc_graph([40.0]), tui_kit.braille_graph([40], 5, 1, 0, 100)[0])

    def test_threads_text_turns_to_thousands_past_9999(self):
        self.assertEqual(tui._thr_text(9999), "9999")
        self.assertEqual(tui._thr_text(10000), "10K")

    def test_draw_paints_the_process_row_with_its_heat_over_the_braille(self):
        model = self.proc_model()
        attrs = {role: index for index, role in enumerate(tui.ROLES, start=1)}
        tui.gradient_attrs(attrs, 256, lambda number, fg, bg: None, lambda number: 1000 + number, 100)
        lines = btop_lines(model=model)
        row = next(i for i, line in enumerate(lines) if "hotproc" in line)
        screen = _Screen(50, 160)
        tui._draw(screen, model, tui.new_state(), attrs)
        for text in ("hotproc", tui._proc_graph([10.0, 47.0])):
            col = lines[row].index(text)
            covering = [attr for r, start, count, attr in screen.chgat_calls if r == row and start <= col < start + count]
            self.assertEqual(covering[-1], attrs["g2"], text)

    def test_run_stores_the_sampled_list_and_draws_it(self):
        sampler = mock.Mock()
        sampler.return_value.update.return_value = [
            {"pid": 9, "name": "zzprog", "user": "root", "rss": 4096, "mem": 0.1, "cpu": 3.0, "hist": [3.0], "threads": 2}]
        screen = KeyScreen([ord("q")])
        screen.size = (50, 160)
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True), \
                mock.patch.object(tui.procs, "Sampler", sampler):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), FakeStore({"manage": []}),
                     "ms02", 1.0)
        self.assertTrue(any("zzprog" in line for line in screen.drawn))


class DisplayConfigTests(unittest.TestCase):
    """The terminal's display settings (clients.ui tui_*): display(), start_period() and the rows they drive."""

    SCHEMA = os.path.join(os.path.dirname(tui.__file__), "ui.schema.json")

    def settings(self, ui):
        return {"clients": {"ui": ui}}

    def model_with(self, ui):
        model = fixture()
        model["status"] = dict(model["status"], clients={"ui": ui})
        return model

    def frame(self, model, width=160, height=50):
        return tui.render(dict(model, ui=tui.new_state()), width, height)

    def test_display_defaults_equal_the_constants(self):
        d = tui.display({})
        self.assertEqual(d["tui_thermals"], tui.THERMALS)
        self.assertEqual(d["tui_sensors"], tui.BTOP_SENSORS)
        self.assertEqual(d["tui_power"], tui.POWER)
        self.assertEqual(d["tui_fans"], tui.FANS)
        self.assertEqual(d["tui_gpus"], tui.GPU_CARDS)
        self.assertEqual(d["tui_b70"], tui.B70_LINE)
        self.assertEqual(d["tui_board_draw"], tui._BOARD_KEYS)
        self.assertEqual(d["tui_readings"], tui.TUI_READINGS)
        self.assertEqual((d["tui_temp_warn_c"], d["tui_temp_hot_c"]), (tui.TEMP_WARN_C, tui.TEMP_HOT_C))
        self.assertEqual((d["tui_bar_warn"], d["tui_bar_hot"]), (tui.BAR_WARN, tui.BAR_HOT))
        self.assertEqual(d["tui_period_s"], 1.0)
        self.assertEqual(d["fan_rpm"], {})

    def test_tui_thermals(self):
        model = self.model_with({"tui_thermals": [{"label": "ZZ temp", "reading": "ec/temp_cpu"}]})
        text = "\n".join(self.frame(model))
        self.assertIn("ZZ temp", text)
        self.assertNotIn("CPU pkg", text)
        compact = "\n".join(self.frame(model, 100, 30))
        self.assertIn("ZZ temp", compact)
        self.assertNotIn("CPU pkg", compact)
        rows = tui._thermal_rows(dict(fixture()["list"]["readings"]), {}, tui.display(model["status"]))
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0].startswith("ZZ temp"))
        self.assertTrue(rows[0].endswith(" " * 28))  # the right column is blank: one sensor, padded

    def test_tui_sensors(self):
        model = self.model_with({"tui_sensors": [{"label": "ZZ extra", "reading": "ec/temp_cpu"}]})
        self.assertIn("ZZ extra", "\n".join(self.frame(model, 160, 50)))

    def test_tui_power(self):
        ui = {"tui_power": [{"label": "ZZ power", "limit": "xe-b70-power/power_cap_w",
                             "draw": "cpu/rapl.package-0.power_w"}]}
        status = self.settings(ui)
        readings = dict(fixture()["list"]["readings"])
        rows = tui._power_rows(readings, tui.display(status))
        self.assertTrue(rows[0].startswith("ZZ power"))
        self.assertFalse(any(row.startswith("Blackwell") for row in rows))
        btop = tui._btop_power_rows(readings, {}, 79, tui.display(status))
        self.assertTrue(btop[0].startswith("ZZ power"))
        self.assertFalse(any(row.startswith("Blackwell") for row in btop))

    def test_budget_totals_counts_rows_by_limit_key(self):
        readings = {"nvml-gpu/blackwell_power_limit_w": 300, "nvml-gpu/blackwell_power_draw_w": 200}
        status = self.settings({"tui_power": [{"label": "ZZ gpu", "limit": "nvml-gpu/blackwell_power_limit_w",
                                               "draw": "nvml-gpu/blackwell_power_draw_w"}]})
        items = tui._power_items(readings, tui.display(status))
        self.assertEqual(tui._budget_totals(items), (200.0, 300.0))

    def test_tui_fans(self):
        ui = {"tui_fans": [{"label": "ZZ fan", "rpm": None, "duty": "ec/pwm1", "unit": "pwm", "idle": "bios"}]}
        rows = tui._fan_rows({"ec/pwm1": 0}, {}, {}, (), None, tui.display(self.settings(ui)))
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith("ZZ fan"))

    def test_tui_gpus(self):
        card = {"label": "ZZ card", "util": "powerwatch/powerwatch.bw_util", "temp": "nvml-fan/blackwell_temp",
                "limit": "nvml-gpu/blackwell_power_limit_w", "draw": "nvml-gpu/blackwell_power_draw_w",
                "gfx_clock": "nvml-gpu/blackwell_gfx_clock_mhz", "mem_clock": "nvml-gpu/blackwell_mem_clock_mhz",
                "gfx_offset": "nvml-gpu/blackwell_gfx_offset_mhz", "mem_offset": "nvml-gpu/blackwell_mem_offset_mhz",
                "differ": "nvml-gpu/blackwell_offset_states_differ"}
        disp = tui.display(self.settings({"tui_gpus": [card]}))
        readings = dict(fixture()["list"]["readings"])
        rows = tui._gpu_rows(readings, disp)
        self.assertTrue(rows[0].startswith("ZZ card"))
        self.assertFalse(any(row.startswith("Ada") for row in rows))
        btop = tui._btop_gpu_rows(readings, {}, 79, disp)
        self.assertTrue(btop[0].startswith("ZZ card"))
        self.assertFalse(any(row.startswith("Ada") for row in btop))

    def test_tui_b70(self):
        disp = tui.display(self.settings({"tui_b70": {"label": "ZZ b70"}}))
        rows = tui._gpu_rows(dict(fixture()["list"]["readings"]), disp)
        self.assertTrue(rows[2].startswith("ZZ b70"))
        self.assertIn("cap 275 W", rows[2])
        self.assertEqual(disp["tui_b70"]["busy"], tui.B70_LINE["busy"])

    def test_tui_board_draw(self):
        disp = tui.display(self.settings({"tui_board_draw": ["cpu/rapl.package-0.power_w"]}))
        history = {"cpu/rapl.package-0.power_w": [40.0, 48.0]}
        self.assertEqual(tui._budget_board(history, disp["tui_board_draw"]), [40.0, 48.0])
        readings = dict(fixture()["list"]["readings"])
        history = {"ec/temp_cpu": [60.0, 61.0]}
        disp = tui.display(self.settings({"tui_board_draw": ["ec/temp_cpu"]}))
        line = tui._btop_power_rows(readings, history, 160, disp)[-1]
        board = tui._budget_board(history, ("ec/temp_cpu",))
        rest = 160 - len(tui._sum_line(tui._power_items(readings), readings)) - 2
        graph = tui._braille_row(board, rest, 0, max(board))
        self.assertTrue(graph)
        self.assertTrue(line.endswith(graph))

    def test_tui_readings(self):
        disp = tui.display(self.settings({"tui_readings": {"cpu_temp": "ec/temp_cpu"}}))
        readings = dict(fixture()["list"]["readings"])
        self.assertIn("61°C", tui._cpu_title(readings, 200, disp))
        self.assertIn("61°C", tui._btop_cpu_rows(readings, {}, 160, disp)[0])

    def test_tui_temp_bands(self):
        disp = tui.display(self.settings({"tui_temp_warn_c": 10, "tui_temp_hot_c": 20}))
        self.assertIn((1, 5, "warn"), tui.spans("x15°C", disp))
        self.assertIn((1, 5, "bad"), tui.spans("x25°C", disp))

    def test_tui_bar_bands(self):
        disp = tui.display(self.settings({"tui_bar_warn": 0.1, "tui_bar_hot": 0.2}))
        self.assertIn((1, 3, "warn"), tui.spans("x" + "█" * 2 + "░" * 12 + "y", disp))  # 2 of 14 cells: 0.14
        self.assertIn((1, 5, "bad"), tui.spans("x" + "█" * 4 + "░" * 10 + "y", disp))  # 4 of 14 cells: 0.29

    def test_tui_period(self):
        st = {"clients": {"ui": {"tui_period_s": 2.0}}}
        self.assertEqual(tui.start_period(None, st), 2.0)
        self.assertEqual(tui.start_period(0.5, st), 0.5)
        self.assertEqual(tui.start_period(None, {}), 1.0)
        self.assertEqual(tui.start_period(None, {"clients": {"ui": {"tui_period_s": 0}}}), 1.0)

    def test_fan_rpm_max(self):
        disp = tui.display(self.settings({"fan_rpm": {"ec/pwm1": {"max": 5000}}}))
        rows = tui._fan_rows(dict(fixture()["list"]["readings"]), {"ec/pwm1": "ec"}, {}, (), None, disp)
        self.assertIn("1450/5000", rows[0])

    def test_hide_fans_still_hides(self):
        status = self.settings({"hide_fans": ["ec/pwm4"]})
        rows = tui._fan_rows({}, {}, {}, tui._hidden_fans(status), None, tui.display(status))
        self.assertFalse(any(row.startswith("PCIE") for row in rows))

    def test_malformed_setting_falls_back(self):
        plain = self.frame(fixture())
        bad = [{"tui_thermals": "x"}, {"tui_thermals": [{"label": 1}]}, {"tui_period_s": 0},
               {"tui_fans": [{"label": "a", "duty": "ec/pwm1", "unit": "volts", "idle": "bios"}]},
               {"tui_b70": []}]
        bad.append({"tui_b70": {"label": 1}})
        for ui in bad:
            with self.subTest(ui=ui):
                self.assertEqual(self.frame(self.model_with(ui)), plain)
        for key in ("tui_period_s", "tui_temp_warn_c", "tui_bar_hot"):
            with self.subTest(key=key):
                self.assertNotIsInstance(tui.display(self.settings({key: True}))[key], bool)
        self.assertEqual(tui.display(self.settings({"tui_b70": {"label": 1}}))["tui_b70"]["label"], "B70")

    def test_wide_render_with_settings(self):
        with open(self.SCHEMA, encoding="utf-8") as handle:
            fields = json.load(handle)["schema"]["fields"]
        ui = {}
        for key, spec in fields.items():
            if key.startswith("tui_"):  # an object setting carries its defaults per field
                ui[key] = spec["default"] if "default" in spec else {
                    name: sub["default"] for name, sub in spec["fields"].items()}
        self.assertEqual(len(ui), 13)
        for width, height in ((160, 50), (100, 30)):
            with self.subTest(width=width, height=height):
                self.assertEqual(self.frame(self.model_with(ui), width, height), self.frame(fixture(), width, height))

    def test_fan_rpm_max_falls_back_when_it_does_not_fit(self):
        disp = tui.display(self.settings({"fan_rpm": {"ec/pwm1": {"max": 1000000}}}))
        rows = tui._fan_rows(dict(fixture()["list"]["readings"]), {"ec/pwm1": "ec"}, {}, (), None, disp)
        self.assertIn("1450 rpm", rows[0])
        self.assertNotIn("/", rows[0][:20])

    def test_fan_rpm_max_reaches_the_wide_fan_pane(self):
        disp = tui.display(self.settings({"fan_rpm": {"ec/pwm1": {"max": 5000}}}))
        rows = tui._btop_fan_rows(dict(fixture()["list"]["readings"]), {}, {}, 79, disp)
        self.assertIn("1450/5000", rows[0])

    def test_tui_readings_feed_the_sum_line_and_the_ada_line(self):
        disp = tui.display(self.settings({"tui_readings": {"ecoflow_input": "ec/temp_cpu",
                                                           "ada_states_covered": "ec/temp_cpu"}}))
        readings = dict(fixture()["list"]["readings"])
        self.assertIn("EcoFlow in 61 W", tui._sum_line(tui._power_items(readings), readings, disp))
        self.assertEqual(tui._states_covered(readings, disp), "offset states covered 61/2")

    def test_tui_b70_fields_feed_the_b70_rows(self):
        disp = tui.display(self.settings({"tui_b70": {"label": "ZZ b70", "busy": "ec/temp_cpu",
                                                      "temps": ["ec/temp_cpu"], "fan": "ec/pwm2"}}))
        readings = dict(fixture()["list"]["readings"])
        self.assertTrue(tui._gpu_rows(readings, disp)[2].startswith("ZZ b70"))
        self.assertTrue(tui._gpu_rows(readings, disp)[2].endswith("fan 47%"))
        btop = tui._btop_gpu_rows(readings, {}, 79, disp)[4]
        self.assertTrue(btop.startswith("ZZ b70"))
        self.assertIn("busy  61%", btop)
        self.assertIn("61°C", btop)
        self.assertIn("fan 47%", btop)

    def test_run_starts_at_the_status_period_when_no_flag_is_given(self):
        screen = KeyScreen([ord("q")])
        good = fixture()
        good["status"] = dict(good["status"], clients={"ui": {"tui_period_s": 2.0}})
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), FakeStore({"manage": []}),
                     "ms02", None)
        self.assertEqual(screen.timeouts, [2000])

    def test_huge_period_is_capped_at_the_longest_step(self):
        for value in (1e308, 1e7):
            self.assertEqual(tui.start_period(None, {"clients": {"ui": {"tui_period_s": value}}}), tui.PERIODS[-1])
        screen = KeyScreen([ord("q")])
        good = fixture()
        with mock.patch.object(tui.curses, "curs_set"), mock.patch.object(tui.curses, "set_escdelay", create=True):
            tui._run(screen, FakeClient(status=good["status"], listing=good["list"]), FakeStore({"manage": []}),
                     "ms02", 60.0)
        self.assertEqual(screen.timeouts, [60000])  # an explicit --period is not capped at the longest step
        with mock.patch.dict(os.environ), mock.patch.object(tui.curses, "wrapper") as wrapper, \
                contextlib.redirect_stderr(io.StringIO()):  # main binds NVAULT_CONFIG
            tui.main(["--period", str(tui.PERIOD_MAX_S)])
            self.assertEqual(wrapper.call_args[0][4], float(tui.PERIOD_MAX_S))
            wrapper.reset_mock()
            with self.assertRaises(SystemExit):
                tui.main(["--period", "1e308"])
            wrapper.assert_not_called()

    def test_draw_colours_temperatures_by_the_display_settings(self):
        model = self.model_with({"tui_thermals": [{"label": "ZZ temp", "reading": "ec/temp_cpu"}],
                                 "tui_temp_warn_c": 10, "tui_temp_hot_c": 20})
        attrs = {role: index for index, role in enumerate(tui.ROLES, start=1)}
        screen = _Screen(50, 160)
        tui._draw(screen, model, tui.new_state(), attrs)
        frame = tui.render(dict(model, ui=tui.new_state()), 160, 50)
        row = next(index for index, line in enumerate(frame) if "ZZ temp" in line)
        start = frame[row].index("61°C")
        self.assertIn((row, start), [(call[0], call[1]) for call in screen.chgat_calls if call[3] == attrs["bad"]])

    def test_main_period_defaults_to_none_and_takes_the_flag(self):
        with mock.patch.dict(os.environ), mock.patch.object(tui.curses, "wrapper") as wrapper:  # main binds NVAULT_CONFIG
            tui.main([])
            self.assertIsNone(wrapper.call_args[0][4])
            tui.main(["--period", "2"])
            self.assertEqual(wrapper.call_args[0][4], 2.0)
        with mock.patch.object(tui.curses, "wrapper") as wrapper, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                tui.main(["--period", "0"])
            wrapper.assert_not_called()

    def test_config_put_modes_unchanged(self):
        import ast
        with open(tui.__file__, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        senders = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if any(isinstance(sub, ast.Constant) and sub.value == "config_put" for sub in ast.walk(node)):
                    senders.add(node.name)
        self.assertEqual(senders, {"_curve_enter", "_take_control", "describe", "send"})



class HiddenPaneTests(unittest.TestCase):
    """1 to 8 on the main tab hide their pane, as btop does; the frame stays whole and its joins stay true."""

    PROCS = [{"pid": 22, "name": "hotproc", "user": "shell", "rss": 4096, "mem": 0.01, "cpu": 47.0, "hist": [47.0],
              "threads": 4}]

    def lines(self, hidden, width=160, height=50, procs=True):
        model = dict(btop_fixture(), procs=list(self.PROCS) if procs else None)
        return tui.render(dict(model, ui=dict(tui.new_state(), hidden=hidden)), width, height)

    def test_every_single_and_paired_hide_keeps_the_frame_whole(self):
        for hidden in [(n,) for n in range(1, 9)] + [(2, 3), (4, 5), (2, 5), (1, 2, 3, 4, 5), (6, 8), (6, 7, 8)]:
            for width, height in ((160, 50), (120, 36)):
                for procs in (True, False):
                    lines = self.lines(hidden, width, height, procs)
                    self.assertEqual(len(lines), height, (hidden, width, procs))
                    self.assertEqual({len(line) for line in lines}, {width}, (hidden, width, procs))
                    for index, line in enumerate(lines[1:-1], 1):
                        self.assertIn(line[0], "│├", (hidden, width, procs, index, line))
                        self.assertIn(line[-1], "│┤", (hidden, width, procs, index, line))

    def test_with_the_actuators_hidden_2_to_5_stack_beside_the_process_list(self):
        model = dict(btop_fixture(), procs=self.PROCS * 30)
        for hidden, titles in (((6,), ("²power", "³gpus", "⁴fans", "⁵thermals")), ((6, 3), ("²power", "⁴fans", "⁵thermals"))):
            lines = tui.render(dict(model, ui=dict(tui.new_state(), hidden=hidden)), 160, 50)
            mid = (160 - 3) // 2 + 1
            opened = [i for i, line in enumerate(lines) if line.startswith("├ ") and "¹cpu" not in line and "journal" not in line]
            self.assertEqual([next(t for t in titles if t in lines[i][:mid]) for i in opened], list(titles), hidden)
            self.assertIn("⁸procs ─ 30 ─ by cpu", lines[opened[0]][mid:])
            self.assertEqual(lines[opened[0]][mid], "┬")
            journal = next(i for i, line in enumerate(lines) if "⁷journal" in line)
            for index in range(opened[0] + 1, journal):
                self.assertEqual(lines[index][mid], "┤" if index in opened else "│", lines[index])
            self.assertEqual(lines[journal][mid], "┴")
            self.assertIn("hotproc", lines[opened[0] + 2][mid:])

    def test_a_stack_that_would_not_fit_keeps_the_pairs(self):
        model = dict(btop_fixture(), procs=self.PROCS * 30)
        lines = tui.render(dict(model, ui=dict(tui.new_state(), hidden=(6,))), 120, 36)
        self.assertTrue(any("²power" in line and "³gpus" in line for line in lines))
        self.assertTrue(any(line.startswith("├ ⁸procs") for line in lines))

    def test_a_join_only_closes_a_split_above_it(self):
        for hidden in [(n,) for n in range(1, 9)] + [(2, 3), (4, 5), (2, 5), (3, 4)]:
            lines = self.lines(hidden)
            for above, line in zip(lines, lines[1:]):
                for col, mark in enumerate(line):
                    if mark in "┴┼":
                        self.assertIn(above[col], "│┼┬", (hidden, line))
                    if mark == "┬" and above[col] in "│":
                        self.fail((hidden, line))

    def test_each_hidden_pane_title_is_gone_and_the_rest_stay(self):
        titles = {1: "¹cpu", 2: "²power", 3: "³gpus", 4: "⁴fans", 5: "⁵thermals", 6: "⁶", 7: "⁷journal", 8: "⁸procs"}
        for number, title in titles.items():
            text = "\n".join(self.lines((number,)))
            self.assertNotIn(title, text, number)
            for other, kept in titles.items():
                if other != number and not (number == 6 and other == 8) and not (number == 8 and other == 6):
                    self.assertIn(kept, text, (number, other))

    def test_procs_take_the_whole_width_when_the_actuators_are_hidden(self):
        text = "\n".join(self.lines((6,)))
        self.assertIn("⁸procs ─ 1 ─ by cpu", text)
        self.assertIn("hotproc", text)
        self.assertNotIn("KEY", text)

    def test_cpu_graph_block_is_gone_when_the_cpu_pane_is_hidden(self):
        ui = dict(tui.new_state(), hidden=(1,))
        self.assertEqual(tui.graph_blocks(ui, 160, 50), [])
        self.assertNotEqual(tui.graph_blocks(tui.new_state(), 160, 50), [])


if __name__ == "__main__":
    unittest.main()
