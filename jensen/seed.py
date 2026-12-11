import base64
import pickle
import random

from . import db

# name, type, usual confirmed/forecast ratio, reliability, city, lat, lon. All invented.
CUSTOMERS = [
    ("Northwind Cloud", "direct", 1.00, 0.95, "Ashburn, United States", 39.04, -77.49),
    ("Helix Systems", "oem_odm", 1.05, 0.90, "Austin, United States", 30.27, -97.74),
    ("Cobalt AI Labs", "direct", 0.95, 0.90, "Dublin, Ireland", 53.35, -6.26),
    ("Arrowpoint Distribution", "distributor", 0.85, 0.80, "Singapore", 1.35, 103.82),
    ("Meridian Compute", "oem_odm", 0.90, 0.85, "Bengaluru, India", 12.97, 77.59),
    ("Zafir Data", "direct", 1.15, 0.90, "Riyadh, Saudi Arabia", 24.71, 46.68),
]


def dump_rng(rng: random.Random) -> str:
    return base64.b64encode(pickle.dumps(rng.getstate())).decode()


def load_rng(text: str) -> random.Random:
    rng = random.Random()
    rng.setstate(pickle.loads(base64.b64decode(text)))
    return rng


def seed(conn, seed: int) -> None:
    """Wipe everything and start a new run."""
    rng = random.Random(seed)
    conn.execute("BEGIN")
    try:
        _fill(conn, seed, rng)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _fill(conn, seed: int, rng: random.Random) -> None:
    for t in db.TABLES:
        conn.execute(f"DELETE FROM {t}")
    for name, typ, bias, rel, city, lat, lon in CUSTOMERS:
        cid = conn.execute(
            "INSERT INTO customers(name,type,bias,reliability,city,lat,lon) VALUES(?,?,?,?,?,?,?)",
            (name, typ, bias, rel, city, lat, lon)).lastrowid
        for _ in range(rng.randint(8, 12)):
            forecast = rng.randint(4, 40) * 500
            confirmed = max(500, round(forecast * bias * rng.uniform(0.93, 1.07) / 500) * 500)
            conn.execute("INSERT INTO history(customer_id,forecast,confirmed,on_time) VALUES(?,?,?,?)",
                         (cid, forecast, confirmed, int(rng.random() < rel)))
    for k, v in (("day", "0"), ("seed", str(seed)), ("rng_state", dump_rng(rng)),
                 ("paused", "0"), ("speed", "1")):
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?)", (k, v))
    for name in ("planning", "tracking"):
        conn.execute("INSERT INTO agent_state(name,paused,error) VALUES(?,0,NULL)", (name,))
