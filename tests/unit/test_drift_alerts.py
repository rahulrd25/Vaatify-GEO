import pytest
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

from src.geo_tracker.storage.models import Base, PromptModel, RunModel, DriftAlertModel, BrandProfileModel, SubscriptionModel
from src.geo_tracker.storage.repository import Repository
from src.geo_tracker.runner import run_pipeline
from src.geo_tracker.connectors.base import BaseConnector, NormalizedResponse
from src.geo_tracker.classification.base import BaseClassifier, ClassificationResult
from src.geo_tracker.config import CompetitorsFileConfig, BrandConfig
from src.geo_tracker.api.app import create_app
from src.geo_tracker.storage.session import get_db_session

class MockConnector(BaseConnector):
    def __init__(self, raw_text: str = "Brand Acme is great."):
        self.raw_text = raw_text

    def fetch(self, prompt_text: str) -> NormalizedResponse:
        return NormalizedResponse(
            engine="mock_engine",
            prompt=prompt_text,
            raw_response_text=self.raw_text,
            citations=[]
        )

class MockClassifier(BaseClassifier):
    def __init__(self, brand_cited: bool):
        self.brand_cited = brand_cited

    def classify(self, response: NormalizedResponse, brand_config: BrandConfig, competitors_config: CompetitorsFileConfig) -> ClassificationResult:
        return ClassificationResult(
            brand_mentioned=True,
            brand_cited=self.brand_cited,
            citation_url="https://acme.com" if self.brand_cited else None,
            competitors_mentioned=[],
            competitors_cited=[],
            prominence_score=1.0 if self.brand_cited else 0.0
        )

@pytest.fixture
def db_session(tmp_path):
    test_db_url = f"sqlite:///{tmp_path}/test_drift.db"
    engine = create_engine(test_db_url, echo=False, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    yield session
    session.close()

@pytest.fixture
def client(tmp_path):
    test_db_url = f"sqlite:///{tmp_path}/test_drift_api.db"
    engine = create_engine(test_db_url, echo=False, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    app = create_app()

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db_session] = override_get_db
    return TestClient(app), TestingSession

def test_repository_save_drift_alert(db_session):
    repo = Repository(db_session)
    prompt = repo.add_prompt("p_1", "Acme", "Best crm software")

    alert = repo.save_drift_alert(
        prompt_id=prompt.id,
        engine="chatgpt",
        alert_type="gained_citation",
        previous_status=False,
        new_status=True,
        status="unread"
    )

    assert alert.id.startswith("alt_")
    assert alert.prompt_id == "p_1"
    assert alert.engine == "chatgpt"
    assert alert.alert_type == "gained_citation"
    assert alert.previous_status is False
    assert alert.new_status is True
    assert alert.status == "unread"

def test_pipeline_drift_alert_generation(db_session):
    repo = Repository(db_session)
    prompt = repo.add_prompt("p_drift_test", "Acme", "Top workflow tools")
    comp_cfg = CompetitorsFileConfig(brand=BrandConfig(name="Acme", domain="acme.com"), competitors=[])

    connector = MockConnector()

    # 1. First run: brand_cited=False. (First run should NOT trigger a drift alert)
    classifier_false = MockClassifier(brand_cited=False)
    runs_1 = run_pipeline(
        connectors={"mock_engine": connector},
        classifier=classifier_false,
        db_session=db_session,
        competitors_config=comp_cfg
    )
    assert len(runs_1) == 1
    assert runs_1[0].brand_cited is False
    alerts = db_session.query(DriftAlertModel).all()
    assert len(alerts) == 0

    # 2. Second run: still brand_cited=False. (No change -> no alert)
    runs_2 = run_pipeline(
        connectors={"mock_engine": connector},
        classifier=classifier_false,
        db_session=db_session,
        competitors_config=comp_cfg
    )
    assert len(runs_2) == 1
    alerts = db_session.query(DriftAlertModel).all()
    assert len(alerts) == 0

    # 3. Third run: brand_cited flips from False -> True (Gained citation alert!)
    classifier_true = MockClassifier(brand_cited=True)
    runs_3 = run_pipeline(
        connectors={"mock_engine": connector},
        classifier=classifier_true,
        db_session=db_session,
        competitors_config=comp_cfg
    )
    assert len(runs_3) == 1
    assert runs_3[0].brand_cited is True

    alerts = db_session.query(DriftAlertModel).all()
    assert len(alerts) == 1
    assert alerts[0].alert_type == "gained_citation"
    assert alerts[0].previous_status is False
    assert alerts[0].new_status is True
    assert alerts[0].engine == "mock_engine"

    # 4. Fourth run: brand_cited flips from True -> False (Lost citation alert!)
    runs_4 = run_pipeline(
        connectors={"mock_engine": connector},
        classifier=classifier_false,
        db_session=db_session,
        competitors_config=comp_cfg
    )
    assert len(runs_4) == 1
    assert runs_4[0].brand_cited is False

    alerts = db_session.query(DriftAlertModel).order_by(DriftAlertModel.triggered_at.asc()).all()
    assert len(alerts) == 2
    assert alerts[1].alert_type == "lost_citation"
    assert alerts[1].previous_status is True
    assert alerts[1].new_status is False

def test_api_list_and_update_alerts(client):
    test_client, session_factory = client
    with session_factory() as s:
        # Seed Tenant A
        brand_a = BrandProfileModel(id="brand_a", user_id="usr_a", name="Brand A", domain="a.com", onboarding_completed=True)
        s.add(brand_a)
        prompt_a = PromptModel(id="p_a", user_id="usr_a", brand_id="brand_a", brand="Brand A", prompt_text="Query A", active=True)
        s.add(prompt_a)
        alert_a = DriftAlertModel(
            id="alt_a_1",
            prompt_id="p_a",
            engine="perplexity",
            alert_type="gained_citation",
            previous_status=False,
            new_status=True,
            status="unread",
            triggered_at=datetime.now(timezone.utc)
        )
        s.add(alert_a)

        # Seed Tenant B
        brand_b = BrandProfileModel(id="brand_b", user_id="usr_b", name="Brand B", domain="b.com", onboarding_completed=True)
        s.add(brand_b)
        prompt_b = PromptModel(id="p_b", user_id="usr_b", brand_id="brand_b", brand="Brand B", prompt_text="Query B", active=True)
        s.add(prompt_b)
        alert_b = DriftAlertModel(
            id="alt_b_1",
            prompt_id="p_b",
            engine="claude",
            alert_type="lost_citation",
            previous_status=True,
            new_status=False,
            status="unread",
            triggered_at=datetime.now(timezone.utc)
        )
        s.add(alert_b)
        s.commit()

    # 1. Tenant A lists alerts: should see only alert_a_1
    res_a = test_client.get("/api/v1/alerts?user_id=usr_a")
    assert res_a.status_code == 200
    data_a = res_a.json()
    assert len(data_a) == 1
    assert data_a[0]["id"] == "alt_a_1"
    assert data_a[0]["engine"] == "perplexity"
    assert data_a[0]["alert_type"] == "gained_citation"

    # 2. Tenant B lists alerts: should see only alert_b_1
    res_b = test_client.get("/api/v1/alerts?user_id=usr_b")
    assert res_b.status_code == 200
    data_b = res_b.json()
    assert len(data_b) == 1
    assert data_b[0]["id"] == "alt_b_1"
    assert data_b[0]["engine"] == "claude"

    # 3. Tenant A updates status of alert_a_1 to "acknowledged"
    patch_res = test_client.patch("/api/v1/alerts/alt_a_1?user_id=usr_a", json={"status": "acknowledged"})
    assert patch_res.status_code == 200
    assert patch_res.json()["status"] == "acknowledged"

    # Verify status changed in DB
    with session_factory() as s:
        refreshed = s.query(DriftAlertModel).filter(DriftAlertModel.id == "alt_a_1").first()
        assert refreshed.status == "acknowledged"

    # 4. Multi-tenant isolation: Tenant A tries to update Tenant B's alert -> 403 Forbidden
    cross_res = test_client.patch("/api/v1/alerts/alt_b_1?user_id=usr_a", json={"status": "dismissed"})
    assert cross_res.status_code == 403

    # 5. Non-existent alert returns 404
    not_found_res = test_client.patch("/api/v1/alerts/alt_non_existent?user_id=usr_a", json={"status": "acknowledged"})
    assert not_found_res.status_code == 404

def test_onboarding_triggers_background_scan(client, monkeypatch):
    test_client, session_factory = client
    pipeline_called = []

    def mock_run_pipeline_task(mode="api", user_id=None):
        pipeline_called.append({"mode": mode, "user_id": user_id})

    from src.geo_tracker.api.routers import onboarding
    monkeypatch.setattr(onboarding, "run_pipeline_task", mock_run_pipeline_task)

    payload = {
        "user_id": "usr_new_onboard",
        "brand_name": "NewCo AI",
        "brand_domain": "newco.ai",
        "industry": "Artificial Intelligence",
        "competitors": [{"name": "CompX", "domain": "compx.ai"}],
        "prompts": ["Best AI platform for analytics"]
    }

    res = test_client.post("/api/v1/onboarding/complete", json=payload)
    assert res.status_code == 200
    assert res.json()["status"] == "completed"

    # Verify background task was executed
    assert len(pipeline_called) == 1
    assert pipeline_called[0]["mode"] == "api"
    assert pipeline_called[0]["user_id"] == "usr_new_onboard"

