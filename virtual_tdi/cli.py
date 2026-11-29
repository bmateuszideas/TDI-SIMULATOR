from __future__ import annotations

import argparse
import csv
import sys
from math import pi
from pathlib import Path

import numpy as np

from .config_loader import (
    create_geometry_from_config,
    load_yaml_config,
    create_manifold_configs_from_config,
    create_valve_flow_from_config,
)
from .controller import solve_monotone_bisect
from .coupled import simulate_coupled_turbo_map
from .edc_maps import BoostTargetMap2D, EGRMafTargetMap2D, SmokeLimiterMap2D, derive_ecu_limits
from .full_cycle import FullCycleConfig, simulate_full_cycle
from .hydraulics import NozzleConfig, VP37HydraulicConfig, NeedleConfig, estimate_pilot_ratio
from .injection import InjectionLineConfig, solve_injection_hydraulics
from .lift_table import ValveLiftTable
from dataclasses import replace

from .models import (
    CombustionConfig,
    EngineGeometry,
    Fuel,
    HeatTransferConfig,
    InjectionSchedule,
    SimulationConfig,
    ManifoldConfig,
)
from .n146_map import N146VoltageMap2D
from .soi_map import SOIMap2D
from .solver import simulate_closed_cycle
from .valvetrain import ValveFlow, ValveTiming
from .vp37 import VP37LineModel, apply_hydraulic_delay
from .vp37_cam import VP37CamProfile


def load_geometry_from_yaml(path: str | Path) -> EngineGeometry:
    """Helper to load the YAML config and create an EngineGeometry instance."""
    config = load_yaml_config(path)
    return create_geometry_from_config(config)


def _default_schedule() -> InjectionSchedule:
    return InjectionSchedule(
        soi_pilot_deg=-12.0,
        soi_main_deg=-6.0,
        pilot_fraction=0.12,
        duration_pilot_deg=8.0,
        duration_main_deg=42.0,
        wiebe_m_pilot=2.0,
        wiebe_m_main=2.0,
    )


def _make_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Virtual 1.9 TDI - white-box 0D simulator (full 720° cycle or closed)")
    p.add_argument(
        "--engine-config",
        type=Path,
        default=Path("engine_reference_sources.yaml"),
        help="Path to engine configuration YAML file.",
    )
    p.add_argument("--mode", choices=["full", "closed", "transient"], default="full")
    p.add_argument("--rpm", type=float, default=1500.0)
    p.add_argument("--fuel", choices=["diesel", "svo", "methanol"], default="diesel")
    p.add_argument("--fuel-mg", type=float, default=20.0, help="Fuel per cyl per 4-stroke cycle (mg)")
    p.add_argument(
        "--n146-map",
        type=Path,
        default=Path("Mapa napięcia pompy N146 - VW Golf IV ALH 90hp - Table 1.csv"),
        help="Factory N146 voltage map CSV (optional).",
    )
    p.add_argument(
        "--n146-mv",
        type=float,
        default=None,
        help="If set (full-cycle), uses N146 map to derive IQ (fuel mg/stroke) from voltage [mV].",
    )
    p.add_argument(
        "--target-brake-kw", type=float, default=None, help="Full-cycle only: solve fuel-mg for target brake power [kW]"
    )
    p.add_argument("--fuel-mg-min", type=float, default=1.0, help="Target solve: minimum fuel mg")
    p.add_argument("--fuel-mg-max", type=float, default=80.0, help="Target solve: maximum fuel mg")
    p.add_argument("--target-tol-kw", type=float, default=0.2, help="Target solve: tolerance [kW]")
    p.add_argument("--step-deg", type=float, default=0.1)
    p.add_argument("--cycles", type=int, default=3, help="Full-cycle only: number of cycles to converge")
    p.add_argument(
        "--p-intake-bar", type=float, default=1.00, help="Full-cycle only: initial intake pressure abs [bar]"
    )
    p.add_argument("--t-intake-k", type=float, default=300.0, help="Full-cycle only: initial intake temperature [K]")
    p.add_argument(
        "--p-exhaust-bar", type=float, default=1.15, help="Full-cycle only: initial exhaust pressure abs [bar]"
    )
    p.add_argument("--t-exhaust-k", type=float, default=800.0, help="Full-cycle only: initial exhaust temperature [K]")
    p.add_argument(
        "--fmep-a-bar",
        type=float,
        default=1.0,
        help="Brake loss model: FMEP A coefficient [bar].",
    )
    p.add_argument(
        "--fmep-b-bar-per-krpm",
        type=float,
        default=0.12,
        help="Brake loss model: FMEP B coefficient [bar/krpm] (default matches SimulationConfig).",
    )
    p.add_argument(
        "--fmep-c-bar-per-bar",
        type=float,
        default=0.02,
        help="Brake loss model: FMEP C coefficient [bar/bar] using peak cylinder pressure (default matches SimulationConfig).",
    )
    p.add_argument(
        "--fmep-bar",
        type=float,
        default=None,
        help="Deprecated: fixed FMEP [bar]. Use --fmep-a-bar/--fmep-b-bar-per-krpm/--fmep-c-bar-per-bar.",
    )
    p.add_argument(
        "--egr-fraction",
        type=float,
        default=None,
        help="Override intake manifold EGR fraction (0..1). Fault injection: "
        "egr-stuck-open ~= 0.3, factory idle ~0.07-0.3.",
    )
    p.add_argument(
        "--boost-leak-frac",
        type=float,
        default=0.0,
        help="Boost leak: fraction of intake pressure lost to atmosphere "
        "(physical pressure drop; 0.1 = ~10%% leak).",
    )
    p.add_argument(
        "--maf-underread-frac",
        type=float,
        default=0.0,
        help="MAF sensor underread fraction (0..1): the ECU smoke-limits IQ " "on the (wrong, low) airflow reading.",
    )
    p.add_argument(
        "--wall-temp-head-k",
        type=float,
        default=None,
        help="Cylinder head wall temperature [K] for heat transfer (default: model/YAML value).",
    )
    p.add_argument(
        "--wall-temp-piston-k",
        type=float,
        default=None,
        help="Piston wall temperature [K] for heat transfer (default: model/YAML value).",
    )
    p.add_argument(
        "--wall-temp-liner-k",
        type=float,
        default=None,
        help="Liner wall temperature [K] for heat transfer (default: model/YAML value).",
    )
    p.add_argument("--ivo", type=float, default=-350.0, help="Intake valve open [deg]")
    p.add_argument("--ivc", type=float, default=-150.0, help="Intake valve close [deg]")
    p.add_argument("--evo", type=float, default=140.0, help="Exhaust valve open [deg]")
    p.add_argument("--evc", type=float, default=350.0, help="Exhaust valve close [deg]")
    p.add_argument(
        "--valve-table",
        type=Path,
        default=Path("profil_krzywek_4cylindry.md"),
        help="Measured valve lift table Markdown (optional).",
    )
    p.add_argument("--cyl", type=int, default=1, help="Full-cycle only: cylinder number 1..4")
    p.add_argument("--soi-pilot", type=float, default=None, help="Override pilot SOI [deg]")
    p.add_argument("--soi-main", type=float, default=None, help="Override main SOI [deg]")
    p.add_argument(
        "--soi-map",
        type=Path,
        default=Path("Mapa Kąta Początku Wtrysku (SOI) dla silnika 1.9 TDI - Table 1.csv"),
        help="Factory SOI map CSV (optional). If exists and --soi-main not set, SOI comes from the map.",
    )
    p.add_argument("--soi-offset-deg", type=float, default=0.0, help="Additive SOI offset (model convention, deg)")
    p.add_argument("--pilot-lead-deg", type=float, default=6.0, help="Pilot SOI = main - lead (deg), unless overridden")
    p.add_argument(
        "--pilot-model",
        choices=["fixed", "hydraulic"],
        default="fixed",
        help="Pilot fraction model: fixed uses base schedule, hydraulic estimates from VP37 line model.",
    )
    p.add_argument("--nozzle-diameter-mm", type=float, default=0.184, help="Injector hole diameter (mm).")
    p.add_argument("--nozzle-holes", type=int, default=5, help="Injector hole count.")
    p.add_argument("--nozzle-cd", type=float, default=0.72, help="Injector discharge coefficient.")
    p.add_argument("--nozzle-pilot-open-bar", type=float, default=190.0, help="Pilot needle opening pressure (bar).")
    p.add_argument("--nozzle-main-open-bar", type=float, default=300.0, help="Main needle opening pressure (bar).")
    p.add_argument("--nozzle-pilot-area-frac", type=float, default=0.30, help="Effective area fraction during pilot.")
    p.add_argument("--plunger-diameter-mm", type=float, default=10.0, help="VP37 plunger diameter (mm).")
    p.add_argument("--chamber-volume-mm3", type=float, default=200.0, help="VP37 pump chamber volume (mm3).")
    p.add_argument("--line-volume-mm3", type=float, default=400.0, help="Injection line volume (mm3).")
    p.add_argument("--back-pressure-bar", type=float, default=50.0, help="Back pressure in injector line (bar).")
    p.add_argument(
        "--ecu",
        choices=["off", "report", "limit"],
        default="report",
        help="Use ECU maps: report=metrics only, limit=apply smoke/EGR limits to IQ.",
    )
    p.add_argument(
        "--smoke-map",
        type=Path,
        default=Path("SmokeLimiter___interpolowana_mapa_maksymalnego_IQ.csv"),
        help="Smoke limiter CSV (optional). Axis: RPM x MAF -> max IQ.",
    )
    p.add_argument(
        "--egr-map",
        type=Path,
        default=Path("Mapa_EGR___interpolowana_mapa_MAF.csv"),
        help="EGR MAF target CSV (optional). Axis: RPM x IQ -> MAF target.",
    )
    p.add_argument(
        "--boost-map",
        type=Path,
        default=Path("Mapa_BOOST___interpolowana_mapa_ci_nienia_do_adowania.csv"),
        help="Boost target CSV (optional). Axis: RPM x IQ -> MAP target mbar abs.",
    )
    p.add_argument(
        "--use-boost-map",
        action="store_true",
        help="Full-cycle: override initial intake pressure from boost target map.",
    )
    p.add_argument("--turbo", action="store_true", help="Enable turbo coupling (power balance).")
    p.add_argument("--turbo-iters", type=int, default=5, help="Turbo coupling iterations.")
    p.add_argument("--turbo-eta-t", type=float, default=0.70, help="Turbine efficiency")
    p.add_argument("--turbo-eta-c", type=float, default=0.70, help="Compressor efficiency")
    p.add_argument("--turbo-eta-mech", type=float, default=0.95, help="Shaft mechanical efficiency")
    p.add_argument("--turbo-pr-max", type=float, default=2.4, help="Max compressor pressure ratio")
    p.add_argument("--turbo-relax", type=float, default=0.5, help="Intake pressure relaxation factor")
    p.add_argument("--p-amb-bar", type=float, default=1.0, help="Ambient pressure [bar abs]")
    p.add_argument(
        "--duration-model",
        choices=["auto", "fixed", "vp37"],
        default="auto",
        help="How to compute main injection duration (deg).",
    )
    p.add_argument(
        "--hrr-model",
        choices=["auto", "wiebe", "vp37_main", "hydraulic_profile"],
        default="auto",
        help="Heat release model. 'hydraulic_profile' uses the 1D injection solver.",
    )
    p.add_argument("--line-length-m", type=float, default=0.4, help="Injection line length (m).")
    p.add_argument("--line-diameter-mm", type=float, default=1.5, help="Injection line diameter (mm).")
    p.add_argument("--line-segments", type=int, default=5, help="Number of segments for 1D injection line model.")
    p.add_argument("--needle-mass-kg", type=float, default=0.005, help="Injector needle mass (kg).")
    p.add_argument("--needle-spring-k", type=float, default=50000.0, help="Needle spring constant (N/m).")
    p.add_argument("--needle-damping-c", type=float, default=10.0, help="Needle damping coefficient (Ns/m).")
    p.add_argument(
        "--thermo-backend",
        choices=["simple", "coolprop"],
        default="coolprop",
        help="Thermo properties backend for cp/cv/gamma.",
    )
    p.add_argument(
        "--flow-backend",
        choices=["simple", "fluids"],
        default="simple",
        help="Flow model backend for orifice mass flow.",
    )
    p.add_argument("--coolprop-fluid", type=str, default="Air", help="CoolProp fluid name (e.g. Air).")
    p.add_argument(
        "--ignition-delay",
        choices=["arrhenius", "fixed_deg"],
        default="arrhenius",
        help="Ignition delay model.",
    )
    p.add_argument("--ignition-delay-deg", type=float, default=5.0, help="Fixed ignition delay (deg).")
    strict_group = p.add_mutually_exclusive_group()
    strict_group.add_argument(
        "--strict-backends", dest="strict_backends", action="store_true", help="Require heavy backends (default)."
    )
    strict_group.add_argument(
        "--no-strict-backends", dest="strict_backends", action="store_false", help="Allow fallback to simple models."
    )
    p.set_defaults(strict_backends=True)
    p.add_argument("--integrator", choices=["rk4", "scipy"], default="rk4")  # Changed default to rk4
    p.add_argument("--scipy-method", type=str, default="Radau")
    p.add_argument("--scipy-rtol", type=float, default=1.0e-7)
    p.add_argument("--scipy-atol", type=float, default=1.0e-9)
    p.add_argument("--scipy-max-step-deg", type=float, default=1.0)
    p.add_argument(
        "--vp37-cam",
        type=Path,
        default=Path("skok_tloczka_vp37_de110.csv"),
        help="VP37 cam plate stroke profile CSV (optional).",
    )
    p.add_argument("--vp37-iq-max", type=float, default=51.0, help="Max IQ used for VP37 duration scaling (mg/stroke)")
    p.add_argument("--vp37-start-frac", type=float, default=0.40, help="VP37 delivery start fraction of stroke (0..1)")
    p.add_argument(
        "--soi-main-sweep",
        type=str,
        default=None,
        help="Full-cycle only: sweep main SOI as start:end:step (deg), writes soi_sweep.csv to --out.",
    )
    p.add_argument("--transient-end-s", type=float, default=10.0, help="Transient only: end time [s].")
    p.add_argument("--transient-dt-s", type=float, default=0.1, help="Transient only: time step [s].")
    p.add_argument("--rpm-start", type=float, default=None, help="Transient only: initial engine speed [rpm].")
    p.add_argument(
        "--rpm-target", type=float, default=None, help="Transient only: target engine speed [rpm] (constant)."
    )
    p.add_argument("--load-torque-nm", type=float, default=0.0, help="Transient only: constant load torque [Nm].")
    p.add_argument(
        "--load-step-s", type=float, default=None, help="Transient only: apply load torque after this time [s]."
    )
    p.add_argument(
        "--inertia-kg-m2", type=float, default=0.35, help="Transient only: crankshaft + load inertia [kg m^2]."
    )
    p.add_argument("--gov-kp", type=float, default=0.10, help="Transient only: governor proportional gain [mg/rpm].")
    p.add_argument("--gov-ki", type=float, default=0.06, help="Transient only: governor integral gain [mg/rpm/s].")
    p.add_argument("--turbo-tau-s", type=float, default=0.8, help="Transient only: turbo lag time constant [s].")
    p.add_argument("--boost-target-bar", type=float, default=1.0, help="Transient only: steady boost target [bar abs].")
    p.add_argument("--line-m", type=float, default=0.0, help="VP37 line length for hydraulic delay [m]")
    p.add_argument("--out", type=Path, default=Path("out"))
    p.add_argument("--no-plot", action="store_true")
    return p


def _fmt_value(value) -> str:
    if isinstance(value, (int, float, np.floating, np.integer)):
        v = float(value)
        if v != 0.0 and abs(v) < 1e-3:
            return f"{v:.6e}"
        return f"{v:.3f}"
    return str(value)


def _write_csv(out_dir: Path, result) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "cycle.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if hasattr(result, "mass_kg"):
            w.writerow(
                [
                    "theta_deg",
                    "volume_m3",
                    "pressure_pa",
                    "temperature_k",
                    "mass_kg",
                    "p_intake_pa",
                    "p_exhaust_pa",
                    "mdot_intake_kg_s",
                    "mdot_exhaust_kg_s",
                    "intake_lift_frac",
                    "exhaust_lift_frac",
                    "dm_fuel_main_mg_per_deg",
                    "dq_comb_j_per_deg",
                    "dq_wall_j_per_deg",
                    "torque_indicated_nm_per_cyl",
                ]
            )
            for i in range(len(result.theta_deg)):
                w.writerow(
                    [
                        _fmt_value(result.theta_deg[i]),
                        _fmt_value(result.volume_m3[i]),
                        _fmt_value(result.pressure_pa[i]),
                        _fmt_value(result.temperature_k[i]),
                        _fmt_value(result.mass_kg[i]),
                        _fmt_value(result.p_intake_pa[i]),
                        _fmt_value(result.p_exhaust_pa[i]),
                        _fmt_value(result.mdot_intake_kg_s[i]),
                        _fmt_value(result.mdot_exhaust_kg_s[i]),
                        _fmt_value(result.intake_lift_frac[i]),
                        _fmt_value(result.exhaust_lift_frac[i]),
                        _fmt_value(result.dm_fuel_main_mg_per_deg[i]),
                        _fmt_value(result.dq_comb_j_per_deg[i]),
                        _fmt_value(result.dq_wall_j_per_deg[i]),
                        _fmt_value(result.torque_indicated_nm_per_cyl[i]),
                    ]
                )
        else:  # Closed cycle result
            w.writerow(
                [
                    "theta_deg",
                    "volume_m3",
                    "pressure_pa",
                    "temperature_k",
                    "dq_comb_j_per_deg",
                    "dq_wall_j_per_deg",
                    "heat_transfer_area_m2",
                    "gamma",
                ]
            )
            for i in range(len(result.theta_deg)):
                w.writerow(
                    [
                        _fmt_value(result.theta_deg[i]),
                        _fmt_value(result.volume_m3[i]),
                        _fmt_value(result.pressure_pa[i]),
                        _fmt_value(result.temperature_k[i]),
                        _fmt_value(result.dq_comb_j_per_deg[i]),
                        _fmt_value(result.dq_wall_j_per_deg[i]),
                        _fmt_value(result.heat_transfer_area_m2[i]),
                        _fmt_value(result.gamma[i]),
                    ]
                )
    return path


def _plot(out_dir: Path, result) -> None:
    import matplotlib.pyplot as plt

    out_dir.mkdir(parents=True, exist_ok=True)
    theta = result.theta_deg

    fig, ax1 = plt.subplots(figsize=(12, 6))
    ax1.plot(theta, result.pressure_pa / 1e5, label="Cylinder P [bar]", color='black', linewidth=2)
    if hasattr(result, "p_intake_pa"):
        ax1.plot(
            theta, result.p_intake_pa / 1e5, label="Intake Manifold P [bar]", color='blue', linestyle='--', alpha=0.8
        )
    if hasattr(result, "p_exhaust_pa"):
        ax1.plot(
            theta, result.p_exhaust_pa / 1e5, label="Exhaust Manifold P [bar]", color='red', linestyle='--', alpha=0.8
        )

    ax1.set_xlabel("Crank angle [deg] (0 = TDC combustion)")
    ax1.set_ylabel("Pressure [bar]")
    ax1.grid(True, alpha=0.3)

    ax2 = ax1.twinx()
    ax2.plot(theta, result.temperature_k, color="black", alpha=0.6, label="Cylinder T [K]")
    if hasattr(result, "t_intake_k"):
        ax2.plot(theta, result.t_intake_k, color="blue", alpha=0.6, linestyle=':', label="Intake Manifold T [K]")
    if hasattr(result, "t_exhaust_k"):
        ax2.plot(theta, result.t_exhaust_k, color="red", alpha=0.6, linestyle=':', label="Exhaust Manifold T [K]")
    ax2.set_ylabel("Temperature [K]")

    lines = ax1.get_lines() + ax2.get_lines()
    labels = [l.get_label() for l in lines]
    ax1.legend(lines, labels, loc="upper right")
    fig.tight_layout()
    fig.savefig(out_dir / "p_t.png", dpi=200)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 5))
    ax.plot(theta, result.dq_comb_j_per_deg, label="dQ_comb/dθ [J/deg]")
    ax.plot(theta, result.dq_wall_j_per_deg, label="dQ_wall/dθ [J/deg]", alpha=0.8)
    ax.set_xlabel("Crank angle [deg]")
    ax.set_ylabel("Energy rate [J/deg]")
    ax.grid(True, alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out_dir / "heat.png", dpi=200)
    plt.close(fig)

    # PV diagram
    fig, ax = plt.subplots(figsize=(6, 6))
    ax.plot(result.volume_m3 * 1e6, result.pressure_pa / 1e5)
    ax.set_xlabel("Volume [cm³]")
    ax.set_ylabel("Pressure [bar]")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_dir / "pv.png", dpi=200)
    plt.close(fig)

    if hasattr(result, "mass_kg"):
        fig, ax = plt.subplots(figsize=(10, 5))
        ax.plot(theta, result.mass_kg * 1e3)
        ax.set_xlabel("Crank angle [deg]")
        ax.set_ylabel("Cylinder mass [g]")
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        fig.savefig(out_dir / "mass.png", dpi=200)
        plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    args = _make_argparser().parse_args(argv)
    if args.step_deg <= 0:
        raise SystemExit("--step-deg must be > 0")
    if args.rpm <= 0:
        raise SystemExit("--rpm must be > 0")
    if bool(args.strict_backends):
        missing = []
        try:
            import importlib.util as _importlib_util
        except Exception:  # pragma: no cover - importlib always present
            _importlib_util = None

        def _has(mod_name: str) -> bool:
            if _importlib_util is None:
                return True
            return _importlib_util.find_spec(mod_name) is not None

        if args.thermo_backend == "coolprop" and not _has("CoolProp"):
            missing.append("CoolProp")
        if args.flow_backend == "fluids" and not _has("fluids"):
            missing.append("fluids")

        if missing:
            venv_py = Path(".venv") / "Scripts" / "python.exe"
            hint = ""
            if venv_py.exists() and Path(sys.executable).resolve() != venv_py.resolve():
                hint = f" (try: {venv_py})"
            missing_list = ", ".join(missing)
            raise SystemExit(f"Missing required modules: {missing_list}. Current Python: {sys.executable}{hint}")

    engine_config = load_yaml_config(args.engine_config)
    geom = create_geometry_from_config(engine_config)
    manifold_configs = create_manifold_configs_from_config(engine_config)
    valve_flow = create_valve_flow_from_config(engine_config)

    if args.fuel == "diesel":
        fuel = Fuel.diesel()
    elif args.fuel == "svo":
        fuel = Fuel.svo_rapeseed()
    else:
        fuel = Fuel.methanol()

    base_schedule = _default_schedule()

    def resolve_map_path(path: Path | None, pattern: str) -> Path | None:
        if path is not None and path.exists():
            return path
        return next(Path(".").glob(pattern), None)

    soi_map = None
    soi_path = resolve_map_path(args.soi_map, "*SOI*Table 1.csv")
    if soi_path is not None:
        soi_map = SOIMap2D.from_csv(soi_path)

    smoke_map = None
    smoke_path = resolve_map_path(args.smoke_map, "SmokeLimiter*.csv")
    if smoke_path is not None:
        smoke_map = SmokeLimiterMap2D.from_csv(smoke_path)

    egr_map = None
    egr_path = resolve_map_path(args.egr_map, "Mapa_EGR*.csv")
    if egr_path is not None:
        egr_map = EGRMafTargetMap2D.from_csv(egr_path)

    boost_map = None
    boost_path = resolve_map_path(args.boost_map, "Mapa_BOOST*.csv")
    if boost_path is not None:
        boost_map = BoostTargetMap2D.from_csv(boost_path)

    n146_map = None
    n146_path = resolve_map_path(args.n146_map, "*N146*Table 1.csv")
    if n146_path is not None:
        n146_map = N146VoltageMap2D.from_csv(n146_path)

    if args.n146_mv is not None and args.mode != "full":
        raise SystemExit("--n146-mv is supported only with --mode full")

    if args.n146_mv is not None and args.target_brake_kw is not None:
        raise SystemExit("Choose one control mode: either --n146-mv or --target-brake-kw (not both).")

    if args.n146_mv is not None and n146_map is None:
        raise SystemExit("--n146-mv requires --n146-map to exist.")

    if args.n146_mv is not None:
        args.fuel_mg = float(n146_map.iq_from_mv(args.rpm, float(args.n146_mv)))

    cam = None
    if args.vp37_cam and args.vp37_cam.exists():
        cam = VP37CamProfile.from_csv(args.vp37_cam)

    def heat_transfer_config() -> HeatTransferConfig:
        ht = HeatTransferConfig()
        if args.wall_temp_head_k is not None:
            ht = replace(ht, head_temp_k=float(args.wall_temp_head_k))
        if args.wall_temp_piston_k is not None:
            ht = replace(ht, piston_temp_k=float(args.wall_temp_piston_k))
        if args.wall_temp_liner_k is not None:
            ht = replace(ht, liner_temp_k=float(args.wall_temp_liner_k))
        return ht

    def make_combustion_config(hrr_model: str) -> CombustionConfig:
        return CombustionConfig(
            hrr_model=hrr_model,
            ignition_delay_model=str(args.ignition_delay),
            fixed_ignition_delay_deg=float(args.ignition_delay_deg),
        )

    def ecu_derive(iq_cmd: float) -> dict:
        if args.ecu == "off":
            return {"iq_cmd_mg_per_stroke": float(iq_cmd), "iq_eff_mg_per_stroke": float(iq_cmd)}
        return derive_ecu_limits(
            rpm=float(args.rpm),
            iq_cmd=float(iq_cmd),
            egr_map=egr_map,
            smoke_map=smoke_map,
            boost_map=boost_map,
            maf_underread_frac=float(args.maf_underread_frac),
            limit=(args.ecu == "limit"),
        )

    def build_schedule(*, fuel_mg: float) -> InjectionSchedule:
        ecu = ecu_derive(fuel_mg)
        iq_for_maps = float(ecu["iq_eff_mg_per_stroke"])
        # Determine SOI main
        if args.soi_main is not None:
            soi_main = float(args.soi_main)
        elif soi_map is not None:
            soi_main = soi_map.soi_deg_model_convention(args.rpm, iq_for_maps, offset_deg=float(args.soi_offset_deg))
        else:
            soi_main = base_schedule.soi_main_deg + float(args.soi_offset_deg)

        if args.soi_pilot is not None:
            soi_pilot = float(args.soi_pilot)
        else:
            soi_pilot = soi_main - float(args.pilot_lead_deg)

        duration_main = base_schedule.duration_main_deg
        if args.duration_model in ("auto", "vp37") and cam is not None:
            duration_main = cam.duration_main_crank_deg(
                iq_mg_per_stroke=iq_for_maps,
                cylinder=int(args.cyl),
                iq_max_mg=float(args.vp37_iq_max),
                delivery_start_frac=float(args.vp37_start_frac),
            )
        elif args.duration_model == "vp37" and cam is None:
            raise SystemExit("--duration-model vp37 requires --vp37-cam to exist.")

        pilot_fraction = base_schedule.pilot_fraction
        if args.pilot_model == "hydraulic":
            if cam is None:
                raise SystemExit("--pilot-model hydraulic requires --vp37-cam to exist.")
            nozzle = NozzleConfig(
                diameter_mm=float(args.nozzle_diameter_mm),
                holes=int(args.nozzle_holes),
                discharge_coeff=float(args.nozzle_cd),
                pilot_open_bar=float(args.nozzle_pilot_open_bar),
                main_open_bar=float(args.nozzle_main_open_bar),
                pilot_area_frac=float(args.nozzle_pilot_area_frac),
            )
            hyd = VP37HydraulicConfig(
                plunger_diameter_mm=float(args.plunger_diameter_mm),
                chamber_volume_mm3=float(args.chamber_volume_mm3),
                line_volume_mm3=float(args.line_volume_mm3),
                back_pressure_bar=float(args.back_pressure_bar),
            )
            pilot_fraction = estimate_pilot_ratio(
                cam,
                rpm=args.rpm,
                duration_main_deg=float(duration_main),
                fuel=fuel,
                nozzle=nozzle,
                hyd=hyd,
                cylinder=int(args.cyl),
            )

        schedule = InjectionSchedule(
            soi_pilot_deg=soi_pilot,
            soi_main_deg=soi_main,
            pilot_fraction=float(pilot_fraction),
            duration_pilot_deg=base_schedule.duration_pilot_deg,
            duration_main_deg=float(duration_main),
            wiebe_m_pilot=base_schedule.wiebe_m_pilot,
            wiebe_m_main=base_schedule.wiebe_m_main,
        )
        return apply_hydraulic_delay(schedule, fuel=fuel, rpm=args.rpm, model=VP37LineModel(line_length_m=args.line_m))

    def annotate_metrics(metrics: dict, *, fuel_mg: float, schedule=None) -> None:
        ecu = ecu_derive(fuel_mg)
        sched = schedule if schedule is not None else build_schedule(fuel_mg=fuel_mg)
        metrics.update(
            {
                "iq_cmd_mg_per_stroke": float(ecu["iq_cmd_mg_per_stroke"]),
                "iq_mg_per_stroke": float(ecu["iq_eff_mg_per_stroke"]),
                "soi_main_deg_model": float(sched.soi_main_deg),
                "soi_pilot_deg_model": float(sched.soi_pilot_deg),
                "duration_main_deg": float(sched.duration_main_deg),
                "pilot_fraction": float(sched.pilot_fraction),
            }
        )
        if n146_map:
            metrics["n146_mv_est"] = float(n146_map.mv(args.rpm, ecu["iq_eff_mg_per_stroke"]))
        if args.ecu != "off":
            metrics.update({k: v for k, v in ecu.items() if k not in metrics and v is not None})

    if args.mode == "closed":
        models_closed = SimulationConfig(
            rpm=args.rpm,
            step_deg=args.step_deg,
            fuel_mg_per_cycle_per_cyl=float(args.fuel_mg),
            combustion=make_combustion_config(args.hrr_model if args.hrr_model != "auto" else "wiebe"),
            thermo_backend=str(args.thermo_backend),
            flow_backend=str(args.flow_backend),
            coolprop_fluid=str(args.coolprop_fluid),
            strict_backends=bool(args.strict_backends),
            integrator=str(args.integrator),
            scipy_method=str(args.scipy_method),
            scipy_rtol=float(args.scipy_rtol),
            scipy_atol=float(args.scipy_atol),
            scipy_max_step_deg=float(args.scipy_max_step_deg),
            heat_transfer=heat_transfer_config(),
            intake_pressure_pa=args.p_intake_bar * 1e5,
            intake_temp_k=args.t_intake_k,
        )
        sched_closed = build_schedule(fuel_mg=float(args.fuel_mg))
        result = simulate_closed_cycle(geom, fuel, sched_closed, models_closed)
        annotate_metrics(result.metrics, fuel_mg=float(args.fuel_mg), schedule=sched_closed)
        out_dir: Path = args.out
        csv_path = _write_csv(out_dir, result)
        metrics_path = out_dir / "metrics.txt"
        out_dir.mkdir(parents=True, exist_ok=True)
        with metrics_path.open("w", encoding="utf-8") as f:
            for k, v in result.metrics.items():
                f.write(f"{k}: {_fmt_value(v)}\n")
        if not args.no_plot:
            _plot(out_dir, result)
        print(f"Wrote: {csv_path}")
        print(f"Wrote: {metrics_path}")
        if "imep_pa" in result.metrics:
            print(f"Peak P: {result.metrics['peak_pressure_pa']:.0f} Pa, IMEP: {result.metrics['imep_pa']:.0f} Pa")
        else:
            print(f"Peak P: {result.metrics['peak_pressure_pa']:.0f} Pa")
        return 0

    if args.mode == "transient":
        return _run_transient_mode(
            args, geom, fuel, cam, build_schedule, make_combustion_config, manifold_configs, heat_transfer_config
        )

    else:  # Full cycle mode
        valve_timing = ValveTiming(ivo_deg=args.ivo, ivc_deg=args.ivc, evo_deg=args.evo, evc_deg=args.evc)
        if valve_flow is None:
            valve_flow = ValveFlow()
        valve_table = (
            ValveLiftTable.from_markdown(args.valve_table) if args.valve_table and args.valve_table.exists() else None
        )

        def run_full(fuel_mg: float):
            ecu = ecu_derive(fuel_mg)
            iq_eff = float(ecu["iq_eff_mg_per_stroke"])

            p_intake_initial_pa = args.p_intake_bar * 1e5
            if args.boost_leak_frac > 0.0:
                # Physical boost leak: a fraction of the manifold pressure above
                # atmosphere is lost (leak to ambient), applied to the initial
                # state and (via coupling ceiling) to the achieved boost.
                p_intake_initial_pa = 1.0e5 + (p_intake_initial_pa - 1.0e5) * max(
                    0.0, 1.0 - float(args.boost_leak_frac)
                )
            egr_frac_override = float(args.egr_fraction) if args.egr_fraction is not None else None
            intake_manifold_config = ManifoldConfig(
                volume_m3=manifold_configs["intake"].volume_m3,
                initial_temp_k=args.t_intake_k,
                initial_pressure_pa=p_intake_initial_pa,
                initial_egr_fraction=(
                    egr_frac_override
                    if egr_frac_override is not None
                    else manifold_configs["intake"].initial_egr_fraction
                ),
            )
            if args.use_boost_map and ecu.get("boost_target_mbar_abs"):
                boost_abs_pa = float(ecu["boost_target_mbar_abs"]) * 100.0
                if args.boost_leak_frac > 0.0:
                    boost_abs_pa = 1.0e5 + (boost_abs_pa - 1.0e5) * max(0.0, 1.0 - float(args.boost_leak_frac))
                intake_manifold_config = ManifoldConfig(
                    volume_m3=intake_manifold_config.volume_m3,
                    initial_temp_k=intake_manifold_config.initial_temp_k,
                    initial_pressure_pa=boost_abs_pa,
                    initial_egr_fraction=intake_manifold_config.initial_egr_fraction,
                )

            exhaust_manifold_config = ManifoldConfig(
                volume_m3=manifold_configs["exhaust"].volume_m3,
                initial_temp_k=args.t_exhaust_k,
                initial_pressure_pa=args.p_exhaust_bar * 1e5,
            )

            hrr_model = args.hrr_model
            if hrr_model == "auto":
                hrr_model = "vp37_main" if cam else "wiebe"
            if hrr_model in ("vp37_main", "hydraulic_profile") and cam is None:
                raise SystemExit(f"--hrr-model {hrr_model} requires --vp37-cam.")

            injection_profile = None
            if hrr_model == "hydraulic_profile":
                nozzle_cfg = NozzleConfig(
                    diameter_mm=float(args.nozzle_diameter_mm),
                    holes=int(args.nozzle_holes),
                    discharge_coeff=float(args.nozzle_cd),
                    pilot_open_bar=float(args.nozzle_pilot_open_bar),
                    main_open_bar=float(args.nozzle_main_open_bar),
                    pilot_area_frac=float(args.nozzle_pilot_area_frac),
                )
                needle_cfg = NeedleConfig(
                    mass_kg=args.needle_mass_kg,
                    spring_k_n_per_m=args.needle_spring_k,
                    damping_coeff_ns_per_m=args.needle_damping_c,
                )
                hyd_cfg = VP37HydraulicConfig(
                    plunger_diameter_mm=float(args.plunger_diameter_mm),
                    chamber_volume_mm3=float(args.chamber_volume_mm3),
                    line_volume_mm3=float(args.line_volume_mm3),
                    back_pressure_bar=float(args.back_pressure_bar),
                )
                line_cfg = InjectionLineConfig(
                    length_m=args.line_length_m, diameter_mm=args.line_diameter_mm, segments=args.line_segments
                )
                # Cylinder pressure around main SOI (motored, near TDC):
                # polytropic compression from intake conditions. Far more
                # realistic than using exhaust manifold back-pressure (~1.15 bar).
                _cr = geom.compression_ratio_from_geometry
                p_cyl_approx = (args.p_intake_bar * 1e5) * (_cr**1.3)

                inj_res = solve_injection_hydraulics(
                    cam,
                    rpm=args.rpm,
                    iq_mg=iq_eff,
                    fuel=fuel,
                    nozzle=nozzle_cfg,
                    needle=needle_cfg,
                    hyd=hyd_cfg,
                    line=line_cfg,
                    p_cylinder_pa=p_cyl_approx,
                    cylinder=args.cyl,
                )

                omega_crank = args.rpm * 2.0 * pi / 60.0
                schedule = build_schedule(fuel_mg=fuel_mg)
                soi_main_rad = schedule.soi_main_deg * (pi / 180.0)

                inj_theta_rad = inj_res.time_s * omega_crank + soi_main_rad
                dmdtheta_kg_rad = inj_res.mdot_fuel_kg_s / omega_crank
                injection_profile = (inj_theta_rad, dmdtheta_kg_rad)

            fmep_a_bar = float(args.fmep_a_bar)
            if args.fmep_bar is not None:
                fmep_a_bar = float(args.fmep_bar)
            models = SimulationConfig(
                rpm=args.rpm,
                step_deg=args.step_deg,
                fuel_mg_per_cycle_per_cyl=iq_eff,
                combustion=make_combustion_config(hrr_model),
                thermo_backend=str(args.thermo_backend),
                flow_backend=str(args.flow_backend),
                coolprop_fluid=str(args.coolprop_fluid),
                strict_backends=bool(args.strict_backends),
                integrator=str(args.integrator),
                scipy_method=str(args.scipy_method),
                scipy_rtol=float(args.scipy_rtol),
                scipy_atol=float(args.scipy_atol),
                scipy_max_step_deg=float(args.scipy_max_step_deg),
                heat_transfer=heat_transfer_config(),
                fmep_a_bar=fmep_a_bar,
                fmep_b_bar_per_krpm=float(args.fmep_b_bar_per_krpm),
                fmep_c_bar_per_bar=float(args.fmep_c_bar_per_bar),
            )
            cfg_full = FullCycleConfig(
                rpm=args.rpm,
                step_deg=args.step_deg,
                cycles=max(1, args.cycles),
                intake_manifold_config=intake_manifold_config,
                exhaust_manifold_config=exhaust_manifold_config,
                p_ambient_pa=args.p_amb_bar * 1e5,
                t_ambient_k=args.t_intake_k,
                valve_timing=valve_timing,
                valve_flow=valve_flow,
                valve_lift_table=valve_table,
                cylinder=args.cyl,
                vp37_cam_profile=cam,
                vp37_iq_max_mg=float(args.vp37_iq_max),
                vp37_delivery_start_frac=float(args.vp37_start_frac),
                fuel_mg_per_cycle_per_cyl=iq_eff,
                injection_profile=injection_profile,
                models=models,
            )

            schedule_built = build_schedule(fuel_mg=fuel_mg)
            if args.turbo:
                from .turbo import TurboConfig
                from .turbo_map import TurboMapModel

                turbo_cfg = TurboConfig(
                    eta_turbine=float(args.turbo_eta_t),
                    eta_comp=float(args.turbo_eta_c),
                    eta_mech=float(args.turbo_eta_mech),
                    pr_max=float(args.turbo_pr_max),
                    p_amb_pa=args.p_amb_bar * 1e5,
                    t_amb_k=args.t_intake_k,
                    relax=float(args.turbo_relax),
                )
                boost_ceiling_pa = None
                if boost_map is not None:
                    # Factory BOOST map ceiling (feedforward); the map is the
                    # commanded intake pressure at (rpm, iq).
                    boost_ceiling_pa = float(boost_map.map_target_mbar(args.rpm, iq_eff)) * 100.0
                if args.boost_leak_frac > 0.0 and boost_ceiling_pa is not None:
                    boost_ceiling_pa = 1.0e5 + (boost_ceiling_pa - 1.0e5) * max(0.0, 1.0 - float(args.boost_leak_frac))
                coupled = simulate_coupled_turbo_map(
                    geom,
                    fuel,
                    schedule_built,
                    cfg_full,
                    turbo_cfg,
                    TurboMapModel.from_yaml(),
                    iterations=max(1, int(args.turbo_iters)),
                    boost_ceiling_pa=boost_ceiling_pa,
                )
                res = coupled.result
                annotate_metrics(res.metrics, fuel_mg=fuel_mg, schedule=schedule_built)
                res.metrics["turbo_shaft_rpm"] = coupled.history[-1]["shaft_rpm"]
                return res
            res = simulate_full_cycle(geom, fuel, schedule_built, cfg_full)
            annotate_metrics(res.metrics, fuel_mg=fuel_mg, schedule=schedule_built)
            return res

        if args.target_brake_kw is not None:

            def _power_kw_for(fuel_mg_val: float) -> float:
                res = run_full(fuel_mg_val)
                return float(res.metrics.get("brake_power_kw_est", 0.0))

            lo = float(args.fuel_mg_min)
            hi = float(args.fuel_mg_max)
            solve = solve_monotone_bisect(
                f=_power_kw_for,
                target=float(args.target_brake_kw),
                x_lo=lo,
                x_hi=hi,
                tol=float(args.target_tol_kw),
                max_iter=25,
            )
            if not solve.converged:
                raise SystemExit(
                    f"--target-brake-kw {args.target_brake_kw} not reachable in [{lo}, {hi}] mg "
                    f"(last estimate {solve.value:.2f} mg)."
                )
            result = run_full(float(solve.value))
        elif args.soi_main_sweep is not None:
            parts = str(args.soi_main_sweep).split(":")
            if len(parts) != 3:
                raise SystemExit("--soi-main-sweep expects start:end:step")
            sw_start, sw_end, sw_step = (float(x) for x in parts)
            if sw_step <= 0.0:
                raise SystemExit("--soi-main-sweep step must be > 0")
            sweep_rows = []
            n_pts = int(round((sw_end - sw_start) / sw_step)) + 1
            for k in range(n_pts):
                soi_val = sw_start + k * sw_step
                args.soi_main = soi_val
                res_sw = run_full(float(args.fuel_mg))
                sweep_rows.append(
                    {
                        "soi_main_deg": soi_val,
                        "imep_bar": float(res_sw.metrics.get("imep_bar", 0.0)),
                        "brake_power_kw_est": float(res_sw.metrics.get("brake_power_kw_est", 0.0)),
                        "peak_pressure_bar": float(res_sw.metrics.get("peak_pressure_pa", 0.0)) / 1.0e5,
                    }
                )
                print(f"SOI {soi_val:+.1f} deg: IMEP {sweep_rows[-1]['imep_bar']:.2f} bar")
            args.soi_main = None
            out_dir_sweep: Path = args.out
            out_dir_sweep.mkdir(parents=True, exist_ok=True)
            sweep_path = out_dir_sweep / "soi_sweep.csv"
            with sweep_path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["soi_main_deg", "imep_bar", "brake_power_kw_est", "peak_pressure_bar"])
                for row in sweep_rows:
                    w.writerow(
                        [
                            f"{row['soi_main_deg']:.2f}",
                            f"{row['imep_bar']:.3f}",
                            f"{row['brake_power_kw_est']:.3f}",
                            f"{row['peak_pressure_bar']:.2f}",
                        ]
                    )
            print(f"Wrote: {sweep_path}")
            result = run_full(float(args.fuel_mg))
        else:
            result = run_full(float(args.fuel_mg))

    out_dir: Path = args.out
    csv_path = _write_csv(out_dir, result)
    metrics_path = out_dir / "metrics.txt"
    out_dir.mkdir(parents=True, exist_ok=True)
    with metrics_path.open("w", encoding="utf-8") as f:
        for k, v in result.metrics.items():
            f.write(f"{k}: {_fmt_value(v)}\n")

    if not args.no_plot:
        _plot(out_dir, result)

    print(f"Wrote: {csv_path}")
    print(f"Wrote: {metrics_path}")
    if "imep_pa" in result.metrics:
        print(f"Peak P: {result.metrics['peak_pressure_pa']:.0f} Pa, IMEP: {result.metrics['imep_pa']:.0f} Pa")
    else:
        print(f"Peak P: {result.metrics['peak_pressure_pa']:.0f} Pa")
    return 0


def _run_transient_mode(
    args, geom, fuel, cam, build_schedule, make_combustion_config, manifold_configs, heat_transfer_config
) -> int:
    from .transient import GovernorConfig, TurboLagConfig, TransientConfig, run_transient
    from .valvetrain import ValveTiming, ValveFlow

    rpm_start = float(args.rpm_start) if args.rpm_start is not None else float(args.rpm)
    rpm_target = float(args.rpm_target) if args.rpm_target is not None else float(args.rpm)
    load_nm = float(args.load_torque_nm)
    load_step_s = args.load_step_s

    def load_fn(t: float) -> float:
        if load_step_s is not None:
            return load_nm if t >= float(load_step_s) else 0.0
        return load_nm

    gov = GovernorConfig(
        kp_mg_per_rpm=float(args.gov_kp),
        ki_mg_per_rpm_s=float(args.gov_ki),
    )
    turbo = TurboLagConfig(
        tau_s=float(args.turbo_tau_s),
        p_boost_target_bar_abs=float(args.boost_target_bar),
    )
    tcfg = TransientConfig(
        t_end_s=float(args.transient_end_s),
        dt_s=float(args.transient_dt_s),
        rpm_start=rpm_start,
        rpm_target=lambda t: rpm_target,
        load_torque_nm_fn=load_fn,
        inertia_kg_m2=float(args.inertia_kg_m2),
        governor=gov,
        turbo_lag=turbo,
        p_intake_start_bar_abs=float(args.p_intake_bar),
        t_intake_k=float(args.t_intake_k),
        p_exhaust_bar_abs=float(args.p_exhaust_bar),
        t_exhaust_k=float(args.t_exhaust_k),
        cycles_per_point=1,
    )
    models = SimulationConfig(
        rpm=rpm_start,  # per-step rpm is substituted inside run_transient
        step_deg=args.step_deg,
        fuel_mg_per_cycle_per_cyl=float(args.fuel_mg),
        combustion=make_combustion_config(args.hrr_model if args.hrr_model != "auto" else "wiebe"),
        thermo_backend=str(args.thermo_backend),
        flow_backend=str(args.flow_backend),
        coolprop_fluid=str(args.coolprop_fluid),
        strict_backends=bool(args.strict_backends),
        integrator=str(args.integrator),
        scipy_method=str(args.scipy_method),
        scipy_rtol=float(args.scipy_rtol),
        scipy_atol=float(args.scipy_atol),
        scipy_max_step_deg=float(args.scipy_max_step_deg),
        heat_transfer=heat_transfer_config(),
    )
    valve_timing = ValveTiming(ivo_deg=args.ivo, ivc_deg=args.ivc, evo_deg=args.evo, evc_deg=args.evc)
    valve_flow = ValveFlow()

    def schedule_adapter(iq_mg: float):
        return build_schedule(fuel_mg=float(iq_mg))

    def _progress(done: int, total: int) -> None:
        if done % max(1, total // 20) == 0 or done == total:
            print(f"transient: {done}/{total} steps")

    res = run_transient(
        geom,
        fuel,
        schedule_adapter,
        tcfg,
        models=models,
        valve_timing=valve_timing,
        valve_flow=valve_flow,
        valve_lift_table=None,
        step_deg=float(args.step_deg),
        cam=cam,
        progress=_progress,
    )

    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "transient.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "t_s",
                "rpm",
                "fuel_mg_per_stroke",
                "brake_torque_nm",
                "load_torque_nm",
                "brake_power_kw",
                "p_intake_bar_abs",
                "imep_bar",
                "peak_pressure_bar",
            ]
        )
        for s in res.samples:
            w.writerow(
                [
                    f"{s.t_s:.3f}",
                    f"{s.rpm:.1f}",
                    f"{s.fuel_mg:.2f}",
                    f"{s.brake_torque_nm:.2f}",
                    f"{s.load_torque_nm:.2f}",
                    f"{s.brake_power_kw:.3f}",
                    f"{s.p_intake_bar_abs:.3f}",
                    f"{s.imep_bar:.3f}",
                    f"{s.peak_pressure_bar:.2f}",
                ]
            )
    print(f"Wrote: {csv_path}")

    if not args.no_plot:
        _plot_transient(out_dir, res)

    final = res.samples[-1]
    print(
        f"Transient done: final rpm {final.rpm:.0f} (target {rpm_target:.0f}), "
        f"IQ {final.fuel_mg:.1f} mg, brake torque {final.brake_torque_nm:.1f} Nm, "
        f"load {final.load_torque_nm:.1f} Nm"
    )
    return 0


def _plot_transient(out_dir: Path, res) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        print("matplotlib not available; skipping transient plot.")
        return

    t = [s.t_s for s in res.samples]
    rpm = [s.rpm for s in res.samples]
    iq = [s.fuel_mg for s in res.samples]
    tq = [s.brake_torque_nm for s in res.samples]
    load = [s.load_torque_nm for s in res.samples]
    p_int = [s.p_intake_bar_abs for s in res.samples]

    fig, axes = plt.subplots(4, 1, figsize=(8, 12), sharex=True)
    axes[0].plot(t, rpm, "-")
    axes[0].set_ylabel("Engine speed [rpm]")
    axes[0].grid(True)
    axes[1].plot(t, iq, "-")
    axes[1].set_ylabel("IQ [mg/stroke]")
    axes[1].grid(True)
    axes[2].plot(t, tq, "-", label="brake")
    axes[2].plot(t, load, "--", label="load")
    axes[2].set_ylabel("Torque [Nm]")
    axes[2].legend()
    axes[2].grid(True)
    axes[3].plot(t, p_int, "-")
    axes[3].set_ylabel("Intake pressure [bar abs]")
    axes[3].set_xlabel("Time [s]")
    axes[3].grid(True)
    fig.tight_layout()
    path = out_dir / "transient.png"
    fig.savefig(path, dpi=120)
    plt.close(fig)
    print(f"Wrote: {path}")


if __name__ == "__main__":
    raise SystemExit(main())
