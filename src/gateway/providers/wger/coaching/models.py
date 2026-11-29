"""Typed models for the coaching strategy and recovery check-ins.

Nothing here takes a name, an email address or a birthdate: the assessment holds an age in years,
a coarse sex and a height, and everything else points at wger records by id. Every model rejects
unknown fields (``extra="forbid"``), so a client cannot smuggle in an owner or an id.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


class Strict(BaseModel):
    """Base of every coaching model.

    ``null`` for a field that has a non-null default (a list, a flag, a priority) means "use the
    default", exactly like omitting it: MCP clients commonly send ``null`` for an optional they
    have no value for. A required field sent as ``null`` is still rejected, and a field that is
    nullable keeps ``null`` as its own value (e.g. ``None`` = "leave unchanged").
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _null_means_default(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        drop = [
            key
            for key, value in data.items()
            if value is None
            and (field := cls.model_fields.get(key)) is not None
            and not field.is_required()
            and (field.default_factory is not None or field.default is not None)
        ]
        return {k: v for k, v in data.items() if k not in drop} if drop else data


def _known_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown timezone '{value}': use an IANA name") from None
    return value


IanaZone = Annotated[str, Field(max_length=64), AfterValidator(_known_zone)]
Weekday = Annotated[int, Field(ge=1, le=7, description="ISO weekday: 1 = Monday ... 7 = Sunday.")]
Scale5 = Annotated[int, Field(ge=1, le=5)]
IdempotencyKey = Annotated[
    str,
    Field(
        min_length=8,
        max_length=128,
        description=(
            "Required client-chosen key (a UUID is fine). Resending the same request with the "
            "same key never applies it twice: you get the first result back. A different request "
            "needs a new key."
        ),
    ),
]


# --- assessment (personal: stored encrypted, only in Capella) -------------------------------------


class Demographics(Strict):
    age_years: int | None = Field(None, ge=10, le=110, description="Age in whole years.")
    sex: Literal["female", "male", "other"] | None = None
    height_cm: float | None = Field(None, gt=50, le=260)


class Experience(Strict):
    level: Literal["beginner", "novice", "intermediate", "advanced"] | None = None
    years_training: float | None = Field(None, ge=0, le=80)
    notes: str | None = Field(None, max_length=500, description="E.g. returning after a break.")


class Lifestyle(Strict):
    occupation_activity: Literal["sedentary", "light", "moderate", "heavy"] | None = None
    typical_sleep_hours: float | None = Field(None, ge=0, le=16)
    stress_level: Scale5 | None = None
    timezone: IanaZone | None = Field(
        None,
        description="IANA timezone, e.g. 'America/Toronto'. The context uses it to decide which "
        "date 'today' is and which nutrition plan and workouts are current.",
    )
    notes: str | None = Field(None, max_length=500)


class Preferences(Strict):
    equipment_ids: list[Annotated[int, Field(ge=1)]] | None = Field(
        None, max_length=100, description="wger equipment ids the user has access to."
    )
    preferred_exercise_ids: list[Annotated[int, Field(ge=1)]] | None = Field(None, max_length=200)
    avoided_exercise_ids: list[Annotated[int, Field(ge=1)]] | None = Field(None, max_length=200)
    available_weekdays: list[Weekday] | None = Field(None, max_length=7)
    session_minutes_max: int | None = Field(None, ge=10, le=300)
    notes: str | None = Field(None, max_length=500)


class Limitation(Strict):
    area: str = Field(..., min_length=1, max_length=100, description="E.g. 'left shoulder'.")
    severity: Literal["mild", "moderate", "severe"] | None = None
    avoid_exercise_ids: list[Annotated[int, Field(ge=1)]] | None = Field(None, max_length=100)
    avoid_muscle_ids: list[Annotated[int, Field(ge=1)]] | None = Field(None, max_length=50)
    notes: str | None = Field(None, max_length=500)


class Assessment(Strict):
    demographics: Demographics | None = None
    experience: Experience | None = None
    lifestyle: Lifestyle | None = None
    preferences: Preferences | None = None
    limitations: list[Limitation] | None = Field(
        None, max_length=30, description="Replaces the whole list when given."
    )


# --- goals and strategies ---------------------------------------------------------------------

GoalMetric = Literal[
    "body_weight",
    "body_fat_percent",
    "exercise_e1rm",
    "exercise_weight",
    "weekly_sessions",
    "weekly_volume",
    "measurement",
    "custom",
]


class Goal(Strict):
    metric: GoalMetric
    label: str | None = Field(None, max_length=100, description="Required for metric 'custom'.")
    exercise_id: int | None = Field(None, ge=1, description="wger exercise id (exercise metrics).")
    measurement_category_id: str | None = Field(
        None,
        pattern=UUID_PATTERN,
        description="wger measurement category id (metric 'measurement').",
    )
    baseline: float | None = Field(None, description="Where the user started; omit if unknown.")
    target: float
    unit: str | None = Field(None, max_length=20, description="E.g. kg, lb, %, sessions.")
    priority: int = Field(3, ge=1, le=5, description="1 = most important.")
    target_date: date | None = None

    @model_validator(mode="after")
    def _references(self) -> Goal:
        if self.metric in ("exercise_e1rm", "exercise_weight") and self.exercise_id is None:
            raise ValueError(f"goal metric '{self.metric}' needs exercise_id")
        if self.metric == "measurement" and self.measurement_category_id is None:
            raise ValueError("goal metric 'measurement' needs measurement_category_id")
        if self.metric == "custom" and not self.label:
            raise ValueError("goal metric 'custom' needs a label")
        return self


class Intensity(Strict):
    rir_min: float | None = Field(None, ge=0, le=5)
    rir_max: float | None = Field(None, ge=0, le=5)
    percent_1rm_min: float | None = Field(None, ge=0, le=120)
    percent_1rm_max: float | None = Field(None, ge=0, le=120)


class Volume(Strict):
    sets_per_muscle_per_week_min: int | None = Field(None, ge=0, le=100)
    sets_per_muscle_per_week_max: int | None = Field(None, ge=0, le=100)
    total_sets_per_session_max: int | None = Field(None, ge=0, le=200)


class ProgressionPhase(Strict):
    name: str = Field(..., min_length=1, max_length=60)
    weeks: int = Field(..., ge=1, le=52)
    focus: str | None = Field(None, max_length=200)
    volume_change_percent: float | None = Field(None, ge=-100, le=500)
    notes: str | None = Field(None, max_length=200)


class TrainingStrategy(Strict):
    frequency_per_week: int | None = Field(None, ge=1, le=7)
    session_minutes: int | None = Field(None, ge=10, le=300)
    split: (
        Literal["full_body", "upper_lower", "push_pull_legs", "body_part", "hybrid", "custom"]
        | None
    ) = None
    intensity: Intensity | None = None
    volume: Volume | None = None
    progression_phases: list[ProgressionPhase] | None = Field(None, max_length=20)
    notes: str | None = Field(None, max_length=500)


class CardioStrategy(Strict):
    frequency_per_week: int | None = Field(None, ge=0, le=14)
    session_minutes: int | None = Field(None, ge=5, le=300)
    intensity: Literal["low", "moderate", "high", "interval"] | None = None
    modalities: list[Annotated[str, Field(max_length=40)]] | None = Field(None, max_length=10)
    progression: str | None = Field(None, max_length=500)


class NutritionStrategy(Strict):
    calories_kcal: float | None = Field(None, ge=0, le=10000)
    protein_g: float | None = Field(None, ge=0, le=1000)
    carbohydrates_g: float | None = Field(None, ge=0, le=2000)
    fat_g: float | None = Field(None, ge=0, le=1000)
    fibre_g: float | None = Field(None, ge=0, le=300)
    wger_nutrition_plan_id: str | None = Field(
        None, pattern=UUID_PATTERN, description="Link to a wger nutrition plan; not copied."
    )
    notes: str | None = Field(None, max_length=500)


class RecoveryStrategy(Strict):
    sleep_hours: float | None = Field(None, ge=0, le=16)
    rest_days_per_week: int | None = Field(None, ge=0, le=7)
    daily_steps: int | None = Field(None, ge=0, le=100000)
    weekly_active_minutes: int | None = Field(None, ge=0, le=5000)
    deload_every_weeks: int | None = Field(None, ge=1, le=52)
    notes: str | None = Field(None, max_length=500)


class AdjustmentRule(Strict):
    """A rule the client may follow when deciding changes. The gateway never evaluates it."""

    condition: str = Field(..., min_length=1, max_length=300)
    metric: str | None = Field(None, max_length=60)
    operator: Literal["lt", "lte", "gt", "gte", "eq"] | None = None
    threshold: float | None = None
    window_days: int | None = Field(None, ge=1, le=365)
    permitted_adjustment: str = Field(..., min_length=1, max_length=300)
    max_change_percent: float | None = Field(None, ge=0, le=100)


SECTIONS = (
    "assessment",
    "goals",
    "training_strategy",
    "cardio_strategy",
    "nutrition_strategy",
    "recovery_strategy",
    "adjustment_rules",
    "review_frequency_days",
)
Section = Literal[
    "assessment",
    "goals",
    "training_strategy",
    "cardio_strategy",
    "nutrition_strategy",
    "recovery_strategy",
    "adjustment_rules",
    "review_frequency_days",
]


class StrategyContent(Strict):
    """The full strategy as stored (and returned by the context)."""

    assessment: Assessment | None = None
    goals: list[Goal] = Field(default_factory=list, max_length=30)
    training_strategy: TrainingStrategy | None = None
    cardio_strategy: CardioStrategy | None = None
    nutrition_strategy: NutritionStrategy | None = None
    recovery_strategy: RecoveryStrategy | None = None
    adjustment_rules: list[AdjustmentRule] = Field(default_factory=list, max_length=30)
    review_frequency_days: int | None = Field(None, ge=1, le=365)


def normalize(content: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalise a content dict (defaults filled, ``None`` kept)."""
    return StrategyContent.model_validate(content).model_dump(mode="json")


class SaveStrategyInput(Strict):
    expected_version: int = Field(
        ...,
        ge=0,
        description="The strategy version you read (0 for the first save). A mismatch is a "
        "version_conflict: read the context again and retry.",
    )
    effective_from: datetime | None = Field(None, description="Defaults to now (UTC).")
    assessment: Assessment | None = Field(
        None, description="Merged into the stored assessment: only the fields you pass change."
    )
    goals: list[Goal] | None = Field(None, max_length=30, description="Replaces the whole list.")
    training_strategy: TrainingStrategy | None = None
    cardio_strategy: CardioStrategy | None = None
    nutrition_strategy: NutritionStrategy | None = None
    recovery_strategy: RecoveryStrategy | None = None
    adjustment_rules: list[AdjustmentRule] | None = Field(
        None, max_length=30, description="Replaces the whole list."
    )
    review_frequency_days: int | None = Field(None, ge=1, le=365)
    clear_sections: list[Section] = Field(
        default_factory=list,
        description="Sections to remove entirely. This is the only way to remove data: omitted "
        "or null fields (at any depth) mean 'leave as is'. Optional; omit it when clearing "
        "nothing.",
    )
    reason: str = Field(..., min_length=1, max_length=500, description="Why this version exists.")
    idempotency_key: IdempotencyKey

    @model_validator(mode="after")
    def _no_clash(self) -> SaveStrategyInput:
        given = {name for name in self.model_fields_set if getattr(self, name) is not None}
        clash = set(self.clear_sections) & given
        if clash:
            raise ValueError(f"cannot both set and clear: {sorted(clash)}")
        return self


class SaveStrategyResult(BaseModel):
    strategy_id: str
    version: int
    effective_from: str
    previous_version: int | None
    status: Literal["created", "updated", "unchanged", "already_applied"]
    changed_sections: list[str]


# --- check-ins (recovery data wger has no place for) ----------------------------------------------

CHECKIN_FIELDS = (
    "sleep_hours",
    "sleep_quality",
    "stress",
    "soreness",
    "energy",
    "resting_hr",
    "hrv_ms",
    "steps",
    "sore_muscle_ids",
)
CheckinField = Literal[
    "sleep_hours",
    "sleep_quality",
    "stress",
    "soreness",
    "energy",
    "resting_hr",
    "hrv_ms",
    "steps",
    "sore_muscle_ids",
    "notes",
]


class LogCheckinInput(Strict):
    timezone: IanaZone | None = Field(
        None,
        description="IANA timezone deciding which date 'today' is when day is omitted. Defaults "
        "to the timezone saved in the strategy assessment, else UTC.",
    )
    day: date | None = Field(
        None, description="Date of the check-in (YYYY-MM-DD); defaults to today in the timezone."
    )
    sleep_hours: float | None = Field(None, ge=0, le=24)
    sleep_quality: Scale5 | None = Field(None, description="1 = poor ... 5 = excellent.")
    stress: Scale5 | None = Field(None, description="1 = calm ... 5 = very stressed.")
    soreness: Scale5 | None = Field(None, description="1 = none ... 5 = severe.")
    energy: Scale5 | None = Field(None, description="1 = drained ... 5 = great.")
    resting_hr: int | None = Field(None, ge=20, le=250)
    hrv_ms: float | None = Field(None, ge=0, le=500)
    steps: int | None = Field(None, ge=0, le=200000)
    sore_muscle_ids: list[Annotated[int, Field(ge=1)]] | None = Field(
        None, max_length=30, description="wger muscle ids."
    )
    notes: str | None = Field(None, max_length=1000, description="Stored encrypted.")
    clear_fields: list[CheckinField] = Field(default_factory=list)
