import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import video_worker_ui as worker


class DolaNativeVideoTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_native_video_composer_raises_pre_submit_setup_error_on_missing_skill17(self):
        page = SimpleNamespace()
        with (
            patch.object(worker, "_is_video_composer_active", AsyncMock(return_value=False)),
            patch.object(
                worker,
                "_click_video_entry",
                AsyncMock(side_effect=TimeoutError("Không tìm thấy nút tạo video")),
            ),
        ):
            with self.assertRaises(worker.PreSubmitSetupError) as ctx:
                await worker._enter_native_video_composer(page, timeout=1200)
        self.assertIn("skill 17", str(ctx.exception))

    async def test_fill_prompt_with_seedance_extension_defaults_to_credit_video_mode(self):
        captured = {}

        async def fake_dispatch(_page, _req_ev, _resp_ev, detail, _req_id, **_kwargs):
            captured["detail"] = json.loads(detail)
            return {"success": True, "prompt": "Hello world"}

        page = SimpleNamespace()
        with (
            patch.object(worker, "_dispatch_seedance_image_request", side_effect=fake_dispatch),
            patch.object(worker, "_wait_for_prompt_editor", AsyncMock(return_value=object())),
            patch.object(worker, "_wait_for_prompt_value", AsyncMock(return_value="Hello world")),
        ):
            res = await worker._fill_prompt_with_seedance_extension(page, "Hello world")
        self.assertEqual(res, "Hello world")
        self.assertEqual(captured["detail"]["mode"], "credit_video")

    async def test_enter_native_video_composer_retries_click_before_hydration(self):
        page = SimpleNamespace(wait_for_timeout=AsyncMock())
        editor_sentinel = object()
        click_entry = AsyncMock(return_value=editor_sentinel)
        # initial check False -> attempt 1 pre-check False -> attempt 1 post-check loop (~24 False) -> attempt 2 pre-check True
        active_calls = 0

        async def fake_active(_page):
            nonlocal active_calls
            active_calls += 1
            return click_entry.await_count >= 2

        with (
            patch.object(worker, "_is_video_composer_active", side_effect=fake_active),
            patch.object(worker, "_click_video_entry", click_entry),
        ):
            res = await worker._enter_native_video_composer(page, timeout=12000)
        self.assertIs(res, editor_sentinel)
        self.assertEqual(click_entry.await_count, 2)

    async def test_prompt_without_wrapper_and_rewrite_validate_native_payload(self):
        prompt = "A golden retriever running on a sunny beach at sunset"
        wrapped = f"Generated video: {prompt}, 16:9, 5s"
        self.assertEqual(
            worker._prompt_without_wrapper(wrapped, "16:9", 5),
            prompt,
        )

        body = {
            "messages": [
                {
                    "content_block": [
                        {
                            "block_type": 10000,
                            "content": {"text_block": {"text": wrapped}},
                        }
                    ]
                }
            ],
            "chat_ability": {
                "ability_type": 17,
                "ability_param": json.dumps(
                    {
                        "ratio": "16:9",
                        "model": "seedance_v2.0",
                        "duration": 5,
                        "input_box_content": {
                            "user_input_content": prompt,
                            "reply_message_format": "Generated video: %s",
                        },
                    }
                ),
            },
        }
        route = SimpleNamespace(
            request=SimpleNamespace(post_data=json.dumps(body)),
            continue_=AsyncMock(),
            abort=AsyncMock(),
        )
        result = await worker._rewrite_generation_request(
            route,
            "seedance_v2.0",
            5,
            expected_prompt=prompt,
            expected_ratio="16:9",
            expected_reference_count=0,
            force_video_payload=True,
            pro_chat=False,
        )
        route.continue_.assert_awaited_once()
        route.abort.assert_not_awaited()
        self.assertTrue(result["generation"])
        self.assertTrue(result["prompt_verified"])

    async def test_combined_ratio_and_duration_steps_slider_to_5s_and_rejects_15s(self):
        class FakeButton:
            def __init__(self, text, on_click=None):
                self._text = text
                self._on_click = on_click

            async def is_visible(self):
                return True

            async def inner_text(self):
                return self._text

            async def click(self, **_kwargs):
                if self._on_click:
                    self._on_click()

        class FakeSlider:
            def __init__(self, owner):
                self.owner = owner
                self.first = self

            async def count(self):
                return 1

            async def is_visible(self):
                return True

            async def get_attribute(self, name):
                if name == "aria-valuemin":
                    return "0"
                if name == "aria-valuemax":
                    return "6"
                if name == "aria-valuenow":
                    return str(self.owner.slider_value)
                return None

            async def focus(self):
                return None

            async def press(self, key, **_kwargs):
                if key == "ArrowLeft":
                    self.owner.slider_value = max(0, self.owner.slider_value - 1)
                elif key == "ArrowRight":
                    self.owner.slider_value = min(6, self.owner.slider_value + 1)

            async def bounding_box(self):
                return {"x": 0, "y": 0, "width": 120, "height": 20}

        class FakePopper:
            def __init__(self, owner):
                self.owner = owner
                self._buttons = [
                    FakeButton("Auto", lambda: setattr(owner, "ratio", "Auto")),
                    FakeButton("16:9", lambda: setattr(owner, "ratio", "16:9")),
                    FakeButton("9:16", lambda: setattr(owner, "ratio", "9:16")),
                ]
                self._slider = FakeSlider(owner)

            async def is_visible(self):
                return self.owner.popper_open

            async def inner_text(self):
                dur = self.owner.slider_value + 4
                return f"Aspect ratio\nAuto\n16:9\n9:16\nDuration\n{dur}s\n4s\n10s"

            def locator(self, selector):
                if selector == '[role="slider"]':
                    return self._slider
                return FakeListLocator(self._buttons)

        class FakeListLocator:
            def __init__(self, items):
                self._items = items

            async def count(self):
                return len(self._items)

            def nth(self, idx):
                return self._items[idx]

        class FakeKeyboard:
            def __init__(self, owner):
                self.owner = owner

            async def press(self, key):
                if key == "Escape":
                    self.owner.popper_open = False

        class FakePage:
            def __init__(self):
                self.ratio = "Auto"
                self.slider_value = 6  # 10s
                self.popper_open = False
                self.keyboard = FakeKeyboard(self)
                self.wait_for_timeout = AsyncMock()
                self._popper = FakePopper(self)

            def trigger_text(self):
                return f"{self.ratio} · {self.slider_value + 4}s"

            def locator(self, selector):
                if selector == '[data-testid="chat_input"] button, [data-testid="chat_input"] [role="button"]':
                    btn = FakeButton(
                        self.trigger_text(),
                        lambda: setattr(self, "popper_open", True),
                    )
                    return FakeListLocator([btn])
                if selector == "[data-radix-popper-content-wrapper]":
                    return FakeListLocator([self._popper] if self.popper_open else [])
                return FakeListLocator([])

        page = FakePage()
        ok = await worker._select_combined_ratio_and_duration(page, "16:9", 5)
        self.assertTrue(ok)
        self.assertEqual(page.ratio, "16:9")
        self.assertEqual(page.slider_value, 1)

        with self.assertRaisesRegex(worker.PreSubmitSetupError, "4s–10s"):
            await worker._select_combined_ratio_and_duration(page, "16:9", 15)
