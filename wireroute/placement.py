import json

from . import wire
from .storage import InputError, get, integer, name, names, pack, require, stamp


def publish_endpoint(db, uid, endpoint, generation, service, zone, wires, scopes, capacity, enabled=True):
    for value in (endpoint, service, zone):
        name(value)
    integer(generation, 1)
    integer(capacity)
    active_wires, audience = names(wires), names(scopes)
    if type(enabled) is not bool or not active_wires or not audience:
        raise InputError("endpoint requires wire and scope sets plus boolean enabled")
    for codec in active_wires:
        require(db, "codecs", codec)
    prior = current(db, endpoint)
    if prior and prior["service"] != service:
        return {"status": "endpoint_identity_conflict"}
    expected = prior["generation"] + 1 if prior else 1
    if generation != expected:
        return {"status": "endpoint_version_conflict", "expected": expected}
    spec = {"wires": active_wires, "scopes": audience, "capacity": capacity, "enabled": enabled}
    db.execute("INSERT INTO endpoint_versions VALUES (?,?,?,?,?)", (endpoint, generation, service, zone, pack(spec)))
    db.execute("""INSERT INTO endpoints VALUES (?,?) ON CONFLICT(endpoint)
                  DO UPDATE SET generation=excluded.generation""", (endpoint, generation))
    db.execute("""INSERT OR IGNORE INTO dirty
                  SELECT b.id FROM bindings b JOIN reservations r ON r.ticket IN (b.active,b.shadow)
                  WHERE r.endpoint=?""", (endpoint,))
    return {"status": "endpoint_published", "endpoint": endpoint, "generation": generation,
            "occupied": occupied(db, endpoint)}


def current(db, endpoint):
    return get(db, "SELECT v.* FROM endpoints e JOIN endpoint_versions v USING(endpoint,generation) WHERE endpoint=?",
               endpoint)


def occupied(db, endpoint):
    return get(db, "SELECT COALESCE(SUM(units),0) FROM reservations WHERE endpoint=? AND status IN ('active','shadow')",
               endpoint)[0]


def eligible(db, agreement, origin, frame, zone, units, exclude=None):
    name(zone)
    integer(units, 1)
    policy, spec, decoded = wire.prepare(db, agreement, origin, frame)
    graph, schemas = wire.edges(db, policy["scope"]), wire.schemas(db)
    candidates, rejected = [], {}
    for endpoint in db.execute("""SELECT v.* FROM endpoints e JOIN endpoint_versions v USING(endpoint,generation)
                                  WHERE service=? ORDER BY endpoint""", (policy["service"],)):
        key, generation = endpoint["endpoint"], endpoint["generation"]
        settings = json.loads(endpoint["spec"])
        local = endpoint["zone"] == zone
        if (key, generation) == exclude:
            rejected[key] = "already_active"
            continue
        if not settings["enabled"]:
            rejected[key] = "disabled"
            continue
        if policy["scope"] not in settings["scopes"] or (spec["local_only"] and not local):
            rejected[key] = "outside_scope_or_locality"
            continue
        available = settings["capacity"] - occupied(db, key)
        if available < units:
            rejected[key] = "no_capacity"
            continue
        candidate = wire.negotiate(decoded, settings["wires"], origin, policy["scope"], spec, schemas, graph)
        if candidate is None:
            rejected[key] = "empty_intersection"
            continue
        actual = wire.travel(db, "request", origin, candidate["wire"], candidate["request"], frame)
        if actual != candidate["outbound"]:
            raise InputError("outbound frame diverged from negotiated obligations")
        order = (len(candidate["dropped"]), not local, candidate["request"]["cost"] + candidate["reply"]["cost"],
                 -(available - units), key)
        candidates.append((order, {"endpoint": key, "generation": generation, "zone": endpoint["zone"],
                                   "plan": candidate, "decoded": decoded}))
    return min(candidates, default=((), None), key=lambda item: item[0])[1], rejected


def check(db, uid, agreement, origin, frame, zone, units):
    candidate, rejected = eligible(db, agreement, origin, frame, zone, units)
    return {"status": "placement_available" if candidate else "placement_unavailable",
            "candidate": candidate, "rejected": rejected}


def reserve(db, uid, binding, units, candidate, state):
    ticket = uid
    commitment = {**candidate, "ticket": ticket, "challenge": stamp([binding, units, candidate, uid])}
    db.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?,?)",
               (ticket, binding, candidate["endpoint"], candidate["generation"], units, state, pack(commitment)))
    return commitment


def status(db, reservation):
    endpoint = current(db, reservation["endpoint"])
    if endpoint["generation"] != reservation["generation"]:
        return "generation_changed"
    if not json.loads(endpoint["spec"])["enabled"]:
        return "disabled"
    return "current"
