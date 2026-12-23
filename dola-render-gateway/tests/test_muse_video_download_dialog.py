import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from patchright.async_api import async_playwright

import muse_batch
import server


class _FakeLocatorList:
    def __init__(self, items):
        self._items = list(items)

    async def count(self):
        return len(self._items)

    def nth(self, index: int):
        return self._items[index]


class MuseVideoDownloadDialogTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_stops_on_quota_before_downloading_short_draft(self):
        url = "https://muse.ai/thread/a193b905-b397-49f4-b992-6f01e9cfc1d6"
        prompt = "Snow at night on a mountain"
        html = (
            f'<div aria-label="Chat messages"><p>{prompt}</p>'
            '<button aria-label="Open animated video clip-part1-10s.mp4">'
            'Video duration: 0:10</button>'
            '<p>You’ve reached your weekly video generation limit.</p></div>'
        )
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                context = await browser.new_context()
                await context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                page = await context.new_page()
                await page.goto(url)
                self.assertEqual(len(await muse_batch._artifact_buttons(page, "video")), 1)
                with tempfile.TemporaryDirectory() as folder, patch.object(
                    muse_batch, "_save_viewer_download", new=AsyncMock()
                ) as save:
                    with self.assertRaises(muse_batch.MuseVideoWeeklyLimitError):
                        await muse_batch.generate_muse_media(
                            context, media_type="video", prompt=prompt, task_id="draft",
                            account_email="test@example.com", download_dir=folder,
                            duration=15, ratio="16:9", resume_only=True, reuse_muse_page=True,
                            conversation_url=url, submitted_instruction=prompt, timeout_sec=15,
                        )
                    save.assert_not_awaited()
            finally:
                await browser.close()

    async def test_video_safety_block_only_for_current_chat_with_no_file(self):
        prompt = "Create a fifteen second video of a forest."
        refusal = (
            "Video chưa tạo được — cả hai đoạn render đều bị công cụ video "
            "chặn ở bước kiểm tra an toàn, nên không có file MP4 nào để gửi."
        )
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                for chat in (
                    f"{refusal} {prompt} Đang tạo video",
                    f"{prompt} Một đoạn bị chặn ở bước kiểm tra an toàn, đang thử lại.",
                    f"{prompt} Đang tạo video",
                ):
                    await page.set_content(
                        f'<div aria-label="Chat messages">{chat}</div><aside>{refusal}</aside>'
                    )
                    await muse_batch._check_video_refusal(page, prompt, prompt)
                await page.set_content(
                    f'<div aria-label="Chat messages">You: {prompt}<p>Đang tạo video</p>'
                    f'<p>{refusal}</p><button aria-label="Open generated image sheet"></button></div>'
                )
                with self.assertRaises(muse_batch.MuseVideoSafetyBlockError) as caught:
                    await muse_batch._check_video_refusal(page, prompt, prompt)
                self.assertEqual(caught.exception.failure_code, "MUSE_VIDEO_SAFETY_BLOCKED")
                self.assertFalse(server._muse_poll_exception_is_transient(caught.exception))
                await page.set_content(
                    f'<div aria-label="Chat messages">You: {prompt}<p>Video không tạo được — '
                    'hệ thống chặn lần tạo 15s 16:9 này ở bước kiểm tra an toàn, '
                    'nên không có MP4 để gửi.</p></div>'
                )
                with self.assertRaises(muse_batch.MuseVideoSafetyBlockError):
                    await muse_batch._check_video_refusal(page, prompt, prompt)
            finally:
                await browser.close()

    async def test_block_with_collapsed_long_prompt_and_intervening_status(self):
        prompt = "SHOT DESCRIPTION (action and camera sequence): " + "Snow at night. " * 220
        reply = (
            "Cảnh này chưa tạo được video: hệ thống tạo video đã chặn yêu cầu, "
            "nên chưa có file MP4 5 giây, 16:9 để gửi."
        )
        page = MagicMock()
        page.evaluate = AsyncMock(return_value=f"You: User prompt: {prompt[:500]} Đang tạo video. {reply}")
        with self.assertRaises(muse_batch.MuseVideoSafetyBlockError):
            await muse_batch._check_video_refusal(page, "User prompt: " + prompt, prompt)

    def test_safety_check_requires_related_no_output_and_block(self):
        for text in (
            "Chưa có file MP4, đang tạo video.",
            "Yêu cầu bị chặn ở lần đầu. Video đã tạo xong.",
            "Không tạo được video do lỗi mạng.",
            "Không có file MP4. " + "a" * 300 + " Hệ thống tạo video đã chặn yêu cầu.",
        ):
            with self.subTest(text=text):
                self.assertFalse(muse_batch._video_blocked_without_output(text, "Snow at night"))
        quoted = "Hệ thống tạo video đã chặn yêu cầu, chưa có file MP4."
        self.assertFalse(muse_batch._video_blocked_without_output(quoted, quoted))

    async def test_video_menu_skips_image_card_but_keeps_adjacent_video(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.set_content("""
                    <div><p>Snow at night</p>
                        <div><button aria-label="Open generated image sheet">Image</button>
                            <button aria-label="More options" id="image">...</button></div>
                        <div><button aria-label="Open animated video snow.mp4">Video</button>
                            <button aria-label="More options" id="video">...</button></div>
                    </div>
                """)
                menus = await muse_batch._prompt_artifact_more_options_buttons(
                    page, "Snow at night", "Snow at night"
                )
                self.assertEqual([await menu.get_attribute("id") for menu in menus], ["video"])
            finally:
                await browser.close()

    async def test_video_refusal_and_weekly_quota_stop_without_waiting(self):
        page = MagicMock()
        prompt = "Create a video of the snowy porch."
        for reply, expected in (
            ("Chưa dựng được video này — công cụ tạo video đã chặn cảnh và không xuất ra file MP4 nào.",
             muse_batch.MuseVideoSafetyBlockError),
            ("You’ve reached your weekly video generation limit. Upgrade now to create more videos.",
             muse_batch.MuseVideoWeeklyLimitError),
            ("Video chưa tạo được — giới hạn tạo video trong 7 ngày đã hết, nên không có file MP4.",
             muse_batch.MuseVideoWeeklyLimitError),
            ("Ngân sách tạo video tuần này đã hết, nên chưa có file MP4 nào.",
             muse_batch.MuseVideoWeeklyLimitError),
            ("Dịch vụ tạo video tạm không khả dụng cho tài khoản. Không có MP4 nào được tạo.",
             muse_batch.MuseVideoUnavailableError),
            ("Tôi không thể tạo video này. Hãy chọn nội dung khác.", muse_batch.MuseVideoRefusedError),
            ("I can’t generate this video.", muse_batch.MuseVideoRefusedError),
        ):
            with self.subTest(reply=reply):
                page.evaluate = AsyncMock(return_value=f"{prompt} {reply}")
                with self.assertRaises(expected):
                    await muse_batch._check_video_refusal(page, prompt, prompt)
                page.wait_for_timeout.assert_not_called()
        for reply in (
            "Chưa có file MP4. Hệ thống tạo video đã chặn cảnh đầu, đang thử lại.",
            "I cannot generate this video yet, still rendering.",
            "Đang tạo video 5 giây.",
        ):
            page.evaluate = AsyncMock(return_value=f"{prompt} {reply}")
            await muse_batch._check_video_refusal(page, prompt, prompt)

    def test_do_not_select_short_part_one_as_final_video(self):
        label = "Open animated video orin-mira-part1-10s-16x9.mp4 Video duration: 0:10"
        self.assertTrue(muse_batch._partial_video_card(label, 15))
        self.assertFalse(muse_batch._partial_video_card(label, 10))
        self.assertFalse(muse_batch._partial_video_card(label.replace("part1", "final"), 15))

    async def test_card_menu_scoped_to_exact_file(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.route("https://muse.ai/**", lambda route: route.fulfill(
                    content_type="text/html", body="""
                    <div aria-label="Chat messages">
                      <div><button aria-label="Open animated video first.mp4"></button>
                        <button aria-label="More options" id="first"></button></div>
                      <div><button aria-label="Open animated video snow.mp4"></button>
                        <button aria-label="More options" id="snow"></button></div>
                    </div>"""
                ))
                await page.goto("https://muse.ai/thread/a193b905-b397-49f4-b992-6f01e9cfc1d6")
                menu = await muse_batch._named_video_card_menu(page, "Open animated video snow.mp4")
                self.assertEqual(await menu.get_attribute("id"), "snow")
                self.assertIsNone(await muse_batch._named_video_card_menu(page, "missing.mp4"))
            finally:
                await browser.close()

    async def test_viewer_more_options_prefers_dialog_over_background_chat_card(self):
        # Background chat card also has a visible <video> thumbnail, so both
        # return in_viewer=True; only the dialog button has in_dialog=True.
        chat_card_btn = MagicMock()
        chat_card_btn.is_visible = AsyncMock(return_value=True)
        chat_card_btn.is_enabled = AsyncMock(return_value=True)
        chat_card_btn.evaluate = AsyncMock(return_value={
            "in_viewer": True,
            "in_dialog": False,
            "embedded_artifact": False,
            "text": "You: Render video",
            "sources": ["blob:https://muse.ai/chat-thumb"],
            "viewer_label": "",
        })

        dialog_btn = MagicMock()
        dialog_btn.is_visible = AsyncMock(return_value=True)
        dialog_btn.is_enabled = AsyncMock(return_value=True)
        dialog_btn.evaluate = AsyncMock(return_value={
            "in_viewer": True,
            "in_dialog": True,
            "embedded_artifact": False,
            "text": "Media preview Share 2s",
            "sources": ["blob:https://muse.ai/viewer-video"],
            "viewer_label": "",
        })

        page = MagicMock()
        page.locator = MagicMock(return_value=_FakeLocatorList([chat_card_btn, dialog_btn]))

        found = await muse_batch._viewer_more_options_button(
            page,
            "Open animated video snowy-alley-vit-cha-meo-me-den-9x16-5s.mp4",
        )
        self.assertIs(found, dialog_btn)

    async def test_viewer_more_options_detects_deeply_nested_dialog_button(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                nesting_open = "".join("<div>" for _ in range(14))
                nesting_close = "".join("</div>" for _ in range(14))
                await page.route("https://muse.ai/**", lambda route: route.fulfill(
                    content_type="text/html",
                    body=(
                        f'<div role="dialog" style="width:800px;height:600px;display:block;">'
                        f'{nesting_open}<button aria-label="More options" id="deep-btn">...</button>{nesting_close}'
                        f'</div>'
                    ),
                ))
                await page.goto("https://muse.ai/thread/a193b905-b397-49f4-b992-6f01e9cfc1d6")
                found = await muse_batch._viewer_more_options_button(page, "Open animated video deep.mp4")
                self.assertIsNotNone(found)
                self.assertEqual(await found.get_attribute("id"), "deep-btn")
            finally:
                await browser.close()

    def test_capturable_video_response_filters_avatars_and_non_video(self):
        self.assertTrue(
            muse_batch._is_capturable_video_response(
                200, "https://cdn.muse.ai/out/clip.mp4", "video/mp4", "1500000"
            )
        )
        self.assertTrue(
            muse_batch._is_capturable_video_response(
                206, "https://cdn.muse.ai/out/clip.mp4", "application/octet-stream", "500000"
            )
        )
        self.assertFalse(
            muse_batch._is_capturable_video_response(
                200, "https://cdn.muse.ai/avatar.mp4", "video/mp4", "120000"
            )
        )
        self.assertFalse(
            muse_batch._is_capturable_video_response(
                200, "https://cdn.muse.ai/thumb.png", "image/png", "900000"
            )
        )
        self.assertFalse(
            muse_batch._is_capturable_video_response(
                200, "blob:https://muse.ai/local-blob", "video/mp4", "900000"
            )
        )

    def test_visible_viewer_sources_accepts_sole_blob_video_in_scoped_dialog(self):
        selected = "Open animated video snowy-alley-vit-cha-meo-me-den-9x16-5s.mp4"
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {
                    "src": "blob:https://muse.ai/d1aa8b1a-684d-4c38-bdf9-bfa4863fe009",
                    "kind": "img",
                    "visible": True,
                    "area": 1_843_200,
                },
                {
                    "src": "blob:https://muse.ai/4b563477-5c39-4784-bd77-a05d01805219",
                    "kind": "video",
                    "visible": True,
                    "area": 197_136,
                },
            ],
            "videos": [
                {
                    "src": "blob:https://muse.ai/chat-bg-video",
                    "visible": True,
                    "area": 78_400,
                },
            ],
        }

        found = muse_batch._visible_viewer_sources(snapshot, set(), "video", selected)
        self.assertEqual(
            [item["src"] for item in found],
            ["blob:https://muse.ai/4b563477-5c39-4784-bd77-a05d01805219"],
        )

        # If a mismatched named video URL is present alongside a blob, still reject.
        mismatched = {
            "viewer_scoped": True,
            "viewer_media": [
                *snapshot["viewer_media"],
                {
                    "src": "https://cdn.example/other-video-10s.mp4",
                    "kind": "video",
                    "visible": True,
                    "area": 300_000,
                },
            ],
        }
        self.assertEqual(muse_batch._visible_viewer_sources(mismatched, set(), "video", selected), [])

        # Unscoped page-level blob videos are still rejected when label is named.
        unscoped = dict(snapshot, viewer_scoped=False)
        self.assertEqual(muse_batch._visible_viewer_sources(unscoped, set(), "video", selected), [])

    async def test_prompt_artifact_more_options_matches_open_animated_video_label(self):
        captured_scripts = []
        more_btn = MagicMock()
        more_btn.is_visible = AsyncMock(return_value=True)
        more_btn.is_enabled = AsyncMock(return_value=True)

        async def _eval(script: str, args=None):
            captured_scripts.append((script, args))
            return {"matches": True, "task_turn": True, "artifact": {"hasArtifact": True}}

        more_btn.evaluate = AsyncMock(side_effect=_eval)

        page = MagicMock()
        page.url = "https://muse.ai/thread/a193b905-b397-49f4-b992-6f01e9cfc1d6"
        page.locator = MagicMock(return_value=_FakeLocatorList([more_btn]))

        found = await muse_batch._prompt_artifact_more_options_buttons(
            page,
            "Render snowy alley",
            "Render snowy alley",
            "Open animated video snowy-alley-vit-cha-meo-me-den-9x16-5s.mp4",
        )
        self.assertEqual(found, [more_btn])
        self.assertIn("open (?:generated|animated) (?:image|video)", captured_scripts[0][0])
        self.assertEqual(
            captured_scripts[0][1]["artifactFilename"],
            "snowy-alley-vit-cha-meo-me-den-9x16-5s.mp4",
        )

    async def test_viewer_menu_download_button_prefers_download_and_falls_back_to_save(self):
        def _menu_item():
            item = MagicMock()
            item.is_visible = AsyncMock(return_value=True)
            item.is_enabled = AsyncMock(return_value=True)
            item.evaluate = AsyncMock(return_value={"in_open_menu": True})
            return item

        download_item = _menu_item()
        save_item = _menu_item()

        more_btn = MagicMock()
        more_btn.get_attribute = AsyncMock(return_value="menu-1")

        # When both Download and Save are present, Download wins.
        page_both = MagicMock()
        page_both.get_by_role = MagicMock(
            side_effect=lambda role, name="", exact=False: _FakeLocatorList(
                [download_item]
                if (role == "menuitem" and name == "Download")
                else ([save_item] if (role == "menuitem" and name == "Save") else [])
            )
        )
        page_both.get_by_text = MagicMock(return_value=_FakeLocatorList([]))
        found_both = await muse_batch._viewer_menu_download_button(page_both, more_btn)
        self.assertIs(found_both, download_item)

        # When Muse only exposes Save in the menu, Save is selected.
        page_save_only = MagicMock()
        page_save_only.get_by_role = MagicMock(
            side_effect=lambda role, name="", exact=False: _FakeLocatorList(
                [save_item] if (role == "menuitem" and name == "Save") else []
            )
        )
        page_save_only.get_by_text = MagicMock(return_value=_FakeLocatorList([]))
        found_save = await muse_batch._viewer_menu_download_button(page_save_only, more_btn)
        self.assertIs(found_save, save_item)

    def test_visible_viewer_sources_accepts_sole_unnamed_https_video_in_compact_dialog(self):
        selected = "Open animated video nham-kitchen-10s-16x9.mp4"
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {
                    "src": "https://cdn.muse.ai/stream/99f1c2d3",
                    "kind": "video",
                    "visible": True,
                    "area": 14_400,
                },
            ],
            "videos": [
                {"src": "https://cdn.muse.ai/stream/chat-bg", "visible": True, "area": 40_000},
            ],
        }
        found = muse_batch._visible_viewer_sources(snapshot, set(), "video", selected)
        self.assertEqual([item["src"] for item in found], ["https://cdn.muse.ai/stream/99f1c2d3"])

        # Named URL that disagrees with selected artifact filename must still be rejected.
        mismatched = {
            "viewer_scoped": True,
            "viewer_media": [
                {
                    "src": "https://cdn.muse.ai/files/other-scene-5s.mp4",
                    "kind": "video",
                    "visible": True,
                    "area": 14_400,
                },
            ],
        }
        self.assertEqual(muse_batch._visible_viewer_sources(mismatched, set(), "video", selected), [])
        self.assertEqual(
            muse_batch._visible_viewer_sources(dict(snapshot, viewer_scoped=False), set(), "video", selected),
            [],
        )

    async def test_click_muse_control_falls_back_to_force_and_dom_click(self):
        ctrl_force = MagicMock()
        ctrl_force.scroll_into_view_if_needed = AsyncMock()
        ctrl_force.is_visible = AsyncMock(return_value=True)
        ctrl_force.is_enabled = AsyncMock(return_value=True)
        ctrl_force.click = AsyncMock(side_effect=[TimeoutError("Locator.click: Timeout 5000ms exceeded."), None])
        ctrl_force.evaluate = AsyncMock()

        await muse_batch._click_muse_control(ctrl_force, timeout_ms=5000)
        self.assertEqual(ctrl_force.click.await_count, 2)
        ctrl_force.evaluate.assert_not_awaited()

        ctrl_dom = MagicMock()
        ctrl_dom.scroll_into_view_if_needed = AsyncMock()
        ctrl_dom.is_visible = AsyncMock(return_value=True)
        ctrl_dom.is_enabled = AsyncMock(return_value=True)
        ctrl_dom.click = AsyncMock(side_effect=[TimeoutError("timeout 1"), TimeoutError("timeout 2")])
        ctrl_dom.evaluate = AsyncMock()

        await muse_batch._click_muse_control(ctrl_dom, timeout_ms=5000)
        ctrl_dom.evaluate.assert_awaited_once_with("el => el.click()")

    async def test_save_viewer_download_falls_through_when_viewer_download_returns_text(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_txt = Path(tmpdir) / "bad.txt"
            bad_txt.write_text("not a video", encoding="utf-8")
            good_mp4 = Path(tmpdir) / "good.mp4"
            good_mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)

            txt_dl = MagicMock()
            txt_dl.suggested_filename = "nham-clip.txt"
            txt_dl.path = AsyncMock(return_value=str(bad_txt))

            mp4_dl = MagicMock()
            mp4_dl.suggested_filename = "nham-clip.mp4"
            mp4_dl.path = AsyncMock(return_value=str(good_mp4))

            download_btn = MagicMock()
            download_btn.click = AsyncMock()
            more_btn = MagicMock()
            more_btn.hover = AsyncMock()
            more_btn.click = AsyncMock()
            save_item = MagicMock()
            save_item.click = AsyncMock()

            downloads = iter([txt_dl, mp4_dl])

            @contextlib.asynccontextmanager
            async def _expect_download(**kwargs):
                dl = next(downloads)
                holder = MagicMock()
                holder.value = asyncio.sleep(0, result=dl)
                yield holder

            import asyncio
            page = MagicMock()
            page.expect_download = _expect_download
            page.wait_for_timeout = AsyncMock()
            page.keyboard = MagicMock()
            page.keyboard.press = AsyncMock()

            with (
                patch("muse_batch._viewer_download_button", AsyncMock(return_value=download_btn)),
                patch("muse_batch._viewer_menu_download_button", AsyncMock(return_value=save_item)),
                patch("muse_batch._download_artifact_video_link", AsyncMock(return_value=(None, None))),
            ):
                result = await muse_batch._save_viewer_download(
                    page,
                    "fallback-from-txt",
                    "video",
                    tmpdir,
                    selected_artifact_label="Open animated video nham-clip.mp4",
                    more_options_buttons=[more_btn],
                )

            self.assertEqual(result, "/videos/muse/fallback-from-txt.mp4")
            self.assertTrue((Path(tmpdir) / "muse" / "fallback-from-txt.mp4").exists())

    async def test_chromium_save_viewer_download_recovers_when_radix_menuitem_is_occluded(self):
        mp4_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + (b"\x00" * 64)
        html = f"""
        <!doctype html>
        <html>
          <body>
            <div role="dialog" aria-modal="true" style="width:720px;height:480px;position:relative;">
              <video style="width:400px;height:240px;"></video>
              <button id="more-btn" aria-label="More options" aria-controls="radix-menu-1" type="button">More options</button>
            </div>
            <div id="radix-menu-1" role="menu" style="display:none;position:fixed;top:40px;left:40px;width:160px;height:44px;">
              <div id="save-item" role="menuitem" style="width:160px;height:44px;cursor:pointer;">Save</div>
            </div>
            <div id="occlusion-backdrop" style="position:fixed;inset:0;z-index:9999;pointer-events:auto;background:rgba(0,0,0,0.01);"></div>
            <script>
              const menu = document.getElementById('radix-menu-1');
              document.getElementById('more-btn').addEventListener('click', () => {{
                menu.style.display = 'block';
              }});
              const b64 = "{__import__('base64').b64encode(mp4_bytes).decode('ascii')}";
              document.getElementById('save-item').addEventListener('click', () => {{
                const raw = atob(b64);
                const arr = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) arr[i] = raw.charCodeAt(i);
                const blob = new Blob([arr], {{ type: 'video/mp4' }});
                const a = document.createElement('a');
                a.href = URL.createObjectURL(blob);
                a.download = 'nham-occluded-test.mp4';
                document.body.appendChild(a);
                a.click();
              }});
            </script>
          </body>
        </html>
        """
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()
                await page.set_content(html)
                more_btn = page.locator("#more-btn")
                with tempfile.TemporaryDirectory() as tmpdir:
                    result = await muse_batch._save_viewer_download(
                        page,
                        "occluded-test",
                        "video",
                        tmpdir,
                        selected_artifact_label="Open animated video nham-occluded-test.mp4",
                        more_options_buttons=[more_btn],
                    )
                    self.assertEqual(result, "/videos/muse/occluded-test.mp4")
                    saved = Path(tmpdir) / "muse" / "occluded-test.mp4"
                    self.assertEqual(saved.read_bytes(), mp4_bytes)
            finally:
                await browser.close()

    def test_build_muse_generation_instruction_strict_15s_only_for_15s(self):
        prompt_15s = muse_batch._build_muse_generation_instruction(
            media_type="video",
            prompt="Cinematic mist over the alley.",
            duration=15,
            ratio="16:9",
        )
        self.assertIn("Tạo video tỉ lệ khung hình 16:9 với thời lượng 15s", prompt_15s)
        self.assertIn("EXACTLY 15.0 seconds", prompt_15s)
        self.assertIn("Do NOT deliver a 10s", prompt_15s)
        self.assertIn("extend or seamlessly continue/stitch", prompt_15s)
        self.assertIn("tuyệt đối không trả video 10 giây", prompt_15s)

        prompt_10s = muse_batch._build_muse_generation_instruction(
            media_type="video",
            prompt="Cinematic mist over the alley.",
            duration=10,
            ratio="16:9",
        )
        self.assertNotIn("EXACTLY 15.0 seconds", prompt_10s)
        self.assertNotIn("STRICT DURATION REQUIREMENT", prompt_10s)

    def test_mark_prompt_sent_refreshes_started_at_to_generation_start(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = muse_batch.MuseBatchStore(str(Path(tmpdir) / "tasks.db"))
            try:
                store.create_many([
                    {
                        "id": "muse_start_clock_1",
                        "batch_id": "batch_1",
                        "account": "acct-1",
                        "account_email": "a@example.com",
                        "media_type": "video",
                        "prompt": "test prompt",
                        "status": "queued",
                        "created_at": 100.0,
                        "duration": 10,
                        "ratio": "16:9",
                    }
                ])
                with patch("muse_batch.time.time", return_value=200.0):
                    self.assertTrue(store.claim_for_account("muse_start_clock_1", "acct-1"))
                self.assertEqual(store.get("muse_start_clock_1")["started_at"], 200.0)
                with patch("muse_batch.time.time", return_value=245.0):
                    self.assertTrue(store.mark_submission_sending("muse_start_clock_1", "test prompt", ""))
                self.assertEqual(store.get("muse_start_clock_1")["started_at"], 245.0)
                with patch("muse_batch.time.time", return_value=400.0):
                    self.assertTrue(
                        store.mark_prompt_sent(
                            "muse_start_clock_1",
                            "https://muse.ai/thread/12345678-1234-1234-1234-123456789012",
                        )
                    )
                updated = store.get("muse_start_clock_1")
                self.assertEqual(updated["status"], "processing")
                self.assertEqual(updated["submission_state"], "sent")
                self.assertEqual(updated["started_at"], 245.0)
            finally:
                store._conn.close()

    def test_video_timeout_and_defer_poll_expire_immediately_at_5_minutes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = muse_batch.MuseBatchStore(str(Path(tmpdir) / "tasks.db"))
            try:
                store.create_many([
                    {
                        "id": "muse_force_expire_1",
                        "batch_id": "batch_1",
                        "account": "acct-1",
                        "account_email": "a@example.com",
                        "media_type": "video",
                        "prompt": "force expire test",
                        "status": "queued",
                        "created_at": 100.0,
                        "duration": 10,
                        "ratio": "16:9",
                    },
                    {
                        "id": "muse_defer_expire_1",
                        "batch_id": "batch_1",
                        "account": "acct-2",
                        "account_email": "b@example.com",
                        "media_type": "video",
                        "prompt": "defer expire test",
                        "status": "queued",
                        "created_at": 100.0,
                        "duration": 10,
                        "ratio": "16:9",
                    },
                ])
                store.update(
                    "muse_force_expire_1",
                    status="processing",
                    submission_state="polling",
                    started_at=1000.0,
                    conversation_url="https://muse.ai/thread/11111111-1111-1111-1111-111111111111",
                )
                store.update(
                    "muse_defer_expire_1",
                    status="processing",
                    submission_state="polling",
                    started_at=1000.0,
                    conversation_url="https://muse.ai/thread/22222222-2222-2222-2222-222222222222",
                )
                with patch.object(server, "muse_batch_store", store):
                    with patch.object(server.time, "time", return_value=1299.0):
                        self.assertTrue(
                            server._expire_muse_render_wait(
                                store.get("muse_force_expire_1"), force=True
                            )
                        )
                    forced = store.get("muse_force_expire_1")
                    self.assertEqual(forced["status"], "failed")
                    self.assertEqual(forced["failure_code"], "MUSE_RENDER_WAIT_EXHAUSTED")

                    with patch.object(
                        server.time,
                        "time",
                        return_value=1000.0 + server.MUSE_RENDER_MAX_WAIT_SEC,
                    ):
                        self.assertFalse(
                            server._defer_muse_poll_recovery(
                                "muse_defer_expire_1", "Muse temporarily slow"
                            )
                        )
                    deferred = store.get("muse_defer_expire_1")
                    self.assertEqual(deferred["status"], "failed")
                    self.assertEqual(deferred["failure_code"], "MUSE_RENDER_WAIT_EXHAUSTED")
            finally:
                store._conn.close()


if __name__ == "__main__":
    unittest.main()
