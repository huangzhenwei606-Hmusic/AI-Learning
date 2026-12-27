"""Verify schedule HTML receives the same picker for owner and teacher views."""
import ast
import os
from pathlib import Path
import sqlite3
import unittest
from flask import Flask


class TeacherStudentRowsTests(unittest.TestCase):
    def check_roster(self, conn):
        self.addCleanup(conn.close)
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'hmusic_teacher_student_rows')
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'app.py', 'exec'), scope)
        roster = scope['hmusic_teacher_student_rows']
        c = conn.cursor()
        c.execute('CREATE TEMP TABLE students(name TEXT, parent_name TEXT, teacher TEXT)')
        c.execute('CREATE TEMP TABLE enrollments(student_name TEXT, teacher_name TEXT, status TEXT)')
        c.execute('CREATE TEMP TABLE schedule(student_name TEXT, teacher TEXT)')
        c.execute("INSERT INTO students VALUES (' Zoe ', 'Family Z', 'Teacher A'), ('Other', '', 'Teacher B')")
        c.execute("INSERT INTO enrollments VALUES ('Amy', 'teacher a', 'active'), ('Former', 'Teacher A', 'inactive')")
        c.execute("INSERT INTO schedule VALUES ('zoe', 'Teacher A'), ('Bob', 'Teacher A'), (' ', 'Teacher A')")
        rows = roster(c, ' Teacher A ')
        self.assertEqual([(name.lower(), parent) for name, parent in rows],
                         [('amy', ''), ('bob', ''), ('zoe', 'Family Z')])
        self.assertEqual(roster(c, 'Unknown'), [])

    def test_teacher_roster_sqlite(self):
        self.check_roster(sqlite3.connect(':memory:'))

    @unittest.skipUnless(os.getenv('HMUSIC_TEST_POSTGRES_URL'), 'Requires a PostgreSQL test database')
    def test_teacher_roster_postgres(self):
        from database_backend import PostgresConnection
        self.check_roster(PostgresConnection(os.environ['HMUSIC_TEST_POSTGRES_URL']))


class StudentPickerResponseTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'inject_student_picker')
        from flask import request
        scope = {'app': self.app, 'request': request}
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'app.py', 'exec'), scope)
        for endpoint in ('calendar', 'teacher_dashboard', 'add_schedule', 'unrelated'):
            self.app.add_url_rule('/' + endpoint, endpoint, lambda: '<html><head></head><body><form></form></body></html>')
        self.app.add_url_rule('/json', 'json', lambda: {'ok': True})
        self.client = self.app.test_client()

    def test_owner_teacher_and_full_schedule_share_asset(self):
        for endpoint in ('calendar', 'teacher_dashboard', 'add_schedule'):
            with self.subTest(endpoint=endpoint):
                result = self.client.get('/' + endpoint)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.text.count('/static/student_picker.js?v=1'), 1)
                self.assertLess(result.text.index('student_picker.js'), result.text.index('</head>'))
                self.assertEqual(result.content_length, len(result.data))

    def test_other_pages_and_json_are_unchanged(self):
        self.assertNotIn('student_picker.js', self.client.get('/unrelated').text)
        self.assertEqual(self.client.get('/json').json, {'ok': True})

    def test_picker_asset_is_available(self):
        app = Flask(__name__, static_folder=str(Path(__file__).with_name('static')))
        result = app.test_client().get('/static/student_picker.js')
        self.assertEqual(result.status_code, 200)
        self.assertIn('combobox', result.text)
        result.close()


if __name__ == '__main__':
    unittest.main()
