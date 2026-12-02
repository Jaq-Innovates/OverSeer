from datetime import date, datetime, timezone
from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def now():
    return datetime.now(timezone.utc)


class Scenario(Base):
    """Saved scenario configuration: geography, period, persona mix, volume, speed, seed."""
    __tablename__ = "scenarios"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    countries: Mapped[list] = mapped_column(JSON, default=list)
    region: Mapped[str | None] = mapped_column(String(120))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    sources: Mapped[list] = mapped_column(JSON, default=lambda: ["gdelt", "acled"])
    persona_count: Mapped[int] = mapped_column(Integer, default=1000)
    persona_mix: Mapped[dict] = mapped_column(JSON, default=dict)
    posting_volume: Mapped[int] = mapped_column(Integer, default=25000)
    volatility: Mapped[float] = mapped_column(Float, default=0.5)
    sim_speed: Mapped[str] = mapped_column(String(32), default="1 day / min")
    feed_ratios: Mapped[dict] = mapped_column(
        JSON, default=lambda: {"campaign": 20, "news": 50, "background": 30}
    )
    random_seed: Mapped[int] = mapped_column(Integer, default=4821)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Run(Base):
    """One execution of a scenario, carrying status, progress, and coverage metrics."""
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    scenario_id: Mapped[int | None] = mapped_column(ForeignKey("scenarios.id"), index=True)
    seed: Mapped[int] = mapped_column(Integer)
    model_version: Mapped[str] = mapped_column(String(80), default="llama3-8b-local")
    status: Mapped[str] = mapped_column(String(32), default="queued")
    events_ingested: Mapped[int] = mapped_column(Integer, default=0)
    personas_created: Mapped[int] = mapped_column(Integer, default=0)
    posts_generated: Mapped[int] = mapped_column(Integer, default=0)
    traceability_pct: Mapped[float] = mapped_column(Float, default=0.0)
    metadata_coverage_pct: Mapped[float] = mapped_column(Float, default=0.0)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Event(Base):
    """A real-world event from GDELT or ACLED, normalized to one shape."""
    __tablename__ = "events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scenario_id: Mapped[int | None] = mapped_column(ForeignKey("scenarios.id"), index=True)
    source: Mapped[str] = mapped_column(String(10), index=True)
    source_id: Mapped[str] = mapped_column(String(64))
    event_date: Mapped[date] = mapped_column(Date, index=True)
    event_type: Mapped[str | None] = mapped_column(String(80), index=True)
    sub_event_type: Mapped[str | None] = mapped_column(String(80))
    actor1: Mapped[str | None] = mapped_column(String(200))
    actor2: Mapped[str | None] = mapped_column(String(200))
    country: Mapped[str | None] = mapped_column(String(80), index=True)
    location: Mapped[str | None] = mapped_column(String(200))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    fatalities: Mapped[int | None] = mapped_column(Integer)
    tone: Mapped[float | None] = mapped_column(Float)
    source_url: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    raw: Mapped[dict] = mapped_column(JSON)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Persona(Base):
    __tablename__ = "personas"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scenario_id: Mapped[int | None] = mapped_column(ForeignKey("scenarios.id"), index=True)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    name: Mapped[str] = mapped_column(String(120))
    handle: Mapped[str] = mapped_column(String(60), unique=True)
    persona_type: Mapped[str] = mapped_column(String(40), index=True)
    bio: Mapped[str | None] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(String(120))
    language: Mapped[str] = mapped_column(String(20), default="en")
    initial_following: Mapped[int] = mapped_column(Integer, default=0)
    initial_followers: Mapped[int] = mapped_column(Integer, default=0)
    demographics: Mapped[dict] = mapped_column(JSON, default=dict)
    traits: Mapped[dict] = mapped_column(JSON, default=dict)
    voice: Mapped[str | None] = mapped_column(Text)
    behavior_rules: Mapped[list] = mapped_column(JSON, default=list)
    activity: Mapped[dict] = mapped_column(JSON, default=dict)
    network: Mapped[dict] = mapped_column(JSON, default=dict)


class Injection(Base):
    __tablename__ = "injections"

    id: Mapped[int] = mapped_column(primary_key=True)
    scenario_id: Mapped[int] = mapped_column(ForeignKey("scenarios.id"), index=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"), index=True)
    category: Mapped[str] = mapped_column(String(20), default="campaign")
    narrative: Mapped[str] = mapped_column(String(80))
    text: Mapped[str] = mapped_column(Text)
    sim_time: Mapped[datetime] = mapped_column(DateTime)


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        Index("ix_posts_run_time", "run_id", "sim_time"),
        Index("ix_posts_run_persona", "run_id", "persona_id"),
        Index("ix_posts_run_event", "run_id", "event_id"),
        Index("ix_posts_run_narrative", "run_id", "narrative"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    persona_id: Mapped[str] = mapped_column(ForeignKey("personas.id"), index=True)
    event_id: Mapped[str | None] = mapped_column(ForeignKey("events.id"), index=True)
    injection_id: Mapped[int | None] = mapped_column(ForeignKey("injections.id"))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("posts.id"))
    post_type: Mapped[str] = mapped_column(String(16), default="post")
    category: Mapped[str] = mapped_column(String(20), default="news")
    narrative: Mapped[str | None] = mapped_column(String(80), index=True)
    text: Mapped[str] = mapped_column(Text)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    sim_time: Mapped[datetime] = mapped_column(DateTime, index=True)


class Action(Base):
    """Non-post interactions: like, repost, follow, unfollow."""
    __tablename__ = "actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    persona_id: Mapped[str] = mapped_column(ForeignKey("personas.id"), index=True)
    action_type: Mapped[str] = mapped_column(String(20), index=True)
    target_post_id: Mapped[str | None] = mapped_column(ForeignKey("posts.id"), index=True)
    target_persona_id: Mapped[str | None] = mapped_column(ForeignKey("personas.id"))
    sim_time: Mapped[datetime] = mapped_column(DateTime)


class AuditLog(Base):
    """Audit record of the AI call behind each generated post."""
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id"), index=True)
    persona_id: Mapped[str] = mapped_column(ForeignKey("personas.id"), index=True)
    event_id: Mapped[str | None] = mapped_column(ForeignKey("events.id"))
    prompt: Mapped[str] = mapped_column(Text)
    model_version: Mapped[str] = mapped_column(String(80))
    model_params: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_output: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)