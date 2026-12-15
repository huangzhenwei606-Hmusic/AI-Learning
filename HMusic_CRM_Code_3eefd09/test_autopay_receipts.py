"""Real paid ledger, receipt PDF and email-claim pipeline; SMTP is always mocked."""
import ast
import base64
import re
import zlib
from datetime import datetime
import json
from pathlib import Path
import smtplib
import unittest
from unittest.mock import Mock
from autopay_queue import ensure_schema as queue_schema
from autopay_receipts import ensure_schema, process_receipts, receipt_status_html
import test_billing_documents as document_fixtures

SOURCE = ast.parse(Path('app.py').read_text())


class AutoPayReceiptTest(unittest.TestCase):
    def setUp(self):
        self.f=document_fixtures.BillingDocumentsTest();self.f.setUp();self.addCleanup(self.f.tearDown)
        self.env=self.f.api
        self.sent=[]
        self.env.update(app=self.f.app,datetime=datetime,smtplib=smtplib,
            ensure_v33_schema=lambda:None,hmusic_is_real_email=lambda x:'@' in (x or ''),
            hmusic_is_email_suppressed=lambda *a:False,hmusic_is_hard_bounce_response=lambda *a:False,
            send_email_delivery=lambda *a,**kw:(self.sent.append((a,kw)) or (True,'SMTP accepted')))
        nodes=[n for n in SOURCE.body if isinstance(n,ast.FunctionDef) and n.name in ('send_queued_email_now','mark_delivery_status')]
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'app.py','exec'),self.env)
        with self.f.connect() as c:
            queue_schema(c.cursor());ensure_schema(c.cursor())
            c.executescript('''ALTER TABLE invoices ADD COLUMN stripe_payment_intent_id;
                ALTER TABLE invoice_allocations ADD COLUMN stripe_payment_intent_id;
                CREATE TABLE notification_delivery_queue(id INTEGER PRIMARY KEY,user_role,user_key,channel,destination,title,body,link_url,related_type,related_id,status,created_at,sent_at,provider_response);
                DELETE FROM invoice_allocations WHERE id=2;
                UPDATE invoices SET status='paid',amount=550,credits_applied=1,stripe_payment_intent_id='pi_' || id;
                UPDATE invoice_allocations SET status='paid',amount=550,payment_method='Stripe ACH',paid_at='2026-12-21',stripe_payment_intent_id='pi_' || invoice_id;''')
            for iid,aid,student in ((240,1,'Mia Chen'),(241,3,'Leo Chen')):
                c.execute('''INSERT INTO invoice_autopay_queue(invoice_id,parent_id,allocation_id,amount_cents,approved_invoice,customer_id,payment_method_id,status,approved_by,approved_at,updated_at,payment_intent_id)
                    VALUES (?,1,?,55000,?,'cus_test','pm_test','processing','owner','2026-12-15','2026-12-21',?)''',
                    (iid,aid,json.dumps([student,10,1]),'pi_'+str(iid)))
    def run_receipts(self):return process_receipts(self.env)
    def rows(self,sql):
        with self.f.connect() as c:return c.execute(sql).fetchall()
    def test_two_children_get_separate_real_pdf_receipts_once(self):
        self.assertEqual(self.run_receipts(),2);self.assertEqual(self.run_receipts(),0)
        self.assertEqual(len(self.sent),2)
        for args,kw in self.sent:
            self.assertEqual(args[0],'test@example.invalid')
            self.assertIn('Amount paid: $550.00',args[2]);self.assertIn('Package: 10 lessons',args[2])
            attachments=kw['attachments'];self.assertEqual(len(attachments),1)
            name,pdf=attachments[0];self.assertTrue(name.endswith('.pdf'));self.assertTrue(pdf.startswith(b'%PDF'))
            text=b' '.join(zlib.decompress(base64.a85decode(stream.strip(),adobe=True))
                           for stream in re.findall(rb'stream\r?\n(.*?)endstream',pdf,re.S))
            self.assertIn(b'550.00',text)
            expected=b'Mia Chen' if '/240' in args[3] else b'Leo Chen'
            self.assertIn(expected,text)
        self.assertNotEqual(self.sent[0][1]['attachments'][0][0],self.sent[1][1]['attachments'][0][0])
        self.assertEqual(self.rows("SELECT status FROM notification_delivery_queue"),[('sent',),('sent',)])
        self.assertEqual(self.rows('SELECT credits_applied FROM invoices'),[(1,),(1,)])
    def test_processing_failed_or_other_invoice_never_sends(self):
        with self.f.connect() as c:c.execute("UPDATE invoices SET status='stripe_processing' WHERE id=240");c.execute("UPDATE invoices SET status='payment_failed' WHERE id=241")
        self.assertEqual(self.run_receipts(),0);self.assertEqual(self.sent,[])
        with self.f.connect() as c:c.execute("UPDATE invoices SET status='paid'");c.execute('DELETE FROM invoice_autopay_queue')
        self.assertEqual(self.run_receipts(),0);self.assertEqual(self.sent,[])
    def test_mismatched_payment_id_never_sends(self):
        with self.f.connect() as c:c.execute("UPDATE invoice_autopay_queue SET payment_intent_id='pi_other'")
        self.assertEqual(self.run_receipts(),0);self.assertEqual(self.sent,[])
    def test_revoked_access_blocks_email_and_is_visible(self):
        self.f.permission=False
        self.assertEqual(self.run_receipts(),0);self.assertEqual(self.sent,[])
        with self.f.connect() as c:self.assertIn('blocked',receipt_status_html(c.cursor(),240))
    def test_failed_smtp_is_not_automatically_retried(self):
        smtp=Mock(return_value=(False,'SMTP failed'));self.env['send_email_delivery']=smtp
        self.run_receipts();self.run_receipts();self.assertEqual(smtp.call_count,2)
        self.assertEqual(self.rows('SELECT status FROM notification_delivery_queue'),[('failed',),('failed',)])
    def test_uncertain_smtp_result_is_not_automatically_retried(self):
        smtp=Mock(side_effect=TimeoutError('unknown delivery'));self.env['send_email_delivery']=smtp
        self.run_receipts();self.run_receipts();self.assertEqual(smtp.call_count,2)
        self.assertEqual(self.rows('SELECT status FROM notification_delivery_queue'),[('unconfirmed',),('unconfirmed',)])
    def test_crash_after_outbox_commit_recovers_pending_only(self):
        real=self.env['send_queued_email_now'];self.env['send_queued_email_now']=Mock(side_effect=RuntimeError('worker crash'))
        with self.assertRaises(RuntimeError):self.run_receipts()
        self.assertEqual(self.rows('SELECT status FROM notification_delivery_queue'),[('pending',),('pending',)])
        self.env['send_queued_email_now']=real;self.assertEqual(self.run_receipts(),2);self.assertEqual(len(self.sent),2)
    def test_missing_pdf_service_never_sends_attachmentless_receipt(self):
        self.env.pop('payment_receipt_attachment')
        self.run_receipts();self.assertEqual(self.sent,[])
        self.assertEqual(self.rows('SELECT status FROM notification_delivery_queue'),[('unconfirmed',),('unconfirmed',)])
    def test_suppressed_email_blocks_without_other_messages(self):
        self.env['hmusic_is_email_suppressed']=lambda *a:True
        self.assertEqual(self.run_receipts(),0);self.assertEqual(self.sent,[])
        self.assertEqual(self.rows('SELECT * FROM notification_delivery_queue'),[])

    def test_pdf_failure_never_sends_attachmentless_receipt(self):
        self.env['payment_receipt_attachment']=Mock(side_effect=ValueError('PDF unavailable'))
        self.run_receipts();self.run_receipts();self.assertEqual(self.sent,[])
        self.assertEqual(self.rows('SELECT status FROM notification_delivery_queue'),[('unconfirmed',),('unconfirmed',)])

if __name__=='__main__':unittest.main()
