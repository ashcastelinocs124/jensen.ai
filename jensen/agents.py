"""The Planning Agent and the Tracking Agent.

Each is a tool-use loop against the Claude API. The model can only act through tools that call
`Sim`, and `Sim` checks every action. When an agent fails it pauses with a visible error: nothing
here ever decides in the agent's place.
"""
import json
import os
from dataclasses import dataclass, field
from typing import Protocol

from . import config as cfg
from . import graph
from .sim import NAMES, Sim, SimError

MAX_TURNS = 12


@dataclass
class ToolCall:
    name: str
    args: dict
    id: str


@dataclass
class Turn:
    """One model turn: the assistant content to send back unchanged, and the tool calls in it."""
    content: list
    calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    def step(self, system: str, messages: list[dict], tools: list[dict]) -> Turn: ...


class FakeLLM:
    """For tests: plays back fixed turns. An item that is an Exception is raised instead."""

    def __init__(self, turns: list):
        self.turns = turns
        self.seen: list[list[dict]] = []     # messages passed to each successful step
        self.systems: list[str] = []

    def step(self, system, messages, tools) -> Turn:
        if not self.turns:
            raise RuntimeError("FakeLLM has no more turns")
        item = self.turns.pop(0)
        if isinstance(item, Exception):
            raise item
        self.seen.append([dict(m) for m in messages])
        self.systems.append(system)
        content = [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in item]
        return Turn(content=content or [{"type": "text", "text": "..."}], calls=list(item))


class ClaudeLLM:
    def __init__(self):
        import anthropic
        # Fail fast: the clock and every control wait while a call is in flight.
        self.client = anthropic.Anthropic(timeout=60.0, max_retries=1)

    def step(self, system, messages, tools) -> Turn:
        # Forced tool_choice is rejected by this model family, so the prompt asks for a tool call
        # and strict schemas keep the arguments valid. Thinking is always on; effort sets its depth.
        response = self.client.beta.messages.create(
            model=cfg.MODEL,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=[{**t, "strict": True} for t in tools],
            output_config={"effort": cfg.AGENT_EFFORT},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            raise RuntimeError(f"The model stopped early ({response.stop_reason}).")
        calls = [ToolCall(name=b.name, args=dict(b.input), id=b.id)
                 for b in response.content if b.type == "tool_use"]
        return Turn(content=response.content, calls=calls)   # full content: thinking blocks must go back


def make_llm() -> LLM | None:
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return None
    return ClaudeLLM()


# ---------- agent state ----------
def set_paused(conn, name: str, paused: bool, error: str | None = None) -> None:
    conn.execute("UPDATE agent_state SET paused=?, error=? WHERE name=?",
                 (int(paused), error if paused else None, name))


def get_state(conn) -> dict[str, dict]:
    return {r["name"]: {"paused": bool(r["paused"]), "error": r["error"]}
            for r in conn.execute("SELECT * FROM agent_state")}


# ---------- tools ----------
def _tool(name, description, props=None, required=None):
    props = props or {}
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props,
                             "required": list(props) if required is None else required,
                             "additionalProperties": False}}


INT, STR = {"type": "integer"}, {"type": "string"}
SUPPLIER = {"type": "string", "enum": graph.HBM}
WHY = {"type": "string", "description": "One or two plain sentences that cite the numbers you used."}

PLANNING_TOOLS = [
    _tool("get_customer_history", "Past orders of the customer who placed this order: forecast, confirmed "
          "amount, and whether they took delivery on time.", {"order_id": INT}),
    _tool("get_supplier_capacity", "Each supplier's daily capacity, lead time, what it still owes other "
          "orders, and whether it is disrupted."),
    _tool("get_orders_in_flight", "Every order already in progress, with its plan and due day."),
    _tool("submit_plan", "Submit the production plan for the order. This ends your work.",
          {"gpus": INT, "hynix_stacks": INT, "samsung_stacks": INT, "why": WHY}),
]
TRACKING_TOOLS = [
    _tool("get_order", "One order's record: amounts, due day, projected day, and each supplier's progress.",
          {"order_id": INT}),
    _tool("get_graph_status", "The status of every node in the supply chain, and active disruptions."),
    _tool("shift_hbm", "Move undelivered HBM stacks on an order from one memory supplier to the other.",
          {"order_id": INT, "from_supplier": SUPPLIER, "to_supplier": SUPPLIER, "stacks": INT, "why": WHY}),
    _tool("top_up", "Order extra GPUs for an order, with the dies and memory they need.",
          {"order_id": INT, "gpus": INT, "why": WHY}),
    _tool("no_action", "Record that you looked at an order and chose to do nothing.",
          {"order_id": INT, "why": WHY}),
]
ACTIONS = {"submit_plan", "shift_hbm", "top_up", "no_action"}


def _order_json(sim: Sim, order_id: int) -> dict:
    o = sim._order(order_id)
    lines = [{"supplier": l["supplier"], "needed": l["needed"], "delivered": l["delivered"]}
             for l in sim.conn.execute("SELECT * FROM lines WHERE order_id=?", (order_id,))]
    out = {k: o[k] for k in ("id", "name", "type", "status", "arrived_day", "due_day", "expected",
                             "confirmed", "planned")}
    out.update(today=sim.day, lines=lines)
    if o["status"] == "in_progress":
        out.update(projected_day=sim.projected_day(order_id), weeks_late=sim.weeks_late(order_id))
    return out


def _read(sim: Sim, name: str, args: dict):
    c = sim.conn
    if name == "get_customer_history":
        o = sim._order(args["order_id"])
        rows = c.execute("SELECT forecast, confirmed, on_time FROM history WHERE customer_id=? ORDER BY id",
                         (o["customer_id"],)).fetchall()
        return {"customer": o["name"], "type": o["type"], "this_order_forecast": o["expected"],
                "past_orders": [{"forecast": r["forecast"], "confirmed": r["confirmed"],
                                 "took_delivery_on_time": bool(r["on_time"])} for r in rows]}
    if name == "get_supplier_capacity":
        status = sim.node_status()
        out = {}
        for s in graph.SUPPLIERS:
            owed = c.execute("SELECT COALESCE(SUM(l.needed - l.delivered),0) FROM lines l JOIN orders o "
                             "ON o.id=l.order_id WHERE l.supplier=? AND o.status='in_progress'", (s,)).fetchone()[0]
            out[s] = {"name": NAMES[s], "per_day": cfg.CAPACITY[s], "lead_days": cfg.LEAD[s],
                      "still_owed_to_other_orders": owed, "status": status[s]["text"]}
        return out
    if name == "get_orders_in_flight":
        return [_order_json(sim, r[0]) for r in c.execute("SELECT id FROM orders WHERE status='in_progress'")]
    if name == "get_order":
        return _order_json(sim, args["order_id"])
    if name == "get_graph_status":
        return sim.node_status()
    raise SimError(f"There is no tool called {name}.")


def _recent_overrides(sim: Sim) -> str:
    rows = sim.conn.execute(
        "SELECT h.day, h.why, h.kind, h.payload, d.actor, d.payload AS was, c.name FROM decisions h "
        "JOIN decisions d ON d.id=h.overrides_id JOIN orders o ON o.id=h.order_id "
        "JOIN customers c ON c.id=o.customer_id WHERE h.actor='human' ORDER BY h.id DESC LIMIT 5").fetchall()
    if not rows:
        return "The user has not overridden any decision recently."
    lines = [f"- Day {r['day']}, {r['name']}: the {r['actor']} agent's {r['kind']} {r['was']} was changed "
             f"by the user to {r['payload']}. Their reason: {r['why']}" for r in rows]
    return ("The user recently overrode these decisions. Do not repeat a decision they undid unless the "
            "facts have changed:\n" + "\n".join(lines))


RULES = (f"Rules the simulation enforces: GPUs come in batches of {cfg.BATCH}. A plan must be between "
         f"{cfg.PLAN_MIN_FACTOR}x and {cfg.PLAN_MAX_FACTOR}x the customer's forecast. Each GPU needs 1 die from "
         f"TSMC and {cfg.HBM_PER_GPU} HBM stacks, split between SK hynix ('hynix') and Samsung ('samsung'). "
         "Every reply must be a tool call. All companies and numbers are part of a simulation.")


def _run(sim: Sim, llm: LLM, name: str, tools: list[dict], system: str, first: str, act, done,
         order_id: int | None = None) -> None:
    """The loop both agents share. `act(call)` performs an action; `done()` says when to stop."""
    system = f"{system}\n\n{RULES}\n\n{_recent_overrides(sim)}"
    messages = [{"role": "user", "content": first}]
    rejected: set = set()

    def pause(error):
        set_paused(sim.conn, name, True, error)

    for _ in range(MAX_TURNS):
        try:
            turn = llm.step(system, messages, tools)
        except Exception:
            try:
                turn = llm.step(system, messages, tools)   # one retry
            except Exception as e:
                return pause(f"The AI call failed twice: {e}")
        messages.append({"role": "assistant", "content": turn.content})
        if not turn.calls:
            messages.append({"role": "user", "content": "Reply with a tool call."})
            continue
        results, stop = [], None
        for call in turn.calls:
            is_error = False
            try:
                if call.name in ACTIONS:
                    text = act(call)
                else:
                    text = json.dumps(_read(sim, call.name, call.args))
            except (SimError, KeyError, TypeError) as e:
                is_error = True
                text = str(e) if isinstance(e, SimError) else f"Bad arguments for {call.name}: {e!r}"
                if call.name in ACTIONS:
                    oid = call.args.get("order_id") if isinstance(call.args.get("order_id"), int) else order_id
                    sim.log_rejected(oid, name, {"tool": call.name, **call.args}, text)
                    key = (call.name, oid)
                    if key in rejected:
                        stop = f"Two actions in a row were rejected. Last reason: {text}"
                    rejected.add(key)
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": is_error})
        if stop:
            return pause(stop)
        if done():
            return
        messages.append({"role": "user", "content": results})   # all results in one message
    pause("turn limit reached")


def run_planning(sim: Sim, llm: LLM, order_id: int) -> None:
    order = sim._order(order_id)
    state = {"done": False}

    def act(call):
        if call.name != "submit_plan":
            raise SimError("The Planning Agent can only submit a plan.")
        a = call.args
        sim.apply_plan(order_id, a["gpus"], a["hynix_stacks"], a["samsung_stacks"], "planning", a["why"])
        state["done"] = True
        return "Plan accepted."

    _run(sim, llm, "planning", PLANNING_TOOLS,
         "You are the Planning Agent for NVIDIA in a supply-chain simulation. When an order arrives you decide "
         "how many GPUs to build and how to split the memory between the two suppliers. Customers often "
         "confirm a different number than they forecast, so check their history. Check supplier capacity and "
         "the orders already in progress before you choose the split. Then call submit_plan.",
         f"Order {order_id} arrived on day {order['arrived_day']} from {order['name']} ({order['type']}). "
         f"They expect to need {order['expected']:,} GPUs. It is due on day {order['due_day']}. "
         f"Today is day {sim.day}. Plan it.",
         act, lambda: state["done"], order_id)


def run_tracking(sim: Sim, llm: LLM, order_ids: list[int], reasons: dict[int, str]) -> None:
    pending = set(order_ids)

    def act(call):
        a = call.args
        oid = a["order_id"]
        if oid not in order_ids:
            raise SimError(f"Order {oid} is not one of the orders you were asked about: {sorted(order_ids)}.")
        if oid not in pending:
            raise SimError(f"You already acted on order {oid}.")
        if call.name == "shift_hbm":
            sim.shift_hbm(oid, a["from_supplier"], a["to_supplier"], a["stacks"], "tracking", a["why"])
        elif call.name == "top_up":
            sim.top_up(oid, a["gpus"], "tracking", a["why"])
        elif call.name == "no_action":
            sim.no_action(oid, "tracking", a["why"])
        else:
            raise SimError("The Tracking Agent cannot submit a plan.")
        pending.discard(oid)
        return "Done."

    listing = "\n".join(f"- Order {o}: {reasons.get(o, 'needs attention')}" for o in order_ids)
    _run(sim, llm, "tracking", TRACKING_TOOLS,
         "You are the Tracking Agent for NVIDIA in a supply-chain simulation. You watch every ongoing order. "
         "When an order is late or short, look at it and at the supply chain, then take exactly one action "
         "per order: shift_hbm to move memory away from a slow supplier, top_up to cover a shortfall, or "
         "no_action when acting would not help. Doing nothing is right when the delay sits inside the buffer "
         "or the other supplier has no room.",
         f"Today is day {sim.day}. These orders need attention:\n{listing}\nAct on each one.",
         act, lambda: not pending)
