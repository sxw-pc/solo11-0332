"""Read-only recovery eligibility conclusions and their dependency proofs.

A conclusion is the business judgment recovery.decide would make about a
captured case at the current logical time, computed without consuming any
grant and without opening the route.  Every full evaluation also derives
the dependency version (every conclusion input except the logical clock)
and the validity bound (the next logical time at which the conclusion may
flip on its own), so a caller can prove a cached conclusion still holds
instead of rescanning the probe history.
"""
from .evidence import latest_failure
from .policy import config, route_row
from .store import digest, find


PURPOSES = ('maintenance', 'general')
THRESHOLDS = {'maintenance': 'maintenance_votes', 'general': 'recovery_votes'}
TERMINAL = ('incident_superseded', 'grant_closed', 'case_corrupt')


def dependency_version(db, case, grant_id):
    """Fingerprint every conclusion input except the logical clock.

    Only adverse outcomes on recovery tickets of the case's own incident
    can veto votes, only the bound grant's own state matters, and only the
    route's mode, epoch and active policy steer the thresholds.  Unrelated
    writes (other routes, successful or maintenance outcomes, new cases,
    other grants, ticket bookkeeping) leave every component untouched, so
    an unchanged version proves the stored conclusion's inputs are intact.
    """
    route = route_row(db, case['route'])
    adverse = db.execute('''SELECT count(*), max(o.observed_at)
        FROM probe_outcomes o JOIN probe_tickets t USING(ticket)
        WHERE t.route=? AND t.epoch=? AND t.kind='recovery' AND o.outcome!='success' ''',
        (case['route'], case['epoch'])).fetchone()
    grant_part = None
    if grant_id is not None:
        grant = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
        grant_part = [grant['closed_at'], grant['issued_at'], grant['expires_at'], grant['operator']]
    return digest([route['mode'], route['epoch'], route['active_policy'],
                   case['captured_at'], case['evidence_digest'],
                   adverse[0], adverse[1], grant_part])


def evaluate(db, case_id, purpose, grant_id, now=None):
    """Fully recompute the eligibility conclusion on the caller's read slice.

    Returns (conclusion, dependency_digest, valid_until).  valid_until is
    the earliest logical time at which the conclusion may change without
    any dependency write, or None when no time-driven flip remains; it is
    derived from the evidence lifetime, the adverse signal's window exit
    and the grant's expiry, never from unrelated activity.
    """
    case = find(db, 'SELECT * FROM evidence_cases WHERE case_id=?', (case_id,), 'unknown recovery case')
    route = route_row(db, case['route'])
    policy = config(db, route)
    if now is None:
        now = route['clock']
    threshold = policy[THRESHOLDS[purpose]]
    grant = None
    if grant_id is not None:
        grant = find(db, 'SELECT * FROM recovery_grants WHERE grant_id=?', (grant_id,), 'unknown grant')
    version = dependency_version(db, case, grant_id)
    ttl = policy['evidence_ttl']
    votes = [dict(row) for row in db.execute('''SELECT ticket, operator, issued_at, observed_at
             FROM evidence_votes WHERE case_id=? ORDER BY ticket''', (case_id,))]
    intact = digest([case['route'], case['epoch'], votes]) == case['evidence_digest']
    operators = len({vote['operator'] for vote in votes}) if intact else 0
    incident_live = route['mode'] == 'open' and case['epoch'] == route['epoch']
    grant_open = (grant is not None and grant['closed_at'] is None
                  and grant['issued_at'] <= now < grant['expires_at'])
    last_failure = None
    if incident_live and intact:
        last_failure = latest_failure(db, case, now, ttl)
    if not incident_live:
        reason = 'incident_superseded'
    elif grant is not None and not grant_open:
        reason = 'grant_closed'
    elif not intact:
        reason = 'case_corrupt'
    else:
        reason = 'eligible'
        for vote in votes:
            if vote['observed_at'] <= now - ttl:
                reason = 'stale_vote'
                break
            if last_failure is not None and vote['issued_at'] <= last_failure:
                reason = 'invalidated_vote'
                break
        else:
            if operators < threshold:
                reason = 'too_few_operators'
    candidates = []
    if reason not in TERMINAL:
        candidates.extend(vote['observed_at'] + ttl for vote in votes if vote['observed_at'] + ttl > now)
        if last_failure is not None and last_failure + ttl > now:
            candidates.append(last_failure + ttl)
        if grant is not None and grant_open:
            candidates.append(grant['expires_at'])
    valid_until = min(candidates) if candidates else None
    conclusion = {'case_id': case_id, 'purpose': purpose, 'grant_id': grant_id,
                  'eligible': reason == 'eligible', 'reason': reason,
                  'votes': operators, 'threshold': threshold}
    return conclusion, version, valid_until
