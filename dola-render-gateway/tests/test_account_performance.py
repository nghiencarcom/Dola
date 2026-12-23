import json
from pathlib import Path
import tempfile
import time
import unittest

from browser_pool import BrowserPool
from credential_store import AccountCredentialStore, CredentialStoreError
import profile_identity


class AccountPerformanceTests(unittest.TestCase):
    def test_credential_store_saved_names_cache_and_invalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = AccountCredentialStore(
                path=root / "creds.json",
                key_path=root / "creds.key",
            )
            self.assertEqual(store.saved_names(), set())

            store.save_many([
                ("acc-1", "one@example.com", "pw1", ""),
                ("acc-2", "two@example.com", "pw2", "TOTP"),
            ])
            self.assertEqual(store.saved_names(), {"acc-1", "acc-2"})
            self.assertTrue(store.has("acc-1"))
            self.assertFalse(store.has("missing"))

            # Corrupt one unrelated token directly on disk; saved_names stays resilient
            raw = json.loads((root / "creds.json").read_text(encoding="utf-8"))
            raw["corrupt"] = "not-a-valid-fernet-token"
            (root / "creds.json").write_text(json.dumps(raw), encoding="utf-8")

            self.assertEqual(store.saved_names(), {"acc-1", "acc-2"})
            with self.assertRaises(CredentialStoreError):
                store.get("corrupt")

            store.delete("acc-1")
            self.assertEqual(store.saved_names(), {"acc-2"})

    def test_profile_identity_stat_cache_and_invalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            profile_dir = Path(directory) / "profile-a"
            prefs_dir = profile_dir / "Default"
            prefs_dir.mkdir(parents=True)
            prefs_file = prefs_dir / "Preferences"
            prefs_file.write_text(
                json.dumps({"account_info": [{"email": "first@gmail.com"}]}),
                encoding="utf-8",
            )
            self.assertEqual(
                profile_identity.read_google_profile_email(profile_dir),
                "first@gmail.com",
            )
            # Second call hits cache even when mtime/size unchanged
            self.assertEqual(
                profile_identity.read_google_profile_email(profile_dir),
                "first@gmail.com",
            )

            # Updating Preferences invalidates via (mtime_ns, size)
            prefs_file.write_text(
                json.dumps({"account_info": [{"email": "second.updated@gmail.com"}]}),
                encoding="utf-8",
            )
            self.assertEqual(
                profile_identity.read_google_profile_email(profile_dir),
                "second.updated@gmail.com",
            )

            # Marker fallback & save_google_profile_identity cache invalidation
            profile_b = Path(directory) / "profile-b"
            profile_b.mkdir()
            self.assertEqual(profile_identity.read_google_profile_email(profile_b), "")
            self.assertTrue(
                profile_identity.save_google_profile_identity(profile_b, "marker@gmail.com")
            )
            self.assertEqual(
                profile_identity.read_google_profile_email(profile_b),
                "marker@gmail.com",
            )

    def test_browser_pool_batched_list_get_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts_dir = root / "accounts"
            accounts_dir.mkdir()
            for name in ("acc-a", "acc-b"):
                (accounts_dir / name).mkdir()

            pool = BrowserPool(accounts_dir=accounts_dir, db_path=root / "pool.db")
            proxy_item = pool.proxy_manager.create_or_update(
                {
                    "name": "TestProxy 1",
                    "protocol": "HTTP",
                    "mode": "rotating",
                    "host": "127.0.0.1",
                    "port": 8888,
                    "username": "user",
                },
                password="pass",
            )
            proxy_id = proxy_item["id"]
            pool.set_email("acc-a", "a@gmail.com")
            pool.set_proxy("acc-a", proxy_id)
            pool._claim("acc-a", task_id="t1")

            self.assertTrue(pool.has_account("acc-a"))
            self.assertFalse(pool.has_account("missing"))

            accounts = pool.list_accounts()
            self.assertEqual([a["name"] for a in accounts], ["acc-a", "acc-b"])
            acc_a = pool.get_account("acc-a")
            self.assertIsNotNone(acc_a)
            self.assertEqual(acc_a["email"], "a@gmail.com")
            self.assertEqual(acc_a["used_today"], 1)
            self.assertEqual(acc_a["proxy_id"], proxy_id)
            self.assertEqual(acc_a["proxy_name"], accounts[0]["proxy_name"])
            self.assertIsNone(pool.get_account("missing"))

            # ProxyManager summary helper matches list_public + summary
            items, summary = pool.proxy_manager.list_public_with_summary()
            self.assertEqual(items, pool.proxy_manager.list_public())
            self.assertEqual(summary, pool.proxy_manager.summary())
            self.assertEqual(summary["assigned"], 1)

            # _clear_expired_rate_limits is a clean no-op when nothing expired,
            # and clears expired rate limits when present
            pool._clear_expired_rate_limits()
            pool._conn.execute(
                "UPDATE accounts_meta SET rate_limited_until=? WHERE name=?",
                (time.time() - 5, "acc-b"),
            )
            pool._conn.commit()
            pool._clear_expired_rate_limits()
            self.assertFalse(pool.get_account("acc-b")["rate_limited"])

            # Delete removes directory and metadata
            pool.delete_account("acc-b")
            self.assertFalse(pool.has_account("acc-b"))
            self.assertEqual(pool.list_account_names(), ["acc-a"])


if __name__ == "__main__":
    unittest.main()
