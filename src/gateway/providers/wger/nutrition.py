"""wger nutrition: plans, meals, the food diary, daily calorie targets and totals."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient

_MACROS = ("energy", "protein", "carbohydrates", "fat", "fiber")
Grams = Annotated[float, Field(gt=0, le=10000)]
Goal = Annotated[int, Field(ge=0, le=20000)]

Sex = Literal["male", "female"]
_SEX_IDS = {"male": "1", "female": "2"}
Intensity = Literal["low", "medium", "high"]
_INTENSITY_IDS = {"low": "1", "medium": "2", "high": "3"}

_ACTIVITY_FACTORS = {
    "sedentary": 1.2,
    "light": 1.375,
    "moderate": 1.55,
    "active": 1.725,
    "very_active": 1.9,
}
_GOAL_ADJUSTMENT = {"lose": -0.20, "maintain": 0.0, "gain": 0.10}
ActivityLevel = Literal["sedentary", "light", "moderate", "active", "very_active"]
GoalKind = Literal["lose", "maintain", "gain"]


class ListPlansInput(BaseModel):
    limit: int = c.limit_field(50, 200, "plans")


class PlanIdInput(BaseModel):
    plan_id: UUID = Field(..., description="Nutrition plan id from fitness_list_nutrition_plans.")


class PlanFields(BaseModel):
    description: str | None = Field(None, max_length=80, description="Plan name.")
    start: date | None = Field(None, description="First day the plan applies.")
    end: date | None = Field(None, description="Last day; omit for open-ended.")
    only_logging: bool | None = Field(
        None, description="True for a plan used only to log what was eaten (no planned meals)."
    )
    goal_energy: Goal | None = Field(None, description="Daily energy goal, kcal.")
    goal_protein: Goal | None = Field(None, description="Daily protein goal, grams.")
    goal_carbohydrates: Goal | None = Field(None, description="Daily carbohydrate goal, grams.")
    goal_fat: Goal | None = Field(None, description="Daily fat goal, grams.")
    goal_fiber: Goal | None = Field(None, description="Daily fiber goal, grams.")


class CreatePlanInput(PlanFields):
    pass


class UpdatePlanInput(PlanFields, PlanIdInput):
    pass


class CreateMealInput(BaseModel):
    plan_id: UUID = Field(..., description="Plan the meal (or recipe) belongs to.")
    name: str = Field(..., min_length=1, max_length=25, description="Meal or recipe name.")
    time: str | None = Field(
        None, pattern=r"^\d{2}:\d{2}(:\d{2})?$", description="Usual time of day, HH:MM."
    )


class MealIdInput(BaseModel):
    meal_id: UUID = Field(..., description="Meal id from fitness_create_meal or the plan.")


class AddMealIngredientInput(MealIdInput):
    ingredient_id: int = Field(
        ..., ge=1, description="Ingredient id from fitness_search_ingredients."
    )
    amount: Grams = Field(
        ..., description="Grams, or a count of the unit if weight_unit_id is set."
    )
    weight_unit_id: int | None = Field(
        None,
        ge=1,
        description="Portion unit id from fitness_list_ingredient_units; omit for grams.",
    )


class IngredientUnitsInput(BaseModel):
    ingredient_id: int = Field(
        ..., ge=1, description="Ingredient id from fitness_search_ingredients."
    )


class LogIngredientInput(BaseModel):
    plan_id: UUID = Field(..., description="Plan to log into (an only_logging plan works).")
    ingredient_id: int = Field(
        ..., ge=1, description="Ingredient id from fitness_search_ingredients."
    )
    amount: Grams = Field(
        ..., description="Grams, or a count of the unit if weight_unit_id is set."
    )
    weight_unit_id: int | None = Field(
        None,
        ge=1,
        description="Portion unit id from fitness_list_ingredient_units; omit for grams.",
    )
    when: date | datetime | None = Field(
        None, description="When it was eaten. A bare date lands at 12:00; omitted means now."
    )
    meal_id: UUID | None = Field(None, description="Meal of the plan this belongs to.")


class ListLogItemsInput(BaseModel):
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    plan_id: UUID | None = Field(None, description="Only entries of this plan.")
    limit: int = c.limit_field(100, 1000, "diary entries")


class LogItemIdInput(BaseModel):
    log_item_id: UUID = Field(..., description="Diary entry id from fitness_list_log_items.")


class UpdateLogItemInput(LogItemIdInput):
    amount: Grams | None = None
    weight_unit_id: int | None = Field(None, ge=1)
    when: date | datetime | None = None
    meal_id: UUID | None = None


class CalculateCaloriesInput(BaseModel):
    weight_kg: Annotated[float, Field(gt=20, le=400)] | None = Field(
        None, description="Body weight in kg. Defaults to the latest wger body weight entry."
    )
    height_cm: Annotated[float, Field(gt=80, le=260)] | None = Field(
        None, description="Height in cm. Defaults to the wger profile."
    )
    age: Annotated[int, Field(ge=10, le=100)] | None = Field(
        None, description="Age in years. Defaults to the wger profile's birthdate."
    )
    sex: Sex | None = Field(None, description="Defaults to the wger profile.")
    activity_level: ActivityLevel = Field("moderate", description="Typical weekly activity.")
    goal: GoalKind = Field("maintain", description="lose (-20%), maintain, or gain (+10%).")
    protein_g_per_kg: float = Field(
        1.8, ge=0.8, le=3.5, description="Protein per kg of body weight."
    )
    fat_pct_of_kcal: float = Field(25.0, ge=15, le=45, description="Share of calories from fat.")


class UpdateUserProfileInput(BaseModel):
    calories: Annotated[int, Field(ge=1500, le=5000)] | None = Field(
        None, description="Daily calorie goal, kcal."
    )
    height_cm: Annotated[int, Field(ge=140, le=230)] | None = None
    birthdate: date | None = None
    gender: Sex | None = None
    sleep_hours: Annotated[int, Field(ge=4, le=10)] | None = None
    work_hours: Annotated[int, Field(ge=1, le=15)] | None = None
    work_intensity: Intensity | None = None
    sport_hours: Annotated[int, Field(ge=1, le=30)] | None = None
    sport_intensity: Intensity | None = None
    freetime_hours: Annotated[int, Field(ge=1, le=15)] | None = None
    freetime_intensity: Intensity | None = None


class NutritionSummaryInput(BaseModel):
    when: date | None = Field(None, description="Day to total; defaults to today (server time).")
    plan_id: UUID | None = Field(None, description="Only entries of this plan.")


def _plan_fields(args: PlanFields) -> dict[str, Any]:
    return c.body(
        description=args.description,
        start=c.iso(args.start),
        end=c.iso(args.end),
        only_logging=args.only_logging,
        goal_energy=args.goal_energy,
        goal_protein=args.goal_protein,
        goal_carbohydrates=args.goal_carbohydrates,
        goal_fat=args.goal_fat,
        goal_fiber=args.goal_fiber,
    )


def list_nutrition_plans(args: ListPlansInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("nutritionplan", args.limit, ordering="-creation_date")


def get_nutrition_plan(args: PlanIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"nutritionplaninfo/{args.plan_id}")


def create_nutrition_plan(args: CreatePlanInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).post("nutritionplan", _plan_fields(args))


def update_nutrition_plan(args: UpdatePlanInput, ctx: CallContext, session: Session) -> Any:
    fields = _plan_fields(args)
    if not fields:
        c.invalid("no fields to update: pass at least one field to change")
    return c.api(ctx, session).patch(f"nutritionplan/{args.plan_id}", fields)


def delete_nutrition_plan(args: PlanIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"nutritionplan/{args.plan_id}")
    return c.deleted(plan_id=str(args.plan_id))


def create_meal(args: CreateMealInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).post(
        "meal", c.body(plan=c.uid(args.plan_id), name=args.name, time=args.time)
    )


def get_meal(args: MealIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"meal/{args.meal_id}")


def add_meal_ingredient(args: AddMealIngredientInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).post(
        "mealitem",
        c.body(
            meal=c.uid(args.meal_id),
            ingredient=args.ingredient_id,
            amount=c.decimal(args.amount),
            weight_unit=args.weight_unit_id,
        ),
    )


def list_ingredient_units(args: IngredientUnitsInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("ingredientweightunit", 100, ingredient=args.ingredient_id)


def log_ingredient(args: LogIngredientInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).post(
        "nutritiondiary",
        c.body(
            plan=c.uid(args.plan_id),
            ingredient=args.ingredient_id,
            amount=c.decimal(args.amount),
            weight_unit=args.weight_unit_id,
            datetime=c.iso(c.at_noon(args.when)),
            meal=c.uid(args.meal_id),
        ),
    )


def list_log_items(args: ListLogItemsInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate(
        "nutritiondiary",
        args.limit,
        plan=c.uid(args.plan_id),
        ordering="-datetime",
        **c.day_range(args.date_from, args.date_to, "datetime"),
    )


def update_log_item(args: UpdateLogItemInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        amount=c.decimal(args.amount),
        weight_unit=args.weight_unit_id,
        datetime=c.iso(c.at_noon(args.when)),
        meal=c.uid(args.meal_id),
    )
    return c.api(ctx, session).patch(f"nutritiondiary/{args.log_item_id}", fields)


def delete_log_item(args: LogItemIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"nutritiondiary/{args.log_item_id}")
    return c.deleted(log_item_id=str(args.log_item_id))


def _latest_weight_kg(w: WgerClient, unit: str | None) -> float | None:
    rows = w.paginate("weightentry", 1, ordering="-date")
    if not rows or rows[0].get("weight") is None:
        return None
    weight = float(rows[0]["weight"])
    return weight * 0.45359237 if unit == "lb" else weight


def calculate_daily_calories(
    args: CalculateCaloriesInput, ctx: CallContext, session: Session
) -> Any:
    """Mifflin-St Jeor energy estimate, with missing inputs read from the wger profile."""
    w = c.api(ctx, session)
    profile = w.get("userprofile")
    profile = profile if isinstance(profile, dict) else {}

    weight = args.weight_kg
    if weight is None:
        weight = _latest_weight_kg(w, profile.get("weight_unit"))
    height = args.height_cm if args.height_cm is not None else profile.get("height")
    age = args.age
    if age is None and profile.get("birthdate"):
        born = date.fromisoformat(str(profile["birthdate"])[:10])
        today = date.today()
        age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if age is None:
        age = profile.get("age")
    sex = args.sex or {"1": "male", "2": "female"}.get(str(profile.get("gender")))

    missing = [
        name
        for name, value in (
            ("weight_kg", weight),
            ("height_cm", height),
            ("age", age),
            ("sex", sex),
        )
        if value is None
    ]
    if missing:
        c.invalid(f"missing {', '.join(missing)}: pass it, or set it in the wger profile")

    bmr = 10 * weight + 6.25 * float(height) - 5 * age + (5 if sex == "male" else -161)
    maintenance = bmr * _ACTIVITY_FACTORS[args.activity_level]
    target = maintenance * (1 + _GOAL_ADJUSTMENT[args.goal])
    protein_g = args.protein_g_per_kg * weight
    fat_g = target * args.fat_pct_of_kcal / 100 / 9
    carbs_g = max(0.0, (target - protein_g * 4 - fat_g * 9) / 4)
    return {
        "bmr_kcal": round(bmr),
        "maintenance_kcal": round(maintenance),
        "target_kcal": round(target),
        "protein_g": round(protein_g),
        "fat_g": round(fat_g),
        "carbohydrates_g": round(carbs_g),
        "inputs": {
            "weight_kg": round(weight, 1),
            "height_cm": height,
            "age": age,
            "sex": sex,
            "activity_level": args.activity_level,
            "goal": args.goal,
        },
        "note": "An estimate (Mifflin-St Jeor). To use it as the goal, call "
        "fitness_update_user_profile with calories.",
    }


def update_user_profile(args: UpdateUserProfileInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        calories=args.calories,
        height=args.height_cm,
        birthdate=c.iso(args.birthdate),
        gender=_SEX_IDS.get(args.gender) if args.gender else None,
        sleep_hours=args.sleep_hours,
        work_hours=args.work_hours,
        work_intensity=_INTENSITY_IDS.get(args.work_intensity) if args.work_intensity else None,
        sport_hours=args.sport_hours,
        sport_intensity=_INTENSITY_IDS.get(args.sport_intensity) if args.sport_intensity else None,
        freetime_hours=args.freetime_hours,
        freetime_intensity=(
            _INTENSITY_IDS.get(args.freetime_intensity) if args.freetime_intensity else None
        ),
    )
    profile = c.api(ctx, session).patch("userprofile", fields)
    return (
        {k: v for k, v in profile.items() if "email" not in k} if isinstance(profile, dict) else {}
    )


def _grams(w: WgerClient, entry: dict[str, Any], unit_cache: dict[int, float]) -> float:
    """What a diary entry weighs: its amount, times the unit's gram weight if it has a unit."""
    amount = float(entry.get("amount") or 0)
    unit_id = entry.get("weight_unit")
    if unit_id is None:
        return amount
    if unit_id not in unit_cache:
        unit = w.get(f"ingredientweightunit/{unit_id}")
        unit_cache[unit_id] = float(unit.get("gram") or 0) if isinstance(unit, dict) else 0.0
    return amount * unit_cache[unit_id]


def _round_macros(totals: dict[str, float]) -> dict[str, Any]:
    return {
        "energy_kcal": round(totals["energy"]),
        "protein_g": round(totals["protein"], 1),
        "carbohydrates_g": round(totals["carbohydrates"], 1),
        "fat_g": round(totals["fat"], 1),
        "fiber_g": round(totals["fiber"], 1),
    }


def _macro_totals(
    w: WgerClient,
    entries: list[dict[str, Any]],
    ingredients: dict[int, dict[str, Any]],
    units: dict[int, float],
) -> dict[str, float]:
    """Sum the macros of diary entries; ``ingredients`` and ``units`` cache the lookups."""
    totals = dict.fromkeys(_MACROS, 0.0)
    for entry in entries:
        ingredient_id = entry.get("ingredient")
        if not isinstance(ingredient_id, int):
            continue
        if ingredient_id not in ingredients:
            info = w.get(f"ingredientinfo/{ingredient_id}")
            ingredients[ingredient_id] = info if isinstance(info, dict) else {}
        factor = _grams(w, entry, units) / 100
        for macro in _MACROS:
            totals[macro] += float(ingredients[ingredient_id].get(macro) or 0) * factor
    return totals


DIARY_MAX_ENTRIES = 5000


def diary_by_day(
    w: WgerClient, first: date, last: date, plan_id: Any = None
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Food diary totals per calendar day between ``first`` and ``last`` (inclusive).

    Only days with at least one entry appear: a day with no diary is *missing*, not zero.
    Returns ``({"YYYY-MM-DD": {"entries": n, "energy_kcal": ..., ...}}, truncated)``.
    """
    entries = w.paginate(
        "nutritiondiary",
        DIARY_MAX_ENTRIES,
        plan=c.uid(plan_id),
        **c.day_range(first, last, "datetime"),
    )
    by_day: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_day.setdefault(str(entry.get("datetime"))[:10], []).append(entry)
    ingredients: dict[int, dict[str, Any]] = {}
    units: dict[int, float] = {}
    out = {
        day: {"entries": len(rows), **_round_macros(_macro_totals(w, rows, ingredients, units))}
        for day, rows in sorted(by_day.items())
    }
    return out, len(entries) >= DIARY_MAX_ENTRIES


def get_nutrition_summary(args: NutritionSummaryInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    day = args.when or date.today()
    entries = w.paginate(
        "nutritiondiary", 1000, plan=c.uid(args.plan_id), **c.day_range(day, day, "datetime")
    )
    totals = _macro_totals(w, entries, {}, {})
    return {"date": day.isoformat(), "entries": len(entries), "totals": _round_macros(totals)}


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "list_nutrition_plans",
        "List the user's nutrition plans (newest first) with their goals.",
        ListPlansInput,
        list_nutrition_plans,
    )
    add(
        registry,
        "get_nutrition_plan",
        "Get one nutrition plan with its meals, items and nutritional totals.",
        PlanIdInput,
        get_nutrition_plan,
    )
    add(
        registry,
        "create_nutrition_plan",
        "Create a nutrition plan, optionally with daily goals. Use only_logging=true for a "
        "plan that just collects the food diary.",
        CreatePlanInput,
        create_nutrition_plan,
        write=True,
    )
    add(
        registry,
        "update_nutrition_plan",
        "Change a plan's name, dates or goals. Only the fields you pass change.",
        UpdatePlanInput,
        update_nutrition_plan,
        write=True,
    )
    add(
        registry,
        "delete_nutrition_plan",
        "Delete a nutrition plan with its meals and diary entries.",
        PlanIdInput,
        delete_nutrition_plan,
        delete=lambda a: f"Delete wger nutrition plan {a.plan_id} with all its meals and diary?",
    )
    add(
        registry,
        "create_meal",
        "Add a named meal to a plan. A recipe is a meal too: add its ingredients with "
        "fitness_add_meal_ingredient.",
        CreateMealInput,
        create_meal,
        write=True,
    )
    add(registry, "get_meal", "Get a meal (or recipe) with its items.", MealIdInput, get_meal)
    add(
        registry,
        "add_meal_ingredient",
        "Add an ingredient to a meal, in grams or in a portion unit.",
        AddMealIngredientInput,
        add_meal_ingredient,
        write=True,
    )
    add(
        registry,
        "list_ingredient_units",
        "List an ingredient's portion units (slice, cup, ...) with their gram weight.",
        IngredientUnitsInput,
        list_ingredient_units,
    )
    add(
        registry,
        "log_ingredient",
        "Log food eaten into the diary: an ingredient and an amount, with optional time and "
        "meal. Amount is grams unless a portion unit is given.",
        LogIngredientInput,
        log_ingredient,
        write=True,
    )
    add(
        registry,
        "list_log_items",
        "List food diary entries, newest first, for a date range and/or one plan.",
        ListLogItemsInput,
        list_log_items,
    )
    add(
        registry,
        "update_log_item",
        "Correct a diary entry's amount, unit, time or meal. Only the fields you pass change.",
        UpdateLogItemInput,
        update_log_item,
        write=True,
    )
    add(
        registry,
        "delete_log_item",
        "Delete one food diary entry.",
        LogItemIdInput,
        delete_log_item,
        delete=lambda a: f"Delete wger diary entry {a.log_item_id}?",
    )
    add(
        registry,
        "calculate_daily_calories",
        "Estimate a daily calorie target and macro split (Mifflin-St Jeor) for a goal. Weight, "
        "height, age and sex default to the wger profile. Does not save anything.",
        CalculateCaloriesInput,
        calculate_daily_calories,
    )
    add(
        registry,
        "update_user_profile",
        "Update the wger profile's calorie goal, height, birthdate, gender and activity "
        "settings. Only the fields you pass change.",
        UpdateUserProfileInput,
        update_user_profile,
        write=True,
    )
    add(
        registry,
        "get_nutrition_summary",
        "Total energy, protein, carbohydrates, fat and fiber eaten on one day, from the food "
        "diary (portion units are converted to grams).",
        NutritionSummaryInput,
        get_nutrition_summary,
    )
