"""Immutable recovery case capture and current-evidence checks."""
import json

from . import contracts
from .policy import config, move_clock, route_row
from .store import digest, find, insert, keys, many, require, text


SCHEMA = '''
CREATE TABLE evidence_cases (
    case_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    captured_at INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL,
    contract_id TEXT REFERENCES stat_contracts(contract_id),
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


def latest_failure(db, route, at, age):
    return db.execute('''SELECT max(o.observed_at)
        FROM probe_outcomes o JOIN probe_tickets t USING(ticket)
        WHERE t.route=? AND t.epoch=? AND t.kind='recovery' AND o.outcome!='success'
        AND o.observed_at>? AND o.observed_at<=?''',
        (route['route'], route['epoch'], at - age, at)).fetchone()[0]


def capture(db, args):
    keys(args, ('route', 'case_id', 'tickets', 'at'), ('contract_id',))
    route = route_row(db, args['route'])
    case = text(args['case_id'], 'case_id')
    at = move_clock(db, route, args['at'])
    require(route['mode'] == 'open', 'no_open_incident', 'case requires an open incident')
    require(db.execute('SELECT 1 FROM evidence_cases WHERE case_id=?', (case,)).fetchone() is None,
            'case_reused', 'case identity is immutable')
    tickets = [text(value, 'ticket') for value in many(args['tickets'], 'tickets', maximum=128)]
    require(len(set(tickets)) == len(tickets), 'duplicate_vote', 'ticket can only be counted once')
    if 'contract_id' in args and args['contract_id'] is not None:
        return capture_contract(db, args['contract_id'], route, case, tickets, at)
    policy = config(db, route)
    recent_failure = latest_failure(db, route, at, policy['evidence_ttl'])
    votes = []
    for ticket in sorted(tickets):
        record = find(db, '''SELECT t.route, t.epoch, t.kind, t.operator, t.issued_at, o.observed_at, o.outcome
            FROM probe_tickets t JOIN probe_outcomes o USING(ticket) WHERE t.ticket=?''', (ticket,),
                      f'ticket {ticket} has no accepted completion')
        require((record['route'], record['epoch'], record['kind']) ==
                (route['route'], route['epoch'], 'recovery'), 'vote_scope',
                'only current-incident recovery tickets provide votes')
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


def capture_contract(db, contract_id, route, case, tickets, at):
    """Bind a case to a frozen contract and fold in every eligible result.

    The statistical account, not the caller, decides membership: every
    completed ticket of a frozen operator enters the trial ledger, including
    adverse outcomes.  The named tickets are only checked to be part of that
    same account, so a success cannot be cherry-picked and a bad result cannot
    be left out of the evidence.
    """
    contract = contracts.get(db, text(contract_id, 'contract_id'))
    require((contract['route'], contract['epoch']) == (route['route'], route['epoch']),
            'contract_scope', 'contract must be frozen for the current open incident')
    require(contract['state'] == 'open_account', 'contract_consumed',
            'a consumed contract cannot back another recovery')
    eligible = set(json.loads(contract['operators']))
    for ticket in tickets:
        record = find(db, '''SELECT t.route, t.epoch, t.kind, t.operator, o.outcome
            FROM probe_tickets t JOIN probe_outcomes o USING(ticket) WHERE t.ticket=?''',
                      (ticket,), f'ticket {ticket} has no accepted completion')
        require((record['route'], record['epoch'], record['kind']) ==
                (route['route'], route['epoch'], 'recovery'), 'vote_scope',
                'only current-incident recovery tickets provide trials')
        require(record['operator'] in eligible, 'operator_not_frozen',
                'the operator was not frozen as an independent trial source')
    ledger = contracts.sync(db, contract, at)
    bound = sorted(trial['ticket'] for trial in ledger)
    require(set(tickets) <= set(bound), 'trial_not_independent',
            'a retry or cherry-picked ticket cannot be added as an independent trial')
    fingerprint = digest([route['route'], route['epoch'], contract['contract_id'], bound])
    insert(db, 'evidence_cases', case_id=case, route=route['route'], epoch=route['epoch'],
           captured_at=at, evidence_digest=fingerprint, contract_id=contract['contract_id'])
    insert(db, 'contract_case_snapshots', case_id=case, contract_id=contract['contract_id'],
           last_seq=max((trial['seq'] for trial in ledger), default=0))
    for trial in ledger:
        insert(db, 'evidence_votes', case_id=case, ticket=trial['ticket'],
               observed_at=trial['observed_at'], issued_at=trial['issued_at'],
               operator=trial['operator'])
    view = contracts.view(db, contract, at)
    return {'status': 'case_captured', 'case_id': case, 'contract_id': contract['contract_id'],
            'votes': [trial for trial in view['ledger']], 'evidence_digest': fingerprint,
            'contract_state': view['state'], 'evalue': view['evalue']}


def at_decision(db, case, route, policy, at):
    votes = [dict(row) for row in db.execute('''SELECT ticket, operator, issued_at, observed_at
              FROM evidence_votes WHERE case_id=? ORDER BY ticket''', (case['case_id'],))]
    fingerprint = digest([case['route'], case['epoch'], votes])
    require(fingerprint == case['evidence_digest'], 'case_corrupt', 'case membership differs from capture')
    last_failure = latest_failure(db, route, at, policy['evidence_ttl'])
    for vote in votes:
        require(vote['observed_at'] > at - policy['evidence_ttl'], 'stale_vote', 'case contains expired votes')
        require(last_failure is None or vote['issued_at'] > last_failure,
                'invalidated_vote', 'adverse probe superseded evidence before decision')
    return len({vote['operator'] for vote in votes})
