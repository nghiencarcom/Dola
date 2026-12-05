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
