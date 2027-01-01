"""Owner-reviewed trial requests. Invitations are capabilities sent in URL fragments."""
from http.client import HTTPException
import hashlib
import json
from urllib.parse import urlsplit
import os
import re
import secrets
import time
from contextlib import closing
from datetime import datetime, timedelta
from urllib import request as http

from flask import Blueprint, abort, redirect, render_template, request, session
from studio_operations import CANCELLED, LA, checked_date, fingerprint, minutes, pack, record, stamp
from trial_eligibility import private_trial_block_reason
from trial_enrollment import lock, local
from trial_conflicts import candidate, excluded_lesson, manager
from trial_alternatives import approved, drafts, blank, inspect_slot, save_item, live
from studio_operations import conflict_check
from teacher_room_booking import occupancy
from trial_eligibility import table_exists

PARENT = "Thanks for reaching out to H-Music! View our trial class schedule and choose a time and teacher that work for you."
TEACHER = "Which trial times work for you? Select all that work, decline, or suggest another time."
TTL = 48 * 3600


def enabled(name):
    return os.getenv("HMUSIC_TRIAL_" + name) == "1"


def require(ok):
    if not ok:
        abort(409, "Unavailable or changed. Refresh the request or contact H-Music.")


def rows(c, sql, args=()):
    cur = c.execute(sql, args)
    return [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]


def identity(i):
    return fingerprint([i.get(k) for k in ("student_name", "parent_name", "parent_email",
                                           "trial_duration", "trial_fee", "instrument", "parent_profile_id")])


def summary(s):
    return (f"{s['date']} {s['time']} PT with {s['teacher']} · {s['location']} · "
            f"{s['classroom']} · {s['address']} · {s['duration']} min · {s['fee']}")


class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def webhook_headers(url):
    """Only an explicit exact endpoint pin permits Orca URL authentication."""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.fragment or any(ch.isspace() for ch in url)):
            return None
        _ = parsed.port
    except ValueError:
        return None
    mode = os.getenv("HMUSIC_TRIAL_WEBHOOK_AUTH", "bearer")
    if mode == "bearer":
        secret = os.getenv("HMUSIC_TRIAL_WEBHOOK_SECRET")
        return {"Authorization": "Bearer " + secret} if secret else None
    if mode == "orca_url:" + hashlib.sha256(url.encode()).hexdigest():
        return {}
    return None


class Links:
    def __init__(self, journey, api):
        self.j = journey
        self.api = api

    def db(self):
        c = self.j.db()
        c.execute("""CREATE TABLE IF NOT EXISTS trial_link_requests (
            inquiry_id INTEGER PRIMARY KEY, state TEXT NOT NULL, due INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS trial_link_events (
            event_key TEXT PRIMARY KEY, kind TEXT NOT NULL, inquiry_id INTEGER NOT NULL,
            delivery TEXT NOT NULL)""")
        c.commit()
        return c

    def event(self, c, i, key, kind):
        key = fingerprint([i, key, kind])
        if record(c, "SELECT event_key FROM trial_link_events WHERE event_key=?", (key,)):
            return
        c.execute("INSERT INTO trial_link_events VALUES (?,?,?,?)",
                  (key, kind, i, "pending" if enabled("WEBHOOK") else "off"))
        # Intake already has a CRM notification. Other alerts are inbox only.
        if kind != "intake":
            c.execute("""INSERT INTO notifications
                (user_role,user_key,title,body,link_url,related_type,related_id,created_at)
                VALUES ('owner','owner',?,?,?,'trial_link',?,?)""",
                      ("Trial · " + kind, f"Review request #{i}", f"/trial-links/{i}", i, stamp()))

    def intake(self, i):
        with closing(self.db()) as c:
            lock(c)
            lead = record(c, "SELECT * FROM inquiries WHERE id=?", (i,))
            if not private_trial_block_reason(c, lead):
                self.event(c, i, "new", "intake")
            c.commit()

    def tick(self):
        if os.getenv("HMUSIC_TRIAL_LINKS", "1") != "1":
            return
        with closing(self.db()) as c:
            lock(c)
            for i, raw in c.execute("SELECT inquiry_id,state FROM trial_link_requests WHERE due>0 AND due<=?",
                                    (int(time.time()),)).fetchall():
                state = json.loads(raw)
                self.event(c, i, [state["round"], state["stage"]], "overdue")
                c.execute("UPDATE trial_link_requests SET due=0 WHERE inquiry_id=?", (i,))
            c.commit()
            url = os.getenv("HMUSIC_TRIAL_WEBHOOK_URL", "")
            headers = webhook_headers(url)
            if not enabled("WEBHOOK") or headers is None:
                return
            for key, kind, i in c.execute("""SELECT event_key,kind,inquiry_id FROM trial_link_events
                    WHERE delivery='pending' LIMIT 25""").fetchall():
                claimed = c.execute("""UPDATE trial_link_events SET delivery='unknown'
                    WHERE event_key=? AND delivery='pending'""", (key,)).rowcount
                c.commit()
                if not claimed:
                    continue
                data = pack(dict(event=kind, request_id=i, id=key)).encode()
                try:
                    req = http.Request(url, data, {"Content-Type": "application/json",
                                                   "Idempotency-Key": key})
                    for name, value in headers.items():
                        req.add_unredirected_header(name, value)
                    with http.build_opener(NoRedirect()).open(req, timeout=4) as response:
                        if 200 <= response.status < 300:
                            c.execute("UPDATE trial_link_events SET delivery='sent' WHERE event_key=?", (key,))
                            c.commit()
                except (OSError, ValueError, HTTPException):
                    pass  # Unknown delivery requires reconciliation, never blind retry.

    def load(self, c, i):
        r = record(c, "SELECT state FROM trial_link_requests WHERE inquiry_id=?", (i,))
        return json.loads(r["state"]) if r else dict(stage="new", version=0, slots=[], invites=[])

    def save(self, c, i, state):
        state["version"] += 1
        due = state.get("due", 0)
        c.execute("""INSERT INTO trial_link_requests(inquiry_id,state,due) VALUES (?,?,?)
            ON CONFLICT(inquiry_id) DO UPDATE SET state=excluded.state,due=excluded.due""",
                  (i, pack(state), due))

    def eligible(self, c, lead):
        i = lead["id"]
        require(not private_trial_block_reason(c, lead) and lead["student_name"]
                and not self.j.recorded_trial(c, {"inquiry_id": i})
                and lead["status"] not in ("Archived", "Trial Scheduled", "Trial Completed")
                and not record(c, """SELECT id FROM studio_enrollment_journeys WHERE inquiry_id=?
                    AND (stage<>'draft' OR trial_schedule_id IS NOT NULL)""", (i,)))

    def details(self, c, s):
        ignored = excluded_lesson(c, s)
        if "hours" in s:
            start, stop = s["hours"]
            if (not start <= minutes(s["time"]) <= stop - s["duration"]
                    or local(s["date"] + "T" + s["time"]) <= datetime.now(LA)):
                raise ValueError("Time has passed")
            # conflict_check uses id to exclude one existing lesson on edits.
            conflict_check(c, dict(s, id=ignored or -1), s["date"], s["time"])
        else:
            self.j.check_trial(c, s)
        room = record(c, """SELECT r.id AS room_id,l.id AS location_id,l.address
            FROM studio_rooms r JOIN studio_locations l ON l.id=r.location_id
            WHERE r.room_name=? AND l.location_name=? AND COALESCE(r.active,1)=1
            AND COALESCE(l.active,1)=1""", (s["classroom"], s["location"]))
        if not room or not (room["address"] or "").strip():
            raise ValueError
        if not record(c, """SELECT id FROM course_types WHERE id=? AND duration=? AND active=1
                AND COALESCE(is_group,0)=0""", (s["course_type_id"], s["duration"])):
            raise ValueError
        if "hours" not in s and not record(c, """SELECT id FROM studio_enrollment_windows
                WHERE id=? AND course_type_id=?""", (s["window_id"], s["course_type_id"])):
            raise ValueError
        room_key = dict(id=room["room_id"], location_id=room["location_id"],
                        room_name=s["classroom"], location_name=s["location"])
        overlaps = occupancy(c.cursor(), room_key, s["date"], s["time"], s["duration"], table_exists)
        if any(x["kind"] != "lesson" or x["id"] != ignored for x in overlaps):
            raise ValueError("Room occupied or blocked")
        if not record(c, "SELECT teacher_name FROM teachers WHERE teacher_name=? AND COALESCE(active,1)=1",
                      (s["teacher"],)):
            raise ValueError
        start = minutes(s["time"])
        travel = max(0, int(os.getenv("HMUSIC_TRIAL_TRAVEL_MIN", "30")))
        # A weekly allocation is evidence of regular hours. An extension can only
        # be requested at the end of that allocation, never offered as confirmed.
        if table_exists(c, "owner_room_allocations"):
            day = checked_date(s["date"]).weekday()
            hours = rows(c, """SELECT teacher,room_id,start_time,end_time FROM owner_room_allocations
                WHERE weekday=? AND (teacher=? OR room_id=?) AND start_time IS NOT NULL
                AND end_time IS NOT NULL""", (day, s["teacher"], room["room_id"]))
            assigned = []
            for h in hours:
                left, right = minutes(h["start_time"]), minutes(h["end_time"])
                if h["teacher"] == s["teacher"]:
                    assigned.append((left, right, h["room_id"]))
                elif left < start+s["duration"] and right > start:
                    raise ValueError("Room allocated to another teacher")
            if s.get("alternative") and not assigned:
                raise ValueError("No verified hours")
            if s.get("extension"):
                if not any(end == start and rid == room["room_id"] for _, end, rid in assigned):
                    raise ValueError("Outside allocated hours")
            elif assigned and not any(left <= start and right >= start+s["duration"]
                                      and rid == room["room_id"] for left,right,rid in assigned):
                raise ValueError("Outside allocated hours")
        elif s.get("extension") or s.get("alternative"):
            raise ValueError("No verified hours")
        co_taught = set()
        if table_exists(c, "group_session_teachers"):
            co_taught = {r[0] for r in c.execute("""SELECT gt.schedule_id FROM group_session_teachers gt
                JOIN schedule s ON gt.schedule_id=s.id WHERE s.lesson_date=?
                AND LOWER(TRIM(gt.teacher_name))=LOWER(TRIM(?))""", (s["date"], s["teacher"])).fetchall()}
        adjacent = False
        for other in rows(c, "SELECT * FROM schedule WHERE lesson_date=?", (s["date"],)):
            if other["id"] == ignored or str(other["status"]).lower() in CANCELLED:
                continue
            same_room = other["room_id"] == room["room_id"]
            teacher = (other["id"] in co_taught or
                       (other["teacher"] or "").strip().casefold() == s["teacher"].strip().casefold())
            if (other.get("is_group") and table_exists(c, "group_schedule_students")
                    and record(c, """SELECT schedule_id FROM group_schedule_students
                        WHERE schedule_id=? AND student_name=?""", (other["id"], s["student_name"]))):
                b = minutes(other["lesson_time"])
                if b < start + s["duration"] and b + int(other["duration"] or 30) > start:
                    raise ValueError
            if not same_room and not teacher:
                continue
            b = minutes(other["lesson_time"])
            gap = max(b - start - s["duration"], start - b - int(other["duration"] or 30))
            same_site = (other["location_id"] == room["location_id"] if other["location_id"]
                         else other["location"] == s["location"])
            if (teacher and same_room and other["status"] == "scheduled" and not other.get("trial_hold")
                    and b + int(other["duration"] or 0) == start):
                adjacent = True
            if gap < (travel if teacher and not same_site else 0):
                raise ValueError("Teacher or room occupied" if gap < 0 else "Insufficient travel time")
        if s.get("extension") and not adjacent:
            raise ValueError("Extension requires an adjacent lesson in the same room")
        return room

    def valid(self, c, s):
        try:
            return all(s[k] == v for k, v in self.details(c, s).items())
        except (ValueError, TypeError):
            return False

    def scan(self, c, lead, form):
        fee = (lead["trial_fee"] or "").strip()
        require(re.fullmatch(r"\$?\d{1,4}(?:\.\d{1,2})?", fee))
        duration = re.search(r"\d+", lead["trial_duration"] or "")
        require(duration)
        result = []
        extension = bool(form.get("extension"))
        if form.get("verified") or extension:
            day = checked_date(form["start"])
            start, end = minutes(form["from"]), minutes(form["until"])
            names = set(form.getlist("teacher"))
            require(0 < len(names) <= 6 and start < end and day >= datetime.now(LA).date())
            room = record(c, """SELECT r.room_name,l.location_name FROM studio_rooms r
                JOIN studio_locations l ON l.id=r.location_id WHERE r.id=?""", (int(form["room"]),))
            require(room)
            length = int(duration.group())
            days = [day]
            subject = ""
            if extension:
                last = checked_date(form["end"])
                require(not form.get("verified") and length == end-start == 30
                        and 0 <= (last-day).days <= 28 and last.weekday() == day.weekday())
                days = [day + timedelta(days=k) for k in range(0, (last-day).days+1, 7)]
                subject = form.get("subject", "").strip()
                require(re.fullmatch(r"[A-Za-z ]{1,32}", subject))
            candidates = [dict(extension=extension, subject=subject, student_name=lead["student_name"], teacher=name, duration=length,
                               course_type_id=int(form["course"]), classroom=room["room_name"],
                               location=room["location_name"], date=d.isoformat(),
                               time=f"{m//60:02}:{m%60:02}", hours=[start, end])
                          for name in names for d in days for m in range(start, end-length+1, 30)]
        else:
            candidates = self.j.scan(c, {"inquiry_id": lead["id"]}, form["start"], form["end"],
                                     form["course"], limit=180)
        for s in candidates:
            if s["duration"] != int(duration.group()):
                continue
            try:
                s.update(self.details(c, s), fee="$" + fee.lstrip("$"))
            except ValueError:
                continue
            result.append(s)
        return sorted(result, key=lambda x: (x["teacher"], x["date"], x["time"]))

    def recipient(self, c, lead, teacher):
        target = record(c, "SELECT phone FROM teachers WHERE teacher_name=? AND active=1",
                        (teacher,)) if teacher else lead
        number = self.api["hmusic_normalize_sms_phone"](target and target["phone"])
        if not teacher and not (lead["phone"] or "").strip():
            email = (lead["parent_email"] or "").strip()
            require(self.api["hmusic_is_real_email"](email))
            return email
        require(number)
        return number

    def book(self, c, lead, s):
        require(self.valid(c, s))
        sid = c.execute("""INSERT INTO schedule(student_name,teacher,lesson_date,lesson_time,
            classroom,location,room_id,location_id,status,duration,schedule_type,weekday,notes)
            VALUES(?,?,?,?,?,?,?,?,'scheduled',?,'trial',?,?)""",
                        (lead["student_name"], s["teacher"], s["date"], s["time"], s["classroom"],
                         s["location"], s["room_id"], s["location_id"], s["duration"],
                         checked_date(s["date"]).strftime("%A"), f"Trial lead #{lead['id']}")).lastrowid
        c.execute("""UPDATE inquiries SET trial_date=?,trial_time=?,trial_teacher=?,trial_location=?,
            trial_status='Scheduled',status='Trial Scheduled',owner_verified=1,updated_at=? WHERE id=?""",
                  (s["date"], s["time"], s["teacher"], s["location"] + " / " + s["classroom"], stamp(), lead["id"]))
        return sid

    def available(self, c, state, n):
        if state["stage"] != "scan":
            teacher = next((a for a in state["invites"] if a["teacher"] and n in approved(a)), None)
            if not teacher or not live(c, teacher):
                return False
            if fingerprint(self.recipient(c, {}, teacher["teacher"])) != teacher["recipient"]:
                return False
        return self.valid(c, state["slots"][n])

    def messages(self, c, lead, state, ids):
        stage = state["stage"]
        slots = state["slots"]
        if stage == "booked":
            s = slots[state["choice"]]
            current = record(c, "SELECT * FROM schedule WHERE id=?", (state["schedule"],))
            require(fingerprint(current) == state["lesson_version"])
            messages = [(None, "Trial confirmed! " + summary(s), [])]
            for a in state["invites"]:
                teacher = a["teacher"]
                if teacher:
                    body = ("Booked! " + summary(s) if teacher == s["teacher"] else
                            "Thank you! We no longer need the proposed trial times. You can release them.")
                    messages.append((teacher, body, []))
        else:
            allowed = (set(range(len(slots))) if stage == "scan" else
                       {n for a in state["invites"] for n in approved(a)})
            require(ids and set(ids) <= allowed and len(ids) <= 36)
            require(all(self.available(c, state, n) for n in ids))
            if stage == "scan":
                body = TEACHER
                if slots[ids[0]].get("extension"):
                    subject = slots[ids[0]]["subject"]
                    body = (f"Could you stay 30 minutes after your last lesson for a one-time {subject} trial? "
                            "Please select all dates that work, decline, or suggest another time. "
                            "Nothing is booked yet.")
                messages = [(t, body, [n for n in ids if slots[n]["teacher"] == t])
                            for t in sorted({slots[n]["teacher"] for n in ids})]
            else:
                messages = [(None, PARENT, ids)]
        result = []
        for teacher, body, choices in messages:
            phone = self.recipient(c, lead, teacher)
            if stage == "booked":
                require(any(a["teacher"] == teacher and a["recipient"] == fingerprint(phone)
                            for a in state["invites"]))
            require(len(body) < 1300)
            result.append(dict(teacher=teacher, destination=phone, channel="Email" if "@" in phone else "SMS", body=body, ids=choices))
        require(len({m["destination"] for m in result}) == len(result))
        return result

    def ready(self, batch):
        for msg in batch:
            if msg["channel"] == "Email":
                if os.getenv("HMUSIC_TRIAL_EMAIL", "1") != "1" or not self.api["smtp_config_status"]()[0]:
                    return False
            elif os.getenv("HMUSIC_TRIAL_SMS", "1") != "1" or not self.api["sms_config_status"]()[0]:
                return False
        return True

    def send(self, c, i, state, batch):
        require(self.ready(batch))
        stage = state["stage"]
        state["stage"] = {"scan": "teachers", "teachers": "parent", "booked": "notified"}[stage]
        now = int(time.time())
        state["due"] = now + 86400 if stage != "booked" else 0
        for msg in batch:
            msg["key"] = secrets.token_hex(12)
            msg["path"] = ""
            if msg["ids"]:
                token = secrets.token_urlsafe(32)
                msg["path"] = f"/trial-invite#{i}.{token}"
                state["invites"].append(dict(teacher=msg["teacher"], ids=msg["ids"],
                    digest=fingerprint(token), expires=now+TTL, recipient=fingerprint(msg["destination"])))
            state["delivery"][msg["key"]] = dict(name=msg["teacher"] or "Parent", status="Unknown")
        # Commit before calling the provider. Concurrent POSTs see a new version.
        state.pop("review", None)
        self.save(c, i, state)
        c.commit()
        for msg in batch:
            try:
                sender = "send_email_delivery" if msg["channel"] == "Email" else "send_sms_delivery"
                ok, _ = self.api[sender](msg["destination"], "Trial class schedule", msg["body"], msg["path"])
            except Exception:
                ok = False
            lock(c)
            fresh = self.load(c, i)
            if fresh.get("round") != state["round"]:
                break
            fresh["delivery"][msg["key"]]["status"] = "Accepted" if ok else "Check provider"
            self.save(c, i, fresh)
            c.commit()


def register_trial_links(app, journey, api):
    service = Links(journey, api)
    app.extensions["trial_links"] = service
    journey.ops.trial_links = service
    bp = Blueprint("trial_links", __name__, template_folder="templates")

    @bp.before_request
    def gate():
        if os.getenv("HMUSIC_TRIAL_LINKS", "1") != "1":
            abort(404)

    @bp.after_request
    def protect(response):
        response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                                 "X-Robots-Tag": "noindex, nofollow", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
        if request.endpoint == "trial_links.owner":
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'; form-action 'self'; base-uri 'self'"
        return response

    @bp.errorhandler(ValueError)
    def invalid(_):
        return "Check the date, duration, room, phone and course, then refresh.", 400

    @bp.route("/trial-links/<int:i>", methods=["GET", "POST"])
    def owner(i):
        if not api["require_owner"]():
            if request.method == "GET" and not any(session.get(key) is not None for key in (
                "user_role", "teacher_name", "parent_id", "parent_student_name", "director_id"
            )):
                return redirect(f"/owner_login?trial={i}")
            abort(403)
        form = request.form
        action = form.get("op", form.get("action", ""))
        with closing(service.db()) as c:
            if request.method == "POST":
                lock(c)
            lead = record(c, "SELECT * FROM inquiries WHERE id=?", (i,))
            require(lead)
            state = service.load(c, i)
            stage = state["stage"]
            if request.method == "POST":
                require(form.get("version") == str(state["version"]))
            if action == "check":
                require(stage == "teachers" and state["source"] == identity(lead))
                service.eligible(c, lead)
                save_item(service, c, state, form, require)
                service.save(c, i, state)
                c.commit()
                return redirect(request.path, 303)
            if action == "reset":
                require(stage not in ("booked", "notified"))
                history = state.pop("history", [])
                if state["invites"]:
                    history.append(state)
                service.save(c, i, dict(stage="new", version=state["version"], slots=[], invites=[], history=history))
                c.commit()
                return redirect(request.path, 303)
            if action == "scan":
                service.eligible(c, lead)
                require(stage in ("new", "scan"))
                slots = service.scan(c, lead, form)
                state = dict(stage="scan", version=state["version"], slots=slots, invites=[],
                             history=state.get("history", []), source=identity(lead), round=secrets.token_hex(12), delivery={})
                service.save(c, i, state)
                c.commit()
                return redirect(request.path, 303)
            preview = []
            ids = sorted(set(map(int, form.getlist("slot"))))
            if action in ("preview", "send", "confirm"):
                require(state.get("source") == identity(lead))
                if stage != "booked":
                    service.eligible(c, lead)
                if action == "confirm":
                    require(stage == "selected" and time.time() < state["invites"][-1]["expires"]
                            and service.available(c,state,state["choice"]))
                    require(service.recipient(c, lead, None) and
                            fingerprint(service.recipient(c, lead, None)) == state["invites"][-1]["recipient"])
                    choice = state["slots"][state["choice"]]
                    if choice.get("exception"):
                        exc = choice["exception"]
                        require(manager() and form.get("reconfirm") == exc["token"])
                        exc.update(confirmed_by=manager(), confirmed_at=stamp())
                    sid = service.book(c, lead, choice)
                    state.update(stage="booked", schedule=sid, due=0,
                                 lesson_version=fingerprint(record(c, "SELECT * FROM schedule WHERE id=?", (sid,))))
                    service.save(c, i, state)
                    c.commit()
                    return redirect(request.path, 303)
                require(stage in ("scan", "teachers", "booked"))
                preview = service.messages(c, lead, state, ids)
                if action == "send":
                    require(form.get("approved") == "yes" and state.get("review") == fingerprint(preview))
                    service.send(c, i, state, preview)
                    return redirect(request.path, 303)
                state["review"] = fingerprint(preview)
                service.save(c, i, state)
                c.commit()
            selectable = (range(len(state["slots"])) if stage == "scan" else
                          [n for a in state["invites"] for n in approved(a)])
            valid = {n for n in selectable if service.available(c, state, n)} if stage in ("scan","teachers","selected") else set()
            alternatives = []
            if stage == "teachers" and not preview:
                for pos, a in enumerate(state["invites"]):
                    if a["teacher"] and a.get("response") == "other":
                        items = drafts(state,a)
                        checks = [(x, inspect_slot(service,c,state,a,x)[1], candidate(c,state,a,x)) for x in items]
                        alternatives.append((pos,a,checks,live(c,a)))
            return render_template("trial_links.html", alternatives=alternatives, approved=approved,
                blank=blank, owner=True, lead=lead, state=state, valid=valid,
                preview=preview, ids=ids, summary=summary, today=datetime.now(LA).date(),
                ready=service.ready(preview),
                courses=rows(c,"SELECT id,name,duration FROM course_types WHERE active=1 AND COALESCE(is_group,0)=0"),
                teachers=rows(c,"SELECT teacher_name,phone FROM teachers WHERE active=1 ORDER BY teacher_name"),
                rooms=rows(c,"""SELECT r.id,r.room_name,l.location_name FROM studio_rooms r
                    JOIN studio_locations l ON l.id=r.location_id WHERE r.active=1 AND l.active=1
                    AND COALESCE(l.address,'')<>'' ORDER BY l.location_name,r.room_name"""))

    @bp.route("/trial-invite", methods=["GET", "POST"])
    def invite():
        if request.method == "GET":
            return render_template("trial_links.html", bootstrap=True)
        form = request.form
        token = form.get("token", "")
        require(re.fullmatch(r"[0-9]{1,10}\.[A-Za-z0-9_-]{43}", token))
        number, secret = token.split(".")
        i = int(number)
        action = form.get("action")
        with closing(service.db()) as c:
            if action in ("submit", "other", "decline"):
                lock(c)
            state = service.load(c, i)
            a = next((a for a in state["invites"] if secrets.compare_digest(a["digest"], fingerprint(secret))), None)
            require(a and time.time() < a["expires"])
            teacher = a["teacher"]
            lead = record(c, "SELECT * FROM inquiries WHERE id=?", (i,))
            require(lead and identity(lead) == state["source"] and
                    fingerprint(service.recipient(c, lead, teacher)) == a["recipient"])
            if "answer" in a:
                return render_template("trial_links.html", done=True, teacher=teacher,
                                       booked=state["stage"] in ("booked","notified"),
                                       selected=[summary(state["slots"][n]) for n in a["answer"]])
            require(state["stage"] == ("teachers" if teacher else "parent"))
            service.eligible(c, lead)
            choices = sorted(a["ids"], key=lambda n: (state["slots"][n]["date"],state["slots"][n]["time"]))
            ids = sorted(set(map(int, form.getlist("slot"))))
            require(set(ids) <= set(choices))
            valid = {n for n in choices if (service.valid(c,state["slots"][n]) if teacher else service.available(c,state,n))}
            if action in ("review", "submit"):
                require(ids and (teacher or len(ids) == 1) and set(ids) <= valid)
            if action == "submit" and not teacher:
                require(form.get("reviewed") == fingerprint([a["digest"], ids]))
            if action in ("submit", "other", "decline"):
                require(action != "decline" or teacher)
                note = form.get("note", "").strip()[:350] if action == "other" else ""
                require(action != "other" or note)
                a.update(answer=ids if action == "submit" else [], note=note, response=action)
                if not teacher:
                    state["stage"] = "selected" if a["answer"] else "other"
                    if a["answer"]:
                        state["choice"] = ids[0]
                state["due"] = int(time.time()) + 86400
                service.event(c, i, a["digest"], "teacher reply" if teacher else "parent reply")
                service.save(c, i, state)
                c.commit()
                return render_template("trial_links.html", done=True, teacher=teacher,
                                       selected=[summary(state["slots"][n]) for n in a["answer"]])
            return render_template("trial_links.html", token=token, teacher=teacher, choices=choices,
                                   slots=state["slots"], valid=valid, ids=ids,
                                   review=action == "review", reviewed=fingerprint([a["digest"], ids]), summary=summary)

    app.register_blueprint(bp)
    return service
