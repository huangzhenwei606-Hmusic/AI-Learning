"""Owner-created leave blocks; existing lessons change only through review."""
from datetime import datetime
from pathlib import Path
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

    @app.route('/owner/teacher_time_off/<int:request_id>/review',methods=['POST'])
    def acknowledge_off_time(request_id):
        if not env['require_owner'](): return redirect('/owner_login')
        from off_time_overview import load_overview, ensure_review_schema
        records=load_overview(env['sqlite3'].connect,env['hmusic_today']())
        record=next((r for r in records if r['id']==request_id),None)
        if not record: return 'Off Time not found or released.',404
        try: selected={int(x) for x in request.form.getlist('schedule_ids')}
        except ValueError: return 'Invalid selection',400
        allowed={r[0] for r in record['pending']}
        if not selected or not selected.issubset(allowed):return 'Refresh and select lessons awaiting review.',400
        conn=env['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor();ensure_review_schema(cur)
            for sid in selected:
                cur.execute('INSERT INTO owner_off_time_reviews(request_id,schedule_id,reviewed_at) VALUES(?,?,?) ON CONFLICT(request_id,schedule_id) DO NOTHING',(request_id,sid,datetime.now().isoformat()))
            conn.commit()
        finally:conn.close()
        return redirect('/owner/teacher_time_off/'+str(request_id))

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
            if request.method=='GET' and request.args.get('preview')=='1':
                teacher=request.args.get('teacher','');first=request.args.get('start_date','');last=request.args.get('end_date') or first
                start=request.args.get('start_time','');end=request.args.get('end_time','');all_day=request.args.get('all_day')=='1'
                try:
                    datetime.strptime(first,'%Y-%m-%d');datetime.strptime(last,'%Y-%m-%d')
                    if teacher not in teachers or last<first: raise ValueError()
                    if not all_day:
                        datetime.strptime(start,'%H:%M');datetime.strptime(end,'%H:%M')
                        if start>=end: raise ValueError()
                except ValueError:
                    return {'ok':False,'error':'Choose a teacher and valid dates / hours.'},400
                cur.execute("SELECT id,student_name,lesson_date,lesson_time,duration,status FROM schedule WHERE teacher=? AND lesson_date>=? AND lesson_date<=? ORDER BY lesson_date,lesson_time",(teacher,first,last))
                lessons=[{'id':r[0],'student':r[1],'date':r[2],'time':r[3],'duration':r[4] or 30,'status':r[5] or 'scheduled'} for r in cur.fetchall() if overlaps((teacher,first,last,start,end,all_day),teacher,r[2],r[3],r[4] or 30)]
                return {'ok':True,'lessons':lessons}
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

PAGE = Path(__file__).with_name('owner_time_off.html').read_text()
