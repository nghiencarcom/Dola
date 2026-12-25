import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import server


class _FakeLocator:
    def __init__(
        self,
        *,
        visible: bool = True,
        count_val: int = 1,
        text: str = "",
        click_failures: int = 0,
        fill_failures: int = 0,
        attrs: dict | None = None,
    ):
        self._visible = visible
        self._count = count_val
        self._text = text
        self._click_failures = click_failures
        self._fill_failures = fill_failures
        self._attrs = attrs or {}
        self.clicks = 0
        self.forced_clicks = 0
        self.fills = []
        self.evaluated = []

    @property
    def first(self):
        return self

    def nth(self, _index):
        return self

    async def count(self):
        return self._count

    async def is_visible(self):
        return self._visible

    async def inner_text(self, timeout=None):
        return self._text

    async def get_attribute(self, name):
        return self._attrs.get(name)

    async def scroll_into_view_if_needed(self, timeout=None):
        return None

    async def click(self, timeout=None, force=False):
        self.clicks += 1
        if force:
            self.forced_clicks += 1
        if self.clicks <= self._click_failures:
            raise RuntimeError("Locator.click: Timeout 5000ms exceeded.")

    async def fill(self, value, timeout=None):
        self.fills.append(value)
        if len(self.fills) <= self._fill_failures:
            raise RuntimeError("Locator.fill: Timeout 5000ms exceeded.")

    async def wait_for(self, state=None, timeout=None):
        return None

    async def evaluate(self, script):
        self.evaluated.append(script)


class _FakeKeyboard:
    def __init__(self):
        self.typed = []
        self.inserted = []
        self.pressed = []

    async def type(self, text, delay=None):
        self.typed.append(text)

    async def insert_text(self, text):
        self.inserted.append(text)

    async def press(self, key):
        self.pressed.append(key)


class FlowImageResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_activate_direct_command_falls_back_after_click_timeout(self):
        tb = _FakeLocator(visible=True, text="", click_failures=1)
        settings_btn = _FakeLocator(visible=True, text="")
        opt = _FakeLocator(visible=True, text="/image generate image")
        box = _FakeLocator(visible=True, text="")
        keyboard = _FakeKeyboard()

        state = {"activated": False}

        async def fake_read_label(_control):
            return "Hình ảnh · Nano Banana" if state["activated"] else "Video · Omni"

        async def opt_click(timeout=None, force=False):
            opt.clicks += 1
            state["activated"] = True

        opt.click = opt_click

        class FakePage:
            def __init__(self):
                self.keyboard = keyboard

            def locator(self, selector):
                if "settings-trigger-button" in selector:
                    return settings_btn
                if "direct-command-chip-remove" in selector or "walkthrough" in selector:
                    return _FakeLocator(visible=False, count_val=0)
                if "[role='textbox']" in selector:
                    return tb
                if ".cdk-overlay-pane [role='option']" in selector:
                    return opt
                if selector == "flow-base-prompt-box":
                    return box
                return _FakeLocator(visible=False, count_val=0)

            async def wait_for_timeout(self, _ms):
                return None

        with mock.patch.object(server, "_flow_read_control_label", side_effect=fake_read_label):
            ok = await server._flow_activate_direct_command(
                FakePage(), "image", account_name="acc-test"
            )
        self.assertTrue(ok)
        self.assertEqual(tb.forced_clicks, 1)
        self.assertEqual(keyboard.typed, ["/image"])

    async def test_start_project_chat_falls_back_to_keyboard_insert_text(self):
        editor = _FakeLocator(visible=True, text="", fill_failures=1)
        send_btn = _FakeLocator(visible=True, attrs={"type": "submit", "aria-label": "Start generation"})
        agent_btn = _FakeLocator(visible=True)
        keyboard = _FakeKeyboard()

        class FakeBox:
            def locator(self, selector):
                if "Agent settings" in selector:
                    return agent_btn
                if "[role='textbox']" in selector:
                    return editor
                return _FakeLocator(visible=False, count_val=0)

        class FakePage:
            url = "https://flow.google.com/project/proj-123/chat/new"

            def __init__(self):
                self.keyboard = keyboard

            def locator(self, selector):
                if selector == "flow-base-prompt-box":
                    return FakeBox()
                return _FakeLocator(visible=False, count_val=0)

            async def wait_for_timeout(self, _ms):
                return None

            async def wait_for_url(self, *_args, **_kwargs):
                return None

            async def wait_for_function(self, *_args, **_kwargs):
                return None

        with (
            mock.patch.object(server, "_flow_prompt_reference_count", new=mock.AsyncMock(return_value=0)),
            mock.patch.object(server, "_flow_find_send_button", new=mock.AsyncMock(return_value=send_btn)),
        ):
            ok = await server._flow_start_project_chat(FakePage(), "proj-123")

        self.assertTrue(ok)
        self.assertEqual(keyboard.inserted, ["Reply only OK. Do not generate media."])
        self.assertEqual(send_btn.clicks, 1)

    async def test_click_send_button_waits_for_enabled_button(self):
        initial = _FakeLocator(visible=True, click_failures=1, attrs={"aria-disabled": "true"})
        refreshed = _FakeLocator(visible=True, click_failures=0, attrs={"type": "submit"})
        calls = {"find": 0}

        async def fake_find(_page):
            calls["find"] += 1
            return refreshed if calls["find"] >= 2 else None

        class FakePage:
            def __init__(self):
                self.keyboard = _FakeKeyboard()
                self.eval_calls = 0

            def locator(self, _selector):
                return _FakeLocator(visible=False, count_val=0)

            async def evaluate(self, _script):
                self.eval_calls += 1

            async def wait_for_timeout(self, _ms):
                return None

        with (
            mock.patch.object(server, "_flow_raise_if_credit_exhausted", new=mock.AsyncMock()),
            mock.patch.object(server, "_flow_find_send_button", side_effect=fake_find),
        ):
            await server._flow_click_send_button(FakePage(), initial, prompt="hello")

        self.assertEqual(refreshed.clicks, 1)
        self.assertGreaterEqual(calls["find"], 2)

    async def test_health_ready_caches_and_serves_stale_on_timeout(self):
        server._HEALTH_READY_CACHE["at"] = 0.0
        server._HEALTH_READY_CACHE["counts"] = None
        sample = {"pending_tasks": 3, "pending_muse_tasks": 2, "pending_flow_tasks": 1, "account_count": 10}
        run_fast = mock.AsyncMock(return_value=sample)
        with mock.patch.object(server, "_run_fast", new=run_fast):
            first = await server.health_ready()
            second = await server.health_ready()
        self.assertTrue(first["ok"])
        self.assertEqual(second["pending_tasks"], 3)
        self.assertEqual(run_fast.call_count, 1)

        # Force cache past fresh TTL (2s) but inside stale window (15s), then simulate timeout.
        server._HEALTH_READY_CACHE["at"] = time.monotonic() - 5.0
        with mock.patch.object(
            server,
            "_run_fast",
            new=mock.AsyncMock(side_effect=asyncio.TimeoutError()),
        ):
            stale = await server.health_ready()
        self.assertTrue(stale["ok"])
        self.assertEqual(stale["pending_tasks"], 3)


if __name__ == "__main__":
    unittest.main()
