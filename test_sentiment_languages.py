"""Synthetic regression examples, never a real-language accuracy evaluation."""
import json
import unittest
from datetime import date
from unittest.mock import patch

import app as api
from sentiment_languages import assess, sentiment_cues, language_hint, topic_text
from sentiment_models import normalize_sentiment_text
from strategy_tools import mixed_opinions
from test_first_data_journey import JourneyFixture


class LanguageRuleTests(unittest.TestCase):
    def test_explicit_negation_corrects_wrong_model_labels_without_fake_scores(self):
        examples=[('Food is not good','positive','negative'),('Service is not bad','negative','positive'),
                  ('Makanan tak sedap','positive','negative'),('Makane dok sedak','positive','negative'),
                  ('Tok berapo sedak','positive','negative'),('X puas hati','positive','negative'),
                  ('xsedap','positive','negative'),('tkpuashati','positive','negative'),
                  ("I don't think it is good",'positive','negative'),('Molek sungguh','neutral','positive')]
        for text,old,expected in examples:
            with self.subTest(text=text):
                result=assess(text,old,.9)
                self.assertEqual(result['label'],expected)
                self.assertEqual(result['method'],'language_rules')
                self.assertIsNone(result['confidence'])
                self.assertTrue(result['needs_review'])

    def test_dialect_normalization_is_contextual_and_idempotent(self):
        text=normalize_sentiment_text('Makane dok berapo sedak')
        self.assertIn('dok tak',text)
        self.assertIn('sedak sedap',text)
        self.assertEqual(normalize_sentiment_text(text),text)
        self.assertEqual(normalize_sentiment_text('Dok sabar nak datang lagi'),'Dok sabar nak datang lagi')
        self.assertEqual(normalize_sentiment_text('Table X, 3 x latte'),'Table X, 3 x latte')
        self.assertEqual(language_hint('Sedak doh'),'Malay regional/dialect cues')

    def test_thai_phrases_handle_negation_and_do_not_fabricate_model_probabilities(self):
        examples={'อาหารอร่อยมาก':'positive','อาหารไม่อร่อย':'negative','อาหารไม่ค่อยอร่อย':'negative',
                  'บริการดีมาก':'positive','บริการช้ามาก':'negative','ร้านไม่สะอาด':'negative'}
        for text,expected in examples.items():
            with self.subTest(text=text):
                result=assess(text,'neutral',.95)
                self.assertEqual(result['label'],expected)
                self.assertEqual(result['method'],'language_rules')
                self.assertIsNone(result['confidence'])
                self.assertTrue(result['needs_review'])

    def test_unknown_questions_mixed_thai_and_unsupported_scripts_defer_to_review(self):
        for text in ['ร้านเปิดกี่โมง','อาหารอร่อยไหม','อาหารอร่อยแต่บริการช้า','อาหารไม่ใช่ว่าอร่อย','อาหารไม่ good','这是新的菜单','这是อร่อย','12345']:
            with self.subTest(text=text):
                result=assess(text,'neutral',.99)
                self.assertIsNone(result['label'])
                self.assertIsNone(result['confidence'])
                self.assertEqual(result['method'],'manual_review')

    def test_mixed_and_ambiguous_latin_wording_keeps_model_but_marks_review(self):
        for text in ['Food sedap tapi servis lambat','not only good but excellent','yeah right, great service','Is the food good?']:
            with self.subTest(text=text):
                result=assess(text,'neutral',.85)
                self.assertEqual(result['label'],'neutral')
                self.assertTrue(result['needs_review'])
        self.assertTrue(assess('Food good but service bad','negative',.8)['mixed'])

    def test_thai_and_regional_topics_work_in_mixed_opinion_tool(self):
        result=mixed_opinions('อาหารอร่อยแต่บริการช้า',api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)
        aspects={row['theme']:row['sentiment'] for row in result['aspects']}
        self.assertEqual(aspects['Food quality'],'positive')
        self.assertEqual(aspects['Service quality'],'negative')
        self.assertTrue(result['mixed'])
        result=mixed_opinions('Makane dok sedak',api.SENTIMENT_THEME_PATTERNS,api._matching_feedback_themes)
        self.assertEqual(result['aspects'][0]['sentiment'],'negative')


class LanguageIntegrationTests(JourneyFixture,unittest.TestCase):
    def test_thai_analysis_preserves_original_and_updates_consistent_counts(self):
        self.save(text='อาหารไม่อร่อย',comment_id='thai-1')
        self.save(text='ร้านเปิดกี่โมง',comment_id='thai-2')
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual((sentiment['summary']['total'],sentiment['pending']),(1,1))
        self.assertEqual(sentiment['summary']['counts']['negative'],1)
        thai=next(row for row in sentiment['feedback_rows'] if row['text']=='อาหารไม่อร่อย')
        self.assertEqual(thai['analysis_method'],'language_rules')
        self.assertIsNone(thai['confidence'])
        self.assertTrue(thai['needs_review'])
        _,dashboard=self.page('/dashboard?range=all')
        self.assertEqual((dashboard['total_comments'],dashboard['sentiment_total']),(2,1))
        self.assertEqual(dashboard['sentiment_counts']['negative'],1)
        _,lab=self.page('/strategy-lab')
        self.assertEqual(len(lab['lab']['current']),1)
        self.assertIn('Food quality',[row['theme'] for row in lab['lab']['tasks']])
        with api.app.app_context():
            db=api.get_db()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sentiment_language_notes').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sentiment_predictions').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT comment_text FROM social_media_data ORDER BY id LIMIT 1').fetchone()[0],'อาหารไม่อร่อย')

    def test_refresh_only_automatic_labels_in_scope_and_keeps_reviews_and_csv_labels(self):
        self.save(text='Food is not good',comment_id='refresh-1')
        self.save(text='Food sedap',comment_id='refresh-2')
        with api.app.app_context():
            db=api.get_db();ids=[row[0] for row in db.execute('SELECT id FROM social_media_data ORDER BY id')]
            db.execute("UPDATE sentiment_analysis SET sentiment='positive' WHERE social_media_data_id=?",(ids[0],))
            db.execute("UPDATE sentiment_predictions SET sentiment='positive',confidence=.99 WHERE social_media_data_id=?",(ids[0],))
            # Simulate a CSV-provided label on the second record.
            db.execute('DELETE FROM sentiment_predictions WHERE social_media_data_id=?',(ids[1],))
            db.execute("UPDATE sentiment_analysis SET sentiment='neutral' WHERE social_media_data_id=?",(ids[1],))
            db.commit()
        self.client.get('/sentiment-analysis')
        with self.client.session_transaction() as state:token=state['sentiment_action_token']
        response=self.client.post('/sentiment-analysis/analyze',data=dict(csrf_token=token,kind='comment',refresh='1'),follow_redirects=True)
        self.assertEqual(response.status_code,200)
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['counts']['negative'],1)
        self.assertEqual(sentiment['summary']['counts']['neutral'],1)
        self.client.get('/data-review')
        with self.client.session_transaction() as state:review_token=state['workspace_review_csrf']
        self.client.post('/data-review',data=dict(csrf_token=review_token,record_id=ids[0],action='review',label='neutral',source_text='Food is not good',approved='1'))
        self.client.post('/sentiment-analysis/analyze',data=dict(csrf_token=token,kind='comment',refresh='1'))
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['counts']['neutral'],2)

    def test_source_edit_clears_old_language_notes_and_delete_cascades(self):
        self.save(text='บริการช้า',comment_id='edit-thai')
        with api.app.app_context():
            db=api.get_db();row=dict(db.execute('SELECT * FROM social_media_data').fetchone());values=api._manual_form_values(row)
        self.client.get('/data-collection')
        with self.client.session_transaction() as state:token=state['collection_history_csrf_token']
        values.update(text='Makanan sedap',action='save_manual',csrf_token=token)
        response=self.client.post(f"/data-collection/{row['id']}/edit",data={k:v for k,v in values.items() if v is not None})
        self.assertEqual(response.status_code,302)
        with api.app.app_context():
            note=api.get_db().execute('SELECT * FROM sentiment_language_notes').fetchone()
            self.assertEqual(note['source_text'],'Makanan sedap')
            self.assertNotIn('Thai',note['language'])
        self.client.post(f"/data-collection/{row['id']}/delete",data=dict(csrf_token=token))
        with api.app.app_context():
            self.assertEqual(api.get_db().execute('SELECT COUNT(*) FROM sentiment_language_notes').fetchone()[0],0)

    def test_approved_language_tag_exports_only_after_manual_review(self):
        import csv,io
        self.save(text='ร้านเปิดกี่โมง',comment_id='thai-review')
        with api.app.app_context():rid=api.get_db().execute('SELECT id FROM social_media_data').fetchone()[0]
        self.client.get('/data-review')
        with self.client.session_transaction() as state:token=state['workspace_review_csrf']
        response=self.client.post('/data-review?tab=sentiment',data=dict(csrf_token=token,record_id=rid,action='review',source_text='ร้านเปิดกี่โมง',label='neutral',approved='1',language_or_dialect='Thai'))
        self.assertEqual(response.status_code,302)
        rows=list(csv.DictReader(io.StringIO(self.client.get('/data-review/export-reviewed.csv').get_data(as_text=True).lstrip('\ufeff'))))
        self.assertEqual(rows[0]['language_or_dialect'],'Thai')
        self.assertEqual(rows[0]['sentiment'],'neutral')
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['total'],1)
        self.assertEqual(sentiment['feedback_rows'][0]['analysis_method'],'human_review')
        self.assertFalse(sentiment['feedback_rows'][0]['needs_review'])

    def test_imported_override_is_not_misrepresented_as_a_language_rule(self):
        import csv,io
        self.save(text='Food is not good',comment_id='import-override')
        template=self.client.get('/data-collection/template').get_data(as_text=True).lstrip('\ufeff')
        output=io.StringIO();writer=csv.DictWriter(output,fieldnames=next(csv.reader(io.StringIO(template))))
        writer.writeheader();writer.writerow(dict(platform='facebook',business_name=api.MAIN_BUSINESS,source_type='comment',comment_id='import-override',post_id='post-100',post_url='https://www.facebook.com/testcafe/posts/100',comment_text='Food is not good',comment_published_at=self.day,sentiment='neutral'))
        self.client.post('/data-collection',data={'action':'import_file','data_file':(io.BytesIO(output.getvalue().encode()),'override.csv')},content_type='multipart/form-data')
        _,sentiment=self.page('/sentiment-analysis')
        row=sentiment['feedback_rows'][0]
        self.assertEqual(row['sentiment'],'neutral')
        self.assertEqual(row['analysis_method'],'saved_label')
        self.assertFalse(row['has_model_prediction'])
        self.assertIsNone(row['confidence'])
        with self.client.session_transaction() as state:token=state['sentiment_action_token']
        self.client.post('/sentiment-analysis/analyze',data=dict(csrf_token=token,kind='comment',refresh='1'))
        _,sentiment=self.page('/sentiment-analysis')
        self.assertEqual(sentiment['summary']['counts']['neutral'],1)

    def test_failed_refresh_restores_previous_saved_labels(self):
        self.save(text='Makanan sedap',comment_id='retry-label')
        _,before=self.page('/sentiment-analysis')
        original=before['feedback_rows'][0]['sentiment']
        with self.client.session_transaction() as state:token=state['sentiment_action_token']
        with patch.object(api,'load_active_model',side_effect=RuntimeError('test-only unavailable model')):
            response=self.client.post('/sentiment-analysis/analyze',data=dict(csrf_token=token,kind='comment',refresh='1'),follow_redirects=True)
        self.assertEqual(response.status_code,200)
        _,after=self.page('/sentiment-analysis')
        self.assertEqual(after['feedback_rows'][0]['sentiment'],original)
        self.assertEqual(after['pending'],0)


if __name__=='__main__':unittest.main()
