import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from muse_batch import (
    MuseBatchStore,
    MuseAmbiguousArtifactError,
    MuseChatSwitcherUnavailableError,
    MuseDurationMismatchError,
    MuseGenerationError,
    MusePendingTaskLimitExceeded,
    MusePromptIncompleteError,
    MusePromptRefusalError,
    MuseSubmissionUncertainError,
    MuseTaskQuotaExceeded,
    MuseVideoDailyLimitError,
    MUSE_RENDER_PENDING_MESSAGE,
    MUSE_REFERENCE_UPLOAD_TIMEOUT_MS,
    MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC,
    MUSE_VIDEO_QUOTA_RETRY_LIMIT,
    MUSE_VIDEO_RENDER_TIMEOUT_SEC,
    MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE,
    _artifact_buttons,
    _is_artifact_label,
    _artifact_video_download_link,
    _save_viewer_download,
    _viewer_more_options_button,
    _artifact_filenames_match,
    _artifact_filenames_match_when_named,
    _artifact_matches_prompt,
    _attach_reference_images,
    _build_muse_generation_instruction,
    _build_muse_reference_instruction,
    _find_prompt_in_muse_history,
    _is_muse_thread_url,
    _latest_turn_response,
    _muse_credit_exhausted,
    _muse_video_daily_limit_reached,
    _matching_artifact_buttons,
    _muse_complete_prompt_visible,
    _muse_prompt_search_queries,
    _muse_profile_region_restricted,
    _muse_prompt_clarification_visible,
    _normalize_muse_text,
    _open_new_muse_side_chat,
    _visible_composer,
    _muse_video_refusal_kind,
    _open_new_artifact,
    _prompt_visible_in_text,
    _submit_prompt,
    _validate_video_duration,
    _validate_video_ratio,
    _visible_viewer_sources,
    _viewer_download_button,
)


class FakeButton:
    def __init__(self, label, context="", belongs_to_submitted_turn=True):
        self.label = label
        self.context = context
        self.belongs_to_submitted_turn = belongs_to_submitted_turn
        self.clicked = False

    async def element_handle(self, timeout=None):
        return self

    async def get_attribute(self, name):
        return self.label if name == "aria-label" else ""

    async def inner_text(self):
        return ""

    async def evaluate(self, _expression, argument):
        if isinstance(argument, dict):
            prompt = str(argument.get("promptText") or "")
            submitted = str(argument.get("submittedText") or "")
            context = self.context.casefold()
            if submitted and submitted.casefold() in context:
                return self.belongs_to_submitted_turn
            if prompt.casefold() in context:
                return self.belongs_to_submitted_turn
            if argument.get("allowPartial") and len(prompt) > 600:
                return prompt[:96].casefold() in context and self.belongs_to_submitted_turn
        else:
            prompt = str(argument or "")
        return prompt.casefold() in self.context.casefold()

    async def click(self, **_kwargs):
        self.clicked = True


class FakeButtons:
    def __init__(self, items):
        self.items = items

    async def evaluate_all(self, expression):
        return [item.label for item in self.items]

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]


class FakePage:
    def __init__(self, labels, contexts=None):
        contexts = contexts or [""] * len(labels)
        self.buttons = [FakeButton(label, context) for label, context in zip(labels, contexts)]

    def locator(self, _selector):
        return FakeButtons(self.buttons)


class MusePromptSubmissionTests(unittest.IsolatedAsyncioTestCase):
    class Composer:
        def __init__(self, page):
            self.page = page
            self.value = ""
            self.enter_count = 0

        async def fill(self, value, timeout=None):
            self.value = value

        async def press(self, key, timeout=None):
            if key == "Enter":
                self.enter_count += 1
                if self.page.accept_enter:
                    self.page.messages.append(self.value)

        async def evaluate(self, _expression):
            return self.value

    class Body:
        def __init__(self, page):
            self.page = page

        async def inner_text(self, timeout=None):
            parts = [*self.page.messages]
            if self.page.composer:
                parts.append(self.page.composer.value)
            return "\n".join(parts)

    class SendButton:
        def __init__(self, page, *, raise_after_dispatch=False):
            self.page = page
            self.raise_after_dispatch = raise_after_dispatch
            self.click_count = 0

        async def is_visible(self):
            return True

        async def is_enabled(self):
            return True

        async def get_attribute(self, name):
            return "Send" if name == "aria-label" else ""

        async def inner_text(self):
            return ""

        async def click(self, **_kwargs):
            self.click_count += 1
            self.page.messages.append(self.page.composer.value)
            if self.raise_after_dispatch:
                raise RuntimeError("UI rerendered after click dispatch")

    class Page:
        def __init__(self, *, buttons=None, accept_enter=False):
            self.messages = []
            self.composer = None
            self.accept_enter = accept_enter
            self.buttons = buttons or []
            self.url = "https://muse.ai/"
            self.selectors = []

        def get_by_role(self, _role):
            return FakeButtons(self.buttons)

        def locator(self, selector):
            self.selectors.append(selector)
            if selector == '//button[@aria-label="Send"]':
                return FakeButtons(self.buttons)
            return MusePromptSubmissionTests.Body(self)

        async def wait_for_timeout(self, _milliseconds):
            return None

    async def test_new_prompt_message_confirms_send_if_composer_does_not_clear(self):
        page = self.Page()
        composer = self.Composer(page)
        page.composer = composer
        send_button = self.SendButton(page, raise_after_dispatch=True)
        page.buttons = [send_button]

        await _submit_prompt(page, composer, "Create exactly one video. User prompt: river")

        self.assertEqual(send_button.click_count, 1)
        self.assertEqual(composer.enter_count, 0)
        self.assertIn('//button[@aria-label="Send"]', page.selectors)

    async def test_multiline_text_is_filled_and_sent_as_one_prompt(self):
        class CountingComposer(self.Composer):
            def __init__(self, page):
                super().__init__(page)
                self.fill_calls = []

            async def fill(self, value, timeout=None):
                self.fill_calls.append(value)
                await super().fill(value, timeout=timeout)

        prompt = "Scene 1: river at dawn.\nKeep the same characters.\nUse the attached references."
        page = self.Page()
        composer = CountingComposer(page)
        page.composer = composer
        send_button = self.SendButton(page)
        page.buttons = [send_button]

        await _submit_prompt(page, composer, prompt)

        self.assertEqual(composer.fill_calls, [prompt])
        self.assertEqual(page.messages, [prompt])
        self.assertEqual(send_button.click_count, 1)

    async def test_waits_for_late_send_button_instead_of_typing_enter(self):
        page = self.Page()
        page.composer = self.Composer(page)
        button = self.SendButton(page)

        async def mount_button(milliseconds):
            if milliseconds == 250:
                page.buttons = [button]

        page.wait_for_timeout = mount_button
        await _submit_prompt(page, page.composer, "A paper boat")
        self.assertEqual(button.click_count, 1)
        self.assertEqual(page.composer.enter_count, 0)

    async def test_uncertain_send_uses_enter_only_once_and_never_retries(self):
        page = self.Page(accept_enter=False)
        composer = self.Composer(page)
        page.composer = composer

        with self.assertRaises(MuseSubmissionUncertainError):
            await _submit_prompt(page, composer, "Create exactly one image. User prompt: lantern")

        self.assertEqual(composer.enter_count, 1)

    async def test_visible_composer_prefers_xpath_textarea_with_ten_second_wait(self):
        class Field:
            def __init__(self):
                self.page = None

            async def wait_for(self, *, state, timeout):
                self.wait_state = state
                self.wait_timeout = timeout
                self.page.ready = True

            async def is_visible(self):
                return bool(self.page.ready)

            async def evaluate(self, _expression):
                return {"type": "", "placeholder": "Enter a prompt", "label": "", "text": ""}

        class Fields:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class Page:
            def __init__(self):
                self.selectors = []
                self.ready = False
                self.textarea = Field()
                self.textarea.page = self

            def locator(self, selector):
                self.selectors.append(selector)
                return Fields([self.textarea] if selector in {
                    "//textarea",
                    "//textarea | //input[not(@type='file')]",
                } else [])

        page = Page()
        composer = await _visible_composer(page)

        self.assertIs(composer, page.textarea)
        self.assertIn("//textarea", page.selectors)
        self.assertEqual(page.textarea.wait_timeout, 20_000)

    async def test_truncated_composer_value_is_rejected_before_send(self):
        class TruncatedComposer(self.Composer):
            async def fill(self, value, timeout=None):
                self.value = value[:120]

        page = self.Page()
        composer = TruncatedComposer(page)
        page.composer = composer

        with self.assertRaises(MusePromptIncompleteError):
            await _submit_prompt(
                page,
                composer,
                "A complete prompt with all scene details and references. " * 8,
            )

        self.assertEqual(composer.enter_count, 0)
        self.assertEqual(page.messages, [])

    async def test_cleared_composer_with_truncated_message_is_not_acknowledged(self):
        class TruncatingSendButton(self.SendButton):
            async def click(self, **_kwargs):
                self.click_count += 1
                self.page.messages.append(
                    self.page.composer.value[:140]
                    + " That message looks cut off. Can you resend the full Scene 1 brief?"
                )
                self.page.composer.value = ""

        raw_prompt = "A detailed Scene 1 brief with actions, timing, character identity, and references. " * 30
        submitted = "User prompt:\n" + raw_prompt
        page = self.Page()
        composer = self.Composer(page)
        page.composer = composer
        button = TruncatingSendButton(page)
        page.buttons = [button]

        with self.assertRaises(MusePromptIncompleteError):
            await _submit_prompt(
                page,
                composer,
                submitted,
                expected_content_prompt=raw_prompt,
            )

        self.assertEqual(button.click_count, 1)
        self.assertTrue(_muse_prompt_clarification_visible(
            "User prompt: " + raw_prompt[:140] + " That message looks cut off. Can you resend the full Scene 1 brief?",
            submitted,
            raw_prompt,
        ))


class MuseRecoveryMatchingTests(unittest.IsolatedAsyncioTestCase):
    def test_only_muse_thread_routes_are_new_side_chat_urls(self):
        self.assertTrue(_is_muse_thread_url(
            "https://muse.ai/thread/dbb1ed06-15ae-4334-99ff-20290f087d9c"
        ))
        self.assertFalse(_is_muse_thread_url("https://muse.ai/"))
        self.assertFalse(_is_muse_thread_url("https://muse.ai/chat/old-chat"))

    async def test_new_side_chat_clicks_once_and_persists_thread_before_send(self):
        thread_url = "https://muse.ai/thread/dbb1ed06-15ae-4334-99ff-20290f087d9c"
        switcher_selector = '//button[@data-testid="hatch-chat-switcher-trigger"]'
        new_chat_selector = '//button[@aria-label="New side chat"]'

        class Button:
            def __init__(self, page, kind):
                self.page = page
                self.kind = kind
                self.clicks = 0

            async def is_visible(self):
                return self.kind == "switcher" or self.page.switcher_open

            async def is_enabled(self):
                return True

            async def click(self, **_kwargs):
                self.clicks += 1
                self.page.click_order.append(self.kind)
                if self.kind == "switcher":
                    self.page.switcher_open = True
                else:
                    self.page.url = thread_url
                    raise RuntimeError("Muse changed route during click")

            async def wait_for(self, *, state, timeout):
                if state == "visible" and not await self.is_visible():
                    raise RuntimeError("button stayed hidden")

        class Items:
            def __init__(self, page, selector):
                self.page = page
                self.selector = selector

            async def count(self):
                if self.selector == switcher_selector:
                    return 1
                return int(self.page.switcher_open)

            def nth(self, index):
                if index != 0 or (self.selector == new_chat_selector and not self.page.switcher_open):
                    raise IndexError("missing")
                kind = "switcher" if self.selector == switcher_selector else "new_chat"
                return self.page.buttons[kind]

        class Page:
            def __init__(self):
                self.url = "https://muse.ai/"
                self.switcher_open = False
                self.click_order = []
                self.buttons = {
                    "switcher": Button(self, "switcher"),
                    "new_chat": Button(self, "new_chat"),
                }
                self.keyboard = self

            def locator(self, selector):
                return Items(self, selector)

            async def press(self, _key):
                return None

            async def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        persisted = []
        opened = await _open_new_muse_side_chat(
            page, "muse-test", on_conversation_url=persisted.append
        )

        self.assertEqual(page.click_order, ["switcher", "new_chat"])
        self.assertEqual(page.buttons["switcher"].clicks, 1)
        self.assertEqual(page.buttons["new_chat"].clicks, 1)
        self.assertEqual(opened, thread_url)
        self.assertEqual(persisted, [thread_url])

    async def test_missing_new_side_chat_button_stops_before_prompt_submission(self):
        class EmptyItems:
            async def count(self):
                return 0

            def nth(self, _index):
                raise IndexError("missing")

        class Page:
            url = "https://muse.ai/"
            keyboard = None

            async def wait_for_timeout(self, _milliseconds):
                return None

            def locator(self, _selector):
                return EmptyItems()

        with self.assertRaisesRegex(MuseChatSwitcherUnavailableError, "Gateway chưa nhập hoặc gửi prompt"):
            await _open_new_muse_side_chat(Page(), "muse-test")

    async def test_missing_switcher_waits_ten_seconds_then_uses_it_when_it_appears(self):
        switcher_selector = '//button[@data-testid="hatch-chat-switcher-trigger"]'
        new_chat_selector = '//button[@aria-label="New side chat"]'

        class Button:
            def __init__(self, page, kind):
                self.page = page
                self.kind = kind
                self.clicks = 0

            async def is_visible(self):
                return self.page.switcher_visible if self.kind == "switcher" else self.page.switcher_open

            async def is_enabled(self):
                return True

            async def click(self, **_kwargs):
                self.clicks += 1
                if self.kind == "switcher":
                    self.page.switcher_open = True
                else:
                    self.page.url = "https://muse.ai/thread/retry-after-wait"

            async def wait_for(self, *, state, timeout):
                if state == "visible" and not await self.is_visible():
                    raise RuntimeError("button stayed hidden")

        class Items:
            def __init__(self, page, selector):
                self.page = page
                self.selector = selector

            async def count(self):
                if self.selector == switcher_selector:
                    return int(self.page.switcher_visible)
                return int(self.page.switcher_open)

            def nth(self, index):
                if index != 0:
                    raise IndexError("missing")
                return self.page.switcher if self.selector == switcher_selector else self.page.new_chat

        class Page:
            def __init__(self):
                self.url = "https://muse.ai/"
                self.switcher_visible = False
                self.switcher_open = False
                self.waits = []
                self.switcher = Button(self, "switcher")
                self.new_chat = Button(self, "new_chat")
                self.keyboard = self

            def locator(self, selector):
                return Items(self, selector)

            def get_by_role(self, *_args, **_kwargs):
                return Items(self, new_chat_selector)

            async def press(self, _key):
                return None

            async def goto(self, url, **_kwargs):
                self.url = url

            async def wait_for_timeout(self, milliseconds):
                self.waits.append(milliseconds)
                if milliseconds in {10_000, 20_000}:
                    self.switcher_visible = True

            async def title(self):
                return "Muse"

        page = Page()
        opened = await _open_new_muse_side_chat(page, "muse-test")

        self.assertTrue(any(w in {10_000, 20_000} for w in page.waits))
        self.assertEqual(page.switcher.clicks, 1)
        self.assertEqual(page.new_chat.clicks, 1)
        self.assertEqual(opened, "https://muse.ai/thread/retry-after-wait")

    async def test_switcher_without_new_side_chat_stops_before_prompt_submission(self):
        class Button:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, **_kwargs):
                return None

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                if not self.values:
                    raise IndexError("missing")
                return self.values[index]

        class Page:
            url = "https://muse.ai/"
            keyboard = None

            def __init__(self):
                self.switcher = Button()

            def locator(self, selector):
                if selector == '//button[@data-testid="hatch-chat-switcher-trigger"]':
                    return Items([self.switcher])
                return Items([])

        with self.assertRaisesRegex(MuseGenerationError, "New side chat"):
            await _open_new_muse_side_chat(Page(), "muse-test")

    async def test_new_side_chat_uses_accessible_name_when_aria_label_is_missing(self):
        thread_url = "https://muse.ai/thread/accessible-name-fallback"
        switcher_selector = '//button[@data-testid="hatch-chat-switcher-trigger"]'

        class Button:
            def __init__(self, page, kind):
                self.page = page
                self.kind = kind
                self.clicks = 0

            async def is_visible(self):
                return self.kind == "switcher" or self.page.switcher_open

            async def is_enabled(self):
                return True

            async def click(self, **_kwargs):
                self.clicks += 1
                if self.kind == "switcher":
                    self.page.switcher_open = True
                else:
                    self.page.url = thread_url

            async def wait_for(self, *, state, timeout):
                if state == "visible" and not await self.is_visible():
                    raise RuntimeError("button stayed hidden")

        class Items:
            def __init__(self, page, kind, values):
                self.page = page
                self.kind = kind
                self.values = values

            async def count(self):
                if self.kind == "role" and self.page.switcher_open:
                    return 1
                return len(self.values)

            def nth(self, index):
                if self.kind == "role" and self.page.switcher_open and index == 0:
                    return self.page.new_chat
                if not self.values:
                    raise IndexError("missing")
                return self.values[index]

        class Page:
            url = "https://muse.ai/"

            def __init__(self):
                self.switcher_open = False
                self.switcher = Button(self, "switcher")
                self.new_chat = Button(self, "new_chat")
                self.keyboard = self

            def locator(self, selector):
                return Items(
                    self,
                    "selector",
                    [self.switcher] if selector == switcher_selector else [],
                )

            def get_by_role(self, _role, *, name, exact):
                if name == "New side chat" and exact and self.switcher_open:
                    return Items(self, "role", [])
                return Items(self, "role", [])

            async def press(self, _key):
                return None

            async def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        opened = await _open_new_muse_side_chat(page, "muse-test")

        self.assertEqual(page.switcher.clicks, 1)
        self.assertEqual(page.new_chat.clicks, 1)
        self.assertEqual(opened, thread_url)

    def test_collapsed_long_prompt_matches_its_distinctive_visible_prefix(self):
        prompt = (
            "CLIP 02 — WAIT A MOMENT\n\nDURATION:\nExactly 10 seconds, vertical 9:16.\n\n"
            "VISUAL / STYLE LOCK:\nPhotorealistic cinematic scene. "
            + "The character continues the same action with consistent framing. " * 100
        )
        instruction = _build_muse_generation_instruction(
            media_type="video", prompt=prompt, duration=10, ratio="9:16"
        )
        suffix = instruction[instruction.index("\n\nTạo video "):]
        collapsed_chat = (
            "User prompt: " + _normalize_muse_text(prompt)[:96] + "… " + suffix
        )

        self.assertTrue(_prompt_visible_in_text(
            collapsed_chat,
            instruction,
            prompt,
            allow_truncated_prompt=prompt,
        ))
        self.assertFalse(_prompt_visible_in_text(collapsed_chat, instruction, prompt))
        self.assertFalse(_muse_complete_prompt_visible(collapsed_chat, instruction, prompt))

    def test_collapsed_prompt_does_not_match_a_different_scene_prefix(self):
        prompt = (
            "CLIP 02 — WAIT A MOMENT\n\nDURATION:\nExactly 10 seconds, vertical 9:16.\n\n"
            "VISUAL / STYLE LOCK:\nPhotorealistic cinematic scene. "
            + "The character continues the same action with consistent framing. " * 100
        )
        instruction = _build_muse_generation_instruction(
            media_type="video", prompt=prompt, duration=10, ratio="9:16"
        )
        suffix = instruction[instruction.index("\n\nTạo video "):]
        other_prompt = prompt.replace("WAIT A MOMENT", "A SONG FOR SUPPER")

        self.assertFalse(_prompt_visible_in_text(
            "User prompt: " + _normalize_muse_text(other_prompt)[:96] + "… " + suffix,
            instruction,
            prompt,
            allow_truncated_prompt=prompt,
        ))

    async def test_artifact_matches_when_muse_shows_only_96_prompt_characters(self):
        prompt = "A distinctive lantern scene. " + "Keep this composition consistent. " * 50
        submitted = "Create exactly one video. User prompt:\n" + prompt
        button = FakeButton("Open animated video generated-lantern.mp4", prompt[:96])

        self.assertTrue(await _artifact_matches_prompt(
            button,
            prompt.casefold(),
            submitted_text=submitted,
            allow_partial=True,
        ))

    def test_history_search_uses_distinctive_prompt_fragments(self):
        prompt = " ".join(
            f"SceneMarker{index:03d} unique-camera-action" for index in range(100)
        )

        queries = _muse_prompt_search_queries(prompt)

        self.assertEqual(len(queries), 5)
        self.assertTrue(all(len(query) == 56 for query in queries))
        self.assertEqual(queries[0], prompt[:56])
        self.assertEqual(queries[-1], prompt[-56:])

    async def test_history_search_checks_more_than_five_results_before_giving_up(self):
        prompt = "Lantern festival scene with a distinctive orange paper boat. " * 20

        class SearchField:
            def __init__(self, page):
                self.page = page

            async def is_visible(self):
                return self.page.palette_open

            async def wait_for(self, **_kwargs):
                self.page.palette_open = True

            async def fill(self, query):
                self.page.query = query

        class SearchButton:
            def __init__(self, page):
                self.page = page

            async def click(self, **_kwargs):
                self.page.palette_open = True

        class SearchItem:
            def __init__(self, page, index):
                self.page = page
                self.index = index

            async def inner_text(self):
                if self.index == 0:
                    return "Lantern festival scene. Send message to Muse"
                return f"Old Muse chat {self.index}"

            async def click(self, **_kwargs):
                self.page.clicked_indices.append(self.index)
                self.page.palette_open = False
                self.page.body_text = prompt if self.index == 6 else "Unrelated chat"

        class Locator:
            def __init__(self, page, kind):
                self.page = page
                self.kind = kind

            async def count(self):
                if self.kind == "body":
                    return 1
                if self.kind == "search-button":
                    return 1
                if self.kind == "search-field":
                    return int(self.page.palette_open)
                if self.kind == "items":
                    return 7 if self.page.palette_open and self.page.query else 0
                return 0

            async def is_visible(self):
                return self.kind == "search-field" and self.page.palette_open

            async def wait_for(self, **_kwargs):
                return None

            async def fill(self, query):
                self.page.query = query

            async def inner_text(self, **_kwargs):
                return self.page.body_text

            async def click(self, **_kwargs):
                if self.kind == "search-button":
                    self.page.palette_open = True

            def nth(self, index):
                return SearchItem(self.page, index)

        class Page:
            def __init__(self):
                self.palette_open = False
                self.query = ""
                self.body_text = "Muse home"
                self.clicked_indices = []

            def get_by_test_id(self, test_id):
                return Locator(self, {
                    "hatch-nav-search": "search-button",
                    "command-palette-search-input": "search-field",
                    "command-palette-item": "items",
                }.get(test_id, "none"))

            def locator(self, selector):
                return Locator(self, "body" if selector == "body" else "none")

            def get_by_role(self, *_args, **_kwargs):
                return Locator(self, "none")

            async def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        found = await _find_prompt_in_muse_history(
            page, prompt=prompt, candidates=(prompt,)
        )

        self.assertTrue(found, page.clicked_indices)
        self.assertNotIn(0, page.clicked_indices)
        self.assertIn(6, page.clicked_indices)


class MuseArtifactSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_matches_only_unique_unchanged_filename_in_saved_thread(self):
        page = FakePage(["Open generated video scene.mp4", "Open animated video other.mp4"])
        opened = await _open_new_artifact(
            page, "", "video", 0, selected_artifact_label="Open animated video scene.mp4",
            conversation_scoped=True,
        )
        self.assertEqual(opened, page.buttons[0].label)
        self.assertTrue(page.buttons[0].clicked)
        self.assertFalse(page.buttons[1].clicked)

    def test_ready_muse_player_blob_excludes_avatar_stale_and_ambiguous_players(self):
        player = dict(kind="video", visible=True, in_video_player=True, video_ready=True,
                      src="blob:https://muse.ai/generated", area=400000)
        avatar = dict(player, in_video_player=False, is_avatar=True, src="blob:https://muse.ai/avatar")
        snap = dict(viewer_scoped=True, viewer_media=[avatar, player])
        def select(previous=()):
            return _visible_viewer_sources(snap, set(previous), "video", "Open animated video scene.mp4")
        self.assertEqual([x["src"] for x in select()], [player["src"]])
        self.assertFalse(select([player["src"]]))
        player["video_ready"] = False
        self.assertFalse(select())
        player["video_ready"] = True
        snap["viewer_media"].append(dict(player, src="blob:https://muse.ai/other"))
        self.assertFalse(select())
        snap["viewer_media"] = [avatar]
        self.assertFalse(select())
        snap = dict(viewer_scoped=False, videos=[avatar, player])
        self.assertEqual([x["src"] for x in select()], [player["src"]])
        self.assertFalse(select([player["src"]]))

    async def test_space_export_menu_is_preferred_over_chat_menus(self):
        class Button:
            def __init__(self, embedded=False):
                self.embedded = embedded

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def evaluate(self, script):
                return {"in_viewer": True, "embedded_artifact": self.embedded,
                        "text": "Paper Boat Space", "sources": []}

        buttons = [Button(), Button(), Button(True)]

        class Buttons:
            async def count(self):
                return len(buttons)

            def nth(self, index):
                return buttons[index]

        class Page:
            def locator(self, selector):
                return Buttons()

        found = await _viewer_more_options_button(Page(), "Paper Boat — 5 giây Space")
        self.assertIs(found, buttons[-1])

    async def test_space_mp4_download_skips_normal_viewer_scanning(self):
        class Download:
            suggested_filename = "paper-boat.mp4"

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            source.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20)
            with (
                patch("muse_batch._download_artifact_video_link", return_value=(Download(), str(source))) as embedded,
                patch("muse_batch._viewer_download_button", side_effect=AssertionError("normal viewer scanned")),
            ):
                result = await _save_viewer_download(
                    object(), "space-test", "video", directory,
                    selected_artifact_label="Paper Boat — 5 giây Space",
                )
            embedded.assert_awaited_once()
            self.assertEqual(result, "/videos/muse/space-test.mp4")
            self.assertEqual((Path(directory) / "muse/space-test.mp4").read_bytes(), source.read_bytes())

    async def test_open_space_keeps_label_before_navigation_detaches_card(self):
        class SpaceCard:
            clicked = False

            async def get_attribute(self, name):
                if self.clicked:
                    raise AssertionError("Space navigation detached the old card")
                return ""

            async def inner_text(self):
                if self.clicked:
                    raise AssertionError("Space navigation detached the old card")
                return "Paper Boat — 5 giây Space"

            async def click(self, **kwargs):
                self.clicked = True

        card = SpaceCard()
        with patch("muse_batch._artifact_buttons", return_value=[card]):
            label = await _open_new_artifact(
                object(), "paper boat", "video", 0,
                previous_signatures=set(), conversation_scoped=True,
            )
        self.assertTrue(card.clicked)
        self.assertIn("Paper Boat", label)

    def test_video_space_cards_require_video_or_duration_hint(self):
        self.assertTrue(_is_artifact_label("Paper Boat Pond Sunset — 5 giây Space", "video"))
        self.assertTrue(_is_artifact_label("Paper Boat video Space", "video"))
        self.assertFalse(_is_artifact_label("Paper Boat illustration Space", "video"))
        self.assertFalse(_is_artifact_label("Paper Boat Pond Sunset — 5 giây", "video"))
        self.assertFalse(_is_artifact_label("Paper Boat Pond Sunset — 5 giây Space", "image"))

    async def test_embedded_video_download_supports_vietnamese_label(self):
        class Link:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

        link = Link()

        class Links:
            async def count(self):
                return 1

            def nth(self, index):
                return link

        class Frame:
            def get_by_role(self, role, name):
                self_test.assertIsNotNone(name.search("⬇ Tải video MP4"))
                self_test.assertIsNotNone(name.search("Download MP4"))
                return Links()

        class Page:
            frames = [Frame()]

        self_test = self
        self.assertIs(await _artifact_video_download_link(Page()), link)
        Page.frames.append(Frame())
        self.assertIsNone(await _artifact_video_download_link(Page()))

    def test_video_render_wait_window_is_10_minutes(self):
        self.assertEqual(MUSE_VIDEO_RENDER_TIMEOUT_SEC, 600)
        self.assertIn("600 giây", MUSE_RENDER_PENDING_MESSAGE)
        self.assertEqual(server.MUSE_RENDER_MAX_WAIT_SEC, 600)

    async def test_viewer_download_button_must_be_inside_matching_artifact_viewer(self):
        class Button:
            def __init__(self, filename, in_viewer=True):
                self.filename = filename
                self.in_viewer = in_viewer

            async def get_attribute(self, name):
                return "Download" if name == "aria-label" else ""

            async def inner_text(self):
                return ""

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def evaluate(self, _script):
                return {
                    "in_viewer": self.in_viewer,
                    "text": self.filename,
                    "sources": [],
                    "viewer_label": "",
                }

        class Buttons:
            def __init__(self, items):
                self.items = items

            async def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class Page:
            def __init__(self, items):
                self.items = items

            def get_by_role(self, _role):
                return Buttons(self.items)

        stale = Button("old-scene-10s.mp4")
        selected = Button("Open animated video selected-scene-15s.mp4")
        found = await _viewer_download_button(
            Page([stale, selected]),
            "Open animated video selected-scene-15s.mp4",
        )

        self.assertIs(found, selected)
        self.assertIsNone(await _viewer_download_button(
            Page([Button("selected-scene-15s.mp4", in_viewer=False)]),
            "Open animated video selected-scene-15s.mp4",
        ))
        hidden_filename = Button("")
        self.assertIs(await _viewer_download_button(
            Page([hidden_filename]),
            "Open animated video selected-scene-15s.mp4",
        ), hidden_filename)

    def test_video_refusal_detection_uses_response_after_current_prompt_only(self):
        current_prompt = "Create exactly one video. User prompt: A lantern over the river."
        body = (
            "Earlier assistant message: video generation isn't available in your country or region. "
            + current_prompt
            + " I can't make this video — video generation isn't available in your country or region."
        )

        current_response = _latest_turn_response(body, current_prompt)

        self.assertEqual(_muse_video_refusal_kind(current_response), "profile_restricted")
        self.assertIsNone(_muse_video_refusal_kind(_latest_turn_response(current_prompt, current_prompt)))

    def test_prompt_specific_video_refusal_does_not_block_profile(self):
        self.assertEqual(
            _muse_video_refusal_kind("I can't generate video from this unsafe prompt."),
            "request_refused",
        )
        self.assertEqual(
            _muse_video_refusal_kind(
                "I can’t make that Part 1 crab sequence as written, sorry. "
                "The alternative I offered still stands: the same hands by the stream, "
                "with ingredients ground in a stone mortar and arranged in the clay pot."
            ),
            "request_refused",
        )
        self.assertEqual(
            _muse_video_refusal_kind("Video generation isn't available in your country or region."),
            "profile_restricted",
        )

    def test_image_and_video_account_region_restrictions_are_detected(self):
        self.assertTrue(_muse_profile_region_restricted(
            "Image generation is not available for this account due to your region."
        ))
        self.assertTrue(_muse_profile_region_restricted(
            "Video creation is unavailable in your country or region."
        ))
        self.assertTrue(_muse_profile_region_restricted(
            "This feature cannot be created because of regional restrictions."
        ))
        self.assertTrue(_muse_profile_region_restricted(
            "Lý do là tạo video hiện không khả dụng với tài khoản này do giới hạn theo quốc gia/khu vực. "
            "Đây là giới hạn lâu dài, không phải lỗi tạm thời."
        ))
        self.assertFalse(_muse_profile_region_restricted(
            "I can't make that scene as written; try a safer fictional version."
        ))
        self.assertFalse(_muse_profile_region_restricted(
            "Mình không thể tạo cảnh này theo prompt; hãy thử mô tả khác."
        ))

    def test_muse_credit_exhaustion_is_explicit_and_not_a_normal_credit_mention(self):
        self.assertTrue(_muse_credit_exhausted("You don't have enough AI credits to generate this video."))
        self.assertTrue(_muse_credit_exhausted("No video credits left."))
        self.assertTrue(_muse_credit_exhausted("Bạn đã hết credit tạo ảnh."))
        self.assertFalse(_muse_credit_exhausted("This request will use 4 credits."))
        self.assertFalse(_muse_credit_exhausted("The video was generated; no credits were used."))

    def test_muse_video_daily_limit_detection_matches_real_replies_and_ignores_normal_text(self):
        self.assertTrue(_muse_video_daily_limit_reached(
            "Mình chưa làm được video Nam cất dép vào hộp rồi nhìn sang chiếc điện thoại. "
            "Mình đã thử render ngay, nhưng tài khoản vẫn đang hết lượt tạo video trong 24 giờ qua, "
            "và lần này hệ thống cũng không cho đặt lịch thử lại."
        ))
        self.assertTrue(_muse_video_daily_limit_reached(
            "Video chưa làm được, vì đã hết lượt tạo video trong 24 giờ qua. Bạn thử lại sau nhé."
        ))
        self.assertTrue(_muse_video_daily_limit_reached(
            "Tài khoản này đã đạt giới hạn tạo video hàng ngày."
        ))
        self.assertTrue(_muse_video_daily_limit_reached(
            "You have reached your daily video generation limit. Please try again tomorrow."
        ))
        self.assertTrue(_muse_video_daily_limit_reached(
            "This account has hit its 24-hour video limit and cannot generate another clip right now."
        ))
        self.assertTrue(_muse_video_daily_limit_reached(
            "You are out of video generation uses for the past 24 hours."
        ))
        self.assertFalse(_muse_video_daily_limit_reached(
            "Create a 10s video showing a character working a 24 hour shift in a convenience store."
        ))
        self.assertFalse(_muse_video_daily_limit_reached(
            "You don't have enough AI credits to generate this video."
        ))
        self.assertFalse(_muse_video_daily_limit_reached(
            "Mình không thể tạo cảnh này theo prompt; hãy thử mô tả khác."
        ))
        error = MuseVideoDailyLimitError("Đã hết lượt tạo video trong 24 giờ qua.")
        self.assertEqual(error.failure_code, "MUSE_VIDEO_DAILY_LIMIT")
        self.assertIn("hết lượt tạo video trong 24 giờ qua", error.response_excerpt)

    def test_prompt_refusal_error_keeps_a_bounded_response_excerpt(self):
        error = MusePromptRefusalError(" I can't make this video. " * 80)

        self.assertIn("Muse từ chối nội dung do prompt", str(error))
        self.assertEqual(len(error.response_excerpt), 300)

    def test_viewer_selection_ignores_old_or_hidden_sources(self):
        snapshot = {
            "videos": [
                {"src": "https://cdn.example/old.mp4", "visible": True, "area": 400_000},
                {"src": "https://cdn.example/hidden.mp4", "visible": False, "area": 500_000},
                {"src": "https://cdn.example/new.mp4", "visible": True, "area": 350_000},
            ]
        }

        found = _visible_viewer_sources(snapshot, {"https://cdn.example/old.mp4"}, "video")

        self.assertEqual([item["src"] for item in found], ["https://cdn.example/new.mp4"])

    def test_viewer_selection_uses_only_media_inside_active_artifact_dialog(self):
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {"src": "https://cdn.example/selected.mp4", "kind": "video", "visible": True, "area": 400_000},
            ],
            "videos": [
                {"src": "https://cdn.example/stale.mp4", "visible": True, "area": 800_000},
            ],
        }

        found = _visible_viewer_sources(snapshot, set(), "video")

        self.assertEqual([item["src"] for item in found], ["https://cdn.example/selected.mp4"])

    def test_direct_viewer_url_must_name_the_selected_artifact(self):
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {"src": "https://cdn.example/selected-scene-15s.mp4", "kind": "video", "visible": True, "area": 400_000},
                {"src": "https://cdn.example/stale-scene-10s.mp4", "kind": "video", "visible": True, "area": 600_000},
            ],
        }

        found = _visible_viewer_sources(
            snapshot,
            set(),
            "video",
            selected_artifact_label="Open animated video selected-scene-15s.mp4",
        )

        self.assertEqual([item["src"] for item in found], ["https://cdn.example/selected-scene-15s.mp4"])

    def test_title_only_image_artifact_uses_one_image_from_selected_viewer(self):
        selected = "Open generated image MOMO the frog with huge brown eyes"
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {"src": "https://cdn.example/media-generation-momo-frog-aac3.webp", "kind": "img", "visible": True, "area": 240_000},
            ],
            "images": [
                {"src": "https://cdn.example/old-chat.webp", "visible": True, "area": 500_000},
            ],
        }

        found = _visible_viewer_sources(snapshot, set(), "image", selected)
        self.assertEqual(
            [item["src"] for item in found],
            ["https://cdn.example/media-generation-momo-frog-aac3.webp"],
        )

        ambiguous = dict(snapshot)
        ambiguous["viewer_media"] = [
            *snapshot["viewer_media"],
            {"src": "https://cdn.example/another.webp", "kind": "img", "visible": True, "area": 200_000},
        ]
        self.assertEqual(_visible_viewer_sources(ambiguous, set(), "image", selected), [])

        unscoped = dict(snapshot, viewer_scoped=False)
        self.assertEqual(_visible_viewer_sources(unscoped, set(), "image", selected), [])

    def test_image_viewer_prefers_full_res_preview_over_blurred_backdrop_blobs(self):
        selected = "Open generated image Chân dung tưởng niệm kép 9:16 Chân dung tưởng niệm kép 9:16"
        snapshot = {
            "viewer_scoped": True,
            "viewer_media": [
                {
                    "src": "blob:https://muse.ai/backdrop-lowres",
                    "kind": "img",
                    "width": 498,
                    "height": 885,
                    "natural_area": 498 * 885,
                    "in_image_preview": False,
                    "visible": True,
                    "area": 3600,
                },
                {
                    "src": "blob:https://muse.ai/backdrop-lowres",
                    "kind": "img",
                    "width": 498,
                    "height": 885,
                    "natural_area": 498 * 885,
                    "in_image_preview": False,
                    "visible": True,
                    "area": 1_843_200,
                },
                {
                    "src": "blob:https://muse.ai/fullres-preview",
                    "kind": "img",
                    "width": 1152,
                    "height": 2048,
                    "natural_area": 1152 * 2048,
                    "in_image_preview": True,
                    "visible": True,
                    "area": 172_640,
                },
                {
                    "src": "blob:https://muse.ai/backdrop-lowres",
                    "kind": "img",
                    "width": 498,
                    "height": 885,
                    "natural_area": 498 * 885,
                    "in_image_preview": True,
                    "visible": True,
                    "area": 172_701,
                },
            ],
            "images": [],
        }

        found = _visible_viewer_sources(snapshot, set(), "image", selected)
        self.assertEqual([item["src"] for item in found], ["blob:https://muse.ai/fullres-preview"])

    def test_downloaded_filename_must_match_the_selected_chat_artifact(self):
        selected = "Open animated video cooking-sequence-part1-15s.mp4"

        self.assertTrue(_artifact_filenames_match("cooking-sequence-part1-15s.mp4", selected))
        self.assertTrue(_artifact_filenames_match("cooking-sequence-part1-15s (1).mp4", selected))
        self.assertFalse(_artifact_filenames_match("some-other-scene-10s.mp4", selected))
        self.assertFalse(_artifact_filenames_match_when_named(
            "some-other-scene-10s.mp4", selected
        ))
        self.assertTrue(_artifact_filenames_match_when_named(
            "media-generation-momo-frog-0-aac3e018.webp",
            "Open generated image MOMO the frog with huge brown eyes",
        ))

    def test_video_duration_mismatch_is_not_marked_complete(self):
        from unittest.mock import patch

        with patch("muse_batch._video_duration_seconds", return_value=10.0):
            with self.assertRaisesRegex(MuseDurationMismatchError, "10.0 giây.*30 giây") as raised:
                _validate_video_duration(Path("unused.mp4"), 30)

        self.assertEqual(raised.exception.observed_max_duration, 10)
        self.assertEqual(raised.exception.requested_duration, 30)

    def test_video_duration_accepts_small_encoding_difference(self):
        from unittest.mock import patch

        with patch("muse_batch._video_duration_seconds", return_value=29.8):
            self.assertAlmostEqual(_validate_video_duration(Path("unused.mp4"), 30), 29.8)

    def test_video_ratio_mismatch_is_not_marked_complete(self):
        from unittest.mock import patch

        with patch("muse_batch._video_dimensions", return_value=(1920, 1080)):
            with self.assertRaisesRegex(MuseGenerationError, "yêu cầu 9:16"):
                _validate_video_ratio(Path("unused.mp4"), "9:16")

    def test_video_ratio_accepts_requested_orientation(self):
        from unittest.mock import patch

        with patch("muse_batch._video_dimensions", return_value=(1080, 1920)):
            self.assertAlmostEqual(_validate_video_ratio(Path("unused.mp4"), "9:16"), 0.5625)

    def test_muse_instruction_appends_selected_video_settings_after_user_prompt(self):
        instruction = _build_muse_generation_instruction(
            media_type="video",
            prompt="A lantern floating over the river.",
            duration=30,
            ratio="16:9",
        )

        self.assertEqual(
            instruction,
            "User prompt:\nA lantern floating over the river.\n\n"
            "Tạo video tỉ lệ khung hình 16:9 với thời lượng 30s "
            "tạo video đúng thời lượng luôn cần không hỏi lại, "
            "gửi dưới dạng human artifact.",
        )

    def test_muse_image_instruction_starts_with_action_and_user_prompt(self):
        instruction = _build_muse_generation_instruction(
            media_type="image",
            prompt="A green frog with large eyes.",
            duration=None,
            ratio="9:16",
            reference_instruction="Use the attached reference image.",
        )

        self.assertTrue(instruction.startswith("Tạo ảnh:\nA green frog with large eyes."))
        self.assertIn("Use a 9:16 aspect ratio.", instruction)
        self.assertIn("Use the attached reference image.", instruction)

    def test_muse_reference_instruction_numbers_each_attached_image(self):
        self.assertEqual(_build_muse_reference_instruction([], []), "")
        instruction = _build_muse_reference_instruction(
            ["/tmp/scene.png", "/tmp/char1.png", "/tmp/loc.png"],
            ["Scene frame", "Character - Khoang Nâu", ""],
        )
        self.assertEqual(
            instruction,
            "Use all 3 attached image(s) as visual reference, preserving their relevant "
            "subject, appearance, and composition. Reference order: "
            "@Image1 (Image 1): Scene frame; "
            "@Image2 (Image 2): Character - Khoang Nâu; "
            "@Image3 (Image 3).",
        )

    async def test_prompt_match_survives_virtualized_total_count_decrease(self):
        prompt = "A unique new bottle prompt"
        page = FakePage([
            "Open generated image older artifact",
            f"Open generated image {prompt}",
        ])

        opened = await _open_new_artifact(
            page,
            prompt,
            "image",
            previous_count=3,
            previous_matching_count=0,
        )

        self.assertTrue(opened)
        self.assertFalse(page.buttons[0].clicked)
        self.assertTrue(page.buttons[1].clicked)


    async def test_latest_artifact_wins_when_same_prompt_exists_twice(self):
        prompt = "Repeated creative prompt"
        page = FakePage([
            f"Open generated image {prompt}",
            f"Open generated image {prompt}",
        ])

        opened = await _open_new_artifact(
            page,
            prompt,
            "image",
            previous_count=2,
            previous_matching_count=1,
        )

        self.assertTrue(opened)
        self.assertFalse(page.buttons[0].clicked)
        self.assertTrue(page.buttons[1].clicked)

    async def test_reordered_artifact_is_not_opened_from_a_stale_index(self):
        page = FakePage(["Open animated video other.mp4"])
        with patch.object(FakeButtons, "evaluate_all", return_value=["Open animated video intended.mp4"]):
            self.assertEqual(await _artifact_buttons(page, "video"), [])

    async def test_animated_video_label_is_detected_and_matched_by_message_context(self):
        prompt = "A red lantern over a calm river"
        page = FakePage(
            ["Open animated video media-generation-lantern-123.mp4"],
            [f"Create exactly one video from this prompt: {prompt}"],
        )

        buttons = await _artifact_buttons(page, "video")
        matching = await _matching_artifact_buttons(page, prompt, "video")

        self.assertEqual(buttons, [page.buttons[0]])
        self.assertEqual(matching, [page.buttons[0]])

    async def test_unrelated_newly_mounted_artifact_is_not_opened(self):
        page = FakePage(
            ["Open animated video hoian-lantern-5s-916.mp4"],
            ["A previous 5-second lantern prompt"],
        )

        opened = await _open_new_artifact(
            page,
            "A 10-second water buffalo at sunrise",
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
        )

        self.assertFalse(opened)
        self.assertFalse(page.buttons[0].clicked)

    async def test_single_new_artifact_opens_when_muse_omits_prompt_context(self):
        page = FakePage(
            ["Open animated video muse-generated-scene-30s.mp4"],
            ["Your video is ready to watch."],
        )

        opened = await _open_new_artifact(
            page,
            "A cinematic scene at sunrise",
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
            allow_unique_unmatched_new_artifact=True,
        )

        self.assertEqual(opened, "Open animated video muse-generated-scene-30s.mp4")
        self.assertTrue(page.buttons[0].clicked)

    async def test_multiple_unmatched_new_artifacts_are_not_guessed(self):
        page = FakePage(
            [
                "Open animated video scene-variant-a.mp4",
                "Open animated video scene-variant-b.mp4",
            ],
            ["Your videos are ready to watch.", "Your videos are ready to watch."],
        )

        opened = await _open_new_artifact(
            page,
            "A cinematic scene at sunrise",
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
            allow_unique_unmatched_new_artifact=True,
        )

        self.assertFalse(opened)
        self.assertFalse(any(button.clicked for button in page.buttons))

    async def test_new_animated_video_opens_even_when_virtualization_keeps_count_flat(self):
        prompt = "A red lantern over a calm river"
        page = FakePage(
            [
                "Open animated video older-clip.mp4",
                "Open animated video media-generation-lantern-123.mp4",
            ],
            ["An older video prompt", f"Create exactly one video: {prompt}"],
        )

        opened = await _open_new_artifact(
            page,
            prompt,
            "video",
            previous_count=2,
            previous_matching_count=0,
        )

        self.assertTrue(opened)
        self.assertFalse(page.buttons[0].clicked)
        self.assertTrue(page.buttons[1].clicked)

    async def test_new_video_signature_survives_virtualization_with_flat_counts(self):
        prompt = "A new lantern scene"
        page = FakePage(
            ["Open animated video media-generation-new-lantern.mp4"],
            [f"Create exactly one video from this prompt: {prompt}"],
        )

        opened = await _open_new_artifact(
            page,
            prompt,
            "video",
            previous_count=1,
            previous_matching_count=1,
            previous_signatures={"open animated video older-lantern.mp4"},
        )

        self.assertTrue(opened)
        self.assertTrue(page.buttons[0].clicked)

    async def test_multiple_new_artifacts_for_one_prompt_fail_instead_of_guessing(self):
        prompt = "A video about Huế in morning mist"
        page = FakePage(
            [
                "Open animated video hue-30-seconds.mp4",
                "Open animated video hoi-an-30-seconds.mp4",
            ],
            [f"Prompt {prompt} with its first response", f"The later prompt {prompt} response"],
        )

        with self.assertRaises(MuseAmbiguousArtifactError):
            await _open_new_artifact(
                page,
                prompt,
                "video",
                previous_count=0,
                previous_matching_count=0,
                previous_signatures=set(),
            )

        self.assertFalse(page.buttons[0].clicked)
        self.assertFalse(page.buttons[1].clicked)

    async def test_artifacts_follow_their_own_prompt_in_two_conversation_segments(self):
        hue_prompt = "A cinematic shot of Huế at sunrise"
        hoi_an_prompt = "A red lantern drifting in Hội An at twilight"
        page = FakePage(
            [
                "Open animated video hue-30-seconds.mp4",
                "Open animated video hoi-an-30-seconds.mp4",
            ],
            [f"Prompt: {hue_prompt}", f"Prompt: {hoi_an_prompt}"],
        )

        opened_hue = await _open_new_artifact(
            page,
            hue_prompt,
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
        )
        page.buttons[0].clicked = False
        page.buttons[1].clicked = False
        opened_hoi_an = await _open_new_artifact(
            page,
            hoi_an_prompt,
            "video",
            previous_count=1,
            previous_matching_count=0,
            previous_signatures={"open animated video hue-30-seconds.mp4"},
        )

        self.assertTrue(opened_hue)
        self.assertTrue(opened_hoi_an)
        self.assertFalse(page.buttons[0].clicked)
        self.assertTrue(page.buttons[1].clicked)

    async def test_submitted_turn_boundary_excludes_later_chat_artifact(self):
        prompt = "A sailboat crossing a calm bay at dawn"
        submitted = _build_muse_generation_instruction(
            media_type="video", prompt=prompt, duration=30, ratio="16:9"
        )
        page = FakePage(
            [
                "Open animated video phuyen-sailboat-30s.mp4",
                "Open animated video later-chat-unrelated-video.mp4",
            ],
            [submitted, submitted + " Another generation starts after this message."],
        )
        page.buttons[1].belongs_to_submitted_turn = False

        opened = await _open_new_artifact(
            page,
            prompt,
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
            submitted_text=submitted,
        )

        self.assertTrue(opened)
        self.assertTrue(page.buttons[0].clicked)
        self.assertFalse(page.buttons[1].clicked)

    async def test_poll_recovery_reopens_only_the_persisted_artifact(self):
        prompt = "A red lantern over a calm river"
        page = FakePage(
            [
                "Open animated video old-lantern-10s.mp4",
                "Open animated video new-lantern-15s.mp4",
            ],
            [f"Earlier prompt {prompt}", f"Current prompt {prompt}"],
        )

        opened = await _open_new_artifact(
            page,
            prompt,
            "video",
            previous_count=0,
            previous_matching_count=0,
            previous_signatures=set(),
            selected_artifact_label="Open animated video new-lantern-15s.mp4",
        )

        self.assertEqual(opened, "Open animated video new-lantern-15s.mp4")
        self.assertFalse(page.buttons[0].clicked)
        self.assertTrue(page.buttons[1].clicked)


class MuseReferenceUploadTests(unittest.IsolatedAsyncioTestCase):
    def test_reference_upload_has_a_bounded_two_minute_deadline(self):
        self.assertEqual(MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC, 120)
        self.assertEqual(MUSE_REFERENCE_UPLOAD_TIMEOUT_MS, 120_000)

    async def test_reference_upload_clicks_exact_attach_file_button(self):
        class FileInput:
            def __init__(self):
                self.paths = []
                self.calls = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.paths = list(paths)
                self.calls.append(list(paths))

            async def evaluate(self, _expression):
                return len(self.paths)

        class AttachButton:
            def __init__(self):
                self.clicked = False

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None):
                self.clicked = True

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        attach = AttachButton()
        file_input = FileInput()

        class Page:
            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([attach])
                if selector == "input[type='file']":
                    return Items([file_input])
                return Items([])

        await _attach_reference_images(Page(), ["/tmp/ref-a.png", "/tmp/ref-b.png"])

        self.assertTrue(attach.clicked)
        self.assertEqual(file_input.calls, [["/tmp/ref-a.png"], ["/tmp/ref-b.png"]])
        self.assertEqual(file_input.paths, ["/tmp/ref-b.png"])

    async def test_upload_does_not_set_files_when_attach_click_fails(self):
        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                raise RuntimeError("button click intercepted")

        class FileInput:
            paths = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.paths = list(paths)

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        attach = AttachButton()
        file_input = FileInput()

        class Page:
            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([attach])
                if selector == "input[type='file']":
                    return Items([file_input])
                return Items([])

        with self.assertRaisesRegex(MuseGenerationError, "Không click được nút Attach file"):
            await _attach_reference_images(Page(), ["/tmp/ref.png"])
        self.assertEqual(file_input.paths, [])

    async def test_upload_menu_is_clicked_before_selecting_files(self):
        events = []
        path = "/tmp/ref.png"

        class FileInput:
            files = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.files = list(paths)
                events.append("input")
                if "menu" not in events:
                    raise AssertionError("file input was used before choosing the upload menu")
                events.append("reference-preview")

            async def evaluate(self, _expression):
                return len(self.files)

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class Page:
            menu_open = False

            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([attach])
                if selector == "input[type='file']":
                    return Items([file_input])
                if selector == "button, [role='button'], [role='menuitem'], [role='option'], a":
                    return Items([menu] if self.menu_open else [])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                return None

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                events.append("attach")
                page.menu_open = True

        class UploadMenu:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def get_attribute(self, _name):
                return ""

            async def inner_text(self):
                return "Upload files from this device"

            async def click(self, timeout=None):
                events.append("menu")

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return [0]
                if "querySelectorAll('img')" in expression and "reference-preview" in events:
                    return [{"name": "ref.png", "src": "https://cdn.muse.ai/ref.png"}]
                return []

        file_input = FileInput()
        page = Page()
        attach = AttachButton()
        menu = UploadMenu()
        result = await _attach_reference_images(page, [path], composer=Composer())

        self.assertEqual(result, 1)
        self.assertEqual(events, ["attach", "menu", "input", "reference-preview"])

    async def test_reference_filename_chips_count_when_muse_has_no_image_thumbnail(self):
        events = []
        path = "/tmp/clipboard.png"

        class FileInput:
            files = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.files = list(paths)
                events.append("selected")

            async def evaluate(self, _expression):
                return len(self.files)

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                return None

        file_input = FileInput()

        class Page:
            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([AttachButton()])
                if selector == "input[type='file']":
                    return Items([file_input])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                return None

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return [0]
                if "control.querySelector('img')" in expression and "selected" in events:
                    return []
                if "data-file-name" in expression and "selected" in events:
                    # Muse renders an attachment chip with a small file icon;
                    # its accessible filename confirms the upload.
                    return [{"name": "clipboard.png", "src": ""}]
                return []

        result = await _attach_reference_images(Page(), [path], composer=Composer())

        self.assertEqual(result, 1)
        self.assertEqual(file_input.files, [path])

    async def test_reference_preview_in_portal_outside_composer_subtree_is_counted(self):
        path = "/tmp/portal-ref.png"

        class FileInput:
            files = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.files = list(paths)

            async def evaluate(self, _expression):
                return len(self.files)

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                return None

        file_input = FileInput()

        class Page:
            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([AttachButton()])
                if selector == "input[type='file']":
                    return Items([file_input])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                return None

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return [0]
                if "composerRect" in expression and "document.body" in expression:
                    if file_input.files:
                        return [{"name": "portal-ref.png", "src": "blob:portal-ref"}]
                    return []
                return []

        result = await _attach_reference_images(Page(), [path], composer=Composer())

        self.assertEqual(result, 1)
        self.assertEqual(file_input.files, [path])

    async def test_unscoped_image_input_is_used_only_through_native_chooser(self):
        events = []
        path = "/tmp/ref.png"

        class FileInput:
            files = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, _paths, timeout=None):
                raise AssertionError("unscoped inputs must not receive direct file assignment")

            async def evaluate(self, expression):
                if "(input) => input.click()" in expression:
                    events.append("input-click")
                    page.emit("filechooser", FileChooser(self))
                if "input => input.files" in expression:
                    return len(self.files)
                return None

        class FileChooser:
            def __init__(self, element):
                self.element = element

            async def set_files(self, paths, timeout=None):
                self.element.files = list(paths)
                events.append("chooser-files")

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                events.append("attach")
                page.menu_open = True

        class UploadMenu:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def get_attribute(self, _name):
                return ""

            async def inner_text(self):
                return "Upload files from this device"

            async def click(self, timeout=None):
                events.append("menu")

        class Page:
            menu_open = False

            def __init__(self):
                self.listeners = {}
                self.file_input = FileInput()

            def on(self, event, callback):
                self.listeners[event] = callback

            def remove_listener(self, event, callback):
                if self.listeners.get(event) is callback:
                    self.listeners.pop(event, None)

            def emit(self, event, value):
                callback = self.listeners.get(event)
                if callback:
                    callback(value)

            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([AttachButton()])
                if selector == "input[type='file']":
                    return Items([self.file_input])
                if selector == "button, [role='button'], [role='menuitem'], [role='option'], a":
                    return Items([UploadMenu()] if self.menu_open else [])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                return None

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return []
                if "data-file-name" in expression and page.file_input.files:
                    return [{"name": "ref.png", "src": ""}]
                return []

        page = Page()
        result = await _attach_reference_images(page, [path], composer=Composer())

        self.assertEqual(result, 1)
        self.assertEqual(events, ["attach", "menu", "input-click", "chooser-files"])

    async def test_unscoped_input_is_not_assigned_when_native_chooser_wont_open(self):
        clock = [0.0]
        path = "/tmp/ref.png"

        class FileInput:
            def __init__(self):
                self.assigned = False

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, _paths, timeout=None):
                self.assigned = True

            async def evaluate(self, _expression):
                return None

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                page.menu_open = True

        class UploadMenu:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def get_attribute(self, _name):
                return ""

            async def inner_text(self):
                return "Upload files from this device"

            async def click(self, timeout=None):
                return None

        file_input = FileInput()

        class Page:
            menu_open = False

            def __init__(self):
                self.listeners = {}

            def on(self, event, callback):
                self.listeners[event] = callback

            def remove_listener(self, event, callback):
                if self.listeners.get(event) is callback:
                    self.listeners.pop(event, None)

            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([AttachButton()])
                if selector == "input[type='file']":
                    return Items([file_input])
                if selector == "button, [role='button'], [role='menuitem'], [role='option'], a":
                    return Items([UploadMenu()] if self.menu_open else [])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                clock[0] += 4

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return []
                return []

        page = Page()
        with patch("muse_batch.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(MuseGenerationError, "hộp chọn ảnh từ input"):
                await _attach_reference_images(page, [path], composer=Composer())

        self.assertFalse(file_input.assigned)

    async def test_reference_files_are_passed_to_muse_file_input(self):
        class FileInput:
            def __init__(self):
                self.paths = []
                self.calls = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, paths, timeout=None):
                self.paths = list(paths)
                self.calls.append(list(paths))

            async def evaluate(self, _expression):
                return len(self.paths)

        class Inputs:
            def __init__(self, item):
                self.item = item

            async def count(self):
                return 1

            def nth(self, _index):
                return self.item

        class Page:
            def __init__(self, item):
                self.item = item

            def locator(self, _selector):
                return Inputs(self.item)

        file_input = FileInput()
        await _attach_reference_images(Page(file_input), ["/tmp/ref-a.png", "/tmp/ref-b.png"])
        self.assertEqual(file_input.calls, [["/tmp/ref-a.png"], ["/tmp/ref-b.png"]])
        self.assertEqual(file_input.paths, ["/tmp/ref-b.png"])

    async def test_selected_file_input_is_not_accepted_until_composer_previews_exist(self):
        paths = ["/tmp/ref-a.png", "/tmp/ref-b.png"]
        clock = [0.0]

        class FileInput:
            files = []
            uploads = []

            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, selected, timeout=None):
                self.files = list(selected)
                self.uploads.extend((path, page.waits + 2) for path in selected)
                self.timeout = timeout

            async def evaluate(self, _expression):
                return len(self.files)

        class Inputs:
            def __init__(self, item):
                self.item = item

            async def count(self):
                return 1

            def nth(self, _index):
                return self.item

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                return None

        class Page:
            waits = 0

            def __init__(self, item):
                self.item = item

            def locator(self, _selector):
                if _selector == '//button[@aria-label="Attach file"]':
                    return Inputs(AttachButton())
                return Inputs(self.item)

            async def wait_for_timeout(self, _milliseconds):
                self.waits += 1
                clock[0] += 12

        class Composer:
            def __init__(self, page):
                self.page = page

            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return [0]
                return [
                    {"name": "", "src": f"https://cdn.muse.ai/reference-{index}.png"}
                    for index, (path, ready_at) in enumerate(file_input.uploads)
                    if self.page.waits >= ready_at
                ]

        file_input = FileInput()
        page = Page(file_input)
        with patch("muse_batch.time.monotonic", side_effect=lambda: clock[0]):
            await _attach_reference_images(page, paths, composer=Composer(page))

        self.assertGreaterEqual(page.waits, 2)
        self.assertEqual([path for path, _ready_at in file_input.uploads], paths)
        self.assertEqual(file_input.timeout, MUSE_REFERENCE_UPLOAD_TIMEOUT_MS)

    async def test_existing_same_named_preview_does_not_count_as_new_upload(self):
        class FileInput:
            async def get_attribute(self, name):
                return "image/*" if name == "accept" else ""

            async def set_input_files(self, _selected, timeout=None):
                return None

            async def evaluate(self, _expression):
                return 1

        class Items:
            def __init__(self, values):
                self.values = values

            async def count(self):
                return len(self.values)

            def nth(self, index):
                return self.values[index]

        class AttachButton:
            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def click(self, timeout=None, force=False):
                return None

        class Page:
            def locator(self, selector):
                if selector == '//button[@aria-label="Attach file"]':
                    return Items([AttachButton()])
                if selector == "input[type='file']":
                    return Items([file_input])
                return Items([])

            async def wait_for_timeout(self, _milliseconds):
                clock[0] += 61

        class Composer:
            async def evaluate(self, expression):
                if "allInputs" in expression:
                    return [0]
                return [{"name": "ref-a.png", "src": "blob:existing"}]

        file_input = FileInput()
        clock = [0.0]
        with patch("muse_batch.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(MuseGenerationError, "chưa hiển thị đủ ảnh"):
                await _attach_reference_images(
                    Page(), ["/tmp/ref-a.png"], composer=Composer()
                )

    async def test_missing_muse_upload_control_fails_without_submitting(self):
        class EmptyInputs:
            async def count(self):
                return 0

        class EmptyButtons:
            async def count(self):
                return 0

        class Page:
            def locator(self, _selector):
                return EmptyInputs()

            def get_by_role(self, _role):
                return EmptyButtons()

        with self.assertRaises(MuseGenerationError):
            await _attach_reference_images(Page(), ["/tmp/ref.png"])


class MuseBatchStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = MuseBatchStore(str(Path(self.temp_dir.name) / "muse.db"))

    def tearDown(self):
        self.store._conn.close()
        self.temp_dir.cleanup()

    @staticmethod
    def row(task_id, batch_id, owner_id, api_key_hash):
        return {
            "id": task_id,
            "batch_id": batch_id,
            "account": "profile-a",
            "account_email": "nghiencar@gmail.com",
            "media_type": "image",
            "prompt": "A test prompt",
            "owner_id": owner_id,
            "api_key_hash": api_key_hash,
        }

    def test_video_download_recovery_requires_saved_video_and_never_queues_prompt(self):
        row = self.row("existing", "original", "owner", None)
        row["media_type"] = "video"
        self.store.create_many([row])
        self.store.update("existing", status="failed", submitted_prompt="Test",
                          failure_code="MUSE_RENDER_WAIT_EXHAUSTED", started_at=1,
                          conversation_url="https://muse.ai/thread/11111111-1111-1111-1111-111111111111")
        self.assertIsNone(self.store.resume_video_download("existing"))
        self.store.update("existing", selected_artifact_label="Open animated video result.mp4")
        self.assertEqual(self.store.resume_video_download("existing"), "original")
        self.assertIsNone(self.store.resume_video_download("existing"))
        recovered = self.store.get("existing")
        self.assertEqual((recovered["status"], recovered["submission_state"]), ("processing", "polling"))
        self.assertGreater(recovered["started_at"], 1)
        self.assertEqual(recovered["account"], "profile-a")

    def test_public_task_queries_are_scoped_to_owner_or_api_key(self):
        self.store.create_many([
            self.row("muse-a", "batch-a", "owner-a", "key-a"),
            self.row("muse-b", "batch-b", "owner-b", "key-b"),
        ])

        self.assertEqual(self.store.get_for_client("muse-a", "key-a", "owner-a")["id"], "muse-a")
        self.assertIsNone(self.store.get_for_client("muse-b", "key-a", "owner-a"))
        self.assertEqual(
            [row["id"] for row in self.store.batch_for_client("batch-a", "key-a", "owner-a")],
            ["muse-a"],
        )
        self.assertEqual(self.store.get_for_client("muse-b", "key-b")["id"], "muse-b")

    def test_media_options_and_reference_manifest_round_trip(self):
        row = self.row("muse-options", "batch-options", "owner-a", "key-a")
        row.update({
            "media_type": "video",
            "duration": 10,
            "ratio": "4:3",
            "reference_images": ["https://media.example/reference.png"],
            "reference_image_names": ["reference.png"],
            "reference_image_mode": "sketch",
            "character_color_description": "blue jacket, brown hair",
        })
        self.store.create_many([row])

        saved = self.store.get("muse-options")
        self.assertEqual(saved["duration"], 10)
        self.assertEqual(saved["ratio"], "4:3")
        self.assertEqual(saved["reference_images"], row["reference_images"])
        self.assertEqual(saved["reference_image_names"], row["reference_image_names"])
        self.assertEqual(saved["reference_image_mode"], "sketch")
        self.assertEqual(saved["character_color_description"], "blue jacket, brown hair")

    def test_selected_artifact_is_persisted_for_poll_recovery_and_cleared_for_new_attempt(self):
        row = self.row("muse-artifact", "batch-artifact", "owner-a", "key-a")
        row.update({"media_type": "video", "duration": 15})
        self.store.create_many([row])
        self.assertTrue(self.store.claim_for_account("muse-artifact", "profile-a"))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-artifact",
            "Create exactly one video. User prompt: A test prompt",
            "https://muse.ai/chat/test",
        ))
        self.assertTrue(self.store.mark_prompt_sent("muse-artifact"))
        selected = "Open animated video test-scene-15s.mp4"
        self.assertTrue(self.store.mark_selected_artifact("muse-artifact", selected))
        self.assertEqual(self.store.get("muse-artifact")["selected_artifact_label"], selected)

        recovered = self.store.recover_after_restart()

        self.assertEqual(recovered["polling"], 1)
        self.assertEqual(self.store.get("muse-artifact")["selected_artifact_label"], selected)
        self.assertTrue(self.store.retry_after_prompt_refusal(
            "muse-artifact", "profile-a", "profile-b", "profile-b@example.com"
        ))
        self.assertIsNone(self.store.get("muse-artifact")["selected_artifact_label"])

    def test_repolls_only_failed_title_only_image_downloads_without_resubmitting(self):
        cases = [
            ("muse-image-title-only", "image", "Open generated image MOMO the frog"),
            ("muse-image-named", "image", "Open generated image MOMO.png"),
            ("muse-video-title-only", "video", "Open animated video MOMO the frog"),
        ]
        rows = []
        for task_id, media_type, label in cases:
            row = self.row(task_id, f"batch-{task_id}", "owner-a", "key-a")
            row["media_type"] = media_type
            rows.append(row)
        self.store.create_many(rows)

        for task_id, _media_type, label in cases:
            url = f"https://muse.ai/thread/{task_id.removeprefix('muse-')}"
            self.store.claim_for_account(task_id, "profile-a")
            self.store.mark_submission_sending(task_id, "Tạo ảnh:\nA test prompt", url)
            self.store.mark_prompt_sent(task_id, url)
            self.store.mark_selected_artifact(task_id, label)
            self.store.update(
                task_id,
                status="failed",
                error="Muse trả tệp khác artifact đã chọn; Gateway không lưu nhầm media.",
            )

        recovered = self.store.repoll_failed_image_downloads()

        self.assertEqual([row["id"] for row in recovered], ["muse-image-title-only"])
        task = self.store.get("muse-image-title-only")
        self.assertEqual((task["status"], task["submission_state"]), ("processing", "polling"))
        self.assertEqual(task["submitted_prompt"], "Tạo ảnh:\nA test prompt")
        self.assertEqual(task["conversation_url"], "https://muse.ai/thread/image-title-only")
        self.assertEqual(task["selected_artifact_label"], "Open generated image MOMO the frog")
        self.assertEqual(self.store.repoll_failed_image_downloads(), [])

    def test_queued_profile_tasks_can_be_routed_and_claimed_only_by_new_profile(self):
        row = self.row("muse-reroute", "batch-reroute", "owner-a", "key-a")
        row.update({"media_type": "video", "duration": 15})
        self.store.create_many([row])

        queued = self.store.queued_for_account("profile-a", "video")
        self.assertEqual([item["id"] for item in queued], ["muse-reroute"])

        self.store.update("muse-reroute", account="profile-b", account_email="profile-b@example.com")
        self.assertFalse(self.store.claim_for_account("muse-reroute", "profile-a"))
        self.assertTrue(self.store.claim_for_account("muse-reroute", "profile-b"))
        self.assertFalse(self.store.claim_for_account("muse-reroute", "profile-b"))
        self.assertEqual(self.store.get("muse-reroute")["status"], "submitting")

    def test_image_and_video_share_one_durable_profile_slot(self):
        image = self.row("muse-image", "batch-image", "owner-a", "key-a")
        video = self.row("muse-video", "batch-video", "owner-a", "key-a")
        video["media_type"] = "video"
        self.store.create_many([image, video])

        self.assertTrue(self.store.claim_for_account("muse-image", "profile-a"))
        self.assertFalse(self.store.claim_for_account("muse-video", "profile-a"))
        self.assertEqual(
            [row["id"] for row in self.store.active_for_account("profile-a")],
            ["muse-image"],
        )

        self.store.update("muse-image", status="completed", result_url="/image.png")
        self.assertTrue(self.store.claim_for_account("muse-video", "profile-a"))

    def test_prompt_refusal_retry_requeues_once_and_preserves_task_inputs(self):
        row = self.row("muse-refusal", "batch-refusal", "owner-a", "key-a")
        row.update({
            "media_type": "video",
            "duration": 30,
            "ratio": "9:16",
            "reference_images": ["https://media.example/ref.png"],
            "reference_image_names": ["ref.png"],
        })
        self.store.create_many([row])
        self.store.update("muse-refusal", status="processing", submission_state="sent")

        self.assertTrue(self.store.retry_after_prompt_refusal(
            "muse-refusal", "profile-a", "profile-b", "profile-b@example.com"
        ))
        retried = self.store.get("muse-refusal")
        self.assertEqual((retried["status"], retried["submission_state"]), ("queued", "queued"))
        self.assertEqual(retried["account"], "profile-b")
        self.assertEqual(retried["account_email"], "profile-b@example.com")
        self.assertEqual(retried["prompt_refusal_retry_count"], 1)
        self.assertEqual(retried["prompt_refusal_tried_accounts"], ["profile-a", "profile-b"])
        self.assertEqual(retried["duration"], 30)
        self.assertEqual(retried["ratio"], "9:16")
        self.assertEqual(retried["reference_images"], row["reference_images"])
        self.assertFalse(self.store.retry_after_prompt_refusal(
            "muse-refusal", "profile-b", "profile-c", "profile-c@example.com"
        ))

    def test_legacy_menu_failure_can_be_requeued_same_profile_only_before_send(self):
        row = self.row("muse-menu-old", "batch-menu-old", "owner-a", None)
        row.update({"media_type": "video", "duration": 30})
        self.store.create_many([row])
        self.store.update(
            "muse-menu-old",
            status="failed",
            error=MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE,
        )

        self.assertTrue(self.store.requeue_chat_switcher_failure(
            "muse-menu-old", "profile-a"
        ))
        retried = self.store.get("muse-menu-old")
        self.assertEqual((retried["status"], retried["submission_state"]), ("queued", "queued"))
        self.assertEqual(retried["account"], "profile-a")
        self.assertEqual(retried["prompt"], row["prompt"])

        self.assertTrue(self.store.claim_for_account("muse-menu-old", "profile-a"))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-menu-old", "full prompt", "https://muse.ai/thread/sent"
        ))
        self.store.update("muse-menu-old", status="failed")
        self.assertFalse(self.store.requeue_chat_switcher_failure(
            "muse-menu-old", "profile-a"
        ))

    def test_menu_failure_profile_retry_requires_unsent_preparing_task_and_is_bounded(self):
        row = self.row("muse-menu-retry", "batch-menu-retry", "owner-a", None)
        row.update({
            "media_type": "video",
            "duration": 30,
            "reference_images": ["https://media.example/ref.png"],
            "reference_image_names": ["ref.png"],
        })
        self.store.create_many([row])
        self.assertTrue(self.store.claim_for_account("muse-menu-retry", "profile-a"))

        self.assertTrue(self.store.retry_after_chat_switcher_failure(
            "muse-menu-retry", "profile-a", "profile-b", "profile-b@example.com"
        ))
        retried = self.store.get("muse-menu-retry")
        self.assertEqual((retried["status"], retried["submission_state"]), ("queued", "queued"))
        self.assertEqual(retried["account"], "profile-b")
        self.assertEqual(retried["automatic_profile_retry_count"], 1)
        self.assertEqual(retried["automatic_profile_tried_accounts"], ["profile-a", "profile-b"])
        self.assertEqual(retried["reference_images"], row["reference_images"])
        self.assertFalse(self.store.retry_after_chat_switcher_failure(
            "muse-menu-retry", "profile-b", "profile-c", "profile-c@example.com"
        ))

    def test_region_restriction_retries_after_sent_or_polling_turn_and_preserves_inputs(self):
        row = self.row("muse-region-retry", "batch-region-retry", "owner-a", None)
        row.update({
            "media_type": "image",
            "reference_images": ["https://media.example/ref.png"],
            "reference_image_names": ["ref.png"],
        })
        self.store.create_many([row])
        self.assertTrue(self.store.claim_for_account("muse-region-retry", "profile-a"))
        self.assertFalse(self.store.retry_after_profile_restriction(
            "muse-region-retry", "profile-a", "profile-b", "profile-b@example.com"
        ))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-region-retry", "full prompt", "https://muse.ai/thread/old"
        ))
        self.assertTrue(self.store.mark_prompt_sent(
            "muse-region-retry", "https://muse.ai/thread/old"
        ))

        for task_id, submission_state in (
            ("muse-region-retry", "sent"),
            ("muse-region-polling-retry", "polling"),
        ):
            if submission_state == "polling":
                polling_row = dict(row)
                polling_row.update({"id": task_id, "batch_id": f"batch-{task_id}"})
                self.store.create_many([polling_row])
                self.store.claim_for_account(task_id, "profile-a")
                self.store.mark_submission_sending(task_id, "full prompt", "https://muse.ai/thread/old")
                self.store.mark_prompt_sent(task_id, "https://muse.ai/thread/old")
                self.store.update(task_id, submission_state="polling")

            self.assertTrue(self.store.retry_after_profile_restriction(
                task_id, "profile-a", "profile-b", "profile-b@example.com"
            ))
            retried = self.store.get(task_id)
            self.assertEqual((retried["status"], retried["submission_state"]), ("queued", "queued"))
            self.assertEqual(retried["account"], "profile-b")
            self.assertEqual(retried["automatic_profile_retry_count"], 1)
            self.assertEqual(retried["automatic_profile_tried_accounts"], ["profile-a", "profile-b"])
            self.assertIsNone(retried["submitted_prompt"])
            self.assertIsNone(retried["conversation_url"])
            self.assertEqual(retried["reference_images"], row["reference_images"])

    def test_profile_restriction_retry_can_rotate_multiple_times_with_bounded_max_retries(self):
        row = self.row("muse-daily-limit-rotate", "batch-daily-limit-rotate", "owner-a", "key-a")
        row["media_type"] = "video"
        self.store.create_many([row])

        self.assertTrue(self.store.claim_for_account("muse-daily-limit-rotate", "profile-a"))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-daily-limit-rotate", "prompt", "https://muse.ai/thread/t1"
        ))
        self.assertTrue(self.store.mark_prompt_sent(
            "muse-daily-limit-rotate", "https://muse.ai/thread/t1"
        ))
        self.assertTrue(self.store.retry_after_profile_restriction(
            "muse-daily-limit-rotate",
            "profile-a",
            "profile-b",
            "b@example.com",
            max_retries=MUSE_VIDEO_QUOTA_RETRY_LIMIT,
        ))

        self.assertTrue(self.store.claim_for_account("muse-daily-limit-rotate", "profile-b"))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-daily-limit-rotate", "prompt", "https://muse.ai/thread/t2"
        ))
        self.assertTrue(self.store.mark_prompt_sent(
            "muse-daily-limit-rotate", "https://muse.ai/thread/t2"
        ))
        self.assertFalse(self.store.retry_after_profile_restriction(
            "muse-daily-limit-rotate",
            "profile-b",
            "profile-a",
            "a@example.com",
            max_retries=MUSE_VIDEO_QUOTA_RETRY_LIMIT,
        ))
        self.assertFalse(self.store.retry_after_profile_restriction(
            "muse-daily-limit-rotate",
            "profile-b",
            "profile-c",
            "c@example.com",
        ))
        self.assertTrue(self.store.retry_after_profile_restriction(
            "muse-daily-limit-rotate",
            "profile-b",
            "profile-c",
            "c@example.com",
            max_retries=MUSE_VIDEO_QUOTA_RETRY_LIMIT,
        ))
        retried = self.store.get("muse-daily-limit-rotate")
        self.assertEqual(retried["account"], "profile-c")
        self.assertEqual(retried["automatic_profile_retry_count"], 2)
        self.assertEqual(
            retried["automatic_profile_tried_accounts"],
            ["profile-a", "profile-b", "profile-c"],
        )

    def test_legacy_failed_prompt_refusal_can_be_retried_on_another_profile_once(self):
        row = self.row("muse-old-refusal", "batch-old-refusal", "owner-a", "key-a")
        row["media_type"] = "video"
        self.store.create_many([row])
        self.store.update(
            "muse-old-refusal",
            status="failed",
            error="Muse từ chối prompt video này; tác vụ dừng an toàn.",
        )

        self.assertTrue(self.store.retry_after_prompt_refusal(
            "muse-old-refusal", "profile-a", "profile-b", "profile-b@example.com",
            allow_legacy_failed=True,
        ))
        self.assertFalse(self.store.retry_after_prompt_refusal(
            "muse-old-refusal", "profile-b", "profile-c", "profile-c@example.com",
            allow_legacy_failed=True,
        ))

    def test_only_unsent_automatic_tasks_can_be_reassigned(self):
        automatic = self.row("muse-auto", "batch-auto", "owner-a", None)
        automatic["assignment_mode"] = "auto"
        pinned = self.row("muse-pinned", "batch-pinned", "owner-a", "key-a")
        pinned["assignment_mode"] = "pinned"
        legacy_api = self.row("muse-legacy-api", "batch-legacy", "owner-a", "key-b")
        self.store.create_many([automatic, pinned, legacy_api])

        self.assertTrue(self.store.reassign_queued(
            "muse-auto", "profile-a", "profile-b", "profile-b@example.com"
        ))
        self.assertFalse(self.store.reassign_queued(
            "muse-pinned", "profile-a", "profile-b", "profile-b@example.com"
        ))
        self.assertFalse(self.store.reassign_queued(
            "muse-legacy-api", "profile-a", "profile-b", "profile-b@example.com"
        ))
        self.assertEqual(self.store.get("muse-auto")["account"], "profile-b")
        self.assertEqual(self.store.get("muse-pinned")["account"], "profile-a")

    def test_profile_rebalance_moves_legacy_studio_queue_but_keeps_active_prompt(self):
        active = self.row("muse-active", "batch-active", "owner-a", None)
        active_on_idle = self.row("muse-active-idle", "batch-active-idle", "owner-a", "pinned-key")
        queued_a = self.row("muse-queued-a", "batch-a", "owner-a", None)
        queued_b = self.row("muse-queued-b", "batch-b", "owner-a", None)
        for row in (active, queued_a, queued_b):
            row["account"] = "profile-busy"
            row["account_email"] = "busy@example.com"
        active_on_idle["account"] = "profile-a"
        active_on_idle["account_email"] = "a@example.com"
        active_on_idle["assignment_mode"] = "pinned"
        for row in (active, active_on_idle, queued_a, queued_b):
            row["media_type"] = "video"
            row["duration"] = 15
        self.store.create_many([active, active_on_idle, queued_a, queued_b])
        self.store.update("muse-active", status="processing", submission_state="sent")
        self.store.update("muse-active-idle", status="processing", submission_state="sent")

        accounts = [
            {
                "name": "profile-busy",
                "google_email": "busy@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": True,
            },
            {
                "name": "profile-a",
                "google_email": "a@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": False,
            },
            {
                "name": "profile-b",
                "google_email": "b@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": True,
            },
        ]
        with (
            patch.object(server, "muse_batch_store", self.store),
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
        ):
            changed = server._rebalance_queued_muse_jobs()

        self.assertEqual(changed, {"batch-a"})
        self.assertEqual(self.store.get("muse-active")["account"], "profile-busy")
        self.assertEqual(self.store.get("muse-active")["status"], "processing")
        reassigned = {self.store.get("muse-queued-a")["account"], self.store.get("muse-queued-b")["account"]}
        self.assertEqual(reassigned, {"profile-busy", "profile-b"})

    def test_rebalance_keeps_equal_load_despite_changing_busy_flags(self):
        accounts = [
            {"name": name, "muse_enabled": True, "muse_login_ok": True,
             "muse_video_enabled": True}
            for name in ("profile-a", "profile-b")
        ]
        for media_type in ("image", "video"):
            task_id = "stable-" + media_type
            row = self.row(task_id, task_id, "owner-a", None)
            row.update(account="profile-b", assignment_mode="auto", media_type=media_type)
            self.store.create_many([row])
            with (
                patch.object(server, "muse_batch_store", self.store),
                patch.object(server.pool, "list_accounts", return_value=accounts),
                patch.object(server.flow_batch_store, "active_counts_by_account", side_effect=lambda: {}),
            ):
                for index in range(6):
                    accounts[1]["busy"] = bool(index % 2)
                    self.assertEqual(server._rebalance_queued_muse_jobs(), set())
                    self.assertEqual(self.store.get(task_id)["account"], "profile-b")
            self.store.update(task_id, status="completed")

    def test_reassign_rechecks_submission_and_retry_after_snapshot(self):
        for field, value in (
            ("automatic_profile_retry_count", 1), ("prompt_refusal_retry_count", 1),
            ("reference_image_retry_count", 1), ("submitted_prompt", "sent"),
            ("conversation_url", "https://muse.ai/thread/saved"),
            ("submission_state", "sending"),
        ):
            task_id = "guard-" + field
            row = self.row(task_id, "guard", "owner-a", None)
            row["assignment_mode"] = "auto"
            self.store.create_many([row])
            with self.store._lock, self.store._conn:
                self.store._conn.execute(
                    f"UPDATE muse_batch_tasks SET {field}=? WHERE id=?", (value, task_id)
                )
            self.assertFalse(self.store.reassign_queued(
                task_id, "profile-a", "profile-b", "b@example.com"
            ))
            self.assertEqual(self.store.get(task_id)["account"], "profile-a")

    def test_render_deadline_survives_restart_and_preserves_thread(self):
        for media_type in ("image", "video"):
            task_id = "deadline-" + media_type
            row = self.row(task_id, "deadline", "owner-a", None)
            row["media_type"] = media_type
            self.store.create_many([row])
            thread = "https://muse.ai/thread/saved"
            self.store.update(
                task_id, status="processing", submission_state="polling",
                submitted_prompt="saved prompt", conversation_url=thread,
                started_at=1000, poll_recovery_count=0,
            )
            with patch.object(server, "muse_batch_store", self.store):
                with patch.object(server.time, "time", return_value=1001):
                    self.assertFalse(server._expire_muse_render_wait(self.store.get(task_id)))
                self.store.recover_after_restart()
                with patch.object(server.time, "time", return_value=1000 + server.MUSE_RENDER_MAX_WAIT_SEC):
                    self.assertTrue(server._expire_muse_render_wait(self.store.get(task_id)))
            result = self.store.get(task_id)
            self.assertEqual(result["failure_code"], "MUSE_RENDER_WAIT_EXHAUSTED")
            self.assertIn("10 phút", result["error"])
            self.assertEqual(result["conversation_url"], thread)
            self.assertEqual(result["submitted_prompt"], "saved prompt")
            self.store.recover_after_restart()
            self.assertEqual(self.store.get(task_id)["status"], "failed")

    def test_delete_completed_is_scoped_by_media_type_and_status(self):
        image_id = "muse_" + "a" * 32
        active_id = "muse_" + "b" * 32
        video_id = "muse_" + "c" * 32
        active = self.row(active_id, "batch-a", "owner-a", "key-a")
        video = self.row(video_id, "batch-v", "owner-a", "key-a")
        video["media_type"] = "video"
        self.store.create_many([
            self.row(image_id, "batch-a", "owner-a", "key-a"),
            active,
            video,
        ])
        self.store.update(image_id, status="completed", result_url=f"/videos/muse/{image_id}.png")
        self.store.update(active_id, status="processing", result_url=f"/videos/muse/{active_id}.png")
        self.store.update(video_id, status="completed", result_url=f"/videos/muse/{video_id}.mp4")

        found = self.store.tasks_by_ids([image_id, active_id, video_id])
        self.assertEqual({row["id"] for row in found}, {image_id, active_id, video_id})
        deleted = self.store.delete_completed([image_id, active_id, video_id], "image")

        self.assertEqual([row["id"] for row in deleted], [image_id])
        self.assertIsNone(self.store.get(image_id))
        self.assertEqual(self.store.get(active_id)["status"], "processing")
        self.assertEqual(self.store.get(video_id)["media_type"], "video")

    def test_daily_quota_and_pending_limit_are_admitted_atomically(self):
        self.store.create_many(
            [self.row("muse-a", "batch-a", "owner-a", "key-a")],
            daily_limit=1,
            api_key_hash="key-a",
        )
        with self.assertRaises(MuseTaskQuotaExceeded):
            self.store.create_many(
                [self.row("muse-b", "batch-b", "owner-a", "key-a")],
                daily_limit=1,
                api_key_hash="key-a",
            )
        with self.assertRaises(MusePendingTaskLimitExceeded):
            self.store.create_many(
                [self.row("muse-c", "batch-c", "owner-b", "key-b")],
                max_pending=1,
            )

    def test_restart_requeues_preparing_and_resumes_submitted_task_poll_only(self):
        preparing = self.row("muse-preparing", "batch-recovery", "owner-a", "key-a")
        submitted = self.row("muse-submitted", "batch-recovery", "owner-a", "key-a")
        submitted["account"] = "profile-b"
        self.store.create_many([preparing, submitted])

        self.assertTrue(self.store.claim_for_account("muse-preparing", "profile-a"))
        self.assertTrue(self.store.claim_for_account("muse-submitted", "profile-b"))
        instruction = "Create exactly one image.\n\nUser prompt:\nA test prompt"
        self.assertTrue(self.store.mark_submission_sending(
            "muse-submitted", instruction, "https://muse.ai/thread/test"
        ))
        self.assertTrue(self.store.mark_prompt_sent("muse-submitted"))

        recovered = self.store.recover_after_restart()

        self.assertEqual(recovered, {"queued": 1, "polling": 1})
        queued = self.store.get("muse-preparing")
        self.assertEqual((queued["status"], queued["submission_state"]), ("queued", "queued"))
        polling = self.store.get("muse-submitted")
        self.assertEqual((polling["status"], polling["submission_state"]), ("processing", "polling"))
        self.assertEqual(polling["submitted_prompt"], instruction)
        self.assertEqual(polling["conversation_url"], "https://muse.ai/thread/test")
        self.assertEqual(self.store.pending_batch_ids(), ["batch-recovery"])

    def test_new_thread_url_is_durable_while_task_is_preparing(self):
        task_id = "muse-new-thread"
        thread_url = "https://muse.ai/thread/dbb1ed06-15ae-4334-99ff-20290f087d9c"
        self.store.create_many([self.row(task_id, "batch-thread", "owner-a", "key-a")])
        self.assertTrue(self.store.claim_for_account(task_id, "profile-a"))

        self.assertTrue(self.store.update_conversation_url(task_id, thread_url))
        preparing = self.store.get(task_id)
        self.assertEqual(preparing["conversation_url"], thread_url)
        self.assertEqual(preparing["submission_state"], "preparing")

        self.assertTrue(self.store.mark_submission_sending(
            task_id, "one complete prompt", thread_url
        ))
        self.assertEqual(self.store.get(task_id)["conversation_url"], thread_url)

    def test_submission_does_not_persist_the_generic_muse_homepage_as_chat_route(self):
        self.store.create_many([self.row("muse-home-route", "batch-home", "owner-a", "key-a")])
        self.assertTrue(self.store.claim_for_account("muse-home-route", "profile-a"))
        self.assertTrue(self.store.mark_submission_sending(
            "muse-home-route", "A submitted prompt", "https://muse.ai/"
        ))
        self.assertTrue(self.store.mark_prompt_sent("muse-home-route", "https://muse.ai/"))

        task = self.store.get("muse-home-route")
        self.assertEqual((task["status"], task["submission_state"]), ("processing", "sent"))
        self.assertIsNone(task["conversation_url"])

    def test_restart_recovers_legacy_restart_error_as_poll_only(self):
        self.store.create_many([
            self.row("muse-legacy-restart", "batch-legacy", "owner-a", "key-a")
        ])
        self.store.update(
            "muse-legacy-restart",
            status="failed",
            error="Gateway khởi động lại khi Muse đang xử lý; không tự gửi lại để tránh tạo trùng.",
        )

        recovered = self.store.recover_after_restart()

        self.assertEqual(recovered, {"queued": 0, "polling": 1})
        task = self.store.get("muse-legacy-restart")
        self.assertEqual((task["status"], task["submission_state"]), ("processing", "polling"))
        self.assertEqual(self.store.pending_batch_ids(), ["batch-legacy"])

    def test_restart_recovers_recent_poll_navigation_timeout_without_resubmitting(self):
        self.store.create_many([
            self.row("muse-poll-timeout", "batch-poll-timeout", "owner-a", None)
        ])
        self.assertTrue(self.store.claim_for_account("muse-poll-timeout", "profile-a"))
        instruction = "Create exactly one video.\n\nUser prompt:\nA test prompt"
        self.assertTrue(self.store.mark_submission_sending(
            "muse-poll-timeout", instruction, "https://muse.ai/"
        ))
        self.store.update(
            "muse-poll-timeout",
            status="failed",
            error="Page.goto: Timeout 60000ms exceeded.\nCall log: navigation timeout",
            finished_at=1,
        )

        recovered = self.store.recover_after_restart()

        self.assertEqual(recovered, {"queued": 0, "polling": 1})
        task = self.store.get("muse-poll-timeout")
        self.assertEqual((task["status"], task["submission_state"]), ("processing", "polling"))
        self.assertEqual(task["submitted_prompt"], instruction)
        self.assertEqual(self.store.pending_batch_ids(), ["batch-poll-timeout"])

    def test_restart_preserves_terminal_missing_video_thread(self):
        row = self.row("no-thread", "missing", "owner-a", None)
        row["media_type"] = "video"
        self.store.create_many([row])
        error = server.MuseUntrackedRenderPendingError("video", 300)
        self.store.update(
            "no-thread", status="failed", submission_state="failed",
            submitted_prompt="Create a video", failure_code=error.failure_code,
            error=str(error), finished_at=time.time(),
        )
        self.assertEqual(self.store.recover_after_restart(), {"queued": 0, "polling": 0})
        self.assertEqual(self.store.get("no-thread")["status"], "failed")
        self.assertEqual(self.store.get("no-thread")["error"], str(error))

    def test_restart_recovers_recent_600_900_and_1800_second_video_timeouts_poll_only(self):
        for task_id, seconds in (
            ("muse-timeout-600", 600),
            ("muse-timeout-900", 900),
            ("muse-timeout-1800", 1800),
        ):
            row = self.row(task_id, "batch-timeouts", "owner-a", "key-a")
            row["media_type"] = "video"
            self.store.create_many([row])
            self.assertTrue(self.store.claim_for_account(task_id, "profile-a"))
            instruction = f"Create exactly one video after {seconds} seconds."
            self.assertTrue(self.store.mark_submission_sending(
                task_id, instruction, "https://muse.ai/"
            ))
            self.store.update(
                task_id,
                status="failed",
                submission_state="failed",
                error=f"Muse chưa trả video sau {seconds} giây; Gateway sẽ tiếp tục poll.",
                finished_at=time.time(),
            )

        recovered = self.store.recover_after_restart()

        self.assertEqual(recovered, {"queued": 0, "polling": 3})
        for task_id in ("muse-timeout-600", "muse-timeout-900", "muse-timeout-1800"):
            task = self.store.get(task_id)
            self.assertEqual((task["status"], task["submission_state"]), ("processing", "polling"))

    def test_is_muse_auth_redirect_url_detects_external_login_hosts(self):
        from muse_batch import _is_muse_auth_redirect_url
        self.assertTrue(_is_muse_auth_redirect_url("https://auth.meta.com/"))
        self.assertTrue(_is_muse_auth_redirect_url("https://auth.meta.com/login?next=/"))
        self.assertTrue(_is_muse_auth_redirect_url("https://sub.auth.meta.com/"))
        self.assertTrue(_is_muse_auth_redirect_url("https://accounts.google.com/ServiceLogin"))
        self.assertFalse(_is_muse_auth_redirect_url("https://muse.ai/thread/new"))
        self.assertFalse(_is_muse_auth_redirect_url("https://muse.ai/"))

    def test_open_muse_new_thread_page_returns_immediately_on_auth_redirect(self):
        import asyncio
        from muse_batch import _navigate_muse_new_thread_with_deadline

        class RedirectedPage:
            url = "https://auth.meta.com/"

            async def bring_to_front(self):
                return None

            async def goto(self, _url, **_kwargs):
                return None

            def locator(self, _selector):
                return None

            async def wait_for_timeout(self, _ms):
                raise AssertionError("Should return immediately without waiting on auth redirect")

        ok, detail = asyncio.run(_navigate_muse_new_thread_with_deadline(RedirectedPage(), "muse-auth-redirect", 1))
        self.assertEqual((ok, detail), (True, ""))


if __name__ == "__main__":
    unittest.main()
