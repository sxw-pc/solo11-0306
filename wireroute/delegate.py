"""Independent receiving delegations for completed single-frame plates.

A delegation never reopens a press ticket, never changes placement and never
rewrites the original editor confirmation.  It reads the preserved machine
frame (``confirmations.raw``) and the fixed editor reply
(``confirmations.reply``) and produces a document encoded for a separate
receiving desk.

Two independent authorization chains exist:

* ``receipt`` — the editor and the receiving post each approve.  The desk may
  only read the semantics that were actually handed to the editor.
* ``proof`` — the press steward and the materials curator independently
  approve separate proofreading fields that were never returned to the
  editor.  The values must be evidenced by the machine frame preserved
  verbatim at confirmation time.

A delegation carries its own scope, distinct from the agreement scope used
for the editor's return path, so receiving-desk edges can never leak extra
fields onto the fixed editor reply.
"""

import json

from . import wire
from .storage import InputError, get, name, names, pack, require, stamp


RECEIPT_KIND = "receipt"
PROOF_KIND = "proof"
CORRELATION = ("job", "revision")


def _confirmed_plate(db, binding):
    assignment = require(db, "bindings", binding)
    if assignment["released"] or assignment["active"] is None:
        return None, {"status": "plate_unconfirmed"}
    ticket = assignment["active"]
    confirmation = get(db, "SELECT * FROM confirmations WHERE ticket=?", ticket)
    if confirmation is None:
        return None, {"status": "plate_unconfirmed"}
    reservation = require(db, "reservations", ticket, field="ticket")
    return (assignment, reservation, confirmation), None


def _context(db, binding, desk, scope):
    plate, rejected = _confirmed_plate(db, binding)
    if rejected:
        return None, rejected
    assignment, reservation, confirmation = plate
    policy = require(db, "agreements", assignment["agreement"])
    policy_spec = json.loads(policy["spec"])
    require(db, "codecs", desk)
    plan = json.loads(reservation["route"])["plan"]
    if scope == policy["scope"]:
        return None, {"status": "delegation_scope_conflict"}
    context = {
        "assignment": assignment, "reservation": reservation, "confirmation": confirmation,
        "policy": policy, "policy_spec": policy_spec, "plan": plan,
        "origin": plan["origin"], "wire": plan["wire"], "desk": desk, "scope": scope,
    }
    return context, None


def _editor_message(db, context, reply_schemas):
    frame = json.loads(context["confirmation"]["reply"])
    return wire.decode(reply_schemas[context["origin"]], frame)


def _register(db, delegation, context, spec):
    if get(db, "SELECT 1 FROM delegations WHERE id=?", delegation):
        return {"status": "delegation_immutable"}
    db.execute("INSERT INTO delegations VALUES (?,?,?,?,?)",
               (delegation, context["assignment"]["id"], context["reservation"]["ticket"],
                context["desk"], pack(spec)))


def entrust_receipt(db, uid, delegation, binding, desk_codec, scope, editor_approval, desk_approval):
    name(delegation)
    desk = name(desk_codec)
    for claimed in (scope, editor_approval, desk_approval):
        name(claimed)
    context, rejected = _context(db, binding, desk, scope)
    if rejected:
        return rejected
    client, steward = context["policy"]["client"], context["policy"]["steward"]
    if editor_approval != client or desk_approval in (client, steward):
        return {"status": "delegation_denied"}
    reply_schemas = wire.schemas(db)["reply"]
    editor_message = _editor_message(db, context, reply_schemas)
    spec = {"kind": RECEIPT_KIND, "desk": desk, "scope": scope,
            "fields": sorted(editor_message),
            "approvals": [editor_approval, desk_approval],
            "origin": context["origin"], "wire": context["wire"]}
    result = _register(db, delegation, context, spec)
    if result:
        return result
    return {"status": "receipt_delegation_registered", "delegation": delegation,
            "fields": spec["fields"]}


def entrust_proof(db, uid, delegation, binding, desk_codec, scope, fields,
                  steward_approval, curator_approval):
    name(delegation)
    desk = name(desk_codec)
    for claimed in (scope, steward_approval, curator_approval):
        name(claimed)
    proof_fields = names(fields)
    context, rejected = _context(db, binding, desk, scope)
    if rejected:
        return rejected
    policy, policy_spec = context["policy"], context["policy_spec"]
    client, steward = policy["client"], policy["steward"]
    if steward_approval != steward or curator_approval in (client, steward):
        return {"status": "delegation_denied"}
    expected_curator = policy_spec.get("curator")
    if expected_curator is not None and curator_approval != expected_curator:
        return {"status": "delegation_denied"}
    reply_schemas = wire.schemas(db)["reply"]
    editor_message = _editor_message(db, context, reply_schemas)
    machine_fields = set(reply_schemas[context["wire"]])
    desk_fields = set(reply_schemas[desk])
    if not set(proof_fields) <= (machine_fields & desk_fields):
        raise InputError("proof field must be declared by both the machine and the desk codec")
    if set(proof_fields) & (set(editor_message) | set(CORRELATION)):
        raise InputError("proof field must stay separate from the editor reply and correlation fields")
    spec = {"kind": PROOF_KIND, "desk": desk, "scope": scope, "fields": proof_fields,
            "approvals": [steward_approval, curator_approval],
            "origin": context["origin"], "wire": context["wire"]}
    result = _register(db, delegation, context, spec)
    if result:
        return result
    return {"status": "proof_delegation_registered", "delegation": delegation,
            "fields": proof_fields}


def _reply_path(db, context, required):
    all_schemas = wire.schemas(db)["reply"]
    graph = wire.edges(db, context["scope"])["reply"]
    path = wire.shortest(graph, context["wire"], context["desk"],
                         all_schemas[context["wire"]].keys(), set(required))
    return path, all_schemas


def _deliver_receipt(db, context, spec, raw_frame, reply_schemas):
    editor_message = _editor_message(db, context, reply_schemas)
    path, reply_schemas = _reply_path(db, context, editor_message.keys())
    if path is None:
        return {"status": "delegation_unroutable"}
    traveled = wire.travel(db, "reply", context["wire"], context["desk"], path, raw_frame)
    desk_message = wire.decode(reply_schemas[context["desk"]], traveled)
    # The desk receives no semantics beyond the set already given to the editor.
    delivery = {field: value for field, value in desk_message.items() if field in editor_message}
    if set(editor_message) - set(delivery):
        return {"status": "delegation_unroutable"}
    return {"status": "receipt_delivered", "fields": sorted(delivery),
            "frame": wire.encode(reply_schemas[context["desk"]], delivery)}


def _deliver_proof(db, context, spec, raw_frame, reply_schemas):
    raw_message = wire.decode(reply_schemas[context["wire"]], raw_frame)
    proof_fields = spec["fields"]
    missing = [field for field in proof_fields if field not in raw_message]
    if missing:
        return {"status": "proof_evidence_absent", "missing": missing}
    path, reply_schemas = _reply_path(db, context, set(proof_fields) | set(CORRELATION))
    if path is None:
        return {"status": "delegation_unroutable"}
    traveled = wire.travel(db, "reply", context["wire"], context["desk"], path, raw_frame)
    desk_message = wire.decode(reply_schemas[context["desk"]], traveled)
    # Registered return edges must preserve the verbatim machine evidence.
    if any(desk_message[field] != raw_message[field] for field in proof_fields):
        return {"status": "proof_evidence_corrupted"}
    proof_message = {field: raw_message[field] for field in CORRELATION}
    proof_message.update({field: raw_message[field] for field in proof_fields})
    return {"status": "proof_delivered", "fields": sorted(proof_message),
            "frame": wire.encode(reply_schemas[context["desk"]], proof_message)}


def collect(db, uid, delegation):
    name(delegation)
    record = require(db, "delegations", delegation)
    spec = json.loads(record["spec"])
    previous = get(db, "SELECT source,document FROM delegation_receipts WHERE delegation=?", delegation)
    confirmation = require(db, "confirmations", record["ticket"], field="ticket")
    raw_frame = json.loads(confirmation["raw"])
    context = {"origin": spec["origin"], "wire": spec["wire"], "desk": spec["desk"],
               "scope": spec["scope"], "confirmation": confirmation}
    reply_schemas = wire.schemas(db)["reply"]
    if previous:
        frame = json.loads(previous["document"])
        fields = sorted(wire.decode(reply_schemas[spec["desk"]], frame))
    else:
        if spec["kind"] == RECEIPT_KIND:
            outcome = _deliver_receipt(db, context, spec, raw_frame, reply_schemas)
        else:
            outcome = _deliver_proof(db, context, spec, raw_frame, reply_schemas)
        if not outcome["status"].endswith("_delivered"):
            return outcome
        frame = outcome["frame"]
        fields = outcome["fields"]
        db.execute("INSERT INTO delegation_receipts VALUES (?,?,?)",
                   (delegation, stamp(raw_frame), pack(frame)))
    status = "receipt_delivered" if spec["kind"] == RECEIPT_KIND else "proof_delivered"
    return {"status": status, "delegation": delegation, "frame": frame, "fields": fields}
