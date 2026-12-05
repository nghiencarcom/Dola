import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from patchright.async_api import async_playwright

import browser as gateway_browser
import server


class _FakeControl:
    def __init__(self, *, text="", aria="", title="", class_name="", visible=True, enabled=True):
        self._text = text
        self._aria = aria
        self._title = title
        self._class = class_name
        self._visible = visible
        self._enabled = enabled
        self.click = AsyncMock()
        self.evaluate = AsyncMock()
        self.locator = MagicMock(return_value=_FakeLocatorList([]))

    async def count(self):
        return 1 if self._visible else 0

    async def is_visible(self):
        return self._visible

    async def is_enabled(self):
        return self._enabled

    async def inner_text(self, timeout=None):
        return self._text

    async def get_attribute(self, name: str):
        if name == "aria-label":
            return self._aria
        if name == "title":
            return self._title
        if name == "class":
            return self._class
        return ""


class _FakeLocatorList:
    def __init__(self, items):
        self._items = list(items)

    @property
    def first(self):
        return self._items[0] if self._items else _FakeControl(visible=False, enabled=False)

    async def count(self):
        return len(self._items)

    def nth(self, index: int):
        return self._items[index]


class _FakeToggle:
    def __init__(self, *, icon_text="", text="", btn_id="", checked=False):
        self._icon = _FakeControl(text=icon_text)
        self._button = _FakeControl(
            text=text,
            class_name="mat-button-toggle-checked" if checked else "",
        )
        self._button._id = btn_id
        self._text = f"{icon_text} {text}".strip()
        self._checked = checked

    async def count(self):
        return 1

    async def is_visible(self):
        return True

    async def is_enabled(self):
        return True

    async def inner_text(self, timeout=None):
        return self._text

    async def get_attribute(self, name: str):
        if name == "class":
            return "mat-button-toggle-checked" if self._checked else ""
        if name == "aria-checked":
            return "true" if self._checked else "false"
        return ""

    def locator(self, selector: str):
        if selector == "mat-icon":
            return _FakeLocatorList([self._icon] if self._icon._text else [])
        if selector == "button":
            return _FakeLocatorList([self._button])
        return _FakeLocatorList([])


class FlowVideoSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_find_settings_button_prefers_settings_trigger_over_add_menu(self):
        add_btn = _FakeControl(
            aria="Thêm thành phần vào ô nhập câu lệnh",
            class_name="add-menu-trigger",
        )
        settings_btn = _FakeControl(
            text="Video · 720p",
            aria="Điều kiện kích hoạt cài đặt",
            class_name="settings-trigger-button",
        )

        page = MagicMock()

        def _locator(selector: str):
            if "settings-trigger-button" in selector:
                return _FakeLocatorList([settings_btn])
            if "flow-base-prompt-box/div/div[2]/div/button" in selector:
                return _FakeLocatorList([add_btn, settings_btn])
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=_locator)

        found_btn, found_label = await server._flow_find_settings_button(page)
        self.assertIs(found_btn, settings_btn)
        self.assertIn("Điều kiện kích hoạt cài đặt", found_label)

    async def test_find_settings_button_skips_add_menu_in_positional_fallback(self):
        add_btn = _FakeControl(
            aria="Thêm thành phần vào ô nhập câu lệnh",
            class_name="add-menu-trigger",
        )
        settings_btn = _FakeControl(text="Omni 1.2 Flash 16:9", class_name="custom-trigger")

        page = MagicMock()

        def _locator(selector: str):
            if "flow-base-prompt-box/div/div[2]/div/button" in selector:
                return _FakeLocatorList([add_btn, settings_btn])
            return _FakeLocatorList([])

        page.locator = MagicMock(side_effect=_locator)

        found_btn, _ = await server._flow_find_settings_button(page)
        self.assertIs(found_btn, settings_btn)

    async def test_ensure_video_settings_open_retries_with_escape_when_first_click_swallowed(self):
        btn_1 = _FakeControl(text="Video · 720p")
        btn_2 = _FakeControl(text="Video · 720p")
        state = {"visible": False, "clicks": 0}

        async def _click_1(**kwargs):
            state["clicks"] += 1
            # First click swallowed: panel stays closed.

        async def _click_2(**kwargs):
            state["clicks"] += 1
            state["visible"] = True

        btn_1.click = AsyncMock(side_effect=_click_1)
        btn_2.click = AsyncMock(side_effect=_click_2)

        page = MagicMock()
        page.url = "https://flow.google.com/project/abc"
        page.wait_for_timeout = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        with patch.object(server, "_flow_video_settings_controls_visible", AsyncMock(side_effect=lambda p: state["visible"])), \
             patch.object(server, "_flow_find_settings_button", AsyncMock(return_value=(btn_2, "Video · 720p"))), \
             patch.object(server, "_flow_select_settings_category", AsyncMock(return_value=True)) as select_cat:
            opened = await server._flow_ensure_video_settings_open(page, btn_1, timeout_ms=4000)

        self.assertTrue(opened)
        self.assertEqual(state["clicks"], 2)
        page.keyboard.press.assert_any_await("Escape")
        select_cat.assert_awaited_once_with(page, "video")

    def test_summary_indicates_image_mode(self):
        self.assertTrue(server._flow_summary_indicates_image_mode("Image · Nano Banana 2"))
        self.assertTrue(server._flow_summary_indicates_image_mode("Hình ảnh · 9:16"))
        self.assertFalse(server._flow_summary_indicates_image_mode("Video · 720p · 10s crop_9_16 x1"))
        self.assertFalse(server._flow_summary_indicates_image_mode("Omni 1.2 Flash · 10s"))
        self.assertFalse(server._flow_summary_indicates_image_mode(""))

    async def test_select_video_output_count_ignores_mat_button_toggle_17_image_and_picks_x1(self):
        t_image_17 = _FakeToggle(icon_text="image", text="Hình ảnh", btn_id="mat-button-toggle-17-button", checked=False)
        t_video_18 = _FakeToggle(icon_text="videocam", text="Video", btn_id="mat-button-toggle-18-button", checked=True)
        t_x1_25 = _FakeToggle(text="x1", btn_id="mat-button-toggle-25-button", checked=False)
        t_x2_26 = _FakeToggle(text="x2", btn_id="mat-button-toggle-26-button", checked=True)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.locator = MagicMock(
            side_effect=lambda selector: _FakeLocatorList([t_image_17, t_video_18, t_x1_25, t_x2_26])
            if selector == "flow-prompt-box-settings mat-button-toggle"
            else _FakeLocatorList([])
        )

        ok = await server._flow_select_video_output_count(page, timeout_ms=2000)
        self.assertTrue(ok)
        t_image_17._button.click.assert_not_awaited()
        t_video_18._button.click.assert_not_awaited()
        t_x1_25._button.click.assert_awaited_once()
        self.assertTrue(t_video_18._checked)

    async def test_select_video_ratio_ignores_mat_button_toggle_11_12_resolution_buttons(self):
        t_16_9 = _FakeToggle(icon_text="crop_16_9", text="16:9", btn_id="mat-button-toggle-9-button", checked=False)
        t_9_16 = _FakeToggle(icon_text="crop_9_16", text="9:16", btn_id="mat-button-toggle-10-button", checked=False)
        t_360p_11 = _FakeToggle(icon_text="info", text="360p", btn_id="mat-button-toggle-11-button", checked=False)
        t_720p_12 = _FakeToggle(text="720p", btn_id="mat-button-toggle-12-button", checked=True)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.locator = MagicMock(
            side_effect=lambda selector: _FakeLocatorList([t_16_9, t_9_16, t_360p_11, t_720p_12])
            if selector == "flow-prompt-box-settings mat-button-toggle"
            else _FakeLocatorList([])
        )

        self.assertTrue(await server._flow_select_video_ratio(page, "9:16", timeout_ms=2000))
        t_360p_11._button.click.assert_not_awaited()
        t_720p_12._button.click.assert_not_awaited()
        t_9_16._button.click.assert_awaited_once()

        self.assertTrue(await server._flow_select_video_ratio(page, "16:9", timeout_ms=2000))
        t_16_9._button.click.assert_awaited_once()

    async def test_chromium_open2_toggle_ids_keep_video_mode_while_selecting_ratio_and_x1(self):
        html = """
        <!doctype html>
        <html>
          <body>
            <flow-prompt-box-settings>
              <mat-button-toggle id="mat-button-toggle-17" class="">
                <button id="mat-button-toggle-17-button" type="button" aria-pressed="false">
                  <mat-icon>image</mat-icon><span>Image</span>
                </button>
              </mat-button-toggle>
              <mat-button-toggle id="mat-button-toggle-18" class="mat-button-toggle-checked">
                <button id="mat-button-toggle-18-button" type="button" aria-pressed="true">
                  <mat-icon>videocam</mat-icon><span>Video</span>
                </button>
              </mat-button-toggle>
              <mat-button-toggle id="mat-button-toggle-21" class="mat-button-toggle-checked">
                <button id="mat-button-toggle-21-button" type="button" aria-pressed="true">
                  <mat-icon>crop_16_9</mat-icon><span>16:9</span>
                </button>
              </mat-button-toggle>
              <mat-button-toggle id="mat-button-toggle-22" class="">
                <button id="mat-button-toggle-22-button" type="button" aria-pressed="false">
                  <mat-icon>crop_9_16</mat-icon><span>9:16</span>
                </button>
              </mat-button-toggle>
              <mat-button-toggle id="mat-button-toggle-25" class="">
                <button id="mat-button-toggle-25-button" type="button" aria-pressed="false">
                  <span>x1</span>
                </button>
              </mat-button-toggle>
              <mat-button-toggle id="mat-button-toggle-26" class="mat-button-toggle-checked">
                <button id="mat-button-toggle-26-button" type="button" aria-pressed="true">
                  <span>x2</span>
                </button>
              </mat-button-toggle>
            </flow-prompt-box-settings>
            <script>
              const wireGroup = (ids) => {
                for (const id of ids) {
                  document.getElementById(id + '-button').addEventListener('click', () => {
                    for (const peer of ids) {
                      const wrap = document.getElementById(peer);
                      const btn = document.getElementById(peer + '-button');
                      const active = peer === id;
                      wrap.classList.toggle('mat-button-toggle-checked', active);
                      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
                    }
                  });
                }
              };
              wireGroup(['mat-button-toggle-17', 'mat-button-toggle-18']);
              wireGroup(['mat-button-toggle-21', 'mat-button-toggle-22']);
              wireGroup(['mat-button-toggle-25', 'mat-button-toggle-26']);
            </script>
          </body>
        </html>
        """
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.set_content(html)

                self.assertTrue(await server._flow_select_video_ratio(page, "9:16", timeout_ms=2000))
                self.assertTrue(await server._flow_select_video_output_count(page, timeout_ms=2000))

                states = await page.locator("flow-prompt-box-settings mat-button-toggle").evaluate_all(
                    """els => Object.fromEntries(els.map(el => [
                        el.id,
                        el.classList.contains('mat-button-toggle-checked')
                          && el.querySelector('button').getAttribute('aria-pressed') === 'true'
                    ]))"""
                )
                self.assertFalse(states["mat-button-toggle-17"])  # Image stays unchecked
                self.assertTrue(states["mat-button-toggle-18"])   # Video stays checked
                self.assertFalse(states["mat-button-toggle-21"])  # 16:9 unchecked
                self.assertTrue(states["mat-button-toggle-22"])   # 9:16 checked
                self.assertTrue(states["mat-button-toggle-25"])   # x1 checked
                self.assertFalse(states["mat-button-toggle-26"])  # x2 unchecked
            finally:
                await browser.close()

    async def test_flow_bring_page_to_front_skips_when_hide_render_windows_enabled(self):
        page = MagicMock()
        page.bring_to_front = AsyncMock()

        with patch.object(server.config, "HIDE_RENDER_WINDOWS", True):
            await server._flow_bring_page_to_front(page)
            self.assertEqual(page.bring_to_front.await_count, 0)
            await server._flow_bring_page_to_front(page, force=True)
            self.assertEqual(page.bring_to_front.await_count, 1)

        with patch.object(server.config, "HIDE_RENDER_WINDOWS", False):
            await server._flow_bring_page_to_front(page)
            self.assertEqual(page.bring_to_front.await_count, 2)

    async def test_flow_keep_window_minimized_reminimizes_when_hidden(self):
        context = MagicMock()
        context.new_cdp_session = AsyncMock()
        page = MagicMock(spec=["context"])
        page.context = context

        with patch.object(server, "_minimize_render_window", AsyncMock()) as minimize_mock:
            with patch.object(server.config, "HIDE_RENDER_WINDOWS", False):
                await server._flow_keep_window_minimized(page)
                self.assertEqual(minimize_mock.await_count, 0)

            with patch.object(server.config, "HIDE_RENDER_WINDOWS", True):
                await server._flow_keep_window_minimized(page)
                minimize_mock.assert_awaited_once_with(context, reset_bounds=False)

    async def test_chromium_minimized_flow_multitab_settings_and_hover_stays_minimized(self):
        html = """
        <!doctype html>
        <html>
          <body>
            <style>
              flow-prompt-box-settings { display: none; }
              flow-prompt-box-settings.open { display: block; }
              flow-image-tile { display: block; width: 200px; height: 120px; background: #eee; }
              flow-image-tile .tile-more { display: none; }
              flow-image-tile:hover .tile-more { display: inline-block; }
            </style>
            <flow-image-tile>
              <button class="tile-more" aria-label="Tuỳ chọn khác">
                more_vert
              </button>
              <span id="more-clicks">0</span>
            </flow-image-tile>
            <flow-prompt-box>
              <flow-base-prompt-box>
                <button class="settings-trigger-button" aria-label="Cài đặt">
                  <span class="settings-summary">Video · 9:16 · x1 · 10s</span>
                </button>
              </flow-base-prompt-box>
            </flow-prompt-box>
            <flow-prompt-box-settings>
              <div>
                <button type="button">
                  <span></span><span><span>Omni 1.2 Flash</span></span>
                </button>
              </div>
              <mat-button-toggle id="cat-img">
                <button id="cat-img-button" aria-pressed="false"><mat-icon>image</mat-icon><span>Image</span></button>
              </mat-button-toggle>
              <mat-button-toggle id="cat-vid" class="mat-button-toggle-checked">
                <button id="cat-vid-button" aria-pressed="true"><mat-icon>videocam</mat-icon><span>Video</span></button>
              </mat-button-toggle>
              <mat-button-toggle id="ratio-169">
                <button id="ratio-169-button" aria-pressed="false">16:9 Ngang</button>
              </mat-button-toggle>
              <mat-button-toggle id="ratio-916" class="mat-button-toggle-checked">
                <button id="ratio-916-button" aria-pressed="true">9:16 Dọc</button>
              </mat-button-toggle>
              <mat-button-toggle id="dur-10" class="mat-button-toggle-checked">
                <button id="dur-10-button" aria-pressed="true">10s</button>
              </mat-button-toggle>
              <mat-button-toggle id="cnt-x1" class="mat-button-toggle-checked">
                <button id="cnt-x1-button" aria-pressed="true">x1</button>
              </mat-button-toggle>
              <mat-button-toggle id="cnt-x2">
                <button id="cnt-x2-button" aria-pressed="false">x2</button>
              </mat-button-toggle>
            </flow-prompt-box-settings>
            <script>
              const settings = document.querySelector('flow-prompt-box-settings');
              document.querySelector('.settings-trigger-button').addEventListener('click', () => {
                settings.classList.toggle('open');
              });
              const moreClicks = document.getElementById('more-clicks');
              document.querySelector('.tile-more').addEventListener('click', () => {
                moreClicks.textContent = String(Number(moreClicks.textContent || '0') + 1);
              });
              document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') settings.classList.remove('open');
              });
              const wireGroup = (ids) => {
                for (const id of ids) {
                  document.getElementById(id + '-button').addEventListener('click', () => {
                    for (const peer of ids) {
                      const wrap = document.getElementById(peer);
                      const btn = document.getElementById(peer + '-button');
                      const active = peer === id;
                      wrap.classList.toggle('mat-button-toggle-checked', active);
                      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
                    }
                  });
                }
              };
              wireGroup(['cat-img', 'cat-vid']);
              wireGroup(['ratio-169', 'ratio-916']);
              wireGroup(['cnt-x1', 'cnt-x2']);
            </script>
          </body>
        </html>
        """

        async def _window_state(ctx, page):
            cdp = await ctx.new_cdp_session(page)
            try:
                target = await cdp.send("Browser.getWindowForTarget")
                bounds = await cdp.send("Browser.getWindowBounds", {"windowId": target["windowId"]})
                return bounds["bounds"].get("windowState")
            finally:
                await cdp.detach()

        with tempfile.TemporaryDirectory() as td, \
             patch.object(server.config, "HIDE_RENDER_WINDOWS", True), \
             patch.object(server, "FLOW_VIDEO_STEP_DELAY_MIN_MS", 0), \
             patch.object(server, "FLOW_VIDEO_STEP_DELAY_MAX_MS", 0):
            async with async_playwright() as playwright:
                context = await playwright.chromium.launch_persistent_context(
                    td,
                    headless=False,
                    args=[
                        "--start-minimized",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding",
                    ],
                )
                try:
                    page1 = context.pages[0]
                    await page1.set_content(html)
                    await gateway_browser._minimize_render_window(context, reset_bounds=False)
                    await page1.wait_for_timeout(200)
                    self.assertEqual(await _window_state(context, page1), "minimized")

                    page2 = await context.new_page()
                    await page2.set_content(html)
                    await server._flow_keep_window_minimized(context)
                    await page2.wait_for_timeout(200)
                    self.assertEqual(await _window_state(context, page2), "minimized")

                    for tab in (page1, page2):
                        await server._flow_configure_video_generation(
                            tab, "16:9", 10, "720p", "test-minimized"
                        )
                        self.assertEqual(await _window_state(context, tab), "minimized")
                        ratio_ok = await tab.locator("#ratio-169").evaluate(
                            "el => el.classList.contains('mat-button-toggle-checked')"
                        )
                        video_ok = await tab.locator("#cat-vid").evaluate(
                            "el => el.classList.contains('mat-button-toggle-checked')"
                        )
                        self.assertTrue(ratio_ok)
                        self.assertTrue(video_ok)

                        tile = tab.locator("flow-image-tile").first
                        await server._flow_hover_tile_safely(tab, tile)
                        more_btn = tile.locator("button[aria-label='Tuỳ chọn khác']").first
                        self.assertTrue(await more_btn.is_visible())
                        await more_btn.click(timeout=3000)
                        self.assertEqual(await tab.locator("#more-clicks").text_content(), "1")
                        self.assertEqual(await _window_state(context, tab), "minimized")

                    await page2.close()
                    await page1.wait_for_timeout(150)
                    self.assertEqual(await _window_state(context, page1), "minimized")
                finally:
                    await context.close()

    async def test_flow_find_send_button_prefers_stable_generate_icon_button(self):
        disabled_btn = MagicMock()
        disabled_btn.is_visible = AsyncMock(return_value=True)
        disabled_btn.is_enabled = AsyncMock(return_value=True)
        disabled_btn.get_attribute = AsyncMock(
            side_effect=lambda attr: {
                "type": "submit",
                "aria-label": "Bắt đầu tạo",
                "aria-disabled": "true",
                "class": "generate-icon-button mat-mdc-button-disabled",
            }.get(attr, "")
        )

        ready_btn = MagicMock()
        ready_btn.is_visible = AsyncMock(return_value=True)
        ready_btn.is_enabled = AsyncMock(return_value=True)
        ready_btn.get_attribute = AsyncMock(
            side_effect=lambda attr: {
                "type": "submit",
                "aria-label": "Bắt đầu tạo",
                "aria-disabled": "false",
                "class": "generate-icon-button",
            }.get(attr, "")
        )

        def locator(selector):
            if selector == "flow-base-prompt-box button.generate-icon-button":
                return _FakeLocatorList([disabled_btn, ready_btn])
            return _FakeLocatorList([])

        page = MagicMock()
        page.locator = MagicMock(side_effect=locator)

        with patch.object(server, "_flow_labeled_control", AsyncMock()) as labeled_mock:
            found = await server._flow_find_send_button(page)

        self.assertIs(found, ready_btn)
        self.assertEqual(labeled_mock.await_count, 0)

    async def test_flow_click_send_button_recovers_after_overlay_escape_and_never_clicks_disabled(self):
        # Case A: first click intercepts pointer events; Escape clears it and retry succeeds.
        initial_btn = MagicMock()
        initial_btn.scroll_into_view_if_needed = AsyncMock()
        initial_btn.click = AsyncMock(
            side_effect=RuntimeError(
                "Locator.click: Timeout 10000ms exceeded.\nCall log:\n  - subtree intercepts pointer events"
            )
        )
        initial_btn.is_visible = AsyncMock(return_value=True)
        initial_btn.is_enabled = AsyncMock(return_value=True)
        initial_btn.get_attribute = AsyncMock(return_value="false")

        refreshed_btn = MagicMock()
        refreshed_btn.scroll_into_view_if_needed = AsyncMock()
        refreshed_btn.click = AsyncMock()
        refreshed_btn.is_visible = AsyncMock(return_value=True)
        refreshed_btn.is_enabled = AsyncMock(return_value=True)
        refreshed_btn.get_attribute = AsyncMock(return_value="false")

        page = MagicMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        with patch.object(server, "_flow_raise_if_credit_exhausted", AsyncMock()), \
             patch.object(server, "_flow_find_send_button", AsyncMock(return_value=refreshed_btn)):
            await server._flow_click_send_button(page, initial_btn, "prompt text")

        page.keyboard.press.assert_awaited_with("Escape")
        refreshed_btn.click.assert_awaited_once()

        # Case B: disabled button must raise instead of force-clicking / DOM-clicking.
        disabled_btn = MagicMock()
        disabled_btn.scroll_into_view_if_needed = AsyncMock()
        disabled_btn.click = AsyncMock(
            side_effect=RuntimeError("Locator.click: Timeout 10000ms exceeded.\nCall log:\n  - element is not enabled")
        )
        disabled_btn.evaluate = AsyncMock()
        disabled_btn.is_visible = AsyncMock(return_value=True)
        disabled_btn.is_enabled = AsyncMock(return_value=False)
        disabled_btn.get_attribute = AsyncMock(return_value="true")

        page_disabled = MagicMock()
        page_disabled.keyboard = MagicMock()
        page_disabled.keyboard.press = AsyncMock()
        page_disabled.wait_for_timeout = AsyncMock()

        with patch.object(server, "_flow_raise_if_credit_exhausted", AsyncMock()), \
             patch.object(server, "_flow_find_send_button", AsyncMock(return_value=None)):
            with self.assertRaises(RuntimeError):
                await server._flow_click_send_button(page_disabled, disabled_btn, "prompt text")

        self.assertEqual(disabled_btn.evaluate.await_count, 0)

    async def test_chromium_flow_click_send_button_recovers_when_cdk_overlay_occludes_submit(self):
        html = """
        <!doctype html>
        <html>
          <body>
            <style>
              .cdk-overlay-container {
                position: fixed;
                inset: 0;
                z-index: 1000;
                pointer-events: none;
              }
              .cdk-overlay-pane {
                position: fixed;
                inset: 0;
                background: rgba(0, 0, 0, 0.05);
                pointer-events: auto;
              }
              .cdk-overlay-pane.hidden {
                display: none;
              }
            </style>
            <flow-base-prompt-box>
              <button type="submit" class="generate-icon-button" aria-label="Bắt đầu tạo">
                arrow_forward
              </button>
            </flow-base-prompt-box>
            <span id="submit-count">0</span>
            <div class="cdk-overlay-container">
              <div class="cdk-overlay-pane" id="pane">Overlay</div>
            </div>
            <script>
              const btn = document.querySelector('button.generate-icon-button');
              const out = document.getElementById('submit-count');
              const pane = document.getElementById('pane');
              btn.addEventListener('click', () => {
                out.textContent = String(Number(out.textContent || '0') + 1);
              });
              document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape' && !pane.hasAttribute('data-sticky')) {
                  pane.classList.add('hidden');
                }
              });
            </script>
          </body>
        </html>
        """
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.set_content(html)

                # Subcase 1: click fails once (simulated timeout before Escape clears overlay),
                # Escape hides .cdk-overlay-pane, and real Playwright retry click succeeds.
                send_btn = await server._flow_find_send_button(page)
                self.assertIsNotNone(send_btn)
                orig_click = send_btn.click
                first_call = {"done": False}

                async def _fail_first_then_real_click(**kwargs):
                    if not first_call["done"]:
                        first_call["done"] = True
                        raise RuntimeError(
                            "Locator.click: Timeout 10000ms exceeded.\nCall log:\n"
                            "  - <div class=\"cdk-overlay-pane\">Overlay</div> intercepts pointer events"
                        )
                    return await orig_click(**kwargs)

                with patch.object(send_btn, "click", side_effect=_fail_first_then_real_click), \
                     patch.object(server, "_flow_find_send_button", AsyncMock(return_value=send_btn)):
                    await server._flow_click_send_button(page, send_btn, "prompt")
                self.assertEqual(await page.locator("#submit-count").text_content(), "1")

                # Subcase 2: sticky overlay stays covering enabled button even after Escape -> DOM el.click() succeeds.
                await page.locator("#pane").evaluate(
                    "el => { el.setAttribute('data-sticky', '1'); el.classList.remove('hidden'); }"
                )
                send_btn2 = await server._flow_find_send_button(page)
                self.assertIsNotNone(send_btn2)
                intercept_err = RuntimeError(
                    "Locator.click: Timeout 10000ms exceeded.\nCall log:\n"
                    "  - <div class=\"cdk-overlay-pane\">Overlay</div> intercepts pointer events"
                )
                with patch.object(send_btn2, "click", AsyncMock(side_effect=intercept_err)), \
                     patch.object(server, "_flow_find_send_button", AsyncMock(return_value=send_btn2)):
                    await server._flow_click_send_button(page, send_btn2, "prompt")
                self.assertEqual(await page.locator("#submit-count").text_content(), "2")
            finally:
                await browser.close()

    def test_format_flow_error_preserves_playwright_call_log_tail(self):
        long_button_tag = (
            '<button type="submit" maticonbutton="" flow-icon-button="" cdkoverlayorigin="" '
            'aria-label="Bắt đầu tạo" _ngcontent-ng-c1995078467="" '
            'class="mdc-icon-button mat-mdc-icon-button mat-mdc-button-base generate-icon-button '
            + ("extra-cls " * 30)
            + '">'
        )
        exc = RuntimeError(
            "Locator.click: Timeout 10000ms exceeded.\n"
            "Call log:\n"
            "  - waiting for locator(\"button, [role='button'], [role='menuitem'], [role='option']\").nth(29)\n"
            f"    - locator resolved to {long_button_tag}\n"
            "  - attempting click action\n"
            "  - <div class=\"cdk-overlay-pane\">Backdrop</div> intercepts pointer events\n"
        )
        formatted = server._format_flow_error(exc, limit=500)
        self.assertLessEqual(len(formatted), 500)
        self.assertTrue(formatted.startswith("Locator.click: Timeout 10000ms exceeded."))
        self.assertIn("intercepts pointer events", formatted)


if __name__ == "__main__":
    unittest.main()
