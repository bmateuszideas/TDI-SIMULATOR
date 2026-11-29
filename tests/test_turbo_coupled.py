import unittest

from virtual_tdi.coupled import simulate_coupled_turbo
from virtual_tdi.full_cycle import BoundaryConditions, FullCycleConfig
from virtual_tdi.models import CombustionConfig, EngineGeometry, Fuel, InjectionSchedule, SimulationConfig
from virtual_tdi.turbo import TurboConfig


class TestTurboCoupled(unittest.TestCase):
    def test_runs(self):
        geom = EngineGeometry(
            bore_m=79.5e-3,
            stroke_m=95.5e-3,
            rod_length_m=144e-3,
            crank_radius_m=95.5e-3 / 2.0,
            offset_m=0.5e-3,
            bowl_volume_m3=17.5e-6,
            head_recess_m3=4.5e-6,
            gasket_thickness_m=1.53e-3,
            piston_protrusion_m=0.8e-3,
            compression_ratio=19.5,
            cylinders=4,
        )
        fuel = Fuel.diesel()
        schedule = InjectionSchedule(
            soi_pilot_deg=-12.0,
            soi_main_deg=-6.0,
            pilot_fraction=0.12,
            duration_pilot_deg=8.0,
            duration_main_deg=25.0,
        )
        cfg = FullCycleConfig(
            rpm=1500.0,
            step_deg=2.0,
            cycles=1,
            boundaries=BoundaryConditions(
                intake_pressure_pa=1.0e5, intake_temp_k=300.0, exhaust_pressure_pa=1.15e5, exhaust_temp_k=800.0
            ),
            fuel_mg_per_cycle_per_cyl=15.0,
            models=SimulationConfig(
                rpm=1500.0,
                step_deg=2.0,
                fuel_mg_per_cycle_per_cyl=15.0,
                combustion=CombustionConfig(hrr_model="wiebe"),
                thermo_backend="simple",
                flow_backend="simple",
                strict_backends=False,
            ),
        )
        turbo_cfg = TurboConfig(p_amb_pa=1.0e5, t_amb_k=300.0, pr_max=2.0)
        res = simulate_coupled_turbo(geom, fuel, schedule, cfg, turbo_cfg, iterations=2)
        self.assertGreater(res.result.metrics["peak_pressure_pa"], 1.0e5)
        self.assertTrue(len(res.history) >= 1)
        # N-03 regression: full cycle must expose exhaust enthalpy power and
        # the coupled result must use it (turbine power > 0, PR >= 1).
        self.assertGreater(res.result.metrics["exhaust_power_kw_est"], 0.0)
        for h in res.history:
            self.assertGreater(h["power_exhaust_w"], 0.0)
            self.assertGreaterEqual(h["pr_comp"], 1.0)

    def test_fuel_dose_is_forwarded(self):
        # Issue #26 B1 regression: simulate_coupled_turbo used to drop
        # fuel_mg_per_cycle_per_cyl and silently simulate with the 20 mg
        # default. Different commanded doses must give different results.
        geom = EngineGeometry(
            bore_m=79.5e-3,
            stroke_m=95.5e-3,
            rod_length_m=144e-3,
            crank_radius_m=95.5e-3 / 2.0,
            offset_m=0.5e-3,
            bowl_volume_m3=17.5e-6,
            head_recess_m3=4.5e-6,
            gasket_thickness_m=1.53e-3,
            piston_protrusion_m=0.8e-3,
            compression_ratio=19.5,
            cylinders=4,
        )
        fuel = Fuel.diesel()
        schedule = InjectionSchedule(
            soi_pilot_deg=-12.0,
            soi_main_deg=-6.0,
            pilot_fraction=0.12,
            duration_pilot_deg=8.0,
            duration_main_deg=25.0,
        )
        turbo_cfg = TurboConfig(p_amb_pa=1.0e5, t_amb_k=300.0, pr_max=2.0)

        def run(fuel_mg: float) -> dict:
            cfg = FullCycleConfig(
                rpm=1500.0,
                step_deg=2.0,
                cycles=1,
                boundaries=BoundaryConditions(1.0e5, 300.0, 1.15e5, 800.0),
                fuel_mg_per_cycle_per_cyl=fuel_mg,
                models=SimulationConfig(
                    rpm=1500.0,
                    step_deg=2.0,
                    fuel_mg_per_cycle_per_cyl=fuel_mg,
                    combustion=CombustionConfig(hrr_model="wiebe"),
                    thermo_backend="simple",
                    flow_backend="simple",
                    strict_backends=False,
                ),
            )
            return simulate_coupled_turbo(geom, fuel, schedule, cfg, turbo_cfg, iterations=1).result.metrics

        low = run(5.0)
        high = run(45.0)
        self.assertGreater(high["brake_power_kw_est"], low["brake_power_kw_est"] + 5.0)
        self.assertGreater(high["peak_pressure_pa"], low["peak_pressure_pa"] * 1.5)


if __name__ == "__main__":
    unittest.main()
