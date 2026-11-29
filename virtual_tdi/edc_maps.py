from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .map_grid import bilinear as _bilinear
from .map_grid import parse_float_any as _parse_float_any


def _read_csv_rows(path: Path) -> list[list[str]]:
    import csv

    return list(
        csv.reader(path.read_text(encoding="utf-8", errors="replace").splitlines(), delimiter=",", quotechar='"')
    )


@dataclass(frozen=True)
class SmokeLimiterMap2D:
    """Smoke limiter: RPM x MAF(mg/str) -> max IQ (mg/str)."""

    rpm_axis: np.ndarray
    maf_axis_mg_per_str: np.ndarray
    iq_max_mg_per_str: np.ndarray  # shape (Nrpm, Nmaf)

    @staticmethod
    def from_csv(path: str | Path) -> "SmokeLimiterMap2D":
        p = Path(path)
        rows = _read_csv_rows(p)
        if len(rows) < 2:
            raise ValueError(f"Not enough rows in CSV: {p}")
        header = rows[0]
        if len(header) < 3:
            raise ValueError(f"Invalid header in CSV: {p}")

        maf_axis = np.array([_parse_float_any(h) for h in header[1:]], dtype=float)
        rpm_vals: list[float] = []
        grid: list[list[float]] = []
        for r in rows[1:]:
            if len(r) < 2:
                continue
            try:
                rpm = _parse_float_any(r[0])
            except ValueError:
                continue
            cells = r[1 : 1 + len(maf_axis)]
            if len(cells) != len(maf_axis):
                continue
            try:
                vals = [float(c.replace(",", ".")) for c in cells]
            except ValueError:
                continue
            rpm_vals.append(rpm)
            grid.append(vals)

        rpm_axis = np.asarray(rpm_vals, dtype=float)
        iq_max = np.asarray(grid, dtype=float)
        if rpm_axis.size < 2:
            raise ValueError(f"Parsed too few rows from {p}")

        r_order = np.argsort(rpm_axis)
        rpm_axis = rpm_axis[r_order]
        iq_max = iq_max[r_order, :]

        m_order = np.argsort(maf_axis)
        maf_axis = maf_axis[m_order]
        iq_max = iq_max[:, m_order]
        return SmokeLimiterMap2D(rpm_axis=rpm_axis, maf_axis_mg_per_str=maf_axis, iq_max_mg_per_str=iq_max)

    def iq_max(self, rpm: float, maf_mg_per_str: float) -> float:
        return float(_bilinear(self.rpm_axis, self.maf_axis_mg_per_str, self.iq_max_mg_per_str, rpm, maf_mg_per_str))


@dataclass(frozen=True)
class EGRMafTargetMap2D:
    """EGR MAF target: RPM x IQ(mg/str) -> target MAF (mg/str)."""

    rpm_axis: np.ndarray
    iq_axis_mg_per_str: np.ndarray
    maf_target_mg_per_str: np.ndarray  # shape (Nrpm, Niq)

    @staticmethod
    def from_csv(path: str | Path) -> "EGRMafTargetMap2D":
        p = Path(path)
        rows = _read_csv_rows(p)
        if len(rows) < 2:
            raise ValueError(f"Not enough rows in CSV: {p}")
        header = rows[0]
        if len(header) < 3:
            raise ValueError(f"Invalid header in CSV: {p}")

        iq_axis = np.array([_parse_float_any(h) for h in header[1:]], dtype=float)
        rpm_vals: list[float] = []
        grid: list[list[float]] = []
        for r in rows[1:]:
            if len(r) < 2:
                continue
            try:
                rpm = _parse_float_any(r[0])
            except ValueError:
                continue
            cells = r[1 : 1 + len(iq_axis)]
            if len(cells) != len(iq_axis):
                continue
            try:
                vals = [float(c.replace(",", ".")) for c in cells]
            except ValueError:
                continue
            rpm_vals.append(rpm)
            grid.append(vals)

        rpm_axis = np.asarray(rpm_vals, dtype=float)
        maf = np.asarray(grid, dtype=float)
        if rpm_axis.size < 2:
            raise ValueError(f"Parsed too few rows from {p}")

        r_order = np.argsort(rpm_axis)
        rpm_axis = rpm_axis[r_order]
        maf = maf[r_order, :]

        q_order = np.argsort(iq_axis)
        iq_axis = iq_axis[q_order]
        maf = maf[:, q_order]
        return EGRMafTargetMap2D(rpm_axis=rpm_axis, iq_axis_mg_per_str=iq_axis, maf_target_mg_per_str=maf)

    def maf_target(self, rpm: float, iq_mg_per_str: float) -> float:
        return float(_bilinear(self.rpm_axis, self.iq_axis_mg_per_str, self.maf_target_mg_per_str, rpm, iq_mg_per_str))


@dataclass(frozen=True)
class BoostTargetMap2D:
    """Boost target: RPM x IQ(mg/str) -> MAP target (mbar abs)."""

    rpm_axis: np.ndarray
    iq_axis_mg_per_str: np.ndarray
    map_mbar_abs: np.ndarray

    @staticmethod
    def from_csv(path: str | Path) -> "BoostTargetMap2D":
        p = Path(path)
        rows = _read_csv_rows(p)
        if len(rows) < 2:
            raise ValueError(f"Not enough rows in CSV: {p}")
        header = rows[0]
        if len(header) < 3:
            raise ValueError(f"Invalid header in CSV: {p}")

        raw_axis = np.array([_parse_float_any(h) for h in header[1:]], dtype=float)
        # Header units are mg/stroke (docs/MAPY_ECU_KONWENCJE.md); the historical
        # x100 OCR scaling artifact was fixed at the source file. Keep a plain
        # sanity warning for future obviously-broken exports.
        iq_axis = raw_axis
        import warnings

        bad = iq_axis[iq_axis > 60.0]
        if bad.size:
            warnings.warn(
                f"Boost map {p}: IQ axis contains non-physical values > 60 mg/stroke: "
                f"{sorted(bad.tolist())}. Verify the CSV units (mg/stroke expected).",
                stacklevel=2,
            )

        rpm_vals: list[float] = []
        grid: list[list[float]] = []
        for r in rows[1:]:
            if len(r) < 2:
                continue
            try:
                rpm = _parse_float_any(r[0])
            except ValueError:
                continue
            cells = r[1 : 1 + len(iq_axis)]
            if len(cells) != len(iq_axis):
                continue
            try:
                vals = [float(c.replace(",", ".")) for c in cells]
            except ValueError:
                continue
            rpm_vals.append(rpm)
            grid.append(vals)

        rpm_axis = np.asarray(rpm_vals, dtype=float)
        mp = np.asarray(grid, dtype=float)
        if rpm_axis.size < 2:
            raise ValueError(f"Parsed too few rows from {p}")

        r_order = np.argsort(rpm_axis)
        rpm_axis = rpm_axis[r_order]
        mp = mp[r_order, :]

        q_order = np.argsort(iq_axis)
        iq_axis = iq_axis[q_order]
        mp = mp[:, q_order]
        return BoostTargetMap2D(rpm_axis=rpm_axis, iq_axis_mg_per_str=iq_axis, map_mbar_abs=mp)

    def map_target_mbar(self, rpm: float, iq_mg_per_str: float) -> float:
        return float(_bilinear(self.rpm_axis, self.iq_axis_mg_per_str, self.map_mbar_abs, rpm, iq_mg_per_str))


def derive_ecu_limits(
    *,
    rpm: float,
    iq_cmd: float,
    egr_map: "EGRMafTargetMap2D | None" = None,
    smoke_map: "SmokeLimiterMap2D | None" = None,
    boost_map: "BoostTargetMap2D | None" = None,
    maf_underread_frac: float = 0.0,
    limit: bool = False,
) -> dict[str, Any]:
    """Shared ECU derivation used by both the CLI and the dataset generator.

    EGR map -> MAF target; optional MAF-underread fault injection scales the
    perceived airflow; smoke limiter caps IQ when `limit` is on (two-pass
    fixed point: MAF is recomputed at the capped IQ and the smoke limit is
    re-applied); BOOST map gives the target manifold pressure.
    """
    maf = 850.0
    if egr_map is not None:
        maf = float(egr_map.maf_target(rpm, float(iq_cmd)))
    if maf_underread_frac > 0.0:
        # Fault injection: the G70 sensor underreads; the ECU smoke-limits
        # the IQ on the wrong (low) airflow (docs/DIAGNOSTYKA_VCDS.md).
        maf = maf * max(0.0, 1.0 - float(maf_underread_frac))

    smoke_iq_max = None
    if smoke_map is not None:
        smoke_iq_max = float(smoke_map.iq_max(rpm, float(maf)))

    iq_eff = float(iq_cmd)
    if limit and smoke_iq_max is not None:
        iq_eff = min(iq_eff, smoke_iq_max)
        if egr_map is not None:
            maf = float(egr_map.maf_target(rpm, iq_eff))
        if smoke_map is not None:
            smoke_iq_max = float(smoke_map.iq_max(rpm, float(maf)))
        iq_eff = min(iq_eff, smoke_iq_max)

    boost_target_mbar = None
    if boost_map is not None:
        boost_target_mbar = float(boost_map.map_target_mbar(rpm, iq_eff))

    return {
        "iq_cmd_mg_per_stroke": float(iq_cmd),
        "iq_eff_mg_per_stroke": float(iq_eff),
        "maf_target_mg_per_stroke": float(maf),
        "smoke_iq_max_mg_per_stroke": smoke_iq_max,
        "boost_target_mbar_abs": boost_target_mbar,
    }
