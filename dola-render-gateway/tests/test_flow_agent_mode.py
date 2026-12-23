import unittest
from unittest.mock import AsyncMock, Mock

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

import server


class FlowAgentModeTests(unittest.IsolatedAsyncioTestCase):
    def make_page(self, enabled):
        button = AsyncMock()
        checked = AsyncMock()
        checked.count.return_value = int(enabled)
        page = Mock()
        page.locator.side_effect = [Mock(first=button), checked]
        return page, button, checked

    async def test_enabled_agent_is_disabled_and_verified(self):
        page, button, checked = self.make_page(True)
        await server._flow_disable_agent_mode(page, wait_for_chip=True)
        button.click.assert_awaited_once_with(timeout=5000)
        checked.wait_for.assert_awaited_once_with(state="hidden", timeout=5000)

    async def test_disabled_agent_is_not_toggled_on(self):
        page, button, checked = self.make_page(False)
        await server._flow_disable_agent_mode(page)
        button.click.assert_not_awaited()
        checked.wait_for.assert_not_awaited()

    async def test_layout_without_toggle_is_supported(self):
        page, button, _ = self.make_page(False)
        button.wait_for.side_effect = PlaywrightTimeoutError("missing chip")
        await server._flow_disable_agent_mode(page, wait_for_chip=True)
        button.click.assert_not_awaited()

    async def test_failure_to_disable_stops_generation(self):
        page, _, checked = self.make_page(True)
        checked.wait_for.side_effect = PlaywrightTimeoutError("still checked")
        with self.assertRaisesRegex(RuntimeError, "Không tắt được"):
            await server._flow_disable_agent_mode(page)

    async def test_manual_mode_never_sends_chat_or_command(self):
        from unittest.mock import patch
        page = Mock()
        with (
            patch.object(server, "_flow_dismiss_walkthrough", AsyncMock()),
            patch.object(server, "_flow_disable_agent_mode", AsyncMock(return_value=True)),
            patch.object(server, "_flow_activate_direct_command", AsyncMock()) as command,
        ):
            for kind in ("image", "video"):
                await server._flow_prepare_manual_generation(page, "project", kind, "profile", True)
            command.assert_not_awaited()
            page.goto.assert_not_called()

    async def test_new_chat_recovers_same_project_before_attachment(self):
        from unittest.mock import patch
        project = "c4a7389f-311a-45a5-bcd4-fdcf2009d401"
        base = "https://flow.google.com/project/" + project
        page = Mock(url=base + "/chat/new", goto=AsyncMock())
        page.locator.return_value.last.is_visible = AsyncMock(return_value=False)
        with (
            patch.object(server, "_flow_dismiss_walkthrough", AsyncMock()),
            patch.object(server, "_flow_start_project_chat", AsyncMock(return_value=False)),
            patch.object(server, "_flow_disable_agent_mode", AsyncMock(side_effect=[False, True])) as disable,
            patch.object(server, "_flow_activate_direct_command", AsyncMock(return_value=True)) as command,
            patch.object(server, "_flow_find_add_image_control", AsyncMock(return_value=None)),
        ):
            await server._flow_prepare_manual_generation(page, project, "image", "profile", True)
            self.assertEqual(disable.await_count, 2)
            command.assert_awaited_once_with(page, "image", account_name="profile")
            page.goto.assert_awaited_once_with(base, wait_until="domcontentloaded", timeout=60000)

    async def test_bootstrap_rechecks_agent_before_direct_command(self):
        from unittest.mock import patch
        page = Mock(url="https://flow.google.com/project/id/chat/saved")
        with (
            patch.object(server, "_flow_dismiss_walkthrough", AsyncMock()),
            patch.object(server, "_flow_start_project_chat", AsyncMock(return_value=True)) as start,
            patch.object(server, "_flow_disable_agent_mode", AsyncMock(side_effect=[False, False])) as toggle,
            patch.object(server, "_flow_activate_direct_command", AsyncMock(return_value=True)) as command,
        ):
            await server._flow_prepare_manual_generation(page, "id", "video", "profile", True)
            start.assert_awaited_once_with(page, "id")
            self.assertEqual(toggle.await_count, 2)
            command.assert_awaited_once_with(page, "video", account_name="profile")
            page.goto.assert_not_called()

    async def test_never_bootstrap_existing_chat(self):
        page = Mock(url="https://flow.google.com/project/id/chat/saved")
        self.assertFalse(await server._flow_start_project_chat(page, "id"))
        page.locator.assert_not_called()

    async def test_unconfirmed_direct_mode_stops_before_submission(self):
        from unittest.mock import patch
        page = Mock(url="https://flow.google.com/project/id/chat/saved")
        with (
            patch.object(server, "_flow_dismiss_walkthrough", AsyncMock()),
            patch.object(server, "_flow_disable_agent_mode", AsyncMock(return_value=False)),
            patch.object(server, "_flow_activate_direct_command", AsyncMock(return_value=False)),
        ):
            with self.assertRaisesRegex(RuntimeError, "/image"):
                await server._flow_prepare_manual_generation(page, "id", "image", "profile", False)

    async def test_new_chat_timeout_does_not_resend_bootstrap(self):
        from unittest.mock import patch
        page = Mock(url="https://flow.google.com/project/id/chat/new")
        page.wait_for_url = AsyncMock(side_effect=PlaywrightTimeoutError("no chat"))
        editor, send = AsyncMock(), AsyncMock()
        editor.inner_text.return_value = ""
        page.locator.return_value.locator.side_effect = [Mock(first=AsyncMock()), Mock(first=editor)]
        with (
            patch.object(server, "_flow_prompt_reference_count", AsyncMock(return_value=0)),
            patch.object(server, "_flow_find_send_button", AsyncMock(return_value=send)),
        ):
            with self.assertRaisesRegex(RuntimeError, "chưa xác nhận"):
                await server._flow_start_project_chat(page, "id")
            send.click.assert_awaited_once()
