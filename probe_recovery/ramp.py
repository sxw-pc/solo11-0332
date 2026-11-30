"""Bounded ramp commitments staged between a general reopening and unrestricted traffic.

A commitment is issued by the independent release authority while an incident is
open, binds that incident to the new traffic generation created by the reopening
decision, and carries at most three ramp stages. Every stage owns an independently
issued cumulative request quota and an in-flight cap; consumed quota is never
refunded when a request completes. Stage health only counts ordinary requests that
were really admitted into that stage together with their complete outcomes.
"""
from .policy import move_clock, route_row
from .store import enum, find, insert, integer, keys, many, require, rows, text


SCHEMA = '''
CREATE TABLE ramp_commitments (
    commitment_id TEXT PRIMARY KEY,
    route TEXT NOT NULL REFERENCES routes(route),
    incident_epoch INTEGER NOT NULL,
    traffic_epoch INTEGER,
    opening TEXT,
    authority TEXT NOT NULL,
    operator TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('full_batch', 'loss_budget')),
    loss_budget INTEGER NOT NULL,
    stage_count INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('planned', 'active', 'completed', 'failed')),
    finished_at INTEGER,
    fail_reason TEXT
);
CREATE TABLE ramp_stages (
    commitment_id TEXT NOT NULL REFERENCES ramp_commitments(commitment_id),
    stage INTEGER NOT NULL,
    quota INTEGER NOT NULL,
    inflight_cap INTEGER NOT NULL,
    ttl INTEGER NOT NULL,
    activated_at INTEGER,
    deadline INTEGER,
    state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'settled', 'passed', 'failed')),
    admitted INTEGER NOT NULL,
    succeeded INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    reserved INTEGER NOT NULL,
    PRIMARY KEY(commitment_id, stage)
);
CREATE TABLE ramp_admissions (
    route TEXT NOT NULL,
    request TEXT NOT NULL,
    commitment_id TEXT NOT NULL,
    stage INTEGER NOT NULL,
    PRIMARY KEY(route, request),
    FOREIGN KEY(route, request) REFERENCES traffic_admissions(route, request),
    FOREIGN KEY(commitment_id, stage) REFERENCES ramp_stages(commitment_id, stage)
);
'''

RAMP_AUTHORITY = 'release-controller'
MODES = ('full_batch', 'loss_budget')
MAX_STAGES = 3


def _commitment(db, commitment_id):
    return find(db, 'SELECT * FROM ramp_commitments WHERE commitment_id=?', (commitment_id,),
                'unknown ramp commitment')


def _stages(db, commitment_id):
    return rows(db, '''SELECT * FROM ramp_stages WHERE commitment_id=? ORDER BY stage''',
                (commitment_id,))


def _active_commitment(db, route):
    return db.execute('SELECT * FROM ramp_commitments WHERE route=? AND traffic_epoch=?',
                      (route['route'], route['epoch'])).fetchone()


def _active_stage(db, commitment_id):
    return db.execute('SELECT * FROM ramp_stages WHERE commitment_id=? AND state=?',
                      (commitment_id, 'active')).fetchone()


def _pending(stage):
    return stage['admitted'] - stage['succeeded'] - stage['failed']


def _total_failed(db, commitment_id):
    return db.execute('SELECT coalesce(sum(failed), 0) FROM ramp_stages WHERE commitment_id=?',
                      (commitment_id,)).fetchone()[0]


def _total_reserved(db, commitment_id):
    return db.execute('SELECT coalesce(sum(reserved), 0) FROM ramp_stages WHERE commitment_id=?',
                      (commitment_id,)).fetchone()[0]


def fail_ramp(db, route, commitment, at, reason):
    """Halt the commitment and reopen the circuit; in-flight requests keep their attribution."""
    db.execute("UPDATE ramp_commitments SET state='failed', finished_at=?, fail_reason=? "
               'WHERE commitment_id=?', (at, reason, commitment['commitment_id']))
    db.execute("UPDATE ramp_stages SET state='failed' WHERE commitment_id=? AND state='active'",
               (commitment['commitment_id'],))
    epoch = route['epoch'] + 1
    db.execute("UPDATE routes SET mode='open', epoch=?, opened_at=? WHERE route=?",
               (epoch, at, route['route']))
    insert(db, 'incidents', route=route['route'], epoch=epoch, policy=route['active_policy'],
           opened_at=at, trigger_evaluation=None, cause=f'ramp:{reason}')
    return epoch


def settle_deadline(db, route, at):
    """Expire the active stage once its deadline is reached. Returns the failed commitment or None."""
    commitment = _active_commitment(db, route)
    if commitment is None or commitment['state'] != 'active':
        return None
    stage = _active_stage(db, commitment['commitment_id'])
    if stage is not None and stage['deadline'] is not None and at >= stage['deadline']:
        fail_ramp(db, route, commitment, at, 'deadline_expired')
        return commitment
    return None


def sweep(db, args):
    keys(args, ('route', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    failed = settle_deadline(db, route, at)
    if failed is None:
        return {'status': 'ramp_open', 'route': route['route'], 'at': at}
    refreshed = route_row(db, route['route'])
    return {'status': 'ramp_failed', 'commitment_id': failed['commitment_id'],
            'reason': 'deadline_expired', 'new_epoch': refreshed['epoch'], 'at': at}


def plan(db, args):
    keys(args, ('route', 'commitment_id', 'operator', 'authority', 'at', 'mode',
                'loss_budget', 'stages'))
    route = route_row(db, args['route'])
    commitment_id = text(args['commitment_id'], 'commitment_id')
    operator = text(args['operator'], 'operator')
    authority = text(args['authority'], 'authority')
    at = move_clock(db, route, args['at'])
    mode = enum(args['mode'], 'mode', MODES)
    budget = integer(args['loss_budget'], 'loss_budget', 0, 10000)
    require(route['mode'] == 'open', 'no_open_incident',
            'a ramp commitment can only be planned against an open incident')
    require(authority == RAMP_AUTHORITY and operator != authority, 'authority_mismatch',
            'ramp commitments are issued independently by the release authority')
    require(db.execute('SELECT 1 FROM ramp_commitments WHERE commitment_id=?',
                       (commitment_id,)).fetchone() is None,
            'ramp_reused', 'commitment identity already exists')
    stage_args = many(args['stages'], 'stages', minimum=1, maximum=MAX_STAGES)
    stages = []
    for index, payload in enumerate(stage_args, 1):
        keys(payload, ('quota', 'inflight_cap', 'ttl'))
        quota = integer(payload['quota'], 'quota', 1, 100000)
        inflight_cap = integer(payload['inflight_cap'], 'inflight_cap', 1, 100000)
        ttl = integer(payload['ttl'], 'ttl', 1, 3600)
        require(inflight_cap <= quota, 'invalid_field',
                'stage in-flight cap cannot exceed its cumulative quota')
        stages.append({'stage': index, 'quota': quota, 'inflight_cap': inflight_cap, 'ttl': ttl})
    insert(db, 'ramp_commitments', commitment_id=commitment_id, route=route['route'],
           incident_epoch=route['epoch'], traffic_epoch=None, opening=None, authority=authority,
           operator=operator, mode=mode, loss_budget=budget, stage_count=len(stages),
           issued_at=at, state='planned', finished_at=None, fail_reason=None)
    for stage in stages:
        insert(db, 'ramp_stages', commitment_id=commitment_id, stage=stage['stage'],
               quota=stage['quota'], inflight_cap=stage['inflight_cap'], ttl=stage['ttl'],
               activated_at=None, deadline=None, state='pending',
               admitted=0, succeeded=0, failed=0, reserved=0)
    return {'status': 'ramp_planned', 'commitment_id': commitment_id,
            'incident_epoch': route['epoch'], 'mode': mode, 'loss_budget': budget,
            'stages': stages}


def activate_opening(db, route, commitment_id, opening, at, new_epoch):
    """Bind a planned commitment to the fresh traffic generation and arm stage one."""
    commitment = _commitment(db, commitment_id)
    require((commitment['route'], commitment['incident_epoch'], commitment['state']) ==
            (route['route'], route['epoch'], 'planned'), 'ramp_scope',
            'commitment must be planned for the current open incident and unused')
    require(commitment['authority'] == RAMP_AUTHORITY, 'authority_mismatch',
            'only the release authority may back a general reopening ramp')
    first = find(db, 'SELECT * FROM ramp_stages WHERE commitment_id=? AND stage=1',
                 (commitment_id,), 'ramp commitment has no stages')
    db.execute('UPDATE ramp_commitments SET traffic_epoch=?, opening=?, state=? '
               'WHERE commitment_id=?', (new_epoch, opening, 'active', commitment_id))
    db.execute('UPDATE ramp_stages SET state=?, activated_at=?, deadline=? '
               'WHERE commitment_id=? AND stage=1',
               ('active', at, at + first['ttl'], commitment_id))
    return commitment


def admit_gate(db, route, at):
    """Decide ramp admission for a general-mode route.

    Returns ('blocked', reason) when the ramp rejects the request, otherwise
    ('admitted', binding) where binding is the (commitment, stage) pair to charge
    or None when the route is no longer covered by an active commitment. Deadline
    trips persist before the decision is returned.
    """
    if settle_deadline(db, route, at) is not None:
        return 'blocked', 'ramp_halted'
    commitment = _active_commitment(db, route)
    if commitment is None or commitment['state'] == 'completed':
        return 'admitted', None
    if commitment['state'] != 'active':
        return 'blocked', 'ramp_halted'
    stage = _active_stage(db, commitment['commitment_id'])
    if stage is None:
        return 'blocked', 'ramp_halted'
    if stage['admitted'] >= stage['quota']:
        return 'blocked', 'ramp_quota_exhausted'
    if stage['admitted'] - stage['succeeded'] - stage['failed'] >= stage['inflight_cap']:
        return 'blocked', 'ramp_inflight_cap'
    return 'admitted', (commitment, stage)


def bind_admission(db, route, request, commitment, stage):
    insert(db, 'ramp_admissions', route=route['route'], request=request,
           commitment_id=commitment['commitment_id'], stage=stage['stage'])
    # Cumulative quota consumption: completions never refund this counter.
    db.execute('UPDATE ramp_stages SET admitted=admitted+1 WHERE commitment_id=? AND stage=?',
               (commitment['commitment_id'], stage['stage']))


def on_outcome(db, route, admission, outcome, at):
    """Attribute a completed ordinary request to its ramp stage and enforce failure rules."""
    binding = db.execute('SELECT * FROM ramp_admissions WHERE route=? AND request=?',
                         (route['route'], admission['request'])).fetchone()
    if binding is None:
        return None
    commitment = _commitment(db, binding['commitment_id'])
    stage = find(db, 'SELECT * FROM ramp_stages WHERE commitment_id=? AND stage=?',
                 (binding['commitment_id'], binding['stage']), 'ramp stage disappeared')
    column = 'succeeded' if outcome == 'success' else 'failed'
    db.execute(f'UPDATE ramp_stages SET {column}={column}+1 WHERE commitment_id=? AND stage=?',
               (binding['commitment_id'], binding['stage']))
    stage = dict(stage)
    stage[column] += 1
    if outcome != 'success' and stage['state'] == 'active':
        # A bad result in the live stage stops new traffic immediately; the
        # remaining in-flight requests stay attributed to this stage.
        fail_ramp(db, route, commitment, at, 'bad_outcome')
        return 'ramp_failed'
    if stage['state'] == 'settled':
        pending = stage['admitted'] - stage['succeeded'] - stage['failed']
        if pending == 0:
            resolved = 'passed' if stage['failed'] == 0 else 'failed'
            db.execute("UPDATE ramp_stages SET state=?, reserved=0 WHERE commitment_id=? AND stage=?",
                       (resolved, binding['commitment_id'], binding['stage']))
        # Every eventual failure of covered requests counts against the original
        # commitment; the total loss ceiling is a hard boundary.
        if _total_failed(db, binding['commitment_id']) > commitment['loss_budget']:
            fail_ramp(db, route, commitment, at, 'loss_budget_exceeded')
            return 'ramp_failed'
    return None


def advance(db, args):
    keys(args, ('commitment_id', 'operator', 'at'))
    commitment = _commitment(db, args['commitment_id'])
    operator = text(args['operator'], 'operator')
    route = route_row(db, commitment['route'])
    at = move_clock(db, route, args['at'])
    require(operator == commitment['operator'], 'ramp_scope',
            'only the ramp owner may move the commitment forward')
    require(commitment['state'] == 'active', 'ramp_not_active',
            'the commitment is not accepting stage transitions')
    if settle_deadline(db, route, at) is not None:
        return {'status': 'ramp_failed', 'commitment_id': commitment['commitment_id'],
                'reason': 'deadline_expired', 'at': at}
    stage = _active_stage(db, commitment['commitment_id'])
    require(stage is not None, 'ramp_not_active', 'no stage is currently active')
    pending = _pending(stage)
    require(stage['admitted'] == stage['quota'], 'stage_unsettled',
            'the full stage quota must be released before stepping up')
    early = False
    if pending:
        require(commitment['mode'] == 'loss_budget', 'stage_unsettled',
                'full-batch commitments settle every stage before stepping up')
        available = commitment['loss_budget'] - _total_failed(db, commitment['commitment_id']) \
            - _total_reserved(db, commitment['commitment_id'])
        require(available >= pending, 'ramp_budget_insufficient',
                'outstanding requests must be fully covered by reserved loss budget')
        db.execute("UPDATE ramp_stages SET state='settled', reserved=? WHERE commitment_id=? AND stage=?",
                   (pending, commitment['commitment_id'], stage['stage']))
        early = True
    else:
        require(stage['failed'] == 0, 'stage_failed', 'a stage with bad outcomes cannot pass')
        db.execute("UPDATE ramp_stages SET state='passed' WHERE commitment_id=? AND stage=?",
                   (commitment['commitment_id'], stage['stage']))
    if stage['stage'] == commitment['stage_count']:
        settled = db.execute('SELECT count(*) FROM ramp_stages WHERE commitment_id=? AND state=?',
                             (commitment['commitment_id'], 'settled')).fetchone()[0]
        require(settled == 0, 'stage_unsettled',
                'covered outstanding requests must conclude before the commitment completes')
        db.execute("UPDATE ramp_commitments SET state='completed', finished_at=? WHERE commitment_id=?",
                   (at, commitment['commitment_id']))
        return {'status': 'ramp_completed', 'commitment_id': commitment['commitment_id'],
                'stage': stage['stage'], 'at': at}
    next_stage = find(db, 'SELECT * FROM ramp_stages WHERE commitment_id=? AND stage=?',
                      (commitment['commitment_id'], stage['stage'] + 1), 'next ramp stage is missing')
    db.execute('UPDATE ramp_stages SET state=?, activated_at=?, deadline=? WHERE commitment_id=? AND stage=?',
               ('active', at, at + next_stage['ttl'],
                commitment['commitment_id'], next_stage['stage']))
    return {'status': 'stage_activated', 'commitment_id': commitment['commitment_id'],
            'stage': next_stage['stage'], 'early': early,
            'deadline': at + next_stage['ttl'], 'at': at}


def status(db, args):
    keys(args, ('route',))
    route = route_row(db, args['route'])
    commitment = _active_commitment(db, route)
    if commitment is None:
        # A failed commitment belongs to the generation behind the reopened circuit;
        # surface it so its stage tallies and loss accounting stay auditable.
        commitment = db.execute('''SELECT * FROM ramp_commitments WHERE route=?
            ORDER BY coalesce(traffic_epoch, incident_epoch) DESC LIMIT 1''',
            (route['route'],)).fetchone()
    if commitment is None:
        return {'status': 'ramp_status', 'route': route['route'], 'commitment': None, 'stages': []}
    stages = []
    for stage in _stages(db, commitment['commitment_id']):
        stage = dict(stage)
        stage['pending'] = _pending(stage)
        stages.append(stage)
    return {'status': 'ramp_status', 'route': route['route'],
            'commitment': dict(commitment), 'stages': stages,
            'total_failed': _total_failed(db, commitment['commitment_id']),
            'total_reserved': _total_reserved(db, commitment['commitment_id'])}
