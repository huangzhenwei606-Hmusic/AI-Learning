from datetime import date
import unittest,sqlite3,tempfile
from types import SimpleNamespace
from pathlib import Path
from flask import Flask
from owner_time_off import install_owner_time_off,overlaps
class TestOff(unittest.TestCase):
 def test_flow(self):
  with tempfile.TemporaryDirectory() as d:
   path=str(Path(d)/'db')
   with sqlite3.connect(path) as c:c.executescript("CREATE TABLE teachers(teacher_name,active);INSERT INTO teachers VALUES('Jenny',1);CREATE TABLE teacher_time_off_requests(id INTEGER PRIMARY KEY,teacher_name,start_date,end_date,start_time,end_time,all_day,reason,status,created_at,updated_at);CREATE TABLE schedule(id,status,student_name,teacher,lesson_date,lesson_time,duration);INSERT INTO schedule VALUES(1,'present','Example A','Jenny','2026-12-28','14:00',30);INSERT INTO schedule VALUES(2,'scheduled','Example B','Jenny','2026-12-28','15:00',30);")
   allowed=[True];env=dict(hmusic_today=lambda:date(2026,12,28),require_owner=lambda:allowed[0],ensure_teacher_time_off_schema=lambda:None,sqlite3=SimpleNamespace(connect=lambda _:sqlite3.connect(path)),hmusic_csrf_token=lambda:'test',schedule_has_conflict=lambda *a,**k:{'has_conflict':False},get_available_open_slots=lambda:[dict(teacher='Jenny',slot_date='2026-12-28',slot_time='14:00',duration=30)])
   app=Flask(__name__);install_owner_time_off(app,env);client=app.test_client()
   payload=dict(teacher='Jenny',start_date='2026-12-28',start_time='14:00',end_time='17:00')
   allowed[0]=False;self.assertEqual(client.post('/owner/teacher_time_off',data=payload).status_code,302);allowed[0]=True
   self.assertEqual(client.post('/owner/teacher_time_off',data=dict(payload,start_date='bad')).status_code,400)
   self.assertEqual(client.post('/owner/teacher_time_off',data=payload).location,'/owner/teacher_time_off/1')
   self.assertTrue(env['schedule_has_conflict']('Jenny','','2026-12-28','13:45',duration=30)['has_conflict'])
   self.assertFalse(env['schedule_has_conflict']('Jenny','','2026-12-28','17:00',duration=30)['has_conflict'])
   self.assertEqual(env['get_available_open_slots'](),[])
   with sqlite3.connect(path) as c:self.assertEqual(c.execute('SELECT id,status FROM schedule').fetchall(),[(1,'present'),(2,'scheduled')])
   self.assertEqual(client.get('/owner/teacher_time_off').status_code,200)
   preview=client.get('/owner/teacher_time_off',query_string=dict(payload,preview='1',all_day='0'));self.assertEqual(len(preview.json['lessons']),2)
   self.assertEqual(client.get('/owner/teacher_time_off',query_string={'preview':'1'}).status_code,400)
   self.assertEqual(client.post('/owner/teacher_time_off/1/review',data={'schedule_ids':['1']}).status_code,400)
   self.assertEqual(client.post('/owner/teacher_time_off/1/review',data={'schedule_ids':['2']}).status_code,302)
   with sqlite3.connect(path) as c:self.assertEqual(c.execute('SELECT status FROM schedule WHERE id=2').fetchone()[0],'scheduled')
   client.post('/owner/teacher_time_off',data={'action':'release','id':1});self.assertEqual(len(env['get_available_open_slots']()),1)
 def test_edges(self):
  row=('Jenny','2026-12-28','2026-12-29','14:00','17:00',0)
  self.assertFalse(overlaps(row,'Jenny','2026-12-28','13:30',30));self.assertTrue(overlaps(row,'Jenny','2026-12-29','16:59',30));self.assertFalse(overlaps(row,'Other','2026-12-28','15:00',30))
