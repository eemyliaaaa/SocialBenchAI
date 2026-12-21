"""New registration uses account-owned business names rather than demo defaults."""
import io
import csv
import tempfile
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import patch
import app as api


class WorkspaceSetupTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(api,'DATABASE',root/'test.db'))
        self.enterContext(patch.object(api,'MASTER_DATASET_PATH',root/'master.csv'))
        self.enterContext(patch.dict(api.app.config,TESTING=True,SECRET_KEY='setup-test'))
        with api.app.app_context():api.init_db()
        self.client=api.app.test_client()

    def register(self,client,email):
        response=client.post('/register',data=dict(name='Workspace owner',email=email,password='SetupTest123!',confirm_password='SetupTest123!'),follow_redirects=True)
        self.assertIn(b'Set up your workspace',response.data)
        self.assertNotIn(b'Lepark',response.data)
        self.assertNotIn(b'Suwarin',response.data)
        return response

    def setup(self,client,name,peers=''):
        client.get('/workspace-setup')
        with client.session_transaction() as state:token=state['workspace_setup_csrf']
        return client.post('/workspace-setup',data=dict(csrf_token=token,main_business=name,competitors=peers),follow_redirects=True)

    def test_registration_requires_setup_and_starts_without_demo_businesses(self):
        self.register(self.client,'new@example.test')
        for route in ['/dashboard','/data-collection','/competitor-benchmarking','/strategy-lab','/reports']:
            self.assertEqual(self.client.get(route).location,'/workspace-setup')
        self.setup(self.client,'Orchid Cafe')
        self.assertIn(b'Your workspace is ready',self.client.get('/dashboard').data)
        benchmark=self.client.get('/competitor-benchmarking')
        self.assertIn(b'Orchid Cafe',benchmark.data)
        self.assertNotIn(b'Lepark',benchmark.data)
        self.assertNotIn(b'Suwarin',benchmark.data)
        self.assertIn(b'Add or manage competitors',benchmark.data)
        with api.app.app_context():
            db=api.get_db()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workspace_competitors').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM social_media_data').fetchone()[0],0)

    def test_each_account_owns_its_business_and_competitors_across_all_views(self):
        other=api.app.test_client()
        self.register(self.client,'first@example.test');self.setup(self.client,'Orchid Cafe','River Cafe')
        self.register(other,'second@example.test');self.setup(other,'Maple Studio','Oak Studio')
        self.client.get('/data-collection')
        with self.client.session_transaction() as state:token=state['collection_history_csrf_token']
        response=self.client.post('/data-collection',data=dict(action='save_manual',csrf_token=token,platform='facebook',kind='comment',business_name='Orchid Cafe',text='Food sedap',comment_published_at=date.today().isoformat()),follow_redirects=True)
        self.assertIn(b'Comment saved.',response.data)
        for route in ['/dashboard','/data-collection','/competitor-benchmarking','/sentiment-analysis','/strategy-lab','/strategy-tools?tool=blind-spots','/strategy-tools?tool=radar','/strategy-tools?tool=content','/reports','/profile','/getting-started']:
            page=self.client.get(route)
            self.assertEqual(page.status_code,200,route)
            self.assertNotIn(b'Suwarin',page.data,route)
            self.assertNotIn(b'Lepark',page.data,route)
            self.assertNotIn(b'Maple Studio',page.data,route)
        peers=self.client.get('/competitor-benchmarking').data
        self.assertIn(b'River Cafe',peers)
        self.assertNotIn(b'Oak Studio',peers)
        self.assertNotIn(b'Orchid Cafe',other.get('/competitor-benchmarking').data)
        rows=list(csv.DictReader(io.StringIO(self.client.get('/reports/export-csv').get_data(as_text=True).lstrip('\ufeff'))))
        self.assertEqual(rows[0]['Business Name'],'Orchid Cafe')
        self.assertEqual(rows[0]['Comments'],'1')
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM social_media_data').fetchone()[0],1)

    def test_setup_validates_csrf_names_and_protects_existing_business_scope(self):
        self.register(self.client,'new@example.test')
        self.assertEqual(self.client.post('/workspace-setup',data=dict(main_business='A cafe')).status_code,400)
        self.assertIn(b'cannot also be a competitor',self.setup(self.client,'Orchid Cafe','orchid cafe').data)
        self.assertIn(b'2',self.setup(self.client,'A').data)
        self.setup(self.client,'Orchid Cafe','River Cafe')
        self.client.get('/data-collection')
        with self.client.session_transaction() as state:token=state['collection_history_csrf_token']
        self.client.post('/data-collection',data=dict(action='save_manual',csrf_token=token,kind='comment',platform='facebook',text='Good food'))
        page=self.setup(self.client,'Different Cafe','River Cafe')
        self.assertIn(b'Keep its name unchanged',page.data)
        self.assertIn(b'Orchid Cafe',self.client.get('/data-collection').data)
        self.setup(self.client,'Orchid Cafe','New competitor')
        self.assertIn(b'New competitor',self.client.get('/competitor-benchmarking').data)

    def test_selected_tool_is_available_after_first_setup(self):
        self.register(self.client,'new@example.test')
        response=self.client.get('/strategy-tools?tool=mixed')
        self.assertEqual(response.location,'/workspace-setup')
        response=self.setup(self.client,'Orchid Cafe')
        self.assertIn(b'Mixed-Opinion Detector',response.data)
        self.assertNotIn(b'Lepark',response.data)


if __name__=='__main__':unittest.main()
