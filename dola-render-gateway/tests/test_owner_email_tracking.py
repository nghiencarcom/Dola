import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from flow_batch import FlowBatchStore
from store import TaskStore
import server


class OwnerEmailStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "tasks.db")
        self.store = TaskStore(self.db_path)
        self.flow_store = FlowBatchStore(self.db_path)

    def tearDown(self):
        self.store._conn.close()
        self.temp_dir.cleanup()

    def test_api_key_owner_email_persists_and_backfills(self):
        owner_a = "a" * 64
        owner_b = "b" * 64
        created = self.store.create_key(
            "Client A", owner_id=owner_a, owner_email="Alice@Example.com"
        )
        self.assertEqual(created["owner_email"], "alice@example.com")

        # Existing key without email gets backfilled via ensure_user_key and set_owner_email.
        ensured_b = self.store.ensure_user_key(owner_b, "Seedance API")
        self.assertIsNotNone(ensured_b)
        self.assertEqual(self.store.owner_email_map(), {owner_a: "alice@example.com"})

        self.assertIsNone(
            self.store.ensure_user_key(owner_b, "Seedance API", owner_email="Bob@Example.com")
        )
        self.assertEqual(
            self.store.owner_email_map(),
            {owner_a: "alice@example.com", owner_b: "bob@example.com"},
        )

        self.store.set_owner_email(owner_b, "bob.updated@example.com")
        self.assertEqual(
            self.store.owner_email_map()[owner_b],
            "bob.updated@example.com",
        )

    def test_flow_batch_store_persists_and_summarizes_owner_email(self):
        owner_a = "a" * 64
        owner_b = "b" * 64
        self.flow_store.create_many([
            {
                "id": "flow1",
                "batch_id": "batch1",
                "account": "prof-1",
                "account_email": "prof1@gmail.com",
                "owner_id": owner_a,
                "owner_email": "alice@example.com",
                "prompt": "Prompt 1",
                "model": "flow-omni-1.2-flash",
                "media_type": "video",
                "ratio": "9:16",
                "duration": 8,
                "resolution": "720p",
                "project_id": "",
            },
            {
                "id": "flow2",
                "batch_id": "batch2",
                "account": "prof-1",
                "account_email": "prof1@gmail.com",
                "owner_id": owner_b,
                "owner_email": "bob@example.com",
                "prompt": "Prompt 2",
                "model": "flow-omni-1.2-flash",
                "media_type": "video",
                "ratio": "9:16",
                "duration": 8,
                "resolution": "720p",
                "project_id": "",
            },
            {
                "id": "flow3",
                "batch_id": "batch3",
                "account": "prof-1",
                "account_email": "prof1@gmail.com",
                "owner_id": owner_a,
                "owner_email": "alice@example.com",
                "prompt": "Image prompt",
                "model": "flow-nano-banana-2-1",
                "media_type": "image",
                "ratio": "16:9",
                "project_id": "",
            },
        ])
        summaries = self.flow_store.owner_summaries(media_type="video")
        self.assertEqual(
            summaries,
            [
                {"owner_id": owner_a, "count": 1, "owner_email": "alice@example.com"},
                {"owner_id": owner_b, "count": 1, "owner_email": "bob@example.com"},
            ],
        )


class OwnerEmailResponseAndApiTests(unittest.IsolatedAsyncioTestCase):
    def test_flow_job_response_omits_owner_by_default_and_includes_for_admin(self):
        owner_a = "a" * 64
        row = {
            "id": "job-1",
            "batch_id": "batch-1",
            "status": "completed",
            "media_type": "video",
            "prompt": "Test",
            "model": "flow-omni-1.2-flash",
            "owner_id": owner_a,
            "owner_email": "",
        }
        public_resp = server._flow_job_response(row)
        self.assertNotIn("owner_id", public_resp)
        self.assertNotIn("owner_email", public_resp)

        admin_resp = server._flow_job_response(
            row,
            include_owner=True,
            owner_email_map={owner_a: "alice@example.com"},
        )
        self.assertEqual(admin_resp["owner_id"], owner_a)
        self.assertEqual(admin_resp["owner_email"], "alice@example.com")

    async def test_create_flow_image_uses_api_key_owner_email_without_maivideo_token(self):
        owner_a = "a" * 64
        captured = {}

        async def fake_enqueue(body, owner_id, owner_email=""):
            captured["owner_id"] = owner_id
            captured["owner_email"] = owner_email
            captured["billing_reservation_id"] = body.billing_reservation_id
            captured["billing_job_id"] = body.billing_job_id
            captured["billing_quantity"] = body.billing_quantity
            captured["billing_chargeable"] = body.billing_chargeable
            return {"jobs": [{"id": "flow-img-1", "status": "queued"}]}

        with patch.object(
            server,
            "_flow_api_client",
            return_value={"owner_id": owner_a, "owner_email": "creator@example.com"},
        ), patch.object(
            server,
            "_enqueue_flow_image",
            side_effect=fake_enqueue,
        ):
            req = server.FlowImageGenerationRequest(
                prompt="A quiet mountain lake",
                model="flow-nano-banana-2-1",
                ratio="16:9",
                billing_reservation_id="spoofed",
                billing_job_id="spoofed-job",
                billing_quantity=5,
                billing_chargeable=True,
            )
            res = await server.create_flow_image(
                req,
                authorization="Bearer sk-test",
            )

        self.assertEqual(res["id"], "flow-img-1")
        self.assertEqual(
            captured,
            {
                "owner_id": owner_a,
                "owner_email": "creator@example.com",
                "billing_reservation_id": None,
                "billing_job_id": None,
                "billing_quantity": 0,
                "billing_chargeable": False,
            },
        )

    async def test_create_flow_video_uses_api_key_owner_email_without_maivideo_token(self):
        owner_a = "a" * 64
        captured = {}

        async def fake_enqueue(body, owner_id, owner_email=""):
            captured["owner_id"] = owner_id
            captured["owner_email"] = owner_email
            captured["billing_reservation_id"] = body.billing_reservation_id
            captured["billing_job_id"] = body.billing_job_id
            captured["billing_quantity"] = body.billing_quantity
            captured["billing_chargeable"] = body.billing_chargeable
            return {"jobs": [{"id": "flow-job-1", "status": "queued"}]}

        with patch.object(
            server,
            "_flow_api_client",
            return_value={"owner_id": owner_a, "owner_email": "creator@example.com"},
        ), patch.object(
            server,
            "_enqueue_flow_video",
            side_effect=fake_enqueue,
        ):
            req = server.FlowVideoGenerationRequest(
                prompt="A quiet mountain lake",
                duration=8,
                resolution="720p",
                ratio="16:9",
                billing_reservation_id="spoofed",
                billing_job_id="spoofed-job",
                billing_quantity=5,
                billing_chargeable=True,
            )
            res = await server.create_flow_video(
                req,
                authorization="Bearer sk-test",
            )

        self.assertEqual(res["id"], "flow-job-1")
        self.assertEqual(
            captured,
            {
                "owner_id": owner_a,
                "owner_email": "creator@example.com",
                "billing_reservation_id": None,
                "billing_job_id": None,
                "billing_quantity": 0,
                "billing_chargeable": False,
            },
        )

    async def test_admin_tasks_preserves_seedance_owner_counts_and_adds_flow_muse_owners(self):
        owner_a = "a" * 64
        owner_b = "b" * 64
        seedance_owners = [{"owner_id": owner_a, "count": 4}]
        email_map = {owner_a: "alice@example.com", owner_b: "bob@example.com"}
        flow_owners = [{"owner_id": owner_b, "count": 9, "owner_email": "bob@example.com"}]
        muse_owners = [{"owner_id": owner_a, "count": 2}]

        fake_store = MagicMock()
        fake_store.recent_queue_tasks.return_value = []
        fake_store.count_tasks.return_value = 4
        fake_store.task_owner_summaries.return_value = seedance_owners
        fake_store.owner_email_map.return_value = email_map

        fake_flow = MagicMock()
        fake_flow.owner_summaries.return_value = flow_owners

        fake_muse = MagicMock()
        fake_muse.owner_summaries.return_value = muse_owners

        with patch.object(server, "_admin_auth"), \
             patch.object(server, "store", fake_store), \
             patch.object(server, "flow_batch_store", fake_flow), \
             patch.object(server, "muse_batch_store", fake_muse):
            payload = await server.admin_tasks(limit=50, offset=0, include_owners=True, x_admin_key="adm")

        self.assertEqual(payload["owners"], seedance_owners)
        self.assertEqual(payload["owner_emails"], email_map)
        self.assertEqual(payload["flow_owners"], flow_owners)
        self.assertEqual(payload["muse_owners"], muse_owners)

    async def test_admin_muse_jobs_includes_owner_emails_when_requested(self):
        owner_a = "a" * 64
        email_map = {owner_a: "alice@example.com"}
        muse_owners = [{"owner_id": owner_a, "count": 3}]

        fake_store = MagicMock()
        fake_store.owner_email_map.return_value = email_map

        fake_muse = MagicMock()
        fake_muse.recent.return_value = []
        fake_muse.count.return_value = 0
        fake_muse.owner_summaries.return_value = muse_owners

        with patch.object(server, "_admin_auth"), \
             patch.object(server, "store", fake_store), \
             patch.object(server, "muse_batch_store", fake_muse):
            payload = await server.admin_muse_jobs(limit=50, include_owners=True, x_admin_key="adm")

        self.assertEqual(payload["owners"], muse_owners)
        self.assertEqual(payload["owner_emails"], email_map)

    def test_public_openapi_schema_hides_internal_billing_and_admin_headers(self):
        server.app.openapi_schema = None
        schema = server.app.openapi()
        for path, operations in schema["paths"].items():
            if not path.startswith("/v1/"):
                continue
            for method, operation in operations.items():
                if not isinstance(operation, dict):
                    continue
                param_names = {p["name"].lower() for p in operation.get("parameters", [])}
                self.assertNotIn("x-maivideo-auth-token", param_names, f"{method} {path}")
                self.assertNotIn("x-admin-key", param_names, f"{method} {path}")
                self.assertNotIn("x-dola-admin-request", param_names, f"{method} {path}")

        for flow_path in ("/v1/flow/images/generations", "/v1/flow/videos/generations"):
            ref = schema["paths"][flow_path]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
            schema_name = ref.split("/")[-1]
            props = set(schema["components"]["schemas"][schema_name]["properties"].keys())
            self.assertFalse(any(name.startswith("billing_") for name in props), f"{flow_path}: {props}")


if __name__ == "__main__":
    unittest.main()
