"""Offline JSON command line with insert, inspection and audit entry points."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .demo import scenario
from .service import HANDLERS, SCHEMA
from .store import Ledger, RuleError, audit, connect, projection, tables


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON field {key!r}')
        result[key] = value
    return result


def bad_constant(token):
    raise ValueError(f'invalid JSON constant {token!r}')


def load_payload(file):
    raw = sys.stdin.read() if file == '-' else Path(file).read_text(encoding='utf-8-sig')
    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=bad_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='workspace.sqlite', help='local SQLite file')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('demo', help='run the deterministic fixture on a fresh file')
    actions.add_parser('audit', help='compare fresh replay with all live tables and outcomes')
    actions.add_parser('operations', help='list supported command names')
    snapshot = actions.add_parser('snapshot', help='show a projection or list business tables')
    snapshot.add_argument('table', nargs='?')
    command = actions.add_parser('command', help='apply a JSON file, or use - for stdin')
    command.add_argument('file')
    args = parser.parse_args(argv)
    exit_status = 0
    try:
        if args.action == 'operations':
            result = {'operations': sorted(HANDLERS)}
        elif args.action == 'audit':
            result = audit(args.db, SCHEMA, HANDLERS)
            exit_status = 0 if result['verified'] else 1
        elif args.action == 'snapshot':
            with connect(args.db, readonly=True) as db:
                result = projection(db, args.table) if args.table else {'tables': tables(db)}
        else:
            with connect(args.db, SCHEMA) as db:
                ledger = Ledger(db, HANDLERS)
                if args.action == 'demo':
                    if db.execute('SELECT 1 FROM command_journal LIMIT 1').fetchone():
                        raise RuleError('demo_requires_empty_db', 'choose an unused demo database')
                    result = scenario(ledger)
                else:
                    result = ledger.apply(load_payload(args.file))
                    exit_status = 2 if result['status'] == 'rejected' else 0
    except (RuleError, ValueError, OSError, sqlite3.Error) as error:
        code = error.code if isinstance(error, RuleError) else 'command_error'
        result = {'status': 'rejected', 'code': code, 'detail': str(error)}
        exit_status = 2
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2))
    return exit_status


if __name__ == '__main__':
    sys.exit(main())
