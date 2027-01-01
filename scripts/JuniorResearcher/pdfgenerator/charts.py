"""Pure-Python deterministic inline SVG chart builders (zero matplotlib/pillow).

Produces crisp, print-safe, accessible SVG exhibits using IBM Plex Sans & Mono
and WCAG AAA color tokens.
"""

from __future__ import annotations

import html
import math
import re
import statistics
from typing import Optional

from pdfgenerator.schema import BalanceSheetVisualSpec, PeerMultipleBar, PeerValuationChartSpec


# WCAG AAA palette aligned with investor-report-v2.html
_NAVY = "#1E3A5F"
_NAVY_DEEP = "#0F172A"
_SLATE = "#475569"
_GRID = "#E2E8F0"
_AXIS = "#94A3B8"
_POSITIVE = "#0F5132"
_POSITIVE_BAR = "#147A4D"
_NEGATIVE_BAR = "#991B1B"
_NM_BG = "#F1F5F9"
_NM_BORDER = "#CBD5E1"

_FONT_SANS = "'IBM Plex Sans', sans-serif"
_FONT_MONO = "'IBM Plex Mono', monospace"

_OUTLIER_ABS_THRESHOLD = 60.0
_OUTLIER_MEDIAN_MULTIPLIER = 4.0


def _esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def _nice_axis_max(raw_max: float) -> tuple[float, list[float]]:
    """Computes a clean zero-based upper axis bound and 4-5 evenly spaced ticks."""
    if raw_max <= 0:
        return 10.0, [0.0, 2.5, 5.0, 7.5, 10.0]

    # Pick a clean step from {1, 2, 2.5, 5, 10, 15, 20, 25, 50, ...}
    rough_step = raw_max / 4.0
    magnitude = 10.0 ** math.floor(math.log10(rough_step))
    residual = rough_step / magnitude
    if residual <= 1.0:
        step = 1.0 * magnitude
    elif residual <= 2.0:
        step = 2.0 * magnitude
    elif residual <= 2.5:
        step = 2.5 * magnitude
    elif residual <= 5.0:
        step = 5.0 * magnitude
    else:
        step = 10.0 * magnitude

    axis_max = math.ceil(raw_max / step) * step
    if axis_max < raw_max * 1.015:
        axis_max += step

    ticks: list[float] = []
    cur = 0.0
    while cur <= axis_max + 1e-9:
        ticks.append(round(cur, 4))
        cur += step
    return axis_max, ticks


def _fmt_tick(val: float, suffix: str) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))}{suffix}"
    return f"{val:.1f}{suffix}"


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _normalize_peer(peer: PeerMultipleBar) -> PeerMultipleBar:
    """Normalizes swapped or equal positive range bounds before layout and outlier checks."""
    if peer.range_min is not None and peer.range_max is not None:
        lo, hi = (
            (peer.range_min, peer.range_max)
            if peer.range_min <= peer.range_max
            else (peer.range_max, peer.range_min)
        )
        if lo > 0 and hi == lo:
            point_val = peer.value if (peer.value is not None and peer.value > 0) else lo
            return peer.model_copy(
                update={"value": point_val, "range_min": None, "range_max": None}
            )
        if (lo, hi) != (peer.range_min, peer.range_max):
            return peer.model_copy(update={"range_min": lo, "range_max": hi})
    return peer


def _peer_is_range(peer: PeerMultipleBar) -> bool:
    return (
        peer.range_min is not None
        and peer.range_max is not None
        and peer.range_min > 0
        and peer.range_max > peer.range_min
    )


def _peer_is_nm(peer: PeerMultipleBar) -> bool:
    if _peer_is_range(peer):
        return False
    return peer.value is None or peer.value <= 0


def _peer_effective_max(peer: PeerMultipleBar) -> Optional[float]:
    if _peer_is_range(peer):
        return peer.range_max
    if peer.value is not None and peer.value > 0:
        return peer.value
    return None


def _peer_representative_value(peer: PeerMultipleBar) -> Optional[float]:
    if _peer_is_range(peer):
        assert peer.range_min is not None and peer.range_max is not None
        return (peer.range_min + peer.range_max) / 2.0
    if peer.value is not None and peer.value > 0:
        return peer.value
    return None


def _default_peer_label(peer: PeerMultipleBar, suffix: str) -> str:
    if peer.display_label:
        return peer.display_label
    if _peer_is_nm(peer):
        return "N/M"
    if _peer_is_range(peer):
        assert peer.range_min is not None and peer.range_max is not None
        return f"{_fmt_num(peer.range_min)}{suffix}–{_fmt_num(peer.range_max)}{suffix}"
    assert peer.value is not None
    return f"{_fmt_num(peer.value)}{suffix}"


def render_peer_valuation_svg(chart: PeerValuationChartSpec) -> str:
    """Renders a zero-based horizontal peer valuation bar/range chart as inline SVG.

    Handles:
    - Point bars (subject ticker highlighted in emerald, peers in navy)
    - Range bars (tinted 0 -> range_min base at opacity=0.22 + solid range_min -> range_max with end-caps)
    - Non-meaningful / negative / missing values (muted N/M badge at x=0)
    - Extreme outliers (> 60x or > 4x median): capped bar with broken-bar notch (//)
    """
    if not chart.peers:
        return ""

    peers = [_normalize_peer(p) for p in chart.peers]
    suffix = chart.unit_suffix or "×"

    # Compute median of positive representative values to detect extreme outliers
    rep_values = [v for p in peers if (v := _peer_representative_value(p)) is not None]
    median_val = statistics.median(rep_values) if rep_values else 0.0
    outlier_cutoff = (
        max(_OUTLIER_ABS_THRESHOLD, median_val * _OUTLIER_MEDIAN_MULTIPLIER)
        if median_val > 0
        else _OUTLIER_ABS_THRESHOLD
    )

    # Identify outliers and determine non-outlier scale ceiling
    non_outlier_maxes: list[float] = []
    outlier_flags: list[bool] = []
    for peer in peers:
        eff_max = _peer_effective_max(peer)
        is_outlier = eff_max is not None and eff_max > outlier_cutoff and len(rep_values) >= 2
        # Even for single-bar or all-high charts, only cap if there is at least one non-outlier peer
        outlier_flags.append(is_outlier)
        if eff_max is not None and not is_outlier:
            non_outlier_maxes.append(eff_max)

    if not non_outlier_maxes:
        # All peers exceed cutoff (or all are N/M): don't falsely cap everything
        outlier_flags = [False] * len(peers)
        non_outlier_maxes = [
            v for p in peers if (v := _peer_effective_max(p)) is not None
        ]

    raw_ceiling = max(non_outlier_maxes) if non_outlier_maxes else 10.0
    axis_max, ticks = _nice_axis_max(raw_ceiling)

    # Layout geometry (fits cleanly inside 6.9in printable width at ~560px coordinate space)
    width = 580
    left_pad = 112
    right_pad = 112
    top_pad = 18
    row_h = 34
    bar_h = 16
    bottom_pad = 30
    plot_w = width - left_pad - right_pad
    plot_h = len(peers) * row_h
    height = top_pad + plot_h + bottom_pad

    def x_of(val: float) -> float:
        clamped = max(0.0, min(val, axis_max))
        return left_pad + (clamped / axis_max) * plot_w

    axis_metric = re.sub(
        r"\(\s*FY\d{2,4}E(?:\s*/\s*NTM)?\s*\)",
        "(NTM Consensus)",
        chart.metric_label,
        flags=re.IGNORECASE,
    ).strip()

    parts: list[str] = []
    desc_items = [f"{p.name}: {_default_peer_label(p, suffix)}" for p in peers]
    aria_label = f"{chart.title} ({axis_metric}) — " + "; ".join(desc_items)

    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="{_esc(aria_label)}" '
        f'style="display:block;max-width:100%;height:auto;overflow:visible;">'
    )
    parts.append(f"<title>{_esc(chart.title)}</title>")
    parts.append(f"<desc>{_esc(aria_label)}</desc>")

    # Subtle vertical gridlines and bottom tick labels (zero-based)
    y_top = top_pad
    y_bottom = top_pad + plot_h
    for tick in ticks:
        tx = x_of(tick)
        stroke = _AXIS if tick == 0 else _GRID
        stroke_w = "1.1" if tick == 0 else "0.75"
        dash = "" if tick == 0 else ' stroke-dasharray="2,2"'
        parts.append(
            f'<line x1="{tx:.1f}" y1="{y_top}" x2="{tx:.1f}" y2="{y_bottom}" '
            f'stroke="{stroke}" stroke-width="{stroke_w}"{dash} />'
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{y_bottom + 15}" text-anchor="middle" '
            f'font-family="{_FONT_MONO}" font-size="8.5" fill="{_SLATE}">'
            f'{_esc(_fmt_tick(tick, suffix))}</text>'
        )

    # Bottom baseline
    parts.append(
        f'<line x1="{left_pad}" y1="{y_bottom}" x2="{left_pad + plot_w}" y2="{y_bottom}" '
        f'stroke="{_AXIS}" stroke-width="0.9" />'
    )

    # Bars
    for idx, (peer, is_outlier) in enumerate(zip(peers, outlier_flags)):
        cy = top_pad + idx * row_h + row_h / 2.0
        by = cy - bar_h / 2.0
        label = _default_peer_label(peer, suffix)
        bar_color = _POSITIVE_BAR if peer.is_subject else _NAVY
        text_color = _POSITIVE if peer.is_subject else _NAVY_DEEP
        name_weight = "700" if peer.is_subject else "500"

        # Subtle highlight row band constrained strictly to the plot area for subject company
        if peer.is_subject:
            parts.append(
                f'<rect x="{left_pad}" y="{top_pad + idx * row_h + 2:.1f}" width="{plot_w}" '
                f'height="{row_h - 4:.1f}" rx="2" fill="#ECFDF3" opacity="0.75" />'
            )

        # Peer name on left
        parts.append(
            f'<text x="{left_pad - 10}" y="{cy + 3.5:.1f}" text-anchor="end" '
            f'font-family="{_FONT_SANS}" font-size="10.2" font-weight="{name_weight}" '
            f'fill="{text_color}">{_esc(peer.name)}</text>'
        )

        if _peer_is_nm(peer):
            # Muted N/M badge anchored at x = 0, dynamically sized to fit custom labels
            badge_x = left_pad + 4
            badge_y = cy - 9
            badge_w = min(float(plot_w - 8), max(36.0, round(len(label) * 5.6 + 14.0, 1)))
            parts.append(
                f'<rect x="{badge_x:.1f}" y="{badge_y:.1f}" width="{badge_w:.1f}" height="18" rx="3" '
                f'fill="{_NM_BG}" stroke="{_NM_BORDER}" stroke-width="0.9" />'
            )
            parts.append(
                f'<text x="{badge_x + badge_w / 2.0:.1f}" y="{cy + 3.2:.1f}" text-anchor="middle" '
                f'font-family="{_FONT_MONO}" font-size="8.5" font-weight="600" fill="{_SLATE}">'
                f'{_esc(label)}</text>'
            )
            if peer.annotation:
                parts.append(
                    f'<text x="{badge_x + badge_w + 8.0:.1f}" y="{cy + 3.2:.1f}" text-anchor="start" '
                    f'font-family="{_FONT_SANS}" font-size="8.5" fill="{_SLATE}">'
                    f'{_esc(peer.annotation)}</text>'
                )
            continue

        if _peer_is_range(peer):
            assert peer.range_min is not None and peer.range_max is not None
            x_plot_end = float(left_pad + plot_w)
            if is_outlier:
                x_max = x_plot_end
                # Anchor capped outlier range bars inside the plot so they never extend past
                # x_plot_end and always span across the broken-bar notch at x_plot_end - 18.
                x_min = max(float(left_pad), min(x_of(peer.range_min), x_plot_end - 36.0))
                range_w = x_max - x_min
            else:
                raw_x_min = x_of(peer.range_min)
                x_max = x_of(peer.range_max)
                range_w = max(5.0, x_max - raw_x_min)
                x_min = max(float(left_pad), min(raw_x_min, x_plot_end - range_w))

            # Floating range bar (no solid fill from zero, so ranges never read as point bars)
            parts.append(
                f'<rect x="{x_min:.1f}" y="{by + 2:.1f}" width="{range_w:.1f}" height="{bar_h - 4}" '
                f'rx="2" fill="{bar_color}" opacity="0.88" />'
            )

            # End-caps at in-scale range_min and range_max
            cap_top = by - 2.0
            cap_bot = by + bar_h + 2.0
            if not (is_outlier and peer.range_min > axis_max):
                parts.append(
                    f'<line x1="{x_min:.1f}" y1="{cap_top:.1f}" x2="{x_min:.1f}" y2="{cap_bot:.1f}" '
                    f'stroke="{bar_color}" stroke-width="2" />'
                )
            if not is_outlier:
                parts.append(
                    f'<line x1="{x_max:.1f}" y1="{cap_top:.1f}" x2="{x_max:.1f}" y2="{cap_bot:.1f}" '
                    f'stroke="{bar_color}" stroke-width="2" />'
                )
                # Midpoint marker dot inside floating range bar
                mid_x = x_min + range_w / 2.0
                parts.append(
                    f'<circle cx="{mid_x:.1f}" cy="{cy:.1f}" r="2.8" '
                    f'fill="#FFFFFF" stroke="{bar_color}" stroke-width="1.4" />'
                )

            label_x = (x_min + range_w) + 8
        else:
            assert peer.value is not None
            x0 = left_pad
            x_end = x_of(axis_max) if is_outlier else x_of(peer.value)
            bar_w = max(3.0, x_end - x0)
            parts.append(
                f'<rect x="{x0:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bar_h}" '
                f'rx="2" fill="{bar_color}" />'
            )
            label_x = x0 + bar_w + 8

        # Broken-bar notch (//) for capped extreme outliers
        if is_outlier:
            nx = left_pad + plot_w - 18
            parts.append(
                f'<polygon points="{nx - 4:.1f},{by - 1:.1f} {nx + 2:.1f},{by - 1:.1f} '
                f'{nx - 2:.1f},{by + bar_h + 1:.1f} {nx - 8:.1f},{by + bar_h + 1:.1f}" '
                f'fill="#FFFFFF" />'
            )
            parts.append(
                f'<line x1="{nx - 4:.1f}" y1="{by - 1:.1f}" x2="{nx - 8:.1f}" y2="{by + bar_h + 1:.1f}" '
                f'stroke="{bar_color}" stroke-width="1.3" />'
            )
            parts.append(
                f'<line x1="{nx + 2:.1f}" y1="{by - 1:.1f}" x2="{nx - 2:.1f}" y2="{by + bar_h + 1:.1f}" '
                f'stroke="{bar_color}" stroke-width="1.3" />'
            )
            # Small explicit // marker text in aria/title & subtle annotation
            parts.append(
                f'<text x="{nx + 6:.1f}" y="{by - 3:.1f}" font-family="{_FONT_MONO}" '
                f'font-size="7" fill="{_SLATE}">//</text>'
            )

        # Value label beside bar
        full_label = f"{label}"
        parts.append(
            f'<text x="{label_x:.1f}" y="{cy + 3.5:.1f}" text-anchor="start" '
            f'font-family="{_FONT_MONO}" font-size="9.5" font-weight="{"700" if peer.is_subject else "600"}" '
            f'fill="{text_color}">{_esc(full_label)}</text>'
        )

    # Metric caption along bottom right of axis (normalized fiscal-year offsets)
    parts.append(
        f'<text x="{left_pad + plot_w}" y="{height - 2}" text-anchor="end" '
        f'font-family="{_FONT_MONO}" font-size="7.5" fill="{_SLATE}">'
        f'{_esc(axis_metric.upper())} (ZERO-BASED)</text>'
    )

    parts.append("</svg>")
    return "\n".join(parts)


def render_balance_sheet_svg(spec: BalanceSheetVisualSpec) -> str:
    """Renders Cash & Marketable Securities vs. Long-Term Debt horizontal bar chart.

    Returns an empty string if neither cash_value nor debt_value is available.
    """
    if spec.cash_value is None and spec.debt_value is None:
        return ""

    cash_val = max(0.0, float(spec.cash_value or 0.0))
    debt_val = max(0.0, float(spec.debt_value or 0.0))
    raw_max = max(cash_val, debt_val, 1.0)
    axis_max, ticks = _nice_axis_max(raw_max)

    unit = spec.unit or "$B"
    # Determine prefix vs suffix formatting (e.g. "$B" -> prefix "$", suffix "B")
    if unit.startswith("$"):
        prefix, suffix = "$", unit[1:]
    else:
        prefix, suffix = "", unit

    cash_disp = spec.cash_display or f"{prefix}{_fmt_num(cash_val)}{suffix}"
    debt_disp = spec.debt_display or f"{prefix}{_fmt_num(debt_val)}{suffix}"

    net_val = cash_val - debt_val
    is_net_cash = net_val >= 0
    net_label = "NET CASH" if is_net_cash else "NET DEBT"
    net_disp = f"{prefix}{_fmt_num(abs(net_val))}{suffix}"
    net_bg = "#ECFDF3" if is_net_cash else "#FEF3F2"
    net_fg = _POSITIVE if is_net_cash else _NEGATIVE_BAR
    net_border = "#A7F3D0" if is_net_cash else "#FECACA"

    width = 580
    left_pad = 152
    right_pad = 92
    top_pad = 32
    row_h = 46
    bar_h = 17
    bottom_pad = 28
    plot_w = width - left_pad - right_pad
    plot_h = 2 * row_h
    height = top_pad + plot_h + bottom_pad

    def x_of(val: float) -> float:
        clamped = max(0.0, min(val, axis_max))
        return left_pad + (clamped / axis_max) * plot_w

    aria_label = (
        f"{spec.title}: {spec.cash_label} {cash_disp} vs. "
        f"{spec.debt_label} {debt_disp} ({net_label} {net_disp})"
    )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="{_esc(aria_label)}" '
        f'style="display:block;max-width:100%;height:auto;overflow:visible;">',
        f"<title>{_esc(spec.title)}</title>",
        f"<desc>{_esc(aria_label)}</desc>",
    ]

    # Top Net Cash / Net Debt summary pill (right-aligned)
    pill_text = f"{net_label}: {net_disp}"
    pill_w = max(116, len(pill_text) * 6.5 + 18)
    pill_x = width - pill_w
    parts.append(
        f'<rect x="{pill_x:.1f}" y="2" width="{pill_w:.1f}" height="20" rx="3" '
        f'fill="{net_bg}" stroke="{net_border}" stroke-width="0.9" />'
    )
    parts.append(
        f'<text x="{pill_x + pill_w / 2:.1f}" y="15.2" text-anchor="middle" '
        f'font-family="{_FONT_MONO}" font-size="8.5" font-weight="700" fill="{net_fg}">'
        f'{_esc(pill_text)}</text>'
    )
    if spec.as_of:
        parts.append(
            f'<text x="0" y="15.2" text-anchor="start" font-family="{_FONT_MONO}" '
            f'font-size="8.2" fill="{_SLATE}">{_esc(spec.as_of.upper())}</text>'
        )

    y_top = top_pad
    y_bottom = top_pad + plot_h
    for tick in ticks:
        tx = x_of(tick)
        stroke = _AXIS if tick == 0 else _GRID
        stroke_w = "1.1" if tick == 0 else "0.75"
        dash = "" if tick == 0 else ' stroke-dasharray="2,2"'
        tick_lbl = f"{prefix}{_fmt_tick(tick, suffix)}"
        parts.append(
            f'<line x1="{tx:.1f}" y1="{y_top}" x2="{tx:.1f}" y2="{y_bottom}" '
            f'stroke="{stroke}" stroke-width="{stroke_w}"{dash} />'
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{y_bottom + 15}" text-anchor="middle" '
            f'font-family="{_FONT_MONO}" font-size="8.2" fill="{_SLATE}">'
            f'{_esc(tick_lbl)}</text>'
        )

    parts.append(
        f'<line x1="{left_pad}" y1="{y_bottom}" x2="{left_pad + plot_w}" y2="{y_bottom}" '
        f'stroke="{_AXIS}" stroke-width="0.9" />'
    )

    rows = [
        (spec.cash_label, cash_val, cash_disp, _POSITIVE_BAR, _POSITIVE, spec.cash_breakdown),
        (
            spec.debt_label,
            debt_val,
            debt_disp,
            _NAVY if is_net_cash else _NEGATIVE_BAR,
            _NAVY_DEEP if is_net_cash else _NEGATIVE_BAR,
            spec.debt_note,
        ),
    ]

    for idx, (lbl, val, disp, bar_col, txt_col, subnote) in enumerate(rows):
        row_top = top_pad + idx * row_h
        cy = row_top + 16
        by = cy - bar_h / 2.0
        bar_w = max(2.0, x_of(val) - left_pad) if val > 0 else 0.0

        parts.append(
            f'<text x="{left_pad - 10}" y="{cy + 3.5:.1f}" text-anchor="end" '
            f'font-family="{_FONT_SANS}" font-size="9.6" font-weight="600" fill="{_NAVY_DEEP}">'
            f'{_esc(lbl)}</text>'
        )
        if bar_w > 0:
            parts.append(
                f'<rect x="{left_pad}" y="{by:.1f}" width="{bar_w:.1f}" height="{bar_h}" '
                f'rx="2" fill="{bar_col}" />'
            )
        parts.append(
            f'<text x="{left_pad + bar_w + 8:.1f}" y="{cy + 3.5:.1f}" text-anchor="start" '
            f'font-family="{_FONT_MONO}" font-size="9.8" font-weight="700" fill="{txt_col}">'
            f'{_esc(disp)}</text>'
        )
        if subnote:
            trimmed = subnote if len(subnote) <= 78 else subnote[:75].rstrip() + "…"
            parts.append(
                f'<text x="{left_pad}" y="{by + bar_h + 12:.1f}" text-anchor="start" '
                f'font-family="{_FONT_SANS}" font-size="7.8" fill="{_SLATE}">'
                f'{_esc(trimmed)}</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)
