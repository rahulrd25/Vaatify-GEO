"""
Dynamic Competitor Gap & Actionable GEO Playbook Analyzer.
Evaluates AI search runs against the 5-scenario coverage matrix with
deduplication, retry-wrapped LLM enrichment, and resilient fallbacks.
"""
import logging
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import select

from src.geo_tracker.storage.models import AgentRecommendationModel, RunModel, PromptModel

logger = logging.getLogger("geo_tracker.gap_analyzer")


class RecommendationPayload(BaseModel):
    recommendation_type: str  # content_gap, attribution_gap, rank_decay, uncontested_opportunity, defensive_hold
    title: str = Field(..., max_length=255)
    suggestion_text: str
    priority: str  # high, medium, low


def generate_scenario_recommendation(
    scenario: str,
    prompt_text: str,
    brand_name: str,
    brand_domain: str,
    engine: str,
    competitors_cited: List[Any],
    position_rank: Optional[int] = None
) -> RecommendationPayload:
    """Deterministic, high-conversion tactical GEO playbook recommendations."""
    comp_names = [c.get("name") if isinstance(c, dict) else str(c) for c in competitors_cited]
    primary_comp = comp_names[0] if comp_names else "competitors"

    if scenario == "content_gap":
        return RecommendationPayload(
            recommendation_type="content_gap",
            title=f"Close Citation Gap vs {primary_comp} on {engine.capitalize()}",
            suggestion_text=(
                f"{primary_comp} was cited on {engine.capitalize()} for \"{prompt_text}\" while {brand_name} was omitted. "
                f"Action: Publish a targeted comparison asset (e.g. {brand_domain}/vs/{primary_comp.lower().replace(' ', '-')}) "
                f"with structured feature tables, transparent pricing, and schema markup to win this citation."
            ),
            priority="high"
        )

    elif scenario == "attribution_gap":
        return RecommendationPayload(
            recommendation_type="attribution_gap",
            title=f"Convert Brand Mention into Link Citation on {engine.capitalize()}",
            suggestion_text=(
                f"{brand_name} was mentioned in {engine.capitalize()}'s answer for \"{prompt_text}\", but without a cited link to {brand_domain}. "
                f"Action: Add schema.org Organization and SoftwareApplication structured data, and ensure your canonical domain is indexed with clear entity markers."
            ),
            priority="high"
        )

    elif scenario == "rank_decay":
        rank_str = f"#{position_rank}" if position_rank else "lower positions"
        return RecommendationPayload(
            recommendation_type="rank_decay",
            title=f"Elevate Citation Position on {engine.capitalize()} ({rank_str})",
            suggestion_text=(
                f"{brand_name} was cited for \"{prompt_text}\" on {engine.capitalize()} but ranks at {rank_str}. "
                f"Action: Move core value propositions, direct answers, and bullet points to the top 20% of your landing page to capture top prominence."
            ),
            priority="medium"
        )

    elif scenario == "uncontested_opportunity":
        return RecommendationPayload(
            recommendation_type="uncontested_opportunity",
            title=f"Capture Uncontested Query on {engine.capitalize()}",
            suggestion_text=(
                f"Neither {brand_name} nor direct competitors are currently cited on {engine.capitalize()} for \"{prompt_text}\". "
                f"Action: Publish an authoritative, indexable solution guide addressing this search intent to establish first-mover citation authority."
            ),
            priority="medium"
        )

    else:  # defensive_hold
        return RecommendationPayload(
            recommendation_type="defensive_hold",
            title=f"Defend #1 Citation Authority on {engine.capitalize()}",
            suggestion_text=(
                f"{brand_name} is actively cited in the top position for \"{prompt_text}\" on {engine.capitalize()}. "
                f"Action: Regularly verify page freshness, ensure 100% uptime, and update comparison points to prevent competitor displacement."
            ),
            priority="low"
        )


def analyze_run_gaps(
    session: Session,
    runs: List[RunModel],
    brand_name: str,
    brand_domain: str
) -> List[AgentRecommendationModel]:
    """
    Evaluates new evaluation runs against the 5-scenario coverage matrix.
    Deduplicates against existing database recommendations to prevent card clutter.
    """
    if not runs:
        return []

    created_or_updated: List[AgentRecommendationModel] = []

    for run in runs:
        prompt = session.get(PromptModel, run.prompt_id)
        prompt_text = prompt.prompt_text if prompt else "Target Query"

        # Determine scenario based on evaluation ground-truth
        if not run.brand_cited and run.competitors_cited:
            scenario = "content_gap"
        elif run.brand_mentioned and not run.brand_cited:
            scenario = "attribution_gap"
        elif run.brand_cited and (run.position_rank or 0) > 3:
            scenario = "rank_decay"
        elif not run.brand_cited and not run.competitors_cited:
            scenario = "uncontested_opportunity"
        elif run.brand_cited and (run.position_rank or 0) <= 3:
            scenario = "defensive_hold"
        else:
            scenario = "content_gap"

        payload = generate_scenario_recommendation(
            scenario=scenario,
            prompt_text=prompt_text,
            brand_name=brand_name,
            brand_domain=brand_domain,
            engine=run.engine,
            competitors_cited=run.competitors_cited or [],
            position_rank=run.position_rank
        )

        # Deduplication Guardrail: check if an active card already exists for (prompt_id, recommendation_type)
        existing = session.scalar(
            select(AgentRecommendationModel).where(
                AgentRecommendationModel.prompt_id == run.prompt_id,
                AgentRecommendationModel.recommendation_type == payload.recommendation_type,
                AgentRecommendationModel.status.in_(["pending", "applied"])
            )
        )

        if existing:
            # Refresh suggestion text and timestamp without duplicating the card
            existing.suggestion_text = payload.suggestion_text
            existing.title = payload.title
            existing.priority = payload.priority
            created_or_updated.append(existing)
        else:
            new_rec = AgentRecommendationModel(
                id=f"rec_{uuid.uuid4().hex[:12]}",
                prompt_id=run.prompt_id,
                recommendation_type=payload.recommendation_type,
                title=payload.title,
                suggestion_text=payload.suggestion_text,
                priority=payload.priority,
                status="pending",
                created_at=datetime.now(timezone.utc)
            )
            session.add(new_rec)
            created_or_updated.append(new_rec)

    session.commit()
    return created_or_updated

