import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import server


class _FakeControl:
    def __init__(self, *, visible=True, enabled=True, text="", attrs=None, on_click=None):
        self.visible = visible
        self.enabled = enabled
        self.text = text
        self.attrs = dict(attrs or {})
        self.on_click = on_click
        self.clicks = 0

    async def count(self):
        return 1

    async def is_visible(self):
        return self.visible

    async def is_enabled(self):
        return self.enabled

    async def inner_text(self, **kwargs):
        return self.text

    async def get_attribute(self, name):
        return self.attrs.get(name, "")

    async def click(self, **kwargs):
        self.clicks += 1
        if self.on_click:
            self.on_click(self.clicks)


class _FakeLocatorList:
    def __init__(self, items):
        self.items = list(items)

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def first(self):
        return self.items[0] if self.items else _EmptyLocator()

    @property
    def last(self):
        return self.items[-1] if self.items else _EmptyLocator()


class _EmptyLocator:
    async def count(self):
        return 0

    async def is_visible(self):
        return False

    async def is_enabled(self):
        return False

    def locator(self, _selector):
        return self

    @property
    def first(self):
        return self


class _FakeToggle:
    def __init__(self, *, icon_text, label_text, checked=False, on_activate=None):
        self.icon_text = icon_text
        self.label_text = label_text
        self.checked = checked
        self.on_activate = on_activate
        self.button_clicks = 0

    async def is_visible(self):
        return True

    async def inner_text(self, **kwargs):
        return self.label_text

    async def get_attribute(self, name):
        if name == "aria-checked":
            return "true" if self.checked else "false"
        if name == "class":
            return "mat-button-toggle-checked" if self.checked else ""
        return ""

    def locator(self, selector):
        if selector == "mat-icon":
            return _FakeLocatorList([_FakeControl(text=self.icon_text)])
        if selector == "button":
            def handle_click(_clicks):
                self.button_clicks += 1
                self.checked = True
                if self.on_activate:
                    self.on_activate()

            return _FakeLocatorList(
                [_FakeControl(text=self.label_text, on_click=handle_click)]
            )
        return _EmptyLocator()


class FlowImageConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_settings_category_image_scopes_to_settings_and_switches_from_video(self):
        stray_sidebar_icon = _FakeControl(text="image")
        video_toggle = _FakeToggle(icon_text="videocam", label_text="Video", checked=True)

        def deactivate_video():
            video_toggle.checked = False

        image_toggle = _FakeToggle(
            icon_text="image",
            label_text="Hình ảnh",
            checked=False,
            on_activate=deactivate_video,
        )

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        def locator(selector):
            if selector == "flow-prompt-box-settings mat-button-toggle":
                return _FakeLocatorList([image_toggle, video_toggle])
            if selector == 'xpath=//mat-icon[text()="image"]':
                return _FakeLocatorList([stray_sidebar_icon])
            return _EmptyLocator()

        page.locator = MagicMock(side_effect=locator)

        ok = await server._flow_select_settings_category(page, "image")
        self.assertTrue(ok)
        self.assertTrue(image_toggle.checked)
        self.assertFalse(video_toggle.checked)
        self.assertEqual(image_toggle.button_clicks, 1)
        self.assertEqual(stray_sidebar_icon.clicks, 0)

    async def test_select_settings_category_image_returns_true_when_already_selected(self):
        image_toggle = _FakeToggle(icon_text="image", label_text="Image", checked=True)
        video_toggle = _FakeToggle(icon_text="videocam", label_text="Video", checked=False)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.locator = MagicMock(return_value=_FakeLocatorList([image_toggle, video_toggle]))

        ok = await server._flow_select_settings_category(page, "image")
        self.assertTrue(ok)
        self.assertEqual(image_toggle.button_clicks, 0)

    async def test_select_image_model_returns_immediately_when_already_selected(self):
        selected_label = _FakeControl(text="Nano Banana Pro arrow_drop_down")
        picker_btn = _FakeControl(text="Nano Banana Pro arrow_drop_down")

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        def locator(selector):
            if selector == "xpath=//flow-prompt-box-settings/div/button/span[2]/span":
                return _FakeLocatorList([selected_label])
            if selector == "xpath=//flow-prompt-box-settings/div/button":
                return _FakeLocatorList([picker_btn])
            return _EmptyLocator()

        page.locator = MagicMock(side_effect=locator)

        ok = await server._flow_select_image_model(page, "Nano Banana Pro")
        self.assertTrue(ok)
        self.assertEqual(picker_btn.clicks, 0)

    async def test_select_image_model_opens_picker_and_switches_model(self):
        state = {"label": "Nano Banana Pro"}

        class _DynamicLabel(_FakeControl):
            async def inner_text(self, **kwargs):
                return f"{state['label']} arrow_drop_down"

        selected_label = _DynamicLabel()
        picker_btn = _DynamicLabel()

        def choose_model(_clicks):
            state["label"] = "Nano Banana 2 Lite"

        overlay_option = _FakeControl(text="Nano Banana 2 Lite", on_click=choose_model)

        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        def locator(selector):
            if selector == "xpath=//flow-prompt-box-settings/div/button/span[2]/span":
                return _FakeLocatorList([selected_label])
            if selector == "xpath=//flow-prompt-box-settings/div/button":
                return _FakeLocatorList([picker_btn])
            return _EmptyLocator()

        page.locator = MagicMock(side_effect=locator)

        with patch.object(
            server,
            "_flow_labeled_control_in_active_overlay",
            AsyncMock(return_value=overlay_option),
        ):
            ok = await server._flow_select_image_model(page, "Nano Banana 2 Lite")

        self.assertTrue(ok)
        self.assertEqual(picker_btn.clicks, 1)
        self.assertEqual(overlay_option.clicks, 1)

    async def test_configure_generation_recovers_intercepted_click_and_reopens_for_ratio(self):
        settings_btn = _FakeControl(text="Cài đặt · điều kiện kích hoạt cài đặt")
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        with patch.object(
            server,
            "_flow_wait_for_settings_button",
            AsyncMock(return_value=(settings_btn, "điều kiện kích hoạt cài đặt")),
        ), patch.object(
            server,
            "_flow_find_settings_button",
            AsyncMock(return_value=(settings_btn, "điều kiện kích hoạt cài đặt")),
        ), patch.object(
            server,
            "_flow_click_settings_button",
            AsyncMock(return_value=True),
        ) as click_settings_mock, patch.object(
            server,
            "_flow_select_settings_category",
            AsyncMock(return_value=True),
        ) as cat_mock, patch.object(
            server,
            "_flow_select_image_model",
            AsyncMock(return_value=True),
        ) as model_mock, patch.object(
            server,
            "_flow_video_settings_controls_visible",
            AsyncMock(return_value=False),
        ), patch.object(
            server,
            "_flow_select_menu_option",
            AsyncMock(return_value=True),
        ) as menu_mock:
            await server._flow_configure_generation(page, "flow-nano-banana-2-lite", "16:9")

        # Initial open + re-open before ratio because settings controls reported hidden.
        self.assertEqual(click_settings_mock.await_count, 2)
        self.assertEqual(cat_mock.await_count, 2)
        model_mock.assert_awaited_once_with(page, "Nano Banana 2 Lite")
        menu_mock.assert_awaited_once_with(page, "16:9", ratio=True)


if __name__ == "__main__":
    unittest.main()
