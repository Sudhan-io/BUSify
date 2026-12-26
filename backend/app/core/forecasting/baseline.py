import numpy as np
import pandas as pd


def calculate_wape(actual: np.ndarray, predicted: np.ndarray) -> float | None:
    """Calculates Weighted Absolute Percentage Error (WAPE), or None if undefined."""
    actual_arr = np.asarray(actual, dtype=float)
    pred_arr = np.asarray(predicted, dtype=float)
    if actual_arr.size == 0 or pred_arr.size == 0 or actual_arr.shape != pred_arr.shape:
        return None
    total_actual = float(np.sum(actual_arr))
    if total_actual == 0.0:
        return None
    return float(np.sum(np.abs(actual_arr - pred_arr)) / total_actual)


def calculate_rmse(actual: np.ndarray, predicted: np.ndarray) -> float | None:
    """Calculates Root Mean Squared Error (RMSE), or None if undefined."""
    actual_arr = np.asarray(actual, dtype=float)
    pred_arr = np.asarray(predicted, dtype=float)
    if actual_arr.size == 0 or pred_arr.size == 0 or actual_arr.shape != pred_arr.shape:
        return None
    return float(np.sqrt(np.mean((actual_arr - pred_arr) ** 2)))


class SameWeekdayBaseline:
    """
    Baseline model that predicts demand using the average of previous
    observations for the same day-of-week within the same area.
    """

    def __init__(self):
        self.history: dict = {}
        self.overall_area_mean: dict = {}
        self.global_mean: float = 0.0

    def fit(self, train_df: pd.DataFrame):
        """Fits historical mean lookup table: (area_id, day_of_week) -> mean riders."""
        if train_df.empty:
            self.history = {}
            self.overall_area_mean = {}
            self.global_mean = 0.0
            return
        self.history = (
            train_df.groupby(["area_id", "day_of_week"], observed=True)["total_riders"]
            .mean()
            .to_dict()
        )
        self.overall_area_mean = (
            train_df.groupby("area_id", observed=True)["total_riders"]
            .mean()
            .to_dict()
        )
        self.global_mean = float(train_df["total_riders"].mean())

    def predict(self, test_df: pd.DataFrame) -> np.ndarray:
        """Predicts expected demand for given test records."""
        predictions = []
        for _, row in test_df.iterrows():
            key = (row["area_id"], row["day_of_week"])
            val = self.history.get(
                key,
                self.overall_area_mean.get(row["area_id"], self.global_mean),
            )
            predictions.append(float(val))
        return np.array(predictions, dtype=float)
