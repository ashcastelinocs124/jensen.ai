"""The simulation. Every change to the supply chain goes through this class, which checks it first."""
import json
from contextlib import contextmanager
from math import ceil

from . import config as cfg
from . import graph
from .seed import dump_rng, load_rng

DISRUPTABLE = ["tsmc", "hynix", "samsung", "shipping"]
NAMES = {"tsmc": "TSMC", "hynix": "SK hynix", "samsung": "Samsung"}


def _batches(n: int) -> str:
    return f"{n} batch" + ("" if n == 1 else "es")


class SimError(ValueError):
    """A rejected action. The message is shown to the agent or the user."""


class Sim:
    def __init__(self, conn):
        self.conn = conn
        self._day = int(self._meta("day"))
        self.rng = load_rng(self._meta("rng_state"))

    # ---------- small helpers ----------
    def _meta(self, key):
        return self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]

    def _set_meta(self, key, value):
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    @contextmanager
    def _tx(self):
        """One transaction: a SimError (or any error) leaves no partial change."""
        self.conn.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    @property
    def day(self) -> int:
        return self._day

    def _order(self, order_id):
        row = self.conn.execute(
            "SELECT o.*, c.name, c.type, c.lat, c.lon, c.bias FROM orders o "
            "JOIN customers c ON c.id=o.customer_id WHERE o.id=?", (order_id,)).fetchone()
        if row is None:
            raise SimError(f"There is no order {order_id}.")
        return row

    def _line(self, order_id, supplier):
        return self.conn.execute("SELECT * FROM lines WHERE order_id=? AND supplier=?",
                                 (order_id, supplier)).fetchone()

    def _started(self, order_id) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM batches WHERE order_id=?", (order_id,)).fetchone()[0]

    def _disruption_end(self, node, day=None):
        """End day of the disruption active on this node, or None."""
        day = self._day if day is None else day
        row = self.conn.execute("SELECT MAX(end_day) FROM disruptions WHERE node=? AND start_day<=? AND end_day>?",
                                (node, day, day)).fetchone()
        return row[0]

    def _event(self, order_id, node, text):
        self.conn.execute("INSERT INTO events(day,order_id,node,text) VALUES(?,?,?,?)",
                          (self._day, order_id, node, text))

    def _decide(self, actor, order_id, kind, payload, why, overrides_id=None) -> int:
        return self.conn.execute(
            "INSERT INTO decisions(day,actor,order_id,kind,payload,why,overrides_id) VALUES(?,?,?,?,?,?,?)",
            (self._day, actor, order_id, kind, json.dumps(payload), why, overrides_id)).lastrowid

    def _downstream_days(self, order) -> int:
        """Days from the end of packaging to delivery for this order's route."""
        clat, clon = order["lat"], order["lon"]
        if "assembly" in graph.ROUTES[order["type"]]:
            site = graph.assembly_site(clon)
            slat, slon = graph.site_latlon(site)
            return (self._transit_to_assembly(site) + cfg.LEAD["assembly"]
                    + graph.ship_days(slat, slon, clat, clon))
        return graph.ship_days(*graph.site_latlon("cowos"), clat, clon)

    @staticmethod
    def _transit_to_assembly(site) -> int:
        if site == "assembly_tw":
            return 0   # same island as packaging
        return graph.ship_days(*graph.site_latlon("cowos"), *graph.site_latlon(site))

    # ---------- the daily tick ----------
    def tick(self) -> list[dict]:
        triggers = []
        with self._tx():
            self._day += 1
            day = self._day
            c = self.conn

            # 1. a new order may arrive
            ongoing = c.execute("SELECT COUNT(*) FROM orders WHERE status!='finished'").fetchone()[0]
            if day % cfg.ARRIVAL_EVERY_DAYS == 1 and ongoing < cfg.MAX_ONGOING:
                ids = [r[0] for r in c.execute("SELECT id FROM customers ORDER BY id")]
                cid = self.rng.choice(ids)
                expected = self.rng.randint(2, 20) * 1000
                oid = c.execute("INSERT INTO orders(customer_id,arrived_day,expected,status) "
                                "VALUES(?,?,?,'queued')", (cid, day, expected)).lastrowid
                order = self._order(oid)
                due = (day + max(cfg.LEAD[s] for s in graph.SUPPLIERS) + ceil(expected / cfg.CAPACITY["tsmc"])
                       + cfg.LEAD["cowos"] + self._downstream_days(order) + cfg.BUFFER_DAYS)
                c.execute("UPDATE orders SET due_day=? WHERE id=?", (due, oid))
                self._event(oid, "planning", f"Order arrived from {order['name']}: {expected:,} GPUs expected.")
                triggers.append({"type": "new_order", "order_id": oid})

            # 2. disruptions may start
            for node in DISRUPTABLE:
                if self._disruption_end(node) is None and self.rng.random() < cfg.DISRUPTION_CHANCE:
                    length = self.rng.randint(*cfg.DISRUPTION_DAYS)
                    c.execute("INSERT INTO disruptions(node,start_day,end_day) VALUES(?,?,?)",
                              (node, day, day + length))
                    self._event(None, node, f"Disruption at {NAMES.get(node, node)} for {length} days.")

            # 3. suppliers deliver, oldest order first
            for s in graph.SUPPLIERS:
                if self._disruption_end(s) is not None:
                    continue
                left = cfg.CAPACITY[s]
                rows = c.execute(
                    "SELECT l.id, l.order_id, l.needed - l.delivered AS rem FROM lines l "
                    "JOIN orders o ON o.id=l.order_id WHERE l.supplier=? AND o.status='in_progress' "
                    "AND l.needed > l.delivered AND ? >= o.plan_day + ? ORDER BY o.id",
                    (s, day, cfg.LEAD[s])).fetchall()
                for r in rows:
                    if left <= 0:
                        break
                    n = min(left, r["rem"])
                    left -= n
                    c.execute("UPDATE lines SET delivered = delivered + ? WHERE id=?", (n, r["id"]))
                    if n == r["rem"]:
                        self._event(r["order_id"], s, f"{NAMES[s]} finished its deliveries.")

            # 4. packaging starts batches when dies and memory are both on hand
            left = cfg.CAPACITY["cowos"]
            for o in c.execute("SELECT id, planned FROM orders WHERE status='in_progress' ORDER BY id").fetchall():
                while left > 0 and self._can_start_batch(o["id"], o["planned"]):
                    c.execute("INSERT INTO batches(order_id,stage,ready_day,site) VALUES(?,?,?,?)",
                              (o["id"], "cowos", day + cfg.LEAD["cowos"], "cowos"))
                    self._event(o["id"], "cowos", "A batch of 500 GPUs entered packaging.")
                    left -= 1

            # 5. batches move on
            ship_blocked = self._disruption_end("shipping") is not None
            for b in c.execute("SELECT * FROM batches WHERE stage!='delivered' AND ready_day<=? ORDER BY id",
                               (day,)).fetchall():
                order = self._order(b["order_id"])
                clat, clon = order["lat"], order["lon"]
                if b["stage"] == "cowos" and "assembly" in graph.ROUTES[order["type"]]:
                    site = graph.assembly_site(clon)
                    transit = self._transit_to_assembly(site)
                    c.execute("UPDATE batches SET stage='assembly', site=?, from_site='cowos', depart_day=?, "
                              "ready_day=? WHERE id=?", (site, day, day + transit + cfg.LEAD["assembly"], b["id"]))
                    self._event(order["id"], "assembly", f"A batch left packaging for assembly in "
                                                         f"{cfg.SITES[site][0]}.")
                elif b["stage"] in ("cowos", "assembly"):
                    src = b["site"]
                    days = graph.ship_days(*graph.site_latlon(src), clat, clon)
                    c.execute("UPDATE batches SET stage='shipping', site='customer', from_site=?, depart_day=?, "
                              "ready_day=? WHERE id=?", (src, day, day + days, b["id"]))
                    self._event(order["id"], "shipping", f"A batch shipped to {order['name']}.")
                elif b["stage"] == "shipping" and not ship_blocked:
                    c.execute("UPDATE batches SET stage='delivered' WHERE id=?", (b["id"],))
                    self._event(order["id"], order["type"], f"A batch was delivered to {order['name']}.")

            # 6. customers confirm their final number
            attention, reasons = [], {}
            for o in c.execute("SELECT o.id, o.expected, o.planned, c.bias FROM orders o JOIN customers c "
                               "ON c.id=o.customer_id WHERE o.confirmed IS NULL AND o.arrived_day + ? <= ? "
                               "ORDER BY o.id", (cfg.CONFIRM_AFTER_DAYS, day)).fetchall():
                confirmed = max(cfg.BATCH, round(o["expected"] * o["bias"] * self.rng.uniform(0.95, 1.05)
                                                 / cfg.BATCH) * cfg.BATCH)
                c.execute("UPDATE orders SET confirmed=? WHERE id=?", (confirmed, o["id"]))
                self._event(o["id"], "planning", f"Customer confirmed {confirmed:,} GPUs.")
                if o["planned"] is not None and confirmed > o["planned"]:
                    attention.append(o["id"])
                    reasons[o["id"]] = f"shortfall {confirmed - o['planned']:,} GPUs: confirmed above plan"

            # 7. orders finish
            for o in c.execute("SELECT * FROM orders WHERE status='in_progress' AND confirmed IS NOT NULL").fetchall():
                done = c.execute("SELECT COUNT(*) FROM batches WHERE order_id=? AND stage='delivered'",
                                 (o["id"],)).fetchone()[0]
                if done * cfg.BATCH >= o["planned"]:
                    c.execute("UPDATE orders SET status='finished' WHERE id=?", (o["id"],))
                    c.execute("INSERT INTO history(customer_id,forecast,confirmed,on_time) VALUES(?,?,?,?)",
                              (o["customer_id"], o["expected"], o["confirmed"], int(day <= o["due_day"])))
                    self._event(o["id"], "planning", "Order finished.")

            # 8. which orders need the Tracking Agent today
            for o in c.execute("SELECT id, attended_weeks FROM orders WHERE status='in_progress' ORDER BY id").fetchall():
                weeks = self.weeks_late(o["id"])
                if weeks > o["attended_weeks"]:
                    c.execute("UPDATE orders SET attended_weeks=? WHERE id=?", (weeks, o["id"]))
                    why = f"{weeks} weeks late: {self._late_cause(o['id'])}"
                    if o["id"] in reasons:
                        reasons[o["id"]] += "; " + why
                    else:
                        attention.append(o["id"])
                        reasons[o["id"]] = why
            if attention:
                triggers.append({"type": "attention", "order_ids": attention, "reasons": reasons})

            self._set_meta("day", day)
            self._set_meta("rng_state", dump_rng(self.rng))
        return triggers

    def _can_start_batch(self, order_id, planned) -> bool:
        started = self._started(order_id)
        if (started + 1) * cfg.BATCH > planned:
            return False
        dies = self._line(order_id, "tsmc")["delivered"]
        hbm = sum(self._line(order_id, s)["delivered"] for s in graph.HBM)
        return (dies - started * cfg.BATCH >= cfg.BATCH
                and hbm - started * cfg.BATCH * cfg.HBM_PER_GPU >= cfg.BATCH * cfg.HBM_PER_GPU)

    # ---------- schedule ----------
    def _supplier_finish(self, order, supplier) -> int:
        line = self._line(order["id"], supplier)
        rem = line["needed"] - line["delivered"]
        if rem <= 0:
            return self._day
        start = max(self._day, order["plan_day"] + cfg.LEAD[supplier])
        end = self._disruption_end(supplier)
        if end is not None:
            start = max(start, end)
        return start + ceil(rem / cfg.CAPACITY[supplier])

    def projected_day(self, order_id: int) -> int:
        """Estimated day the last batch is delivered. Ignores other orders competing for capacity."""
        order = self._order(order_id)
        if order["status"] != "in_progress":
            return self._day
        down = self._downstream_days(order)
        last = self._day
        to_start = order["planned"] // cfg.BATCH - self._started(order_id)
        if to_start > 0:
            parts = max(self._supplier_finish(order, s) for s in graph.SUPPLIERS)
            last_start = max(parts, self._day + ceil(to_start / cfg.CAPACITY["cowos"]))
            last = last_start + cfg.LEAD["cowos"] + down
        for b in self.conn.execute("SELECT * FROM batches WHERE order_id=? AND stage!='delivered'", (order_id,)):
            if b["stage"] == "cowos":
                eta = b["ready_day"] + down
            elif b["stage"] == "assembly":
                site = b["site"]
                eta = b["ready_day"] + graph.ship_days(*graph.site_latlon(site), order["lat"], order["lon"])
            else:
                eta = b["ready_day"]
            last = max(last, eta)
        end = self._disruption_end("shipping")
        if end is not None:
            last = max(last, end)
        return last

    def weeks_late(self, order_id: int) -> int:
        order = self._order(order_id)
        late = self.projected_day(order_id) - order["due_day"]
        return 0 if late <= 0 else late // 7 + 1

    def _late_cause(self, order_id) -> str:
        order = self._order(order_id)
        blocked = [NAMES.get(n, n) for n in DISRUPTABLE if self._disruption_end(n) is not None
                   and (n == "shipping" or self._line(order_id, n)["needed"] > self._line(order_id, n)["delivered"])]
        if blocked:
            return ", ".join(n.lower() for n in blocked) + " disrupted"
        slow = max(graph.SUPPLIERS, key=lambda s: self._supplier_finish(order, s))
        return f"waiting on {NAMES[slow]}"

    def node_status(self) -> dict[str, dict]:
        c = self.conn
        out = {}
        queued = c.execute("SELECT COUNT(*) FROM orders WHERE status='queued'").fetchone()[0]
        ongoing = c.execute("SELECT COUNT(*) FROM orders WHERE status='in_progress'").fetchone()[0]
        out["planning"] = {"state": "waiting" if queued else "ok",
                           "text": f"{queued} waiting for a plan" if queued else f"{ongoing} orders planned"}
        for s in graph.SUPPLIERS:
            end = self._disruption_end(s)
            owed = c.execute("SELECT COALESCE(SUM(l.needed - l.delivered),0) FROM lines l JOIN orders o "
                             "ON o.id=l.order_id WHERE l.supplier=? AND o.status='in_progress'", (s,)).fetchone()[0]
            if end is not None:
                out[s] = {"state": "late", "text": f"Late until day {end}"}
            else:
                out[s] = {"state": "ok", "text": "On time" if owed else "On time, idle"}
        counts = {r[0]: r[1] for r in c.execute("SELECT stage, COUNT(*) FROM batches GROUP BY stage")}
        waiting = any(self._disruption_end(s) is not None for s in graph.SUPPLIERS) and any(
            not self._can_start_batch(o["id"], o["planned"]) and self._started(o["id"]) * cfg.BATCH < o["planned"]
            for o in c.execute("SELECT id, planned FROM orders WHERE status='in_progress'").fetchall())
        out["cowos"] = {"state": "waiting" if waiting else "ok",
                        "text": "Waiting on parts" if waiting else _batches(counts.get("cowos", 0))}
        out["assembly"] = {"state": "ok", "text": _batches(counts.get("assembly", 0))}
        end = self._disruption_end("shipping")
        n = counts.get("shipping", 0)
        out["shipping"] = ({"state": "late", "text": f"Late until day {end}"} if end is not None
                           else {"state": "ok", "text": f"{n} in transit"})
        for t in ("distributor", "oem_odm", "direct"):
            n = c.execute("SELECT COUNT(*) FROM orders o JOIN customers c ON c.id=o.customer_id "
                          "WHERE c.type=? AND o.status!='finished'", (t,)).fetchone()[0]
            out[t] = {"state": "ok", "text": f"{n} order" + ("" if n == 1 else "s")}
        return out

    # ---------- actions (agents and the user) ----------
    @staticmethod
    def _check_gpus(gpus, what="GPUs"):
        if not isinstance(gpus, int) or isinstance(gpus, bool) or gpus <= 0 or gpus % cfg.BATCH:
            raise SimError(f"{what} must be a positive multiple of {cfg.BATCH}. Got {gpus!r}.")

    @staticmethod
    def _check_range(gpus, base):
        lo, hi = cfg.PLAN_MIN_FACTOR * base, cfg.PLAN_MAX_FACTOR * base
        if not lo <= gpus <= hi:
            raise SimError(f"GPUs to build must be between {int(lo):,} and {int(hi):,} "
                           f"(0.5x to 2x the forecast of {base:,}). Got {gpus:,}.")

    @staticmethod
    def _check_split(gpus, hynix_stacks, samsung_stacks):
        for name, v in (("hynix_stacks", hynix_stacks), ("samsung_stacks", samsung_stacks)):
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise SimError(f"{name} must be a whole number, 0 or more. Got {v!r}.")
        want = gpus * cfg.HBM_PER_GPU
        if hynix_stacks + samsung_stacks != want:
            raise SimError(f"hynix_stacks + samsung_stacks must equal {want:,} "
                           f"({cfg.HBM_PER_GPU} stacks for each of {gpus:,} GPUs). "
                           f"Got {hynix_stacks + samsung_stacks:,}.")

    def apply_plan(self, order_id: int, gpus: int, hynix_stacks: int, samsung_stacks: int,
                   actor: str, why: str) -> int:
        with self._tx():
            order = self._order(order_id)
            if order["status"] != "queued":
                raise SimError(f"Order {order_id} already has a plan.")
            self._check_gpus(gpus, "GPUs to build")
            self._check_range(gpus, order["expected"])
            self._check_split(gpus, hynix_stacks, samsung_stacks)
            for s, n in (("tsmc", gpus), ("hynix", hynix_stacks), ("samsung", samsung_stacks)):
                self.conn.execute("INSERT INTO lines(order_id,supplier,needed) VALUES(?,?,?)", (order_id, s, n))
            self.conn.execute("UPDATE orders SET planned=?, status='in_progress', plan_day=? WHERE id=?",
                              (gpus, self._day, order_id))
            return self._decide(actor, order_id, "plan", {"gpus": gpus, "hynix_stacks": hynix_stacks,
                                                          "samsung_stacks": samsung_stacks}, why)

    def _in_progress(self, order_id):
        order = self._order(order_id)
        if order["status"] != "in_progress":
            raise SimError(f"Order {order_id} is {order['status']}, so it cannot be changed.")
        return order

    def _add_needed(self, order_id, supplier, n):
        self.conn.execute("UPDATE lines SET needed = needed + ? WHERE order_id=? AND supplier=?",
                          (n, order_id, supplier))

    def shift_hbm(self, order_id, from_supplier: str, to_supplier: str, stacks: int, actor: str, why: str) -> int:
        with self._tx():
            self._in_progress(order_id)
            if from_supplier not in graph.HBM or to_supplier not in graph.HBM or from_supplier == to_supplier:
                raise SimError("from_supplier and to_supplier must be 'hynix' and 'samsung', and must differ.")
            if not isinstance(stacks, int) or isinstance(stacks, bool) or stacks <= 0:
                raise SimError(f"stacks must be a positive whole number. Got {stacks!r}.")
            line = self._line(order_id, from_supplier)
            undelivered = line["needed"] - line["delivered"]
            if stacks > undelivered:
                raise SimError(f"{NAMES[from_supplier]} has only {undelivered:,} undelivered stacks on this "
                               f"order. You asked to move {stacks:,}.")
            self._add_needed(order_id, from_supplier, -stacks)
            self._add_needed(order_id, to_supplier, stacks)
            return self._decide(actor, order_id, "shift_hbm",
                                {"from": from_supplier, "to": to_supplier, "stacks": stacks}, why)

    def top_up(self, order_id, gpus: int, actor: str, why: str) -> int:
        with self._tx():
            order = self._in_progress(order_id)
            self._check_gpus(gpus, "Top-up GPUs")
            limit = int(cfg.PLAN_MAX_FACTOR * max(order["expected"], order["confirmed"] or 0))
            if order["planned"] + gpus > limit:
                raise SimError(f"That would plan {order['planned'] + gpus:,} GPUs. The limit for this order "
                               f"is {limit:,}.")
            hy, sa = (self._line(order_id, s)["needed"] for s in graph.HBM)
            stacks = gpus * cfg.HBM_PER_GPU
            hy_add = round(stacks * hy / (hy + sa)) if hy + sa else stacks // 2
            self._add_needed(order_id, "tsmc", gpus)
            self._add_needed(order_id, "hynix", hy_add)
            self._add_needed(order_id, "samsung", stacks - hy_add)
            self.conn.execute("UPDATE orders SET planned = planned + ? WHERE id=?", (gpus, order_id))
            return self._decide(actor, order_id, "top_up",
                                {"gpus": gpus, "hynix_stacks": hy_add, "samsung_stacks": stacks - hy_add}, why)

    def no_action(self, order_id, actor: str, why: str) -> int:
        with self._tx():
            self._order(order_id)
            return self._decide(actor, order_id, "no_action", {}, why)

    def log_rejected(self, order_id, actor: str, attempted: dict, reason: str) -> int:
        with self._tx():
            return self._decide(actor, order_id, "rejected", attempted, reason)

    # ---------- overrides ----------
    def _decision(self, decision_id):
        return self.conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()

    def _undelivered(self, order_id, supplier) -> int:
        line = self._line(order_id, supplier)
        return line["needed"] - line["delivered"]

    def _removable_gpus(self, order_id, gpus) -> int:
        """How many of a top-up's GPUs can still be taken back, in whole batches."""
        order = self._order(order_id)
        hbm = sum(self._undelivered(order_id, s) for s in graph.HBM) // cfg.HBM_PER_GPU
        floor = max(cfg.BATCH, ceil(cfg.PLAN_MIN_FACTOR * order["expected"] / cfg.BATCH) * cfg.BATCH)
        n = min(gpus, order["planned"] - self._started(order_id) * cfg.BATCH,
                order["planned"] - floor,          # never below the smallest plan allowed
                self._undelivered(order_id, "tsmc"), hbm)
        return max(0, n // cfg.BATCH * cfg.BATCH)

    def can_override(self, decision_id: int) -> bool:
        d = self._decision(decision_id)
        if d is None or d["actor"] == "human" or d["kind"] not in ("plan", "shift_hbm", "top_up"):
            return False
        if self.conn.execute("SELECT 1 FROM decisions WHERE overrides_id=?", (decision_id,)).fetchone():
            return False
        order = self._order(d["order_id"])
        if order["status"] != "in_progress":
            return False
        # A later plan override sets absolute amounts, so it has already absorbed this change.
        if d["kind"] != "plan" and self.conn.execute(
                "SELECT 1 FROM decisions WHERE order_id=? AND actor='human' AND kind='plan' AND id>?",
                (d["order_id"], decision_id)).fetchone():
            return False
        p = json.loads(d["payload"])
        if d["kind"] == "shift_hbm":
            return self._undelivered(order["id"], p["to"]) > 0
        if d["kind"] == "top_up":
            return self._removable_gpus(order["id"], p["gpus"]) > 0
        return any(self._undelivered(order["id"], s) > 0 for s in graph.SUPPLIERS)

    def override(self, decision_id: int, amount: int | None, why: str, hynix_stacks: int | None = None) -> int:
        with self._tx():
            if not isinstance(why, str) or not why.strip():
                raise SimError("Reason: enter why you are overriding this decision.")
            d = self._decision(decision_id)
            if d is None:
                raise SimError(f"There is no decision {decision_id}.")
            if not self.can_override(decision_id):
                raise SimError("This decision can no longer be overridden. Everything it set has been "
                               "delivered, or it was already overridden.")
            oid, p = d["order_id"], json.loads(d["payload"])
            if amount is not None and (not isinstance(amount, int) or isinstance(amount, bool) or amount < 0):
                raise SimError(f"Amount must be a whole number, 0 or more. Got {amount!r}.")

            if d["kind"] == "shift_hbm":
                movable = min(p["stacks"], self._undelivered(oid, p["to"]))
                back = movable if amount is None else p["stacks"] - amount
                if back < 0:
                    raise SimError(f"Amount must be between 0 and {p['stacks']:,} stacks.")
                if back > movable:
                    raise SimError(f"Only {movable:,} of the moved stacks are still undelivered, so the amount "
                                   f"must be at least {p['stacks'] - movable:,}.")
                self._add_needed(oid, p["to"], -back)
                self._add_needed(oid, p["from"], back)
                payload = {"from": p["from"], "to": p["to"], "stacks": p["stacks"] - back}

            elif d["kind"] == "top_up":
                removable = self._removable_gpus(oid, p["gpus"])
                if amount is None:
                    remove = removable
                else:
                    if amount % cfg.BATCH or amount > p["gpus"]:
                        raise SimError(f"Amount must be a multiple of {cfg.BATCH} between "
                                       f"{p['gpus'] - removable:,} and {p['gpus']:,} GPUs.")
                    remove = p["gpus"] - amount
                    if remove > removable:
                        raise SimError(f"Only {removable:,} GPUs of this top-up can still be removed, so the "
                                       f"amount must be at least {p['gpus'] - removable:,}.")
                stacks = remove * cfg.HBM_PER_GPU
                hy = min(self._undelivered(oid, "hynix"), round(stacks * p["hynix_stacks"]
                                                                / (p["gpus"] * cfg.HBM_PER_GPU)))
                sa = stacks - hy
                if sa > self._undelivered(oid, "samsung"):
                    hy += sa - self._undelivered(oid, "samsung")
                    sa = stacks - hy
                self._add_needed(oid, "tsmc", -remove)
                self._add_needed(oid, "hynix", -hy)
                self._add_needed(oid, "samsung", -sa)
                self.conn.execute("UPDATE orders SET planned = planned - ? WHERE id=?", (remove, oid))
                payload = {"gpus": p["gpus"] - remove}

            else:  # plan
                order = self._order(oid)
                gpus = order["planned"] if amount is None else amount
                if amount is None and hynix_stacks is None:
                    raise SimError("GPUs to build: enter the new amount, or change the SK hynix stacks.")
                self._check_gpus(gpus, "GPUs to build")
                self._check_range(gpus, order["expected"])
                floor = max(self._started(oid) * cfg.BATCH, self._line(oid, "tsmc")["delivered"])
                if gpus < floor:
                    raise SimError(f"GPUs to build must be at least {floor:,}, which is already delivered "
                                   f"or in production.")
                total = gpus * cfg.HBM_PER_GPU
                hy_now, sa_now = (self._line(oid, s)["needed"] for s in graph.HBM)
                if hynix_stacks is None:
                    hy = round(total * hy_now / (hy_now + sa_now)) if hy_now + sa_now else total // 2
                else:
                    hy = hynix_stacks
                if not isinstance(hy, int) or isinstance(hy, bool) or not 0 <= hy <= total:
                    raise SimError(f"SK hynix stacks must be between 0 and {total:,}.")
                sa = total - hy
                for s, v in (("hynix", hy), ("samsung", sa)):
                    got = self._line(oid, s)["delivered"]
                    if v < got:
                        raise SimError(f"{NAMES[s]} has already delivered {got:,} stacks, so its share "
                                       f"cannot be lower than that.")
                for s, v in (("tsmc", gpus), ("hynix", hy), ("samsung", sa)):
                    self.conn.execute("UPDATE lines SET needed=? WHERE order_id=? AND supplier=?", (v, oid, s))
                self.conn.execute("UPDATE orders SET planned=? WHERE id=?", (gpus, oid))
                payload = {"gpus": gpus, "hynix_stacks": hy, "samsung_stacks": sa}

            return self._decide("human", oid, d["kind"], payload, why.strip(), overrides_id=decision_id)
