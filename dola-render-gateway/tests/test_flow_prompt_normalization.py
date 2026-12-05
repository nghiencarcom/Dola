import unittest
from unittest.mock import patch

import server


class FlowPromptNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def _enqueue(self, media_type):
        with (
            patch.object(
                server,
                "_select_flow_assignments",
                return_value=[("profile-a", "profile-a@example.com")],
            ),
            patch.object(
                server.flow_batch_store,
                "create_many",
                side_effect=lambda rows, **_kwargs: rows,
            ),
            patch.object(server, "_schedule_flow_profile"),
            patch.object(server, "_flow_job_response", side_effect=lambda row: row),
        ):
            if media_type == "image":
                result = await server._enqueue_flow_image(
                    server.FlowImageGenerationRequest(
                        prompt="A shooting star above a quiet lake."
                    ),
                    "owner-hash",
                )
            else:
                result = await server._enqueue_flow_video(
                    server.FlowVideoGenerationRequest(
                        prompt="A shooting star above a quiet lake.",
                        duration=8,
                        resolution="720p",
                    ),
                    "owner-hash",
                )

        self.assertEqual(
            result["jobs"][0]["prompt"],
            "A meteor streak above a quiet lake.",
        )

    async def test_flow_image_prompt_is_normalized_before_queueing(self):
        await self._enqueue("image")

    async def test_flow_video_prompt_is_normalized_before_queueing(self):
        await self._enqueue("video")


if __name__ == "__main__":
    unittest.main()
