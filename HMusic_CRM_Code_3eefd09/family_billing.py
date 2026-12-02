"""Family payments keep immutable invoice/allocation/enrollment line items.

A batch is one receipt, never a shared lesson balance. Provider settlement and
all per-course grants commit in one transaction; callbacks are idempotent.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, date
from html import escape
import json
import hashlib
import secrets
import time
from zoneinfo import ZoneInfo
from flask import request, session, redirect, Response
from werkzeug.exceptions import HTTPException


class FamilyPaymentError(ValueError):
    pass


def cents(value):
    amount = Decimal(str(value or 0))
    if not amount.is_finite():
        raise FamilyPaymentError("Invalid amount.")
    return int((amount * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def ensure_schema(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS family_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER NOT NULL,
        request_key TEXT NOT NULL UNIQUE, method TEXT NOT NULL,
        status TEXT NOT NULL, total_cents INTEGER NOT NULL,
        provider_id TEXT UNIQUE, provider_url TEXT, provider_payment_id TEXT,
        reference TEXT, created_at TEXT NOT NULL, paid_at TEXT
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS family_payment_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, family_payment_id INTEGER NOT NULL,
        allocation_id INTEGER NOT NULL, invoice_id INTEGER NOT NULL,
        student_name TEXT NOT NULL, enrollment_id INTEGER, lessons REAL NOT NULL,
        amount_cents INTEGER NOT NULL, course_name TEXT, teacher_name TEXT,
        UNIQUE(family_payment_id, allocation_id)
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS family_payment_archive (
        batch_id INTEGER PRIMARY KEY, archived_at TEXT NOT NULL, archived_by TEXT NOT NULL
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS family_payment_allocation_idx ON family_payment_items(allocation_id)")
    cursor.execute('''CREATE TABLE IF NOT EXISTS family_payment_links (
        token_hash TEXT PRIMARY KEY, batch_id INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        sms_status TEXT NOT NULL DEFAULT 'not sent', destination TEXT NOT NULL DEFAULT '')''')
    cursor.execute('PRAGMA table_info(family_payment_links)')
    if 'sms_body' not in {row[1] for row in cursor.fetchall()}:
        cursor.execute("ALTER TABLE family_payment_links ADD COLUMN sms_body TEXT NOT NULL DEFAULT ''")
    cursor.execute('PRAGMA table_info(family_payment_links)')
    columns={row[1] for row in cursor.fetchall()}
    for name, definition in [('sent_at','INTEGER'),('sms_result',"TEXT NOT NULL DEFAULT ''"),('email_status',"TEXT NOT NULL DEFAULT 'not sent'"),('email_destination',"TEXT NOT NULL DEFAULT ''"),('email_result',"TEXT NOT NULL DEFAULT ''"),('email_sent_at','INTEGER'),('pdf_version','INTEGER'),('email_pdf_version','INTEGER')]:
        if name not in columns:cursor.execute(f'ALTER TABLE family_payment_links ADD COLUMN {name} {definition}')


def sms_status_notice(status, phone):
    title, detail, color, background = {
        'accepted': ('SMS submitted successfully', 'The SMS provider accepted this message. Delivery to the parent phone is not yet confirmed.', '#166534', '#dcfce7'),
        'sending': ('SMS submission in progress', 'Do not send again while the result is being checked.', '#854d0e', '#fef9c3'),
        'unconfirmed': ('SMS result not confirmed', 'Check provider records before retrying to avoid a duplicate message.', '#9a3412', '#ffedd5'),
        'not sent': ('Draft — SMS not sent', 'Review the text and recipient, then click Send family payment SMS.', '#1e40af', '#dbeafe'),
    }.get(status, ('SMS result not confirmed', 'Check provider records before retrying.', '#9a3412', '#ffedd5'))
    return f'<div role="status" aria-live="polite" style="padding:18px;margin:16px 0;border-radius:10px;background:{background};color:{color}"><strong style="font-size:20px">{title}</strong><p>To: {escape(phone or "phone missing")}</p><p>{detail}</p></div>'


def active_batch(cursor, allocation_id):
    ensure_schema(cursor)
    cursor.execute("""SELECT fp.id FROM family_payments fp JOIN family_payment_items fi
        ON fi.family_payment_id=fp.id WHERE fi.allocation_id=?
        AND fp.status NOT IN ('paid', 'cancelled') LIMIT 1""", (allocation_id,))
    row = cursor.fetchone()
    return row[0] if row else None


def snapshot(cursor, allocation_id, parent_id, api):
    cursor.execute("""SELECT ia.id, i.id, i.student_name, i.enrollment_id,
        i.charge_lessons, ia.amount, ia.status, i.invoice_type, i.status,
        e.student_name, e.course_type_name, e.teacher_name, ia.lock_token,
        i.amount, COALESCE(i.credits_applied,0)
        FROM invoice_allocations ia JOIN invoices i ON i.id=ia.invoice_id
        LEFT JOIN enrollments e ON e.id=i.enrollment_id
        WHERE ia.id=? AND ia.parent_id=?""", (allocation_id, parent_id))
    row = cursor.fetchone()
    if not row:
        raise FamilyPaymentError("An invoice share is not assigned to this family.")
    if row[6] not in ('unpaid', 'failed') or row[8] in ('paid', 'cancelled', 'canceled', 'void', 'waived', 'pending_owner_approval') or row[12]:
        raise FamilyPaymentError("An invoice is already paid or has a payment in progress.")
    if row[14]:
        raise FamilyPaymentError("This invoice already has course credit applied.")
    if not api['parent_has_student_permission'](parent_id, row[2], 'view_billing') or not api['parent_has_student_permission'](parent_id, row[2], 'pay'):
        raise FamilyPaymentError("Payment permission is required for every child.")
    lessons = api['invoice_credit_to_grant'](cursor, row[1], row[4], row[7])
    if lessons and (not row[3] or row[9] != row[2]):
        raise FamilyPaymentError("Set up the invoice's correct course before combining payments.")
    amount = cents(row[5])
    if amount <= 0:
        raise FamilyPaymentError("Only positive unpaid shares can be combined.")
    cursor.execute('SELECT amount FROM invoice_allocations WHERE invoice_id=?', (row[1],))
    if sum(cents(r[0]) for r in cursor.fetchall()) != cents(row[13]):
        raise FamilyPaymentError("Invoice shares do not match the invoice total. Review billing first.")
    return (row[0], row[1], row[2], row[3], lessons, amount, row[10] or '', row[11] or '')


def create_batch(cursor, parent_id, allocation_ids, method, request_key, api):
    ensure_schema(cursor)
    cursor.execute('SELECT id FROM family_payments WHERE request_key=? AND parent_id=?', (request_key, parent_id))
    existing = cursor.fetchone()
    if existing:
        return existing[0]
    ids = sorted(set(int(i) for i in allocation_ids))
    if len(ids) < 2 or len(ids) > 100:
        raise FamilyPaymentError("Select between 2 and 100 unpaid invoice shares.")
    placeholders = ','.join('?' for _ in ids)
    cursor.execute(f'SELECT DISTINCT invoice_id FROM invoice_allocations WHERE parent_id=? AND id IN ({placeholders}) ORDER BY invoice_id', [parent_id] + ids)
    invoice_ids = [r[0] for r in cursor.fetchall()]
    for invoice_id in invoice_ids:
        cursor.execute('UPDATE invoices SET status=status WHERE id=?', (invoice_id,))
    items = [snapshot(cursor, i, parent_id, api) for i in ids]
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute("""INSERT INTO family_payments
        (parent_id, request_key, method, status, total_cents, created_at)
        VALUES (?,?,?,'creating',?,?)""", (parent_id, request_key, method, sum(i[5] for i in items), now))
    batch_id = cursor.lastrowid
    for item in items:
        if active_batch(cursor, item[0]):
            raise FamilyPaymentError("This invoice is already included in a combined payment.")
        cursor.execute("""UPDATE invoice_allocations SET status='unpaid',
            payment_method=?, lock_token=?, locked_at=?, updated_at=?
            WHERE id=? AND status IN ('unpaid','failed') AND lock_token IS NULL""",
            (method, 'family:' + str(batch_id), now, now, item[0]))
        if cursor.rowcount != 1:
            raise FamilyPaymentError("An invoice changed. Refresh and select again.")
        cursor.execute("""INSERT INTO family_payment_items
            (family_payment_id, allocation_id, invoice_id, student_name, enrollment_id,
             lessons, amount_cents, course_name, teacher_name) VALUES (?,?,?,?,?,?,?,?,?)""", (batch_id,) + item)
        api['refresh_invoice_status_from_allocations'](cursor, item[1])
    if api.get('render_family_documents'):api['render_family_documents'](cursor,batch_id)
    return batch_id


def settle_batch(cursor, batch_id, method, reference, paid_cents, api, payment_date=None):
    # The conditional UPDATE is also the PostgreSQL row lock. A concurrent
    # callback waits, then sees 'paid', so it cannot grant credit twice.
    cursor.execute("UPDATE family_payments SET status=status WHERE id=?", (batch_id,))
    cursor.execute('SELECT parent_id, status, total_cents, method FROM family_payments WHERE id=?', (batch_id,))
    batch = cursor.fetchone()
    if not batch or paid_cents != batch[2] or method != batch[3]:
        raise FamilyPaymentError("Payment amount or method does not match the combined bill.")
    if batch[1] == 'paid':
        return False
    if batch[1] == 'cancelled':
        raise FamilyPaymentError("This combined bill was cancelled. Review the received payment.")
    cursor.execute("""SELECT allocation_id, invoice_id, student_name, enrollment_id,
        lessons, amount_cents FROM family_payment_items WHERE family_payment_id=? ORDER BY invoice_id,allocation_id""", (batch_id,))
    items = cursor.fetchall()
    if not items or sum(i[5] for i in items) != batch[2]:
        raise FamilyPaymentError("Combined bill totals do not match.")
    for allocation_id, invoice_id, student_name, enrollment_id, lessons, amount in items:
        cursor.execute("UPDATE invoices SET status=status WHERE id=?", (invoice_id,))
        cursor.execute("""SELECT ia.amount, ia.status, i.student_name, i.enrollment_id,
            i.charge_lessons, i.invoice_type, e.student_name, i.amount, i.status
            FROM invoice_allocations ia JOIN invoices i ON i.id=ia.invoice_id
            LEFT JOIN enrollments e ON e.id=i.enrollment_id WHERE ia.id=? AND ia.parent_id=? AND i.id=?""",
            (allocation_id, batch[0], invoice_id))
        current = cursor.fetchone()
        if not current or current[1] == 'paid' or current[8] in ('paid','cancelled','canceled','void','waived','pending_owner_approval') or cents(current[0]) != amount or current[2] != student_name or current[3] != enrollment_id:
            raise FamilyPaymentError("An invoice changed after checkout. No course credits were applied; review payment.")
        cursor.execute('SELECT amount FROM invoice_allocations WHERE invoice_id=?', (invoice_id,))
        if sum(cents(r[0]) for r in cursor.fetchall()) != cents(current[7]):
            raise FamilyPaymentError('Invoice total changed. Review the received payment before applying credit.')
        actual_lessons = api['invoice_credit_to_grant'](cursor, invoice_id, current[4], current[5])
        if actual_lessons != lessons or (lessons and current[6] != student_name):
            raise FamilyPaymentError("The course or lesson count changed. Review payment before applying credit.")
        result = api['record_invoice_allocation_paid'](cursor, allocation_id, method,
            payment_date=payment_date, reference=f'Family payment #{batch_id} · {reference}', family_payment_id=batch_id)
        if not result.get('ok'):
            raise FamilyPaymentError(result.get('error') or 'Unable to apply payment.')
    cursor.execute("""UPDATE family_payments SET status='paid', reference=?, paid_at=? WHERE id=?""",
        (reference, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), batch_id))
    if api.get('render_family_documents'):api['render_family_documents'](cursor,batch_id)
    return True


def release_batch(cursor, batch_id, api):
    cursor.execute("UPDATE family_payments SET status=status WHERE id=?", (batch_id,))
    cursor.execute("SELECT status FROM family_payments WHERE id=?", (batch_id,))
    row = cursor.fetchone()
    if not row or row[0] in ('paid','submitted','processing','checkout_starting'):
        raise FamilyPaymentError('A settled payment cannot be cancelled.')
    cursor.execute("UPDATE family_payments SET status='cancelled' WHERE id=?", (batch_id,))
    cursor.execute('UPDATE family_payment_links SET expires_at=0 WHERE batch_id=?', (batch_id,))
    cursor.execute('SELECT allocation_id,invoice_id FROM family_payment_items WHERE family_payment_id=?',(batch_id,))
    for aid,iid in cursor.fetchall():
        cursor.execute("UPDATE invoice_allocations SET status='unpaid',lock_token=NULL,locked_at=NULL WHERE id=? AND lock_token=?",(aid,'family:'+str(batch_id)))
        api['refresh_invoice_status_from_allocations'](cursor,iid)


def cancel_unpaid_batch(cursor, batch_id, api):
    """Caller holds the batch lock. Expire any unpaid checkout before unlocking invoices."""
    cursor.execute('UPDATE family_payments SET status=status WHERE id=?', (batch_id,))
    cursor.execute('SELECT parent_id,method,status,provider_id,total_cents FROM family_payments WHERE id=?', (batch_id,))
    batch = cursor.fetchone()
    if not batch:
        raise FamilyPaymentError('Combined bill not found.')
    parent_id, method, status, provider_id, total = batch
    if status == 'cancelled':
        return
    if status in ('paid','submitted','processing','checkout_starting'):
        raise FamilyPaymentError('This bill is paid or payment may be in progress. Check payment status before cancelling; no invoices were released.')
    cursor.execute("""SELECT 1 FROM family_payment_items fi
        JOIN invoice_allocations ia ON ia.id=fi.allocation_id
        JOIN invoices i ON i.id=fi.invoice_id
        WHERE fi.family_payment_id=? AND (ia.status IN ('paid','processing') OR i.status='paid') LIMIT 1""", (batch_id,))
    if cursor.fetchone():
        raise FamilyPaymentError('An invoice payment is paid or processing. Check payment status before cancelling.')
    if method == 'Stripe ACH' and provider_id:
        if not api['configure_stripe']():
            raise FamilyPaymentError('Stripe status cannot be verified. No invoices were released.')
        provider = api['stripe'].checkout.Session
        checkout = provider.retrieve(provider_id)
        metadata = checkout.get('metadata') or {}
        if (checkout.get('id') != provider_id or str(metadata.get('family_payment_id')) != str(batch_id)
                or str(metadata.get('parent_id')) != str(parent_id)
                or checkout.get('amount_total') != total or checkout.get('currency') != 'usd'):
            raise FamilyPaymentError('Stripe bill identity or amount could not be verified. Check payment status first.')
        if checkout.get('payment_status') != 'unpaid' or checkout.get('payment_intent'):
            raise FamilyPaymentError('Stripe may have received this payment. Check payment status before cancelling.')
        if checkout.get('status') == 'open':
            checkout = provider.expire(provider_id)
        if (checkout.get('id') != provider_id or checkout.get('status') != 'expired'
                or checkout.get('payment_status') != 'unpaid' or checkout.get('payment_intent')):
            raise FamilyPaymentError('The online checkout could not be closed safely. No invoices were released.')
    elif method in ('Stripe ACH','Square') and (provider_id or status != 'creating'):
        raise FamilyPaymentError('Online checkout may be in progress. Check provider records before cancelling.')
    elif method not in ('Stripe ACH','Square','Zelle','Check','Cash'):
        raise FamilyPaymentError('This payment method needs review before cancelling.')
    release_batch(cursor, batch_id, api)


def install_family_billing(app, api):
    @app.after_request
    def family_billing_release_marker(response):
        response.headers['X-Hmusic-Family-Billing'] = '1'
        if request.path.startswith(('/f/', '/family_payment/')):
            response.headers['Cache-Control']='no-store'
            response.headers['Referrer-Policy']='no-referrer'
            response.headers['X-Robots-Tag']='noindex, nofollow'
        return response

    def connect():
        api['ensure_v321_schema']()
        api['ensure_guardian_billing_schema']()
        conn = api['sqlite3'].connect('hmusic.db')
        ensure_schema(conn.cursor())
        conn.commit()
        return conn

    def load(cursor, batch_id):
        cursor.execute('SELECT id,parent_id,method,status,total_cents,provider_id,provider_url,reference,created_at FROM family_payments WHERE id=?', (batch_id,))
        row = cursor.fetchone()
        if not row:
            raise FamilyPaymentError('Combined payment not found.')
        return row

    def authorize(parent_id, batch_id=None):
        if api['require_owner']():
            return
        digest = session.get('family_guest_grant')
        if digest and batch_id:
            conn = connect()
            try:
                row = conn.execute('SELECT batch_id,expires_at FROM family_payment_links WHERE token_hash=?', (digest,)).fetchone()
                if row and row[0] == batch_id and row[1] > int(time.time()):
                    cur=conn.cursor()
                    cur.execute('SELECT student_name FROM family_payment_items WHERE family_payment_id=?',(batch_id,))
                    if all(api['parent_has_student_permission'](parent_id,s,'view_billing') and api['parent_has_student_permission'](parent_id,s,'pay') for s, in cur.fetchall()):
                        return
            finally: conn.close()
        if not api['require_parent']() or str(session.get('parent_id')) != str(parent_id):
            from flask import abort
            abort(403)
        if batch_id:
            from flask import abort
            conn=connect()
            try:
                students=conn.execute('SELECT student_name FROM family_payment_items WHERE family_payment_id=?',(batch_id,)).fetchall()
                if not students or not all(api['parent_has_student_permission'](parent_id,s,'view_billing') for s, in students):abort(403)
            finally:conn.close()

    @app.route('/family_payment/<int:batch_id>/<kind>.pdf')
    def family_billing_document(batch_id,kind):
        from billing_documents import family_document, pdf_response
        conn=connect()
        try:
            cur=conn.cursor();batch=load(cur,batch_id);authorize(batch[1],batch_id)
            response=pdf_response(family_document(cur,batch_id),kind,cur,owner=bool(api['require_owner']()))
            conn.commit();return response
        finally:conn.close()

    def error(message, status=409):
        return '<h1>Payment needs review</h1><p>' + escape(str(message)) + '</p><p><a href="javascript:history.back()">Back</a></p>', status

    def page(title, body):
        return f'''<html><head><meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title>
        <link rel="stylesheet" href="/static/billing_documents.css"><style>body{{font-size:13px;font-family:system-ui;background:#f5f7fb;color:#172033;margin:0;padding:24px}}main{{max-width:1000px;margin:auto;background:white;padding:24px;border-radius:16px}}table{{width:100%;border-collapse:collapse}}td,th{{padding:12px;text-align:left;border-bottom:1px solid #e2e8f0}}button,.button{{display:inline-block;background:#2273ba;color:white;padding:12px 18px;border:0;border-radius:8px;text-decoration:none;cursor:pointer}}form{{margin:16px 0}}.muted{{color:#64748b}}input,select{{padding:10px}}.table-wrap{{overflow:auto}}</style></head>
        <body><main><div class="billing-brand"><span class="billing-logo"><img src="/static/hmusic-icon.png" alt="H-Music logo"></span></div><h1 style="font-size:22px">{escape(title)}</h1>{body}</main></body></html>'''

    def choose(parent_id):
        authorize(parent_id)
        conn = connect(); cur = conn.cursor()
        cur.execute("""SELECT DISTINCT i.id,i.student_name,i.amount,i.status FROM invoices i
            JOIN parent_students ps ON ps.student_name=i.student_name
            WHERE ps.parent_id=? AND ps.active=1 AND i.status NOT IN ('paid','cancelled','canceled','void','waived','pending_owner_approval')""", (parent_id,))
        invoices = cur.fetchall()
        for invoice_id, student, amount, status in invoices:
            api['sync_invoice_allocations'](cur, invoice_id, student, amount, status)
        conn.commit()
        if request.method == 'POST':
            try:
                method = request.form.get('method')
                if method not in ('Stripe ACH','Square','Zelle','Check','Cash'):
                    raise FamilyPaymentError('Select a supported payment method.')
                key = request.form.get('request_key') or ''
                if key not in session.get('family_payment_keys', []):
                    raise FamilyPaymentError('Refresh this page before submitting.')
                cur.execute('BEGIN IMMEDIATE')
                batch_id = create_batch(cur, parent_id, request.form.getlist('allocation_id'), method, key, api)
                conn.commit()
                return redirect(f'/family_payment/{batch_id}/share' if method == 'Stripe ACH' and api['require_owner']() else f'/family_payment/{batch_id}')
            except (ValueError, FamilyPaymentError) as exc:
                conn.rollback(); return error(exc)
            finally:
                conn.close()
        cur.execute("""SELECT ia.id,i.id,i.student_name,e.course_type_name,e.teacher_name,
            ia.amount,i.charge_lessons,ia.status,ia.lock_token,i.invoice_type FROM invoice_allocations ia
            JOIN invoices i ON i.id=ia.invoice_id LEFT JOIN enrollments e ON e.id=i.enrollment_id
            WHERE ia.parent_id=? AND ia.status IN ('unpaid','failed')
            AND i.status NOT IN ('paid','cancelled','canceled','void','waived','pending_owner_approval')
            ORDER BY i.student_name,e.id,i.id""", (parent_id,))
        rows = ''
        for a,i,s,c,t,amount,lessons,status,lock,kind in cur.fetchall():
            if lock or active_batch(cur,a) or not api['parent_has_student_permission'](parent_id,s,'pay') or not api['parent_has_student_permission'](parent_id,s,'view_billing'):
                continue
            grant = api['invoice_credit_to_grant'](cur,i,lessons,kind)
            rows += f'<tr><td><input type="checkbox" name="allocation_id" value="{a}" data-cents="{cents(amount)}"></td><td>#{i}</td><td>{escape(s)}</td><td>{escape(c or "Fee")} · {escape(t or "")}</td><td>{grant:g}</td><td>${cents(amount)/100:,.2f}</td></tr>'
        cur.execute('SELECT id,status,total_cents,method FROM family_payments WHERE parent_id=? ORDER BY id DESC LIMIT 20',(parent_id,))
        history = ''.join(f'<p><a href="/family_payment/{b}">Combined payment #{b}</a> · ${n/100:,.2f} · {escape(m)} · {escape(st)}</p>' for b,st,n,m in cur.fetchall())
        conn.close()
        key = api['secrets'].token_urlsafe(24)
        session['family_payment_keys'] = (session.get('family_payment_keys',[]) + [key])[-20:]
        options = '<option>Zelle</option><option value="Check">Check</option><option value="Cash">Cash</option>'
        if api['configure_stripe'](): options = '<option value="Stripe ACH" selected>Bank payment (ACH) · payment link / SMS</option>' + options
        if api['square_is_configured'](): options += '<option value="Square">Card payment (Square)</option>'
        return page('Combine family payments', f'''<p>Select the invoices to pay together. Each child's course keeps its own credits. Only your assigned share is included.</p>
        <form method="post"><input type="hidden" name="request_key" value="{key}"><div class="table-wrap"><table><tr><th>Select</th><th>Invoice</th><th>Student</th><th>Course / Teacher</th><th>Course credits</th><th>Your share</th></tr>{rows or '<tr><td colspan="6">No eligible unpaid invoices.</td></tr>'}</table></div>
        <h2>Total: $<span id="total">0.00</span></h2><label>Payment method <select name="method">{options}</select></label> <button>Review combined payment</button></form>
        <p class="muted">Credits are added after payment is confirmed and the corresponding invoice is fully paid. Existing negative balances are deducted within that course.</p>{history}
        <script>document.querySelectorAll('[data-cents]').forEach(x=>x.addEventListener('change',()=>{{let n=0;document.querySelectorAll('[data-cents]:checked').forEach(y=>n+=Number(y.dataset.cents));document.getElementById('total').textContent=(n/100).toFixed(2);}}));</script>''')

    app.add_url_rule('/family_billing/<int:parent_id>', 'family_billing', choose, methods=['GET','POST'])

    @app.route('/family_payment/<int:batch_id>/share',methods=['GET','POST'])
    def family_share(batch_id):
        if not api['require_owner'](): return redirect('/owner_login')
        conn=connect();cur=conn.cursor()
        try:
            batch=load(cur,batch_id)
            if batch[2]!='Stripe ACH' or batch[3]=='cancelled':
                return error('Only unpaid ACH combined bills can be shared.')
            cur.execute('SELECT student_name FROM family_payment_items WHERE family_payment_id=?',(batch_id,))
            if not all(api['parent_has_student_permission'](batch[1],s,'view_billing') and api['parent_has_student_permission'](batch[1],s,'pay') for s, in cur.fetchall()):
                return error('This payer must have billing and payment permission for every child.',403)
            parent=cur.execute('SELECT parent_name,phone,email FROM parent_profiles WHERE id=?',(batch[1],)).fetchone()
            phone=api['hmusic_normalize_sms_phone'](parent[1] if parent else '')
            email=(parent[2] or '').strip() if parent else ''
            email_valid=api['hmusic_is_real_email'](email)
            default_body=f"Hi {parent[0] if parent else ''}, your H-Music family invoices total ${batch[4]/100:,.2f}. View the courses covered and pay once by ACH using the link below. No app login is needed. Thank you!"
            latest=cur.execute("SELECT sms_status,destination FROM family_payment_links WHERE batch_id=? AND sms_status!='not sent' ORDER BY COALESCE(sent_at,0) DESC,expires_at DESC LIMIT 1",(batch_id,)).fetchone()
            result=sms_status_notice(*latest) if latest else ''
            last_body=cur.execute("SELECT sms_body FROM family_payment_links WHERE batch_id=? AND sms_status!='not sent' ORDER BY COALESCE(sent_at,0) DESC,expires_at DESC LIMIT 1",(batch_id,)).fetchone()
            if last_body and last_body[0]:default_body=last_body[0]
            if request.method=='POST':
                if batch[3] in ('paid','submitted','processing','checkout_starting'):return error('Payment is paid or being processed. Do not send another payment request.')
                if batch[5]:
                    try:reconcile(batch_id)
                    except Exception:return error('Cannot verify online payment status. No reminder was sent.',503)
                    batch=load(cur,batch_id)
                    if batch[3]!='checkout':return error('Payment is closed or processing. Review the combined bill before sending a reminder.')
                action=request.form.get('action')
                if latest and latest[0] in ('sending','unconfirmed') and action in ('create','remind'):return error('The previous SMS result is uncertain. Check provider records before requesting another send.')
                if action not in ('create','remind','send','edit_details'):return error('Unknown action.',400)
                if action=='edit_details':
                    # Presentation fields only: amounts, students, teachers and credits stay bound.
                    cur.execute('UPDATE family_payments SET status=status WHERE id=?',(batch_id,))
                    if load(cur,batch_id)[3] not in ('creating','checkout'):
                        return error('Only an unpaid bill can be edited.')
                    ids=[x[0] for x in cur.execute('SELECT invoice_id FROM family_payment_items WHERE family_payment_id=?',(batch_id,)).fetchall()]
                    for iid in sorted(set(ids)):
                        cur.execute('UPDATE invoices SET status=status WHERE id=?',(iid,))
                        if cur.execute("SELECT 1 FROM invoice_allocations WHERE invoice_id=? AND status IN ('paid','processing','pending_confirmation')",(iid,)).fetchone():return error('An invoice is paid or processing. Its PDF details cannot be edited.')
                        values=[request.form.get(f'{key}_{iid}','').strip() for key in ('course','coverage','start','note')]
                        if any(len(v)>limit for v,limit in zip(values,(200,200,200,2000))):return error('Course details are too long.',400)
                        cur.execute('UPDATE invoices SET coverage_class=?,coverage_title=?,coverage_start=?,coverage_note=? WHERE id=?',(*values,iid))
                    from billing_documents import render_family_documents
                    render_family_documents(cur,batch_id,'owner:course-details')
                    conn.commit();return redirect(f'/family_payment/{batch_id}/share')
                token=request.form.get('token') if action=='send' else secrets.token_urlsafe(32)
                if not token:return error('Generate a payment link first.',400)
                digest=hashlib.sha256(token.encode()).hexdigest()
                if action in ('create','remind'):
                    expires=int(time.time())+7*24*3600
                    if batch[5]:
                        provider=api['stripe'].checkout.Session.retrieve(batch[5])
                        expires=min(expires,int(provider.get('expires_at') or 0))
                        if expires<=int(time.time()):return error('Online checkout expired. Review this bill and create a new combined bill before reminding.')
                    elif batch[3]!='creating':return error('A previous checkout attempt needs review before another reminder.')
                    cur.execute('INSERT INTO family_payment_links(token_hash,batch_id,expires_at) VALUES (?,?,?)',(digest,batch_id,expires));conn.commit()
                link=cur.execute('SELECT batch_id,expires_at,sms_status,sms_body FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()
                if not link or link[0]!=batch_id or link[1]<=int(time.time()):return error('This payment link is unavailable.')
                body=request.form.get('sms_body',default_body).strip() if action=='send' else default_body
                if not body or len(body)>1000:return error('Enter SMS text between 1 and 1000 characters.',400)
                # Serialize edits with preview validation; release before external delivery.
                cur.execute('UPDATE family_payments SET status=status WHERE id=?',(batch_id,))
                from billing_documents import family_document,save_document
                doc=family_document(cur,batch_id)
                doc['payment_url']=api['public_url_for']('/f/'+token)
                version,pdf_bytes=save_document(cur,doc,'invoice','owner:preview')
                old_version=cur.execute('SELECT pdf_version FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()[0]
                if action=='send' and old_version and old_version!=version:
                    return error('Invoice details changed after preview. Generate and review a new preview before sending.')
                cur.execute('UPDATE family_payment_links SET pdf_version=? WHERE token_hash=? AND pdf_version IS NULL',(version,digest));conn.commit()
                if action=='send':
                    also_email=request.form.get('send_email')=='1'
                    if also_email and not email_valid:return error('Add a valid email address to this payer profile before sending.',400)
                    if latest and latest[0] in ('sending','unconfirmed') and link[2]=='not sent':return error('Check the previous uncertain SMS result before sending another reminder.')
                    send_sms=request.form.getlist('send_sms')[-1]=='1' if request.form.getlist('send_sms') else True
                    if not send_sms and not also_email:return error('Choose SMS or Email.',400)
                    if send_sms and not phone:return error('Add a valid phone number to this payer profile before sending.',400)
                    if send_sms and not api['sms_config_status']()[0]:return error('SMS provider is not configured.',503)
                    cur.execute("UPDATE family_payment_links SET sms_status='sending',destination=?,sms_body=?,sent_at=? WHERE token_hash=? AND sms_status='not sent' AND ?=1",(phone,body,int(time.time()),digest,int(send_sms)))
                    send=cur.rowcount==1;conn.commit()
                    if send:
                        try:
                            ok,delivery_result=api['send_sms_delivery'](phone,'Combined family invoice',body+'\n\nInvoice PDF: '+api['public_url_for']('/f/'+token+'/invoice.pdf')+'\n\nPay here:', '/f/'+token)
                        except Exception:ok=False;delivery_result='Provider result unavailable; check records before retrying.'
                        cur.execute('UPDATE family_payment_links SET sms_status=?,sms_result=? WHERE token_hash=?',('accepted' if ok else 'unconfirmed',str(delivery_result)[:500],digest));conn.commit()
                    if also_email:
                        # Claim before contacting SMTP. An uncertain result must never be replayed.
                        cur.execute("UPDATE family_payment_links SET email_status='sending',email_destination=?,email_sent_at=?,email_pdf_version=? WHERE token_hash=? AND email_status='not sent'",(email,int(time.time()),version if request.form.get('attach_pdf')=='1' else None,digest))
                        send_email=cur.rowcount==1;conn.commit()
                        if send_email:
                            cur.execute('SELECT invoice_id,student_name,course_name,teacher_name,lessons,amount_cents FROM family_payment_items WHERE family_payment_id=? ORDER BY id',(batch_id,))
                            breakdown='\n'.join(f'Invoice #{line["invoice_id"]}: {line["student"]} · {line["course"] or "Fee"} · {line["teacher"]} · {line["lessons"]:g} lessons · ${line["amount"]:,.2f}'+(' · '+line['start'] if line.get('start') else '')+(' · '+line['note'] if line.get('note') else '') for line in doc['lines'])
                            stored_body=cur.execute('SELECT sms_body FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()[0]
                            email_body=(stored_body or body)+'\n\n'+breakdown+f'\n\nTotal: ${batch[4]/100:,.2f}'
                            try:
                                ok,detail=api['send_email_delivery'](email,'H-Music: Combined family invoice',email_body,'/f/'+token,attachments=[(f'H-Music-invoice-{doc["number"]}.pdf',pdf_bytes)] if request.form.get('attach_pdf')=='1' else None)
                            except Exception:
                                ok=False;detail='Email result unavailable; check delivery records before retrying.'
                            cur.execute('UPDATE family_payment_links SET email_status=?,email_result=? WHERE token_hash=?',('accepted' if ok else 'unconfirmed',str(detail)[:500],digest));conn.commit()
                status=cur.execute('SELECT sms_status FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()[0]
                stored_body=cur.execute('SELECT sms_body FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()[0]
                if status!='not sent':body=stored_body or default_body
                url=api['public_url_for']('/f/'+token)
                preview='H-Music: Combined family invoice\n'+body+'\n\nInvoice PDF: '+url+'/invoice.pdf'+'\n\nPay here:\n'+url
                result=sms_status_notice(status,phone)+f'''<label>Family payment link<input aria-label="Family payment link" readonly style="width:100%;box-sizing:border-box" value="{escape(url,quote=True)}" onclick="this.select()"></label>
                    <form method="post"><input type="hidden" name="action" value="send"><input type="hidden" name="token" value="{escape(token,quote=True)}">
                    <label for="sms-body">SMS text (editable)</label><textarea id="sms-body" name="sms_body" maxlength="1000" required rows="6" style="width:100%;box-sizing:border-box" {'readonly' if status!='not sent' else ''}>{escape(body)}</textarea>
                    <p class="muted">The heading and payment link are included automatically. Amounts and course credits come from the selected invoices.</p>
                    <h2>Parent SMS preview</h2><pre id="sms-preview" style="white-space:pre-wrap;overflow-wrap:anywhere;background:#f5f7fb;padding:16px">{escape(preview)}</pre>
                    <input type="hidden" name="send_sms" value="0"><label><input type="checkbox" name="send_sms" value="1" {'checked' if action!='send' or send_sms else ''}> Send SMS</label><br>
                    <label><input type="checkbox" name="send_email" value="1" {'disabled' if not email_valid or status!='not sent' else ''}> Also send by Email — {escape(email if email_valid else 'valid payer email missing')}</label>
                    <br><label><input type="checkbox" name="attach_pdf" value="1" checked> Attach Invoice PDF to Email</label>
                    <p><a class="button" href="/f/{escape(token)}/invoice.pdf?view=1" target="_blank" rel="noopener">Preview / download Invoice PDF</a></p>
                    <p class="muted">Email includes this message, the invoice/course breakdown, total, the selected PDF attachment, and the same secure payment link. Previewing sends nothing.</p>
                    <button {'disabled' if status!='not sent' else ''} style="{'background:#94a3b8;cursor:default' if status!='not sent' else ''}">{'SMS submitted' if status=='accepted' else 'Check SMS status before retrying' if status!='not sent' else 'Send selected SMS / Email'}</button></form>
                    <script>document.getElementById('sms-body').addEventListener('input',function(){{document.getElementById('sms-preview').textContent=['H-Music: Combined family invoice',this.value.trim(),'','Invoice PDF: '+document.querySelector('[aria-label="Family payment link"]').value+'/invoice.pdf','','Pay here:',document.querySelector('[aria-label="Family payment link"]').value].join(String.fromCharCode(10));}});</script>'''
            cur.execute('SELECT invoice_id,student_name,course_name,teacher_name,lessons,amount_cents FROM family_payment_items WHERE family_payment_id=? ORDER BY id',(batch_id,))
            items=''.join(f'<tr><td>#{i}</td><td>{escape(s)}</td><td>{escape(c or "Fee")} · {escape(t or "")}</td><td>{l:g}</td><td>${n/100:,.2f}</td></tr>' for i,s,c,t,l,n in cur.fetchall())
            history_rows=cur.execute("SELECT sent_at,destination,sms_status,sms_body,sms_result FROM family_payment_links WHERE batch_id=? AND sms_status!='not sent' ORDER BY COALESCE(sent_at,0) DESC,expires_at DESC",(batch_id,)).fetchall()
            history=''.join(f'<tr><td>{datetime.fromtimestamp(ts,ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %I:%M:%S %p %Z") if ts else "Legacy record — time unavailable"}</td><td>{escape(dest)}</td><td>{escape(status)}<p>{escape(detail)}</p></td><td><details><summary>View SMS text</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{escape(body)}</pre><p>Pay here: payment link for this combined bill (stored securely as a token hash).</p></details></td></tr>' for ts,dest,status,body,detail in history_rows)
            email_rows=cur.execute("SELECT email_sent_at,email_destination,email_status,email_result,email_pdf_version FROM family_payment_links WHERE batch_id=? AND email_status!='not sent' ORDER BY email_sent_at DESC",(batch_id,)).fetchall()
            email_history=''.join(f'<tr><td>{datetime.fromtimestamp(ts,ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %I:%M:%S %p %Z") if ts else "Time unavailable"}</td><td>{escape(dest)}</td><td>{escape(status)} · {escape(detail)} · {('PDF version '+str(pdf_version)) if pdf_version else 'No PDF attachment'}</td></tr>' for ts,dest,status,detail,pdf_version in email_rows)
            from billing_documents import family_document,ensure_document_schema
            doc=family_document(cur,batch_id)
            fields='';seen_invoices=set()
            for line in doc['lines']:
                iid=line['invoice_id']
                if iid in seen_invoices:continue
                seen_invoices.add(iid)
                inputs=''.join(f'<label style="display:block;margin:8px 0">{label}<input style="display:block;width:95%" name="{key}_{iid}" maxlength="{limit}" value="{escape(str(line.get(source,'') or ''),quote=True)}"></label>' for key,source,label,limit in [('course','course','Custom course / fee name',200),('coverage','coverage','Semester / coverage',200),('start','start','Semester start date(s)',200),('note','note','Course details / fee date and reason',2000)])
                fields+=f'<fieldset><legend>Invoice #{iid} · {escape(line["student"])}</legend>{inputs}</fieldset>'
            details=f'<details><summary>Edit PDF course details</summary><form method="post"><input type="hidden" name="action" value="edit_details">{fields}<button>Save details and regenerate PDF</button></form></details>' if batch[3] in ('creating','checkout') else ''
            ensure_document_schema(cur)
            versions=cur.execute('SELECT id,kind,created_at,actor FROM billing_document_versions WHERE document_key=? ORDER BY id DESC',(doc['number'],)).fetchall()
            version_history=''.join(f'<li><a href="/family_payment/{batch_id}/{escape(kind)}.pdf?version={vid}&amp;inline=1" target="_blank" rel="noopener">{escape(kind.title())} version {vid}</a> · {escape(at)} · {escape(actor)}</li>' for vid,kind,at,actor in versions)
            conn.commit()
            reminder_form='<form method="post"><input type="hidden" name="action" value="remind"><button>Send reminder again · preview first</button></form>' if batch[3] not in ('paid','submitted','processing','checkout_starting') else '<p>No new payment reminder: this bill is paid or being processed.</p>'
            return page('Send combined invoice by SMS / Email',f'''<p>Recipient: {escape(str(parent[0] if parent else ''))} · {escape(phone or 'phone missing')}</p><table><tr><th>Invoice</th><th>Student</th><th>Course / teacher</th><th>Credits</th><th>Amount</th></tr>{items}</table><h2>Total ${batch[4]/100:,.2f}</h2>{result}{details}<h2>Saved PDF versions</h2><ul>{version_history or '<li>Automatically generated when a bill is created or previewed.</li>'}</ul>
                {reminder_form}<h2>Email sending history</h2><table><tr><th>Time (Los Angeles)</th><th>Recipient</th><th>Result</th></tr>{email_history or '<tr><td colspan="3">No Email sent yet.</td></tr>'}</table><p class="muted">Accepted means the mail server accepted the email, not confirmed inbox delivery. Unconfirmed results require review before retrying.</p><h2>SMS sending history</h2><div class="table-wrap"><table><tr><th>Time (Los Angeles)</th><th>Recipient</th><th>Result</th><th>Message</th></tr>{history or '<tr><td colspan="4">No SMS sent yet.</td></tr>'}</table></div>
                <p>Previewing does not send a message. New payment links last up to 7 days; an existing online checkout may expire sooner. Accepted means provider submission, not confirmed phone delivery.</p><a href="/family_payment/{batch_id}">Back to combined bill</a>''')
        finally:conn.close()

    @app.route('/owner/family_payment/<int:batch_id>/manage', methods=['POST'])
    def manage_family_payment(batch_id):
        if not api['require_owner']():
            return error('Only the owner can cancel or archive combined bills.',403)
        conn=connect();cur=conn.cursor()
        try:
            cur.execute('BEGIN IMMEDIATE')
            action=request.form.get('action')
            if action == 'cancel':
                cancel_unpaid_batch(cur,batch_id,api)
            elif action in ('archive','restore'):
                cur.execute('UPDATE family_payments SET status=status WHERE id=?',(batch_id,))
                batch=load(cur,batch_id)
                if action == 'archive':
                    if batch[3] not in ('paid','cancelled'):
                        raise FamilyPaymentError('Only paid or cancelled bills can be archived. Cancel an unpaid bill first.')
                    cur.execute('INSERT INTO family_payment_archive(batch_id,archived_at,archived_by) VALUES (?,?,?) ON CONFLICT(batch_id) DO NOTHING',
                                (batch_id,datetime.now(ZoneInfo('America/Los_Angeles')).isoformat(),str(session.get('owner_id') or 'owner')))
                else:
                    cur.execute('DELETE FROM family_payment_archive WHERE batch_id=?',(batch_id,))
            else:
                raise FamilyPaymentError('Unknown action.')
            conn.commit()
            return redirect('/invoices?combined_notice='+action+('#combined-bills'))
        except FamilyPaymentError as exc:
            conn.rollback();return error(exc)
        except Exception:
            conn.rollback();app.logger.exception('Combined bill management needs review for %s',batch_id)
            return error('Payment provider status could not be verified. Nothing was cancelled; retry status checking before trying again.',503)
        finally:conn.close()

    @app.route('/f/<token>/<kind>.pdf')
    def family_guest_document(token,kind):
        from flask import abort
        from billing_documents import family_document,pdf_response
        import base64
        conn=connect()
        try:
            digest=hashlib.sha256(token.encode()).hexdigest()
            link=conn.execute('SELECT batch_id,expires_at,pdf_version FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()
            if not link or link[1]<=int(time.time()):abort(404)
            session['family_guest_grant']=digest
            cur=conn.cursor();batch=load(cur,link[0]);authorize(batch[1],link[0])
            doc=family_document(cur,link[0])
            if kind=='invoice' and link[2] and request.args.get('view')!='1':
                row=cur.execute('SELECT pdf_base64 FROM billing_document_versions WHERE id=? AND document_key=? AND kind=?',(link[2],doc['number'],'invoice')).fetchone()
                if not row:abort(404)
                response=app.make_response(base64.b64decode(row[0]))
                response.headers['Content-Type']='application/pdf'
                response.headers['Content-Disposition']=f'{"inline" if request.args.get("inline")=="1" else "attachment"}; filename="H-Music-invoice-{doc["number"]}.pdf"'
                response.headers['Cache-Control']='private, no-store';response.headers['Referrer-Policy']='no-referrer'
                response.headers['X-Robots-Tag']='noindex, nofollow';response.headers['X-Content-Type-Options']='nosniff'
                return response
            response=pdf_response(doc,kind,cur);conn.commit();return response
        finally:conn.close()

    @app.route('/f/<token>')
    def family_guest_payment(token):
        conn=connect()
        try:
            digest=hashlib.sha256(token.encode()).hexdigest()
            link=conn.execute('SELECT batch_id,expires_at FROM family_payment_links WHERE token_hash=?',(digest,)).fetchone()
            if not link or link[1] <= int(time.time()):
                return error('This link expired or is unavailable. Please ask H-Music for a new combined bill.',404)
            session['family_guest_grant']=digest
            session['family_guest_token']=token
            response=app.make_response(family_payment(link[0]))
            response.headers['Cache-Control']='no-store'
            response.headers['Referrer-Policy']='no-referrer'
            response.headers['X-Robots-Tag']='noindex, nofollow'
            return response
        finally:conn.close()

    @app.route('/family_payment/<int:batch_id>', methods=['GET','POST'])
    def family_payment(batch_id):
        conn = connect(); cur = conn.cursor()
        try:
            batch = load(cur,batch_id); authorize(batch[1],batch_id)
            if request.method == 'GET' and batch[2] in ('Stripe ACH','Square') and batch[5] and batch[3] not in ('paid','cancelled'):
                try:
                    reconcile(batch_id)
                except Exception:
                    app.logger.exception('Unable to verify family checkout %s',batch_id)
                    return error('Payment status could not be verified. Retry this same bill shortly; do not start another payment.',503)
                batch=load(cur,batch_id)
            if request.method == 'POST':
                action = request.form.get('action')
                cur.execute('BEGIN IMMEDIATE')
                if action == 'confirm_zelle':
                    if not api['require_owner']():
                        return error('Only the owner can record received Zelle payments.',403)
                    cur.execute('SELECT method,status,provider_id FROM family_payments WHERE id=?',(batch_id,))
                    current=cur.fetchone()
                    if current[0]!='Stripe ACH' or current[1]!='creating' or current[2]:
                        raise FamilyPaymentError('Online checkout may already exist. Verify or expire it before recording Zelle; do not charge again.')
                    if cents(request.form.get('received_amount'))!=batch[4]:
                        raise FamilyPaymentError('Enter the exact total actually received.')
                    payment_date=request.form.get('payment_date') or date.today().isoformat()
                    date.fromisoformat(payment_date)
                    cur.execute("UPDATE family_payments SET method='Zelle' WHERE id=?",(batch_id,))
                    settle_batch(cur,batch_id,'Zelle',request.form.get('reference') or 'Owner confirmed received Zelle',batch[4],api,payment_date)
                    cur.execute('UPDATE family_payment_links SET expires_at=0 WHERE batch_id=?',(batch_id,))
                elif action == 'confirm':
                    if not api['require_owner']() or batch[2] not in ('Zelle','Check','Cash'):
                        return error('Only the owner can confirm a received manual payment.',403)
                    if cents(request.form.get('received_amount')) != batch[4]:
                        raise FamilyPaymentError('Enter the exact total actually received. Partial payments need individual billing.')
                    payment_date = request.form.get('payment_date') or date.today().isoformat()
                    date.fromisoformat(payment_date)
                    settle_batch(cur,batch_id,batch[2],request.form.get('reference') or 'Owner confirmed',batch[4],api,payment_date)
                elif action == 'notify':
                    if batch[2] not in ('Zelle','Check','Cash') or batch[3] not in ('creating','pending_confirmation'):
                        raise FamilyPaymentError('This payment cannot be marked as sent.')
                    cur.execute("UPDATE family_payments SET status='pending_confirmation', reference=? WHERE id=?",(request.form.get('reference') or '',batch_id))
                    cur.execute('SELECT allocation_id,invoice_id FROM family_payment_items WHERE family_payment_id=?',(batch_id,))
                    for aid,iid in cur.fetchall():
                        cur.execute("UPDATE invoice_allocations SET status='pending_confirmation' WHERE id=? AND lock_token=? AND status IN ('unpaid','processing')",
                                    (aid,'family:'+str(batch_id)))
                        api['refresh_invoice_status_from_allocations'](cur,iid)
                    # Still no payment records or credit until owner confirmation.
                elif action == 'cancel':
                    if not api['require_owner']() or batch[2] not in ('Zelle','Check','Cash') or batch[3] == 'paid':
                        raise FamilyPaymentError('Only an unreceived manual payment can be cancelled by the owner.')
                    cancel_unpaid_batch(cur,batch_id,api)
                else: raise FamilyPaymentError('Unknown action.')
                conn.commit(); return redirect(f'/family_payment/{batch_id}')
            cur.execute('SELECT invoice_id,student_name,course_name,teacher_name,lessons,amount_cents FROM family_payment_items WHERE family_payment_id=? ORDER BY id',(batch_id,))
            items=cur.fetchall()
            rows = ''.join(f'<tr><td>#{i}</td><td>{escape(s)}</td><td>{escape(c or "Fee")} · {escape(t or "")}</td><td>{l:g}</td><td>${n/100:,.2f}</td></tr>' for i,s,c,t,l,n in items)
            actions = ''
            guidance_state = None
            if batch[3] != 'paid' and batch[3] != 'cancelled':
                if batch[2] in ('Stripe ACH','Square'):
                    actions = f'<form method="post" action="/family_payment/{batch_id}/check"><button>Check payment status</button></form>'
                    if batch[3] in ('processing','submitted'):
                        if batch[2]=='Stripe ACH' and batch[5]:
                            from stripe_payment_guidance import checkout_guidance
                            try:
                                checkout_state = api['stripe'].checkout.Session.retrieve(batch[5])
                                guidance_state, guidance = checkout_guidance(api['stripe'], checkout_state)
                            except Exception:
                                guidance_state, guidance = 'unknown', '<p>Payment status could not be checked. Contact H-Music before submitting another payment.</p>'
                            actions += guidance
                        else:
                            actions += '<p>Your payment is awaiting confirmation. Do not submit another payment.</p>'
                    else:
                        actions = f'<form method="post" action="/family_payment/{batch_id}/checkout"><button>Continue payment · ${batch[4]/100:,.2f} via {escape(batch[2])}</button></form>' + actions
                        actions += '<p>Payment has not been confirmed. Continue this same bill to resume an interrupted checkout.</p>'
                else:
                    instructions = '<p>Send Zelle to <strong>6507977125</strong>.</p>' if batch[2]=='Zelle' else '<p>Provide one payment to the studio using the selected method.</p>'
                    actions = instructions + f'<p>Payment note: Family payment #{batch_id}</p><form method="post"><input type="hidden" name="action" value="notify"><input name="reference" placeholder="Payment reference"><button>I sent the combined payment</button></form>'
                    if api['require_owner']():
                        actions += f'<form method="post"><input type="hidden" name="action" value="confirm"><label>Amount received <input name="received_amount" type="number" step="0.01" required></label><label>Date <input type="date" name="payment_date" value="{date.today().isoformat()}" required></label><input name="reference" placeholder="Check / transfer reference"><button>Confirm total received &amp; apply course credits</button></form><form method="post"><input type="hidden" name="action" value="cancel"><button>Cancel — no payment received</button></form>'
            if api['require_owner']() and batch[2]=='Stripe ACH' and batch[3]=='creating' and not batch[5]:
                actions += f'<hr><h2>Already received by Zelle?</h2><p>Record the full amount already received. This closes the online payment link and applies each invoice’s course credits once.</p><form method="post"><input type="hidden" name="action" value="confirm_zelle"><label>Amount received <input name="received_amount" type="number" step="0.01" required></label><label>Date <input type="date" name="payment_date" value="{date.today().isoformat()}" required></label><input name="reference" placeholder="Zelle reference / note"><button>Confirm Zelle received &amp; apply course credits</button></form>'
            if api['require_owner']() and batch[2]=='Stripe ACH' and batch[3] not in ('paid','cancelled'):
                actions += f'<p><a class="button" href="/family_payment/{batch_id}/share">Send payment link · SMS / Email · no app login</a></p>'
            from billing_documents import document_links
            actions = document_links(f'/family_payment/{batch_id}', batch[3]=='paid') + actions
            if not api['require_owner']():
                label=({'verification':'Bank verification required','action_required':'Action required','incomplete':'Payment not completed','unknown':'Check payment status'}.get(guidance_state) or ('Paid' if batch[3]=='paid' else 'Payment processing' if batch[3] in ('submitted','processing') else 'Unpaid'))
                cards=''.join(f'<section class="billing-record"><h3>{escape(s)} · Invoice #{i}</h3><p>{escape(c or "Tuition")} · {escape(t or "")}</p><p>{l:g} lessons</p><p><strong>${n/100:,.2f}</strong></p></section>' for i,s,c,t,l,n in items)
                return page('Payment received' if batch[3]=='paid' else 'Family invoice',f'<p>Family invoice #{batch_id} · {label}</p><div class="payment-total">${batch[4]/100:,.2f}</div><p>{escape(batch[2])}</p><h2 style="font-size:16px">Course breakdown</h2>{cards}{actions}<p class="muted">Keep these documents for your records. Course credits are added only after payment is confirmed.</p>')
            return page(f'Family payment #{batch_id}',f'<p>Status: <strong>{escape(batch[3])}</strong> · {escape(batch[2])}</p><div class="table-wrap"><table><tr><th>Invoice</th><th>Student</th><th>Course / Teacher</th><th>Course credits</th><th>Share</th></tr>{rows}</table></div><h2>Total ${batch[4]/100:,.2f}</h2><p>Each invoice keeps its course binding. Split-guardian invoices receive credit only when all shares have been paid.</p>{actions}<a href="/family_billing/{batch[1]}">Family billing</a>')
        except (ValueError,FamilyPaymentError) as exc:
            conn.rollback(); return error(exc)
        finally: conn.close()

    @app.route('/family_payment/<int:batch_id>/checkout',methods=['POST'])
    def checkout(batch_id):
        conn=connect();cur=conn.cursor()
        try:
            batch=load(cur,batch_id);authorize(batch[1],batch_id)
            if batch[3]=='paid': return redirect(f'/family_payment/{batch_id}')
            if batch[2] not in ('Stripe ACH','Square') or batch[3]=='cancelled': raise FamilyPaymentError('This payment cannot use online checkout.')
            if batch[5] and batch[6]: return redirect(batch[6])
            if not (batch[3]=='creating' and not batch[5]) and (datetime.now() - datetime.fromisoformat(batch[8])).total_seconds() > 23 * 3600:
                raise FamilyPaymentError('The checkout attempt is too old to retry safely. Review provider records before paying again.')
            return_path=f'/family_payment/{batch_id}'
            grant=cur.execute('SELECT batch_id,expires_at FROM family_payment_links WHERE token_hash=?',(session.get('family_guest_grant',''),)).fetchone()
            if grant and grant[0]==batch_id and grant[1]>int(time.time()) and session.get('family_guest_token'):
                return_path='/f/'+session['family_guest_token']
            # Reserve online creation before any provider call so manual recording cannot race it.
            cur.execute('BEGIN IMMEDIATE')
            cur.execute("UPDATE family_payments SET status=CASE WHEN status='creating' THEN 'checkout_starting' ELSE status END WHERE id=? AND method IN ('Stripe ACH','Square') AND status NOT IN ('paid','cancelled')",(batch_id,))
            if cur.rowcount!=1:raise FamilyPaymentError('This bill changed. Refresh before continuing.')
            if batch[3]=='creating' and not batch[5]:cur.execute('UPDATE family_payments SET created_at=? WHERE id=?',(datetime.now().strftime('%Y-%m-%d %H:%M:%S'),batch_id))
            conn.commit()
            # Same immutable batch and provider idempotency key on every retry.
            cur.execute('SELECT invoice_id,student_name,course_name,teacher_name,amount_cents FROM family_payment_items WHERE family_payment_id=? ORDER BY id',(batch_id,))
            items=cur.fetchall()
            if batch[2]=='Stripe ACH':
                if not api['configure_stripe'](): raise FamilyPaymentError('Stripe is not configured.')
                customer=api['get_or_create_stripe_customer'](cur,batch[1]);conn.commit()
                result=api['stripe'].checkout.Session.create(mode='payment',customer=customer,payment_method_types=['us_bank_account'],
                    line_items=[{'price_data':{'currency':'usd','product_data':{'name':f'{s} · {c or "Fee"} · {t or ""} · Invoice #{i}'},'unit_amount':n},'quantity':1} for i,s,c,t,n in items],
                    success_url=api['public_url_for'](return_path),cancel_url=api['public_url_for'](return_path),
                    metadata={'family_payment_id':str(batch_id),'parent_id':str(batch[1])},
                    idempotency_key=f'hmusic-family-{batch_id}')
                pid,url=result.id,result.url
            else:
                if not api['square_is_configured'](): raise FamilyPaymentError('Square is not configured.')
                result=api['square_api_request']('/v2/online-checkout/payment-links',{
                    'idempotency_key':f'hmusic-family-{batch_id}',
                    'order':{'location_id':api['get_square_location_id'](),'reference_id':f'hmusic-family-{batch_id}',
                        'metadata':{'family_payment_id':str(batch_id)},
                        'line_items':[{'name':f'{s} · {c or "Fee"} · {t or ""} · Invoice #{i}','quantity':'1','base_price_money':{'amount':n,'currency':'USD'}} for i,s,c,t,n in items]},
                    'checkout_options':{'redirect_url':api['public_url_for'](f'/family_payment/{batch_id}'),'accepted_payment_methods':{'card':True}},
                    'payment_note':f'H-Music family payment #{batch_id}'})
                link=result.get('payment_link') or {};pid,url=link.get('order_id'),link.get('url')
            if not pid or not url: raise FamilyPaymentError('Provider response is incomplete. Retry this same combined bill.')
            cur.execute("UPDATE family_payments SET provider_id=?,provider_url=?,status=CASE WHEN status='paid' THEN 'paid' ELSE 'checkout' END WHERE id=?",(pid,url,batch_id))
            conn.commit();return redirect(url)
        except FamilyPaymentError as exc:
            conn.rollback();return error(exc)
        except HTTPException:
            raise
        except Exception:
            conn.rollback();app.logger.exception('Family checkout interrupted for batch %s',batch_id)
            return error('Checkout could not be confirmed. Your bill is reserved; retry this same bill to avoid duplicate payment.',503)
        finally:conn.close()

    def reconcile(batch_id, stripe_session_id=None, square_payment_id=None):
        conn=connect();cur=conn.cursor()
        try:
            batch=load(cur,batch_id)
            if batch[3]=='paid': return True
            if batch[3]=='cancelled': return False
            pid=batch[5] or stripe_session_id
            if batch[2]=='Stripe ACH':
                if not api['configure_stripe']() or not pid: return False
                obj=api['stripe'].checkout.Session.retrieve(pid)
                metadata=obj.get('metadata') or {}
                if str(metadata.get('family_payment_id'))!=str(batch_id) or str(metadata.get('parent_id'))!=str(batch[1]): raise FamilyPaymentError('Provider bill identity mismatch.')
                if obj.get('payment_status')!='paid':
                    if obj.get('status')=='expired' and not obj.get('payment_intent'):
                        cur.execute('BEGIN IMMEDIATE')
                        release_batch(cur,batch_id,api)
                        conn.commit()
                    elif obj.get('status') in ('open','complete'):
                        if obj.get('currency')!='usd' or obj.get('amount_total')!=batch[4]:
                            raise FamilyPaymentError('Provider amount mismatch.')
                        submitted=obj.get('status')=='complete' and bool(obj.get('payment_intent'))
                        cur.execute('BEGIN IMMEDIATE')
                        cur.execute("""UPDATE family_payments SET status=? WHERE id=?
                            AND status NOT IN ('paid','cancelled') AND (status!='submitted' OR ?=1)""",
                                    ('submitted' if submitted else 'checkout',batch_id,int(submitted)))
                        if cur.rowcount!=1:
                            raise FamilyPaymentError('Payment submission changed. Check this bill again before continuing.')
                        cur.execute('SELECT allocation_id,invoice_id FROM family_payment_items WHERE family_payment_id=?',(batch_id,))
                        for aid,iid in cur.fetchall():
                            cur.execute("UPDATE invoice_allocations SET status=? WHERE id=? AND lock_token=? AND status IN ('unpaid','processing')",
                                        ('processing' if submitted else 'unpaid',aid,'family:'+str(batch_id)))
                            api['refresh_invoice_status_from_allocations'](cur,iid)
                        conn.commit()
                    return False
                if obj.get('currency')!='usd' or obj.get('amount_total')!=batch[4] or (stripe_session_id and stripe_session_id!=pid): raise FamilyPaymentError('Provider amount or session mismatch.')
                reference=obj.get('payment_intent') or obj.get('id')
            elif batch[2]=='Square':
                if not api['square_is_configured'](): return False
                if square_payment_id:
                    payment=api['square_api_request']('/v2/payments/'+square_payment_id,method='GET').get('payment') or {}
                    pid=pid or payment.get('order_id')
                else:
                    if not pid:return False
                    order=api['square_api_request']('/v2/orders/'+pid,method='GET').get('order') or {}
                    tenders=order.get('tenders') or []
                    if len(tenders)!=1 or not tenders[0].get('payment_id'):return False
                    payment=api['square_api_request']('/v2/payments/'+tenders[0]['payment_id'],method='GET').get('payment') or {}
                order=api['square_api_request']('/v2/orders/'+pid,method='GET').get('order') or {}
                if order.get('reference_id')!=f'hmusic-family-{batch_id}' or payment.get('order_id')!=pid or order.get('location_id')!=api['get_square_location_id']():raise FamilyPaymentError('Square order identity mismatch.')
                if payment.get('status')!='COMPLETED':return False
                money=payment.get('amount_money') or {}
                if money.get('currency')!='USD' or money.get('amount')!=batch[4]:raise FamilyPaymentError('Square amount mismatch.')
                reference=payment['id']
            else:return False
            cur.execute('BEGIN IMMEDIATE')
            settle_batch(cur,batch_id,batch[2],reference,batch[4],api)
            cur.execute('UPDATE family_payments SET provider_id=?,provider_payment_id=? WHERE id=?',(pid,reference,batch_id))
            conn.commit();return True
        except Exception:
            conn.rollback();raise
        finally:conn.close()

    def sync_family_payment_status(batch_id):
        reconcile(batch_id)
        conn=connect()
        try:
            state=load(conn.cursor(),batch_id)[3]
            if state=='submitted':return 'processing'
            return state if state in ('paid','processing','pending_confirmation') else 'unpaid'
        finally:
            conn.close()

    api['sync_family_payment_status']=sync_family_payment_status

    @app.route('/family_payment/<int:batch_id>/check',methods=['POST'])
    def check(batch_id):
        conn=connect()
        try: authorize(load(conn.cursor(),batch_id)[1],batch_id)
        finally:conn.close()
        try:reconcile(batch_id)
        except Exception:
            app.logger.exception('Family reconciliation needs review: %s',batch_id)
            return error('Provider confirmation needs review. Credits have not been changed; do not pay again.',503)
        return redirect(f'/family_payment/{batch_id}')

    @app.before_request
    def family_payment_webhook_and_guards():
        # Family callbacks never trust the posted amount/status. Fetch the
        # payment using existing authenticated provider APIs before settlement.
        if request.path in ('/stripe/webhook','/square/webhook'):
            event=request.get_json(silent=True) or {};obj=event.get('data',{}).get('object',{}) or {}
            bid=(obj.get('metadata') or {}).get('family_payment_id')
            sid=None;spid=None
            if request.path=='/stripe/webhook' and bid:
                if str(obj.get('id','')).startswith('cs_'):sid=obj['id']
                else:
                    conn=connect();cur=conn.cursor();cur.execute('SELECT provider_id FROM family_payments WHERE id=?',(bid,));row=cur.fetchone();conn.close()
                    sid=row[0] if row else None
            elif request.path=='/square/webhook':
                payment=obj.get('payment') or obj;spid=payment.get('id');oid=payment.get('order_id')
                if oid:
                    conn=connect();cur=conn.cursor();cur.execute("SELECT id FROM family_payments WHERE provider_id=? AND method='Square'",(oid,));row=cur.fetchone();conn.close()
                    bid=row[0] if row else None
                    # Recover a checkout whose provider response was interrupted.
                    if not bid and spid and api['square_is_configured']():
                        try:
                            verified=api['square_api_request']('/v2/payments/'+spid,method='GET').get('payment') or {}
                            if verified.get('order_id')==oid:
                                order=api['square_api_request']('/v2/orders/'+oid,method='GET').get('order') or {}
                                bid=(order.get('metadata') or {}).get('family_payment_id')
                        except Exception: pass
            if bid:
                try:reconcile(int(bid),stripe_session_id=sid,square_payment_id=spid)
                except Exception:
                    app.logger.exception('Family payment webhook not settled: %s',bid)
                    return Response('Retry family payment confirmation',status=503)
                return Response('ok',status=200)
        # Prevent individual edits/checkouts from modifying reserved line items.
        endpoint=request.endpoint or ''
        guarded={'edit_invoice','delete_invoice','pay_invoice','stripe_invoice_checkout','square_invoice_checkout','parent_invoice'}
        if endpoint not in guarded or request.method!='POST':return None
        iid=(request.view_args or {}).get('invoice_id')
        if not iid:return None
        conn=connect();cur=conn.cursor()
        cur.execute("""SELECT fp.id FROM family_payments fp JOIN family_payment_items fi ON fi.family_payment_id=fp.id
            WHERE fi.invoice_id=? AND fp.status NOT IN ('paid','cancelled') LIMIT 1""",(iid,))
        row=cur.fetchone();conn.close()
        if row:return error(f'This invoice belongs to combined payment #{row[0]}. Open that combined bill to continue.')
