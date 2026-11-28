import time
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Request

from app.recording import PredictionRecord
from app.validation import InputRejected, PredictRequest, check_inputs, warnings_for

router = APIRouter()


@router.post("/predict")
def predict(req: PredictRequest, request: Request, background_tasks: BackgroundTasks) -> dict:
    started = time.perf_counter()
    bundle = request.app.state.bundle
    errors = check_inputs(req, bundle.allowed)
    if errors:
        raise InputRejected(errors)
    inputs = req.model_dump(exclude={"vehicle_id"})
    fuel = bundle.predict_fuel(inputs)
    co2 = bundle.co2_for(fuel, req.fuel_type)
    warnings = warnings_for(req, bundle.card)
    codes = ",".join(f"{w.field}:{w.code}" for w in warnings) or None
    latency_ms = (time.perf_counter() - started) * 1000
    rec = PredictionRecord(
        created_at=datetime.now(UTC),
        model_version=bundle.card.version,
        **inputs,
        fuel_pred=fuel,
        co2_pred=co2,
        warning_codes=codes,
        latency_ms=latency_ms,
        vehicle_id=None,  # T5 fills this in
    )
    background_tasks.add_task(request.app.state.recorder.record_prediction, rec)
    return {
        "fuel_l_100km": round(fuel, 2),
        "co2_g_km": round(co2),
        "model_version": bundle.card.version,
        "warnings": [{"field": w.field, "code": w.code, "msg": w.msg} for w in warnings],
    }
