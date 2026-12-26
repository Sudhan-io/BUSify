"""
lightgbm_model.py — Quantile demand forecaster (p50 / p90) per geographic area.

Two separate paths exist and must stay consistent:

  TRAINING   — `build_features` derives lag/rolling columns from each area's
               observed series, then rows with an undefined window are dropped.
  INFERENCE  — `_lag_features` reconstructs the *same* columns for an arbitrary
               target date from the observations that precede it.

The offsets below are the single source of truth for both paths. Changing one
without the other reintroduces train/inference feature skew.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.preprocessing import LabelEncoder

from backend.app.core.forecasting.feature_pipeline import (
    load_raw_area_demand_dataset,
    load_calendar_flags,
    build_features,
)
from backend.app.core.forecasting.baseline import (
    SameWeekdayBaseline,
    calculate_wape,
    calculate_rmse,
)

logger = logging.getLogger(__name__)

FEATURE_COLS = [
    "area_id",
    "day_of_week",
    "is_monday",
    "is_friday",
    "day_of_month",
    "is_holiday",
    "exam_flag",
    "lag_1",
    "lag_7",
    "rolling_7_mean",
    "rolling_14_mean",
]

# Window sizes mirroring feature_pipeline.build_features.
LAG_WEEKLY_OFFSET = 5      # "lag_7" is 5 operating days back (not 7 calendar days)
ROLLING_SHORT_WINDOW = 5   # "rolling_7_mean"
ROLLING_LONG_WINDOW = 10   # "rolling_14_mean"


def _pinball_loss(y_true: np.ndarray, y_pred: np.ndarray, alpha: float) -> float | None:
    y_t = np.asarray(y_true, dtype=float)
    y_p = np.asarray(y_pred, dtype=float)
    if y_t.size == 0 or y_t.shape != y_p.shape:
        return None
    diff = y_t - y_p
    return float(np.mean(np.maximum(alpha * diff, (alpha - 1.0) * diff)))


def _conformal_offset(residuals: np.ndarray, alpha: float = 0.10) -> float:
    """Split-conformal non-negative upper offset for target coverage (1 - alpha)."""
    res = np.asarray(residuals, dtype=float)
    if res.size == 0:
        return 0.0
    n = res.size
    q_level = min(1.0, np.ceil((n + 1) * (1.0 - alpha)) / n)
    return max(0.0, float(np.quantile(res, q_level)))


@dataclass(frozen=True)
class _ModelSnapshot:
    model_p50: lgb.LGBMRegressor
    model_p90: lgb.LGBMRegressor
    encoder: LabelEncoder
    area_categories: tuple[str, ...]
    p90_calibration_offset: float
    metrics: dict


class DemandForecastModel:
    """
    Quantile regression model trained with LightGBM to produce
    median (p50) and calibrated peak (p90) ridership predictions per area.

    All cache/model reads and writes are synchronized under `_lock` and trained
    artifacts are swapped atomically via an immutable `_ModelSnapshot`.
    """

    def __init__(self):
        self.encoder = LabelEncoder()
        self.model_p50 = None
        self.model_p90 = None
        self.baseline_model = SameWeekdayBaseline()
        self.metrics: dict = {}
        self._lock = threading.RLock()
        self._train_lock = self._lock  # alias for any existing introspection
        self._snapshot: _ModelSnapshot | None = None
        self._raw_df = None
        self._feature_df = None
        self._area_history = None
        self._calendar_lookup = None

    # ── cached dataset access ───────────────────────────────────────────────
    def invalidate_cache(self) -> None:
        """Drops every cached dataset artefact. Call after re-seeding or bulk loading."""
        with self._lock:
            self._raw_df = None
            self._feature_df = None
            self._area_history = None
            self._calendar_lookup = None

    def _raw_dataset(self, refresh: bool = False) -> pd.DataFrame:
        with self._lock:
            if self._raw_df is None or refresh:
                self._raw_df = load_raw_area_demand_dataset()
                self._feature_df = None
                self._area_history = None
            return self._raw_df

    def prepare_data(self, refresh: bool = False) -> pd.DataFrame:
        """Loads and feature-engineers the dataset, caching the result."""
        with self._lock:
            raw_df = self._raw_dataset(refresh=refresh)
            if self._feature_df is None:
                self._feature_df = build_features(raw_df)
            return self._feature_df

    def _area_series(self, refresh: bool = False) -> dict:
        """Maps area_id -> (ascending date array, ascending rider array)."""
        with self._lock:
            raw_df = self._raw_dataset(refresh=refresh)
            if self._area_history is None:
                history = {}
                for area_id, group in raw_df.groupby("area_id"):
                    ordered = group.sort_values("date")
                    history[area_id] = (
                        ordered["date"].to_numpy(),
                        ordered["total_riders"].astype(float).to_numpy(),
                    )
                self._area_history = history
            return self._area_history

    def _calendar(self, refresh: bool = False) -> dict:
        """Maps a normalised Timestamp -> (is_holiday, exam_flag)."""
        with self._lock:
            if self._calendar_lookup is None or refresh:
                try:
                    flags = load_calendar_flags()
                    self._calendar_lookup = {
                        pd.Timestamp(row.date).normalize(): (int(row.is_holiday), int(row.exam_flag))
                        for row in flags.itertuples()
                    }
                except Exception:
                    logger.warning(
                        "Calendar lookup unavailable; holiday/exam flags will fall back "
                        "to the weekday heuristic for all dates.",
                        exc_info=True,
                    )
                    self._calendar_lookup = {}
            return self._calendar_lookup

    # ── training ────────────────────────────────────────────────────────────
    def _build_regressor(self, alpha: float) -> lgb.LGBMRegressor:
        return lgb.LGBMRegressor(
            objective="quantile",
            alpha=alpha,
            n_estimators=100,
            learning_rate=0.05,
            num_leaves=15,
            random_state=42,
            verbosity=-1,
        )

    def train_and_evaluate(self, test_days: int = 14) -> dict:
        """
        Trains LightGBM quantile models with a temporal split (last `test_days`
        held out) and applies split-conformal calibration to p90 residuals.
        """
        with self._lock:
            df = self.prepare_data(refresh=True).copy()
            if df.empty:
                raise RuntimeError(
                    "Cannot train demand forecaster: no rows have a fully determined "
                    "lag/rolling window. Check that demand_obs and calendar are seeded."
                )

            area_categories = tuple(sorted(df["area_id"].astype(str).unique()))
            cat_dtype = pd.CategoricalDtype(categories=list(area_categories))
            df["area_id"] = df["area_id"].astype(str).astype(cat_dtype)

            encoder = LabelEncoder()
            encoder.fit(list(area_categories))

            split_date = df["date"].max() - pd.Timedelta(days=test_days)
            train_df = df[df["date"] < split_date].copy()
            test_df = df[df["date"] >= split_date].copy()

            if train_df.empty or test_df.empty:
                raise RuntimeError(
                    "Temporal train/test split produced an empty partition "
                    f"(train={len(train_df)}, test={len(test_df)}). "
                    "Increase history depth or reduce test_days."
                )

            # Fit baseline on full train_df
            baseline = SameWeekdayBaseline()
            baseline.fit(train_df)
            baseline_preds = baseline.predict(test_df)
            baseline_wape = calculate_wape(test_df["total_riders"].values, baseline_preds)
            baseline_rmse = calculate_rmse(test_df["total_riders"].values, baseline_preds)

            # Reserve final 20% of unique train dates for split-conformal p90 calibration
            train_dates = sorted(train_df["date"].unique())
            if len(train_dates) >= 10:
                cal_cut = train_dates[int(len(train_dates) * 0.8)]
                fit_df = train_df[train_df["date"] < cal_cut]
                cal_df = train_df[train_df["date"] >= cal_cut]
                cal_model_p90 = self._build_regressor(0.90)
                cal_model_p90.fit(fit_df[FEATURE_COLS], fit_df["total_riders"])
                cal_preds = np.maximum(0.0, cal_model_p90.predict(cal_df[FEATURE_COLS]))
                p90_offset = _conformal_offset(cal_df["total_riders"].values - cal_preds, alpha=0.10)
            else:
                p90_offset = 0.0

            model_p50 = self._build_regressor(0.50)
            model_p50.fit(train_df[FEATURE_COLS], train_df["total_riders"])

            model_p90 = self._build_regressor(0.90)
            model_p90.fit(train_df[FEATURE_COLS], train_df["total_riders"])

            y_test = test_df["total_riders"].values
            lgbm_p50_preds = np.maximum(0.0, model_p50.predict(test_df[FEATURE_COLS]))
            raw_p90_preds = np.maximum(0.0, model_p90.predict(test_df[FEATURE_COLS]))
            lgbm_p90_preds = np.maximum(lgbm_p50_preds, raw_p90_preds + p90_offset)

            lgbm_wape = calculate_wape(y_test, lgbm_p50_preds)
            lgbm_rmse = calculate_rmse(y_test, lgbm_p50_preds)
            p90_coverage = float(np.mean(y_test <= lgbm_p90_preds))
            pinball_p90 = _pinball_loss(y_test, lgbm_p90_preds, alpha=0.90)

            wape_improvement = None
            if baseline_wape is not None and lgbm_wape is not None and baseline_wape > 0:
                wape_improvement = round(((baseline_wape - lgbm_wape) / baseline_wape) * 100, 2)

            metrics = {
                "baseline_wape": round(baseline_wape, 4) if baseline_wape is not None else None,
                "baseline_rmse": round(baseline_rmse, 2) if baseline_rmse is not None else None,
                "lightgbm_p50_wape": round(lgbm_wape, 4) if lgbm_wape is not None else None,
                "lightgbm_p50_rmse": round(lgbm_rmse, 2) if lgbm_rmse is not None else None,
                "wape_improvement_pct": wape_improvement,
                "p90_mean": round(float(np.mean(lgbm_p90_preds)), 2),
                "p90_coverage": round(p90_coverage, 4),
                "p90_calibration_offset": round(p90_offset, 2),
                "pinball_loss_p90": round(pinball_p90, 4) if pinball_p90 is not None else None,
                "test_sample_count": len(test_df),
            }

            snapshot = _ModelSnapshot(
                model_p50=model_p50,
                model_p90=model_p90,
                encoder=encoder,
                area_categories=area_categories,
                p90_calibration_offset=p90_offset,
                metrics=metrics,
            )
            # Atomic reference swap
            self._snapshot = snapshot
            self.encoder = encoder
            self.model_p50 = model_p50
            self.model_p90 = model_p90
            self.baseline_model = baseline
            self.metrics = metrics
            return metrics

    def _ensure_trained(self) -> _ModelSnapshot:
        """Lazily trains the models. Safe against concurrent first requests."""
        snap = self._snapshot
        if snap is not None:
            return snap
        with self._lock:
            if self._snapshot is None:
                logger.info("Demand forecaster cold start — training p50/p90 models.")
                self.train_and_evaluate()
            return self._snapshot

    # ── inference ───────────────────────────────────────────────────────────
    def _lag_features(self, target_dt: pd.Timestamp, area_id: str) -> dict | None:
        """
        Rebuilds lag/rolling features for `target_dt` from preceding observations.
        Returns None when the area has no observation before `target_dt`.
        Marks `lag_fallback=True` when fewer than ROLLING_LONG_WINDOW observations exist.
        """
        history = self._area_series()
        entry = history.get(area_id)
        if entry is None:
            return None

        dates, riders = entry
        target_np = np.datetime64(target_dt)
        next_index = int(np.searchsorted(dates, target_np, side="left"))
        last = next_index - 1
        if last < 0:
            return None

        is_fallback = (last + 1) < ROLLING_LONG_WINDOW

        def at(offset: int) -> float:
            position = last - offset
            return float(riders[position]) if position >= 0 else float(riders[0])

        short_start = max(0, last - ROLLING_SHORT_WINDOW + 1)
        long_start = max(0, last - ROLLING_LONG_WINDOW + 1)

        return {
            "lag_1": at(0),
            "lag_7": at(LAG_WEEKLY_OFFSET - 1),
            "rolling_7_mean": float(riders[short_start:last + 1].mean()),
            "rolling_14_mean": float(riders[long_start:last + 1].mean()),
            "lag_fallback": is_fallback,
        }

    def _is_holiday(self, target_dt: pd.Timestamp) -> int:
        """Holiday flag from calendar lookup; defaults to weekend rule when absent."""
        flags = self._calendar().get(target_dt)
        if flags is not None:
            return flags[0]
        return 1 if target_dt.weekday() >= 5 else 0

    def predict_for_date(
        self, target_date_str: str, area_id: str, exam_flag: bool = False
    ) -> dict:
        """
        Generates calibrated p50 and p90 demand predictions for a target date and area.
        Short-circuits holidays/Sundays (unless explicitly overridden as working day in calendar)
        to p50_demand=0, p90_demand=0, is_holiday=True.
        """
        snap = self._ensure_trained()

        try:
            target_dt = pd.to_datetime(target_date_str)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Invalid target date '{target_date_str}'; expected YYYY-MM-DD."
            ) from exc
        if pd.isna(target_dt):
            raise ValueError(
                f"Invalid target date '{target_date_str}'; expected YYYY-MM-DD."
            )
        target_dt = target_dt.normalize()

        if area_id not in snap.area_categories:
            raise ValueError(
                f"Unknown area_id '{area_id}'. The forecaster was trained on: "
                f"{sorted(snap.area_categories)}."
            )

        is_hol = self._is_holiday(target_dt)
        if is_hol == 1:
            return {
                "area_id": area_id,
                "date": target_dt.strftime("%Y-%m-%d"),
                "p50_demand": 0,
                "p90_demand": 0,
                "is_holiday": True,
            }

        lag_features = self._lag_features(target_dt, area_id)
        if lag_features is None:
            raise ValueError(
                f"No demand observations on or before {target_date_str} for area "
                f"'{area_id}'; lag features are undefined."
            )

        dow = target_dt.weekday()
        cat_dtype = pd.CategoricalDtype(categories=list(snap.area_categories))
        row_dict = {
            "area_id": pd.Series([area_id], dtype=cat_dtype),
            "day_of_week": [dow],
            "is_monday": [1 if dow == 0 else 0],
            "is_friday": [1 if dow == 4 else 0],
            "day_of_month": [target_dt.day],
            "is_holiday": [0],
            "exam_flag": [1 if exam_flag else 0],
            "lag_1": [lag_features["lag_1"]],
            "lag_7": [lag_features["lag_7"]],
            "rolling_7_mean": [lag_features["rolling_7_mean"]],
            "rolling_14_mean": [lag_features["rolling_14_mean"]],
        }
        X_infer = pd.DataFrame(row_dict)[FEATURE_COLS]

        p50 = max(0.0, float(snap.model_p50.predict(X_infer)[0]))
        raw_p90 = max(0.0, float(snap.model_p90.predict(X_infer)[0]))
        p90 = max(p50, raw_p90 + snap.p90_calibration_offset)

        result = {
            "area_id": area_id,
            "date": target_dt.strftime("%Y-%m-%d"),
            "p50_demand": int(round(p50)),
            "p90_demand": int(round(p90)),
            "is_holiday": False,
        }
        if lag_features["lag_fallback"]:
            result["lag_fallback"] = True
        return result


# Global singleton
forecaster = DemandForecastModel()