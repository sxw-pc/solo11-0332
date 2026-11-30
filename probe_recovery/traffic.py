"""Traffic admission, immutable observations and actual rolling evaluations."""
from . import ramp
from .policy import config, move_clock, route_row
from .store import enum, find, insert, keys, require, rows, text


SCHEMA = '''
CREATE TABLE traffic_admissions (
    route TEXT NOT NULL REFERENCES routes(route),
    request TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('admitted', 'blocked')),
    reason TEXT NOT NULL,
    PRIMARY KEY(route, request)
);
CREATE TABLE traffic_outcomes (
    route TEXT NOT NULL,
    request TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'timeout', 'error')),
    PRIMARY KEY(route, request),
    FOREIGN KEY(route, request) REFERENCES traffic_admissions(route, request)
);
CREATE TABLE window_evaluations (
    route TEXT NOT NULL REFERENCES routes(route),
    evaluation TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    floor INTEGER NOT NULL,
    total INTEGER NOT NULL,
    bad INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    PRIMARY KEY(route, evaluation)
);
CREATE INDEX traffic_window ON traffic_outcomes(route, epoch, at);
CREATE TABLE incidents (
    route TEXT NOT NULL REFERENCES routes(route),
    epoch INTEGER NOT NULL,
    policy INTEGER NOT NULL,
    opened_at INTEGER NOT NULL,
    trigger_evaluation TEXT,
    cause TEXT NOT NULL,
    resolved_at INTEGER,
    PRIMARY KEY(route, epoch),
    FOREIGN KEY(route, trigger_evaluation) REFERENCES window_evaluations(route, evaluation)
);
'''

OUTCOMES = ('success', 'timeout', 'error')


def admit(db, args):
    keys(args, ('route', 'request', 'at'))
    route = route_row(db, args['route'])
    request = text(args['request'], 'request')
    at = move_clock(db, route, args['at'])
    require(db.execute('SELECT 1 FROM traffic_admissions WHERE route=? AND request=?',
                       (route['route'], request)).fetchone() is None,
            'request_reused', 'request identity already has a durable admission decision')
    if route['mode'] != 'general':
        verdict, reason, binding = 'blocked', 'circuit_open', None
    else:
        decision, gate = ramp.admit_gate(db, route, at)
        if decision == 'blocked':
            verdict, reason, binding = 'blocked', gate, None
        else:
            verdict, reason, binding = 'admitted', 'ramp' if gate else 'general', gate
    insert(db, 'traffic_admissions', route=route['route'], request=request,
           epoch=route['epoch'], at=at, verdict=verdict, reason=reason)
    if binding is not None:
        commitment, stage = binding
        ramp.bind_admission(db, route, request, commitment, stage)
    return {'status': f'traffic_{verdict}', 'request': request, 'epoch': route['epoch'],
            **({'reason': reason} if verdict == 'blocked' else {})}


def observe(db, args):
    keys(args, ('route', 'request', 'outcome', 'at'))
    route = route_row(db, args['route'])
    request = text(args['request'], 'request')
    outcome = enum(args['outcome'], 'outcome', OUTCOMES)
    at = move_clock(db, route, args['at'])
    admission = find(db, 'SELECT * FROM traffic_admissions WHERE route=? AND request=?',
                     (route['route'], request), 'outcome has no corresponding admission')
    require(admission['verdict'] == 'admitted', 'traffic_was_blocked', 'blocked traffic cannot feed the window')
    require(at >= admission['at'], 'negative_elapsed', 'completion precedes admission')
    require(db.execute('SELECT 1 FROM traffic_outcomes WHERE route=? AND request=?',
                       (route['route'], request)).fetchone() is None,
            'outcome_already_recorded', 'observation identity already has an outcome')
    insert(db, 'traffic_outcomes', route=route['route'], request=request,
           epoch=admission['epoch'], at=at, outcome=outcome)
    halt = ramp.on_outcome(db, route, admission, outcome, at)
    active = route['mode'] == 'general' and admission['epoch'] == route['epoch']
    status = 'outcome_observed' if active else 'late_outcome_archived'
    result = {'status': status, 'request': request, 'epoch': admission['epoch']}
    if halt is not None:
        result['ramp'] = halt
    return result


def evaluate(db, args):
    keys(args, ('route', 'evaluation', 'at'))
    route = route_row(db, args['route'])
    ref = text(args['evaluation'], 'evaluation')
    at = move_clock(db, route, args['at'])
    require(db.execute('SELECT 1 FROM window_evaluations WHERE route=? AND evaluation=?',
                       (route['route'], ref)).fetchone() is None,
            'evaluation_reused', 'evaluation id already used for this route')
    policy = config(db, route)
    floor = at - policy['window']
    evidence = rows(db, '''SELECT request, outcome, at FROM traffic_outcomes
                           WHERE route=? AND epoch=? AND at>? AND at<=? ORDER BY at, request''',
                    (route['route'], route['epoch'], floor, at))
    total = len(evidence)
    bad = sum(item['outcome'] != 'success' for item in evidence)
    if route['mode'] == 'open':
        verdict = 'already_open'
    elif total < policy['min_samples']:
        verdict = 'insufficient_samples'
    elif bad * 100 >= total * policy['bad_percent']:
        verdict = 'circuit_opened'
    else:
        verdict = 'window_healthy'
    insert(db, 'window_evaluations', route=route['route'], evaluation=ref, epoch=route['epoch'],
           at=at, floor=floor, total=total, bad=bad, verdict=verdict)
    if verdict == 'circuit_opened':
        db.execute("UPDATE routes SET mode='open', opened_at=? WHERE route=?", (at, route['route']))
        insert(db, 'incidents', route=route['route'], epoch=route['epoch'], policy=route['active_policy'],
               opened_at=at, trigger_evaluation=ref, cause='window', resolved_at=None)
    return {'status': verdict, 'floor_exclusive': floor, 'as_of': at,
            'total': total, 'bad': bad, 'evidence': evidence, 'epoch': route['epoch']}
