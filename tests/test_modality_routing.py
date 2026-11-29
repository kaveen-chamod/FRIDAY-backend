"""Tests for Phase 6: Context-Aware Modality Routing (Web HUD vs. Headless Satellite)."""
from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.agent import FridayAgent, strip_visual_tags, parse_visual_transform_tag
from core.vocal_behavior import (
    VocalBehaviorEngine,
    VoiceOnlyDiagnosticPlan,
    synthesize_voice_only_diagnostic_report,
)


class ModalityRoutingUnitTests(unittest.TestCase):
    def setUp(self):
        self.agent = object.__new__(FridayAgent)
        self.agent.bridge = Mock()
        self.agent._speaker_signing_secret = b"test-secret-32-bytes-long-padding!"
        self.agent._registry_lock = Mock()
        self.agent.vocal_behavior = VocalBehaviorEngine()
        self.agent.succession = Mock()
        self.agent._verified_speaker = Mock(return_value={"role": "MASTER", "enrolled_role": "MASTER", "profile_id": "master"})

    def test_strip_visual_tags_removes_all_hud_and_transform_tags(self):
        raw = "Inspecting board now. [SHOW_VISUAL: circuit] [TRANSFORM_VISUAL: rotate_y=90] [SIMULATION_RESULT: status=ok]"
        cleaned = strip_visual_tags(raw)
        self.assertNotIn("[SHOW_VISUAL", cleaned)
        self.assertNotIn("[TRANSFORM_VISUAL", cleaned)
        self.assertNotIn("[SIMULATION_RESULT", cleaned)
        self.assertEqual(cleaned, "Inspecting board now.")

    def test_strip_visual_tags_converts_screen_phrases(self):
        raw = "I have displayed the visual on your HUD so look at your screen now."
        cleaned = strip_visual_tags(raw)
        self.assertNotIn("on your HUD", cleaned)
        self.assertNotIn("look at your screen", cleaned)
        self.assertIn("voice telemetry", cleaned)

    def test_vocal_behavior_nominal_circuit_spoken_report(self):
        nominal_data = {
            "status": "ok",
            "input_voltage_v": 5.0,
            "total_power_draw_w": 0.45,
            "max_temperature_c": 34.2,
            "system_risk_score": 0.12,
            "failed_components": [],
            "critical_components": [],
        }
        report = synthesize_voice_only_diagnostic_report("simulate_circuit_dynamics", nominal_data)
        self.assertIn("simulation complete", report)
        self.assertIn("5.0 Volts", report)
        self.assertIn("0.45 Watts", report)
        self.assertIn("safe thermal limits", report)
        self.assertIn("No failures detected", report)
        self.assertNotIn("[SHOW_VISUAL", report)
        self.assertNotIn("screen", report.lower())

    def test_vocal_behavior_failure_circuit_spoken_report(self):
        failure_data = {
            "status": "critical_failure",
            "input_voltage_v": 18.0,
            "total_power_draw_w": 8.4,
            "max_temperature_c": 112.5,
            "system_risk_score": 0.95,
            "failed_components": [{"name": "LED Status", "temp_c": 112.5, "reason": "Overvoltage burnout"}],
            "critical_components": [{"name": "Resistor 220", "temp_c": 78.0}],
            "remediation_steps": ["Cut power rail immediately", "Replace blown LED diode"],
        }
        report = synthesize_voice_only_diagnostic_report("simulate_circuit_dynamics", failure_data)
        self.assertIn("critical alert", report)
        self.assertIn("18.0 Volts", report)
        self.assertIn("LED Status has failed", report)
        self.assertIn("Step-by-step diagnostic actions", report)
        self.assertIn("Step 1: Cut power rail immediately", report)
        self.assertNotIn("[SHOW_VISUAL", report)

    def test_vocal_behavior_universal_object_spoken_report(self):
        univ_data = {
            "workflow_path": "universal_object",
            "is_circuit": False,
            "object_identity": {"name": "Ceramic Coffee Mug", "type": "Drinkware"},
            "material_analysis": {"predicted_material": "Glazed Ceramic", "confidence": 0.94},
            "dimensions": {"estimated_length_cm": 8.5, "estimated_width_cm": 11.5, "estimated_height_cm": 9.8},
            "condition": {"status": "Excellent"},
            "function_and_usage": {"primary_use": "Hot liquid containment", "step_by_step_guide": ["Fill with beverage"]},
            "safety_and_maintenance": {"hazards": ["Fragile if dropped"]},
        }
        report = synthesize_voice_only_diagnostic_report("reconstruct_3d", univ_data)
        self.assertIn("Ceramic Coffee Mug", report)
        self.assertIn("Glazed Ceramic", report)
        self.assertIn("94 percent confidence", report)
        self.assertNotIn("[SHOW_VISUAL", report)
        self.assertNotIn("displayed on", report)

    def test_dispatch_core_tool_web_client_includes_visual_tags(self):
        # Web client must receive [SHOW_VISUAL] and [TRANSFORM_VISUAL] tags
        transform_res = self.agent._dispatch_core_tool(
            "transform_visual", {"rotate_y": 90, "zoom": 1.5}, client_type="web"
        )
        self.assertIn("[TRANSFORM_VISUAL: rotate_y=90 | zoom=1.5]", transform_res)
        self.assertIn("[SHOW_VISUAL: transform=active]", transform_res)

        sim_res = self.agent._dispatch_core_tool(
            "simulate_circuit_dynamics", {"input_voltage": 7.4}, client_type="web"
        )
        self.assertIn("[SHOW_VISUAL: circuit_heatmap=", sim_res)
        self.assertIn("[SIMULATION_RESULT:", sim_res)

        show_res = self.agent._dispatch_core_tool(
            "show_visual", {"target": "circuit_schematic"}, client_type="web"
        )
        self.assertIn("[SHOW_VISUAL: target=circuit_schematic]", show_res)

    def test_dispatch_core_tool_esp32_satellite_suppresses_visual_tags(self):
        # Headless Satellite client must NEVER receive visual tags and receive rich voice description instead
        transform_res = self.agent._dispatch_core_tool(
            "transform_visual", {"rotate_y": 90, "zoom": 1.5}, client_type="esp32_satellite"
        )
        self.assertNotIn("[TRANSFORM_VISUAL", transform_res)
        self.assertNotIn("[SHOW_VISUAL", transform_res)
        self.assertIn("spatial orientation adjusted", transform_res)

        # Simulation nominal at 3.3V
        sim_nominal = self.agent._dispatch_core_tool(
            "simulate_circuit_dynamics", {"input_voltage": 3.3}, client_type="esp32_satellite"
        )
        self.assertNotIn("[SHOW_VISUAL", sim_nominal)
        self.assertNotIn("[SIMULATION_RESULT", sim_nominal)
        self.assertIn("simulation complete", sim_nominal)
        self.assertIn("safe thermal limits", sim_nominal)

        # Simulation failure at 7.4V/18V
        sim_alert = self.agent._dispatch_core_tool(
            "simulate_circuit_dynamics", {"input_voltage": 18.0}, client_type="esp32_satellite"
        )
        self.assertNotIn("[SHOW_VISUAL", sim_alert)
        self.assertNotIn("[SIMULATION_RESULT", sim_alert)
        self.assertIn("critical alert", sim_alert)
        self.assertIn("Step-by-step diagnostic actions", sim_alert)

        show_res = self.agent._dispatch_core_tool(
            "show_visual", {"target": "circuit_schematic"}, client_type="esp32_satellite"
        )
        self.assertNotIn("[SHOW_VISUAL", show_res)
        self.assertIn("spoken guidance", show_res)

    def test_live_session_instruction_adapts_to_modality(self):
        class FakeLiveSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_args):
                return None

        agent = object.__new__(FridayAgent)
        agent.live_model = "test-live"
        agent._session_locks = {}
        agent._verified_speaker = Mock(return_value=None)
        agent._system_instruction = Mock(return_value="Base system prompt")
        agent._tool_declarations = Mock(return_value=[])
        connect = Mock(return_value=FakeLiveSession())
        agent.client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=connect)))

        # 1. Test satellite modality injection
        async def run_satellite():
            async with agent.live_session(client_type="esp32_satellite"):
                pass
        asyncio.run(run_satellite())
        sat_cfg = connect.call_args.kwargs["config"]
        self.assertIn("CLIENT MODALITY: HEADLESS ESP32 SATELLITE", sat_cfg.system_instruction)
        self.assertIn("NEVER emit [SHOW_VISUAL]", sat_cfg.system_instruction)

        # 2. Test web modality injection
        connect.reset_mock()
        async def run_web():
            async with agent.live_session(client_type="web"):
                pass
        asyncio.run(run_web())
        web_cfg = connect.call_args.kwargs["config"]
        self.assertIn("CLIENT MODALITY: WEB CLIENT (VISUAL HUD ACTIVE)", web_cfg.system_instruction)


class ModalityRoutingWebSocketIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_socket_routes_transform_tag_for_web_client(self):
        from app import main

        class FakeSession:
            async def receive(self):
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Adjusting [TRANSFORM_VISUAL: rotate_y=45] now, Sir."),
                        model_turn=None,
                        interrupted=False,
                        turn_complete=True,
                    ),
                    tool_call=None,
                )

        class FakeAgent:
            @asynccontextmanager
            async def live_session(self, *, speaker_token, master_passphrase, client_type="web"):
                yield FakeSession(), None

        class FakeWebSocket:
            headers = {"authorization": "Bearer test"}
            query_params = {}
            def __init__(self):
                self.app = SimpleNamespace(state=SimpleNamespace(succession=None, agent=FakeAgent()))
                self.received = iter([
                    {"type": "websocket.receive", "text": json.dumps({"client": "web", "sample_rate": 16000})}
                ])
                self.sent_json = []
                self.initial_message = True
            async def accept(self):
                pass
            async def receive(self):
                if self.initial_message:
                    self.initial_message = False
                    return next(self.received)
                await asyncio.Future()
            async def send_json(self, value):
                self.sent_json.append(value)
            async def close(self, **_kwargs):
                pass

        ws = FakeWebSocket()
        route = next(route for route in main.app.routes if route.path == "/ws/live")
        with patch("app.main._token_matches", return_value=True):
            await route.endpoint(ws)

        # Web client must have received UPDATE_VISUAL_TRANSFORM event
        transform_events = [ev for ev in ws.sent_json if ev.get("type") == "UPDATE_VISUAL_TRANSFORM"]
        self.assertTrue(len(transform_events) >= 1)
        self.assertEqual(transform_events[0]["payload"]["rotate_y"], 45.0)

    async def test_web_socket_suppresses_transform_tag_for_esp32_satellite(self):
        from app import main

        class FakeSession:
            async def receive(self):
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        input_transcription=None,
                        output_transcription=SimpleNamespace(
                            text="[SHOW_VISUAL: circuit] [TRANSFORM_VISUAL: rotate_y=45] I have displayed it on screen for you."
                        ),
                        model_turn=None,
                        interrupted=False,
                        turn_complete=True,
                    ),
                    tool_call=None,
                )

        class FakeAgent:
            @asynccontextmanager
            async def live_session(self, *, speaker_token, master_passphrase, client_type="web"):
                yield FakeSession(), None

        class FakeWebSocket:
            headers = {"authorization": "Bearer test"}
            query_params = {}
            def __init__(self):
                self.app = SimpleNamespace(state=SimpleNamespace(succession=None, agent=FakeAgent()))
                self.received = iter([
                    {"type": "websocket.receive", "text": json.dumps({"client": "esp32_satellite", "sample_rate": 16000})}
                ])
                self.sent_json = []
                self.initial_message = True
            async def accept(self):
                pass
            async def receive(self):
                if self.initial_message:
                    self.initial_message = False
                    return next(self.received)
                await asyncio.Future()
            async def send_json(self, value):
                self.sent_json.append(value)
            async def close(self, **_kwargs):
                pass

        ws = FakeWebSocket()
        route = next(route for route in main.app.routes if route.path == "/ws/live")
        with patch("app.main._token_matches", return_value=True):
            await route.endpoint(ws)

        # Satellite client MUST NOT receive UPDATE_VISUAL_TRANSFORM
        transform_events = [ev for ev in ws.sent_json if ev.get("type") == "UPDATE_VISUAL_TRANSFORM"]
        self.assertEqual(len(transform_events), 0)

        # Satellite output transcription must have tags stripped
        transcriptions = [ev for ev in ws.sent_json if ev.get("type") == "output_transcription"]
        self.assertTrue(len(transcriptions) >= 1)
        clean_text = transcriptions[0]["text"]
        self.assertNotIn("[SHOW_VISUAL", clean_text)
        self.assertNotIn("[TRANSFORM_VISUAL", clean_text)
        self.assertNotIn("on screen", clean_text)


if __name__ == "__main__":
    unittest.main()
