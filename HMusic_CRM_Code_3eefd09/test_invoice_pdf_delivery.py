"""Immutable PDF delivery, channel choice, stale preview and scoped download checks."""
import base64
import unittest
from unittest.mock import Mock
import test_family_billing as family_fixtures
import test_billing_documents as document_fixtures
from billing_documents import family_document,save_document,render_family_documents

class PdfDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.f=family_fixtures.FamilyBillingTests();self.f.setUp()
        self.bid=self.f.create(method='Stripe ACH');self.client,self.api=self.f.setup_guest_client()
    def tearDown(self):self.f.tearDown()
    def preview(self):return self.f.guest_link(self.client,self.bid)
    def test_email_only_attaches_exact_preview_without_sms_and_replays_once(self):
        token=self.preview()
        before=self.f.balances()
        preview=self.client.get('/f/'+token+'/invoice.pdf').data
        data=dict(action='send',token=token,sms_body='Please review your invoice.',send_sms='0',send_email='1',attach_pdf='1')
        response=self.client.post(f'/family_payment/{self.bid}/share',data=data)
        self.assertEqual(response.status_code,200,response.text)
        self.api['send_sms_delivery'].assert_not_called()
        self.assertEqual(self.api['send_email_delivery'].call_args.kwargs['attachments'][0][1],preview)
        self.client.post(f'/family_payment/{self.bid}/share',data=data)
        self.api['send_email_delivery'].assert_called_once()
        self.assertEqual(before,self.f.balances())
    def test_course_edit_retains_original_bytes_and_blocks_stale_send(self):
        token=self.preview();original=self.client.get('/f/'+token+'/invoice.pdf').data
        values={'action':'edit_details'}
        for iid in (1,2,3):
            values.update({f'course_{iid}':'Custom piano',f'coverage_{iid}':'Winter semester',f'start_{iid}':'2026-12-07',f'note_{iid}':'Weekly lessons'})
        response=self.client.post(f'/family_payment/{self.bid}/share',data=values)
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.client.get('/f/'+token+'/invoice.pdf').data,original)
        self.assertEqual(self.client.post(f'/family_payment/{self.bid}/share',data=dict(action='send',token=token,sms_body='Hello')).status_code,409)
        self.api['send_sms_delivery'].assert_not_called()
        doc=family_document(self.f.conn.cursor(),self.bid)
        self.assertEqual(doc['lines'][0]['course'],'Custom piano')
        self.assertEqual(self.f.balances(),[-3,-3,-1,8])
    def test_token_pdf_expiry_and_payer_permission_still_apply(self):
        token=self.preview()
        self.assertTrue(self.client.get('/f/'+token+'/invoice.pdf').data.startswith(b'%PDF'))
        self.assertEqual(self.client.get('/f/'+token+'/receipt.pdf').status_code,409)
        with self.client.session_transaction() as session:session.clear()
        self.api['parent_has_student_permission']=lambda *a:False
        self.assertEqual(self.client.get('/f/'+token+'/invoice.pdf').status_code,403)
        self.api['parent_has_student_permission']=lambda *a:True
        self.f.conn.execute('UPDATE family_payment_links SET expires_at=0');self.f.conn.commit()
        self.assertEqual(self.client.get('/f/'+token+'/invoice.pdf').status_code,404)
    def test_creation_and_confirmed_settlement_generate_documents_automatically(self):
        f=family_fixtures.FamilyBillingTests();f.setUp();self.addCleanup(f.tearDown)
        f.setup_guest_client();f.api['render_family_documents']=render_family_documents
        bid=f.create(method='Stripe ACH')
        self.assertEqual(f.conn.execute("SELECT count(*) FROM billing_document_versions WHERE kind='invoice'").fetchone()[0],1)
        f.settle(bid,method='Stripe ACH')
        self.assertEqual(f.conn.execute("SELECT count(*) FROM billing_document_versions WHERE kind='receipt'").fetchone()[0],1)

    def test_no_selected_channel_sends_nothing(self):
        token=self.preview()
        response=self.client.post(f'/family_payment/{self.bid}/share',data=dict(action='send',token=token,sms_body='Hello',send_sms='0'))
        self.assertEqual(response.status_code,400)
        self.api['send_sms_delivery'].assert_not_called();self.api['send_email_delivery'].assert_not_called()
    def test_unchecked_attachment_sends_email_without_pdf(self):
        token=self.preview()
        self.client.post(f'/family_payment/{self.bid}/share',data=dict(action='send',token=token,sms_body='Hello',send_sms='0',send_email='1'))
        self.assertIsNone(self.api['send_email_delivery'].call_args.kwargs['attachments'])

class PdfArchiveTests(unittest.TestCase):
    def setUp(self):self.b=document_fixtures.BillingDocumentsTest();self.b.setUp()
    def tearDown(self):self.b.tearDown()
    def test_duplicate_generation_reuses_bytes_new_details_retain_old_version(self):
        with self.b.connect() as c:
            doc=family_document(c.cursor(),1)
            a,pdf=save_document(c.cursor(),doc)
            self.assertEqual(save_document(c.cursor(),doc),(a,pdf))
            doc['lines'][0]['note']='Updated course note'
            b,_=save_document(c.cursor(),doc)
            self.assertNotEqual(a,b)
            self.assertEqual(base64.b64decode(c.execute('SELECT pdf_base64 FROM billing_document_versions WHERE id=?',(a,)).fetchone()[0]),pdf)
    def test_receipt_appears_only_after_settlement_and_is_idempotent(self):
        with self.b.connect() as c:
            render_family_documents(c.cursor(),1)
            self.assertEqual(c.execute("SELECT count(*) FROM billing_document_versions WHERE kind='receipt'").fetchone()[0],0)
        self.b.paid()
        with self.b.connect() as c:
            render_family_documents(c.cursor(),1);render_family_documents(c.cursor(),1)
            self.assertEqual(c.execute("SELECT count(*) FROM billing_document_versions WHERE kind='receipt'").fetchone()[0],1)
    def test_linked_fee_is_separate_without_changing_payer_total(self):
        with self.b.connect() as c:
            c.execute('CREATE TABLE student_ledger(id INTEGER PRIMARY KEY,entry_type,amount,description,related_invoice_id,created_at)')
            c.execute("INSERT INTO student_ledger VALUES(1,'invoiced_last_min_fee',15,'Cancellation 2026-09-26',240,'2026-09-27')")
            doc=family_document(c.cursor(),1)
            self.assertEqual(sum(x['amount'] for x in doc['lines']),doc['total'])
            self.assertEqual(doc['lines'][1]['lessons'],0)
            self.assertIn('2026-09-26',doc['lines'][1]['note'])
            self.assertEqual(str(doc['lines'][1]['amount']),'10.91')

    def test_owner_history_requires_owner_and_keeps_receipt_payer_scoped(self):
        self.assertEqual(self.b.client.get('/owner/invoice/240/documents').status_code,302)
        with self.b.client.session_transaction() as session:session['owner']=True
        response=self.b.client.get('/owner/invoice/240/documents')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'PDF versions',response.data)
        self.b.paid()
        name,content=self.b.api['payment_receipt_attachment']('test@example.invalid','/parent_invoice/240')
        self.assertIn('I-240-A1',name);self.assertTrue(content.startswith(b'%PDF'))
        with self.assertRaises(ValueError):self.b.api['payment_receipt_attachment']('unknown@example.invalid','/parent_invoice/240')

    def test_parent_cannot_request_archived_owner_version(self):
        self.assertEqual(self.b.client.get('/family_payment/1/invoice.pdf?version=1').status_code,403)

if __name__=='__main__':unittest.main()
