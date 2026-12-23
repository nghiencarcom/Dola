import tempfile
import unittest
from pathlib import Path

from patchright.async_api import async_playwright

import muse_batch
import server


class RenderFallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_refresh_only_same_confirmed_conversation(self):
        url = "https://muse.ai/thread/7201d17d-736b-4267-a2c7-3c97ed4cf10a"
        check = muse_batch._should_refresh_empty_thread
        for kind, when in [("image", 90), ("video", 210)]:
            self.assertTrue(check(kind, 0, when, 60, url, url, False))
            self.assertFalse(check(kind, 0, when, 60, url, url + "a", False))
            self.assertFalse(check(kind, 0, when, 60, url, url, True))
            self.assertFalse(check(kind, 2, 500, 60, url, url, False))
            self.assertFalse(check(kind, 1, 500, 20, url, url, False))

    async def test_browser_fallbacks(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page(accept_downloads=True)
                await page.set_content("""
                    <button aria-label="Add ingredients to the prompt box">+</button>
                    <flow-base-prompt-box><flow-ingredient-bar>
                    <flow-ingredient-chip>A</flow-ingredient-chip>
                    <flow-ingredient-chip>B</flow-ingredient-chip>
                    </flow-ingredient-bar></flow-base-prompt-box>
                """)
                self.assertIsNotNone(await server._flow_find_add_image_control(page))
                self.assertEqual(await server._flow_prompt_reference_count(page), 2)
                await page.set_content("""
                    <div role="dialog" aria-modal="true">
                      <button aria-label="More options" aria-controls="actions"
                              onclick="document.querySelector('#actions').hidden=false">...</button>
                      <div id="actions" role="menu" hidden>
                        <a role="menuitem" download="result.png"
                           href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=">Save</a>
                      </div>
                    </div>
                """)
                with tempfile.TemporaryDirectory() as folder:
                    url = await muse_batch._save_viewer_download(page, "sample", "image", folder)
                    self.assertEqual(url, "/videos/muse/sample.png")
                    self.assertTrue((Path(folder) / "muse/sample.png").read_bytes().startswith(b"\x89PNG"))
            finally:
                await browser.close()
