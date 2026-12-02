from datetime import date, datetime, timezone
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import exports, ingest, oasis_bridge, reports
from .db import Base, engine, get_session
from .models import Action, AuditLog, Event, Injection, Persona, Post, Run, Scenario
from .schemas import (
    ActionBatchIn,
    AuditLogOut,
    BatchWriteOut,
    EventDetailOut,
    EventOut,
    InjectionBatchIn,
    InjectionCreate,
    InjectionOut,
    PageOut,
    PersonaAgentIn,
    PersonaDetailOut,
    PersonaSummary,
    PostBatchIn,
    PostOut,
    RunOut,
    ScenarioCreate,
    ScenarioOut,
)

# Create tables on startup (switch to Alembic migrations once schema settles)
Base.metadata.create_all(engine)

app = FastAPI(title="OverSeer API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

api = APIRouter()


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------- Helper Serializers ----------

def _event(e: Event) -> dict:
    return {
        k: getattr(e, k)
        for k in (
            "id", "source", "event_date", "event_type", "sub_event_type",
            "actor1", "actor2", "country", "location", "lat", "lon",
            "fatalities", "tone", "source_url", "notes",
        )
    }


def _engagement_counts(s: Session, post_ids: list[str]) -> dict[str, dict[str, int]]:
    """Batch-fetch reply, repost, and like counts for a list of posts to avoid N+1 queries."""
    counts = {pid: {"replies": 0, "reposts": 0, "likes": 0} for pid in post_ids}
    if not post_ids:
        return counts

    reply_rows = s.execute(
        select(Post.parent_id, func.count())
        .where(Post.parent_id.in_(post_ids))
        .group_by(Post.parent_id)
    ).all()
    for parent_id, cnt in reply_rows:
        if parent_id in counts:
            counts[parent_id]["replies"] = cnt

    action_rows = s.execute(
        select(Action.target_post_id, Action.action_type, func.count())
        .where(Action.target_post_id.in_(post_ids))
        .group_by(Action.target_post_id, Action.action_type)
    ).all()
    for target_id, action_type, cnt in action_rows:
        if target_id in counts:
            if action_type == "repost":
                counts[target_id]["reposts"] = cnt
            elif action_type == "like":
                counts[target_id]["likes"] = cnt

    return counts


def _post(p: Post, u: Persona, ev: Event | None, counts: dict[str, int] | None = None) -> dict:
    c = counts or {"replies": 0, "reposts": 0, "likes": 0}
    label = ", ".join(x for x in (ev.event_type, ev.location) if x) if ev else ""
    return {
        "id": p.id,
        "run_id": p.run_id,
        "text": p.text,
        "timestamp": p.sim_time,
        "persona": {
            "id": u.id,
            "name": u.name,
            "handle": u.handle,
            "persona_type": u.persona_type,
        },
        "source_event": {"id": ev.id, "label": label or ev.id} if ev else None,
        "parent_id": p.parent_id,
        "post_type": p.post_type,
        "category": p.category,
        "narrative": p.narrative,
        "synthetic": p.is_synthetic,
        "replies": c["replies"],
        "reposts": c["reposts"],
        "likes": c["likes"],
    }


# ---------- Scenarios & Runs (Screen 5) ----------

@api.post("/scenarios", response_model=ScenarioOut, status_code=201)
def create_scenario(body: ScenarioCreate, s: Session = Depends(get_session)):
    sc = Scenario(
        name=body.name,
        countries=body.countries,
        region=body.region,
        start_date=body.start_date,
        end_date=body.end_date,
        sources=body.sources,
        persona_count=body.persona_count,
        persona_mix=body.persona_mix,
        posting_volume=body.posting_volume,
        volatility=body.volatility,
        sim_speed=body.sim_speed,
        feed_ratios=body.feed_ratios.model_dump(),
        random_seed=body.random_seed,
    )
    s.add(sc)
    s.commit()
    s.refresh(sc)
    return sc


@api.get("/scenarios/{scenario_id}", response_model=ScenarioOut)
def get_scenario(scenario_id: int, s: Session = Depends(get_session)):
    sc = s.get(Scenario, scenario_id)
    if not sc:
        raise HTTPException(404, "Scenario not found")
    return sc


@api.post("/scenarios/{scenario_id}/runs", response_model=RunOut, status_code=201)
def start_run(scenario_id: int, s: Session = Depends(get_session)):
    sc = s.get(Scenario, scenario_id)
    if not sc:
        raise HTTPException(404, "Scenario not found")
    run = Run(scenario_id=sc.id, seed=sc.random_seed, status="queued")
    s.add(run)
    s.commit()
    s.refresh(run)
    return run


@api.get("/runs/{run_id}", response_model=RunOut)
def get_run(run_id: int, s: Session = Depends(get_session)):
    run = s.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return run


@api.get("/runs/{run_id}/report")
def get_run_report(run_id: int, s: Session = Depends(get_session)):
    run = s.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return reports.build_run_report(s, run)


@api.get("/runs/{run_id}/export")
def export_run(run_id: int, format: str = "jsonl", s: Session = Depends(get_session)):
    run = s.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return exports.stream_run_export(s, run, format)


@api.post("/runs/{run_id}/sync-oasis")
def sync_oasis_run(
    run_id: int,
    oasis_db_path: str,
    default_event_id: str = "EVT-0001",
    s: Session = Depends(get_session),
):
    """Ingest generated posts/actions from a local OASIS SQLite database into this run."""
    personas = s.scalars(select(Persona).order_by(Persona.id.asc())).all()
    user_id_map = {idx: p.id for idx, p in enumerate(personas)}
    try:
        count = oasis_bridge.import_oasis_sqlite(s, oasis_db_path, run_id, user_id_map, default_event_id)
    except ValueError as err:
        raise HTTPException(404, str(err))
    return {"synced_posts": count, "run_id": run_id}


# ---------- Simulation Batch Write Endpoints (Posts, Actions, Injections) ----------

@api.post("/runs/{run_id}/posts/batch", response_model=BatchWriteOut, status_code=201)
def batch_insert_posts(run_id: int, body: PostBatchIn, s: Session = Depends(get_session)):
    """Batch-insert simulation posts. Rejects any post missing both event_id and injection_id."""
    run = s.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")

    event_ids = {item.event_id for item in body.items if item.event_id}
    if event_ids:
        existing_events = set(s.scalars(select(Event.id).where(Event.id.in_(event_ids))).all())
        missing_events = event_ids - existing_events
        if missing_events:
            raise HTTPException(400, f"Referenced event_id(s) do not exist: {sorted(missing_events)}")

    injection_ids = {item.injection_id for item in body.items if item.injection_id is not None}
    if injection_ids:
        existing_injs = set(s.scalars(select(Injection.id).where(Injection.id.in_(injection_ids))).all())
        missing_injs = injection_ids - existing_injs
        if missing_injs:
            raise HTTPException(400, f"Referenced injection_id(s) do not exist: {sorted(missing_injs)}")

    posts = [
        Post(
            id=item.id,
            run_id=run_id,
            persona_id=item.persona_id,
            event_id=item.event_id,
            injection_id=item.injection_id,
            parent_id=item.parent_id,
            post_type=item.post_type,
            category=item.category,
            narrative=item.narrative,
            text=item.text,
            is_synthetic=item.is_synthetic,
            sim_time=item.sim_time,
        )
        for item in body.items
    ]

    try:
        s.add_all(posts)
        s.commit()
    except IntegrityError as err:
        s.rollback()
        raise HTTPException(400, f"Database integrity error during post batch insert: {err.orig}")

    reports.evaluate_run_coverage(s, run)
    return {"inserted": len(posts), "run_id": run_id}


@api.post("/runs/{run_id}/actions/batch", response_model=BatchWriteOut, status_code=201)
def batch_insert_actions(run_id: int, body: ActionBatchIn, s: Session = Depends(get_session)):
    """Batch-insert non-post simulation interactions (likes, reposts, follows)."""
    run = s.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")

    actions = [
        Action(
            run_id=run_id,
            persona_id=item.persona_id,
            action_type=item.action_type,
            target_post_id=item.target_post_id,
            target_persona_id=item.target_persona_id,
            sim_time=item.sim_time,
        )
        for item in body.items
    ]

    try:
        s.add_all(actions)
        s.commit()
    except IntegrityError as err:
        s.rollback()
        raise HTTPException(400, f"Database integrity error during action batch insert: {err.orig}")

    return {"inserted": len(actions), "run_id": run_id}


@api.post("/scenarios/{scenario_id}/injections", response_model=InjectionOut, status_code=201)
def create_injection(scenario_id: int, body: InjectionCreate, s: Session = Depends(get_session)):
    sc = s.get(Scenario, scenario_id)
    if not sc:
        raise HTTPException(404, "Scenario not found")
    inj = Injection(
        scenario_id=sc.id,
        run_id=body.run_id,
        category=body.category,
        narrative=body.narrative,
        text=body.text,
        sim_time=body.sim_time or datetime.now(timezone.utc),
    )
    s.add(inj)
    s.commit()
    s.refresh(inj)
    return inj


@api.post("/scenarios/{scenario_id}/injections/batch", response_model=BatchWriteOut, status_code=201)
def batch_insert_injections(scenario_id: int, body: InjectionBatchIn, s: Session = Depends(get_session)):
    """Batch-insert trainer campaign messages or background noise injections."""
    sc = s.get(Scenario, scenario_id)
    if not sc:
        raise HTTPException(404, "Scenario not found")

    now_utc = datetime.now(timezone.utc)
    injections = [
        Injection(
            scenario_id=sc.id,
            run_id=item.run_id,
            category=item.category,
            narrative=item.narrative,
            text=item.text,
            sim_time=item.sim_time or now_utc,
        )
        for item in body.items
    ]

    try:
        s.add_all(injections)
        s.commit()
    except IntegrityError as err:
        s.rollback()
        raise HTTPException(400, f"Database integrity error during injection batch insert: {err.orig}")

    return {"inserted": len(injections), "scenario_id": sc.id}


# ---------- Events (Screen 4) ----------

@api.get("/events", response_model=PageOut[EventOut])
def list_events(
    source: str | None = None,
    country: str | None = None,
    event_type: str | None = None,
    start: date | None = None,
    end: date | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
    s: Session = Depends(get_session),
):
    limit = min(limit, 500)
    q = select(Event)
    if source:
        q = q.where(Event.source == source)
    if country:
        q = q.where(Event.country == country)
    if event_type:
        q = q.where(Event.event_type == event_type)
    if start:
        q = q.where(Event.event_date >= start)
    if end:
        q = q.where(Event.event_date <= end)
    if search:
        term = f"%{search}%"
        q = q.where(
            Event.actor1.ilike(term)
            | Event.actor2.ilike(term)
            | Event.location.ilike(term)
            | Event.event_type.ilike(term)
        )

    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = s.scalars(q.order_by(Event.event_date.desc()).limit(limit).offset(offset)).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [_event(e) for e in rows]}


@api.get("/events/{event_id}", response_model=EventDetailOut)
def get_event(event_id: str, s: Session = Depends(get_session)):
    e = s.get(Event, event_id)
    if not e:
        raise HTTPException(404, "Event not found")
    posts = s.scalar(select(func.count()).where(Post.event_id == event_id)) or 0
    return {**_event(e), "linked_posts": posts, "raw": e.raw}


# ---------- Ingestion ----------

class GdeltIngest(BaseModel):
    timestamp: str | None = None
    country: str | None = None
    root_codes: list[str] | None = None


class AcledIngest(BaseModel):
    country: str
    start: date
    end: date
    limit: int = 5000


@api.post("/ingest/gdelt")
def ingest_gdelt(body: GdeltIngest, s: Session = Depends(get_session)):
    return {"ingested": ingest.ingest_gdelt(s, body.timestamp, body.country, body.root_codes)}


@api.post("/ingest/acled")
def ingest_acled(body: AcledIngest, s: Session = Depends(get_session)):
    try:
        n = ingest.ingest_acled(s, body.country, body.start.isoformat(), body.end.isoformat(), body.limit)
    except RuntimeError as err:
        raise HTTPException(400, str(err))
    return {"ingested": n}


# ---------- Feed & Posts (Screens 1 & 2) ----------

@api.get("/posts", response_model=PageOut[PostOut])
def list_posts(
    run_id: int | None = None,
    persona_id: str | None = None,
    persona_type: str | None = None,
    event_id: str | None = None,
    narrative: str | None = None,
    source: str | None = None,
    category: str | None = None,
    post_type: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
    s: Session = Depends(get_session),
):
    limit = min(limit, 500)
    q = (
        select(Post, Persona, Event)
        .join(Persona, Post.persona_id == Persona.id)
        .outerjoin(Event, Post.event_id == Event.id)
    )
    if run_id is not None:
        q = q.where(Post.run_id == run_id)
    if persona_id:
        q = q.where(Post.persona_id == persona_id)
    if persona_type:
        q = q.where(Persona.persona_type == persona_type)
    if event_id:
        q = q.where(Post.event_id == event_id)
    if narrative:
        q = q.where(Post.narrative == narrative)
    if source:
        q = q.where(Event.source == source)
    if category:
        q = q.where(Post.category == category)
    if post_type:
        q = q.where(Post.post_type == post_type)
    if start:
        q = q.where(Post.sim_time >= start)
    if end:
        q = q.where(Post.sim_time <= end)

    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = s.execute(q.order_by(Post.sim_time.desc()).limit(limit).offset(offset)).all()
    counts = _engagement_counts(s, [p.id for p, _, _ in rows])
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_post(p, u, ev, counts.get(p.id)) for p, u, ev in rows],
    }


@api.get("/posts/{post_id}")
def get_post_detail(post_id: str, s: Session = Depends(get_session)):
    """Screen 2: Full post metadata, originating event card, and direct replies."""
    row = s.execute(
        select(Post, Persona, Event)
        .join(Persona, Post.persona_id == Persona.id)
        .outerjoin(Event, Post.event_id == Event.id)
        .where(Post.id == post_id)
    ).first()
    if not row:
        raise HTTPException(404, "Post not found")

    p, u, ev = row
    reply_rows = s.execute(
        select(Post, Persona, Event)
        .join(Persona, Post.persona_id == Persona.id)
        .outerjoin(Event, Post.event_id == Event.id)
        .where(Post.parent_id == post_id)
        .order_by(Post.sim_time.asc())
    ).all()

    all_ids = [p.id] + [rp.id for rp, _, _ in reply_rows]
    counts = _engagement_counts(s, all_ids)

    return {
        "post": _post(p, u, ev, counts.get(p.id)),
        "originating_event": _event(ev) if ev else None,
        "replies": [_post(rp, ru, rev, counts.get(rp.id)) for rp, ru, rev in reply_rows],
    }


@api.get("/posts/{post_id}/trace")
def trace_post(post_id: str, s: Session = Depends(get_session)):
    """Trace a post up its parent chain to the originating GDELT/ACLED event or injection."""
    chain = []
    visited = set()
    curr_id = post_id

    while curr_id and curr_id not in visited:
        visited.add(curr_id)
        row = s.execute(
            select(Post, Persona, Event)
            .join(Persona, Post.persona_id == Persona.id)
            .outerjoin(Event, Post.event_id == Event.id)
            .where(Post.id == curr_id)
        ).first()
        if not row:
            if curr_id == post_id:
                raise HTTPException(404, "Post not found")
            break
        p, u, ev = row
        chain.append(_post(p, u, ev))
        curr_id = p.parent_id

    root_post = s.get(Post, chain[-1]["id"])
    origin_event = s.get(Event, root_post.event_id) if root_post and root_post.event_id else None
    origin_injection = s.get(Injection, root_post.injection_id) if root_post and root_post.injection_id else None

    return {
        "post_id": post_id,
        "thread_chain": list(reversed(chain)),
        "originating_event": (
            {**_event(origin_event), "source_id": origin_event.source_id}
            if origin_event
            else None
        ),
        "originating_injection": (
            {
                "id": origin_injection.id,
                "narrative": origin_injection.narrative,
                "text": origin_injection.text,
                "sim_time": origin_injection.sim_time,
            }
            if origin_injection
            else None
        ),
    }


# ---------- Personas (Screen 3) ----------

@api.post("/personas/import", status_code=201)
def import_personas(
    agents: list[PersonaAgentIn],
    scenario_id: int | None = None,
    s: Session = Depends(get_session),
):
    """Bulk-import PM persona JSON definitions (like test_agent_PER-0217.json)."""
    saved = [
        oasis_bridge.upsert_persona_from_json(s, a.model_dump(), scenario_id=scenario_id).id
        for a in agents
    ]
    return {"imported": len(saved), "persona_ids": saved}


@api.get("/personas", response_model=PageOut[PersonaSummary])
def list_personas(
    persona_type: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
    s: Session = Depends(get_session),
):
    limit = min(limit, 500)
    q = select(Persona)
    if persona_type:
        q = q.where(Persona.persona_type == persona_type)
    if search:
        term = f"%{search}%"
        q = q.where(
            Persona.name.ilike(term)
            | Persona.handle.ilike(term)
            | Persona.id.ilike(term)
        )

    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = s.scalars(q.order_by(Persona.id.asc()).limit(limit).offset(offset)).all()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


@api.get("/personas/{persona_id}", response_model=PersonaDetailOut)
def get_persona_detail(
    persona_id: str,
    run_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
    s: Session = Depends(get_session),
):
    """Screen 3: Full PM persona structure + activity history."""
    p = s.get(Persona, persona_id)
    if not p:
        raise HTTPException(404, "Persona not found")

    q = select(Post, Event).outerjoin(Event, Post.event_id == Event.id).where(Post.persona_id == persona_id)
    if run_id is not None:
        q = q.where(Post.run_id == run_id)

    total_posts = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = s.execute(q.order_by(Post.sim_time.desc()).limit(min(limit, 500)).offset(offset)).all()
    counts = _engagement_counts(s, [post.id for post, _ in rows])

    return {
        "id": p.id,
        "synthetic": p.synthetic,
        "profile": {
            "name": p.name,
            "handle": p.handle,
            "category": p.persona_type,
            "bio": p.bio,
        },
        "demographics": p.demographics or {"region": p.region, "language": p.language},
        "traits": p.traits or {},
        "voice": p.voice,
        "behavior_rules": p.behavior_rules or [],
        "activity": p.activity or {},
        "network": p.network or {
            "initial_following": p.initial_following,
            "initial_followers": p.initial_followers,
        },
        "total_posts": total_posts,
        "posts": [_post(post, p, ev, counts.get(post.id)) for post, ev in rows],
    }


# ---------- Audits ----------

@api.get("/runs/{run_id}/audit", response_model=PageOut[AuditLogOut])
def get_run_audit(
    run_id: int,
    persona_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    s: Session = Depends(get_session),
):
    limit = min(limit, 500)
    q = select(AuditLog).where(AuditLog.run_id == run_id)
    if persona_id:
        q = q.where(AuditLog.persona_id == persona_id)
    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = s.scalars(q.order_by(AuditLog.id.asc()).limit(limit).offset(offset)).all()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


@api.get("/posts/{post_id}/audit", response_model=list[AuditLogOut])
def get_post_audit(post_id: str, s: Session = Depends(get_session)):
    rows = s.scalars(select(AuditLog).where(AuditLog.post_id == post_id)).all()
    if not rows:
        raise HTTPException(404, "No audit records found for this post")
    return rows


# Mount at both /api (design doc spec) and root "" (backward compatibility for test_api.py)
app.include_router(api, prefix="/api")
app.include_router(api, include_in_schema=False)