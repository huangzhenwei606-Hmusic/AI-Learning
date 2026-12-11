import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from flask import Flask, session
from invoice_history import invoice_history, render_history, install_invoice_history, coverage_wording


class InvoiceHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'history.db')
        self.conn = sqlite3.connect(self.path)
        self.conn.executescript('''
        CREATE TABLE invoices(id INTEGER PRIMARY KEY,student_name,amount,charge_lessons,status,created_at,coverage_title,coverage_class,coverage_start,coverage_note,notes);
        CREATE TABLE message_threads(id INTEGER PRIMARY KEY,subject,student_name,related_type,related_id,parent_id);
        CREATE TABLE messages(id INTEGER PRIMARY KEY,thread_id,sender_role,sender_name,recipient_role,body,channel,created_at);
        CREATE TABLE notification_delivery_queue(id INTEGER PRIMARY KEY,user_role,channel,title,body,created_at,sent_at,related_type,related_id,status);
        CREATE TABLE notifications(id INTEGER PRIMARY KEY,user_role,title,body,created_at,related_type,related_id);
        INSERT INTO invoices VALUES(203,'Chloe Dong',1885,10,'paid','2026-10-20','','','','','');
        INSERT INTO invoices VALUES(2030,'Other Student',200,2,'paid','2026-10-20','','','','','');
        ''')
        self.exists = lambda cur, table: bool(cur.execute("SELECT name FROM sqlite_master WHERE name=?", (table,)).fetchone())

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def thread(self, tid=4, iid=203, subject='Tuition Invoice #203 - Chloe Dong', student='Chloe Dong', relation='invoice', parent_id=1):
        self.conn.execute('INSERT INTO message_threads VALUES(?,?,?,?,?,?)',(tid,subject,student,relation,iid,parent_id))

    def message(self, mid=10, tid=4, body='10 lessons starting from 10/18/2026', role='owner', recipient='parent'):
        self.conn.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)',(mid,tid,role,'Manager' if role=='owner' else 'Parent',recipient,body,'in_app','2026-10-20 03:18'))

    def delivery(self, qid=1, iid=203, status='sent', relation='invoice_created', body='Coverage: 10/18/2026–12/20/2026'):
        self.conn.execute('INSERT INTO notification_delivery_queue VALUES(?,?,?,?,?,?,?,?,?,?)',(qid,'parent','email','Original tuition invoice',body,'2026-10-20','2026-10-21',relation,iid,status))

    def data(self):
        return invoice_history(self.conn.cursor(),203,self.exists)

    def test_explicit_relation_loads_original_and_coverage(self):
        self.thread();self.message()
        data=self.data()
        self.assertEqual(data['records'][0]['body'],'10 lessons starting from 10/18/2026')
        self.assertEqual(data['coverage'][0]['text'],'10 lessons starting from 10/18/2026')
        self.assertEqual(data['records'][0]['href'],'/message_thread/4')

    def test_invoice_id_collision_cannot_link_other_thread(self):
        self.thread(iid=2030);self.message()
        self.assertEqual(self.data()['records'],[])

    def test_legacy_requires_exact_number_and_child(self):
        self.thread(iid=None,relation=None);self.message()
        self.thread(tid=5,iid=None,relation=None,subject='Invoice #2030 - Chloe Dong');self.message(mid=11,tid=5,body='WRONG NUMBER')
        self.thread(tid=6,iid=None,relation=None,student='Other Student');self.message(mid=12,tid=6,body='WRONG CHILD')
        self.assertEqual(len(self.data()['records']),1)

    def test_typed_unrelated_record_never_uses_legacy_fallback(self):
        self.thread(relation='lesson',iid=203);self.message()
        self.assertEqual(self.data()['records'],[])

    def test_only_successful_deliveries_shown(self):
        for qid,status in enumerate(('sent','delivered','draft','pending','failed','sending'),1):
            self.delivery(qid=qid,status=status)
        data=self.data()
        self.assertEqual(len(data['records']),2)
        self.assertTrue(all(record['status']=='Sent' for record in data['records']))

    def test_sent_message_delivery_joins_only_linked_messages(self):
        self.thread();self.message();self.delivery(iid=10,relation='message')
        self.delivery(qid=2,iid=999,relation='message',body='NOT THIS INVOICE')
        self.assertEqual(len(self.data()['records']),2)

    def test_parent_reply_displayed_but_not_claimed_as_school_coverage(self):
        self.thread();self.message(body='Starting from 1/1/2027?',role='parent',recipient='owner')
        data=self.data()
        self.assertEqual(len(data['records']),1)
        self.assertEqual(data['coverage'],[])

    def test_manager_reply_to_family_participants_has_coverage(self):
        self.thread();self.message(recipient='participants')
        self.assertEqual(len(self.data()['coverage']),1)
        self.assertEqual(self.data()['records'][0]['source'],'Message record')

    def test_staff_only_participant_reply_is_not_family_coverage(self):
        self.thread(parent_id=None);self.message(recipient='participants')
        self.assertEqual(self.data()['coverage'],[])

    def test_payment_and_due_dates_never_used_as_coverage(self):
        self.thread();self.message(body='Due date: 2026-10-20\nPayment date: 2026-10-26\nAmount: $1885')
        self.assertEqual(self.data()['coverage'],[])

    def test_date_list_and_chinese_wording(self):
        text='Coverage:\n10/18/2026\n10/25/2026\n\nDue date: 2026-10-20'
        self.assertEqual(coverage_wording(text),['Coverage:\n10/18/2026\n10/25/2026'])
        self.assertEqual(coverage_wording('从2026年10月18日开始，共10节课'),['从2026年10月18日开始，共10节课'])

    def test_app_notification_is_available_without_thread(self):
        self.conn.execute("INSERT INTO notifications VALUES(1,'parent','Invoice #203','Coverage starts: 10/18/2026','2026-10-20','invoice_created',203)")
        self.assertEqual(self.data()['coverage'][0]['text'],'Coverage starts: 10/18/2026')

    def test_read_does_not_modify_any_records(self):
        self.thread();self.message();self.conn.commit()
        before=self.conn.total_changes;self.data()
        self.assertEqual(self.conn.total_changes,before)

    def test_missing_history_and_current_fields_are_distinct(self):
        self.conn.execute("UPDATE invoices SET coverage_start='2026-12-01' WHERE id=203")
        html=render_history(self.data())
        self.assertIn('No original message',html)
        self.assertIn('Current invoice fields',html)
        self.assertNotIn('<pre>2026-12-01</pre>',html)

    def test_html_and_links_are_escaped(self):
        self.thread();self.message(body='<script>alert(1)</script>\nCoverage: <b>10/18</b>')
        html=render_history(self.data())
        self.assertNotIn('<script>',html)
        self.assertIn('&lt;script&gt;',html)
        self.assertIn('Open original conversation',html)

    def test_route_owner_only_and_missing_invoice(self):
        self.conn.commit()
        app=Flask(__name__);app.secret_key='test'
        install_invoice_history(app,{'require_owner':lambda:session.get('user_role')=='owner','sqlite3':SimpleNamespace(connect=lambda _:sqlite3.connect(self.path)),'sqlite_table_exists':self.exists})
        client=app.test_client()
        for role in (None,'parent','teacher'):
            with client.session_transaction() as sess:sess['user_role']=role
            self.assertEqual(client.get('/owner/invoice/203').status_code,302)
        with client.session_transaction() as sess:sess['user_role']='owner'
        response=client.get('/owner/invoice/203')
        self.assertEqual(response.status_code,200)
        self.assertIn('no-store',response.headers['Cache-Control'])
        self.assertEqual(client.get('/owner/invoice/999').status_code,404)
        self.assertEqual(client.post('/owner/invoice/203').status_code,405)


if __name__=='__main__':unittest.main()
