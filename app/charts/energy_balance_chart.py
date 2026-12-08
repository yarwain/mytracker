"""Calories spent vs consumed chart with a diff subplot below."""

import altair as alt
import pandas as pd

from app.charts.aggregation import Period
from app.charts.scales import tight_y_domain
from app.charts.theme import (
    BODY_MASS_COLOR,
    BODY_MASS_PANEL_HEIGHT,
    BODY_MASS_SHADOW,
    MACRO_PANEL_HEIGHT,
    date_encoding,
    date_tooltip_title,
    finalize,
    quantity_axis,
)
from app.config import BODY_MASS_AXIS_FLOOR_KG

SPENT_COLOR = "#ff7f0e"
CONSUMED_COLOR = "#2ca02c"
DIFF_COLOR = "#546e7a"
DIFF_SHADOW = "#b0bec5"


class EnergyBalanceChart:
    """Build spent/consumed lines with a bold diff line subplot below."""

    _SERIES_LABELS = {
        "spent_kcal": "Calories spent",
        "consumed_kcal": "Calories consumed",
    }

    def build(
        self,
        df: pd.DataFrame,
        *,
        period: Period = "weekly",
        body_mass_df: pd.DataFrame | None = None,
    ) -> alt.Chart:
        """Plot calories spent and consumed with a diff subplot."""
        if df.empty:
            return finalize(alt.Chart(pd.DataFrame({"date": [], "kcal": []})).mark_point())

        plot_df = df.copy()
        plot_df["date"] = pd.to_datetime(plot_df["date"])
        date_title = date_tooltip_title(period)
        x_enc = date_encoding(period)
        top_x = date_encoding(period, hide_axis=True)
        bottom_x = date_encoding(period, title=date_title)
        y_enc = quantity_axis("kcal:Q", "Calories (kcal)", value_format=",.0f", zero=True)

        lines_df = self._line_frame(plot_df)
        diff_df = plot_df.dropna(subset=["diff_kcal"]).copy()

        main_lines = (
            alt.Chart(lines_df)
            .mark_line(point=True, strokeWidth=2)
            .encode(
                x=x_enc,
                y=y_enc,
                color=alt.Color(
                    "series:N",
                    title="Series",
                    scale=alt.Scale(
                        domain=list(self._SERIES_LABELS.values()),
                        range=[SPENT_COLOR, CONSUMED_COLOR],
                    ),
                ),
                tooltip=[
                    alt.Tooltip("date:T", title=date_title, format="%d %b %Y"),
                    alt.Tooltip("series:N", title="Series"),
                    alt.Tooltip("kcal:Q", title="kcal", format=",.0f"),
                ],
            )
        )

        main_chart = main_lines.encode(x=top_x).properties(height=MACRO_PANEL_HEIGHT)

        if diff_df.empty:
            return finalize(main_chart)

        diff_y = quantity_axis(
            "diff_kcal:Q",
            "Consumed − spent (kcal)",
            value_format=",.0f",
            zero=True,
        )
        diff_tooltip = [
            alt.Tooltip("date:T", title=date_title, format="%d %b %Y"),
            alt.Tooltip("diff_kcal:Q", title="Consumed − spent", format=",.0f"),
        ]

        diff_shadow = (
            alt.Chart(diff_df)
            .mark_line(strokeWidth=6, color=DIFF_SHADOW, opacity=0.45)
            .encode(x=bottom_x, y=diff_y)
        )
        diff_line = (
            alt.Chart(diff_df)
            .mark_line(point=True, strokeWidth=3, color=DIFF_COLOR)
            .encode(x=bottom_x, y=diff_y, tooltip=diff_tooltip)
        )
        diff_layers: list[alt.Chart] = [diff_shadow, diff_line]

        body_mass_plot = self._align_body_mass_dates(plot_df, body_mass_df)
        if not body_mass_plot.empty:
            unit = self._series_unit(body_mass_plot)
            axis_title = f"Body mass ({unit})"
            _, y_max = tight_y_domain(body_mass_plot["value"])
            body_mass_y = quantity_axis(
                "value:Q",
                axis_title,
                value_format=",.1f",
                domain=(BODY_MASS_AXIS_FLOOR_KG, y_max),
                orient="right",
            )
            body_mass_tooltip = [
                alt.Tooltip("date:T", title=date_title, format="%d %b %Y"),
                alt.Tooltip("value:Q", title="Body mass", format=",.2f"),
                alt.Tooltip("unit:N", title="Unit"),
            ]
            diff_layers.append(
                alt.Chart(body_mass_plot)
                .mark_line(strokeWidth=6, color=BODY_MASS_SHADOW, opacity=0.45)
                .encode(x=bottom_x, y=body_mass_y)
            )
            diff_layers.append(
                alt.Chart(body_mass_plot)
                .mark_line(point=True, strokeWidth=3, color=BODY_MASS_COLOR)
                .encode(x=bottom_x, y=body_mass_y, tooltip=body_mass_tooltip)
            )

        diff_chart = alt.layer(*diff_layers).properties(height=BODY_MASS_PANEL_HEIGHT)
        if not body_mass_plot.empty:
            diff_chart = diff_chart.resolve_scale(y="independent")

        return finalize(
            alt.vconcat(main_chart, diff_chart).resolve_scale(x="shared"),
            height=None,
        )

    def _line_frame(self, plot_df: pd.DataFrame) -> pd.DataFrame:
        frames: list[pd.DataFrame] = []
        for column, label in self._SERIES_LABELS.items():
            part = plot_df[["date", column]].dropna(subset=[column]).copy()
            if part.empty:
                continue
            part = part.rename(columns={column: "kcal"})
            part["series"] = label
            frames.append(part)
        if not frames:
            return pd.DataFrame(columns=["date", "kcal", "series"])
        return pd.concat(frames, ignore_index=True)

    @staticmethod
    def _align_body_mass_dates(
        balance_df: pd.DataFrame,
        body_mass_df: pd.DataFrame | None,
    ) -> pd.DataFrame:
        """Keep body mass points on the same dates as the energy-balance chart."""
        if body_mass_df is None or body_mass_df.empty:
            return pd.DataFrame(columns=["date", "value", "unit"])
        body_mass_plot = body_mass_df.dropna(subset=["value"]).copy()
        if body_mass_plot.empty:
            return body_mass_plot
        body_mass_plot["date"] = pd.to_datetime(body_mass_plot["date"])
        balance_dates = pd.to_datetime(balance_df["date"]).drop_duplicates()
        return body_mass_plot[body_mass_plot["date"].isin(balance_dates)].sort_values("date")

    @staticmethod
    def _series_unit(df: pd.DataFrame) -> str:
        if "unit" not in df.columns:
            return "kg"
        unit = df["unit"].dropna()
        if unit.empty:
            return "kg"
        return str(unit.iloc[0])
