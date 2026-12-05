import hashlib
import hmac
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from muse_image_credit import submit_image_with_credit


class MuseImageCreditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = "test-secret"
        self.owner = hmac.new(self.secret.encode(), b"maivideo:user1", hashlib.sha256).hexdigest()
        self.submit = AsyncMock(return_value={"id": "image-1"})
        self.args = dict(token="session", owner_id=self.owner, owner_secret=self.secret,
                         base_url="https://billing.example", quantity=1, ratio="1:1", submit=self.submit)

    async def test_zero_balance_never_submits(self):
        with patch("muse_image_credit._request", new=AsyncMock(side_effect=[{"user": {"id": "user1"}}, HTTPException(429, "Hết credit")])):
            with self.assertRaises(HTTPException) as error:
                await submit_image_with_credit(**self.args)
        self.assertEqual(error.exception.status_code, 429)
        self.submit.assert_not_awaited()

    async def test_wrong_user_never_reserves_or_submits(self):
        billing = AsyncMock(return_value={"user": {"id": "other"}})
        with patch("muse_image_credit._request", new=billing):
            with self.assertRaises(HTTPException) as error:
                await submit_image_with_credit(**self.args)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(billing.await_count, 1)
        self.submit.assert_not_awaited()

    async def test_reserve_before_submit_and_commit(self):
        billing = AsyncMock(side_effect=[{"user": {"id": "user1"}}, {"reservation_id": "hold", "status": "reserved"}, {"status": "committed"}])
        with patch("muse_image_credit._request", new=billing):
            result = await submit_image_with_credit(**{**self.args, "quantity": 3})
        self.assertEqual(billing.await_args_list[1].kwargs["body"]["quantity"], 3)
        self.assertEqual(billing.await_args_list[2].kwargs["body"]["successful_units"], 3)
        self.assertEqual(result["image_credit"]["status"], "committed")
        self.submit.assert_awaited_once()

    async def test_unconfirmed_commit_keeps_job_and_credit_hold(self):
        billing = AsyncMock(side_effect=[{"user": {"id": "user1"}}, {"reservation_id": "hold", "status": "reserved"}, HTTPException(503, "offline")])
        with patch("muse_image_credit._request", new=billing):
            result = await submit_image_with_credit(**self.args)
        self.assertEqual(result["image_credit"]["status"], "commit_pending")
        self.assertEqual(billing.await_count, 3)

    async def test_missing_session_fails_closed(self):
        with self.assertRaises(HTTPException) as error:
            await submit_image_with_credit(**{**self.args, "token": ""})
        self.assertEqual(error.exception.status_code, 401)
        self.submit.assert_not_awaited()
