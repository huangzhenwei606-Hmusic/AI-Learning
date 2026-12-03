import ast
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode
from flask import Flask,request,session,redirect
from invoice_email_review import ensure_schema

class EmailReviewTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.path=Path(self.tmp.name)/'db'
  with self.connect() as c:
   c.executescript('''CREATE TABLE invoices(id INTEGER PRIMARY KEY,student_name,amount,status,charge_lessons,due_date,payment_methods,coverage_title,coverage_class,coverage_start,coverage_note,invoice_type,enrollment_id,payment_reminder_count DEFAULT 0,payment_reminder_sent_at);
   CREATE TABLE invoice_allocations(invoice_id,parent_id,amount,status);
   INSERT INTO invoice_allocations VALUES(326,1,825,'unpaid');
   CREATE TABLE enrollments(id,course_type_name,teacher_name);
   CREATE TABLE parent_profiles(id,parent_name,email,active,phone);
   CREATE TABLE parent_students(id,parent_id,student_name,active);
   CREATE TABLE students(name,parent_email);
   CREATE TABLE notification_delivery_queue(id INTEGER PRIMARY KEY,user_role,user_key,channel,destination,title,body,link_url,related_type,related_id,status,created_at);
   INSERT INTO enrollments VALUES(1,'Private Piano','Teacher');
   INSERT INTO invoices VALUES(326,'Student',825,'unpaid',10,'2026-12-03','ach,zelle','','Piano','2026-12-05','','initial_tuition',1,0,NULL);
   INSERT INTO parent_profiles VALUES(1,'Parent','parent@example.test',1,'+16505550100');
   INSERT INTO parent_students VALUES(1,1,'Student',1);
   INSERT INTO students VALUES('Student','parent@example.test');''')
  self.app=Flask(__name__);self.app.secret_key='test';self.app.testing=True
  self.ns=dict(request=request,session=session,redirect=redirect,urlencode=urlencode,datetime=datetime,
    sqlite3=SimpleNamespace(connect=self.connect),require_owner=lambda:session.get('owner',False),
    ensure_v321_schema=lambda:None,ensure_v33_schema=lambda:None,ensure_student_detail_schema=lambda:None,
    public_url_for=lambda p:'https://example.test'+p,hmusic_money=lambda x:f'{x:.2f}',hmusic_is_real_email=lambda e:'@' in e,
    hmusic_invoice_notice_context=lambda *a:dict(due_date='Dec 3, 2026',lesson_count='10',coverage='Piano from Dec 5'),
    hmusic_render_message_template=lambda k,f,c,fallback:fallback,parent_has_student_permission=lambda *a:True,
    sync_invoice_allocations=Mock(),invoice_document_token=lambda *a:'signed-test',send_queued_email_now=Mock(return_value=(True,'accepted')),
    create_notification=Mock(),get_or_create_message_thread=Mock(return_value=10),add_message=Mock(return_value=20),hmusic_normalize_sms_phone=lambda p:p or None,sms_config_status=lambda:(True,[]),send_queued_sms_now=Mock(return_value=(True,'accepted')),app=self.app)
  node=next(n for n in ast.parse(Path('app.py').read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='send_invoice_payment_reminder');node.decorator_list=[]
  exec(compile(ast.Module(body=[node],type_ignores=[]),'app.py','exec'),self.ns)
  self.app.add_url_rule('/send_invoice_payment_reminder/<int:invoice_id>',view_func=self.ns['send_invoice_payment_reminder'],methods=['GET','POST'])
  self.client=self.app.test_client()
  with self.client.session_transaction() as s:s['owner']=True
 def connect(self,*a):return sqlite3.connect(self.path)
 def rows(self,query,args=()):
  with self.connect() as c:return c.execute(query,args).fetchall()
 def draft(self):
  r=self.client.post('/send_invoice_payment_reminder/326',data={'return_to':'/parent_admin/1'})
  self.assertEqual(r.status_code,200);self.assertIn(b'Email body',r.data)
  return self.rows('SELECT id FROM invoice_email_reviews ORDER BY rowid DESC')[0][0]
 def post(self,rid,action,**kw):return self.client.post('/send_invoice_payment_reminder/326',data=dict(review_id=rid,email_action=action,**kw))
 def reviewed(self,rid):return self.post(rid,'review',email_subject='Reviewed subject',email_body='Reviewed parent email body.')
 def test_new_invoice_initializes_payer_share_before_pdf_preview(self):
  with self.connect() as c:c.execute('DELETE FROM invoice_allocations')
  def initialize(cur,iid,student,amount,status):cur.execute("INSERT INTO invoice_allocations VALUES(?,?,?,'unpaid')",(iid,1,amount))
  def token(cur,iid,pid):
   row=cur.execute('SELECT amount FROM invoice_allocations WHERE invoice_id=? AND parent_id=?',(iid,pid)).fetchone()
   self.assertEqual(row,(825,));return 'signed-test'
  self.ns.update(sync_invoice_allocations=initialize,invoice_document_token=token)
  self.draft();self.assertEqual(self.rows('SELECT amount FROM invoice_allocations'),[(825,)])
  self.assertEqual(self.rows('SELECT * FROM notification_delivery_queue'),[])
 def test_duplicate_contact_uses_actual_assigned_payer_without_merging_accounts(self):
  with self.connect() as c:
   c.execute("INSERT INTO parent_profiles VALUES(2,'Other contact','other@example.test',1,'+16505550101')")
   c.execute("INSERT INTO parent_students VALUES(2,2,'Student',1)")
   c.execute("UPDATE students SET parent_email=''")
  rid=self.draft();self.assertEqual(self.rows('SELECT parent_id,destination FROM invoice_email_reviews WHERE id=?',(rid,)),[(1,'parent@example.test')])
  self.assertEqual(self.rows('SELECT count(*) FROM parent_profiles'),[(2,)])
 def test_split_payer_body_uses_assigned_share(self):
  with self.connect() as c:c.execute('UPDATE invoice_allocations SET amount=400')
  self.draft()
  for text in self.rows('SELECT body,sms_body FROM invoice_email_reviews')[0]:self.assertIn('$400.00',text)
 def test_pdf_preparation_failure_always_closes_database_connection(self):
  from werkzeug.exceptions import NotFound
  closed=[]
  class TrackedConnection(sqlite3.Connection):
   def close(inner):closed.append(True);super().close()
  self.ns['sqlite3']=SimpleNamespace(connect=lambda *a:sqlite3.connect(self.path,factory=TrackedConnection))
  def fail(*args):raise NotFound()
  self.ns['invoice_document_token']=fail
  self.assertEqual(self.client.get('/send_invoice_payment_reminder/326').status_code,404)
  self.assertEqual(len(closed),1);self.ns['send_queued_email_now'].assert_not_called()
 def sms_review(self,rid,email=False):
  return self.post(rid,'review',email_subject='Reminder subject',email_body='Reviewed email body.',sms_body='Reviewed short SMS.',channels_present='1',send_sms='1',**({'send_email':'1'} if email else {}))
 def test_sms_only_review_and_confirmation_do_not_queue_or_send_email(self):
  rid=self.draft();r=self.sms_review(rid)
  self.assertEqual(r.status_code,200);self.assertIn(b'SMS preview',r.data);self.assertIn(b'Confirm and send SMS',r.data)
  self.ns['send_queued_sms_now'].assert_not_called();self.ns['send_queued_email_now'].assert_not_called()
  response=self.post(rid,'confirm_send',send_email='1')
  self.assertEqual(response.status_code,302)
  self.ns['send_queued_email_now'].assert_not_called();self.ns['send_queued_sms_now'].assert_called_once()
  row=self.rows('SELECT channel,destination,body,link_url FROM notification_delivery_queue')[0]
  self.assertEqual(row,('sms','+16505550100','Reviewed short SMS.','https://example.test/parent_invoice/326'))
  self.ns['add_message'].assert_not_called();self.ns['create_notification'].assert_not_called()
  self.assertEqual(self.post(rid,'confirm_send').status_code,409);self.ns['send_queued_sms_now'].assert_called_once()
 def test_both_channels_are_reviewed_and_submit_once(self):
  rid=self.draft();r=self.sms_review(rid,email=True)
  self.assertIn(b'Email HTML preview',r.data);self.assertIn(b'SMS preview',r.data)
  self.post(rid,'confirm_send');self.post(rid,'confirm_send')
  self.ns['send_queued_email_now'].assert_called_once();self.ns['send_queued_sms_now'].assert_called_once()
  self.ns['create_notification'].assert_called_once();self.ns['add_message'].assert_not_called()
  self.assertEqual(self.rows('SELECT channel FROM notification_delivery_queue ORDER BY id'),[('sms',),('email',)])
 def test_channel_changes_require_review_and_confirm_ignores_hidden_channel_tampering(self):
  rid=self.draft();self.reviewed(rid)
  self.post(rid,'confirm_send',send_sms='1',channels_present='1')
  self.ns['send_queued_sms_now'].assert_not_called();self.ns['send_queued_email_now'].assert_called_once()
  rid=self.draft();self.reviewed(rid)
  r=self.post(rid,'review_channels',channels_present='1',send_sms='1')
  self.assertIn(b'Confirm and send SMS',r.data);self.assertEqual(self.rows('SELECT send_email,send_sms FROM invoice_email_reviews WHERE id=?',(rid,)),[(0,1)])
 def test_no_channels_are_rejected_and_email_missing_defaults_to_sms(self):
  rid=self.draft();self.assertEqual(self.post(rid,'review',channels_present='1',email_subject='Subject',email_body='Body').status_code,400)
  with self.connect() as c:c.execute("UPDATE parent_profiles SET email=''")
  rid=self.draft();self.assertEqual(self.rows('SELECT send_email,send_sms FROM invoice_email_reviews WHERE id=?',(rid,)),[(0,1)])
  self.assertEqual(self.post(rid,'review',channels_present='1',send_email='1',email_subject='S',email_body='Body').status_code,400)
 def test_invalid_changed_phone_long_sms_and_missing_provider_never_send(self):
  rid=self.draft()
  self.assertEqual(self.post(rid,'review',channels_present='1',send_sms='1',sms_body='x'*901).status_code,400)
  self.sms_review(rid)
  with self.connect() as c:c.execute("UPDATE parent_profiles SET phone='+16505550102'")
  self.assertEqual(self.post(rid,'confirm_send').status_code,409)
  rid=self.draft();self.sms_review(rid);self.ns['sms_config_status']=lambda:(False,['provider missing'])
  self.assertEqual(self.post(rid,'confirm_send').status_code,503)
  self.ns['send_queued_sms_now'].assert_not_called();self.ns['send_queued_email_now'].assert_not_called()
 def test_initial_click_get_and_review_never_send_or_queue(self):
  self.assertEqual(self.client.get('/send_invoice_payment_reminder/326').status_code,200)
  rid=self.draft();r=self.reviewed(rid)
  self.assertIn(b'Reviewed parent email body.',r.data);self.assertIn(b'parent@example.test',r.data);self.assertIn(b'Invoice #326 PDF',r.data)
  self.assertIn(b'Confirm and send Email',r.data)
  self.assertEqual(self.rows('SELECT * FROM notification_delivery_queue'),[]);self.ns['send_queued_email_now'].assert_not_called()
  self.assertEqual(self.rows('SELECT payment_reminder_count FROM invoices'),[(0,)])
 def test_only_reviewed_stored_content_sends_and_duplicate_confirm_is_blocked(self):
  rid=self.draft();self.assertEqual(self.post(rid,'confirm_send').status_code,409)
  self.reviewed(rid);self.assertEqual(self.post(rid,'confirm_send',email_body='Tampered hidden body').status_code,302)
  self.ns['send_queued_email_now'].assert_called_once()
  row=self.rows('SELECT destination,title,body FROM notification_delivery_queue')[0]
  self.assertEqual(row[:2],('parent@example.test','Reviewed subject'));self.assertIn('Reviewed parent email body.',row[2]);self.assertNotIn('Tampered',row[2]);self.assertIn('/invoice-share/signed-test/invoice.pdf',row[2])
  self.assertEqual(self.post(rid,'confirm_send').status_code,409);self.ns['send_queued_email_now'].assert_called_once()
 def test_changed_invoice_recipient_and_expiry_require_new_review(self):
  for sql in ("UPDATE invoices SET amount=900", "UPDATE parent_profiles SET email='new@example.test'",'UPDATE invoice_email_reviews SET expires_at=0'):
   with self.subTest(sql=sql):
    rid=self.draft();self.reviewed(rid)
    with self.connect() as c:c.execute(sql)
    self.assertEqual(self.post(rid,'confirm_send').status_code,409)
  self.ns['send_queued_email_now'].assert_not_called()
 def test_revoked_permission_paid_and_other_owner_are_blocked(self):
  rid=self.draft();self.reviewed(rid)
  self.ns['parent_has_student_permission']=lambda *a:False
  self.assertEqual(self.post(rid,'confirm_send').status_code,403)
  self.ns['parent_has_student_permission']=lambda *a:True
  with self.client.session_transaction() as s:s['invoice_email_review_key']='different-owner'
  self.assertEqual(self.post(rid,'confirm_send').status_code,409)
  with self.connect() as c:c.execute("UPDATE invoices SET status='paid'")
  self.assertEqual(self.post(rid,'confirm_send').status_code,302)
  self.ns['send_queued_email_now'].assert_not_called()
 def test_non_owner_and_invalid_subject_cannot_send(self):
  rid=self.draft();self.assertEqual(self.post(rid,'review',email_subject='Bad\nheader',email_body='Body').status_code,400)
  with self.client.session_transaction() as s:s.clear()
  self.assertEqual(self.post(rid,'confirm_send').status_code,302);self.ns['send_queued_email_now'].assert_not_called()

if __name__=='__main__':unittest.main()
