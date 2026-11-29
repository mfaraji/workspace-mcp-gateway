"""wger body measurements: user-defined categories (waist, body fat, ...) and their entries.

Needs wger 2.7 or newer, where measurements carry a ``metric_type`` and a parent/child
category tree (used for blood pressure).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient

MetricType = Literal[
    "custom", "body_weight", "body_fat", "lean_body_mass", "height", "blood_pressure",
    "blood_pressure_systolic", "blood_pressure_diastolic", "heart_rate", "resting_heart_rate",
    "blood_oxygen", "steps", "distance", "energy", "sleep", "sleep_total", "sleep_light",
    "sleep_deep", "sleep_rem", "sleep_awake",
]  # fmt: skip
Value = Annotated[float, Field(ge=0, le=c.MEASUREMENT_MAX)]
_SUMMARY_ROWS = 2000


class ListCategoriesInput(BaseModel):
    metric_type: MetricType | None = Field(None, description="Only categories of this kind.")
    limit: int = c.limit_field(100, 500, "categories")


class CreateCategoryInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="e.g. 'Waist'.")
    unit: str | None = Field(None, max_length=30, description="e.g. 'cm' or '%'.")
    metric_type: MetricType = Field("custom", description="Kind of metric; 'custom' for most.")


class CategoryIdInput(BaseModel):
    category_id: UUID = Field(
        ..., description="Category id from fitness_list_measurement_categories."
    )


class UpdateCategoryInput(CategoryIdInput):
    name: str | None = Field(None, min_length=1, max_length=100)
    unit: str | None = Field(None, max_length=30)


class ListMeasurementsInput(BaseModel):
    category_id: UUID | None = Field(None, description="Only entries of this category.")
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    limit: int = c.limit_field(100, 1000, "entries")


class LogMeasurementInput(BaseModel):
    category_id: UUID = Field(..., description="Category to record into.")
    value: Value = Field(..., description="The measured value, in the category's unit.")
    when: date | datetime | None = Field(
        None, description="When measured. A bare date lands at 12:00; omitted means now."
    )
    notes: str | None = Field(None, max_length=100, description="Short note.")


class MeasurementIdInput(BaseModel):
    measurement_id: UUID = Field(..., description="Measurement entry id.")


class UpdateMeasurementInput(MeasurementIdInput):
    value: Value | None = None
    when: date | datetime | None = None
    notes: str | None = Field(None, max_length=100)


class SummarizeInput(BaseModel):
    category_id: UUID | None = Field(None, description="One category; omit for all of them.")
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")


class LogBloodPressureInput(BaseModel):
    systolic: Value = Field(..., description="Systolic pressure (mmHg).")
    diastolic: Value = Field(..., description="Diastolic pressure (mmHg).")
    when: date | datetime | None = Field(None, description="When measured; omitted means now.")


class BloodPressureHistoryInput(BaseModel):
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    limit: int = c.limit_field(30, 200, "readings")


def list_measurement_categories(
    args: ListCategoriesInput, ctx: CallContext, session: Session
) -> Any:
    return c.api(ctx, session).paginate(
        "measurement-category", args.limit, metric_type=args.metric_type
    )


def create_measurement_category(
    args: CreateCategoryInput, ctx: CallContext, session: Session
) -> Any:
    return c.api(ctx, session).post(
        "measurement-category",
        c.body(name=args.name, unit=args.unit, metric_type=args.metric_type),
    )


def get_measurement_category(args: CategoryIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"measurement-category/{args.category_id}")


def update_measurement_category(
    args: UpdateCategoryInput, ctx: CallContext, session: Session
) -> Any:
    fields = c.patch_body(name=args.name, unit=args.unit)
    return c.api(ctx, session).patch(f"measurement-category/{args.category_id}", fields)


def delete_measurement_category(args: CategoryIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"measurement-category/{args.category_id}")
    return c.deleted(category_id=str(args.category_id))


def list_measurements(args: ListMeasurementsInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate(
        "measurement",
        args.limit,
        category=c.uid(args.category_id),
        ordering="-date",
        **c.day_range(args.date_from, args.date_to),
    )


def log_measurement(args: LogMeasurementInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).post(
        "measurement",
        c.body(
            category=c.uid(args.category_id),
            value=args.value,
            date=c.iso(c.at_noon(args.when)),
            notes=args.notes,
        ),
    )


def get_measurement(args: MeasurementIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"measurement/{args.measurement_id}")


def update_measurement(args: UpdateMeasurementInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(value=args.value, date=c.iso(c.at_noon(args.when)), notes=args.notes)
    return c.api(ctx, session).patch(f"measurement/{args.measurement_id}", fields)


def delete_measurement(args: MeasurementIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"measurement/{args.measurement_id}")
    return c.deleted(measurement_id=str(args.measurement_id))


def summarize_measurements(args: SummarizeInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    rows = w.paginate(
        "measurement",
        _SUMMARY_ROWS,
        category=c.uid(args.category_id),
        ordering="date",
        **c.day_range(args.date_from, args.date_to),
    )
    categories = {
        r["id"]: r for r in w.paginate("measurement-category", 500) if isinstance(r.get("id"), str)
    }
    by_category: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_category.setdefault(str(row.get("category")), []).append(row)
    out = []
    for category_id, entries in by_category.items():
        values = [float(e["value"]) for e in entries if e.get("value") is not None]
        if not values:
            continue
        category = categories.get(category_id, {})
        out.append(
            {
                "category_id": category_id,
                "name": category.get("name"),
                "unit": category.get("unit"),
                "count": len(values),
                "first": {"date": entries[0].get("date"), "value": values[0]},
                "last": {"date": entries[-1].get("date"), "value": values[-1]},
                "min": min(values),
                "max": max(values),
                "average": round(sum(values) / len(values), 2),
                "change": round(values[-1] - values[0], 2),
            }
        )
    return {"categories": out, "truncated": len(rows) >= _SUMMARY_ROWS}


def _find_category(w: WgerClient, metric_type: str) -> dict[str, Any] | None:
    found = w.paginate("measurement-category", 1, metric_type=metric_type)
    if found and found[0].get("metric_type", metric_type) == metric_type:
        return found[0]
    return None


def _category_of(
    w: WgerClient, metric_type: str, name: str, unit: str, parent: str | None = None
) -> dict[str, Any]:
    """The user's category for ``metric_type``, created on first use."""
    return _find_category(w, metric_type) or w.post(
        "measurement-category",
        c.body(name=name, unit=unit, metric_type=metric_type, parent=parent),
    )


def _blood_pressure_categories(w: WgerClient) -> tuple[str, str]:
    parent = _category_of(w, "blood_pressure", "Blood pressure", "mmHg")
    systolic = _category_of(w, "blood_pressure_systolic", "Systolic", "mmHg", parent.get("id"))
    diastolic = _category_of(w, "blood_pressure_diastolic", "Diastolic", "mmHg", parent.get("id"))
    return str(systolic["id"]), str(diastolic["id"])


def log_blood_pressure(args: LogBloodPressureInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    systolic_id, diastolic_id = _blood_pressure_categories(w)
    # One timestamp for both rows so the pair can be put back together when read.
    when = c.iso(c.at_noon(args.when) or datetime.now(UTC))
    systolic = w.post(
        "measurement", {"category": systolic_id, "value": args.systolic, "date": when}
    )
    diastolic = w.post(
        "measurement", {"category": diastolic_id, "value": args.diastolic, "date": when}
    )
    return {
        "date": when,
        "systolic": args.systolic,
        "diastolic": args.diastolic,
        "systolic_id": systolic.get("id"),
        "diastolic_id": diastolic.get("id"),
    }


def get_blood_pressure_history(
    args: BloodPressureHistoryInput, ctx: CallContext, session: Session
) -> Any:
    w = c.api(ctx, session)
    # A read never creates anything: no categories yet means no readings yet.
    systolic_cat = _find_category(w, "blood_pressure_systolic")
    diastolic_cat = _find_category(w, "blood_pressure_diastolic")
    if systolic_cat is None or diastolic_cat is None:
        return {"unit": "mmHg", "readings": []}
    systolic_id, diastolic_id = str(systolic_cat["id"]), str(diastolic_cat["id"])
    window = c.day_range(args.date_from, args.date_to)

    def values(category_id: str) -> dict[str, float]:
        rows = w.paginate(
            "measurement", args.limit, category=category_id, ordering="-date", **window
        )
        return {str(r["date"]): float(r["value"]) for r in rows if r.get("value") is not None}

    systolic, diastolic = values(systolic_id), values(diastolic_id)
    readings = [
        {"date": d, "systolic": systolic.get(d), "diastolic": diastolic.get(d)}
        for d in sorted(systolic.keys() | diastolic.keys(), reverse=True)
    ]
    return {"unit": "mmHg", "readings": readings[: args.limit]}


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "list_measurement_categories",
        "List the user's measurement categories (waist, body fat, steps, ...) with ids, "
        "units and metric types.",
        ListCategoriesInput,
        list_measurement_categories,
    )
    add(
        registry,
        "create_measurement_category",
        "Create a measurement category such as 'Waist' in cm. Needed before logging a "
        "custom measurement.",
        CreateCategoryInput,
        create_measurement_category,
        write=True,
    )
    add(
        registry,
        "get_measurement_category",
        "Get one measurement category by id.",
        CategoryIdInput,
        get_measurement_category,
    )
    add(
        registry,
        "update_measurement_category",
        "Rename a measurement category or change its unit.",
        UpdateCategoryInput,
        update_measurement_category,
        write=True,
    )
    add(
        registry,
        "delete_measurement_category",
        "Delete a measurement category and every entry in it.",
        CategoryIdInput,
        delete_measurement_category,
        delete=lambda a: f"Delete wger measurement category {a.category_id} and all its entries?",
    )
    add(
        registry,
        "list_measurements",
        "List measurement entries, newest first, optionally for one category and a date range.",
        ListMeasurementsInput,
        list_measurements,
    )
    add(
        registry,
        "log_measurement",
        "Record one measurement value in a category (create the category first if needed).",
        LogMeasurementInput,
        log_measurement,
        write=True,
    )
    add(
        registry,
        "summarize_measurements",
        "Summarize measurements per category over an optional date range: count, first and "
        "last value, min, max, average and change. Computed from up to 2000 entries.",
        SummarizeInput,
        summarize_measurements,
    )
    add(
        registry,
        "get_measurement",
        "Get one measurement entry by id.",
        MeasurementIdInput,
        get_measurement,
    )
    add(
        registry,
        "update_measurement",
        "Correct a measurement's value, date or note. Only the fields you pass change.",
        UpdateMeasurementInput,
        update_measurement,
        write=True,
    )
    add(
        registry,
        "delete_measurement",
        "Delete one measurement entry.",
        MeasurementIdInput,
        delete_measurement,
        delete=lambda a: f"Delete wger measurement {a.measurement_id}?",
    )
    add(
        registry,
        "log_blood_pressure",
        "Record a blood pressure reading (systolic and diastolic, mmHg). The blood pressure "
        "categories are created on first use.",
        LogBloodPressureInput,
        log_blood_pressure,
        write=True,
    )
    add(
        registry,
        "get_blood_pressure_history",
        "List blood pressure readings, newest first, as systolic/diastolic pairs.",
        BloodPressureHistoryInput,
        get_blood_pressure_history,
    )
