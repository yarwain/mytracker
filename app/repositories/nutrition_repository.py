"""Repository for nutrition data from Apple Health and FatSecret diary tables."""

import pandas as pd

from app.config import (
    CALORIES_CONSUMED_METRIC,
    FATSECRET_SOURCE,
    MIN_DAILY_CALORIES,
    NUTRITION_METRICS,
    NUTRITION_RECORD_TYPES,
    NutritionMetric,
)
from app.database import Database

# Map HealthKit dietary types used by the app onto FatSecret food-entry columns.
FATSECRET_METRIC_COLUMNS: dict[str, str] = {
    "HKQuantityTypeIdentifierDietaryEnergyConsumed": "calories",
    "HKQuantityTypeIdentifierDietaryCarbohydrates": "carbohydrate",
    "HKQuantityTypeIdentifierDietaryProtein": "protein",
    "HKQuantityTypeIdentifierDietaryFatTotal": "fat",
    "HKQuantityTypeIdentifierDietaryFiber": "fiber",
    "HKQuantityTypeIdentifierDietarySodium": "sodium",
    "HKQuantityTypeIdentifierDietarySugar": "sugar",
    "HKQuantityTypeIdentifierDietaryCholesterol": "cholesterol",
}


class NutritionRepository:
    """Load weekly average nutrition metrics from meal logs."""

    def __init__(self, database: Database | None = None) -> None:
        self._database = database or Database()

    def list_sources(self) -> list[str]:
        """Return nutrition sources present in the database."""
        placeholders = ", ".join("?" for _ in NUTRITION_RECORD_TYPES)
        exclude_legacy = ""
        parameters: list = list(NUTRITION_RECORD_TYPES)
        if self._has_native_fatsecret():
            exclude_legacy = "AND lower(source_name) != lower(?)"
            parameters.append(FATSECRET_SOURCE)

        frame = self._database.query(
            f"""
            SELECT DISTINCT source_name
            FROM apple_health_records
            WHERE type IN ({placeholders})
              AND source_name IS NOT NULL
              {exclude_legacy}
            ORDER BY source_name
            """,
            parameters,
        )
        sources = frame["source_name"].tolist() if not frame.empty else []
        if self._has_native_fatsecret() and FATSECRET_SOURCE not in sources:
            sources.append(FATSECRET_SOURCE)
        return sorted(sources)

    def list_available_metrics(self) -> list[NutritionMetric]:
        """Return configured metrics that exist in the database."""
        placeholders = ", ".join("?" for _ in NUTRITION_RECORD_TYPES)
        exclude_legacy = ""
        parameters: list = list(NUTRITION_RECORD_TYPES)
        if self._has_native_fatsecret():
            exclude_legacy = "AND lower(coalesce(source_name, '')) != lower(?)"
            parameters.append(FATSECRET_SOURCE)

        available_types = set(
            self._database.query(
                f"""
                SELECT DISTINCT type
                FROM apple_health_records
                WHERE type IN ({placeholders})
                  AND value IS NOT NULL
                  {exclude_legacy}
                """,
                parameters,
            )["type"]
        )
        if self._has_native_fatsecret():
            for metric in NUTRITION_METRICS:
                column = FATSECRET_METRIC_COLUMNS.get(metric.record_type)
                if column is None:
                    continue
                present = self._database.query(
                    f"""
                    SELECT 1 AS present
                    FROM fatsecret_food_entries
                    WHERE {column} IS NOT NULL
                    LIMIT 1
                    """
                )
                if not present.empty:
                    available_types.add(metric.record_type)
        return [metric for metric in NUTRITION_METRICS if metric.record_type in available_types]

    def _includes_fatsecret(self, sources: list[str] | None) -> bool:
        if sources is None:
            return True
        return any(source.lower() == FATSECRET_SOURCE.lower() for source in sources)

    def _apple_sources(self, sources: list[str] | None) -> list[str] | None:
        if sources is None:
            return None
        apple = [source for source in sources if source.lower() != FATSECRET_SOURCE.lower()]
        return apple

    def _source_clause(self, sources: list[str] | None) -> tuple[str, list]:
        if not sources:
            return "", []
        placeholders = ", ".join("?" for _ in sources)
        return f"AND source_name IN ({placeholders})", list(sources)

    def _load_daily_metric_apple(
        self,
        metric: NutritionMetric,
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load one daily total for a dietary record type from Apple Health."""
        source_clause, source_params = self._source_clause(sources)
        exclude_legacy = ""
        parameters: list = [metric.record_type, *source_params]
        if sources is None and self._has_native_fatsecret():
            exclude_legacy = "AND lower(coalesce(source_name, '')) != lower(?)"
            parameters.append(FATSECRET_SOURCE)
        return self._database.query(
            f"""
            SELECT
                CAST(start_date AS DATE) AS date,
                SUM(value) AS value,
                ANY_VALUE(unit) AS unit,
                COUNT(*) AS reading_count
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
              {source_clause}
              {exclude_legacy}
            GROUP BY 1
            ORDER BY 1
            """,
            parameters,
        )

    def _load_daily_metric_fatsecret(self, metric: NutritionMetric) -> pd.DataFrame:
        column = FATSECRET_METRIC_COLUMNS.get(metric.record_type)
        if column is None:
            return pd.DataFrame(columns=["date", "value", "unit", "reading_count"])
        return self._database.query(
            f"""
            SELECT
                entry_date AS date,
                SUM({column}) AS value,
                ? AS unit,
                COUNT(*) AS reading_count
            FROM fatsecret_food_entries
            WHERE {column} IS NOT NULL
            GROUP BY 1
            ORDER BY 1
            """,
            [metric.unit],
        )

    def _load_daily_metric(
        self,
        metric: NutritionMetric,
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load one daily total for a dietary record type."""
        frames: list[pd.DataFrame] = []
        apple_sources = self._apple_sources(sources)
        if sources is None or apple_sources:
            apple = self._load_daily_metric_apple(
                metric,
                sources=None if sources is None else apple_sources,
            )
            if not apple.empty:
                frames.append(apple)

        if self._includes_fatsecret(sources):
            if self._has_native_fatsecret():
                fatsecret = self._load_daily_metric_fatsecret(metric)
                if not fatsecret.empty:
                    frames.append(fatsecret)
            elif sources is not None:
                legacy = self._load_daily_metric_apple(
                    metric,
                    sources=[FATSECRET_SOURCE],
                )
                if not legacy.empty:
                    frames.append(legacy)

        if not frames:
            return pd.DataFrame(columns=["date", "value", "unit", "reading_count"])

        combined = pd.concat(frames, ignore_index=True)
        combined["date"] = pd.to_datetime(combined["date"]).dt.normalize()
        return (
            combined.groupby("date", as_index=False)
            .agg(
                value=("value", "sum"),
                unit=("unit", "first"),
                reading_count=("reading_count", "sum"),
            )
            .sort_values("date")
            .reset_index(drop=True)
        )

    @staticmethod
    def _align_daily_to_logged_days(
        daily: pd.DataFrame,
        logged_dates: pd.DataFrame,
        metric: NutritionMetric,
    ) -> pd.DataFrame:
        """Align one metric to logged meal days, using zero when a valid day has no rows."""
        base = logged_dates[["date"]].drop_duplicates().copy()
        if base.empty:
            return pd.DataFrame(columns=["date", "value", "unit", "reading_count"])

        if daily.empty:
            aligned = base.copy()
            aligned["value"] = 0.0
            aligned["unit"] = metric.unit
            aligned["reading_count"] = 0
            return aligned

        aligned = base.merge(daily, on="date", how="left")
        aligned["value"] = aligned["value"].fillna(0.0)
        aligned["unit"] = aligned["unit"].fillna(metric.unit)
        aligned["reading_count"] = aligned["reading_count"].fillna(0).astype(int)
        return aligned

    def _logged_days(self, *, sources: list[str] | None = None) -> pd.DataFrame:
        logged = self.load_macro_calorie_breakdown(sources=sources)
        if logged.empty:
            return pd.DataFrame(columns=["date"])
        return logged[["date"]]

    @staticmethod
    def _aggregate_weekly_average(daily: pd.DataFrame) -> pd.DataFrame:
        """Average daily values within each Monday-based week."""
        if daily.empty:
            return daily

        daily = daily.copy()
        daily["date"] = pd.to_datetime(daily["date"])
        daily["week_start"] = daily["date"] - pd.to_timedelta(daily["date"].dt.dayofweek, unit="D")
        weekly = (
            daily.groupby("week_start", as_index=False)
            .agg(
                value=("value", "mean"),
                reading_count=("reading_count", "sum"),
                day_count=("value", "count"),
            )
            .rename(columns={"week_start": "date"})
            .sort_values("date")
        )
        weekly["date"] = weekly["date"].dt.date
        return weekly

    def load_weekly_metric(
        self,
        metric: NutritionMetric,
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load weekly average per logged meal day for one nutrition metric."""
        logged_dates = self._logged_days(sources=sources)
        if logged_dates.empty:
            return pd.DataFrame(columns=["date", "value", "unit", "reading_count", "day_count"])

        daily = self._load_daily_metric(metric, sources=sources)
        daily = self._align_daily_to_logged_days(daily, logged_dates, metric)
        weekly = self._aggregate_weekly_average(daily)
        if weekly.empty:
            return weekly
        weekly["unit"] = metric.unit
        return weekly

    def load_daily_metrics_aligned(
        self,
        metrics: list[NutritionMetric],
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load daily metrics aligned to logged meal days in long format."""
        logged_dates = self._logged_days(sources=sources)
        if logged_dates.empty:
            return pd.DataFrame(
                columns=["date", "value", "unit", "reading_count", "record_type", "label"]
            )

        frames: list[pd.DataFrame] = []
        for metric in metrics:
            daily = self._load_daily_metric(metric, sources=sources)
            aligned = self._align_daily_to_logged_days(daily, logged_dates, metric)
            aligned["record_type"] = metric.record_type
            aligned["label"] = metric.label
            frames.append(aligned)

        return pd.concat(frames, ignore_index=True)

    def load_selected_metrics(
        self,
        metrics: list[NutritionMetric],
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load and combine multiple nutrition metrics into a long-format DataFrame."""
        daily = self.load_daily_metrics_aligned(metrics, sources=sources)
        if daily.empty:
            return pd.DataFrame(
                columns=[
                    "date",
                    "value",
                    "unit",
                    "reading_count",
                    "day_count",
                    "record_type",
                    "label",
                ]
            )

        weekly_frames: list[pd.DataFrame] = []
        for metric in metrics:
            metric_daily = daily[daily["label"] == metric.label].copy()
            weekly = self._aggregate_weekly_average(metric_daily)
            if weekly.empty:
                continue
            weekly["record_type"] = metric.record_type
            weekly["label"] = metric.label
            weekly["unit"] = metric.unit
            weekly_frames.append(weekly)

        if not weekly_frames:
            return pd.DataFrame(
                columns=[
                    "date",
                    "value",
                    "unit",
                    "reading_count",
                    "day_count",
                    "record_type",
                    "label",
                ]
            )

        return pd.concat(weekly_frames, ignore_index=True)

    def load_daily_calories_consumed(
        self,
        *,
        sources: list[str] | None = None,
    ) -> pd.DataFrame:
        """Load daily logged calorie totals for one or more nutrition sources."""
        daily = self._load_daily_metric(CALORIES_CONSUMED_METRIC, sources=sources)
        if daily.empty:
            return daily

        daily = daily.copy()
        daily["label"] = CALORIES_CONSUMED_METRIC.label
        return daily

    def _has_native_fatsecret(self) -> bool:
        """Return whether the native FatSecret food diary table has calorie rows."""
        try:
            count = self._database.query(
                """
                SELECT 1 AS present
                FROM fatsecret_food_entries
                WHERE calories IS NOT NULL
                LIMIT 1
                """
            )
        except Exception:
            return False
        return not count.empty

    def has_fatsecret_calories(self) -> bool:
        """Return whether FatSecret calorie records exist (native or Apple Health)."""
        if self._has_native_fatsecret():
            return True
        count = self._database.query(
            """
            SELECT 1 AS present
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
              AND lower(coalesce(source_name, '')) = lower(?)
            LIMIT 1
            """,
            [CALORIES_CONSUMED_METRIC.record_type, FATSECRET_SOURCE],
        )
        return not count.empty

    def _load_macro_breakdown_apple(self, *, sources: list[str] | None = None) -> pd.DataFrame:
        source_clause, source_params = self._source_clause(sources)
        exclude_legacy = ""
        parameters: list = [*source_params]
        if sources is None and self._has_native_fatsecret():
            exclude_legacy = "AND lower(coalesce(source_name, '')) != lower(?)"
            parameters.append(FATSECRET_SOURCE)
        parameters.append(MIN_DAILY_CALORIES)
        return self._database.query(
            f"""
            SELECT
                CAST(start_date AS DATE) AS date,
                SUM(
                    CASE
                        WHEN type = 'HKQuantityTypeIdentifierDietaryCarbohydrates'
                        THEN value ELSE 0
                    END
                ) AS carbohydrates,
                SUM(
                    CASE
                        WHEN type = 'HKQuantityTypeIdentifierDietaryProtein'
                        THEN value ELSE 0
                    END
                ) AS protein,
                SUM(
                    CASE
                        WHEN type = 'HKQuantityTypeIdentifierDietaryFatTotal'
                        THEN value ELSE 0
                    END
                ) AS total_fat,
                SUM(
                    CASE
                        WHEN type = 'HKQuantityTypeIdentifierDietaryEnergyConsumed'
                        THEN value ELSE 0
                    END
                ) AS calories
            FROM apple_health_records
            WHERE type IN (
                'HKQuantityTypeIdentifierDietaryCarbohydrates',
                'HKQuantityTypeIdentifierDietaryProtein',
                'HKQuantityTypeIdentifierDietaryFatTotal',
                'HKQuantityTypeIdentifierDietaryEnergyConsumed'
            )
              {source_clause}
              {exclude_legacy}
            GROUP BY 1
            HAVING calories >= ?
            ORDER BY 1
            """,
            parameters,
        )

    def _load_macro_breakdown_fatsecret(self) -> pd.DataFrame:
        return self._database.query(
            """
            SELECT
                entry_date AS date,
                SUM(coalesce(carbohydrate, 0)) AS carbohydrates,
                SUM(coalesce(protein, 0)) AS protein,
                SUM(coalesce(fat, 0)) AS total_fat,
                SUM(coalesce(calories, 0)) AS calories
            FROM fatsecret_food_entries
            GROUP BY 1
            HAVING SUM(coalesce(calories, 0)) >= ?
            ORDER BY 1
            """,
            [MIN_DAILY_CALORIES],
        )

    def load_macro_calorie_breakdown(self, *, sources: list[str] | None = None) -> pd.DataFrame:
        """Load daily macro grams and logged calories for stacked calorie charts."""
        frames: list[pd.DataFrame] = []
        apple_sources = self._apple_sources(sources)
        if sources is None or apple_sources:
            apple = self._load_macro_breakdown_apple(
                sources=None if sources is None else apple_sources,
            )
            if not apple.empty:
                frames.append(apple)

        if self._includes_fatsecret(sources):
            if self._has_native_fatsecret():
                fatsecret = self._load_macro_breakdown_fatsecret()
                if not fatsecret.empty:
                    frames.append(fatsecret)
            elif sources is not None:
                legacy = self._load_macro_breakdown_apple(sources=[FATSECRET_SOURCE])
                if not legacy.empty:
                    frames.append(legacy)

        if not frames:
            return pd.DataFrame(
                columns=[
                    "date",
                    "carbohydrates",
                    "protein",
                    "total_fat",
                    "calories",
                    "carb_kcal",
                    "protein_kcal",
                    "fat_kcal",
                ]
            )

        frame = pd.concat(frames, ignore_index=True)
        frame["date"] = pd.to_datetime(frame["date"]).dt.normalize()
        frame = (
            frame.groupby("date", as_index=False)
            .agg(
                carbohydrates=("carbohydrates", "sum"),
                protein=("protein", "sum"),
                total_fat=("total_fat", "sum"),
                calories=("calories", "sum"),
            )
            .sort_values("date")
            .reset_index(drop=True)
        )
        frame = frame[frame["calories"] >= MIN_DAILY_CALORIES].copy()
        if frame.empty:
            return frame

        frame["carb_kcal"] = frame["carbohydrates"] * 4
        frame["protein_kcal"] = frame["protein"] * 4
        frame["fat_kcal"] = frame["total_fat"] * 9
        return frame
