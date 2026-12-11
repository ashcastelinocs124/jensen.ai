import pytest

from helpers import expected, first_order, make
from jensen import db, graph, seed
from jensen.sim import Sim, SimError


def test_first_order_arrives_day_1(tmp_path):
    sim, c = make(tmp_path)
    assert sim.tick() == [{"type": "new_order", "order_id": 1}]
    assert c.execute("SELECT status FROM orders WHERE id=1").fetchone()[0] == "queued"


def test_plan_rejects_bad_split(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    exp = expected(c, oid)
    with pytest.raises(SimError):
        sim.apply_plan(oid, exp, exp * 8, 1, "planning", "x")
    with pytest.raises(SimError):
        sim.apply_plan(oid, exp * 3, exp * 24, 0, "planning", "x")
    with pytest.raises(SimError):
        sim.apply_plan(oid, 0, 0, 0, "planning", "x")
    assert c.execute("SELECT COUNT(*) FROM lines").fetchone()[0] == 0


def test_planned_order_finishes_and_never_goes_negative(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    exp = expected(c, oid)
    sim.apply_plan(oid, exp, exp * 4, exp * 4, "planning", "even split")
    for _ in range(200):
        sim.tick()
        assert c.execute("SELECT MIN(needed - delivered) FROM lines").fetchone()[0] >= 0
    assert c.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0] == "finished"
    assert c.execute("SELECT COUNT(*) FROM batches WHERE order_id=? AND stage='delivered'",
                     (oid,)).fetchone()[0] == exp // 500


def test_oem_route_skips_assembly(tmp_path):
    sim, c = make(tmp_path)
    for _ in range(300):
        for t in sim.tick():
            if t["type"] == "new_order":
                e = expected(c, t["order_id"])
                sim.apply_plan(t["order_id"], e, e * 4, e * 4, "planning", "x")
    rows = c.execute("""SELECT c.type, e.node FROM events e JOIN orders o ON o.id=e.order_id
                        JOIN customers c ON c.id=o.customer_id""").fetchall()
    assert not any(t == "oem_odm" and n == "assembly" for t, n in rows)
    assert any(t == "oem_odm" and n == "shipping" for t, n in rows)
    assert any(t != "oem_odm" and n == "assembly" for t, n in rows)


def test_same_seed_same_run(tmp_path):
    def run(name):
        c = db.connect(str(tmp_path / name)); seed.seed(c, 7); s = Sim(c)
        for _ in range(60):
            s.tick()
        return [tuple(r) for r in c.execute("SELECT customer_id, expected FROM orders")]
    assert run("a.db") == run("b.db")


def test_restart_continues_same_random_sequence(tmp_path):
    a, ca = make(tmp_path)
    for _ in range(60):
        a.tick()
    c = db.connect(str(tmp_path / "r.db")); seed.seed(c, 7)
    s = Sim(c)
    for _ in range(25):
        s.tick()
    s = Sim(c)   # restart
    for _ in range(35):
        s.tick()
    q = "SELECT customer_id, expected FROM orders"
    assert [tuple(r) for r in c.execute(q)] == [tuple(r) for r in ca.execute(q)]


def test_ship_days_grow_with_distance():
    near = graph.ship_days(24.15, 120.67, 1.35, 103.8)    # Taichung to Singapore
    far = graph.ship_days(24.15, 120.67, 39.0, -77.5)     # Taichung to Virginia
    assert 3 < near < far


def test_assembly_site_by_region():
    assert graph.assembly_site(-97.7) == "assembly_mx"
    assert graph.assembly_site(103.8) == "assembly_tw"
