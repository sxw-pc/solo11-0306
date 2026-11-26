import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .journal import FAMILIES, apply, audit
from .storage import InputError, open_store, projection


def demo(db):
    directory = Path(__file__).parent.parent / "fixtures"
    outputs = []
    for path in sorted(directory.glob("*.json")):
        outputs.extend(apply(db, path.read_text(encoding="utf-8")))
    return outputs


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline routing for negotiated wire promises")
    parser.add_argument("--db", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for label, actions in FAMILIES.items():
        group = commands.add_parser(label)
        group.add_argument("action", choices=actions)
        group.add_argument("id")
        group.add_argument("args", help="JSON object")
    batch = commands.add_parser("apply")
    batch.add_argument("file")
    commands.add_parser("demo")
    commands.add_parser("audit")
    commands.add_parser("snapshot")
    args = parser.parse_args(argv)
    try:
        with closing(open_store(args.db)) as db:
            match args.command:
                case "demo":
                    result = demo(db)
                case "audit":
                    result = audit(db)
                case "snapshot":
                    result = projection(db)
                case "apply":
                    result = apply(db, Path(args.file).read_text(encoding="utf-8"))
                case _:
                    header = json.dumps({"id": args.id, "desk": args.command, "action": args.action})
                    result = apply(db, "[" + header[:-1] + ',"args":' + args.args + "}]")[0]
        print(json.dumps(result, sort_keys=True, ensure_ascii=False, indent=2))
        return 1 if args.command == "audit" and not result["verified"] else 0
    except (InputError, OSError, sqlite3.Error, json.JSONDecodeError) as error:
        parser.exit(2, f"wireroute: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
