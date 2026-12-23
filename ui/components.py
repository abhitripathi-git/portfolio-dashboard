"""Shared, theme-adaptive, Privacy-Mode-aware UI components for modern data-first presentation."""

from __future__ import annotations

import html
from typing import Any, Sequence

import streamlit as st

from ui.formatters import COLOR_PALETTE, format_inr_compact


def render_kpi_grid(cards: Sequence[dict[str, Any]], cols: int = 5) -> None:
    """Render a symmetrical, responsive KPI card grid with uniform heights & Privacy Mode support."""
    if not cards:
        return
    cls_cols = f"kpi-grid kpi-cols-{max(2, min(5, int(cols)))}"
    parts = [f'<div class="{cls_cols}">']
    for c in cards:
        label = html.escape(str(c.get("label", "")))
        value = html.escape(str(c.get("value", "—")))
        sub = str(c.get("sub") or "").strip()
        tone = str(c.get("tone") or "neu")
        sub_html = (
            f'<div class="kpi-sub"><span class="kpi-pill {html.escape(tone)} privacy-blur">{html.escape(sub)}</span></div>'
            if sub
            else ""
        )
        parts.append(
            '<div class="kpi-card">'
            f'<div class="kpi-label">{label}</div>'
            f'<div class="kpi-value privacy-blur">{value}</div>'
            f"{sub_html}"
            "</div>"
        )
    parts.append("</div>")
    st.markdown("".join(parts), unsafe_allow_html=True)


def build_segmented_bar_html(
    title: str,
    segments: Sequence[dict[str, Any]],
    subtitle: str = "",
    empty_text: str = "No positive values to display.",
) -> str:
    """Build HTML for a crisp horizontal proportional bar with flat internal joins & aligned legend."""
    positive = [s for s in segments if float(s.get("value") or 0.0) > 0]
    total = sum(float(s["value"]) for s in positive)
    hdr_sub = f'<span class="ui-card-sub">{html.escape(subtitle)}</span>' if subtitle else ""
    if not positive or total <= 0:
        return (
            f'<div class="ui-card"><div class="ui-card-head"><span class="ui-card-title">{html.escape(title)}</span>{hdr_sub}</div>'
            f'<div class="ui-card-sub">{html.escape(empty_text)}</div></div>'
        )

    bar_parts = []
    leg_parts = []
    for idx, seg in enumerate(positive):
        val = float(seg["value"])
        pct = (val / total) * 100.0
        color = str(seg.get("color") or COLOR_PALETTE[idx % len(COLOR_PALETTE)])
        lbl = html.escape(str(seg.get("label", "")))
        title_attr = f"{lbl}: {pct:.1f}% ({format_inr_compact(val)})"
        bar_parts.append(
            f'<div class="seg-fill" style="width:{max(pct, 0.8):.2f}%;background:{color};" title="{html.escape(title_attr)}"></div>'
        )
        leg_parts.append(
            '<div class="seg-leg-item">'
            f'<span class="seg-dot" style="background:{color};"></span>'
            '<div class="seg-leg-text">'
            f'<div class="seg-leg-lbl">{lbl}</div>'
            f'<div class="seg-leg-val privacy-blur">{pct:.1f}% · {html.escape(format_inr_compact(val))}</div>'
            "</div>"
            "</div>"
        )

    return (
        '<div class="ui-card">'
        f'<div class="ui-card-head"><span class="ui-card-title">{html.escape(title)}</span>{hdr_sub}</div>'
        f'<div class="seg-track">{"".join(bar_parts)}</div>'
        f'<div class="seg-legend">{"".join(leg_parts)}</div>'
        "</div>"
    )


def render_segmented_bar(
    title: str,
    segments: Sequence[dict[str, Any]],
    subtitle: str = "",
    empty_text: str = "No positive values to display.",
) -> None:
    """Render a standalone horizontal proportional bar card."""
    st.markdown(
        build_segmented_bar_html(title=title, segments=segments, subtitle=subtitle, empty_text=empty_text),
        unsafe_allow_html=True,
    )


def build_breakdown_card_html(
    title: str,
    rows: Sequence[dict[str, Any]],
    subtitle: str = "",
    bar_color: str = "#3B6FD8",
) -> str:
    """Build HTML for compact aligned rows with inline fill bars & locked vertical P&L columns."""
    hdr_sub = f'<span class="ui-card-sub">{html.escape(subtitle)}</span>' if subtitle else ""
    if not rows:
        return (
            f'<div class="ui-card"><div class="ui-card-head"><span class="ui-card-title">{html.escape(title)}</span>{hdr_sub}</div>'
            '<div class="ui-card-sub">No data in current scope.</div></div>'
        )

    body_parts = []
    for r in rows:
        lbl = html.escape(str(r.get("label", "")))
        cnt = r.get("count")
        cnt_html = f' <span class="bd-cnt">({int(cnt)})</span>' if cnt is not None else ""
        wt = max(0.0, min(100.0, float(r.get("weight_pct") or 0.0)))
        cur_txt = html.escape(format_inr_compact(r.get("current")))
        inv_val = r.get("invested")
        pnl_pct = r.get("pnl_pct")
        if pnl_pct is not None and inv_val is not None and float(inv_val) > 0:
            tone = "pos" if float(pnl_pct) > 0 else ("neg" if float(pnl_pct) < 0 else "neu")
            pnl_html = f'<span class="kpi-pill {tone} privacy-blur">{float(pnl_pct):+.1f}%</span>'
        else:
            pnl_html = ""
        fill_style = f"width:{wt:.2f}%;background:{bar_color};" + ("min-width:6px;" if wt > 0 else "")
        body_parts.append(
            '<div class="bd-row">'
            '<div class="bd-top">'
            f'<div class="bd-name">{lbl}{cnt_html}</div>'
            f'<div class="bd-nums"><span class="bd-wt">{wt:.1f}%</span>'
            f'<span class="bd-val privacy-blur">{cur_txt}</span>{pnl_html}</div>'
            "</div>"
            f'<div class="bd-track"><div class="bd-fill" style="{fill_style}"></div></div>'
            "</div>"
        )

    return (
        '<div class="ui-card">'
        f'<div class="ui-card-head"><span class="ui-card-title">{html.escape(title)}</span>{hdr_sub}</div>'
        f'{"".join(body_parts)}'
        "</div>"
    )


def render_breakdown_card(
    title: str,
    rows: Sequence[dict[str, Any]],
    subtitle: str = "",
    bar_color: str = "#3B6FD8",
) -> None:
    """Render a standalone breakdown card."""
    st.markdown(
        build_breakdown_card_html(title=title, rows=rows, subtitle=subtitle, bar_color=bar_color),
        unsafe_allow_html=True,
    )


def render_card_row(left_html: str, right_html: str) -> None:
    """Render two cards inside one shared CSS Grid so heights & 50/50 center seam stay pixel-exact."""
    st.markdown(f'<div class="card-row-2">{left_html}{right_html}</div>', unsafe_allow_html=True)


def render_attention_strip(items: Sequence[dict[str, str]]) -> None:
    """Render a calm, scannable action strip highlighting only items requiring attention."""
    if not items:
        return
    pills = []
    for it in items:
        tone = html.escape(str(it.get("tone") or "info"))
        text = html.escape(str(it.get("text") or ""))
        if text:
            pills.append(f'<span class="attn-pill {tone}">{text}</span>')
    if pills:
        st.markdown(f'<div class="attn-strip">{"".join(pills)}</div>', unsafe_allow_html=True)
