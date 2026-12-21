"""Edits and deletions must be reflected by every current-data view."""
import csv
import io
import json
import unittest
from datetime import date, timedelta

import app as api
from test_first_data_journey import JourneyFixture


class DataMutationConsistencyTests(JourneyFixture,unittest.TestCase):
    def latest_id(self):
        with api.app.app_context():
            return api.get_db().execute('SELECT MAX(id) FROM social_media_data').fetchone()[0]

    def edit(self,rid,**changes):
        with api.app.app_context():
            row=api.get_db().execute('SELECT * FROM social_media_data WHERE id=?',(rid,)).fetchone()
            values=api._manual_form_values(dict(row))
            competitors=row['business_name']!=api.MAIN_BUSINESS
        endpoint='/competitor-benchmarking' if competitors else '/data-collection'
        self.client.get(endpoint)
        with self.client.session_transaction() as state: token=state['collection_history_csrf_token']
        values.update(changes,action='save_manual',csrf_token=token)
        response=self.client.post(f'{endpoint}/{rid}/edit',data={k:v for k,v in values.items() if v is not None},follow_redirects=True)
        self.assertIn(b'updated.',response.data)
        return response

    def delete(self,rid,competitors=False):
        endpoint='/competitor-benchmarking' if competitors else '/data-collection'
        self.client.get(endpoint)
        with self.client.session_transaction() as state: token=state['collection_history_csrf_token']
        response=self.client.post(f'{endpoint}/{rid}/delete',data=dict(csrf_token=token),follow_redirects=True)
        self.assertIn(b'Record deleted.',response.data)

    def review(self,rid,label='negative'):
        self.client.get('/data-review')
        with self.client.session_transaction() as state: token=state['workspace_review_csrf']
        with api.app.app_context(): text=api.get_db().execute('SELECT comment_text FROM social_media_data WHERE id=?',(rid,)).fetchone()[0]
        response=self.client.post('/data-review?tab=sentiment',data=dict(csrf_token=token,record_id=rid,action='review',label=label,approved='1',source_text=text))
        self.assertEqual(response.status_code,302)

    def report(self):
        return self.page('/reports/print')[1]['report']

    def master_rows(self):
        with (self.root/'master.csv').open(encoding='utf-8-sig',newline='') as handle:
            return list(csv.DictReader(handle))

    def test_comment_edits_recalculate_sentiment_platform_dates_themes_and_reports(self):
        self.save(text='Makanan sedap dan layanan baik')
        rid=self.latest_id()
        _,before=self.page('/sentiment-analysis')
        self.assertEqual(before['summary']['counts']['positive'],1)
        old=(date.today()-timedelta(days=8)).isoformat()
        self.edit(rid,text='Service lambat dan teruk',platform='instagram',post_url='https://www.instagram.com/p/Mutation/',comment_published_at=old)
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual((dashboard['total_comments'],dashboard['sentiment_counts']['negative'],dashboard['sentiment_counts']['positive']),(1,1,0))
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['feedback_rows'][0]['text'],'Service lambat dan teruk')
        self.assertEqual(sentiment['feedback_rows'][0]['platform'],'instagram')
        self.assertEqual(sentiment['summary']['counts']['negative'],1)
        self.assertEqual(sum(r['total'] for r in sentiment['platform_breakdowns'] if r['key']=='facebook'),0)
        _,lab=self.page('/strategy-lab')
        self.assertEqual((len(lab['lab']['current']),len(lab['lab']['before'])),(0,1))
        self.assertIsNone(lab['lab']['change'])
        _,mixed=self.page('/strategy-tools?tool=mixed')
        self.assertEqual(mixed['tools_data']['mixed_rows'][0]['row']['text'],'Service lambat dan teruk')
        _,radar=self.page('/strategy-tools?tool=radar')
        service=next(r for r in radar['tools_data']['radar'] if r['theme']=='Service quality')
        self.assertEqual((service['recent_total'],service['baseline_total'],service['old']),(0,1,1))
        _,blind=self.page('/strategy-tools?tool=blind-spots')
        food=next(r for r in blind['tools_data']['blind'] if r['theme']=='Food quality')
        self.assertEqual(food['own'],0)
        report=self.report()
        self.assertEqual(report['totals']['records'],1)
        self.assertEqual(report['rows'][0]['platform'],'instagram')
        self.assertEqual(report['rows'][0]['negative'],1)
        exported=list(csv.DictReader(io.StringIO(self.client.get('/reports/export-csv').get_data(as_text=True).lstrip('\ufeff'))))
        self.assertEqual((exported[0]['Platform'],exported[0]['Negative']),('Instagram','1'))
        self.assertEqual(self.master_rows()[0]['comment_text'],'Service lambat dan teruk')
        self.assertEqual(self.master_rows()[0]['sentiment'],'negative')

    def test_post_metric_edits_and_delete_update_charts_content_dna_and_reports(self):
        self.save('post',text='Food promotion',likes='10',shares='2',views='100')
        rid=self.latest_id()
        self.edit(rid,platform='instagram',post_url='https://www.instagram.com/p/Metrics/',likes='0',shares='0',views='0')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual(dashboard['total_interactions'],0)
        self.assertEqual(dashboard['engagement_days'][0]['likes'],0)
        _,content=self.page('/strategy-tools?tool=content')
        self.assertEqual(content['tools_data']['eligible_posts'],1)
        self.assertTrue(all(r['platform']=='instagram' and r['median']==0 for r in content['tools_data']['dna']))
        report=self.report()
        self.assertEqual((report['rows'][0]['total_likes'],report['rows'][0]['total_shares']),(0,0))
        self.edit(rid,likes='',shares='')
        _,dashboard=self.page('/dashboard?range=all')
        self.assertIsNone(dashboard['total_interactions'])
        _,content=self.page('/strategy-tools?tool=content')
        self.assertEqual(content['tools_data']['eligible_posts'],0)
        self.assertFalse(content['tools_data']['dna'])
        self.delete(rid)
        for path in ('/dashboard','/sentiment-analysis','/strategy-lab','/strategy-tools?tool=content','/reports'):
            response,_=self.page(path)
            self.assertIn(b'workspace-first-use',response.data)
        self.assertFalse(self.master_rows())
        self.assertEqual(self.client.get('/reports/print').status_code,422)

    def test_text_change_permanently_invalidates_previous_review_approval(self):
        original='Makanan sedap dan layanan baik'
        self.save(text=original)
        rid=self.latest_id()
        self.review(rid,'negative')
        self.assertIn(original.encode(),self.client.get('/data-review/export-reviewed.csv').data)
        self.edit(rid,text='Service lambat dan teruk')
        self.edit(rid,text=original)
        exported=self.client.get('/data-review/export-reviewed.csv')
        self.assertNotIn(original.encode(),exported.data)
        with api.app.app_context():
            row=api.get_db().execute('SELECT active,approved FROM sentiment_reviews WHERE record_id=?',(rid,)).fetchone()
            self.assertEqual(tuple(row),(0,0))
        _,sentiment=self.page('/sentiment-analysis')
        self.assertIsNotNone(sentiment['feedback_rows'][0]['confidence'])
        self.assertEqual(sentiment['summary']['counts']['positive'],1)

    def test_metadata_edit_keeps_human_review_and_updates_temporal_scope(self):
        self.save(text='Makanan sedap')
        rid=self.latest_id()
        self.review(rid,'negative')
        self.edit(rid,comment_published_at=(date.today()-timedelta(days=8)).isoformat())
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['counts']['negative'],1)
        self.assertIsNone(sentiment['feedback_rows'][0]['confidence'])
        self.assertIn(b'Makanan sedap',self.client.get('/data-review/export-reviewed.csv').data)
        _,lab=self.page('/strategy-lab')
        self.assertEqual((len(lab['lab']['current']),len(lab['lab']['before'])),(0,1))

    def test_changing_record_type_clears_old_post_format(self):
        self.save('post',text='Food sedap',likes='4',shares='1')
        rid=self.latest_id()
        self.client.get('/strategy-tools?tool=content')
        with self.client.session_transaction() as state: token=state['strategy_tools_csrf']
        self.assertEqual(self.client.post('/strategy-tools?tool=content',data=dict(csrf_token=token,action='format',record_id=rid,format='Video')).status_code,302)
        self.edit(rid,kind='comment',comment_published_at=self.day)
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM strategy_post_formats WHERE record_id=?',(rid,)).fetchone()[0],0)
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual((dashboard['total_posts_collected'],dashboard['total_comments']),(0,1))

    def test_delete_updates_generated_report_and_preserves_only_historical_snapshots(self):
        self.save(text='Service lambat dan teruk')
        rid=self.latest_id()
        self.client.get('/reports')
        with self.client.session_transaction() as state: report_token=state['report_generation_token']
        generated=self.client.post('/reports',data=dict(csrf_token=report_token,report_type='main',range='all'))
        self.assertEqual(generated.status_code,303)
        report_link=generated.headers['Location']
        self.client.get('/strategy-tools?tool=experiments')
        with self.client.session_transaction() as state:
            token=state['strategy_tools_csrf'];review_token=state['workspace_review_csrf']
        tomorrow=(date.today()+timedelta(days=1)).isoformat()
        self.client.post('/strategy-tools?tool=experiments',data=dict(csrf_token=token,action='experiment',title='Saved baseline',theme='Service quality',action_text='Review service',start=tomorrow,finish=tomorrow,target='10',evidence_id=rid))
        self.client.post('/insight-actions',data=dict(csrf_token=review_token,theme='Service quality',action_text='Review waiting times',evidence_id=rid))
        self.review(rid)
        self.delete(rid)
        response,generated=self.page(report_link)
        self.assertFalse(generated['generated'])
        self.assertEqual(generated['report']['totals']['records'],0)
        self.assertNotIn(b'Report generated</span>',response.data)
        _,lab=self.page('/strategy-lab')
        self.assertFalse(lab['lab']['current'])
        self.assertEqual(len(lab['lab']['tasks']),1)
        self.assertFalse(lab['lab']['tasks'][0]['evidence'])
        self.assertEqual(len(lab['lab']['tasks'][0]['saved_evidence']),1)
        _,studies=self.page('/strategy-tools?tool=experiments')
        self.assertEqual(studies['tools_data']['experiments'][0]['baseline_total'],1)
        with api.app.app_context():
            db=api.get_db()
            for table in ('social_media_data','sentiment_analysis','sentiment_predictions','sentiment_reviews','quality_decisions'):
                self.assertEqual(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0],0)
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
        self.assertFalse(self.master_rows())

    def test_csv_updates_keep_current_reviews_but_invalidate_changed_source_text(self):
        original='Makanan sedap'
        self.save(text=original,comment_id='stable-comment-1')
        rid=self.latest_id()
        self.review(rid,'negative')
        template=self.client.get('/data-collection/template').get_data(as_text=True).lstrip('\ufeff')
        columns=next(csv.reader(io.StringIO(template)))
        def upload(text):
            output=io.StringIO(newline=''); writer=csv.DictWriter(output,fieldnames=columns)
            writer.writeheader()
            writer.writerow(dict(platform='facebook',business_name=api.MAIN_BUSINESS,source_type='comment',comment_text=text,comment_id='stable-comment-1',post_id='post-100',post_url='https://www.facebook.com/testcafe/posts/100',comment_published_at=self.day,sentiment='positive',likes='5'))
            response=self.client.post('/data-collection',data={'action':'import_file','data_file':(io.BytesIO(output.getvalue().encode()),'updates.csv')},content_type='multipart/form-data',follow_redirects=True)
            self.assertEqual(response.status_code,200)
        upload(original)
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['counts']['negative'],1)
        self.assertIn(b',negative,approved,',self.client.get('/data-review/export-reviewed.csv').data)
        upload('Food changed but good')
        upload(original)
        self.assertNotIn(original.encode(),self.client.get('/data-review/export-reviewed.csv').data)
        with api.app.app_context():
            db=api.get_db()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM social_media_data').fetchone()[0],1)
            self.assertEqual(tuple(db.execute('SELECT active,approved FROM sentiment_reviews WHERE record_id=?',(rid,)).fetchone()),(0,0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workspace_review_history WHERE kind='source-changed'").fetchone()[0],1)

    def test_campaign_and_experiment_live_measurements_follow_edits_and_deletions(self):
        self.save(text='Service lambat dan teruk',comment_id='baseline',comment_published_at=(date.today()-timedelta(days=3)).isoformat())
        self.save(text='Service lambat dan teruk',comment_id='observed')
        observed=self.latest_id()
        self.save('post',text='Food promotion',likes='10',shares='3')
        post=self.latest_id()
        self.client.get('/strategy-tools?tool=campaigns')
        with self.client.session_transaction() as state: token=state['strategy_tools_csrf']
        self.client.post('/strategy-tools?tool=campaigns',data=dict(csrf_token=token,action='campaign',title='Live campaign',start=self.day,finish=self.day))
        self.client.post('/strategy-tools?tool=experiments',data=dict(csrf_token=token,action='experiment',title='Live experiment',theme='Service quality',action_text='Review service',start=(date.today()-timedelta(days=1)).isoformat(),finish=self.day,target='10'))
        _,experiments=self.page('/strategy-tools?tool=experiments')
        study=experiments['tools_data']['experiments'][0]
        self.assertEqual((study['baseline_total'],study['baseline_negative'],study['total'],study['negative']),(1,1,1,1))
        self.edit(observed,text='Makanan sedap dan layanan baik')
        self.edit(post,likes='2',shares='0')
        _,experiments=self.page('/strategy-tools?tool=experiments')
        study=experiments['tools_data']['experiments'][0]
        self.assertEqual((study['baseline_total'],study['baseline_negative'],study['total'],study['negative']),(1,1,1,0))
        self.assertEqual(study['rate'],0)
        self.assertFalse(study['enough'])
        _,campaigns=self.page('/strategy-tools?tool=campaigns')
        result=campaigns['tools_data']['campaigns'][0]['result']['after']
        self.assertEqual((result['total'],result['posts'],result['median_engagement']),(1,1,2))
        self.assertEqual(result['negative_share'],0)
        self.delete(observed); self.delete(post)
        _,experiments=self.page('/strategy-tools?tool=experiments')
        study=experiments['tools_data']['experiments'][0]
        self.assertEqual((study['baseline_total'],study['total']),(1,0))
        self.assertIsNone(study['rate'])
        _,campaigns=self.page('/strategy-tools?tool=campaigns')
        result=campaigns['tools_data']['campaigns'][0]['result']['after']
        self.assertEqual((result['total'],result['posts']),(0,0))
        self.assertIsNone(result['median_engagement'])

    def test_authenticated_data_views_are_not_reused_from_http_cache(self):
        for route in ('/dashboard','/sentiment-analysis','/strategy-lab','/strategy-tools','/reports','/reports/export-csv','/data-review/export-reviewed.csv'):
            with self.subTest(route=route):
                response=self.client.get(route)
                self.assertTrue(response.cache_control.no_store)
                self.assertTrue(response.cache_control.private)


if __name__=='__main__': unittest.main()
