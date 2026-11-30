"""Independent authorities issue scoped grants and persist distinct recovery artifacts."""
from . import capability
from .evidence import at_decision
from .policy import config, move_clock, route_row
from .store import canonical, enum, find, insert, integer, keys, many, require, text
from .tickets import expire


SCHEMA = capability.SCHEMA + '''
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
    keys(args, ('case_id', 'grant_id', 'operator', 'at'))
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
    else:
        require(db.execute('SELECT 1 FROM dependency_contracts WHERE route=?',
                           (route['route'],)).fetchone() is None,
                'joint_contract_required', 'contracted routes reopen through a grounded joint recovery')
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
    return _general_reopening(db, route, at, case, artifact)


def _general_reopening(db, route, at, case, artifact):
    """Shared side effects when an incident ends and ordinary traffic resumes."""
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
    return {'status': 'general_reopened', 'opening': artifact, 'new_epoch': epoch, 'expired_tickets': expired,
            'superseded_tickets': superseded, 'evidence_digest': case['evidence_digest']}


def _joint_reopening(db, route, at, case, slice_id, opening):
    """Reopen one contracted member once its dependency slice is grounded."""
    expired = expire(db, route, at)
    superseded = [row[0] for row in db.execute('''SELECT ticket FROM probe_tickets WHERE route=?
                       AND epoch=? AND state='pending' ORDER BY ticket''', (route['route'], route['epoch']))]
    db.executemany("UPDATE probe_tickets SET state='superseded' WHERE ticket=?", ((ticket,) for ticket in superseded))
    epoch = route['epoch'] + 1
    db.execute("UPDATE routes SET epoch=?, mode='general', opened_at=NULL WHERE route=?", (epoch, route['route']))
    db.execute('UPDATE incidents SET resolved_at=? WHERE route=? AND epoch=?', (at, route['route'], route['epoch']))
    insert(db, 'activations', route=route['route'], version=route['active_policy'], epoch=epoch,
           at=at, reason='joint_reopening')
    capability.record_opening(db, route, at, slice_id, opening)
    return {'slice_id': slice_id, 'opening': opening, 'new_epoch': epoch,
            'expired_tickets': expired, 'superseded_tickets': superseded,
            'evidence_digest': case['evidence_digest']}


def _require_recovery_evidence(db, route, at, case, auth):
    """Re-run the independent-operator evidence rules on a sealed case."""
    require((auth['route'], auth['epoch'], auth['operator']) ==
            (case['route'], case['epoch'], auth['operator']),
            'grant_scope', 'grant binds case route, incident epoch and operator')
    require(route['mode'] == 'open' and case['epoch'] == route['epoch'], 'incident_superseded',
            'case belongs to a closed incident')
    require(auth['closed_at'] is None and auth['issued_at'] <= at < auth['expires_at'],
            'grant_closed', 'grant is consumed, revoked or outside its validity')
    policy = config(db, route)
    votes = at_decision(db, case, route, policy, at)
    require(votes >= policy['recovery_votes'], 'too_few_operators',
            f'need {policy["recovery_votes"]} independent probe operators; got {votes}')


def joint_decide(db, args):
    """Reopen a contracted route using one sealed, currently grounded slice."""
    keys(args, ('case_id', 'grant_id', 'operator', 'at'))
    case_id = text(args['case_id'], 'case_id')
    grant_id = text(args['grant_id'], 'grant_id')
    operator = text(args['operator'], 'operator')
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    auth = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
    route = route_row(db, case['route'])
    at = move_clock(db, route, args['at'])
    contract = find(db, 'SELECT * FROM dependency_contracts WHERE route=?', (route['route'],),
                    'no_dependency_contract')
    require(auth['kind'] == 'general', 'grant_purpose',
            'joint recovery needs the general release grant, not maintenance authority')
    _require_recovery_evidence(db, route, at, case, auth)
    supplies, missing = capability.grounded_supplies(db, route)
    require(not missing, 'ungrounded_dependency',
            f'dependency slots {missing} have no currently serviceable supplier')
    require(len(supplies) == contract['slot_count'], 'dependency_slice_incomplete',
            'the sealed aspect must cover every declared dependency')
    slice_id = f'joint:{grant_id}'
    require(db.execute('SELECT 1 FROM joint_slices WHERE slice_id=?', (slice_id,)).fetchone() is None,
            'slice_reused', 'a recovery grant can seal only one dependency slice')
    opening = f'joint-opening:{grant_id}'
    fingerprint = capability.seal_slice(
        db, route, at, 'joint', slice_id, supplies,
        [route['route'], route['epoch'], case['evidence_digest'], supplies])
    db.execute('UPDATE recovery_grants SET closed_at=? WHERE grant_id=?', (at, grant_id))
    result = _joint_reopening(db, route, at, case, slice_id, opening)
    result.update({'status': 'joint_reopened', 'route': route['route'],
                   'slice_digest': fingerprint, 'supplies': supplies})
    return result


def isolation_permit(db, args):
    """Independent approval of a whole-group isolated startup window."""
    keys(args, ('permit_id', 'routes', 'authority', 'at', 'ttl'))
    permit_id = text(args['permit_id'], 'permit_id')
    authority = text(args['authority'], 'authority')
    at = integer(args['at'], 'at')
    ttl = integer(args['ttl'], 'ttl', 1, 3600)
    members = sorted({text(value, 'route') for value in
                      many(args['routes'], 'routes', maximum=capability.MAX_CONTRACTS)})
    require(authority == capability.ISOLATION_AUTHORITY, 'authority_mismatch',
            'only the independent isolation authority may open a quarantine window')
    require(db.execute('SELECT 1 FROM isolation_permits WHERE permit_id=?',
                       (permit_id,)).fetchone() is None, 'permit_reused', 'permit identity already exists')
    for member in members:
        route = route_row(db, member)
        require(route['mode'] == 'open', 'no_open_incident',
                'isolation startup applies to members still in an incident')
        require(route['clock'] <= at, 'clock_reversal', 'permit time precedes a member clock')
    insert(db, 'isolation_permits', permit_id=permit_id, members=canonical(members),
           authority=authority, issued_at=at, window_end=at + ttl, state='open')
    return {'status': 'isolation_permit_issued', 'permit_id': permit_id,
            'routes': members, 'window_end': at + ttl}


def isolation_verify(db, args):
    """Record a trusted bounded synthetic call; no ordinary traffic is admitted."""
    keys(args, ('permit_id', 'route', 'call_id', 'operator', 'at', 'outcome'))
    permit_id = text(args['permit_id'], 'permit_id')
    call_id = text(args['call_id'], 'call_id')
    operator = text(args['operator'], 'operator')
    outcome = enum(args['outcome'], 'outcome', ('success', 'failure'))
    permit = find(db, 'SELECT * FROM isolation_permits WHERE permit_id=?', (permit_id,),
                  'unknown isolation permit')
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    members = capability.isolation_members(permit)
    require(route['route'] in members, 'isolation_scope', 'route is not inside the isolated group')
    require(permit['state'] == 'open' and permit['issued_at'] <= at < permit['window_end'],
            'isolation_window_closed', 'synthetic calls only run inside the approved window')
    require(db.execute('SELECT 1 FROM isolation_checks WHERE permit_id=? AND call_id=?',
                       (permit_id, call_id)).fetchone() is None, 'call_reused',
            'synthetic call identity already recorded')
    insert(db, 'isolation_checks', permit_id=permit_id, route=route['route'], call_id=call_id,
           operator=operator, at=at, outcome=outcome)
    return {'status': 'isolation_check_recorded', 'permit_id': permit_id,
            'route': route['route'], 'call_id': call_id, 'outcome': outcome}


def isolation_open(db, args):
    """Open the whole group together once bounded synthetic calls prove it."""
    keys(args, ('permit_id', 'at', 'cases'))
    permit_id = text(args['permit_id'], 'permit_id')
    permit = find(db, 'SELECT * FROM isolation_permits WHERE permit_id=?', (permit_id,),
                  'unknown isolation permit')
    at = integer(args['at'], 'at')
    members = capability.isolation_members(permit)
    require(permit['state'] == 'open' and at < permit['window_end'],
            'isolation_window_closed', 'the quarantine window is no longer open')
    case_input = many(args['cases'], 'cases', minimum=1, maximum=capability.MAX_CONTRACTS)
    require(len(case_input) == len(members), 'isolation_scope',
            'every isolated member needs its own sealed evidence case')
    cases_by_route = {entry['route']: entry for entry in case_input}
    require(sorted(cases_by_route) == members, 'isolation_scope',
            'case set must match the isolated group membership')
    routes = {member: route_row(db, member) for member in members}
    for member, route in routes.items():
        require(at >= route['clock'], 'clock_reversal', 'open time precedes a member clock')
        require(route['mode'] == 'open', 'incident_superseded',
                f'member {member} is no longer in its incident')
    for member in members:
        keys(cases_by_route[member], ('route', 'case_id'))
        case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?',
                    (text(cases_by_route[member]['case_id'], 'case_id'),), 'unknown recovery case')
        require((case['route'], case['epoch']) == (member, routes[member]['epoch']),
                'grant_scope', 'isolation case must belong to the member current incident')
    for member in members:
        check = db.execute('''SELECT count(*) FROM isolation_checks WHERE permit_id=? AND route=?
                              AND outcome='success' ''', (permit_id, member)).fetchone()[0]
        require(check >= 1, 'isolation_unproven',
                f'member {member} has no successful bounded synthetic call')
    # The approved group supplies itself; its slots must still resolve inside
    # the same isolated fixpoint rather than pointing at unproven outsiders.
    services, contracts, _ = capability.resolve(db, group=members, permit_id=permit_id)
    opened = []
    for member in members:
        route = routes[member]
        case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?',
                    (text(cases_by_route[member]['case_id'], 'case_id'),), 'unknown recovery case')
        supplies = []
        for slot in sorted(contracts[member]['slots']):
            kind, ref = services[member][slot]
            supplies.append({'slot': slot, 'supplier_kind': kind, 'supplier': ref,
                             'basis': capability._basis(kind, ref, permit_id)})
        slice_id = f'isolation:{permit_id}:{member}'
        opening = f'isolation-opening:{permit_id}:{member}'
        fingerprint = capability.seal_slice(
            db, route, at, 'isolation', slice_id, supplies,
            [permit_id, member, route['epoch'], case['evidence_digest'], supplies])
        result = _joint_reopening(db, route, at, case, slice_id, opening)
        result.update({'route': member, 'slice_digest': fingerprint, 'supplies': supplies})
        opened.append(result)
    db.execute("UPDATE isolation_permits SET state='consumed' WHERE permit_id=?", (permit_id,))
    return {'status': 'isolation_group_opened', 'permit_id': permit_id,
            'routes': members, 'openings': opened}
