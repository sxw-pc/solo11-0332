"""Immutable recovery case capture and current-evidence checks."""
from .policy import config, incident_transition, move_clock, route_row
from .store import digest, find, insert, keys, many, require, text


SCHEMA = '''
CREATE TABLE evidence_cases (
    case_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    captured_at INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE evidence_votes (
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    ticket TEXT NOT NULL REFERENCES probe_outcomes(ticket),
    observed_at INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    operator TEXT NOT NULL,
    PRIMARY KEY(case_id, ticket)
);
'''


def latest_failure(db, route, epoch, at, age):
    return db.execute('''SELECT max(o.observed_at)
        FROM probe_outcomes o JOIN probe_tickets t USING(ticket)
        WHERE t.route=? AND t.epoch=? AND t.kind='recovery' AND o.outcome!='success'
        AND o.observed_at>? AND o.observed_at<=?''',
        (route['route'], epoch, at - age, at)).fetchone()[0]


def case_votes(db, case_id):
    return [dict(row) for row in db.execute('''SELECT ticket, operator, issued_at, observed_at
        FROM evidence_votes WHERE case_id=? ORDER BY ticket''', (case_id,))]


def membership_ok(case, votes):
    return digest([case['route'], case['epoch'], votes]) == case['evidence_digest']


def case_identity(db, case):
    votes = case_votes(db, case['case_id'])
    require(membership_ok(case, votes), 'case_corrupt', 'case membership differs from capture')
    return votes


def capture(db, args):
    keys(args, ('route', 'case_id', 'tickets', 'at'))
    route = route_row(db, args['route'])
    case = text(args['case_id'], 'case_id')
    at = move_clock(db, route, args['at'])
    require(route['mode'] == 'open', 'no_open_incident', 'case requires an open incident')
    require(db.execute('SELECT 1 FROM evidence_cases WHERE case_id=?', (case,)).fetchone() is None,
            'case_reused', 'case identity is immutable')
    tickets = [text(value, 'ticket') for value in many(args['tickets'], 'tickets', maximum=128)]
    require(len(set(tickets)) == len(tickets), 'duplicate_vote', 'ticket can only be counted once')
    policy = config(db, route)
    handoff = incident_transition(db, route)
    recent_failure = latest_failure(db, route, route['epoch'], at, policy['evidence_ttl'])
    votes = []
    for ticket in sorted(tickets):
        record = find(db, '''SELECT t.route, t.epoch, t.kind, t.operator, t.issued_at, o.observed_at, o.outcome
            FROM probe_tickets t JOIN probe_outcomes o USING(ticket) WHERE t.ticket=?''', (ticket,),
                      f'ticket {ticket} has no accepted completion')
        require((record['route'], record['epoch'], record['kind']) ==
                (route['route'], route['epoch'], 'recovery'), 'vote_scope',
                'only current-incident recovery tickets provide votes')
        require(handoff is None or record['issued_at'] >= handoff['at'], 'old_contract_ticket',
                'a ticket issued before the handoff cannot be spliced into new evidence')
        require(record['outcome'] == 'success', 'adverse_vote', 'failed probes cannot vote for recovery')
        require(record['observed_at'] > at - policy['evidence_ttl'], 'stale_vote', 'probe vote has expired')
        require(recent_failure is None or record['issued_at'] > recent_failure,
                'invalidated_vote', 'success predates a current adverse signal')
        votes.append({'ticket': ticket, 'operator': record['operator'], 'issued_at': record['issued_at'],
                      'observed_at': record['observed_at']})
    fingerprint = digest([route['route'], route['epoch'], votes])
    insert(db, 'evidence_cases', case_id=case, route=route['route'], epoch=route['epoch'],
           captured_at=at, evidence_digest=fingerprint)
    for vote in votes:
        insert(db, 'evidence_votes', case_id=case, **vote)
    return {'status': 'case_captured', 'case_id': case, 'votes': votes, 'evidence_digest': fingerprint}


def at_decision(db, case, policy, at):
    votes = case_identity(db, case)
    last_failure = latest_failure(db, case, case['epoch'], at, policy['evidence_ttl'])
    for vote in votes:
        require(vote['observed_at'] > at - policy['evidence_ttl'], 'stale_vote', 'case contains expired votes')
        require(last_failure is None or vote['issued_at'] > last_failure,
                'invalidated_vote', 'adverse probe superseded evidence before decision')
    return len({vote['operator'] for vote in votes})
