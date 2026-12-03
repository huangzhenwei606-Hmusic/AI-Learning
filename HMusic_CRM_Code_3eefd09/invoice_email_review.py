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
    cur.execute('PRAGMA table_info(invoice_email_reviews)')
    columns={x[1] for x in cur.fetchall()}
    for name,definition in [('send_email','INTEGER NOT NULL DEFAULT 1'),('send_sms','INTEGER NOT NULL DEFAULT 0'),('sms_queue_id','INTEGER'),('sms_body',"TEXT NOT NULL DEFAULT ''")]:
        if name not in columns:cur.execute(f'ALTER TABLE invoice_email_reviews ADD COLUMN {name} {definition}')


def review(cur,conn,invoice,parent,title,body,return_to,api):
    """Returns (response, subject, body, review_id); only reviewed claims may send."""
    ensure_schema(cur)
    owner_key=session.setdefault('invoice_email_review_key',secrets.token_urlsafe(24))
    phone_row=cur.execute('SELECT phone FROM parent_profiles WHERE id=?',(parent[0],)).fetchone()
    phone=api['hmusic_normalize_sms_phone'](phone_row[0] if phone_row else '')
    allocation=cur.execute('SELECT amount,status FROM invoice_allocations WHERE invoice_id=? AND parent_id=?',(invoice[0],parent[0])).fetchone()
    digest=hashlib.sha256(json.dumps([list(invoice[:14]),list(parent),phone,list(allocation) if allocation else None],default=str,sort_keys=True).encode()).hexdigest()
    action=request.form.get('email_action','draft')
    rid=request.form.get('review_id','')
    def reject(message,status=409):
        return (make_response('<h1>Reminder needs review</h1><p>'+escape(message)+'</p><a href="'+escape(request.path)+'">Start a new preview</a>',status),None,None,None)
    if not api['parent_has_student_permission'](parent[0],invoice[1],'view_billing'):
        return reject('This payer no longer has billing access.',403)
    if str(invoice[3]).lower() not in ('unpaid','failed','payment_failed','pending'):
        return reject('This invoice is closed or payment may be in progress. No reminder was sent.')
    email_valid=api['hmusic_is_real_email'](parent[2])
    default_sms=f'Hi {parent[1]}, invoice #{invoice[0]} for {invoice[1]} is ready. Amount due: ${api["hmusic_money"](allocation[0] if allocation else invoice[2])}. Please review your invoice using the link below.'
    if action=='draft':
        # The same attachment link shown here is added to the reviewed email.
        token=api['invoice_document_token'](cur,invoice[0],parent[0])
        pdf_url=api['public_url_for']('/invoice-share/'+token+'/invoice.pdf')
        rid=secrets.token_urlsafe(32)
        cur.execute("INSERT INTO invoice_email_reviews(id,invoice_id,parent_id,owner_key,fingerprint,destination,subject,body,pdf_url,expires_at,status,send_email,send_sms,sms_body) VALUES(?,?,?,?,?,?,?,?,?,?,'draft',?,?,?)",
            (rid,invoice[0],parent[0],owner_key,digest,parent[2],title,body,pdf_url,int(time.time())+1800,int(email_valid),int(not email_valid and bool(phone)),default_sms))
        conn.commit()
    row=cur.execute('SELECT fingerprint,destination,subject,body,pdf_url,expires_at,status,send_email,send_sms,sms_body FROM invoice_email_reviews WHERE id=? AND invoice_id=? AND parent_id=? AND owner_key=?',
                    (rid,invoice[0],parent[0],owner_key)).fetchone()
    if not row or row[5]<int(time.time()):return reject('The preview expired. Review a new reminder before sending.')
    if row[0]!=digest or row[1]!=parent[2]:return reject('The invoice or recipient changed. Review a new email before sending.')
    if row[6] not in ('draft','reviewed'):return reject('This reminder was already submitted. Check its delivery status before sending another reminder.')
    if action in ('review','review_channels'):
        title=request.form.get('email_subject',row[2]).strip();body=request.form.get('email_body',row[3]).strip()
        sms_body=request.form.get('sms_body',row[9] or default_sms).strip()
        send_email=request.form.get('send_email')=='1' if request.form.get('channels_present')=='1' else bool(row[7])
        send_sms=request.form.get('send_sms')=='1' if request.form.get('channels_present')=='1' else bool(row[8])
        if send_email and not email_valid:return reject('This payer needs a valid email address for Email delivery.',400)
        if send_sms and not phone:return reject('Add a valid mobile phone number for this payer before SMS delivery.',400)
        if send_sms and (not sms_body or len(sms_body)>900):return reject('Enter SMS text between 1 and 900 characters.',400)
        if not send_email and not send_sms:return reject('Choose Email or SMS (text message).',400)
        if not title or len(title)>200 or '\n' in title or '\r' in title or (send_email and not body) or len(body)>10000:
            return reject('Enter a subject up to 200 characters and email text up to 10,000 characters.',400)
        cur.execute("UPDATE invoice_email_reviews SET subject=?,body=?,send_email=?,send_sms=?,sms_body=?,status='reviewed' WHERE id=? AND status IN ('draft','reviewed')",(title,body,int(send_email),int(send_sms),sms_body,rid));conn.commit()
        row=cur.execute('SELECT fingerprint,destination,subject,body,pdf_url,expires_at,status,send_email,send_sms,sms_body FROM invoice_email_reviews WHERE id=?',(rid,)).fetchone()
    elif action=='confirm_send':
        if row[8] and (not phone or not api['sms_config_status']()[0]):return reject('SMS destination or provider is unavailable. Nothing was submitted.',503)
        if row[6]!='reviewed':return reject('Review the selected channels before confirming send.')
        cur.execute("UPDATE invoice_email_reviews SET status='sending' WHERE id=? AND status='reviewed'",(rid,))
        if cur.rowcount!=1:return reject('This reminder was already submitted.')
        conn.commit()
        return None,row[2],row[3]+'\n\nView / download Invoice PDF:\n'+row[4],rid
    elif action not in ('draft','edit'):
        return reject('Unknown email action.',400)
    final=row[6]=='reviewed' and action!='edit'
    common=f'<input type="hidden" name="review_id" value="{escape(rid,quote=True)}"><input type="hidden" name="return_to" value="{escape(return_to,quote=True)}">'
    subject=escape(row[2]);text=escape(row[3]);pdf=escape(row[4],quote=True)
    channels=f'''<fieldset><legend>Send by (choose one or both)</legend><input type="hidden" name="channels_present" value="1">
        <label><input style="display:inline;width:auto" type="checkbox" name="send_email" value="1" {'checked' if row[7] else ''} {'disabled' if not email_valid else ''}> Email</label>
        <label><input style="display:inline;width:auto" type="checkbox" name="send_sms" value="1" {'checked' if row[8] else ''} {'disabled' if not phone else ''}> SMS (text message)</label></fieldset>'''
    recipient=escape(parent[1])+((' &lt;'+escape(parent[2])+'&gt;') if parent[2] else ' · email missing')
    if row[8] and not row[7]:recipient=escape(parent[1])+' · '+escape(phone or 'mobile phone missing')
    sms_preview='H-Music: '+row[2]+'\n'+(row[9] or default_sms)+'\n'+api['public_url_for'](f'/parent_invoice/{invoice[0]}')
    channel_names=' + '.join(name for enabled,name in [(row[7],'Email'),(row[8],'SMS (text message)')] if enabled)
    if final:
        from message_email import render_content
        plain,html=render_content(api,row[3]+'\n\nView / download Invoice PDF:\n'+row[4],api['public_url_for'](f'/parent_invoice/{invoice[0]}'))
        text=escape(plain)
        email_preview=f'''<h2>Email preview</h2><iframe title="Email HTML preview" sandbox="" srcdoc="{escape(html,quote=True)}" style="width:100%;height:480px;border:1px solid #dce3ec"></iframe>
        <details><summary>View complete plain-text Email</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{text}</pre></details>
        <p>Included automatically: View / download Invoice PDF<br><a href="{pdf}" target="_blank" rel="noopener">{pdf}</a></p>
        <p><strong>Attachment:</strong> Invoice #{invoice[0]} PDF</p>''' if row[7] else ''
        message_preview=f'<h2>SMS preview · {escape(phone or "mobile phone missing")}</h2><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{escape(sms_preview)}</pre><p>Invoice PDF can be downloaded from the invoice page. SMS does not attach a PDF file.</p>' if row[8] else ''
        content=f'''<h2>Selected: {channel_names}</h2><h2>Subject: {subject}</h2>{email_preview}{message_preview}
        <p><a href="{pdf}" target="_blank" rel="noopener">Preview Invoice #{invoice[0]} PDF</a></p>
        <form method="post">{common}{channels}<input type="hidden" name="email_action" value="review_channels"><button class="secondary">Review selected channels</button></form>
        <form method="post">{common}<input type="hidden" name="email_action" value="confirm_send"><button data-confirm-send>{'Confirm and send Email' if row[7] and not row[8] else 'Confirm and send SMS' if row[8] and not row[7] else 'Confirm and send Email + SMS'}</button></form>
        <form method="post">{common}<input type="hidden" name="email_action" value="edit"><button class="secondary">Back to edit</button></form>'''
    else:
        content=f'''<form method="post">{common}<input type="hidden" name="email_action" value="review">
        {channels}<label>Subject<input name="email_subject" maxlength="200" required value="{subject}"></label>
        <label>Email body<textarea name="email_body" rows="16" maxlength="10000">{text}</textarea></label>
        <label>SMS text<textarea name="sms_body" rows="5" maxlength="900">{escape(row[9] or default_sms)}</textarea></label><p>SMS includes the verified invoice link automatically. Mobile: {escape(phone or 'missing')}</p>
        <p>Invoice PDF: <a href="{pdf}" target="_blank" rel="noopener">Preview Invoice #{invoice[0]} PDF</a>. SMS links to the invoice page; Email includes the PDF attachment.</p>
        <button>Review selected channels</button></form>'''
    response=make_response(f'''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Review invoice reminder</title>
    <style>body{{font:15px system-ui;background:#f5f7fb;color:#172033;padding:24px}}main{{max-width:850px;margin:auto;background:white;padding:28px;border-radius:12px}}label{{display:block;margin:16px 0}}input,textarea{{display:block;width:100%;box-sizing:border-box;padding:12px;font:inherit}}button{{padding:12px 18px;background:#2273ba;color:white;border:0;border-radius:7px;cursor:pointer}}.secondary{{background:#64748b}}pre{{padding:20px;background:#f5f7fb;font:inherit}}a{{overflow-wrap:anywhere}}</style></head><body><main>
    <h1>{'Review complete reminder' if final else 'Edit invoice reminder'}</h1><p><strong>From:</strong> info@h-musicandarts.com</p><p><strong>To:</strong> {recipient}</p>
    <p>Invoice #{invoice[0]} · {escape(invoice[1])} · Nothing has been sent.</p>{content}<p><a href="{escape(return_to,quote=True)}">Cancel without sending</a></p></main><script>document.querySelectorAll('[name=send_email],[name=send_sms]').forEach(el=>el.addEventListener('change',()=>{{const button=document.querySelector('[data-confirm-send]');if(button){{button.disabled=true;button.textContent='Review selected channels before sending';}}}}));</script></body></html>''')
    response.headers['Cache-Control']='private, no-store';response.headers['Referrer-Policy']='no-referrer'
    return response,None,None,rid
