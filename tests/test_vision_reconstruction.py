"""Unit tests for the 3D Reconstruction and Vision Subsystem."""
import base64
import unittest
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from app.main import app
from app.vision.reconstruction_manager import (
    Cloud3DAdapter,
    ReconstructionManager,
    get_reconstruction_manager,
)


class VisionReconstructionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # 1x1 transparent PNG in base64
        self.sample_png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff"
            b"?\x00\x05\xfe\x02\xfe\r\xef\x8c\x83\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        self.sample_b64 = f"data:image/png;base64,{base64.b64encode(self.sample_png_bytes).decode('ascii')}"
        self.client = TestClient(app)
        self.api_token = "my-super-secret-friday-token-1234567890"

    def test_parse_base64_image_success(self) -> None:
        data, mime = ReconstructionManager.parse_base64_image(self.sample_b64)
        self.assertEqual(mime, "image/png")
        self.assertEqual(data, self.sample_png_bytes)

    def test_parse_base64_image_rejects_empty_or_invalid(self) -> None:
        with self.assertRaises(ValueError):
            ReconstructionManager.parse_base64_image("")
        with self.assertRaises(ValueError):
            ReconstructionManager.parse_base64_image("not-valid-base64-???")
        with self.assertRaises(ValueError):
            ReconstructionManager.parse_base64_image("data:image/png;base64,AAAA")

    async def test_reconstruct_3d_pipeline(self) -> None:
        manager = ReconstructionManager(client=None)
        result = await manager.reconstruct_3d([self.sample_b64])
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["reconstruction_id"].startswith("rec_"))
        self.assertIn("model_url", result)
        self.assertTrue(len(result["detected_components"]) > 0)
        self.assertEqual(result["image_count"], 1)
        # Phase 3 assertions: OCR, relative locations, datasheet requirements
        comp = result["detected_components"][0]
        self.assertIn("markings_ocr", comp)
        self.assertIn("relative_location", comp)
        self.assertIn("requires_datasheet", comp)
        self.assertIsInstance(comp["requires_datasheet"], bool)

    async def test_reconstruct_3d_rejects_empty_images(self) -> None:
        manager = ReconstructionManager(client=None)
        with self.assertRaises(ValueError):
            await manager.reconstruct_3d([])

    async def test_reconstruct_3d_rejects_too_many_images(self) -> None:
        manager = ReconstructionManager(client=None)
        with self.assertRaises(ValueError):
            await manager.reconstruct_3d([self.sample_b64] * 17)

    def test_api_reconstruct_requires_token(self) -> None:
        response = self.client.post(
            "/api/vision/reconstruct-3d",
            json={"images": [self.sample_b64]},
        )
        self.assertEqual(response.status_code, 401)

    def test_api_reconstruct_success(self) -> None:
        response = self.client.post(
            "/api/vision/reconstruct-3d",
            headers={"Authorization": f"Bearer {self.api_token}"},
            json={"images": [self.sample_b64], "object_type": "circuit_board"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("model_url", data)
        self.assertIn("detected_components", data)
        self.assertTrue(len(data["detected_components"]) > 0)
        comp = data["detected_components"][0]
        self.assertIn("markings_ocr", comp)
        self.assertIn("relative_location", comp)
        self.assertIn("requires_datasheet", comp)
        self.assertIsInstance(comp["requires_datasheet"], bool)

    async def test_reconstruct_3d_universal_object_intelligence_schema(self) -> None:
        """Test Path B: Universal Object Intelligence schema and voice synthesis summary."""
        manager = ReconstructionManager(client=None)
        result = await manager.reconstruct_3d([self.sample_b64], object_type="universal")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["workflow_path"], "universal_object")
        self.assertFalse(result["is_circuit"])
        self.assertIn("model_url", result)

        # 1. Object Identity
        self.assertIn("object_identity", result)
        self.assertEqual(result["object_identity"]["name"], "Tactical Ceramic Mug")
        self.assertEqual(result["object_identity"]["type"], "Drinkware")

        # 2. Visual Analysis
        self.assertIn("visual_analysis", result)
        self.assertIn("shape", result["visual_analysis"])
        self.assertIn("color", result["visual_analysis"])

        # 3. Material Analysis
        self.assertIn("material_analysis", result)
        self.assertEqual(result["material_analysis"]["predicted_material"], "Ceramic")
        self.assertGreaterEqual(result["material_analysis"]["confidence"], 0.70)

        # 4. Dimensions
        self.assertIn("dimensions", result)
        self.assertIn("estimated_length_cm", result["dimensions"])
        self.assertIn("estimated_width_cm", result["dimensions"])
        self.assertIn("estimated_height_cm", result["dimensions"])

        # 5. Condition
        self.assertIn("condition", result)
        self.assertIn("status", result["condition"])
        self.assertIsInstance(result["condition"]["defects"], list)

        # 6. Function & Usage
        self.assertIn("function_and_usage", result)
        self.assertIn("primary_use", result["function_and_usage"])
        self.assertIsInstance(result["function_and_usage"]["step_by_step_guide"], list)

        # 7. Safety & Maintenance
        self.assertIn("safety_and_maintenance", result)
        self.assertIn("hazards", result["safety_and_maintenance"])
        self.assertIn("care_instructions", result["safety_and_maintenance"])

        # 8. Verification Status
        self.assertIn("verification_status", result)
        self.assertIn(result["verification_status"]["material"], {"Verified", "AI Estimated"})

        # 9. Audible Voice Narration
        self.assertIn("voice_narration", result)
        self.assertTrue(result["voice_narration"].startswith("Sir, I have analyzed the object."))

    def test_api_reconstruct_universal_object(self) -> None:
        """Test API endpoint POST /api/vision/reconstruct-3d with universal object."""
        response = self.client.post(
            "/api/vision/reconstruct-3d",
            headers={"Authorization": f"Bearer {self.api_token}"},
            json={"images": [self.sample_b64], "object_type": "cup"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["workflow_path"], "universal_object")
        self.assertFalse(data["is_circuit"])
        self.assertIn("object_identity", data)
        self.assertIn("material_analysis", data)
        self.assertIn("voice_narration", data)

    def test_api_get_model_file(self) -> None:
        # Existing asset
        response = self.client.get("/api/vision/models/apollo-11-module.glb")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "model/gltf-binary")

        # Non-existent asset
        response = self.client.get("/api/vision/models/non-existent.glb")
        self.assertEqual(response.status_code, 404)

        # Unsafe / invalid filename
        response = self.client.get("/api/vision/models/malicious_payload.exe")
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()

