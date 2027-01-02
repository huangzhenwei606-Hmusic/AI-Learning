"""Synthetic fixture. No network, production database or customer contact details."""
import ast
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest

from invoice_payment_ui import invoice_details_html
import hashlib
import invoice_correction as service
from invoice_correction import correct, docs

SPEC = dict(invoice=901, wallet=301, allocation=401, parent=501, fee=601,
            fee_amount=70.0, total=700, minutes=45, start='2038-01-03', room=10, time='11:00',
            ids=[*range(701, 707), *range(711, 715)],
            course='10 private lessons with Tutor, 45 minutes each at $70.00',
            prefix='Synthetic invoice.', fee_text='Synthetic adjustment', reason='Settled.')
OLD_NOTES = 'Synthetic invoice. Added invoice add-on(s): Additional charge: Synthetic adjustment ($70.00).'


@pytest.fixture(autouse=True)
def fixture_approval(monkeypatch):
    monkeypatch.setattr(service, 'APPROVAL', hashlib.sha256(json.dumps(SPEC, sort_keys=True).encode()).hexdigest())
    key = f"{SPEC['invoice']}|{SPEC['course']}"
    monkeypatch.setattr(docs, 'CORRECTED_COVERAGE', hashlib.sha256(key.encode()).hexdigest())



@pytest.fixture
def conn():
    c = sqlite3.connect(':memory:')
    c.executescript("""
        CREATE TABLE invoices(id,student_name,notes,coverage_class,coverage_note,enrollment_id,
            amount,subtotal_amount,charge_lessons,status,paid_at,credits_applied,discount_amount,
            coverage_start,package_options,stripe_checkout_session_id,stripe_payment_intent_id,
            autopay_status,created_at,due_date,coverage_title,invoice_type);
        CREATE TABLE invoice_allocations(id,invoice_id,parent_id,amount,status,paid_at,lock_token,
            stripe_checkout_session_id,stripe_payment_intent_id,payment_method);
        CREATE TABLE student_ledger(id,entry_type,amount,description,waived_at,student_name,
            related_payment_id,related_schedule_id,related_invoice_id,created_at);
        CREATE TABLE enrollments(id,student_name,teacher_name,course_type_name,duration,
            auto_renew_enabled,status,course_type_id);
        CREATE TABLE schedule(id,student_name,lesson_date,teacher,course_type_name,room_id,
            lesson_time,duration,student_charge_amount,status,billing_decision,auto_invoice_enabled,
            enrollment_id,course_type_id);
        CREATE TABLE school_audit(actor,action,target,details,created_at);
        CREATE TABLE parent_profiles(id,parent_name);
        CREATE TABLE payments(related_invoice_id);
        CREATE TABLE quick_payment_links(invoice_id);
        CREATE TABLE family_payment_items(invoice_id);
        CREATE TABLE invoice_autopay_queue(invoice_id);
        INSERT INTO parent_profiles VALUES(501,'Guardian');
        INSERT INTO payments VALUES(100);
        INSERT INTO enrollments VALUES(301,'Student','Tutor','Private Lesson',30,0,'active',1);
        INSERT INTO invoice_allocations VALUES(401,901,501,700,'unpaid',NULL,NULL,NULL,NULL,NULL);
        INSERT INTO student_ledger VALUES(601,'invoiced_extra_charge',70.0,
            'Synthetic adjustment | Added to invoice #901',
            NULL,'Student',NULL,NULL,901,'2037-12-31');
    """)
    c.execute("""INSERT INTO invoices VALUES(901,'Student',?,
        '10 private lessons with Tutor, 45 minutes each at $70.00','Semester 1 is paid in full.',
        301,700,700,10,'unpaid',NULL,0,0,'2038-01-03',NULL,NULL,NULL,NULL,
        '2037-12-31','2037-12-31','Semester 2','initial_tuition')""",
        (OLD_NOTES,))
    for i, sid in enumerate([*range(701, 707), *range(711, 715)]):
        c.execute("""INSERT INTO schedule VALUES(?,'Student',?,'Tutor','Private Lesson',
            10,'11:00',45,70.0,'scheduled','existing_credits',0,?,?)""",
            (sid, (date(2038, 1, 3) + timedelta(weeks=i)).isoformat(),
             301 if i < 6 else None, 1 if i < 6 else 2))
    c.commit()
    yield c
    c.close()


def snapshot(c):
    return list(c.iterdump())


def test_preflight_and_apply(conn):
    cur = conn.cursor()
    old = docs.invoice_document(cur, 901, 501)
    assert old['lines'][0]['duration'] == 30 and len(old['lines']) == 2
    old_id, old_pdf = docs.save_document(cur, old)
    conn.commit()
    before = snapshot(conn)
    correct(conn, 'operator', SPEC)
    assert snapshot(conn) == before
    correct(conn, 'operator', SPEC, True)
    doc = docs.invoice_document(cur, 901, 501)
    assert len(doc['lines']) == 1 and doc['total'] == 700 and not doc['paid']
    line, = doc['lines']
    assert line['duration'] == 45 and line['amount'] / line['lessons'] == 70.0
    html = invoice_details_html(901, 10, 700, course=line['course'], note=line['note'])
    assert all(x in html for x in ('45 minutes', '10 lessons × $70.00', '$700.00'))
    assert 'Additional charge' not in html
    new_id, pdf = docs.save_document(cur, doc)
    assert new_id != old_id and pdf != old_pdf
    assert docs.save_document(cur, old) == (old_id, old_pdf)
    assert cur.execute('SELECT count(*) FROM billing_document_versions').fetchone() == (2,)
    assert cur.execute('SELECT duration FROM enrollments').fetchone() == (30,)
    assert cur.execute('SELECT * FROM payments').fetchall() == [(100,)]
    assert cur.execute('SELECT entry_type,amount,related_invoice_id FROM student_ledger').fetchall() == [
        ('voided_extra_charge', 70.0, 901)]
    actor, details = cur.execute('SELECT actor,details FROM school_audit').fetchone()
    assert actor == 'operator' and json.loads(details)['previous_ledger'][1] == 'invoiced_extra_charge'
    conn.commit()
    after = snapshot(conn)
    with pytest.raises(ValueError):
        correct(conn, 'operator', SPEC, True)
    assert after == snapshot(conn)


def test_pdf_text(conn):
    reader = pytest.importorskip('pypdf').PdfReader
    correct(conn, 'operator', SPEC, True)
    cur = conn.cursor()
    _, pdf = docs.save_document(cur, docs.invoice_document(cur, 901, 501))
    text = ' '.join(' '.join(p.extract_text() for p in reader(BytesIO(pdf)).pages).split())
    assert all(x in text for x in ('45 min', '$70.00', '$700.00', 'Unpaid'))
    assert all(x not in text for x in ('30 min', 'Additional charge', '630.00'))


@pytest.mark.parametrize('sql', [
    "UPDATE invoices SET status='paid'",
    "UPDATE invoice_allocations SET lock_token='busy'",
    "UPDATE schedule SET auto_invoice_enabled=1 WHERE id=711",
    "UPDATE schedule SET duration=30 WHERE id=701",
    "INSERT INTO payments VALUES(901)",
    "INSERT INTO invoice_autopay_queue VALUES(901)",
    "INSERT INTO family_payment_items VALUES(901)",
    "INSERT INTO quick_payment_links VALUES(901)",
    "UPDATE student_ledger SET amount=100",
    "UPDATE invoices SET notes=notes || ' other change'",
])
def test_drift_aborts(conn, sql):
    conn.execute(sql)
    conn.commit()
    before = snapshot(conn)
    with pytest.raises(ValueError):
        correct(conn, 'operator', SPEC, True)
    assert snapshot(conn) == before


def test_renderer_failure_rolls_back(conn):
    before = snapshot(conn)
    with patch.object(docs, 'build_pdf', side_effect=RuntimeError('failed')):
        with pytest.raises(RuntimeError):
            correct(conn, 'operator', SPEC, True)
    assert snapshot(conn) == before


def test_deployed_attendance_fallback(conn):
    source = Path(__file__).with_name('app.py').read_text()
    funcs = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)
             and n.name in ('hmusic_attendance_enrollment', 'invoice_credit_to_grant')]
    ns = {}
    exec(compile(ast.Module(funcs, type_ignores=[]), 'app.py', 'exec'), ns)
    assert ns['invoice_credit_to_grant'](conn.cursor(), 901, 10, 'initial_tuition') == 10
    conn.execute('UPDATE invoices SET credits_applied=1')
    assert ns['invoice_credit_to_grant'](conn.cursor(), 901, 10, 'initial_tuition') == 0
    for sid in range(711, 715):
        assert ns['hmusic_attendance_enrollment'](conn.cursor(), sid, 'Student') == 301


def test_owner_gate(conn, monkeypatch):
    import invoice_correction as service
    from flask import Flask, session
    app = Flask(__name__)
    app.secret_key = 'test-only'
    monkeypatch.setattr(service.db, 'using_postgres', lambda: True)
    class TestConnection:
        def __init__(self, _):
            pass

        def execute(self, *args):
            return conn.execute(*args)

        def rollback(self):
            conn.rollback()

        def close(self):
            pass
    monkeypatch.setattr(service.db, 'PostgresConnection', TestConnection)
    conn.executescript("""CREATE TABLE users(username,role,must_change_password);
        INSERT INTO users VALUES('operator','owner',0);""")
    calls = []
    monkeypatch.setattr(service, 'correct', lambda c, actor, spec, apply: calls.append((actor, apply)))
    with app.test_request_context('/', method='POST', json={'mode': service.ACTION, 'actor': 'fake', 'spec': SPEC}):
        assert service.owner_request(lambda: False, lambda: True)[1] == 403
        session['username'] = 'operator'
        assert service.owner_request(lambda: True, lambda: False)[1] == 403
        assert service.owner_request(lambda: True, lambda: True)[1] == 409
        assert not calls
        session[service.ACTION] = ['operator', 1]
        assert service.owner_request(lambda: True, lambda: True)[1] == 409
        from time import time
        session[service.ACTION] = ['operator', time()]
        service.owner_request(lambda: True, lambda: True)
        assert calls == [('operator', True)]
        assert service.owner_request(lambda: True, lambda: True)[1] == 409


def test_owner_preview(conn):
    from invoice_correction import parent_details
    conn.executescript("""ALTER TABLE invoices ADD COLUMN discount_code;
        ALTER TABLE parent_profiles ADD COLUMN active DEFAULT 1;
        CREATE TABLE parent_students(parent_id, student_name, active, can_view_billing);
        INSERT INTO parent_students VALUES(501,'Student',1,1);""")
    with pytest.raises(ValueError):
        parent_details(conn.cursor(), SPEC)
    correct(conn, 'operator', SPEC, True)
    assert '10 lessons × $70.00' in parent_details(conn.cursor(), SPEC)['details']
    conn.execute('UPDATE parent_students SET can_view_billing=0')
    with pytest.raises(ValueError):
        parent_details(conn.cursor(), SPEC)

def test_different_manifest_is_rejected(conn):
    before = snapshot(conn)
    with pytest.raises(ValueError, match='Unapproved'):
        correct(conn, 'operator', dict(SPEC, invoice=902), True)
    assert snapshot(conn) == before
