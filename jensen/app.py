"""The web app: JSON API, the run loop that drives the clock, and the static pages."""
import json
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import agents, db, graph, seed
from . import config as cfg
from .sim import NAMES, Sim, SimError

STATIC = Path(__file__).parent / "static"
NO_KEY = "No ANTHROPIC_API_KEY set. Agents are paused."
STAGE_NAMES = {"planning": "Planning", "tsmc": "TSMC fab", "hynix": "SK hynix", "samsung": "Samsung",
               "hbm": "HBM memory", "cowos": "CoWoS packaging", "assembly": "Assembly", "shipping": "Shipping",
               "distributor": "Distributor", "oem_odm": "OEM / ODM", "direct": "Direct buyer"}
TYPE_NAMES = {"distributor": "Distributor", "oem_odm": "OEM / ODM", "direct": "Direct buyer"}
SITE_ROLES = {"hynix": ("SK hynix", "HBM memory"), "samsung": ("Samsung", "HBM memory"),
              "tsmc": ("TSMC fab", "GPU dies"), "cowos": ("TSMC packaging", "CoWoS packaging"),
              "assembly_tw": ("Assembly, Taoyuan", "Board and server assembly"),
              "assembly_mx": ("Assembly, Guadalajara", "Board and server assembly")}


class Runner:
    def __init__(self, db_path: str, llm):
        self.db_path = db_path
        self.llm = llm
        self.conn = db.connect(db_path)
        if self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0:
            seed.seed(self.conn, cfg.DEFAULT_SEED)
        self.sim = Sim(self.conn)
        # ponytail: one global lock. Fine for one local user; reads use their own connection.
        self.lock = threading.Lock()
        self.busy: str | None = None      # which agent is thinking right now
        self._sync_key_state()

    def _sync_key_state(self):
        state = agents.get_state(self.conn)
        for name in ("planning", "tracking"):
            if self.llm is None:
                agents.set_paused(self.conn, name, True, NO_KEY)
            elif state[name]["error"] == NO_KEY:
                agents.set_paused(self.conn, name, False)

    def meta(self, key):
        return self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]

    def step(self) -> None:
        """One simulated day. The clock waits while an agent is thinking."""
        with self.lock:
            self._step()

    def _step(self) -> None:
        triggers = self.sim.tick()
        if self.llm is None:
            return
        if not agents.get_state(self.conn)["planning"]["paused"]:
            queued = [r[0] for r in self.conn.execute("SELECT id FROM orders WHERE status='queued' ORDER BY id")]
            for oid in queued:
                self.busy = "planning"
                try:
                    agents.run_planning(self.sim, self.llm, oid)
                finally:
                    self.busy = None
                if agents.get_state(self.conn)["planning"]["paused"]:
                    break
        for t in triggers:
            if t["type"] == "attention" and not agents.get_state(self.conn)["tracking"]["paused"]:
                self.busy = "tracking"
                try:
                    agents.run_tracking(self.sim, self.llm, t["order_ids"], t["reasons"])
                finally:
                    self.busy = None

    def run_once(self) -> float:
        """What the clock thread does each beat. Never raises: a failed day pauses the run and is shown."""
        with self.lock:
            try:
                if self.meta("paused") == "0":
                    self._step()
            except Exception as e:
                try:
                    self.conn.execute("ROLLBACK")
                except Exception:
                    pass                        # no transaction was open
                self.sim = Sim(self.conn)       # memory may be a day ahead of the database
                self.sim._set_meta("paused", 1)
                self.sim._set_meta("error", f"The simulation stopped on day {self.sim.day + 1}: {e}")
            try:
                return 1 / float(self.meta("speed"))
            except Exception:
                return 1.0

    def loop(self, stop: threading.Event):
        while not stop.is_set():
            stop.wait(self.run_once())


# ---------- building the JSON the pages read ----------
def decision_text(kind: str, p: dict, actor: str, customer: str | None) -> str:
    who = f" for {customer}" if customer else ""
    verb_changed = actor == "human"
    if kind == "plan":
        lead = "Changed the plan to" if verb_changed else "Planned"
        return (f"{lead} {p['gpus']:,} GPUs{who}: {p['hynix_stacks']:,} HBM stacks from SK hynix and "
                f"{p['samsung_stacks']:,} from Samsung.")
    if kind == "shift_hbm":
        if verb_changed:
            return (f"Changed the HBM move{who}: now {p['stacks']:,} stacks from {NAMES[p['from']]} "
                    f"to {NAMES[p['to']]}.")
        return f"Moved {p['stacks']:,} HBM stacks from {NAMES[p['from']]} to {NAMES[p['to']]}{who}."
    if kind == "top_up":
        lead = "Changed the top-up to" if verb_changed else "Ordered a top-up of"
        return f"{lead} {p['gpus']:,} GPUs{who}."
    if kind == "no_action":
        return f"Looked at the order{who} and took no action."
    tool = p.get("tool", "action")
    return f"Tried {tool}{who}, and the simulation rejected it."


def decisions_json(sim: Sim, where: str = "", args: tuple = (), limit: int = 30) -> list[dict]:
    rows = sim.conn.execute(
        "SELECT d.*, c.name AS customer FROM decisions d LEFT JOIN orders o ON o.id=d.order_id "
        f"LEFT JOIN customers c ON c.id=o.customer_id {where} ORDER BY d.id DESC LIMIT ?", (*args, limit)).fetchall()
    out = []
    for r in rows:
        p = json.loads(r["payload"])
        out.append({"id": r["id"], "day": r["day"], "actor": r["actor"], "order_id": r["order_id"],
                    "customer": r["customer"], "kind": r["kind"], "payload": p,
                    "text": decision_text(r["kind"], p, r["actor"], r["customer"]),
                    "why": r["why"], "can_override": sim.can_override(r["id"]),
                    "overrides_id": r["overrides_id"]})
    return out


def order_json(sim: Sim, o) -> dict:
    c = sim.conn
    oid = o["id"]
    lines = {l["supplier"]: l for l in c.execute("SELECT * FROM lines WHERE order_id=?", (oid,))}
    stages = {r[0]: r[1] for r in c.execute("SELECT stage, COUNT(*) FROM batches WHERE order_id=? GROUP BY stage",
                                            (oid,))}
    planned = o["planned"]
    weeks = sim.weeks_late(oid) if o["status"] == "in_progress" else 0
    if o["status"] == "queued":
        at, progress = "planning", 0
    elif o["status"] == "finished":
        at, progress = o["type"], 100
    else:
        need = sum(l["needed"] for l in lines.values()) or 1
        parts = sum(l["delivered"] for l in lines.values()) / need
        total = max(1, planned // cfg.BATCH)
        weight = {"cowos": 0.25, "assembly": 0.5, "shipping": 0.75, "delivered": 1.0}
        moved = sum(weight[s] * n for s, n in stages.items()) / total
        progress = round(100 * (0.4 * parts + 0.6 * moved))
        if lines["tsmc"]["delivered"] < lines["tsmc"]["needed"]:
            at = "tsmc"
        elif any(lines[s]["delivered"] < lines[s]["needed"] for s in graph.HBM):
            at = "hbm"
        else:
            at = next((s for s in ("cowos", "assembly", "shipping") if stages.get(s)), o["type"])
    confirmed = o["confirmed"]
    return {"id": oid, "customer": o["name"], "customer_id": o["customer_id"], "type": o["type"],
            "type_name": TYPE_NAMES[o["type"]], "expected": o["expected"], "confirmed": confirmed,
            "planned": planned, "hynix_needed": lines["hynix"]["needed"] if "hynix" in lines else None,
            "status": o["status"], "at": at, "at_name": STAGE_NAMES[at],
            "progress": progress, "weeks_late": weeks, "due_day": o["due_day"],
            "extra": max(0, planned - confirmed) if planned and confirmed else 0,
            "shortfall": max(0, confirmed - planned) if planned and confirmed else 0}


def orders_json(sim: Sim) -> list[dict]:
    rows = sim.conn.execute("SELECT id FROM orders WHERE status!='finished' ORDER BY id").fetchall()
    return [order_json(sim, sim._order(r[0])) for r in rows]


def order_state(o: dict) -> tuple[str, str]:
    if o["status"] == "queued":
        return "info", "Waiting for a plan"
    if o["weeks_late"]:
        w = o["weeks_late"]
        return "late", f"At risk, {w} week{'s' if w != 1 else ''} late"
    if o["shortfall"]:
        return "waiting", f"{o['shortfall']:,} GPUs short"
    if o["extra"]:
        return "waiting", f"{o['extra']:,} GPUs extra stock"
    return "ok", "On track"


def places_json(sim: Sim, orders: list[dict], nodes: dict) -> list[dict]:
    c = sim.conn
    out = []
    at_site = {r[0]: r[1] for r in c.execute("SELECT site, COUNT(*) FROM batches WHERE stage IN ('cowos','assembly') "
                                             "GROUP BY site")}
    for sid, (loc, lat, lon) in cfg.SITES.items():
        name, role = SITE_ROLES[sid]
        if sid.startswith("assembly"):
            n = at_site.get(sid, 0)
            status = {"state": "ok", "text": f"{n} batch" + ("" if n == 1 else "es")}
        else:
            status = nodes[sid]
        out.append({"id": sid, "name": name, "kind": "site", "role": role, "location": loc, "lat": lat,
                    "lon": lon, "state": status["state"], "text": status["text"], "order_id": None})
    newest = {}
    for o in orders:
        newest[o["customer_id"]] = o
    for r in c.execute("SELECT * FROM customers ORDER BY id"):
        o = newest.get(r["id"])
        state, text = order_state(o) if o else ("info", "No ongoing order")
        out.append({"id": f"customer-{r['id']}", "name": r["name"], "kind": "customer",
                    "role": "Customer, " + TYPE_NAMES[r["type"]].lower().replace("oem / odm", "OEM / ODM"),
                    "location": r["city"], "lat": r["lat"], "lon": r["lon"], "state": state, "text": text,
                    "order_id": o["id"] if o else None})
    return out


def shipments_json(sim: Sim) -> list[dict]:
    c = sim.conn
    day = sim.day
    moving: dict[tuple, int] = {}
    for b in c.execute("SELECT b.*, o.customer_id FROM batches b JOIN orders o ON o.id=b.order_id "
                       "WHERE b.stage IN ('assembly','shipping')"):
        if b["stage"] == "shipping":
            key = (b["from_site"], f"customer-{b['customer_id']}")
        elif b["site"] == "assembly_mx" and day < b["depart_day"] + sim._transit_to_assembly("assembly_mx"):
            key = ("cowos", "assembly_mx")
        else:
            continue
        moving[key] = moving.get(key, 0) + 1
    ship_late = sim._disruption_end("shipping") is not None
    out = [{"from": a, "to": b, "batches": n, "late": ship_late, "kind": "batches"} for (a, b), n in moving.items()]
    for s in graph.SUPPLIERS:
        owed = c.execute("SELECT COALESCE(SUM(l.needed - l.delivered),0) FROM lines l JOIN orders o ON "
                         "o.id=l.order_id WHERE l.supplier=? AND o.status='in_progress'", (s,)).fetchone()[0]
        if owed:
            out.append({"from": s, "to": "cowos", "batches": 0, "late": sim._disruption_end(s) is not None,
                        "kind": "parts"})
    return out


def path_json(sim: Sim, o: dict, lines: list[dict]) -> list[dict]:
    c = sim.conn
    stages = {r[0]: r[1] for r in c.execute("SELECT stage, COUNT(*) FROM batches WHERE order_id=? GROUP BY stage",
                                            (o["id"],))}
    total = (o["planned"] or 0) // cfg.BATCH
    by = {l["supplier"]: l for l in lines}

    def parts(suppliers):
        need = sum(by[s]["needed"] for s in suppliers)
        got = sum(by[s]["delivered"] for s in suppliers)
        late = [NAMES[s] for s in suppliers if by[s]["state"] == "late"]
        done = got >= need
        text = "Done" if done else (f"{', '.join(late)} late" if late else f"{got:,} of {need:,}")
        return done, text

    cow, asm, shp, dlv = (stages.get(k, 0) for k in ("cowos", "assembly", "shipping", "delivered"))
    started = cow + asm + shp + dlv
    steps = [("planning", o["status"] != "queued", "Planned" if o["status"] != "queued" else "Waiting for a plan")]
    if by:
        steps.append(("tsmc", *parts(["tsmc"])))
        steps.append(("hbm", *parts(graph.HBM)))
        upstream = started >= total and cow == 0
        steps.append(("cowos", upstream, f"{cow} in packaging, {started} of {total} batches started"))
        if "assembly" in graph.ROUTES[o["type"]]:
            upstream = upstream and asm == 0
            steps.append(("assembly", upstream, f"{asm} batches"))
        steps.append(("shipping", upstream and shp == 0, f"{shp} batches on the way"))
        steps.append((o["type"], o["status"] == "finished", f"{dlv} of {total} batches delivered"))
    out, found = [], False
    for node, done, text in steps:
        current = not found and not done
        found = found or current
        out.append({"node": node, "name": STAGE_NAMES[node], "text": text, "done": bool(done), "current": current})
    if not found:
        out[-1]["current"] = True
    return out


def state_json(runner: Runner) -> dict:
    sim = Sim(db.connect(runner.db_path, init=False))
    try:
        nodes = sim.node_status()
        orders = orders_json(sim)
        meta = {r["key"]: r["value"] for r in sim.conn.execute("SELECT * FROM meta")}
        return {"day": sim.day, "paused": meta["paused"] == "1", "speed": float(meta["speed"]),
                "busy": runner.busy, "has_key": runner.llm is not None, "error": meta.get("error") or None,
                "agents": agents.get_state(sim.conn), "nodes": nodes, "orders": orders,
                "decisions": decisions_json(sim), "places": places_json(sim, orders, nodes),
                "shipments": shipments_json(sim)}
    finally:
        sim.conn.close()


def order_detail_json(runner: Runner, order_id: int) -> dict:
    sim = Sim(db.connect(runner.db_path, init=False))
    try:
        try:
            row = sim._order(order_id)
        except SimError:
            raise HTTPException(404, f"There is no order {order_id}.")
        o = order_json(sim, row)
        lines = []
        for l in sim.conn.execute("SELECT * FROM lines WHERE order_id=? ORDER BY id", (order_id,)):
            done = l["delivered"] >= l["needed"]
            late = not done and sim._disruption_end(l["supplier"]) is not None
            lines.append({"supplier": l["supplier"], "name": NAMES[l["supplier"]],
                          "part": "GPU dies" if l["supplier"] == "tsmc" else "HBM memory",
                          "needed": l["needed"], "delivered": l["delivered"],
                          "state": "done" if done else ("late" if late else "ok")})
        state, text = order_state(o)
        meta = {r["key"]: r["value"] for r in sim.conn.execute("SELECT * FROM meta")}
        return {**o, "state": state, "state_text": text, "lines": lines, "path": path_json(sim, o, lines),
                "decisions": decisions_json(sim, "WHERE d.order_id=?", (order_id,), 50),
                "orders": orders_json(sim), "day": sim.day, "paused": meta["paused"] == "1",
                "speed": float(meta["speed"]), "busy": runner.busy, "error": meta.get("error") or None,
                "agents": agents.get_state(sim.conn)}
    finally:
        sim.conn.close()


# ---------- request bodies ----------
class SimBody(BaseModel):
    paused: bool | None = None
    speed: float | None = Field(default=None, ge=0.25, le=20)


class PauseBody(BaseModel):
    paused: bool


class OverrideBody(BaseModel):
    amount: int | None = None
    hynix_stacks: int | None = None
    why: str = ""


class ResetBody(BaseModel):
    seed: int = cfg.DEFAULT_SEED


def create_app(db_path: str, llm, autostart: bool = True) -> FastAPI:
    app = FastAPI(title="jensen.ai")
    runner = Runner(db_path, llm)
    app.state.runner = runner

    if autostart:
        stop = threading.Event()
        threading.Thread(target=runner.loop, args=(stop,), daemon=True).start()
        app.router.on_shutdown.append(stop.set)

    @app.get("/api/state")
    def get_state():
        return state_json(runner)

    @app.get("/api/orders/{order_id}")
    def get_order(order_id: int):
        return order_detail_json(runner, order_id)

    @app.post("/api/sim")
    def post_sim(body: SimBody):
        with runner.lock:
            if body.paused is not None:
                runner.sim._set_meta("paused", int(body.paused))
                if not body.paused:
                    runner.sim._set_meta("error", "")
            if body.speed is not None:
                runner.sim._set_meta("speed", body.speed)
        return {"ok": True}

    @app.post("/api/agents/{name}")
    def post_agent(name: str, body: PauseBody):
        if name not in ("planning", "tracking"):
            raise HTTPException(404, f"There is no agent called {name}.")
        if not body.paused and runner.llm is None:
            raise HTTPException(409, "Set ANTHROPIC_API_KEY and restart to run the agents.")
        if runner.llm is None:
            return {"ok": True}       # already paused for want of a key; keep that reason
        with runner.lock:
            agents.set_paused(runner.conn, name, body.paused)
        return {"ok": True}

    @app.post("/api/decisions/{decision_id}/override")
    def post_override(decision_id: int, body: OverrideBody):
        with runner.lock:
            if runner.sim._decision(decision_id) is None:
                raise HTTPException(404, f"There is no decision {decision_id}.")
            try:
                new_id = runner.sim.override(decision_id, body.amount, body.why, body.hynix_stacks)
            except SimError as e:
                raise HTTPException(409, str(e))
        return {"ok": True, "id": new_id}

    @app.post("/api/reset")
    def post_reset(body: ResetBody):
        with runner.lock:
            seed.seed(runner.conn, body.seed)
            runner.conn.execute("UPDATE meta SET value='1' WHERE key='paused'")
            runner.sim = Sim(runner.conn)
            runner._sync_key_state()
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/orders/{order_id}")
    def order_page(order_id: int):
        return FileResponse(STATIC / "order.html")

    app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")
    return app
