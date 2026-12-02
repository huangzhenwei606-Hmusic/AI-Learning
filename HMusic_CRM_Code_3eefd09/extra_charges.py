"""Owner-created monetary invoices, deliberately granting no lesson credits."""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
import secrets
from flask import request, session, redirect

TYPES = {'last_min_cancel': 'Last-minute cancellation', 'materials': 'Books / materials',
         'registration': 'Registration fee', 'other': 'Other charge'}


def install_extra_charges(app, api):
    @app.route('/parent_admin/<int:parent_id>/extra_charge', methods=['GET', 'POST'])
    def add_extra_charge(parent_id):
        if not api['require_owner']():
            return redirect('/owner_login')
        api['ensure_v321_schema']()
        api['ensure_guardian_billing_schema']()
        conn = api['sqlite3'].connect('hmusic.db')
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT student_name FROM parent_students WHERE parent_id=? AND active=1 ORDER BY student_name', (parent_id,))
            children = [r[0] for r in cur.fetchall()]
            if not children:
                return 'No linked students.', 404
            key = 'extra_charge_' + str(parent_id)
            cur.execute('CREATE TABLE IF NOT EXISTS extra_charge_submissions (token TEXT PRIMARY KEY, invoice_id INTEGER)')
            conn.commit()
            error = ''
            if request.method == 'POST':
                try:
                    if not session.get(key) or not secrets.compare_digest(session[key], request.form.get('token', '')):
                        raise ValueError('This form has expired or was already submitted. Please reopen it.')
                    child = request.form.get('student_name', '')
                    kind = request.form.get('charge_type', '')
                    if child not in children or kind not in TYPES:
                        raise ValueError('Choose a linked student and charge type.')
                    amount = Decimal(request.form.get('amount', ''))
                    if not amount.is_finite() or amount <= 0 or amount > Decimal('999999.99') or amount != amount.quantize(Decimal('.01')):
                        raise ValueError('Enter a positive amount with at most two decimal places.')
                    due = date.fromisoformat(request.form.get('due_date', ''))
                    note = request.form.get('notes', '').strip()
                    if len(note) > 2000:
                        raise ValueError('Notes must be 2,000 characters or fewer.')
                    cur.execute('SELECT invoice_id FROM extra_charge_submissions WHERE token=?', (session[key],))
                    if cur.fetchone():
                        raise ValueError('This invoice has already been created.')
                    cur.execute('INSERT INTO extra_charge_submissions (token) VALUES (?) ON CONFLICT(token) DO NOTHING', (session[key],))
                    if cur.rowcount != 1:
                        raise ValueError('This invoice has already been created.')
                    description = TYPES[kind] + (': ' + note if note else '')
                    cur.execute('''INSERT INTO invoices
                        (student_name,charge_lessons,amount,status,invoice_type,created_at,due_date,
                         notes,subtotal_amount,payment_methods,credits_applied,coverage_title,coverage_note)
                        VALUES (?,0,?,'unpaid','extra_charge',?,?,?,?,'ach,zelle',0,?,?)''',
                        (child,float(amount),datetime.now().strftime('%Y-%m-%d %H:%M'),due.isoformat(),description,float(amount),TYPES[kind],description))
                    invoice_id = cur.lastrowid
                    cur.execute('UPDATE extra_charge_submissions SET invoice_id=? WHERE token=?', (invoice_id, session[key]))
                    api['sync_invoice_allocations'](cur, invoice_id, child, float(amount), 'unpaid')
                    conn.commit()
                    session.pop(key, None)
                    return redirect('/parent_admin/' + str(parent_id) + '#payments')
                except (ValueError, InvalidOperation):
                    conn.rollback()
                    error = 'Please check the student, charge type, amount, due date and form session.'
            if not session.get(key):
                session[key] = secrets.token_urlsafe(32)
            selected = request.form.get('student_name', '')
            options = ''.join(f'<option value="{escape(c, quote=True)}" {"selected" if c == selected else ""}>{escape(c)}</option>' for c in children)
            types = ''.join(f'<option value="{k}">{v}</option>' for k,v in TYPES.items())
            return f'''<!doctype html><html lang="en"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Add extra charge</title>
            <style>body{{font:16px Arial;background:#f4f6fb;color:#172033}}main{{max-width:580px;margin:40px auto;background:white;padding:28px;border-radius:16px}}label{{display:block;margin:18px 0 6px}}input,select,textarea{{box-sizing:border-box;width:100%;padding:12px;border:1px solid #cbd5e1;border-radius:8px;font:inherit}}button{{margin-top:22px;padding:12px 20px;background:#216cb6;color:white;border:0;border-radius:8px;font-weight:bold}}a{{color:#216cb6}}</style><main>
            <a href="/parent_admin/{parent_id}">Back to family</a><h1>Add extra charge</h1><p>Create a separate invoice. No lesson credits are added. No message is sent automatically.</p>
            <p role="alert">{escape(error)}</p><form method="post"><input type="hidden" name="token" value="{session[key]}">
            <label>Student</label><select name="student_name" required>{options}</select>
            <label>Charge type</label><select name="charge_type" required>{types}</select>
            <label>Amount ($)</label><input name="amount" type="number" min="0.01" max="999999.99" step="0.01" required>
            <label>Due date</label><input name="due_date" type="date" value="{(date.today()+timedelta(days=7)).isoformat()}" required>
            <label>Details / lesson date</label><textarea name="notes" maxlength="2000" rows="3" placeholder="For example: Last-minute cancellation on December 2"></textarea>
            <button>Create extra charge invoice</button></form></main></html>''', (400 if error else 200)
        finally:
            conn.close()
