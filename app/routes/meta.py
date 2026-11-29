from fastapi import APIRouter, Request

from app.model_store import COLUMN_TO_FIELD, FIELD_TO_COLUMN, NUMERIC_FIELDS
from app.version import APP_VERSION

router = APIRouter()


@router.get("/meta")
def meta(request: Request) -> dict:
    bundle = request.app.state.bundle
    card = bundle.card
    threshold = card.low_data_threshold
    fields: dict[str, dict] = {}
    for field in NUMERIC_FIELDS:
        lo, hi = bundle.allowed.numeric[field]
        if field == "engine_size_l":
            fields[field] = {"type": "float", "min": lo, "max": hi}
        else:
            fields[field] = {"type": "int", "min": int(lo), "max": int(hi)}
    for field, values in bundle.allowed.categories.items():
        counts = card.category_counts[FIELD_TO_COLUMN[field]]
        entry: dict = {
            "type": "category",
            "values": list(values),
            "low_data": [v for v in values if counts.get(v, 0) < threshold],
        }
        if field == "fuel_type":
            entry["labels"] = dict(card.fuel_labels)
        fields[field] = entry
    test = card.metrics.test
    return {
        "version": APP_VERSION,
        "model_version": card.version,
        "trained_at": card.trained_at,
        "fields": fields,
        "notes": [n.model_dump() for n in card.notes],
        "accuracy": {
            "typical_rmse": test.rmse,
            "new_vehicle_rmse": card.metrics.time_check.rmse,
            "within_1_0": test.within_1_0,
            "summary": (
                f"Typical error {test.rmse:.2f} L/100 km; about "
                f"{card.metrics.time_check.rmse:.2f} for a vehicle unlike anything in the data."
            ),
        },
        "co2_factors": dict(card.co2_factors),
    }
