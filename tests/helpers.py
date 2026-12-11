from jensen import db, seed
from jensen.sim import Sim


def make(tmp_path):
    c = db.connect(str(tmp_path / "s.db")); seed.seed(c, 7)
    return Sim(c), c


def first_order(sim):
    while True:
        for t in sim.tick():
            if t["type"] == "new_order":
                return t["order_id"]


def expected(c, oid):
    return c.execute("SELECT expected FROM orders WHERE id=?", (oid,)).fetchone()[0]
