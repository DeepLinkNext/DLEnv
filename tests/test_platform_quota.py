import tempfile
from pathlib import Path
import unittest
from uenv.bridge.platform_identity import IdentityStore,IdentityError
from uenv.bridge.platform_quota import DEFAULT
from uenv.bridge.web_state import SubmissionJournal


class PlatformQuotaTests(unittest.TestCase):
    def test_storage_policy_upgrade_preserves_existing_limits(self):
        import json
        with tempfile.TemporaryDirectory() as temporary:
            store=IdentityStore(Path(temporary))
            try:
                space=store.create_user('alice')['workspace_id']
                old={key:value for key,value in DEFAULT.items() if key not in {'max_result_bytes','max_image_bytes','result_retention_days','image_retention_days'}}
                old['max_pending_runs']=1
                with store._db:store._db.execute('INSERT INTO quota_policies VALUES(?,?)',(space,json.dumps(old)))
                upgraded=store.quotas.get(space)
                self.assertEqual(upgraded,{**DEFAULT,**old})
                self.assertEqual(store.quotas.get(space),upgraded)
            finally:store.close()

    def test_policy_is_persistent_and_scoped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            store=IdentityStore(root)
            alice=store.create_user('alice')['workspace_id'];bob=store.create_user('bob')['workspace_id']
            policy={**DEFAULT,'max_pending_runs':1}
            store.quotas.set(alice,policy)
            with self.assertRaises(IdentityError):store.quotas.set(alice,{**policy,'max_preparing_episodes':999})
            store.close();store=IdentityStore(root)
            try:
                self.assertEqual(store.quotas.get(alice),policy)
                self.assertEqual(store.quotas.get(bob),DEFAULT)
            finally:store.close()

    def test_upload_accounting_retry_cross_space_and_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)/'web'
            journal=SubmissionJournal(root,'http://server')
            args=('upload-1','application/octet-stream',8,'sha256:'+'a'*64)
            journal.register_upload(*args,workspace_id='alice',max_stored_bytes=10)
            journal.register_upload(*args,workspace_id='alice',max_stored_bytes=10)
            journal.close();journal=SubmissionJournal(root,'http://server')
            try:
                with self.assertRaisesRegex(ValueError,'UPLOAD_QUOTA_EXCEEDED'):
                    journal.register_upload('upload-2',args[1],3,args[3],workspace_id='alice',max_stored_bytes=10)
                journal.register_upload('upload-3',args[1],8,args[3],workspace_id='bob',max_stored_bytes=10)
                with self.assertRaisesRegex(ValueError,'UPLOAD_IDEMPOTENCY_CONFLICT'):
                    journal.register_upload(*args,workspace_id='bob',max_stored_bytes=10)
            finally:journal.close()
