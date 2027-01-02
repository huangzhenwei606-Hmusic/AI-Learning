"""Guardian-scoped billing PDFs and immutable document-only version storage."""
from io import BytesIO
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP
from html import escape
import json
import hashlib
import base64
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import abort, make_response, redirect, session, request

LOGO = Path(__file__).parent / 'static' / 'hmusic-icon.png'


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)


def ensure_document_schema(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS billing_document_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, document_key TEXT NOT NULL,
        kind TEXT NOT NULL, fingerprint TEXT NOT NULL, snapshot_json TEXT NOT NULL,
        pdf_base64 TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL,
        UNIQUE(document_key,kind,fingerprint))""")


def save_document(cur, doc, kind='invoice', actor='automatic'):
    """Immutable bytes and data; repeating an unchanged render reuses its version."""
    if kind not in ('invoice','receipt'): abort(404)
    if kind=='receipt' and not doc['paid']: abort(409)
    ensure_document_schema(cur)
    frozen=dict(doc,layout_version=2)
    # Invoice is the issued request; settlement changes belong on the receipt.
    if kind=='invoice':
        frozen.update(paid=False,paid_at=None,method='',status='unpaid',paid_amount=money(0))
    payload=json.dumps(frozen,sort_keys=True,default=str,ensure_ascii=False)
    digest=hashlib.sha256(payload.encode()).hexdigest()
    row=cur.execute('SELECT id,pdf_base64 FROM billing_document_versions WHERE document_key=? AND kind=? AND fingerprint=?',
                    (doc['number'],kind,digest)).fetchone()
    if not row:
        content=build_pdf(frozen,kind)
        cur.execute("""INSERT INTO billing_document_versions(document_key,kind,fingerprint,snapshot_json,pdf_base64,created_at,actor)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(document_key,kind,fingerprint) DO NOTHING""",
            (doc['number'],kind,digest,payload,base64.b64encode(content).decode(),
             datetime.now(ZoneInfo('America/Los_Angeles')).isoformat(),str(actor)))
        row=cur.execute('SELECT id,pdf_base64 FROM billing_document_versions WHERE document_key=? AND kind=? AND fingerprint=?',
                        (doc['number'],kind,digest)).fetchone()
    return row[0],base64.b64decode(row[1])


def render_family_documents(cur,batch_id,actor='automatic'):
    doc=family_document(cur,batch_id)
    save_document(cur,doc,'invoice',actor)
    if doc['paid']:save_document(cur,doc,'receipt',actor)


def render_invoice_documents(cur,invoice_id,actor='automatic'):
    cur.execute('SELECT parent_id FROM invoice_allocations WHERE invoice_id=?',(invoice_id,))
    for pid, in cur.fetchall():
        cur.execute('SELECT status FROM invoices WHERE id=?',(invoice_id,))
        status=cur.fetchone()
        if not status or status[0] in ('draft','void','waived','cancelled','canceled','pending_owner_approval'):continue
        doc=invoice_document(cur,invoice_id,pid)
        save_document(cur,doc,'invoice',actor)
        if doc['paid']:save_document(cur,doc,'receipt',actor)


def document_links(base, paid=False):
    links = f'<a class="billing-download" href="{escape(base)}/invoice.pdf?view=1">Download Invoice</a>'
    if paid:
        links += f'<a class="billing-download receipt-download" href="{escape(base)}/receipt.pdf?view=1">Download Receipt</a>'
    else:
        links += '<small class="receipt-help">Receipt available after payment is confirmed.</small>'
    return '<div class="billing-downloads">' + links + '</div>'


# Match the approved invoice and its exact coverage, without publishing payer data.
CORRECTED_COVERAGE = 'cff5746e64ffbd55b0304a2ba5762c34f8141e751b281abaa4fc4a14ac226ba8'


def itemize_fees(cur,doc):
    """Separate linked add-ons while keeping this payer's assigned total exact."""
    cur.execute('PRAGMA table_info(student_ledger)')
    columns={x[1] for x in cur.fetchall()}
    if not {'entry_type','amount','description','related_invoice_id','created_at'}.issubset(columns):return doc
    result=[]
    for line in doc['lines']:
        if not line.get('lessons'):
            result.append(line);continue
        # The shared enrollment also serves the previous term. Only this
        # corrected invoice has a different contractual lesson duration.
        coverage_key = f"{line['invoice_id']}|{line['course']}"
        if (hashlib.sha256(coverage_key.encode()).hexdigest() == CORRECTED_COVERAGE
                and cur.execute("""SELECT 1 FROM student_ledger WHERE related_invoice_id=?
                    AND entry_type='voided_extra_charge' AND waived_at IS NOT NULL""",
                                (line['invoice_id'],)).fetchone()):
            line = dict(line, duration=45)
        rows=cur.execute("""SELECT entry_type,amount,description,created_at FROM student_ledger
            WHERE related_invoice_id=? AND entry_type IN ('invoiced_last_min_fee','invoiced_extra_charge') AND amount>0 ORDER BY id""",(line['invoice_id'],)).fetchall()
        total=cur.execute('SELECT amount FROM invoices WHERE id=?',(line['invoice_id'],)).fetchone()
        if not rows or not total or not total[0]:result.append(line);continue
        fees=[]
        for category,amount,description,recorded in rows:
            share=money(money(amount)*money(line['amount'])/money(total[0]))
            if not share:continue
            fees.append(dict(invoice_id=line['invoice_id'],student=line['student'],lessons=0,amount=share,
                course='Last-minute cancellation fee' if category=='invoiced_last_min_fee' else 'Additional charge',teacher='',
                note=str(description or '').split(' | Actor:',1)[0],coverage=f'Recorded: {recorded}' if recorded else ''))
        fee_total=sum(x['amount'] for x in fees)
        if fee_total>money(line['amount']):abort(409,'Invoice fees need review.')
        result.append(dict(line,amount=money(line['amount'])-fee_total));result.extend(fees)
    doc['lines']=result
    return doc


def invoice_document(cur, invoice_id, parent_id, *, owner_preview=False):
    cur.execute('''SELECT i.id,i.student_name,i.charge_lessons,i.amount,i.status,i.created_at,
        i.due_date,i.coverage_title,i.coverage_class,i.coverage_start,i.coverage_note,
        e.course_type_name,e.teacher_name,e.duration,
        ia.id,ia.amount,ia.status,ia.payment_method,ia.paid_at,pp.parent_name
        FROM invoices i LEFT JOIN enrollments e ON e.id=i.enrollment_id
        JOIN invoice_allocations ia ON ia.invoice_id=i.id AND ia.parent_id=?
        JOIN parent_profiles pp ON pp.id=ia.parent_id WHERE i.id=?''', (parent_id,invoice_id))
    r = cur.fetchone()
    if not r or r[4] in ('draft','void','waived','cancelled','canceled') or (r[4]=='pending_owner_approval' and not owner_preview):
        abort(404)
    line = dict(invoice_id=r[0],student=r[1],lessons=r[2],amount=money(r[15]),
                course=r[8] or r[11] or '',teacher=r[12] or '',duration=r[13],
                coverage=r[7] or '',start=r[9] or '',note=r[10] or '')
    # A split payer sees only their assigned amount, never another guardian's details.
    partial = money(r[15]) != money(r[3])
    doc = dict(number=f'I-{r[0]}-A{r[14]}',title=f'Invoice #{r[0]}',payer=r[19],
        issued=r[5],due=r[6],status=r[16],paid=r[16]=='paid',paid_at=r[18],method=r[17],
        total=money(r[15]),lines=[line],share=partial,receipt_number=f'R-I{r[0]}-A{r[14]}')

    # Fees are separate from tuition and must appear in the receipt across all entrypoints.
    cur.execute('PRAGMA table_info(quick_payment_links)')
    if cur.fetchall() and doc['paid']:
        cur.execute("SELECT fee_cents FROM quick_payment_links WHERE allocation_id=? AND status='paid' AND method='card' ORDER BY attempt_started DESC LIMIT 1",(r[14],))
        fee=cur.fetchone()
        if fee and fee[0]:
            amount=money(Decimal(fee[0])/100)
            doc['lines'].append(dict(invoice_id=r[0],student='Credit card surcharge',lessons=0,amount=amount,course='',teacher=''))
            doc['total']+=amount
    return itemize_fees(cur,doc)


def family_document(cur, batch_id):
    cur.execute('''SELECT fp.id,pp.parent_name,fp.created_at,fp.status,fp.paid_at,
        fp.method,fp.total_cents FROM family_payments fp JOIN parent_profiles pp
        ON pp.id=fp.parent_id WHERE fp.id=?''',(batch_id,))
    r=cur.fetchone()
    if not r or r[3]=='cancelled': abort(404)
    cur.execute('''SELECT fi.invoice_id,fi.student_name,fi.lessons,fi.amount_cents,
        COALESCE(NULLIF(i.coverage_class,''),fi.course_name),fi.teacher_name,i.coverage_title,i.coverage_start,i.coverage_note,
        ia.paid_at,ia.status,e.duration FROM family_payment_items fi JOIN invoices i ON i.id=fi.invoice_id
        LEFT JOIN enrollments e ON e.id=i.enrollment_id
        JOIN invoice_allocations ia ON ia.id=fi.allocation_id
        WHERE fi.family_payment_id=? ORDER BY fi.invoice_id,fi.allocation_id''',(batch_id,))
    rows=cur.fetchall()
    if not rows or sum(x[3] for x in rows)!=r[6]: abort(409)
    paid=r[3]=='paid' and all(x[10]=='paid' for x in rows)
    dates=[str(x[9]) for x in rows if x[9]]
    doc=dict(number=f'F-{r[0]}',title=f'Family invoice #{r[0]}',payer=r[1],issued=r[2],due='',
        status=r[3],paid=paid,paid_at=max(dates) if dates else r[4],method=r[5],
        total=money(Decimal(r[6])/100),paid_amount=money(Decimal(sum(x[3] for x in rows if x[10]=='paid'))/100),share=True,receipt_number=f'R-F{r[0]}',
        lines=[dict(invoice_id=x[0],student=x[1],lessons=x[2],amount=money(Decimal(x[3])/100),
                    course=x[4] or '',teacher=x[5] or '',coverage=x[6] or '',start=x[7] or '',note=x[8] or '',duration=x[11]) for x in rows])
    return itemize_fees(cur,doc)


def build_pdf(doc, kind):
    if kind not in ('invoice','receipt'): abort(404)
    if kind=='receipt' and not doc['paid']: abort(409, 'Receipt is available only after payment is confirmed.')
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Flowable, KeepTogether
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.colors import HexColor
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    if 'STSong-Light' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    out=BytesIO()
    pdf=SimpleDocTemplate(out,pagesize=(612,792),leftMargin=44,rightMargin=44,topMargin=35,bottomMargin=44,
                         title=f'{kind.title()} {doc["number"]}',author='H-Music')
    style=ParagraphStyle('body',fontName='Helvetica',fontSize=9,leading=14,textColor=HexColor('#172033'),wordWrap='CJK')
    def p(text,size=9,bold=False):
        text=str(text or '')
        font='STSong-Light' if any(ord(c)>0x2ff for c in text) else ('Helvetica-Bold' if bold else 'Helvetica')
        return Paragraph(escape(text).replace('\n','<br/>'),ParagraphStyle('p',parent=style,fontName=font,fontSize=size,leading=size*1.45))
    class BrandLogo(Flowable):
        def __init__(self):
            super().__init__();self.width=42;self.height=42
        def draw(self):
            c=self.canv;c.saveState();clip=c.beginPath();clip.roundRect(0,0,42,42,7);c.clipPath(clip,stroke=0)
            c.drawImage(str(LOGO),-25,-25,width=92,height=92,mask='auto');c.restoreState()
    heading=Table([[BrandLogo(),[p(kind.upper(),23,True),p(doc['receipt_number'] if kind=='receipt' else doc['title'],11,True)]]],colWidths=[60,464])
    heading.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),0),('BOTTOMPADDING',(0,0),(-1,-1),0)]))
    story=[heading,Spacer(1,16)]
    state='Paid' if doc['paid'] else 'Payment processing' if doc['status'] in ('submitted','processing') else 'Unpaid'
    for text in [doc['title'] if kind=='receipt' else '',f'Status: {state}',f'Issued: {doc["issued"] or "Not recorded"}',
                 f'Payment due: {doc["due"]}' if doc.get('due') else '',
                 f'Paid: {doc["paid_at"] or "Date not recorded"}' if doc['paid'] else '',
                 'From: H-Music and Arts',
                 f'Parent / payer: {doc["payer"] or "Guardian"}']:
        if text:story.append(p(text))
    if doc.get('share'):story.extend([Spacer(1,6),p('Amounts shown cover this payer\'s assigned share. Lesson quantities describe each course package.')])
    story.append(Spacer(1,12))
    data=[[p('Student / Course',9,True),p('Lessons',9,True),p('Amount',9,True)]]
    for line in doc['lines']:
        course=line['course'] + (f' | {float(line["duration"]):g} min' if line.get('duration') else '')
        texts=[line['student'],f'Invoice #{line["invoice_id"]}',course,line.get('teacher','')]
        detail=[p(t,9,i==0) for i,t in enumerate(texts) if t]
        for label,key in [('Coverage','coverage'),('From','start'),('Course details','note')]:
            if line.get(key):detail.append(p(f'{label}: {line[key]}',8))
        data.append([detail,p(f'{float(line["lessons"]):g}' if line.get('lessons') else '-'),p(f'${money(line["amount"]):,.2f}')])
    table=Table(data,colWidths=[364,60,100],repeatRows=1,splitInRow=1,hAlign='LEFT')
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),HexColor('#f1f5f9')),('VALIGN',(0,0),(-1,-1),'TOP'),
        ('LEFTPADDING',(0,0),(-1,-1),10),('RIGHTPADDING',(0,0),(-1,-1),10),('TOPPADDING',(0,0),(-1,-1),8),
        ('BOTTOMPADDING',(0,0),(-1,-1),8),('LINEBELOW',(0,0),(-1,-1),.4,HexColor('#dce3ec'))]))
    tuition=sum(money(x['amount']) for x in doc['lines'] if x.get('lessons'))
    fees=money(doc['total'])-tuition
    story.extend([table,Spacer(1,14),p(f'Tuition subtotal: ${tuition:,.2f}'),p(f'Fees / other charges: ${fees:,.2f}'),Spacer(1,5),p(f'{"Total paid" if kind=="receipt" else "Invoice total"}: ${money(doc["total"]):,.2f}',13,True)])
    paid_amount=doc['total'] if doc['paid'] else money(doc.get('paid_amount',0))
    story.extend([Spacer(1,5),p(f'Amount paid: ${paid_amount:,.2f}'),p(f'Balance due: ${max(money(0),money(doc['total'])-money(paid_amount)):,.2f}',11,True)])
    if doc['paid']:story.extend([Spacer(1,10),p(f'Payment method: {doc["method"] or "Not recorded"}')])
    elif kind=='invoice':
        payment_text=[p('Payment options',11,True),p('Zelle: 6507977125'),
                      p('Include the student name and invoice number. Do not pay again if payment is processing.',8)]
        payment_block=payment_text
        if doc.get('payment_url'):
            from reportlab.graphics.barcode.qr import QrCodeWidget
            from reportlab.graphics.shapes import Drawing
            qr=QrCodeWidget(doc['payment_url']);bounds=qr.getBounds();size=bounds[2]-bounds[0]
            drawing=Drawing(72,72,transform=[72/size,0,0,72/size,0,0]);drawing.add(qr)
            payment_text.extend([Spacer(1,6),p('Pay securely online (link expires; contact H-Music if unavailable):',8),
                Paragraph('<link href="'+escape(doc['payment_url'],quote=True)+'" color="#2273ba">Open secure payment link</link>',style)])
            payment_table=Table([[payment_text,drawing]],colWidths=[430,94],hAlign='LEFT')
            payment_table.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),0),('RIGHTPADDING',(0,0),(-1,-1),8)]))
            payment_block=[payment_table]
        story.append(KeepTogether([Spacer(1,14),*payment_block,Spacer(1,12),p('Keep this invoice for your records.',9,True)]))
    if kind=='receipt':story.extend([Spacer(1,20),p('Thank you for your payment.',9,True)])
    def footer(canvas, document):
        canvas.setFont('Helvetica',8);canvas.setFillColor(HexColor('#64748b'))
        canvas.drawString(44,25,doc['number']);canvas.drawRightString(568,25,f'Page {document.page}')
    pdf.build(story,onFirstPage=footer,onLaterPages=footer)
    return out.getvalue()


def pdf_response(doc,kind,cur=None,owner=False):
    if kind not in ('invoice','receipt'):abort(404)
    if kind=='receipt' and not doc['paid']:abort(409, 'Receipt is available only after payment is confirmed.')
    content=None
    if cur is not None:
        version,content=save_document(cur,doc,kind)
        if request.args.get('version'):
            if not owner:abort(403)
            row=cur.execute('SELECT pdf_base64 FROM billing_document_versions WHERE id=? AND document_key=? AND kind=?',(request.args['version'],doc['number'],kind)).fetchone()
            if not row:abort(404)
            content=base64.b64decode(row[0]);version=request.args['version']
    filename=f'H-Music-{kind}-{doc["number"]}.pdf'
    if request.args.get('view')=='1':
        # Keep app navigation outside the PDF viewer; never trust a return URL parameter.
        base=request.path.rsplit('/',1)[0]
        url=escape(request.path+('?version='+str(int(request.args['version'])) if request.args.get('version','').isdigit() else ''))
        response=make_response(f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
            <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
            <title>{kind.title()} preview</title><link rel="stylesheet" href="/static/billing_documents.css?v=2">
            <script src="/static/billing_documents.js?v=2" defer></script></head>
            <body class="billing-document-view"><header class="document-toolbar">
                <a class="document-back" href="{escape(base)}">← Back to invoice</a>
                <span class="document-heading">{kind.title()}</span>
                <button type="button" class="document-save" data-pdf-url="{url}" data-filename="{escape(filename)}">Save PDF</button>
            </header><p class="document-status" role="status" aria-live="polite">Use Save PDF to save or share. Back to invoice returns to your bill.</p>
            <iframe class="document-frame" src="{url}{'&amp;' if request.args.get('version') else '?'}inline=1" title="{kind.title()} PDF preview"></iframe>
            <p class="document-fallback">Preview unavailable? Use Save PDF above.</p></body></html>''')
    else:
        response=make_response(content if content is not None else build_pdf(doc,kind))
        response.headers['Content-Type']='application/pdf'
        disposition='inline' if request.args.get('inline')=='1' else 'attachment'
        response.headers['Content-Disposition']=f'{disposition}; filename="{filename}"'
    response.headers['Cache-Control']='private, no-store'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['X-Robots-Tag']='noindex, nofollow'
    response.headers['X-Content-Type-Options']='nosniff'
    return response


def install_billing_documents(app,api):
    api['render_invoice_documents']=render_invoice_documents
    api['render_family_documents']=render_family_documents
    def payment_receipt_attachment(destination,link):
        import re
        match=re.fullmatch(r'/parent_invoice/(\d+)',link or '')
        if not match:raise ValueError('Receipt invoice link is invalid.')
        conn=api['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor()
            rows=cur.execute('SELECT id FROM parent_profiles WHERE LOWER(email)=LOWER(?) AND COALESCE(active,1)=1',(destination.strip(),)).fetchall()
            iid=int(match[1])
            student=cur.execute('SELECT student_name FROM invoices WHERE id=?',(iid,)).fetchone()
            if not student:raise ValueError('Receipt invoice is unavailable.')
            candidates=[]
            for pid, in rows:
                if not api['parent_can_access_student'](pid,student[0]) or not api['parent_has_student_permission'](pid,student[0],'view_billing'):continue
                allocation=cur.execute("SELECT id FROM invoice_allocations WHERE invoice_id=? AND parent_id=? AND status='paid'",(iid,pid)).fetchone()
                if allocation:candidates.append(pid)
            if len(candidates)!=1:raise ValueError('Receipt payer access could not be verified.')
            doc=invoice_document(cur,iid,candidates[0])
            _,content=save_document(cur,doc,'receipt','payment-confirmation-email')
            conn.commit()
            return f'H-Music-receipt-{doc["number"]}.pdf',content
        finally:conn.close()
    api['payment_receipt_attachment']=payment_receipt_attachment
    @app.route('/owner/invoice/<int:invoice_id>/documents')
    def owner_invoice_documents(invoice_id):
        if not api['require_owner']():return redirect('/owner_login')
        api['ensure_guardian_billing_schema']()
        conn=api['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor()
            row=cur.execute('SELECT student_name FROM invoices WHERE id=?',(invoice_id,)).fetchone()
            if not row:abort(404)
            render_invoice_documents(cur,invoice_id,'owner:documents')
            rows=cur.execute('SELECT id,kind,created_at,actor,document_key FROM billing_document_versions WHERE document_key LIKE ? ORDER BY id DESC',(f'I-{invoice_id}-A%',)).fetchall()
            conn.commit()
            links=''.join(f'<li><a href="/owner/billing_document/{vid}.pdf" target="_blank" rel="noopener">{escape(kind.title())} {escape(key)} / version {vid}</a> · {escape(at)} · {escape(actor)}</li>' for vid,kind,at,actor,key in rows)
            return f'<main style="font-family:system-ui;max-width:900px;margin:30px auto"><h1>Invoice #{invoice_id} PDF versions</h1><p>{escape(row[0])}</p><ul>{links or "<li>No issued document yet.</li>"}</ul><a href="/edit_invoice/{invoice_id}">Back to invoice</a></main>'
        finally:conn.close()

    @app.route('/owner/billing_document/<int:version_id>.pdf')
    def owner_saved_document(version_id):
        if not api['require_owner']():return redirect('/owner_login')
        conn=api['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor();ensure_document_schema(cur)
            row=cur.execute('SELECT document_key,kind,pdf_base64 FROM billing_document_versions WHERE id=?',(version_id,)).fetchone()
            conn.commit()
            if not row:abort(404)
            response=make_response(base64.b64decode(row[2]))
            response.headers['Content-Type']='application/pdf'
            response.headers['Content-Disposition']=f'inline; filename="H-Music-{row[1]}-{row[0]}-v{version_id}.pdf"'
            response.headers['Cache-Control']='private, no-store';response.headers['Referrer-Policy']='no-referrer'
            response.headers['X-Robots-Tag']='noindex, nofollow';response.headers['X-Content-Type-Options']='nosniff'
            return response
        finally:conn.close()

    @app.route('/parent_invoice/<int:invoice_id>/<kind>.pdf')
    def parent_billing_document(invoice_id,kind):
        if not api['require_parent']():return redirect('/parent_login')
        api['ensure_guardian_billing_schema']()
        conn=api['sqlite3'].connect('hmusic.db')
        try:
            cur=conn.cursor()
            cur.execute('SELECT student_name FROM invoices WHERE id=?',(invoice_id,))
            row=cur.fetchone();pid=session.get('parent_id')
            if not row:abort(404)
            if not api['parent_can_access_student'](pid,row[0]) or not api['parent_has_student_permission'](pid,row[0],'view_billing'):abort(403)
            response=pdf_response(invoice_document(cur,invoice_id,pid),kind,cur)
            conn.commit();return response
        finally:conn.close()


def billing_records(cur,parent_id,api):
    from family_billing import ensure_schema
    ensure_schema(cur)
    cur.execute('''SELECT fp.id,fp.status,fp.total_cents,fp.method FROM family_payments fp
        WHERE fp.parent_id=? AND fp.status!='cancelled' ORDER BY fp.id DESC''',(parent_id,))
    cards=[];grouped=set()
    def permitted(student):
        return api['parent_can_access_student'](parent_id,student) and api['parent_has_student_permission'](parent_id,student,'view_billing')
    for bid,status,total,method in cur.fetchall():
        cur.execute('SELECT invoice_id,student_name FROM family_payment_items WHERE family_payment_id=?',(bid,))
        items=cur.fetchall()
        if not items or not all(permitted(s) for _,s in items):continue
        grouped.update(i for i,_ in items)
        is_paid=family_document(cur,bid)['paid']
        names=', '.join(dict.fromkeys(s for _,s in items))
        label='Paid' if is_paid else 'Payment processing' if status in ('submitted','processing') else 'Unpaid'
        cards.append(f'<article class="billing-record" data-paid="{str(is_paid).lower()}"><h3>Family invoice #{bid} · {label}</h3><p>{escape(names)}</p><p class="total">${total/100:,.2f}</p><p>{escape(method or "")}</p><a href="/family_payment/{bid}">View details</a>{document_links(f"/family_payment/{bid}",is_paid)}</article>')
    cur.execute('''SELECT i.id,i.student_name,ia.amount,ia.status,ia.payment_method,ia.paid_at
        FROM invoices i JOIN invoice_allocations ia ON ia.invoice_id=i.id WHERE ia.parent_id=?
        AND COALESCE(i.status,'') NOT IN ('pending_owner_approval','draft','void','waived','cancelled','canceled')
        ORDER BY i.id DESC''',(parent_id,))
    for iid,student,amount,status,method,paid_at in cur.fetchall():
        if iid in grouped or not permitted(student):continue
        label='Paid' if status=='paid' else 'Payment processing' if status=='processing' else str(status or 'unpaid').replace('_',' ').title()
        paid_info=f'Paid {paid_at or "date not recorded"} · {method or "method not recorded"}' if status=='paid' else ''
        cards.append(f'<article class="billing-record" data-paid="{str(status=="paid").lower()}"><h3>Invoice #{iid} · {escape(label)}</h3><p>{escape(student)}</p><p class="total">${float(amount or 0):,.2f}</p><p>{escape(paid_info)}</p><a href="/parent_invoice/{iid}">View details</a>{document_links(f"/parent_invoice/{iid}",status=="paid")}</article>')
    return '<h2>Invoices & receipts</h2><div class="billing-tabs" role="group" aria-label="Filter invoices">' + ''.join(f'<button type="button" data-filter="{f}" aria-pressed="{str(f=="all").lower()}">{f.title()}</button>' for f in ('all','unpaid','paid')) + '</div><section id="billing-records">'+(''.join(cards) or '<p>No invoices yet.</p>')+'</section><script>document.querySelectorAll("[data-filter]").forEach(b=>b.addEventListener("click",()=>{document.querySelectorAll("[data-filter]").forEach(x=>x.setAttribute("aria-pressed",String(x===b)));document.querySelectorAll(".billing-record").forEach(c=>c.hidden=b.dataset.filter!=="all" && (c.dataset.paid==="true")!==(b.dataset.filter==="paid"));}));</script>'
