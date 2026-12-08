import logging
import time
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Request

from app.recording import PredictionRecord
from app.validation import InputRejected, PredictRequest, check_inputs, warnings_for

router = APIRouter()
prom_logger = logging.getLogger("carvet.prom")


@router.post("/predict")
def predict(req: PredictRequest, request: Request, background_tasks: BackgroundTasks) -> dict:
    started = time.perf_counter()
    bundle = request.app.state.bundle
    errors = check_inputs(req, bundle.allowed)
    if errors:
        try:
            request.app.state.prom.observe_input_errors(errors)
        except Exception as exc:
            prom_logger.warning("prometheus observe_input_errors failed: %s: %s", type(exc).__name__, exc)
        raise InputRejected(errors)
    inputs = req.model_dump(exclude={"vehicle_id"})
    fuel = bundle.predict_fuel(inputs)
    # req.fuel_type is safe as a Prometheus label only because check_inputs already validated it
    # against the closed set of trained fuel types; this call must stay after check_inputs.
    try:
        request.app.state.prom.observe_prediction(req.fuel_type, bundle.card.version, fuel)
    except Exception as exc:
        prom_logger.warning("prometheus observe_prediction failed: %s: %s", type(exc).__name__, exc)
    co2 = bundle.co2_for(fuel, req.fuel_type)
    warnings = warnings_for(req, bundle.card)
    codes = ",".join(f"{w.field}:{w.code}" for w in warnings) or None
    vehicle_id = None
    if req.vehicle_id is not None:
        row = request.app.state.search.get(req.vehicle_id)
        if row is not None and row.inputs() == inputs:
            vehicle_id = req.vehicle_id
    latency_ms = (time.perf_counter() - started) * 1000
    rec = PredictionRecord(
        created_at=datetime.now(UTC),
        model_version=bundle.card.version,
        **inputs,
        fuel_pred=fuel,
        co2_pred=co2,
        warning_codes=codes,
        latency_ms=latency_ms,
        vehicle_id=vehicle_id,  # kept only when the row's 7 inputs equal the request's
    )
    background_tasks.add_task(request.app.state.recorder.record_prediction, rec)
    return {
        "fuel_l_100km": round(fuel, 2),
        "co2_g_km": round(co2),
        "model_version": bundle.card.version,
        "warnings": [{"field": w.field, "code": w.code, "msg": w.msg} for w in warnings],
    }
