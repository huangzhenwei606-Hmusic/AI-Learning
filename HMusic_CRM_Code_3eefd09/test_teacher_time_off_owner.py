from datetime import date
import ast, sqlite3, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from html import escape
from urllib.parse import quote
from flask import Flask, request, redirect
class TimeOffTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.db=str(Path(self.tmp.name)/'db');self.calls=[];self.owner=True
  with sqlite3.connect(self.db) as db:
   db.execute('CREATE TABLE teacher_time_off_requests(id,teacher_name,start_date,end_date,start_time,end_time,all_day,reason,status)');db.execute("INSERT INTO teacher_time_off_requests VALUES(1,'Xu','2026-12-18','2026-12-22','10:00','11:00',1,'Leave','pending')")
   db.execute('CREATE TABLE schedule(id,student_name,teacher,lesson_date,lesson_time,duration,status)');db.executemany('INSERT INTO schedule VALUES(?,?,?,?,?,?,?)',[(1,'A','Xu','2026-12-18','09:45',30,'scheduled'),(2,'B','Other','2026-12-18','10:00',30,'scheduled'),(3,'C','Xu','2026-12-23','10:00',30,'scheduled'),(4,'D','Xu','2026-12-22','10:30',30,'present'),(5,'E','Xu','2026-12-22','11:00',30,'scheduled')])
  def apply(sid,status,**kw):self.calls.append((sid,status));return {'ok':True}
  scope=dict(hmusic_today=lambda:date(2026,12,25),require_owner=lambda:self.owner,redirect=redirect,request=request,ensure_teacher_time_off_schema=lambda:None,sqlite3=SimpleNamespace(connect=lambda _:sqlite3.connect(self.db)),apply_lesson_status=apply,hmusic_queue_teacher_cancel_parent_notice=lambda _:None,escape=escape,quote=quote)
  tree=ast.parse(Path('app.py').read_text());fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='owner_teacher_time_off');fn.decorator_list=[];exec(compile(ast.Module(body=[fn],type_ignores=[]),'app.py','exec'),scope)
  app=Flask(__name__);app.add_url_rule('/off/<int:request_id>',view_func=scope[fn.name],methods=['GET','POST']);self.client=app.test_client()
 def test_filter_and_read_only(self):
  r=self.client.get('/off/1');self.assertEqual(r.status_code,200)
  for sid in [1,5]:self.assertIn(f'value="{sid}"'.encode(),r.data)
  for sid in [2,3,4]:self.assertNotIn(f'value="{sid}"'.encode(),r.data)
  self.assertEqual(self.calls,[])
 def test_reject_tampering_before_changes(self):
  for ids in [['1','2'],['3'],['4'],['999'],['bad'],[]]:self.assertEqual(self.client.post('/off/1',data={'schedule_ids':ids}).status_code,400)
  self.assertEqual(self.calls,[])
 def test_cancel_uses_existing_service(self):
  self.assertEqual(self.client.post('/off/1',data={'schedule_ids':['1','1']}).status_code,302);self.assertEqual(self.calls,[(1,'teacher_cancelled')])
 def test_partial_day(self):
  with sqlite3.connect(self.db) as db:db.execute('UPDATE teacher_time_off_requests SET all_day=0')
  r=self.client.get('/off/1');self.assertIn(b'value="1"',r.data);self.assertNotIn(b'value="5"',r.data)
 def test_permissions_and_missing(self):
  self.assertEqual(self.client.get('/off/99').status_code,404);self.owner=False;self.assertEqual(self.client.get('/off/1').location,'/owner_login')
if __name__=='__main__':unittest.main()
