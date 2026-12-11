from helpers import expected, first_order, make
from jensen.agents import FakeLLM, ToolCall, get_state, make_llm, run_planning, run_tracking, set_paused


def TC(name, **args):
    return ToolCall(name=name, args=args, id=name)


def test_planning_reads_history_then_plans(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    llm = FakeLLM([[TC("get_customer_history", order_id=oid)],
                   [TC("submit_plan", gpus=e, hynix_stacks=e * 4, samsung_stacks=e * 4, why="took 100% before")]])
    run_planning(sim, llm, oid)
    row = c.execute("SELECT actor, kind, why FROM decisions WHERE order_id=?", (oid,)).fetchone()
    assert tuple(row) == ("planning", "plan", "took 100% before")
    assert c.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0] == "in_progress"
    # the history the model asked for was sent back to it as a tool result
    result = llm.seen[1][-1]["content"][0]
    assert result["type"] == "tool_result" and "forecast" in result["content"]


def test_bad_plan_retries_once_then_pauses(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    bad = [TC("submit_plan", gpus=500, hynix_stacks=1, samsung_stacks=1, why="x")]
    run_planning(sim, FakeLLM([bad, bad]), oid)
    st = get_state(c)["planning"]
    assert st["paused"] and st["error"]
    assert c.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0] == "queued"
    assert c.execute("SELECT COUNT(*) FROM decisions WHERE kind='rejected'").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM decisions WHERE kind='plan'").fetchone()[0] == 0


def test_rejected_plan_error_goes_back_to_the_model(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    bad = [TC("submit_plan", gpus=e, hynix_stacks=1, samsung_stacks=1, why="x")]
    ok = [TC("submit_plan", gpus=e, hynix_stacks=e * 4, samsung_stacks=e * 4, why="fixed")]
    llm = FakeLLM([bad, ok])
    run_planning(sim, llm, oid)
    result = llm.seen[1][-1]["content"][0]
    assert result["is_error"] is True and "must equal" in result["content"]
    assert not get_state(c)["planning"]["paused"]
    assert c.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0] == "in_progress"


def test_failed_call_retries_once_then_pauses(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    run_planning(sim, FakeLLM([RuntimeError("rate limit"), RuntimeError("rate limit")]), oid)
    assert "rate limit" in get_state(c)["planning"]["error"]
    assert c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0


def test_failed_call_recovers_on_retry(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    ok = [TC("submit_plan", gpus=e, hynix_stacks=e * 4, samsung_stacks=e * 4, why="ok")]
    run_planning(sim, FakeLLM([RuntimeError("blip"), ok]), oid)
    assert not get_state(c)["planning"]["paused"]


def test_tracking_acts_on_each_order(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    sim.apply_plan(oid, e, e * 4, e * 4, "planning", "x")
    llm = FakeLLM([[TC("get_graph_status")],
                   [TC("shift_hbm", order_id=oid, from_supplier="samsung", to_supplier="hynix", stacks=500,
                       why="samsung late")]])
    run_tracking(sim, llm, [oid], {oid: "1 weeks late: samsung disrupted"})
    assert c.execute("SELECT kind FROM decisions WHERE actor='tracking'").fetchone()[0] == "shift_hbm"
    assert "1 weeks late" in llm.seen[0][0]["content"]


def test_tracking_cannot_touch_orders_it_was_not_given(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    sim.apply_plan(oid, e, e * 4, e * 4, "planning", "x")
    other = [TC("no_action", order_id=999, why="x")]
    run_tracking(sim, FakeLLM([other, other]), [oid], {oid: "late"})
    assert get_state(c)["tracking"]["paused"]
    assert c.execute("SELECT COUNT(*) FROM decisions WHERE kind='no_action'").fetchone()[0] == 0


def test_turn_limit_pauses(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    run_planning(sim, FakeLLM([[TC("get_supplier_capacity")]] * 20), oid)
    assert get_state(c)["planning"]["error"] == "turn limit reached"


def test_model_that_calls_no_tool_is_nudged_then_limited(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    llm = FakeLLM([[]] * 20)
    run_planning(sim, llm, oid)
    assert get_state(c)["planning"]["error"] == "turn limit reached"
    assert "tool" in llm.seen[1][-1]["content"]


def test_unknown_tool_is_reported_to_the_model(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    ok = [TC("submit_plan", gpus=e, hynix_stacks=e * 4, samsung_stacks=e * 4, why="ok")]
    llm = FakeLLM([[TC("drop_database")], ok])
    run_planning(sim, llm, oid)
    assert llm.seen[1][-1]["content"][0]["is_error"] is True
    assert c.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0] == "in_progress"


def test_recent_overrides_are_shown_to_the_agent(tmp_path):
    sim, c = make(tmp_path); oid = first_order(sim)
    e = expected(c, oid)
    sim.apply_plan(oid, e, e * 4, e * 4, "planning", "x")
    d = sim.shift_hbm(oid, "samsung", "hynix", 1000, "tracking", "late")
    sim.override(d, None, "Samsung called, stacks ship Monday")
    llm = FakeLLM([[TC("no_action", order_id=oid, why="user undid the move")]])
    run_tracking(sim, llm, [oid], {oid: "late"})
    assert "Samsung called, stacks ship Monday" in llm.systems[0]


def test_set_paused_and_resume_clears_error(tmp_path):
    sim, c = make(tmp_path)
    set_paused(c, "tracking", True, "boom")
    assert get_state(c)["tracking"] == {"paused": True, "error": "boom"}
    set_paused(c, "tracking", False)
    assert get_state(c)["tracking"] == {"paused": False, "error": None}


def test_make_llm_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert make_llm() is None
