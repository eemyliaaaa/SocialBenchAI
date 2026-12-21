"""Import receipts and scoped review transitions use isolated account storage."""
import csv
import io
import unittest
from urllib.parse import urlsplit, parse_qs

import app as api
from test_first_data_journey import JourneyFixture


class ImportReviewFlowTests(JourneyFixture, unittest.TestCase):
    def upload(self, count=2):
        template=self.client.get('/data-collection/template').get_data(as_text=True).lstrip('\ufeff')
        output=io.StringIO(newline='')
        writer=csv.DictWriter(output,fieldnames=next(csv.reader(io.StringIO(template))))
        writer.writeheader()
        for index in range(count):
            writer.writerow(dict(platform='instagram',business_name=api.MAIN_BUSINESS,
                source_type='comment',comment_text=f'Makanan sedap {index}',sentiment='positive',
                comment_id=f'review-{index}',post_id='receipt-post',
                post_url='https://www.instagram.com/p/Receipt/',comment_published_at=self.day))
        response=self.client.post('/data-collection',data=dict(action='import_file',
            data_file=(io.BytesIO(output.getvalue().encode()),'review.csv')),content_type='multipart/form-data')
        self.assertEqual(response.status_code,302)
        self.assertEqual(urlsplit(response.location).fragment,'import-result')
        return response.location, int(parse_qs(urlsplit(response.location).query)['import_run'][0])

    def test_receipt_counts_duplicate_matches_and_deleted_records(self):
        location,run=self.upload()
        response,context=self.page(location)
        receipt=context['import_result']
        self.assertEqual((receipt['successful_records'],receipt['supplied'],receipt['retained']),(2,2,2))
        self.assertIn(b'Review sentiment',response.data)
        location,run=self.upload()
        _,context=self.page(location)
        self.assertEqual((context['import_result']['successful_records'],context['import_result']['duplicate_records']),(0,2))
        with api.app.app_context():
            db=api.get_db()
            db.execute('DELETE FROM social_media_data')
            db.commit()
        _,context=self.page(location)
        self.assertEqual(context['import_result']['retained'],0)
        self.assertEqual(context['import_result']['duplicate_records'],2)

    def test_save_next_scopes_queue_and_requires_explicit_export_approval(self):
        _,run=self.upload()
        url=f'/data-review?tab=sentiment&state=imported&import_run={run}'
        _,context=self.page(url)
        self.assertEqual(context['review_queue_counts']['imported'],2)
        row=context['review_rows'][0]
        response=self.client.post(url,data=dict(csrf_token=context['review_token'],record_id=row['id'],
            action='review',source_text=row['comment_text'],label='negative',queue_continue='1'))
        self.assertEqual(response.status_code,302)
        response,context=self.page(response.location)
        self.assertEqual(context['review_queue_counts']['imported'],1)
        self.assertNotEqual(context['review_rows'][0]['id'],row['id'])
        self.assertEqual(context['review_focus_id'],context['review_rows'][0]['id'])
        self.assertIn(b'<details open>',response.data)
        with api.app.app_context():
            review=api.get_db().execute('SELECT approved FROM sentiment_reviews WHERE record_id=?',(row['id'],)).fetchone()
            self.assertEqual(review['approved'],0)

    def test_receipts_enforce_owner_group_and_upload_scope(self):
        location,run=self.upload(1)
        self.assertEqual(self.client.get(f'/competitor-benchmarking?import_run={run}').status_code,404)
        self.assertEqual(self.client.get('/data-review?import_run=oops').status_code,400)
        self.save(text='Other feedback',external_id='outside-receipt')
        with api.app.app_context():
            outside=api.get_db().execute('SELECT MAX(id) FROM social_media_data').fetchone()[0]
        _,context=self.page(f'/data-review?tab=quality&state=all&import_run={run}')
        self.assertEqual(len(context['review_rows']),1)
        response=self.client.post(f'/data-review?import_run={run}',data=dict(csrf_token=context['review_token'],
            record_id=outside,action='quality',decision='exclude'))
        self.assertEqual(response.status_code,404)
        other=api.app.test_client()
        other.post('/register',data=dict(name='Other user',email='other@example.test',password='JourneyTest123!',terms='on'))
        with api.app.app_context():
            db=api.get_db()
            other_id=db.execute('SELECT id FROM users WHERE email=?',('other@example.test',)).fetchone()[0]
            db.execute('UPDATE collection_runs SET user_id=? WHERE id=?',(other_id,run))
            db.commit()
        self.assertEqual(self.client.get(location).status_code,404)
        self.assertEqual(self.client.get(f'/data-review?import_run={run}').status_code,404)

    def test_queue_categories_overlap_and_omit_reviewed_or_excluded_comments(self):
        from workspace_improvements import quality_flags
        def row(text,**values):
            result=dict(platform='facebook',business='Test',record_type='comment',comment_text=text,
                published_at=self.day,excluded=0,sentiment='positive',model_label='positive',model_confidence=.9)
            result.update(values)
            return result
        rows=quality_flags([
            row('Food good',model_confidence=.3),
            row('Food good but service bad'),
            row('sedak sokmo'),
            row('อาหาร',sentiment=None,model_label=None),
            row('Food good',analysis_method='saved_label'),
            row('Food good',analysis_method='saved_label',active=1,reviewed_text='Food good'),
            row('Food good',analysis_method='saved_label',excluded=1),
        ])
        self.assertIn('uncertain',rows[0]['queue_tags'])
        self.assertIn('mixed',rows[1]['queue_tags'])
        self.assertIn('language',rows[2]['queue_tags'])
        self.assertTrue({'language','pending'}.issubset(rows[3]['queue_tags']))
        self.assertIn('imported',rows[4]['queue_tags'])
        self.assertEqual(rows[5]['queue_tags'],[])
        self.assertEqual(rows[6]['queue_tags'],[])

    def test_invalid_upload_has_failed_receipt_without_next_step_claims(self):
        response=self.client.post('/data-collection',data=dict(action='import_file',
            data_file=(io.BytesIO(b'wrong\nvalue\n'),'invalid.csv')),content_type='multipart/form-data')
        response,context=self.page(response.location)
        self.assertEqual(context['import_result']['status'],'failed')
        self.assertEqual(context['import_result']['retained'],0)
        self.assertIn(b'Choose another CSV',response.data)


if __name__=='__main__':unittest.main()
