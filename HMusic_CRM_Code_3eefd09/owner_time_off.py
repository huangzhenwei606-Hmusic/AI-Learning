"""Owner-created leave blocks; existing lessons change only through review."""
from datetime import datetime
from html import escape
from flask import request, redirect, render_template_string


def overlaps(row, teacher, day, clock, duration=30):
    name, first, last, start, end, all_day = row
    if name != teacher or not first <= day <= last:
        return False
    def mins(value):
        h, m = str(value)[:5].split(':')
        return int(h)*60+int(m)
    return bool(all_day) or (mins(clock) < mins(end) and mins(clock)+int(duration or 30) > mins(start))


def install_owner_time_off(app, env):
    def blocks():
        env['ensure_teacher_time_off_schema']()
        conn = env['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor()
            cur.execute("SELECT teacher_name,start_date,end_date,start_time,end_time,all_day FROM teacher_time_off_requests WHERE status='owner_blocked'")
            return cur.fetchall()
        finally:
            conn.close()
    def check_dates(teacher, days, clock, duration=30):
        rows=blocks()
        if any(overlaps(row,teacher,day,clock,duration) for row in rows for day in days):
            raise ValueError('Teacher is unavailable during owner-set Off Time. Choose another time.')
    env['hmusic_check_owner_off_time']=check_dates
    original_conflict=env['schedule_has_conflict']
    def conflict(teacher, classroom, lesson_date, lesson_time, *args, **kwargs):
        duration=kwargs.get('duration',args[1] if len(args)>1 else 30)
        if any(overlaps(r,teacher,lesson_date,lesson_time,duration) for r in blocks()):
            return {'has_conflict':True,'message':'Teacher is unavailable during owner-set Off Time.'}
        return original_conflict(teacher,classroom,lesson_date,lesson_time,*args,**kwargs)
    env['schedule_has_conflict']=conflict
    original_slots=env['get_available_open_slots']
    def slots(*args,**kwargs):
        rows=blocks()
        return [s for s in original_slots(*args,**kwargs) if not any(overlaps(r,s['teacher'],s['slot_date'],s['slot_time'],s.get('duration',30)) for r in rows)]
    env['get_available_open_slots']=slots

    @app.route('/owner/teacher_time_off',methods=['GET','POST'])
    def owner_time_off_list():
        if not env['require_owner']():
            return redirect('/owner_login')
        env['ensure_teacher_time_off_schema']()
        conn=env['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor()
            cur.execute('SELECT teacher_name FROM teachers WHERE active=1 ORDER BY teacher_name')
            teachers=[r[0] for r in cur.fetchall()]
            if request.method=='POST':
                if request.form.get('action')=='release':
                    cur.execute("UPDATE teacher_time_off_requests SET status='released',updated_at=? WHERE id=? AND status='owner_blocked'",(datetime.now().isoformat(),request.form.get('id')))
                    conn.commit()
                    return redirect('/owner/teacher_time_off')
                teacher=request.form.get('teacher','');first=request.form.get('start_date','');last=request.form.get('end_date') or first
                start=request.form.get('start_time','');end=request.form.get('end_time','');all_day=1 if request.form.get('all_day')=='1' else 0
                try:
                    datetime.strptime(first,'%Y-%m-%d');datetime.strptime(last,'%Y-%m-%d')
                    if last<first or teacher not in teachers: raise ValueError()
                    if not all_day:
                        datetime.strptime(start,'%H:%M');datetime.strptime(end,'%H:%M')
                        if start>=end: raise ValueError()
                except ValueError:
                    return 'Choose an active teacher and valid dates/time range.',400
                now=datetime.now().isoformat()
                cur.execute("INSERT INTO teacher_time_off_requests(teacher_name,start_date,end_date,start_time,end_time,all_day,reason,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'owner_blocked',?,?)",(teacher,first,last,start,end,all_day,request.form.get('reason','')[:2000],now,now))
                rid=cur.lastrowid;conn.commit()
                return redirect('/owner/teacher_time_off/'+str(rid))
            cur.execute('SELECT id,teacher_name,start_date,end_date,start_time,end_time,all_day,status FROM teacher_time_off_requests ORDER BY id DESC LIMIT 100')
            rows=cur.fetchall()
        finally:
            conn.close()
        return render_template_string(PAGE,teachers=teachers,rows=rows,csrf=env['hmusic_csrf_token']())

PAGE='''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Teacher Off Time</title><style>body{font:16px system-ui;background:#f7f7fb;color:#18202f;padding:24px}main{max-width:1000px;margin:auto}section{background:white;padding:24px;border-radius:12px;margin:20px 0}label{display:block;margin:14px 0}input,select,textarea,button{font:inherit;padding:10px;max-width:100%;box-sizing:border-box}button{background:#6250d9;color:white;border:0;border-radius:8px}td,th{padding:12px;text-align:left;border-bottom:1px solid #ddd}.table{overflow:auto}</style></head><body><main><a href="/teachers">Teachers</a> · <a href="/calendar">Calendar</a><h1>Teacher Off Time</h1><section><h2>Set unavailable time</h2><p>New bookings are blocked. Existing lessons remain unchanged for your review.</p><form method="post"><input type="hidden" name="_csrf_token" value="{{csrf}}"><label>Teacher<select name="teacher" required>{% for t in teachers %}<option>{{t}}</option>{% endfor %}</select></label><label>From<input type="date" name="start_date" required></label><label>Through<input type="date" name="end_date"></label><label><input type="checkbox" name="all_day" value="1" checked> All day (uncheck to use hours below)</label><label>Start time<input type="time" name="start_time"></label><label>End time<input type="time" name="end_time"></label><label>Reason<textarea name="reason" maxlength="2000"></textarea></label><button>Save Off Time & review lessons</button></form></section><section><h2>Off Time history</h2><div class="table"><table><tr><th>Teacher</th><th>Dates / hours</th><th>Status</th><th>Actions</th></tr>{% for r in rows %}<tr><td>{{r[1]}}</td><td>{{r[2]}} – {{r[3]}}<br>{{'All day' if r[6] else r[4]+' – '+r[5]}}</td><td>{{r[7]}}</td><td><a href="/owner/teacher_time_off/{{r[0]}}">Review lessons</a>{% if r[7]=='owner_blocked' %}<form method="post" onsubmit="return confirm('Release this Off Time? Existing lessons remain unchanged.')"><input type="hidden" name="_csrf_token" value="{{csrf}}"><input type="hidden" name="action" value="release"><input type="hidden" name="id" value="{{r[0]}}"><button>Release Off Time</button></form>{% endif %}</td></tr>{% endfor %}</table></div></section></main></body></html>'''
