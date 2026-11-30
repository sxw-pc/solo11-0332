"""Traffic admission, immutable observations and actual rolling evaluations."""
from . import capability
from .policy import config, move_clock, route_row
from .store import enum, find, insert, keys, require, rows, text


SCHEMA = '''
CREATE TABLE traffic_admissions (
    route TEXT NOT NULL REFERENCES routes(route),
    request TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('admitted', 'blocked')),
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
    trigger_evaluation TEXT NOT NULL,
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
        verdict = 'blocked'
        detail = None
    else:
        # Re-judge the actual dependency capability for every new request;
        # completed admissions keep their original verdict and are never rewritten.
        has_contract = db.execute('SELECT 1 FROM dependency_contracts WHERE route=?',
                                  (route['route'],)).fetchone() is not None
        detail = capability.adjudicate(db, route, at) if has_contract else None
        verdict = detail['verdict'] if detail else 'admitted'
    insert(db, 'traffic_admissions', route=route['route'], request=request,
           epoch=route['epoch'], at=at, verdict=verdict)
    answer = {'status': f'traffic_{verdict}', 'request': request, 'epoch': route['epoch']}
    if route['mode'] != 'general':
        answer['reason'] = 'circuit_open'
    elif detail is not None:
        if verdict == 'blocked':
            answer['reason'] = 'dependency_open'
        answer['slots'] = detail['slots']
        answer['dependency_events'] = detail['events']
    return answer


def adjudicate(db, args):
    """Explicit open-circuit/substitution judgement without admitting traffic."""
    keys(args, ('route', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    has_contract = db.execute('SELECT 1 FROM dependency_contracts WHERE route=?',
                              (route['route'],)).fetchone() is not None
    if not has_contract:
        return {'status': 'capability_admitted', 'route': route['route'], 'at': at,
                'mode': route['mode'], 'verdict': 'admitted'}
    result = capability.adjudicate(db, route, at)
    result.update({'status': f"capability_{result['verdict']}", 'route': route['route'],
                   'at': at, 'mode': route['mode']})
    return result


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
    active = route['mode'] == 'general' and admission['epoch'] == route['epoch']
    return {'status': 'outcome_observed' if active else 'late_outcome_archived',
            'request': request, 'epoch': admission['epoch']}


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
               opened_at=at, trigger_evaluation=ref, resolved_at=None)
    return {'status': verdict, 'floor_exclusive': floor, 'as_of': at,
            'total': total, 'bad': bad, 'evidence': evidence, 'epoch': route['epoch']}
