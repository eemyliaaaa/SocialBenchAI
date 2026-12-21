"""Real registration, data entry and analysis transitions on isolated storage."""
import csv
import io
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import template_rendered
import app as api


class JourneyFixture:
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='socialbench-first-data-')))
        self.enterContext(patch.object(api,'DATABASE',self.root/'test.db'))
        self.enterContext(patch.object(api,'MASTER_DATASET_PATH',self.root/'master.csv'))
        self.enterContext(patch.dict(api.app.config,TESTING=True,SECRET_KEY='first-data-test'))
        with api.app.app_context(): api.init_db()
        self.client=api.app.test_client()
        response=self.client.post('/register',data=dict(name='New user',email='new@example.test',password='JourneyTest123!',terms='on'),follow_redirects=True)
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Set up your workspace',response.data)
        with self.client.session_transaction() as state: token=state['workspace_setup_csrf']
        self.client.post('/workspace-setup',data=dict(csrf_token=token,main_business=api.MAIN_BUSINESS,competitors='Lepark Thai'))
        self.assertIn(b'Your workspace is ready',self.client.get('/dashboard').data)
        self.day=date.today().isoformat()

    @contextmanager
    def rendered(self):
        contexts=[]
        def capture(sender,template,context,**extra): contexts.append(context)
        template_rendered.connect(capture,api.app)
        try: yield contexts
        finally: template_rendered.disconnect(capture,api.app)

    def page(self,url):
        with self.rendered() as contexts: response=self.client.get(url)
        self.assertEqual(response.status_code,200,url)
        return response,contexts[-1]

    def save(self,kind='comment',business=None,**fields):
        route='/competitor-benchmarking' if business else '/data-collection'
        self.client.get(route)
        with self.client.session_transaction() as state: token=state['collection_history_csrf_token']
        values=dict(action='save_manual',csrf_token=token,platform='facebook',kind=kind,
                    business_name=business or api.MAIN_BUSINESS,account_name='Test cafe',
                    post_url='https://www.facebook.com/testcafe/posts/100',
                    text='Food sedap dan servis bagus',post_id='post-100',
                    comment_published_at=self.day,post_published_at=self.day)
        values.update(fields)
        response=self.client.post(route,data=values,follow_redirects=True)
        self.assertIn(f'{kind.title()} saved.'.encode(),response.data)
        return response


class FirstDataJourneyTests(JourneyFixture,unittest.TestCase):
    def test_first_dated_comment_populates_charts_and_every_strategy_tool(self):
        self.save()
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['total_records'],1)
        self.assertEqual(dashboard['total_comments'],1)
        self.assertEqual(dashboard['total_posts_collected'],0)
        self.assertEqual(dashboard['sentiment_total'],1)
        self.assertEqual(dashboard['sentiment_trend']['total'],1)
        response,sentiment=self.page('/sentiment-analysis')
        self.assertNotIn(b'Understand your customer feedback',response.data)
        self.assertEqual(sentiment['summary']['total'],1)
        self.assertEqual(sentiment['pending'],0)
        self.assertEqual(len(sentiment['feedback_rows']),1)
        self.assertEqual(len(sentiment['sentiment_timeline']),1)
        self.assertEqual(sum(row['total'] for row in sentiment['platform_breakdowns']),1)
        _,lab=self.page('/strategy-lab')
        self.assertEqual(len(lab['lab']['current']),1)
        self.assertIsNone(lab['lab']['change'])
        for tool in ('blind-spots','mixed','radar','content','campaigns','experiments'):
            response,context=self.page('/strategy-tools?tool='+tool)
            self.assertTrue(context['workspace_has_records'])
            self.assertEqual(context['tools_comments'],1)
            self.assertNotIn(b'>NaN',response.data)
        with api.app.app_context():
            db=api.get_db()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sentiment_predictions').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM social_media_data').fetchone()[0],1)

    def test_first_post_then_comment_preserves_separate_metrics(self):
        self.save('post',text='Fresh food every day',likes='0',shares='0',views='15')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['total_posts_collected'],1)
        self.assertEqual(dashboard['total_comments'],0)
        self.assertEqual(dashboard['sentiment_total'],0)
        self.assertEqual(dashboard['total_interactions'],0)
        self.assertEqual(len(dashboard['engagement_days']),1)
        self.assertEqual(dashboard['engagement_days'][0]['posts'],1)
        response,comments=self.page('/sentiment-analysis')
        self.assertIn(b'Add customer comments to explore sentiment',response.data)
        self.assertNotIn(b'id="sa-distribution"',response.data)
        self.assertFalse(comments['sentiment_kind_available'])
        _,captions=self.page('/sentiment-analysis?kind=post')
        self.assertEqual(captions['summary']['total'],1)
        _,content=self.page('/strategy-tools?tool=content')
        self.assertEqual(content['tools_data']['eligible_posts'],1)
        self.assertTrue(content['tools_data']['dna'])
        self.assertTrue(all(row['count']==1 for row in content['tools_data']['dna']))
        self.save(text='Service lambat dan teruk',external_id='comment-100')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual((dashboard['total_posts_collected'],dashboard['total_comments'],dashboard['sentiment_total']),(1,1,1))
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['total'],1)
        self.assertEqual(sentiment['feedback_rows'][0]['text'],'Service lambat dan teruk')
        self.assertTrue(sentiment['sentiment_kind_available'])

    def test_first_csv_import_updates_all_views_without_duplicate_records(self):
        output=io.StringIO(newline='')
        template=self.client.get('/data-collection/template').get_data(as_text=True).lstrip('\ufeff')
        writer=csv.DictWriter(output,fieldnames=next(csv.reader(io.StringIO(template))))
        writer.writeheader()
        writer.writerow(dict(platform='instagram',business_name=api.MAIN_BUSINESS,source_type='comment',comment_text='Makanan sedap dan layanan baik',comment_id='csv-first-comment',post_id='csv-first-post',post_url='https://www.instagram.com/p/FirstData/',comment_published_at=self.day))
        payload=output.getvalue().encode()
        preview=self.client.post('/data-collection/import-preview',data={'data_file':(io.BytesIO(payload),'first.csv')},content_type='multipart/form-data')
        self.assertEqual(preview.json['valid_count'],1)
        for _ in range(2):
            response=self.client.post('/data-collection',data={'action':'import_file','data_file':(io.BytesIO(payload),'first.csv')},content_type='multipart/form-data',follow_redirects=True)
            self.assertEqual(response.status_code,200)
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['total_records'],1)
        self.assertEqual(dashboard['sentiment_total'],1)
        self.assertEqual(dashboard['sentiment_trend']['total'],1)
        _,lab=self.page('/strategy-lab')
        self.assertEqual(len(lab['lab']['current']),1)
        with (self.root/'master.csv').open(encoding='utf-8-sig',newline='') as handle:
            self.assertEqual(len(list(csv.DictReader(handle))),1)

    def test_saved_text_survives_unavailable_model_and_can_be_retried(self):
        with patch.object(api,'has_prediction_model',return_value=False):
            response=self.save()
        self.assertIn(b'remains pending analysis',response.data)
        _,context=self.page('/sentiment-analysis')
        self.assertEqual((context['pending'],context['summary']['total']),(1,0))
        self.assertEqual(context['feedback_rows'][0]['sentiment'],None)
        with self.client.session_transaction() as state: token=state['sentiment_action_token']
        response=self.client.post('/sentiment-analysis/analyze',data=dict(csrf_token=token,kind='comment'),follow_redirects=True)
        self.assertIn(b'Sentiment analysis completed for 1',response.data)
        _,context=self.page('/sentiment-analysis')
        self.assertEqual((context['pending'],context['summary']['total']),(0,1))
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['sentiment_trend']['total'],1)

    def test_undated_first_comment_stays_out_of_temporal_comparisons(self):
        self.save(comment_published_at='',post_published_at='')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['sentiment_total'],1)
        self.assertEqual(dashboard['sentiment_trend']['total'],0)
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['undated'],1)
        self.assertFalse(sentiment['sentiment_timeline'])
        _,lab=self.page('/strategy-lab')
        self.assertFalse(lab['lab']['current'])
        self.assertIsNone(lab['lab']['change'])
        _,tool=self.page('/strategy-tools?tool=radar')
        self.assertTrue(all(not item['signal'] for item in tool['tools_data']['radar']))

    def test_first_competitor_comment_is_not_counted_as_main_business_feedback(self):
        self.save(business='Lepark Thai',text='Service lambat dan teruk')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['total_comments'],1)
        _,lab=self.page('/strategy-lab')
        self.assertFalse(lab['lab']['current'])
        _,blind=self.page('/strategy-tools?tool=blind-spots')
        self.assertTrue(all(row['own_total']==0 and row['peer_total']==1 for row in blind['tools_data']['blind']))
        self.assertTrue(all(not row['signal'] for row in blind['tools_data']['blind']))
        _,radar=self.page('/strategy-tools?tool=radar')
        self.assertTrue(all(row['recent_total']==0 for row in radar['tools_data']['radar']))

    def test_new_user_can_plan_studies_with_small_sample_limits_preserved(self):
        self.save(text='Service lambat dan teruk')
        self.client.get('/strategy-tools?tool=campaigns')
        with self.client.session_transaction() as state: token=state['strategy_tools_csrf']
        response=self.client.post('/strategy-tools?tool=campaigns',data=dict(csrf_token=token,action='campaign',title='First campaign',start=self.day,finish=self.day),follow_redirects=True)
        self.assertIn(b'Campaign saved.',response.data)
        _,campaign=self.page('/strategy-tools?tool=campaigns')
        result=campaign['tools_data']['campaigns'][0]['result']
        self.assertEqual((result['before']['total'],result['after']['total']),(0,1))
        self.assertIsNone(result['delta'])
        tomorrow=(date.today()+timedelta(days=1)).isoformat()
        response=self.client.post('/strategy-tools?tool=experiments',data=dict(csrf_token=token,action='experiment',title='Improve first response',theme='Service quality',action_text='Check waiting times',start=tomorrow,finish=tomorrow,target='10'),follow_redirects=True)
        self.assertIn(b'Experiment saved with a baseline snapshot.',response.data)
        _,experiments=self.page('/strategy-tools?tool=experiments')
        study=experiments['tools_data']['experiments'][0]
        self.assertEqual(study['baseline_total'],1)
        self.assertEqual(study['total'],0)
        self.assertFalse(study['complete'])
        self.assertFalse(study['enough'])
        self.assertFalse(study['met'])


if __name__=='__main__': unittest.main()
