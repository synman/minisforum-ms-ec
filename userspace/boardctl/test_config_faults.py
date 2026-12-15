"""Config check and defaults (config-ui spec §5): the fault table, the system default document, the write gate and the read ops."""
import copy
import json
import os
import shutil
import tempfile
import unittest

from . import config
from .core import Core, Refused
from .test_core import FakeStore, put

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS = os.path.join(HERE, "plugins")
FAKE_ACCOUNT = "00000000-0000-4000-8000-000000000000"
FAKE_GROUP = "0000000000000000"
FAKE_SESSION = "infra@example-host"
LIVE_CENSUS = {"budget_w", "clients", "inputs", "manage", "pl1_w", "pl2_max_w", "plugins", "split_w", "targets", "tick_s",
               "trip_hysteresis", "trips"}  # the live top-level keys of spec §1
REQUIRED = {
    "default is clean", "live is clean", "tick too small", "tick not a number", "tick over its cap", "budget zero",
    "budget under its floor", "pl2 crossed", "journal size a float", "split with one key", "manage entry without slash",
    "target not whole", "trip clear ticks zero", "unknown top key", "secret name", "two faults at once",
    "policy profile missing", "curve x falls", "alerts session bad", "alerts id removed", "drift regex two groups",
    "ui unknown setting", "lane on a lan host", "plugin switch not boolean", "section with no schema",
}


def load_live():
    with open(os.path.join(HERE, "config_live_like.json")) as handle:
        return json.load(handle)


def apply_patch(doc, patch):
    """Each entry sets the value at its path, or removes the key when it has no value."""
    for entry in patch:
        *parents, leaf = entry[0]
        node = doc
        for part in parents:
            node = node[part]
        if len(entry) == 2:
            node[leaf] = copy.deepcopy(entry[1])
        else:
            node.pop(leaf, None)
    return doc


class ConfigFaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bcf-")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.found = config.sections(PLUGINS)[0]

    def cases(self):
        with open(os.path.join(HERE, "config_faults.json")) as handle:
            return json.load(handle)["cases"]

    def base(self, name):
        return config.default_document(self.found) if name == "default" else load_live()

    def core(self, doc):
        """A store-mode Core over a fake vault entry holding doc; the plugins folder is the repo's."""
        store = FakeStore()
        store.doc = copy.deepcopy(doc)
        path = os.path.join(self.tmp, "config.json")
        put(path, json.dumps(dict(doc, plugins_dir=PLUGINS, journal=os.path.join(self.tmp, "journal.jsonl"),
                                  socket=os.path.join(self.tmp, "b.sock"))))
        core = Core(path, root=self.tmp, store=store)
        return core, store

    def test_fault_table(self):
        for case in self.cases():
            with self.subTest(case=case["name"]):
                doc = apply_patch(self.base(case["base"]), case["patch"])
                got = {(tuple(f["path"]), f["code"]) for f in config.faults(doc, self.found)}
                want = {(tuple(f["path"]), f["code"]) for f in case["faults"]}
                self.assertEqual(got, want)

    def test_table_holds_the_required_cases(self):
        cases = self.cases()
        self.assertEqual({c["name"] for c in cases} & REQUIRED, REQUIRED)
        self.assertEqual(sum(1 for c in cases if c["web"] is False), 1)

    def test_default_document_is_clean(self):
        self.assertEqual(config.faults(config.default_document(self.found), self.found), [])

    def test_default_document_manages_nothing(self):
        doc = config.default_document(self.found)
        self.assertEqual(doc["manage"], [])
        self.assertEqual(doc["targets"], {})
        self.assertEqual(doc["overrides"], {})
        self.assertEqual(doc["trips"], {})
        self.assertEqual(doc["inputs"], {})
        self.assertIsNone(doc["split_w"])
        self.assertEqual(doc["plugins"], {})
        self.assertEqual(doc["clients"]["policy"]["profiles"], {"default": {}})
        self.assertEqual(doc["clients"]["drift"]["checks"], [])
        self.assertNotIn("alerts", doc["clients"])

    def test_live_like_is_clean_and_holds_no_live_id(self):
        doc = load_live()
        self.assertEqual(config.faults(doc, self.found), [])
        alerts = doc["clients"]["alerts"]
        self.assertEqual(alerts["account_id"], FAKE_ACCOUNT)
        self.assertEqual(alerts["group_id"], FAKE_GROUP)
        self.assertEqual(alerts["session"], FAKE_SESSION)
        self.assertEqual(set(doc), LIVE_CENSUS)

    def test_default_document_matches_the_section_constants(self):
        clients = config.default_document(self.found)["clients"]
        self.assertEqual(clients["policy"]["period_s"], 2)
        self.assertEqual(clients["policy"]["dwell_s"], 10)
        self.assertEqual(clients["drift"]["period_s"], 60)

    def test_check_never_stores(self):
        core, store = self.core(load_live())
        journal = os.path.join(self.tmp, "journal.jsonl")
        size = lambda: os.path.getsize(journal) if os.path.exists(journal) else 0
        writes, doc, cfg, lines = len(store.writes), copy.deepcopy(core.doc), copy.deepcopy(core.cfg), size()
        core.config_check(config.default_document(self.found))
        core.config_check({"tick_s": "x"})
        self.assertEqual(size(), lines)
        self.assertEqual(len(store.writes), writes)
        self.assertEqual(core.doc, doc)
        self.assertEqual(core.cfg, cfg)

    def test_check_reports_only_new_faults_as_blocking(self):
        stored = load_live()
        stored["clients"]["ui"] = {"theme": "dark"}
        core, _ = self.core(stored)
        reply = core.config_check(dict(copy.deepcopy(stored), tick_s="x"))
        self.assertEqual({(tuple(f["path"]), f["code"]) for f in reply["faults"]},
                         {(("clients", "ui", "theme"), "extra"), (("tick_s",), "type")})
        self.assertEqual([(tuple(f["path"]), f["code"]) for f in reply["blocking"]], [(("tick_s",), "type")])

    def test_config_put_refuses_a_new_fault(self):
        core, store = self.core(load_live())
        writes = len(store.writes)
        doc = copy.deepcopy(core.doc)
        doc["clients"]["policy"]["profile"] = "gone"
        with self.assertRaises(Refused) as ctx:
            core.config_put(doc, store.signature(), "test")
        self.assertTrue(str(ctx.exception).startswith(
            "refused: the config has 1 new fault(s): clients › policy › profile:"))
        self.assertEqual(len(store.writes), writes)

    def test_config_put_keeps_an_old_fault(self):
        stored = load_live()
        stored["clients"]["ui"] = {"theme": "dark"}
        core, store = self.core(stored)
        doc = copy.deepcopy(core.doc)
        doc["tick_s"] = 2
        core.config_put(doc, store.signature(), "test")
        self.assertEqual(core.cfg["tick_s"], 2)

    def test_persisted_set_is_not_gated(self):
        stored = load_live()
        stored["clients"]["ui"] = {"theme": "dark"}
        core, store = self.core(stored)
        self.assertIsNone(core.plugin_enable("ec", False, "test"))
        self.assertEqual(store.doc["plugins"]["ec"]["enabled"], False)

    def test_ops_answer_without_write_permission(self):
        from .api import Api
        core, _ = self.core(load_live())
        api = Api(core, may_write=lambda uid, gid: False)
        reply = api.reply(json.dumps({"op": "config_check", "doc": load_live()}), 1000, 1000)
        self.assertTrue(reply["ok"])
        reply = api.reply(json.dumps({"op": "config_defaults"}), 1000, 1000)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["doc"], config.default_document(self.found))

    def test_check_needs_a_doc(self):
        from .api import Api
        core, _ = self.core(load_live())
        reply = Api(core, may_write=lambda uid, gid: False).reply(json.dumps({"op": "config_check"}), 1000, 1000)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"], "missing field 'doc'")


if __name__ == "__main__":
    unittest.main()
