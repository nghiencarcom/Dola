import os
import random
import re
import shutil
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

import media
import server


def _create_noisy_png(path: Path, size: tuple[int, int]) -> None:
    width, height = size
    # Deterministic high-entropy RGB data so PNG compression exceeds 1 MB.
    raw = random.Random(42).randbytes(width * height * 3)
    image = Image.frombytes("RGB", (width, height), raw)
    image.save(path, format="PNG")


class FlowReferenceCompressionTests(unittest.TestCase):
    def test_compresses_large_png_within_bounds_and_preserves_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            first = tmp / "Scene frame.png"
            second = tmp / "Character - Ông Tư Bảnh.png"
            _create_noisy_png(first, (2200, 1400))
            _create_noisy_png(second, (1600, 2400))
            first_bytes = first.read_bytes()
            self.assertGreater(len(first_bytes), 1_000_000)

            upload_root, upload_paths = media.optimize_flow_reference_images(
                [str(first), str(second)],
                task_id="725a765fc9834c76b9cb7fc2728e37a7",
            )
            try:
                self.assertIsNotNone(upload_root)
                self.assertEqual(len(upload_paths), 2)
                self.assertEqual(Path(upload_paths[0]).name, "Scene frame.jpg")
                self.assertEqual(Path(upload_paths[1]).name, "Character - Ông Tư Bảnh.jpg")
                for item in upload_paths:
                    out_path = Path(item)
                    self.assertTrue(out_path.is_file())
                    self.assertLessEqual(out_path.stat().st_size, media.FLOW_REFERENCE_UPLOAD_MAX_BYTES)
                    with Image.open(out_path) as out_img:
                        self.assertGreater(max(out_img.size), 1280)
                # Source file must remain untouched.
                self.assertEqual(first.read_bytes(), first_bytes)
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)

    def test_flow_png_resizes_only_above_encoded_jpeg_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "boundary.png"
            _create_noisy_png(source, (1800, 1200))
            with Image.open(source) as image:
                full, _ = media._encode_reference_candidate(image, edge=1800, jpeg_quality=98)
            self.assertGreater(len(full), 2_000_000)
            for limit in (len(full), 2_000_000):
                root, paths = media.optimize_flow_reference_images([str(source)], max_bytes=limit)
                try:
                    output = Path(paths[0])
                    self.assertLessEqual(output.stat().st_size, limit)
                    with Image.open(output) as result, Image.open(BytesIO(full)) as original:
                        self.assertEqual(result.quantization, original.quantization)
                        if limit == len(full):
                            self.assertEqual(result.size, original.size)
                        else:
                            self.assertLess(result.width, original.width)
                finally:
                    shutil.rmtree(root, ignore_errors=True)

    def test_rgba_flattened_and_small_webp_not_bloated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            rgba_png = tmp / "overlay.png"
            rgba_img = Image.new("RGBA", (3200, 1600), (20, 120, 200, 128))
            rgba_img.save(rgba_png, format="PNG")

            small_webp = tmp / "Location - Phòng Khách Căn Hộ Ban Ngày.webp"
            webp_img = Image.new("RGB", (576, 1024), (45, 90, 140))
            webp_img.save(small_webp, format="WEBP", quality=75)
            small_size = small_webp.stat().st_size
            self.assertLess(small_size, media.FLOW_REFERENCE_UPLOAD_MAX_BYTES)

            upload_root, upload_paths = media.optimize_flow_reference_images(
                [str(small_webp), str(rgba_png)],
                task_id="abc12345ffff",
            )
            try:
                self.assertIsNotNone(upload_root)
                first_out = Path(upload_paths[0])
                second_out = Path(upload_paths[1])
                self.assertEqual(first_out.name, "Location - Phòng Khách Căn Hộ Ban Ngày.webp")
                self.assertEqual(first_out.stat().st_size, small_size)
                self.assertEqual(second_out.name, "overlay.jpg")
                with Image.open(second_out) as converted:
                    self.assertEqual(converted.mode, "RGB")
                    self.assertEqual(converted.format, "JPEG")
                    self.assertEqual(converted.size, (3200, 1600))
                    reference = BytesIO()
                    Image.new("RGB", (8, 8)).save(reference, format="JPEG", quality=98)
                    with Image.open(reference) as expected:
                        self.assertEqual(converted.quantization, expected.quantization)
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)

    def test_flow_preserves_jpeg_between_old_and_new_size_targets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "detail.jpg"
            image = Image.frombytes("RGB", (1024, 1024), random.Random(42).randbytes(1024 * 1024 * 3))
            image.save(source, quality=95)
            original = source.read_bytes()
            self.assertGreater(len(original), 200_000)
            self.assertLess(len(original), 2_000_000)
            root, files = media.optimize_flow_reference_images([str(source)])
            try:
                self.assertTrue(Path(files[0]).read_bytes() == original)
            finally:
                shutil.rmtree(root, ignore_errors=True)

    def test_flow_matches_single_image_output_above_former_batch_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wide = Path(tmpdir) / "wide.png"
            noisy = Path(tmpdir) / "detail.png"
            Image.new("RGB", (1280, 800), "blue").save(wide)
            _create_noisy_png(noisy, (540, 540))

            def compress(paths):
                root, files = media.optimize_flow_reference_images(list(map(str, paths)))
                try:
                    return [Path(path).read_bytes() for path in files]
                finally:
                    shutil.rmtree(root, ignore_errors=True)

            expected = compress([wide]) + compress([noisy]) * 9
            self.assertGreater(sum(map(len, expected)), 1_200_000)
            self.assertTrue(all(len(data) <= media.FLOW_REFERENCE_UPLOAD_MAX_BYTES for data in expected))
            actual = compress([wide] + [noisy] * 9)
            self.assertEqual(len(actual), 10)
            for single, grouped in zip(expected, actual):
                self.assertTrue(single == grouped, "Batch size changed the encoded image")

    def test_small_jpeg_retains_original_exif_orientation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            rotated = tmp / "portrait-exif.jpg"
            img = Image.new("RGB", (2700, 1800), (80, 140, 200))
            exif = img.getexif()
            exif[0x0112] = 6
            img.save(rotated, format="JPEG", quality=85, exif=exif.tobytes())

            upload_root, upload_paths = media.optimize_flow_reference_images(
                [str(rotated)],
                task_id="exif1234",
            )
            try:
                self.assertIsNotNone(upload_root)
                self.assertEqual(len(upload_paths), 1)
                with Image.open(upload_paths[0]) as out_img:
                    self.assertEqual(out_img.size, (2700, 1800))
                    self.assertEqual(out_img.getexif().get(0x0112), 6)
                self.assertEqual(Path(upload_paths[0]).read_bytes(), rotated.read_bytes())
            finally:
                if upload_root:
                    shutil.rmtree(upload_root, ignore_errors=True)


class FlowTileMatchingAndWaitTests(unittest.IsolatedAsyncioTestCase):
    def test_tile_name_pattern_matches_exact_stem_without_prefix_collision(self):
        pattern = server._flow_tile_name_pattern("fl-725a765f-01.jpg")
        self.assertIsNotNone(pattern.search("fl-725a765f-01.jpg"))
        self.assertIsNotNone(pattern.search("fl-725a765f-01"))
        self.assertIsNone(pattern.search("fl-725a765f-010.jpg"))
        self.assertIsNone(pattern.search("fl-725a765f-01_copy.jpg"))

    async def test_wait_for_reference_asset_waits_for_loading_and_img_loaded(self):
        states = [
            {"loading": True, "hasImg": False, "imgLoaded": False},
            {"loading": False, "hasImg": True, "imgLoaded": False},
            {"loading": False, "hasImg": True, "imgLoaded": True},
        ]
        tile = MagicMock()
        tile.is_visible = AsyncMock(return_value=True)
        tile.evaluate = AsyncMock(side_effect=lambda *args, **kwargs: states.pop(0))

        matches = MagicMock()
        matches.count = AsyncMock(return_value=1)
        matches.nth = MagicMock(return_value=tile)

        tiles = MagicMock()
        tiles.count = AsyncMock(return_value=1)
        tiles.filter = MagicMock(return_value=matches)

        page = MagicMock()
        page.locator = MagicMock(return_value=tiles)
        page.wait_for_timeout = AsyncMock()

        ready = await server._flow_wait_for_reference_asset(
            page,
            ["fl-725a765f-01.jpg"],
            timeout_ms=5000,
        )
        self.assertTrue(ready)
        self.assertEqual(states, [])
        self.assertEqual(page.wait_for_timeout.await_count, 2)

    async def test_wait_ignores_old_tile_src_until_new_tile_arrives_in_reused_project(self):
        old_tile = MagicMock()
        old_tile.is_visible = AsyncMock(return_value=True)
        old_tile.evaluate = AsyncMock(
            return_value={
                "visible": True,
                "loading": False,
                "hasImg": True,
                "imgLoaded": True,
                "srcs": ["https://flow/old-scene-frame.webp"],
            }
        )

        new_tile = MagicMock()
        new_tile.is_visible = AsyncMock(return_value=True)
        new_tile.evaluate = AsyncMock(
            side_effect=[
                {
                    "visible": True,
                    "loading": False,
                    "hasImg": True,
                    "imgLoaded": True,
                    "srcs": ["https://flow/new-scene-frame.webp"],
                }
            ]
        )

        # Poll 1: only old_tile exists; Poll 2: old_tile + new_tile exist.
        matches_poll_1 = MagicMock()
        matches_poll_1.count = AsyncMock(return_value=1)
        matches_poll_1.nth = MagicMock(return_value=old_tile)

        matches_poll_2 = MagicMock()
        matches_poll_2.count = AsyncMock(return_value=2)
        matches_poll_2.nth = MagicMock(side_effect=lambda idx: [old_tile, new_tile][idx])

        tiles = MagicMock()
        tiles.count = AsyncMock(return_value=2)
        tiles.filter = MagicMock(side_effect=[matches_poll_1, matches_poll_2])

        page = MagicMock()
        page.locator = MagicMock(return_value=tiles)
        page.wait_for_timeout = AsyncMock()

        ready = await server._flow_wait_for_reference_asset(
            page,
            ["Scene frame.webp"],
            timeout_ms=5000,
            before_tile_srcs={"https://flow/old-scene-frame.webp"},
        )
        self.assertTrue(ready)
        self.assertEqual(page.wait_for_timeout.await_count, 1)


class _FakeControl:
    def __init__(self, *, visible=True, enabled=True, on_click=None, text=""):
        self.visible = visible
        self.enabled = enabled
        self.on_click = on_click
        self.text = text
        self.clicks = 0

    async def is_visible(self):
        return self.visible

    async def is_enabled(self):
        return self.enabled

    async def click(self, **kwargs):
        self.clicks += 1
        if self.on_click:
            self.on_click(self.clicks)

    async def get_attribute(self, _name):
        return ""

    async def inner_text(self, **kwargs):
        return self.text


class _FakeLocatorList:
    def __init__(self, items):
        self.items = items

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def last(self):
        return self.items[-1]


class FlowReferenceAttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_uploaded_reference_scrolls_and_retries_missing_more_options(self):
        chip_count = 0
        eval_calls = []

        class _FakeTile:
            def __init__(self, name):
                self.name = name
                self.hover_calls = 0

            async def is_visible(self):
                return True

            async def evaluate(self, script, *args, **kwargs):
                eval_calls.append((self.name, script))
                if "scrollIntoView" in script:
                    return None
                return {"loading": False, "hasImg": True, "imgLoaded": True}

            async def hover(self, **kwargs):
                self.hover_calls += 1

            def locator(self, _selector):
                # First hover does not reveal more-options; second hover does.
                if self.name == "fl-task1-01.jpg" and self.hover_calls == 1:
                    return _FakeLocatorList([])
                more_btn = _FakeControl(visible=True, enabled=True)
                return _FakeLocatorList([more_btn])

        tile1 = _FakeTile("fl-task1-01.jpg")
        tile2 = _FakeTile("fl-task1-02.jpg")
        tiles_by_name = {
            "fl-task1-01": [tile1],
            "fl-task1-02": [tile2],
        }

        class _FakeTilesRoot:
            async def count(self):
                return 2

            def filter(self, has_text=None):
                pattern = has_text.pattern if isinstance(has_text, re.Pattern) else str(has_text)
                for key, items in tiles_by_name.items():
                    if re.escape(key) in pattern:
                        return _FakeLocatorList(items)
                return _FakeLocatorList([])

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        def locator(selector):
            if selector == "flow-image-tile":
                return _FakeTilesRoot()
            if "[role='menu']" in selector:
                return _FakeLocatorList([])
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=locator)
        page.bring_to_front = AsyncMock()

        async def next_add_action(_page, _matcher):
            def increment(_clicks):
                nonlocal chip_count
                chip_count += 1
            return _FakeControl(on_click=increment, text="Thêm vào câu lệnh")

        with patch.object(server.config, "HIDE_RENDER_WINDOWS", True), \
             patch.object(server, "_flow_prompt_reference_count", AsyncMock(side_effect=lambda _p: chip_count)), \
             patch.object(server, "_flow_wait_for_reference_asset", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_labeled_control_in_active_overlay", side_effect=next_add_action):
            ok = await server._flow_select_uploaded_reference(
                page,
                ["fl-task1-01.jpg", "fl-task1-02.jpg"],
            )

        self.assertTrue(ok)
        self.assertEqual(chip_count, 2)
        self.assertEqual(tile1.hover_calls, 2)
        self.assertEqual(tile2.hover_calls, 1)
        self.assertEqual(page.bring_to_front.await_count, 0)
        scroll_scripts = [script for _, script in eval_calls if "scrollIntoView" in script]
        self.assertEqual(len(scroll_scripts), 3)
        self.assertTrue(all("block: 'start'" in s and "flow-prompt-box" in s for s in scroll_scripts))

    async def test_select_uploaded_reference_prioritizes_new_tile_over_old_tile_with_same_name(self):
        chip_count = 0
        clicked_tiles = []

        class _NamedTile:
            def __init__(self, label, src):
                self.label = label
                self.src = src

            async def is_visible(self):
                return True

            async def evaluate(self, script, *args, **kwargs):
                if "scrollIntoView" in script:
                    return None
                return {
                    "visible": True,
                    "loading": False,
                    "hasImg": True,
                    "imgLoaded": True,
                    "srcs": [self.src],
                }

            async def hover(self, **kwargs):
                pass

            def locator(self, _selector):
                def on_more(_clicks):
                    clicked_tiles.append(self.label)

                return _FakeLocatorList([_FakeControl(visible=True, enabled=True, on_click=on_more)])

        old_tile = _NamedTile("old", "https://flow/old-scene.webp")
        new_tile = _NamedTile("new", "https://flow/new-scene.webp")

        class _ReuseTilesRoot:
            async def count(self):
                return 2

            def filter(self, has_text=None):
                return _FakeLocatorList([old_tile, new_tile])

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        def locator(selector):
            if selector == "flow-image-tile":
                return _ReuseTilesRoot()
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=locator)

        async def next_add_action(_page, _matcher):
            def increment(_clicks):
                nonlocal chip_count
                chip_count += 1
            return _FakeControl(on_click=increment, text="Thêm vào câu lệnh")

        with patch.object(server, "_flow_prompt_reference_count", AsyncMock(side_effect=lambda _p: chip_count)), \
             patch.object(server, "_flow_wait_for_reference_asset", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_labeled_control_in_active_overlay", side_effect=next_add_action):
            ok = await server._flow_select_uploaded_reference(
                page,
                ["Scene frame.webp"],
                before_tile_srcs={"https://flow/old-scene.webp"},
            )

        self.assertTrue(ok)
        self.assertEqual(clicked_tiles, ["new"])

    async def test_attach_reference_images_reuploads_only_dropped_asset(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        trigger = AsyncMock(return_value=True)
        wait_status = AsyncMock(
            return_value=(
                {"fl-abc-01.jpg", "fl-abc-03.jpg"},
                ["fl-abc-02.jpg"],
            )
        )
        wait_single = AsyncMock(return_value=True)
        select_refs = AsyncMock(return_value=True)
        prompt_counts = [0, 0, 0, 0, 0, 0, 3]

        async def fake_prompt_count(_page):
            if len(prompt_counts) > 1:
                return prompt_counts.pop(0)
            return prompt_counts[0]

        with patch.object(server, "_flow_image_sources", AsyncMock(side_effect=[set(), {"https://flow/1.png"}])), \
             patch.object(server, "_flow_trigger_file_upload", trigger), \
             patch.object(server, "_flow_prompt_reference_count", side_effect=fake_prompt_count), \
             patch.object(server, "_flow_wait_for_reference_assets_status", wait_status), \
             patch.object(server, "_flow_wait_for_reference_asset", wait_single), \
             patch.object(server, "_flow_select_uploaded_reference", select_refs):
            sources = await server._flow_attach_reference_images(
                page,
                ["/tmp/fl-abc-01.jpg", "/tmp/fl-abc-02.jpg", "/tmp/fl-abc-03.jpg"],
                ["fl-abc-01.jpg", "fl-abc-02.jpg", "fl-abc-03.jpg"],
            )

        self.assertEqual(sources, {"https://flow/1.png"})
        self.assertEqual(trigger.await_count, 2)
        self.assertEqual(
            trigger.await_args_list[0].args[1],
            ["/tmp/fl-abc-01.jpg", "/tmp/fl-abc-02.jpg", "/tmp/fl-abc-03.jpg"],
        )
        self.assertEqual(trigger.await_args_list[1].args[1], ["/tmp/fl-abc-02.jpg"])
        wait_single.assert_awaited_once_with(
            page,
            ["fl-abc-02.jpg"],
            timeout_ms=server.FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
            before_tile_srcs=set(),
        )
        select_refs.assert_awaited_once_with(
            page,
            ["fl-abc-01.jpg", "fl-abc-02.jpg", "fl-abc-03.jpg"],
            before_tile_srcs=set(),
            step_pause=False,
        )

    async def test_submit_job_optimizes_references_and_cleans_temp_dirs(self):
        for should_fail in (False, True):
            raw_dir = Path(tempfile.mkdtemp(prefix="test_raw_ref_"))
            opt_dir = Path(tempfile.mkdtemp(prefix="test_opt_ref_"))
            raw_file = raw_dir / "Scene frame.png"
            opt_file = opt_dir / "Scene frame.jpg"
            raw_file.write_bytes(b"raw-bytes-123456")
            opt_file.write_bytes(b"opt-bytes")

            events = []

            async def _record_fill(*args, **kwargs):
                events.append("fill")

            textbox = MagicMock()
            textbox.is_visible = AsyncMock(return_value=True)
            textbox.is_enabled = AsyncMock(return_value=True)
            textbox.fill = AsyncMock(side_effect=_record_fill)
            textboxes = MagicMock()
            textboxes.count = AsyncMock(return_value=1)
            textboxes.nth = MagicMock(return_value=textbox)

            send_btn = MagicMock()
            send_btn.click = AsyncMock()

            page = MagicMock()
            page.locator = MagicMock(return_value=textboxes)
            page.wait_for_timeout = AsyncMock()
            page.keyboard = MagicMock()
            page.keyboard.press = AsyncMock()

            async def _record_attach(*args, **kwargs):
                events.append("attach")
                if should_fail:
                    raise RuntimeError("boom")
                return {"https://flow/ref.jpg"}

            attach_mock = AsyncMock(side_effect=_record_attach)
            optimize_mock = MagicMock(return_value=(opt_dir, [str(opt_file)]))

            row = {
                "id": "job123456789",
                "account": "acc-1",
                "project_id": "proj-1",
                "media_type": "video",
                "ratio": "9:16",
                "duration": 8,
                "resolution": "720p",
                "prompt": "Action prompt",
                "reference_images": ["https://example.com/ref.png"],
                "reference_image_names": ["Scene frame"],
                "reference_mode": "ingredients",
            }

            with patch.object(server, "_flow_open_or_create_project", AsyncMock(return_value="proj-1")), \
                 patch.object(server, "_flow_disable_agent_mode", AsyncMock()), \
                 patch.object(server, "_flow_raise_if_credit_exhausted", AsyncMock()), \
                 patch.object(server, "_flow_configure_video_generation", AsyncMock()), \
                 patch.object(server, "_flow_select_video_reference_mode", AsyncMock(return_value=True)), \
                 patch.object(server, "download_reference_images", AsyncMock(return_value=(raw_dir, [str(raw_file)]))), \
                 patch.object(server, "optimize_flow_reference_images", optimize_mock), \
                 patch.object(server, "_flow_attach_reference_images", attach_mock), \
                 patch.object(server, "_flow_media_sources", AsyncMock(return_value=set())), \
                 patch.object(server, "_flow_video_result_cards", AsyncMock(return_value=[])), \
                 patch.object(server, "_flow_video_failure_snapshot", AsyncMock(return_value=[])), \
                 patch.object(server, "_flow_labeled_control", AsyncMock(return_value=send_btn)):
                if should_fail:
                    with self.assertRaisesRegex(RuntimeError, "Không thể thêm ảnh tham chiếu vào Google Flow"):
                        await server._flow_submit_job(page, row)
                    self.assertEqual(events, ["attach"])
                else:
                    await server._flow_submit_job(page, row)
                    self.assertEqual(events, ["attach", "fill"])
                    waits = [call.args[0] for call in page.wait_for_timeout.await_args_list if call.args]
                    self.assertTrue(
                        any(
                            server.FLOW_VIDEO_STEP_DELAY_MIN_MS
                            <= ms
                            <= server.FLOW_VIDEO_STEP_DELAY_MAX_MS
                            for ms in waits
                        )
                    )

            optimize_mock.assert_called_once_with([str(raw_file)], task_id="job123456789")
            attach_mock.assert_awaited_once_with(
                page, [str(opt_file)], ["Scene frame.jpg"], step_pause=True
            )
            self.assertFalse(raw_dir.exists())
            self.assertFalse(opt_dir.exists())
            if os.path.exists(raw_dir):
                shutil.rmtree(raw_dir, ignore_errors=True)
            if os.path.exists(opt_dir):
                shutil.rmtree(opt_dir, ignore_errors=True)


class FlowVideoBugFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_uploaded_reference_ignores_non_menu_overlays_and_uses_mouseenter_fallback(self):
        chip_count = 0
        more_selectors = []
        eval_scripts = []

        class _HiddenOnHoverMore(_FakeControl):
            def __init__(self, on_click):
                # Start invisible until mouseenter fallback runs, but attached & enabled.
                super().__init__(visible=False, enabled=True, on_click=on_click)
                self.force_calls = []

            async def click(self, **kwargs):
                self.force_calls.append(bool(kwargs.get("force")))
                await super().click(**kwargs)

        def on_more_click(_clicks):
            pass

        more_btn = _HiddenOnHoverMore(on_more_click)

        class _FallbackTile:
            async def is_visible(self):
                return True

            async def evaluate(self, script, *args, **kwargs):
                eval_scripts.append(script)
                if "scrollIntoView" in script or "MouseEvent" in script:
                    return None
                return {"visible": True, "loading": False, "hasImg": True, "imgLoaded": True}

            async def hover(self, **kwargs):
                return None

            def locator(self, selector):
                more_selectors.append(selector)
                return _FakeLocatorList([more_btn])

        tile = _FallbackTile()

        class _TilesRoot:
            async def count(self):
                return 1

            def filter(self, has_text=None):
                return _FakeLocatorList([tile])

        tooltip_pane = _FakeControl(visible=True, enabled=True)
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        def locator(selector):
            if selector == "flow-image-tile":
                return _TilesRoot()
            if selector == ".cdk-overlay-container .cdk-overlay-pane":
                return _FakeLocatorList([tooltip_pane])
            if "[role='menu']" in selector:
                return _FakeLocatorList([])
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=locator)

        async def next_add_action(_page, _matcher):
            def increment(_clicks):
                nonlocal chip_count
                chip_count += 1
            return _FakeControl(on_click=increment, text="Thêm vào câu lệnh")

        with patch.object(server, "_flow_prompt_reference_count", AsyncMock(side_effect=lambda _p: chip_count)), \
             patch.object(server, "_flow_wait_for_reference_asset", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_labeled_control_in_active_overlay", side_effect=next_add_action):
            ok = await server._flow_select_uploaded_reference(page, ["Scene frame.webp"])

        self.assertTrue(ok)
        self.assertEqual(chip_count, 1)
        page.keyboard.press.assert_not_called()
        self.assertTrue(any("Tùy chọn khác" in sel and "more_vert" in sel for sel in more_selectors))
        self.assertTrue(any("mouseenter" in s for s in eval_scripts))
        self.assertEqual(more_btn.clicks, 1)

    async def test_download_video_1080p_retries_after_submenu_timeout(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            more_control = MagicMock()
            more_control.scroll_into_view_if_needed = AsyncMock()
            more_control.is_visible = AsyncMock(return_value=True)
            more_control.is_enabled = AsyncMock(return_value=True)
            more_control.click = AsyncMock()

            download_control = MagicMock()
            download_control.click = AsyncMock()
            download_control.hover = AsyncMock()
            download_control.click = AsyncMock()

            quality_attempts = {"count": 0}

            async def _quality_click(**kwargs):
                quality_attempts["count"] += 1
                if quality_attempts["count"] == 1:
                    raise TimeoutError("Locator.click: Timeout 10000ms exceeded")

            quality_control = MagicMock()
            quality_control.is_visible = AsyncMock(return_value=True)
            quality_control.is_enabled = AsyncMock(return_value=True)
            quality_control.click = AsyncMock(side_effect=_quality_click)

            class _FakeDownload:
                async def save_as(self, dst):
                    Path(dst).write_bytes(b"fake-mp4")

            class _FakeExpectDownload:
                def __init__(self):
                    self.value = AsyncMock(return_value=_FakeDownload())()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            page = MagicMock()
            page.wait_for_timeout = AsyncMock()
            page.bring_to_front = AsyncMock()
            page.keyboard = MagicMock()
            page.keyboard.press = AsyncMock()
            page.locator = MagicMock(return_value=_FakeLocatorList([]))
            page.expect_download = MagicMock(side_effect=lambda **kwargs: _FakeExpectDownload())

            overlay_controls = [
                download_control,
                quality_control,
                download_control,
                quality_control,
            ]

            with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                 patch.object(server.config, "PUBLIC_BASE", "https://seedance.example.com"), \
                 patch.object(server, "_flow_labeled_control_in_active_overlay", AsyncMock(side_effect=overlay_controls)), \
                 patch.object(server, "_flow_video_dimensions", return_value=(1920, 1080)):
                result = await server._flow_download_video_1080p(page, "task-retry-1080p", more_control)

            self.assertEqual(quality_attempts["count"], 2)
            self.assertEqual(result["width"], 1920)
            self.assertEqual(result["height"], 1080)
            self.assertEqual(result["resolution"], "1080p")
            self.assertTrue((Path(tmpdir) / "flow-task-retry-1080p-1080p.mp4").is_file())

    async def test_download_video_1080p_does_not_retry_wrong_resolution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            more_control = MagicMock()
            more_control.scroll_into_view_if_needed = AsyncMock()
            more_control.is_visible = AsyncMock(return_value=True)
            more_control.is_enabled = AsyncMock(return_value=True)
            more_control.click = AsyncMock()

            download_control = MagicMock()
            download_control.click = AsyncMock()
            download_control.hover = AsyncMock()

            quality_control = MagicMock()
            quality_control.is_visible = AsyncMock(return_value=True)
            quality_control.is_enabled = AsyncMock(return_value=True)
            quality_control.click = AsyncMock()

            class _FakeDownload:
                async def save_as(self, dst):
                    Path(dst).write_bytes(b"fake-720p-mp4")

            class _FakeExpectDownload:
                def __init__(self):
                    self.value = AsyncMock(return_value=_FakeDownload())()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            page = MagicMock()
            page.wait_for_timeout = AsyncMock()
            page.bring_to_front = AsyncMock()
            page.keyboard = MagicMock()
            page.keyboard.press = AsyncMock()
            page.locator = MagicMock(return_value=_FakeLocatorList([]))
            page.expect_download = MagicMock(side_effect=lambda **kwargs: _FakeExpectDownload())

            with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                 patch.object(server, "_flow_labeled_control_in_active_overlay", AsyncMock(side_effect=[download_control, quality_control])), \
                 patch.object(server, "_flow_video_dimensions", return_value=(1280, 720)):
                with self.assertRaisesRegex(RuntimeError, "1280×720 thay vì 1080p"):
                    await server._flow_download_video_1080p(page, "task-720p", more_control)

            self.assertEqual(more_control.click.await_count, 1)
            self.assertFalse((Path(tmpdir) / "flow-task-720p-1080p.mp4").exists())

    async def test_configure_video_generation_recovers_from_intercepted_settings_click(self):
        first_btn = MagicMock()
        first_btn.click = AsyncMock(side_effect=TimeoutError("intercepted"))
        first_btn.is_visible = AsyncMock(return_value=True)
        first_btn.is_enabled = AsyncMock(return_value=True)

        second_btn = MagicMock()
        second_btn.click = AsyncMock()
        second_btn.is_visible = AsyncMock(return_value=True)
        second_btn.is_enabled = AsyncMock(return_value=True)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        with patch.object(server, "_flow_wait_for_settings_button", AsyncMock(side_effect=[(first_btn, ""), (second_btn, "16:9")])), \
             patch.object(server, "_flow_find_settings_button", AsyncMock(return_value=(second_btn, ""))), \
             patch.object(server, "_flow_video_settings_controls_visible", AsyncMock(side_effect=[False, True, True, True, True])), \
             patch.object(server, "_flow_select_settings_category", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_flow_video_model", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_option", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_duration", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_output_count", AsyncMock(return_value=True)):
            await server._flow_configure_video_generation(page, "16:9", 8, "720p", task_id="t1")

        page.keyboard.press.assert_any_await("Escape")
        second_btn.click.assert_awaited_once()

    async def test_new_video_generation_failure_strips_sidebar_prefix(self):
        body_text = (
            "Thư viện add apps_spark_2 Công cụ add Tạo công cụ delete Thùng rác left_panel_close Thu gọn "
            "warning Không thành công Vi phạm chính sách an toàn khi tạo video @Scene frame"
        )
        body_locator = MagicMock()
        body_locator.inner_text = AsyncMock(return_value=body_text)
        page = MagicMock()
        page.locator = MagicMock(return_value=body_locator)

        msg = await server._flow_new_video_generation_failure(page, "", [0] * 10)
        self.assertTrue(msg.startswith("Không thành công"))
        self.assertNotIn("Thư viện", msg)
        self.assertNotIn("Thu gọn", msg)

    def test_flow_job_response_includes_reference_images_and_names(self):
        payload = server._flow_job_response(
            {
                "id": "job-1",
                "status": "failed",
                "reference_images": ["dola-ref://" + ("a" * 64)],
                "reference_image_names": ["Scene frame"],
            }
        )
        self.assertEqual(payload["reference_images"], ["dola-ref://" + ("a" * 64)])
        self.assertEqual(payload["reference_image_names"], ["Scene frame"])

    async def test_video_step_pause_stays_within_3_to_5_seconds(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        delayed = await server._flow_video_step_pause(page)
        self.assertGreaterEqual(delayed, 3000)
        self.assertLessEqual(delayed, 5000)
        page.wait_for_timeout.assert_awaited_once_with(delayed)

        btn = MagicMock()
        btn.click = AsyncMock()
        btn.is_visible = AsyncMock(return_value=True)
        btn.is_enabled = AsyncMock(return_value=True)
        page.wait_for_timeout.reset_mock()

        with patch.object(server, "_flow_wait_for_settings_button", AsyncMock(side_effect=[(btn, ""), (btn, "16:9")])), \
             patch.object(server, "_flow_find_settings_button", AsyncMock(return_value=(btn, ""))), \
             patch.object(server, "_flow_video_settings_controls_visible", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_settings_category", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_flow_video_model", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_option", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_duration", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_select_video_output_count", AsyncMock(return_value=True)):
            await server._flow_configure_video_generation(page, "16:9", 8, "720p", task_id="t-pace")

        waits = [call.args[0] for call in page.wait_for_timeout.await_args_list if call.args]
        step_waits = [ms for ms in waits if 3000 <= ms <= 5000]
        self.assertEqual(len(step_waits), 6)

    async def test_select_uploaded_reference_recovers_via_right_click_when_hover_and_more_fail(self):
        chip_count = 0
        right_clicks = []
        mouse_moves = []

        class _RightClickTile:
            async def is_visible(self):
                return True

            async def evaluate(self, script, *args, **kwargs):
                if "scrollIntoView" in script or "MouseEvent" in script:
                    return None
                return {"visible": True, "loading": False, "hasImg": True, "imgLoaded": True}

            async def bounding_box(self, **kwargs):
                return {"x": 100.0, "y": 120.0, "width": 160.0, "height": 200.0}

            async def hover(self, **kwargs):
                raise TimeoutError("Locator.hover: Timeout 5000ms exceeded")

            async def click(self, **kwargs):
                right_clicks.append(kwargs)

            def locator(self, _selector):
                return _FakeLocatorList([])

        tile = _RightClickTile()

        class _TilesRoot:
            async def count(self):
                return 1

            def filter(self, has_text=None):
                return _FakeLocatorList([tile])

        prompt_box = MagicMock()
        prompt_box.count = AsyncMock(return_value=1)
        prompt_box.is_visible = AsyncMock(return_value=True)
        prompt_box.bounding_box = AsyncMock(
            return_value={"x": 80.0, "y": 240.0, "width": 600.0, "height": 300.0}
        )
        prompt_locators = MagicMock()
        prompt_locators.first = prompt_box

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock(side_effect=lambda x, y: mouse_moves.append((x, y)))

        def locator(selector):
            if selector == "flow-image-tile":
                return _TilesRoot()
            if selector == "flow-prompt-box":
                return prompt_locators
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=locator)

        def increment(_clicks):
            nonlocal chip_count
            chip_count += 1

        add_action = _FakeControl(on_click=increment, text="Thêm vào câu lệnh")

        with patch.object(server, "_flow_prompt_reference_count", AsyncMock(side_effect=lambda _p: chip_count)), \
             patch.object(server, "_flow_wait_for_reference_asset", AsyncMock(return_value=True)), \
             patch.object(server, "_flow_labeled_control_in_active_overlay", AsyncMock(side_effect=[add_action, add_action])):
            ok = await server._flow_select_uploaded_reference(page, ["Image1.webp"])

        self.assertTrue(ok)
        self.assertEqual(chip_count, 1)
        self.assertEqual(len(right_clicks), 1)
        self.assertEqual(right_clicks[0].get("button"), "right")
        self.assertTrue(mouse_moves)

    async def test_trigger_file_upload_waits_for_sidebar_upload_button(self):
        listeners = {}
        set_files_calls = []

        class _FakeChooser:
            async def set_files(self, paths, **kwargs):
                set_files_calls.append(list(paths))

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        def on_event(name, fn):
            listeners[name] = fn

        page.on = MagicMock(side_effect=on_event)
        page.remove_listener = MagicMock()

        add_btn = _FakeControl(visible=True, enabled=True)
        upload_action = _FakeControl(visible=True, enabled=True)

        sidebar_checks = {"count": 0}

        class _DelayedSidebarBtn:
            async def count(self):
                return 1

            async def is_visible(self):
                sidebar_checks["count"] += 1
                # Invisible before panel opens and for first 2 polls, then becomes visible.
                return sidebar_checks["count"] >= 4

            async def is_enabled(self):
                return True

            async def click(self, **kwargs):
                listeners["filechooser"](_FakeChooser())

        sidebar_btn = _DelayedSidebarBtn()
        sidebar_loc = MagicMock()
        sidebar_loc.last = sidebar_btn
        page.locator = MagicMock(return_value=sidebar_loc)

        with patch.object(server, "_flow_image_file_input", AsyncMock(return_value=None)), \
             patch.object(server, "_flow_find_add_image_control", AsyncMock(return_value=add_btn)), \
             patch.object(
                 server,
                 "_flow_labeled_control_in_active_overlay",
                 AsyncMock(side_effect=[None, upload_action]),
             ):
            ok = await server._flow_trigger_file_upload(page, ["/tmp/Image1.webp"])

        self.assertTrue(ok)
        self.assertEqual(set_files_calls, [["/tmp/Image1.webp"]])


if __name__ == "__main__":
    unittest.main()
