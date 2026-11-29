"""PBR (Physically Based Rendering) Texture and Material Synthesizer.

Generates photorealistic PBR texture maps (BaseColor, Tangent Normal,
Metallic/Roughness, and Ambient Occlusion) using procedural noise and
procedural surface generation for real-world material classes.
"""
from __future__ import annotations

import io
import math
import numpy as np
from PIL import Image, ImageDraw, ImageFilter


class PBRTextureGenerator:
    """Generates procedural PBR texture maps for physical materials."""

    @staticmethod
    def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
        clean = hex_str.lstrip("#")
        if len(clean) == 3:
            clean = "".join(c * 2 for c in clean)
        try:
            return (int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))
        except Exception:
            return (128, 128, 128)

    @classmethod
    def create_brushed_metal_textures(
        cls,
        base_color_hex: str = "#8892b0",
        size: int = 256,
    ) -> dict[str, Image.Image]:
        """Generate high-fidelity brushed metal PBR textures."""
        r, g, b = cls._hex_to_rgb(base_color_hex)
        base_arr = np.zeros((size, size, 3), dtype=np.uint8)
        base_arr[:, :] = [r, g, b]

        # Horizontal brushed striations
        noise = np.random.normal(0, 12, (size, size)).astype(np.float32)
        # Apply 1D directional blur across X axis
        noise = np.convolve(noise.mean(axis=0), np.ones(11)/11, mode='same')
        noise_2d = np.tile(noise, (size, 1))

        shaded = np.clip(base_arr.astype(np.float32) + noise_2d[:, :, None], 0, 255).astype(np.uint8)
        base_img = Image.fromarray(shaded, mode="RGB")

        # Tangent Normal map with micro-streaks
        norm_arr = np.full((size, size, 3), [128, 128, 255], dtype=np.uint8)
        # Micro deviations in X channel for horizontal brushing
        norm_arr[:, :, 0] = np.clip(128 + (noise_2d * 1.5), 64, 192).astype(np.uint8)
        norm_img = Image.fromarray(norm_arr, mode="RGB")

        # Roughness / Metallic (Roughness in G, Metallic in B, AO in R)
        mr_arr = np.zeros((size, size, 3), dtype=np.uint8)
        mr_arr[:, :, 0] = 255  # AO
        mr_arr[:, :, 1] = np.clip(70 + (noise_2d * 0.8), 45, 95).astype(np.uint8)  # Roughness ~0.28
        mr_arr[:, :, 2] = 240  # Metallic ~0.94
        mr_img = Image.fromarray(mr_arr, mode="RGB")

        return {"baseColor": base_img, "normal": norm_img, "metallicRoughness": mr_img}

    @classmethod
    def create_rubber_tread_textures(
        cls,
        base_color_hex: str = "#181818",
        size: int = 256,
    ) -> dict[str, Image.Image]:
        """Generate rubber tire tread with grip micro-stipple and grooves."""
        r, g, b = cls._hex_to_rgb(base_color_hex)
        base_img = Image.new("RGB", (size, size), color=(r, g, b))
        draw = ImageDraw.Draw(base_img)

        # Draw directional chevron/grooved tread pattern
        tread_pitch = 32
        for y in range(0, size, tread_pitch):
            draw.line([(0, y), (size // 2, y + 14), (size, y)], fill=(12, 12, 12), width=5)
            draw.line([(0, y + 16), (size // 2, y + 30), (size, y + 16)], fill=(22, 22, 22), width=3)

        # Micro-pebble stipple
        stipple = np.random.randint(-10, 10, (size, size, 3), dtype=np.int16)
        base_arr = np.clip(np.array(base_img, dtype=np.int16) + stipple, 0, 255).astype(np.uint8)
        base_img = Image.fromarray(base_arr, mode="RGB")

        # Normal map with groove depth and rubber texture
        norm_arr = np.full((size, size, 3), [128, 128, 255], dtype=np.uint8)
        for y in range(0, size, tread_pitch):
            for dy in range(-2, 3):
                yy = (y + dy) % size
                norm_arr[yy, :, 1] = 160 if dy < 0 else (96 if dy > 0 else 128)
        norm_img = Image.fromarray(norm_arr, mode="RGB").filter(ImageFilter.GaussianBlur(radius=1.2))

        # Roughness / Metallic (Roughness ~0.90, Metallic ~0.02)
        mr_arr = np.zeros((size, size, 3), dtype=np.uint8)
        mr_arr[:, :, 0] = 230  # AO
        mr_arr[:, :, 1] = 230  # Roughness 0.90
        mr_arr[:, :, 2] = 5    # Metallic 0.02
        mr_img = Image.fromarray(mr_arr, mode="RGB")

        return {"baseColor": base_img, "normal": norm_img, "metallicRoughness": mr_img}

    @classmethod
    def create_pcb_electronics_textures(
        cls,
        base_color_hex: str = "#0c3b1e",
        size: int = 256,
    ) -> dict[str, Image.Image]:
        """Generate electronic circuit board substrate with traces and pads."""
        r, g, b = cls._hex_to_rgb(base_color_hex)
        base_img = Image.new("RGB", (size, size), color=(r, g, b))
        draw = ImageDraw.Draw(base_img)

        # Gold ENIG traces and pads
        gold_color = (212, 175, 55)
        bright_gold = (255, 215, 0)
        trace_color = (24, 90, 48)

        # Traces
        for y in range(24, size, 32):
            draw.line([(16, y), (size - 16, y)], fill=trace_color, width=3)
            draw.line([(y, 16), (y, size - 16)], fill=trace_color, width=2)
            # Component pads
            for x in range(32, size, 48):
                draw.rectangle([(x - 6, y - 6), (x + 6, y + 6)], fill=gold_color, outline=bright_gold, width=1)
                draw.ellipse([(x - 2, y - 2), (x + 2, y + 2)], fill=(10, 10, 10))

        # Silkscreen white text / bounding lines
        draw.rectangle([(8, 8), (size - 8, size - 8)], outline=(240, 240, 240), width=1)
        draw.text((14, 12), "FRIDAY HARDWARE LAB", fill=(240, 240, 240))
        draw.text((14, size - 24), "REV 3.2 · ROHS COMPLIANT", fill=(240, 240, 240))

        # Normal map for raised copper and solder pads
        norm_arr = np.full((size, size, 3), [128, 128, 255], dtype=np.uint8)
        norm_img = Image.fromarray(norm_arr, mode="RGB")

        # Roughness / Metallic
        mr_arr = np.zeros((size, size, 3), dtype=np.uint8)
        mr_arr[:, :, 0] = 255  # AO
        mr_arr[:, :, 1] = 110  # Roughness 0.43 for solder mask
        mr_arr[:, :, 2] = 20   # Metallic
        mr_img = Image.fromarray(mr_arr, mode="RGB")

        return {"baseColor": base_img, "normal": norm_img, "metallicRoughness": mr_img}

    @classmethod
    def create_car_paint_textures(
        cls,
        base_color_hex: str = "#1e293b",
        size: int = 256,
    ) -> dict[str, Image.Image]:
        """Generate metallic automotive clearcoat paint with subtle flake."""
        r, g, b = cls._hex_to_rgb(base_color_hex)
        base_arr = np.zeros((size, size, 3), dtype=np.uint8)
        base_arr[:, :] = [r, g, b]

        # Subtle metallic flake noise
        flake = np.random.normal(0, 4, (size, size, 3)).astype(np.float32)
        shaded = np.clip(base_arr.astype(np.float32) + flake, 0, 255).astype(np.uint8)
        base_img = Image.fromarray(shaded, mode="RGB")

        # Smooth clearcoat normal
        norm_arr = np.full((size, size, 3), [128, 128, 255], dtype=np.uint8)
        norm_img = Image.fromarray(norm_arr, mode="RGB")

        # Low roughness for deep gloss, high metallic
        mr_arr = np.zeros((size, size, 3), dtype=np.uint8)
        mr_arr[:, :, 0] = 255  # AO
        mr_arr[:, :, 1] = 50   # Roughness ~0.20 (deep gloss clearcoat)
        mr_arr[:, :, 2] = 210  # Metallic ~0.82
        mr_img = Image.fromarray(mr_arr, mode="RGB")

        return {"baseColor": base_img, "normal": norm_img, "metallicRoughness": mr_img}

    @classmethod
    def create_material_textures(
        cls,
        material_type: str,
        base_color_hex: str = "#8892b0",
        size: int = 256,
    ) -> dict[str, Image.Image]:
        """Route to appropriate physical material generator."""
        mat = (material_type or "").lower()
        if "rubber" in mat or "tire" in mat:
            return cls.create_rubber_tread_textures(base_color_hex, size=size)
        if "circuit" in mat or "pcb" in mat:
            return cls.create_pcb_electronics_textures(base_color_hex, size=size)
        if "car" in mat or "paint" in mat or "automotive" in mat:
            return cls.create_car_paint_textures(base_color_hex, size=size)
        # Default high-fidelity brushed / machined metal or polymer
        return cls.create_brushed_metal_textures(base_color_hex, size=size)

