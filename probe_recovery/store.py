"""SQLite command transaction, canonical archival and independent replay."""
from contextlib import closing, contextmanager
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3


class RuleError(ValueError):
    """An invalid command with a stable machine-readable error code."""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def require(condition, code, detail):
    if not condition:
        raise RuleError(code, detail)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def text(value, label):
    require(isinstance(value, str) and 0 < len(value) <= 128 and value == value.strip(),
            'invalid_field', f'{label} must be nonempty text of at most 128 characters')
    return value


def integer(value, label, low=0, high=2**31 - 1):
    require(type(value) is int and low <= value <= high, 'invalid_field',
            f'{label} must be an integer in [{low}, {high}]')
    return value


def enum(value, label, choices):
    require(value in choices, 'invalid_field', f'{label} must be one of {list(choices)}')
    return value


def keys(obj, required, optional=()):
    require(isinstance(obj, dict), 'invalid_payload', 'expected a JSON object')
    missing = set(required) - obj.keys()
    unknown = obj.keys() - set(required) - set(optional)
    require(not missing and not unknown, 'invalid_payload',
            f'missing keys {sorted(missing)}, unknown keys {sorted(unknown)}')
    return obj


def many(value, label, *, minimum=1, maximum=2000):
    require(isinstance(value, list) and minimum <= len(value) <= maximum,
            'invalid_field', f'{label} requires {minimum} to {maximum} entries')
    return value


def find(db, sql, parameters, description):
    row = db.execute(sql, parameters).fetchone()
    require(row is not None, 'unknown_record', description)
    return row


def rows(db, sql, parameters=()):
    return [dict(row) for row in db.execute(sql, parameters)]


def insert(db, table, **values):
    # Call sites provide every identifier. All input values are bound parameters.
    columns = ', '.join(values)
    placeholders = ', '.join('?' for _ in values)
    db.execute(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})', tuple(values.values()))


JOURNAL = '''
CREATE TABLE IF NOT EXISTS command_journal (
    seq INTEGER PRIMARY KEY,
    command_id TEXT NOT NULL UNIQUE,
    raw TEXT NOT NULL,
    result TEXT NOT NULL,
    previous_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal_head (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    seq INTEGER NOT NULL,
    entry_hash TEXT NOT NULL
);
INSERT OR IGNORE INTO journal_head VALUES (1, 0, '');
'''


@contextmanager
def connect(path, schema=None, *, readonly=False):
    location = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
    with closing(sqlite3.connect(location, isolation_level=None, uri=readonly)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        if schema is not None:
            db.executescript(JOURNAL + schema)
        yield db


def entry_hash(previous, seq, raw, result):
    return digest([previous, seq, raw, result])


class Ledger:
    def __init__(self, db, handlers):
        self.db = db
        self.handlers = handlers

    def apply(self, payload):
        keys(payload, ('id', 'op', 'args'))
        command_id = text(payload['id'], 'id')
        operation = text(payload['op'], 'op')
        require(operation in self.handlers, 'unknown_operation', operation)
        require(isinstance(payload['args'], dict), 'invalid_payload', 'args must be an object')
        raw = canonical(payload)
        db = self.db
        db.execute('BEGIN IMMEDIATE')
        try:
            prior = db.execute('SELECT raw, result FROM command_journal WHERE command_id = ?',
                               (command_id,)).fetchone()
            if prior is not None:
                require(prior['raw'] == raw, 'command_conflict', 'command id already has a different input')
                answer = json.loads(prior['result'])
            else:
                db.execute('SAVEPOINT action')
                try:
                    answer = self.handlers[operation](db, payload['args'])
                except RuleError as error:
                    db.execute('ROLLBACK TO action')
                    answer = {'status': 'rejected', 'code': error.code, 'detail': error.detail}
                db.execute('RELEASE action')
                result = canonical(answer)
                tail = db.execute('SELECT seq, entry_hash FROM command_journal ORDER BY seq DESC LIMIT 1').fetchone()
                seq = tail['seq'] + 1 if tail else 1
                previous = tail['entry_hash'] if tail else ''
                checksum = entry_hash(previous, seq, raw, result)
                insert(db, 'command_journal', seq=seq, command_id=command_id, raw=raw,
                       result=result, previous_hash=previous, entry_hash=checksum)
                db.execute('UPDATE journal_head SET seq=?, entry_hash=? WHERE singleton=1', (seq, checksum))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        return answer


def tables(db):
    return tuple(row[0] for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT IN ('command_journal', 'journal_head') ORDER BY name"))


def projection(db, table):
    names = tables(db)
    require(table in names, 'unknown_table', f'{table} is not a business projection')
    return sorted(rows(db, f'SELECT * FROM "{table}"'), key=canonical)


def audit(path, schema, handlers):
    differences = []
    with connect(path, readonly=True) as live, connect(':memory:', schema) as rebuilt:
        live.execute('BEGIN')
        history = rows(live, 'SELECT * FROM command_journal ORDER BY seq')
        prior = ''
        ledger = Ledger(rebuilt, handlers)
        for expected, entry in enumerate(history, 1):
            seq = entry['seq']
            if seq != expected or entry['previous_hash'] != prior:
                differences.append({'kind': 'journal_gap', 'seq': seq, 'expected': expected})
            calculated = entry_hash(entry['previous_hash'], seq, entry['raw'], entry['result'])
            if not hmac.compare_digest(calculated, entry['entry_hash']):
                differences.append({'kind': 'journal_checksum', 'seq': seq})
            prior = entry['entry_hash']
            try:
                original = json.loads(entry['raw'])
                if canonical(original) != entry['raw'] or original['id'] != entry['command_id']:
                    differences.append({'kind': 'journal_identity', 'seq': seq})
                replayed = ledger.apply(original)
            except (RuleError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error) as error:
                differences.append({'kind': 'replay_error', 'seq': seq, 'detail': str(error)})
                continue
            if canonical(replayed) != entry['result']:
                differences.append({'kind': 'archived_result', 'seq': seq})
        head = live.execute('SELECT seq, entry_hash FROM journal_head WHERE singleton=1').fetchone()
        if head is None or tuple(head) != (len(history), prior):
            differences.append({'kind': 'journal_head', 'entries': len(history)})
        expected_tables = tables(rebuilt)
        actual_tables = tables(live)
        if actual_tables != expected_tables:
            differences.append({'kind': 'table_set', 'actual': actual_tables, 'expected': expected_tables})
        for table in sorted(set(expected_tables) & set(actual_tables)):
            actual = projection(live, table)
            expected = projection(rebuilt, table)
            if actual != expected:
                differences.append({'kind': 'projection', 'table': table,
                                    'expected_rows': len(expected), 'actual_rows': len(actual),
                                    'expected_digest': digest(expected), 'actual_digest': digest(actual)})
        integrity = live.execute('PRAGMA foreign_key_check').fetchall()
        if integrity:
            differences.append({'kind': 'foreign_keys', 'violations': len(integrity)})
    return {'verified': not differences, 'commands': len(history), 'differences': differences}
