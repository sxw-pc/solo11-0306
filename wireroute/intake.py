"""Offline frame intake for recovered plate-request files without a codec marker.

A recovered raw frame is a wire object whose keys are only meaningful relative to
a registered request codec.  Up to two legal folio interpretations can decode the
same raw frame and assign different semantic identities (the classic ``x`` is
``job`` in one version and ``layer`` in another, with ``y`` swapped).  The intake
never ranks candidates and never guesses:

* a frame that two semantic interpretations can both decode is kept
  ``pending_review`` until independent evidence binds one interpretation;
* sender evidence bound to the exact original file admits the **original**
  (原版) request;
* the archive administrator and the content owner must both independently
  approve the same target-directory interpretation before the **derived** (派生)
  request is issued under an explicit distinct identity;
* an approved codec that cannot read the actual frame (for example an integer
  where the schema demands a canonical decimal string) withholds the request:
  convertible fields are not enough when the reading side cannot interpret the
  selected semantics.

Every admitted request is pinned to its evidence-approved codec and stored with
the exact wire frame that ``placement.check`` accepts as
``(agreement, origin=request.origin, frame=request.frame)``.  Records are
append-only history: later codecs or evidence for other files never rewrite an
already admitted request.
"""

import json

from . import wire
from .storage import InputError, get, name, pack, require, stamp

LANE_ORIGINAL = "original"
LANE_DERIVED = "derived"
LANES = (LANE_ORIGINAL, LANE_DERIVED)

ROLE_SENDER = "sender"
ROLE_ARCHIVIST = "archivist"
ROLE_CONTENT_OWNER = "content_owner"
EVIDENCE_ROLES = (ROLE_SENDER, ROLE_ARCHIVIST, ROLE_CONTENT_OWNER)

#: The intake adjudicates the two-interpretation case (original vs target).
MAX_CANDIDATE_INTERPRETATIONS = 2

REQUIRED = wire.REQUIRED_REQUEST


def content_hash(frame):
    """Deterministic digest binding evidence to the exact original frame."""
    return stamp(frame)


def discover(db, frame):
    """Every registered request codec that can decode ``frame`` with core fields.

    Codecs are visited in stable id order, but the caller (and the admission
    policy) must never treat the first match as the answer: when several decode
    and yield different semantic messages the frame is ambiguous.
    """
    if not isinstance(frame, dict):
        raise InputError("wire frame must be an object")
    found = []
    for row in db.execute("SELECT id, request FROM codecs ORDER BY id"):
        schema = json.loads(row["request"])
        try:
            message = wire.decode(schema, frame)
        except InputError:
            continue
        if not REQUIRED <= message.keys():
            continue
        found.append({"codec": row["id"], "message": message})
    return found


def interpretations(candidates):
    """Distinct semantic messages carried by the decodable candidates."""
    distinct = {}
    for candidate in candidates:
        distinct.setdefault(pack(candidate["message"]), candidate["message"])
    return list(distinct.values())


def _file_row(db, file_id):
    return get(db, "SELECT * FROM frame_files WHERE file_id=?", file_id)


def _evidence_rows(db, file_id):
    return db.execute(
        "SELECT * FROM frame_evidence WHERE file_id=? ORDER BY evidence_id", (file_id,)
    ).fetchall()


def _valid_evidence(db, file_row, role=None, codec=None):
    """Evidence that is authority-declared and bound to this exact file hash."""
    rows = []
    for row in _evidence_rows(db, file_row["file_id"]):
        if row["authority"] != 1 or row["hash"] != file_row["hash"]:
            continue
        if role is not None and row["role"] != role:
            continue
        if codec is not None and row["codec"] != codec:
            continue
        rows.append(row)
    return rows


def request_view(row):
    return {
        "request_id": row["request_id"],
        "file": row["file_id"],
        "hash": row["hash"],
        "lane": row["lane"],
        "origin": row["origin"],
        "frame": json.loads(row["frame"]),
        "message": json.loads(row["message"]),
        "business_key": json.loads(row["business_key"]),
        "derived_from": row["derived_from"],
        "evidence": json.loads(row["evidence"]),
        "status": row["status"],
        "created_event": row["created_event"],
    }


def receive_file(db, uid, file, frame, draft=None):
    """Register a recovered original file and classify its codec ambiguity."""
    file = name(file)
    if draft is not None:
        draft = name(draft)
    if not isinstance(frame, dict):
        raise InputError("wire frame must be an object")
    digest = content_hash(frame)
    previous = _file_row(db, file)
    if previous is not None:
        return {"status": "file_exists", "file": file, "draft": previous["draft"],
                "hash": previous["hash"], "state": previous["status"],
                "candidates": json.loads(previous["candidates"])}
    candidates = discover(db, frame)
    distinct = interpretations(candidates)
    if len(distinct) > 1:
        status, outcome = "pending_review", "ambiguous"
    elif candidates:
        status, outcome = "pending_review", "single_candidate"
    else:
        status, outcome = "unrecognized", "no_decodable_codec"
    db.execute("INSERT INTO frame_files(file_id,draft,raw,hash,status,candidates) VALUES (?,?,?,?,?,?)",
               (file, draft, pack(frame), digest, status, pack(candidates)))
    return {"status": outcome, "file": file, "draft": draft, "hash": digest,
            "candidates": candidates, "interpretations": len(distinct),
            "max_interpretations": MAX_CANDIDATE_INTERPRETATIONS}


def record_evidence(db, uid, evidence, file, codec, role, approver, approval,
                     content_hash=None):
    """Record independent attestation of which codec semantics an original uses.

    Authorization follows the local role-declaration model used by ``grant``:
    the named approver must carry the matching approval declaration.  The
    evidence is bound to the file (and, when supplied, to the exact content
    digest) so a proof for another original file can never endorse this one.
    """
    evidence = name(evidence)
    file = name(file)
    codec = name(codec)
    approver = name(approver)
    approval = name(approval)
    if role not in EVIDENCE_ROLES:
        raise InputError(f"unknown evidence role {role!r}")
    file_row = _file_row(db, file)
    if file_row is None:
        raise InputError(f"frame_file: unknown {file}")
    require(db, "codecs", codec)
    if content_hash is not None and (
            not isinstance(content_hash, str) or content_hash != file_row["hash"]):
        raise InputError("evidence does not bind the original file hash")
    if get(db, "SELECT 1 FROM frame_evidence WHERE evidence_id=?", evidence):
        return {"status": "evidence_immutable", "evidence": evidence}
    authority_ok = approver == approval
    bound_hash = content_hash or file_row["hash"]
    db.execute("""INSERT INTO frame_evidence
                (evidence_id,file_id,hash,codec,role,approver,approval,authority,created_event)
                VALUES (?,?,?,?,?,?,?,?,?)""",
              (evidence, file, bound_hash, codec, role, approver, approval,
               1 if authority_ok else 0, uid))
    return {"status": "evidence_recorded", "evidence": evidence, "file": file, "codec": codec,
            "role": role, "approver": approver, "authority_ok": authority_ok,
            "bound_hash": bound_hash}


def _approval_resolution(db, file_row, lane, codec):
    """Resolve the codec backed by sufficient independent evidence.

    Returns ``(chosen_codec, blockers, pinned_evidence_rows)``.  A non-empty
    blocker list means the lane must stay pending; ``chosen`` may be a claimed
    codec that still has to pass the readability gate.
    """
    blockers = []
    chosen = codec

    if lane == LANE_ORIGINAL:
        senders = _valid_evidence(db, file_row, role=ROLE_SENDER)
        for row in _evidence_rows(db, file_row["file_id"]):
            if row["role"] == ROLE_SENDER and row["authority"] != 1:
                blockers.append("unauthorized_sender_approval")
        if not senders:
            blockers.append("missing_sender_evidence")
        covered = sorted({r["codec"] for r in senders})
        if codec is not None:
            if codec not in covered:
                blockers.append("codec_not_covered_by_evidence")
        elif len(covered) == 1:
            chosen = covered[0]
        elif len(covered) > 1:
            blockers.append("conflicting_sender_interpretations")
        pinned = [r for r in senders if chosen is None or r["codec"] == chosen]
        return chosen, sorted(set(blockers)), pinned

    archivists = _valid_evidence(db, file_row, role=ROLE_ARCHIVIST)
    owners = _valid_evidence(db, file_row, role=ROLE_CONTENT_OWNER)
    for role, valid_rows in ((ROLE_ARCHIVIST, archivists), (ROLE_CONTENT_OWNER, owners)):
        raw_role = [r for r in _evidence_rows(db, file_row["file_id"]) if r["role"] == role]
        if not valid_rows:
            blockers.append(f"missing_{role}_approval")
        if any(r["authority"] != 1 for r in raw_role):
            blockers.append(f"unauthorized_{role}_approval")
    if archivists and owners:
        if {r["approver"] for r in archivists} & {r["approver"] for r in owners}:
            blockers.append("dual_approvals_must_come_from_independent_principals")
    common = sorted({r["codec"] for r in archivists} & {r["codec"] for r in owners})
    if codec is not None:
        if codec not in common:
            blockers.append("target_codec_not_jointly_approved")
    elif len(common) == 1:
        chosen = common[0]
    elif len(common) > 1:
        blockers.append("conflicting_target_approvals")
    elif archivists and owners:
        blockers.append("dual_approvals_disagree_on_codec")
    pinned = [r for r in archivists + owners if chosen is None or r["codec"] == chosen]
    return chosen, sorted(set(blockers)), pinned


def _derived_parent(db, file_row, derived_from):
    """Validate/explicitly resolve the original request a derived one descends from."""
    if derived_from is None:
        parent = get(db, "SELECT request_id FROM frame_requests WHERE file_id=? AND lane=?",
                     file_row["file_id"], LANE_ORIGINAL)
        if parent is None:
            return None, "missing_derived_origin"
        return parent["request_id"], None
    derived_from = name(derived_from)
    parent = get(db, "SELECT * FROM frame_requests WHERE request_id=?", derived_from)
    if parent is None or parent["file_id"] != file_row["file_id"] or parent["lane"] != LANE_ORIGINAL:
        return derived_from, "derived_from_must_be_original_request"
    return derived_from, None


def admit_request(db, uid, request, file, lane, codec=None, derived_from=None):
    """Turn evidence-confirmed interpretation into a durable placement-ready request.

    Re-admitting an existing request id returns the pinned record: the old
    approval is retrieved exactly as issued and never re-adjudicated against a
    grown candidate set.
    """
    request = name(request)
    file = name(file)
    if lane not in LANES:
        raise InputError(f"unknown intake lane {lane!r}")
    file_row = _file_row(db, file)
    if file_row is None:
        raise InputError(f"frame_file: unknown {file}")

    existing = get(db, "SELECT * FROM frame_requests WHERE request_id=?", request)
    if existing is not None:
        return {"status": "request_imported", "retry": True, "request": request_view(existing)}

    same_lane = get(db, "SELECT * FROM frame_requests WHERE file_id=? AND lane=?",
                    file, lane)
    if same_lane is not None:
        return {"status": "lane_already_imported", "request": request_view(same_lane)}

    parent_id, parent_blocker = (None, None)
    if lane == LANE_DERIVED:
        parent_id, parent_blocker = _derived_parent(db, file_row, derived_from)

    chosen, blockers, pinned = _approval_resolution(db, file_row, lane, codec)
    if parent_blocker is not None:
        blockers.append(parent_blocker)
    blockers = sorted(set(blockers))
    if blockers:
        return {"status": "pending_review", "file": file, "lane": lane,
                "blockers": blockers, "candidates": json.loads(file_row["candidates"])}

    # Readability gate: the selected codec must actually interpret the stored
    # raw frame with every required semantic field.  Type coercion elsewhere
    # does not substitute for the reading side's own decode.
    codec_row = require(db, "codecs", chosen)
    frame = json.loads(file_row["raw"])
    try:
        message = wire.decode(json.loads(codec_row["request"]), frame)
        if not REQUIRED <= message.keys():
            raise InputError("request lacks required semantic fields")
    except InputError as error:
        return {"status": "request_withheld", "file": file, "lane": lane, "codec": chosen,
                "reason": "interpretation_unreadable", "detail": str(error)}

    evidence_ids = sorted({r["evidence_id"] for r in pinned})
    business_key = pack({"job": message["job"], "revision": message["revision"]})
    db.execute("""INSERT INTO frame_requests
                  (request_id,file_id,hash,lane,origin,frame,message,business_key,
                   derived_from,evidence,status,created_event)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
               (request, file, file_row["hash"], lane, chosen, pack(frame), pack(message),
                business_key, parent_id, pack(evidence_ids), "imported", uid))
    db.execute("UPDATE frame_files SET status='admitted' WHERE file_id=?", (file,))
    row = get(db, "SELECT * FROM frame_requests WHERE request_id=?", request)
    return {"status": "request_imported", "retry": False, "request": request_view(row)}


def get_request(db, uid, request):
    """Retrieve an admitted request by its stable business identity."""
    request = name(request)
    row = get(db, "SELECT * FROM frame_requests WHERE request_id=?", request)
    if row is None:
        raise InputError(f"frame_request: unknown {request}")
    return {"status": "request_found", "request": request_view(row)}


def inspect_file(db, uid, file):
    """Full intake record: classification, evidence claims and issued requests."""
    file = name(file)
    row = _file_row(db, file)
    if row is None:
        raise InputError(f"frame_file: unknown {file}")
    evidence = [dict(r) for r in _evidence_rows(db, file)]
    requests = [request_view(r) for r in db.execute(
        "SELECT * FROM frame_requests WHERE file_id=? ORDER BY request_id", (file,))]
    return {"status": "file_record",
            "file": {"file_id": row["file_id"], "draft": row["draft"], "hash": row["hash"],
                     "state": row["status"], "raw": json.loads(row["raw"]),
                     "candidates": json.loads(row["candidates"]),
                     "evidence": evidence, "requests": requests}}


# Descriptive aliases for direct (non-journal) use.
intake_frame = receive_file
add_evidence = record_evidence
import_request = admit_request
get_imported = get_request
review_file = inspect_file
find_candidates = discover
