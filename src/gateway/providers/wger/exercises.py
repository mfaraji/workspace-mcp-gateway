"""wger exercise and ingredient catalogs: search and lookup (read-only)."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient

Language = Annotated[
    str | None,
    Field(
        pattern=r"^[a-z]{2}$",
        description="Two-letter language code, e.g. 'en' or 'de'. Defaults to the server's.",
    ),
]
Query = Annotated[str, Field(min_length=2, max_length=100, description="Name to search for.")]

_INGREDIENT_FIELDS = (
    "id", "name", "code", "brand", "energy", "protein", "carbohydrates",
    "carbohydrates_sugar", "fat", "fat_saturated", "fiber", "sodium",
)  # fmt: skip


class SearchExercisesInput(BaseModel):
    query: Query
    language: Language = None
    limit: int = c.limit_field(10, 50, "exercises")


class SearchExercisesBatchInput(BaseModel):
    queries: list[Query] = Field(
        ..., min_length=1, max_length=10, description="Exercise names to look up, one each."
    )
    language: Language = None
    limit_per_query: int = Field(2, ge=1, le=10, description="Matches to return per name.")


class ExerciseIdInput(BaseModel):
    exercise_id: int = Field(..., ge=1, description="Exercise id from fitness_search_exercises.")


class SearchByFilterInput(BaseModel):
    equipment_id: int | None = Field(
        None, ge=1, description="Equipment id (fitness_list_equipment)."
    )
    muscle_id: int | None = Field(None, ge=1, description="Muscle id (fitness_list_muscles).")
    category_id: int | None = Field(
        None, ge=1, description="Category id (fitness_list_exercise_categories)."
    )
    language: Language = None
    limit: int = c.limit_field(20, 100, "exercises")


class LimitInput(BaseModel):
    limit: int = c.limit_field(100)


class SearchIngredientsInput(BaseModel):
    query: Query
    language: Language = None
    limit: int = c.limit_field(10, 50, "ingredients")


class IngredientIdInput(BaseModel):
    ingredient_id: int = Field(
        ..., ge=1, description="Ingredient id from fitness_search_ingredients."
    )


class BarcodeInput(BaseModel):
    barcode: str = Field(..., min_length=4, max_length=32, description="EAN/UPC barcode digits.")
    limit: int = c.limit_field(5, 20, "ingredients")


def language_or_default(code: str | None) -> str:
    return code or get_settings().wger_default_language


def _names(rows: Any, *keys: str) -> list[str]:
    out = []
    for row in rows or []:
        if isinstance(row, dict):
            name = next((row.get(k) for k in keys if row.get(k)), None)
            if name:
                out.append(name)
    return out


def exercise_summary(row: dict[str, Any], language_id: int | None) -> dict[str, Any]:
    """What picks an exercise: one name (in the wanted language) plus where it works."""
    translations = [t for t in row.get("translations") or [] if isinstance(t, dict)]
    chosen = next((t for t in translations if t.get("language") == language_id), None)
    chosen = chosen or (translations[0] if translations else {})
    category = row.get("category")
    return {
        "id": row.get("id"),
        "name": chosen.get("name"),
        "category": category.get("name") if isinstance(category, dict) else None,
        "muscles": _names(row.get("muscles"), "name_en", "name"),
        "muscles_secondary": _names(row.get("muscles_secondary"), "name_en", "name"),
        "equipment": _names(row.get("equipment"), "name"),
    }


def _search(w: WgerClient, query: str, language: str, limit: int) -> list[dict[str, Any]]:
    lang_id = c.language_id(w, language)
    rows = w.paginate(
        "exerciseinfo", limit, name__search=query, language__code=language, ordering="id"
    )
    return [exercise_summary(r, lang_id) for r in rows]


def search_exercises(args: SearchExercisesInput, ctx: CallContext, session: Session) -> Any:
    return _search(c.api(ctx, session), args.query, language_or_default(args.language), args.limit)


def search_exercises_batch(
    args: SearchExercisesBatchInput, ctx: CallContext, session: Session
) -> Any:
    w, language = c.api(ctx, session), language_or_default(args.language)
    return {
        "results": [
            {"query": q, "matches": _search(w, q, language, args.limit_per_query)}
            for q in args.queries
        ]
    }


def get_exercise(args: ExerciseIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"exerciseinfo/{args.exercise_id}")


def search_exercises_by_filter(
    args: SearchByFilterInput, ctx: CallContext, session: Session
) -> Any:
    if args.equipment_id is None and args.muscle_id is None and args.category_id is None:
        c.invalid("pass at least one of equipment_id, muscle_id or category_id")
    w, language = c.api(ctx, session), language_or_default(args.language)
    rows = w.paginate(
        "exerciseinfo",
        args.limit,
        equipment=args.equipment_id,
        muscles=args.muscle_id,
        category=args.category_id,
        language__code=language,
        ordering="id",
    )
    lang_id = c.language_id(w, language)
    return [exercise_summary(r, lang_id) for r in rows]


def list_exercise_categories(args: LimitInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("exercisecategory", args.limit)


def list_muscles(args: LimitInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("muscle", args.limit)


def search_ingredients(args: SearchIngredientsInput, ctx: CallContext, session: Session) -> Any:
    rows = c.api(ctx, session).paginate(
        "ingredientinfo",
        args.limit,
        name__search=args.query,
        language__code=language_or_default(args.language),
    )
    return [c.pick(r, _INGREDIENT_FIELDS) for r in rows]


def get_ingredient(args: IngredientIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"ingredientinfo/{args.ingredient_id}")


def search_ingredient_by_barcode(args: BarcodeInput, ctx: CallContext, session: Session) -> Any:
    rows = c.api(ctx, session).paginate("ingredientinfo", args.limit, code=args.barcode.strip())
    return [c.pick(r, _INGREDIENT_FIELDS) for r in rows]


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "search_exercises",
        "Search the exercise catalog by name. Returns id, name, category, muscles and "
        "equipment for each match. Use the id with fitness_get_exercise, fitness_log_set and the "
        "routine tools.",
        SearchExercisesInput,
        search_exercises,
    )
    add(
        registry,
        "search_exercises_batch",
        "Look up several exercise names at once (for example when building a routine) and "
        "return the best matches for each name.",
        SearchExercisesBatchInput,
        search_exercises_batch,
    )
    add(
        registry,
        "get_exercise",
        "Get one exercise in full: translations with instructions, category, primary and "
        "secondary muscles, equipment and images.",
        ExerciseIdInput,
        get_exercise,
    )
    add(
        registry,
        "search_exercises_by_filter",
        "Find exercises by equipment, muscle and/or category id (at least one). Use it to "
        "suggest alternatives, for example a substitute when a machine is taken.",
        SearchByFilterInput,
        search_exercises_by_filter,
    )
    add(
        registry,
        "list_exercise_categories",
        "List exercise categories (Arms, Legs, Chest, ...) with their ids.",
        LimitInput,
        list_exercise_categories,
    )
    add(
        registry,
        "list_muscles",
        "List muscles with their ids and whether they are on the front of the body.",
        LimitInput,
        list_muscles,
    )
    add(
        registry,
        "search_ingredients",
        "Search the food ingredient database by name. Returns id, name, brand and nutrition "
        "values per 100 g. Use the id with fitness_log_ingredient and fitness_add_meal_ingredient.",
        SearchIngredientsInput,
        search_ingredients,
    )
    add(
        registry,
        "get_ingredient",
        "Get one ingredient in full (nutrition per 100 g, brand, sources).",
        IngredientIdInput,
        get_ingredient,
    )
    add(
        registry,
        "search_ingredient_by_barcode",
        "Find a food ingredient by its EAN/UPC barcode.",
        BarcodeInput,
        search_ingredient_by_barcode,
    )
