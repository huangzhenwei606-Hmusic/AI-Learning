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
        c.executescript('CREATE TABLE studio_locations(id INTEGER PRIMARY KEY,location_name,active);CREATE TABLE studio_rooms(id INTEGER PRIMARY KEY,location_id,room_name,active);CREATE TABLE schedule(id INTEGER,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher);')
        for lid,name,count in [(1,'1101 Marlin FC',3),(2,'951D Edgewater FC',3),(3,'951M Edgewater FC',4)]:
            c.execute('INSERT INTO studio_locations VALUES(?,?,1)',(lid,name))
            for i in range(1,count+1):c.execute('INSERT INTO studio_rooms(location_id,room_name,active) VALUES(?,?,1)',(lid,f'Room {i}/ Piano'))
        c.executescript('ALTER TABLE schedule ADD COLUMN student_name;ALTER TABLE schedule ADD COLUMN course_type_name;ALTER TABLE schedule ADD COLUMN is_group;ALTER TABLE schedule ADD COLUMN group_student_names;ALTER TABLE schedule ADD COLUMN group_name;')
        c.commit();c.close()
        self.app=Flask(__name__);self.app.secret_key='test'
        register_owner_room_timeline(self.app,{'sqlite3':SimpleNamespace(connect=lambda _:sqlite3.connect(self.db)),'require_owner':lambda:session.get('owner'),'using_postgres':lambda:False,'ensure_location_room_schema':lambda:None,'sqlite_table_exists':lambda c,t:bool(c.execute('SELECT name FROM sqlite_master WHERE name=?',(t,)).fetchone())})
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
        self.get();c=sqlite3.connect(self.db);c.execute("INSERT INTO schedule(id,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher) VALUES(1,'2026-12-14','16:00',30,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Owner visible teacher')");c.commit();c.close()
        self.assertEqual(len(self.get()['actual']),1)
        self.assertEqual(self.get()['actual'][0]['teacher'],'Owner visible teacher')
        a=self.get()['allocations'][0];a.update(start_time='16:00',end_time='17:00');self.client.post('/api/owner/room_timeline',json=a)
        self.assertEqual(self.get()['actual'][0]['start'],'16:00')

    def test_owner_names_include_group_teachers_and_event_host(self):
        self.get();c=sqlite3.connect(self.db)
        c.executescript("""INSERT INTO schedule(id,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher) VALUES(3,'2026-12-14','17:00',30,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Teacher A');
        CREATE TABLE group_session_teachers(schedule_id,teacher_name);
        INSERT INTO group_session_teachers VALUES(3,'Teacher B');
        CREATE TABLE event_room_bookings(id,booking_date,start_time,end_time,location_name,status,title,teacher_name);
        INSERT INTO event_room_bookings VALUES(9,'2026-12-14','18:00','19:00','1101 Marlin FC · Room 1/ Piano','approved','Recital','Host C');""");c.commit();c.close()
        items=self.get()['actual']
        self.assertEqual(next(x for x in items if x['kind']=='lesson')['teacher'],'Teacher A, Teacher B')
        event=next(x for x in items if x['kind']=='room_booking')
        self.assertEqual((event['teacher'],event['title']),('Host C','Recital'))
        with self.client.session_transaction() as s:s.clear();s['teacher_name']='Teacher A'
        self.assertEqual(self.client.get('/api/owner/room_timeline').status_code,403)

    def test_owner_student_details_private_group_and_legacy(self):
        self.get();c=sqlite3.connect(self.db)
        c.executescript("""INSERT INTO schedule(id,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher,student_name,course_type_name,is_group,group_student_names,group_name)
        VALUES(21,'2026-12-14','16:00',30,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Teacher A','Private student','Violin 30',0,NULL,NULL),
        (22,'2026-12-14','17:00',45,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Teacher B','Class label','Group Piano',1,'Old roster','Circle Piano'),
        (23,'2026-12-14','18:00',45,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Teacher C','Class label','Choir',1,'Legacy A, Legacy B','Choir');
        CREATE TABLE group_schedule_students(id,schedule_id,student_name);
        INSERT INTO group_schedule_students VALUES(1,22,'Group student A'),(2,22,'Group student B');""");c.commit();c.close()
        items={x['id']:x for x in self.get()['actual']}
        self.assertEqual(items[21]['students'],['Private student'])
        self.assertEqual(items[21]['course'],'Violin 30')
        self.assertEqual(items[22]['students'],['Group student A','Group student B'])
        self.assertEqual(items[23]['students'],['Legacy A','Legacy B'])
        with self.client.session_transaction() as s:s.clear();s['teacher_name']='Teacher A'
        denied=self.client.get('/api/owner/room_timeline?date=2026-12-14')
        self.assertEqual(denied.status_code,403)
        self.assertNotIn(b'Private student',denied.data)

if __name__=='__main__':unittest.main()
