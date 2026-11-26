import json
import re
from heapq import heappop, heappush
from itertools import count

from .storage import InputError, integer, name, names, pack, require


VALUE_TYPES = {
    "job": "text", "layer": "text", "quality": "text", "revision": "integer",
    "watermark": "flag", "receipt": "text", "tiled": "flag",
}
FORMATS = {"text": {"text"}, "integer": {"int", "decimal"}, "flag": {"bool", "bit"}}
REQUIRED_REQUEST = {"job", "layer", "revision"}
REQUIRED_REPLY = {"job", "revision", "receipt"}


def register_codec(db, uid, codec, request, reply):
    name(codec)
    for side in (request, reply):
        if not isinstance(side, dict) or not side:
            raise InputError("wire fields must be a nonempty object")
        used = set()
        for field, spec in side.items():
            if field not in VALUE_TYPES or not isinstance(spec, list) or len(spec) != 2:
                raise InputError("invalid semantic field declaration")
            key, encoding = spec
            name(key)
            if key in used or not isinstance(encoding, str) or encoding not in FORMATS[VALUE_TYPES[field]]:
                raise InputError("duplicate wire key or unsupported encoding")
            used.add(key)
    if db.execute("SELECT 1 FROM codecs WHERE id=?", (codec,)).fetchone():
        return {"status": "codec_immutable"}
    db.execute("INSERT INTO codecs VALUES (?,?,?)", (codec, pack(request), pack(reply)))
    return {"status": "codec_registered", "codec": codec}


def register_transform(db, uid, transform, origin, target, direction, cost, keeps, scopes):
    name(transform)
    source, destination = require(db, "codecs", origin), require(db, "codecs", target)
    if origin == target or direction not in ("request", "reply"):
        raise InputError("transform needs two codecs and a direction")
    keep = names(keeps)
    allowed_scopes = names(scopes)
    if set(keep) - (json.loads(source[direction]).keys() & json.loads(destination[direction]).keys()):
        raise InputError("retained field must exist in both codecs")
    if not keep or not allowed_scopes:
        raise InputError("transform needs a nonempty field set and scope set")
    integer(cost, 1, 100)
    if db.execute("SELECT 1 FROM transforms WHERE id=?", (transform,)).fetchone():
        return {"status": "transform_immutable"}
    db.execute("INSERT INTO transforms VALUES (?,?,?,?,?,?,?)",
               (transform, origin, target, direction, cost, pack(keep), pack(allowed_scopes)))
    return {"status": "transform_registered", "transform": transform}


def grant(db, uid, agreement, client, service, steward, scope, origins, need_reply, local_only,
          endpoint_approval, caller_approval, omit=None, curator=None, curator_approval=None):
    for value in (agreement, client, service, steward, scope, endpoint_approval, caller_approval):
        name(value)
    if type(local_only) is not bool:
        raise InputError("local_only must be boolean")
    permitted_origins = names(origins)
    required_reply = names(need_reply)
    allowed_omit = names([] if omit is None else omit)
    if not permitted_origins or not REQUIRED_REPLY <= set(required_reply) <= VALUE_TYPES.keys():
        raise InputError("agreement must accept origins and require receipt correlation fields")
    if set(allowed_omit) - (VALUE_TYPES.keys() - REQUIRED_REQUEST):
        raise InputError("an agreement cannot waive required request fields")
    for codec in permitted_origins:
        known = require(db, "codecs", codec)
        if not REQUIRED_REQUEST <= json.loads(known["request"]).keys() or not (
                set(required_reply) <= json.loads(known["reply"]).keys()):
            raise InputError("origin cannot carry agreement obligations")
    if client == steward or client != caller_approval or steward != endpoint_approval:
        return {"status": "agreement_denied"}
    if allowed_omit and (curator is None or name(curator) in (client, steward) or curator != curator_approval):
        return {"status": "projection_denied"}
    spec = {"origins": permitted_origins, "need_reply": required_reply,
            "local_only": local_only, "omit": allowed_omit, "curator": curator}
    if db.execute("SELECT 1 FROM agreements WHERE id=?", (agreement,)).fetchone():
        return {"status": "agreement_immutable"}
    db.execute("INSERT INTO agreements VALUES (?,?,?,?,?,?)",
               (agreement, client, steward, service, scope, pack(spec)))
    return {"status": "agreement_granted", "agreement": agreement, "omittable": allowed_omit}


def semantic_value(field, encoding, raw):
    if encoding == "text" and isinstance(raw, str) and 0 < len(raw) <= 160:
        return raw
    if encoding == "bool" and type(raw) is bool:
        return raw
    if encoding == "bit" and type(raw) is int and raw in (0, 1):
        return bool(raw)
    if encoding == "int" and type(raw) is int and 0 <= raw <= 10**9:
        return raw
    if encoding == "decimal" and isinstance(raw, str) and re.fullmatch(r"0|[1-9][0-9]{0,9}", raw):
        return integer(int(raw), 0, 10**9)
    raise InputError(f"{field}: invalid {encoding} representation")


def decode(schema, frame):
    if not isinstance(frame, dict):
        raise InputError("wire frame must be an object")
    reverse = {key: (field, encoding) for field, (key, encoding) in schema.items()}
    if set(frame) - reverse.keys():
        raise InputError("unknown wire field")
    return {reverse[key][0]: semantic_value(*reverse[key], value) for key, value in frame.items()}


def encode(schema, message):
    frame = {}
    for field, value in message.items():
        key, encoding = schema[field]
        frame[key] = str(value) if encoding == "decimal" else int(value) if encoding == "bit" else value
    return frame


def schemas(db):
    return {side: {r["id"]: json.loads(r[side]) for r in db.execute("SELECT * FROM codecs")}
            for side in ("request", "reply")}


def edges(db, scope):
    graph = {"request": {}, "reply": {}}
    for row in db.execute("SELECT * FROM transforms ORDER BY id"):
        if scope in json.loads(row["scopes"]):
            graph[row["direction"]].setdefault(row["origin"], []).append(row)
    return graph


def shortest(graph, origin, target, present, required, max_hops=6):
    """Minimum loss first, then cost and path length, with a stable edge-ID tie break."""
    if not required <= present:
        return None
    serial = count()
    pending = [(0, 0, 0, (), next(serial), origin, frozenset(present))]
    visited = set()
    while pending:
        loss, cost, hops, used, _, codec, fields = heappop(pending)
        if (codec, fields, hops) in visited:
            continue
        visited.add((codec, fields, hops))
        if codec == target:
            return {"edges": list(used), "fields": sorted(fields), "cost": cost, "loss": loss}
        if hops == max_hops:
            continue
        for link in graph.get(codec, ()):
            remaining = fields & set(json.loads(link["keeps"]))
            if required <= remaining:
                heappush(pending, (len(present) - len(remaining), cost + link["cost"], hops + 1,
                                   used + (link["id"],), next(serial), link["target"], remaining))
    return None


def negotiate(decoded, endpoint_wires, origin, scope, spec, wire_schemas, graph):
    retained = set(decoded) - set(spec["omit"])
    choices = []
    for target in endpoint_wires:
        outbound = shortest(graph["request"], origin, target, decoded.keys(), retained)
        # The reply starts with fields the caller can receive. A codec cannot promise absent fields.
        reply_fields = wire_schemas["reply"][target].keys() & wire_schemas["reply"][origin].keys()
        inbound = shortest(graph["reply"], target, origin, reply_fields, set(spec["need_reply"]))
        if outbound is None or inbound is None:
            continue
        message = {field: decoded[field] for field in outbound["fields"]}
        choice = {"origin": origin, "wire": target, "scope": scope, "request": outbound, "reply": inbound,
                  "outbound": encode(wire_schemas["request"][target], message),
                  "dropped": sorted(decoded.keys() - message.keys())}
        rank = (len(choice["dropped"]), outbound["cost"] + inbound["cost"],
                len(outbound["edges"]) + len(inbound["edges"]), target)
        choices.append((rank, choice))
    return min(choices, default=((), None), key=lambda item: item[0])[1]


def preview(db, uid, agreement, origin, frame, wires):
    policy, spec, decoded = prepare(db, agreement, origin, frame)
    checked_wires = names(wires)
    for target in checked_wires:
        require(db, "codecs", target)
    plan = negotiate(decoded, checked_wires, origin, policy["scope"], spec, schemas(db), edges(db, policy["scope"]))
    return {"status": "intersection" if plan else "empty_intersection", "route": plan}


def prepare(db, agreement, origin, frame):
    policy = require(db, "agreements", agreement)
    spec = json.loads(policy["spec"])
    if name(origin) not in spec["origins"]:
        raise InputError("origin is outside agreement")
    codec = require(db, "codecs", origin)
    decoded = decode(json.loads(codec["request"]), frame)
    if not REQUIRED_REQUEST <= decoded.keys():
        raise InputError("request lacks required semantic fields")
    return policy, spec, decoded


def travel(db, side, source, target, path, frame):
    """Execute the immutable edge program over actual wire representations."""
    current = source
    codecs = schemas(db)[side]
    for edge in path["edges"]:
        step = require(db, "transforms", edge)
        if (step["direction"], step["origin"]) != (side, current):
            raise InputError("pinned transform path is discontinuous")
        fields = set(json.loads(step["keeps"]))
        projected = {key: value for key, value in decode(codecs[current], frame).items() if key in fields}
        current = step["target"]
        frame = encode(codecs[current], projected)
    if current != target:
        raise InputError("pinned transform path ended at a different codec")
    return frame
