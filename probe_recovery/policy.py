"""Versioned breaker configuration, monotonic route clocks and bounded open handoffs."""
import json

from .store import canonical, digest, find, insert, integer, keys, require, text


SCHEMA = '''
CREATE TABLE routes (
    route TEXT PRIMARY KEY,
    active_policy INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    clock INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('general', 'open')),
    opened_at INTEGER
);
CREATE TABLE policy_versions (
    route TEXT NOT NULL REFERENCES routes(route),
    version INTEGER NOT NULL,
    config TEXT NOT NULL,
    PRIMARY KEY(route, version)
);
CREATE TABLE activations (
    route TEXT NOT NULL REFERENCES routes(route),
    epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY(route, epoch),
    FOREIGN KEY(route, version) REFERENCES policy_versions(route, version)
);
CREATE TABLE policy_transitions (
    transition TEXT PRIMARY KEY,
    route TEXT NOT NULL REFERENCES routes(route),
    incident_epoch INTEGER NOT NULL,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    continuation TEXT NOT NULL CHECK (continuation IN ('reevidence', 'carryover')),
    defaults TEXT NOT NULL,
    at INTEGER NOT NULL,
    UNIQUE(route, incident_epoch),
    FOREIGN KEY(route, incident_epoch) REFERENCES incidents(route, epoch),
    FOREIGN KEY(route, from_version) REFERENCES policy_versions(route, version),
    FOREIGN KEY(route, to_version) REFERENCES policy_versions(route, version)
);
CREATE TABLE transition_receipts (
    receipt TEXT PRIMARY KEY,
    transition TEXT NOT NULL REFERENCES policy_transitions(transition),
    grant_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    at INTEGER NOT NULL
);
CREATE TABLE carryover_grants (
    grant_id TEXT PRIMARY KEY,
    transition TEXT NOT NULL REFERENCES policy_transitions(transition),
    route TEXT NOT NULL,
    incident_epoch INTEGER NOT NULL,
    operator TEXT NOT NULL,
    authority TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    closed_at INTEGER,
    FOREIGN KEY(route, incident_epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE carryover_commitments (
    commitment TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL UNIQUE REFERENCES carryover_grants(grant_id),
    transition TEXT NOT NULL REFERENCES policy_transitions(transition),
    route TEXT NOT NULL,
    incident_epoch INTEGER NOT NULL,
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    contract_version INTEGER NOT NULL,
    member_digest TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    frozen_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    closed_at INTEGER,
    FOREIGN KEY(route, incident_epoch) REFERENCES incidents(route, epoch)
);
CREATE TABLE carryover_votes (
    commitment TEXT NOT NULL REFERENCES carryover_commitments(commitment),
    ordinal INTEGER NOT NULL,
    ticket TEXT NOT NULL,
    operator TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    PRIMARY KEY(commitment, ordinal)
);
'''

# Each purpose answers to one independent owner; handoff approvals must come from there.
AUTHORITIES = {'maintenance': 'maintenance-controller', 'general': 'release-controller'}
CONTINUATIONS = ('reevidence', 'carryover')

RANGES = {
    'window': (2, 86400),
    'min_samples': (2, 10000),
    'bad_percent': (1, 100),
    'cooldown': (1, 3600),
    'ticket_ttl': (1, 3600),
    'concurrent_probes': (1, 128),
    'maintenance_votes': (1, 128),
    'recovery_votes': (2, 128),
    'evidence_ttl': (1, 86400),
    'maintenance_ttl': (1, 3600),
    'maintenance_limit': (1, 128),
}

DEFAULT = {
    'window': 10, 'min_samples': 3, 'bad_percent': 60, 'cooldown': 3,
    'ticket_ttl': 3, 'concurrent_probes': 2, 'maintenance_votes': 1,
    'recovery_votes': 2, 'evidence_ttl': 12, 'maintenance_ttl': 5,
    'maintenance_limit': 2,
}


def route_row(db, route):
    text(route, 'route')
    return find(db, 'SELECT * FROM routes WHERE route=?', (route,), f'unknown route {route}')


def config_of(db, route, version):
    record = find(db, 'SELECT config FROM policy_versions WHERE route=? AND version=?',
                  (route, version), 'policy version is missing')
    return json.loads(record['config'])


def incident_transition(db, route):
    """The single handoff sealed for the currently open incident, if any."""
    if route['mode'] != 'open':
        return None
    return db.execute('SELECT * FROM policy_transitions WHERE route=? AND incident_epoch=?',
                      (route['route'], route['epoch'])).fetchone()


def current_policy(db, route):
    """The version a new demand is judged by, before and after the handoff commits."""
    record = incident_transition(db, route)
    return int(record['to_version']) if record is not None else route['active_policy']


def config(db, route):
    return config_of(db, route['route'], current_policy(db, route))


def move_clock(db, route, at):
    at = integer(at, 'at')
    require(at >= route['clock'], 'clock_reversal', 'route clock cannot move backward')
    db.execute('UPDATE routes SET clock=? WHERE route=?', (at, route['route']))
    return at


def define(db, args):
    keys(args, ('route', 'version', 'config'))
    route = text(args['route'], 'route')
    version = integer(args['version'], 'version', 1)
    incoming = keys(args['config'], RANGES)
    policy = {name: integer(incoming[name], name, *bounds) for name, bounds in RANGES.items()}
    require(policy['maintenance_votes'] < policy['recovery_votes'], 'weak_recovery',
            'reopening must require more probe successes than maintenance')
    require(policy['evidence_ttl'] >= policy['ticket_ttl'], 'short_evidence',
            'evidence lifetime must cover the ticket lifetime')
    head = db.execute('SELECT max(version) FROM policy_versions WHERE route=?', (route,)).fetchone()[0]
    require(version == (head or 0) + 1, 'policy_gap', 'policy versions must advance by one')
    if head is None:
        insert(db, 'routes', route=route, active_policy=version, epoch=1,
               clock=0, mode='general', opened_at=None)
    insert(db, 'policy_versions', route=route, version=version, config=canonical(policy))
    if head is None:
        insert(db, 'activations', route=route, version=version, epoch=1, at=0, reason='initial')
    return {'status': 'policy_registered', 'route': route, 'version': version, 'active': head is None}


def _freeze(db, route, transition_id, block, at):
    """Freeze the concrete old commitment named by the handing-off signer, before the seal."""
    from .evidence import case_votes, latest_failure, membership_ok

    grant_id = text(block['grant_id'], 'grant_id')
    operator = text(block['operator'], 'operator')
    authority = text(block['authority'], 'authority')
    case_id = text(block['case_id'], 'case_id')
    ttl = block.get('ttl')
    if ttl is not None:
        ttl = integer(ttl, 'ttl', 1, 3600)
    require(authority == AUTHORITIES['general'] and operator != authority, 'authority_mismatch',
            'a carried reopening promise must be approved by the release owner')
    old = find(db, '''SELECT * FROM recovery_grants WHERE grant_id=? AND route=? AND epoch=?
        AND kind='general' AND authority=? AND operator=?''',
               (grant_id, route['route'], route['epoch'], authority, operator),
               'no matching old grant to carry')
    require(old['closed_at'] is None and at < old['expires_at'], 'grant_closed',
            'only an unconsumed, unexpired old grant can be carried')
    old_policy = config_of(db, route['route'], route['active_policy'])
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    require((case['route'], case['epoch']) == (route['route'], route['epoch']),
            'commitment_scope', 'case belongs to another incident')
    members = case_votes(db, case_id)
    require(membership_ok(case, members), 'case_corrupt', 'case membership differs from capture')
    require(len({member['operator'] for member in members}) >= old_policy['recovery_votes'],
            'incomplete_carryover', 'case never satisfied the old reopening contract')
    last_failure = latest_failure(db, route, route['epoch'], at, old_policy['evidence_ttl'])
    for member in members:
        require(member['observed_at'] > at - old_policy['evidence_ttl'], 'stale_vote',
                'a carried vote was already outside the old evidence lifetime')
        require(last_failure is None or member['issued_at'] > last_failure, 'invalidated_vote',
                'carried vote predates an adverse signal in the old incident')
    deadline = min(member['observed_at'] + old_policy['evidence_ttl'] for member in members)
    expires = deadline if ttl is None else min(deadline, at + ttl)
    require(at < expires, 'stale_vote', 'old evidence has no remaining carryover lifetime')
    fingerprint = digest([case_id, members])
    commitment = 'commitment:' + digest([grant_id, case_id])[:32]
    insert(db, 'carryover_grants', grant_id=grant_id, transition=transition_id, route=route['route'],
           incident_epoch=route['epoch'], operator=operator, authority=authority,
           issued_at=at, expires_at=expires, closed_at=None)
    insert(db, 'carryover_commitments', commitment=commitment, grant_id=grant_id,
           transition=transition_id, route=route['route'], incident_epoch=route['epoch'],
           case_id=case_id, contract_version=route['active_policy'],
           member_digest=fingerprint, evidence_digest=case['evidence_digest'],
           frozen_at=at,
           expires_at=expires, closed_at=None)
    for ordinal, member in enumerate(members, 1):
        insert(db, 'carryover_votes', commitment=commitment, ordinal=ordinal, ticket=member['ticket'],
               operator=member['operator'], observed_at=member['observed_at'],
               issued_at=member['issued_at'])
    insert(db, 'transition_receipts', receipt=f'seat:{grant_id}', transition=transition_id,
           grant_id=grant_id, operator=operator, at=at)
    return {'grant_id': grant_id, 'commitment': commitment, 'expires_at': expires,
            'member_digest': fingerprint, 'votes': members}


def transition(db, args):
    """Seal one bounded handoff from the adjacent policy while the incident stays open."""
    keys(args, ('route', 'transition_id', 'version', 'at'), ('continuation', 'carryover'))
    route = route_row(db, args['route'])
    transition_id = text(args['transition_id'], 'transition_id')
    at = move_clock(db, route, args['at'])
    version = integer(args['version'], 'version', 1)
    block = args.get('carryover')
    if 'continuation' in args:
        continuation = args['continuation']
        require(continuation in CONTINUATIONS, 'invalid_field',
                f'continuation must be one of {list(CONTINUATIONS)}')
    else:
        continuation = 'carryover' if block is not None else 'reevidence'
    require((continuation == 'carryover') == (block is not None), 'carryover_unseated',
            'carryover needs an explicit approval block; anything else defaults to re-evidence')
    require(route['mode'] == 'open', 'no_open_incident', 'policy handoff requires one unresolved incident')
    require(version == route['active_policy'] + 1, 'policy_skip',
            'handoff must target the adjacent policy version')
    find(db, 'SELECT 1 FROM policy_versions WHERE route=? AND version=?',
         (route['route'], version), 'policy version is missing')
    require(incident_transition(db, route) is None, 'policy_transition_reused',
            'this incident already has a policy handoff')
    insert(db, 'policy_transitions', transition=transition_id, route=route['route'],
           incident_epoch=route['epoch'], from_version=route['active_policy'], to_version=version,
           continuation=continuation, defaults='reevidence', at=at)
    answer = {'status': 'policy_handoff_sealed', 'transition': transition_id,
              'incident_epoch': route['epoch'], 'from_version': route['active_policy'],
              'to_version': version, 'continuation': continuation, 'defaults': 'reevidence'}
    if block is not None:
        frozen = _freeze(db, route, transition_id, keys(block, ('grant_id', 'operator', 'authority',
                                                               'case_id'), ('ttl',)), at)
        answer['carryover'] = frozen
    return answer


def activate(db, args):
    keys(args, ('route', 'version', 'at'))
    route = route_row(db, args['route'])
    at = move_clock(db, route, args['at'])
    version = integer(args['version'], 'version', 1)
    handoff = incident_transition(db, route)
    if handoff is not None:
        require(version == handoff['to_version'], 'policy_skip',
                f'this incident is switching to version {handoff["to_version"]}; activate that one')
        receipt = f'activate:{handoff["transition"]}'
        require(db.execute('SELECT 1 FROM transition_receipts WHERE receipt=?', (receipt,)).fetchone()
                is None, 'policy_reuse', 'this handoff is already activated')
        approval = db.execute('''SELECT grant_id, operator FROM carryover_grants
            WHERE transition=? AND closed_at IS NULL ORDER BY grant_id LIMIT 1''',
                              (handoff['transition'],)).fetchone()
        reason = 'open_handoff'
        if approval is None:
            # The old grant itself did not need to be the one that froze evidence; any grant
            # the release owner signed after the seal is still a new-contract approval.
            approval = db.execute('''SELECT grant_id, operator FROM recovery_grants
                WHERE route=? AND epoch=? AND kind='general' AND authority=? AND issued_at>=?
                AND closed_at IS NULL ORDER BY issued_at, grant_id LIMIT 1''',
                                  (route['route'], route['epoch'], AUTHORITIES['general'],
                                   handoff['at'])).fetchone()
            require(approval is not None, 'handoff_unattributed',
                    'handoff needs its frozen carryover or a new-contract release grant')
            reason = 'open_handoff_reevidence'
        db.execute('UPDATE routes SET active_policy=? WHERE route=?', (version, route['route']))
        insert(db, 'transition_receipts', receipt=receipt,
               transition=handoff['transition'], grant_id=approval['grant_id'],
               operator=approval['operator'], at=at)
        return {'status': 'policy_activated', 'version': version, 'epoch': route['epoch'],
                'transition': handoff['transition'], 'reason': reason}
    require(route['mode'] == 'general', 'circuit_open', 'resolve the incident before activating a policy')
    require(incident_transition(db, route) is None, 'policy_handoff_pending',
            'an open handoff must be decided by its grant')
    require(version == route['active_policy'] + 1, 'policy_skip', 'activate the next policy in order')
    find(db, 'SELECT 1 FROM policy_versions WHERE route=? AND version=?',
         (route['route'], version), 'policy version is missing')
    epoch = route['epoch'] + 1
    db.execute('UPDATE routes SET active_policy=?, epoch=? WHERE route=?', (version, epoch, route['route']))
    insert(db, 'activations', route=route['route'], epoch=epoch, version=version,
           at=at, reason='policy_change')
    return {'status': 'policy_activated', 'version': version, 'epoch': epoch}
