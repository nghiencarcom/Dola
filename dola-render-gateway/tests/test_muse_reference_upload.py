import asyncio
import inspect
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from PIL import Image

import media
import server


def _create_noisy_png(path: Path, size: tuple[int, int]) -> None:
    width, height = size
    raw = random.Random(42).randbytes(width * height * 3)
    image = Image.frombytes("RGB", (width, height), raw)
    image.save(path, format="PNG")


class MuseReferenceCompressionTests(unittest.TestCase):
    def test_compresses_medium_and_large_pngs_within_muse_limits(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            medium_png = tmp / "medium-scene.png"
            large_png = tmp / "large-portrait.png"
            _create_noisy_png(medium_png, (700, 500))
            _create_noisy_png(large_png, (2400, 1400))

            self.assertLess(medium_png.stat().st_size, 1_500_000)
            self.assertGreater(large_png.stat().st_size, 1_500_000)

            upload_root, upload_paths = media.optimize_muse_reference_images(
                [str(medium_png), str(large_png)]
            )
            try:
                self.assertIsNotNone(upload_root)
                self.assertEqual(len(upload_paths), 2)
                for item in upload_paths:
                    out_path = Path(item)
                    self.assertTrue(out_path.is_file())
                    self.assertEqual(out_path.suffix.lower(), ".jpg")
                    self.assertLessEqual(
                        out_path.stat().st_size,
                        media.MUSE_REFERENCE_UPLOAD_MAX_BYTES,
                    )
                    with Image.open(out_path) as out_img:
                        self.assertEqual(out_img.mode, "RGB")
                        self.assertLessEqual(
                            max(out_img.size),
                            media.MUSE_REFERENCE_UPLOAD_MAX_EDGE,
                        )
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)

    def test_multi_image_muse_batch_scales_edge_and_enforces_batch_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            inputs = []
            for idx in range(5):
                png = tmp / f"ref-{idx + 1}.png"
                _create_noisy_png(png, (2000, 1600))
                inputs.append(str(png))

            upload_root, upload_paths = media.optimize_muse_reference_images(inputs)
            try:
                self.assertIsNotNone(upload_root)
                self.assertEqual(len(upload_paths), 5)
                total_bytes = 0
                for item in upload_paths:
                    out_path = Path(item)
                    size = out_path.stat().st_size
                    total_bytes += size
                    self.assertLessEqual(size, media.MUSE_REFERENCE_UPLOAD_MAX_BYTES)
                    with Image.open(out_path) as out_img:
                        self.assertLessEqual(
                            max(out_img.size),
                            media.MUSE_REFERENCE_MULTI_MAX_EDGE,
                        )
                self.assertLessEqual(total_bytes, media.MUSE_REFERENCE_BATCH_MAX_BYTES)
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)

    def test_compact_webp_becomes_jpeg_98_and_compact_jpeg_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            webp_path = tmp / "already-compressed.webp"
            jpg_path = tmp / "already-compressed.jpg"
            Image.new("RGB", (1024, 576), (35, 95, 160)).save(
                webp_path, format="WEBP", quality=78
            )
            Image.new("RGB", (960, 1280), (140, 80, 60)).save(
                jpg_path, format="JPEG", quality=80
            )

            upload_root, upload_paths = media.optimize_muse_reference_images(
                [str(webp_path), str(jpg_path)]
            )
            self.assertIsNotNone(upload_root)
            self.addCleanup(shutil.rmtree, upload_root, ignore_errors=True)
            self.assertEqual(upload_paths[1], str(jpg_path))
            self.assertEqual(Path(upload_paths[0]).suffix, ".jpg")
            expected = tmp / "expected.jpg"
            Image.new("RGB", (16, 16)).save(expected, format="JPEG", quality=98)
            with Image.open(upload_paths[0]) as converted, Image.open(expected) as reference:
                self.assertEqual(converted.format, "JPEG")
                self.assertEqual(converted.quantization, reference.quantization)

    def test_rgba_png_and_exif_rotated_jpeg_are_normalized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            rgba_png = tmp / "alpha-char.png"
            Image.new("RGBA", (800, 800), (20, 120, 200, 128)).save(rgba_png, format="PNG")

            rotated_jpg = tmp / "rotated.jpg"
            img = Image.new("RGB", (800, 600), (180, 90, 40))
            exif = img.getexif()
            exif[0x0112] = 6  # Rotate 90 degrees CW -> upright size becomes 600x800
            img.save(rotated_jpg, format="JPEG", quality=85, exif=exif.tobytes())

            upload_root, upload_paths = media.optimize_muse_reference_images(
                [str(rgba_png), str(rotated_jpg)]
            )
            try:
                self.assertIsNotNone(upload_root)
                self.assertEqual(len(upload_paths), 2)
                with Image.open(upload_paths[0]) as rgba_out:
                    self.assertEqual(rgba_out.mode, "RGB")
                with Image.open(upload_paths[1]) as rot_out:
                    self.assertEqual(rot_out.size, (600, 800))
                    self.assertEqual(rot_out.getexif().get(0x0112, 1), 1)
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)

    def test_server_run_muse_batch_offloads_optimize_to_thread(self):
        source = inspect.getsource(server._run_muse_batch)
        self.assertIn("asyncio.to_thread", source)
        self.assertIn("optimize_muse_reference_images", source)
