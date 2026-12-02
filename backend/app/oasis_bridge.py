import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy.orm import Session

from .models import Action, Persona, Post, Run
from .reports import evaluate_run_coverage
from .schemas import PersonaAgentIn


def upsert_persona_from_json(s: Session, data: dict, scenario_id: int | None = None) -> Persona:
    """Validate and save a PM persona JSON (like test_agent_PER-0217.json) into the DB."""
    agent = PersonaAgentIn.model_validate(data)
    persona = s.get(Persona, agent.id) or Persona(id=agent.id)

    persona.scenario_id = scenario_id
    persona.synthetic = agent.synthetic
    persona.name = agent.profile.name
    persona.handle = agent.profile.handle
    persona.persona_type = agent.profile.category
    persona.bio = agent.profile.bio
    persona.region = agent.demographics.region
    persona.language = agent.demographics.language
    persona.initial_following = agent.network.initial_following
    persona.initial_followers = agent.network.initial_followers
    persona.demographics = agent.demographics.model_dump()
    persona.traits = agent.traits.model_dump()
    persona.voice = agent.voice
    persona.behavior_rules = agent.behavior_rules
    persona.activity = agent.activity.model_dump()
    persona.network = agent.network.model_dump()

    s.merge(persona)
    s.commit()
    return persona


def build_oasis_system_prompt(p: Persona) -> str:
    """Compile the 5-layer persona prompt string expected by OASIS agents."""
    rules = " ".join(p.behavior_rules or [])
    interests = ", ".join((p.traits or {}).get("interests", []))
    stance = (p.traits or {}).get("stance", "neutral")
    tone = (p.traits or {}).get("tone", "conversational")

    return (
        f"You are {p.name} ({p.handle}), a {p.persona_type} account in a simulated feed. "
        f"Bio: {p.bio or ''}. "
        f"Stance: {stance}. Tone: {tone}. Interests: {interests}. "
        f"Voice guidelines: {p.voice or ''} "
        f"Behavior rules: {rules} "
        f"Output only in-character social media text under 280 characters."
    ).strip()


def export_personas_for_oasis(s: Session, output_csv_path: str, scenario_id: int | None = None) -> int:
    """Generate the CSV profile input file used to initialize OASIS SocialAgent instances."""
    q = s.query(Persona)
    if scenario_id is not None:
        q = q.filter(Persona.scenario_id == scenario_id)
    personas = q.all()

    Path(output_csv_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "user_id",
                "username",
                "name",
                "bio",
                "persona_type",
                "user_char",
                "action_probabilities",
                "following_count",
                "followers_count",
            ],
        )
        writer.writeheader()
        for idx, p in enumerate(personas):
            writer.writerow({
                "user_id": idx,
                "username": p.handle.lstrip("@"),
                "name": p.name,
                "bio": p.bio or "",
                "persona_type": p.persona_type,
                "user_char": build_oasis_system_prompt(p),
                "action_probabilities": json.dumps((p.activity or {}).get("action_probabilities", {})),
                "following_count": p.initial_following,
                "followers_count": p.initial_followers,
            })
    return len(personas)


def import_oasis_sqlite(
    s: Session,
    oasis_db_path: str,
    run_id: int,
    user_id_map: dict[int, str],
    default_event_id: str,
) -> int:
    """
    Ingest posts/replies and likes/reposts from an OASIS SQLite runtime DB into the API database.
    `user_id_map` maps OASIS integer user_id -> Persona.id (e.g., {0: 'PER-0217'}).
    """
    run = s.get(Run, run_id)
    if not run:
        raise ValueError(f"Run {run_id} not found")

    conn = sqlite3.connect(oasis_db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # OASIS standard 'post' table: post_id, user_id, content, created_at, original_post_id / quote_content
    cur.execute("SELECT * FROM post ORDER BY created_at ASC, post_id ASC")
    oasis_posts = cur.fetchall()

    imported = 0
    for row in oasis_posts:
        oasis_pid = row["post_id"]
        persona_id = user_id_map.get(row["user_id"], f"PER-{row['user_id']:04d}")
        parent_oasis_id = row["original_post_id"] if "original_post_id" in row.keys() else None
        parent_id = f"PST-{run_id}-{parent_oasis_id:06d}" if parent_oasis_id else None

        created_raw = row["created_at"]
        sim_time = (
            datetime.fromisoformat(created_raw)
            if isinstance(created_raw, str)
            else datetime.now(timezone.utc)
        )

        post = Post(
            id=f"PST-{run_id}-{oasis_pid:06d}",
            run_id=run_id,
            persona_id=persona_id,
            event_id=default_event_id,
            parent_id=parent_id,
            post_type="reply" if parent_id else "post",
            category="news",
            narrative="#SimulatedFeed",
            text=row["content"],
            is_synthetic=True,
            sim_time=sim_time,
        )
        s.merge(post)
        imported += 1

    # Import likes / reposts from OASIS 'trace' table if present
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "trace" in tables:
        cur.execute("SELECT * FROM trace WHERE action IN ('like_post', 'repost')")
        for tr in cur.fetchall():
            info = json.loads(tr["info"]) if tr["info"] else {}
            target_oasis_pid = info.get("post_id")
            if target_oasis_pid is not None:
                s.add(
                    Action(
                        run_id=run_id,
                        persona_id=user_id_map.get(tr["user_id"], f"PER-{tr['user_id']:04d}"),
                        action_type="repost" if tr["action"] == "repost" else "like",
                        target_post_id=f"PST-{run_id}-{int(target_oasis_pid):06d}",
                        sim_time=datetime.now(timezone.utc),
                    )
                )

    conn.close()
    s.commit()
    evaluate_run_coverage(s, run)
    return imported