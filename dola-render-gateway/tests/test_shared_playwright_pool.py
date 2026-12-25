import asyncio
import unittest
from unittest.mock import patch

import server


class _FakeManager:
    def __init__(self, idx: int):
        self.idx = idx
        self.stop_calls = 0

    async def stop(self):
        self.stop_calls += 1


class _FakeStarter:
    def __init__(self, created: list[_FakeManager]):
        self._created = created

    async def start(self):
        mgr = _FakeManager(len(self._created))
        self._created.append(mgr)
        return mgr


class SharedPlaywrightDriverPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_reuses_bounded_drivers_across_many_leases(self):
        created: list[_FakeManager] = []
        pool = server._SharedPlaywrightDriverPool(size=4)

        with patch.object(server, "async_playwright", side_effect=lambda: _FakeStarter(created)):
            leases = await asyncio.gather(*(pool.acquire() for _ in range(20)))
            self.assertEqual(len(created), 4)
            counts = {}
            for slot_idx, mgr in leases:
                counts[slot_idx] = counts.get(slot_idx, 0) + 1
                self.assertIs(mgr, created[slot_idx])
            self.assertEqual(sorted(counts.values()), [5, 5, 5, 5])

            for slot_idx, _ in leases:
                await pool.release(slot_idx)
            self.assertEqual(sum(m.stop_calls for m in created), 0)

    async def test_broken_release_recycles_driver_when_idle(self):
        created: list[_FakeManager] = []
        pool = server._SharedPlaywrightDriverPool(size=1)

        with patch.object(server, "async_playwright", side_effect=lambda: _FakeStarter(created)):
            slot_a, mgr_a = await pool.acquire()
            slot_b, mgr_b = await pool.acquire()
            self.assertEqual((slot_a, slot_b), (0, 0))
            self.assertIs(mgr_a, mgr_b)
            self.assertEqual(len(created), 1)

            await pool.release(slot_a, broken=True)
            self.assertEqual(mgr_a.stop_calls, 0)

            await pool.release(slot_b)
            self.assertEqual(mgr_a.stop_calls, 1)

            slot_c, mgr_c = await pool.acquire()
            self.assertEqual(slot_c, 0)
            self.assertIsNot(mgr_c, mgr_a)
            self.assertEqual(len(created), 2)
            await pool.release(slot_c)

    async def test_stop_all_stops_all_started_drivers(self):
        created: list[_FakeManager] = []
        pool = server._SharedPlaywrightDriverPool(size=3)

        with patch.object(server, "async_playwright", side_effect=lambda: _FakeStarter(created)):
            s0, _ = await pool.acquire()
            s1, _ = await pool.acquire()
            await pool.release(s0)
            await pool.release(s1)
            self.assertEqual(len(created), 2)

            await pool.stop_all()
            self.assertEqual([m.stop_calls for m in created], [1, 1])


if __name__ == "__main__":
    unittest.main()
