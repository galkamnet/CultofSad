"""Стиль «Глубокий океан» и генерация PNG-графиков статистики."""

from __future__ import annotations

from collections.abc import Sequence
from io import BytesIO
from typing import Any

import matplotlib
import matplotlib.colors as mcolors

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BACKGROUND = "#1a2f2f"
BAR_COLORS = ["#9ccc65", "#dce775", "#fff176"]
SOFT_DAWN_CMAP = mcolors.LinearSegmentedColormap.from_list("soft_dawn", BAR_COLORS)
TEXT_COLOR = "#e0e0e0"
GRID_ALPHA = 0.1
BAR_WIDTH = 0.6
CHART_CACHE_VERSION = "v3-soft-dawn"
FIGSIZE = (10, 10)
DPI = 120


def generate_chart_png(data: dict[str, Any], *, title: str = "Активность") -> bytes:
    """Строит столбчатый PNG-график из данных get_chart_data() и возвращает байты."""
    labels: Sequence[Any] = data.get("labels") or []
    values: Sequence[Any] = data.get("values") or []
    palette = data.get("palette") or {}
    bg = str(palette.get("bg") or BACKGROUND)
    bars_palette = list(palette.get("bars") or BAR_COLORS) or BAR_COLORS

    plot_labels = [str(label) for label in labels]
    plot_values = [float(v) for v in values]
    if not plot_labels and not plot_values:
        plot_labels = [""]
        plot_values = [0.0]
    elif len(plot_values) < len(plot_labels):
        plot_values += [0.0] * (len(plot_labels) - len(plot_values))
    elif len(plot_labels) < len(plot_values):
        plot_labels += [""] * (len(plot_values) - len(plot_labels))

    if len(plot_labels) == 1:
        plot_labels = ["", plot_labels[0], ""]
        plot_values = [0.0, plot_values[0], 0.0]
    elif len(plot_labels) == 2:
        plot_labels = ["", plot_labels[0], plot_labels[1], ""]
        plot_values = [0.0, plot_values[0], plot_values[1], 0.0]

    if plot_values and max(plot_values) > min(plot_values):
        norm = mcolors.Normalize(vmin=min(plot_values), vmax=max(plot_values))
        plot_colors = [SOFT_DAWN_CMAP(norm(value)) for value in plot_values]
    else:
        mid_color = SOFT_DAWN_CMAP(0.5)
        plot_colors = [mid_color for _ in plot_values]

    fig, ax = plt.subplots(figsize=FIGSIZE, dpi=DPI)
    try:
        fig.patch.set_facecolor(bg)
        ax.set_facecolor(bg)
        positions = list(range(len(plot_values)))
        ax.bar(positions, plot_values, width=BAR_WIDTH, color=plot_colors, edgecolor="none")
        ax.set_xticks(positions)
        ax.set_xticklabels(
            plot_labels,
            fontsize=10,
            color=TEXT_COLOR,
            rotation=45,
            ha="right",
        )
        ax.margins(x=0.1)
        ax.set_xlim(-0.5, max(0.5, len(plot_values) - 0.5))
        ax.set_ylim(bottom=0)
        ax.set_title(title, color="#ffffff", fontsize=12, pad=15)
        ax.tick_params(axis="y", colors=TEXT_COLOR, labelsize=10)
        for label in ax.get_yticklabels():
            label.set_color(TEXT_COLOR)
        ax.grid(axis="y", color="#ffffff", alpha=GRID_ALPHA, linestyle="--")
        ax.set_axisbelow(True)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["bottom"].set_color(TEXT_COLOR)
        ax.spines["left"].set_color(TEXT_COLOR)
        fig.tight_layout()
        buffer = BytesIO()
        fig.savefig(buffer, format="png", facecolor=fig.get_facecolor())
        return buffer.getvalue()
    finally:
        plt.close(fig)


def generate_broadcast_stats_chart(sent: int, blocked: int, errors: int, skipped: int = 0) -> bytes:
    """Горизонтальный PNG-график доставки рассылки (Deep Ocean)."""
    labels = ["Доставлено", "Заблокировано", "Ошибки", "Пропущено"]
    values = [float(sent), float(blocked), float(errors), float(skipped)]
    colors = ["#9ccc65", "#ef5350", "#fff176", "#90a4ae"]

    fig, ax = plt.subplots(figsize=(8, 4), dpi=DPI)
    try:
        fig.patch.set_facecolor(BACKGROUND)
        ax.set_facecolor(BACKGROUND)
        bars = ax.barh(labels, values, color=colors, height=0.6)
        max_value = max(values) if values else 0.0
        if max_value > 0:
            ax.set_xlim(right=max_value * 1.15)
        for bar, value in zip(bars, values):
            ax.text(
                value + max_value * 0.02,
                bar.get_y() + bar.get_height() / 2,
                str(int(value)),
                va="center",
                ha="left",
                color="white",
                fontsize=12,
                weight="bold",
            )
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["bottom"].set_color(TEXT_COLOR)
        ax.spines["left"].set_color(TEXT_COLOR)
        ax.tick_params(colors=TEXT_COLOR, labelsize=11)
        ax.grid(axis="x", color="#ffffff", alpha=GRID_ALPHA, linestyle="--")
        ax.set_axisbelow(True)
        fig.tight_layout()
        buffer = BytesIO()
        fig.savefig(buffer, format="png", facecolor=fig.get_facecolor())
        return buffer.getvalue()
    finally:
        plt.close(fig)
