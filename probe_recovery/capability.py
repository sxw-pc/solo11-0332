"""Dependency capability contracts, external seeds and grounded capability resolution.

A route may declare at most two dependency slots; every slot carries an ordered
substitution group of alternative suppliers. A supplier is either an external
seed (whose current serviceability comes from independent synthetic
verification records) or another joint route (whose capability must already be
established). Capability is solved as a least fixpoint: cycles are allowed as
long as every member is reachable from a real supplier, and a ring with no
grounding can never manufacture its first capability from its own tickets.
"""
import json

from .policy import move_clock, route_row
from .store import canonical, digest, enum, insert, integer, keys, many, require, text


SCHEMA = '''
CREATE TABLE dependency_contracts (
    route TEXT PRIMARY KEY REFERENCES routes(route),
    slot_count INTEGER NOT NULL,
    sealed_at INTEGER NOT NULL
);
CREATE TABLE dependency_suppliers (
    route TEXT NOT NULL REFERENCES dependency_contracts(route),
    slot INTEGER NOT NULL,
    position INTEGER NOT NULL,
    supplier_kind TEXT NOT NULL CHECK (supplier_kind IN ('seed', 'route')),
    supplier TEXT NOT NULL,
    PRIMARY KEY(route, slot, position)
);
CREATE TABLE seed_registry (
    seed TEXT PRIMARY KEY,
    registered_at INTEGER NOT NULL
);
CREATE TABLE seed_verifications (
    seed TEXT NOT NULL REFERENCES seed_registry(seed),
    observed_at INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('available', 'open')),
    PRIMARY KEY(seed, observed_at)
);
CREATE TABLE isolation_permits (
    permit_id TEXT PRIMARY KEY,
    members TEXT NOT NULL,
    authority TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'consumed', 'revoked'))
);
CREATE TABLE isolation_checks (
    permit_id TEXT NOT NULL REFERENCES isolation_permits(permit_id),
    route TEXT NOT NULL REFERENCES routes(route),
    call_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    at INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
    PRIMARY KEY(permit_id, call_id)
);
CREATE TABLE joint_slices (
    slice_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('joint', 'isolation')),
    sealed_at INTEGER NOT NULL,
    slice_digest TEXT NOT NULL,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE slice_supplies (
    slice_id TEXT NOT NULL REFERENCES joint_slices(slice_id),
    slot INTEGER NOT NULL,
    supplier_kind TEXT NOT NULL,
    supplier TEXT NOT NULL,
    basis TEXT NOT NULL,
    PRIMARY KEY(slice_id, slot)
);
CREATE TABLE joint_openings (
    slice_id TEXT PRIMARY KEY REFERENCES joint_slices(slice_id),
    route TEXT NOT NULL,
    incident_epoch INTEGER NOT NULL,
    new_epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    opening TEXT NOT NULL UNIQUE
);
CREATE TABLE route_capabilities (
    route TEXT PRIMARY KEY REFERENCES routes(route),
    slice_id TEXT NOT NULL REFERENCES joint_slices(slice_id),
    established_at INTEGER NOT NULL
);
CREATE TABLE active_supplies (
    route TEXT NOT NULL,
    slot INTEGER NOT NULL,
    supplier_kind TEXT NOT NULL,
    supplier TEXT NOT NULL,
    since INTEGER NOT NULL,
    PRIMARY KEY(route, slot)
);
CREATE TABLE supply_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    route TEXT NOT NULL,
    slot INTEGER NOT NULL,
    at INTEGER NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('adopted', 'substituted', 'lost')),
    supplier_kind TEXT,
    supplier TEXT,
    basis TEXT
);
CREATE INDEX supply_event_stream ON supply_events(route, at);
'''

ISOLATION_AUTHORITY = 'isolation-controller'
MAX_CONTRACTS = 4
MAX_SLOTS = 2
MAX_SUPPLIERS = 8
SUPPLIER_KINDS = ('seed', 'route')


def define_contract(db, args):
    keys(args, ('route', 'slots', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    contract_count = db.execute('SELECT count(*) FROM dependency_contracts').fetchone()[0]
    require(contract_count < MAX_CONTRACTS, 'contract_limit',
            f'at most {MAX_CONTRACTS} routes may carry dependency contracts')
    require(db.execute('SELECT 1 FROM dependency_contracts WHERE route=?',
                       (route['route'],)).fetchone() is None,
            'contract_reused', 'a route dependency contract is immutable once sealed')
    raw_slots = many(args['slots'], 'slots', minimum=1, maximum=MAX_SLOTS)
    seen_slots = set()
    parsed = []
    for entry in raw_slots:
        keys(entry, ('slot', 'suppliers'))
        slot = integer(entry['slot'], 'slot', 1, MAX_SLOTS)
        require(slot not in seen_slots, 'invalid_field', 'dependency slots must be unique')
        seen_slots.add(slot)
        suppliers = many(entry['suppliers'], 'suppliers', minimum=1, maximum=MAX_SUPPLIERS)
        positions = []
        for supplier in suppliers:
            keys(supplier, ('kind', 'ref'))
            kind = enum(supplier['kind'], 'kind', SUPPLIER_KINDS)
            ref = text(supplier['ref'], 'ref')
            if kind == 'seed':
                require(db.execute('SELECT 1 FROM seed_registry WHERE seed=?', (ref,)).fetchone() is not None,
                        'unknown_supplier', f'seed {ref} is not registered')
            else:
                require(db.execute('SELECT 1 FROM routes WHERE route=?', (ref,)).fetchone() is not None,
                        'unknown_supplier', f'route {ref} is not defined')
            positions.append((kind, ref))
        require(len({ref for _, ref in positions}) == len(positions), 'invalid_field',
                'duplicate supplier inside a substitution group')
        parsed.append((slot, positions))
    insert(db, 'dependency_contracts', route=route['route'], slot_count=len(parsed), sealed_at=at)
    for slot, positions in parsed:
        for position, (kind, ref) in enumerate(positions, 1):
            insert(db, 'dependency_suppliers', route=route['route'], slot=slot, position=position,
                   supplier_kind=kind, supplier=ref)
    return {'status': 'dependency_contract_defined', 'route': route['route'],
            'slots': [{'slot': slot, 'suppliers': [{'kind': kind, 'ref': ref} for kind, ref in positions]}
                      for slot, positions in sorted(parsed)]}


def register_seed(db, args):
    keys(args, ('seed', 'at'))
    seed = text(args['seed'], 'seed')
    at = integer(args['at'], 'at')
    require(db.execute('SELECT 1 FROM seed_registry WHERE seed=?', (seed,)).fetchone() is None,
            'seed_reused', 'external seed identity already registered')
    insert(db, 'seed_registry', seed=seed, registered_at=at)
    return {'status': 'seed_registered', 'seed': seed, 'at': at}


def verify_seed(db, args):
    keys(args, ('seed', 'at', 'outcome'))
    seed = text(args['seed'], 'seed')
    at = integer(args['at'], 'at')
    outcome = enum(args['outcome'], 'outcome', ('available', 'open'))
    require(db.execute('SELECT 1 FROM seed_registry WHERE seed=?', (seed,)).fetchone() is not None,
            'unknown_record', 'unknown external seed')
    require(db.execute('SELECT 1 FROM seed_verifications WHERE seed=? AND observed_at=?',
                       (seed, at)).fetchone() is None, 'verification_reused',
            'a seed already has a verification record at this time')
    insert(db, 'seed_verifications', seed=seed, observed_at=at, outcome=outcome)
    return {'status': 'seed_verified', 'seed': seed, 'at': at, 'outcome': outcome}


def available_seeds(db):
    latest = {}
    for row in db.execute('SELECT seed, outcome, observed_at FROM seed_verifications ORDER BY observed_at'):
        latest[row['seed']] = row['outcome']
    return {seed for seed, outcome in latest.items() if outcome == 'available'}


def load_contracts(db):
    contracts = {}
    for row in db.execute('SELECT route, slot_count FROM dependency_contracts'):
        contracts[row['route']] = {'slot_count': row['slot_count'], 'slots': {}}
    for row in db.execute('''SELECT route, slot, position, supplier_kind, supplier FROM dependency_suppliers
                             ORDER BY route, slot, position'''):
        contracts[row['route']]['slots'].setdefault(row['slot'], []).append(
            (row['supplier_kind'], row['supplier']))
    return contracts


def _basis(kind, ref, permit_id=None):
    if kind == 'seed':
        return f'seed:{ref}'
    if permit_id is not None:
        return f'isolation:{permit_id}:{ref}'
    return f'route:{ref}'


def resolve(db, *, group=None, permit_id=None):
    """Least fixpoint of currently serviceable capabilities.

    Returns (services, contracts, seeds). ``services[route]`` is the grounded
    supplier choice per slot; an isolated group may additionally start from
    bounded synthetic verification instead of an external seed.
    """
    group = set(group or ())
    seeds = available_seeds(db)
    contracts = load_contracts(db)
    modes = {row['route']: row['mode'] for row in db.execute('SELECT route, mode FROM routes')}
    established = {row['route'] for row in db.execute('SELECT route FROM route_capabilities')}
    services = {}
    for route, mode in modes.items():
        if mode == 'general' and (route not in contracts or route in established):
            services[route] = {}
    for member in sorted(group):
        services.setdefault(member, {})

    def usable(kind, ref):
        if kind == 'seed':
            return ref in seeds
        if ref in group:
            # The independently approved isolation window licenses the group
            # to supply itself once the bounded synthetic checks pass.
            return ref in services
        # An established member supplies capability only while it is still
        # actually serving; a re-opened incident withdraws that supply.
        return ref in services and modes.get(ref) == 'general'

    changed = True
    while changed:
        changed = False
        for route in sorted(contracts):
            # Group members enter with empty slots on synthetic evidence and
            # still have to prove their dependencies inside the fixpoint.
            if route not in group and services.get(route):
                continue
            picks = {}
            for slot in sorted(contracts[route]['slots']):
                choice = next(((kind, ref) for kind, ref in contracts[route]['slots'][slot]
                               if usable(kind, ref)), None)
                if choice is None:
                    picks = None
                    break
                picks[slot] = choice
            if picks is None:
                continue
            if services.get(route) != picks:
                services[route] = picks
                changed = True
    # Group members entered on synthetic evidence; their own slots still have
    # to be satisfiable inside the same isolated fixpoint.
    for member in sorted(group):
        for slot in sorted(contracts.get(member, {'slots': {}})['slots']):
            choice = next(((kind, ref) for kind, ref in contracts[member]['slots'][slot]
                           if usable(kind, ref)), None)
            require(choice is not None, 'ungrounded_dependency',
                    f'isolated member {member} slot {slot} has no usable supplier')
            services[member][slot] = choice
    return services, contracts, seeds


def grounded_supplies(db, route):
    """Frozen supplier choice for one route under current real capabilities."""
    services, contracts, _ = resolve(db)
    contract = contracts.get(route['route'])
    require(contract is not None, 'no_dependency_contract', 'route has no dependency capability contract')
    supplies = []
    missing = []
    for slot in sorted(contract['slots']):
        pick = services.get(route['route'], {}).get(slot)
        if pick is None:
            missing.append(slot)
            continue
        kind, ref = pick
        supplies.append({'slot': slot, 'supplier_kind': kind, 'supplier': ref,
                         'basis': _basis(kind, ref)})
    return supplies, missing


def _record_event(db, route, slot, at, event, kind, ref, basis):
    db.execute('''INSERT INTO supply_events (route, slot, at, event, supplier_kind, supplier, basis)
                  VALUES (?, ?, ?, ?, ?, ?, ?)''',
               (route, slot, at, event, kind, ref, basis))


def adjudicate(db, route, at):
    """Re-judge admission capability against the current dependency reality.

    Emits substitution/loss events only when an actually adopted supplier
    changes; historical admissions are never rewritten.
    """
    contracts = load_contracts(db)
    contract = contracts.get(route['route'])
    if contract is None:
        return {'verdict': 'admitted', 'slots': [], 'events': []}
    services, _, _ = resolve(db)
    active = {row['slot']: row for row in db.execute(
        'SELECT slot, supplier_kind, supplier FROM active_supplies WHERE route=?', (route['route'],))}
    events = []
    slots = []
    blocked = False
    for slot in sorted(contract['slots']):
        pick = services.get(route['route'], {}).get(slot)
        current = active.get(slot)
        if pick is None:
            blocked = True
            slots.append({'slot': slot, 'status': 'open', 'supplier': None})
            if current is not None:
                _record_event(db, route['route'], slot, at, 'lost',
                              current['supplier_kind'], current['supplier'], None)
                db.execute('DELETE FROM active_supplies WHERE route=? AND slot=?',
                           (route['route'], slot))
                events.append({'slot': slot, 'event': 'lost',
                               'supplier': {'kind': current['supplier_kind'], 'ref': current['supplier']}})
            continue
        kind, ref = pick
        basis = _basis(kind, ref)
        if current is None:
            event = 'adopted'
        elif current['supplier_kind'] != kind or current['supplier'] != ref:
            event = 'substituted'
        else:
            event = None
        if event is not None:
            db.execute('''INSERT INTO active_supplies (route, slot, supplier_kind, supplier, since)
                          VALUES (?, ?, ?, ?, ?)
                          ON CONFLICT(route, slot) DO UPDATE SET supplier_kind=excluded.supplier_kind,
                              supplier=excluded.supplier, since=excluded.since''',
                       (route['route'], slot, kind, ref, at))
            _record_event(db, route['route'], slot, at, event, kind, ref, basis)
            events.append({'slot': slot, 'event': event, 'supplier': {'kind': kind, 'ref': ref},
                           'basis': basis})
        slots.append({'slot': slot, 'status': 'served',
                      'supplier': {'kind': kind, 'ref': ref}, 'basis': basis})
    return {'verdict': 'blocked' if blocked else 'admitted', 'slots': slots, 'events': events}


def seal_slice(db, route, at, kind, slice_id, supplies, fingerprint_parts):
    """Freeze one dependency aspect: every supply in a slice shares it."""
    fingerprint = digest(fingerprint_parts)
    insert(db, 'joint_slices', slice_id=slice_id, route=route['route'], epoch=route['epoch'],
           kind=kind, sealed_at=at, slice_digest=fingerprint)
    for supply in supplies:
        insert(db, 'slice_supplies', slice_id=slice_id, slot=supply['slot'],
               supplier_kind=supply['supplier_kind'], supplier=supply['supplier'], basis=supply['basis'])
        db.execute('''INSERT INTO active_supplies (route, slot, supplier_kind, supplier, since)
                      VALUES (?, ?, ?, ?, ?)
                      ON CONFLICT(route, slot) DO UPDATE SET supplier_kind=excluded.supplier_kind,
                          supplier=excluded.supplier, since=excluded.since''',
                   (route['route'], supply['slot'], supply['supplier_kind'],
                    supply['supplier'], at))
        _record_event(db, route['route'], supply['slot'], at, 'adopted',
                      supply['supplier_kind'], supply['supplier'], supply['basis'])
    return fingerprint


def record_opening(db, route, at, slice_id, opening):
    """Persist the joint opening after the new epoch activation exists."""
    insert(db, 'joint_openings', slice_id=slice_id, route=route['route'],
           incident_epoch=route['epoch'], new_epoch=route['epoch'] + 1, at=at, opening=opening)
    db.execute('''INSERT INTO route_capabilities (route, slice_id, established_at) VALUES (?, ?, ?)
                  ON CONFLICT(route) DO UPDATE SET slice_id=excluded.slice_id,
                      established_at=excluded.established_at''',
               (route['route'], slice_id, at))


def isolation_members(permit):
    return json.loads(permit['members'])
