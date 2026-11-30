import pytest
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

from src.geo_tracker.storage.models import (
    Base, PromptModel, RunModel, AgentRecommendationModel, BrandProfileModel, SubscriptionModel
)
from src.geo_tracker.agent.gap_analyzer import (
    generate_scenario_recommendation,
    analyze_run_gaps
)
from src.geo_tracker.runner import run_pipeline
from src.geo_tracker.connectors.base import BaseConnector, NormalizedResponse
from src.geo_tracker.classification.base import BaseClassifier, ClassificationResult
from src.geo_tracker.config import CompetitorsFileConfig, BrandConfig, CompetitorConfig
from src.geo_tracker.api.app import create_app
from src.geo_tracker.storage.session import get_db_session


class GapMockConnector(BaseConnector):
    def fetch(self, prompt_text: str) -> NormalizedResponse:
        return NormalizedResponse(
            engine="perplexity",
            prompt=prompt_text,
            raw_response_text="HubSpot is the top CRM for startups.",
            citations=[]
        )


class GapMockClassifier(BaseClassifier):
    def __init__(self, brand_cited: bool, brand_mentioned: bool, competitors_cited: list, position_rank: int = 1):
        self.brand_cited = brand_cited
        self.brand_mentioned = brand_mentioned
        self.competitors_cited = competitors_cited
        self.position_rank = position_rank

    def classify(self, response: NormalizedResponse, brand_config: BrandConfig, competitors_config: CompetitorsFileConfig) -> ClassificationResult:
        return ClassificationResult(
            brand_mentioned=self.brand_mentioned,
            brand_cited=self.brand_cited,
            citation_url="https://acme.com" if self.brand_cited else None,
            competitors_mentioned=[c["name"] for c in self.competitors_cited],
            competitors_cited=self.competitors_cited,
            position_rank=self.position_rank,
            prominence_score=1.0 if self.brand_cited else 0.0
        )


@pytest.fixture
def db_session(tmp_path):
    test_db_url = f"sqlite:///{tmp_path}/test_gap.db"
    engine = create_engine(test_db_url, echo=False, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    yield session
    session.close()


@pytest.fixture
def client(tmp_path):
    test_db_url = f"sqlite:///{tmp_path}/test_gap_api.db"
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


def test_scenario_recommendation_generators():
    # 1. Content Gap
    r1 = generate_scenario_recommendation(
        scenario="content_gap",
        prompt_text="Best CRM",
        brand_name="Acme",
        brand_domain="acme.com",
        engine="perplexity",
        competitors_cited=[{"name": "HubSpot"}]
    )
    assert r1.recommendation_type == "content_gap"
    assert "HubSpot" in r1.title
    assert r1.priority == "high"
    assert "acme.com/vs/hubspot" in r1.suggestion_text

    # 2. Attribution Gap
    r2 = generate_scenario_recommendation(
        scenario="attribution_gap",
        prompt_text="Top Sales Tool",
        brand_name="Acme",
        brand_domain="acme.com",
        engine="chatgpt",
        competitors_cited=[]
    )
    assert r2.recommendation_type == "attribution_gap"
    assert "Convert Brand Mention" in r2.title
    assert "schema.org" in r2.suggestion_text

    # 3. Rank Decay
    r3 = generate_scenario_recommendation(
        scenario="rank_decay",
        prompt_text="Fast B2B Tool",
        brand_name="Acme",
        brand_domain="acme.com",
        engine="claude",
        competitors_cited=[],
        position_rank=5
    )
    assert r3.recommendation_type == "rank_decay"
    assert "#5" in r3.title
    assert r3.priority == "medium"

    # 4. Uncontested Opportunity
    r4 = generate_scenario_recommendation(
        scenario="uncontested_opportunity",
        prompt_text="Niche Query",
        brand_name="Acme",
        brand_domain="acme.com",
        engine="gemini",
        competitors_cited=[]
    )
    assert r4.recommendation_type == "uncontested_opportunity"
    assert "Capture Uncontested" in r4.title

    # 5. Defensive Hold
    r5 = generate_scenario_recommendation(
        scenario="defensive_hold",
        prompt_text="Acme Reviews",
        brand_name="Acme",
        brand_domain="acme.com",
        engine="perplexity",
        competitors_cited=[]
    )
    assert r5.recommendation_type == "defensive_hold"
    assert "Defend #1 Citation" in r5.title
    assert r5.priority == "low"


def test_analyze_run_gaps_and_deduplication(db_session):
    prompt = PromptModel(
        id="p_gap_1",
        brand="Acme",
        prompt_text="Best CRM for startups",
        active=True
    )
    db_session.add(prompt)
    db_session.commit()

    run = RunModel(
        id="run_1",
        prompt_id="p_gap_1",
        engine="perplexity",
        raw_response_text="HubSpot is the top CRM.",
        brand_mentioned=False,
        brand_cited=False,
        competitors_cited=[{"name": "HubSpot", "domain": "hubspot.com"}],
        run_timestamp=datetime.now(timezone.utc)
    )
    db_session.add(run)
    db_session.commit()

    # First pass: creates new recommendation
    recs = analyze_run_gaps(db_session, [run], brand_name="Acme", brand_domain="acme.com")
    assert len(recs) == 1
    assert recs[0].recommendation_type == "content_gap"
    rec_id = recs[0].id

    # Second pass: deduplicates and updates existing recommendation
    recs_second = analyze_run_gaps(db_session, [run], brand_name="Acme", brand_domain="acme.com")
    assert len(recs_second) == 1
    assert recs_second[0].id == rec_id

    total_in_db = db_session.query(AgentRecommendationModel).filter(
        AgentRecommendationModel.prompt_id == "p_gap_1"
    ).all()
    assert len(total_in_db) == 1


def test_pipeline_triggers_gap_analysis(db_session):
    prompt = PromptModel(id="p_pipe_1", brand="Acme", prompt_text="Best billing platform", active=True)
    db_session.add(prompt)
    db_session.commit()

    comp_cfg = CompetitorsFileConfig(
        brand=BrandConfig(name="Acme", domain="acme.com"),
        competitors=[CompetitorConfig(name="Stripe", domain="stripe.com")]
    )

    connector = GapMockConnector()
    classifier = GapMockClassifier(
        brand_cited=False,
        brand_mentioned=False,
        competitors_cited=[{"name": "Stripe", "domain": "stripe.com"}]
    )

    runs = run_pipeline(
        connectors={"perplexity": connector},
        classifier=classifier,
        db_session=db_session,
        competitors_config=comp_cfg
    )

    assert len(runs) == 1
    recs = db_session.query(AgentRecommendationModel).filter(
        AgentRecommendationModel.prompt_id == "p_pipe_1"
    ).all()
    assert len(recs) == 1
    assert recs[0].recommendation_type == "content_gap"
    assert "Stripe" in recs[0].title


def test_api_patch_recommendation_status(client):
    test_client, session_factory = client

    with session_factory() as s:
        # Seed Tenant A
        brand_a = BrandProfileModel(id="brand_rec_a", user_id="usr_rec_a", name="Brand A", domain="a.com", onboarding_completed=True)
        s.add(brand_a)
        prompt_a = PromptModel(id="p_rec_a", user_id="usr_rec_a", brand_id="brand_rec_a", brand="Brand A", prompt_text="Query A", active=True)
        s.add(prompt_a)
        rec_a = AgentRecommendationModel(
            id="rec_a_1",
            prompt_id="p_rec_a",
            recommendation_type="content_gap",
            title="Close gap on Perplexity",
            suggestion_text="Create comparison page.",
            priority="high",
            status="pending"
        )
        s.add(rec_a)

        # Seed Tenant B
        brand_b = BrandProfileModel(id="brand_rec_b", user_id="usr_rec_b", name="Brand B", domain="b.com", onboarding_completed=True)
        s.add(brand_b)
        prompt_b = PromptModel(id="p_rec_b", user_id="usr_rec_b", brand_id="brand_rec_b", brand="Brand B", prompt_text="Query B", active=True)
        s.add(prompt_b)
        rec_b = AgentRecommendationModel(
            id="rec_b_1",
            prompt_id="p_rec_b",
            recommendation_type="attribution_gap",
            title="Convert mention",
            suggestion_text="Add schema markup.",
            priority="high",
            status="pending"
        )
        s.add(rec_b)

        # Active Pro trial subscription for both
        s.add(SubscriptionModel(user_id="usr_rec_a", plan="pro", status="active"))
        s.add(SubscriptionModel(user_id="usr_rec_b", plan="pro", status="active"))
        s.commit()

    # 1. Tenant A updates status of rec_a_1 to "applied"
    res = test_client.patch("/api/v1/agent/recommendations/rec_a_1?user_id=usr_rec_a", json={"status": "applied"})
    assert res.status_code == 200
    assert res.json()["status"] == "applied"

    with session_factory() as s:
        refreshed = s.get(AgentRecommendationModel, "rec_a_1")
        assert refreshed.status == "applied"

    # 2. Multi-tenant isolation: Tenant A tries to update Tenant B's recommendation -> 403 Forbidden
    cross_res = test_client.patch("/api/v1/agent/recommendations/rec_b_1?user_id=usr_rec_a", json={"status": "dismissed"})
    assert cross_res.status_code == 403

    # 3. Non-existent recommendation -> 404
    not_found_res = test_client.patch("/api/v1/agent/recommendations/rec_not_found?user_id=usr_rec_a", json={"status": "applied"})
    assert not_found_res.status_code == 404

