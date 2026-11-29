from __future__ import annotations

from dataclasses import dataclass, field
from math import pi
from typing import Any

import numpy as np

from .combustion import (
    CombustionScheduleRuntime,
    heat_release_rate_dq_dtheta,
    maybe_arm_combustion,
)
from .flow import orifice_mdot_kg_per_s
from .fmep import calculate_fmep_from_config
from .geometry import geometry_at_theta
from .heat_transfer import h_woschni_simplified_w_per_m2_k, calculate_wall_heat_loss_j_per_rad
from .models import EngineGeometry, Fuel, SimulationConfig, ManifoldConfig, ManifoldState
from .thermo import GasModel, omega_rad_per_s
from .valvetrain import ValveFlow, ValveTiming, effective_curtain_area_m2, valve_lift_fraction
from .lift_table import ValveLiftTable
from .vp37_cam import VP37CamProfile
from ._numpy_compat import trapezoid

DEG2RAD = pi / 180.0


@dataclass(frozen=True)
class BoundaryConditions:
    intake_pressure_pa: float = 1.0e5
    intake_temp_k: float = 300.0
    exhaust_pressure_pa: float = 1.1e5
    exhaust_temp_k: float = 800.0


@dataclass(frozen=True)
class FullCycleConfig:
    rpm: float
    step_deg: float = 0.1
    cycles: int = 3
    theta_start_deg: float = -360.0
    theta_end_deg: float = 360.0
    fuel_mg_per_cycle_per_cyl: float = 20.0
    boundaries: BoundaryConditions | None = None
    intake_manifold_config: ManifoldConfig | None = None
    exhaust_manifold_config: ManifoldConfig | None = None
    p_ambient_pa: float = 1.0e5
    t_ambient_k: float = 300.0
    manifold_throttle_coeff: float = 1e-4
    valve_timing: ValveTiming = field(default_factory=ValveTiming)
    valve_flow: ValveFlow = field(default_factory=ValveFlow)
    valve_lift_table: ValveLiftTable | None = None
    cylinder: int = 1
    tdc_offset_deg: dict[int, float] = None
    vp37_cam_profile: VP37CamProfile | None = None
    vp37_iq_max_mg: float = 51.0
    vp37_delivery_start_frac: float = 0.40
    reciprocating_mass_kg: float = 0.745
    injection_profile: tuple[np.ndarray, np.ndarray] | None = None
    models: SimulationConfig = field(default_factory=lambda: SimulationConfig(rpm=1500.0))
    m_min_kg: float = 1.0e-7
    t_min_k: float = 200.0
    t_max_k: float = 4500.0

    def __post_init__(self) -> None:
        boundaries = self.boundaries
        if boundaries is None:
            boundaries = BoundaryConditions(
                intake_pressure_pa=self.p_ambient_pa,
                intake_temp_k=self.t_ambient_k,
                exhaust_pressure_pa=self.p_ambient_pa,
                exhaust_temp_k=self.t_ambient_k,
            )
            object.__setattr__(self, "boundaries", boundaries)

        if self.intake_manifold_config is None:
            object.__setattr__(
                self,
                "intake_manifold_config",
                ManifoldConfig(
                    volume_m3=2e-3,
                    initial_temp_k=boundaries.intake_temp_k,
                    initial_pressure_pa=boundaries.intake_pressure_pa,
                    initial_egr_fraction=0.0,
                ),
            )

        if self.exhaust_manifold_config is None:
            object.__setattr__(
                self,
                "exhaust_manifold_config",
                ManifoldConfig(
                    volume_m3=1.5e-3,
                    initial_temp_k=boundaries.exhaust_temp_k,
                    initial_pressure_pa=boundaries.exhaust_pressure_pa,
                    initial_egr_fraction=1.0,
                ),
            )

        # Legacy behavior: ambient defaults are derived from the intake
        # boundary when left at their dataclass defaults (1 bar / 300 K).
        # Pass p_ambient_pa/t_ambient_k different from these values to pin
        # the ambient explicitly (used by wall heat loss and enthalpy power).
        if self.p_ambient_pa == 1.0e5 and self.t_ambient_k == 300.0:
            object.__setattr__(self, "p_ambient_pa", boundaries.intake_pressure_pa)
            object.__setattr__(self, "t_ambient_k", boundaries.intake_temp_k)

        if self.tdc_offset_deg is None:
            object.__setattr__(self, "tdc_offset_deg", {1: 0.0, 3: 180.0, 4: 360.0, 2: 540.0})


@dataclass(frozen=True)
class FullCycleResult:
    theta_deg: np.ndarray
    volume_m3: np.ndarray
    pressure_pa: np.ndarray
    temperature_k: np.ndarray
    mass_kg: np.ndarray
    p_intake_pa: np.ndarray
    t_intake_k: np.ndarray
    p_exhaust_pa: np.ndarray
    t_exhaust_k: np.ndarray
    mdot_intake_kg_s: np.ndarray
    mdot_exhaust_kg_s: np.ndarray
    intake_lift_frac: np.ndarray
    exhaust_lift_frac: np.ndarray
    egr_intake_frac: np.ndarray
    egr_exhaust_frac: np.ndarray
    egr_cylinder_frac: np.ndarray
    dq_comb_j_per_deg: np.ndarray
    dq_wall_j_per_deg: np.ndarray
    dq_head_j_per_deg: np.ndarray
    dq_piston_j_per_deg: np.ndarray
    dq_liner_j_per_deg: np.ndarray
    dm_fuel_main_mg_per_deg: np.ndarray
    torque_indicated_nm_per_cyl: np.ndarray
    metrics: dict[str, Any]


def _rk4_step(theta_rad: float, state: np.ndarray, *, step_rad: float, deriv) -> np.ndarray:
    k1 = deriv(theta_rad, state)
    k2 = deriv(theta_rad + 0.5 * step_rad, state + 0.5 * step_rad * k1)
    k3 = deriv(theta_rad + 0.5 * step_rad, state + 0.5 * step_rad * k2)
    k4 = deriv(theta_rad + step_rad, state + step_rad * k3)
    return state + (step_rad / 6.0) * (k1 + 2 * k2 + 2 * k3 + k4)


def _soc_deg(runtime, which: str, schedule) -> float | None:
    if runtime is None:
        return None
    soc_rad = runtime.pilot_soc_rad if which == "pilot" else runtime.main_soc_rad
    return None if soc_rad is None else soc_rad / DEG2RAD


def _delay_deg(runtime, which: str) -> float | None:
    if runtime is None:
        return None
    return runtime.ign_delay_pilot_deg if which == "pilot" else runtime.ign_delay_main_deg


def _capped(runtime, which: str) -> bool:
    if runtime is None:
        return False
    return runtime.ign_delay_pilot_capped if which == "pilot" else runtime.ign_delay_main_capped


def simulate_full_cycle(
    geom: EngineGeometry,
    fuel: Fuel,
    schedule,
    cfg: FullCycleConfig,
) -> FullCycleResult:
    gas = GasModel()
    omega = omega_rad_per_s(cfg.rpm)
    mean_piston_speed = 2.0 * geom.stroke_m * cfg.rpm / 60.0

    theta_deg = np.arange(cfg.theta_start_deg, cfg.theta_end_deg + cfg.step_deg / 2.0, cfg.step_deg, dtype=float)
    theta_rad = theta_deg * DEG2RAD
    step_rad = cfg.step_deg * DEG2RAD

    q_total_j = (cfg.fuel_mg_per_cycle_per_cyl * 1e-6) * fuel.lhv_j_per_kg * cfg.models.combustion.eta_comb
    m_fuel_total_kg = cfg.fuel_mg_per_cycle_per_cyl * 1e-6

    # Accumulated burnt fuel mass per cycle (kg). The burned-fuel fraction of
    # the charge (for the gamma(T,x) mixture) is m_burnt / m_cyl - an integral
    # over theta, not the instantaneous dm/dtheta (issue #26 B4).
    m_fuel_burnt_kg_holder = [0.0]
    # Numerical-health flags surfaced in metrics (issue #26 B7).
    num_flags = [{"temperature_clipped": False}]

    # Geometry depends only on theta and RK4 re-evaluates the same nodes
    # (theta, theta+h/2, theta+h), so cache per unique angle (issue #26 perf).
    geo_cache: dict[float, Any] = {}

    def geo_at(theta_r: float):
        g = geo_cache.get(theta_r)
        if g is None:
            g = geometry_at_theta(geom, theta_r)
            geo_cache[theta_r] = g
        return g

    # Hoisted constants for the hot deriv loop (issue #26 perf).
    omega_inv = 1.0 / max(1e-9, omega)
    m_min_kg = float(cfg.m_min_kg)
    v_intake_m3 = float(cfg.intake_manifold_config.volume_m3)
    v_exhaust_m3 = float(cfg.exhaust_manifold_config.volume_m3)
    intake_max_lift_m = float(cfg.valve_flow.intake_max_lift_m)
    exhaust_max_lift_m = float(cfg.valve_flow.exhaust_max_lift_m)

    intake_state = ManifoldState.from_config(cfg.intake_manifold_config)
    exhaust_state = ManifoldState.from_config(cfg.exhaust_manifold_config)

    geom0 = geo_at(float(theta_rad[0]))
    rho0 = gas.density_from_pT(
        cfg.intake_manifold_config.initial_pressure_pa,
        intake_state.temperature_k,
        cfg.models,
    )
    m0_cyl = rho0 * geom0.volume_m3
    t0_cyl = intake_state.temperature_k
    f0_cyl = intake_state.egr_fraction

    cyl = cfg.cylinder
    if cyl not in (1, 2, 3, 4):
        raise ValueError("cfg.cylinder must be 1..4")
    tdc_offset = float(cfg.tdc_offset_deg.get(cyl, 0.0))

    def lift_m(theta_local_deg: float, valve: str) -> float:
        if cfg.valve_lift_table is not None:
            return cfg.valve_lift_table.lift_m(theta_local_deg + tdc_offset, cylinder=cyl, valve=valve)
        frac = (
            valve_lift_fraction(theta_local_deg, cfg.valve_timing.ivo_deg, cfg.valve_timing.ivc_deg)
            if valve == "intake"
            else valve_lift_fraction(theta_local_deg, cfg.valve_timing.evo_deg, cfg.valve_timing.evc_deg)
        )
        max_lift = cfg.valve_flow.intake_max_lift_m if valve == "intake" else cfg.valve_flow.exhaust_max_lift_m
        return max_lift * frac

    main_u, main_w = None, None
    if cfg.vp37_cam_profile:
        main_u, main_w = cfg.vp37_cam_profile.rate_shape_u_w(
            iq_mg_per_stroke=cfg.fuel_mg_per_cycle_per_cyl,
            cylinder=cyl,
            iq_max_mg=cfg.vp37_iq_max_mg,
            delivery_start_frac=cfg.vp37_delivery_start_frac,
            samples=250,
        )

    last_runtime_holder: list = [None]

    def run_one_cycle(init_state: np.ndarray):
        results = {
            k: np.zeros_like(theta_rad)
            for k in [
                "pressure",
                "temp",
                "mass",
                "p_intake",
                "t_intake",
                "p_exhaust",
                "t_exhaust",
                "mdot_in",
                "mdot_ex",
                "lift_i",
                "lift_e",
                "dq_comb",
                "dq_wall",
                "dq_head",
                "dq_piston",
                "dq_liner",
                "torque",
                "dm_fuel_main_mg_per_deg",
                "f_intake",
                "f_exhaust",
                "f_cyl",
            ]
        }
        state, runtime = init_state.copy(), CombustionScheduleRuntime()
        m_fuel_burnt_kg_holder[0] = 0.0

        for i, (theta_d, theta_r) in enumerate(zip(theta_deg, theta_rad)):
            m_c, t_c, f_c, m_i, t_i, f_i, m_e, t_e, f_e = state

            geo = geo_at(float(theta_r))
            rho_c = m_c / max(1e-12, geo.volume_m3)
            p_c = max(1.0, gas.pressure_from_rhoT(rho_c, t_c, cfg.models))
            p_i = gas.pressure_from_rhoT(m_i / v_intake_m3, t_i, cfg.models)
            p_e = gas.pressure_from_rhoT(m_e / v_exhaust_m3, t_e, cfg.models)

            for k, v in [
                ("pressure", p_c),
                ("temp", t_c),
                ("mass", m_c),
                ("p_intake", p_i),
                ("t_intake", t_i),
                ("p_exhaust", p_e),
                ("t_exhaust", t_e),
            ]:
                results[k][i] = v
            results["f_intake"][i] = f_i
            results["f_exhaust"][i] = f_e
            results["f_cyl"][i] = f_c

            li_m, le_m = lift_m(theta_d, "intake"), lift_m(theta_d, "exhaust")
            results["lift_i"][i], results["lift_e"][i] = li_m / max(1e-9, intake_max_lift_m), le_m / max(
                1e-9, exhaust_max_lift_m
            )

            runtime = maybe_arm_combustion(
                theta_d,
                pressure_pa=p_c,
                temperature_k=t_c,
                fuel=fuel,
                schedule=schedule,
                sim_cfg=cfg.models,
                runtime=runtime,
                air_mass_kg=m_c,
            )

            dur_main_rad, soi_main_rad = schedule.duration_main_deg * DEG2RAD, schedule.soi_main_deg * DEG2RAD
            m_main_kg = m_fuel_total_kg * (1.0 - max(0.0, min(1.0, schedule.pilot_fraction)))
            dm_dtheta = 0.0
            if main_u is not None and main_w is not None and dur_main_rad > 0:
                dm_dtheta = (m_main_kg / dur_main_rad) * float(
                    np.interp(float((theta_r - soi_main_rad) / dur_main_rad), main_u, main_w, left=0.0, right=0.0)
                )
                if (theta_r - soi_main_rad) <= 0.0 or (theta_r - soi_main_rad) >= dur_main_rad:
                    dm_dtheta = 0.0
            results["dm_fuel_main_mg_per_deg"][i] = (dm_dtheta * DEG2RAD) * 1e6

            state_derivs, mdot_in, mdot_ex, dq_comb, dq_wall = _deriv_func(theta_r, state, runtime)
            if fuel.lhv_j_per_kg > 0:
                m_fuel_burnt_kg_holder[0] += (dq_comb / fuel.lhv_j_per_kg) * step_rad
            results["mdot_in"][i], results["mdot_ex"][i] = mdot_in, mdot_ex
            results["dq_comb"][i] = dq_comb * DEG2RAD
            results["dq_wall"][i] = dq_wall.total_j_per_rad * DEG2RAD
            results["dq_head"][i] = dq_wall.head_j_per_rad * DEG2RAD
            results["dq_piston"][i] = dq_wall.piston_j_per_rad * DEG2RAD
            results["dq_liner"][i] = dq_wall.liner_j_per_rad * DEG2RAD
            results["torque"][i] = p_c * geo.dvol_dtheta_m3_per_rad

            if i < len(theta_rad) - 1:
                state = _rk4_step(
                    theta_r,
                    state,
                    step_rad=step_rad,
                    deriv=lambda t, s: _deriv_func(t, s, runtime)[0],
                )
                temps = state[[1, 4, 7]]
                temps_clipped = np.clip(temps, cfg.t_min_k, cfg.t_max_k)
                if not np.array_equal(temps, temps_clipped):
                    num_flags[0]["temperature_clipped"] = True
                state[[1, 4, 7]] = temps_clipped
                state[[2, 5, 8]] = np.clip(state[[2, 5, 8]], 0.0, 1.0)

        last_runtime_holder[0] = runtime
        return results, state

    def _deriv_func(theta_r, state_vec, rt):
        m_c, t_c, f_c, m_i, t_i, f_i, m_e, t_e, f_e = state_vec
        geo = geo_at(float(theta_r))

        rho_c = m_c / max(1e-12, geo.volume_m3)
        p_c = max(1.0, gas.pressure_from_rhoT(rho_c, t_c, cfg.models))
        p_i = gas.pressure_from_rhoT(m_i / v_intake_m3, t_i, cfg.models)
        p_e = gas.pressure_from_rhoT(m_e / v_exhaust_m3, t_e, cfg.models)

        # Burned-gas fraction in the cylinder: residual/EGR fraction plus the
        # share of charge mass that is fuel burnt so far this cycle (Faza 2.B.1;
        # accumulated integral, issue #26 B4).
        x_burned = max(0.0, min(1.0, f_c + m_fuel_burnt_kg_holder[0] / max(m_min_kg, m_c)))
        g_c = gas.gamma(t_c, cfg.models, pressure_pa=p_c, burned_fraction=x_burned)
        cp_c = gas.cp(t_c, cfg.models, pressure_pa=p_c, burned_fraction=x_burned)
        cv_c = gas.cv(t_c, cfg.models, pressure_pa=p_c, burned_fraction=x_burned)
        g_i = gas.gamma(t_i, cfg.models, pressure_pa=p_i, burned_fraction=f_i)
        cp_i = gas.cp(t_i, cfg.models, pressure_pa=p_i, burned_fraction=f_i)
        cv_i = gas.cv(t_i, cfg.models, pressure_pa=p_i, burned_fraction=f_i)
        g_e = gas.gamma(t_e, cfg.models, pressure_pa=p_e, burned_fraction=1.0)
        cp_e = gas.cp(t_e, cfg.models, pressure_pa=p_e, burned_fraction=1.0)
        cv_e = gas.cv(t_e, cfg.models, pressure_pa=p_e, burned_fraction=1.0)
        g_amb = gas.gamma(cfg.t_ambient_k, cfg.models, pressure_pa=cfg.p_ambient_pa)
        cp_amb = gas.cp(cfg.t_ambient_k, cfg.models, pressure_pa=cfg.p_ambient_pa)

        li_m, le_m = lift_m(theta_r / DEG2RAD, "intake"), lift_m(theta_r / DEG2RAD, "exhaust")
        a_i, a_e = effective_curtain_area_m2(cfg.valve_flow.intake_valve_diameter_m, li_m), effective_curtain_area_m2(
            cfg.valve_flow.exhaust_valve_diameter_m, le_m
        )

        if p_i > p_c:
            mdot_i_c = orifice_mdot_kg_per_s(
                p_up_pa=p_i,
                t_up_k=t_i,
                p_down_pa=p_c,
                gamma=g_i,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=a_i,
                discharge_coeff=cfg.valve_flow.cd_intake,
                backend=cfg.models.flow_backend,
            )
        else:
            mdot_i_c = -orifice_mdot_kg_per_s(
                p_up_pa=p_c,
                t_up_k=t_c,
                p_down_pa=p_i,
                gamma=g_c,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=a_i,
                discharge_coeff=cfg.valve_flow.cd_intake,
                backend=cfg.models.flow_backend,
            )

        if p_c > p_e:
            mdot_c_e = orifice_mdot_kg_per_s(
                p_up_pa=p_c,
                t_up_k=t_c,
                p_down_pa=p_e,
                gamma=g_c,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=a_e,
                discharge_coeff=cfg.valve_flow.cd_exhaust,
                backend=cfg.models.flow_backend,
            )
        else:
            mdot_c_e = -orifice_mdot_kg_per_s(
                p_up_pa=p_e,
                t_up_k=t_e,
                p_down_pa=p_c,
                gamma=g_e,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=a_e,
                discharge_coeff=cfg.valve_flow.cd_exhaust,
                backend=cfg.models.flow_backend,
            )

        mdot_amb_i = (
            orifice_mdot_kg_per_s(
                p_up_pa=cfg.p_ambient_pa,
                t_up_k=cfg.t_ambient_k,
                p_down_pa=p_i,
                gamma=g_amb,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=cfg.manifold_throttle_coeff,
                discharge_coeff=0.8,
            )
            if cfg.p_ambient_pa > p_i
            else 0.0
        )
        mdot_e_amb = (
            orifice_mdot_kg_per_s(
                p_up_pa=p_e,
                t_up_k=t_e,
                p_down_pa=cfg.p_ambient_pa,
                gamma=g_e,
                r_j_per_kg_k=gas.r_j_per_kg_k,
                area_m2=cfg.manifold_throttle_coeff,
                discharge_coeff=0.8,
            )
            if p_e > cfg.p_ambient_pa
            else 0.0
        )

        dm_cyl_dtheta = (mdot_i_c - mdot_c_e) * omega_inv
        dm_intake_dtheta = (mdot_amb_i - mdot_i_c) * omega_inv
        dm_exhaust_dtheta = (mdot_c_e - mdot_e_amb) * omega_inv

        mdot_i_to_c = max(mdot_i_c, 0.0)
        mdot_c_to_i = max(-mdot_i_c, 0.0)
        mdot_c_to_e = max(mdot_c_e, 0.0)
        mdot_e_to_c = max(-mdot_c_e, 0.0)

        dm_egr_cyl_dtheta = ((mdot_i_to_c * f_i + mdot_e_to_c * f_e) - (mdot_c_to_i + mdot_c_to_e) * f_c) * omega_inv
        dm_egr_intake_dtheta = ((mdot_c_to_i * f_c) - (mdot_i_to_c * f_i)) * omega_inv
        dm_egr_exhaust_dtheta = ((mdot_c_to_e * f_c) - (mdot_e_to_c * f_e) - (mdot_e_amb * f_e)) * omega_inv

        dq_c = heat_release_rate_dq_dtheta(
            theta_r,
            fuel=fuel,
            q_total_j=q_total_j,
            schedule=schedule,
            cfg=cfg.models.combustion,
            runtime=rt,
            injection_profile=cfg.injection_profile,
        )

        # Fuel mass source: burnt fuel joins the cylinder charge in step with
        # the heat release (mass conservation for the combusting fuel; the
        # TODO.md Faza 2.B.2 fix - previously the fuel energy entered without
        # its mass, biasing the charge ~4% low at full load).
        dm_fuel_dtheta = (dq_c / fuel.lhv_j_per_kg) if fuel.lhv_j_per_kg > 0 else 0.0
        dm_cyl_dtheta += dm_fuel_dtheta

        htc = h_woschni_simplified_w_per_m2_k(
            bore_m=geom.bore_m,
            pressure_pa=p_c,
            temperature_k=t_c,
            mean_piston_speed_m_per_s=mean_piston_speed,
            cfg=cfg.models.heat_transfer,
        )
        dq_w = calculate_wall_heat_loss_j_per_rad(
            h_coeff=htc,
            gas_temp_k=t_c,
            area_head_m2=geo.area_head_m2,
            area_piston_m2=geo.area_piston_m2,
            area_liner_m2=geo.area_liner_m2,
            cfg=cfg.models.heat_transfer,
            omega_rad_per_s=omega,
        )

        h_i_c_flow = cp_i * t_i if mdot_i_c > 0 else cp_c * t_c
        h_c_e_flow = cp_c * t_c if mdot_c_e > 0 else cp_e * t_e
        dH_flow = (mdot_i_c * h_i_c_flow - mdot_c_e * h_c_e_flow) * omega_inv

        dT_cyl_dtheta = (
            dq_c - dq_w.total_j_per_rad - p_c * geo.dvol_dtheta_m3_per_rad + dH_flow - cv_c * t_c * dm_cyl_dtheta
        ) / (max(m_min_kg, m_c) * cv_c)

        h_amb_i = cp_amb * cfg.t_ambient_k
        h_i_c = cp_i * t_i
        dT_intake_dtheta = ((mdot_amb_i * h_amb_i - mdot_i_c * h_i_c) * omega_inv - cv_i * t_i * dm_intake_dtheta) / (
            max(m_min_kg, m_i) * cv_i
        )

        h_c_e = cp_c * t_c
        h_e_amb = cp_e * t_e
        dT_exhaust_dtheta = ((mdot_c_e * h_c_e - mdot_e_amb * h_e_amb) * omega_inv - cv_e * t_e * dm_exhaust_dtheta) / (
            max(m_min_kg, m_e) * cv_e
        )

        df_cyl_dtheta = (dm_egr_cyl_dtheta - f_c * dm_cyl_dtheta) / max(m_min_kg, m_c)
        df_intake_dtheta = (dm_egr_intake_dtheta - f_i * dm_intake_dtheta) / max(m_min_kg, m_i)
        df_exhaust_dtheta = (dm_egr_exhaust_dtheta - f_e * dm_exhaust_dtheta) / max(m_min_kg, m_e)

        state_derivs = np.array(
            [
                dm_cyl_dtheta,
                dT_cyl_dtheta,
                df_cyl_dtheta,
                dm_intake_dtheta,
                dT_intake_dtheta,
                df_intake_dtheta,
                dm_exhaust_dtheta,
                dT_exhaust_dtheta,
                df_exhaust_dtheta,
            ]
        )
        return state_derivs, mdot_i_c, -mdot_c_e, dq_c, dq_w

    state = np.array(
        [
            m0_cyl,
            t0_cyl,
            f0_cyl,
            intake_state.mass_kg,
            intake_state.temperature_k,
            intake_state.egr_fraction,
            exhaust_state.mass_kg,
            exhaust_state.temperature_k,
            exhaust_state.egr_fraction,
        ]
    )

    for _ in range(max(1, cfg.cycles)):
        results, state = run_one_cycle(state)

    volume = np.array([geo_at(float(tr)).volume_m3 for tr in theta_rad])
    wi_j = float(trapezoid(results["pressure"] * np.gradient(volume, theta_rad), theta_rad))
    imep_pa = wi_j / geom.swept_volume_m3_per_cyl
    indicated_torque_nm = (imep_pa * geom.swept_volume_m3_per_cyl * geom.cylinders) / (4.0 * pi)
    pmax_pa = float(np.max(results["pressure"]))
    fmep_pa = calculate_fmep_from_config(cfg.models, pmax_pa)
    brake_torque_nm = (imep_pa - fmep_pa) * geom.swept_volume_m3_per_cyl * geom.cylinders / (4.0 * pi)
    power_w = brake_torque_nm * omega

    dt = (cfg.step_deg * DEG2RAD) / max(1e-9, omega)
    # Exhaust enthalpy power available to a turbine: integral of positive
    # outflow mdot * cp * (T_exhaust - T_ambient) over the cycle, scaled to
    # per-engine mass flow. Feeds the turbo power balance in coupled.py.
    mdot_out = np.clip(-results["mdot_ex"], 0.0, None)
    t_exh_series = results["t_exhaust"]
    cp_exh = gas.cp_array(t_exh_series, cfg.models)
    h_flow_j_per_cyl = float(np.sum(mdot_out * cp_exh * (t_exh_series - cfg.t_ambient_k) * dt))
    cycles_per_s = omega / (4.0 * pi)  # 4-stroke: 2 revolutions per cycle
    exhaust_power_kw_est = h_flow_j_per_cyl * cycles_per_s * geom.cylinders / 1000.0

    metrics = {
        "peak_pressure_pa": np.max(results["pressure"]),
        "peak_temp_k": np.max(results["temp"]),
        "imep_pa": imep_pa,
        "imep_bar": imep_pa / 1.0e5,
        "indicated_torque_nm": indicated_torque_nm,
        "brake_torque_nm_est": brake_torque_nm,
        "brake_power_kw_est": power_w / 1000.0,
        "bsfc_g_per_kwh": (
            # fuel mass flow [kg/s] * 3.6e9 -> [g/kWh]; power in W -> kW handled by 1e3
            (m_fuel_total_kg * geom.cylinders * cycles_per_s * 3.6e6 / (power_w / 1.0e3))
            if power_w > 1.0
            else 0.0
        ),
        "mass_start_kg_per_cyl": results["mass"][0],
        "mass_end_kg_per_cyl": results["mass"][-1],
        "m_air_in_kg_per_cyl": np.sum(np.clip(results["mdot_in"], 0.0, None) * dt),
        "m_exhaust_out_kg_per_cyl": np.sum(np.clip(-results["mdot_ex"], 0.0, None) * dt),
        "exhaust_power_kw_est": exhaust_power_kw_est,
        "soc_pilot_deg_model": _soc_deg(last_runtime_holder[0], "pilot", schedule),
        "soc_main_deg_model": _soc_deg(last_runtime_holder[0], "main", schedule),
        "ign_delay_pilot_deg": _delay_deg(last_runtime_holder[0], "pilot"),
        "ign_delay_main_deg": _delay_deg(last_runtime_holder[0], "main"),
        "ign_delay_pilot_capped": _capped(last_runtime_holder[0], "pilot"),
        "ign_delay_main_capped": _capped(last_runtime_holder[0], "main"),
        "p_intake_mean_pa": np.mean(results["p_intake"]),
        "t_intake_mean_k": np.mean(results["t_intake"]),
        "p_exhaust_mean_pa": np.mean(results["p_exhaust"]),
        "t_exhaust_mean_k": np.mean(results["t_exhaust"]),
        "fuel_energy_in_j_per_cyl": (m_fuel_total_kg * fuel.lhv_j_per_kg),
        "q_comb_j_per_cyl": float(trapezoid(results["dq_comb"] / DEG2RAD, theta_rad)),
        "q_wall_j_per_cyl": float(trapezoid(results["dq_wall"] / DEG2RAD, theta_rad)),
        "temperature_clipped": bool(num_flags[0]["temperature_clipped"]),
    }

    return FullCycleResult(
        theta_deg=theta_deg,
        volume_m3=volume,
        pressure_pa=results["pressure"],
        temperature_k=results["temp"],
        mass_kg=results["mass"],
        p_intake_pa=results["p_intake"],
        t_intake_k=results["t_intake"],
        p_exhaust_pa=results["p_exhaust"],
        t_exhaust_k=results["t_exhaust"],
        mdot_intake_kg_s=results["mdot_in"],
        mdot_exhaust_kg_s=results["mdot_ex"],
        intake_lift_frac=results["lift_i"],
        exhaust_lift_frac=results["lift_e"],
        egr_intake_frac=results["f_intake"],
        egr_exhaust_frac=results["f_exhaust"],
        egr_cylinder_frac=results["f_cyl"],
        dq_comb_j_per_deg=results["dq_comb"],
        dq_wall_j_per_deg=results["dq_wall"],
        dq_head_j_per_deg=results["dq_head"],
        dq_piston_j_per_deg=results["dq_piston"],
        dq_liner_j_per_deg=results["dq_liner"],
        dm_fuel_main_mg_per_deg=results["dm_fuel_main_mg_per_deg"],
        torque_indicated_nm_per_cyl=results["torque"],
        metrics=metrics,
    )
