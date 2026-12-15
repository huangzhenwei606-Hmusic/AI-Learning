"""Durable receipt outbox for settled owner-approved AutoPay invoices only."""
from datetime import datetime, timezone
from html import escape
import json


def ensure_schema(cur):
    cur.execute('''CREATE TABLE IF NOT EXISTS autopay_receipt_deliveries (
        invoice_id INTEGER PRIMARY KEY, queue_id INTEGER UNIQUE,
        status TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
    )''')


def process_receipts(env):
    """Reconcile committed settlement to one email; never collect or alter credits."""
    env['ensure_v33_schema']()
    conn = env['sqlite3'].connect('hmusic.db')
    try:
        cur = conn.cursor()
        ensure_schema(cur)
        conn.commit()
        cur.execute('''SELECT q.invoice_id,q.parent_id,q.allocation_id,q.amount_cents,
            q.approved_invoice,i.student_name,p.email,p.active,a.paid_at
            FROM invoice_autopay_queue q JOIN invoices i ON i.id=q.invoice_id
            JOIN invoice_allocations a ON a.id=q.allocation_id AND a.invoice_id=i.id AND a.parent_id=q.parent_id
            JOIN parent_profiles p ON p.id=q.parent_id
            LEFT JOIN autopay_receipt_deliveries r ON r.invoice_id=q.invoice_id
            WHERE r.invoice_id IS NULL AND i.status='paid' AND a.status='paid'
            AND q.payment_intent_id IS NOT NULL
            AND q.payment_intent_id=i.stripe_payment_intent_id
            AND q.payment_intent_id=a.stripe_payment_intent_id
            ORDER BY q.invoice_id LIMIT 25''')
        settled = cur.fetchall()
        conn.commit()
        for iid, parent, aid, amount, snapshot, student, address, active, paid_at in settled:
            now = datetime.now(timezone.utc).isoformat()
            cur.execute('''INSERT INTO autopay_receipt_deliveries(invoice_id,status,created_at)
                VALUES (?,'preparing',?) ON CONFLICT(invoice_id) DO NOTHING''', (iid,now))
            if cur.rowcount != 1:
                conn.rollback()
                continue
            valid = (active != 0 and env['hmusic_is_real_email'](address)
                     and env['parent_has_student_permission'](parent,student,'view_billing')
                     and not env['hmusic_is_email_suppressed'](cur,address))
            if not valid:
                cur.execute("UPDATE autopay_receipt_deliveries SET status='blocked',detail='Verify payer email and billing access before sending.' WHERE invoice_id=?", (iid,))
                conn.commit()
                env['app'].logger.error('AutoPay receipt blocked for invoice %s: verify payer contact/access',iid)
                continue
            lessons = json.loads(snapshot)[1]
            lessons_label = f'{float(lessons):g}'
            body = (f'Thank you. Your H-Music AutoPay payment was successful.\n\n'
                    f'Student: {student}\nInvoice: #{iid}\nAmount paid: ${amount/100:,.2f}\n'
                    f'Package: {lessons_label} lessons\n')
            body += f'Payment method: AutoPay bank debit (ACH)\nPayment confirmed: {paid_at or "Confirmed"}\n\nYour PDF receipt is attached. You can also download it from your invoice in the H-Music Parent App.\n\nThank you,\nH-Music'
            cur.execute('''INSERT INTO notification_delivery_queue
                (user_role,user_key,channel,destination,title,body,link_url,related_type,related_id,status,created_at)
                VALUES ('parent',?,'email',?,?,?,?, 'payment_confirmation_share',?,'pending',?)''',
                (str(parent),address.strip().lower(),f'AutoPay receipt | Invoice #{iid}',body,
                 f'/parent_invoice/{iid}',aid,now))
            qid = cur.lastrowid
            cur.execute("UPDATE autopay_receipt_deliveries SET queue_id=?,status='queued' WHERE invoice_id=?", (qid,iid))
            conn.commit()
        cur.execute('''SELECT d.queue_id FROM autopay_receipt_deliveries d
            JOIN notification_delivery_queue n ON n.id=d.queue_id
            JOIN invoice_autopay_queue q ON q.invoice_id=d.invoice_id
            JOIN invoices i ON i.id=d.invoice_id
            JOIN invoice_allocations a ON a.id=q.allocation_id AND a.invoice_id=i.id AND a.parent_id=q.parent_id
            WHERE n.status='pending' AND i.status='paid' AND a.status='paid'
            AND q.payment_intent_id=i.stripe_payment_intent_id
            AND q.payment_intent_id=a.stripe_payment_intent_id ORDER BY d.invoice_id LIMIT 25''')
        pending = [row[0] for row in cur.fetchall()]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    for qid in pending:
        # Existing sender atomically claims the queue row, verifies payer access,
        # builds the PDF attachment, and records sent/failed/unconfirmed states.
        env['send_queued_email_now'](qid)
    return len(pending)


def receipt_status_html(cur, invoice_id):
    ensure_schema(cur)
    cur.execute('''SELECT d.status,n.status FROM autopay_receipt_deliveries d
        LEFT JOIN notification_delivery_queue n ON n.id=d.queue_id WHERE d.invoice_id=?''', (invoice_id,))
    row = cur.fetchone()
    if not row:
        return '<p>PDF receipt email is sent automatically after payment succeeds.</p>'
    state = row[1] or row[0]
    labels = {'pending':'PDF receipt email queued', 'queued':'PDF receipt email queued',
              'sending':'Receipt email sending — do not resend',
              'sent':'PDF receipt email accepted by mail server (inbox delivery not confirmed)',
              'failed':'Receipt email failed — review delivery history before resending',
              'unconfirmed':'Receipt email result unknown — check delivery before resending',
              'blocked':'Receipt email blocked — verify payer email and billing access',
              'preparing':'Preparing PDF receipt email'}
    return '<p>'+escape(labels.get(state,state))+'</p>'
