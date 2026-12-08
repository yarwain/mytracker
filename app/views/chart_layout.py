"""Streamlit layout helpers for chart sections."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import altair as alt
import pandas as pd
import streamlit as st


@contextmanager
def chart_panel(
    title: str,
    *,
    subtitle: str | None = None,
    key: str | None = None,
) -> Iterator[bool]:
    """Render a bordered chart card with a clickable Hide/Show control.

    Yields True when the plot body should render, False when hidden.
    """
    state_key = f"chart_panel_visible_{key or title}"
    if state_key not in st.session_state:
        st.session_state[state_key] = True
    visible = bool(st.session_state[state_key])

    with st.container(border=True):
        header, toggle = st.columns([6, 1])
        with header:
            st.markdown(f"**{title}**")
        with toggle:
            label = "Hide" if visible else "Show"
            if st.button(label, key=f"{state_key}_toggle", use_container_width=True):
                st.session_state[state_key] = not visible
                st.rerun()

        if not visible:
            yield False
            return

        if subtitle:
            st.caption(subtitle)
        yield True


def render_chart(chart: alt.Chart) -> None:
    """Render an Altair chart at full container width."""
    st.altair_chart(chart, use_container_width=True)


def render_data_table(df: pd.DataFrame, *, sort_by: list[str] | None = None) -> None:
    """Render a compact always-visible data table below a chart."""
    if df.empty:
        return

    st.markdown("**Data table**")
    table = df.copy()
    if sort_by:
        table = table.sort_values(sort_by)
    st.dataframe(table, use_container_width=True, hide_index=True)


def filter_toolbar() -> None:
    """Render a compact section label for control rows."""
    st.markdown("**Controls**")
