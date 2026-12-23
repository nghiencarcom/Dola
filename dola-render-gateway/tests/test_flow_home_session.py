import unittest
from unittest.mock import AsyncMock, Mock

import server


class FlowHomeSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_creation_home_requires_account_and_editor_on_flow(self):
        page = Mock(url="https://flow.google.com/")
        controls = {"button": Mock(), "textbox": Mock()}
        page.get_by_role.side_effect = lambda role, **kwargs: controls[role]
        for control in controls.values():
            control.first.is_visible = AsyncMock(return_value=True)
        check = server._flow_session_is_authenticated
        self.assertTrue(await check(page, "Bạn muốn tạo gì?"))
        self.assertFalse(await check(page, "Sign in to continue"))
        for control in controls.values():
            control.first.is_visible.return_value = False
            self.assertFalse(await check(page, "What do you want to create?"))
            control.first.is_visible.return_value = True
        page.url = "https://accounts.google.com/"
        self.assertFalse(await check(page, "Bạn muốn tạo gì?"))
