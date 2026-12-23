import asyncio
import unittest
from unittest.mock import patch

import muse_batch


class EmptyInputs:
    async def count(self):
        return 0


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_profile_fails_immediately_without_navigation_retry(self):
        class DisconnectedPage:
            url = muse_batch.MUSE_NEW_THREAD_URL

            def locator(self, selector):
                return EmptyInputs()

            async def evaluate(self, script):
                return 'Muse is disconnected. We disconnected Muse to protect your information. Submit a ticket.'

            async def goto(self, *args, **kwargs):
                raise AssertionError('Disconnected profile must not reload')

            async def wait_for_timeout(self, milliseconds):
                raise AssertionError('Disconnected profile must not keep waiting')

        with self.assertRaises(muse_batch.MuseProfileDisconnectedError):
            await muse_batch._navigate_muse_new_thread(DisconnectedPage(), 'disconnected-check', 1)

    async def test_renderer_that_never_answers_is_still_bounded(self):
        class FrozenPage:
            url = muse_batch.MUSE_NEW_THREAD_URL

            def locator(self, selector):
                return EmptyInputs()

            async def evaluate(self, script):
                await asyncio.Event().wait()

        with patch.object(muse_batch, 'MUSE_NEW_THREAD_LOAD_TIMEOUT_MS', 20):
            loaded, detail = await asyncio.wait_for(
                muse_batch._navigate_muse_new_thread(FrozenPage(), 'frozen-check', 1), timeout=1,
            )
        self.assertFalse(loaded)
        self.assertIn('composer_not_ready', detail)

    async def run_navigation(self, *, ready_at=None, error=False, recover=False):
        clock = [0.0]

        class Page:
            url = muse_batch.MUSE_NEW_THREAD_URL
            gotos = 0

            def locator(self, selector):
                return EmptyInputs()

            async def evaluate(self, script):
                if error and not (recover and self.gotos):
                    return 'Something went wrong. Try again.'
                return 'Muse Chat Loading workspace'

            async def goto(self, url, **options):
                self.gotos += 1
                self.url = url
                self_test.assertLessEqual(options['timeout'], 90_000 - int(clock[0] * 1000))

            async def wait_for_timeout(self, milliseconds):
                clock[0] += milliseconds / 1000

        page = Page()
        self_test = self

        async def composer(*args, **kwargs):
            if ready_at is not None and clock[0] >= ready_at:
                return object()
            if recover and page.gotos:
                return object()
            return None

        with (
            patch('muse_batch.time.monotonic', side_effect=lambda: clock[0]),
            patch('muse_batch._visible_composer', side_effect=composer),
        ):
            result = await muse_batch._navigate_muse_new_thread(page, 'navigation-check', 1)
        return result, page, clock[0]

    async def test_slow_composer_after_sixty_seconds_is_accepted_without_reload(self):
        result, page, elapsed = await self.run_navigation(ready_at=70)
        self.assertTrue(result[0])
        self.assertEqual(page.gotos, 0)
        self.assertEqual(elapsed, 70)

    async def test_missing_composer_stops_at_ninety_seconds(self):
        result, page, elapsed = await self.run_navigation()
        self.assertFalse(result[0])
        self.assertIn('new_thread_composer_not_ready_after_90s', result[1])
        self.assertEqual(elapsed, 90)
        self.assertEqual(page.gotos, 0)

    async def test_error_shell_on_matching_route_is_reloaded_once(self):
        result, page, elapsed = await self.run_navigation(error=True, recover=True)
        self.assertTrue(result[0])
        self.assertEqual(page.gotos, 1)
        self.assertEqual(elapsed, 5)

    async def test_persistent_error_does_not_reset_deadline_or_reload_forever(self):
        result, page, elapsed = await self.run_navigation(error=True)
        self.assertFalse(result[0])
        self.assertEqual(page.gotos, 1)
        self.assertEqual(elapsed, 90)

    def test_saved_account_login_screen_is_detected(self):
        saved_login_text = (
            "Download apps Muse, AI that gets it done for you "
            "Log into Muse Samuel Lewis h***@o***.com Log in Use another account Learn more"
        )
        self.assertTrue(muse_batch._muse_login_screen_visible(saved_login_text))
        self.assertTrue(muse_batch._muse_login_screen_visible("Log in or create an account"))
        self.assertFalse(muse_batch._muse_login_screen_visible("Main chat Side chats Muse Connected"))
