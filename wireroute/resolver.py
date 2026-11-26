import json

from . import placement, wire
from .storage import InputError, get, integer, name, pack, require


def mark(db, binding):
    db.execute("INSERT OR IGNORE INTO dirty VALUES (?)", (binding,))


def ticket(db, key):
    return require(db, "reservations", key, "ticket")


def bind(db, uid, binding, agreement, origin, frame, zone, units):
    name(binding)
    if get(db, "SELECT 1 FROM bindings WHERE id=?", binding):
        return {"status": "binding_exists"}
    candidate, rejected = placement.eligible(db, agreement, origin, frame, zone, units)
    if not candidate:
        return {"status": "no_route", "rejected": rejected}
    offer = placement.reserve(db, uid, binding, units, candidate, "active")
    db.execute("INSERT INTO bindings VALUES (?,?,?,?,?,?,NULL,0)",
               (binding, agreement, zone, pack({"origin": origin, "frame": frame}), units, uid))
    mark(db, binding)
    return {"status": "bound", "binding": binding, "route": offer}


def offer(db, uid, binding, expected_active):
    assignment = require(db, "bindings", binding)
    if assignment["released"] or assignment["active"] != name(expected_active):
        return {"status": "stale_binding"}
    if assignment["shadow"]:
        return {"status": "already_offered", "ticket": assignment["shadow"]}
    prior = ticket(db, expected_active)
    original = json.loads(assignment["original"])
    candidate, rejected = placement.eligible(db, assignment["agreement"], original["origin"],
                                             original["frame"], assignment["zone"], assignment["units"],
                                             (prior["endpoint"], prior["generation"]))
    if candidate is None:
        return {"status": "handover_blocked", "rejected": rejected}
    reservation = placement.reserve(db, uid, binding, assignment["units"], candidate, "shadow")
    db.execute("UPDATE bindings SET shadow=? WHERE id=?", (uid, binding))
    mark(db, binding)
    return {"status": "handover_offered", "active": expected_active, "route": reservation}


def accept_reply(db, reservation, agreement, challenge, frame):
    route = json.loads(reservation["route"])
    if challenge != route["challenge"]:
        return {"status": "challenge_mismatch"}
    previous = get(db, "SELECT raw,reply FROM confirmations WHERE ticket=?", reservation["ticket"])
    if previous:
        if previous["raw"] != pack(frame):
            return {"status": "contradictory_reply"}
        return {"status": "confirmed", "reply": json.loads(previous["reply"])}
    if placement.status(db, reservation) != "current":
        return {"status": "endpoint_generation_changed"}
    plan = route["plan"]
    contract = json.loads(require(db, "agreements", agreement)["spec"])
    schemas = wire.schemas(db)["reply"]
    try:
        translated = wire.travel(db, "reply", plan["wire"], plan["origin"], plan["reply"], frame)
        message = wire.decode(schemas[plan["origin"]], translated)
    except InputError as error:
        return {"status": "wire_reply_invalid", "reason": str(error)}
    message = {field: value for field, value in message.items() if field in plan["reply"]["fields"]}
    if not set(contract["need_reply"]) <= message.keys():
        return {"status": "wire_reply_incomplete"}
    if any(message[field] != route["decoded"][field] for field in ("job", "revision")):
        return {"status": "misbound_reply"}
    reply = wire.encode(schemas[plan["origin"]], message)
    db.execute("INSERT INTO confirmations VALUES (?,?,?)", (reservation["ticket"], pack(frame), pack(reply)))
    return {"status": "confirmed", "reply": reply}


def confirm(db, uid, binding, current_ticket, challenge, frame):
    assignment = require(db, "bindings", binding)
    if assignment["active"] != name(current_ticket) or assignment["released"]:
        return {"status": "stale_binding"}
    result = accept_reply(db, ticket(db, current_ticket), assignment["agreement"], challenge, frame)
    if result["status"] == "confirmed":
        mark(db, binding)
    return result


def promote(db, uid, binding, expected_active, shadow, challenge, frame):
    assignment = require(db, "bindings", binding)
    if (assignment["active"], assignment["shadow"]) != (name(expected_active), name(shadow)):
        return {"status": "stale_handover"}
    result = accept_reply(db, ticket(db, shadow), assignment["agreement"], challenge, frame)
    if result["status"] != "confirmed":
        return result
    db.execute("UPDATE reservations SET status='replaced' WHERE ticket=?", (expected_active,))
    db.execute("UPDATE reservations SET status='active' WHERE ticket=?", (shadow,))
    db.execute("UPDATE bindings SET active=?,shadow=NULL WHERE id=?", (shadow, binding))
    mark(db, binding)
    return {"status": "handover_committed", "active": shadow, "released": expected_active, "reply": result["reply"]}


def cancel(db, uid, binding, shadow):
    assignment = require(db, "bindings", binding)
    if assignment["shadow"] != name(shadow):
        return {"status": "stale_handover"}
    db.execute("UPDATE reservations SET status='cancelled' WHERE ticket=?", (shadow,))
    db.execute("UPDATE bindings SET shadow=NULL WHERE id=?", (binding,))
    mark(db, binding)
    return {"status": "handover_cancelled", "active": assignment["active"]}


def release(db, uid, binding, expected_active):
    assignment = require(db, "bindings", binding)
    if assignment["active"] != name(expected_active) or assignment["released"]:
        return {"status": "stale_binding"}
    if assignment["shadow"]:
        return {"status": "cancel_shadow_first"}
    db.execute("UPDATE reservations SET status='released' WHERE ticket=?", (expected_active,))
    db.execute("UPDATE bindings SET released=1,active=NULL WHERE id=?", (binding,))
    mark(db, binding)
    return {"status": "released"}


def describe(db, assignment, role):
    current_ticket = assignment[role]
    if current_ticket is None:
        return None
    reservation = ticket(db, current_ticket)
    route = json.loads(reservation["route"])
    receipt = get(db, "SELECT reply FROM confirmations WHERE ticket=?", current_ticket)
    return {"ticket": current_ticket, "endpoint": reservation["endpoint"], "generation": reservation["generation"],
            "compatibility": placement.status(db, reservation), "wire": route["plan"]["wire"],
            "dropped": route["plan"]["dropped"], "reply": json.loads(receipt[0]) if receipt else None}


def flush(db):
    changed = []
    for (key,) in db.execute("SELECT binding FROM dirty ORDER BY binding").fetchall():
        assignment = require(db, "bindings", key)
        result = {"active": describe(db, assignment, "active"), "shadow": describe(db, assignment, "shadow"),
                  "status": "withdrawn" if assignment["released"] else "assigned"}
        encoded = pack(result)
        old = get(db, "SELECT * FROM views WHERE binding=?", key)
        if not old or old["state"] != encoded:
            revision = 1 if old is None else old["revision"] + 1
            db.execute("""INSERT INTO views VALUES (?,?,?) ON CONFLICT(binding)
                         DO UPDATE SET revision=excluded.revision,state=excluded.state""", (key, revision, encoded))
            db.execute("INSERT INTO view_changes VALUES (?,?,?,?)", (key, revision, old["state"] if old else None, encoded))
            changed.append(key)
        db.execute("DELETE FROM dirty WHERE binding=?", (key,))
    return changed


def delta(db, uid, binding, after=0):
    require(db, "bindings", binding)
    integer(after, 0, 10**12)
    flush(db)
    view = get(db, "SELECT revision FROM views WHERE binding=?", binding)
    if after > view[0]:
        return {"status": "unknown_revision", "revision": view[0]}
    changes = [{"revision": rev, "before": json.loads(before) if before else None, "after": json.loads(result)}
               for rev, before, result in db.execute("""SELECT revision,before,after FROM view_changes
                   WHERE binding=? AND revision>? ORDER BY revision""", (binding, after))]
    return {"status": "delta", "revision": view[0], "changes": changes}
