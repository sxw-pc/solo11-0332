"""Independent authorities issue scoped grants and persist distinct recovery artifacts."""
from .evidence import at_decision, latest_failure
from .policy import AUTHORITIES, config, config_of, incident_transition, move_clock, route_row
from .store import enum, find, insert, integer, keys, require, text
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
    grant_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    artifact TEXT NOT NULL UNIQUE,
    contract TEXT NOT NULL CHECK (contract IN ('issued', 'carryover')),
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

CARRIED_KIND = 'general'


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


def _carried_votes(db, commitment):
    return [dict(row) for row in db.execute('''SELECT ticket, operator, issued_at, observed_at
        FROM carryover_votes WHERE commitment=? ORDER BY ordinal''', (commitment['commitment'],))]


def _consume(db, authorization, commitment, at):
    db.execute('UPDATE carryover_commitments SET closed_at=? WHERE commitment=?',
               (at, commitment['commitment']))
    db.execute('UPDATE carryover_grants SET closed_at=? WHERE transition=? AND closed_at IS NULL',
               (at, commitment['transition']))
    # The carried grant keeps the old grant identity, so this spends that identity once.
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=? AND closed_at IS NULL',
               (at, commitment['grant_id']))


def _carryover_decision(db, route, case, authorization, commitment, operator, at):
    """Judge a frozen old promise by the new contract: old members, new veto and new shape."""
    require(authorization['kind'] == CARRIED_KIND, 'grant_scope', 'only general authority may reopen')
    require(authorization['operator'] == operator, 'grant_scope', 'grant belongs to another operator')
    require(authorization['closed_at'] is None and authorization['issued_at'] <= at < authorization['expires_at'],
            'grant_closed', 'grant is consumed, revoked or outside its validity')
    require(commitment['closed_at'] is None, 'commitment_closed', 'carried evidence is already spent')
    require(at < commitment['expires_at'], 'stale_vote', 'the frozen carryover lifetime has elapsed')
    require(case['case_id'] == commitment['case_id'], 'commitment_scope',
            'decision must name the frozen case, not another splice')
    policy = config(db, route)
    votes = _carried_votes(db, commitment)
    require(votes, 'too_few_operators', 'carried commitment has no members')
    # The veto is the new contract's: a bad ticket issued after the handoff still blocks it.
    last_failure = latest_failure(db, route, commitment['incident_epoch'], at, policy['evidence_ttl'])
    if last_failure is not None:
        for vote in votes:
            require(vote['issued_at'] > last_failure, 'invalidated_vote',
                    'a new adverse probe vetoes the carried evidence')
    # The promise is the old contract's: exactly the operators frozen at the handoff must
    # clear the threshold the old grant was signed under.
    contract = config_of(db, route['route'], commitment['contract_version'])
    threshold = contract['recovery_votes']
    unique = len({vote['operator'] for vote in votes})
    require(unique >= threshold, 'too_few_operators',
            f'need {threshold} independent probe operators; got {unique}')
    artifact = f'carryover:{commitment["commitment"]}'
    _consume(db, authorization, commitment, at)
    insert(db, 'recovery_decisions', grant_id=authorization['grant_id'], case_id=case['case_id'],
           artifact=artifact, contract='carryover', at=at, disposition='general_reopened')
    expired, superseded = _reopen(db, route, at, artifact, commitment['evidence_digest'])
    return {'status': 'general_reopened', 'opening': artifact, 'contract': 'carryover',
            'new_epoch': route['epoch'] + 1, 'expired_tickets': expired,
            'superseded_tickets': superseded, 'evidence_digest': commitment['evidence_digest']}


def _reopen(db, route, at, artifact, evidence_digest):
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
           new_epoch=epoch, at=at, evidence_digest=evidence_digest)
    return expired, superseded


def _issued_decision(db, route, case, auth, at, operator):
    require((auth['route'], auth['epoch'], auth['operator']) == (case['route'], case['epoch'], operator),
            'grant_scope', 'grant binds case route, incident epoch and operator')
    require(auth['closed_at'] is None and auth['issued_at'] <= at < auth['expires_at'],
            'grant_closed', 'grant is consumed, revoked or outside its validity')
    policy = config(db, route)
    votes = at_decision(db, case, policy, at)
    maintenance = auth['kind'] == 'maintenance'
    threshold = policy['maintenance_votes'] if maintenance else policy['recovery_votes']
    require(votes >= threshold, 'too_few_operators', f'need {threshold} independent probe operators; got {votes}')
    if maintenance:
        existing = db.execute('''SELECT 1 FROM maintenance_windows WHERE route=? AND epoch=?
                              AND operator=? AND expires_at>? AND used_count<limit_count''',
                              (route['route'], route['epoch'], operator, at)).fetchone()
        require(existing is None, 'maintenance_overlap', 'operator already has a usable maintenance window')
    artifact = f'{auth["kind"]}:{auth["grant_id"]}'
    disposition = 'maintenance_authorized' if maintenance else 'general_reopened'
    insert(db, 'recovery_decisions', grant_id=auth['grant_id'], case_id=case['case_id'], artifact=artifact,
           contract='issued', at=at, disposition=disposition)
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, auth['grant_id']))
    if maintenance:
        deadline = min(auth['expires_at'], at + policy['maintenance_ttl'])
        insert(db, 'maintenance_windows', window=artifact, route=route['route'], epoch=route['epoch'],
               operator=operator, starts_at=at, expires_at=deadline, limit_count=policy['maintenance_limit'],
               used_count=0)
        return {'status': disposition, 'window': artifact, 'expires_at': deadline,
                'ticket_limit': policy['maintenance_limit'], 'evidence_digest': case['evidence_digest']}
    expired, superseded = _reopen(db, route, at, artifact, case['evidence_digest'])
    return {'status': disposition, 'opening': artifact, 'new_epoch': route['epoch'] + 1,
            'contract': 'issued', 'expired_tickets': expired, 'superseded_tickets': superseded,
            'evidence_digest': case['evidence_digest']}


def decide(db, args):
    keys(args, ('case_id', 'grant_id', 'operator', 'at'))
    case_id = text(args['case_id'], 'case_id')
    grant_id = text(args['grant_id'], 'grant_id')
    operator = text(args['operator'], 'operator')
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    seat = db.execute('SELECT * FROM carryover_grants WHERE grant_id=?', (grant_id,)).fetchone()
    if seat is not None:
        route = route_row(db, seat['route'])
        at = move_clock(db, route, args['at'])
        require(case['route'] == seat['route'], 'commitment_scope', 'case belongs to another route')
        require(route['mode'] == 'open' and route['epoch'] == seat['incident_epoch'],
                'incident_superseded', 'case belongs to a closed incident')
        require(db.execute('SELECT 1 FROM transition_receipts WHERE receipt=?',
                           (f'activate:{seat["transition"]}',)).fetchone() is not None,
                'handoff_inactive', 'the handoff must actually take effect before carrying old evidence')
        require(seat['closed_at'] is None, 'grant_closed', 'carryover grant is already spent')
        commitment = find(db, 'SELECT * FROM carryover_commitments WHERE grant_id=?', (grant_id,),
                          'carryover grant has no frozen evidence')
        authorization = dict(seat, kind=CARRIED_KIND)
        return _carryover_decision(db, route, case, authorization, commitment, operator, at)
    auth = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
    route = route_row(db, auth['route'])
    at = move_clock(db, route, args['at'])
    handoff = incident_transition(db, route)
    require(handoff is None or auth['issued_at'] >= handoff['at'], 'old_contract_superseded',
            'the handoff re-evidences this incident; the old grant no longer reopens it')
    require(route['mode'] == 'open' and case['epoch'] == route['epoch'], 'incident_superseded',
            'case belongs to a closed incident')
    return _issued_decision(db, route, case, auth, at, operator)
