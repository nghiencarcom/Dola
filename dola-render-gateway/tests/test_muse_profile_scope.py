import unittest
from unittest.mock import patch

import server


class MuseProfileScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_distribute_only_idle_muse_profiles(self):
        rows = [
            dict(name="new", muse_enabled=True, muse_login_ok=False),
            dict(name="flow", flow_enabled=True),
            dict(name="busy", muse_enabled=True, busy=True),
            dict(name="open", muse_enabled=True),
            dict(name="login", muse_enabled=True),
        ]
        with (
            patch.object(server, "_admin_auth"),
            patch.object(server.pool, "list_accounts", return_value=rows),
            patch.dict(server.OPEN_PROFILE_SESSIONS, {"open": {}}),
            patch.object(server, "_login_job_is_active", side_effect=lambda name: name == "login"),
            patch.object(server.pool.proxy_manager, "assign_evenly", return_value={}) as assign,
        ):
            result = await server.admin_accounts_distribute_proxy(
                server.AccountProxyDistribution(muse_only=True, proxy_ids=["one"])
            )
            assign.assert_called_once_with(["new"], ["one"])
            self.assertEqual(result["skipped_profiles"], 4)
            for extra in (dict(flow_only=True), dict(names=["busy"])):
                with self.assertRaises(server.HTTPException) as ctx:
                    await server.admin_accounts_distribute_proxy(
                        server.AccountProxyDistribution(muse_only=True, **extra)
                    )
                self.assertEqual(ctx.exception.status_code, 422)
            assign.assert_called_once()

    def test_only_current_providers(self):
        with patch.object(server, "_pool_account_by_name", return_value=dict(
            scheduling=True, muse_enabled=True, flow_enabled=True,
        )):
            self.assertEqual(server._profile_sync_targets("example"), ("muse", "flow"))
        posts = {route.path for route in server.app.routes if "POST" in getattr(route, "methods", ())}
        self.assertIn("/api/admin/accounts/manual", posts)
        self.assertTrue(posts.isdisjoint({"/v1/videos", "/api/admin/accounts", "/api/admin/accounts/bulk"}))
