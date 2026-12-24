"""Test helper: a test that builds a Core must point it at private copies of the plugins, never the real plugins_dir."""
import json
import os
from unittest import mock


def refuse_shared_plugins(case, core_class, shared):
    """Call from setUp. Until the test ends, building a Core whose config names `shared`, or names no plugins_dir and so
    gets the default, fails the test before that Core reads a thing."""
    real_init = core_class.__init__

    def checked(core, config_path, *args, **kwargs):
        with open(config_path) as f:
            used = os.path.realpath(json.load(f).get("plugins_dir", shared))
        case.assertNotEqual(used, os.path.realpath(shared), "this Core would load the real plugins")
        return real_init(core, config_path, *args, **kwargs)

    patch = mock.patch.object(core_class, "__init__", checked)
    patch.start()
    case.addCleanup(patch.stop)
