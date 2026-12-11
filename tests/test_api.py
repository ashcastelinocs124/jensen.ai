from fastapi.testclient import TestClient

from jensen.agents import FakeLLM, ToolCall
from jensen.app import create_app


def client(tmp_path, llm=None):
    app = create_app(str(tmp_path / "t.db"), llm, autostart=False)
    return TestClient(app), app


def test_no_key_starts_with_agents_paused_and_sim_runs(tmp_path):
    cl, app = client(tmp_path)
    s = cl.get("/api/state").json()
    assert s["agents"]["planning"]["paused"] and "ANTHROPIC_API_KEY" in s["agents"]["planning"]["error"]
    app.state.runner.step()
    s = cl.get("/api/state").json()
    assert s["day"] == 1 and s["orders"][0]["status"] == "queued"
    r = cl.post("/api/agents/planning", json={"paused": False})
    assert r.status_code == 409 and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_restart_resumes_same_run(tmp_path):
    cl, app = client(tmp_path)
    for _ in range(15):
        app.state.runner.step()
    before = cl.get("/api/state").json()
    cl2, _ = client(tmp_path)
    after = cl2.get("/api/state").json()
    assert after["day"] == 15 and after["orders"] == before["orders"]


def test_queued_order_is_planned_after_resume(tmp_path):
    turns = []  # filled once the forecast is known
    llm = FakeLLM(turns); cl, app = client(tmp_path, llm)
    cl.post("/api/agents/planning", json={"paused": True})
    app.state.runner.step()
    o = cl.get("/api/state").json()["orders"][0]; e = o["expected"]
    assert o["status"] == "queued"
    turns.append([ToolCall("submit_plan", {"gpus": e, "hynix_stacks": e * 4, "samsung_stacks": e * 4,
                                           "why": "ok"}, "1")])
    cl.post("/api/agents/planning", json={"paused": False})
    app.state.runner.step()
    s = cl.get("/api/state").json()
    assert s["orders"][0]["status"] == "in_progress"
    assert s["decisions"][0]["actor"] == "planning" and s["decisions"][0]["why"] == "ok"
    assert "GPUs" in s["decisions"][0]["text"]


def test_bad_requests(tmp_path):
    cl, app = client(tmp_path)
    assert cl.get("/api/orders/999").status_code == 404
    assert cl.post("/api/sim", json={"speed": 0}).status_code == 422
    assert cl.post("/api/sim", json={"speed": -1}).status_code == 422
    assert cl.post("/api/sim", json={"speed": 1000}).status_code == 422
    assert cl.post("/api/agents/nobody", json={"paused": True}).status_code == 404
    assert cl.post("/api/decisions/999/override", json={"amount": None, "why": "x"}).status_code == 404


def test_sim_controls(tmp_path):
    cl, app = client(tmp_path)
    assert cl.post("/api/sim", json={"paused": True, "speed": 5}).status_code == 200
    s = cl.get("/api/state").json()
    assert s["paused"] is True and s["speed"] == 5


def test_override_endpoint(tmp_path):
    cl, app = client(tmp_path)
    app.state.runner.step()
    sim = app.state.runner.sim
    e = cl.get("/api/state").json()["orders"][0]["expected"]
    d = sim.apply_plan(1, e, e * 4, e * 4, "planning", "x")
    r = cl.post(f"/api/decisions/{d}/override", json={"amount": e, "why": ""})
    assert r.status_code == 409 and "Reason" in r.json()["detail"]
    s = cl.get("/api/state").json()
    assert s["decisions"][0]["can_override"] is True
    r = cl.post(f"/api/decisions/{d}/override", json={"amount": e, "hynix_stacks": e * 8, "why": "all hynix"})
    assert r.status_code == 200
    s = cl.get("/api/state").json()
    assert s["decisions"][0]["actor"] == "human" and s["decisions"][1]["can_override"] is False


def test_order_detail(tmp_path):
    cl, app = client(tmp_path)
    app.state.runner.step()
    sim = app.state.runner.sim
    e = cl.get("/api/state").json()["orders"][0]["expected"]
    sim.apply_plan(1, e, e * 4, e * 4, "planning", "x")
    o = cl.get("/api/orders/1").json()
    assert {l["supplier"] for l in o["lines"]} == {"tsmc", "hynix", "samsung"}
    assert sum(p["current"] for p in o["path"]) == 1
    assert o["decisions"][0]["kind"] == "plan"


def test_state_has_places_and_shipments(tmp_path):
    cl, app = client(tmp_path); app.state.runner.step()
    s = cl.get("/api/state").json()
    kinds = {p["kind"] for p in s["places"]}
    assert kinds == {"site", "customer"}
    assert sum(p["kind"] == "site" for p in s["places"]) == 6
    assert all(-90 <= p["lat"] <= 90 and -180 <= p["lon"] <= 180 for p in s["places"])
    assert isinstance(s["shipments"], list)
    assert set(s["nodes"]) >= {"planning", "hynix", "samsung", "tsmc", "cowos", "assembly", "shipping"}


def test_shipments_appear_when_batches_move(tmp_path):
    cl, app = client(tmp_path)
    app.state.runner.step()
    sim = app.state.runner.sim
    e = cl.get("/api/state").json()["orders"][0]["expected"]
    sim.apply_plan(1, e, e * 4, e * 4, "planning", "x")
    ids = {p["id"] for p in cl.get("/api/state").json()["places"]}
    seen = False
    for _ in range(120):
        app.state.runner.step()
        for sh in cl.get("/api/state").json()["shipments"]:
            assert sh["from"] in ids and sh["to"] in ids
            seen = seen or sh["batches"] > 0
    assert seen


def test_reset(tmp_path):
    cl, app = client(tmp_path)
    for _ in range(12):
        app.state.runner.step()
    assert cl.post("/api/reset", json={}).status_code == 200
    s = cl.get("/api/state").json()
    assert s["day"] == 0 and s["orders"] == [] and s["paused"] is True
    assert s["agents"]["planning"]["paused"]      # still no key
