import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from flask import Flask,session
from owner_room_timeline import initialize,validate,register_owner_room_timeline

class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.db=str(Path(self.tmp.name)/'test.db')
        c=sqlite3.connect(self.db)
        c.executescript('CREATE TABLE studio_locations(id INTEGER PRIMARY KEY,location_name,active);CREATE TABLE studio_rooms(id INTEGER PRIMARY KEY,location_id,room_name,active);CREATE TABLE schedule(id INTEGER,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location);')
        for lid,name,count in [(1,'1101 Marlin FC',3),(2,'951D Edgewater FC',3),(3,'951M Edgewater FC',4)]:
            c.execute('INSERT INTO studio_locations VALUES(?,?,1)',(lid,name))
            for i in range(1,count+1):c.execute('INSERT INTO studio_rooms(location_id,room_name,active) VALUES(?,?,1)',(lid,f'Room {i}/ Piano'))
        c.commit();c.close()
        self.app=Flask(__name__);self.app.secret_key='test'
        register_owner_room_timeline(self.app,{'sqlite3':SimpleNamespace(connect=lambda _:sqlite3.connect(self.db)),'require_owner':lambda:session.get('owner'),'using_postgres':lambda:False,'ensure_location_room_schema':lambda:None,'sqlite_table_exists':lambda c,t:False})
        self.client=self.app.test_client()
        with self.client.session_transaction() as s:s['owner']=True
    def tearDown(self):self.tmp.cleanup()
    def get(self,day='2026-12-14'):return self.client.get('/api/owner/room_timeline?date='+day).get_json()
    def test_fixed_seed_and_no_times(self):
        d=self.get();self.assertEqual(len(d['allocations']),9);self.assertTrue(all(a['start_time'] is None for a in d['allocations']))
        self.assertEqual(len(self.get()['allocations']),9)
        self.assertEqual(self.get('2026-12-19')['allocations'],[])
        for day,count in [('2026-12-15',8),('2026-12-16',7),('2026-12-17',9),('2026-12-18',10),('2026-12-20',10)]:self.assertEqual(len(self.get(day)['allocations']),count)
    def test_edit_multiple_slots_stale_delete_no_reseed(self):
        a=self.get()['allocations'][0];a.update(start_time='15:00',end_time='16:00');self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,200)
        self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,409)
        b=dict(a);b.pop('id');b.pop('version');b['teacher']='Second teacher';b.update(start_time='16:00',end_time='17:00');self.assertEqual(self.client.post('/api/owner/room_timeline',json=b).status_code,200)
        a['version']=2;a['action']='delete';self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,200)
        self.assertFalse(any(x['id']==a['id'] for x in self.get()['allocations']))
    def test_invalid_and_owner_permissions(self):
        a=self.get()['allocations'][0];a.update(start_time='17:00',end_time='16:00');self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,400)
        a.update(start_time='15:00',end_time=None);self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,400)
        with self.client.session_transaction() as s:s.clear();s['teacher_name']='Teacher'
        self.assertEqual(self.client.get('/api/owner/room_timeline').status_code,403)
        self.assertEqual(self.client.post('/api/owner/room_timeline',json=a).status_code,403)
    def test_page_has_csrf_injection_anchor(self):
        self.assertIn(b"</head>",self.client.get("/owner/room_timeline").data)

    def test_actual_lessons_unchanged(self):
        self.get();c=sqlite3.connect(self.db);c.execute("INSERT INTO schedule VALUES(1,'2026-12-14','16:00',30,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC')");c.commit();c.close()
        self.assertEqual(len(self.get()['actual']),1)
        a=self.get()['allocations'][0];a.update(start_time='16:00',end_time='17:00');self.client.post('/api/owner/room_timeline',json=a)
        self.assertEqual(self.get()['actual'][0]['start'],'16:00')

if __name__=='__main__':unittest.main()
