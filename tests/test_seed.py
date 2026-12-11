from jensen import db, seed


def test_seed_is_deterministic(tmp_path):
    a = db.connect(str(tmp_path / "a.db")); seed.seed(a, 7)
    b = db.connect(str(tmp_path / "b.db")); seed.seed(b, 7)
    q = "SELECT name, type, bias FROM customers ORDER BY id"
    assert [tuple(r) for r in a.execute(q)] == [tuple(r) for r in b.execute(q)]


def test_seed_shape(tmp_path):
    c = db.connect(str(tmp_path / "a.db")); seed.seed(c, 7)
    assert c.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 6
    types = {r[0] for r in c.execute("SELECT type FROM customers")}
    assert types == {"distributor", "oem_odm", "direct"}
    for (n,) in c.execute("SELECT COUNT(*) FROM history GROUP BY customer_id"):
        assert n >= 8
    assert c.execute("SELECT value FROM meta WHERE key='day'").fetchone()[0] == "0"
    lons = [r[0] for r in c.execute("SELECT lon FROM customers")]
    assert all(v is not None for v in lons)
    assert c.execute("SELECT COUNT(*) FROM customers WHERE lat IS NULL").fetchone()[0] == 0
    assert min(lons) < -30 and max(lons) > 0
