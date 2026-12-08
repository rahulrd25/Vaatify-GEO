import asyncio
import pytest
from unittest.mock import MagicMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

from src.geo_tracker.api.app import create_app
from src.geo_tracker.api.routers import pipeline as pipeline_router
from src.geo_tracker.api.security.api_key import security_settings
from src.geo_tracker.classification.base import BaseClassifier, ClassificationResult
from src.geo_tracker.config import BrandConfig, CompetitorsFileConfig
from src.geo_tracker.connectors.base import BaseConnector, NormalizedResponse, Citation
from src.geo_tracker.connectors.claude_search import ClaudeAPIError, ClaudeSearchConnector
from src.geo_tracker.connectors.gemini_grounded import GeminiAPIError, GeminiGroundedConnector
from src.geo_tracker.connectors.openai_search import OpenAIAPIError, OpenAISearchConnector
from src.geo_tracker.connectors.perplexity import PerplexityAPIError, PerplexityConnector
from src.geo_tracker.runner import run_pipeline
from src.geo_tracker.scheduler.engine import global_scheduler
from src.geo_tracker.storage.models import Base, MonitoringScheduleModel, PromptModel
from src.geo_tracker.storage.session import get_db_session


class _DummyClassifier(BaseClassifier):
    def classify(
        self,
        response: NormalizedResponse,
        brand_config: BrandConfig,
        competitors_config: CompetitorsFileConfig,
    ) -> ClassificationResult:
        return ClassificationResult(
            brand_mentioned=True,
            brand_cited=bool(response.citations),
            citation_url=response.citations[0].url if response.citations else None,
            competitors_mentioned=[],
            competitors_cited=[],
            prominence_score=100.0 if response.citations else 40.0,
        )


@pytest.fixture
def db_session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/test_resilience.db",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    yield session, TestingSession
    session.close()


def test_connectors_init_without_all_env_vars_and_fail_cleanly_on_fetch(monkeypatch):
    for var in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY", "TYPESAFE_API_KEY", "DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)

    openai_c = OpenAISearchConnector()
    gemini_c = GeminiGroundedConnector()
    claude_c = ClaudeSearchConnector()
    pplx_c = PerplexityConnector()

    with pytest.raises(OpenAIAPIError, match="OPENAI_API_KEY"):
        openai_c.fetch("test")
    with pytest.raises(GeminiAPIError, match="GEMINI_API_KEY"):
        gemini_c.fetch("test")
    with pytest.raises(ClaudeAPIError, match="ANTHROPIC_API_KEY"):
        claude_c.fetch("test")
    with pytest.raises(PerplexityAPIError, match="PERPLEXITY_API_KEY"):
        pplx_c.fetch("test")


def test_pipeline_runs_only_configured_engines_and_reports_partial(monkeypatch, db_session):
    session, _ = db_session
    session.add(PromptModel(id="p_res_1", brand="Vaatify", prompt_text="Best GEO platform", active=True))
    session.commit()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-live-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-live-test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    comp_cfg = CompetitorsFileConfig(brand=BrandConfig(name="Vaatify", domain="vaatify.com"), competitors=[])

    def fake_post(self_client, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "openai.com" in url:
            resp.json.return_value = {
                "choices": [{"message": {"content": "Vaatify at https://vaatify.com is great."}}]
            }
        else:
            resp.json.return_value = {
                "candidates": [{
                    "content": {"parts": [{"text": "Vaatify tracks AI citations."}]},
                    "groundingMetadata": {"groundingChunks": [{"web": {"uri": "https://vaatify.com"}}]},
                }]
            }
        return resp

    report = {}
    with patch("httpx.Client.post", new=fake_post), patch("src.geo_tracker.runner.BrowserCollector") as mock_browser:
        runs = run_pipeline(
            db_session=session,
            competitors_config=comp_cfg,
            execution_report=report,
        )
        # Default mode='api' must not instantiate Playwright BrowserCollector
        mock_browser.assert_not_called()

    assert len(runs) == 2
    assert {r.engine for r in runs} == {"chatgpt", "gemini"}
    assert report["status"] == "partial"
    assert report["succeeded_engines"] == ["chatgpt", "gemini"]
    assert report["unavailable_engines"] == ["claude", "perplexity"]
    assert "ANTHROPIC_API_KEY" in report["engine_errors"]["claude"]
    assert "PERPLEXITY_API_KEY" in report["engine_errors"]["perplexity"]
    # User message stays clean (no raw secret/env var names) and directs user to support
    assert "Claude" in report["user_message"]
    assert "Perplexity" in report["user_message"]
    assert "support team" in report["user_message"].lower()
    assert "API_KEY" not in report["user_message"]


def test_pipeline_fails_clearly_when_all_engines_unconfigured(monkeypatch, db_session):
    session, _ = db_session
    session.add(PromptModel(id="p_res_fail", brand="Vaatify", prompt_text="Best GEO platform", active=True))
    session.commit()

    for var in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    comp_cfg = CompetitorsFileConfig(brand=BrandConfig(name="Vaatify", domain="vaatify.com"), competitors=[])
    report = {}

    with pytest.raises(RuntimeError) as exc_info:
        run_pipeline(db_session=session, competitors_config=comp_cfg, execution_report=report)

    assert "Audit failed" in str(exc_info.value)
    assert "OPENAI_API_KEY" in str(exc_info.value)
    assert report["status"] == "failed"
    assert report["saved_count"] == 0
    assert "support team" in report["user_message"].lower()


def test_pipeline_records_runtime_error_on_failing_engine_while_keeping_healthy_one(db_session):
    session, _ = db_session
    session.add(PromptModel(id="p_res_err", brand="Vaatify", prompt_text="Best GEO tool", active=True))
    session.commit()

    ok_conn = MagicMock(spec=BaseConnector)
    ok_conn.fetch.return_value = NormalizedResponse(
        engine="chatgpt",
        raw_response_text="Vaatify works.",
        citations=[Citation(url="https://vaatify.com")],
    )

    bad_conn = MagicMock(spec=BaseConnector)
    bad_conn.fetch.side_effect = GeminiAPIError("Gemini API call failed with status code 404: model not found")

    comp_cfg = CompetitorsFileConfig(brand=BrandConfig(name="Vaatify", domain="vaatify.com"), competitors=[])
    report = {}
    runs = run_pipeline(
        connectors={"chatgpt": ok_conn, "gemini": bad_conn},
        classifier=_DummyClassifier(),
        db_session=session,
        competitors_config=comp_cfg,
        execution_report=report,
    )

    assert len(runs) == 1
    assert runs[0].engine == "chatgpt"
    assert report["status"] == "partial"
    assert report["unavailable_engines"] == ["gemini"]
    assert "status code 404" in report["engine_errors"]["gemini"]
    assert "Gemini" in report["user_message"]
    assert "support team" in report["user_message"].lower()


def test_scheduler_and_schedule_api_surface_partial_and_failed_support_notices(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path}/test_sched_resilience.db",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    with TestingSession() as s:
        s.add(
            MonitoringScheduleModel(
                id="sch_res_1",
                user_id="usr_res",
                brand="Vaatify",
                frequency="daily",
                hour_utc=9,
                minute_utc=0,
                is_active=True,
            )
        )
        s.commit()

    def fake_partial_pipeline(user_id=None, brand_id=None, execution_report=None, **kwargs):
        if execution_report is not None:
            execution_report.update({
                "status": "partial",
                "saved_count": 2,
                "succeeded_engines": ["chatgpt", "gemini"],
                "unavailable_engines": ["claude", "perplexity"],
                "engine_errors": {"claude": "ANTHROPIC_API_KEY missing", "perplexity": "PERPLEXITY_API_KEY missing"},
                "user_message": "No results returned for Claude, Perplexity. Please contact our support team for assistance.",
            })
        return []

    global_scheduler.last_run_details.clear()
    monkeypatch.setattr("src.geo_tracker.scheduler.engine.create_session_factory", lambda: TestingSession)
    monkeypatch.setattr("src.geo_tracker.scheduler.engine.run_pipeline", fake_partial_pipeline)

    sch_info = {
        "id": "sch_res_1",
        "user_id": "usr_res",
        "brand_id": None,
        "brand": "Vaatify",
        "frequency": "daily",
        "day_of_week": 0,
        "hour_utc": 9,
        "minute_utc": 0,
    }
    asyncio.run(global_scheduler._execute_scheduled_run(sch_info))

    app = create_app()

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db_session] = override_db
    client = TestClient(app)
    headers = {security_settings.api_key_name: security_settings.api_key}

    res = client.get("/api/v1/schedule?user_id=usr_res", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["last_run_status"] == "partial"
    assert body["unavailable_engines"] == ["claude", "perplexity"]
    assert "support team" in body["user_message"].lower()

    # Even if in-memory details are cleared (e.g., container restart), partial status still yields support message
    global_scheduler.last_run_details.clear()
    res_after_restart = client.get("/api/v1/schedule?user_id=usr_res", headers=headers)
    assert res_after_restart.status_code == 200
    assert res_after_restart.json()["last_run_status"] == "partial"
    assert "support team" in res_after_restart.json()["user_message"].lower()


def test_pipeline_task_sets_user_message_on_failure(monkeypatch):
    def fake_fail(**kwargs):
        if kwargs.get("execution_report") is not None:
            kwargs["execution_report"].update({
                "status": "failed",
                "unavailable_engines": ["chatgpt", "gemini"],
                "user_message": "Audit failed to retrieve results from ChatGPT, Gemini. Please contact our support team for assistance.",
            })
        raise RuntimeError("OPENAI_API_KEY is not configured; GEMINI_API_KEY failed")

    monkeypatch.setattr(pipeline_router, "create_session_factory", lambda: MagicMock())
    monkeypatch.setattr(pipeline_router, "run_pipeline", fake_fail)

    pipeline_router.run_pipeline_task(mode="api", user_id=None)
    state = pipeline_router.get_pipeline_status()
    assert state["status"] == "failed"
    assert state["is_running"] is False
    assert "OPENAI_API_KEY" in state["error"]
    assert "support team" in state["user_message"].lower()

