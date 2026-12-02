import json

from . import placement, wire
from .storage import InputError, get, integer, name, pack, require, stamp


MODES = ("frames", "snapshot")
DUTY = "duty"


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
            db.execute("INSERT INTO view_changes VALUES (?,?,?,?,?)",
                       (key, revision, old["state"] if old else None, encoded,
                        stamp([old["state"] if old else None, encoded])))
            changed.append(key)
        db.execute("DELETE FROM dirty WHERE binding=?", (key,))
    return changed


def view_revision(db, binding):
    row = get(db, "SELECT revision FROM views WHERE binding=?", binding)
    return row["revision"] if row else 0


def frame_content(binding, reader, base, cut, payload):
    """Deterministic material a reader re-hashes to prove its responsibility list."""
    return {"binding": binding, "reader": reader, "mode": "frames", "base": base, "cut": cut, "payload": payload}


def snapshot_content(binding, reader, cut, payload):
    return {"binding": binding, "reader": reader, "mode": "snapshot", "cut": cut, "payload": payload}


def reader_row(db, binding, reader):
    return get(db, "SELECT * FROM readers WHERE binding=? AND reader=?", binding, name(reader))


def revision_rows(db, binding, base, cut):
    return db.execute("""SELECT revision,before,after,digest FROM view_changes
                         WHERE binding=? AND revision>? AND revision<=? ORDER BY revision""",
                      (binding, base, cut)).fetchall()


def reader_rows(db, binding, reader, base, cut):
    """A reader may still fetch an unacknowledged frame from its archived copy."""
    archived = {row["revision"]: row for row in db.execute(
        """SELECT revision,before,after,digest FROM handover_frames
           WHERE binding=? AND reader=? AND revision>? AND revision<=? ORDER BY revision""",
        (binding, reader, base, cut))}
    for row in revision_rows(db, binding, base, cut):
        archived[row["revision"]] = row
    return [archived[key] for key in sorted(archived)]


def decoded(row):
    return {"revision": row["revision"], "before": json.loads(row["before"]) if row["before"] else None,
            "after": json.loads(row["after"])}


def change_at(db, binding, revision):
    return get(db, "SELECT before,after FROM view_changes WHERE binding=? AND revision=?", binding, revision)


def oldest_revision(db, binding, revision):
    row = get(db, "SELECT MIN(revision) AS low FROM view_changes WHERE binding=?", binding)
    return row["low"] if row["low"] is not None else revision + 1


def parsed_approvals(approvals):
    if approvals is None:
        return []
    if not isinstance(approvals, list) or not 1 <= len(approvals) <= 2:
        raise InputError("approvals must list one or two identifiers")
    keys = [name(value) for value in approvals]
    if len(set(keys)) != len(keys):
        raise InputError("duplicate approver")
    return keys


def handover(db, uid, binding, reader, mode=None, approvals=None, after=None, cut=None):
    binding = name(binding)
    assignment = require(db, "bindings", binding)
    reader_key = name(reader)
    if mode is not None and mode not in MODES:
        raise InputError("handover mode must be frames or snapshot")
    approvers = parsed_approvals(approvals)
    if after is not None:
        integer(after, 0, 10**12)
    if cut is not None:
        integer(cut, 0, 10**12)
    flush(db)
    prior = reader_row(db, binding, reader_key)
    if prior is not None and prior["state"] != "active":
        return {"status": "reader_not_active"}
    if prior is None and get(db, "SELECT COUNT(*) FROM readers WHERE binding=?", binding)[0] >= 2:
        return {"status": "reader_limit"}
    if mode is None:
        mode = prior["mode"] if prior is not None else ("frames" if after is not None else None)
    if mode is None:
        raise InputError("a new reader handover needs a mode")
    if mode == "frames":
        return frame_handover(db, uid, assignment, reader_key, base=after, cut=cut,
                              approvers=approvers, prior=prior)
    return snapshot_handover(db, uid, assignment, reader_key, cut=cut, after=after,
                             approvers=approvers, prior=prior)


def frame_handover(db, uid, assignment, reader_key, base, cut, approvers, prior):
    binding = assignment["id"]
    current = view_revision(db, binding)
    if prior is not None:
        if base is not None and base != prior["cursor"]:
            return {"status": "predecessor_obligations", "cursor": prior["cursor"], "after": base}
        base = prior["cursor"]
    if base is None:
        base = 0
    if base > current:
        return {"status": "unknown_revision", "revision": current}
    if cut is None:
        cut = current
    if cut < base:
        raise InputError("cut must not precede after")
    if cut > current:
        return {"status": "unknown_revision", "revision": current}
    low = oldest_revision(db, binding, current)
    if reader_key not in approvers:
        return {"status": "handover_denied", "required_approvals": [reader_key]}
    rows = reader_rows(db, binding, reader_key, base, cut)
    expected = list(range(base + 1, cut + 1))
    if base < cut and (not rows or rows[0]["revision"] > base + 1):
        return {"status": "history_gap", "after": base, "first_available": rows[0]["revision"] if rows else low,
                "cut": cut}
    if [row["revision"] for row in rows] != expected:
        present = {row["revision"] for row in rows}
        missing = [revision for revision in expected if revision not in present]
        return {"status": "history_gap", "after": base, "first_available": low, "missing": missing, "cut": cut}
    payload = [decoded(row) for row in rows]
    digest = stamp(frame_content(binding, reader_key, base, cut, payload))
    db.execute("INSERT INTO handovers VALUES (?,?,?,?,?,?,?,?,?,?)",
               (uid, binding, reader_key, "frames", base, cut, "issued", pack(payload),
                digest, pack(approvers)))
    for row in rows:
        received = pack({"revision": row["revision"], "before": row["before"], "after": row["after"]})
        db.execute("INSERT INTO handover_frames VALUES (?,?,?,?,?,?,?,0)",
                   (uid, binding, reader_key, row["revision"], row["before"], row["after"],
                    stamp(received)))
    if prior is None:
        db.execute("INSERT INTO readers VALUES (?,?,?,?,?,?,NULL)",
                   (binding, reader_key, "frames", base, base, "active"))
    else:
        # Issuing a package never advances what the prior package already accepted.
        db.execute("UPDATE readers SET mode='frames' WHERE binding=? AND reader=?", (binding, reader_key))
    return {"status": "handover_issued", "mode": "frames", "reader": reader_key, "base": base, "cut": cut,
            "revision": cut, "responsibility": {"revisions": [row["revision"] for row in rows],
                                                "proof": digest}}


def snapshot_handover(db, uid, assignment, reader_key, cut, after, approvers, prior):
    binding = assignment["id"]
    current = view_revision(db, binding)
    if cut is None:
        cut = after if after is not None else current
    if cut > current:
        return {"status": "unknown_revision", "revision": current}
    if after is not None and after > cut:
        raise InputError("after must not follow the snapshot cut")
    if reader_key not in approvers or DUTY not in approvers:
        missing = ("duty" if DUTY not in approvers else "reader") if reader_key == DUTY else "duty"
        return {"status": "handover_denied", "required_approvals": [missing], "independent": reader_key != DUTY}
    recorded = change_at(db, binding, cut)
    if recorded is None:
        construct = "withdrawal" if assignment["released"] else "handover_pending"
        return {"status": "snapshot_unavailable", "cut": cut, "construct": construct}
    picture = json.loads(recorded["after"])
    payload = {"cut": cut, "picture": picture}
    digest = stamp(snapshot_content(binding, reader_key, cut, payload))
    evidence = sorted({reader_key, DUTY} | set(approvers))
    db.execute("INSERT INTO handovers VALUES (?,?,?,?,?,?,?,?,?,?)",
               (uid, binding, reader_key, "snapshot", cut if after is None else after, cut, "issued",
                pack(payload), digest, pack(evidence)))
    if prior is None:
        db.execute("INSERT INTO readers VALUES (?,?,?,?,?,?,?)",
                   (binding, reader_key, "snapshot", cut, cut, "active", pack(picture)))
    else:
        db.execute("UPDATE readers SET mode='snapshot',start=?,cursor=?,picture=? WHERE binding=? AND reader=?",
                   (cut, cut, pack(picture), binding, reader_key))
    return {"status": "handover_issued", "mode": "snapshot", "reader": reader_key, "start": cut, "revision": cut,
            "picture": picture, "proof": {"scope": "cut_only", "digest": digest}, "approvals": evidence}


def acknowledge(db, uid, binding, reader, mode=None, revisions=None, digest=None):
    binding = name(binding)
    require(db, "bindings", binding)
    reader_key = name(reader)
    issued = get(db, "SELECT * FROM handovers WHERE binding=? AND reader=? AND state='issued' ORDER BY rowid DESC",
                 binding, reader_key)
    if issued is None:
        issued = get(db, "SELECT * FROM handovers WHERE binding=? AND reader=? ORDER BY rowid DESC",
                     binding, reader_key)
    if issued is None:
        return {"status": "unknown_handover"}
    if digest is not None:
        issued = get(db, "SELECT * FROM handovers WHERE binding=? AND reader=? AND digest=?",
                     binding, reader_key, digest)
        if issued is None:
            return {"status": "handover_digest_mismatch"}
    if mode is not None and mode != issued["mode"]:
        return {"status": "handover_mode_mismatch"}
    if issued["mode"] == "snapshot":
        db.execute("UPDATE handovers SET state='settled' WHERE id=?", (issued["id"],))
        db.execute("UPDATE readers SET start=?,cursor=? WHERE binding=? AND reader=?",
                   (issued["cut"], issued["cut"], binding, reader_key))
        return {"status": "snapshot_acknowledged", "reader": reader_key, "cut": issued["cut"],
                "proof": {"scope": "cut_only", "digest": issued["digest"], "picture": json.loads(issued["payload"])}}
    frames = db.execute("SELECT * FROM handover_frames WHERE handover=? ORDER BY revision",
                        (issued["id"],)).fetchall()
    if revisions is None:
        return {"status": "frame_acknowledgement_required", "reader": reader_key,
                "revisions": [row["revision"] for row in frames]}
    if not isinstance(revisions, list) or not all(type(value) is int and not isinstance(value, bool)
                                                  for value in revisions):
        raise InputError("acknowledged revisions must be integers")
    covered = {row["revision"] for row in frames}
    if not set(revisions) <= covered:
        # The signature may name frames of an older still-open package.
        for other in db.execute("SELECT * FROM handovers WHERE binding=? AND reader=? AND mode='frames' "
                                "ORDER BY rowid DESC", (binding, reader_key)):
            possible = {row["revision"] for row in db.execute(
                "SELECT revision FROM handover_frames WHERE handover=?", (other["id"],))}
            if set(revisions) <= possible:
                issued, frames, covered = other, db.execute(
                    "SELECT * FROM handover_frames WHERE handover=? ORDER BY revision", (other["id"],)).fetchall(), possible
                break
    wrong = sorted(set(revisions) - covered)
    if wrong:
        return {"status": "frame_obligation_mismatch", "revisions": wrong}
    for revision in revisions:
        db.execute("UPDATE handover_frames SET ack=1 WHERE handover=? AND revision=?", (issued["id"], revision))
    remaining = [row["revision"] for row in db.execute(
        "SELECT revision FROM handover_frames WHERE handover=? AND ack=0 ORDER BY revision", (issued["id"],))]
    if not remaining:
        db.execute("UPDATE handovers SET state='settled' WHERE id=?", (issued["id"],))
    observed = reader_row(db, binding, reader_key)
    cursor = observed["cursor"] if observed else 0
    acked = {row["revision"] for row in db.execute(
        "SELECT DISTINCT revision FROM handover_frames WHERE binding=? AND reader=? AND ack=1",
        (binding, reader_key))}
    while cursor + 1 in acked:
        cursor += 1
    db.execute("UPDATE readers SET cursor=? WHERE binding=? AND reader=?", (cursor, binding, reader_key))
    return {"status": "frames_acknowledged", "reader": reader_key, "acknowledged": sorted(set(revisions)),
            "remaining": remaining, "cursor": cursor}


def evict(db, uid, binding, through):
    binding = name(binding)
    require(db, "bindings", binding)
    integer(through, 0, 10**12)
    flush(db)
    outstanding = [row["revision"] for row in db.execute(
        "SELECT revision FROM handover_frames WHERE binding=? AND ack=0 AND revision<=? ORDER BY revision",
        (binding, through))]
    if outstanding:
        return {"status": "obligations_outstanding", "revisions": sorted(set(outstanding))}
    rows = revision_rows(db, binding, 0, through)
    if not rows:
        return {"status": "evicted", "through": through, "removed": []}
    db.execute("DELETE FROM view_changes WHERE binding=? AND revision<=?", (binding, through))
    return {"status": "evicted", "through": through, "removed": [row["revision"] for row in rows]}


def certificates(db, binding, reader):
    return [{"mode": row["mode"], "base": row["base"], "cut": row["cut"], "digest": row["digest"],
             "approvals": json.loads(row["approvals"])}
            for row in db.execute("SELECT * FROM handovers WHERE binding=? AND reader=? ORDER BY rowid",
                                  (binding, reader))]


def delta(db, uid, binding, after=0, reader=None, cut=None):
    require(db, "bindings", binding)
    integer(after, 0, 10**12)
    flush(db)
    current = view_revision(db, binding)
    if reader is None:
        if after > current:
            return {"status": "unknown_revision", "revision": current}
        changes = [decoded(row) for row in revision_rows(db, binding, after, current)]
        return {"status": "delta", "revision": current, "changes": changes}
    observed = reader_row(db, binding, reader)
    if observed is None:
        return {"status": "unknown_reader", "revision": current}
    if observed["mode"] == "snapshot":
        picture = json.loads(observed["picture"]) if observed["picture"] else None
        return {"status": "delta", "revision": current, "changes": [], "reader": observed["reader"],
                "mode": "snapshot", "start": observed["start"],
                "proof": {"scope": "cut_only", "cut": observed["start"], "picture": picture},
                "handovers": certificates(db, binding, observed["reader"])}
    base = observed["cursor"] if observed["cursor"] or not after else after
    if base > current:
        return {"status": "unknown_revision", "revision": current}
    if cut is None:
        cut = current
    if cut > current:
        return {"status": "unknown_revision", "revision": current}
    rows = reader_rows(db, observed["binding"], observed["reader"], base, cut)
    low = oldest_revision(db, binding, current)
    if base < cut and (not rows or rows[0]["revision"] > base + 1):
        return {"status": "history_gap", "after": base, "first_available": rows[0]["revision"] if rows else low,
                "cut": cut}
    number = [row["revision"] for row in rows]
    if number != list(range(base + 1, base + 1 + len(number))) or number[-1:] != [cut]:
        return {"status": "history_gap", "after": base, "first_available": rows[0]["revision"] if rows else low,
                "cut": cut}
    changes = [decoded(row) for row in rows]
    digest = stamp(frame_content(binding, observed["reader"], base, cut, changes))
    return {"status": "delta", "revision": current, "changes": changes, "reader": observed["reader"],
            "mode": "frames", "responsibility": {"revisions": [row["revision"] for row in rows],
                                                 "proof": digest},
            "handovers": certificates(db, binding, observed["reader"])}
