"""End-to-end review, study revisions, evidence, and onboarding on isolated data."""
import csv
import io
import json
import tempfile
import unittest
from datetime import date,timedelta
from pathlib import Path
from unittest.mock import patch

import app as api
from workspace_improvements import coverage,quality_flags


class WorkspaceImprovementTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(api,'DATABASE',root/'test.db'))
        self.enterContext(patch.object(api,'MASTER_DATASET_PATH',root/'master.csv'))
        self.enterContext(patch.dict(api.app.config,TESTING=True,SECRET_KEY='review-test'))
        with api.app.app_context():
            api.init_db()
            db=api.get_db()
            for uid in (1,2): db.execute('INSERT INTO users(id,name,email,password_hash,created_at) VALUES (?,?,?,?,?)',(uid,'Test',f'{uid}@example.test','unused','2026-01-01'))
            db.commit()
        self.client=api.app.test_client()
        with self.client.session_transaction() as state: state['user_id']=1

    def record(self,text='slow service',sentiment='negative',uid=1,published='2026-11-20',kind='comment',**extra):
        with api.app.app_context():
            db=api.get_db()
            fields=dict(user_id=uid,platform='facebook',competitor_name=api.MAIN_BUSINESS,business_name=api.MAIN_BUSINESS,record_type=kind,comment_text=text,published_at=published,**extra)
            cur=db.execute(f"INSERT INTO social_media_data({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",list(fields.values()))
            if sentiment:
                db.execute('INSERT INTO sentiment_analysis(social_media_data_id,sentiment) VALUES (?,?)',(cur.lastrowid,sentiment))
                db.execute("INSERT INTO sentiment_predictions(social_media_data_id,user_id,model_name,sentiment,confidence,analyzed_at) VALUES (?,?,'existing_ml',?,.8,'2026-11-20')",(cur.lastrowid,uid,sentiment))
            db.commit(); return cur.lastrowid

    def token(self):
        self.client.get('/data-review')
        with self.client.session_transaction() as state: return state['workspace_review_csrf']

    def post_review(self,rid,**fields):
        return self.client.post('/data-review?tab=sentiment',data=dict(csrf_token=self.token(),record_id=rid,**fields))

    def tool_post(self,tool,**fields):
        self.client.get(f'/strategy-tools?tool={tool}')
        with self.client.session_transaction() as state: token=state['strategy_tools_csrf']
        return self.client.post(f'/strategy-tools?tool={tool}',data=dict(csrf_token=token,**fields))

    def test_quality_flags_do_not_automatically_exclude(self):
        rid=self.record('This post shows no comments. The post was read: charged as one post read',published=None)
        self.record('This post shows no comments. The post was read: charged as one post read',published=None)
        page=self.client.get('/data-review')
        self.assertEqual(page.status_code,200)
        self.assertIn(b'Possible collection message',page.data)
        self.assertIn(b'Possible duplicate text',page.data)
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM quality_decisions').fetchone()[0],0)

    def test_reversible_exclusion_scopes_analytics_and_reports(self):
        rid=self.record()
        self.record('food sedap','positive')
        self.assertEqual(self.post_review(rid,action='quality',decision='exclude',note='Processor text').status_code,302)
        with api.app.test_request_context('/reports'):
            report=api.get_report_data(1)
            self.assertEqual(report['totals']['records'],1)
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM social_media_data').fetchone()[0],2)
            info=coverage(api.get_db(),1,api.MAIN_BUSINESS,date(2026,11,20))
            self.assertEqual(info['excluded'],1)
            self.assertEqual(info['analysed'],1)
        self.assertEqual(self.post_review(rid,action='quality',decision='include').status_code,302)
        with api.app.app_context():
            self.assertEqual(coverage(api.get_db(),1,api.MAIN_BUSINESS)['analysed'],2)

    def test_review_keeps_model_prediction_and_removes_model_confidence(self):
        rid=self.record('food sedap','negative')
        response=self.post_review(rid,action='review',source_text='food sedap',label='positive',approved='1')
        self.assertEqual(response.status_code,302)
        with api.app.app_context():
            db=api.get_db()
            self.assertEqual(db.execute('SELECT sentiment FROM sentiment_predictions WHERE social_media_data_id=?',(rid,)).fetchone()[0],'negative')
            filters=dict.fromkeys(api.SENTIMENT_FILTER_FIELDS,'');filters['kind']='comment'
            row=api._sentiment_scope_rows(db,1,filters)[0]
            self.assertEqual(row['sentiment'],'positive')
            self.assertIsNone(row['confidence'])
        exported=self.client.get('/data-review/export-reviewed.csv').data.decode('utf-8-sig')
        self.assertIn('food sedap,positive,approved,human_reviewed',exported)
        self.assertEqual(self.post_review(rid,action='reset-review').status_code,302)
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT sentiment FROM sentiment_analysis WHERE social_media_data_id=?',(rid,)).fetchone()[0],'negative')

    def test_stale_text_and_unapproved_reviews_not_exported(self):
        rid=self.record('food sedap')
        self.assertEqual(self.post_review(rid,action='review',source_text='old text',label='positive',approved='1').status_code,409)
        self.post_review(rid,action='review',source_text='food sedap',label='positive')
        self.assertNotIn(b'food sedap',self.client.get('/data-review/export-reviewed.csv').data)

    def test_restart_does_not_backfill_human_review_as_model_prediction(self):
        rid=self.record('food sedap')
        with api.app.app_context():
            db=api.get_db();db.execute('DELETE FROM sentiment_predictions WHERE social_media_data_id=?',(rid,));db.commit()
        self.post_review(rid,action='review',source_text='food sedap',label='positive',approved='1')
        with api.app.app_context():
            api.init_db()
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM sentiment_predictions WHERE social_media_data_id=?',(rid,)).fetchone()[0],0)
            self.assertEqual(api.get_db().execute('SELECT sentiment FROM sentiment_analysis WHERE social_media_data_id=?',(rid,)).fetchone()[0],'positive')
        self.post_review(rid,action='review',source_text='food sedap',label='positive',approved='1')
        self.post_review(rid,action='quality',decision='exclude')
        self.assertNotIn(b'food sedap',self.client.get('/data-review/export-reviewed.csv').data)

    def test_cross_account_review_and_csrf_are_rejected(self):
        rid=self.record(uid=2)
        self.assertEqual(self.post_review(rid,action='quality',decision='exclude').status_code,404)
        self.assertEqual(self.client.post('/data-review',data={'record_id':rid,'action':'quality','decision':'exclude'}).status_code,400)
        self.assertNotIn(b'slow service',self.client.get('/data-review?state=all').data)

    def test_onboarding_dismissal_is_persistent_and_account_scoped(self):
        self.record(uid=1)
        self.record(uid=2)
        self.assertIn(b'Open setup guide',self.client.get('/dashboard').data)
        response=self.client.post('/getting-started',data={'csrf_token':self.token(),'action':'dismiss'})
        self.assertEqual(response.status_code,302)
        self.assertNotIn(b'Open setup guide',self.client.get('/dashboard').data)
        self.assertEqual(self.client.get('/getting-started').status_code,200)
        with self.client.session_transaction() as state: state['user_id']=2
        self.assertIn(b'Open setup guide',self.client.get('/dashboard').data)

    def test_new_account_pages_have_clear_first_steps_without_empty_analytics(self):
        # Another account's records must not hide the new user's first-use state.
        self.record(uid=2)
        pages={
            '/dashboard':('Your workspace is ready','id="dashboardFilterForm"'),
            '/sentiment-analysis':('Understand your customer feedback','id="sentimentResultTable"'),
            '/strategy-lab':('Build your first weekly strategy review','class="sl-overview"'),
            '/strategy-tools?tool=blind-spots':('Find strengths in your customer feedback','class="st-compare"'),
            '/strategy-tools?tool=radar':('Spot emerging customer concerns','class="st-compare"'),
            '/strategy-tools?tool=content':('Discover what your content has in common','class="st-table-wrap"'),
            '/data-review':('Add records before reviewing your data','class="im-filters"'),
            '/data-review?tab=sentiment':('Add records before reviewing your data','Export approved labels'),
            '/competitor-benchmarking':('Start your first business comparison','id="benchmark-coverage"'),
            '/reports':('Create reports from your saved data','No report generated for this view.'),
        }
        for route,(title,clutter) in pages.items():
            with self.subTest(route=route):
                response=self.client.get(route)
                self.assertEqual(response.status_code,200)
                self.assertIn(title.encode(),response.data)
                self.assertNotIn(clutter.encode(),response.data)
                self.assertIn(b'View setup guide',response.data)

    def test_new_account_tools_and_account_pages_remain_available(self):
        routes=['/data-collection','/getting-started','/profile','/settings']
        routes += ['/settings?section='+section for section,_,_ in api.ACCOUNT_SETTINGS_SECTIONS]
        routes += ['/strategy-tools?tool='+tool for tool in ('mixed','campaigns','experiments')]
        routes += ['/strategy-tools?tool='+tool+'&archived=1' for tool in ('campaigns','experiments')]
        for route in routes:
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code,200)
        self.assertIn(b'Analyse aspects',self.client.get('/strategy-tools?tool=mixed').data)
        self.assertIn(b'Save campaign',self.client.get('/strategy-tools?tool=campaigns').data)
        self.assertIn(b'Save experiment &amp; baseline',self.client.get('/strategy-tools?tool=experiments').data)
        self.assertIn(b'No archived campaigns',self.client.get('/strategy-tools?tool=campaigns&archived=1').data)
        self.assertNotIn(b'class="workspace-record-filters"',self.client.get('/data-collection').data)

    def test_existing_or_excluded_data_does_not_trigger_first_use_layout(self):
        rid=self.record()
        response=self.client.get('/dashboard?range=custom&start=2020-01-01&end=2020-01-02')
        self.assertIn(b'No records match these filters',response.data)
        self.assertNotIn(b'Your workspace is ready',response.data)
        self.assertEqual(self.post_review(rid,action='quality',decision='exclude').status_code,302)
        self.assertNotIn(b'Your workspace is ready',self.client.get('/dashboard').data)
        self.assertIn(b'Excluded from analytics',self.client.get('/data-review?state=all').data)

    def test_coverage_latest_data_and_missing_dates(self):
        self.record(published='2026-11-20')
        self.record(published=None)
        with api.app.app_context():
            info=coverage(api.get_db(),1,api.MAIN_BUSINESS,date(2026,12,20))
            self.assertEqual(info['latest'],date(2026,11,20))
            self.assertEqual(info['undated'],1)
            self.assertFalse(info['weekly_ready'])
        self.assertIn(b'end=2026-11-20',self.client.get('/strategy-lab?end=2026-12-20').data)

    def test_campaign_edit_archive_restore_and_conflicting_revision(self):
        self.tool_post('campaigns',action='campaign',title='Launch',start='2026-11-20',finish='2026-11-21')
        token=self.token()
        response=self.client.post('/studies/campaign/1',data=dict(csrf_token=token,version=1,action='edit',title='New title',start_date='2026-11-20',end_date='2026-11-22',notes='Adjusted dates'))
        self.assertEqual(response.status_code,302)
        updated=self.client.get('/studies/campaign/1')
        self.assertIn(b'Campaign updated.',updated.data)
        self.assertNotIn(b'Original experiment baseline preserved.',updated.data)
        self.assertEqual(self.client.post('/studies/campaign/1',data=dict(csrf_token=token,version=1,action='archive')).status_code,409)
        self.assertEqual(self.client.post('/studies/campaign/1',data=dict(csrf_token=token,version=2,action='archive')).status_code,302)
        self.assertIn(b'Campaign archived.',self.client.get('/studies/campaign/1').data)
        self.assertNotIn(b'New title',self.client.get('/strategy-tools?tool=campaigns').data)
        self.assertIn(b'New title',self.client.get('/strategy-tools?tool=campaigns&archived=1').data)
        self.assertEqual(self.client.post('/studies/campaign/1',data=dict(csrf_token=token,version=3,action='restore')).status_code,302)
        self.assertIn(b'Campaign restored to active studies.',self.client.get('/studies/campaign/1').data)
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM strategy_study_history').fetchone()[0],3)

    def test_experiment_edits_preserve_original_baseline(self):
        self.record(published='2026-11-19')
        self.tool_post('experiments',action='experiment',title='Queue test',theme='Service quality',action_text='Test handoff',start='2026-11-20',finish='2026-11-21',target=5)
        with api.app.app_context():
            before=dict(api.get_db().execute('SELECT * FROM strategy_experiments').fetchone())
        self.assertEqual(self.client.post('/studies/experiment/1',data=dict(csrf_token=self.token(),version=1,action='edit',title='New title',start_date='2026-12-01',end_date='2026-12-04',notes='Moved review',target=10,action_text='Revised action')).status_code,302)
        with api.app.app_context():
            after=dict(api.get_db().execute('SELECT * FROM strategy_experiments').fetchone())
            for field in ('baseline_total','baseline_negative','baseline_start','baseline_end','baseline_theme'):
                self.assertEqual(before[field],after[field])
            self.assertEqual(after['start_date'],'2026-12-01')
        with self.client.session_transaction() as state: state['user_id']=2
        self.assertEqual(self.client.get('/studies/experiment/1').status_code,404)

    def test_insight_action_snapshot_prefill_and_evidence_ownership(self):
        rid=self.record()
        response=self.client.post('/insight-actions',data=dict(csrf_token=self.token(),theme='Service quality',action_text='Test faster handoff',evidence_id=str(rid)))
        self.assertEqual(response.status_code,302)
        self.assertIn(b'Test faster handoff',self.client.get('/strategy-lab').data)
        with api.app.app_context():
            data=json.loads(api.get_db().execute('SELECT evidence_json FROM strategy_tasks').fetchone()[0])
            self.assertEqual(data[0]['id'],rid)
        foreign=self.record(uid=2)
        self.assertEqual(self.client.post('/insight-actions',data=dict(csrf_token=self.token(),theme='Service quality',action_text='Test',evidence_id=str(foreign))).status_code,400)
        draft=self.client.get(f'/strategy-tools?tool=experiments&theme=Service+quality&evidence_id={rid}')
        self.assertIn(b'Improve service quality',draft.data)
        self.assertIn(b'name="evidence_id"',draft.data)

    def test_review_pages_paginate_and_search(self):
        for i in range(22): self.record(text=f'comment {i}',sentiment=None)
        page=self.client.get('/data-review?tab=sentiment&state=all')
        self.assertIn(b'Page 1 of 2',page.data)
        self.assertEqual(self.client.get('/data-review?tab=sentiment&state=all&page=2').status_code,200)
        self.assertIn(b'comment 21',self.client.get('/data-review?tab=sentiment&state=all&q=comment+21').data)


if __name__=='__main__': unittest.main()
