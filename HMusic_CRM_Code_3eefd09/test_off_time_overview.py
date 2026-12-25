import unittest,sqlite3,tempfile
from pathlib import Path
from datetime import date
from off_time_overview import load_overview,day_badges
class OverviewTest(unittest.TestCase):
 def test_visibility_review_and_attendance_preservation(self):
  with tempfile.TemporaryDirectory() as d:
   path=str(Path(d)/'db');connect=lambda _:sqlite3.connect(path)
   with connect(None) as c:
    c.executescript("CREATE TABLE teacher_time_off_requests(id,teacher_name,start_date,end_date,start_time,end_time,all_day,status);CREATE TABLE schedule(id,student_name,teacher,lesson_date,lesson_time,duration,status);")
    c.executemany('INSERT INTO teacher_time_off_requests VALUES(?,?,?,?,?,?,?,?)',[(1,'Jenny','2026-12-25','2026-12-25','14:00','17:00',0,'owner_blocked'),(2,'Other','2026-12-25','2026-12-25',None,None,1,'pending'),(3,'Old','2026-12-25','2026-12-25',None,None,1,'released')])
    c.executemany('INSERT INTO schedule VALUES(?,?,?,?,?,?,?)',[(1,'A','Jenny','2026-12-25','14:00',30,'scheduled'),(2,'B','Jenny','2026-12-25','15:00',30,'present'),(3,'C','Jenny','2026-12-25','16:00',30,'excused_24h'),(4,'D','Jenny','2026-12-25','13:00',30,'scheduled')])
   rows=load_overview(connect,date(2026,12,25));self.assertEqual(len(rows),2);self.assertEqual(rows[0]['count'],1)
   badge=day_badges(rows,'2026-12-25');self.assertIn('Jenny',badge);self.assertNotIn('Other',badge);self.assertNotIn('Old',badge)
   self.assertEqual(day_badges(rows,'2026-12-25','Else'), '')
   with connect(None) as c:c.execute("INSERT INTO owner_off_time_reviews VALUES(1,1,'now')")
   self.assertEqual(load_overview(connect,date(2026,12,25))[0]['count'],0)
   with connect(None) as c:self.assertEqual(c.execute('SELECT status FROM schedule WHERE id=1').fetchone()[0],'scheduled')
