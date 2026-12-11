"""Read-only manager invoice history, backed by original communications."""
import re
from html import escape
from urllib.parse import quote
from flask import abort, redirect, make_response

INVOICE_RELATIONS = ('invoice', 'invoice_payment_reminder', 'custom_invoice_notice', 'invoice_created')
OUTBOUND_ROLES = {'owner', 'manager', 'director', 'system', 'school', 'teacher'}


def coverage_wording(body):
    """Quote coverage wording; never infer a date from payment or due dates."""
    lines = str(body or '').splitlines()
    results = []
    cue = re.compile(r'coverage|cover(?:s|ed|ing)?\s+(?:dates?|lessons?|classes|the\s+period)|starting\s+(?:on\s+|from\s+)?|start\s*date|starts?\s+(?:on|from)|first\s+(?:class|lesson)|(?:lesson|class)\s+dates|覆盖|起始|开始|课次日期', re.I)
    from_date = re.compile(r'\b(?:lessons?|classes|semester|tuition|package)\b.*\b(?:from|beginning)\b.*\d', re.I)
    for index, line in enumerate(lines):
        text = line.strip()
        if not text or re.match(r'^(?:due date|payment date|paid (?:on|at)|invoice date|付款日期|到期日期)\s*[:：]', text, re.I):
            continue
        if cue.search(text) or from_date.search(text):
            excerpt = [text]
            # Coverage labels sometimes have a date list on the following lines.
            for following in lines[index + 1:index + 15]:
                following = following.strip()
                if not following or re.match(r'^(?:amount|due date|payment|invoice|thank|hi |dear |package|student|teacher|course)\b', following, re.I):
                    break
                if not re.search(r'\d', following) or not re.search(r'\d[/-]\d|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d', following, re.I):
                    break
                excerpt.append(following)
            quoted = '\n'.join(excerpt)
            if quoted not in results:
                results.append(quoted)
    return results


def invoice_history(cur, invoice_id, table_exists):
    row = cur.execute('''SELECT id,student_name,amount,charge_lessons,status,created_at,
        coverage_title,coverage_class,coverage_start,coverage_note,notes
        FROM invoices WHERE id=?''', (invoice_id,)).fetchone()
    if not row:
        return None
    invoice = dict(zip(('id','student','amount','lessons','status','created_at','coverage_title','coverage_class','coverage_start','coverage_note','notes'), row))
    records = []
    thread_ids = []
    marks = ','.join('?' for _ in INVOICE_RELATIONS)
    if table_exists(cur, 'message_threads') and table_exists(cur, 'messages'):
        linked = cur.execute(f'''SELECT id,subject,parent_id FROM message_threads
            WHERE related_type IN ({marks}) AND related_id=? ORDER BY id''', (*INVOICE_RELATIONS, invoice_id)).fetchall()
        # Old threads without a typed relation must name this exact invoice AND child.
        legacy = cur.execute('''SELECT id,subject,parent_id FROM message_threads
            WHERE student_name=? AND COALESCE(related_type,'')='' AND COALESCE(related_id,0)=0 ORDER BY id''', (invoice['student'],)).fetchall()
        exact_invoice = re.compile(r'\binvoice\s*#\s*' + str(invoice_id) + r'(?!\d)\b', re.I)
        for tid, subject, parent_id in linked + [(tid, subject, pid) for tid, subject, pid in legacy if exact_invoice.search(subject or '')]:
            if tid in thread_ids:
                continue
            thread_ids.append(tid)
            messages = cur.execute('''SELECT id,sender_role,sender_name,recipient_role,body,channel,created_at
                FROM messages WHERE thread_id=? ORDER BY created_at,id''', (tid,)).fetchall()
            for mid, role, sender, recipient, body, channel, at in messages:
                outbound = str(role or '').lower() in OUTBOUND_ROLES and (
                    str(recipient or '').lower() == 'parent' or
                    (str(recipient or '').lower() == 'participants' and parent_id is not None))
                records.append(dict(key=f'message-{mid}', title=subject or 'Invoice message', body=body or '', at=at or '',
                    source='Message record' if outbound else 'Conversation reply / event', channel=channel or 'in_app',
                    sender=sender or role or 'Unknown', outbound=outbound, href=f'/message_thread/{tid}', status='Recorded'))
    if table_exists(cur, 'notification_delivery_queue'):
        # Only successful deliveries are represented as sent communications. Drafts,
        # pending jobs and failed attempts are not evidence of what a parent received.
        deliveries = cur.execute(f'''SELECT id,title,body,channel,created_at,sent_at,related_type,related_id
            FROM notification_delivery_queue WHERE user_role='parent'
            AND status IN ('sent','delivered') AND
            ((related_type IN ({marks}) AND related_id=?)
             {('OR (related_type=\'message\' AND related_id IN (SELECT id FROM messages WHERE thread_id IN (' + ','.join('?' for _ in thread_ids) + ')))') if thread_ids else ''})
            ORDER BY COALESCE(sent_at,created_at),id''', (*INVOICE_RELATIONS, invoice_id, *thread_ids)).fetchall()
        for qid, title, body, channel, created, sent, relation, rid in deliveries:
            records.append(dict(key=f'delivery-{qid}',title=title or 'Invoice notification',body=body or '',at=sent or created or '',
                source='Sent notification',channel=channel or '',sender='H-Music',outbound=True,href='',status='Sent'))
    if table_exists(cur, 'notifications'):
        notifications = cur.execute(f'''SELECT id,title,body,created_at FROM notifications
            WHERE user_role='parent' AND related_type IN ({marks}) AND related_id=? ORDER BY created_at,id''',
            (*INVOICE_RELATIONS, invoice_id)).fetchall()
        for nid, title, body, at in notifications:
            records.append(dict(key=f'notification-{nid}',title=title or 'Invoice notification',body=body or '',at=at or '',
                source='Parent app notification',channel='in_app',sender='H-Music',outbound=True,href='',status='Recorded'))
    records.sort(key=lambda item: (str(item['at']), item['key']))
    coverage = []
    for record in records:
        if record['outbound']:
            for excerpt in coverage_wording(record['body']):
                coverage.append(dict(text=excerpt, key=record['key'], at=record['at'], source=record['source']))
    return dict(invoice=invoice, records=records, coverage=coverage)


def render_history(data):
    inv = data['invoice']
    iid = int(inv['id'])
    e = lambda value: escape(str(value or ''), quote=True)
    excerpts = ''.join(f'<li><a href="#{e(c["key"])}">{e(c["source"])} · {e(c["at"])}</a><pre>{e(c["text"])}</pre></li>' for c in data['coverage'])
    coverage = ('<ul class="coverage-list">' + excerpts + '</ul>') if excerpts else '<p class="muted">No explicit coverage dates or starting date were found in the linked outgoing messages. Review the original wording below; dates have not been inferred.</p>'
    current = ''.join(f'<div><dt>{label}</dt><dd>{e(inv[field]) or "Not recorded"}</dd></div>' for field, label in (
        ('coverage_title','Coverage title'),('coverage_class','Class / package'),('coverage_start','Coverage starts'),('coverage_note','Coverage note'),('notes','Invoice notes')))
    originals = []
    for record in data['records']:
        originals.append(f'''<article id="{e(record['key'])}" class="message"><header><h3>{e(record['title'])}</h3>
        <p>{e(record['source'])} · {e(record['channel'])} · {e(record['at'])} · {e(record['status'])}</p>
        <p>From: {e(record['sender'])}</p></header><pre>{e(record['body'])}</pre>
        {('<a href="'+e(record['href'])+'">Open original conversation</a>') if record['href'] else ''}</article>''')
    originals = ''.join(originals) or '<p class="muted">No original message or successful notification delivery is linked to this invoice. This does not mean the family was never contacted. No billing history has been reconstructed from payment dates.</p>'
    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Invoice #{iid} · Original billing details</title><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f5f7fb;color:#17243b;font:14px/1.55 system-ui,sans-serif}}
    main{{max-width:1080px;margin:28px auto;padding:0 20px 40px}}h1{{font-size:26px;margin:8px 0}}h2{{font-size:18px;margin-top:0}}h3{{font-size:15px;margin:0}}
    a{{color:#1261aa}}.actions{{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}}.button{{border:1px solid #d5deec;border-radius:8px;padding:8px 12px;background:#fff;text-decoration:none}}
    section,.message{{background:#fff;border:1px solid #e0e6ef;border-radius:12px;padding:20px;margin:16px 0}}.message{{scroll-margin-top:20px}}.message header p{{color:#60708a;font-size:12px;margin:4px 0}}
    .muted{{color:#60708a}}pre{{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;margin:14px 0}}.summary{{display:flex;gap:12px 28px;flex-wrap:wrap}}.summary b{{display:block;font-size:18px}}
    dl{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}dt{{font-size:12px;color:#60708a}}dd{{margin:2px 0;white-space:pre-wrap;overflow-wrap:anywhere}}.coverage-list{{padding-left:22px}}li{{margin:12px 0}}
    @media(max-width:600px){{main{{padding:0 12px}}dl{{grid-template-columns:1fr}}section,.message{{padding:14px}}}}
    </style></head><body><main><a href="/student/{e(quote(str(inv['student']),safe=''))}">Student / Family billing</a>
    <h1>Invoice #{iid} · {e(inv['student'])}</h1><div class="summary"><span>Amount<b>${float(inv['amount'] or 0):,.2f}</b></span><span>Lessons<b>{float(inv['lessons'] or 0):g}</b></span><span>Status<b>{e(inv['status'])}</b></span><span>Invoice created<b>{e(inv['created_at'])}</b></span></div>
    <nav class="actions"><a class="button" href="/edit_invoice/{iid}">Edit invoice</a><a class="button" href="/owner/invoice/{iid}/documents">Invoice / receipt PDFs</a><a class="button" href="/invoices">All invoices</a></nav>
    <section><h2>Coverage recorded in original messages</h2><p class="muted">Exact wording from linked outgoing records, with its source and timestamp. Payment and due dates are not used to calculate coverage.</p>{coverage}</section>
    <details><summary>Current invoice fields (may differ from the original message)</summary><section><dl>{current}</dl></section></details>
    <section><h2>Original messages and sent notifications</h2><p class="muted">Messages are shown as recorded, including replies. Delivery records marked Sent have a successful delivery status. Unsent drafts are excluded.</p></section>{originals}</main></body></html>'''


def install_invoice_history(app, api):
    @app.route('/owner/invoice/<int:invoice_id>')
    def owner_invoice_history(invoice_id):
        if not api['require_owner']():
            return redirect('/owner_login')
        conn = api['sqlite3'].connect('hmusic.db')
        try:
            data = invoice_history(conn.cursor(), invoice_id, api['sqlite_table_exists'])
            if data is None:
                abort(404)
            response = make_response(render_history(data))
            response.headers['Cache-Control'] = 'private, no-store'
            return response
        finally:
            conn.close()
