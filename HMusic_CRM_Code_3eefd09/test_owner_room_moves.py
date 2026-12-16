import sqlite3
import unittest
from test_owner_room_timeline import TimelineTests
from teacher_room_booking import rooms,occupancy,public_conflicts

class RoomMoveTests(unittest.TestCase):
    get=TimelineTests.get
    def setUp(self):
        TimelineTests.setUp(self)
        c=sqlite3.connect(self.db)
        c.executescript("""ALTER TABLE schedule ADD COLUMN weekday;
        ALTER TABLE schedule ADD COLUMN student_charge_amount;
        ALTER TABLE schedule ADD COLUMN teacher_pay_amount;
        INSERT INTO schedule(id,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher,student_name,course_type_name,student_charge_amount,teacher_pay_amount) VALUES(1,'2026-12-14','16:00',30,'scheduled',1,1,'Room 1/ Piano','1101 Marlin FC','Teacher A','Student A','Piano',65,40);
        CREATE TABLE group_schedule_students(id,schedule_id,student_name);
        INSERT INTO group_schedule_students VALUES(1,1,'Student A');""");c.commit();c.close()
        self.source=next(x for x in self.get()['actual'] if x['id']==1)
        self.payload=dict(kind='lesson',id=1,revision=self.source['revision'],date='2026-12-14',start='17:00',room_id=2)
    tearDown=TimelineTests.tearDown
    def call(self,v):return self.client.post('/api/owner/room_move',json=v)
    def test_preview_then_commit_updates_teacher_source_not_billing_or_roster(self):
        preview=self.call(self.payload);self.assertEqual(preview.status_code,200)
        c=sqlite3.connect(self.db);self.assertEqual(c.execute('SELECT lesson_time FROM schedule WHERE id=1').fetchone()[0],'16:00');c.close()
        p=preview.get_json();self.assertEqual(p['conflicts'],[])
        self.assertEqual(self.call(dict(self.payload,mode='commit',token=p['token'])).status_code,200)
        c=sqlite3.connect(self.db)
        self.assertEqual(c.execute('SELECT teacher,student_name,lesson_time,room_id,location_id,classroom,weekday,student_charge_amount,teacher_pay_amount FROM schedule WHERE id=1').fetchone(),('Teacher A','Student A','17:00',2,1,'Room 2/ Piano','Monday',65,40))
        self.assertEqual(c.execute('SELECT schedule_id FROM group_schedule_students').fetchall(),[(1,)])
        self.assertEqual(c.execute('SELECT COUNT(*) FROM schedule').fetchone()[0],1)
        available={r['id']:r for r in rooms(c.cursor())}
        exists=lambda cur,t:bool(cur.execute('SELECT name FROM sqlite_master WHERE name=?',(t,)).fetchone())
        self.assertEqual(occupancy(c.cursor(),available[1],'2026-12-14','16:00',30,exists),[])
        visible=public_conflicts(occupancy(c.cursor(),available[2],'2026-12-14','17:00',30,exists))
        self.assertEqual(visible,[{'status':'Occupied','date':'2026-12-14','start':'17:00','end':'17:30'}]);c.close()
        h=self.client.get('/api/owner/room_moves').get_json()['records'];self.assertEqual(len(h),1);self.assertFalse(h[0]['ignored'])
    def add_conflict(self,teacher='Other teacher',room=2,time='17:00'):
        c=sqlite3.connect(self.db);c.execute("INSERT INTO schedule(id,lesson_date,lesson_time,duration,status,room_id,location_id,classroom,location,teacher) VALUES(2,'2026-12-14',?,30,'scheduled',?,1,'Room 2/ Piano','1101 Marlin FC',?)",(time,room,teacher));c.commit();c.close()
    def test_conflict_requires_explicit_override_and_audits(self):
        self.add_conflict();p=self.call(self.payload).get_json();self.assertEqual(len(p['conflicts']),1)
        self.assertEqual(self.call(dict(self.payload,mode='commit',token=p['token'])).status_code,409)
        self.assertEqual(self.call(dict(self.payload,mode='commit',token=p['token'],ignore_conflicts=True)).status_code,200)
        h=self.client.get('/api/owner/room_moves').get_json()['records'][0];self.assertTrue(h['ignored']);self.assertEqual(len(h['conflicts']),1)
    def test_teacher_conflict_in_other_room_and_adjacent_not_conflict(self):
        self.add_conflict('Teacher A',3)
        p=self.call(self.payload).get_json();self.assertEqual(p['conflicts'][0]['reason'],'Teacher has another lesson')
        self.assertEqual(self.call(dict(self.payload,start='17:30')).get_json()['conflicts'],[])
    def test_stale_lesson_and_occupancy_changed_require_new_preview(self):
        p=self.call(self.payload).get_json();self.add_conflict()
        self.assertEqual(self.call(dict(self.payload,mode='commit',token=p['token'],ignore_conflicts=True)).status_code,409)
        c=sqlite3.connect(self.db);c.execute("UPDATE schedule SET lesson_time='16:15' WHERE id=1");c.commit();c.close()
        self.assertEqual(self.call(self.payload).status_code,409)
    def test_target_cannot_change_after_preview(self):
        p=self.call(self.payload).get_json()
        self.assertEqual(self.call(dict(self.payload,start='18:00',mode='commit',token=p['token'])).status_code,409)
    def test_owner_only_and_validation(self):
        self.assertEqual(self.call(dict(self.payload,room_id=99999)).status_code,400)
        self.assertEqual(self.call(dict(self.payload,start='23:45')).status_code,400)
        with self.client.session_transaction() as s:s.clear();s['teacher_name']='Teacher A'
        self.assertEqual(self.call(self.payload).status_code,403)
        self.assertEqual(self.client.get('/api/owner/room_moves').status_code,403)
    def test_reminder_hook_runs_in_same_transaction(self):
        called=[]
        self.app.extensions['teacher_schedule_changes']={'capture':lambda c,ids:called.append(ids) or {'before':1},'record':lambda c,b:called.append(b)}
        p=self.call(self.payload).get_json();self.call(dict(self.payload,mode='commit',token=p['token']))
        self.assertEqual(called,[[1],{'before':1}])
    def test_event_reservation_move(self):
        c=sqlite3.connect(self.db);c.executescript("""CREATE TABLE event_room_bookings(id,booking_date,start_time,end_time,location_name,status,teacher_name,title);
        INSERT INTO event_room_bookings VALUES(9,'2026-12-14','18:00','19:00','1101 Marlin FC · Room 1/ Piano','approved','Host A','Recital');""");c.commit();c.close()
        a=next(x for x in self.get()['actual'] if x['kind']=='room_booking')
        v=dict(kind=a['kind'],id=a['id'],revision=a['revision'],date='2026-12-15',start='18:30',room_id=2);p=self.call(v).get_json()
        self.assertEqual(self.call(dict(v,mode='commit',token=p['token'])).status_code,200)
        c=sqlite3.connect(self.db);self.assertEqual(c.execute('SELECT booking_date,start_time,end_time,location_name,title FROM event_room_bookings WHERE id=9').fetchone(),('2026-12-15','18:30','19:30','1101 Marlin FC · Room 2/ Piano','Recital'));c.close()

if __name__=='__main__':unittest.main()
