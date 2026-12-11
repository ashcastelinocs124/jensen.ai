import pytest

from helpers import expected, first_order, make
from jensen.sim import SimError


def planned(tmp_path, hy=4, sa=4):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    did = sim.apply_plan(oid, e, e * hy, e * sa, "planning", "x")
    return sim, c, oid, e, did


def needed(c, oid, s):
    return c.execute("SELECT needed FROM lines WHERE order_id=? AND supplier=?", (oid, s)).fetchone()[0]


def test_shift_moves_demand(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    sim.shift_hbm(oid, "samsung", "hynix", 4000, "tracking", "late")
    assert needed(c, oid, "samsung") == e * 4 - 4000 and needed(c, oid, "hynix") == e * 4 + 4000


def test_shift_cannot_exceed_undelivered(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    with pytest.raises(SimError):
        sim.shift_hbm(oid, "samsung", "hynix", e * 4 + 1, "tracking", "x")
    with pytest.raises(SimError):
        sim.shift_hbm(oid, "samsung", "samsung", 10, "tracking", "x")
    with pytest.raises(SimError):
        sim.shift_hbm(oid, "samsung", "hynix", 0, "tracking", "x")
    with pytest.raises(SimError):
        sim.shift_hbm(oid, "samsung", "tsmc", 10, "tracking", "x")


def test_shift_with_both_suppliers_disrupted_keeps_totals(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    for n in ("hynix", "samsung"):
        c.execute("INSERT INTO disruptions(node,start_day,end_day) VALUES(?,?,?)", (n, sim.day, sim.day + 30))
    sim.shift_hbm(oid, "samsung", "hynix", 500, "tracking", "x")
    for _ in range(40):
        sim.tick()
    assert needed(c, oid, "hynix") + needed(c, oid, "samsung") == e * 8
    assert tuple(c.execute("SELECT MIN(needed - delivered), MIN(delivered) FROM lines").fetchone()) >= (0, 0)


def test_undo_shift(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    d = sim.shift_hbm(oid, "samsung", "hynix", 4000, "tracking", "late")
    h = sim.override(d, None, "samsung recovered")
    assert needed(c, oid, "samsung") == e * 4
    row = c.execute("SELECT actor, overrides_id FROM decisions WHERE id=?", (h,)).fetchone()
    assert tuple(row) == ("human", d)
    assert sim.can_override(d) is False


def test_change_shift_amount(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    d = sim.shift_hbm(oid, "samsung", "hynix", 4000, "tracking", "late")
    sim.override(d, 1000, "only part")
    assert needed(c, oid, "hynix") == e * 4 + 1000
    with pytest.raises(SimError):
        sim.override(d, 500, "again")          # already overridden


def test_cannot_override_fully_delivered(tmp_path):
    sim, c, oid, e, did = planned(tmp_path)
    for _ in range(250):
        sim.tick()
    assert sim.can_override(did) is False
    with pytest.raises(SimError):
        sim.override(did, e, "too late")


def test_override_needs_reason_and_valid_kind(tmp_path):
    sim, c, oid, e, did = planned(tmp_path)
    n = sim.no_action(oid, "tracking", "inside buffer")
    assert sim.can_override(n) is False
    with pytest.raises(SimError):
        sim.override(did, e, "")
    with pytest.raises(SimError):
        sim.override(did, e, "   ")


def test_override_plan_changes_amount_and_split(tmp_path):
    sim, c, oid, e, did = planned(tmp_path)
    sim.override(did, e + 500, "want more", hynix_stacks=(e + 500) * 8)
    assert needed(c, oid, "tsmc") == e + 500
    assert needed(c, oid, "hynix") == (e + 500) * 8 and needed(c, oid, "samsung") == 0
    assert c.execute("SELECT planned FROM orders WHERE id=?", (oid,)).fetchone()[0] == e + 500


def test_top_up_adds_lines(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    sim.top_up(oid, 500, "tracking", "shortfall")
    assert needed(c, oid, "tsmc") == e + 500
    assert needed(c, oid, "hynix") + needed(c, oid, "samsung") == (e + 500) * 8


def test_top_up_limits_and_undo(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    with pytest.raises(SimError):
        sim.top_up(oid, 250, "tracking", "x")
    with pytest.raises(SimError):
        sim.top_up(oid, e * 2, "tracking", "x")
    d = sim.top_up(oid, 1000, "tracking", "shortfall")
    sim.override(d, None, "not needed")
    assert needed(c, oid, "tsmc") == e
    assert needed(c, oid, "hynix") + needed(c, oid, "samsung") == e * 8


def test_failed_action_changes_nothing(tmp_path):
    sim, c, oid, e, _ = planned(tmp_path)
    n = c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    with pytest.raises(SimError):
        sim.shift_hbm(oid, "samsung", "hynix", e * 4 + 1, "tracking", "x")
    assert c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == n
    assert needed(c, oid, "samsung") == e * 4
