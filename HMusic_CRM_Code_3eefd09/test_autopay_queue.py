import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from flask import Flask
from autopay_queue import candidate, enqueue, ensure_schema, install_autopay_queue, process_one


class AutoPayQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'db'
        self.app = Flask(__name__); self.app.secret_key='test'; self.app.testing=True; self.app.logger.disabled=True
        self.env = dict(app=self.app,sqlite3=SimpleNamespace(connect=self.connect),
            require_owner=lambda: self.owner, ensure_guardian_billing_schema=lambda:None,
            ensure_billing_schema=lambda:None,ensure_student_billing_rule=lambda *a:(1,'one_payer',5142),
            parent_has_student_permission=lambda *a:True,sync_invoice_allocations=lambda *a:None,
            configure_stripe=lambda:True,stripe=SimpleNamespace(PaymentMethod=SimpleNamespace(retrieve=Mock(return_value={'type':'us_bank_account','customer':'cus_1'})),
            PaymentIntent=SimpleNamespace(create=Mock(return_value={'id':'pi_1','status':'processing'}))),
            finalize_stripe_invoice_payment=Mock())
        self.owner=True
        with self.connect() as c:
            c.executescript('''CREATE TABLE invoices(id INTEGER PRIMARY KEY,student_name,amount,status,charge_lessons,enrollment_id,stripe_payment_intent_id,stripe_checkout_session_id,autopay_status);
                CREATE TABLE invoice_allocations(id INTEGER PRIMARY KEY,invoice_id,parent_id,amount,status,stripe_checkout_session_id,stripe_payment_intent_id,payment_method,lock_token,locked_at,updated_at);
                CREATE TABLE parent_billing_profiles(parent_id,stripe_customer_id,stripe_payment_method_id,autopay_enabled,ach_enabled,status);
                CREATE TABLE notification_delivery_queue(id INTEGER PRIMARY KEY,status);
                CREATE TABLE parent_profiles(id,parent_name,email);
                INSERT INTO invoices VALUES(350,'Kimi',1100,'pending_owner_approval',20,144,NULL,NULL,NULL);
                INSERT INTO invoice_allocations(id,invoice_id,parent_id,amount,status) VALUES(1,350,5142,1100,'unpaid');
                INSERT INTO parent_billing_profiles VALUES(5142,'cus_1','pm_1',1,1,'connected');
                INSERT INTO parent_profiles VALUES(5142,'Parent','parent@example.test');''')
            ensure_schema(c.cursor())
            from family_billing import ensure_schema as family_schema
            family_schema(c.cursor())
        install_autopay_queue(self.app,self.env);self.client=self.app.test_client()
    def connect(self,*a): return sqlite3.connect(self.path)
    def rows(self,sql):
        with self.connect() as c:return c.execute(sql).fetchall()
    def queue(self):
        with self.connect() as c:enqueue(c.cursor(),candidate(c.cursor(),350,self.env),'owner')
    def test_review_never_charges_and_owner_required(self):
        self.owner=False;self.assertEqual(self.client.get('/owner/invoice/350/autopay').status_code,302)
        self.owner=True;self.assertEqual(self.client.get('/owner/invoice/350/autopay').status_code,200)
        self.assertEqual(self.rows('SELECT status FROM invoices'),[('pending_owner_approval',)])
        self.env['stripe'].PaymentIntent.create.assert_not_called()
    def test_confirmation_requires_matching_review_and_is_single_use(self):
        url='/owner/invoice/350/autopay'
        self.assertEqual(self.client.post(url,data={'review_token':'forged'}).status_code,409)
        self.client.get(url)
        with self.client.session_transaction() as s:token=s['autopay_review_350']['token']
        self.assertEqual(self.client.post(url,data={'review_token':token}).status_code,302)
        self.client.post(url,data={'review_token':token})
        self.assertEqual(self.rows('SELECT status,amount_cents FROM invoice_autopay_queue'),[('queued',110000)])
        self.assertEqual(self.rows('SELECT status,lock_token FROM invoice_allocations'),[('processing','autopay:350')])
        self.env['stripe'].PaymentIntent.create.assert_not_called()
    def test_changed_review_rejected(self):
        url='/owner/invoice/350/autopay';self.client.get(url)
        with self.client.session_transaction() as s:token=s['autopay_review_350']['token']
        with self.connect() as c:c.execute('UPDATE invoices SET charge_lessons=10')
        self.assertEqual(self.client.post(url,data={'review_token':token}).status_code,409)
        self.assertEqual(self.rows('SELECT * FROM invoice_autopay_queue'),[])
    def test_worker_uses_fixed_idempotency_and_never_grants_before_settlement(self):
        self.queue();self.assertTrue(process_one(self.env));self.assertFalse(process_one(self.env))
        create=self.env['stripe'].PaymentIntent.create;create.assert_called_once()
        self.assertEqual(create.call_args.kwargs['amount'],110000)
        self.assertEqual(create.call_args.kwargs['idempotency_key'],'hmusic-invoice-autopay-350-v1')
        self.assertEqual(create.call_args.kwargs['metadata']['allocation_id'],'1')
        self.env['finalize_stripe_invoice_payment'].assert_not_called()
        self.assertEqual(self.rows('SELECT status,payment_intent_id FROM invoice_autopay_queue'),[('processing','pi_1')])
    def test_success_uses_existing_idempotent_credit_finalizer(self):
        self.queue();self.env['stripe'].PaymentIntent.create.return_value={'id':'pi_1','status':'succeeded'}
        process_one(self.env)
        self.env['finalize_stripe_invoice_payment'].assert_called_once_with(350,payment_intent_id='pi_1',source='owner_autopay',allocation_id=1,parent_id=5142)
    def test_revoked_authorization_or_changed_lessons_never_charged(self):
        self.queue()
        with self.connect() as c:c.execute('UPDATE parent_billing_profiles SET autopay_enabled=0')
        process_one(self.env);self.env['stripe'].PaymentIntent.create.assert_not_called()
        self.assertEqual(self.rows('SELECT status FROM invoice_autopay_queue'),[('needs_review',)])
    def test_ambiguous_provider_error_does_not_release_or_retry(self):
        self.queue();self.env['stripe'].PaymentIntent.create.side_effect=TimeoutError('uncertain')
        process_one(self.env);process_one(self.env)
        self.env['stripe'].PaymentIntent.create.assert_called_once()
        self.assertEqual(self.rows('SELECT status FROM invoice_allocations'),[('processing',)])
    def test_active_checkout_and_split_payer_blocked(self):
        with self.connect() as c:
            c.execute("UPDATE invoice_allocations SET stripe_checkout_session_id='cs_1'")
            with self.assertRaises(ValueError):candidate(c.cursor(),350,self.env)
            c.execute('UPDATE invoice_allocations SET stripe_checkout_session_id=NULL')
            self.env['ensure_student_billing_rule']=lambda *a:(1,'split',5142)
            with self.assertRaises(ValueError):candidate(c.cursor(),350,self.env)
    def test_interrupted_submission_is_held_for_review_not_retried(self):
        self.queue()
        with self.connect() as c:c.execute("UPDATE invoice_autopay_queue SET status='submitting',updated_at='2020-01-01T00:00:00+00:00'")
        self.assertFalse(process_one(self.env))
        self.env['stripe'].PaymentIntent.create.assert_not_called()
        self.assertEqual(self.rows('SELECT status FROM invoice_autopay_queue'),[('needs_review',)])

    def test_changed_invoice_between_validation_and_reservation_is_rejected(self):
        with self.connect() as c:
            item=candidate(c.cursor(),350,self.env)
            c.execute('UPDATE invoices SET charge_lessons=10')
            with self.assertRaises(ValueError):enqueue(c.cursor(),item,'owner')
        self.assertEqual(self.rows('SELECT * FROM invoice_autopay_queue'),[])

    def test_invoice_edit_cannot_change_reserved_payment(self):
        import ast
        from flask import request, redirect
        self.queue()
        node=next(n for n in ast.parse(Path('app.py').read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='edit_invoice')
        node.decorator_list=[]
        scope=dict(request=request,redirect=redirect,require_owner=lambda:True,
                   ensure_v321_schema=lambda:None,sqlite3=self.env['sqlite3'])
        exec(compile(ast.Module(body=[node],type_ignores=[]),'app.py','exec'),scope)
        with self.app.test_request_context('/edit_invoice/350',method='POST',data={'amount':'1'}):
            response=scope['edit_invoice'](350)
        self.assertEqual(response[1],409)
        self.assertEqual(self.rows('SELECT amount,charge_lessons FROM invoices'),[(1100,20)])

    def test_legacy_cleanup_cannot_reopen_bank_or_autopay_reservations(self):
        import ast
        source=ast.parse(Path('app.py').read_text())
        helper=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=='ensure_postgres_guardian_billing_schema')
        statements=[n.value for n in ast.walk(helper) if isinstance(n,ast.Constant) and isinstance(n.value,str)
                    and "INTERVAL '15 minutes'" in n.value and 'stripe_checkout_session_id IS NULL' in n.value]
        self.assertEqual(len(statements),2)
        db=sqlite3.connect(':memory:');self.addCleanup(db.close)
        db.executescript("""CREATE TABLE invoice_allocations(invoice_id,status,payment_method,lock_token,locked_at,stripe_checkout_session_id,stripe_payment_intent_id,updated_at);
            INSERT INTO invoice_allocations VALUES(1,'processing','Stripe ACH',NULL,'2020-01-01',NULL,'pi_bank',NULL);
            INSERT INTO invoice_allocations VALUES(2,'processing','Stripe ACH','autopay:2','2020-01-01',NULL,NULL,NULL);
            INSERT INTO invoice_allocations VALUES(3,'processing',NULL,'checkout-temp','2020-01-01',NULL,NULL,NULL);""")
        for sql in statements:
            sql=sql.replace("CAST(locked_at AS TIMESTAMP) < CURRENT_TIMESTAMP - INTERVAL '15 minutes'", "locked_at < '2030-01-01'")
            result=db.execute(sql,('now',) if '?' in sql else ())
            if sql.strip().startswith('SELECT'):self.assertEqual(result.fetchall(),[(3,)])
        self.assertEqual(db.execute('SELECT status FROM invoice_allocations ORDER BY invoice_id').fetchall(),[('processing',),('processing',),('unpaid',)])

    def test_repair_reopened_bank_reservation_never_recharges_or_marks_paid(self):
        from autopay_queue import restore_processing_reservations
        self.queue();process_one(self.env)
        with self.connect() as c:
            c.execute("UPDATE invoices SET status='unpaid'")
            c.execute("UPDATE invoice_allocations SET status='unpaid',payment_method=NULL,lock_token=NULL")
            restore_processing_reservations(c.cursor())
        self.assertEqual(self.rows('SELECT status FROM invoices'),[('stripe_processing',)])
        self.assertEqual(self.rows('SELECT status,payment_method,lock_token FROM invoice_allocations'),[('processing','Stripe ACH','autopay:350')])
        self.assertFalse(process_one(self.env));self.env['stripe'].PaymentIntent.create.assert_called_once()
        self.env['finalize_stripe_invoice_payment'].assert_not_called()

    def test_wrong_bank_customer_does_not_charge(self):
        self.queue();self.env['stripe'].PaymentMethod.retrieve.return_value={'type':'us_bank_account','customer':'cus_other'}
        process_one(self.env);self.env['stripe'].PaymentIntent.create.assert_not_called()

if __name__=='__main__':unittest.main()
