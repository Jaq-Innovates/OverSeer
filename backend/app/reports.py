from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Action, Injection, Post, Run, Scenario


def evaluate_run_coverage(s: Session, run: Run) -> Run:
    """Verify sponsor thresholds (100% traced, >=95% full metadata) and set final status."""
    total = s.scalar(select(func.count()).where(Post.run_id == run.id)) or 0
    if total == 0:
        run.traceability_pct = 0.0
        run.metadata_coverage_pct = 0.0
        run.status = "flagged_for_review"
        s.commit()
        return run

    # Traced = has either an event_id or an injection_id
    traced = s.scalar(
        select(func.count()).where(
            Post.run_id == run.id,
            (Post.event_id.is_not(None)) | (Post.injection_id.is_not(None)),
        )
    ) or 0

    # Full metadata = id, sim_time, persona_id, (event_id or injection_id), narrative, is_synthetic == True
    complete_meta = s.scalar(
        select(func.count()).where(
            Post.run_id == run.id,
            Post.persona_id.is_not(None),
            Post.sim_time.is_not(None),
            Post.narrative.is_not(None),
            Post.is_synthetic.is_(True),
            (Post.event_id.is_not(None)) | (Post.injection_id.is_not(None)),
        )
    ) or 0

    run.posts_generated = total
    run.traceability_pct = round((traced / total) * 100.0, 2)
    run.metadata_coverage_pct = round((complete_meta / total) * 100.0, 2)

    if run.traceability_pct >= 100.0 and run.metadata_coverage_pct >= 95.0:
        run.status = "complete"
    else:
        run.status = "flagged_for_review"

    s.commit()
    s.refresh(run)
    return run


def build_run_report(s: Session, run: Run) -> dict:
    """Compile Run Report combining identity, coverage, injections, and MOP summary."""
    scenario = s.get(Scenario, run.scenario_id)

    narrative_rows = s.execute(
        select(Post.narrative, func.count())
        .where(Post.run_id == run.id)
        .group_by(Post.narrative)
        .order_by(func.count().desc())
    ).all()

    injections = s.scalars(select(Injection).where(Injection.scenario_id == run.scenario_id)).all()
    injection_stats = []
    for inj in injections:
        linked_posts = s.scalar(
            select(func.count()).where(Post.run_id == run.id, Post.injection_id == inj.id)
        ) or 0
        injection_stats.append({
            "injection_id": inj.id,
            "category": inj.category,
            "narrative": inj.narrative,
            "text": inj.text,
            "linked_posts": linked_posts,
        })

    amplifier_rows = s.execute(
        select(Action.persona_id, func.count().label("reposts"))
        .where(Action.run_id == run.id, Action.action_type == "repost")
        .group_by(Action.persona_id)
        .order_by(func.count().desc())
        .limit(10)
    ).all()

    return {
        "run_identity": {
            "run_id": run.id,
            "scenario_id": run.scenario_id,
            "scenario_name": scenario.name if scenario else None,
            "seed": run.seed,
            "model_version": run.model_version,
            "status": run.status,
            "created_at": run.created_at,
        },
        "volume_and_coverage": {
            "events_ingested": run.events_ingested,
            "personas_created": run.personas_created,
            "posts_generated": run.posts_generated,
            "traceability_pct": run.traceability_pct,
            "metadata_coverage_pct": run.metadata_coverage_pct,
            "meets_sponsor_thresholds": run.traceability_pct >= 100.0 and run.metadata_coverage_pct >= 95.0,
        },
        "narratives": [{"narrative": n or "Unassigned", "post_count": cnt} for n, cnt in narrative_rows],
        "injections": injection_stats,
        "measures_of_performance": {
            "top_amplifiers": [{"persona_id": pid, "repost_count": cnt} for pid, cnt in amplifier_rows],
            "sentiment_by_topic": {},
        },
    }