"""Unit tests for Physical Simulation, Kirchhoff Solver, Thermal Heat-Map, and Failure Analysis."""
import unittest
from unittest.mock import MagicMock, patch

from app.agent import FridayAgent, _CORE_TOOLS
from app.predictive_engine import simulate_circuit_physics
from app.web_bridge import WebPlayerBridge


class CircuitSimulationTests(unittest.TestCase):
    def test_simulate_circuit_nominal_conditions(self) -> None:
        """Test physical calculations at nominal 7.4V battery input."""
        res = simulate_circuit_physics(input_voltage_v=7.4, ambient_temp_c=25.0)
        self.assertIn("voltage_map", res)
        self.assertIn("current_map", res)
        self.assertIn("power_map", res)
        self.assertIn("thermal_map", res)
        self.assertIn("failure_status", res)
        self.assertIn("total_power_draw_w", res)
        self.assertIn("max_temperature_c", res)
        self.assertIn("system_risk_score", res)

        self.assertGreater(res["total_power_draw_w"], 0.0)
        self.assertGreaterEqual(res["max_temperature_c"], 25.0)
        self.assertLessEqual(res["system_risk_score"], 1.0)
        self.assertIn(res["status"], {"ok", "warning", "critical", "critical_failure"})

    def test_simulate_circuit_overvoltage_failure(self) -> None:
        """Test severe overvoltage causing electrical and thermal failure."""
        custom_components = [
            {
                "id": "fragile_mcu",
                "name": "Fragile 3V3 MCU",
                "type": "microcontroller",
                "resistance_ohms": 20.0,
                "max_voltage_v": 3.6,
                "max_temp_c": 60.0,
                "thermal_resistance_c_per_w": 50.0,
                "branch": "branch_1",
            }
        ]
        # 18V directly applied across 20-ohm component -> 0.9A -> 16.2W -> 18V >> 3.6V (FAILED)
        res = simulate_circuit_physics(input_voltage_v=18.0, components=custom_components)
        self.assertEqual(res["failure_status"]["fragile_mcu"], "FAILED")
        self.assertEqual(res["status"], "critical_failure")
        self.assertGreaterEqual(res["system_risk_score"], 0.8)
        self.assertTrue(len(res["failed_components"]) > 0)
        self.assertIn("exceeds", res["failure_reasons"]["fragile_mcu"])

    def test_simulate_circuit_thermal_runaway(self) -> None:
        """Test component overheating past thermal threshold."""
        custom_components = [
            {
                "id": "power_resistor",
                "name": "Power Resistor",
                "type": "resistor",
                "resistance_ohms": 10.0,
                "max_voltage_v": 50.0,
                "max_temp_c": 70.0,
                "thermal_resistance_c_per_w": 100.0,
                "branch": "branch_1",
            }
        ]
        # 12V -> 1.2A -> 14.4W -> 14.4W * 100C/W = 1440C rise >> 70C (FAILED)
        res = simulate_circuit_physics(input_voltage_v=12.0, components=custom_components)
        self.assertEqual(res["failure_status"]["power_resistor"], "FAILED")
        self.assertGreater(res["thermal_map"]["power_resistor"], 70.0)

    def test_core_tools_contain_simulate_circuit_dynamics(self) -> None:
        """Verify simulate_circuit_dynamics tool is present in Friday core tools."""
        names = [tool["name"] for tool in _CORE_TOOLS]
        self.assertIn("simulate_circuit_dynamics", names)

    def test_agent_dispatch_simulate_circuit_dynamics(self) -> None:
        """Verify Friday agent dispatches circuit simulation and generates voice alerts."""
        bridge = MagicMock(spec=WebPlayerBridge)
        with patch("app.agent._api_key", return_value="fake-key-for-test"):
            with patch("google.genai.Client"):
                agent = FridayAgent(bridge=bridge)
                # Nominal simulation dispatch
                output = agent._dispatch("simulate_circuit_dynamics", {"input_voltage": 7.4})
                self.assertIn("[SIMULATION_RESULT:", output)
                bridge._emit.assert_called_with("circuit_simulation", unittest.mock.ANY)

                # Overload dispatch with severe voltage
                output_overload = agent._dispatch("simulate_circuit_dynamics", {"input_voltage": 48.0})
                self.assertIn("[SIMULATION_RESULT:", output_overload)
                self.assertTrue("critical alert" in output_overload.lower() or "warning" in output_overload.lower() or "failed" in output_overload.lower())


if __name__ == "__main__":
    unittest.main()

