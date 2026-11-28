"""Deterministic fake model bundle shaped like the notebook's output (spec section 6)."""

import importlib.metadata
import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import MinMaxScaler, OneHotEncoder
from xgboost import XGBRegressor

from app.model_store import CATEGORY_FIELDS, FIELD_TO_COLUMN, NUMERIC_FIELDS, sha256_file

PAIRS = [
    ("Toyota", "RAV4 AWD"),
    ("Toyota", "RAV4 Hybrid AWD"),
    ("Hyundai", "Tucson"),
    ("Ford", "F-150"),
    ("Honda", "CR-V"),
    ("Chevrolet", "Silverado"),
    ("Volkswagen", "Golf"),
]
CLASSES = ["Sport utility vehicle: Small", "Pickup truck: Standard", "Compact"]
TRANSMISSIONS = ["AV", "AV8", "A6", "M6"]
COMMON_FUELS = ["X", "Z", "D", "E"]
CYLINDERS = [4, 6, 8]

FEATURES = list(FIELD_TO_COLUMN.values())
TARGET = "Combined (L/100 km)"
CO2 = "CO2 emissions (g/km)"
NUM_COLUMNS = [FIELD_TO_COLUMN[f] for f in NUMERIC_FIELDS]
CAT_COLUMNS = [FIELD_TO_COLUMN[f] for f in CATEGORY_FIELDS]

REFERENCE_INPUT = {
    "model_year": 2026, "make": "Toyota", "vehicle_class": "Sport utility vehicle: Small",
    "engine_size_l": 2.5, "cylinders": 4, "transmission": "AV", "fuel_type": "X",
}
LIBRARIES = ["scikit-learn", "xgboost", "pandas", "numpy", "scipy", "joblib"]

# Copied verbatim from spec section 6.2.
METRICS = {
    "note": "cv and test are from the tuned model trained on the 80% split, before the final refit on all 25,822 rows. time_check trains on years <=2023 and tests on 2024-2026.",
    "cv": {"rmse": 0.626, "mae": 0.449, "r2": 0.960},
    "test": {"rmse": 0.631, "mae": 0.442, "r2": 0.960, "within_1_0": 0.907},
    "time_check": {"rmse": 0.888, "mae": 0.617, "r2": 0.900},
    "test_mae_by_fuel": {"D": 0.39, "E": 0.57, "N": 0.66, "X": 0.43, "Z": 0.45},
}
CO2_FACTORS = {"D": 26.95, "E": 16.01, "N": 18.89, "X": 23.02, "Z": 23.03}
FUEL_LABELS = {"D": "Diesel", "E": "E85", "N": "Natural gas", "X": "Regular gasoline", "Z": "Premium gasoline"}
NOTES = [
    {"field": "fuel_type", "value": "E",
     "msg": "E85 predictions are less accurate (average error 0.57 vs 0.43 L/100 km for regular gasoline)."}
]


def _training_frame() -> pd.DataFrame:
    rng = np.random.default_rng(0)
    rows = []
    for make, model in PAIRS:
        years = range(2016, 2027) if model == "RAV4 Hybrid AWD" else range(1995, 2027)
        for year in years:
            rows.append({
                "Model year": year, "Make": make, "Model": model,
                "Vehicle class": str(rng.choice(CLASSES)),
                "Engine size (L)": round(float(rng.uniform(1.4, 6.2)), 1),
                "Cylinders": int(rng.choice(CYLINDERS)),
                "Transmission": str(rng.choice(TRANSMISSIONS)),
                "Fuel type": str(rng.choice(COMMON_FUELS)),
            })
    for year in (2006, 2007, 2008):
        rows.append({
            "Model year": year, "Make": "Hummer", "Model": "H3",
            "Vehicle class": "Sport utility vehicle: Small", "Engine size (L)": 3.7,
            "Cylinders": 6, "Transmission": "A6", "Fuel type": "X",
        })
    df = pd.DataFrame(rows)
    # Exactly 2 natural gas rows, both Silverados.
    df.loc[(df["Model"] == "Silverado") & df["Model year"].isin([2012, 2013]), "Fuel type"] = "N"
    # Pin the range ends and the reference vehicle.
    df.loc[(df["Model"] == "Golf") & (df["Model year"] == 2020), ["Engine size (L)", "Cylinders"]] = [1.4, 4]
    df.loc[(df["Model"] == "Silverado") & (df["Model year"] == 2020), ["Engine size (L)", "Cylinders"]] = [6.2, 8]
    ref = (df["Model"] == "RAV4 AWD") & (df["Model year"] == 2026)
    df.loc[ref, FEATURES] = [REFERENCE_INPUT[f] for f in FIELD_TO_COLUMN]
    df[TARGET] = (
        2 + 1.1 * df["Engine size (L)"] + 0.1 * df["Cylinders"]
        + (df["Fuel type"] == "E") * 2 - (df["Model year"] - 1995) * 0.03
    )
    return df


def _pipeline() -> Pipeline:
    return Pipeline([
        ("preprocess", ColumnTransformer([
            ("num", MinMaxScaler(), NUM_COLUMNS),
            ("cat", OneHotEncoder(handle_unknown="ignore"), CAT_COLUMNS),
        ])),
        ("model", XGBRegressor(n_estimators=20, n_jobs=4, random_state=0)),
    ])


def build_fake_models(root: Path, version: str = "v1", *, low_data_threshold: int = 5) -> Path:
    out = root / version
    out.mkdir(parents=True, exist_ok=True)
    model_file = f"carvet_fuel_{version}.joblib"
    vehicles_file = f"carvet_vehicles_{version}.csv"
    golden_file = f"golden_{version}.csv"

    df = _training_frame()
    pipeline = _pipeline().fit(df[FEATURES], df[TARGET])
    joblib.dump(pipeline, out / model_file)

    vehicles = df.copy()
    vehicles[CO2] = (vehicles[TARGET] * vehicles["Fuel type"].map(CO2_FACTORS)).round().astype(int)
    vehicles[TARGET] = vehicles[TARGET].round(2)
    vehicles = vehicles.sort_values(
        ["Model year", "Make", "Model", *FEATURES[2:]], kind="stable"
    ).reset_index(drop=True)
    vehicles.insert(0, "vehicle_id", range(1, len(vehicles) + 1))
    vehicles = vehicles[[
        "vehicle_id", "Model year", "Make", "Model", "Vehicle class", "Engine size (L)",
        "Cylinders", "Transmission", "Fuel type", TARGET, CO2,
    ]]
    vehicles.to_csv(out / vehicles_file, index=False)

    golden = df[FEATURES].iloc[:: len(df) // 20].head(20).reset_index(drop=True)
    golden["prediction"] = pipeline.predict(golden[FEATURES]).astype(float)
    golden.to_csv(out / golden_file, index=False)

    ref_df = pd.DataFrame([{FIELD_TO_COLUMN[k]: v for k, v in REFERENCE_INPUT.items()}])[FEATURES]
    ref_fuel = float(pipeline.predict(ref_df)[0])

    card = {
        "version": version,
        "model_file": model_file,
        "sha256": sha256_file(out / model_file),
        "equivalence_check": {
            "reference_sha256": "f18867f934473c3e598a9054683072e82acd0aa99c425de389bef4e99b059d65",
            "rows": len(df), "allclose": True,
        },
        "vehicles_file": vehicles_file, "vehicles_sha256": sha256_file(out / vehicles_file),
        "golden_file": golden_file, "golden_sha256": sha256_file(out / golden_file),
        "trained_at": "2026-01-01",
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "libraries": {lib: importlib.metadata.version(lib) for lib in LIBRARIES},
        "target": TARGET,
        "features": FEATURES,
        "training_rows": len(df),
        "algorithm": "XGBRegressor (20 trees, fake test model)",
        "metrics": METRICS,
        "co2_factors": CO2_FACTORS,
        "fuel_labels": FUEL_LABELS,
        "category_counts": {
            col: {str(k): int(v) for k, v in df[col].value_counts().sort_index().items()}
            for col in CAT_COLUMNS
        },
        "low_data_threshold": low_data_threshold,
        "notes": NOTES,
        "reference": {
            "input": REFERENCE_INPUT,
            "fuel_l_100km": round(ref_fuel, 2),
            "co2_g_km": round(ref_fuel * CO2_FACTORS[REFERENCE_INPUT["fuel_type"]]),
        },
    }
    (out / f"carvet_fuel_{version}.json").write_text(json.dumps(card, indent=2) + "\n")
    return root
