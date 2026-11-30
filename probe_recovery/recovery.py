"""Independent authorities issue scoped grants and persist distinct recovery artifacts."""
from . import contracts
from .contracts import ALPHA, FIXED_RISK
from .evidence import at_decision
from .policy import config, move_clock, route_row
from .store import RuleError, enum, find, insert, integer, keys, require, text
from .tickets import expire


SCHEMA = '''
CREATE TABLE recovery_grants (
    grant_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('maintenance', 'general')),
    authority TEXT NOT NULL,
    operator TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    closed_at INTEGER,
    FOREIGN KEY(route, epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE recovery_decisions (
    grant_id TEXT PRIMARY KEY REFERENCES recovery_grants(grant_id),
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    artifact TEXT NOT NULL UNIQUE,
    at INTEGER NOT NULL,
    disposition TEXT NOT NULL
);
CREATE TABLE general_openings (
    opening TEXT PRIMARY KEY REFERENCES recovery_decisions(artifact),
    route TEXT NOT NULL REFERENCES routes(route),
    incident_epoch INTEGER NOT NULL,
    new_epoch INTEGER NOT NULL,
    at INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL,
    FOREIGN KEY(route, incident_epoch) REFERENCES incidents(route, epoch),
    FOREIGN KEY(route, new_epoch) REFERENCES activations(route, epoch)
);
'''

AUTHORITIES = {'maintenance': 'maintenance-controller', 'general': 'release-controller'}


def grant(db, args):
    keys(args, ('route', 'grant_id', 'operator', 'kind', 'authority', 'at', 'ttl'))
    route = route_row(db, args['route'])
    grant_id = text(args['grant_id'], 'grant_id')
    operator = text(args['operator'], 'operator')
    kind = enum(args['kind'], 'kind', AUTHORITIES)
    authority = text(args['authority'], 'authority')
    at = move_clock(db, route, args['at'])
    ttl = integer(args['ttl'], 'ttl', 1, 3600)
    require(route['mode'] == 'open', 'no_open_incident', 'grant scope has no open incident')
    require(authority == AUTHORITIES[kind] and operator != authority, 'authority_mismatch',
            'grant must be issued by the independent owner of its purpose')
    require(db.execute('SELECT 1 FROM recovery_grants WHERE grant_id=?', (grant_id,)).fetchone() is None,
            'grant_reused', 'grant identity already exists')
    insert(db, 'recovery_grants', grant_id=grant_id, route=route['route'], epoch=route['epoch'],
           kind=kind, authority=authority, operator=operator, issued_at=at, expires_at=at + ttl, closed_at=None)
    return {'status': 'grant_issued', 'grant_id': grant_id, 'epoch': route['epoch'], 'expires_at': at + ttl}


def revoke(db, args):
    keys(args, ('grant_id', 'authority', 'at'))
    grant_id = text(args['grant_id'], 'grant_id')
    auth = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
    route = route_row(db, auth['route'])
    at = move_clock(db, route, args['at'])
    require(text(args['authority'], 'authority') == auth['authority'], 'authority_mismatch',
            'only issuing authority may revoke')
    require(auth['closed_at'] is None, 'grant_closed', 'grant has already been used or revoked')
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, grant_id))
    return {'status': 'grant_revoked', 'grant_id': grant_id}


def decide(db, args):
    keys(args, ('case_id', 'grant_id', 'operator', 'at'), ('contract_id',))
    case_id = text(args['case_id'], 'case_id')
    grant_id = text(args['grant_id'], 'grant_id')
    operator = text(args['operator'], 'operator')
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    auth = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
    route = route_row(db, case['route'])
    at = move_clock(db, route, args['at'])
    require((auth['route'], auth['epoch'], auth['operator']) == (case['route'], case['epoch'], operator),
            'grant_scope', 'grant binds case route, incident epoch and operator')
    require(route['mode'] == 'open' and case['epoch'] == route['epoch'], 'incident_superseded',
            'case belongs to a closed incident')
    require(auth['closed_at'] is None and auth['issued_at'] <= at < auth['expires_at'],
            'grant_closed', 'grant is consumed, revoked or outside its validity')
    policy = config(db, route)
    if case['contract_id'] is not None:
        return decide_contract(db, args, case, auth, route, policy, at, operator)
    require('contract_id' not in args or args['contract_id'] is None, 'contract_scope',
            'a vote-based case cannot be decided under a statistical contract')
    votes = at_decision(db, case, route, policy, at)
    maintenance = auth['kind'] == 'maintenance'
    threshold = policy['maintenance_votes'] if maintenance else policy['recovery_votes']
    require(votes >= threshold, 'too_few_operators', f'need {threshold} independent probe operators; got {votes}')
    if maintenance:
        return authorize_maintenance(db, auth, case, route, policy, at, operator, votes)
    return reopen_general(db, auth, case, route, at, votes, None)


def decide_contract(db, args, case, auth, route, policy, at, operator):
    """Statistical route: the pre-frozen contract alone authorizes general open."""
    require(auth['kind'] == 'general', 'contract_general_only',
            'a statistical contract can only support a general reopening grant')
    require('contract_id' not in args or args['contract_id'] in (None, case['contract_id']),
            'contract_scope', 'the decision must use the contract sealed into the case')
    contract = contracts.get(db, case['contract_id'])
    require(contract['state'] == 'open_account', 'contract_consumed',
            'the incident risk budget has already been spent')
    # Re-verify the exact ledger prefix that was frozen at capture time.  The
    # decision reads that snapshot, never a re-synced superset: trials landing
    # after capture cannot change the proof nor silently corrupt the case.
    snapshot = find(db, 'SELECT last_seq FROM contract_case_snapshots WHERE case_id=?',
                    (case['case_id'],), 'contract case is missing its frozen ledger snapshot')
    ledger = contracts.ledger_rows(db, case['contract_id'], snapshot['last_seq'])
    bound = sorted(trial['ticket'] for trial in ledger)
    require(contracts.digest([route['route'], route['epoch'],
                              contract['contract_id'], bound]) == case['evidence_digest'],
            'case_corrupt', 'case membership differs from capture')
    outcomes = [bool(trial['success']) for trial in ledger]
    state, value = contracts.evaluate(contract['mode'], outcomes)
    view = {'mode': contract['mode'], 'state': state, 'trials': len(ledger),
            'successes': sum(outcomes), 'evalue': str(value), 'alpha': str(ALPHA),
            'risk_at_stop': str(FIXED_RISK) if contract['mode'] == 'fixed_six' else str(ALPHA),
            'planned_trials': contract['planned_trials'], 'max_trials': contract['max_trials'],
            'contract_digest': contract['contract_digest'], 'ledger': ledger}
    if view['state'] == 'waiting':
        raise RuleError('contract_not_terminal',
                        f"fixed-sample contract needs {view['planned_trials']} trials; {view['trials']} observed")
    if view['state'] == 'collecting':
        raise RuleError('evidence_below_boundary',
                        f"e-process {view['evalue']} has not reached the boundary 8")
    if view['state'] == 'refuted':
        raise RuleError('contract_refuted', 'a bad result broke the pre-registered proof')
    if view['state'] == 'exhausted':
        raise RuleError('contract_exhausted', 'the trial cap was reached without a valid proof')
    require(view['state'] == 'proved', 'contract_rejected', 'the stopping rule does not permit opening')
    db.execute('UPDATE stat_contracts SET state=?, consumed_at=? WHERE contract_id=?',
               ('consumed', at, contract['contract_id']))
    return reopen_general(db, auth, case, route, at, view['trials'], view)


def authorize_maintenance(db, auth, case, route, policy, at, operator, votes):
    existing = db.execute('''SELECT 1 FROM maintenance_windows WHERE route=? AND epoch=?
                          AND operator=? AND expires_at>? AND used_count<limit_count''',
                          (route['route'], route['epoch'], operator, at)).fetchone()
    require(existing is None, 'maintenance_overlap', 'operator already has a usable maintenance window')
    artifact = f'{auth["kind"]}:{auth["grant_id"]}'
    disposition = 'maintenance_authorized'
    insert(db, 'recovery_decisions', grant_id=auth['grant_id'], case_id=case['case_id'], artifact=artifact,
           at=at, disposition=disposition)
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, auth['grant_id']))
    deadline = min(auth['expires_at'], at + policy['maintenance_ttl'])
    insert(db, 'maintenance_windows', window=artifact, route=route['route'], epoch=route['epoch'],
           operator=operator, starts_at=at, expires_at=deadline, limit_count=policy['maintenance_limit'],
           used_count=0)
    return {'status': disposition, 'window': artifact, 'expires_at': deadline,
            'ticket_limit': policy['maintenance_limit'], 'evidence_digest': case['evidence_digest']}


def reopen_general(db, auth, case, route, at, independent_count, proof):
    artifact = f'{auth["kind"]}:{auth["grant_id"]}'
    disposition = 'general_reopened'
    insert(db, 'recovery_decisions', grant_id=auth['grant_id'], case_id=case['case_id'], artifact=artifact,
           at=at, disposition=disposition)
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, auth['grant_id']))
    expired = expire(db, route, at)
    superseded = [row[0] for row in db.execute('''SELECT ticket FROM probe_tickets WHERE route=?
                       AND epoch=? AND state='pending' ORDER BY ticket''', (route['route'], route['epoch']))]
    db.executemany("UPDATE probe_tickets SET state='superseded' WHERE ticket=?", ((ticket,) for ticket in superseded))
    epoch = route['epoch'] + 1
    db.execute("UPDATE routes SET epoch=?, mode='general', opened_at=NULL WHERE route=?", (epoch, route['route']))
    db.execute('UPDATE incidents SET resolved_at=? WHERE route=? AND epoch=?', (at, route['route'], route['epoch']))
    insert(db, 'activations', route=route['route'], version=route['active_policy'], epoch=epoch,
           at=at, reason='general_reopening')
    insert(db, 'general_openings', opening=artifact, route=route['route'], incident_epoch=route['epoch'],
           new_epoch=epoch, at=at, evidence_digest=case['evidence_digest'])
    result = {'status': disposition, 'opening': artifact, 'new_epoch': epoch, 'expired_tickets': expired,
              'superseded_tickets': superseded, 'evidence_digest': case['evidence_digest'],
              'independent_operators': independent_count}
    if proof is not None:
        result['statistical_proof'] = {'mode': proof['mode'], 'state': proof['state'],
                                       'trials': proof['trials'], 'successes': proof['successes'],
                                       'evalue': proof['evalue'], 'alpha': proof['alpha'],
                                       'risk_at_stop': proof['risk_at_stop'],
                                       'contract_digest': proof['contract_digest']}
    return result
