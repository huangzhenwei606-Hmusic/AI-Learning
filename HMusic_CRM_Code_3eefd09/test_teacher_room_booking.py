import ast
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from flask import Flask,request,session,redirect
from html import escape
from urllib.parse import urlencode
from werkzeug.datastructures import MultiDict
from owner_time_off import install_owner_time_off
from teacher_room_booking import register_teacher_room_booking,occupancy,rooms,resolve_room,schema

class RoomBookingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.db=str(Path(self.tmp.name)/'test.db')
        self.connect=lambda:sqlite3.connect(self.db)
        c=self.connect();c.executescript('''
        CREATE TABLE studio_locations(id INTEGER PRIMARY KEY,location_name,active);
        CREATE TABLE teacher_time_off_requests(teacher_name,start_date,end_date,start_time,end_time,all_day,status);
        CREATE TABLE students(name TEXT);
        INSERT INTO students VALUES('Own student'),('Other student');
        CREATE TABLE enrollments(student_name TEXT);
        INSERT INTO enrollments VALUES('Other enrollment');
        CREATE TABLE studio_rooms(id INTEGER PRIMARY KEY,location_id,room_name,active);
        INSERT INTO studio_locations VALUES(1,'Campus A',1),(2,'Campus B',1);
        INSERT INTO studio_rooms VALUES(1,1,'Room 1',1),(2,2,'Room 1',1),(3,1,'Event Room',1);
        CREATE TABLE schedule(id INTEGER PRIMARY KEY AUTOINCREMENT,student_name,teacher,classroom,weekday,lesson_time,schedule_type,package_type,start_date,lesson_date,course_type_id,course_type_name,duration,student_billing_method,student_price,teacher_billing_method,teacher_pay,student_charge_amount,teacher_pay_amount,is_group,notes,enrollment_id,status,room_id,location_id,location);
        INSERT INTO schedule(id,student_name,teacher,lesson_date,lesson_time,duration,room_id,location_id,classroom,location,status) VALUES(1,'SECRET CHILD','SECRET TEACHER','2026-12-15','16:00',45,1,1,'Room 1','Campus A','scheduled');
        CREATE TABLE event_room_bookings(id,booking_date,start_time,end_time,location_name,status,title,teacher_name);
        INSERT INTO event_room_bookings VALUES(9,'2026-12-15','16:00','17:00','Event Room','approved','SECRET EVENT','SECRET HOST');
        CREATE TABLE course_types(id INTEGER,name,duration,student_billing_method,student_price,teacher_billing_method,teacher_pay,is_group,active);
        INSERT INTO course_types VALUES(1,'Piano',45,'Per Lesson',60,'Per Lesson',40,0,1);
        ''');c.commit();c.close()
        self.app=Flask(__name__,template_folder=str(Path(__file__).parent/'templates'));self.app.secret_key='test-only'
        self.allowed=True
        def identity():
            if not session.get('teacher_name'):return None,({'ok':False},401)
            return session['teacher_name'],None
        self.exists=lambda c,t:bool(c.execute('SELECT name FROM sqlite_master WHERE name=?',(t,)).fetchone())
        self.api={'teacher_api_identity':identity,'teacher_has_permission':lambda *a:self.allowed,'sqlite3':SimpleNamespace(connect=lambda _:self.connect()),'sqlite_table_exists':self.exists,'using_postgres':lambda:False,'ensure_calendar_lesson_panel_schema':lambda:None,'teacher_can_access_student_record':lambda c,s,t:s=='Own student','get_final_pricing':lambda *a:None,'hmusic_teacher_student_rows':lambda *a,**k:[('Own student',)],'require_owner':lambda:bool(session.get('owner'))}
        self.api.update(ensure_teacher_time_off_schema=lambda:None, schedule_has_conflict=lambda *a:False,
                        get_available_open_slots=lambda:[],
                        hmusic_clean_student_picker_value=lambda s:s.split(' · Parent:')[0].strip(),
                        get_or_create_message_thread=Mock(return_value=42),
                        add_message=Mock(), create_notification=Mock())
        install_owner_time_off(self.app,self.api)
        register_teacher_room_booking(self.app,self.api);self.service=self.app.extensions['teacher_room_booking'];self.client=self.app.test_client()
        with self.client.session_transaction() as s:s['teacher_name']='Teacher A'
    def tearDown(self):self.tmp.cleanup()
    def payload(self):return {'student_name':'Own student','room_id':'1','classroom':'Room 1','lesson_date':'2026-12-15','lesson_time':'16:15','course_type_id':'1','schedule_type':'one_time'}
    def prepare(self,c,values=None,dates=None):
        values=values or self.payload();return self.service['prepare'](c.cursor(),'Teacher A','Own student',resolve_room(c.cursor(),values),dates or ['2026-12-15'],values['lesson_time'],45,values)
    def test_quick_add_prefills_canonical_room_date_and_time(self):
        r=self.client.get('/teacher_room_lesson?date=2026-12-19&time=11:15&duration=45&room_id=2&location=FORGED')
        self.assertEqual(r.status_code,200)
        self.assertIn('Campus B · Room 1',r.text)
        self.assertIn('value="2026-12-19"',r.text)
        self.assertIn('value="11:15"',r.text)
        self.assertNotIn('FORGED',r.text)
        self.assertNotIn('SECRET',r.text)
        self.assertIn('Check &amp; review selected room',r.text)
        self.assertIn('Type a name',r.text)
        self.assertIn('My students',r.text)
        self.assertIn('name="student_mode" value="room_typed"',r.text)
        self.assertIn('name="student_mode" value="room_roster" checked',r.text)
        self.assertNotIn('Other student',r.text)
    def test_no_roster_starts_in_typed_mode(self):
        self.api['hmusic_teacher_student_rows'] = lambda *a, **kw: []
        page = self.client.get('/teacher_room_lesson')
        self.assertIn('value="room_typed" id="manual" checked', page.text)
    def test_quick_add_rejects_invalid_prefill_and_permission(self):
        for query in ['room_id=999','date=bad','time=25:00','duration=-1','time=23:45&duration=45']:
            self.assertEqual(self.client.get('/teacher_room_lesson?'+query).status_code,400)
        self.allowed=False
        self.assertEqual(self.client.get('/teacher_room_lesson?room_id=2').status_code,403)

    def test_live_lookup_redacts_private_fields(self):
        r=self.client.get('/api/teacher/room_options?date=2026-12-15&time=16:15&course_type_id=1&student=Own+student')
        self.assertEqual(r.status_code,200);self.assertNotIn('SECRET',r.text)
        data={r['id']:r for r in r.json['rooms']};self.assertEqual(data[1]['status'],'Occupied');self.assertEqual(data[2]['status'],'Available');self.assertEqual(data[3]['status'],'Occupied')
        self.assertEqual(set(data[1]['occupied'][0]),{'status','date','start','end'})
    def test_permission_and_student_scope(self):
        self.allowed=False;self.assertEqual(self.client.get('/api/teacher/room_options').status_code,403)
        self.allowed=True;self.assertEqual(self.client.get('/api/teacher/room_options?date=2026-12-15&time=16:00&course_type_id=1&student=Other').status_code,403)
        with self.client.session_transaction() as s:s.clear()
        self.assertEqual(self.client.get('/api/teacher/room_options').status_code,401)
    def test_cancelled_and_adjacent(self):
        c=self.connect();r=resolve_room(c.cursor(),{'room_id':1})
        self.assertFalse(occupancy(c.cursor(),r,'2026-12-15','16:45',45,self.exists))
        for status in ['cancelled','cancel_24h','excused_24h','teacher_cancelled','last_min_cancel']:
            c.execute('UPDATE schedule SET status=?',(status,));self.assertFalse(occupancy(c.cursor(),r,'2026-12-15','16:15',45,self.exists))
        c.close()
    def test_room_id_separates_same_named_rooms(self):
        c=self.connect();self.assertEqual(resolve_room(c.cursor(),{'room_id':2})['location_id'],2)
        with self.assertRaises(ValueError):resolve_room(c.cursor(),{'classroom':'Room 1'})
        c.close()
    def test_changed_conflicts_need_fresh_acknowledgement(self):
        c=self.connect();warning=self.prepare(c);c.rollback()
        v={**self.payload(),'ignore_room_conflict':'1','room_conflict_token':warning['token']}
        c.execute("UPDATE schedule SET duration=60 WHERE id=1");c.commit()
        self.assertTrue(self.prepare(c,v)['warning']);c.rollback();c.close()
    def test_forged_token_and_changed_payload(self):
        c=self.connect();v={**self.payload(),'ignore_room_conflict':'1','room_conflict_token':'forged'}
        self.assertTrue(self.prepare(c,v)['warning']);c.rollback()
        warning=self.prepare(c);c.rollback();v.update(room_conflict_token=warning['token'],lesson_time='16:20')
        self.assertTrue(self.prepare(c,v)['warning']);c.rollback();c.close()
    def test_audit_commits_and_rolls_back_with_lesson(self):
        c=self.connect();warning=self.prepare(c);c.rollback()
        v={**self.payload(),'ignore_room_conflict':'1','room_conflict_token':warning['token'],'room_conflict_note':'Confirmed sharing'}
        ack=self.prepare(c,v);self.assertNotIn('warning',ack)
        self.service['record'](c.cursor(),ack,[5]);c.rollback()
        ack=self.prepare(c,v);self.service['record'](c.cursor(),ack,[5]);c.commit()
        r=c.execute('SELECT teacher,note,schedule_ids FROM teacher_room_overrides').fetchone();self.assertEqual(r,('Teacher A','Confirmed sharing','[5]'))
        with self.assertRaises(ValueError):self.prepare(c,v)
        c.rollback();c.close()
    def test_weekly_checks_every_date(self):
        c=self.connect();self.assertTrue(self.prepare(c,dates=['2026-12-08','2026-12-15'])['warning']);c.rollback();c.close()
    def test_owner_audit_denied_to_teacher(self):
        self.assertEqual(self.client.get('/owner/room_conflict_overrides').status_code,403)
        with self.client.session_transaction() as s:s['owner']=True
        self.assertEqual(self.client.get('/owner/room_conflict_overrides').status_code,200)
    def test_web_warning_escapes_preserves_fields_and_requires_ack(self):
        with self.app.test_request_context('/add_schedule',method='POST'):
            response,status=self.service['warning_response']({'token':'abc','conflicts':[{'date':'2026-12-15','start':'16:00','end':'16:45'}]},MultiDict([('student_name','<script>'),('group_student_name','A'),('group_student_name','B')]))
            self.assertEqual(status,409);self.assertNotIn('<script>',response);self.assertIn('&lt;script&gt;',response);self.assertIn('required',response);self.assertEqual(response.count('name="group_student_name"'),2)
    def test_api_real_insert_conflict_and_override(self):
        source=Path(__file__).with_name('app.py').read_text();fn=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='api_teacher_add_schedule');fn.decorator_list=[]
        scope={**self.api,'app':self.app,'request':request,'datetime':datetime,'timedelta':timedelta,'ensure_v18_schema':lambda:None,'hmusic_clean_student_picker_value':lambda x:x,'parse_lesson_time_value':lambda x:True,'calculate_course_amount':lambda method,price,d:price,'auto_link_student_teacher':lambda *a:None,'hmusic_resolve_enrollment_id':lambda *a,**k:1,'hmusic_now':datetime.now,'create_notification':lambda *a,**k:None}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'api-add','exec'),scope)
        self.app.add_url_rule('/api/teacher/add_schedule','test_add',scope['api_teacher_add_schedule'],methods=['POST'])
        p=self.payload();r=self.client.post('/api/teacher/add_schedule',json=p);self.assertEqual(r.status_code,409);self.assertNotIn('SECRET',r.text)
        c=self.connect();self.assertEqual(c.execute('SELECT COUNT(*) FROM schedule').fetchone()[0],1);c.close()
        p.update(ignore_room_conflict='1',room_conflict_token=r.json['room_conflict_token'],room_conflict_note='Shared room')
        r=self.client.post('/api/teacher/add_schedule',json=p);self.assertEqual(r.status_code,200,r.text)
        c=self.connect();self.assertEqual(c.execute('SELECT COUNT(*) FROM schedule').fetchone()[0],2);self.assertEqual(c.execute('SELECT COUNT(*) FROM teacher_room_overrides').fetchone()[0],1);self.assertEqual(c.execute('SELECT room_id,location_id FROM schedule WHERE id=2').fetchone(),(1,1));c.close()
    def test_new_booking_after_warning_requires_new_confirmation(self):
        c=self.connect();warning=self.prepare(c);c.rollback()
        c.execute("INSERT INTO schedule(student_name,teacher,lesson_date,lesson_time,duration,room_id,status) VALUES('NEW SECRET','NEW TEACHER','2026-12-15','16:20',30,1,'scheduled')");c.commit()
        ack=self.prepare(c,{**self.payload(),'ignore_room_conflict':'1','room_conflict_token':warning['token']})
        self.assertTrue(ack['warning']);self.assertEqual(len(ack['conflicts']),2);self.assertNotIn('SECRET',json.dumps(ack));c.rollback();c.close()
    def test_invalid_time_and_inactive_room(self):
        c=self.connect()
        with self.assertRaises(ValueError):occupancy(c.cursor(),resolve_room(c.cursor(),{'room_id':1}),'2026-12-15','23:45',45,self.exists)
        c.execute('UPDATE studio_rooms SET active=0 WHERE id=1')
        with self.assertRaises(ValueError):resolve_room(c.cursor(),{'room_id':1})
        c.rollback();c.close()

    def register_web_add(self):
        c=self.connect()
        for column in ['group_size','group_student_names','billing_decision','custom_lesson_count']:
            c.execute('ALTER TABLE schedule ADD COLUMN '+column)
        c.commit();c.close()
        pricing={'course_id':1,'course_name':'Piano','duration':45,'student_billing_method':'Per Lesson','student_price':60,'teacher_billing_method':'Per Lesson','teacher_pay':40,'student_charge_amount':60,'teacher_pay_amount':40,'is_group':0}
        source=Path(__file__).with_name('app.py').read_text();fn=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='add_schedule');fn.decorator_list=[]
        scope={**self.api,'app':self.app,'request':request,'session':session,'datetime':datetime,'timedelta':timedelta,'redirect':redirect,'urlencode':urlencode,'escape':escape,
               'require_owner':lambda:False,'require_teacher':lambda:True,'ensure_v18_schema':lambda:None,'hmusic_clean_student_picker_value':lambda x:x or '',
               'get_final_pricing':lambda *a,**kw:pricing,'auto_link_student_teacher':Mock(),'hmusic_resolve_enrollment_id':Mock(return_value=1)}
        self.web_scope = scope
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'browser-add','exec'),scope)
        self.app.add_url_rule('/add_schedule','test_web_add',scope['add_schedule'],methods=['POST'])

    def test_browser_add_available_room_saves_one_lesson(self):
        self.register_web_add()
        data = {**self.payload(), 'start_date':'2026-12-27', 'lesson_time':'15:45',
                'package_type':'single', 'billing_decision':'existing_credits',
                'student_mode':'room_roster', 'reviewed_as':'roster'}
        response = self.client.post('/add_schedule', data=data)
        self.assertEqual(response.status_code, 302, response.text)
        self.assertIn('created=1', response.location)
        conn = self.connect()
        self.addCleanup(conn.close)
        rows = conn.execute("""SELECT teacher,lesson_date,lesson_time,duration,location,room_id,status
                              FROM schedule WHERE student_name='Own student'""").fetchall()
        self.assertEqual(rows, [('Teacher A','2026-12-27','15:45',45,'Campus A',1,'scheduled')])
        self.api['create_notification'].assert_not_called()

    def room_review(self, name, mode='room_typed'):
        return self.client.post('/api/teacher/room_options', data={
            'student':name, 'student_mode':mode, 'date':'2026-12-27', 'time':'15:45', 'course_type_id':'1'})

    def manual_form(self, name):
        return {**self.payload(), 'start_date':'2026-12-27', 'lesson_time':'15:45', 'package_type':'single',
                'student_name':name, 'student_mode':'room_typed', 'reviewed_as':'temporary'}

    def test_typed_lesson_review_save_and_notify_office_only(self):
        self.register_web_add()
        name = "  林  O'Neil  "
        review = self.room_review(name)
        self.assertEqual(review.status_code, 200, review.text)
        self.assertTrue(review.json['temporary'])
        self.assertEqual(review.json['student'], "林 O'Neil")
        self.assertEqual(review.json['duration'], 45)
        self.api['create_notification'].assert_not_called()
        response = self.client.post('/add_schedule', data=self.manual_form(name))
        self.assertEqual(response.status_code, 302, response.text)
        self.assertIn('created=1', response.location)
        conn = self.connect()
        self.addCleanup(conn.close)
        row = conn.execute("""SELECT student_name, teacher, room_id, lesson_time, duration, enrollment_id, notes
                              FROM schedule WHERE lesson_date='2026-12-27'""").fetchone()
        self.assertEqual(row[:6], ("林 O'Neil", 'Teacher A', 1, '15:45', 45, None))
        self.assertIn('Temporary', row[6])
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM students').fetchone()[0], 2)
        self.web_scope['auto_link_student_teacher'].assert_not_called()
        self.web_scope['hmusic_resolve_enrollment_id'].assert_not_called()
        self.api['create_notification'].assert_called_once()
        self.assertEqual(self.api['create_notification'].call_args.args[:2], ('owner','owner'))
        self.assertEqual(self.api['add_message'].call_args.args[3], 'owner')

    def test_typed_roster_match_keeps_original_spelling_and_enrollment(self):
        self.register_web_add()
        review = self.room_review(' OWN Student ')
        self.assertFalse(review.json['temporary'])
        self.assertEqual(review.json['student'], 'Own student')
        data = self.manual_form(' OWN Student ')
        self.assertEqual(self.client.post('/add_schedule', data=data).status_code, 409)
        data['reviewed_as'] = 'roster'
        self.assertEqual(self.client.post('/add_schedule', data=data).status_code, 302)
        conn = self.connect()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT student_name,enrollment_id FROM schedule WHERE id>1").fetchall(),
                         [('Own student',1)])
        self.api['create_notification'].assert_not_called()

    def test_manual_review_and_save_reject_other_rosters_and_invalid_names(self):
        self.register_web_add()
        for name in (' ', 'x'*121, '<tag>', 'Other student', 'OTHER enrollment', 'secret child', 'x · Parent: y'):
            with self.subTest(name=name):
                review = self.room_review(name)
                self.assertEqual(review.status_code, 400, review.text)
                self.assertNotIn('SECRET', review.text)
                self.assertEqual(self.client.post('/add_schedule', data=self.manual_form(name)).status_code, 400)
        self.assertEqual(self.room_review('New name','room_roster').status_code, 400)
        self.allowed = False
        self.assertEqual(self.room_review('New name').status_code, 403)
        self.assertEqual(self.client.post('/add_schedule', data=self.manual_form('New name')).status_code, 403)
        self.api['create_notification'].assert_not_called()

    def test_typed_conflict_keeps_student_mode_and_does_not_send_early(self):
        self.register_web_add()
        self.api['hmusic_csrf_token'] = lambda:'current-test-token'
        data = {**self.manual_form('Walk In'), 'start_date':'2026-12-15', 'lesson_time':'16:15'}
        response = self.client.post('/add_schedule',data=data)
        self.assertEqual(response.status_code, 409)
        self.assertIn('name="student_mode" value="room_typed"', response.text)
        self.assertIn('name="_csrf_token" value="current-test-token"', response.text)
        self.assertNotIn('SECRET', response.text)
        self.api['create_notification'].assert_not_called()

    def test_browser_add_conflict_confirmation_creates_audited_lesson(self):
        self.register_web_add()
        data={**self.payload(),'start_date':'2026-12-15','package_type':'single'}
        response=self.client.post('/add_schedule',data=data);self.assertEqual(response.status_code,409,response.text)
        self.assertNotIn('SECRET',response.text)
        import re
        token=re.search(r'name="room_conflict_token" value="([^"]+)"',response.text).group(1)
        data.update(ignore_room_conflict='1',room_conflict_token=token)
        response=self.client.post('/add_schedule',data=data);self.assertEqual(response.status_code,302,response.text)
        c=self.connect();self.assertEqual(c.execute('SELECT COUNT(*) FROM schedule').fetchone()[0],2);self.assertEqual(c.execute('SELECT COUNT(*) FROM teacher_room_overrides').fetchone()[0],1);c.close()

    def test_postgres_guard_locks_both_sources_before_reading(self):
        c=self.connect();statements=[]
        class Cursor:
            def execute(inner,sql,params=()):
                statements.append(sql)
                if sql.startswith('LOCK TABLE'):return
                return cur.execute(sql,params)
            def fetchall(inner):return cur.fetchall()
            def fetchone(inner):return cur.fetchone()
        cur=c.cursor();self.api['using_postgres']=lambda:True
        warning=self.service['prepare'](Cursor(),'Teacher A','Own student',resolve_room(cur,{'room_id':1}),['2026-12-15'],'16:15',45,self.payload())
        self.assertTrue(warning['warning'])
        self.assertEqual(statements[0],'LOCK TABLE schedule IN SHARE ROW EXCLUSIVE MODE')
        self.assertIn('LOCK TABLE event_room_bookings IN SHARE ROW EXCLUSIVE MODE',statements)
        c.rollback();c.close()

    def test_csrf_rotation_and_injected_duplicates_do_not_invalidate_ack(self):
        c=self.connect();values=MultiDict(list(self.payload().items())+[('_csrf_token','first')]);warning=self.prepare(c,values);c.rollback()
        values.setlist('_csrf_token',['new','new']);values['ignore_room_conflict']='1';values['room_conflict_token']=warning['token']
        acknowledgement=self.prepare(c,values);self.assertNotIn('warning',acknowledgement);c.rollback();c.close()
    def test_legacy_full_room_label_resolves_without_ambiguity(self):
        c=self.connect();self.assertEqual(resolve_room(c.cursor(),{'classroom':'Campus B · Room 1'})['id'],2);c.close()

    def test_teacher_page_has_own_students_only(self):
        r=self.client.get('/teacher_room_lesson');self.assertEqual(r.status_code,200);self.assertIn('Own student',r.text);self.assertNotIn('SECRET',r.text)

if __name__=='__main__':unittest.main()
