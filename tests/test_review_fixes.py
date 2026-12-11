"""Regression tests for the final review's findings."""
import pytest

from helpers import expected, first_order, make
from jensen import agents
from jensen.sim import SimError
from test_api import client


def test_plan_override_locks_earlier_top_up(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid); half = e // 2
    plan = sim.apply_plan(oid, half, half * 4, half * 4, "planning", "x")
    top = sim.top_up(oid, half, "tracking", "shortfall")
    sim.override(plan, half, "back to the original plan")       # absorbs the top-up
    assert sim.can_override(top) is False
    with pytest.raises(SimError):
        sim.override(top, None, "undo the top-up too")
    assert c.execute("SELECT planned FROM orders WHERE id=?", (oid,)).fetchone()[0] == half


def test_undoing_a_top_up_never_goes_below_the_plan_minimum(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid); half = e // 2
    sim.apply_plan(oid, half, half * 4, half * 4, "planning", "x")
    top = sim.top_up(oid, 500, "tracking", "shortfall")
    c.execute("UPDATE orders SET planned = planned - 500 WHERE id=?", (oid,))   # as if lowered elsewhere
    c.execute("UPDATE lines SET needed = needed - 500 WHERE order_id=? AND supplier='tsmc'", (oid,))
    assert sim.can_override(top) is False


def test_orders_report_current_hynix_share(tmp_path):
    cl, app = client(tmp_path); app.state.runner.step()
    sim = app.state.runner.sim
    e = cl.get("/api/state").json()["orders"][0]["expected"]
    sim.apply_plan(1, e, e * 4, e * 4, "planning", "x")
    sim.shift_hbm(1, "samsung", "hynix", 1000, "tracking", "late")
    assert cl.get("/api/state").json()["orders"][0]["hynix_needed"] == e * 4 + 1000
    assert cl.get("/api/orders/1").json()["hynix_needed"] == e * 4 + 1000


def test_clock_survives_a_failed_day_and_shows_the_error(tmp_path):
    cl, app = client(tmp_path)
    r = app.state.runner
    r.step()

    def boom():
        raise RuntimeError("disk on fire")
    r.sim.tick = boom
    r.run_once()                                  # must not raise
    s = cl.get("/api/state").json()
    assert s["paused"] is True and "disk on fire" in s["error"]
    assert s["day"] == 1
    cl.post("/api/sim", json={"paused": False})   # resuming clears the error and the clock works again
    r.run_once()
    s = cl.get("/api/state").json()
    assert s["error"] is None and s["day"] == 2


def test_pausing_an_agent_with_no_key_keeps_the_reason(tmp_path):
    cl, app = client(tmp_path)
    cl.post("/api/agents/planning", json={"paused": True})
    assert "ANTHROPIC_API_KEY" in cl.get("/api/state").json()["agents"]["planning"]["error"]


def test_claude_client_fails_fast(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    llm = agents.ClaudeLLM()                      # builds the client; makes no request
    assert llm.client.max_retries == 1
    assert float(getattr(llm.client.timeout, "read", llm.client.timeout)) <= 60
