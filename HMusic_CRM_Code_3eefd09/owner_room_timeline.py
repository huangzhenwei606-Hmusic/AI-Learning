"""Owner weekly room allocations; independent of real lesson reservations."""
import json
import re
from pathlib import Path
from datetime import date, datetime
from flask import abort, request, render_template, jsonify
from teacher_room_booking import rooms, occupancy, minute
from owner_room_moves import register_owner_room_moves,revision,LESSON_FIELDS,EVENT_FIELDS


def initialize(c):
    c.execute("CREATE TABLE IF NOT EXISTS owner_room_setup (key TEXT PRIMARY KEY)")
    c.execute("""CREATE TABLE IF NOT EXISTS owner_room_allocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, weekday INTEGER NOT NULL,
        room_id INTEGER NOT NULL, teacher TEXT NOT NULL, start_time TEXT,
        end_time TEXT, version INTEGER NOT NULL DEFAULT 1)""")
    c.execute("SELECT key FROM owner_room_setup WHERE key='fixed-v1'")
    if c.fetchone(): return
    available=rooms(c)
    seed=json.loads(Path(__file__).with_name('owner_room_seed.json').read_text())
    mapping={}
    for code in seed['rooms']:
        campus, number=code.split('_')
        campus=campus.replace(' ','')
        matches=[r for r in available if r['location_name'].replace(' ','').startswith(campus) and re.match(r'Room\s*'+number+r'(?=\D|$)',r['room_name'])]
        if len(matches)!=1: raise ValueError('Fixed room mapping needs review: '+code)
        mapping[code]=matches[0]['id']
    for day, teachers in seed['weekly'].items():
        if day=='Sat': continue
        weekday=['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].index(day)
        for code,teacher in zip(seed['rooms'],teachers):
            if teacher:
                c.execute('INSERT INTO owner_room_allocations(weekday,room_id,teacher) VALUES(?,?,?)',(weekday,mapping[code],teacher))
    c.execute("INSERT INTO owner_room_setup(key) VALUES('fixed-v1')")


def validate(values, available):
    weekday=int(values['weekday']); room_id=int(values['room_id'])
    if weekday not in range(7) or room_id not in {r['id'] for r in available}: raise ValueError('Choose a valid day and room.')
    teacher=str(values.get('teacher','')).strip()
    if not teacher or len(teacher)>120: raise ValueError('Enter a teacher name (up to 120 characters).')
    start=values.get('start_time') or None; end=values.get('end_time') or None
    if bool(start)!=bool(end): raise ValueError('Set both start and end, or leave both empty.')
    if start:
        if not re.fullmatch(r'\d{2}:\d{2}',start) or not re.fullmatch(r'\d{2}:\d{2}',end) or minute(end)<=minute(start): raise ValueError('End time must be after start time.')
    return weekday,room_id,teacher,start,end


def register_owner_room_timeline(app,api):
    register_owner_room_moves(app,api)
    def connect(): return api['sqlite3'].connect('hmusic.db')
    def authorized():
        if not api['require_owner'](): abort(403)
    def prepare():
        api['ensure_location_room_schema']()
        conn=connect()
        try:
            c=conn.cursor()
            if api['using_postgres'](): c.execute('SELECT pg_advisory_xact_lock(73492180)')
            else: c.execute('BEGIN IMMEDIATE')
            initialize(c); conn.commit()
        except Exception: conn.rollback(); raise
        finally: conn.close()
    @app.get('/owner/room_timeline')
    def owner_room_timeline():
        authorized(); prepare()
        return render_template('owner_room_timeline.html',today=api.get('hmusic_today',date.today)().isoformat())
    @app.get('/api/owner/room_timeline')
    def owner_room_timeline_data():
        authorized(); prepare()
        day=date.fromisoformat(request.args.get('date',api.get('hmusic_today',date.today)().isoformat()))
        conn=connect()
        try:
            c=conn.cursor(); available=rooms(c)
            c.execute('SELECT id,weekday,room_id,teacher,start_time,end_time,version FROM owner_room_allocations WHERE weekday=? ORDER BY start_time,id',(day.weekday(),))
            allocations=[dict(zip(('id','weekday','room_id','teacher','start_time','end_time','version'),r)) for r in c.fetchall()]
            # Names are loaded only behind the owner authorization guard.
            c.execute('SELECT id,teacher FROM schedule WHERE lesson_date=?',(day.isoformat(),))
            lesson_teachers={r[0]:[r[1]] if r[1] else [] for r in c.fetchall()}
            c.execute('SELECT id,student_name,course_type_name,is_group,group_student_names,group_name FROM schedule WHERE lesson_date=?',(day.isoformat(),))
            lesson_details={}
            for sid,student,course,is_group,legacy,group_name in c.fetchall():
                grouped=bool(is_group)
                students=[n.strip() for n in (legacy or '').split(',') if n.strip()] if grouped else ([student] if student else [])
                lesson_details[sid]={'students':list(dict.fromkeys(students)),'course':course or '', 'is_group':grouped,'group_name':group_name or ''}
            if api['sqlite_table_exists'](c,'group_schedule_students'):
                c.execute('SELECT r.schedule_id,r.student_name FROM group_schedule_students r JOIN schedule s ON s.id=r.schedule_id WHERE s.lesson_date=? ORDER BY r.id',(day.isoformat(),))
                rosters={}
                for sid,student in c.fetchall():
                    if student and student not in rosters.setdefault(sid,[]): rosters[sid].append(student)
                for sid,students in rosters.items():
                    if sid in lesson_details: lesson_details[sid]['students']=students
            if api['sqlite_table_exists'](c,'group_session_teachers'):
                c.execute('SELECT t.schedule_id,t.teacher_name FROM group_session_teachers t JOIN schedule s ON s.id=t.schedule_id WHERE s.lesson_date=?',(day.isoformat(),))
                for sid,name in c.fetchall():
                    if name and name not in lesson_teachers.setdefault(sid,[]): lesson_teachers[sid].append(name)
            reservations={}
            if api['sqlite_table_exists'](c,'event_room_bookings'):
                c.execute('SELECT id,teacher_name,title FROM event_room_bookings WHERE booking_date=?',(day.isoformat(),))
                reservations={r[0]:{'teacher':r[1] or '', 'title':r[2] or ''} for r in c.fetchall()}
            c.execute('SELECT '+LESSON_FIELDS+' FROM schedule WHERE lesson_date=?',(day.isoformat(),))
            revisions={('lesson',r[0]):revision(r) for r in c.fetchall()}
            if api['sqlite_table_exists'](c,'event_room_bookings'):
                c.execute('SELECT '+EVENT_FIELDS+' FROM event_room_bookings WHERE booking_date=?',(day.isoformat(),))
                revisions.update({('room_booking',r[0]):revision(r) for r in c.fetchall()})
            actual=[]
            for room in available:
                seen=set()
                for hour in range(0,24,4):
                    for item in occupancy(c,room,day.isoformat(),f'{hour:02}:00',240,api['sqlite_table_exists']):
                        key=(item['kind'],item['id'])
                        if key not in seen:
                            names=lesson_teachers.get(item['id'],[]) if item['kind']=='lesson' else []
                            reservation=reservations.get(item['id'],{}) if item['kind']=='room_booking' else {}
                            actual.append(dict(item,revision=revisions.get(key,''),room_id=room['id'],teacher=', '.join(names) if names else reservation.get('teacher',''),title=reservation.get('title',''),**(lesson_details.get(item['id'],{}) if item['kind']=='lesson' else {})))
                            seen.add(key)
            return jsonify(rooms=available,allocations=allocations,actual=actual,weekday=day.weekday())
        finally: conn.close()
    @app.post('/api/owner/room_timeline')
    def owner_room_timeline_save():
        authorized(); prepare(); values=request.get_json() or {}; conn=connect()
        try:
            c=conn.cursor()
            if values.get('action')=='delete':
                c.execute('DELETE FROM owner_room_allocations WHERE id=? AND version=?',(int(values['id']),int(values['version'])))
            else:
                row=validate(values,rooms(c))
                if values.get('id'):
                    c.execute('UPDATE owner_room_allocations SET weekday=?,room_id=?,teacher=?,start_time=?,end_time=?,version=version+1 WHERE id=? AND version=?',row+(int(values['id']),int(values['version'])))
                else:
                    c.execute('INSERT INTO owner_room_allocations(weekday,room_id,teacher,start_time,end_time) VALUES(?,?,?,?,?)',row)
            if c.rowcount!=1: conn.rollback(); return jsonify(error='This arrangement changed. Reload and try again.'),409
            conn.commit(); return jsonify(ok=True)
        except (ValueError,KeyError,TypeError) as exc:
            conn.rollback(); return jsonify(error=str(exc)),400
        finally: conn.close()
