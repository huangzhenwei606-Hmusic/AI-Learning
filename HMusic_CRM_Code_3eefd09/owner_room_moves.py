"""Owner-only, previewed room moves that update the canonical schedule rows."""
import hashlib
import json
from datetime import date,datetime,timezone
from flask import abort,request,jsonify,session
from itsdangerous import URLSafeTimedSerializer,BadSignature
from teacher_room_booking import rooms,occupancy,minute,stamp,CANCELLED

LESSON_FIELDS='id,lesson_date,lesson_time,duration,room_id,location_id,classroom,location,teacher,status,student_name'
EVENT_FIELDS='id,booking_date,start_time,end_time,location_name,status,teacher_name,title'

def revision(row):
    return hashlib.sha256(json.dumps(list(row),default=str,ensure_ascii=False).encode()).hexdigest()

def schema(c):
    c.execute('''CREATE TABLE IF NOT EXISTS owner_room_moves (
      id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,record_id INTEGER NOT NULL,
      actor TEXT NOT NULL,before_json TEXT NOT NULL,after_json TEXT NOT NULL,
      conflicts_json TEXT NOT NULL,ignored INTEGER NOT NULL,created_at TEXT NOT NULL)''')

def register_owner_room_moves(app,api):
    signer=URLSafeTimedSerializer(app.secret_key,salt='owner-room-move-v1')
    def guard():
        if not api['require_owner']():abort(403)
    def connect():return api['sqlite3'].connect('hmusic.db')
    @app.get('/api/owner/room_moves')
    def owner_room_move_history():
        guard();conn=connect()
        try:
            c=conn.cursor();schema(c);conn.commit()
            c.execute('SELECT id,kind,record_id,actor,before_json,after_json,conflicts_json,ignored,created_at FROM owner_room_moves ORDER BY id DESC LIMIT 100')
            return jsonify(records=[dict(id=r[0],kind=r[1],record_id=r[2],actor=r[3],before=json.loads(r[4]),after=json.loads(r[5]),conflicts=json.loads(r[6]),ignored=bool(r[7]),created_at=r[8]) for r in c.fetchall()])
        finally:conn.close()
    @app.post('/api/owner/room_move')
    def owner_room_move():
        guard();v=request.get_json(silent=True) or {};conn=connect()
        try:
            c=conn.cursor()
            if api['using_postgres']():
                c.execute('LOCK TABLE schedule IN SHARE ROW EXCLUSIVE MODE')
                if api['sqlite_table_exists'](c,'event_room_bookings'):c.execute('LOCK TABLE event_room_bookings IN SHARE ROW EXCLUSIVE MODE')
            else:c.execute('BEGIN IMMEDIATE')
            kind=v.get('kind');rid=int(v['id'])
            if kind=='lesson':
                c.execute('SELECT '+LESSON_FIELDS+' FROM schedule WHERE id=?',(rid,));row=c.fetchone()
                if not row:return jsonify(error='Lesson no longer exists.'),404
                old=dict(date=row[1],start=row[2],duration=int(row[3] or 30),room_id=row[4],location=row[7],room=row[6],teacher=row[8],student=row[10])
                status=str(row[9] or '').lower().strip()
            elif kind=='room_booking':
                c.execute('SELECT '+EVENT_FIELDS+' FROM event_room_bookings WHERE id=?',(rid,));row=c.fetchone()
                if not row:return jsonify(error='Reservation no longer exists.'),404
                old=dict(date=row[1],start=row[2],duration=minute(row[3])-minute(row[2]),room_id=None,location='',room=row[4],teacher=row[6],title=row[7]);status=str(row[5] or '').lower().strip()
            else:raise ValueError('Choose a lesson or reservation.')
            if status.startswith('cancel') or status in CANCELLED:raise ValueError('Cancelled records cannot be moved.')
            old['end']=stamp(minute(old['start'])+old['duration'])
            rev=revision(row)
            if rev!=v.get('revision'):return jsonify(error='This record changed. Refresh the timeline and try again.'),409
            target_date=date.fromisoformat(str(v['date'])).isoformat();start=str(v['start']);begin=minute(start);duration=old['duration']
            if len(start)!=5 or duration<=0 or begin+duration>1440:raise ValueError('Choose a valid time ending before midnight.')
            available=rooms(c);room=next((r for r in available if r['id']==int(v['room_id'])),None)
            if not room:raise ValueError('Choose an active room.')
            conflicts=[];seen=set()
            for offset in range(0,duration,240):
                for item in occupancy(c,room,target_date,stamp(begin+offset),min(240,duration-offset),api['sqlite_table_exists']):
                    key=(item['kind'],item['id'])
                    if key==(kind,rid) or key in seen:continue
                    seen.add(key);conflicts.append(dict(item,reason='Room occupied'))
            if kind=='lesson':
                teacher_names={str(old['teacher'] or '').strip()}
                if api['sqlite_table_exists'](c,'group_session_teachers'):
                    c.execute('SELECT teacher_name FROM group_session_teachers WHERE schedule_id=?',(rid,));teacher_names.update(str(x[0]).strip() for x in c.fetchall() if x[0])
                teacher_names.discard('')
                c.execute('SELECT id,teacher,lesson_time,duration,status FROM schedule WHERE lesson_date=?',(target_date,))
                daily=c.fetchall();extra={}
                if api['sqlite_table_exists'](c,'group_session_teachers'):
                    c.execute('SELECT t.schedule_id,t.teacher_name FROM group_session_teachers t JOIN schedule s ON s.id=t.schedule_id WHERE s.lesson_date=?',(target_date,))
                    for sid,name in c.fetchall():extra.setdefault(sid,set()).add(str(name or '').strip())
                for sid,name,at,length,state in daily:
                    state=str(state or '').lower()
                    if sid==rid or state.startswith('cancel') or state in CANCELLED or not teacher_names.intersection({str(name or '').strip()}|extra.get(sid,set())):continue
                    try:left=minute(at);right=left+int(length or 30)
                    except (ValueError,TypeError):left,right=0,1440
                    key=('lesson',sid)
                    if max(begin,left)<min(begin+duration,right) and key not in seen:
                        seen.add(key);conflicts.append(dict(kind='lesson',id=sid,date=target_date,start=stamp(left),end=stamp(right),reason='Teacher has another lesson'))
            conflicts.sort(key=lambda x:(x['kind'],x['id']))
            after=dict(old,date=target_date,start=start,end=stamp(begin+duration),room_id=room['id'],location=room['location_name'],room=room['room_name'])
            payload=dict(kind=kind,id=rid,revision=rev,date=target_date,start=start,room_id=room['id'],conflicts=conflicts)
            if v.get('mode','preview')=='preview':return jsonify(before=old,after=after,conflicts=conflicts,token=signer.dumps(payload))
            if v.get('mode')!='commit':raise ValueError('Invalid move action.')
            try:approved=signer.loads(v.get('token',''),max_age=900)
            except BadSignature:return jsonify(error='Move preview expired. Preview again.'),409
            if approved!=payload:return jsonify(error='Occupancy changed since preview. Preview the move again.'),409
            if conflicts and v.get('ignore_conflicts') is not True:return jsonify(error='Confirm that you want to ignore the listed conflicts.'),409
            schema(c);reminders=app.extensions.get('teacher_schedule_changes',{});before={}
            if kind=='lesson':
                before=reminders.get('capture',lambda *a:{})(c,[rid])
                c.execute('UPDATE schedule SET lesson_date=?,weekday=?,lesson_time=?,room_id=?,location_id=?,classroom=?,location=? WHERE id=?',(target_date,date.fromisoformat(target_date).strftime('%A'),start,room['id'],room['location_id'],room['room_name'],room['location_name'],rid))
                reminders.get('record',lambda *a:None)(c,before)
            else:
                c.execute('UPDATE event_room_bookings SET booking_date=?,start_time=?,end_time=?,location_name=? WHERE id=?',(target_date,start,after['end'],room['location_name']+' · '+room['room_name'],rid))
            c.execute('INSERT INTO owner_room_moves(kind,record_id,actor,before_json,after_json,conflicts_json,ignored,created_at) VALUES(?,?,?,?,?,?,?,?)',(kind,rid,str(session.get('username') or 'owner'),json.dumps(old),json.dumps(after),json.dumps(conflicts),int(bool(conflicts)),datetime.now(timezone.utc).isoformat()))
            conn.commit();return jsonify(ok=True,message='Lesson updated in the teacher schedule.' if kind=='lesson' else 'Reservation updated.')
        except (ValueError,KeyError,TypeError) as exc:
            conn.rollback();return jsonify(error=str(exc)),400
        finally:conn.close()
