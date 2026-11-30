import logging
from typing import Dict, List, Optional
from sqlalchemy.orm import Session
from sqlalchemy import select
from src.geo_tracker.config import (
    load_competitors_config,
    CompetitorsFileConfig
)
from src.geo_tracker.connectors.base import BaseConnector
from src.geo_tracker.connectors.perplexity import PerplexityConnector
from src.geo_tracker.connectors.claude_search import ClaudeSearchConnector
from src.geo_tracker.connectors.gemini_grounded import GeminiGroundedConnector
from src.geo_tracker.connectors.openai_search import OpenAISearchConnector
from src.geo_tracker.connectors.browser_collector import BrowserCollector
from src.geo_tracker.classification.base import BaseClassifier
from src.geo_tracker.classification.jev_classifier import JevClassifier
from src.geo_tracker.storage.session import create_session_factory
from src.geo_tracker.storage.repository import Repository
from src.geo_tracker.storage.models import RunModel, PromptModel

logger = logging.getLogger("geo_tracker.runner")

def run_pipeline(
    connectors: Optional[Dict[str, BaseConnector]] = None,
    classifier: Optional[BaseClassifier] = None,
    db_session: Optional[Session] = None,
    competitors_config: Optional[CompetitorsFileConfig] = None,
    mode: str = "hybrid",
    user_id: Optional[str] = None,
    brand_id: Optional[str] = None,
) -> List[RunModel]:
    """
    Executes the end-to-end GEO Visibility Tracker pipeline:
    1. Loads active prompts from DB scoped strictly to the specified tenant brand/user.
    2. Executes target connectors per prompt based on mode ('hybrid' | 'api' | 'browser').
    3. Runs Jev classifier per response.
    4. Saves run snapshots to database with loud error logging and fault tolerance.
    """
    own_session = False
    if db_session is None:
        session_factory = create_session_factory()
        session = session_factory()
        own_session = True
    else:
        session = db_session

    saved_runs: List[RunModel] = []

    try:
        repo = Repository(session)
        
        # 1. Fetch active prompts strictly for this tenant
        if user_id or brand_id:
            p_q = session.query(PromptModel).filter(PromptModel.active == True)
            if user_id and brand_id:
                p_q = p_q.filter((PromptModel.brand_id == brand_id) | (PromptModel.user_id == user_id))
            elif user_id:
                p_q = p_q.filter(PromptModel.user_id == user_id)
            else:
                p_q = p_q.filter(PromptModel.brand_id == brand_id)
            active_prompts = p_q.all()
        else:
            active_prompts = repo.get_active_prompts()

        if not active_prompts:
            logger.info("No active prompts found for evaluation. Skipping pipeline run.")
            return []

        # 2. Load competitor configuration strictly for this brand
        if competitors_config:
            comp_config = competitors_config
        elif user_id or brand_id:
            from src.geo_tracker.storage.models import BrandProfileModel
            from src.geo_tracker.config import BrandConfig, CompetitorConfig
            brand_profile = None
            if brand_id:
                brand_profile = session.scalar(select(BrandProfileModel).where(BrandProfileModel.id == brand_id))
            elif user_id:
                brand_profile = session.scalar(select(BrandProfileModel).where(BrandProfileModel.user_id == user_id))

            if brand_profile:
                comp_config = CompetitorsFileConfig(
                    brand=BrandConfig(name=brand_profile.name, domain=brand_profile.domain),
                    competitors=[
                        CompetitorConfig(name=c.name, domain=c.domain)
                        for c in brand_profile.competitors
                        if c.is_active
                    ]
                )
            else:
                comp_config = load_competitors_config("config/competitors.yaml")
        else:
            comp_config = load_competitors_config("config/competitors.yaml")

        # 3. Instantiate connectors based on collection mode
        if connectors:
            active_connectors = connectors
        elif mode == "browser":
            active_connectors = {
                "google_ai_overview": BrowserCollector()
            }
        elif mode == "api":
            active_connectors = {
                "chatgpt": OpenAISearchConnector(),
                "gemini": GeminiGroundedConnector(),
                "claude": ClaudeSearchConnector(),
                "perplexity": PerplexityConnector()
            }
        else:  # hybrid default
            active_connectors = {
                "chatgpt": OpenAISearchConnector(),
                "gemini": GeminiGroundedConnector(),
                "claude": ClaudeSearchConnector(),
                "perplexity": PerplexityConnector(),
                "google_ai_overview": BrowserCollector()
            }

        active_classifier: BaseClassifier = classifier or JevClassifier()

        # 4. Execute pipeline per prompt and engine
        for prompt in active_prompts:
            for engine_name, connector in active_connectors.items():
                api_key = getattr(connector, "api_key", None)
                if api_key and ("-dev-mock" in api_key or "your-" in api_key or api_key.startswith("pplx-dev") or api_key.startswith("sk-ant-dev")):
                    logger.info(f"Skipping engine [{engine_name}] (unconfigured mock key).")
                    continue

                try:
                    logger.info(f"Fetching response for prompt [{prompt.id}] via engine [{engine_name}]...")
                    normalized_resp = connector.fetch(prompt.prompt_text)

                    logger.info(f"Classifying response for prompt [{prompt.id}] via [{engine_name}]...")
                    classification = active_classifier.classify(
                        response=normalized_resp,
                        brand_config=comp_config.brand,
                        competitors_config=comp_config
                    )

                    run_record = repo.save_run(
                        prompt_id=prompt.id,
                        engine=engine_name,
                        raw_response_text=normalized_resp.raw_response_text,
                        brand_mentioned=classification.brand_mentioned,
                        brand_cited=classification.brand_cited,
                        citation_url=classification.citation_url,
                        competitors_mentioned=classification.competitors_mentioned,
                        competitors_cited=classification.competitors_cited,
                        collection_mode=getattr(normalized_resp, "collection_mode", "api"),
                        position_rank=classification.position_rank,
                        snippet_text=classification.snippet_text,
                        prominence_score=classification.prominence_score
                    )
                    saved_runs.append(run_record)
                    logger.info(f"Successfully saved run [{run_record.id}] for prompt [{prompt.id}] engine [{engine_name}].")

                    # Detect citation flip against immediate prior run on this engine
                    prior_run = session.query(RunModel).filter(
                        RunModel.prompt_id == prompt.id,
                        RunModel.engine == engine_name,
                        RunModel.id != run_record.id
                    ).order_by(RunModel.run_timestamp.desc()).first()

                    if prior_run is not None and prior_run.brand_cited != run_record.brand_cited:
                        flip_type = "gained_citation" if run_record.brand_cited else "lost_citation"
                        repo.save_drift_alert(
                            prompt_id=prompt.id,
                            engine=engine_name,
                            alert_type=flip_type,
                            previous_status=prior_run.brand_cited,
                            new_status=run_record.brand_cited,
                            triggered_at=run_record.run_timestamp
                        )

                except Exception as err:
                    err_str = str(err)
                    if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                        logger.warning(f"Engine [{engine_name}] quota exceeded or rate limited (429). Skipped gracefully.")
                    else:
                        logger.error(
                            f"Pipeline execution failed for prompt_id='{prompt.id}' on engine='{engine_name}': {err}"
                        )
                    continue

        # 5. Analyze competitor gaps and update strategic action cards
        if saved_runs:
            from src.geo_tracker.agent.gap_analyzer import analyze_run_gaps
            analyze_run_gaps(
                session=session,
                runs=saved_runs,
                brand_name=comp_config.brand.name if comp_config and comp_config.brand else "My Brand",
                brand_domain=comp_config.brand.domain if comp_config and comp_config.brand else ""
            )

        return saved_runs

    finally:
        if own_session:
            session.close()
