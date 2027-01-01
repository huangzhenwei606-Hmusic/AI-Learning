"""Manager-only interpretation of teacher notes. Never infer a room from text."""
import re
from trial_conflicts import authorize
import time
from datetime import date
from studio_operations import CANCELLED, checked_date, minutes, record, fingerprint, stamp
from trial_eligibility import table_exists

PATTERN = re.compile(r'(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\s+(\d{1,2}):(\d{2})\s*([ap]m)?\b', re.I)


def drafts(state, invite):
    if "proposals" in invite:
        return invite["proposals"]
    original = [checked_date(state["slots"][n]["date"]) for n in invite["ids"]]
    found = []
    for m, d, year, h, minute, period in PATTERN.findall(invite["note"]):
        try:
            matches = {x.year for x in original if (x.month,x.day) == (int(m),int(d))}
            day = date(int(year) if year else next(iter(matches)), int(m), int(d)) if year or len(matches)==1 else None
            hour = int(h)
            if period:
                if not 1 <= hour <= 12:
                    continue
                hour = hour % 12 + (12 if period.lower()=="pm" else 0)
            clock = f"{hour:02d}:{minute}"
            minutes(clock)
            found.append(dict(date=day.isoformat() if day else "", time=clock, room="", verified=False))
        except ValueError:
            continue
    return found[:12] or [blank()]


def blank():
    return dict(date="", time="", room="", verified=False)


def live(c, a):
    row = record(c,"SELECT phone FROM teachers WHERE teacher_name=? AND active=1",(a["teacher"],))
    return bool(row and time.time() < a["expires"])


def inspect_slot(service, c, state, a, item):
    base = state["slots"][a["ids"][0]]
    errors = []
    if not live(c,a) or fingerprint(service.recipient(c, {}, a["teacher"])) != a["recipient"]:
        errors.append("Teacher invitation expired or contact changed")
    if not item.get("verified"):
        errors.append("Confirm the date, Pacific time, duration and location with the teacher")
    if not item["room"]:
        errors.append("Campus and room unverified")
    try:
        day = checked_date(item["date"])
        start = minutes(item["time"])
    except ValueError:
        return None, errors + ["Complete the date and time"]
    end = start + base["duration"]
    if end > 1440:
        return None, errors + ["Time crosses midnight"]
    for sid, at, duration, status in c.execute("""SELECT id,lesson_time,duration,status FROM schedule
             WHERE lesson_date=? AND teacher=?""",(item["date"],a["teacher"])).fetchall():
        if str(status).lower() in CANCELLED or sid == item.get("exception",{}).get("lesson"):
            continue
        try:
            left = minutes(at)
            right = left + int(duration or 30)
            if start < right and left < end:
                errors.append(f"Teacher busy or held · {at}–{right//60:02d}:{right%60:02d} PT")
        except (ValueError,TypeError):
            errors.append("Existing lesson time needs review")
    room = record(c, """SELECT r.room_name,l.location_name FROM studio_rooms r
        JOIN studio_locations l ON l.id=r.location_id WHERE r.id=?""",(int(item["room"]),)) if item["room"] else None
    if not room:
        return None, errors or ["Room unavailable"]
    extension = bool(item.get("extension"))
    slot = {k:base[k] for k in ("teacher","student_name","course_type_id","duration","fee")}
    slot.update(date=item["date"],time=item["time"],hours=[start,end],extension=extension,
                classroom=room["room_name"],location=room["location_name"],alternative=True)
    try:
        if item.get("exception"):
            slot["exception"] = item["exception"]
        details = service.details(c,slot)
        if details["room_id"] != int(item["room"]):
            errors.append("Room identity changed")
        slot.update(details)
    except (TypeError,ValueError) as exc:
        reason = str(exc)
        if "请假" in reason:
            reason = "Teacher leave or pending leave"
        elif "冲突" in reason:
            reason = "Schedule conflict · teacher, student or room"
        elif reason not in {"Conflict changed","Room occupied or blocked","Outside allocated hours","Room allocated to another teacher",
                            "Extension requires an adjacent lesson in the same room","Insufficient travel time",
                            "Time has passed","Teacher or room occupied","No verified hours"}:
            reason = "Check active room, address, course, teacher and working hours"
        errors.append(reason)
    return slot, errors


def approved(a):
    return list(a.get("answer", [])) + [x["slot"] for x in a.get("proposals",[]) if "slot" in x]


def save_item(service,c,state,form,require):
    pos = int(form["invite"])
    require(0 <= pos < len(state["invites"]))
    a = state["invites"][pos]
    require(a["teacher"] and a.get("response")=="other" and live(c,a))
    items = drafts(state,a)
    index = int(form["index"])
    require(0 <= index <= len(items) and index < 12)
    item = dict(date=checked_date(form["date"]).isoformat(),time=form["time"],room=form["room"],
                verified=form.get("verified")=="yes",extension=form.get("extension")=="yes")
    minutes(item["time"])
    require(re.fullmatch(r"\d{2}:\d{2}",item["time"]) and re.fullmatch(r"[1-9]\d{0,8}",item["room"]))
    authorize(c,state,a,item,form,require)
    slot, errors = inspect_slot(service,c,state,a,item)
    if errors:
        item.pop("exception", None)
    if not errors:
        item["slot"] = len(state["slots"])
        state["slots"].append(slot)
    if index < len(items):
        a.setdefault("revisions",[]).append(items[index])
        items[index] = item
    else:
        items.append(item)
    item["checked_at"] = stamp()
    a["proposals"] = items
    state.pop("review",None)
    state["review_revision"] = state.get("review_revision",0)+1
