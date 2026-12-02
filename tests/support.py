import json
import tempfile
from contextlib import closing
from pathlib import Path

from wireroute.journal import apply
from wireroute.storage import open_store


FIXTURES = Path(__file__).parent.parent / "fixtures"
FRAME = {"job": "coast", "layer": "winter", "rev": 7, "watermark": True}
REPLY = {"j": "coast", "r": "7", "s": "plate-receipt", "t": 1}


def event(uid, desk, action, **args):
    return {"id": uid, "desk": desk, "action": action, "args": args}


def single(db, uid, desk, action, **args):
    return apply(db, json.dumps([event(uid, desk, action, **args)]))[0]


class Desk:
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "wire.sqlite"
        self.assertFalse(self.path.exists())
        self.db = open_store(self.path)
        self.addCleanup(lambda: self.db.close())
        self.fixture("01-contracts.json")

    def fixture(self, name):
        return apply(self.db, (FIXTURES / name).read_text(encoding="utf-8"))

    def do(self, uid, desk, action, **args):
        return single(self.db, uid, desk, action, **args)

    def reopen(self):
        self.db.close()
        self.db = open_store(self.path)

    def endpoint(self, uid="relay", endpoint="east-relay", **settings):
        args = {"generation": 1, "service": "render", "zone": "east", "wires": ["relay2"],
                "scopes": ["museum"], "capacity": 1}
        return self.do(uid, "placement", "endpoint", endpoint=endpoint, **(args | settings))

    def grant(self, uid, agreement, **overrides):
        args = {"client": "reader", "service": "render", "steward": "steward", "scope": "museum",
                "origins": ["folio1"], "need_reply": ["job", "receipt", "revision"], "local_only": False,
                "endpoint_approval": "steward", "caller_approval": "reader"}
        return self.do(uid, "wire", "grant", agreement=agreement, **(args | overrides))

    def preview(self, uid, agreement="strict", wires=None, **kwargs):
        return self.do(uid, "wire", "preview", agreement=agreement, wires=wires or ["press3"],
                       **({"origin": "folio1", "frame": FRAME} | kwargs))

    def bind(self, uid="bound", binding="coast", agreement="strict", **kwargs):
        return self.do(uid, "resolver", "bind", binding=binding, agreement=agreement,
                       **({"origin": "folio1", "frame": FRAME, "zone": "east", "units": 1} | kwargs))

    def offer(self, uid="offer", binding="coast", expected_active="bound"):
        return self.do(uid, "resolver", "offer", binding=binding, expected_active=expected_active)

    def promote(self, uid, offer, frame=REPLY, **kwargs):
        args = {"binding": "coast", "expected_active": "bound", "shadow": offer["route"]["ticket"],
                "challenge": offer["route"]["challenge"], "frame": frame}
        return self.do(uid, "resolver", "promote", **(args | kwargs))

    def delta(self, uid, after=0, binding="coast"):
        return self.do(uid, "resolver", "delta", binding=binding, after=after)

    def handover(self, uid, reader, **kwargs):
        return self.do(uid, "resolver", "handover", binding=kwargs.pop("binding", "coast"),
                       reader=reader, **kwargs)

    def ack(self, uid, reader, **kwargs):
        return self.do(uid, "resolver", "ack", binding=kwargs.pop("binding", "coast"),
                       reader=reader, **kwargs)

    def evict(self, uid, through, binding="coast"):
        return self.do(uid, "resolver", "evict", binding=binding, through=through)

    def snapshot(self, uid, reader, cut, approvals=None, binding="coast"):
        return self.handover(uid, reader, mode="snapshot", cut=cut,
                             approvals=approvals if approvals is not None else [reader, "duty"],
                             binding=binding)

    def frames(self, uid, reader, after, cut, approvals=None, binding="coast"):
        return self.handover(uid, reader, mode="frames", after=after, cut=cut,
                             approvals=approvals if approvals is not None else [reader], binding=binding)

    def reader_delta(self, uid, reader, binding="coast", **kwargs):
        return self.do(uid, "resolver", "delta", binding=binding, reader=reader, **kwargs)

    def revisions(self, binding="coast"):
        with closing(open_store(self.path)) as reader:
            return [row[0] for row in reader.execute(
                "SELECT revision FROM view_changes WHERE binding=? ORDER BY revision", (binding,))]

    def two_tickets(self):
        self.bind()
        self.endpoint()
        return self.offer()

    def occupancy(self, endpoint):
        with closing(open_store(self.path)) as reader:
            return reader.execute("SELECT COALESCE(SUM(units),0) FROM reservations "
                                  "WHERE endpoint=? AND status IN ('active','shadow')", (endpoint,)).fetchone()[0]
