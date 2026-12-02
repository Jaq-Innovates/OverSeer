from datetime import date, datetime
from typing import Generic, TypeVar
from pydantic import BaseModel, ConfigDict, Field, model_validator

T = TypeVar("T")


# ---------- Scenarios & Runs ----------

class FeedRatios(BaseModel):
    campaign: int = Field(20, ge=0, le=100)
    news: int = Field(50, ge=0, le=100)
    background: int = Field(30, ge=0, le=100)

    @model_validator(mode="after")
    def check_total_100(self):
        if self.campaign + self.news + self.background != 100:
            raise ValueError("Feed ratios (campaign + news + background) must sum to 100%")
        return self


class ScenarioCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    countries: list[str] = Field(default_factory=lambda: ["US"])
    region: str | None = None
    start_date: date
    end_date: date
    sources: list[str] = Field(default_factory=lambda: ["gdelt", "acled"])
    persona_count: int = Field(1000, ge=1)
    persona_mix: dict[str, int] = Field(
        default_factory=lambda: {
            "Local resident": 45,
            "Journalist": 10,
            "Media organization": 5,
            "Government": 10,
            "Civil society": 15,
            "Commentator": 15,
        }
    )
    posting_volume: int = Field(25000, ge=1)
    volatility: float = Field(0.5, ge=0.0, le=1.0)
    sim_speed: str = "1 day / min"
    feed_ratios: FeedRatios = Field(default_factory=FeedRatios)
    random_seed: int = 4821

    @model_validator(mode="after")
    def check_dates(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self


class ScenarioOut(BaseModel):
    id: int
    name: str
    countries: list[str]
    region: str | None
    start_date: date
    end_date: date
    sources: list[str]
    persona_count: int
    persona_mix: dict[str, int]
    posting_volume: int
    volatility: float
    sim_speed: str
    feed_ratios: dict[str, int]
    random_seed: int
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class RunOut(BaseModel):
    id: int
    scenario_id: int
    seed: int
    model_version: str
    status: str
    events_ingested: int
    personas_created: int
    posts_generated: int
    traceability_pct: float
    metadata_coverage_pct: float
    error_message: str | None = None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------- Injections ----------

class InjectionCreate(BaseModel):
    run_id: int | None = None
    category: str = Field("campaign", pattern="^(campaign|background)$")
    narrative: str = Field(..., min_length=1, max_length=80)
    text: str = Field(..., min_length=1, max_length=500)
    sim_time: datetime | None = None


class InjectionBatchIn(BaseModel):
    items: list[InjectionCreate] = Field(..., min_length=1)


class InjectionOut(BaseModel):
    id: int
    scenario_id: int
    run_id: int | None
    category: str
    narrative: str
    text: str
    sim_time: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------- Simulation Write Schemas (Posts & Actions Batch) ----------

class PostCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=32)
    persona_id: str = Field(..., min_length=1, max_length=32)
    event_id: str | None = None
    injection_id: int | None = None
    parent_id: str | None = None
    post_type: str = Field("post", pattern="^(post|reply|repost)$")
    category: str = Field("news", pattern="^(campaign|news|background)$")
    narrative: str | None = Field(None, max_length=80)
    text: str = Field(..., min_length=1)
    is_synthetic: bool = True
    sim_time: datetime

    @model_validator(mode="after")
    def require_traceability_origin(self):
        has_event = bool(self.event_id and self.event_id.strip())
        has_injection = self.injection_id is not None
        if not has_event and not has_injection:
            raise ValueError(
                f"Post '{self.id}' rejected: every post must include either 'event_id' or 'injection_id' for 100% traceability."
            )
        return self


class PostBatchIn(BaseModel):
    items: list[PostCreate] = Field(..., min_length=1)


class ActionCreate(BaseModel):
    persona_id: str = Field(..., min_length=1, max_length=32)
    action_type: str = Field(..., pattern="^(like|repost|follow|unfollow)$")
    target_post_id: str | None = None
    target_persona_id: str | None = None
    sim_time: datetime

    @model_validator(mode="after")
    def check_target(self):
        if self.action_type in ("like", "repost") and not self.target_post_id:
            raise ValueError(f"Action '{self.action_type}' requires 'target_post_id'.")
        if self.action_type in ("follow", "unfollow") and not self.target_persona_id:
            raise ValueError(f"Action '{self.action_type}' requires 'target_persona_id'.")
        return self


class ActionBatchIn(BaseModel):
    items: list[ActionCreate] = Field(..., min_length=1)


class BatchWriteOut(BaseModel):
    inserted: int
    run_id: int | None = None
    scenario_id: int | None = None


# ---------- Events ----------

class EventSummary(BaseModel):
    id: str
    label: str


class EventOut(BaseModel):
    id: str
    source: str
    event_date: date
    event_type: str | None = None
    sub_event_type: str | None = None
    actor1: str | None = None
    actor2: str | None = None
    country: str | None = None
    location: str | None = None
    lat: float | None = None
    lon: float | None = None
    fatalities: int | None = None
    tone: float | None = None
    source_url: str | None = None
    notes: str | None = None


class EventDetailOut(EventOut):
    linked_posts: int
    raw: dict


# ---------- Personas (PM / OASIS Format) ----------

class PersonaProfileIn(BaseModel):
    name: str
    handle: str
    category: str
    bio: str | None = None


class PersonaDemographicsIn(BaseModel):
    region: str | None = None
    language: str = "en"
    audience: str | None = None


class PersonaTraitsIn(BaseModel):
    stance: str | float | None = None
    tone: str | None = None
    interests: list[str] = Field(default_factory=list)
    reacts_to_event_types: list[str] = Field(default_factory=list)


class PersonaActivityIn(BaseModel):
    posts_per_day: dict[str, int] = Field(default_factory=lambda: {"min": 1, "max": 5})
    action_probabilities: dict[str, float] = Field(default_factory=dict)


class PersonaNetworkIn(BaseModel):
    follows_categories: list[str] = Field(default_factory=list)
    initial_following: int = 0
    initial_followers: int = 0


class PersonaAgentIn(BaseModel):
    """Exact schema matching PM's test_agent_PER-0217.json format."""
    id: str
    synthetic: bool = True
    profile: PersonaProfileIn
    demographics: PersonaDemographicsIn = Field(default_factory=PersonaDemographicsIn)
    traits: PersonaTraitsIn = Field(default_factory=PersonaTraitsIn)
    voice: str | None = None
    behavior_rules: list[str] = Field(default_factory=list)
    activity: PersonaActivityIn = Field(default_factory=PersonaActivityIn)
    network: PersonaNetworkIn = Field(default_factory=PersonaNetworkIn)


class PersonaSummary(BaseModel):
    id: str
    name: str
    handle: str
    persona_type: str
    model_config = ConfigDict(from_attributes=True)


# ---------- Posts, Pagination & Audits ----------

class PostOut(BaseModel):
    id: str
    run_id: int
    text: str
    timestamp: datetime
    persona: PersonaSummary
    source_event: EventSummary | None = None
    parent_id: str | None = None
    post_type: str = "post"
    category: str = "news"
    narrative: str | None = None
    synthetic: bool = True
    replies: int = 0
    reposts: int = 0
    likes: int = 0


class PersonaDetailOut(BaseModel):
    id: str
    synthetic: bool
    profile: dict
    demographics: dict
    traits: dict
    voice: str | None
    behavior_rules: list[str]
    activity: dict
    network: dict
    total_posts: int
    posts: list[PostOut]


class PageOut(BaseModel, Generic[T]):
    total: int
    limit: int
    offset: int
    next_cursor: str | None = None
    items: list[T]


class AuditLogOut(BaseModel):
    id: int
    run_id: int
    post_id: str
    persona_id: str
    event_id: str | None
    prompt: str
    model_version: str
    model_params: dict
    raw_output: str
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)