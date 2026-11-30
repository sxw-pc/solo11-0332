"""Read-only recovery eligibility long-polling and shared read proofs.

A subscription is established inside the same command transaction as its
initial snapshot, so the delivered conclusion and the wait position
(dependency version plus validity bound) are atomic: any write ordered
before the subscription is inside the snapshot, and any relevant write
ordered after it is caught by the next poll.  Polls never move the route
clock and never touch business tables; they only maintain subscription
and proof bookkeeping.

Exclusive subscriptions fully recompute on their own read slice every
poll.  Shared subscriptions accept the persisted shared proof for their
(case, purpose, grant) identity: while the proof's dependency version is
unchanged and the logical clock is below its validity bound, the same
evidenced conclusion is delivered to every identical subscription without
rescanning probe history.  Each poll carries a recompute budget; when the
budget is spent, remaining subscriptions are explicitly left waiting
instead of receiving unproven state.  The reported recompute count is the
real number of full evaluations performed.
"""
import json

from .eligibility import PURPOSES, dependency_version, evaluate
from .policy import route_row
from .store import canonical, digest, enum, find, insert, integer, keys, many, require, text


SCHEMA = '''
CREATE TABLE recovery_subscriptions (
    subscription TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    purpose TEXT NOT NULL CHECK (purpose IN ('maintenance', 'general')),
    grant_id TEXT REFERENCES recovery_grants(grant_id),
    mode TEXT NOT NULL CHECK (mode IN ('exclusive', 'shared')),
    created_at INTEGER NOT NULL,
    conclusion TEXT NOT NULL,
    conclusion_digest TEXT NOT NULL,
    dependency_digest TEXT NOT NULL,
    valid_until INTEGER,
    evaluated_at INTEGER NOT NULL
);
CREATE TABLE shared_proofs (
    case_id TEXT NOT NULL REFERENCES evidence_cases(case_id),
    purpose TEXT NOT NULL CHECK (purpose IN ('maintenance', 'general')),
    grant_key TEXT NOT NULL,
    dependency_digest TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    valid_until INTEGER,
    evaluated_at INTEGER NOT NULL,
    PRIMARY KEY (case_id, purpose, grant_key)
);
'''

MODES = ('exclusive', 'shared')
MAX_SUBSCRIPTIONS = 100


def grant_key(grant_id):
    return grant_id if grant_id is not None else ''


def current_proof(db, case_id, purpose, key):
    return db.execute('SELECT * FROM shared_proofs WHERE case_id=? AND purpose=? AND grant_key=?',
                      (case_id, purpose, key)).fetchone()


def proof_usable(proof, version, now):
    """A proof serves the current logical time only while its dependency
    version is intact and no time-driven flip boundary has been crossed."""
    return (proof is not None and proof['dependency_digest'] == version
            and (proof['valid_until'] is None or now < proof['valid_until']))


def store_proof(db, case_id, purpose, key, version, conclusion, valid_until, now):
    db.execute('''INSERT OR REPLACE INTO shared_proofs
        (case_id, purpose, grant_key, dependency_digest, conclusion, valid_until, evaluated_at)
        VALUES (?,?,?,?,?,?,?)''',
        (case_id, purpose, key, version, canonical(conclusion), valid_until, now))


def subscribe(db, args):
    keys(args, ('subscription', 'case_id', 'purpose', 'mode'), ('grant_id',))
    subscription = text(args['subscription'], 'subscription')
    case_id = text(args['case_id'], 'case_id')
    purpose = enum(args['purpose'], 'purpose', PURPOSES)
    mode = enum(args['mode'], 'mode', MODES)
    grant_id = args.get('grant_id')
    if grant_id is not None:
        grant_id = text(grant_id, 'grant_id')
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    now = route_row(db, case['route'])['clock']
    require(db.execute('SELECT 1 FROM recovery_subscriptions WHERE subscription=?',
                       (subscription,)).fetchone() is None,
            'subscription_reused', 'subscription identity already exists')
    require(db.execute('SELECT count(*) FROM recovery_subscriptions').fetchone()[0] < MAX_SUBSCRIPTIONS,
            'subscription_capacity', f'at most {MAX_SUBSCRIPTIONS} subscriptions')
    if grant_id is not None:
        grant = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
        require((grant['route'], grant['epoch'], grant['kind']) == (case['route'], case['epoch'], purpose),
                'grant_scope', 'grant binds case route, incident epoch and purpose')
    recomputed = True
    version = dependency_version(db, case, grant_id)
    conclusion = valid_until = None
    if mode == 'shared':
        proof = current_proof(db, case_id, purpose, grant_key(grant_id))
        if proof_usable(proof, version, now):
            conclusion = json.loads(proof['conclusion'])
            valid_until = proof['valid_until']
            recomputed = False
    if conclusion is None:
        conclusion, version, valid_until = evaluate(db, case_id, purpose, grant_id, now)
        if mode == 'shared':
            store_proof(db, case_id, purpose, grant_key(grant_id), version, conclusion, valid_until, now)
    insert(db, 'recovery_subscriptions', subscription=subscription, case_id=case_id, purpose=purpose,
           grant_id=grant_id, mode=mode, created_at=now, conclusion=canonical(conclusion),
           conclusion_digest=digest(conclusion), dependency_digest=version, valid_until=valid_until,
           evaluated_at=now)
    return {'status': 'subscribed', 'subscription': subscription, 'case_id': case_id, 'purpose': purpose,
            'mode': mode, 'grant_id': grant_id, 'conclusion': conclusion, 'valid_until': valid_until,
            'dependency_digest': version, 'evaluated_at': now, 'recomputed': recomputed}


def poll(db, args):
    keys(args, ('subscriptions', 'budget'))
    ids = [text(value, 'subscription') for value in
           many(args['subscriptions'], 'subscriptions', maximum=MAX_SUBSCRIPTIONS)]
    require(len(set(ids)) == len(ids), 'duplicate_subscription', 'each subscription is polled once per call')
    budget = integer(args['budget'], 'budget', 0, MAX_SUBSCRIPTIONS)
    versions = {}
    recomputes = 0
    results = []
    for subscription in ids:
        sub = find(db, 'SELECT * FROM recovery_subscriptions WHERE subscription=?', (subscription,),
                   'unknown subscription')
        case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (sub['case_id'],),
                    'unknown recovery case')
        now = route_row(db, case['route'])['clock']
        grant_id = sub['grant_id']
        key = (sub['case_id'], sub['purpose'], grant_key(grant_id))
        if key not in versions:
            versions[key] = dependency_version(db, case, grant_id)
        version = versions[key]
        conclusion = valid_until = None
        if sub['mode'] == 'shared':
            proof = current_proof(db, sub['case_id'], sub['purpose'], key[2])
            if proof_usable(proof, version, now):
                conclusion = json.loads(proof['conclusion'])
                valid_until = proof['valid_until']
                delivery = 'shared_proof'
        if conclusion is None:
            if recomputes >= budget:
                results.append({'subscription': subscription, 'delivery': 'waiting',
                                'detail': 'recompute_budget', 'changed': None, 'conclusion': None})
                continue
            conclusion, version, valid_until = evaluate(db, sub['case_id'], sub['purpose'], grant_id, now)
            versions[key] = version
            recomputes += 1
            delivery = 'recomputed'
            if sub['mode'] == 'shared':
                store_proof(db, sub['case_id'], sub['purpose'], key[2], version, conclusion, valid_until, now)
        conclusion_digest = digest(conclusion)
        changed = conclusion_digest != sub['conclusion_digest']
        db.execute('''UPDATE recovery_subscriptions SET conclusion=?, conclusion_digest=?,
                      dependency_digest=?, valid_until=?, evaluated_at=? WHERE subscription=?''',
                   (canonical(conclusion), conclusion_digest, version, valid_until, now, subscription))
        results.append({'subscription': subscription, 'delivery': delivery, 'changed': changed,
                        'conclusion': conclusion, 'valid_until': valid_until,
                        'dependency_digest': version, 'evaluated_at': now})
    return {'status': 'poll_complete', 'recomputes': recomputes, 'results': results}
