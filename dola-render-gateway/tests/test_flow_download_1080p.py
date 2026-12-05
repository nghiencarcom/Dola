import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from patchright.async_api import async_playwright

import server


class _FakeLocatorList:
    def __init__(self, items):
        self._items = list(items)

    async def count(self):
        return len(self._items)

    def nth(self, index: int):
        return self._items[index]


class _FakeExpectDownload:
    def __init__(self, data: bytes = b"fake-1080p-mp4"):
        self._data = data
        self.value = self._resolve()

    async def _resolve(self):
        download = MagicMock()

        async def _save_as(dst):
            Path(dst).write_bytes(self._data)

        download.save_as = AsyncMock(side_effect=_save_as)
        return download

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_mock_page():
    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    page.bring_to_front = AsyncMock()
    page.keyboard = MagicMock()
    page.keyboard.press = AsyncMock()
    page.locator = MagicMock(return_value=_FakeLocatorList([]))
    page.expect_download = MagicMock(side_effect=lambda **kwargs: _FakeExpectDownload())
    return page


class FlowDownload1080pUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_video_1080p_re_hovers_card_when_stale_more_control_hidden(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            stale_more = MagicMock()
            stale_more.is_visible = AsyncMock(return_value=False)
            stale_more.is_enabled = AsyncMock(return_value=True)
            stale_more.count = AsyncMock(return_value=0)
            stale_more.click = AsyncMock(side_effect=TimeoutError("Timeout 10000ms exceeded"))

            live_more = MagicMock()
            live_more.is_visible = AsyncMock(return_value=True)
            live_more.is_enabled = AsyncMock(return_value=True)
            live_more.click = AsyncMock()

            download_control = MagicMock()
            download_control.click = AsyncMock()
            download_control.hover = AsyncMock()

            quality_control = MagicMock()
            quality_control.is_visible = AsyncMock(return_value=True)
            quality_control.is_enabled = AsyncMock(return_value=True)
            quality_control.click = AsyncMock()

            card = MagicMock()
            page = _make_mock_page()
            card_menu_mock = AsyncMock(return_value=live_more)

            with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                 patch.object(server.config, "PUBLIC_BASE", "https://seedance.example.com"), \
                 patch.object(server, "_flow_video_card_menu", card_menu_mock), \
                 patch.object(server, "_flow_video_step_pause", AsyncMock()), \
                 patch.object(
                     server,
                     "_flow_labeled_control_in_active_overlay",
                     AsyncMock(side_effect=[download_control, quality_control]),
                 ), \
                 patch.object(server, "_flow_video_dimensions", return_value=(1920, 1080)):
                result = await server._flow_download_video_1080p(
                    page, "task-rehover", stale_more, card=card
                )

            card_menu_mock.assert_awaited_once_with(page, card)
            stale_more.click.assert_not_awaited()
            live_more.click.assert_awaited_once()
            self.assertEqual(result["width"], 1920)
            self.assertEqual(result["height"], 1080)
            self.assertTrue((Path(tmpdir) / "flow-task-rehover-1080p.mp4").is_file())

    async def test_download_video_1080p_re_hovers_card_on_attempt_2_after_escape(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            more_1 = MagicMock()
            more_1.is_visible = AsyncMock(return_value=True)
            more_1.is_enabled = AsyncMock(return_value=True)
            more_1.click = AsyncMock()

            more_2 = MagicMock()
            more_2.is_visible = AsyncMock(return_value=True)
            more_2.is_enabled = AsyncMock(return_value=True)
            more_2.click = AsyncMock()

            download_control = MagicMock()
            download_control.click = AsyncMock()
            download_control.hover = AsyncMock()

            quality_control = MagicMock()
            quality_control.is_visible = AsyncMock(return_value=True)
            quality_control.is_enabled = AsyncMock(return_value=True)
            quality_control.click = AsyncMock()

            card = MagicMock()
            page = _make_mock_page()
            card_menu_mock = AsyncMock(side_effect=[more_1, more_2])
            # Attempt 1 fails because download_control is missing; attempt 2 succeeds.
            overlay_mock = AsyncMock(side_effect=[None, download_control, quality_control])

            with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                 patch.object(server.config, "PUBLIC_BASE", "https://seedance.example.com"), \
                 patch.object(server, "_flow_video_card_menu", card_menu_mock), \
                 patch.object(server, "_flow_video_step_pause", AsyncMock()), \
                 patch.object(server, "_flow_labeled_control_in_active_overlay", overlay_mock), \
                 patch.object(server, "_flow_video_dimensions", return_value=(1080, 1920)):
                result = await server._flow_download_video_1080p(
                    page, "task-attempt2", more_1, card=card
                )

            self.assertEqual(card_menu_mock.await_count, 2)
            page.keyboard.press.assert_any_await("Escape")
            more_1.click.assert_awaited_once()
            more_2.click.assert_awaited_once()
            self.assertEqual(result["width"], 1080)
            self.assertEqual(result["height"], 1920)

    async def test_download_video_1080p_recovers_when_initial_more_control_is_none_but_card_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            live_more = MagicMock()
            live_more.is_visible = AsyncMock(return_value=True)
            live_more.is_enabled = AsyncMock(return_value=True)
            live_more.click = AsyncMock()

            download_control = MagicMock()
            download_control.click = AsyncMock()
            download_control.hover = AsyncMock()

            quality_control = MagicMock()
            quality_control.is_visible = AsyncMock(return_value=True)
            quality_control.is_enabled = AsyncMock(return_value=True)
            quality_control.click = AsyncMock()

            card = MagicMock()
            page = _make_mock_page()
            card_menu_mock = AsyncMock(return_value=live_more)

            with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                 patch.object(server.config, "PUBLIC_BASE", "https://seedance.example.com"), \
                 patch.object(server, "_flow_video_card_menu", card_menu_mock), \
                 patch.object(server, "_flow_video_step_pause", AsyncMock()), \
                 patch.object(
                     server,
                     "_flow_labeled_control_in_active_overlay",
                     AsyncMock(side_effect=[download_control, quality_control]),
                 ), \
                 patch.object(server, "_flow_video_dimensions", return_value=(1920, 1080)):
                result = await server._flow_download_video_1080p(
                    page, "task-none-more", None, card=card
                )

            card_menu_mock.assert_awaited_once_with(page, card)
            live_more.click.assert_awaited_once()
            self.assertEqual(result["resolution"], "1080p")

    async def test_video_card_menu_uses_safe_hover_and_mouseenter_fallback(self):
        menu_state = {"visible": False}

        more_btn = MagicMock()
        more_btn.is_visible = AsyncMock(side_effect=lambda: menu_state["visible"])
        more_btn.is_enabled = AsyncMock(return_value=True)

        card = MagicMock()
        card.locator = MagicMock(return_value=_FakeLocatorList([more_btn]))

        async def _eval_mouseenter(script: str):
            if "mouseenter" in script:
                menu_state["visible"] = True

        card.evaluate = AsyncMock(side_effect=_eval_mouseenter)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.locator = MagicMock(return_value=_FakeLocatorList([]))

        hover_mock = AsyncMock()
        with patch.object(server, "_flow_hover_tile_safely", hover_mock):
            result = await server._flow_video_card_menu(page, card)

        hover_mock.assert_awaited_once_with(page, card)
        card.evaluate.assert_awaited_once()
        self.assertIs(result, more_btn)


class FlowDownload1080pChromiumTests(unittest.IsolatedAsyncioTestCase):
    async def test_chromium_hover_only_more_button_re_hovers_and_downloads_1080p(self):
        html = """
        <!doctype html>
        <html>
          <head>
            <style>
              body { margin: 0; padding: 40px; font-family: sans-serif; }
              #away { width: 120px; height: 40px; margin-bottom: 40px; background: #eee; }
              flow-video-tile {
                display: block;
                position: relative;
                width: 320px;
                height: 180px;
                background: #222;
                color: #fff;
              }
              .more-btn {
                display: none;
                position: absolute;
                top: 12px;
                right: 12px;
                padding: 6px 10px;
              }
              flow-video-tile.hovered .more-btn {
                display: inline-block;
              }
              .cdk-overlay-pane {
                position: fixed;
                top: 120px;
                left: 360px;
                background: #fff;
                border: 1px solid #ccc;
                padding: 8px;
              }
            </style>
          </head>
          <body>
            <div id="away">Away area</div>
            <flow-video-tile id="tile">
              <video src="blob:https://flow.google.com/fake-preview"></video>
              <button type="button" class="more-btn" aria-label="Tuỳ chọn khác">⋮</button>
            </flow-video-tile>
            <div class="cdk-overlay-container" id="overlay-root"></div>
            <script>
              const tile = document.getElementById('tile');
              const moreBtn = tile.querySelector('.more-btn');
              const overlayRoot = document.getElementById('overlay-root');

              tile.addEventListener('mouseenter', () => tile.classList.add('hovered'));
              tile.addEventListener('mouseover', () => tile.classList.add('hovered'));
              tile.addEventListener('mouseleave', () => tile.classList.remove('hovered'));
              document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') {
                  tile.classList.remove('hovered');
                  overlayRoot.innerHTML = '';
                }
              });

              moreBtn.addEventListener('click', () => {
                overlayRoot.innerHTML = `
                  <div class="cdk-overlay-pane">
                    <button type="button" role="menuitem" id="dl-menu">Tải xuống</button>
                  </div>
                `;
                document.getElementById('dl-menu').addEventListener('click', () => {
                  const sub = document.createElement('div');
                  sub.className = 'cdk-overlay-pane';
                  sub.innerHTML = `<button type="button" role="menuitem" id="dl-1080">1080p</button>`;
                  overlayRoot.appendChild(sub);
                  document.getElementById('dl-1080').addEventListener('click', () => {
                    const blob = new Blob(['fake-1080p-video-bytes'], { type: 'video/mp4' });
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement('a');
                    a.href = url;
                    a.download = 'flow-1080p.mp4';
                    document.body.appendChild(a);
                    a.click();
                  });
                });
              });
            </script>
          </body>
        </html>
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(accept_downloads=True)
                    page = await context.new_page()
                    await page.set_content(html)

                    tile = page.locator("flow-video-tile#tile")
                    stale_more = tile.locator(server.FLOW_VIDEO_MORE_SELECTOR).first
                    # Move mouse away so the hover-only button is hidden, reproducing bf256c5de2664947a37dca3b0bc10730.
                    await page.locator("#away").hover()
                    self.assertFalse(await stale_more.is_visible())

                    with patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
                         patch.object(server.config, "PUBLIC_BASE", "https://seedance.example.com"), \
                         patch.object(server, "_flow_video_step_pause", AsyncMock()), \
                         patch.object(server, "_flow_video_dimensions", return_value=(1920, 1080)):
                        result = await server._flow_download_video_1080p(
                            page, "chromium-1080p", stale_more, card=tile
                        )

                    self.assertEqual(result["width"], 1920)
                    self.assertEqual(result["height"], 1080)
                    self.assertEqual(result["resolution"], "1080p")
                    out_file = Path(tmpdir) / "flow-chromium-1080p-1080p.mp4"
                    self.assertTrue(out_file.is_file())
                    self.assertEqual(out_file.read_bytes(), b"fake-1080p-video-bytes")
                finally:
                    await browser.close()


if __name__ == "__main__":
    unittest.main()
