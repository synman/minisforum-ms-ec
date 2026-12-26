"""boardctl config vault tests: the VaultStore write path, the secret refusal, the signature, and the config CLI."""
import contextlib
import copy
import grp
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from userspace.tests.log_checks import Env

from . import api as api_mod
from . import cli as cli_mod
from . import config as config_mod
from .core import GROUP, LAST_GOOD, Core, Refused, store_for
from .test_core import NVML_SPEC, CPU_SPEC, FakeStore, Rig, advance_vault_check, install_budget, journal_rows, put, put_conf

VAULT_LIB = os.environ.get("BOARDCTL_VAULT_LIB", "/opt/node-vault-mcp/services")


def vault_doc(directory):
    """A named vault config: a vault_path and a master_key_file under directory."""
    return {"vault_path": os.path.join(directory, "secrets.vault"), "master_key_file": os.path.join(directory, "master.key")}


def record_vault_reads(test):
    """Install a stand-in vault_secrets.core that records each entry name it is asked for; returns that list."""
    reads = []
    library = types.ModuleType("vault_secrets.core")
    library.get_secret_value = lambda name: reads.append(name)
    package = types.ModuleType("vault_secrets")
    package.core = library
    patcher = mock.patch.dict(sys.modules, {"vault_secrets": package, "vault_secrets.core": library})
    patcher.start()
    test.addCleanup(patcher.stop)
    return reads


class VaultStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-store-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "config.json")
        self.calls = []
        env = mock.patch.dict(os.environ)  # a store binds NVAULT_CONFIG; each test gets the environment back
        env.start()
        self.addCleanup(env.stop)
        for name in config_mod.VAULT_ENV_OVERRIDES:
            os.environ.pop(name, None)

    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0)

    def write_config(self, doc=None):
        """The named vault config at self.path. Unless doc is given, a valid one whose vault_path file exists."""
        if doc is None:
            doc = vault_doc(self.tmp)
            open(doc["vault_path"], "w").close()
        with open(self.path, "w") as handle:
            json.dump(doc, handle)

    def test_write_sends_json_on_stdin_never_on_argv(self):
        self.write_config()
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        store.write({"tick_s": 0.2})
        argv, kwargs = self.calls[0]
        self.assertNotIn("tick_s", " ".join(argv))
        self.assertEqual(json.loads(kwargs["input"]), {"tick_s": 0.2})
        self.assertIn("set", argv)
        self.assertIn("--notes", argv)
        self.assertEqual(kwargs["env"]["NVAULT_CONFIG"], self.path)

    def test_data_path_expands_a_home_relative_vault_path(self):
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        with open(self.path, "w") as handle:
            json.dump({"vault_path": "~/vault-test/secrets.vault"}, handle)
        self.assertEqual(store.data_path(), os.path.expanduser("~/vault-test/secrets.vault"))
        self.assertFalse(store.data_path().startswith("~"))

    def test_data_path_is_the_vault_configs_vault_path(self):
        """The stat gate watches the file the vault config names; the Ultra's /etc/boardctl/vault/config.json carries
        exactly the keys master_key_file and vault_path. No config, bad JSON or no vault_path gives None."""
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        self.assertIsNone(store.data_path())  # no config file yet
        with open(self.path, "w") as handle:
            json.dump({"master_key_file": "/x/master.key", "vault_path": "/x/secrets.vault"}, handle)
        self.assertEqual(store.data_path(), "/x/secrets.vault")
        with open(self.path, "w") as handle:
            handle.write("{not json")
        self.assertIsNone(store.data_path())
        with open(self.path, "w") as handle:
            json.dump({"master_key_file": "/x/master.key"}, handle)
        self.assertIsNone(store.data_path())

    def test_secret_named_key_is_refused_before_the_writer_runs(self):
        self.write_config()
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        with self.assertRaises(config_mod.ConfigError) as raised:
            store.write({"targets": {"password": 1}})
        self.assertIn("named like a secret", str(raised.exception))
        self.assertEqual(self.calls, [])

    def test_nonzero_writer_exit_is_an_error(self):
        self.write_config()
        def failing(argv, **kwargs):
            return types.SimpleNamespace(returncode=3)
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=failing)
        with self.assertRaises(config_mod.ConfigError):
            store.write({"tick_s": 0.2})

    def test_construction_binds_the_env_when_absent_and_never_overwrites(self):
        self.write_config()
        os.environ.pop("NVAULT_CONFIG", None)
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        self.assertEqual(os.environ["NVAULT_CONFIG"], self.path)
        os.environ.pop("NVAULT_CONFIG")
        store.write({"tick_s": 0.2})  # a call binds the env too, when it was absent
        self.assertEqual(os.environ["NVAULT_CONFIG"], self.path)
        other = os.path.join(self.tmp, "other.json")
        os.environ["NVAULT_CONFIG"] = other
        with self.assertRaisesRegex(config_mod.ConfigError, "names"):
            store.read()
        self.assertEqual(os.environ["NVAULT_CONFIG"], other)  # refused, and never overwritten

    def assert_refused(self, needle):
        """Every vault call is refused, with needle in the message and self.path named, before the library is imported
        (no entry read) or the writer runs (no writer call)."""
        reads = record_vault_reads(self)
        store = config_mod.VaultStore(vault_config=self.path, lib=self.tmp, runner=self.runner)
        with self.assertRaisesRegex(config_mod.ConfigError, needle) as signed:
            store.signature()
        self.assertIn(self.path, str(signed.exception))
        self.assertEqual(reads, [])
        with self.assertRaisesRegex(config_mod.ConfigError, needle):
            store.write({"tick_s": 0.2})
        self.assertEqual(self.calls, [])

    def test_a_missing_vault_config_refuses_every_call(self):
        self.assert_refused("missing or unreadable")

    def test_a_vault_config_that_is_not_json_refuses_every_call(self):
        with open(self.path, "w") as handle:
            handle.write("{not json")
        self.assert_refused("is not JSON")

    def test_a_vault_config_that_is_a_list_refuses_every_call(self):
        self.write_config([])
        self.assert_refused("not a JSON object")

    def test_a_vault_config_without_vault_path_refuses_every_call(self):
        doc = vault_doc(self.tmp)
        del doc["vault_path"]
        self.write_config(doc)
        self.assert_refused("names no vault_path")

    def test_a_vault_config_without_master_key_file_refuses_every_call(self):
        doc = vault_doc(self.tmp)
        del doc["master_key_file"]
        self.write_config(doc)
        self.assert_refused("names no master_key_file")

    def test_an_empty_vault_path_or_master_key_file_refuses_every_call(self):
        for key in ("vault_path", "master_key_file"):
            with self.subTest(key=key):
                self.write_config(dict(vault_doc(self.tmp), **{key: ""}))
                self.assert_refused(f"names no {key}")

    def test_nvault_vault_path_in_the_environment_refuses_every_call(self):
        self.write_config()
        os.environ["NVAULT_VAULT_PATH"] = os.path.join(self.tmp, "other.vault")
        self.assert_refused("NVAULT_VAULT_PATH")

    def test_nvault_master_key_file_in_the_environment_refuses_every_call(self):
        self.write_config()
        os.environ["NVAULT_MASTER_KEY_FILE"] = os.path.join(self.tmp, "other.key")
        self.assert_refused("NVAULT_MASTER_KEY_FILE")

    def test_a_vault_config_naming_a_missing_data_file_refuses_every_call(self):
        self.write_config(vault_doc(self.tmp))  # names secrets.vault under tmp, which is never created
        self.assert_refused("is missing")

    def test_check_refuses_a_secret_named_key_at_any_depth(self):
        with self.assertRaises(config_mod.ConfigError):
            config_mod.check(dict(config_mod.defaults(), plugins={"x": {"api_key": "1"}}))


class ConfigLimitTests(unittest.TestCase):
    """The tick cap, the budget limits and the vault check interval are config values with defaults."""

    def test_tick_above_the_cap_is_refused_and_a_raised_cap_lets_it_through(self):
        with self.assertRaisesRegex(config_mod.ConfigError, "tick_cap_s"):
            config_mod.check({"tick_s": 6.0})
        self.assertEqual(config_mod.check({"tick_s": 6.0, "tick_cap_s": 10.0})["tick_s"], 6.0)

    def test_pl2_min_above_max_is_refused(self):
        with self.assertRaisesRegex(config_mod.ConfigError, "pl2_min_w"):
            config_mod.check({"pl2_min_w": 120})

    def test_split_w_needs_both_gpu_keys_as_positive_numbers(self):
        ok = {"nvml-gpu/blackwell_power_limit_w": 70, "nvml-gpu/ada_power_limit_w": 75}
        self.assertEqual(config_mod.check({"split_w": ok})["split_w"], ok)
        for bad in ({"nvml-gpu/blackwell_power_limit_w": 70}, dict(ok, **{"nvml-gpu/ada_power_limit_w": 0})):
            with self.assertRaisesRegex(config_mod.ConfigError, "split_w"):
                config_mod.check({"split_w": bad})

    def test_budget_w_and_vault_check_s_must_be_positive(self):
        for key in ("budget_w", "vault_check_s"):
            with self.assertRaisesRegex(config_mod.ConfigError, key):
                config_mod.check({key: 0})

    def test_journal_max_bytes_must_be_a_positive_int(self):
        self.assertEqual(config_mod.defaults()["journal_max_bytes"], 10485760)
        for bad in (0, -5, "10", True, 1.5):
            with self.assertRaisesRegex(config_mod.ConfigError, "journal_max_bytes"):
                config_mod.check({"journal_max_bytes": bad})
        self.assertEqual(config_mod.check({"journal_max_bytes": 1})["journal_max_bytes"], 1)

    def test_budget_w_under_the_floor_is_refused_naming_both_values(self):
        with self.assertRaisesRegex(config_mod.ConfigError, "170.*180"):
            config_mod.check({"budget_w": 170})
        self.assertEqual(config_mod.check({"budget_w": 180})["budget_w"], 180)

    def test_budget_min_w_lowers_the_floor_and_must_be_above_zero(self):
        self.assertEqual(config_mod.check({"budget_min_w": 150, "budget_w": 160})["budget_w"], 160)
        with self.assertRaisesRegex(config_mod.ConfigError, "budget_min_w"):
            config_mod.check({"budget_min_w": 0})

    def test_pl1_w_must_be_above_zero(self):
        with self.assertRaises(config_mod.ConfigError):
            config_mod.check({"pl1_w": 0})
        self.assertEqual(config_mod.check({"pl1_w": 1})["pl1_w"], 1)

    def test_tick_s_under_10_ms_is_refused(self):
        with self.assertRaises(config_mod.ConfigError):
            config_mod.check({"tick_s": 0.005})
        self.assertEqual(config_mod.check({"tick_s": 0.01})["tick_s"], 0.01)

    def test_defaults_are_the_stock_limits(self):
        cfg = config_mod.defaults()
        self.assertEqual((cfg["budget_w"], cfg["budget_min_w"], cfg["pl2_min_w"], cfg["pl2_max_w"]), (285, 180, 90, 110))
        self.assertEqual((cfg["tick_cap_s"], cfg["vault_check_s"], cfg["split_w"]), (5.0, 60, None))


class ConfigCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = FakeStore()
        self.store.doc = {"tick_s": 0.2}
        self.modes = []
        self.socket = os.path.join(self.tmp, "absent.sock")  # no daemon: the CLI writes the store directly

    def editor(self, text, returncode=0):
        """A fake $EDITOR: records the temp file's mode, writes text into the file it was given last."""
        def run(argv):
            path = argv[-1]
            self.modes.append(stat.S_IMODE(os.stat(path).st_mode))
            with open(path, "w") as handle:
                handle.write(text)
            return returncode
        return run

    def run_cli(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["--socket", self.socket] + argv, store=self.store, runner=runner)
        return code, out.getvalue(), err.getvalue()

    def test_show_prints_the_entry(self):
        code, out, _ = self.run_cli(["config", "show"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"tick_s": 0.2})

    def test_status_prints_a_waits_line_only_when_a_wait_exists(self):
        reply = {"plugins": {}, "tripped": False, "claims": {}, "waits": {"taker/x": 4.0, "taker/x release": 5.0}}
        lines = cli_mod._render("status", reply)
        self.assertIn("waits: taker/x 4.0 s, taker/x release 5.0 s", lines)
        self.assertFalse([line for line in cli_mod._render("status", dict(reply, waits={})) if line.startswith("waits")])

    def test_status_prints_an_unsaved_line_only_when_keys_are_unsaved(self):
        reply = {"plugins": {}, "tripped": False, "claims": {}, "unsaved": ["nvml-gpu/ada_power_limit_w"]}
        self.assertIn("unsaved: nvml-gpu/ada_power_limit_w", cli_mod._render("status", reply))
        self.assertFalse([line for line in cli_mod._render("status", dict(reply, unsaved=[])) if line.startswith("unsaved")])
        self.assertFalse([line for line in cli_mod._render("status", {k: v for k, v in reply.items() if k != "unsaved"})
                          if line.startswith("unsaved")])

    def test_edit_valid_text_is_written_back(self):
        code, _, _ = self.run_cli(["config", "edit"], runner=self.editor('{"tick_s": 0.3}'))
        self.assertEqual(code, 0)
        self.assertEqual(self.store.doc["tick_s"], 0.3)
        self.assertEqual(self.modes, [0o600])

    def test_edit_invalid_value_is_refused_and_nothing_is_written(self):
        code, _, err = self.run_cli(["config", "edit"], runner=self.editor('{"tick_s": 99}'))
        self.assertEqual(code, 1)
        self.assertIn("refused", err)
        self.assertIn("tick_s", err)
        self.assertEqual(self.store.writes, [])

    def test_edit_invalid_json_is_refused_and_nothing_is_written(self):
        code, _, err = self.run_cli(["config", "edit"], runner=self.editor("{not json"))
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", err)
        self.assertEqual(self.store.writes, [])

    def test_edit_with_a_failed_editor_writes_nothing(self):
        code, _, err = self.run_cli(["config", "edit"], runner=self.editor('{"tick_s": 0.3}', returncode=1))
        self.assertEqual(code, 1)
        self.assertIn("nothing was written", err)
        self.assertEqual(self.store.writes, [])

    def test_set_valid_value_is_written(self):
        code, _, _ = self.run_cli(["config", "set", "tick_s", "0.25"])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.doc["tick_s"], 0.25)

    def test_set_secret_named_key_is_refused(self):
        code, _, err = self.run_cli(["config", "set", "password", '"hunter2"'])
        self.assertEqual(code, 1)
        self.assertIn("refused", err)
        self.assertNotIn("hunter2", err)
        self.assertEqual(self.store.writes, [])


    def test_a_stale_edit_is_refused_and_nothing_is_written(self):
        def racing(argv):
            self.store.edit({"tick_s": 0.4})  # another writer changes the entry while the editor is open
            with open(argv[-1], "w") as handle:
                handle.write('{"tick_s": 0.3}')
            return 0
        code, _, err = self.run_cli(["config", "edit"], runner=racing)
        self.assertEqual(code, 1)
        self.assertIn("changed since it was read", err)
        self.assertEqual(self.store.doc, {"tick_s": 0.4})

    def test_set_through_a_non_object_is_refused_in_one_line(self):
        code, _, err = self.run_cli(["config", "set", "tick_s.x", "1"])
        self.assertEqual(code, 1)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("tick_s is not an object", err)
        self.assertEqual(self.store.writes, [])

    def test_a_refused_socket_means_no_daemon_so_the_store_is_written(self):
        path = os.path.join(self.tmp, "stale.sock")
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(path)
        dead.close()  # the socket file is left behind with nothing listening
        self.socket = path
        code, _, _ = self.run_cli(["config", "set", "tick_s", "0.25"])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.doc["tick_s"], 0.25)

    def test_a_daemon_that_does_not_answer_refuses_and_writes_nothing(self):
        path = os.path.join(self.tmp, "mute.sock")
        mute = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        mute.bind(path)
        mute.listen(1)  # accepts the connection and never answers
        self.addCleanup(mute.close)
        self.socket = path
        with mock.patch.object(cli_mod, "SEND_TIMEOUT_S", 0.3):
            code, _, err = self.run_cli(["config", "set", "tick_s", "0.25"])
        self.assertEqual(code, 1)
        self.assertIn("did not answer", err)
        self.assertEqual(self.store.doc["tick_s"], 0.2)
        self.assertEqual(self.store.writes, [])

    def test_import_writes_a_valid_file(self):
        path = os.path.join(self.tmp, "in.json")
        with open(path, "w") as handle:
            json.dump({"tick_s": 0.6}, handle)
        code, _, _ = self.run_cli(["config", "import", path])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.doc, {"tick_s": 0.6})

    def test_import_refuses_an_invalid_file(self):
        path = os.path.join(self.tmp, "bad.json")
        with open(path, "w") as handle:
            json.dump({"tick_s": 99}, handle)
        code, _, err = self.run_cli(["config", "import", path])
        self.assertEqual(code, 1)
        self.assertIn("tick_s", err)
        self.assertEqual(self.store.writes, [])

    def test_cli_check_file_lists_faults(self):
        path = os.path.join(self.tmp, "faulty.json")
        with open(path, "w") as handle:
            json.dump({"tick_s": "x"}, handle)
        code, out, _ = self.run_cli(["config", "check", path])
        self.assertEqual(code, 1)
        self.assertIn("tick_s: must be a number", out)

    def test_cli_check_file_clean(self):
        path = os.path.join(self.tmp, "clean.json")
        with open(path, "w") as handle:
            json.dump({}, handle)
        code, out, _ = self.run_cli(["config", "check", path])
        self.assertEqual(code, 0)
        self.assertIn("boardctl: no faults", out)

    def test_direct_write_refuses_a_new_section_fault(self):
        path = os.path.join(self.tmp, "bad-section.json")
        with open(path, "w") as handle:
            json.dump({"clients": {"policy": {"profile": "gone", "profiles": {"default": {}}}}}, handle)
        code, _, err = self.run_cli(["config", "import", path])
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("boardctl: refused: the config has 1 new fault(s)"))
        self.assertEqual(self.store.writes, [])


class DaemonRouteTests(unittest.TestCase):
    """The daemon runs in this process on its real socket: a CLI write goes through its config_put op."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-route-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = FakeStore()
        self.rig = Rig(self.tmp, store=self.store, write_group=grp.getgrgid(os.getgid()).gr_name)
        self.server = api_mod.serve(self.rig.core)
        self.addCleanup(api_mod.close, self.server)
        self.socket = self.rig.core.cfg["socket"]

    def cli(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["--socket", self.socket] + argv, store=self.store, runner=runner)
        return code, out.getvalue(), err.getvalue()

    def test_set_goes_through_the_daemon(self):
        code, out, _ = self.cli(["config", "set", "tick_s", "0.25"])
        self.assertEqual(code, 0)
        self.assertIn("through the daemon", out)
        self.assertEqual((self.store.doc["tick_s"], self.rig.core.cfg["tick_s"]), (0.25, 0.25))

    def test_import_goes_through_the_daemon(self):
        path = os.path.join(self.tmp, "in.json")
        with open(path, "w") as handle:
            json.dump({"tick_s": 0.3}, handle)
        code, _, _ = self.cli(["config", "import", path])
        self.assertEqual(code, 0)
        self.assertEqual((self.store.doc["tick_s"], self.rig.core.cfg["tick_s"]), (0.3, 0.3))

    def test_a_stale_edit_is_refused_over_the_socket(self):
        def racing(argv):
            self.store.edit(dict(self.store.doc, tick_s=0.4))  # another writer moves the entry during the edit
            with open(argv[-1], "w") as handle:
                handle.write('{"tick_s": 0.3}')
            return 0
        code, _, err = self.cli(["config", "edit"], runner=racing)
        self.assertEqual(code, 1)
        self.assertIn("changed since it was read", err)
        self.assertEqual(self.store.doc["tick_s"], 0.4)
        self.assertEqual(self.rig.core.cfg["tick_s"], 0.05)  # the daemon did not take the refused write

    def test_config_put_from_a_peer_that_may_not_write_is_refused(self):
        api = api_mod.Api(self.rig.core, may_write=lambda uid, gid: False)
        req = {"op": "config_put", "doc": {"tick_s": 0.3}, "expect": list(self.store.signature())}
        reply = api.reply(json.dumps(req).encode(), 4321, 4321)
        self.assertFalse(reply["ok"])
        self.assertIn("may not write", reply["error"])
        self.assertEqual(self.store.doc["tick_s"], 0.05)
        self.assertEqual(self.store.writes, [])


class RawStore(FakeStore):
    """The entry held as raw text, so it can be text that is not JSON."""

    def __init__(self, text=None):
        self.text, self.version, self.writes = text, 1, []

    @property
    def doc(self):
        return None if self.text is None else json.loads(self.text)

    @doc.setter
    def doc(self, value):
        self.text = None if value is None else json.dumps(value)

    def signature(self):
        return None if self.text is None else ("raw", hashlib.sha256(self.text.encode()).hexdigest())

    def read_text(self):
        return self.text

    def read(self):
        if self.text is None:
            return None
        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise config_mod.ConfigError("the boardctl-config vault entry is not valid JSON") from exc

    def write(self, doc):
        self.writes.append(copy.deepcopy(doc))
        self.text = json.dumps(doc)


class BadEntryFixMixin:
    """An entry that is not JSON, or is JSON that fails the check, is fixed through `config edit` and `config import`."""
    texts = {"non-JSON": "{not json", "invalid JSON": '{"tick_s": -1}'}
    good = {"tick_s": 0.3}

    def fixed(self):
        self.assertEqual(json.loads(self.store.text)["tick_s"], 0.3)

    def good_path(self):
        path = os.path.join(self.tmp, "good.json")
        with open(path, "w") as handle:
            json.dump(self.good, handle)
        return path

    def test_edit_fixes_each_entry(self):
        for label, text in self.texts.items():
            with self.subTest(label):
                self.break_entry(text)
                seen = []

                def editor(argv):
                    with open(argv[-1]) as handle:
                        seen.append(handle.read().strip())
                    with open(argv[-1], "w") as handle:
                        handle.write(json.dumps(self.good))
                    return 0
                code, _, err = self.cli(["config", "edit"], runner=editor)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(seen, [text] if label == "non-JSON" else [json.dumps(json.loads(text), indent=2, sort_keys=True)])
                self.fixed()

    def test_import_fixes_each_entry(self):
        path = os.path.join(self.tmp, "in.json")
        with open(path, "w") as handle:
            json.dump(self.good, handle)
        for label, text in self.texts.items():
            with self.subTest(label):
                self.break_entry(text)
                code, _, err = self.cli(["config", "import", path])
                self.assertEqual((code, err), (0, ""))
                self.fixed()

    def test_show_prints_the_raw_text_of_a_non_json_entry(self):
        self.break_entry("{not json")
        code, out, err = self.cli(["config", "show"])
        self.assertEqual(code, 0)
        self.assertIn("{not json", out)
        self.assertIn("not valid JSON", err)

    def test_an_entry_changed_between_signature_and_text_is_refused_as_stale(self):
        self.break_entry("{not json")
        store, real = self.store, type(self.store).read_text

        def racing(self_):  # the operator rewrites the entry just after the CLI took its signature
            text = real(self_)
            store.text = "{other not json"
            store.version = getattr(store, "version", 1) + 1
            return text
        with mock.patch.object(type(self.store), "read_text", racing):
            code, _, _ = self.cli(["config", "import", self.good_path()])
        self.assertEqual(code, 1)
        self.assertEqual(store.text, "{other not json")  # the operator's entry stands

    def test_set_on_a_non_json_entry_names_edit_or_import(self):
        self.break_entry("{not json")
        code, _, err = self.cli(["config", "set", "tick_s", "0.3"])
        self.assertEqual(code, 1)
        self.assertIn("boardctl config edit", err)
        self.assertEqual(self.store.writes, [])


class BadEntryDaemonDownTests(BadEntryFixMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-bad-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = RawStore()
        self.socket = os.path.join(self.tmp, "absent.sock")

    def break_entry(self, text):
        self.store.text = text

    def cli(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["--socket", self.socket] + argv, store=self.store, runner=runner)
        return code, out.getvalue(), err.getvalue()


class BadEntryDaemonUpTests(BadEntryFixMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-badup-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = RawStore()
        self.rig = Rig(self.tmp, store=self.store, write_group=grp.getgrgid(os.getgid()).gr_name)
        self.server = api_mod.serve(self.rig.core)
        self.addCleanup(api_mod.close, self.server)
        self.socket = self.rig.core.cfg["socket"]
        self.good = dict(self.rig.doc, tick_s=0.3)  # the daemon's own config with one change

    def break_entry(self, text):
        self.store.text = text  # the operator corrupts the entry while the daemon runs
        advance_vault_check(self.rig.core)
        self.rig.core.tick()
        self.assertIn(self.rig.core._failure, ("check", "read"))

    def cli(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["--socket", self.socket] + argv, store=self.store, runner=runner)
        return code, out.getvalue(), err.getvalue()

    def fixed(self):
        super().fixed()
        self.assertEqual(self.rig.core.cfg["tick_s"], 0.3)  # the daemon took it
        self.assertIsNone(self.rig.core._failure)  # and the not-saved state ended with the fix

    def test_api_clear_on_a_bad_entry_replies_not_saved_and_writes_nothing(self):
        api = api_mod.Api(self.rig.core, may_write=lambda uid, gid: True)
        key = "fan/pwm1"
        self.store.text = json.dumps(dict(self.rig.doc, targets={key: 50}))  # the entry holds a target for the key
        advance_vault_check(self.rig.core)
        self.rig.core.tick()
        self.assertEqual(self.rig.core.cfg["targets"], {key: 50})
        writes = len(self.store.writes)
        self.break_entry('{"tick_s": -1}')
        before = self.store.text
        reply = api.reply(json.dumps({"op": "clear", "key": key}), 0, 0)
        self.assertTrue(reply["ok"])
        self.assertIs(reply["saved"], False)
        self.assertIn("not saved: the boardctl-config vault entry last read as invalid (now: bad value for tick_s)", reply["reason"])
        self.assertEqual(self.store.text, before)
        self.assertEqual(len(self.store.writes), writes)

    def test_cli_prints_the_not_saved_reason_to_stderr_and_exits_zero(self):
        self.break_entry('{"tick_s": -1}')
        for argv in (["set", "x", "1"], ["clear", "x"]):
            with self.subTest(argv=argv):
                reply = {"ok": True, "saved": False, "reason": "not saved: the entry last read as invalid (now: bad value for tick_s)"}
                with mock.patch.object(cli_mod, "_send", lambda path, req: reply):
                    code, _, err = self.cli(argv)
                self.assertEqual(code, 0)
                self.assertIn("not saved: the entry last read as invalid (now: bad value for tick_s)", err)


class FakeVaultLibrary:
    """Stands in for vault_secrets.core: the entry text, a hard stop (SystemExit, as the library raises on an unreadable
    vault), or a read that waits on the vault lock, as the test sets it."""

    def __init__(self):
        self.text = None
        self.mode = "ok"
        self.release = threading.Event()

    def get_secret_value(self, name):
        if self.mode == "exit":
            print("Vault decryption failed: fake", file=sys.stderr)
            raise SystemExit(2)
        if self.mode == "block":
            self.release.wait(30)
        return self.text


class VaultFailureTests(unittest.TestCase):
    """The library's failures as the daemon sees them: a hard stop, a read blocked on the vault lock, a stuck write."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-vault-fail-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in config_mod.VAULT_ENV_OVERRIDES:
            os.environ.pop(name, None)
        with open(os.path.join(self.tmp, "vault-config.json"), "w") as handle:
            json.dump(vault_doc(self.tmp), handle)  # the named vault config these tests read through
        open(os.path.join(self.tmp, "secrets.vault"), "w").close()  # its data file: a store call refuses without it
        self.fake = FakeVaultLibrary()
        self.addCleanup(self.fake.release.set)
        library = types.ModuleType("vault_secrets.core")
        library.get_secret_value = self.fake.get_secret_value
        package = types.ModuleType("vault_secrets")
        package.core = library
        modules = mock.patch.dict(sys.modules, {"vault_secrets": package, "vault_secrets.core": library})
        modules.start()
        self.addCleanup(modules.stop)
        defaults = mock.patch.dict(config_mod.DEFAULTS, {"plugins_dir": os.path.join(self.tmp, "plugins"),
                                                        "journal": os.path.join(self.tmp, "journal.jsonl"),
                                                        "socket": os.path.join(self.tmp, "b.sock")})
        defaults.start()
        self.addCleanup(defaults.stop)
        os.makedirs(os.path.join(self.tmp, "plugins"))
        self.store = config_mod.VaultStore(vault_config=os.path.join(self.tmp, "vault-config.json"), lib=self.tmp)

    def good_entry(self):
        self.fake.text = json.dumps({"plugins_dir": os.path.join(self.tmp, "plugins"),
                                     "journal": os.path.join(self.tmp, "journal.jsonl"),
                                     "socket": os.path.join(self.tmp, "b.sock"), "tick_s": 0.2})

    def test_the_raw_text_of_a_non_json_entry_is_readable_though_read_refuses_it(self):
        self.fake.text = "{not json"
        self.assertEqual(self.store.read_text(), "{not json")
        with self.assertRaisesRegex(config_mod.ConfigError, "not valid JSON"):
            self.store.read()

    def test_a_hard_stop_at_boot_keeps_the_daemon_up_with_no_config(self):
        self.fake.mode = "exit"
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        self.assertIn("cannot read", core.status()["config_error"])
        self.assertEqual(core.cfg["manage"], list(GROUP))  # boot fallback: the budget defaults manage the budget group
        core.tick()  # the daemon still ticks; no budget plugin is installed here, so nothing is claimed
        self.assertEqual(core.claims, {})

    def test_a_hard_stop_mid_run_keeps_the_last_good_config(self):
        self.good_entry()
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        self.assertEqual(core.cfg["tick_s"], 0.2)
        self.fake.mode = "exit"
        advance_vault_check(core)  # no data file: due its full check once vault_check_s has passed on the clock
        core._reload()
        self.assertIn("cannot read", core.config_error)
        core.tick()
        self.assertEqual(core.cfg["tick_s"], 0.2)

    def test_a_read_past_its_bound_is_refused_and_never_joined_twice(self):
        self.fake.mode = "block"
        with mock.patch.object(config_mod, "READ_TIMEOUT_S", 0.2):
            started = time.monotonic()
            with self.assertRaisesRegex(config_mod.ConfigError, "did not finish"):
                self.store.signature()
            self.assertLess(time.monotonic() - started, 5)
            with self.assertRaisesRegex(config_mod.ConfigError, "still blocked"):
                self.store.signature()  # no second read starts while the first is blocked
        self.fake.release.set()
        self.store._reader.join(5)
        self.assertIsNone(self.store.signature())  # the blocked read finished and the next one runs

    def test_a_write_past_its_bound_is_killed_and_nothing_is_stored(self):
        calls = []

        def stuck(argv, **kwargs):
            calls.append(kwargs["timeout"])
            return subprocess.run([sys.executable, "-c", "import time; time.sleep(30)"],
                                  timeout=kwargs["timeout"], capture_output=True)
        store = config_mod.VaultStore(vault_config=self.store.vault_config, lib=self.tmp, runner=stuck)
        with mock.patch.object(config_mod, "WRITE_TIMEOUT_S", 0.5):
            with self.assertRaisesRegex(config_mod.ConfigError, "nothing was stored"):
                store.write({"tick_s": 0.3})
        self.assertEqual(calls, [0.5])


class MissingVaultConfigBootTests(unittest.TestCase):
    """Live finding (2026-11-30): NVAULT_CONFIG named a missing file, so the library read it as empty, fell back to its
    default vault, and the daemon imported a stub file config there with the budget guard off. A missing named vault config
    now refuses the vault call before the library runs: the boot starts from the last good config, and nothing is imported."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-named-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def assert_boots_from_last_good(self, vault_config, needle):
        """Boot over a file config that the daemon would import, with vault_config as the named vault config. The vault call
        must be refused with needle in the error, the boot must start from the last good config, and nothing may be
        imported, written or read."""
        pdir = os.path.join(self.tmp, "plugins")
        install_budget(pdir, NVML_SPEC)
        install_budget(pdir, CPU_SPEC)
        put_conf(self.tmp, "rtx-power.conf", 80)
        put_conf(self.tmp, "rtx-power-ada.conf", 80)
        journal = os.path.join(self.tmp, "journal.jsonl")
        socket_path = os.path.join(self.tmp, "b.sock")
        defaults = {"plugins_dir": pdir, "journal": journal, "socket": socket_path, "refresh_s": 5.0}
        good = config_mod.check(dict(defaults, manage=list(GROUP),
                                     plugins={"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}}))
        os.makedirs(os.path.dirname(os.path.join(self.tmp, LAST_GOOD)))
        put(os.path.join(self.tmp, LAST_GOOD), json.dumps(good))
        path = os.path.join(self.tmp, "config.json")
        put(path, '{"manage": []}')  # the file config the daemon would import into the vault if it could
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return types.SimpleNamespace(returncode=0)
        reads = record_vault_reads(self)
        with mock.patch.dict(os.environ), mock.patch.dict(config_mod.DEFAULTS, defaults):  # a store binds NVAULT_CONFIG
            store = config_mod.VaultStore(vault_config=vault_config, lib=self.tmp, runner=runner)
            core = Core(path, root=self.tmp, store=store)
            core.tick()
        self.assertEqual(sorted(core.claims), sorted(GROUP))  # the budget group is claimed
        self.assertEqual((calls, reads), ([], []))  # no writer ran and no entry was read
        with open(path) as handle:
            self.assertEqual(json.load(handle), {"manage": []})  # not imported, so not renamed
        rows = [r for r in journal_rows(journal, "config") if r.get("source") == "boot"]
        self.assertEqual([r["reason"] for r in rows], ["boot: started from the last good config"])
        self.assertIn(needle, core.config_error)

    def test_a_missing_vault_config_boots_from_the_last_good_config_and_imports_nothing(self):
        self.assert_boots_from_last_good(os.path.join(self.tmp, "missing-vault-config.json"), "missing or unreadable")

    def test_a_missing_vault_data_file_boots_from_the_last_good_config_and_imports_nothing(self):
        vault_config = os.path.join(self.tmp, "vault-config.json")
        with open(vault_config, "w") as handle:
            json.dump(vault_doc(self.tmp), handle)  # a valid named vault config whose vault_path file is never created
        self.assert_boots_from_last_good(vault_config, "cannot stat the vault data file")  # the core's stat gate runs first


class StoreSelectionTests(unittest.TestCase):
    def test_store_for_picks_the_vault_or_the_file(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("NVAULT_CONFIG", None)
            self.assertIsNone(store_for("/etc/boardctl/config.json"))  # a path alone reads that file
            self.assertIsInstance(store_for(None), config_mod.VaultStore)  # no path: the vault entry
            os.environ["NVAULT_CONFIG"] = "/tmp/named-vault-config.json"
            self.assertIsInstance(store_for("/etc/boardctl/config.json"), config_mod.VaultStore)  # env names the vault
            self.assertEqual(os.environ["NVAULT_CONFIG"], "/tmp/named-vault-config.json")  # and is never overwritten


class VaultIntegrationTests(unittest.TestCase):
    """The production path: vault_secrets is imported from BOARDCTL_VAULT_LIB and a temp vault is built with its own
    config and key file. Nothing here touches the operator's vault: NVAULT_CONFIG and every path are temp paths."""

    @classmethod
    def setUpClass(cls):
        if not os.path.isfile(os.path.join(VAULT_LIB, "secrets.py")):
            reason = f"no vault library at {VAULT_LIB} (set BOARDCTL_VAULT_LIB to the node-vault-mcp services directory)"
            print(f"skipped VaultIntegrationTests: {reason}", file=sys.stderr)
            raise unittest.SkipTest(reason)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-vault-int-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in [k for k in os.environ if k.startswith("NVAULT_") and k != "NVAULT_CONFIG"]:
            os.environ.pop(key)  # an operator's NVAULT_* override must not reach the temp vault
        os.environ.pop("SECRETS_KEY", None)
        self.cfg = os.path.join(self.tmp, "vault-config.json")
        with open(self.cfg, "w") as handle:
            json.dump({"vault_path": os.path.join(self.tmp, "secrets.vault"),
                       "master_key_file": os.path.join(self.tmp, "master.key")}, handle)
        os.environ["NVAULT_CONFIG"] = self.cfg
        init = subprocess.run([sys.executable, os.path.join(VAULT_LIB, "secrets.py"), "init"],
                              env=Env(os.environ), capture_output=True, text=True)
        self.assertEqual(init.returncode, 0, init.stderr)  # writes the key file and an empty vault at the temp paths
        if VAULT_LIB not in sys.path:
            sys.path.insert(0, VAULT_LIB)
        from vault_secrets import core as vault_core
        vault_core._secrets_mod()._cached_key = None  # the library caches one master key per process; this temp vault brings its own
        self.store = config_mod.VaultStore(vault_config=self.cfg, lib=VAULT_LIB)

    def test_write_then_read_round_trips(self):
        doc = {"tick_s": 0.3, "write_group": "boardctl"}
        self.store.write(doc)
        self.assertEqual(self.store.read(), doc)

    def test_the_signature_changes_after_a_write(self):
        self.assertIsNone(self.store.signature())
        self.store.write({"tick_s": 0.3})
        first = self.store.signature()
        self.assertIsNotNone(first)
        self.store.write({"tick_s": 0.4})  # same length as the first, so only the digest can tell them apart
        self.assertNotEqual(self.store.signature(), first)

    def test_a_stale_config_put_is_refused_against_the_real_vault(self):
        pdir = os.path.join(self.tmp, "plugins")
        os.makedirs(pdir)
        doc = {"plugins_dir": pdir, "journal": os.path.join(self.tmp, "journal.jsonl"),
               "socket": os.path.join(self.tmp, "b.sock"), "tick_s": 0.05}
        self.store.write(doc)
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        seen = self.store.signature()
        self.store.write(dict(doc, tick_s=0.3))  # another writer moves the entry
        with self.assertRaisesRegex(Refused, "changed since it was read"):
            core.config_put(dict(doc, tick_s=0.4), seen, "test")
        self.assertEqual(self.store.read()["tick_s"], 0.3)
        core.config_put(dict(doc, tick_s=0.4), self.store.signature(), "test")
        self.assertEqual(self.store.read()["tick_s"], 0.4)

    def test_a_read_under_a_mismatched_nvault_config_is_refused(self):
        self.store.write({"tick_s": 0.3})
        os.environ["NVAULT_CONFIG"] = os.path.join(self.tmp, "other-config.json")
        with self.assertRaisesRegex(config_mod.ConfigError, "names"):
            self.store.read()
        with self.assertRaisesRegex(config_mod.ConfigError, "names"):
            self.store.write({"tick_s": 0.4})
        with self.assertRaisesRegex(config_mod.ConfigError, "names"):
            self.store.signature()
        os.environ["NVAULT_CONFIG"] = self.cfg
        self.assertEqual(self.store.read()["tick_s"], 0.3)  # the refused write never reached the vault


class VaultReadSplitTests(unittest.TestCase):
    """The real VaultStore over FakeVaultLibrary: an entry whose text is not JSON is a check-fail and is not read again while
    it stays; a hard stop and a read past its bound are read-fails, retried at the next tick."""

    setUp = VaultFailureTests.setUp
    good_entry = VaultFailureTests.good_entry

    def reads(self):
        """Count the store's read() calls: the decode that a check-fail is not repeated for. signature() is not counted."""
        counted, real = [], self.store.read
        self.store.read = lambda: (counted.append(1), real())[1]
        return counted

    def test_a_non_json_entry_is_a_check_fail_and_is_not_read_again_while_it_stays(self):
        self.fake.text = "{not json"
        counted = self.reads()
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        self.assertEqual(core._failure, "check")  # the store's ConfigError carries the ValueError: a check, not a read
        self.assertIn("not valid JSON", core.config_error)
        for _ in range(3):
            advance_vault_check(core)
            core.tick()
        self.assertEqual(core._failure, "check")
        self.assertEqual(len(counted), 1)  # boot's decode only: the same signature is not decoded again

    def arm_after_signature(self, mode):
        """The signature (a good decode of the entry's digest) succeeds, then the library is set to fail: the next call is the
        read, so the failure is a read-fail, not a signature-fail. Returns a restore function."""
        real = self.store.signature

        def signature():
            value = real()
            self.fake.mode = mode
            return value

        self.store.signature = signature

        def restore():
            self.store.signature = real
            self.fake.mode = "ok"
        return restore

    def test_a_hard_stop_is_a_read_fail_retried_at_the_next_tick(self):
        self.good_entry()
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        self.assertIsNone(core._failure)
        self.fake.text = json.dumps(dict(json.loads(self.fake.text), tick_s=0.3))  # a changed text, so the read is needed
        restore = self.arm_after_signature("exit")
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "read")
        self.assertIn("SystemExit", core.config_error)
        restore()
        core.tick()  # no clock advance: the failed read left its check unrecorded, so this tick reads again
        self.assertIsNone(core._failure)
        self.assertEqual(core.cfg["tick_s"], 0.3)

    def test_a_read_past_its_bound_is_a_read_fail_retried_at_the_next_tick(self):
        self.good_entry()
        core = Core(os.path.join(self.tmp, "absent.json"), root=self.tmp, store=self.store)
        self.fake.text = json.dumps(dict(json.loads(self.fake.text), tick_s=0.3))  # a changed text, so the read is needed
        restore = self.arm_after_signature("block")
        with mock.patch.object(config_mod, "READ_TIMEOUT_S", 0.2):
            advance_vault_check(core)
            core.tick()
        self.assertEqual(core._failure, "read")
        self.assertIn("did not finish", core.config_error)
        restore()
        self.fake.release.set()  # the blocked read ends
        self.store._reader.join(5)
        core.tick()  # no clock advance: retried at this tick
        self.assertIsNone(core._failure)


if __name__ == "__main__":
    unittest.main()


class VaultPathShadowTests(unittest.TestCase):
    """The vault services dir carries a secrets.py CLI. Adding it to sys.path must never shadow the stdlib secrets module
    for a module imported afterwards (live 2026-11-30: the EcoFlow broker login failed on secrets.token_hex)."""

    def test_a_vault_dir_with_a_secrets_cli_never_shadows_the_stdlib_for_later_imports(self):
        lib = tempfile.mkdtemp(prefix="vl")
        self.addCleanup(shutil.rmtree, lib, True)
        with open(os.path.join(lib, "secrets.py"), "w") as handle:
            handle.write("SHADOW = True\n")
        open(os.path.join(lib, "secrets.vault"), "w").close()  # the data file the named vault config names
        with open(os.path.join(lib, "config.json"), "w") as handle:
            json.dump(vault_doc(lib), handle)  # a valid named vault config, so the store reaches the library
        os.makedirs(os.path.join(lib, "vault_secrets"))
        with open(os.path.join(lib, "vault_secrets", "__init__.py"), "w") as handle:
            handle.write("")
        with open(os.path.join(lib, "vault_secrets", "core.py"), "w") as handle:
            handle.write("def get_secret_value(name):\n    return None\n")
        code = ("import sys\n"
                "'secrets' in sys.modules and sys.exit('stdlib secrets already imported: the test proves nothing')\n"
                "from userspace.boardctl import config\n"
                f"store = config.VaultStore(vault_config={os.path.join(lib, 'config.json')!r}, lib={lib!r})\n"
                "try:\n    store._entry_text()\nexcept Exception:\n    pass\n"
                "store.lib in sys.path or sys.exit('lib not on the path')\n"
                "from userspace.boardctl.plugins.ecoflow import appapi\n"
                "import secrets\n"
                "print(hasattr(secrets, 'token_hex'), hasattr(appapi.secrets, 'token_hex'), getattr(secrets, 'SHADOW', False))\n")
        env = {k: v for k, v in os.environ.items() if k not in config_mod.VAULT_ENV_OVERRIDES}
        env.update(NVAULT_CONFIG=os.path.join(lib, "config.json"), PYTHONDONTWRITEBYTECODE="1")
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.split(), ["True", "True", "False"], out.stderr[-800:])
