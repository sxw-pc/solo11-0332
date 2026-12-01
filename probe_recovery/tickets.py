"""Persistent incident leases for recovery probes and bounded maintenance work.

Two time coordinates are kept apart on purpose.

* ``issued_at`` / ``observed_at`` are ingest times on the route monotonic clock:
  they say when the local ledger accepted a command, never when the probe ran.
* ``occ_domain`` / ``occ_reading`` are the trusted collector's attestation of the
  actual occurrence. A calibration cut bounds one integer offset per clock
  domain, so an attested reading becomes the true-time interval
  ``[reading + offset_low, reading + offset_high]``. Legacy precise commands
  carry no attestation and normalize to the built-in route domain with a zero
  offset, which keeps their old exact-time semantics.
"""
from .policy import config, move_clock, route_row
from .store import enum, find, insert, integer, keys, require, text
from .traffic import OUTCOMES


#: Implicit domain of the route monotonic clock. Its offset is fixed at zero and
#: it cannot be recalibrated: ingest time is trusted local time, not a sensor.
ROUTE_DOMAIN = 'route'
#: Independent role allowed to publish clock calibrations. It is a local trusted
#: attestation role and never contacts a real time server.
TRUSTED_CALIBRATOR = 'time-calibrator'
MAX_DOMAINS = 2
MAX_ATTESTED_TICKETS = 8
OFFSET_BOUNDS = (-3600, 3600)
INFERENCES = ('joint', 'conservative')


SCHEMA = '''
CREATE TABLE clock_calibrations (
    route TEXT NOT NULL REFERENCES routes(route),
    domain TEXT NOT NULL,
    version INTEGER NOT NULL,
    authority TEXT NOT NULL,
    offset_low INTEGER NOT NULL,
    offset_high INTEGER NOT NULL,
    calibrated_at INTEGER NOT NULL,
    PRIMARY KEY(route, domain, version)
);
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
    occ_domain TEXT NOT NULL,
    occ_reading INTEGER NOT NULL,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch),
    FOREIGN KEY(window) REFERENCES maintenance_windows(window)
);
CREATE TABLE probe_outcomes (
    ticket TEXT PRIMARY KEY REFERENCES probe_tickets(ticket),
    observed_at INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'timeout', 'error')),
    occ_domain TEXT NOT NULL,
    occ_reading INTEGER NOT NULL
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


def calibrate(db, args):
    """Publish a bounded integer offset for one external clock domain.

    Each later calibration must stay inside the previous bounds: trust only
    tightens, so ranges proven under an older cut can never silently grow.
    """
    keys(args, ('route', 'domain', 'authority', 'at', 'offset_low', 'offset_high'))
    route = route_row(db, args['route'])
    domain = text(args['domain'], 'domain')
    require(domain != ROUTE_DOMAIN, 'reserved_domain', 'the route clock domain is built in')
    require(text(args['authority'], 'authority') == TRUSTED_CALIBRATOR, 'authority_mismatch',
            'only the independent calibration role may bound a clock domain')
    at = move_clock(db, route, args['at'])
    low = integer(args['offset_low'], 'offset_low', *OFFSET_BOUNDS)
    high = integer(args['offset_high'], 'offset_high', *OFFSET_BOUNDS)
    require(low <= high, 'invalid_calibration', 'offset low bound cannot exceed high bound')
    prior = db.execute('''SELECT version, offset_low, offset_high FROM clock_calibrations
        WHERE route=? AND domain=? ORDER BY version DESC LIMIT 1''',
                       (route['route'], domain)).fetchone()
    if prior is None:
        known = db.execute('SELECT count(DISTINCT domain) FROM clock_calibrations WHERE route=?',
                           (route['route'],)).fetchone()[0]
        require(known < MAX_DOMAINS, 'domain_capacity',
                f'at most {MAX_DOMAINS} external clock domains may be calibrated per route')
        version = 1
    else:
        require(low >= prior['offset_low'] and high <= prior['offset_high'], 'calibration_tightening',
                'a new calibration must be contained in the previous offset bounds')
        version = prior['version'] + 1
    insert(db, 'clock_calibrations', route=route['route'], domain=domain, version=version,
           authority=args['authority'], offset_low=low, offset_high=high, calibrated_at=at)
    return {'status': 'clock_calibrated', 'route': route['route'], 'domain': domain, 'version': version,
            'offset_low': low, 'offset_high': high, 'at': at}


def current_cut(db, route, at):
    """Calibration cut visible at ingest time ``at``: latest bounds per domain."""
    cut = {ROUTE_DOMAIN: (0, 0)}
    rows = db.execute('''SELECT domain, offset_low, offset_high FROM clock_calibrations
        WHERE route=? AND calibrated_at<=? ORDER BY version''', (route['route'], at)).fetchall()
    for row in rows:
        cut[row['domain']] = (row['offset_low'], row['offset_high'])
    return cut


def attestation(args, at, cut):
    """Return ``(domain, reading, low, high)`` for an optional occurrence input.

    Legacy commands without ``occurrence`` are exact events on the route clock.
    """
    payload = args.get('occurrence')
    if payload is None:
        return ROUTE_DOMAIN, at, at, at
    keys(payload, ('domain', 'reading'))
    domain = text(payload['domain'], 'domain')
    reading = integer(payload['reading'], 'reading', 0, 2 ** 31 - 1)
    require(domain in cut, 'unknown_clock_domain', 'clock domain has no trusted calibration cut')
    low, high = cut[domain]
    return domain, reading, reading + low, reading + high


def attested_ticket_count(db, route):
    return db.execute('''SELECT count(*) FROM probe_tickets t WHERE t.route=? AND (
        t.occ_domain!=? OR EXISTS (SELECT 1 FROM probe_outcomes o
            WHERE o.ticket=t.ticket AND o.occ_domain!=?))''',
                      (route, ROUTE_DOMAIN, ROUTE_DOMAIN)).fetchone()[0]


def order_events(later, earlier, cut, inference):
    """Three-valued ordering of two attested events.

    ``later`` / ``earlier`` are ``(domain, reading)`` pairs and name the claimed
    direction. Under the joint contract two readings in one domain share the
    same unknown offset, so a strict reading gap survives every feasible bias.
    Across domains, and always under the conservative contract, certainty
    requires the whole intervals to be disjoint with the claimed direction.
    No feasible timing ever yields a wrong ``'after'`` / ``'before'``.
    """
    later_domain, later_reading = later
    earlier_domain, earlier_reading = earlier
    if inference == 'joint' and later_domain == earlier_domain:
        if later_reading > earlier_reading:
            return 'after'
        if later_reading < earlier_reading:
            return 'before'
        return 'unknown'
    later_low = later_reading + cut[later_domain][0]
    later_high = later_reading + cut[later_domain][1]
    earlier_low = earlier_reading + cut[earlier_domain][0]
    earlier_high = earlier_reading + cut[earlier_domain][1]
    if later_low > earlier_high:
        return 'after'
    if later_high < earlier_low:
        return 'before'
    return 'unknown'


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
    keys(args, ('route', 'ticket', 'operator', 'at'), ('window', 'occurrence'))
    route = route_row(db, args['route'])
    ticket = text(args['ticket'], 'ticket')
    operator = text(args['operator'], 'operator')
    at = move_clock(db, route, args['at'])
    require(route['mode'] == 'open', 'no_open_incident', 'only open circuits can issue probes')
    require(db.execute('SELECT 1 FROM probe_tickets WHERE ticket=?', (ticket,)).fetchone() is None,
            'ticket_reused', 'ticket identity already used')
    policy = config(db, route)
    require(at >= route['opened_at'] + policy['cooldown'], 'cooldown_active', 'incident still cooling down')
    cut = current_cut(db, route, at)
    domain, reading, low, high = attestation(args, at, cut)
    if domain != ROUTE_DOMAIN:
        require(attested_ticket_count(db, route['route']) < MAX_ATTESTED_TICKETS, 'attestation_capacity',
                f'at most {MAX_ATTESTED_TICKETS} tickets may carry attested occurrence time')
        require(low >= route['opened_at'], 'occurrence_outside_incident',
                'the whole attested occurrence range must belong to the open incident')
        require(high <= at, 'occurrence_after_ingest',
                'the whole attested occurrence range must be no later than the ingest time')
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
           operator=operator, issued_at=at, expires_at=deadline, kind=kind, window=window, state='pending',
           occ_domain=domain, occ_reading=reading)
    return {'status': f'{kind}_probe_issued', 'ticket': ticket, 'expires_at': deadline,
            'expired': expired, 'epoch': route['epoch'],
            'occurrence': {'domain': domain, 'reading': reading, 'low': low, 'high': high}}


def complete(db, args):
    keys(args, ('ticket', 'operator', 'at', 'outcome'), ('occurrence',))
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
    cut = current_cut(db, route, at)
    domain, reading, low, high = attestation(args, at, cut)
    if domain != ROUTE_DOMAIN:
        already_attested = ticket['occ_domain'] != ROUTE_DOMAIN
        if not already_attested:
            require(attested_ticket_count(db, route['route']) < MAX_ATTESTED_TICKETS, 'attestation_capacity',
                    f'at most {MAX_ATTESTED_TICKETS} tickets may carry attested occurrence time')
        incident = find(db, 'SELECT opened_at FROM incidents WHERE route=? AND epoch=?',
                        (route['route'], ticket['epoch']), 'ticket incident is missing')
        # Hard gates examine the WHOLE attested range: a single favorable
        # endpoint must never be enough to pass validity or incident scope.
        require(low >= incident['opened_at'], 'occurrence_outside_incident',
                'the whole attested occurrence range must belong to the original incident')
        if ticket['occ_domain'] == domain:
            # One shared offset: a later reading is after issuance for every
            # feasible bias, so the range already starts inside validity.
            require(reading >= ticket['occ_reading'], 'occurrence_before_issuance',
                    'the attested completion cannot precede the attested ticket issuance')
        else:
            # Independent clocks: the entire range must clear the issuance range.
            issue_high = ticket['occ_reading'] + cut[ticket['occ_domain']][1]
            require(low >= issue_high, 'occurrence_outside_validity',
                    'the whole attested occurrence range must start after ticket issuance')
        require(high < ticket['expires_at'], 'occurrence_outside_validity',
                'the whole attested occurrence range must finish before ticket expiry')
        require(high <= at, 'occurrence_after_ingest',
                'the whole attested occurrence range must be no later than the ingest time')
    db.execute("UPDATE probe_tickets SET state='completed' WHERE ticket=?", (ticket_id,))
    insert(db, 'probe_outcomes', ticket=ticket_id, observed_at=at, outcome=outcome,
           occ_domain=domain, occ_reading=reading)
    return {'status': 'probe_completed', 'ticket': ticket_id, 'kind': ticket['kind'], 'outcome': outcome,
            'ingested_at': at,
            'occurrence': {'domain': domain, 'reading': reading, 'low': low, 'high': high}}
