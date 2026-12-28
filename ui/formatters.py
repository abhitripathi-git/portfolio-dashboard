"""Formatting, styling, extra_data flattening, and Plotly layout helpers."""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

COLOR_PALETTE = [
    "#3B6FD8",  # Muted Sapphire
    "#2B8A78",  # Sage Teal
    "#6C63AC",  # Soft Indigo
    "#C4843D",  # Warm Ochre
    "#4F86B8",  # Steel Blue
    "#9B5F8A",  # Dusty Plum
    "#5C8E6B",  # Forest Sage
    "#B86464",  # Muted Rose
]

GAIN_COLOR = "#16805C"
LOSS_COLOR = "#C2414B"


def inject_custom_css() -> None:
    """Inject modern, theme-adaptive styling for uniform KPI grids, cards, tabs, and layout."""
    css = """<style>
html, body, [class*="css"] {
    font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
}
[data-testid="stHeader"] {
    background: transparent;
}
.block-container {
    padding-top: 3.85rem;
    padding-bottom: 3rem;
    max-width: 1460px;
}
/* Uniform horizontal alignment across all Streamlit column rows, bordered cards & metrics */
[data-testid="stHeaderActionElements"],
a.header-anchor {
    display: none !important;
}
[data-testid="stVerticalBlockBorderWrapper"] {
    height: 100%;
    display: flex;
    flex-direction: column;
}
[data-testid="stVerticalBlockBorderWrapper"] > div {
    flex: 1 1 auto;
    display: flex;
    flex-direction: column;
}
/* Modern, calm dropzones & subtle alert surfaces */
[data-testid="stFileUploaderDropzone"] {
    min-height: 76px;
    padding: 0.85rem 1rem !important;
    border-radius: 12px !important;
    border: 1px dashed rgba(148, 163, 184, 0.42) !important;
    background: rgba(148, 163, 184, 0.035) !important;
    transition: border-color 0.15s ease, background 0.15s ease;
}
[data-testid="stFileUploaderDropzone"]:hover {
    border-color: rgba(59, 111, 216, 0.55) !important;
    background: rgba(59, 111, 216, 0.04) !important;
}
[data-testid="stAlert"] {
    border-radius: 12px !important;
}
[data-testid="stWidgetLabel"] p {
    font-size: 0.83rem;
    font-weight: 500;
    line-height: 1.3;
}
hr {
    margin: 0.65rem 0 !important;
    border-color: rgba(148, 163, 184, 0.16) !important;
}
[data-testid="stMetric"] {
    height: 100%;
    min-height: 112px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    background: linear-gradient(180deg, rgba(148, 163, 184, 0.08) 0%, rgba(148, 163, 184, 0.03) 100%);
    border: 1px solid rgba(148, 163, 184, 0.20);
    border-radius: 12px;
    padding: 0.9rem 1.05rem;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
    transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
}
[data-testid="stMetric"]:hover {
    transform: translateY(-2px);
    border-color: rgba(37, 99, 235, 0.38);
    box-shadow: 0 6px 18px rgba(37, 99, 235, 0.08);
}
[data-testid="stMetricLabel"] {
    font-size: 0.72rem;
    font-weight: 650;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    opacity: 0.72;
}
[data-testid="stMetricValue"] {
    font-size: clamp(1.06rem, 1.38vw, 1.38rem);
    font-weight: 750;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
    white-space: normal;
    overflow-wrap: anywhere;
    line-height: 1.18;
}
/* Hero header bar */
.hero-header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.85rem;
    padding: 1.05rem 1.35rem;
    margin-bottom: 1.1rem;
    border-radius: 16px;
    background: linear-gradient(135deg, rgba(148, 163, 184, 0.08) 0%, rgba(59, 111, 216, 0.05) 100%);
    border: 1px solid rgba(148, 163, 184, 0.22);
    box-shadow: 0 2px 12px rgba(15, 23, 42, 0.04);
}
.hero-title {
    font-size: 1.42rem;
    font-weight: 720;
    letter-spacing: -0.02em;
    line-height: 1.22;
}
.hero-sub {
    font-size: 0.82rem;
    opacity: 0.72;
    margin-top: 0.22rem;
}
.hero-badges {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
}
.owner-pill, .live-pill {
    display: inline-flex;
    align-items: center;
    padding: 0.28rem 0.78rem;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
}
.owner-pill {
    background: rgba(59, 111, 216, 0.11);
    color: #3B6FD8;
    border: 1px solid rgba(59, 111, 216, 0.24);
}
.live-pill {
    background: rgba(22, 128, 92, 0.11);
    color: #16805C;
    border: 1px solid rgba(22, 128, 92, 0.24);
}
/* Symmetrical responsive KPI Grid */
.kpi-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 0.78rem;
    margin-bottom: 0.95rem;
    align-items: stretch;
}
.kpi-grid.kpi-cols-4 { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.kpi-grid.kpi-cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.kpi-grid.kpi-cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
@media (max-width: 1180px) {
    .kpi-grid, .kpi-grid.kpi-cols-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 640px) {
    .kpi-grid, .kpi-grid.kpi-cols-4, .kpi-grid.kpi-cols-3, .kpi-grid.kpi-cols-2 { grid-template-columns: repeat(1, minmax(0, 1fr)); }
}
/* Symmetrical 50/50 paired card grid — pixel-identical heights & straight vertical seam */
.card-row-2 {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 0.85rem;
    align-items: stretch;
    margin-bottom: 0.85rem;
}
.card-row-2 > .ui-card {
    margin-bottom: 0;
    height: 100%;
    display: flex;
    flex-direction: column;
    justify-content: flex-start;
}
@media (max-width: 820px) {
    .card-row-2 { grid-template-columns: repeat(1, minmax(0, 1fr)); }
}
/* Unified modern data-first cards, segmented proportion bars & attention strip */
.ui-card {
    padding: 0.95rem 1.1rem;
    margin-bottom: 0.85rem;
    border-radius: 12px;
    background: linear-gradient(180deg, rgba(148, 163, 184, 0.075) 0%, rgba(148, 163, 184, 0.025) 100%);
    border: 1px solid rgba(148, 163, 184, 0.22);
    min-width: 0;
    overflow: hidden;
}
.ui-card-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.4rem;
    margin-bottom: 0.72rem;
}
.ui-card-title {
    font-size: 0.86rem;
    font-weight: 700;
    letter-spacing: -0.01em;
}
.ui-card-sub {
    font-size: 0.75rem;
    opacity: 0.76;
}
.seg-track {
    display: flex;
    width: 100%;
    height: 13px;
    border-radius: 999px;
    overflow: hidden;
    gap: 2px;
    background: rgba(148, 163, 184, 0.14);
    margin-bottom: 0.8rem;
}
.seg-fill { height: 100%; border-radius: 0; }
.seg-legend {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(128px, 1fr));
    gap: 0.55rem 0.85rem;
}
.seg-leg-item { display: flex; align-items: flex-start; gap: 0.45rem; }
.seg-dot { width: 9px; height: 9px; border-radius: 999px; margin-top: 0.28rem; flex-shrink: 0; }
.seg-leg-lbl { font-size: 0.74rem; font-weight: 620; opacity: 0.78; line-height: 1.25; }
.seg-leg-val { font-size: 0.80rem; font-weight: 680; font-variant-numeric: tabular-nums; line-height: 1.3; }
.bd-row { margin-bottom: 0.65rem; }
.bd-row:last-child { margin-bottom: 0.05rem; }
.bd-top { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; margin-bottom: 0.28rem; flex-wrap: nowrap; }
.bd-name { font-size: 0.83rem; font-weight: 620; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.bd-cnt { opacity: 0.72; font-size: 0.75rem; font-weight: 500; }
.bd-nums { display: flex; align-items: center; gap: 0.48rem; font-variant-numeric: tabular-nums; flex-shrink: 0; }
.bd-wt { font-size: 0.75rem; opacity: 0.76; min-width: 40px; text-align: right; }
.bd-val { font-size: 0.83rem; font-weight: 680; min-width: 78px; text-align: right; white-space: nowrap; }
.bd-nums .kpi-pill { min-width: 62px; justify-content: center; }
.bd-track { width: 100%; height: 6px; border-radius: 999px; background: rgba(148, 163, 184, 0.14); overflow: hidden; }
.bd-fill { height: 100%; border-radius: 999px; }
.attn-strip {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
    margin: 0 0 0.9rem 0;
}
.attn-pill {
    display: inline-flex;
    align-items: center;
    padding: 0.3rem 0.72rem;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 600;
    line-height: 1.35;
}
.attn-pill.warn { background: rgba(196, 132, 61, 0.14); color: #B0722C; border: 1px solid rgba(196, 132, 61, 0.30); }
.attn-pill.info { background: rgba(59, 111, 216, 0.11); color: #3B6FD8; border: 1px solid rgba(59, 111, 216, 0.25); }
.attn-pill.ok { background: rgba(22, 128, 92, 0.11); color: #16805C; border: 1px solid rgba(22, 128, 92, 0.25); }
.cmp-wrap { overflow-x: auto; margin-top: 0.35rem; }
.cmp-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.83rem;
    font-variant-numeric: tabular-nums;
}
.cmp-table th {
    font-size: 0.71rem;
    font-weight: 680;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    opacity: 0.72;
    padding: 0.45rem 0.65rem;
    border-bottom: 1px solid rgba(148, 163, 184, 0.22);
    text-align: right;
    white-space: nowrap;
}
.cmp-table th:first-child, .cmp-table td:first-child { text-align: left; }
.cmp-table td {
    padding: 0.56rem 0.65rem;
    border-bottom: 1px solid rgba(148, 163, 184, 0.12);
    text-align: right;
    white-space: nowrap;
}
.cmp-table tr:last-child td { border-bottom: none; }
.cmp-table tr.cmp-edge td {
    background: rgba(148, 163, 184, 0.06);
    font-weight: 680;
}
.cmp-pos { color: #16805C; }
.cmp-neg { color: #C2414B; }
@media (prefers-color-scheme: dark) {
    .cmp-pos { color: #34D399; }
    .cmp-neg { color: #F87171; }
}
.nw-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 1rem;
    padding: 0.62rem 1.05rem;
    margin: 0 0 0.9rem 0;
    border-radius: 12px;
    background: rgba(148, 163, 184, 0.065);
    border: 1px solid rgba(148, 163, 184, 0.20);
    font-size: 0.84rem;
}
.kpi-card {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    min-width: 0;
    overflow: hidden;
    min-height: 112px;
    padding: 0.95rem 1.05rem;
    border-radius: 12px;
    background: linear-gradient(180deg, rgba(148, 163, 184, 0.08) 0%, rgba(148, 163, 184, 0.025) 100%);
    border: 1px solid rgba(148, 163, 184, 0.22);
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.035);
    transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
}
.kpi-card:hover {
    transform: translateY(-2px);
    border-color: rgba(59, 111, 216, 0.42);
    box-shadow: 0 8px 20px rgba(59, 111, 216, 0.09);
}
.kpi-label {
    font-size: 0.72rem;
    font-weight: 650;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    opacity: 0.76;
    margin-bottom: 0.4rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.kpi-value {
    font-size: clamp(1.04rem, 1.35vw, 1.38rem);
    font-weight: 760;
    letter-spacing: -0.025em;
    font-variant-numeric: tabular-nums;
    line-height: 1.18;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.kpi-sub {
    margin-top: 0.48rem;
    display: flex;
    align-items: center;
    gap: 0.35rem;
    min-width: 0;
}
.kpi-pill {
    display: inline-flex;
    align-items: center;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    padding: 0.15rem 0.52rem;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
}
.kpi-pill.pos {
    background: rgba(22, 128, 92, 0.11);
    color: #16805C;
}
.kpi-pill.neg {
    background: rgba(194, 65, 75, 0.10);
    color: #C2414B;
}
.kpi-pill.warn {
    background: rgba(196, 132, 61, 0.14);
    color: #B0722C;
}
.kpi-pill.neu {
    background: rgba(148, 163, 184, 0.14);
    color: inherit;
    opacity: 0.85;
}
@media (prefers-color-scheme: dark) {
    .kpi-pill.pos, .attn-pill.ok { color: #34D399; background: rgba(52, 211, 153, 0.14); }
    .kpi-pill.neg { color: #F87171; background: rgba(248, 113, 113, 0.14); }
    .kpi-pill.warn, .attn-pill.warn { color: #FBBF24; background: rgba(251, 191, 36, 0.14); }
    .attn-pill.info { color: #60A5FA; background: rgba(96, 165, 250, 0.14); }
}
/* Tech & System strip */
.tech-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 0.75rem;
    margin-top: 0.4rem;
}
@media (max-width: 960px) {
    .tech-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.tech-tile {
    padding: 0.75rem 0.95rem;
    border-radius: 12px;
    background: rgba(148, 163, 184, 0.07);
    border: 1px solid rgba(148, 163, 184, 0.20);
}
.tech-tile-label {
    font-size: 0.7rem;
    font-weight: 650;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    opacity: 0.68;
}
.tech-tile-val {
    font-size: 0.9rem;
    font-weight: 650;
    margin-top: 0.2rem;
}
.tech-tile-sub {
    font-size: 0.75rem;
    opacity: 0.72;
    margin-top: 0.15rem;
}
/* Modern Segmented Pill Tabs — evenly spaced across full width (Streamlit 1.67+) */
[data-testid="stTabs"] [role="tablist"],
[data-baseweb="tab-list"] {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0.5rem;
    padding: 0.38rem;
    margin-bottom: 1.15rem;
    background: rgba(148, 163, 184, 0.07);
    border: 1px solid rgba(148, 163, 184, 0.18);
    border-radius: 13px;
    border-bottom: 1px solid rgba(148, 163, 184, 0.18);
}
[data-baseweb="tab-highlight"],
[data-baseweb="tab-border"] {
    display: none !important;
}
[data-testid="stTab"],
[data-baseweb="tab"] {
    flex: 1 1 0;
    min-width: max-content;
    justify-content: center;
    border-radius: 9px;
    padding: 0.54rem 1.05rem;
    font-weight: 600;
    font-size: 0.87rem;
    letter-spacing: -0.01em;
    transition: background 0.15s ease, color 0.15s ease;
}
[data-testid="stTab"][aria-selected="true"],
[data-baseweb="tab"][aria-selected="true"] {
    background: rgba(59, 111, 216, 0.12);
    color: #3B6FD8;
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.06);
}
/* Segmented Pill Controls (Streamlit 1.67+ uses stButtonGroup + data-variant + data-selected) */
.st-key-main_nav_control [data-testid="stButtonGroup"],
.st-key-main_nav_control [data-testid="stSegmentedControl"] {
    width: 100%;
    margin-bottom: 0.85rem;
}
.st-key-main_nav_control [data-testid="stButtonGroup"] > div,
.st-key-main_nav_control [data-testid="stSegmentedControl"] > div,
.st-key-main_nav_control [data-testid="stSegmentedControl"] [role="radiogroup"] {
    width: 100% !important;
}
.st-key-main_nav_control [data-testid="stButtonGroup"] button,
.st-key-main_nav_control [data-testid="stSegmentedControl"] button {
    flex: 1 1 0 !important;
    padding: 0.46rem 0.68rem !important;
}
[data-testid="stButtonGroup"] > div,
[data-testid="stSegmentedControl"] > div,
[data-testid="stSegmentedControl"] [role="radiogroup"] {
    display: flex !important;
    flex-wrap: nowrap !important;
    overflow-x: auto;
    gap: 0.25rem;
    padding: 0.22rem;
    background: rgba(148, 163, 184, 0.065);
    border: 1px solid rgba(148, 163, 184, 0.18);
    border-radius: 10px;
}
[data-testid="stButtonGroup"] button[data-variant="segmented_control"] {
    min-width: max-content;
    justify-content: center;
    border-radius: 8px !important;
    border-color: transparent !important;
    font-weight: 600 !important;
    font-size: 0.82rem !important;
    padding: 0.36rem 0.65rem !important;
    white-space: nowrap !important;
    transition: all 0.15s ease;
}
[data-testid="stButtonGroup"] button[data-variant="segmented_control"][data-selected]:not([data-disabled]) {
    background-color: rgba(59, 111, 216, 0.14) !important;
    border-color: rgba(59, 111, 216, 0.48) !important;
    color: #3B6FD8 !important;
    box-shadow: 0 1px 3px rgba(59, 111, 216, 0.10);
}
[data-testid="stButtonGroup"] button[data-variant="segmented_control"]:hover:not([data-selected]) {
    background-color: rgba(148, 163, 184, 0.12) !important;
}
/* Rounded DataFrames, Expanders, Inputs, Buttons, Popovers & Form Submits — unified Streamlit 1.67+ height */
[data-testid="stDataFrame"] {
    border: 1px solid rgba(148, 163, 184, 0.18);
    border-radius: 12px;
    overflow: hidden;
}
[data-testid="stExpander"] {
    border: 1px solid rgba(148, 163, 184, 0.18) !important;
    border-radius: 12px !important;
    background: rgba(148, 163, 184, 0.025);
}
[data-testid="stSelectbox"] div[role="combobox"],
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input {
    border-radius: 10px !important;
}
.stButton > button,
.stDownloadButton > button,
[data-testid="stPopoverButton"],
button[kind="primaryFormSubmit"],
button[kind="secondaryFormSubmit"] {
    min-height: 2.45rem;
    border-radius: 10px;
    font-weight: 550;
    border-color: rgba(148, 163, 184, 0.24);
    transition: all 0.15s ease;
}
.stButton > button[kind="primary"] {
    background-color: #3B6FD8 !important;
    border-color: #3B6FD8 !important;
    color: #FFFFFF !important;
    box-shadow: 0 1px 4px rgba(59, 111, 216, 0.22);
}
.stButton > button[kind="primary"]:hover {
    background-color: #315EC0 !important;
    border-color: #315EC0 !important;
}
</style>"""
    st.markdown(css, unsafe_allow_html=True)


def inject_privacy_mask_css(enabled: bool) -> None:
    """When enabled, blur ALL monetary figures (native metrics, custom KPI cards, bars & tables)."""
    if not enabled:
        return
    st.markdown(
        """<style>
[data-testid="stMetricValue"],
[data-testid="stMetricDelta"],
[data-testid="stDataFrame"],
.privacy-blur,
.kpi-value,
.kpi-pill,
.seg-leg-val,
.bd-val,
.nw-value {
    filter: blur(8px);
    user-select: none;
    transition: filter 0.18s ease;
}
[data-testid="stMetricValue"]:hover,
[data-testid="stMetricDelta"]:hover,
[data-testid="stDataFrame"]:hover,
.privacy-blur:hover,
.kpi-value:hover,
.kpi-pill:hover,
.seg-leg-val:hover,
.bd-val:hover,
.nw-value:hover {
    filter: blur(0px);
}
</style>""",
        unsafe_allow_html=True,
    )


def format_inr_compact(value: float | int | None) -> str:
    """Format INR compactly in Cr / L for sub-labels (e.g., '₹10.99 Cr')."""
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(num) or math.isinf(num):
        return "—"
    sign = "-" if num < 0 else ""
    a = abs(num)
    if a >= 1e7:
        return f"{sign}₹{a / 1e7:.2f} Cr"
    if a >= 1e5:
        return f"{sign}₹{a / 1e5:.2f} L"
    return f"{sign}₹{format_indian_number(a, decimals=0)}"


def format_indian_number(value: float | int | None, decimals: int = 0) -> str:
    """Format a number using Indian lakh/crore comma grouping."""
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(num) or math.isinf(num):
        return "—"

    sign = "-" if num < 0 else ""
    num = abs(num)
    formatted = f"{num:.{decimals}f}"
    if "." in formatted:
        int_part, dec_part = formatted.split(".", 1)
        dec_str = f".{dec_part}"
    else:
        int_part, dec_str = formatted, ""

    if len(int_part) <= 3:
        grouped = int_part
    else:
        last_three = int_part[-3:]
        rest = int_part[:-3]
        groups: list[str] = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        grouped = ",".join(reversed(groups)) + "," + last_three

    return f"{sign}{grouped}{dec_str}"


def format_inr(value: float | int | None, decimals: int = 0, signed: bool = False) -> str:
    """Format a numeric value in INR (₹) with Indian comma grouping."""
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(num) or math.isinf(num):
        return "—"
    prefix = "+" if signed and num > 0 else ("-" if num < 0 else "")
    return f"{prefix}₹{format_indian_number(abs(num), decimals=decimals)}"


def format_pct(value: float | int | None, decimals: int = 2, signed: bool = True) -> str:
    """Format a percentage value (already in 0-100 scale)."""
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(num) or math.isinf(num):
        return "—"
    prefix = "+" if signed and num > 0 else ""
    return f"{prefix}{num:.{decimals}f}%"


def format_xirr(xirr_decimal: float | None) -> str:
    """Format decimal XIRR (e.g. 0.154 -> '+15.40%')."""
    if xirr_decimal is None:
        return "N/A"
    try:
        val = float(xirr_decimal)
    except (TypeError, ValueError):
        return "N/A"
    return format_pct(val * 100.0, decimals=2, signed=True)


def _format_extra_val(val: Any) -> Any:
    if val is None or val == "":
        return None
    if isinstance(val, dict):
        if len(val) > 4:
            return f"{len(val)} items"
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return ", ".join(str(x) for x in val[:5]) + ("..." if len(val) > 5 else "")
    return val


def expand_extra_data_columns(
    rows: list[dict[str, Any]],
    reserved_keys: set[str] | None = None,
    skip_extra_keys: set[str] | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Convert row dicts into a DataFrame and expand `extra_data` keys as clean columns.

    Returns `(df, extra_column_names)`.
    """
    if not rows:
        return pd.DataFrame(), []

    reserved = {k.lower() for k in (reserved_keys or set())}
    skip = {k.lower() for k in (skip_extra_keys or set())}

    extra_keys_ordered: list[str] = []
    seen_extra: set[str] = set()
    for row in rows:
        ed = row.get("extra_data")
        if isinstance(ed, dict):
            for k, v in ed.items():
                ks = str(k).strip()
                if not ks or ks.lower() in skip or v in (None, "", {}):
                    continue
                if ks not in seen_extra:
                    seen_extra.add(ks)
                    extra_keys_ordered.append(ks)

    normalized_rows: list[dict[str, Any]] = []
    extra_col_names: dict[str, str] = {}
    for k in extra_keys_ordered:
        col_name = k if k.lower() not in reserved else f"Extra: {k}"
        extra_col_names[k] = col_name

    for row in rows:
        base = {k: v for k, v in row.items() if k != "extra_data"}
        ed = row.get("extra_data") if isinstance(row.get("extra_data"), dict) else {}
        for k in extra_keys_ordered:
            base[extra_col_names[k]] = _format_extra_val(ed.get(k))
        normalized_rows.append(base)

    df = pd.DataFrame(normalized_rows)
    return df, [extra_col_names[k] for k in extra_keys_ordered]


def short_scheme_name(name: str, max_len: int = 32) -> str:
    """Shorten verbose AMFI scheme names cleanly for legends, dropdowns, and cards."""
    import re

    txt = str(name or "").strip()
    if not txt:
        return ""
    txt = re.sub(r"\s*[-–]\s*(?:Direct|Regular)\s*(?:Plan)?\s*[-–]?\s*(?:Growth|IDCW|Dividend)?(?:\s*Option)?\s*$", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s+(?:Direct|Regular)\s+(?:Plan\s+)?(?:Growth|IDCW|Dividend)(?:\s+Option)?\s*$", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\bMutual\s+Fund\b", "MF", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\bFund\s*$", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s+", " ", txt).strip(" -–")
    if len(txt) <= max_len:
        return txt
    cut = txt[: max_len - 1].rsplit(" ", 1)[0]
    return (cut if len(cut) >= max_len // 2 else txt[: max_len - 1]).rstrip() + "…"


def style_plotly_fig(
    fig: go.Figure,
    title: str = "",
    height: int = 380,
    hovermode: str = "x unified",
) -> go.Figure:
    """Apply consistent modern styling with legend BELOW plot so titles never collide with legends."""
    fig.update_layout(
        title=(
            dict(
                text=title,
                font=dict(size=14, family="Inter, system-ui, sans-serif"),
                x=0.0,
                xanchor="left",
                y=0.97,
                yanchor="top",
                pad=dict(b=8),
            )
            if title
            else None
        ),
        font=dict(family="Inter, system-ui, sans-serif", size=12),
        height=height,
        margin=dict(l=16, r=24, t=48 if title else 24, b=82),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.26,
            xanchor="left",
            x=0.0,
            font=dict(size=11),
            entrywidthmode="pixels",
            tracegroupgap=8,
        ),
        hovermode=hovermode,
        hoverlabel=dict(font_size=12, font_family="Inter, system-ui, sans-serif"),
    )
    x_cfg: dict[str, Any] = dict(
        showgrid=True,
        gridcolor="rgba(148, 163, 184, 0.14)",
        zeroline=False,
        automargin=True,
        tickangle=0,
    )
    if hovermode == "x unified":
        x_cfg["nticks"] = 5
    fig.update_xaxes(**x_cfg)
    fig.update_yaxes(showgrid=True, gridcolor="rgba(148, 163, 184, 0.14)", zeroline=False, automargin=True)
    return fig
