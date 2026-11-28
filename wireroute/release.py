"""Pre-release negotiation surveys for a representative print workload."""

import json

from . import wire
from .storage import InputError, get, name, names


def survey(db, uid, agreement, cases):
    """Store a point-in-time negotiation report through the event journal."""
    name(agreement)
    if not isinstance(cases, list) or not 1 <= len(cases) <= 64:
        raise InputError("a survey requires one to 64 workload cases")
    results = {}
    for case in cases:
        if not isinstance(case, dict) or set(case) != {"id", "origin", "frame", "wires"}:
            raise InputError("a case needs id, origin, frame and wires")
        case_id = name(case["id"])
        if case_id in results:
            raise InputError("duplicate workload case")
        if not names(case["wires"]):
            raise InputError("a workload case needs at least one end codec")
        results[case_id] = wire.preview(
            db, uid, agreement, case["origin"], case["frame"], case["wires"]
        )
    available = sum(row["status"] == "intersection" for row in results.values())
    return {
        "status": "surveyed", "survey": uid, "agreement": agreement,
        "available": available, "unavailable": len(results) - available,
        "cases": results,
    }


def report(db, uid, survey_id):
    name(survey_id)
    record = get(db, "SELECT input,result FROM events WHERE id=?", survey_id)
    if record:
        input_event = json.loads(record["input"])
        if (input_event["desk"], input_event["action"]) == ("release", "survey"):
            return json.loads(record["result"])
    return {"status": "survey_missing", "survey": survey_id}
