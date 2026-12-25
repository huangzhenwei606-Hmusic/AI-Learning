"""Read-only leave visibility and separate owner review acknowledgements."""
from datetime import timedelta
from html import escape
from owner_time_off import overlaps


def ensure_review_schema(cur):
    cur.execute('''CREATE TABLE IF NOT EXISTS owner_off_time_reviews (
        request_id INTEGER NOT NULL, schedule_id INTEGER NOT NULL,
        reviewed_at TEXT NOT NULL, PRIMARY KEY(request_id,schedule_id))''')


def load_overview(connect, today):
    conn=connect('hmusic.db')
    try:
        cur=conn.cursor();ensure_review_schema(cur);conn.commit()
        cur.execute("SELECT id,teacher_name,start_date,end_date,start_time,end_time,all_day,status FROM teacher_time_off_requests WHERE status IN ('owner_blocked','pending') ORDER BY start_date,id")
        records=[]
        for r in cur.fetchall():
            cur.execute("SELECT s.id,s.student_name,s.lesson_date,s.lesson_time,COALESCE(s.duration,30),COALESCE(s.status,'scheduled') FROM schedule s WHERE s.teacher=? AND s.lesson_date>=? AND s.lesson_date<=? ORDER BY s.lesson_date,s.lesson_time",(r[1],r[2],r[3]))
            lessons=[l for l in cur.fetchall() if overlaps(r[1:7],r[1],l[2],l[3],l[4])]
            cur.execute('SELECT schedule_id FROM owner_off_time_reviews WHERE request_id=?',(r[0],));reviewed={x[0] for x in cur.fetchall()}
            pending=[l for l in lessons if l[5] in ('scheduled','') and l[0] not in reviewed]
            records.append(dict(id=r[0],teacher=r[1],start=r[2],end=r[3],hours='All day' if r[6] else f'{r[4]}–{r[5]}',status=r[7],pending=pending,count=len(pending),url=f'/owner/teacher_time_off/{r[0]}',active=r[2]<=today.isoformat()<=r[3],upcoming=r[3]>=today.isoformat() and r[2]<=(today+timedelta(days=7)).isoformat()))
        return records
    finally:conn.close()


def day_badges(records, day, teacher=''):
    html=''
    for r in records:
        if r['status']!='owner_blocked' or not r['start']<=day<=r['end'] or (teacher and teacher!=r['teacher']):continue
        count=sum(l[2]==day for l in r['pending'])
        label=f"Off Time · {r['teacher']} · {r['hours']}"
        html+=f'<a class="off-time-calendar" href="{r["url"]}" onclick="event.stopPropagation()" style="display:block;background:#eeeaf5;border-left:3px solid #817098;border-radius:5px;padding:6px;margin:4px 0;font-size:11px;color:#443553;text-decoration:none">{escape(label)}<br>{count} lesson(s) need review</a>'
    return html
