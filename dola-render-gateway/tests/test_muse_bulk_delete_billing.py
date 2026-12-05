import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import server
from muse_batch import MuseBatchStore


class MuseBulkDeleteBillingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = str(Path(self.directory.name) / 'jobs.db')
        self.store = MuseBatchStore(self.db)
        self.addCleanup(self.store._conn.close)
        self.file = Path(self.directory.name) / 'result.mp4'
        self.file.write_bytes(b'video')
        with sqlite3.connect(self.db) as connection:
            for task_id, status in [('selected', 'completed'), ('sibling', 'failed')]:
                connection.execute(
                    'INSERT INTO muse_batch_tasks '
                    '(id,batch_id,account,account_email,owner_id,media_type,prompt,status,created_at,'
                    'billing_job_id,billing_reservation_id,billing_status,result_url) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (task_id, 'batch', 'profile', '', 'owner', 'video', 'prompt', status, 1,
                     'billing-group', 'reservation', 'reserved', '/videos/muse/result.mp4' if status == 'completed' else ''),
                )

    async def delete(self, settle, scoped=True):
        with patch.object(server, 'muse_batch_store', self.store), \
             patch.object(server, '_admin_auth'), \
             patch.object(server, '_signed_studio_owner', return_value='owner' if scoped else None), \
             patch.object(server, '_local_muse_result_path', return_value=self.file), \
             patch.object(server, '_clear_task_reference_cache'), \
             patch.object(server, '_settle_public_muse_video_billing', settle):
            return await server.admin_muse_jobs_bulk_delete(
                server.MuseJobsBulkDelete(media_type='video', task_ids=['selected']),
                x_admin_key='test', x_maivideo_auth_token='session',
                x_dola_owner=None, x_dola_internal_signature=None,
            )

    async def test_settles_entire_group_before_removing_selected_job_and_file(self):
        async def settle(rows, token):
            self.assertEqual({row['id'] for row in rows}, {'selected', 'sibling'})
            self.assertEqual(token, 'session')
            self.assertTrue(self.file.exists())
            self.store.set_billing_status_by_job('billing-group', 'committed')
        result = await self.delete(AsyncMock(side_effect=settle))
        self.assertEqual(result['deleted'], ['selected'])
        self.assertEqual(result['skipped'], [])
        self.assertFalse(self.file.exists())
        self.assertIsNone(self.store.get('selected'))
        self.assertEqual(self.store.get('sibling')['billing_status'], 'committed')

    async def test_failed_settlement_preserves_row_and_artifact_with_correct_error(self):
        result = await self.delete(AsyncMock())
        self.assertEqual(result['deleted'], [])
        self.assertIn('credit Muse', result['skipped'][0]['error'])
        self.assertNotIn('đổi trạng thái', result['skipped'][0]['error'])
        self.assertTrue(self.file.exists())
        self.assertIsNotNone(self.store.get('selected'))

    async def test_store_refusal_never_deletes_result_file(self):
        self.store.set_billing_status_by_job('billing-group', 'committed')
        with patch.object(self.store, 'delete_completed', return_value=[]):
            result = await self.delete(AsyncMock())
        self.assertEqual(result['deleted'], [])
        self.assertTrue(self.file.exists())

    async def test_admin_removes_pending_job_without_using_owners_session(self):
        settle = AsyncMock()
        result = await self.delete(settle, scoped=False)
        self.assertEqual(result['deleted'], ['selected'])
        self.assertEqual(result['skipped'], [])
        settle.assert_not_awaited()
        self.assertIsNone(self.store.get('selected'))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.count(media_type='video'), 1)
        self.assertEqual([row['id'] for row in self.store.recent(media_type='video')], ['sibling'])
        group = self.store.pending_billing_groups(owner_id='owner', media_type='video')[0]
        self.assertEqual({row['id'] for row in group}, {'selected', 'sibling'})
        self.assertTrue(all(row['billing_status'] == 'reserved' for row in group))
        self.assertEqual(sum(row['status'] == 'completed' and bool(row['result_url']) for row in group), 1)
        updated = self.store.set_billing_status_by_job('billing-group', 'committed')
        self.assertTrue(all(row['billing_status'] == 'committed' for row in updated))
        self.assertEqual(self.store.pending_billing_groups(owner_id='owner', media_type='video'), [])
        self.assertIsNone(self.store.get('selected'))

    async def test_entire_removed_group_remains_pending_after_restart(self):
        self.store.delete_completed(['selected'], 'video', retain_pending_billing=True)
        self.store.delete_failed(['sibling'], 'video', retain_pending_billing=True)
        reopened = MuseBatchStore(self.db)
        self.addCleanup(reopened._conn.close)
        self.assertEqual(reopened.count(media_type='video'), 0)
        self.assertEqual(len(reopened.pending_billing_groups(owner_id='owner', media_type='video')[0]), 2)
        self.assertEqual(reopened.pending_billing_groups(owner_id='other', media_type='video'), [])
        reopened.set_billing_status_by_job('billing-group', 'committed')
        self.assertEqual(reopened.pending_billing_groups(media_type='video'), [])

    async def test_active_or_other_owners_job_cannot_be_archived_through_scoped_delete(self):
        self.assertEqual(self.store.delete_completed(['selected'], 'video', 'other', retain_pending_billing=True), [])
        self.store.update('selected', status='processing')
        self.assertEqual(self.store.delete_completed(['selected'], 'video', retain_pending_billing=True), [])
        self.assertIsNotNone(self.store.get('selected'))

    async def test_public_settlement_counts_archived_siblings_without_returning_them(self):
        self.store.delete_completed(['selected'], 'video', retain_pending_billing=True)
        settle = AsyncMock()
        with patch.object(server, 'muse_batch_store', self.store), \
             patch.object(server, 'settle_seedance_video_credit', settle):
            rows = await server._settle_public_muse_video_billing([self.store.get('sibling')], 'owner-session')
        self.assertEqual([row['id'] for row in rows], ['sibling'])
        self.assertEqual(settle.await_args.kwargs['successful_units'], 1)
        self.assertEqual(settle.await_args.kwargs['outcome'], 'succeeded')
        self.assertTrue(all(row['billing_status'] == 'committed' for row in self.store.billing_group('billing-group')))

    async def test_archive_and_queue_removal_roll_back_together(self):
        with self.store._conn:
            self.store._conn.execute(
                "CREATE TRIGGER reject_queue_delete BEFORE DELETE ON muse_batch_tasks "
                "BEGIN SELECT RAISE(ABORT, 'test delete failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.delete_completed(['selected'], 'video', retain_pending_billing=True)
        self.assertIsNotNone(self.store.get('selected'))
        archived = self.store._conn.execute('SELECT COUNT(*) FROM muse_deleted_billing_tasks').fetchone()[0]
        self.assertEqual(archived, 0)

    async def test_admin_can_remove_failed_reserved_job_and_preserve_billing(self):
        # Failed jobs have no file to resolve; they still carry a refundable hold.
        self.store.update('selected', status='failed', result_url='')
        result = await self.delete(AsyncMock(), scoped=False)
        self.assertEqual(result['deleted'], ['selected'])
        self.assertIsNone(self.store.get('selected'))
        self.assertEqual(len(self.store.billing_group('billing-group')), 2)
