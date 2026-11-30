"""Persistent incident leases for recovery probes and bounded maintenance work."""
from .policy import config, move_clock, route_row
from .store import enum, find, insert, keys, require, text
from .traffic import OUTCOMES


SCHEMA = '''
CREATE TABLE probe_tickets (
    ticket TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    operator TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('recovery', 'maintenance')),
    window TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'completed', 'expired', 'superseded', 'stopped')),
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch),
    FOREIGN KEY(window) REFERENCES maintenance_windows(window)
);
CREATE TABLE probe_outcomes (
    ticket TEXT PRIMARY KEY REFERENCES probe_tickets(ticket),
    observed_at INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'timeout', 'error'))
);
CREATE INDEX active_tickets ON probe_tickets(route, epoch, state, expires_at);
CREATE TABLE maintenance_windows (
    window TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    operator TEXT NOT NULL,
    starts_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    limit_count INTEGER NOT NULL,
    used_count INTEGER NOT NULL,
    revoked_at INTEGER,
    revoked_by TEXT,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE execution_leases (
    ticket TEXT PRIMARY KEY REFERENCES probe_tickets(ticket),
    route TEXT NOT NULL REFERENCES routes(route),
    epoch INTEGER NOT NULL,
    slot INTEGER NOT NULL CHECK (slot IN (1, 2)),
    window TEXT NOT NULL REFERENCES maintenance_windows(window),
    acquired_at INTEGER NOT NULL,
    released_at INTEGER,
    release_kind TEXT CHECK (release_kind IS NULL OR release_kind IN ('completed', 'backend_stopped')),
    CHECK ((released_at IS NULL) = (release_kind IS NULL))
);
CREATE UNIQUE INDEX active_execution_slots ON execution_leases(route, epoch, slot)
    WHERE released_at IS NULL;
CREATE TABLE backend_fences (
    receipt TEXT PRIMARY KEY,
    ticket TEXT NOT NULL REFERENCES probe_tickets(ticket),
    route TEXT NOT NULL REFERENCES routes(route),
    epoch INTEGER NOT NULL,
    fence TEXT NOT NULL,
    confirmed_at INTEGER NOT NULL,
    UNIQUE(ticket, fence)
);
'''

EXECUTION_SLOTS = 2
TRUSTED_BACKEND = 'trusted-backend'


def expire(db, route, at):
    expired = [row['ticket'] for row in db.execute('''SELECT ticket FROM probe_tickets
        WHERE route=? AND epoch=? AND state='pending' AND expires_at<=? ORDER BY ticket''',
        (route['route'], route['epoch'], at))]
    db.executemany("UPDATE probe_tickets SET state='expired' WHERE ticket=?", ((ticket,) for ticket in expired))
    return expired


def sweep(db, args):
    keys(args, ('route', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    return {'status': 'tickets_swept', 'expired': expire(db, route, at)}


def active_leases(db, route):
    return [row['slot'] for row in db.execute(
        '''SELECT slot FROM execution_leases WHERE route=? AND epoch=? AND released_at IS NULL
           ORDER BY slot''', (route['route'], route['epoch']))]


def free_slots(db, route, count):
    used = active_leases(db, route)
    return [slot for slot in range(1, EXECUTION_SLOTS + 1)
            if slot not in used][:count]


def recall(db, args):
    """Withdraw an unconsumed maintenance window; past tickets and usage are archival."""
    keys(args, ('window', 'authority', 'at'))
    window = text(args['window'], 'window')
    permit = find(db, 'SELECT * FROM maintenance_windows WHERE window=?', (window,),
                  'unknown maintenance window')
    route = route_row(db, permit['route'])
    at = move_clock(db, route, args['at'])
    require(text(args['authority'], 'authority') == 'maintenance-controller', 'authority_mismatch',
            'only maintenance-controller may recall a maintenance window')
    require(permit['revoked_at'] is None, 'window_recalled', 'maintenance window is already recalled')
    require(at < permit['expires_at'], 'maintenance_expired', 'maintenance window already closed')
    db.execute('UPDATE maintenance_windows SET revoked_at=?, revoked_by=? WHERE window=?',
               (at, 'maintenance-controller', window))
    pending = [row['ticket'] for row in db.execute(
        '''SELECT ticket FROM probe_tickets WHERE window=? AND state='pending' ORDER BY ticket''',
        (window,))]
    return {'status': 'maintenance_recalled', 'window': window,
            'pending_tickets': pending, 'used_count': permit['used_count']}


def fence(db, args):
    """The trusted backend records that out-of-band work for a ticket has been fenced."""
    keys(args, ('ticket', 'fence', 'receipt', 'authority', 'at'))
    ticket_id = text(args['ticket'], 'ticket')
    token = text(args['fence'], 'fence')
    receipt = text(args['receipt'], 'receipt')
    ticket = find(db, 'SELECT * FROM probe_tickets WHERE ticket=?', (ticket_id,), 'unknown probe ticket')
    route = route_row(db, ticket['route'])
    at = move_clock(db, route, args['at'])
    require(text(args['authority'], 'authority') == TRUSTED_BACKEND, 'authority_mismatch',
            'only the trusted backend can record a fence receipt')
    require(ticket['kind'] == 'maintenance', 'fence_scope', 'only maintenance work binds an execution slot')
    require(ticket['state'] in ('pending', 'expired'), 'fence_state',
            'ticket is no longer outstanding at the backend')
    require(db.execute('SELECT 1 FROM backend_fences WHERE receipt=?', (receipt,)).fetchone() is None,
            'receipt_reused', 'backend fence receipt identity already recorded')
    insert(db, 'backend_fences', receipt=receipt, ticket=ticket_id, route=route['route'],
           epoch=ticket['epoch'], fence=token, confirmed_at=at)
    return {'status': 'backend_fence_recorded', 'ticket': ticket_id, 'fence': token,
            'confirmed_at': at}


def stop(db, args):
    """Accept a recorded backend fence, ending work only with independent proof."""
    keys(args, ('ticket', 'fence', 'at'))
    ticket_id = text(args['ticket'], 'ticket')
    token = text(args['fence'], 'fence')
    ticket = find(db, 'SELECT * FROM probe_tickets WHERE ticket=?', (ticket_id,), 'unknown probe ticket')
    route = route_row(db, ticket['route'])
    at = move_clock(db, route, args['at'])
    receipt = find(db, 'SELECT * FROM backend_fences WHERE ticket=? AND fence=?', (ticket_id, token),
                   'fence is not a trusted backend proof for this ticket')
    require(route['mode'] == 'open' and route['epoch'] == ticket['epoch'], 'stale_stop',
            'stop receipt belongs to a retired incident and releases nothing')
    require(receipt['route'] == route['route'] and receipt['epoch'] == ticket['epoch'], 'fence_scope',
            'fence receipt binds another incident')
    if ticket['state'] == 'stopped':
        return {'status': 'stop_already_applied', 'ticket': ticket_id, 'slot_released': None}
    if ticket['state'] not in ('pending', 'expired'):
        return {'status': 'stale_stop', 'ticket': ticket_id, 'slot_released': None}
    require(at >= receipt['confirmed_at'], 'negative_elapsed', 'stop precedes its backend receipt')
    db.execute("UPDATE probe_tickets SET state='stopped' WHERE ticket=?", (ticket_id,))
    lease = db.execute('SELECT slot FROM execution_leases WHERE ticket=? AND released_at IS NULL',
                       (ticket_id,)).fetchone()
    slot = None
    if lease is not None:
        slot = lease['slot']
        db.execute('''UPDATE execution_leases SET released_at=?, release_kind='backend_stopped'
                   WHERE ticket=? AND released_at IS NULL''', (at, ticket_id))
    return {'status': 'probe_backend_stopped', 'ticket': ticket_id,
            'slot_released': slot, 'fence': token}


def issue(db, args):
    keys(args, ('route', 'ticket', 'operator', 'at'), ('window',))
    route = route_row(db, args['route'])
    ticket = text(args['ticket'], 'ticket')
    operator = text(args['operator'], 'operator')
    at = move_clock(db, route, args['at'])
    require(route['mode'] == 'open', 'no_open_incident', 'only open circuits can issue probes')
    require(db.execute('SELECT 1 FROM probe_tickets WHERE ticket=?', (ticket,)).fetchone() is None,
            'ticket_reused', 'ticket identity already used')
    policy = config(db, route)
    require(at >= route['opened_at'] + policy['cooldown'], 'cooldown_active', 'incident still cooling down')
    expired = expire(db, route, at)
    window = None
    deadline = at + policy['ticket_ttl']
    slots = []
    if 'window' in args:
        window = text(args['window'], 'window')
        permit = find(db, 'SELECT * FROM maintenance_windows WHERE window=?', (window,), 'unknown maintenance window')
        require((permit['route'], permit['epoch'], permit['operator']) ==
                (route['route'], route['epoch'], operator), 'maintenance_scope', 'window binds route, epoch and operator')
        require(permit['revoked_at'] is None, 'window_recalled', 'maintenance window has been recalled')
        require(permit['starts_at'] <= at < permit['expires_at'], 'maintenance_expired', 'maintenance window is closed')
        require(permit['used_count'] < permit['limit_count'], 'maintenance_exhausted', 'maintenance ticket cap reached')
        slots = free_slots(db, route, 1)
        require(slots, 'execution_capacity', 'no physical execution slot is free')
        db.execute('UPDATE maintenance_windows SET used_count=used_count+1 WHERE window=?', (window,))
        deadline = min(deadline, permit['expires_at'])
    else:
        active = db.execute('''SELECT count(*) FROM probe_tickets
            WHERE route=? AND epoch=? AND state='pending' AND kind='recovery' ''',
            (route['route'], route['epoch'])).fetchone()[0]
        require(active < policy['concurrent_probes'], 'probe_capacity', 'no recovery probe slot is free')
    kind = 'maintenance' if window else 'recovery'
    insert(db, 'probe_tickets', ticket=ticket, route=route['route'], epoch=route['epoch'],
           operator=operator, issued_at=at, expires_at=deadline, kind=kind, window=window, state='pending')
    for slot in slots:
        insert(db, 'execution_leases', ticket=ticket, route=route['route'], epoch=route['epoch'],
               slot=slot, window=window, acquired_at=at, released_at=None, release_kind=None)
    return {'status': f'{kind}_probe_issued', 'ticket': ticket, 'expires_at': deadline,
            'expired': expired, 'epoch': route['epoch'], 'slots': slots}


def complete(db, args):
    keys(args, ('ticket', 'operator', 'at', 'outcome'))
    ticket_id = text(args['ticket'], 'ticket')
    operator = text(args['operator'], 'operator')
    outcome = enum(args['outcome'], 'outcome', OUTCOMES)
    ticket = find(db, 'SELECT * FROM probe_tickets WHERE ticket=?', (ticket_id,), 'unknown probe ticket')
    route = route_row(db, ticket['route'])
    at = move_clock(db, route, args['at'])
    require(ticket['operator'] == operator, 'operator_mismatch', 'probe ticket belongs to another operator')
    require(ticket['state'] != 'completed', 'probe_already_completed', 'completion is immutable')
    if ticket['state'] == 'superseded' or route['mode'] != 'open' or route['epoch'] != ticket['epoch']:
        return {'status': 'probe_superseded', 'ticket': ticket_id}
    if ticket['state'] == 'stopped':
        return {'status': 'probe_backend_stopped', 'ticket': ticket_id}
    if at >= ticket['expires_at'] or ticket['state'] == 'expired':
        db.execute("UPDATE probe_tickets SET state='expired' WHERE ticket=?", (ticket_id,))
        return {'status': 'probe_expired', 'ticket': ticket_id}
    db.execute("UPDATE probe_tickets SET state='completed' WHERE ticket=?", (ticket_id,))
    db.execute('''UPDATE execution_leases SET released_at=?, release_kind='completed'
               WHERE ticket=? AND released_at IS NULL''', (at, ticket_id))
    insert(db, 'probe_outcomes', ticket=ticket_id, observed_at=at, outcome=outcome)
    return {'status': 'probe_completed', 'ticket': ticket_id, 'kind': ticket['kind'], 'outcome': outcome}
