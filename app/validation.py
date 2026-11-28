"""Strict input validation for /predict (spec sections 7.2-7.3).

Pydantic handles types (strict ints/strings, no NaN/inf, no extra fields).
``check_inputs`` then enforces exact category membership and numeric ranges,
because the pipeline's OneHotEncoder would otherwise silently ignore unknowns.
"""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Strict, StrictInt, StrictStr

from app.model_store import (
    CATEGORY_FIELDS,
    FIELD_TO_COLUMN,
    NUMERIC_FIELDS,
    AllowedValues,
    ModelCard,
)


class PredictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    model_year: StrictInt
    make: StrictStr
    vehicle_class: StrictStr
    engine_size_l: Annotated[float, Strict()]
    cylinders: StrictInt
    transmission: StrictStr
    fuel_type: StrictStr
    vehicle_id: StrictInt | None = None


@dataclass
class FieldError:
    field: str
    type: str
    msg: str
    ctx: dict | None = None

    @property
    def code(self) -> str:
        if self.field == "model_year" and self.type == "out_of_range" and self.ctx:
            value = self.ctx["value"]
            # Bounded cardinality: any int passes pydantic, so far-out years share one code.
            shown = value if isinstance(value, int) and 1900 <= value <= 2100 else "other"
            return f"{self.field}:{self.type}:{shown}"
        return f"{self.field}:{self.type}"


class InputRejected(Exception):
    def __init__(self, errors: list[FieldError]) -> None:
        super().__init__(f"{len(errors)} invalid input(s)")
        self.errors = errors


@dataclass
class InputWarning:
    field: str
    code: Literal["low_data", "note"]
    msg: str


def _label(name: str) -> str:
    return name.replace("_", " ")


def _hint(value: str, allowed: tuple[str, ...]) -> str | None:
    wanted = value.strip().casefold()
    matches = [a for a in allowed if a.casefold() == wanted]
    return matches[0] if len(matches) == 1 else None


def check_inputs(req: PredictRequest, allowed: AllowedValues) -> list[FieldError]:
    errors: list[FieldError] = []
    for name in NUMERIC_FIELDS:
        value = getattr(req, name)
        lo, hi = allowed.numeric[name]
        if not lo <= value <= hi:
            errors.append(
                FieldError(
                    name,
                    "out_of_range",
                    f"{_label(name).capitalize()} must be between {lo:g} and {hi:g}.",
                    {"min": lo, "max": hi, "value": value},
                )
            )
    for name in CATEGORY_FIELDS:
        value = getattr(req, name)
        if value in allowed.categories[name]:
            continue
        hint = _hint(value, allowed.categories[name])
        msg = f"Unknown {_label(name)} '{value}'."
        if hint is not None:
            msg = f"Unknown {_label(name)} '{value}'. Did you mean '{hint}'?"
        errors.append(
            FieldError(name, "unknown_category", msg, {"hint": hint} if hint is not None else None)
        )
    return errors


def warnings_for(req: PredictRequest, card: ModelCard) -> list[InputWarning]:
    warnings: list[InputWarning] = []
    for name in CATEGORY_FIELDS:
        value = getattr(req, name)
        n = card.category_counts.get(FIELD_TO_COLUMN[name], {}).get(value, 0)
        if n < card.low_data_threshold:
            warnings.append(
                InputWarning(
                    name, "low_data", f"Only {n} training vehicles with {_label(name)} '{value}'."
                )
            )
    for note in card.notes:
        if getattr(req, note.field, None) == note.value:
            warnings.append(InputWarning(note.field, "note", note.msg))
    return warnings
