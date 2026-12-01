"""Immutable recovery case capture and current-evidence checks.

A case freezes the calibration cut that was visible at sealing time together
with every vote's attested occurrence range and the order verdict derived from
that cut. The frozen rows and the digest never change afterwards: later
calibration tightening or backfilled failures feed ``recovery.decide`` through a
fresh re-evaluation, never by rewriting history.

Ordering between a success ticket and an adverse probe is a three-valued
verdict (``after`` / ``before`` / ``unknown``). Under the ``joint`` inference
contract two readings in one clock domain share one offset variable, so a
strict reading gap proves order for every feasible bias; across independent
domains only disjoint whole intervals give certainty. The ``conservative``
contract never uses shared-offset inference and refuses anything uncertain at
sealing time. Neither contract can misorder under an allowed timing.
"""
from .policy import config, move_clock, route_row
from .store import digest, enum, find, insert, keys, many, require, text
from .tickets import INFERENCES, current_cut, order_events


SCHEMA = '''
CREATE TABLE evidence_cases (
    case_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    captured_at INTEGER NOT NULL,
    inference TEXT NOT NULL CHECK (inference IN ('joint', 'conservative')),
    evidence_digest TEXT NOT NULL,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE case_clock_cuts (
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    domain TEXT NOT NULL,
    offset_low INTEGER NOT NULL,
    offset_high INTEGER NOT NULL,
    PRIMARY KEY(case_id, domain)
);
CREATE TABLE evidence_votes (
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    ticket TEXT NOT NULL REFERENCES probe_outcomes(ticket),
    observed_at INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    operator TEXT NOT NULL,
    occ_domain TEXT NOT NULL,
    occ_reading INTEGER NOT NULL,
    occ_low INTEGER NOT NULL,
    occ_high INTEGER NOT NULL,
    ordering TEXT NOT NULL CHECK (ordering IN ('after', 'before', 'unknown')),
    PRIMARY KEY(case_id, ticket)
);
'''


def bad_events(db, route, at, age):
    """Adverse recovery probes still inside the evidence TTL, by ingest time."""
    return [dict(row) for row in db.execute('''SELECT o.occ_domain AS domain, o.occ_reading AS reading
        FROM probe_outcomes o JOIN probe_tickets t USING(ticket)
        WHERE t.route=? AND t.epoch=? AND t.kind='recovery' AND o.outcome!='success'
        AND o.observed_at>? AND o.observed_at<=? ORDER BY o.ticket''',
        (route['route'], route['epoch'], at - age, at))]


def verdict_against(vote_event, failures, cut, inference):
    """Worst ordering verdict of one success event against all failures."""
    verdict = 'after'
    for failure in failures:
        order = order_events(vote_event, (failure['domain'], failure['reading']), cut, inference)
        if order == 'before':
            return 'before'
        if order == 'unknown':
            verdict = 'unknown'
    return verdict


def capture(db, args):
    keys(args, ('route', 'case_id', 'tickets', 'at'), ('inference',))
    route = route_row(db, args['route'])
    case = text(args['case_id'], 'case_id')
    at = move_clock(db, route, args['at'])
    inference = enum(args.get('inference', 'joint'), 'inference', INFERENCES)
    require(route['mode'] == 'open', 'no_open_incident', 'case requires an open incident')
    require(db.execute('SELECT 1 FROM evidence_cases WHERE case_id=?', (case,)).fetchone() is None,
            'case_reused', 'case identity is immutable')
    tickets = [text(value, 'ticket') for value in many(args['tickets'], 'tickets', maximum=128)]
    require(len(set(tickets)) == len(tickets), 'duplicate_vote', 'ticket can only be counted once')
    policy = config(db, route)
    # Sealing uses the cut visible now; that exact cut is frozen with the case.
    cut = current_cut(db, route, at)
    failures = bad_events(db, route, at, policy['evidence_ttl'])
    votes = []
    for ticket in sorted(tickets):
        record = find(db, '''SELECT t.route, t.epoch, t.kind, t.operator, t.issued_at,
            t.occ_domain AS issue_domain, t.occ_reading AS issue_reading,
            o.observed_at, o.outcome
            FROM probe_tickets t JOIN probe_outcomes o USING(ticket) WHERE t.ticket=?''', (ticket,),
                      f'ticket {ticket} has no accepted completion')
        require((record['route'], record['epoch'], record['kind']) ==
                (route['route'], route['epoch'], 'recovery'), 'vote_scope',
                'only current-incident recovery tickets provide votes')
        require(record['outcome'] == 'success', 'adverse_vote', 'failed probes cannot vote for recovery')
        require(record['observed_at'] > at - policy['evidence_ttl'], 'stale_vote', 'probe vote has expired')
        issue_low = record['issue_reading'] + cut[record['issue_domain']][0]
        issue_high = record['issue_reading'] + cut[record['issue_domain']][1]
        verdict = verdict_against((record['issue_domain'], record['issue_reading']),
                                  failures, cut, inference)
        if verdict == 'before':
            require(False, 'invalidated_vote', 'success is proven to predate a current adverse signal')
        if verdict == 'unknown':
            require(inference != 'conservative', 'uncorrelated_vote',
                    'conservative evidence only accepts tickets proven after every adverse signal')
        votes.append({'ticket': ticket, 'operator': record['operator'],
                      'issued_at': record['issued_at'], 'observed_at': record['observed_at'],
                      'occ_domain': record['issue_domain'], 'occ_reading': record['issue_reading'],
                      'occ_low': issue_low, 'occ_high': issue_high, 'ordering': verdict})
    cut_rows = [{'domain': domain, 'offset_low': bounds[0], 'offset_high': bounds[1]}
                for domain, bounds in sorted(cut.items())]
    fingerprint = digest([route['route'], route['epoch'], inference, cut_rows, votes])
    insert(db, 'evidence_cases', case_id=case, route=route['route'], epoch=route['epoch'],
           captured_at=at, inference=inference, evidence_digest=fingerprint)
    for cut_row in cut_rows:
        insert(db, 'case_clock_cuts', case_id=case, **cut_row)
    for vote in votes:
        insert(db, 'evidence_votes', case_id=case, **vote)
    return {'status': 'case_captured', 'case_id': case, 'inference': inference,
            'clock_cut': cut_rows, 'votes': votes, 'evidence_digest': fingerprint}


def at_decision(db, case, route, policy, at):
    votes = [dict(row) for row in db.execute('''SELECT ticket, operator, issued_at, observed_at,
              occ_domain, occ_reading, occ_low, occ_high, ordering
              FROM evidence_votes WHERE case_id=? ORDER BY ticket''', (case['case_id'],))]
    cut_rows = [dict(row) for row in db.execute('''SELECT domain, offset_low, offset_high
              FROM case_clock_cuts WHERE case_id=? ORDER BY domain''', (case['case_id'],))]
    fingerprint = digest([case['route'], case['epoch'], case['inference'], cut_rows, votes])
    require(fingerprint == case['evidence_digest'], 'case_corrupt', 'case membership differs from capture')
    # Re-evaluation uses the CURRENT calibration and failures known today. The
    # frozen rows above keep the original precision and sealing-time verdict.
    current = current_cut(db, route, at)
    failures = bad_events(db, route, at, policy['evidence_ttl'])
    operators = set()
    for vote in votes:
        require(vote['observed_at'] > at - policy['evidence_ttl'], 'stale_vote', 'case contains expired votes')
        verdict = verdict_against((vote['occ_domain'], vote['occ_reading']),
                                  failures, current, case['inference'])
        require(verdict != 'before', 'invalidated_vote',
                'adverse probe is now proven to supersede this evidence')
        if verdict == 'after':
            operators.add(vote['operator'])
    return len(operators)
