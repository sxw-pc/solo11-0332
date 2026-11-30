"""Independent authorities issue scoped grants and persist distinct recovery artifacts."""
from . import ramp
from .evidence import at_decision
from .policy import config, move_clock, route_row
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
    commitment_id TEXT NOT NULL REFERENCES ramp_commitments(commitment_id),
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
    keys(args, ('case_id', 'grant_id', 'operator', 'at'), ('commitment_id',))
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
    votes = at_decision(db, case, route, policy, at)
    maintenance = auth['kind'] == 'maintenance'
    threshold = policy['maintenance_votes'] if maintenance else policy['recovery_votes']
    require(votes >= threshold, 'too_few_operators', f'need {threshold} independent probe operators; got {votes}')
    if maintenance:
        existing = db.execute('''SELECT 1 FROM maintenance_windows WHERE route=? AND epoch=?
                              AND operator=? AND expires_at>? AND used_count<limit_count''',
                              (route['route'], route['epoch'], operator, at)).fetchone()
        require(existing is None, 'maintenance_overlap', 'operator already has a usable maintenance window')
    artifact = f'{auth["kind"]}:{grant_id}'
    disposition = 'maintenance_authorized' if maintenance else 'general_reopened'
    insert(db, 'recovery_decisions', grant_id=grant_id, case_id=case_id, artifact=artifact,
           at=at, disposition=disposition)
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, grant_id))
    if maintenance:
        deadline = min(auth['expires_at'], at + policy['maintenance_ttl'])
        insert(db, 'maintenance_windows', window=artifact, route=route['route'], epoch=route['epoch'],
               operator=operator, starts_at=at, expires_at=deadline, limit_count=policy['maintenance_limit'],
               used_count=0)
        return {'status': disposition, 'window': artifact, 'expires_at': deadline,
                'ticket_limit': policy['maintenance_limit'], 'evidence_digest': case['evidence_digest']}
    # General recovery never opens the floodgates: an independently issued ramp
    # commitment binds this incident to the new traffic generation and meters admission.
    commitment_id = text(args['commitment_id'], 'commitment_id') if 'commitment_id' in args else None
    require(commitment_id is not None, 'ramp_required',
            'general recovery requires an independently issued ramp commitment')
    expired = expire(db, route, at)
    superseded = [row[0] for row in db.execute('''SELECT ticket FROM probe_tickets WHERE route=?
                       AND epoch=? AND state='pending' ORDER BY ticket''', (route['route'], route['epoch']))]
    db.executemany("UPDATE probe_tickets SET state='superseded' WHERE ticket=?", ((ticket,) for ticket in superseded))
    epoch = route['epoch'] + 1
    db.execute("UPDATE routes SET epoch=?, mode='general', opened_at=NULL WHERE route=?", (epoch, route['route']))
    db.execute('UPDATE incidents SET resolved_at=? WHERE route=? AND epoch=?', (at, route['route'], route['epoch']))
    insert(db, 'activations', route=route['route'], version=route['active_policy'], epoch=epoch,
           at=at, reason='general_reopening')
    ramp.activate_opening(db, route, commitment_id, artifact, at, epoch)
    insert(db, 'general_openings', opening=artifact, route=route['route'], incident_epoch=route['epoch'],
           new_epoch=epoch, commitment_id=commitment_id, at=at, evidence_digest=case['evidence_digest'])
    first = db.execute('SELECT * FROM ramp_stages WHERE commitment_id=? AND stage=1',
                       (commitment_id,)).fetchone()
    return {'status': disposition, 'opening': artifact, 'new_epoch': epoch,
            'commitment_id': commitment_id, 'ramp_stage': 1,
            'stage_quota': first['quota'], 'stage_inflight_cap': first['inflight_cap'],
            'stage_deadline': first['deadline'], 'expired_tickets': expired,
            'superseded_tickets': superseded, 'evidence_digest': case['evidence_digest']}
