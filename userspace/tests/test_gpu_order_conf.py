"""packaging/gpu-order-modprobe.conf fixes the order the graphics drivers start in, so the card numbers do not move."""
from pathlib import Path

CONF = Path(__file__).resolve().parents[2] / "packaging" / "gpu-order-modprobe.conf"


def _softdeps():
    rules = {}
    for line in CONF.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            word, module, when, *before = line.split()
            assert (word, when) == ("softdep", "pre:")
            assert module not in rules
            rules[module] = before
    return rules


def _load(module, rules, done):
    """The order modprobe loads in: each soft dependency first, then the module."""
    for before in rules.get(module, []):
        _load(before, rules, done)
    if module not in done:
        done.append(module)
    return done


def test_the_dock_card_is_numbered_last_whichever_driver_is_asked_for_first():
    rules = _softdeps()
    names = ("i915", "nvidia-drm", "xe")
    for first in names:
        for second in names:
            done = _load(second, rules, _load(first, rules, []))
            for name in names:
                _load(name, rules, done)
            assert done == ["i915", "nvidia-drm", "xe"], (first, second)
