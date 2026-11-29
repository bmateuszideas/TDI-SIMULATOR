"""Shared helpers for 2D ECU map grids (SOI / N146 / SmokeLimiter / EGR / BOOST).

Previously `_parse_float_any` and the bilinear interpolation were copy-pasted
into `soi_map.py`, `n146_map.py` and `edc_maps.py` (issue #26, DRY). The maps
use European CSV exports (comma decimal separator, quoted cells with units
like `"-1,5°"`), so parsing extracts the first float-like token.
"""

from __future__ import annotations

import re

import numpy as np

_FLOAT_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def parse_float_any(s: str) -> float:
    m = _FLOAT_RE.search(s)
    if not m:
        raise ValueError(f"Cannot parse float from: {s!r}")
    return float(m.group(0).replace(",", "."))


def bilinear(x_axis: np.ndarray, y_axis: np.ndarray, grid: np.ndarray, x: float, y: float) -> float:
    """Bilinear interpolation on ascending axes, clipped to the grid envelope."""
    x_c = float(np.clip(x, float(x_axis[0]), float(x_axis[-1])))
    y_c = float(np.clip(y, float(y_axis[0]), float(y_axis[-1])))

    xi = int(np.clip(np.searchsorted(x_axis, x_c, side="right") - 1, 0, len(x_axis) - 2))
    yi = int(np.clip(np.searchsorted(y_axis, y_c, side="right") - 1, 0, len(y_axis) - 2))

    x0 = float(x_axis[xi])
    x1 = float(x_axis[xi + 1])
    y0 = float(y_axis[yi])
    y1 = float(y_axis[yi + 1])

    q00 = float(grid[xi, yi])
    q10 = float(grid[xi + 1, yi])
    q01 = float(grid[xi, yi + 1])
    q11 = float(grid[xi + 1, yi + 1])

    tx = 0.0 if x1 == x0 else (x_c - x0) / (x1 - x0)
    ty = 0.0 if y1 == y0 else (y_c - y0) / (y1 - y0)

    a = q00 * (1.0 - tx) + q10 * tx
    b = q01 * (1.0 - tx) + q11 * tx
    return a * (1.0 - ty) + b * ty
