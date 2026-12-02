import sqlite3, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from flask import Flask
from extra_charges import install_extra_charges

class ExtraChargesTest(unittest.TestCase):
    def test_validation_and_zero_credit_invoice(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'test.db')
            with sqlite3.connect(path) as c:
                c.executescript('''CREATE TABLE parent_students(parent_id INTEGER,student_name TEXT,active INTEGER);
                INSERT INTO parent_students VALUES(1,'Child',1),(2,'Other',1);
                CREATE TABLE invoices(id INTEGER PRIMARY KEY,student_name TEXT,charge_lessons REAL,amount REAL,status TEXT,invoice_type TEXT,created_at TEXT,due_date TEXT,notes TEXT,subtotal_amount REAL,payment_methods TEXT,credits_applied INTEGER,coverage_title TEXT,coverage_note TEXT);''')
            app=Flask(__name__);app.secret_key='test';allocations=[]
            install_extra_charges(app,{'require_owner':lambda:True,'ensure_v321_schema':lambda:None,'ensure_guardian_billing_schema':lambda:None,'sqlite3':SimpleNamespace(connect=lambda _:sqlite3.connect(path)),'sync_invoice_allocations':lambda *a:allocations.append(a[1:])})
            client=app.test_client();self.assertEqual(client.get('/parent_admin/1/extra_charge').status_code,200)
            with client.session_transaction() as s:token=s['extra_charge_1']
            data=dict(token=token,student_name='Child',charge_type='last_min_cancel',amount='30',due_date='2026-12-09',notes='12/2')
            for field,value in [('amount','NaN'),('amount','-1'),('amount','1.234'),('student_name','Other'),('token','invalid')]:
                self.assertEqual(client.post('/parent_admin/1/extra_charge',data={**data,field:value}).status_code,400)
            self.assertEqual(client.post('/parent_admin/1/extra_charge',data=data).status_code,302)
            self.assertEqual(client.post('/parent_admin/1/extra_charge',data=data).status_code,400)
            with sqlite3.connect(path) as c:self.assertEqual(c.execute('SELECT count(*),charge_lessons,amount,credits_applied FROM invoices').fetchone(),(1,0,30,0))
            self.assertEqual(len(allocations),1)
if __name__=='__main__':unittest.main()
