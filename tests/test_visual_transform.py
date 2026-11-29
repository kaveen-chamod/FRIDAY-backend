"""Unit tests for Visual Transform tag parsing, tool dispatch, and live voice integration."""
import unittest
from unittest.mock import MagicMock, AsyncMock, patch

from app.agent import parse_visual_transform_tag, _CORE_TOOLS, FridayAgent
from app.web_bridge import WebPlayerBridge


class VisualTransformTests(unittest.TestCase):
    def test_parse_visual_transform_tag_standard(self) -> None:
        text = "Rotating the schematic now, Sir. [TRANSFORM_VISUAL: rotate_y=90 | zoom=1.5]"
        payload, clean = parse_visual_transform_tag(text)
        self.assertIsNotNone(payload)
        self.assertEqual(payload.get("rotate_y"), 90.0)
        self.assertEqual(payload.get("zoom"), 1.5)
        self.assertEqual(clean, "Rotating the schematic now, Sir.")

    def test_parse_visual_transform_tag_multiple_params(self) -> None:
        text = "[TRANSFORM_VISUAL: rotate_y=-180; rotate_x=45, wireframe=true | explode=true]"
        payload, clean = parse_visual_transform_tag(text)
        self.assertIsNotNone(payload)
        self.assertEqual(payload.get("rotate_y"), -180.0)
        self.assertEqual(payload.get("rotate_x"), 45.0)
        self.assertTrue(payload.get("wireframe"))
        self.assertTrue(payload.get("explode"))
        self.assertEqual(clean, "")

    def test_parse_visual_transform_tag_reset(self) -> None:
        text = "Resetting view to default perspective. [TRANSFORM_VISUAL: reset=true]"
        payload, clean = parse_visual_transform_tag(text)
        self.assertIsNotNone(payload)
        self.assertTrue(payload.get("reset"))
        self.assertEqual(clean, "Resetting view to default perspective.")

    def test_parse_visual_transform_tag_none_when_no_tag(self) -> None:
        text = "No visual transform here, just normal conversation."
        payload, clean = parse_visual_transform_tag(text)
        self.assertIsNone(payload)
        self.assertEqual(clean, text)

    def test_core_tools_contain_transform_visual(self) -> None:
        names = [tool["name"] for tool in _CORE_TOOLS]
        self.assertIn("transform_visual", names)

    def test_dispatch_transform_visual(self) -> None:
        bridge = MagicMock(spec=WebPlayerBridge)
        with patch("app.agent._api_key", return_value="fake-key-for-test"):
            with patch("google.genai.Client"):
                agent = FridayAgent(bridge=bridge)
                result = agent._dispatch("transform_visual", {"rotate_y": 90, "zoom": 1.2})
                self.assertIn("[TRANSFORM_VISUAL:", result)
                self.assertIn("rotate_y=90", result)
                bridge._emit.assert_called_with("visual_transform", {"rotate_y": 90, "zoom": 1.2})


if __name__ == "__main__":
    unittest.main()

