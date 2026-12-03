"""Owner-only, recipient-scoped invoice reminder review before any delivery."""
import hashlib
import json
import secrets
import time
from html import escape
from flask import request,session,make_response


def ensure_schema(cur):
    cur.execute('''CREATE TABLE IF NOT EXISTS invoice_email_reviews(
        id TEXT PRIMARY KEY, invoice_id INTEGER NOT NULL, parent_id INTEGER NOT NULL,
        owner_key TEXT NOT NULL, fingerprint TEXT NOT NULL, destination TEXT NOT NULL,
        subject TEXT NOT NULL, body TEXT NOT NULL, pdf_url TEXT NOT NULL,
        expires_at INTEGER NOT NULL, status TEXT NOT NULL, queue_id INTEGER)''')


def review(cur,conn,invoice,parent,title,body,return_to,api):
    """Returns (response, subject, body, review_id); only reviewed claims may send."""
    ensure_schema(cur)
    owner_key=session.setdefault('invoice_email_review_key',secrets.token_urlsafe(24))
    digest=hashlib.sha256(json.dumps([list(invoice[:14]),list(parent)],default=str,sort_keys=True).encode()).hexdigest()
    action=request.form.get('email_action','draft')
    rid=request.form.get('review_id','')
    def reject(message,status=409):
        return (make_response('<h1>Email needs review</h1><p>'+escape(message)+'</p><a href="'+escape(request.path)+'">Start a new preview</a>',status),None,None,None)
    if not api['parent_has_student_permission'](parent[0],invoice[1],'view_billing'):
        return reject('This payer no longer has billing access.',403)
    if str(invoice[3]).lower() not in ('unpaid','failed','payment_failed','pending'):
        return reject('This invoice is closed or payment may be in progress. No reminder was sent.')
    if action=='draft':
        # The same attachment link shown here is added to the reviewed email.
        token=api['invoice_document_token'](cur,invoice[0],parent[0])
        pdf_url=api['public_url_for']('/invoice-share/'+token+'/invoice.pdf')
        rid=secrets.token_urlsafe(32)
        cur.execute("INSERT INTO invoice_email_reviews(id,invoice_id,parent_id,owner_key,fingerprint,destination,subject,body,pdf_url,expires_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,'draft')",
            (rid,invoice[0],parent[0],owner_key,digest,parent[2],title,body,pdf_url,int(time.time())+1800))
        conn.commit()
    row=cur.execute('SELECT fingerprint,destination,subject,body,pdf_url,expires_at,status FROM invoice_email_reviews WHERE id=? AND invoice_id=? AND parent_id=? AND owner_key=?',
                    (rid,invoice[0],parent[0],owner_key)).fetchone()
    if not row or row[5]<int(time.time()):return reject('The preview expired. Review a new email before sending.')
    if row[0]!=digest or row[1]!=parent[2]:return reject('The invoice or recipient changed. Review a new email before sending.')
    if row[6] not in ('draft','reviewed'):return reject('This email was already submitted. Check its delivery status before sending another reminder.')
    if action=='review':
        title=request.form.get('email_subject','').strip();body=request.form.get('email_body','').strip()
        if not title or len(title)>200 or '\n' in title or '\r' in title or not body or len(body)>10000:
            return reject('Enter a subject up to 200 characters and email text up to 10,000 characters.',400)
        cur.execute("UPDATE invoice_email_reviews SET subject=?,body=?,status='reviewed' WHERE id=? AND status IN ('draft','reviewed')",(title,body,rid));conn.commit()
        row=cur.execute('SELECT fingerprint,destination,subject,body,pdf_url,expires_at,status FROM invoice_email_reviews WHERE id=?',(rid,)).fetchone()
    elif action=='confirm_send':
        if row[6]!='reviewed':return reject('Review the complete email before confirming send.')
        cur.execute("UPDATE invoice_email_reviews SET status='sending' WHERE id=? AND status='reviewed'",(rid,))
        if cur.rowcount!=1:return reject('This email was already submitted.')
        conn.commit()
        return None,row[2],row[3]+'\n\nView / download Invoice PDF:\n'+row[4],rid
    elif action not in ('draft','edit'):
        return reject('Unknown email action.',400)
    final=row[6]=='reviewed' and action!='edit'
    common=f'<input type="hidden" name="review_id" value="{escape(rid,quote=True)}"><input type="hidden" name="return_to" value="{escape(return_to,quote=True)}">'
    subject=escape(row[2]);text=escape(row[3]);pdf=escape(row[4],quote=True)
    if final:
        from message_email import render_content
        plain,html=render_content(api,row[3]+'\n\nView / download Invoice PDF:\n'+row[4],api['public_url_for'](f'/parent_invoice/{invoice[0]}'))
        text=escape(plain)
        content=f'''<h2>Subject: {subject}</h2><iframe title="Email HTML preview" sandbox="" srcdoc="{escape(html,quote=True)}" style="width:100%;height:480px;border:1px solid #dce3ec"></iframe>
        <details><summary>View complete plain-text Email</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{text}</pre></details>
        <p>Included automatically: View / download Invoice PDF<br><a href="{pdf}" target="_blank" rel="noopener">{pdf}</a></p>
        <p><strong>Attachment:</strong> Invoice #{invoice[0]} PDF</p>
        <form method="post">{common}<input type="hidden" name="email_action" value="confirm_send"><button>Confirm and send Email</button></form>
        <form method="post">{common}<input type="hidden" name="email_action" value="edit"><button class="secondary">Back to edit</button></form>'''
    else:
        content=f'''<form method="post">{common}<input type="hidden" name="email_action" value="review">
        <label>Subject<input name="email_subject" maxlength="200" required value="{subject}"></label>
        <label>Email body<textarea name="email_body" rows="16" maxlength="10000" required>{text}</textarea></label>
        <p>Attached automatically: <a href="{pdf}" target="_blank" rel="noopener">Preview Invoice #{invoice[0]} PDF</a>. Its download link is included below your message.</p>
        <button>Review complete Email</button></form>'''
    response=make_response(f'''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Review invoice reminder Email</title>
    <style>body{{font:15px system-ui;background:#f5f7fb;color:#172033;padding:24px}}main{{max-width:850px;margin:auto;background:white;padding:28px;border-radius:12px}}label{{display:block;margin:16px 0}}input,textarea{{display:block;width:100%;box-sizing:border-box;padding:12px;font:inherit}}button{{padding:12px 18px;background:#2273ba;color:white;border:0;border-radius:7px;cursor:pointer}}.secondary{{background:#64748b}}pre{{padding:20px;background:#f5f7fb;font:inherit}}a{{overflow-wrap:anywhere}}</style></head><body><main>
    <h1>{'Review complete Email' if final else 'Edit invoice reminder Email'}</h1><p><strong>From:</strong> info@h-musicandarts.com</p><p><strong>To:</strong> {escape(parent[1])} &lt;{escape(parent[2])}&gt;</p>
    <p>Invoice #{invoice[0]} · {escape(invoice[1])} · Nothing has been sent.</p>{content}<p><a href="{escape(return_to,quote=True)}">Cancel without sending</a></p></main></body></html>''')
    response.headers['Cache-Control']='private, no-store';response.headers['Referrer-Policy']='no-referrer'
    return response,None,None,rid
