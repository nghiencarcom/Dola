import re
import unittest
from unittest.mock import AsyncMock, MagicMock

from patchright.async_api import async_playwright

import server


class _FakeDurationSlider:
    def __init__(
        self,
        *,
        initial_value: int = 5,
        minimum: int = 0,
        maximum: int = 12,
        step: int = 1,
        in_settings: bool = True,
        ignore_home: bool = True,
        keys_enabled: bool = True,
        fill_enabled: bool = True,
        js_setter_enabled: bool = True,
        click_target_value: int | None = None,
        lag_display_on_keys: bool = False,
        label_prefix: str = "Độ dài",
        label_unit: str = "giây",
    ):
        self.dom_value = initial_value
        self.initial_attr_value = str(initial_value)
        self.minimum = minimum
        self.maximum = maximum
        self.step = step
        self.in_settings = in_settings
        self.ignore_home = ignore_home
        self.keys_enabled = keys_enabled
        self.fill_enabled = fill_enabled
        self.js_setter_enabled = js_setter_enabled
        self.click_target_value = click_target_value
        self.lag_display_on_keys = lag_display_on_keys
        self.label_prefix = label_prefix
        self.label_unit = label_unit
        self.displayed_seconds = initial_value + 3
        self.pressed_keys: list[str] = []
        self.fill_calls: list[str] = []
        self.setter_calls: list[int] = []
        self.focused = False

    async def is_visible(self):
        return True

    async def focus(self):
        self.focused = True

    async def press(self, key: str, timeout=None):
        self.pressed_keys.append(key)
        if key == "Home":
            if not self.ignore_home:
                self.dom_value = self.minimum
                self.displayed_seconds = self.dom_value + 3
            return
        if not self.keys_enabled:
            return
        if key == "ArrowRight":
            self.dom_value = min(self.maximum, self.dom_value + self.step)
        elif key == "ArrowLeft":
            self.dom_value = max(self.minimum, self.dom_value - self.step)
        if not self.lag_display_on_keys:
            self.displayed_seconds = self.dom_value + 3

    async def fill(self, value: str, timeout=None):
        self.fill_calls.append(value)
        if not self.fill_enabled:
            raise RuntimeError("fill blocked")
        self.dom_value = max(self.minimum, min(self.maximum, int(float(value))))
        self.displayed_seconds = self.dom_value + 3

    async def bounding_box(self):
        return {"x": 100.0, "y": 200.0, "width": 240.0, "height": 24.0}

    async def get_attribute(self, name: str):
        # Reproduce real Angular Material <input type="range"> behavior:
        # aria-valuenow is missing and HTML value attribute stays stale.
        if name == "value":
            return self.initial_attr_value
        return None

    async def evaluate(self, script: str, arg=None):
        if "HTMLInputElement.prototype" in script:
            self.setter_calls.append(int(arg))
            if self.js_setter_enabled:
                self.dom_value = max(self.minimum, min(self.maximum, int(arg)))
                self.displayed_seconds = self.dom_value + 3
            return None
        return {
            "tag": "input",
            "type": "range",
            "label": "",
            "valueText": str(self.dom_value),
            "ariaValuenow": "",
            "domValue": str(self.dom_value),
            "min": str(self.minimum),
            "max": str(self.maximum),
            "step": str(self.step),
            "inSettings": self.in_settings,
            "context": f"{self.label_prefix}\n{self.displayed_seconds} {self.label_unit}",
        }


class _FakeLocator:
    def __init__(self, items):
        self._items = list(items)

    async def count(self):
        return len(self._items)

    def nth(self, index: int):
        return self._items[index]

    async def evaluate_all(self, script: str):
        return []


class _FakeDiscreteControl:
    def __init__(self, label: str, *, context_text: str = "Độ dài", selected: bool = False, in_settings: bool = True):
        self.label = label
        self.context_text = context_text
        self.selected = selected
        self.in_settings = in_settings
        self.clicked = False
        self.locator = MagicMock(return_value=_FakeLocator([]))

    async def is_visible(self):
        return True

    async def is_enabled(self):
        return True

    async def inner_text(self, timeout=None):
        return self.label

    async def get_attribute(self, name: str):
        if name == "aria-pressed":
            return "true" if self.selected else "false"
        if name == "class":
            return "mat-button-toggle-checked" if self.selected else ""
        return ""

    async def evaluate(self, script: str):
        if "element.tagName.toLowerCase()" in script:
            return "button"
        return {"inSettings": self.in_settings, "text": self.context_text}

    async def click(self, timeout=None, force=False):
        self.clicked = True
        self.selected = True


def _make_fake_page(*, sliders=None, discrete_controls=None):
    sliders = list(sliders or [])
    discrete_controls = list(discrete_controls or [])

    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    page.mouse = MagicMock()

    async def _mouse_click(x: float, y: float):
        for slider in sliders:
            if slider.click_target_value is not None:
                slider.dom_value = slider.click_target_value
                slider.displayed_seconds = slider.dom_value + 3
                return
            ratio = max(0.0, min(1.0, (x - 100.0) / 240.0))
            slider.dom_value = round(slider.minimum + ratio * (slider.maximum - slider.minimum))
            slider.displayed_seconds = slider.dom_value + 3

    page.mouse.click = AsyncMock(side_effect=_mouse_click)

    def _locator(selector: str):
        if "input[type='range']" in selector:
            if "flow-prompt-box-settings" in selector:
                return _FakeLocator([s for s in sliders if s.in_settings])
            return _FakeLocator(sliders)
        if "flow-prompt-box-settings" in selector:
            return _FakeLocator([c for c in discrete_controls if c.in_settings])
        return _FakeLocator(discrete_controls)

    page.locator = MagicMock(side_effect=_locator)
    return page


class FlowVideoDurationUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_unsupported_durations(self):
        page = _make_fake_page()
        self.assertFalse(await server._flow_select_video_duration(page, 4))
        self.assertFalse(await server._flow_select_video_duration(page, 16))
        page.locator.assert_not_called()

    async def test_returns_true_immediately_when_slider_already_at_target(self):
        slider_5s = _FakeDurationSlider(initial_value=2)
        page_5s = _make_fake_page(sliders=[slider_5s])
        self.assertTrue(await server._flow_select_video_duration(page_5s, 5))
        self.assertFalse(slider_5s.focused)
        self.assertEqual(slider_5s.pressed_keys, [])

        slider_10s = _FakeDurationSlider(initial_value=7)
        page_10s = _make_fake_page(sliders=[slider_10s])
        self.assertTrue(await server._flow_select_video_duration(page_10s, 10))
        self.assertFalse(slider_10s.focused)
        self.assertEqual(slider_10s.pressed_keys, [])

    async def test_selects_5s_from_default_8s_via_arrow_left_without_home(self):
        slider = _FakeDurationSlider(initial_value=5, ignore_home=True)
        page = _make_fake_page(sliders=[slider])

        result = await server._flow_select_video_duration(page, 5, task_id="task-5s")

        self.assertTrue(result)
        self.assertEqual(slider.dom_value, 2)
        self.assertEqual(slider.displayed_seconds, 5)
        self.assertNotIn("Home", slider.pressed_keys)
        self.assertEqual(slider.pressed_keys, ["ArrowLeft", "ArrowLeft", "ArrowLeft"])

    async def test_selects_10s_from_default_8s_via_arrow_right_without_home(self):
        slider = _FakeDurationSlider(initial_value=5, ignore_home=True)
        page = _make_fake_page(sliders=[slider])

        result = await server._flow_select_video_duration(page, 10, task_id="task-10s")

        self.assertTrue(result)
        self.assertEqual(slider.dom_value, 7)
        self.assertEqual(slider.displayed_seconds, 10)
        self.assertNotIn("Home", slider.pressed_keys)
        self.assertEqual(slider.pressed_keys, ["ArrowRight", "ArrowRight"])

    async def test_selects_5s_and_10s_starting_from_15s(self):
        slider_to_5 = _FakeDurationSlider(initial_value=12, ignore_home=True)
        self.assertTrue(
            await server._flow_select_video_duration(_make_fake_page(sliders=[slider_to_5]), 5)
        )
        self.assertEqual(slider_to_5.dom_value, 2)
        self.assertEqual(slider_to_5.displayed_seconds, 5)
        self.assertEqual(slider_to_5.pressed_keys, ["ArrowLeft"] * 10)

        slider_to_10 = _FakeDurationSlider(initial_value=12, ignore_home=True)
        self.assertTrue(
            await server._flow_select_video_duration(_make_fake_page(sliders=[slider_to_10]), 10)
        )
        self.assertEqual(slider_to_10.dom_value, 7)
        self.assertEqual(slider_to_10.displayed_seconds, 10)
        self.assertEqual(slider_to_10.pressed_keys, ["ArrowLeft"] * 5)

    async def test_refuses_false_success_when_dom_value_changes_but_displayed_label_lags(self):
        slider = _FakeDurationSlider(
            initial_value=5,
            lag_display_on_keys=True,
            fill_enabled=True,
        )
        # Simulate stale label showing "10 giây" after keys move dom_value to 2.
        slider.displayed_seconds = 8
        page = _make_fake_page(sliders=[slider])

        result = await server._flow_select_video_duration(page, 5)

        self.assertTrue(result)
        self.assertEqual(slider.dom_value, 2)
        self.assertEqual(slider.displayed_seconds, 5)
        self.assertEqual(slider.fill_calls, ["2"])

    async def test_falls_back_through_fill_js_setter_and_track_click(self):
        # Case A: arrow keys blocked -> fill() succeeds
        slider_fill = _FakeDurationSlider(initial_value=5, keys_enabled=False, fill_enabled=True)
        self.assertTrue(
            await server._flow_select_video_duration(_make_fake_page(sliders=[slider_fill]), 5)
        )
        self.assertEqual(slider_fill.dom_value, 2)
        self.assertEqual(slider_fill.fill_calls, ["2"])
        self.assertEqual(slider_fill.setter_calls, [])

        # Case B: arrow keys and fill() blocked -> JS setter succeeds
        slider_js = _FakeDurationSlider(
            initial_value=5,
            keys_enabled=False,
            fill_enabled=False,
            js_setter_enabled=True,
        )
        self.assertTrue(
            await server._flow_select_video_duration(_make_fake_page(sliders=[slider_js]), 10)
        )
        self.assertEqual(slider_js.dom_value, 7)
        self.assertEqual(slider_js.setter_calls, [7])

        # Case C: arrow keys, fill(), and JS setter ineffective -> track click succeeds
        slider_click = _FakeDurationSlider(
            initial_value=5,
            keys_enabled=False,
            fill_enabled=False,
            js_setter_enabled=False,
        )
        page_click = _make_fake_page(sliders=[slider_click])
        self.assertTrue(await server._flow_select_video_duration(page_click, 5))
        self.assertEqual(slider_click.dom_value, 2)
        self.assertEqual(slider_click.displayed_seconds, 5)
        page_click.mouse.click.assert_awaited_once()

    async def test_discrete_button_fallback_when_no_slider_exists(self):
        btn_5 = _FakeDiscreteControl("5s")
        btn_10 = _FakeDiscreteControl("10 giây")
        page = _make_fake_page(sliders=[], discrete_controls=[btn_5, btn_10])

        self.assertTrue(await server._flow_select_video_duration(page, 5))
        self.assertTrue(btn_5.clicked)
        self.assertFalse(btn_10.clicked)

        self.assertTrue(await server._flow_select_video_duration(page, 10))
        self.assertTrue(btn_10.clicked)


class FlowVideoDurationChromiumTests(unittest.IsolatedAsyncioTestCase):
    async def test_chromium_angular_material_slider_blocks_home_and_keeps_stale_attr(self):
        html = """
        <!doctype html>
        <html>
          <body>
            <flow-prompt-box-settings>
              <div class="duration-row">
                <span>Độ dài</span>
                <span id="dur-label">8 giây</span>
                <input
                  id="dur-slider"
                  type="range"
                  min="0"
                  max="12"
                  step="1"
                  value="5"
                  aria-valuetext="5"
                />
              </div>
            </flow-prompt-box-settings>
            <script>
              const slider = document.getElementById('dur-slider');
              const label = document.getElementById('dur-label');
              slider.addEventListener('keydown', (event) => {
                if (event.key === 'Home' || event.key === 'End') {
                  event.preventDefault();
                }
              });
              slider.addEventListener('input', () => {
                slider.setAttribute('aria-valuetext', slider.value);
                label.textContent = (Number(slider.value) + 3) + ' giây';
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

                for target_seconds in (5, 10, 8, 15, 5):
                    selected = await server._flow_select_video_duration(
                        page,
                        target_seconds,
                        task_id=f"chromium-{target_seconds}s",
                    )
                    self.assertTrue(selected, f"Expected {target_seconds}s selection to succeed")
                    dom_value = await page.locator("#dur-slider").evaluate("el => el.value")
                    attr_value = await page.locator("#dur-slider").get_attribute("value")
                    label_text = (await page.locator("#dur-label").inner_text()).strip()
                    self.assertEqual(dom_value, str(target_seconds - 3))
                    self.assertEqual(attr_value, "5")
                    self.assertEqual(label_text, f"{target_seconds} giây")
            finally:
                await browser.close()

    async def test_chromium_slider_with_arrow_keys_blocked_uses_fallback_end_to_end(self):
        html = """
        <!doctype html>
        <html>
          <body>
            <flow-prompt-box-settings>
              <div class="duration-row">
                <span>Độ dài</span>
                <span id="dur-label">8 giây</span>
                <input
                  id="dur-slider"
                  type="range"
                  min="0"
                  max="12"
                  step="1"
                  value="5"
                  aria-valuetext="5"
                />
              </div>
            </flow-prompt-box-settings>
            <script>
              const slider = document.getElementById('dur-slider');
              const label = document.getElementById('dur-label');
              slider.addEventListener('keydown', (event) => {
                if (['Home', 'End', 'ArrowLeft', 'ArrowRight'].includes(event.key)) {
                  event.preventDefault();
                }
              });
              slider.addEventListener('input', () => {
                slider.setAttribute('aria-valuetext', slider.value);
                label.textContent = (Number(slider.value) + 3) + ' giây';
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

                for target_seconds in (5, 10):
                    selected = await server._flow_select_video_duration(
                        page,
                        target_seconds,
                        task_id=f"chromium-blocked-keys-{target_seconds}s",
                    )
                    self.assertTrue(selected, f"Expected fallback for {target_seconds}s to succeed")
                    dom_value = await page.locator("#dur-slider").evaluate("el => el.value")
                    label_text = (await page.locator("#dur-label").inner_text()).strip()
                    self.assertEqual(dom_value, str(target_seconds - 3))
                    self.assertEqual(label_text, f"{target_seconds} giây")
            finally:
                await browser.close()


if __name__ == "__main__":
    unittest.main()
