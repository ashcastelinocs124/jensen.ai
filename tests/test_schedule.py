from helpers import expected, first_order, make


def test_due_day_set_on_arrival(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    due, arr = c.execute("SELECT due_day, arrived_day FROM orders WHERE id=?", (oid,)).fetchone()
    assert due > arr + 14


def test_disruption_makes_order_late_once_per_week(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    sim.apply_plan(oid, e, 0, e * 8, "planning", "all samsung")
    c.execute("INSERT INTO disruptions(node, start_day, end_day) VALUES('samsung', ?, ?)",
              (sim.day, sim.day + 60))
    seen = []
    for _ in range(40):
        for t in sim.tick():
            if t["type"] == "attention" and "weeks late" in t["reasons"].get(oid, ""):
                seen.append(sim.weeks_late(oid))
    assert seen and seen == sorted(set(seen))      # each week level raised once
    assert sim.node_status()["samsung"]["state"] == "late"


def test_longer_disruption_never_projects_earlier(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    sim.apply_plan(oid, e, 0, e * 8, "planning", "all samsung")
    c.execute("INSERT INTO disruptions(node, start_day, end_day) VALUES('samsung', ?, ?)",
              (sim.day, sim.day + 10))
    short = sim.projected_day(oid)
    c.execute("UPDATE disruptions SET end_day=?", (sim.day + 50,))
    assert sim.projected_day(oid) > short


def test_shortfall_raises_attention(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    low = max(500, (e // 2 // 500) * 500)
    sim.apply_plan(oid, low, low * 4, low * 4, "planning", "half")
    c.execute("UPDATE customers SET bias=1.0")
    reasons = {}
    for _ in range(25):
        for t in sim.tick():
            if t["type"] == "attention":
                reasons.update(t["reasons"])
    assert "shortfall" in reasons[oid]


def test_one_attention_trigger_per_day(tmp_path):
    sim, c = make(tmp_path)
    for _ in range(120):
        ts = sim.tick()
        assert sum(t["type"] == "attention" for t in ts) <= 1


def test_finished_order_feeds_customer_history(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    cid = c.execute("SELECT customer_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    before = c.execute("SELECT COUNT(*) FROM history WHERE customer_id=?", (cid,)).fetchone()[0]
    sim.apply_plan(oid, e, e * 4, e * 4, "planning", "x")
    for _ in range(200):
        sim.tick()
    after = c.execute("SELECT COUNT(*) FROM history WHERE customer_id=?", (cid,)).fetchone()[0]
    assert after == before + 1
