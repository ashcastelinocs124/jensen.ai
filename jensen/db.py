import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, name TEXT, type TEXT, bias REAL,
    reliability REAL, city TEXT, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, customer_id INTEGER, forecast INTEGER,
    confirmed INTEGER, on_time INTEGER);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, customer_id INTEGER, arrived_day INTEGER,
    due_day INTEGER, expected INTEGER, confirmed INTEGER, planned INTEGER, status TEXT,
    attended_weeks INTEGER DEFAULT 0, plan_day INTEGER);
CREATE TABLE IF NOT EXISTS lines(id INTEGER PRIMARY KEY, order_id INTEGER, supplier TEXT,
    needed INTEGER, delivered INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY, order_id INTEGER, stage TEXT,
    ready_day INTEGER, site TEXT, from_site TEXT, depart_day INTEGER);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, day INTEGER, order_id INTEGER, node TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, day INTEGER, actor TEXT, order_id INTEGER,
    kind TEXT, payload TEXT, why TEXT, overrides_id INTEGER);
CREATE TABLE IF NOT EXISTS disruptions(id INTEGER PRIMARY KEY, node TEXT, start_day INTEGER, end_day INTEGER);
CREATE TABLE IF NOT EXISTS agent_state(name TEXT PRIMARY KEY, paused INTEGER DEFAULT 0, error TEXT);
"""
TABLES = ["meta", "customers", "history", "orders", "lines", "batches", "events", "decisions",
          "disruptions", "agent_state"]


def connect(path: str, init: bool = True) -> sqlite3.Connection:
    # isolation_level=None: we manage transactions ourselves (see Sim._tx)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if init:
        conn.execute("PRAGMA journal_mode=WAL")   # page reads do not wait for the clock's writes
        conn.executescript(SCHEMA)
    return conn
