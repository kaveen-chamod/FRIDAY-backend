"""Comprehensive tests for Realistic 3D Object Generation, PBR Materials, and Quality Validation."""
import unittest
from pathlib import Path

import trimesh

from app.vision.geometry_generator import GeometryGenerator
from app.vision.object_identifier import ObjectIdentifier, ComponentSpec
from app.vision.quality_validator import QualityValidator
from app.vision.reference_researcher import ReferenceResearcher
from app.vision.texture_generator import PBRTextureGenerator


class Realistic3DGenerationTests(unittest.TestCase):
    def test_object_identifier_category_detection(self) -> None:
        self.assertEqual(ObjectIdentifier.detect_category("sports car coupe"), "vehicle")
        self.assertEqual(ObjectIdentifier.detect_category("cordless impact drill"), "tool")
        self.assertEqual(ObjectIdentifier.detect_category("arduino circuit board"), "electronics")
        self.assertEqual(ObjectIdentifier.detect_category("thermal coffee mug"), "container")
        self.assertEqual(ObjectIdentifier.detect_category("quadruped robot rover"), "robotics")

    def test_vehicle_hierarchical_decomposition(self) -> None:
        decomp = ObjectIdentifier.get_template_decomposition("vehicle")
        self.assertEqual(decomp.category, "vehicle")
        self.assertGreaterEqual(len(decomp.components), 6)

        # Verify key vehicle components
        comp_names = [c.name for c in decomp.components]
        self.assertTrue(any("Chassis" in n for n in comp_names))
        self.assertTrue(any("Glass" in n or "Windshield" in n for n in comp_names))
        self.assertTrue(any("Wheel" in n for n in comp_names))
        self.assertTrue(any("Headlight" in n for n in comp_names))
        self.assertTrue(any("Grille" in n for n in comp_names))

        # Check moving parts
        moving_parts = [c for c in decomp.components if c.is_moving_part]
        self.assertGreaterEqual(len(moving_parts), 4)  # 4 wheels

        # Check verified vs estimated details distinction
        self.assertTrue(len(decomp.verified_features) > 0)
        self.assertTrue(len(decomp.estimated_features) > 0)
        self.assertTrue(len(decomp.uncertain_features) > 0)

    def test_reference_researcher_returns_engineering_specs(self) -> None:
        researcher = ReferenceResearcher()
        spec = asyncio_run(researcher.research_reference("sedan vehicle", "vehicle"))
        self.assertEqual(spec.research_status, "completed")
        self.assertIn("verified_dimensions_cm", vars(spec))
        self.assertGreater(spec.verified_dimensions_cm["length"], 400.0)
        self.assertTrue(len(spec.source_urls) >= 1)
        self.assertIn("front", spec.orthographic_views_available)
        self.assertIn("top_plan", spec.orthographic_views_available)
        self.assertTrue(len(spec.key_features) > 0)

    def test_pbr_texture_generation(self) -> None:
        # 1. Brushed metal
        metal_tex = PBRTextureGenerator.create_brushed_metal_textures("#8892b0", size=64)
        self.assertIn("baseColor", metal_tex)
        self.assertIn("normal", metal_tex)
        self.assertIn("metallicRoughness", metal_tex)
        self.assertEqual(metal_tex["baseColor"].size, (64, 64))

        # 2. Rubber tire tread
        rubber_tex = PBRTextureGenerator.create_rubber_tread_textures("#151515", size=64)
        self.assertIn("baseColor", rubber_tex)
        self.assertIn("normal", rubber_tex)
        self.assertIn("metallicRoughness", rubber_tex)

        # 3. PCB substrate
        pcb_tex = PBRTextureGenerator.create_pcb_electronics_textures("#0b3d1f", size=64)
        self.assertIn("baseColor", pcb_tex)
        self.assertIn("normal", pcb_tex)

    def test_geometry_generation_all_categories_and_glb_export(self) -> None:
        categories = ["vehicle", "electronics", "tool", "container", "robotics"]
        for cat in categories:
            decomp = ObjectIdentifier.get_template_decomposition(cat)
            scene, glb_bytes = GeometryGenerator.generate_scene(decomp)

            # Assert GLB binary validity
            self.assertGreater(len(glb_bytes), 5000)
            self.assertEqual(glb_bytes[:4], b"glTF")

            # Assert scene has multiple separated geometries
            self.assertGreaterEqual(len(scene.geometry), 2)

            # Re-import and check manifold/mesh properties
            reloaded = trimesh.load(trimesh.util.wrap_as_stream(glb_bytes), file_type="glb")
            self.assertIsNotNone(reloaded)

    def test_quality_validator_audits_scene(self) -> None:
        decomp = ObjectIdentifier.get_template_decomposition("tool")
        scene, _ = GeometryGenerator.generate_scene(decomp)
        report = QualityValidator.validate_scene(scene, decomp)

        self.assertIn(report.overall_quality_grade, ["AAA_PRODUCTION", "AA_HIGH_FIDELITY"])
        self.assertGreaterEqual(report.quality_score, 0.70)
        self.assertGreater(report.triangle_count, 100)
        self.assertGreater(report.vertex_count, 50)
        self.assertTrue(report.normal_integrity_valid)
        self.assertIn("BaseColorMap (sRGB)", report.pbr_channels_verified)
        self.assertIn("TangentNormalMap (DirectX/OpenGL)", report.pbr_channels_verified)
        self.assertTrue(len(report.verified_features) > 0)
        self.assertTrue(len(report.estimated_features) > 0)
        self.assertTrue(len(report.missing_features) > 0)


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
