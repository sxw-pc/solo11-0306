import inspect
import json
import tempfile
from contextlib import closing
from pathlib import Path

from . import intake, placement, resolver, wire
from .storage import InputError, get, name, open_store, pack, projection, unit


FAMILIES = {
    "wire": {"codec": wire.register_codec, "transform": wire.register_transform,
             "grant": wire.grant, "preview": wire.preview},
    "placement": {"endpoint": placement.publish_endpoint, "check": placement.check},
    "resolver": {"bind": resolver.bind, "offer": resolver.offer, "confirm": resolver.confirm,
                 "promote": resolver.promote, "cancel": resolver.cancel, "release": resolver.release,
                 "delta": resolver.delta},
    "intake": {"receive": intake.receive_file, "evidence": intake.record_evidence,
               "admit": intake.admit_request, "fetch": intake.get_request,
               "inspect": intake.inspect_file},
}


def unpack(raw):
    def object_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise InputError(f"duplicate JSON field {key}")
            obj[key] = value
        return obj

    def constant(value):
        raise InputError(f"invalid JSON constant {value}")

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=constant)


def dispatch(db, event):
    if not isinstance(event, dict) or set(event) != {"id", "desk", "action", "args"}:
        raise InputError("an event needs id, desk, action and args")
    uid = name(event["id"])
    action = FAMILIES.get(name(event["desk"]), {}).get(name(event["action"]))
    if action is None or not isinstance(event["args"], dict):
        raise InputError("unknown action or invalid args")
    previous = get(db, "SELECT input,result FROM events WHERE id=?", uid)
    payload = pack(event)
    if previous:
        if previous["input"] != payload:
            raise InputError(f"event ID {uid} cannot be rewritten")
        return json.loads(previous["result"])
    try:
        bound = inspect.signature(action).bind(db, uid, **event["args"])
    except TypeError as error:
        raise InputError(str(error)) from error
    result = action(*bound.args, **bound.kwargs)
    resolver.flush(db)
    db.execute("INSERT INTO events VALUES (?,?,?)", (uid, payload, pack(result)))
    return result


def apply(db, raw):
    batch = unpack(raw)
    if not isinstance(batch, list) or not 1 <= len(batch) <= 200:
        raise InputError("a batch must contain 1..200 events")
    with unit(db):
        answers = [dispatch(db, event) for event in batch]
        db.execute("INSERT INTO batches(raw,outputs) VALUES (?,?)", (raw, pack(answers)))
    return answers


def audit(db):
    with unit(db, write=False):
        history = db.execute("SELECT sequence,raw,outputs FROM batches ORDER BY sequence").fetchall()
        expected = projection(db)
    with tempfile.TemporaryDirectory(prefix="wire-replay-") as folder:
        with closing(open_store(Path(folder) / "replayed.sqlite")) as replay:
            for sequence, raw, outputs in history:
                if pack(apply(replay, raw)) != outputs:
                    return {"verified": False, "decision_drift_in_batch": sequence}
            actual = projection(replay)
    mismatches = sorted(t for t in actual.keys() | expected.keys() if expected.get(t) != actual.get(t))
    return {"verified": not mismatches, "events": len(expected["events"]), "batches": len(history),
            "mismatches": mismatches}
