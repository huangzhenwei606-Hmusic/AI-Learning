import os
import time
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import test_trial_enrollment as fixture
from trial_links import register_trial_links, PARENT


class LinkTests(unittest.TestCase):
    def setUp(self):
        base = fixture.TrialEnrollmentTests()
        base.setUp()
        self.addCleanup(base.tearDown)
        self.app = base.app
        self.app.testing = True
        self.client = base.client
        self.connect = base.connect
        self.sms = Mock(return_value=(True, "mock"))
        self.email = Mock(return_value=(True, "mock"))
        base.api.update(require_owner=lambda: True,
                        hmusic_normalize_sms_phone=lambda n: n,
                        hmusic_is_real_email=lambda e: e.endswith("@example.org"),
                        sms_config_status=lambda: (True, []), smtp_config_status=lambda: (True, []),
                        send_sms_delivery=self.sms, send_email_delivery=self.email)
        self.links = register_trial_links(base.app, base.s, base.api)
        self.day = base.day
        self.sql("""
            ALTER TABLE teachers ADD COLUMN active INTEGER DEFAULT 1;
            ALTER TABLE teachers ADD COLUMN phone TEXT;
            UPDATE teachers SET phone='1111111111';
            INSERT INTO teachers VALUES('Other',1,'2222222222');
            ALTER TABLE schedule ADD COLUMN room_id INTEGER;
            ALTER TABLE schedule ADD COLUMN location_id INTEGER;
            ALTER TABLE inquiries ADD COLUMN trial_fee TEXT;
            UPDATE inquiries SET trial_duration='30 mins',trial_fee='$30',phone='',parent_email='p@example.org';
            CREATE TABLE studio_locations(id INTEGER,location_name TEXT,address TEXT,active INTEGER);
            INSERT INTO studio_locations VALUES(1,'Center','123 Example St, City, CA',1);
            CREATE TABLE studio_rooms(id INTEGER,location_id INTEGER,room_name TEXT,active INTEGER);
            INSERT INTO studio_rooms VALUES(1,1,'A',1);
            CREATE TABLE notifications(user_role,user_key,title,body,link_url,related_type,related_id,created_at);
            CREATE TABLE event_room_bookings(id,booking_date,start_time,end_time,location_name,status);
        """)
        self.path = '/trial-links/1'
        self.data = dict(start=self.day, end=self.day, course='1', teacher=['Other','Xu Huang'],
                         room='1', until='10:00', verified='yes', **{'from':'09:00'})
        self.env = patch.dict(os.environ, HMUSIC_TRIAL_LINKS="1", HMUSIC_TRIAL_SMS="1",
                              HMUSIC_TRIAL_EMAIL="1", HMUSIC_TRIAL_WEBHOOK="0")
        self.env.start()
        self.addCleanup(self.env.stop)

    def sql(self, script):
        c = self.connect()
        c.executescript(script)
        c.commit()
        c.close()

    def state(self):
        c = self.links.db()
        try:
            return self.links.load(c, 1)
        finally:
            c.close()

    def owner(self, action, code=303, **fields):
        fields.setdefault('version', self.state()['version'])
        response = self.client.post(self.path, data=dict(action=action, **fields))
        self.assertEqual(response.status_code, code, response.data[:160])
        return response.text

    def send(self, ids):
        preview = self.owner('preview', 200, slot=ids)
        self.owner('send', slot=ids, approved='yes')
        self.assertEqual(self.client.get(self.path).status_code, 200)
        return preview

    def invite(self):
        self.owner('scan', **self.data)
        self.assertEqual(len(self.state()['slots']), 4)
        self.send([0,1,2,3])
        return [x.args[-1].split('#')[1] for x in self.sms.call_args_list]

    def reply(self, token, action='', code=200, **data):
        response = self.client.post('/trial-invite', data=dict(token=token,action=action,**data))
        self.assertEqual(response.status_code, code)
        return response.text

    def parent(self, email=True):
        a,b = self.invite()
        self.assertNotIn("Xu Huang", self.reply(a))
        self.assertNotIn("Child", self.reply(b))
        self.reply(a,'submit',409,slot=2)
        self.reply(a,'submit',slot=[0,1])
        self.reply(b,'submit',slot=2)
        preview = self.send([0,1,2])
        self.assertIn('Email · p@example.org' if email else 'SMS · 3333333333', preview)
        msg = (self.email if email else self.sms).call_args.args
        self.assertEqual(msg[2], PARENT)
        return msg[-1].split('#')[1]

    def reviewed(self, p, n):
        html = self.reply(p,'review',slot=n)
        self.reply(p,'submit',slot=n,reviewed=re.search('name="reviewed" value="([^"]+)"',html)[1])

    def test_extension_requires_adjacent_same_room_and_consent(self):
        data = dict(self.data,teacher=['Other'],until='09:30',extension='yes',subject='Violin')
        data.pop('verified')
        from datetime import date, timedelta
        data['end'] = str(date.fromisoformat(self.day) + timedelta(days=7))
        self.sql(f"""CREATE TABLE owner_room_allocations(weekday INTEGER,teacher TEXT,room_id INTEGER,
                 start_time TEXT,end_time TEXT);
                 INSERT INTO owner_room_allocations VALUES({date.fromisoformat(self.day).weekday()},'Other',1,'08:30','09:00');""")
        self.owner('scan', **data)
        self.assertFalse(self.state()['slots'])
        for day in (self.day,data['end']):
            self.sql(f"""INSERT INTO schedule(teacher,lesson_date,lesson_time,duration,location_id,room_id,status)
                    VALUES('Other','{day}','08:30',30,1,1,'scheduled');""")
        self.owner('scan', **data)
        self.assertEqual(len(self.state()['slots']),2)
        self.owner('send',409,slot=[0,1],approved='yes')
        self.assertIn('one-time Violin',self.send([0,1]))
        self.assertEqual(self.sms.call_count,1)
        self.owner('preview',409,slot=[0])
        self.assertIn('pending your approval',self.reply(self.sms.call_args.args[-1].split('#')[1]))
        self.assertEqual(self.state()['stage'],'teachers')
        self.email.assert_not_called()

    def test_email_no_account_and_concurrent_confirmation(self):
        p = self.parent()
        self.assertIn("123 Example St", self.reply(p))
        self.reply(p,'submit',409,slot=[1,2])
        self.assertIn("Change time or teacher", self.reply(p,'review',slot=2))
        self.assertIn("checked",self.reply(p,'change',slot=2))
        self.assertEqual(self.state()['stage'],'parent')
        self.reply(p,'submit',409,slot=2)
        self.reviewed(p,2)
        self.reply(p,'submit',slot=1)
        self.assertEqual(self.state()['choice'],2)
        version = self.state()['version']
        def confirm(_):
            return self.app.test_client().post(self.path,data=dict(action='confirm',version=version)).status_code
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(confirm,range(2))),[303,409])
        self.assertEqual(self.email.call_count,1)
        self.send([])
        self.assertEqual(self.email.call_count,2)
        self.assertIn("Xu Huang",self.email.call_args.args[2])
        self.assertEqual(self.sms.call_count,4)
        self.owner('send',409,approved='yes')
        c = self.connect()
        self.assertEqual(c.execute('SELECT count(*) FROM schedule').fetchone()[0],1)
        self.assertEqual(c.execute('SELECT count(*) FROM notifications').fetchone()[0],3)
        c.close()

    def test_sms_and_conflict(self):
        self.sql("UPDATE inquiries SET phone='3333333333';")
        p = self.parent(False)
        self.reviewed(p,0)
        self.sql(f"""INSERT INTO schedule(lesson_date,lesson_time,duration,room_id,status)
                  VALUES('{self.day}','09:00',30,1,'scheduled');""")
        self.owner('confirm',409)
        self.assertEqual(self.state()['stage'],'selected')

    def test_guards(self):
        with patch.dict(self.links.api, require_owner=lambda: False):
            result = self.client.get(self.path + "?next=//outside.invalid")
            self.assertEqual(result.location, "/owner_login?trial=1")
            self.assertEqual(self.client.post(self.path).status_code, 403)
            for key, value in (("user_role","teacher"), ("user_role","parent"),
                               ("user_role","director"), ("teacher_name","Demo"), ("parent_id",1)):
                with self.client.session_transaction() as sess:
                    sess.clear()
                    sess[key] = value
                self.assertEqual(self.client.get(self.path).status_code, 403)
            with self.client.session_transaction() as sess:
                sess.clear()
        self.assertEqual(self.client.get('/trial-invite').status_code,200)
        self.owner('scan',start=self.day,end=self.day,course='1')
        self.assertEqual(len(self.state()['slots']),6)
        self.sql(f"""INSERT INTO teacher_time_off_requests VALUES(1,'Other','{self.day}','{self.day}',NULL,NULL,1,'pending');
            INSERT INTO schedule(teacher,lesson_date,lesson_time,duration,location_id,status)
            VALUES('Xu Huang','{self.day}','08:30',30,2,'scheduled');
            INSERT INTO event_room_bookings VALUES(1,'{self.day}','09:30','10:00','Center','approved');""")
        self.owner('scan',**self.data)
        self.assertFalse(self.state()['slots'])
        self.sms.assert_not_called()

    def test_timeout_alternatives_and_dedupe(self):
        with patch.dict(os.environ,HMUSIC_TRIAL_WEBHOOK='1',HMUSIC_TRIAL_WEBHOOK_URL='https://example.org',
                        HMUSIC_TRIAL_WEBHOOK_SECRET='test'), patch('trial_links.http.build_opener') as factory:
            post = factory.return_value.open
            post.return_value.__enter__.return_value.status=200
            self.links.intake(1)
            self.links.intake(1)
            a,b = self.invite()
            self.reply(a,'decline')
            self.reply(b,'other',note='Tuesday')
            now = time.time()
            with patch('trial_links.time.time',return_value=now+200000):
                self.reply(a,code=409)
                self.links.tick()
                self.links.tick()
            self.assertEqual(post.call_count,4)
            self.assertNotIn(b'Tuesday',post.call_args.args[0].data)
            self.owner('reset')
            self.reply(b,code=409)

    def test_parent_alternative_and_no_automatic_send(self):
        p = self.parent()
        self.reply(p,'other',note='Saturday')
        self.owner('confirm',409)
        self.assertEqual(self.state()['stage'],'other')
        self.assertEqual(self.email.call_count,1)

    def test_recipient_change_and_duplicate_send(self):
        self.owner('scan', **self.data)
        self.owner('preview',200,slot=[0])
        self.sql("UPDATE teachers SET phone='4444444444' WHERE teacher_name='Other'")
        self.owner('send',409,approved='yes',slot=[0])
        self.owner('preview',200,slot=[0])
        with patch.dict(os.environ, HMUSIC_TRIAL_SMS='0'):
            self.owner('send',409,approved='yes',slot=[0])
        self.owner('send',409,slot=[0])
        self.sms.assert_not_called()
        data = dict(op='send',approved='yes',slot='0',version=self.state()['version'])
        def send(_):
            return self.app.test_client().post(self.path,data=data).status_code
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(send,range(2))),[303,409])
        self.sms.assert_called_once()
        token=self.sms.call_args.args[-1].split('#')[1]
        self.assertNotIn(token.split('.')[1],str(self.state()))
        self.sql("UPDATE teachers SET phone='5555555555' WHERE teacher_name='Other'")
        self.reply(token,code=409)

    def test_hold_and_changed_allocation(self):
        from datetime import date
        self.sql(f"""CREATE TABLE owner_room_allocations(weekday INTEGER,teacher TEXT,room_id INTEGER,
                 start_time TEXT,end_time TEXT);
                 INSERT INTO owner_room_allocations VALUES({date.fromisoformat(self.day).weekday()},'Other',1,'09:00','09:30');
                 INSERT INTO schedule(lesson_date,lesson_time,duration,room_id,status)
                    VALUES('{self.day}','09:30',30,1,'hold');""")
        self.owner('scan',**self.data)
        self.assertEqual(len(self.state()['slots']),1)
        self.sql("UPDATE owner_room_allocations SET end_time='09:15'")
        self.owner('preview',409,slot=[0])
        self.sms.assert_not_called()

    def test_co_teacher_busy_in_another_room(self):
        self.sql(f"""CREATE TABLE group_session_teachers(schedule_id INTEGER,teacher_name TEXT);
                 INSERT INTO schedule(id,lesson_date,lesson_time,duration,room_id,status,location_id)
                    VALUES(17,'{self.day}','09:00',60,2,'scheduled',1);
                 INSERT INTO group_session_teachers VALUES(17,'Other');""")
        self.owner('scan',**self.data)
        self.assertEqual([s['teacher'] for s in self.state()['slots']],['Xu Huang','Xu Huang'])

    def test_pinned_orca_url_only(self):
        import hashlib
        from trial_links import NoRedirect, webhook_headers
        url = "https://example.org/mock-private-path"
        mode = "orca_url:" + hashlib.sha256(url.encode()).hexdigest()
        with patch.dict(os.environ, HMUSIC_TRIAL_WEBHOOK="1", HMUSIC_TRIAL_WEBHOOK_URL=url,
                        HMUSIC_TRIAL_WEBHOOK_SECRET="dummy", HMUSIC_TRIAL_WEBHOOK_AUTH=mode), \
                patch("trial_links.http.build_opener") as factory:
            post = factory.return_value.open
            post.return_value.__enter__.return_value.status = 204
            self.assertIsNone(webhook_headers(url + "/other"))
            self.assertIsNone(webhook_headers(url.replace("https:", "http:")))
            self.links.intake(1)
            self.links.tick()
            self.links.tick()
            post.assert_called_once()
            self.assertFalse(post.call_args.args[0].has_header("Authorization"))
            self.assertIsInstance(factory.call_args.args[0], NoRedirect)
            self.assertIsNone(NoRedirect().redirect_request(None,None,302,None,None,url))
            os.environ["HMUSIC_TRIAL_WEBHOOK_AUTH"] = "bearer"
            self.assertEqual(webhook_headers(url), {"Authorization": "Bearer dummy"})
            os.environ["HMUSIC_TRIAL_WEBHOOK_AUTH"] = "auto"
            self.assertIsNone(webhook_headers(url))

    def alternative(self):
        from datetime import date
        a, _ = self.invite()
        self.reply(a,'other',note='Could do 11:00 instead')
        self.sql(f"""CREATE TABLE owner_room_allocations(weekday INTEGER,teacher TEXT,room_id INTEGER,
                 start_time TEXT,end_time TEXT);
                 INSERT INTO owner_room_allocations VALUES({date.fromisoformat(self.day).weekday()},'Other',1,'09:00','12:00');""")
        return dict(invite=0,index=0,date=self.day,time='11:00',room='1',verified='yes')

    def test_review_alternative_email_and_confirm(self):
        item = self.alternative()
        self.owner('check',**item)
        html = self.client.get(self.path,headers={'User-Agent':'Mobile Safari'}).text
        self.assertIn('Approve &amp; Send to Parent',html)
        self.assertIn('Could do 11:00 instead',html)
        self.assertIn('Available · Select below',html)
        self.assertIn('viewport',html)
        self.email.assert_not_called()
        self.send([4])
        self.assertEqual(self.email.call_count,1)
        self.reviewed(self.email.call_args.args[-1].split('#')[1],4)
        self.owner('confirm')
        self.assertEqual(self.state()['stage'],'booked')
        self.assertEqual(self.state()['invites'][0]['response'],'other')
        self.assertEqual(self.email.call_count,1)

    def test_alternative_expiry_reset_and_race(self):
        item = self.alternative()
        self.owner('check',**{**item,'verified':''})
        self.owner('preview',409,slot=4)
        self.owner('check',**item)
        self.owner('preview',200,slot=4)
        self.sql(f"""INSERT INTO schedule(lesson_date,lesson_time,duration,room_id,status)
                     VALUES('{self.day}','11:00',30,1,'hold');""")
        self.owner('send',409,slot=4,approved='yes')
        with patch('trial_links.time.time',return_value=time.time()+200000):
            self.owner('check',409,**item)
        old = self.state()['version']
        self.owner('reset')
        self.owner('check',409,version=old,**item)
        self.assertIn('Could do 11:00 instead',self.client.get(self.path).text)
        self.assertEqual(len(self.state()['history']),1)
        self.email.assert_not_called()

    def test_two_busy_thursdays_ambiguous_campus(self):
        from datetime import date,timedelta
        first = date.fromisoformat(self.day)
        first += timedelta(days=(3-first.weekday())%7)
        last = first + timedelta(days=7)
        self.sql("UPDATE teachers SET teacher_name='Yidan Sun' WHERE teacher_name='Other'")
        self.sql("""CREATE TABLE owner_room_allocations(weekday INTEGER,teacher TEXT,room_id INTEGER,
                    start_time TEXT,end_time TEXT);
                    INSERT INTO owner_room_allocations VALUES(3,'Yidan Sun',1,'16:15','19:30');""")
        for day in (first,last):
            self.sql(f"""INSERT INTO schedule(teacher,lesson_date,lesson_time,duration,room_id,status,location_id)
                          VALUES('Yidan Sun','{day}','18:45',45,1,'scheduled',1);""")
        self.sql("UPDATE schedule SET schedule_type='weekly',enrollment_id=8,student_name='Another student',is_group=0")
        with self.client.session_transaction() as sess:
            sess.update(user_role='owner',username='Manager')
        self.owner('scan',start=str(first),end=str(last),teacher=['Yidan Sun'],extension='yes',
                   subject='Violin',course=1,room=1,until='20:00',**{'from':'19:30'})
        self.send([0,1])
        note = f'{first.month}/{first.day} 6:45pm or {last.month}/{last.day} 6:45pm at 951'
        self.reply(self.sms.call_args.args[-1].split('#')[1],'other',note=note)
        from trial_alternatives import PATTERN
        self.assertEqual(len(PATTERN.findall('1/7 6:45pm or 1/14 6:45pm at 951')),2)
        html=self.client.get(self.path).text
        self.assertIn(note,html)
        self.assertEqual(html.count('name="ignore"'),2)
        self.assertNotIn('Another student',html)
        self.assertNotIn('name="ignore" checked',html)
        self.assertEqual(html.count('Teacher busy or held · 18:45–19:30'),2)
        self.assertIn('Campus and room unverified',html)
        self.assertNotIn('Approve &amp; Send to Parent',html)
        self.email.assert_not_called()

    def stale_lesson(self):
        item = self.alternative()
        self.sql(f"""INSERT INTO schedule(id,student_name,teacher,lesson_date,lesson_time,duration,room_id,
                  location_id,classroom,location,status,schedule_type,enrollment_id,is_group)
                  VALUES(77,'Private Name','Other','{self.day}','11:00',45,1,1,'A','Center','scheduled','weekly',3,0);""")
        with self.client.session_transaction() as sess:
            sess.update(user_role='owner',username='Reviewer')
        html=self.client.get(self.path).text
        # The free text has no date, so first complete the proposed slot.
        self.owner('check',**item)
        html=self.client.get(self.path).text
        self.assertNotIn('Private Name',html)
        self.assertIn('Ignore conflict',html)
        token=re.search('name="ignore" value="([a-f0-9]+)"',html)[1]
        return dict(item,ignore=token,reason='Teacher verified stale lesson')

    def test_exception_end_to_end(self):
        item=self.stale_lesson()
        self.owner('check',**item)
        self.assertIn('lesson #77',self.send([4]))
        p=self.email.call_args.args[-1].split('#')[1]
        public=self.reply(p)
        for phrase in ['Reviewer','Private Name','Teacher verified','lesson #77',item['ignore']]:
            self.assertNotIn(phrase,public)
        self.reviewed(p,4)
        self.assertIn('name="reconfirm"',self.client.get(self.path).text)
        self.owner('confirm',409)
        self.owner('confirm',reconfirm=item['ignore'])
        self.owner('confirm',409,reconfirm=item['ignore'])
        audit=self.state()['slots'][4]['exception']
        self.assertEqual(audit['actor'],'Reviewer')
        self.assertEqual(audit['confirmed_by'],'Reviewer')
        c=self.connect()
        self.assertEqual(c.execute('SELECT status FROM schedule WHERE id=77').fetchone()[0],'scheduled')
        self.assertEqual(c.execute('SELECT count(*) FROM schedule').fetchone()[0],2)
        c.close()

    def test_exception_is_scoped_and_revoked(self):
        item=self.stale_lesson()
        for override in [dict(reason=''),dict(time='11:15'),dict(room='2'),dict(verified='')]:
            self.owner('check',409,**dict(item,**override))
        with self.client.session_transaction() as sess:
            sess['user_role']='teacher'
        self.owner('check',409,**item)
        with self.client.session_transaction() as sess:
            sess['user_role']='owner'
        self.owner('check',**item)
        self.owner('preview',200,slot=4)
        self.sql("UPDATE schedule SET duration=35 WHERE id=77")
        self.owner('send',409,slot=4,approved='yes')
        self.owner('check',409,**item)
        self.email.assert_not_called()

    def test_exception_never_clears_another_block(self):
        item=self.stale_lesson()
        self.owner('check',**item)
        for insert,table in [
            (f"INSERT INTO event_room_bookings VALUES(77,'{self.day}','11:00','12:00','Center','approved')",'event_room_bookings'),
            (f"INSERT INTO teacher_time_off_requests VALUES(1,'Other','{self.day}','{self.day}',NULL,NULL,1,'pending')",'teacher_time_off_requests'),
            (f"INSERT INTO schedule(id,lesson_date,lesson_time,duration,room_id,status) VALUES(78,'{self.day}','11:00',30,1,'hold')",'schedule')]:
            self.sql(insert+';')
            self.owner('preview',409,slot=4)
            self.sql(f"DELETE FROM {table} WHERE id<>77 OR '{table}'<>'schedule';")
        self.sql("UPDATE schedule SET schedule_type='trial' WHERE id=77")
        self.assertNotIn('name="ignore"',self.client.get(self.path).text)
        self.owner('preview',409,slot=4)
