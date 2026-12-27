import os
import sqlite3
import unittest

from database_backend import PostgresConnection
from teacher_profile_cleanup import ensure_unique_teacher_profiles


@unittest.skipUnless(os.getenv('HMUSIC_TEST_POSTGRES_URL'), 'Requires a PostgreSQL test database')
class TeacherCleanupTests(unittest.TestCase):
    def setUp(self):
        self.db = PostgresConnection(os.environ['HMUSIC_TEST_POSTGRES_URL'])
        self.addCleanup(self.db.close)
        self.cur = self.db.cursor()
        self.cur.execute('CREATE TEMP TABLE teachers(id bigint primary key, teacher_name text, username text, '
                         'password text, password_hash text, email text, phone text, notes text, '
                         'created_at text, updated_at text, hourly_rate real default 30, '
                         'active integer default 1, must_change_password integer default 0)')
        self.cur.execute('SET LOCAL search_path TO pg_temp, pg_catalog')
        self.cur.execute('CREATE TEMP TABLE teacher_work_reminders(teacher_id int)')
        self.cur.execute('CREATE TEMP TABLE admissions_orders(teacher_id text)')
        self.cur.execute('CREATE TEMP TABLE studio_enrollment_windows(teacher_id text)')
        self.cur.execute('CREATE TEMP TABLE admissions_coupons(teacher_ids text)')
        self.cur.execute("""INSERT INTO teachers(id, teacher_name, username, hourly_rate)
                            VALUES(123,'A','first',30),(359,'B','second',65),(2536,'C',NULL,30),
                                  (4,'C Full','different',35)""")
        self.cur.executemany('INSERT INTO teachers(id, teacher_name) VALUES (?,?)',
                             [(2537+i, name) for i, name in enumerate('ABCABCABC')])
        self.cur.execute('CREATE TEMP TABLE before_cleanup AS SELECT * FROM teachers')

    def test_archive_can_restore_every_field_and_repeated_start_is_safe(self):
        ensure_unique_teacher_profiles(self.db)
        ensure_unique_teacher_profiles(self.db)
        self.cur.execute('SELECT id, username, hourly_rate FROM teachers ORDER BY id')
        self.assertEqual(self.cur.fetchall(), [(4,'different',35),(123,'first',30),(359,'second',65),(2536,None,30)])
        self.cur.execute("""SELECT * FROM before_cleanup EXCEPT
                            (SELECT * FROM teachers UNION ALL
                             SELECT (jsonb_populate_record(NULL::teachers,original_row)).* FROM teacher_seed_archive)""")
        self.assertEqual(self.cur.fetchall(), [])
        with self.assertRaises(sqlite3.IntegrityError):
            self.cur.execute("INSERT INTO teachers(id,teacher_name) VALUES (9999,'  a ')")

    def test_new_references_or_edited_profiles_are_preserved(self):
        for change in ("INSERT INTO teacher_work_reminders VALUES(2537)",
                       "INSERT INTO admissions_coupons VALUES('[2541]')",
                       "UPDATE teachers SET phone='changed' WHERE id=2538",
                       "INSERT INTO teachers(id,teacher_name) VALUES(4567,'A')"):
            with self.subTest(change=change):
                self.cur.execute('SAVEPOINT before_change')
                self.cur.execute(change)
                ensure_unique_teacher_profiles(self.db)
                self.cur.execute('SELECT COUNT(*) FROM teachers WHERE id BETWEEN 2537 AND 2545')
                self.assertEqual(self.cur.fetchone()[0], 9)
                self.cur.execute('ROLLBACK TO before_change')
