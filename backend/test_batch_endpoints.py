from datetime import date
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base, get_session
from app.main import app
from app.models import Event


@pytest.fixture()
def client(tmp_path):
    """Create an isolated SQLite database and FastAPI TestClient for each test."""
    db_file = tmp_path / "test_overseer.db"
    test_engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    TestingSessionLocal = sessionmaker(bind=test_engine, expire_on_commit=False)
    Base.metadata.create_all(bind=test_engine)

    def override_get_session():
        with TestingSessionLocal() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session

    # Seed one normalized Event directly so posts can reference EVT-0412
    with TestingSessionLocal() as s:
        s.add(
            Event(
                id="EVT-0412",
                source="gdelt",
                source_id="GDELT-999412",
                event_date=date(2025, 3, 12),
                event_type="Protest",
                actor1="Protesters",
                actor2="Ministry of Transport",
                country="US",
                location="Central Square",
                raw={"seeded_for_test": True},
            )
        )
        s.commit()

    with TestClient(app) as c:
        yield c

    app.dependency_overrides.clear()
    test_engine.dispose()


def _bootstrap_scenario_run_and_personas(client: TestClient) -> tuple[int, int]:
    """Helper to create a scenario, start a run, and import PM personas."""
    sc_res = client.post(
        "/api/scenarios",
        json={
            "name": "Batch Write Verification Scenario",
            "countries": ["US"],
            "region": "Central Harbor Metro",
            "start_date": "2025-03-01",
            "end_date": "2025-03-30",
            "persona_count": 2,
            "posting_volume": 100,
            "random_seed": 4821,
        },
    )
    assert sc_res.status_code == 201, sc_res.text
    scenario_id = sc_res.json()["id"]

    run_res = client.post(f"/api/scenarios/{scenario_id}/runs")
    assert run_res.status_code == 201, run_res.text
    run_id = run_res.json()["id"]

    personas_payload = [
        {
            "id": "PER-0217",
            "synthetic": True,
            "profile": {
                "name": "Harbor Daily",
                "handle": "@harbordaily",
                "category": "media_org",
                "bio": "Regional news outlet covering the port, city hall and transit.",
            },
            "demographics": {
                "region": "Central Harbor",
                "language": "en",
                "audience": "general local readership",
            },
            "traits": {
                "stance": "neutral",
                "tone": "formal, headline style",
                "interests": ["transit", "port", "city_government"],
                "reacts_to_event_types": ["protest", "government_statement"],
            },
            "voice": "Writes short, factual updates in headline style.",
            "behavior_rules": ["Reposts journalists it follows when they report from the scene."],
            "activity": {
                "posts_per_day": {"min": 6, "max": 10},
                "action_probabilities": {"post": 0.30, "reply": 0.15, "repost": 0.10, "like": 0.25},
            },
            "network": {
                "follows_categories": ["journalist", "government"],
                "initial_following": 186,
                "initial_followers": 2340,
            },
        },
        {
            "id": "PER-0001",
            "synthetic": True,
            "profile": {
                "name": "Rosa Delmar",
                "handle": "@rosad_cs",
                "category": "local_resident",
                "bio": "Daily bus commuter.",
            },
        },
    ]
    imp_res = client.post(
        f"/api/personas/import?scenario_id={scenario_id}",
        json=personas_payload,
    )
    assert imp_res.status_code == 201, imp_res.text
    return scenario_id, run_id


def test_batch_injections_posts_and_actions_happy_path(client: TestClient):
    scenario_id, run_id = _bootstrap_scenario_run_and_personas(client)

    # 1. Batch insert trainer injections
    inj_res = client.post(
        f"/api/scenarios/{scenario_id}/injections/batch",
        json={
            "items": [
                {
                    "run_id": run_id,
                    "category": "campaign",
                    "narrative": "#FareFairness",
                    "text": "Official notice: Student and senior transit discounts remain active.",
                    "sim_time": "2025-03-12T12:00:00Z",
                },
                {
                    "run_id": run_id,
                    "category": "background",
                    "narrative": "#WeekendWeather",
                    "text": "Sunny skies expected along the harbor through Sunday.",
                    "sim_time": "2025-03-12T12:05:00Z",
                },
            ]
        },
    )
    assert inj_res.status_code == 201, inj_res.text
    assert inj_res.json() == {"inserted": 2, "scenario_id": scenario_id, "run_id": None}

    # 2. Batch insert posts (one traced to event_id, one traced to injection_id, one reply)
    posts_res = client.post(
        f"/api/runs/{run_id}/posts/batch",
        json={
            "items": [
                {
                    "id": "PST-000001",
                    "persona_id": "PER-0217",
                    "event_id": "EVT-0412",
                    "post_type": "post",
                    "category": "news",
                    "narrative": "#FareFairness",
                    "text": "Live: Protesters gather at Central Square over transit fare increase.",
                    "is_synthetic": True,
                    "sim_time": "2025-03-12T13:55:00Z",
                },
                {
                    "id": "PST-000002",
                    "persona_id": "PER-0001",
                    "event_id": "EVT-0412",
                    "parent_id": "PST-000001",
                    "post_type": "reply",
                    "category": "news",
                    "narrative": "#FareFairness",
                    "text": "Third day walking to work. Central Square is packed.",
                    "is_synthetic": True,
                    "sim_time": "2025-03-12T14:02:00Z",
                },
                {
                    "id": "PST-000003",
                    "persona_id": "PER-0217",
                    "injection_id": 1,
                    "post_type": "post",
                    "category": "campaign",
                    "narrative": "#FareFairness",
                    "text": "Transit authority confirms student and senior discounts remain unchanged.",
                    "is_synthetic": True,
                    "sim_time": "2025-03-12T14:15:00Z",
                },
            ]
        },
    )
    assert posts_res.status_code == 201, posts_res.text
    assert posts_res.json() == {"inserted": 3, "run_id": run_id, "scenario_id": None}

    # 3. Verify run coverage metrics automatically updated to 100% traced and complete
    run_check = client.get(f"/api/runs/{run_id}").json()
    assert run_check["posts_generated"] == 3
    assert run_check["traceability_pct"] == 100.0
    assert run_check["metadata_coverage_pct"] == 100.0
    assert run_check["status"] == "complete"

    # 4. Batch insert actions (like, repost, follow)
    actions_res = client.post(
        f"/api/runs/{run_id}/actions/batch",
        json={
            "items": [
                {
                    "persona_id": "PER-0001",
                    "action_type": "like",
                    "target_post_id": "PST-000001",
                    "sim_time": "2025-03-12T14:03:00Z",
                },
                {
                    "persona_id": "PER-0001",
                    "action_type": "repost",
                    "target_post_id": "PST-000001",
                    "sim_time": "2025-03-12T14:04:00Z",
                },
                {
                    "persona_id": "PER-0001",
                    "action_type": "follow",
                    "target_persona_id": "PER-0217",
                    "sim_time": "2025-03-12T14:05:00Z",
                },
            ]
        },
    )
    assert actions_res.status_code == 201, actions_res.text
    assert actions_res.json() == {"inserted": 3, "run_id": run_id, "scenario_id": None}

    # 5. Confirm GET /api/posts reflects engagement counts
    feed = client.get(f"/api/posts?run_id={run_id}").json()
    assert feed["total"] == 3
    pst1 = next(item for item in feed["items"] if item["id"] == "PST-000001")
    assert pst1["replies"] == 1
    assert pst1["reposts"] == 1
    assert pst1["likes"] == 1


def test_batch_posts_rejects_missing_event_and_injection_id(client: TestClient):
    """PM Acceptance Criterion: Reject any post without event_id or injection_id."""
    _, run_id = _bootstrap_scenario_run_and_personas(client)

    bad_batch = {
        "items": [
            {
                "id": "PST-VALID-01",
                "persona_id": "PER-0217",
                "event_id": "EVT-0412",
                "narrative": "#FareFairness",
                "text": "Valid post with event_id.",
                "sim_time": "2025-03-12T13:55:00Z",
            },
            {
                "id": "PST-UNTRACED-99",
                "persona_id": "PER-0001",
                "event_id": None,
                "injection_id": None,
                "narrative": "#FareFairness",
                "text": "Orphan post missing both event_id and injection_id.",
                "sim_time": "2025-03-12T14:00:00Z",
            },
        ]
    }

    res = client.post(f"/api/runs/{run_id}/posts/batch", json=bad_batch)
    assert res.status_code == 422
    assert "PST-UNTRACED-99" in res.text

    # Confirm the valid post in the rejected batch was NOT partially inserted
    feed = client.get(f"/api/posts?run_id={run_id}").json()
    assert feed["total"] == 0


def test_batch_posts_rejects_nonexistent_event_id(client: TestClient):
    """Reject batches referencing an event_id that does not exist in the events table."""
    _, run_id = _bootstrap_scenario_run_and_personas(client)

    res = client.post(
        f"/api/runs/{run_id}/posts/batch",
        json={
            "items": [
                {
                    "id": "PST-BAD-EVT",
                    "persona_id": "PER-0217",
                    "event_id": "EVT-DOES-NOT-EXIST",
                    "narrative": "#FareFairness",
                    "text": "Post pointing to missing event.",
                    "sim_time": "2025-03-12T13:55:00Z",
                }
            ]
        },
    )
    assert res.status_code == 400
    assert "EVT-DOES-NOT-EXIST" in res.text