"""Private teacher room lookup and transaction-bound conflict acknowledgements."""
import hashlib
import json
import secrets
from datetime import datetime
from functools import wraps
from flask import request, session, render_template, render_template_string, abort
from itsdangerous import URLSafeTimedSerializer, BadSignature

CANCELLED = {'excused','excused_24h','last_min_cancel','teacher_cancelled','cancelled','canceled','deleted'}

def minute(value):
    parsed = datetime.strptime(str(value)[:5], '%H:%M')
    return parsed.hour * 60 + parsed.minute

def stamp(value):
    return f'{value//60:02}:{value%60:02}'

def schema(cursor):
    cursor.execute('''CREATE TABLE IF NOT EXISTS teacher_room_overrides (
        id INTEGER PRIMARY KEY AUTOINCREMENT, acknowledgement TEXT UNIQUE NOT NULL,
        teacher TEXT NOT NULL, payload TEXT NOT NULL, conflicts TEXT NOT NULL,
        schedule_ids TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL)''')

def rooms(cursor):
    cursor.execute('''SELECT r.id,r.location_id,r.room_name,l.location_name
        FROM studio_rooms r JOIN studio_locations l ON l.id=r.location_id
        WHERE COALESCE(r.active,1)=1 AND COALESCE(l.active,1)=1
        ORDER BY l.location_name,r.room_name,r.id''')
    return [dict(zip(('id','location_id','room_name','location_name'),r)) for r in cursor.fetchall()]

def resolve_room(cursor, values):
    available = rooms(cursor)
    room_id = values.get('room_id')
    if room_id:
        hits = [r for r in available if str(r['id']) == str(room_id)]
    else:
        hits = [r for r in available if str(values.get('classroom') or '').strip().casefold() in {r['room_name'].strip().casefold(), (r['location_name']+' · '+r['room_name']).strip().casefold()}
                and (not values.get('location_id') or str(r['location_id']) == str(values['location_id']))
                and (not values.get('location') or r['location_name'].strip().casefold() == str(values['location']).strip().casefold())]
    if len(hits) != 1:
        raise ValueError('Choose a specific active room and location before adding a lesson.')
    return hits[0]

def occupancy(cursor, room, day, start, duration, table_exists):
    """Return internal references, never student names, teacher names, or booking text."""
    begin, end = minute(start), minute(start) + int(duration)
    if not 5 <= int(duration) <= 240 or end > 1440:
        raise ValueError('Choose a duration of 5–240 minutes ending before midnight.')
    cursor.execute('''SELECT id,lesson_time,COALESCE(duration,30),COALESCE(status,'scheduled'),
        COALESCE(room_id,0),COALESCE(location_id,0),COALESCE(classroom,''),COALESCE(location,'')
        FROM schedule WHERE lesson_date=? ORDER BY id''', (day,))
    result = []
    for sid, at, length, status, rid, lid, classroom, location in cursor.fetchall():
        status = str(status).lower().strip()
        if status.startswith('cancel') or status in CANCELLED:
            continue
        same = (int(rid) == int(room['id'])) if rid else (
            classroom.strip().casefold() == room['room_name'].strip().casefold()
            and (not lid or int(lid) == int(room['location_id']))
            and (not location or location.strip().casefold() == room['location_name'].strip().casefold()))
        if not same:
            continue
        try:
            left, right = minute(at), minute(at) + int(float(length))
        except (ValueError,TypeError):
            # A malformed occupied record is not silently advertised as available.
            left,right=0,1440
        if max(begin,left) < min(end,right):
            result.append({'kind':'lesson','id':sid,'date':day,'start':stamp(left),'end':stamp(right),'status':status})
    if table_exists(cursor, 'event_room_bookings'):
        cursor.execute('''SELECT id,start_time,end_time,location_name,status FROM event_room_bookings
            WHERE booking_date=? AND status IN ('pending','approved') ORDER BY id''',(day,))
        for bid,left,right,place,status in cursor.fetchall():
            place = str(place or '').strip().casefold()
            labels={room['room_name'].strip().casefold(),
                    (room['location_name']+' · '+room['room_name']).strip().casefold(),
                    room['location_name'].strip().casefold()}
            if place not in labels:
                continue
            try: lo,hi=minute(left),minute(right)
            except (ValueError,TypeError):lo,hi=0,1440
            if max(begin,lo)<min(end,hi):
                result.append({'kind':'room_booking','id':bid,'date':day,'start':stamp(lo),'end':stamp(hi),'status':status})
    return result

def public_conflicts(items):
    return [{'status':'Occupied','date':x['date'],'start':x['start'],'end':x['end']} for x in items]

def digest(payload,conflicts):
    return hashlib.sha256(json.dumps([payload,conflicts],sort_keys=True,default=str).encode()).hexdigest()

STYLE='''<meta name="viewport" content="width=device-width,initial-scale=1"><style>body{font:14px/1.5 system-ui;background:#f6f7fb;color:#293149;margin:0;padding:22px}main{max-width:1000px;margin:auto}.panel{background:white;border:1px solid #e1e5ef;border-radius:14px;padding:22px;margin:15px 0}button,.button{background:#6550dc;color:white;border:0;border-radius:8px;padding:12px 16px;text-decoration:none;cursor:pointer}input,select{font:inherit;padding:10px;border:1px solid #dce1eb;border-radius:7px;max-width:100%}label{display:block;margin:14px 0}table{border-collapse:collapse;width:100%}td,th{padding:10px;text-align:left;border-bottom:1px solid #e4e7ee}.scroll{overflow:auto}.warning{background:#fff7e6;color:#916c24;padding:14px;border-radius:8px}.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.room{background:white;color:#384059;border:1px solid #dde2ec;text-align:left}.room[aria-pressed=true]{outline:2px solid #8a74db}.muted{color:#7f8799;font-size:12px}@media(max-width:600px){body{padding:14px}.cards{grid-template-columns:1fr}}</style>'''

def register_teacher_room_booking(app, api):
    serializer=URLSafeTimedSerializer(app.secret_key, salt='teacher-room-conflict-v1')
    def identity(permission='add_own_schedule'):
        name,error=api['teacher_api_identity']()
        if error:return None,error
        if not api['teacher_has_permission'](name,permission):
            return None,({'ok':False,'error':'Owner permission required'},403)
        return name,None
    def connect():return api['sqlite3'].connect('hmusic.db')
    exists=api['sqlite_table_exists']

    def prepare(cursor, teacher, student, room, dates, start, duration, values):
        """Called on the SAME transaction that inserts schedule rows."""
        if api.get('using_postgres',lambda:False)():
            # Table locks also serialize legacy/Owner writers that do not use this module.
            cursor.execute('LOCK TABLE schedule IN SHARE ROW EXCLUSIVE MODE')
            if exists(cursor, 'event_room_bookings'):
                cursor.execute('LOCK TABLE event_room_bookings IN SHARE ROW EXCLUSIVE MODE')
        elif not cursor.connection.in_transaction:
            cursor.execute('BEGIN IMMEDIATE')
        schema(cursor)
        conflicts=[]
        for day in dates:
            datetime.strptime(day,'%Y-%m-%d')
            conflicts.extend(occupancy(cursor,room,day,start,duration,exists))
        payload={'teacher':teacher,'student':student,'room_id':room['id'],'room_name':room['room_name'],'location_name':room['location_name'],'dates':dates,'start':start,'duration':int(duration),
                 'course_type_id':str(values.get('course_type_id') or ''),
                 'form':hashlib.sha256(json.dumps(sorted((k,str(v)) for k,v in (values.lists() if hasattr(values,'lists') else values.items()) if k not in ('_csrf_token','csrf_token','room_conflict_token','ignore_room_conflict','room_conflict_note')),default=str).encode()).hexdigest()}
        if not conflicts:return None
        fingerprint=digest(payload,conflicts)
        token=values.get('room_conflict_token') or ''
        valid=False
        try:valid=serializer.loads(token,max_age=900).get('digest')==fingerprint
        except BadSignature:pass
        if str(values.get('ignore_room_conflict') or '')=='1' and valid:
            cursor.execute('SELECT id FROM teacher_room_overrides WHERE acknowledgement=?',(hashlib.sha256(token.encode()).hexdigest(),))
            if cursor.fetchone():raise ValueError('This conflict confirmation was already used. Reload the schedule before retrying.')
            return {'token':token,'payload':payload,'conflicts':conflicts,'note':str(values.get('room_conflict_note') or '')[:1000]}
        token=serializer.dumps({'digest':fingerprint,'nonce':secrets.token_urlsafe(16)})
        return {'warning':True,'token':token,'conflicts':public_conflicts(conflicts)}

    def record(cursor, acknowledgement, ids):
        if not acknowledgement:return
        cursor.execute('''INSERT INTO teacher_room_overrides
            (acknowledgement,teacher,payload,conflicts,schedule_ids,note,created_at) VALUES (?,?,?,?,?,?,?)''',
            (hashlib.sha256(acknowledgement['token'].encode()).hexdigest(),acknowledgement['payload']['teacher'],
             json.dumps(acknowledgement['payload']),json.dumps(acknowledgement['conflicts']),json.dumps(ids),
             acknowledgement['note'],datetime.now().isoformat(timespec='seconds')))

    def warning_response(warning, values, json_mode=False):
        if json_mode:return {'ok':False,'requires_room_confirmation':True,'room_conflict_token':warning['token'],'conflicts':warning['conflicts']},409
        fields=list(values.items(multi=True)) if hasattr(values,'getlist') else list(values.items())
        fields=[(k,v) for k,v in fields if k not in ('_csrf_token','csrf_token','room_conflict_token','ignore_room_conflict','room_conflict_note')]
        # The normal HTML form injector only runs on 200 responses, not this 409.
        if api.get('hmusic_csrf_token'):
            fields.append(('_csrf_token', api['hmusic_csrf_token']()))
        return render_template_string(STYLE+'''<main><section class="panel"><h1>Room occupied — review conflict</h1><p>Choose another room or time, or acknowledge and continue.</p><div class="warning">{% for x in conflicts %}<div>Occupied · {{x.date}} · {{x.start}}–{{x.end}}</div>{% endfor %}</div><form method="post">{% for k,v in fields %}<input type="hidden" name="{{k}}" value="{{v}}">{% endfor %}<input type="hidden" name="room_conflict_token" value="{{token}}"><label><input type="checkbox" name="ignore_room_conflict" value="1" required> I understand the conflict and choose to ignore it.</label><label>Note (optional)<input name="room_conflict_note" maxlength="1000"></label><button>Ignore conflict and continue</button></form><p><a href="/teacher_room_lesson">Change room or time</a></p></section></main>''',fields=fields,token=warning['token'],conflicts=warning['conflicts']),409

    def room_student(cursor, teacher, mode, raw_name):
        """Share the same teacher-scoped resolution at review and confirmation."""
        name = (raw_name or '').strip()
        if not name or mode not in ('room_roster', 'room_typed'):
            raise ValueError('Select a student or enter their full name.')
        if mode == 'room_typed':
            name = ' '.join(name.split())
            if (len(name) > 120 or any(ch in name for ch in '<>\x00')
                    or api['hmusic_clean_student_picker_value'](name) != name):
                raise ValueError('Enter only the student’s full name (up to 120 characters).')
        roster = api['hmusic_teacher_student_rows'](cursor, teacher, include_all=False)
        for row in roster:
            if row[0].casefold() == name.casefold():
                return row[0], False
        if mode != 'room_typed':
            raise ValueError('Choose a student from your list or switch to Type a name.')
        # The CRM links families and credits by name. Never treat a different
        # teacher's student as a new walk-in or disclose their profile.
        cursor.execute("""
            SELECT 1 FROM students WHERE LOWER(TRIM(name)) = LOWER(?)
            UNION ALL SELECT 1 FROM enrollments WHERE LOWER(TRIM(student_name)) = LOWER(?)
            UNION ALL SELECT 1 FROM schedule WHERE LOWER(TRIM(student_name)) = LOWER(?)
            LIMIT 1
        """, (name, name, name))
        if cursor.fetchone():
            raise ValueError('This name needs office review. Check the full name or ask the office to assign the student.')
        return name, True

    @app.route('/api/teacher/room_options', methods=['GET', 'POST'])
    def teacher_room_options():
        teacher,error=identity('view_room_availability')
        if error:return error
        api['ensure_calendar_lesson_panel_schema']()
        conn=connect()
        try:
            values = request.form if request.method == 'POST' else request.args
            c=conn.cursor();day=values.get('date','');start=values.get('time','')
            datetime.strptime(day,'%Y-%m-%d');minute(start)
            student = values.get('student', '')
            temporary = False
            if request.method == 'POST':
                if not api['teacher_has_permission'](teacher,'add_own_schedule'):abort(403)
                try:
                    student, temporary = room_student(c, teacher, values.get('student_mode'), student)
                except ValueError as exc:
                    return {'ok':False, 'error':str(exc)}, 400
            elif student and not api['teacher_can_access_student_record'](c,student,teacher):abort(403)
            c.execute('SELECT duration FROM course_types WHERE id=? AND COALESCE(active,1)=1',(values.get('course_type_id'),))
            course=c.fetchone()
            if not course:raise ValueError('Choose an active course.')
            price=api['get_final_pricing'](student,teacher,values.get('course_type_id')) if student and not temporary else None
            duration=int(price['duration'] if price else course[0]);items=[]
            for room in rooms(c):
                occupied=occupancy(c,room,day,start,duration,exists)
                items.append({**room,'status':'Occupied' if occupied else 'Available','occupied':public_conflicts(occupied)})
            result = {'ok':True,'duration':duration,'rooms':items}
            if request.method == 'POST':
                result.update(student=student, temporary=temporary)
            return result
        except (ValueError,TypeError):return {'ok':False,'error':'Choose a valid date, time, student and course.'},400
        finally:conn.close()

    @app.get('/teacher_room_lesson')
    def teacher_room_lesson():
        teacher,error=identity()
        if error:return error
        if not api['teacher_has_permission'](teacher,'view_room_availability'):abort(403)
        api['ensure_calendar_lesson_panel_schema']()
        conn=connect()
        try:
            c=conn.cursor();students=api['hmusic_teacher_student_rows'](c,teacher,include_all=False)
            c.execute('SELECT id,name,duration FROM course_types WHERE active=1 AND COALESCE(is_group,0)=0 ORDER BY name,duration')
            courses=c.fetchall()
        finally:conn.close()
        today=datetime.now().date().isoformat()
        prefill={'date':today,'time':'16:00','duration':0,'room':None}
        try:
            if request.args.get('date'):prefill['date']=datetime.strptime(request.args['date'],'%Y-%m-%d').date().isoformat()
            if request.args.get('time'):prefill['time']=stamp(minute(request.args['time']))
            if request.args.get('duration'):prefill['duration']=int(request.args['duration'])
            if prefill['duration'] and not 5<=prefill['duration']<=240:raise ValueError()
            if prefill['duration'] and minute(prefill['time'])+prefill['duration']>1440:raise ValueError()
            if request.args.get('room_id'):
                conn=connect()
                try:prefill['room']=resolve_room(conn.cursor(),{'room_id':request.args['room_id']})
                finally:conn.close()
        except (ValueError,TypeError):abort(400)
        return render_template('teacher_room_lesson.html',style=STYLE,students=students,courses=courses,today=today,prefill=prefill)

    @app.get('/owner/room_conflict_overrides')
    def owner_room_conflict_overrides():
        if not api['require_owner']():abort(403)
        conn=connect()
        try:
            c=conn.cursor();schema(c);conn.commit()
            c.execute('SELECT id,teacher,payload,conflicts,schedule_ids,note,created_at FROM teacher_room_overrides ORDER BY id DESC LIMIT 200')
            records=[{'id':r[0],'teacher':r[1],'payload':json.loads(r[2]),'conflicts':json.loads(r[3]),'ids':json.loads(r[4]),'note':r[5],'created':r[6]} for r in c.fetchall()]
        finally:conn.close()
        return render_template_string(STYLE+'''<main><h1>Teacher room conflict overrides</h1><p><a href="/executive_dashboard">Owner dashboard</a></p><div class="scroll panel"><table><tr><th>Recorded</th><th>Teacher / lesson</th><th>Conflicting occupancy</th><th>Note</th></tr>{% for r in records %}<tr><td>#{{r.id}}<br>{{r.created}}</td><td>{{r.teacher}}<br>{{r.payload.student}}<br>{{r.payload.location_name}} / {{r.payload.room_name}} · #{{r.payload.room_id}}<br>{{r.payload.dates|join(', ')}} · {{r.payload.start}} · {{r.payload.duration}}m<br>New schedule IDs {{r.ids|join(', ')}}</td><td>{% for x in r.conflicts %}{{x.date}} {{x.start}}–{{x.end}} · {{x.kind}} #{{x.id}}<br>{% endfor %}</td><td>{{r.note or 'No note'}}</td></tr>{% else %}<tr><td colspan="4">No overrides recorded.</td></tr>{% endfor %}</table></div></main>''',records=records)

    app.extensions['teacher_room_booking']={'prepare':prepare,'record':record,'resolve_room':resolve_room,'warning_response':warning_response,'room_student':room_student}
