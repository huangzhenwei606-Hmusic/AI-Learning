import ast
from datetime import date, datetime
from html import escape
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from urllib.parse import quote, urlencode


def render_availability(rows, co_teachers=(), location='', teacher_view=False, can_add=True, events=()):
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
    CREATE TABLE studio_locations(id, location_name, active, sort_order);
    CREATE TABLE studio_rooms(id, location_id, room_name, active, sort_order);
    CREATE TABLE schedule(id, lesson_time, duration, status, room_id, classroom, location_id, teacher, lesson_date);
    CREATE TABLE group_session_teachers(schedule_id, teacher_name);
    INSERT INTO studio_locations VALUES(1,'1101 Marlin FC',1,0),(2,'951D Edgewater FC',1,1);
    INSERT INTO studio_rooms VALUES(1,1,'Room 1/ Rehearsal Room',1,0),(2,2,'Room 1/ Rehearsal Room',1,0);
    ''')
    conn.executemany('INSERT INTO schedule VALUES(?,?,?,?,?,?,?,?,?)', [tuple(row)+('2026-12-09',) for row in rows])
    conn.executemany('INSERT INTO group_session_teachers VALUES(?,?)',co_teachers)
    conn.execute('CREATE TABLE event_room_bookings(id,booking_date,start_time,end_time,location_name,status)')
    conn.executemany('INSERT INTO event_room_bookings VALUES(?,?,?,?,?,?)',events)
    fn=next(n for n in ast.parse(Path(__file__).with_name('app.py').read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='room_availability')
    fn.decorator_list=[]
    minute=lambda t:int(t.split(':')[0])*60+int(t.split(':')[1])
    time_text=lambda m:f'{m//60:02}:{m%60:02}'
    scope=dict(ensure_calendar_lesson_panel_schema=lambda:None,require_owner=lambda:not teacher_view,require_teacher=lambda:teacher_view,
        session={'teacher_name':'Viewer'},teacher_has_permission=lambda teacher,permission:can_add if permission=='add_own_schedule' else True,
        hstudio_teacher_dark_shell=lambda teacher,unread,content,**kw:content,
        get_unread_message_count=lambda *a:0,get_missing_homework_count=lambda *a:0,
        request=SimpleNamespace(values={'selected_date':'2026-12-09','start_time':'15:45','duration':'45','location_id':location}),
        date=date,datetime=datetime,sqlite3=SimpleNamespace(connect=lambda _:conn),
        sqlite_table_exists=lambda c,t:bool(c.execute('SELECT name FROM sqlite_master WHERE name=?',(t,)).fetchone()),
        escape=escape,quote=quote,urlencode=urlencode,minutes_from_time_text=minute,time_text_from_minutes=time_text,
        format_display_time=lambda t:datetime.strptime(t,'%H:%M').strftime('%-I:%M%p'),
        format_lesson_time_range=lambda t,d:f'{t}-{time_text(minute(t)+d)}')
    exec(compile(ast.Module(body=[fn],type_ignores=[]),'room_availability','exec'),scope)
    return scope['room_availability']()


class RoomAvailabilityTests(unittest.TestCase):
    def test_room_and_location_names(self):
        html=render_availability([])
        for text in ('class="ra-room-name">Room 1/ Rehearsal Room','class="ra-location-name">1101 Marlin FC','class="ra-location-name">951D Edgewater FC'):
            self.assertIn(text,html)

    def test_primary_secondary_teachers_and_escaping(self):
        html=render_availability([(1,'15:45',45,'scheduled',1,'',1,'Yidan <Sun>')],[(1,'Xu Huang'),(1,'Yidan <Sun>')])
        self.assertIn('In use by: Yidan &lt;Sun&gt;, Xu Huang',html)
        self.assertIn('class="ra-teachers">Yidan &lt;Sun&gt;, Xu Huang</b>',html)
        self.assertNotIn('Yidan <Sun>',html)

    def test_cancelled_teachers_not_shown(self):
        for status in ('cancel_24h','cancelled','excused_24h','teacher_cancelled'):
            html=render_availability([(1,'15:45',45,status,1,'',1,'Cancelled Teacher')])
            self.assertNotIn('Cancelled Teacher',html)

    def test_conflict_and_unassigned(self):
        html=render_availability([(1,'15:45',45,'scheduled',1,'',1,'Yidan Sun'),(2,'16:00',45,'scheduled',1,'',1,'Xu Huang'),(3,'16:00',30,'scheduled',1,'',1,'')])
        self.assertIn('In use by: Yidan Sun, Xu Huang, Teacher not assigned',html)
        self.assertIn('ra-block conflict',html)
        self.assertIn('ra-block booked compact',html)

    def test_teacher_html_hides_names_including_titles_and_labels(self):
        html=render_availability([(1,'15:45',45,'scheduled',1,'',1,'SECRET OTHER TEACHER')],[(1,'SECRET CO TEACHER')],teacher_view=True)
        self.assertNotIn('SECRET',html)
        self.assertIn('Booked',html)

    def test_teacher_quick_add_prefills_only_available_rooms(self):
        html=render_availability([(1,'15:45',45,'scheduled',1,'',1,'SECRET')],teacher_view=True)
        self.assertIn('date=2026-12-09&amp;time=15%3A45&amp;duration=45&amp;room_id=2',html)
        self.assertNotIn('room_id=1"',html)
        self.assertEqual(html.count('>+ Add Lesson</a>'),1)
        self.assertNotIn('In use by:',html)
        self.assertIn('aria-expanded="true" aria-controls="room-day"',html)
        self.assertIn('order:-1;display:block',html)
        self.assertIn('Room list only</button>',html)
        self.assertNotIn('＋加课',html)
        self.assertIn('.teacher-mode .ra-timeline-wrap',html)
    def test_quick_add_requires_permission_and_is_teacher_only(self):
        self.assertNotIn('>+ Add Lesson</a>',render_availability([],teacher_view=True,can_add=False))
        self.assertNotIn('>+ Add Lesson</a>',render_availability([]))
    def test_pending_and_approved_events_mark_room_occupied(self):
        html=render_availability([],teacher_view=True,events=[(1,'2026-12-09','15:30','16:30','951D Edgewater FC · Room 1/ Rehearsal Room','approved')])
        self.assertNotIn('room_id=2"',html)
        self.assertIn('room_id=1"',html)
        html=render_availability([],teacher_view=True,events=[(1,'2026-12-09','15:30','16:30','951D Edgewater FC','rejected')])
        self.assertEqual(html.count('>+ Add Lesson</a>'),2)

    def test_location_filter_excludes_other_teachers(self):
        html=render_availability([(1,'15:45',45,'scheduled',2,'',2,'Other Campus Teacher')],location='1')
        self.assertNotIn('Other Campus Teacher',html)

    def test_adjacent_lesson_not_in_selected_window(self):
        html=render_availability([(1,'15:00',45,'scheduled',1,'',1,'Earlier Teacher')])
        self.assertIn('class="ra-teachers">Earlier Teacher</b>',html)
        self.assertNotIn('In use by:',html)


if __name__=='__main__':
    unittest.main()
