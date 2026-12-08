"""Repository for activity data from Apple Health."""

import re

import pandas as pd

from app.config import (
    ACTIVITY_STEP_METRIC,
    ACTIVE_ENERGY_METRIC,
    BASAL_ENERGY_RECORD_TYPE,
    GARMIN_SOURCE,
    GARMIN_SOURCE_ALIASES,
    GARMIN_SOURCE_LABEL,
    POLAR_SOURCE,
    PREFERRED_ACTIVITY_SOURCES,
    WORKOUT_DEDUP_WINDOW_MINUTES,
)
from app.database import Database

_ENERGY_SOURCE_NAMES = (POLAR_SOURCE, *GARMIN_SOURCE_ALIASES)


def format_workout_activity(activity_type: str) -> str:
    """Turn HealthKit workout identifiers into readable labels."""
    label = activity_type.removeprefix("HKWorkoutActivityType")
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", label)


def display_activity_source(source_name: str) -> str:
    """Return a user-facing label for an Apple Health activity source."""
    if source_name in GARMIN_SOURCE_ALIASES:
        return GARMIN_SOURCE_LABEL
    return source_name


def normalize_activity_source(source_name: str) -> str:
    """Collapse Garmin Apple Health aliases to the canonical preferred source."""
    if source_name in GARMIN_SOURCE_ALIASES:
        return GARMIN_SOURCE
    return source_name


class ActivityRepository:
    """Load steps and workouts from Apple Health records."""

    def __init__(self, database: Database | None = None) -> None:
        self._database = database or Database()

    def has_data(self) -> bool:
        """Return whether any steps or workouts exist."""
        return self._has_any_steps() or self.resolve_workout_source() is not None

    def resolve_workout_source(self) -> str | None:
        """Pick the highest-priority source that has workout data."""
        for source in PREFERRED_ACTIVITY_SOURCES:
            if self._has_workouts(source):
                return source
            if source == GARMIN_SOURCE:
                for alias in GARMIN_SOURCE_ALIASES:
                    if alias != source and self._has_workouts(alias):
                        return GARMIN_SOURCE
        return self._best_fallback_workout_source()

    def load_steps(self) -> pd.DataFrame:
        """Load daily step totals, resolving source conflicts per day."""
        by_source = self._load_daily_steps_by_source()
        if by_source.empty:
            return pd.DataFrame(
                columns=["date", "value", "unit", "reading_count", "label", "source_name"]
            )

        by_source = self._normalize_source_frame(by_source)
        resolved = self._resolve_daily_by_source(by_source)
        resolved = resolved.copy()
        resolved["label"] = ACTIVITY_STEP_METRIC.label
        return resolved.sort_values("date").reset_index(drop=True)

    def load_daily_energy_burned(self) -> pd.DataFrame:
        """Load daily calories spent as active + basal from Polar/Garmin."""
        active = self._normalize_source_frame(
            self._load_daily_energy_component_by_source(ACTIVE_ENERGY_METRIC.record_type)
        )
        basal = self._normalize_source_frame(
            self._load_daily_energy_component_by_source(BASAL_ENERGY_RECORD_TYPE)
        )
        if active.empty and basal.empty:
            return pd.DataFrame(
                columns=["date", "value", "unit", "reading_count", "label", "source_name"]
            )

        fallback_basal = self._load_daily_fallback_basal()
        preferred = self._preferred_energy_by_source(active, basal)
        if preferred.empty:
            return pd.DataFrame(
                columns=["date", "value", "unit", "reading_count", "label", "source_name"]
            )

        rows: list[dict] = []
        for row in preferred.itertuples(index=False):
            active_value = float(row.active_kcal) if pd.notna(row.active_kcal) else 0.0
            basal_value = float(row.basal_kcal) if pd.notna(row.basal_kcal) else None
            if basal_value is None:
                fallback = fallback_basal.get(row.date)
                basal_value = float(fallback) if fallback is not None else 0.0
            total = active_value + basal_value
            if total <= 0:
                continue
            rows.append(
                {
                    "date": row.date,
                    "value": total,
                    "unit": row.unit or "kcal",
                    "reading_count": int(row.reading_count),
                    "label": ACTIVE_ENERGY_METRIC.label,
                    "source_name": row.source_name,
                }
            )

        if not rows:
            return pd.DataFrame(
                columns=["date", "value", "unit", "reading_count", "label", "source_name"]
            )
        return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)

    def has_energy_data(self) -> bool:
        """Return whether any Polar or Garmin energy records exist."""
        count = self._database.query(
            f"""
            SELECT 1 AS present
            FROM apple_health_records
            WHERE type IN (?, ?)
              AND value IS NOT NULL
              AND source_name IN ({", ".join("?" for _ in _ENERGY_SOURCE_NAMES)})
            LIMIT 1
            """,
            [
                ACTIVE_ENERGY_METRIC.record_type,
                BASAL_ENERGY_RECORD_TYPE,
                *_ENERGY_SOURCE_NAMES,
            ],
        )
        return not count.empty

    @staticmethod
    def describe_steps_sources(steps_df: pd.DataFrame) -> str:
        """Return a readable summary of step sources used in the chart data."""
        if steps_df.empty:
            return "unknown source"
        sources = sorted(
            {display_activity_source(str(name)) for name in steps_df["source_name"].unique()}
        )
        if len(sources) == 1:
            return sources[0]
        return ", ".join(sources)

    def load_workout_breakdown(self) -> pd.DataFrame:
        """Load daily workout totals from Polar and Garmin, dropping near-duplicates."""
        empty = pd.DataFrame(
            columns=[
                "date",
                "activity_type",
                "activity",
                "workout_count",
                "total_duration",
                "source_name",
            ]
        )
        sessions = self._load_merged_workout_sessions()
        if sessions.empty:
            return empty

        daily = (
            sessions.groupby(["date", "source_name", "workout_activity_type"], as_index=False)
            .agg(
                workout_count=("duration", "count"),
                total_duration=("duration", "sum"),
            )
            .rename(columns={"workout_activity_type": "activity_type"})
            .sort_values(["date", "source_name", "activity_type"])
        )
        daily["activity"] = daily["activity_type"].map(format_workout_activity)
        return daily.reset_index(drop=True)

    def list_workout_activities(self) -> list[str]:
        """Return sorted readable activity labels present in the data."""
        breakdown = self.load_workout_breakdown()
        if breakdown.empty:
            return []
        return sorted(breakdown["activity"].unique().tolist())

    @staticmethod
    def describe_workout_sources(workouts_df: pd.DataFrame) -> str:
        """Return a readable summary of workout sources used in the chart data."""
        if workouts_df.empty:
            return "unknown source"
        sources = sorted(
            {display_activity_source(str(name)) for name in workouts_df["source_name"].unique()}
        )
        if len(sources) == 1:
            return sources[0]
        return ", ".join(sources)

    def load_workout_sessions(self) -> pd.DataFrame:
        """Load individual workout sessions after Polar/Garmin near-duplicate removal."""
        sessions = self._load_merged_workout_sessions()
        if sessions.empty:
            return pd.DataFrame(
                columns=[
                    "start_date",
                    "workout_activity_type",
                    "duration",
                    "duration_unit",
                    "total_distance",
                    "total_distance_unit",
                ]
            )
        return sessions[
            [
                "start_date",
                "workout_activity_type",
                "duration",
                "duration_unit",
                "total_distance",
                "total_distance_unit",
            ]
        ].reset_index(drop=True)

    def _load_merged_workout_sessions(self) -> pd.DataFrame:
        """Combine Polar and Garmin sessions; keep Polar when both log the same workout."""
        sessions = self._load_workout_sessions_by_source(list(_ENERGY_SOURCE_NAMES))
        if sessions.empty:
            fallback = self._best_fallback_workout_source()
            if fallback is None:
                return pd.DataFrame(
                    columns=[
                        "start_date",
                        "workout_activity_type",
                        "duration",
                        "duration_unit",
                        "total_distance",
                        "total_distance_unit",
                        "source_name",
                        "date",
                    ]
                )
            sessions = self._load_workout_sessions_by_source([fallback])
            if sessions.empty:
                return sessions

        sessions = sessions.copy()
        sessions["source_name"] = sessions["source_name"].map(normalize_activity_source)
        sessions["start_date"] = pd.to_datetime(sessions["start_date"], utc=True)
        sessions["date"] = sessions["start_date"].dt.date
        return self._dedupe_workout_sessions(sessions).sort_values("start_date").reset_index(
            drop=True
        )

    def _dedupe_workout_sessions(self, sessions: pd.DataFrame) -> pd.DataFrame:
        """Drop Garmin sessions that match a Polar session by type and start time."""
        if sessions.empty:
            return sessions

        preferred = set(PREFERRED_ACTIVITY_SOURCES)
        polar = sessions[sessions["source_name"] == POLAR_SOURCE]
        garmin = sessions[sessions["source_name"] == GARMIN_SOURCE]
        other = sessions[~sessions["source_name"].isin(preferred)]

        if polar.empty or garmin.empty:
            return sessions

        window = pd.Timedelta(minutes=WORKOUT_DEDUP_WINDOW_MINUTES)
        keep_garmin_idx: list[int] = []
        for idx, row in garmin.iterrows():
            same_type = polar[polar["workout_activity_type"] == row["workout_activity_type"]]
            if same_type.empty:
                keep_garmin_idx.append(idx)
                continue
            deltas = (same_type["start_date"] - row["start_date"]).abs()
            if (deltas <= window).any():
                continue
            keep_garmin_idx.append(idx)

        kept_garmin = garmin.loc[keep_garmin_idx]
        return pd.concat([polar, kept_garmin, other], ignore_index=True)

    def _load_workout_sessions_by_source(self, source_names: list[str]) -> pd.DataFrame:
        if not source_names:
            return pd.DataFrame(
                columns=[
                    "start_date",
                    "workout_activity_type",
                    "duration",
                    "duration_unit",
                    "total_distance",
                    "total_distance_unit",
                    "source_name",
                ]
            )
        placeholders = ", ".join("?" for _ in source_names)
        return self._database.query(
            f"""
            SELECT
                start_date,
                workout_activity_type,
                duration,
                duration_unit,
                total_distance,
                total_distance_unit,
                source_name
            FROM apple_health_workouts
            WHERE source_name IN ({placeholders})
            ORDER BY start_date
            """,
            source_names,
        )

    def _has_any_steps(self) -> bool:
        count = self._database.query(
            """
            SELECT 1 AS present
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
            LIMIT 1
            """,
            [ACTIVITY_STEP_METRIC.record_type],
        )
        return not count.empty

    def _has_workouts(self, source_name: str) -> bool:
        count = self._database.query(
            """
            SELECT 1 AS present
            FROM apple_health_workouts
            WHERE source_name = ?
            LIMIT 1
            """,
            [source_name],
        )
        return not count.empty

    def _resolve_daily_by_source(self, by_source: pd.DataFrame) -> pd.DataFrame:
        """Pick one source per day, using priority only when several sources overlap."""
        rows: list[pd.Series] = []
        for _, group in by_source.groupby("date", sort=True):
            if len(group) == 1:
                rows.append(group.iloc[0])
                continue
            rows.append(self._pick_preferred_source(group))

        return pd.DataFrame(rows)

    def _pick_preferred_source(self, group: pd.DataFrame) -> pd.Series:
        """Resolve same-day values from Polar, then Garmin, then the highest fallback."""
        for source in PREFERRED_ACTIVITY_SOURCES:
            match = group[group["source_name"] == source]
            if not match.empty:
                return match.iloc[0]

        fallback = group.sort_values("value", ascending=False).iloc[0]
        return fallback

    def _pick_conflicting_steps(self, group: pd.DataFrame) -> pd.Series:
        """Resolve same-day steps from Polar, then Garmin, then Apple Health."""
        return self._pick_preferred_source(group)

    @staticmethod
    def _normalize_source_frame(frame: pd.DataFrame) -> pd.DataFrame:
        if frame.empty:
            return frame
        normalized = frame.copy()
        normalized["source_name"] = normalized["source_name"].map(normalize_activity_source)
        return (
            normalized.groupby(["date", "source_name"], as_index=False)
            .agg(
                value=("value", "sum"),
                unit=("unit", "first"),
                reading_count=("reading_count", "sum"),
            )
            .sort_values(["date", "source_name"])
        )

    def _preferred_energy_by_source(
        self,
        active: pd.DataFrame,
        basal: pd.DataFrame,
    ) -> pd.DataFrame:
        """Pick Polar/Garmin per day and combine active + basal from that source."""
        frames = [frame for frame in (active, basal) if not frame.empty]
        if not frames:
            return pd.DataFrame(
                columns=["date", "source_name", "active_kcal", "basal_kcal", "unit", "reading_count"]
            )

        preferred_sources = set(PREFERRED_ACTIVITY_SOURCES)
        candidates = pd.concat(frames, ignore_index=True)
        candidates = candidates[candidates["source_name"].isin(preferred_sources)]
        if candidates.empty:
            return pd.DataFrame(
                columns=["date", "source_name", "active_kcal", "basal_kcal", "unit", "reading_count"]
            )

        chosen_rows: list[pd.Series] = []
        for _, group in candidates.groupby("date", sort=True):
            chosen_rows.append(self._pick_preferred_source(group))
        chosen = pd.DataFrame(chosen_rows)[["date", "source_name"]].drop_duplicates()

        active_lookup = active.rename(columns={"value": "active_kcal"})
        basal_lookup = basal.rename(columns={"value": "basal_kcal"})
        merged = chosen.merge(
            active_lookup[["date", "source_name", "active_kcal", "unit", "reading_count"]],
            on=["date", "source_name"],
            how="left",
        ).merge(
            basal_lookup[["date", "source_name", "basal_kcal", "reading_count"]].rename(
                columns={"reading_count": "basal_reading_count"}
            ),
            on=["date", "source_name"],
            how="left",
        )
        merged["reading_count"] = (
            merged["reading_count"].fillna(0) + merged["basal_reading_count"].fillna(0)
        ).astype(int)
        merged["unit"] = merged["unit"].fillna("kcal")
        return merged.drop(columns=["basal_reading_count"])

    def _load_daily_fallback_basal(self) -> dict:
        """Basal energy from sources other than Polar/Garmin, for Garmin gaps."""
        result = self._database.query(
            f"""
            SELECT
                CAST(start_date AS DATE) AS date,
                SUM(value) AS value
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
              AND source_name NOT IN ({", ".join("?" for _ in _ENERGY_SOURCE_NAMES)})
            GROUP BY 1
            ORDER BY 1
            """,
            [BASAL_ENERGY_RECORD_TYPE, *_ENERGY_SOURCE_NAMES],
        )
        if result.empty:
            return {}
        return {
            row.date: float(row.value)
            for row in result.itertuples(index=False)
            if pd.notna(row.value)
        }

    def _load_daily_energy_component_by_source(self, record_type: str) -> pd.DataFrame:
        return self._database.query(
            f"""
            SELECT
                CAST(start_date AS DATE) AS date,
                source_name,
                SUM(value) AS value,
                ANY_VALUE(unit) AS unit,
                COUNT(*) AS reading_count
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
              AND source_name IN ({", ".join("?" for _ in _ENERGY_SOURCE_NAMES)})
            GROUP BY 1, 2
            ORDER BY 1, 2
            """,
            [record_type, *_ENERGY_SOURCE_NAMES],
        )

    def _load_daily_steps_by_source(self) -> pd.DataFrame:
        return self._database.query(
            """
            SELECT
                CAST(start_date AS DATE) AS date,
                source_name,
                SUM(value) AS value,
                ANY_VALUE(unit) AS unit,
                COUNT(*) AS reading_count
            FROM apple_health_records
            WHERE type = ?
              AND value IS NOT NULL
            GROUP BY 1, 2
            ORDER BY 1, 2
            """,
            [ACTIVITY_STEP_METRIC.record_type],
        )

    def _best_fallback_workout_source(self) -> str | None:
        result = self._database.query(
            f"""
            SELECT source_name
            FROM apple_health_workouts
            WHERE source_name NOT IN ({", ".join("?" for _ in _ENERGY_SOURCE_NAMES)})
            GROUP BY source_name
            ORDER BY COUNT(*) DESC
            LIMIT 1
            """,
            list(_ENERGY_SOURCE_NAMES),
        )
        if result.empty:
            return None
        return str(result.iloc[0]["source_name"])
