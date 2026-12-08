import logging
import os
from typing import Any, Dict, List, Optional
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

ENGINE_DISPLAY_NAMES: Dict[str, str] = {
    "chatgpt": "ChatGPT",
    "gemini": "Gemini",
    "claude": "Claude",
    "perplexity": "Perplexity",
    "google_ai_overview": "Google AI Overview",
}

ENGINE_ENV_VARS: Dict[str, str] = {
    "chatgpt": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
}


def is_api_key_configured(api_key: Optional[str]) -> bool:
    """Returns False when an API key is missing or still uses a template placeholder."""
    if not api_key or not api_key.strip():
        return False
    val = api_key.strip()
    return not (
        "-dev-mock" in val
        or "your-" in val
        or "your_" in val
        or val.startswith("pplx-dev")
        or val.startswith("sk-ant-dev")
    )


def format_engine_name(engine_key: str) -> str:
    return ENGINE_DISPLAY_NAMES.get(engine_key, engine_key.replace("_", " ").title())


def build_user_support_message(
    unavailable_engines: List[str],
    failed: bool = False,
    partial: bool = False,
) -> Optional[str]:
    """Formats a clear user-facing notice without leaking internal env var names."""
    if failed:
        if unavailable_engines:
            names = ", ".join(format_engine_name(e) for e in unavailable_engines)
            return f"Audit failed to retrieve results from {names}. Please contact our support team for assistance."
        return "Audit failed to retrieve AI engine results. Please contact our support team for assistance."

    if unavailable_engines:
        names = ", ".join(format_engine_name(e) for e in unavailable_engines)
        return f"No results returned for {names}. Please contact our support team for assistance."
    if partial:
        return "Some AI engines did not return results during the audit. Please contact our support team for assistance."
    return None


def run_pipeline(
    connectors: Optional[Dict[str, BaseConnector]] = None,
    classifier: Optional[BaseClassifier] = None,
    db_session: Optional[Session] = None,
    competitors_config: Optional[CompetitorsFileConfig] = None,
    mode: Optional[str] = None,
    user_id: Optional[str] = None,
    brand_id: Optional[str] = None,
    execution_report: Optional[Dict[str, Any]] = None,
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

        # 3. Instantiate connectors based on collection mode (defaults to 'api' for low-RAM safety)
        resolved_mode = (mode or os.getenv("GEO_PIPELINE_MODE", "api")).strip().lower()
        if connectors:
            active_connectors = connectors
        elif resolved_mode == "browser":
            active_connectors = {
                "google_ai_overview": BrowserCollector()
            }
        elif resolved_mode == "hybrid":
            active_connectors = {
                "chatgpt": OpenAISearchConnector(),
                "gemini": GeminiGroundedConnector(),
                "claude": ClaudeSearchConnector(),
                "perplexity": PerplexityConnector(),
                "google_ai_overview": BrowserCollector()
            }
        else:
            active_connectors = {
                "chatgpt": OpenAISearchConnector(),
                "gemini": GeminiGroundedConnector(),
                "claude": ClaudeSearchConnector(),
                "perplexity": PerplexityConnector()
            }

        active_classifier: BaseClassifier = classifier or JevClassifier()
        succeeded_engines: set[str] = set()
        engine_issues: Dict[str, str] = {}

        # 4. Execute pipeline per prompt and engine
        for prompt in active_prompts:
            for engine_name, connector in active_connectors.items():
                if hasattr(connector, "api_key") and not is_api_key_configured(getattr(connector, "api_key", None)):
                    env_hint = ENGINE_ENV_VARS.get(engine_name, "API key")
                    if engine_name not in engine_issues:
                        msg = f"{env_hint} is not configured."
                        engine_issues[engine_name] = msg
                        logger.warning(f"⚠️ [Pipeline] Engine [{engine_name}] skipped: {msg}")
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
                    succeeded_engines.add(engine_name)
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
                        reason = f"Quota exceeded or rate limited (429): {err_str}"
                        logger.warning(f"⚠️ [Pipeline] Engine [{engine_name}] rate limited for prompt_id='{prompt.id}': {err_str}")
                    else:
                        reason = err_str
                        logger.error(
                            f"❌ [Pipeline] Engine [{engine_name}] failed for prompt_id='{prompt.id}': {err_str}"
                        )
                    engine_issues[engine_name] = reason
                    continue

        unavailable = sorted(e for e in engine_issues if e not in succeeded_engines)
        # If an engine failed on some prompts after succeeding on others, still flag it
        all_issue_engines = sorted(engine_issues.keys())
        audit_failed = len(saved_runs) == 0

        if execution_report is not None:
            execution_report.update({
                "status": "failed" if audit_failed else ("partial" if all_issue_engines else "success"),
                "saved_count": len(saved_runs),
                "succeeded_engines": sorted(succeeded_engines),
                "unavailable_engines": all_issue_engines,
                "engine_errors": engine_issues,
                "user_message": build_user_support_message(all_issue_engines, failed=audit_failed),
            })

        if audit_failed:
            detail_summary = "; ".join(f"{eng}: {msg}" for eng, msg in engine_issues.items()) or "No engines produced results."
            logger.error(f"❌ [Pipeline] Audit failed (0 runs saved across {len(active_prompts)} prompt(s)): {detail_summary}")
            raise RuntimeError(f"Audit failed (0 runs saved). {detail_summary}")

        if unavailable:
            detail_summary = "; ".join(f"{eng}: {engine_issues[eng]}" for eng in unavailable)
            logger.warning(
                f"⚠️ [Pipeline] Partial audit complete: saved {len(saved_runs)} run(s) via {sorted(succeeded_engines)}; "
                f"unavailable engines -> {detail_summary}"
            )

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
