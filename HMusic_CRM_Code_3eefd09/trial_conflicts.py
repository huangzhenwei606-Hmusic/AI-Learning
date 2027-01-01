"""Narrow exception for a verified stale private lesson, never a room-wide override."""
from flask import session
from studio_operations import fingerprint, minutes, record, stamp


def manager():
    return session.get("username") if session.get("user_role") == "owner" else None


def candidate(c, state, a, item):
    if not manager() or not item.get("date") or not item.get("time"):
        return None
    base = state["slots"][a["ids"][0]]
    start = minutes(item["time"])
    cur = c.execute("""SELECT * FROM schedule WHERE lesson_date=? AND teacher=?
                       AND status='scheduled'""", (item["date"], a["teacher"]))
    columns = [d[0] for d in cur.description]
    matches = []
    for row in cur.fetchall():
        lesson = dict(zip(columns, row))
        try:
            left = minutes(lesson["lesson_time"])
            length = int(lesson["duration"])
        except (ValueError, TypeError):
            return None
        if left < start + base["duration"] and left + length > start:
            matches.append(lesson)
    if len(matches) != 1:
        return None
    lesson = matches[0]
    name = (lesson.get("student_name") or "").strip().casefold()
    if (not name or name == base["student_name"].strip().casefold()
            or not lesson.get("enrollment_id") or lesson.get("is_group")
            or lesson.get("group_student_names") or lesson.get("trial_hold")
            or lesson.get("schedule_type") not in ("weekly", "one_time")
            or not lesson.get("room_id") or not lesson.get("location_id")):
        return None
    # With no proposal room yet, the checkbox covers only the displayed lesson room.
    # The manager must still choose it explicitly. A different room needs a fresh check.
    room_id = int(item.get("room") or lesson["room_id"])
    room = record(c, """SELECT r.room_name,l.location_name FROM studio_rooms r
        JOIN studio_locations l ON l.id=r.location_id WHERE r.id=? AND l.id=?""",
                  (room_id, lesson["location_id"]))
    if not room:
        return None
    scope = [state["round"], a["digest"], item["date"], item["time"], base["duration"],
             room_id, bool(item.get("extension")), lesson]
    return dict(lesson=lesson["id"], snapshot=fingerprint(lesson), token=fingerprint(scope),
                room_id=room_id, room=room["room_name"], campus=room["location_name"],
                at=lesson["lesson_time"], duration=lesson["duration"], date=item["date"],
                time=item["time"], teacher=a["teacher"], trial_duration=base["duration"])


def authorize(c, state, a, item, form, require):
    token = form.get("ignore")
    if not token:
        return
    match = candidate(c, state, a, item)
    reason = form.get("reason", "").strip()
    require(match and match["token"] == token and item["verified"] and 1 <= len(reason) <= 350)
    item["exception"] = dict(match, actor=manager(), reason=reason, approved_at=stamp())


def excluded_lesson(c, slot):
    exc = slot.get("exception")
    if not exc:
        return None
    current = record(c, "SELECT * FROM schedule WHERE id=?", (exc["lesson"],))
    if (not slot.get("alternative") or not current or fingerprint(current) != exc["snapshot"]
            or slot["date"] != exc["date"] or slot["time"] != exc["time"]
            or slot["duration"] != exc["trial_duration"] or slot["teacher"] != exc["teacher"]
            or slot["classroom"] != exc["room"] or slot["location"] != exc["campus"]
            or slot.get("room_id", exc["room_id"]) != exc["room_id"]):
        raise ValueError("Conflict changed")
    return exc["lesson"]
