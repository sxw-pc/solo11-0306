import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager


class InputError(ValueError):
    """Input is malformed or refers to an undefined entity."""


IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")


def name(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise InputError(f"invalid identifier {value!r}")
    return value


def integer(value, low=0, high=10000):
    if type(value) is not int or not low <= value <= high:
        raise InputError(f"expected integer between {low} and {high}")
    return value


def names(values):
    if not isinstance(values, list) or len(values) > 20:
        raise InputError("expected at most 20 identifiers")
    normalized = sorted(name(value) for value in values)
    if len(set(normalized)) != len(normalized):
        raise InputError("duplicate identifier")
    return normalized


def pack(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def stamp(value):
    return hashlib.sha256(pack(value).encode()).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (sequence INTEGER PRIMARY KEY, raw TEXT NOT NULL, outputs TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, input TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS codecs (id TEXT PRIMARY KEY, request TEXT NOT NULL, reply TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transforms (
    id TEXT PRIMARY KEY, origin TEXT NOT NULL REFERENCES codecs(id),
    target TEXT NOT NULL REFERENCES codecs(id), direction TEXT NOT NULL,
    cost INTEGER NOT NULL, keeps TEXT NOT NULL, scopes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agreements (
    id TEXT PRIMARY KEY, client TEXT NOT NULL, steward TEXT NOT NULL, service TEXT NOT NULL,
    scope TEXT NOT NULL, spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS endpoint_versions (
    endpoint TEXT NOT NULL, generation INTEGER NOT NULL, service TEXT NOT NULL,
    zone TEXT NOT NULL, spec TEXT NOT NULL, PRIMARY KEY(endpoint,generation)
);
CREATE TABLE IF NOT EXISTS endpoints (
    endpoint TEXT PRIMARY KEY, generation INTEGER NOT NULL,
    FOREIGN KEY(endpoint,generation) REFERENCES endpoint_versions(endpoint,generation)
);
CREATE TABLE IF NOT EXISTS reservations (
    ticket TEXT PRIMARY KEY, binding TEXT NOT NULL, endpoint TEXT NOT NULL, generation INTEGER NOT NULL,
    units INTEGER NOT NULL CHECK(units>0), status TEXT NOT NULL, route TEXT NOT NULL,
    FOREIGN KEY(endpoint,generation) REFERENCES endpoint_versions(endpoint,generation)
);
CREATE INDEX IF NOT EXISTS occupancy ON reservations(endpoint,status);
CREATE TABLE IF NOT EXISTS bindings (
    id TEXT PRIMARY KEY, agreement TEXT NOT NULL REFERENCES agreements(id), zone TEXT NOT NULL,
    original TEXT NOT NULL, units INTEGER NOT NULL, active TEXT REFERENCES reservations(ticket),
    shadow TEXT REFERENCES reservations(ticket), released INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS confirmations (
    ticket TEXT PRIMARY KEY REFERENCES reservations(ticket), raw TEXT NOT NULL, reply TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS views (
    binding TEXT PRIMARY KEY REFERENCES bindings(id), revision INTEGER NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS view_changes (
    binding TEXT NOT NULL REFERENCES bindings(id), revision INTEGER NOT NULL,
    before TEXT, after TEXT NOT NULL, PRIMARY KEY(binding,revision)
);
CREATE TABLE IF NOT EXISTS dirty (binding TEXT PRIMARY KEY REFERENCES bindings(id));
CREATE TABLE IF NOT EXISTS frame_files (
    file_id TEXT PRIMARY KEY,
    draft TEXT,
    raw TEXT NOT NULL,
    hash TEXT NOT NULL,
    status TEXT NOT NULL,
    candidates TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS frame_evidence (
    evidence_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL REFERENCES frame_files(file_id),
    hash TEXT NOT NULL,
    codec TEXT NOT NULL REFERENCES codecs(id),
    role TEXT NOT NULL,
    approver TEXT NOT NULL,
    approval TEXT NOT NULL,
    authority INTEGER NOT NULL CHECK(authority IN (0,1)),
    created_event TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS frame_requests (
    request_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL REFERENCES frame_files(file_id),
    hash TEXT NOT NULL,
    lane TEXT NOT NULL CHECK(lane IN ('original','derived')),
    origin TEXT NOT NULL REFERENCES codecs(id),
    frame TEXT NOT NULL,
    message TEXT NOT NULL,
    business_key TEXT NOT NULL,
    derived_from TEXT REFERENCES frame_requests(request_id),
    evidence TEXT NOT NULL,
    status TEXT NOT NULL,
    created_event TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS frame_requests_file_lane ON frame_requests(file_id,lane);
CREATE INDEX IF NOT EXISTS frame_evidence_file ON frame_evidence(file_id);
"""


def open_store(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=12)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1):
        db.close()
        raise InputError(f"database schema {version} is not supported")
    if version == 0:
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=1; COMMIT;")
    else:
        # Later tables are all CREATE ... IF NOT EXISTS, so an existing store picks
        # up the offline-intake tables without touching its recorded data.
        db.executescript(SCHEMA)
    return db


@contextmanager
def unit(db, write=True):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def get(db, sql, *parameters):
    return db.execute(sql, parameters).fetchone()


def require(db, table, key, field="id"):
    found = get(db, f"SELECT * FROM {table} WHERE {field}=?", name(key))
    if found is None:
        raise InputError(f"{table}: unknown {key}")
    return found


def projection(db):
    tables = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name!='batches'")
    return {table: sorted([dict(row) for row in db.execute(f'SELECT * FROM "{table}"')], key=pack)
            for (table,) in tables}
