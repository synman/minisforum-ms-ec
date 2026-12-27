from userspace.boardctl import ecoflow_follow as follow


def dev(cap=60, soc=60, bypass=0):
    return {"max_charge_soc": cap, "soc_percent": soc, "grid_bypass_disabled": bypass}


def test_storm_raises_the_limit():
    assert follow.plan(1, dev()) == [("max_charge_soc", 100)]


def test_storm_while_draining_returns_to_wall_first_time():
    assert follow.plan(1, dev(soc=80, bypass=1)) == [("max_charge_soc", 100), ("grid_bypass_disabled", 0)]


def test_storm_over_drains_back():
    assert follow.plan(0, dev(cap=100, soc=100)) == [("max_charge_soc", 60), ("grid_bypass_disabled", 1)]


def test_drain_stops_at_the_limit():
    assert follow.plan(0, dev(soc=60, bypass=1)) == [("grid_bypass_disabled", 0)]


def test_at_rest_sends_nothing():
    assert follow.plan(0, dev(soc=59)) == []


def test_unknown_want_goes_to_wall_power_and_keeps_the_limit():
    assert follow.plan(None, dev(cap=100, soc=90, bypass=1)) == [("grid_bypass_disabled", 0)]
    assert follow.plan(None, dev(cap=100)) == []
