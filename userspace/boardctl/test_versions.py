"""Config versions (config-ui spec §6): the ring of stored configs, its core hooks V1 to V12, and the two read ops."""
import ast
import copy
import hashlib
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from . import config, versions
from .api import Api
from .core import Core, Refused
from .test_core import FakeStore, put

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS = os.path.join(HERE, "plugins")
GOOD_ID = "1700000000000-abcdefabcdef"


class HexStore(FakeStore):
    """FakeStore with a sha256 signature, as the real vault entry has, so the ring compares real digests. fail=True makes
    every write refuse."""

    def __init__(self):
        super().__init__()
        self.fail = False

    def signature(self):
        if self.doc is None:
            return None
        return hashlib.sha256(json.dumps(self.doc, sort_keys=True).encode()).hexdigest()

    def write(self, doc):
        if self.fail:
            raise config.ConfigError("write refused")
        super().write(doc)


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bv-")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, versions.DIR)
        self.base = {"plugins_dir": PLUGINS, "journal": os.path.join(self.tmp, "journal.jsonl"),
                     "socket": os.path.join(self.tmp, "b.sock"), "refresh_s": 5.0}

    def core(self, store, doc=None):
        """A store-mode Core over the fake vault entry (its doc starts as base unless given)."""
        store.doc = copy.deepcopy(doc or self.base)
        path = os.path.join(self.tmp, "config.json")
        put(path, json.dumps(dict(store.doc)))
        return Core(path, root=self.tmp, store=store)

    def headers(self):
        return versions.listing(self.dir)

    def sources(self):
        """The (source, outside) pair of every stored version. Two writes in one millisecond sort by sig, not by time, so
        tests check membership rather than the newest header."""
        return [(h["source"], h["outside"]) for h in self.headers()]

    def test_first_load_records_found_at_start(self):
        store = HexStore()
        self.core(store)
        got = self.headers()
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["source"], got[0]["outside"]), ("found at start", False))

    def test_unchanged_entry_records_nothing(self):
        store = HexStore()
        self.core(store)
        self.core(store)  # a second start over the same entry
        self.assertEqual(len(self.headers()), 1)

    def test_outside_change_is_recorded_and_marked(self):
        store = HexStore()
        core = self.core(store)
        store.edit(dict(self.base, refresh_s=6.0))  # an operator edit made in the vault, behind the daemon's back
        core._reload_vault(force=True)
        self.assertIn(("outside the daemon", True), self.sources())

    def test_config_put_records_with_its_source(self):
        store = HexStore()
        core = self.core(store)
        core.config_put(dict(self.base, refresh_s=7.0), store.signature(), "uid 1000")
        self.assertIn(("uid 1000", False), self.sources())

    def test_persisted_set_records_as_daemon(self):
        store = HexStore()
        core = self.core(store)
        core._commit(dict(self.base, refresh_s=8.0))  # what a persisted set, clear or plugin switch writes through
        self.assertIn(("daemon", False), self.sources())

    def test_part_full_ring_keeps_all(self):
        for i in range(3):
            versions.record(self.dir, {"n": i}, f"{i:064x}", "daemon", False, 1_700_000_000 + i)
        self.assertEqual(len(self.headers()), 3)

    def test_full_ring_drops_the_oldest(self):
        for i in range(versions.VERSIONS_MAX + 1):
            versions.record(self.dir, {"n": i}, f"{i + 1:064x}", "daemon", False, 1_700_000_000 + i)
        got = self.headers()
        self.assertEqual(len(got), versions.VERSIONS_MAX)
        oldest = f"{1_700_000_000 * 1000:013d}-{'0' * 12}"  # sig f"{1:064x}" starts with twelve zeros
        self.assertNotIn(oldest, [h["id"] for h in got])

    def test_failed_version_write_keeps_the_config(self):
        os.makedirs(os.path.dirname(self.dir), exist_ok=True)
        with open(self.dir, "w") as handle:  # the versions directory is a regular file: every write fails
            handle.write("not a directory")
        store = HexStore()
        core = self.core(store)  # the first load's version write fails too
        core._commit(dict(self.base, refresh_s=9.0))  # the write a persisted set makes: the config write must stand
        core._commit(dict(self.base, refresh_s=10.0))
        self.assertEqual(store.doc["refresh_s"], 10.0)
        self.assertTrue(core.config_versions()["error"].startswith("config version not saved"))
        journal = core.journal_tail(500)["entries"]
        self.assertEqual(sum("config version not saved" in json.dumps(entry) for entry in journal), 1)
        os.remove(self.dir)  # the blocker goes: the next write records and clears the error
        core._commit(dict(self.base, refresh_s=11.0))
        self.assertEqual(store.doc["refresh_s"], 11.0)
        self.assertIsNone(core.config_versions()["error"])
        self.assertEqual(len(self.headers()), 1)

    def test_unreadable_version_is_listed_and_refused(self):
        os.makedirs(self.dir, mode=0o700)
        with open(os.path.join(self.dir, GOOD_ID + ".json"), "w") as handle:
            handle.write("junk")
        store = HexStore()
        core = self.core(store)
        listed = core.config_versions()["versions"]
        self.assertIn({"id": GOOD_ID, "unreadable": True}, listed)
        with self.assertRaises(Refused) as ctx:
            core.config_version(GOOD_ID)
        self.assertIn("is unreadable", str(ctx.exception))

    def test_secret_named_doc_writes_no_version(self):
        store = HexStore()
        core = self.core(store)
        before = len(self.headers())
        core._record_version(dict(self.base, clients={"ui": {"api_token": "fake-value"}}), "a" * 64, "daemon", False)
        self.assertEqual(len(self.headers()), before)
        core._record_version(dict(self.base), "b" * 64, "daemon", False)  # the same call with no secret does write
        self.assertEqual(len(self.headers()), before + 1)

    def test_refused_write_records_nothing(self):
        store = HexStore()
        core = self.core(store)
        before = len(self.headers())
        store.fail = True
        with self.assertRaises(Refused):
            core._commit(dict(self.base, refresh_s=9.0))
        self.assertEqual(len(self.headers()), before)

    def test_bad_id_opens_no_file(self):
        store = HexStore()
        core = self.core(store)
        cases = (("../x", "refused: no config version ../x"), ("", "refused: no config version "),
                 ("1700000000000-abcdef", "refused: no config version 1700000000000-abcdef"))
        for bad, text in cases:
            with self.subTest(id=bad):
                with mock.patch("builtins.open") as opened:
                    with self.assertRaises(Refused) as ctx:
                        core.config_version(bad)
                self.assertEqual(opened.call_count, 0)
                self.assertEqual(str(ctx.exception), text)

    def test_listing_is_newest_first(self):
        for i in range(3):
            versions.record(self.dir, {"n": i}, f"{i + 1:064x}", "daemon", False, 1_700_000_000 + i)
        ids = [h["id"] for h in self.headers()]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(ids), 3)

    def test_record_writes_private_files(self):
        versions.record(self.dir, {"n": 1}, "a" * 64, "daemon", False, 1_700_000_000)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        name = os.listdir(self.dir)[0]
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, name)).st_mode), 0o600)
        self.assertFalse([n for n in os.listdir(self.dir) if n.endswith(".tmp")])

    def test_failed_write_leaves_no_tmp_file(self):
        real = os.fdopen

        def full_disk(fd, *args, **kwargs):
            handle = real(fd, *args, **kwargs)
            handle.write = mock.Mock(side_effect=OSError(28, "No space left on device"))
            return handle

        with mock.patch.object(versions.os, "fdopen", full_disk):
            with self.assertRaises(OSError):
                versions.record(self.dir, {"n": 1}, "a" * 64, "daemon", False, 1_700_000_000)
        self.assertEqual(os.listdir(self.dir), [])

    def test_file_mode_answers_empty(self):
        path = os.path.join(self.tmp, "config.json")
        put(path, json.dumps(dict(self.base)))
        core = Core(path, root=self.tmp)  # no store: file mode
        self.assertEqual(core.config_versions(), {"versions": [], "error": None})
        with self.assertRaises(Refused) as ctx:
            core.config_version(GOOD_ID)
        self.assertEqual(str(ctx.exception), f"refused: no config version {GOOD_ID}")

    def test_versions_imports_stdlib_only(self):
        with open(os.path.join(HERE, "versions.py")) as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, {"json", "logging", "os", "re"})
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name, {"json", "logging", "os", "re"})

    def test_ops_answer_without_write_permission(self):
        store = HexStore()
        core = self.core(store)
        api = Api(core, may_write=lambda uid, gid: False)
        listed = api.reply(json.dumps({"op": "config_versions"}), 1000, 1000)
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["versions"]), 1)
        one = api.reply(json.dumps({"op": "config_version", "id": listed["versions"][0]["id"]}), 1000, 1000)
        self.assertTrue(one["ok"])
        self.assertEqual(one["doc"], store.doc)
        unknown = api.reply(json.dumps({"op": "config_version", "id": GOOD_ID}), 1000, 1000)
        self.assertEqual(unknown, {"ok": False, "error": f"refused: no config version {GOOD_ID}"})


if __name__ == "__main__":
    unittest.main()
