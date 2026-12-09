import json, sqlite3, tempfile, time, unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from flask import Flask
from school_email_recovery import install_school_email_recovery, fingerprint

class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db';self.calls=[];self.owner=True;self.fail=False
        self.app=Flask(__name__);self.app.secret_key='test';self.app.testing=True
        with sqlite3.connect(self.path) as c:
            c.executescript('''CREATE TABLE school_posts(id,title,status);INSERT INTO school_posts VALUES(5,'Winter','published');
            CREATE TABLE notification_delivery_queue(id INTEGER PRIMARY KEY,destination,title,body,link_url,status,provider_response,channel);
            CREATE TABLE school_email_outbox(post_id,parent_id,queue_id,state);
            CREATE TABLE school_audit(actor,action,target,details,created_at);
            INSERT INTO notification_delivery_queue VALUES(1,'sent@test.com','Winter','Body','/1','sent','','email'),(2,'new@test.com','Winter','Body','/2','unconfirmed','','email'),(3,'new@test.com','Winter','Body','/3','unconfirmed','','email'),(4,'other@test.com','Winter','Body','/4','unconfirmed','','email');
            INSERT INTO school_email_outbox VALUES(5,1,1,'sent'),(5,2,2,'review_required'),(5,3,3,'review_required'),(5,4,4,'review_required');''')
        def send(qid):
            self.calls.append(qid)
            with sqlite3.connect(self.path) as c:c.execute('UPDATE notification_delivery_queue SET status=? WHERE id=?',('failed' if self.fail else 'sent',qid))
            return not self.fail,'SMTP 452 test rejection' if self.fail else 'accepted'
        install_school_email_recovery(self.app,dict(sqlite3=SimpleNamespace(connect=lambda _:sqlite3.connect(self.path)),require_owner=lambda:self.owner,datetime=datetime,send_queued_email_now=send))
        self.client=self.app.test_client();self.url='/owner/school-email-recovery/5'
    def tearDown(self):self.tmp.cleanup()
    def manifest(self):
        with sqlite3.connect(self.path) as c:rows=c.execute('SELECT id,destination,title,body,link_url FROM notification_delivery_queue').fetchall()
        return dict(post_id=5,checked_at=time.time(),evidence='Gmail SENT exact subject and original recipient verified',sent_message_ids=['gmail-sent-1'],sent_destinations=['sent@test.com'],missing=[dict(queue_id=r[0],digest=fingerprint(r[1:])) for r in rows])
    def verify(self,m=None):return self.client.post(self.url,data=dict(action='verify',manifest=json.dumps(m or self.manifest())))
    def send(self):
        class Thread:
            def __init__(self,target,args,**kw):self.target,self.args=target,args
            def start(self):self.target(*self.args)
        with patch('school_email_recovery.threading.Thread',Thread),patch('school_email_recovery.time.sleep'):
            return self.client.post(self.url,data=dict(action='send',confirmed='1'))
    def test_preview_never_sends_and_sent_and_duplicate_addresses_excluded(self):
        self.assertEqual(self.verify().status_code,302);self.assertFalse(self.calls)
        self.send();self.assertEqual(self.calls,[2,4]);self.send();self.assertEqual(self.calls,[2,4])
    def test_first_failure_stops_batch(self):
        self.verify();self.fail=True;self.send();self.assertEqual(self.calls,[2])
    def test_original_content_changed_after_verification_blocks_send(self):
        self.verify()
        with sqlite3.connect(self.path) as c:c.execute("UPDATE notification_delivery_queue SET body='changed' WHERE id IN (2,4)")
        self.send();self.assertFalse(self.calls)
    def test_expired_verification_rejected(self):
        m=self.manifest();m['checked_at']-=901;self.assertEqual(self.verify(m).status_code,400)
    def test_non_owner_cannot_recover(self):
        self.owner=False;self.assertEqual(self.verify().status_code,403)
    def test_marked_sent_after_verification_never_resent(self):
        self.verify()
        with sqlite3.connect(self.path) as c:c.execute("UPDATE notification_delivery_queue SET status='sent' WHERE id IN (2,4)")
        self.send();self.assertFalse(self.calls)
