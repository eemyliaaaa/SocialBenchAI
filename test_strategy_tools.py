"""Isolated tests for all six workbench tools and authenticated mutations."""
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app as api
from strategy_tools import blind_spots, campaign_result, content_dna, mixed_opinions, radar


class StrategyToolTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(api,'DATABASE',root/'test.db'))
        self.enterContext(patch.object(api,'MASTER_DATASET_PATH',root/'master.csv'))
        self.enterContext(patch.dict(api.app.config,TESTING=True,SECRET_KEY='tools-test'))
        with api.app.app_context():
            api.init_db()
            db = api.get_db()
            for uid in (1,2):
                db.execute('INSERT INTO users(id,name,email,password_hash,created_at) VALUES (?,?,?,?,?)',(uid,'Test',f'{uid}@test.example','unused','2026-01-01'))
            db.commit()
        self.client=api.app.test_client()
        with self.client.session_transaction() as state:
            state['user_id']=1

    @staticmethod
    def row(day='2026-11-20',sentiment='positive',text='food sedap',business=None,**extra):
        return dict(id=1,published_at=day,sentiment=sentiment,text=text,business_name=business or api.MAIN_BUSINESS,platform='facebook',**extra)

    def open_tool(self,tool):
        return self.client.get(f'/strategy-tools?tool={tool}&end=2026-11-30')

    def post(self,tool,**fields):
        self.open_tool(tool)
        with self.client.session_transaction() as state:
            token=state['strategy_tools_csrf']
        return self.client.post(f'/strategy-tools?tool={tool}&end=2026-11-30',data=dict(csrf_token=token,**fields))

    def test_all_six_pages_and_authentication(self):
        for tool in ('blind-spots','mixed','radar','campaigns','content','experiments'):
            with self.subTest(tool=tool):
                self.assertEqual(self.open_tool(tool).status_code,200)
        self.assertEqual(self.client.get('/strategy-tools?end=0001-01-01').status_code,400)
        self.assertEqual(self.client.get('/strategy-tools?tool=invalid').status_code,400)
        self.assertEqual(self.client.get('/strategy-tools?window=oops').status_code,400)
        self.assertEqual(self.client.post('/strategy-tools',data={'action':'campaign'}).status_code,400)
        with self.client.session_transaction() as state:
            state.clear()
        self.assertEqual(self.client.get('/strategy-tools').status_code,302)

    def test_mixed_opinions_and_negation(self):
        result=mixed_opinions('Food sedap tapi servis lambat',api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)
        self.assertTrue(result['mixed'])
        labels={r['theme']:r['sentiment'] for r in result['aspects']}
        self.assertEqual(labels['Food quality'],'positive')
        self.assertEqual(labels['Service quality'],'negative')
        result=mixed_opinions('food tak sedap',api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)
        self.assertEqual(result['aspects'][0]['sentiment'],'negative')
        response=self.post('mixed',action='mixed',text='Food sedap tapi servis lambat. user@example.test')
        self.assertIn(b'Mixed opinions detected',response.data)
        self.assertNotIn(b'user@example.test',response.data)
        self.assertEqual(self.post('mixed',action='mixed',text='x'*2001).status_code,422)

    def test_blind_spot_thresholds_and_denominators(self):
        rows=[self.row() for _ in range(3)]+[self.row(text='hello',sentiment='neutral') for _ in range(7)]
        rows += [self.row(text='hello',sentiment='neutral',business='SIAM') for _ in range(10)]
        rows += [self.row(text='food sedap',sentiment=None,business='SIAM') for _ in range(20)]
        item=blind_spots(rows,api.MAIN_BUSINESS,api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)[0]
        self.assertTrue(item['signal'])
        self.assertEqual(item['gap'],30)
        self.assertEqual(item['peer_total'],10)

    def test_radar_normalizes_different_period_lengths(self):
        rows=[self.row(day='2026-11-29',sentiment='negative',text='slow service') for _ in range(4)]
        rows += [self.row(day='2026-11-29',sentiment='neutral',text='hello') for _ in range(6)]
        rows += [self.row(day='2026-11-10',sentiment='neutral',text='hello') for _ in range(20)]
        items=radar(rows,api.MAIN_BUSINESS,api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes,date(2026,11,30))
        self.assertTrue(items[0]['signal'])
        self.assertEqual(items[0]['now_share'],40)
        self.assertEqual(items[0]['old_share'],0)
        self.assertEqual(items[0]['baseline_total'],20)

    def test_signal_thresholds_do_not_use_rounded_percentages(self):
        own=[self.row() for _ in range(20)]
        own += [self.row(text='hello',sentiment='neutral') for _ in range(181)]
        peers=[self.row(text='hello',sentiment='neutral',business='SIAM') for _ in range(10)]
        item=next(r for r in blind_spots(own+peers,api.MAIN_BUSINESS,api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes) if r['theme']=='Food quality')
        self.assertLess(item['own_share'],10)
        self.assertEqual(round(item['own_share'],1),10)
        self.assertFalse(item['signal'])
        rows=[self.row(day='2026-11-29',text='slow service',sentiment='negative') for _ in range(20)]
        rows += [self.row(day='2026-11-29',text='hello',sentiment='neutral') for _ in range(181)]
        rows += [self.row(day='2026-11-10',text='hello',sentiment='neutral') for _ in range(20)]
        item=next(r for r in radar(rows,api.MAIN_BUSINESS,api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes,date(2026,11,30)) if r['theme']=='Service quality')
        self.assertFalse(item['signal'])

    def test_campaign_equal_windows_and_missing_metrics(self):
        rows=[self.row(day='2026-11-20',sentiment='negative'),self.row(day='2026-11-21'),self.row(day='2026-11-22')]
        posts=[self.row(day='2026-11-20',likes=2,shares=None)]
        result=campaign_result(dict(start_date='2026-11-21',end_date='2026-11-22'),rows,posts,api.MAIN_BUSINESS,date(2026,11,30))
        self.assertEqual(result['before']['negative_share'],100)
        self.assertEqual(result['after']['negative_share'],0)
        self.assertEqual(result['delta'],-100)
        self.assertEqual(result['before']['posts'],0)

    def test_campaign_persistence_validation_and_isolation(self):
        response=self.post('campaigns',action='campaign',title='Launch',start='2026-11-21',finish='2026-11-22',notes='<script>unsafe</script>')
        self.assertEqual(response.status_code,302)
        page=self.open_tool('campaigns')
        self.assertIn(b'Launch',page.data)
        self.assertNotIn(b'<script>unsafe',page.data)
        self.assertEqual(self.post('campaigns',action='campaign',title='Invalid',start='2026-11-22',finish='2026-11-01').status_code,422)
        with self.client.session_transaction() as state:
            state['user_id']=2
        self.assertNotIn(b'Launch',self.open_tool('campaigns').data)

    def test_content_groups_platforms_and_missing_metrics(self):
        posts=[self.row(format='Video',likes=10,shares=2,post_caption='food good'),self.row(format='Video',likes=20,shares=4,post_caption='food good'),self.row(format='Image',likes=50,shares=None,post_caption='food good')]
        groups=content_dna(posts,api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)
        group=next(r for r in groups if r['dimension']=='Format')
        self.assertEqual(group['median'],18)
        self.assertEqual(group['count'],2)

    def test_format_ownership_and_deduplicated_posts(self):
        with api.app.app_context():
            db=api.get_db()
            for uid in (1,1,2):
                db.execute('''INSERT INTO social_media_data(user_id,platform,competitor_name,business_name,record_type,post_url,post_caption,published_at,likes,shares)
                              VALUES (?,'facebook',?,?,'post','https://facebook.com/posts/123','food good','2026-11-20',10,2)''',(uid,api.MAIN_BUSINESS,api.MAIN_BUSINESS))
            db.commit()
        self.assertEqual(self.post('content',action='format',record_id=3,format='Video').status_code,404)
        self.assertEqual(self.post('content',action='format',record_id=2,format='Video').status_code,302)
        page=self.open_tool('content')
        self.assertIn(b'Video',page.data)
        self.assertIn(b'1 main-business posts',page.data)

    def test_experiment_baseline_and_ownership(self):
        with api.app.app_context():
            db=api.get_db()
            for index in range(20):
                day='2026-11-19' if index<10 else '2026-11-21'
                cur=db.execute('''INSERT INTO social_media_data(user_id,platform,competitor_name,business_name,comment_text,published_at)
                                  VALUES (1,'facebook',?,?,?,?)''',(api.MAIN_BUSINESS,api.MAIN_BUSINESS,'slow service' if index<3 else 'hello',day))
                db.execute('INSERT INTO sentiment_analysis(social_media_data_id,sentiment) VALUES (?,?)',(cur.lastrowid,'negative' if index<3 else 'neutral'))
            db.commit()
        fields=dict(action='experiment',title='Queue test',theme='Service quality',action_text='Test handoff',start='2026-11-21',finish='2026-11-22',target='5')
        self.assertEqual(self.post('experiments',**fields).status_code,302)
        page=self.open_tool('experiments')
        self.assertIn(b'30.0%',page.data)
        self.assertIn(b'Target met in the observed sample',page.data)
        self.assertEqual(self.post('experiments',action='experiment-status',id=1,status='Running').status_code,302)
        self.assertEqual(self.post('experiments',**{**fields,'target':'nan'}).status_code,422)
        with self.client.session_transaction() as state:
            state['user_id']=2
        self.assertEqual(self.post('experiments',action='experiment-status',id=1,status='Completed').status_code,404)
        self.assertNotIn(b'Queue test',self.open_tool('experiments').data)

    def test_new_saved_records_cascade_on_account_deletion(self):
        self.post('campaigns',action='campaign',title='Study',start='2026-11-21',finish='2026-11-22')
        self.post('experiments',action='experiment',title='Test',theme='Food quality',action_text='Review menu',start='2026-11-21',finish='2026-11-22',target='5')
        with api.app.app_context():
            db=api.get_db()
            db.execute('DELETE FROM users WHERE id=1')
            db.commit()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM strategy_campaigns').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM strategy_experiments').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM users WHERE id=2').fetchone()[0],1)


if __name__=='__main__':
    unittest.main()
