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
    state TEXT NOT NULL CHECK (state IN ('pending', 'completed', 'expired', 'superseded')),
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
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
'''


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
    if 'window' in args:
        window = text(args['window'], 'window')
        permit = find(db, 'SELECT * FROM maintenance_windows WHERE window=?', (window,), 'unknown maintenance window')
        require((permit['route'], permit['epoch'], permit['operator']) ==
                (route['route'], route['epoch'], operator), 'maintenance_scope', 'window binds route, epoch and operator')
        require(permit['starts_at'] <= at < permit['expires_at'], 'maintenance_expired', 'maintenance window is closed')
        require(permit['used_count'] < permit['limit_count'], 'maintenance_exhausted', 'maintenance ticket cap reached')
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
    return {'status': f'{kind}_probe_issued', 'ticket': ticket, 'expires_at': deadline,
            'expired': expired, 'epoch': route['epoch']}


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
    if at >= ticket['expires_at'] or ticket['state'] == 'expired':
        db.execute("UPDATE probe_tickets SET state='expired' WHERE ticket=?", (ticket_id,))
        return {'status': 'probe_expired', 'ticket': ticket_id}
    db.execute("UPDATE probe_tickets SET state='completed' WHERE ticket=?", (ticket_id,))
    insert(db, 'probe_outcomes', ticket=ticket_id, observed_at=at, outcome=outcome)
    return {'status': 'probe_completed', 'ticket': ticket_id, 'kind': ticket['kind'], 'outcome': outcome}
