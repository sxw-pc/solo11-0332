"""Versioned breaker configuration and monotonic route clocks."""
from .store import canonical, find, insert, integer, keys, require, text


SCHEMA = '''
CREATE TABLE routes (
    route TEXT PRIMARY KEY,
    active_policy INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    clock INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('general', 'open')),
    opened_at INTEGER
);
CREATE TABLE policy_versions (
    route TEXT NOT NULL REFERENCES routes(route),
    version INTEGER NOT NULL,
    config TEXT NOT NULL,
    PRIMARY KEY(route, version)
);
CREATE TABLE activations (
    route TEXT NOT NULL REFERENCES routes(route),
    epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY(route, epoch),
    FOREIGN KEY(route, version) REFERENCES policy_versions(route, version)
);
'''

RANGES = {
    'window': (2, 86400),
    'min_samples': (2, 10000),
    'bad_percent': (1, 100),
    'cooldown': (1, 3600),
    'ticket_ttl': (1, 3600),
    'concurrent_probes': (1, 128),
    'maintenance_votes': (1, 128),
    'recovery_votes': (2, 128),
    'evidence_ttl': (1, 86400),
    'maintenance_ttl': (1, 3600),
    'maintenance_limit': (1, 128),
}

DEFAULT = {
    'window': 10, 'min_samples': 3, 'bad_percent': 60, 'cooldown': 3,
    'ticket_ttl': 3, 'concurrent_probes': 2, 'maintenance_votes': 1,
    'recovery_votes': 2, 'evidence_ttl': 12, 'maintenance_ttl': 5,
    'maintenance_limit': 2,
}


def route_row(db, route):
    text(route, 'route')
    return find(db, 'SELECT * FROM routes WHERE route=?', (route,), f'unknown route {route}')


def config(db, route):
    import json

    record = find(db, 'SELECT config FROM policy_versions WHERE route=? AND version=?',
                  (route['route'], route['active_policy']), 'active policy is missing')
    return json.loads(record['config'])


def move_clock(db, route, at):
    at = integer(at, 'at')
    require(at >= route['clock'], 'clock_reversal', 'route clock cannot move backward')
    db.execute('UPDATE routes SET clock=? WHERE route=?', (at, route['route']))
    return at


def define(db, args):
    keys(args, ('route', 'version', 'config'))
    route = text(args['route'], 'route')
    version = integer(args['version'], 'version', 1)
    incoming = keys(args['config'], RANGES)
    policy = {name: integer(incoming[name], name, *bounds) for name, bounds in RANGES.items()}
    require(policy['maintenance_votes'] < policy['recovery_votes'], 'weak_recovery',
            'reopening must require more probe successes than maintenance')
    require(policy['evidence_ttl'] >= policy['ticket_ttl'], 'short_evidence',
            'evidence lifetime must cover the ticket lifetime')
    head = db.execute('SELECT max(version) FROM policy_versions WHERE route=?', (route,)).fetchone()[0]
    require(version == (head or 0) + 1, 'policy_gap', 'policy versions must advance by one')
    if head is None:
        insert(db, 'routes', route=route, active_policy=version, epoch=1,
               clock=0, mode='general', opened_at=None)
    insert(db, 'policy_versions', route=route, version=version, config=canonical(policy))
    if head is None:
        insert(db, 'activations', route=route, version=version, epoch=1, at=0, reason='initial')
    return {'status': 'policy_registered', 'route': route, 'version': version, 'active': head is None}


def activate(db, args):
    keys(args, ('route', 'version', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    version = integer(args['version'], 'version', 1)
    require(route['mode'] == 'general', 'circuit_open', 'resolve the incident before activating a policy')
    require(version == route['active_policy'] + 1, 'policy_skip', 'activate the next policy in order')
    find(db, 'SELECT 1 FROM policy_versions WHERE route=? AND version=?',
         (route['route'], version), 'policy version is missing')
    epoch = route['epoch'] + 1
    db.execute('UPDATE routes SET active_policy=?, epoch=? WHERE route=?', (version, epoch, route['route']))
    insert(db, 'activations', route=route['route'], epoch=epoch, version=version,
           at=at, reason='policy_change')
    return {'status': 'policy_activated', 'version': version, 'epoch': epoch}
