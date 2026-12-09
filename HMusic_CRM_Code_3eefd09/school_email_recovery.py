"""Owner-reviewed mailbox reconciliation. No automatic retry of unknown outcomes."""
import hashlib
import json
import threading
import time
from html import escape
from flask import abort, redirect, request


def fingerprint(row):
    return hashlib.sha256(json.dumps(list(row), ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def install_school_email_recovery(app, api):
    def connect():
        conn = api['sqlite3'].connect('hmusic.db')
        conn.execute('''CREATE TABLE IF NOT EXISTS school_email_recovery_checks (
            queue_id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, destination TEXT NOT NULL,
            digest TEXT NOT NULL, checked_at REAL NOT NULL, evidence TEXT NOT NULL,
            state TEXT NOT NULL, detail TEXT)''')
        conn.execute('CREATE TABLE IF NOT EXISTS school_email_recovery_runs (post_id INTEGER PRIMARY KEY, state TEXT NOT NULL)')
        conn.commit()
        return conn

    def claim(conn, post_id, qid):
        if api.get('using_postgres', lambda: False)():
            conn.execute('SELECT pg_advisory_xact_lock(?)', (810000000 + post_id,))
        check = conn.execute("SELECT destination,digest,checked_at FROM school_email_recovery_checks WHERE queue_id=? AND post_id=? AND state='verified_not_sent'", (qid, post_id)).fetchone()
        row = conn.execute('SELECT destination,title,body,link_url,status FROM notification_delivery_queue WHERE id=?', (qid,)).fetchone()
        if not check or not row:
            return False
        if time.time() - float(check[2]) > 3600 or check[0] != row[0] or check[1] != fingerprint(row[:4]):
            conn.execute("UPDATE school_email_recovery_checks SET state='blocked',detail='Verification expired or original message changed' WHERE queue_id=?", (qid,))
            return False
        duplicate = conn.execute('''SELECT 1 FROM school_email_outbox e JOIN notification_delivery_queue q ON q.id=e.queue_id
            WHERE e.post_id=? AND LOWER(TRIM(q.destination))=LOWER(TRIM(?))
            AND (q.status IN ('sent','sending') OR e.state='sent') AND q.id<>?''', (post_id, row[0], qid)).fetchone()
        if duplicate or row[4] not in ('unconfirmed', 'failed', 'pending'):
            conn.execute("UPDATE school_email_recovery_checks SET state='skipped',detail='Already sent, in flight, or protected' WHERE queue_id=?", (qid,))
            return False
        # Both claims persist before network I/O; another worker cannot re-send this row.
        updated = conn.execute("UPDATE school_email_recovery_checks SET state='sending' WHERE queue_id=? AND state='verified_not_sent'", (qid,))
        if updated.rowcount != 1:
            return False
        updated = conn.execute("UPDATE notification_delivery_queue SET status='pending',provider_response='Owner-approved recovery after mailbox verification' WHERE id=? AND status=?", (qid, row[4]))
        if updated.rowcount != 1:
            raise RuntimeError('Queue state changed during recovery')
        conn.execute("INSERT INTO school_audit(actor,action,target,details,created_at) VALUES ('owner','verified_email_recovery',?,?,?)", (str(post_id), str(qid), api['datetime'].now().isoformat()))
        return True

    def run(post_id):
        with app.app_context():
            conn = connect()
            try:
                ids = [r[0] for r in conn.execute("SELECT queue_id FROM school_email_recovery_checks WHERE post_id=? AND state='verified_not_sent' ORDER BY queue_id", (post_id,)).fetchall()]
                for qid in ids:
                    try:
                        claimed = claim(conn, post_id, qid)
                        conn.commit()
                        if not claimed:
                            continue
                        ok, detail = api['send_queued_email_now'](qid)
                        q = conn.execute('SELECT status FROM notification_delivery_queue WHERE id=?', (qid,)).fetchone()
                        state = 'sent' if ok else (q[0] if q else 'unconfirmed')
                        conn.execute('UPDATE school_email_recovery_checks SET state=?,detail=? WHERE queue_id=?', (state, str(detail)[:6000], qid))
                        conn.execute('UPDATE school_email_outbox SET state=? WHERE post_id=? AND queue_id=?', ('sent' if ok else 'review_required', post_id, qid))
                        conn.commit()
                        if not ok:
                            break  # Never hammer a rejected provider or retry an uncertain send.
                        time.sleep(2)
                    except Exception:
                        conn.rollback()
                        app.logger.exception('Recovery halted at queue %s', qid)
                        break
            finally:
                conn.rollback()
                conn.execute("UPDATE school_email_recovery_runs SET state='stopped' WHERE post_id=?", (post_id,))
                conn.commit()
                conn.close()

    @app.route('/owner/school-email-recovery/<int:post_id>', methods=['GET', 'POST'])
    def recovery(post_id):
        if not api['require_owner']():
            abort(403)
        conn = connect()
        try:
            post = conn.execute('SELECT title,status FROM school_posts WHERE id=?', (post_id,)).fetchone()
            if not post or post[1] != 'published':
                abort(404)
            if request.method == 'POST':
                if request.form.get('action') == 'verify':
                    try:
                        manifest = json.loads(request.form.get('manifest', ''))
                        age = time.time() - float(manifest['checked_at'])
                        assert 0 <= age <= 900 and manifest['post_id'] == post_id
                        assert manifest['evidence'] and manifest['sent_message_ids']
                        sent = {x.strip().lower() for x in manifest['sent_destinations']}
                        items = manifest['missing']
                        assert 0 < len(items) <= 1000
                        destinations = set(sent)
                        for item in items:
                            qid = int(item['queue_id'])
                            row = conn.execute('''SELECT q.destination,q.title,q.body,q.link_url,q.status FROM notification_delivery_queue q
                                JOIN school_email_outbox e ON e.queue_id=q.id WHERE e.post_id=? AND q.id=? AND q.channel='email' ''', (post_id, qid)).fetchone()
                            assert row and item['digest'] == fingerprint(row[:4])
                            dest = row[0].strip().lower()
                            if dest in destinations or row[4] not in ('failed', 'unconfirmed', 'pending'):
                                continue
                            destinations.add(dest)
                            old = conn.execute('SELECT state FROM school_email_recovery_checks WHERE queue_id=?', (qid,)).fetchone()
                            if old:
                                continue
                            conn.execute('INSERT INTO school_email_recovery_checks VALUES (?,?,?,?,?,?,?,?)',
                                (qid, post_id, row[0], item['digest'], manifest['checked_at'], manifest['evidence'], 'verified_not_sent', ''))
                        conn.commit()
                    except (ValueError, KeyError, TypeError, AssertionError):
                        conn.rollback()
                        abort(400, 'Invalid, expired or changed mailbox verification. Nothing sent.')
                elif request.form.get('action') == 'send' and request.form.get('confirmed') == '1':
                    started = conn.execute("INSERT INTO school_email_recovery_runs(post_id,state) VALUES (?,'running') ON CONFLICT(post_id) DO UPDATE SET state='running' WHERE school_email_recovery_runs.state='stopped'", (post_id,))
                    conn.commit()
                    if started.rowcount == 1:
                        threading.Thread(target=run, args=(post_id,), daemon=True).start()
                else:
                    abort(400)
                return redirect(request.path)
            rows = conn.execute('SELECT state,COUNT(*) FROM school_email_recovery_checks WHERE post_id=? GROUP BY state', (post_id,)).fetchall()
            errors = conn.execute("SELECT queue_id,state,detail FROM school_email_recovery_checks WHERE post_id=? AND state IN ('failed','unconfirmed','blocked')", (post_id,)).fetchall()
            summary = ', '.join(f'{escape(str(k))}: {v}' for k, v in rows) or 'No verified recipients yet'
            details = ''.join(f'<li>Queue #{q} · {escape(state)}: {escape(detail or "")}</li>' for q,state,detail in errors)
            return f'''<main style="max-width:1000px;margin:30px auto;font-family:Arial"><h1>Recover school email delivery</h1>
                <h2>{escape(post[0])}</h2><p id="recovery-status">{summary}</p><ul>{details}</ul>
                <p>Only mailbox-verified original messages are eligible. Sent addresses and duplicate addresses are excluded.
                Any failed or uncertain result stops the batch. App messages are not re-created.</p>
                <form method="post"><input type="hidden" name="action" value="verify"><label>Mailbox verification manifest
                <textarea name="manifest" required rows="6" style="width:100%"></textarea></label><button>Verify recipient list (does not send)</button></form>
                <form method="post"><input type="hidden" name="action" value="send"><label><input type="checkbox" name="confirmed" value="1" required>
                I verified these messages were not sent and approve sending only this verified list.</label>
                <button>Send verified missing emails</button></form><p><a href="{escape(request.path)}">Refresh delivery status</a></p></main>'''
        finally:
            conn.close()
