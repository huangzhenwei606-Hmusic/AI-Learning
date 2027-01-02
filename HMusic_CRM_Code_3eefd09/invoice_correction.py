"""One-off correction. Run with the matching billing_documents release installed.

Default is a read-only preflight. Never creates an invoice, payment or message.
"""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import billing_documents as docs
import database_backend as db

ACTION = 'void_approved_invoice_addon_v1'
APPROVAL = '94915df0d24ec85c15856f2411df079b764a08eccd52003d74b02ff2136629ce'


def approved(spec):
    return isinstance(spec, dict) and hashlib.sha256(
        json.dumps(spec, sort_keys=True).encode()).hexdigest() == APPROVAL


def require(condition, message):
    if not condition:
        raise ValueError(message)


def correct(conn, actor, spec, apply=False):
    require(approved(spec), 'Unapproved correction')
    iid, pid, total = spec['invoice'], spec['parent'], spec['total']
    start = date.fromisoformat(spec['start'])
    ids = spec['ids']
    previous = (spec['prefix'] + ' Added invoice add-on(s): Additional charge: '
                + spec['fee_text'] + f" (${spec['fee_amount']:.2f}).")
    updated = spec['prefix'] + ' ' + spec['reason']
    target = f'invoice:{iid}'
    require(actor.strip(), 'Named operator required')
    pg = isinstance(conn, db.PostgresConnection)
    cur = conn.cursor()
    try:
        if pg:
            cur.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE' +
                        ('' if apply else ' READ ONLY'))
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SET LOCAL statement_timeout = '20s'")
        else:
            cur.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        lock = ' FOR UPDATE' if pg and apply else ''
        inv = cur.execute("""SELECT student_name,notes,coverage_class,coverage_note
            FROM invoices WHERE id=? AND enrollment_id=? AND amount=?
            AND invoice_type='initial_tuition' AND subtotal_amount=? AND charge_lessons=? AND status='unpaid'
            AND paid_at IS NULL AND credits_applied=0 AND discount_amount=0
            AND coverage_start=? AND package_options IS NULL
            AND stripe_checkout_session_id IS NULL AND stripe_payment_intent_id IS NULL
            AND autopay_status IS NULL""" + lock,
            (iid, spec['wallet'], total, total, len(ids), spec['start'])).fetchone()
        require(inv, 'Invoice changed or payment started')
        student, notes, course, note = inv
        require(notes == previous
                and course == spec['course'] and 'Semester 1 is paid in full' in note,
                'Unexpected billing text')
        require(cur.execute("""SELECT id,parent_id,amount,status,paid_at,lock_token,
            stripe_checkout_session_id,stripe_payment_intent_id FROM invoice_allocations
            WHERE invoice_id=?""" + lock, (iid,)).fetchall() ==
            [(spec['allocation'], pid, total, 'unpaid', None, None, None, None)], 'Allocation changed')
        for table, key in [('payments', 'related_invoice_id'), ('family_payment_items', 'invoice_id'),
                           ('invoice_autopay_queue', 'invoice_id'), ('quick_payment_links', 'invoice_id')]:
            require(not cur.execute(f'SELECT 1 FROM {table} WHERE {key}=?', (iid,)).fetchone(),
                    'Payment activity: ' + table)
        fee = cur.execute("""SELECT id,entry_type,amount,description,waived_at,student_name,
            related_payment_id,related_schedule_id FROM student_ledger
            WHERE related_invoice_id=?""" + lock, (iid,)).fetchall()
        require(len(fee) == 1 and fee[0][:3] == (spec['fee'], 'invoiced_extra_charge', spec['fee_amount'])
                and fee[0][3] == spec['fee_text'] + f' | Added to invoice #{iid}'
                and fee[0][4:] == (None, student, None, None), 'Unexpected ledger state')
        require(not cur.execute('SELECT 1 FROM school_audit WHERE action=? AND target=?',
                                (ACTION, target)).fetchone(), 'Already corrected')
        wallet = cur.execute("""SELECT id,teacher_name,course_type_name,duration,auto_renew_enabled
            FROM enrollments WHERE student_name=? AND status='active'""" + lock, (student,)).fetchall()
        require(len(wallet) == 1 and wallet[0][0] == spec['wallet'] and wallet[0][3:] == (30, 0),
                'Shared enrollment changed')
        rows = cur.execute("""SELECT id,lesson_date,teacher,course_type_name,room_id,lesson_time,
            duration,student_charge_amount,status,billing_decision,auto_invoice_enabled,
            enrollment_id FROM schedule WHERE student_name=? AND lesson_date BETWEEN
            ? AND ? ORDER BY lesson_date""" + lock,
            (student, spec['start'], (start + timedelta(weeks=len(ids)-1)).isoformat())).fetchall()
        require(len(rows) == 10, 'Expected ten lessons')
        for i, row in enumerate(rows):
            day = (start + timedelta(weeks=i)).isoformat()
            require(row[:-1] == (ids[i], day, wallet[0][1], wallet[0][2], spec['room'], spec['time'],
                                 spec['minutes'], total / len(ids), 'scheduled', 'existing_credits', 0)
                    and row[-1] in ((spec['wallet'],) if i < 6 else (None, spec['wallet'])), 'Lesson changed: ' + day)
        if not apply:
            conn.rollback()
            return 'Preflight passed. No writes.'
        now = datetime.now(timezone.utc).isoformat()
        cur.execute("""UPDATE student_ledger SET entry_type='voided_extra_charge',waived_at=?
            WHERE id=? AND related_invoice_id=? AND entry_type='invoiced_extra_charge'
            AND waived_at IS NULL""", (now, spec['fee'], iid))
        require(cur.rowcount == 1, 'Ledger changed')
        cur.execute('UPDATE invoices SET notes=? WHERE id=? AND notes=? AND status=?',
                    (updated, iid, notes, 'unpaid'))
        require(cur.rowcount == 1, 'Invoice changed')
        doc = docs.invoice_document(cur, iid, pid)
        require(not doc['paid'] and doc['total'] == total and len(doc['lines']) == 1
                and doc['lines'][0]['duration'] == spec['minutes'] and doc['lines'][0]['lessons'] == 10
                and doc['lines'][0]['amount'] == total, 'Renderer mismatch')
        version, pdf = docs.save_document(cur, doc, 'invoice', actor)
        require(pdf.startswith(b'%PDF-'), 'Invalid document')
        audit = dict(reason=spec['reason'], previous_notes=notes, previous_ledger=fee[0],
                     new_entry_type='voided_extra_charge', document_version=version,
                     new_notes=updated, lesson_ids=ids)
        cur.execute('INSERT INTO school_audit(actor,action,target,details,created_at) VALUES(?,?,?,?,?)',
                    (actor, ACTION, target, json.dumps(audit, default=str), now))
        conn.commit()
        return f'Corrected invoice {iid}, PDF version {version}. No messages sent.'
    except BaseException:
        conn.rollback()
        raise
    finally:
        cur.close()


def owner_request(is_owner, valid_csrf):
    """Use only the current CRM owner session. Only an exact approved manifest is accepted."""
    from flask import request, session
    from time import time
    actor = session.get('username')
    if (not is_owner() or not actor or session.get('must_change_password')
            or not valid_csrf() or not db.using_postgres()):
        return {'error': 'Owner session required'}, 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not approved(data.get('spec')):
        return {'error': 'Unapproved correction'}, 403
    mode, spec = data.get('mode'), data['spec']
    if mode not in ('preflight', ACTION, 'preview'):
        return {'error': 'Unknown operation'}, 400
    if mode == ACTION:
        stamp = session.pop(ACTION, None)
        if not stamp or stamp[0] != actor or not 0 <= time() - stamp[1] <= 300:
            return {'error': 'Run preflight first'}, 409
    conn = db.PostgresConnection(db.DATABASE_URL)
    try:
        auth = conn.execute("""SELECT 1 FROM users WHERE username=? AND role='owner'
            AND COALESCE(must_change_password,0)=0""", (actor,)).fetchone()
        conn.rollback()
        if not auth:
            return {'error': 'Owner account required'}, 403
        if mode == 'preview':
            return parent_details(conn.cursor(), spec)
        result = correct(conn, actor, spec, mode == ACTION)
        if mode == 'preflight':
            session[ACTION] = [actor, time()]
        return {'result': result, 'actor': actor}
    except ValueError as exc:
        return {'error': str(exc)}, 409
    finally:
        conn.close()


def parent_details(cur, spec):
    """Read-only owner preview using the parent invoice breakdown renderer."""
    from invoice_payment_ui import invoice_details_html
    row = cur.execute("""SELECT i.charge_lessons,i.subtotal_amount,i.due_date,i.coverage_title,
        i.coverage_class,i.coverage_start,i.coverage_note,e.teacher_name,i.discount_amount,
        i.discount_code,a.amount,a.status,i.status FROM invoices i JOIN enrollments e ON e.id=i.enrollment_id
        JOIN invoice_allocations a ON a.invoice_id=i.id AND a.id=? AND a.parent_id=?
        JOIN parent_students ps ON ps.parent_id=a.parent_id AND ps.student_name=i.student_name
        JOIN parent_profiles pp ON pp.id=a.parent_id WHERE i.id=? AND e.id=?
        AND ps.active=1 AND COALESCE(ps.can_view_billing,1)=1 AND COALESCE(pp.active,1)=1""",
        (spec['allocation'], spec['parent'], spec['invoice'], spec['wallet'])).fetchone()
    require(row, 'No guardian billing access')
    fees = cur.execute("""SELECT amount FROM student_ledger WHERE related_invoice_id=?
        AND related_payment_id IS NULL AND entry_type IN ('invoiced_extra_charge','invoiced_last_min_fee')
        AND amount>0""", (spec['invoice'],)).fetchall()
    require(not fees, 'Invoice still contains an extra charge')
    return {'details': invoice_details_html(spec['invoice'], *row[:10]), 'share': str(row[10]),
            'allocation': row[11], 'invoice': row[12]}
