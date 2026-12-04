#!/usr/bin/env python3
"""Retrain the EarthScape direct multi-horizon ensemble without Hadoop.

The web application ships a verified model pickle.  This script is the
repeatable refresh path when new monthly observations are loaded.  It uses
the same C_B+ENSO feature contract as ``app._build_features`` and writes the
pickle atomically so an interrupted run cannot leave a half-written model.
"""

from __future__ import annotations

import json
import os
import pickle
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data" / "cleaned" / "monthly_climate.csv"
MODEL_DIR = ROOT / "model"
MODEL_PATH = MODEL_DIR / "direct_models.pkl"
META_PATH = MODEL_DIR / "metadata.json"
FEATURE_COLS = [
    "dev_lag1", "dev_lag2", "dev_lag3", "dev_lag6", "dev_lag12",
    "dev_roll3", "dev_roll6", "vol12", "oni_l3", "oni_l4", "oni_l6", "oni_chg",
]
MODEL_COLS = FEATURE_COLS + ["m_sin", "m_cos"]
HORIZONS = list(range(1, 13))


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_monthly(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    required = {"year", "month", "temp_anomaly", "oni"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"monthly climate CSV is missing: {sorted(missing)}")
    frame["date"] = pd.to_datetime(
        frame["year"].astype(str) + "-" + frame["month"].astype(str).str.zfill(2) + "-01",
        errors="coerce",
    )
    frame["temp_anomaly"] = pd.to_numeric(frame["temp_anomaly"], errors="coerce")
    frame["oni"] = pd.to_numeric(frame["oni"], errors="coerce").ffill(limit=15)
    frame = frame.dropna(subset=["date", "temp_anomaly", "oni"])
    frame = frame.drop_duplicates("date").set_index("date").sort_index()
    if len(frame) < 80:
        raise ValueError("at least 80 monthly rows with temperature and ONI are required")
    return frame


def _feature_frame(frame: pd.DataFrame) -> pd.DataFrame:
    temperature = frame["temp_anomaly"].astype(float)
    oni = frame["oni"].astype(float)
    base = temperature.shift(1).rolling(12).mean()
    features = pd.DataFrame({
        "dev_lag1": temperature.shift(1) - base,
        "dev_lag2": temperature.shift(2) - base,
        "dev_lag3": temperature.shift(3) - base,
        "dev_lag6": temperature.shift(6) - base,
        "dev_lag12": temperature.shift(12) - base,
        "dev_roll3": temperature.shift(1).rolling(3).mean() - base,
        "dev_roll6": temperature.shift(1).rolling(6).mean() - base,
        "vol12": temperature.shift(1).rolling(12).std(),
        "oni_l3": oni.shift(3),
        "oni_l4": oni.shift(4),
        "oni_l6": oni.shift(6),
        "oni_chg": oni.shift(3) - oni.shift(6),
    }, index=frame.index)
    features["m_sin"] = np.sin(2 * np.pi * features.index.month / 12)
    features["m_cos"] = np.cos(2 * np.pi * features.index.month / 12)
    return features


def _model_set():
    return {
        "Ridge": Pipeline([
            ("scale", StandardScaler()),
            ("model", Ridge(alpha=10.0)),
        ]),
        "RF": RandomForestRegressor(
            n_estimators=200, max_depth=3, min_samples_leaf=10,
            random_state=42, n_jobs=-1,
        ),
        "GB": GradientBoostingRegressor(
            n_estimators=100, learning_rate=0.02, max_depth=2,
            random_state=42,
        ),
    }


def retrain_from_csv(data_path: Path | str = DATA_PATH) -> dict:
    """Fit all horizons and atomically replace the deployment files."""
    data_path = Path(data_path)
    frame = _load_monthly(data_path)
    features = _feature_frame(frame)
    base = frame["temp_anomaly"].shift(1).rolling(12).mean()
    models = {}
    half_widths = {}
    rows_used = {}

    for horizon in HORIZONS:
        # Direct horizon h predicts the deviation at t+h-1 from the base at t.
        target = frame["temp_anomaly"].shift(-(horizon - 1)) - base
        joined = features.copy()
        joined["target"] = target
        joined = joined.dropna(subset=MODEL_COLS + ["target"])
        if len(joined) < 50:
            raise ValueError(f"not enough training rows for horizon {horizon}: {len(joined)}")
        x = joined[MODEL_COLS]
        y = joined["target"]
        fitted = {}
        predictions = []
        for name, estimator in _model_set().items():
            estimator.fit(x, y)
            fitted[name] = estimator
            predictions.append(estimator.predict(x))
        residual = y.to_numpy() - np.mean(predictions, axis=0)
        half_widths[horizon] = round(float(np.quantile(np.abs(residual), 0.90)), 6)
        rows_used[horizon] = int(len(joined))
        models[horizon] = fitted

    trained_until = frame.index.max().strftime("%Y-%m-%d")
    deployment = {
        "models": models, "cols": FEATURE_COLS, "params": {
            "Ridge": {"alpha": 10}, "RF": {"n": 200, "depth": 3, "leaf": 10},
            "GB": {"n": 100, "lr": 0.02},
        },
        "halflife": 120, "half": half_widths, "trained_until": trained_until,
        "hs": HORIZONS,
    }
    metadata = {
        "created": datetime.now(timezone.utc).isoformat(),
        "feature_set": "C_B+ENSO", "cols": FEATURE_COLS, "halflife": 120,
        "params": deployment["params"], "trained_until": trained_until,
        "horizons": HORIZONS, "champion": "Direct Ensemble",
        "training_rows": rows_used,
        "description": "Locally retrained Ridge, Random Forest and Gradient Boosting direct ensemble.",
    }
    _atomic_write(MODEL_PATH, pickle.dumps(deployment, protocol=pickle.HIGHEST_PROTOCOL))
    _atomic_write(META_PATH, json.dumps(metadata, indent=2).encode("utf-8"))
    return {"trained_until": trained_until, "rows": rows_used, "model_path": str(MODEL_PATH)}


if __name__ == "__main__":
    result = retrain_from_csv()
    print(f"Retrained {len(HORIZONS)} horizons through {result['trained_until']}.")
