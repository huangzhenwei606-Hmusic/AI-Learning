"""Owner-approved, invoice-scoped ACH queue. No email or SMS is sent here."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape
import hashlib
import json
import os
import secrets
import threading
from flask import request, session, redirect


def cents(value):
    n = Decimal(str(value))
    if not n.is_finite() or n <= 0:
        raise ValueError('Invoice amount must be positive.')
    return int((n * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def ensure_schema(cur):
    cur.execute('''CREATE TABLE IF NOT EXISTS invoice_autopay_queue (
        invoice_id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL,
        allocation_id INTEGER NOT NULL, amount_cents INTEGER NOT NULL, approved_invoice TEXT NOT NULL,
        customer_id TEXT NOT NULL, payment_method_id TEXT NOT NULL,
        status TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at TEXT NOT NULL,
        payment_intent_id TEXT, result TEXT, updated_at TEXT NOT NULL
    )''')


def restore_processing_reservations(cur):
    """Repair only reservations reopened by legacy cleanup; never submit a debit."""
    cur.execute("""UPDATE invoice_allocations SET status='processing',payment_method='Stripe ACH',
        lock_token='autopay:' || invoice_id
        WHERE status='unpaid' AND EXISTS (
            SELECT 1 FROM invoice_autopay_queue q JOIN invoices i ON i.id=q.invoice_id
            WHERE q.allocation_id=invoice_allocations.id AND q.invoice_id=invoice_allocations.invoice_id
            AND q.parent_id=invoice_allocations.parent_id AND q.status='processing'
            AND q.payment_intent_id IS NOT NULL AND q.payment_intent_id=invoice_allocations.stripe_payment_intent_id
            AND q.payment_intent_id=i.stripe_payment_intent_id AND i.status='unpaid'
            AND i.autopay_status='processing')""")
    cur.execute("""UPDATE invoices SET status='stripe_processing'
        WHERE status='unpaid' AND autopay_status='processing' AND EXISTS (
            SELECT 1 FROM invoice_autopay_queue q JOIN invoice_allocations a ON a.id=q.allocation_id
            WHERE q.invoice_id=invoices.id AND q.status='processing' AND a.status='processing'
            AND a.invoice_id=invoices.id AND a.parent_id=q.parent_id
            AND q.payment_intent_id=invoices.stripe_payment_intent_id
            AND q.payment_intent_id=a.stripe_payment_intent_id)""")


def queue_labels(connect):
    conn = connect('hmusic.db')
    try:
        ensure_schema(conn.cursor())
        conn.commit()
        cur = conn.cursor()
        cur.execute("SELECT invoice_id,status FROM invoice_autopay_queue WHERE status IN ('queued','submitting','needs_review')")
        labels = {'queued':'AutoPay queued', 'submitting':'AutoPay submitting', 'needs_review':'AutoPay needs review'}
        return {iid:labels[state] for iid,state in cur.fetchall()}
    finally:
        conn.close()


def candidate(cur, invoice_id, env):
    cur.execute('''SELECT student_name,amount,status,charge_lessons,enrollment_id,
        stripe_payment_intent_id,stripe_checkout_session_id FROM invoices WHERE id=?''', (invoice_id,))
    inv = cur.fetchone()
    if not inv or inv[2] not in ('pending_owner_approval', 'unpaid'):
        raise ValueError('Only an unpaid, unprocessed invoice can enter AutoPay.')
    if inv[5] or inv[6]:
        raise ValueError('This invoice already has an online payment. Review it first.')
    cur.execute('SELECT status FROM invoice_autopay_queue WHERE invoice_id=?', (invoice_id,))
    if cur.fetchone():
        raise ValueError('This invoice already has an AutoPay request. Do not charge again.')
    cur.execute('''SELECT 1 FROM family_payment_items fi JOIN family_payments fp
        ON fp.id=fi.family_payment_id WHERE fi.invoice_id=? AND fp.status NOT IN ('cancelled')''', (invoice_id,))
    if cur.fetchone():
        raise ValueError('This invoice belongs to a combined family payment. Review that payment first.')
    rule = env['ensure_student_billing_rule'](cur, inv[0])
    if not rule or rule[1] != 'one_payer' or not rule[2]:
        raise ValueError('AutoPay here requires one assigned billing guardian. Review split billing separately.')
    parent = rule[2]
    if not env['parent_has_student_permission'](parent, inv[0], 'pay'):
        raise ValueError('The billing guardian does not have payment permission.')
    cur.execute('''SELECT stripe_customer_id,stripe_payment_method_id,autopay_enabled,
        ach_enabled,status FROM parent_billing_profiles WHERE parent_id=?''', (parent,))
    billing = cur.fetchone()
    if not billing or not billing[0] or not billing[1] or billing[2:4] != (1, 1) or billing[4] != 'connected':
        raise ValueError('The guardian must connect bank AutoPay before charging.')
    env['sync_invoice_allocations'](cur, invoice_id, inv[0], inv[1], inv[2])
    cur.execute('''SELECT id,parent_id,amount,status,stripe_checkout_session_id,
        stripe_payment_intent_id FROM invoice_allocations WHERE invoice_id=?''', (invoice_id,))
    allocations = cur.fetchall()
    if len(allocations) != 1 or allocations[0][1] != parent or cents(allocations[0][2]) != cents(inv[1]):
        raise ValueError('Invoice and assigned guardian amounts differ. Review billing first.')
    allocation = allocations[0]
    if allocation[3] != 'unpaid' or allocation[4] or allocation[5]:
        raise ValueError('A payment is already open or processing. Review it first.')
    cur.execute('SELECT parent_name,email FROM parent_profiles WHERE id=?', (parent,))
    profile = cur.fetchone()
    return dict(invoice_id=invoice_id, student=inv[0], lessons=inv[3], amount_cents=cents(inv[1]),
        enrollment_id=inv[4], parent_id=parent, parent_name=profile[0], email=profile[1],
        allocation_id=allocation[0], customer_id=billing[0], payment_method_id=billing[1])


def fingerprint(item):
    return hashlib.sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()


def enqueue(cur, item, actor):
    now = datetime.now(timezone.utc).isoformat()
    cur.execute('''UPDATE invoices SET status='stripe_processing',autopay_status='autopay_queued'
        WHERE id=? AND status IN ('pending_owner_approval','unpaid')
        AND stripe_payment_intent_id IS NULL AND stripe_checkout_session_id IS NULL
        AND amount=? AND charge_lessons=? AND student_name=? AND enrollment_id=?''',
        (item['invoice_id'],item['amount_cents']/100,item['lessons'],item['student'],item['enrollment_id']))
    if cur.rowcount != 1:
        raise ValueError('Invoice changed. Review it again.')
    cur.execute('''UPDATE invoice_allocations SET status='processing',payment_method='Stripe ACH',
        lock_token=?,locked_at=?,updated_at=? WHERE id=? AND status='unpaid'
        AND stripe_checkout_session_id IS NULL AND stripe_payment_intent_id IS NULL''',
        ('autopay:'+str(item['invoice_id']), now, now, item['allocation_id']))
    if cur.rowcount != 1:
        raise ValueError('Payment is already reserved. Review it again.')
    cur.execute('''INSERT INTO invoice_autopay_queue
        (invoice_id,parent_id,allocation_id,amount_cents,approved_invoice,customer_id,payment_method_id,
        status,approved_by,approved_at,updated_at) VALUES (?,?,?,?,?,?,?,'queued',?,?,?)''',
        (item['invoice_id'], item['parent_id'], item['allocation_id'], item['amount_cents'], json.dumps([item['student'],item['lessons'],item['enrollment_id']],default=str),
         item['customer_id'], item['payment_method_id'], str(actor), now, now))


def process_one(env):
    conn = env['sqlite3'].connect('hmusic.db')
    try:
        cur = conn.cursor()
        ensure_schema(cur)
        restore_processing_reservations(cur)
        # A worker crash is ambiguous: never retry a potentially submitted debit.
        cur.execute("UPDATE invoice_autopay_queue SET status='needs_review',result='Submission interrupted; reconcile Stripe before retrying.' WHERE status='submitting' AND updated_at<?",
                    ((datetime.now(timezone.utc)-timedelta(minutes=15)).isoformat(),))
        conn.commit()
        cur.execute("SELECT invoice_id FROM invoice_autopay_queue WHERE status='queued' ORDER BY approved_at,invoice_id LIMIT 1")
        row = cur.fetchone()
        if not row:
            return False
        iid = row[0]
        # One worker wins; a crash after this claim stays reserved for reconciliation.
        cur.execute("UPDATE invoice_autopay_queue SET status='submitting',updated_at=? WHERE invoice_id=? AND status='queued'",
                    (datetime.now(timezone.utc).isoformat(), iid))
        if cur.rowcount != 1:
            conn.rollback()
            return True
        conn.commit()
        cur.execute('''SELECT parent_id,allocation_id,amount_cents,customer_id,payment_method_id,approved_invoice
            FROM invoice_autopay_queue WHERE invoice_id=?''', (iid,))
        parent, aid, amount, customer, method, approved = cur.fetchone()
        try:
            cur.execute('''SELECT i.amount,i.status,i.autopay_status,a.status,a.lock_token,
                b.autopay_enabled,b.ach_enabled,b.status,b.stripe_customer_id,b.stripe_payment_method_id,
                i.student_name,i.charge_lessons,i.enrollment_id FROM invoices i JOIN invoice_allocations a ON a.invoice_id=i.id
                JOIN parent_billing_profiles b ON b.parent_id=a.parent_id WHERE i.id=? AND a.id=? AND a.parent_id=?''', (iid, aid, parent))
            state = cur.fetchone()
            if (not state or cents(state[0]) != amount or state[1:5] != ('stripe_processing','autopay_queued','processing','autopay:'+str(iid))
                or state[5:10] != (1,1,'connected',customer,method)
                or json.dumps(list(state[10:13]),default=str) != approved
                or not env['parent_has_student_permission'](parent, state[10], 'pay')):
                raise ValueError('Invoice or bank authorization changed after approval. Review required.')
            rule = env['ensure_student_billing_rule'](cur, state[10])
            if not rule or rule[1] != 'one_payer' or rule[2] != parent:
                raise ValueError('Billing guardian changed after approval.')
            if not env['configure_stripe']():
                raise ValueError('Stripe is not configured.')
            pm = env['stripe'].PaymentMethod.retrieve(method)
            if pm.get('type') != 'us_bank_account' or pm.get('customer') != customer:
                raise ValueError('Saved payment method is not this guardian\'s bank account.')
            # A fixed key per invoice prevents duplicate Stripe collection on repeated requests.
            intent = env['stripe'].PaymentIntent.create(amount=amount,currency='usd',customer=customer,
                payment_method=method,payment_method_types=['us_bank_account'],confirm=True,off_session=True,
                idempotency_key=f'hmusic-invoice-autopay-{iid}-v1',
                description=f'H-Music tuition invoice #{iid}',
                metadata={'invoice_id':str(iid),'parent_id':str(parent),'allocation_id':str(aid),'source':'owner_autopay'})
            pid, status = intent.get('id'), intent.get('status')
            if not pid:
                raise ValueError('Stripe response needs reconciliation. Do not retry the charge.')
            cur.execute('''UPDATE invoices SET stripe_payment_intent_id=?,autopay_status=? WHERE id=? AND status!='paid' ''', (pid,status,iid))
            cur.execute('UPDATE invoice_allocations SET stripe_payment_intent_id=? WHERE id=?', (pid,aid))
            cur.execute('''UPDATE invoice_autopay_queue SET status=?,payment_intent_id=?,result=?,updated_at=? WHERE invoice_id=?''',
                        ('processing' if status in ('processing','succeeded') else 'needs_review',pid,status,datetime.now(timezone.utc).isoformat(),iid))
            conn.commit()
            if status == 'succeeded':
                env['finalize_stripe_invoice_payment'](iid,payment_intent_id=pid,source='owner_autopay',allocation_id=aid,parent_id=parent)
        except Exception:
            conn.rollback()
            env['app'].logger.exception('AutoPay invoice %s needs reconciliation; no automatic retry', iid)
            cur.execute("UPDATE invoice_autopay_queue SET status='needs_review',result='Review Stripe before retrying; no automatic retry.',updated_at=? WHERE invoice_id=?",
                        (datetime.now(timezone.utc).isoformat(),iid))
            cur.execute("UPDATE invoices SET autopay_status='autopay_needs_review' WHERE id=? AND status!='paid'", (iid,))
            conn.commit()
        return True
    finally:
        conn.close()


def install_autopay_queue(app, env):
    start_lock = threading.Lock()
    worker_pid = [None]

    def initialize():
        env['ensure_guardian_billing_schema']()
        env['ensure_billing_schema']()
        from family_billing import ensure_schema as family_schema
        from autopay_receipts import ensure_schema as receipt_schema
        conn = env['sqlite3'].connect('hmusic.db')
        try:
            ensure_schema(conn.cursor())
            restore_processing_reservations(conn.cursor())
            receipt_schema(conn.cursor())
            family_schema(conn.cursor())
            conn.commit()
        finally:
            conn.close()

    def worker():
        while True:
            try:
                from autopay_receipts import process_receipts
                process_receipts(env)
            except Exception:
                app.logger.exception('AutoPay receipt check failed')
            try:
                if process_one(env):
                    continue
            except Exception:
                app.logger.exception('AutoPay queue check failed')
            threading.Event().wait(30)

    @app.before_request
    def start_autopay_worker():
        # Start after gunicorn forks, never in its preload master or during tests.
        if app.testing or os.environ.get('RENDER') != 'true' or request.path.startswith(('/healthz','/static/')):
            return
        if worker_pid[0] != os.getpid():
            with start_lock:
                if worker_pid[0] != os.getpid():
                    initialize()
                    threading.Thread(target=worker, name='approved-autopay', daemon=True).start()
                    worker_pid[0] = os.getpid()

    @app.route('/owner/invoice/<int:invoice_id>/autopay', methods=['GET','POST'])
    def owner_invoice_autopay(invoice_id):
        if not env['require_owner']():
            return redirect('/owner_login')
        initialize()
        conn = env['sqlite3'].connect('hmusic.db')
        try:
            cur = conn.cursor()
            cur.execute('''SELECT q.status,q.amount_cents,i.student_name,i.status,q.result
                FROM invoice_autopay_queue q JOIN invoices i ON i.id=q.invoice_id WHERE q.invoice_id=?''', (invoice_id,))
            queued = cur.fetchone()
            if queued:
                from autopay_receipts import receipt_status_html
                receipt_html = receipt_status_html(cur,invoice_id)
                conn.commit()
                label = 'Paid' if queued[3] == 'paid' else 'Payment failed — review bank payment' if queued[3] in ('payment_failed','failed') else {'queued':'Queued for automatic bank debit','submitting':'Submitting — do not charge again','processing':'Bank payment processing','needs_review':'Needs review — check Stripe before retrying'}.get(queued[0],queued[0])
                return page(f'AutoPay invoice #{invoice_id}', f'<h2>{escape(label)}</h2><p>{escape(queued[2])} · ${queued[1]/100:,.2f}</p><p>Lesson credits are added only after payment succeeds.</p>{receipt_html}')
            cur.execute('BEGIN IMMEDIATE')
            item = candidate(cur, invoice_id, env)
            if request.method == 'POST':
                review = session.get('autopay_review_'+str(invoice_id), {})
                if not review or not secrets.compare_digest(request.form.get('review_token',''),review.get('token','')) or review.get('fingerprint') != fingerprint(item):
                    conn.rollback()
                    return page('Review changed', '<p>Invoice or authorization changed. Open the review again.</p>'),409
                enqueue(cur, item, session.get('owner_username') or session.get('user_role'))
                conn.commit()
                session.pop('autopay_review_'+str(invoice_id),None)
                return redirect(f'/owner/invoice/{invoice_id}/autopay')
            token = secrets.token_urlsafe(24)
            session['autopay_review_'+str(invoice_id)] = {'token':token,'fingerprint':fingerprint(item)}
            conn.commit()
            return page(f'Review AutoPay invoice #{invoice_id}', f'''<h2>{escape(item['student'])}</h2>
                <p>Billing guardian: {escape(str(item['parent_name']))} · {escape(str(item['email']))}</p>
                <p>{escape(str(item['lessons']))} lessons · <strong>${item['amount_cents']/100:,.2f}</strong></p>
                <p>Bank AutoPay authorized and connected. Confirming queues an automatic ACH bank debit for this invoice only. Bank processing may take several business days. Credits are added after successful payment. No email or SMS reminder is sent by this action.</p>
                <form method="post"><input type="hidden" name="review_token" value="{token}"><button>Approve &amp; queue AutoPay · ${item['amount_cents']/100:,.2f}</button></form>''')
        except ValueError as exc:
            conn.rollback()
            return page('AutoPay unavailable', '<p>'+escape(str(exc))+'</p>'),409
        finally:
            conn.close()


def page(title, body):
    return f'''<!doctype html><html><head><title>{escape(title)}</title><meta name="viewport" content="width=device-width,initial-scale=1"></head>
    <body style="font:16px system-ui;background:#f5f7fb;color:#162039"><main style="max-width:760px;margin:50px auto;background:white;padding:32px;border-radius:16px"><h1>{escape(title)}</h1>{body}
    <p><a href="/invoices">Back to invoices</a></p></main></body></html>'''
