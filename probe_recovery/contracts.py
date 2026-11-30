"""Optional statistical recovery contracts over synthetic probe trials.

A contract is a pre-registered sampling account for one open incident.  The
account is frozen before the first probe result, carries a single false-open
risk budget for the whole incident, and admits at most one independent trial
per frozen eligible operator.  Every completed eligible trial - successes and
failures alike - is pulled into the append-only trial ledger, so retries,
cherry-picked tickets and repeated decision attempts cannot manufacture a new
experiment or reset the spent risk.

Two stopping regimes are offered.  They are deliberately separate pieces of
maths: choosing a regime changes which stopping times are committable.

Null hypothesis H0
    For every eligible trial k, conditional on the known history F_{k-1},
    P(X_k = 1 | F_{k-1}) <= 1/2.  The trials need not be identically
    distributed; the bound is conditional.  This is a trustworthy *sampling*
    contract for the synthetic workbench, not an empirical claim that real
    operators behave independently.

fixed_six - fixed-sample terminal test
    Pre-commit exactly six eligible trials and perform exactly one test at the
    terminal sample size: open only when all six succeed.  Under H0 the
    false-open probability is at most (1/2)**6 = 1/64 <= 1/8.  No earlier
    stopping time is valid; three early successes stay "waiting".

sequential - non-negative e-process valid at any stopping time
    E_0 = 1 and E_n = prod_k L_k with L_k = 2 on success, 0 on failure.  Under
    H0, E[L_k | F_{k-1}] = 2 * P(X_k = 1 | F_{k-1}) <= 1, so (E_n) is a
    non-negative super-martingale.  Ville's inequality gives
    P(exists n: E_n >= 1/alpha) <= alpha = 1/8 for every (even data-dependent)
    stopping rule.  The boundary E_n >= 8 is reached by three successes before
    any failure; the first failure fixes E at zero forever, which is the
    rejection boundary.  Peeking is free because the bound already covers every
    stopping time - it is never obtained by reusing a fixed-sample tail
    probability inside an optional-stopping branch.

All risk numbers are exact rationals; at most MAX_TRIALS trials are admitted.
"""
import json
from fractions import Fraction

from .policy import move_clock, route_row
from .store import canonical, digest, enum, find, insert, keys, many, require, text


ALPHA = Fraction(1, 8)                  # false-open risk budget per incident
NULL_BOUND = Fraction(1, 2)             # H0 conditional success probability cap
MAX_TRIALS = 16
SEQUENTIAL_BOUNDARY = 1 / ALPHA         # E_n must reach 8 to stop
FIXED_SAMPLES = 6
FIXED_RISK = NULL_BOUND ** FIXED_SAMPLES  # 1/64, the single terminal tail
MODES = ('fixed_six', 'sequential')

SCHEMA = '''
CREATE TABLE stat_contracts (
    contract_id TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('fixed_six', 'sequential')),
    operators TEXT NOT NULL,
    alpha_num INTEGER NOT NULL,
    alpha_den INTEGER NOT NULL,
    boundary_num INTEGER NOT NULL,
    boundary_den INTEGER NOT NULL,
    planned_trials INTEGER NOT NULL,
    max_trials INTEGER NOT NULL,
    sealed_at INTEGER NOT NULL,
    contract_digest TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open_account'
        CHECK (state IN ('open_account', 'consumed')),
    consumed_at INTEGER,
    UNIQUE(route, epoch)
);
CREATE TABLE contract_trials (
    contract_id TEXT NOT NULL REFERENCES stat_contracts(contract_id),
    seq INTEGER NOT NULL,
    ticket TEXT NOT NULL UNIQUE REFERENCES probe_outcomes(ticket),
    operator TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    success INTEGER NOT NULL CHECK (success IN (0, 1)),
    PRIMARY KEY(contract_id, seq),
    UNIQUE(contract_id, operator)
);
CREATE TABLE contract_case_snapshots (
    case_id TEXT PRIMARY KEY REFERENCES evidence_cases(case_id),
    contract_id TEXT NOT NULL REFERENCES stat_contracts(contract_id),
    last_seq INTEGER NOT NULL
);
'''


def sequential_evalue(outcomes):
    """Exact e-process value: 2**successes until the first failure, then 0."""
    value = Fraction(1)
    for successful in outcomes:
        value *= Fraction(2) if successful else Fraction(0)
    return value


def evaluate(mode, outcomes):
    """Pure stopping-rule evaluation over a complete trial sequence.

    Returns (state, e-value).  State is one of waiting, collecting, proved,
    refuted or exhausted.  fixed_six only decides at its terminal sample size;
    sequential may prove at any time under the Ville bound.
    """
    require(len(outcomes) <= MAX_TRIALS, 'trial_cap_exceeded',
            f'at most {MAX_TRIALS} eligible trials are admissible')
    if mode == 'fixed_six':
        if len(outcomes) < FIXED_SAMPLES:
            return 'waiting', sequential_evalue(outcomes)
        if all(outcomes):
            return 'proved', sequential_evalue(outcomes)
        return 'refuted', Fraction(0)
    if any(not successful for successful in outcomes):
        return 'refuted', Fraction(0)
    value = sequential_evalue(outcomes)
    if value >= SEQUENTIAL_BOUNDARY:
        return 'proved', value
    if len(outcomes) >= MAX_TRIALS:
        return 'exhausted', value
    return 'collecting', value


def _rationals(value):
    return [value.numerator, value.denominator]


def freeze(db, args):
    """Freeze H0, alpha, stopping rule and eligible operators pre-result."""
    keys(args, ('route', 'contract_id', 'mode', 'operators', 'at'))
    route = route_row(db, args['route'])
    contract_id = text(args['contract_id'], 'contract_id')
    mode = enum(args['mode'], 'mode', MODES)
    at = move_clock(db, route, args['at'])
    operators = [text(value, 'operator') for value in many(args['operators'], 'operators',
                                                           minimum=1, maximum=MAX_TRIALS)]
    require(len(set(operators)) == len(operators), 'duplicate_operator',
            'each frozen operator provides at most one independent trial')
    minimum = FIXED_SAMPLES if mode == 'fixed_six' else 3
    require(len(operators) >= minimum, 'too_few_operators',
            f'{mode} needs at least {minimum} frozen eligible operators')
    require(route['mode'] == 'open', 'no_open_incident',
            'a sampling account belongs to an open incident')
    require(db.execute('SELECT 1 FROM stat_contracts WHERE route=? AND epoch=?',
                       (route['route'], route['epoch'])).fetchone() is None,
            'contract_exists', 'the incident already has one frozen risk budget')
    require(db.execute('SELECT 1 FROM stat_contracts WHERE contract_id=?',
                       (contract_id,)).fetchone() is None,
            'contract_reused', 'contract identity is immutable')
    # The account must govern sampling from before the first probe exists.
    require(db.execute('''SELECT 1 FROM probe_tickets
        WHERE route=? AND epoch=? AND kind='recovery' LIMIT 1''',
                       (route['route'], route['epoch'])).fetchone() is None,
            'contract_too_late', 'freeze the contract before the first recovery probe')
    planned = FIXED_SAMPLES if mode == 'fixed_six' else MAX_TRIALS
    frozen = [
        route['route'], route['epoch'], mode, sorted(operators),
        ['null_h0_conditional_success_at_most', _rationals(NULL_BOUND)],
        ['alpha', _rationals(ALPHA)],
        ['ville_boundary', _rationals(SEQUENTIAL_BOUNDARY)],
        ['fixed_samples', FIXED_SAMPLES], ['fixed_terminal_risk', _rationals(FIXED_RISK)],
        ['max_trials', MAX_TRIALS],
    ]
    fingerprint = digest(frozen)
    insert(db, 'stat_contracts', contract_id=contract_id, route=route['route'],
           epoch=route['epoch'], mode=mode, operators=canonical(sorted(operators)),
           alpha_num=ALPHA.numerator, alpha_den=ALPHA.denominator,
           boundary_num=SEQUENTIAL_BOUNDARY.numerator, boundary_den=SEQUENTIAL_BOUNDARY.denominator,
           planned_trials=planned, max_trials=MAX_TRIALS, sealed_at=at,
           contract_digest=fingerprint)
    return {'status': 'contract_frozen', 'contract_id': contract_id, 'route': route['route'],
            'epoch': route['epoch'], 'mode': mode, 'operators': sorted(operators),
            'null_hypothesis': 'each eligible trial has conditional success probability at most 1/2',
            'alpha': str(ALPHA), 'planned_trials': planned, 'max_trials': MAX_TRIALS,
            'stopping_rule': ('all six trials succeed, decided once at the terminal sample size'
                              if mode == 'fixed_six' else
                              'stop whenever the e-process reaches 8; any failure refutes'),
            'risk_at_stop': str(FIXED_RISK) if mode == 'fixed_six' else str(ALPHA),
            'contract_digest': fingerprint}


def get(db, contract_id):
    return find(db, 'SELECT * FROM stat_contracts WHERE contract_id=?', (contract_id,),
                'unknown statistical contract')


def sync(db, contract, at):
    """Append every newly completed eligible trial and return the full ledger.

    Membership is derived from the probe tables, never selected by the caller:
    a completed eligible ticket cannot be omitted, and a second ticket from an
    operator already on the ledger cannot create a second independent trial.
    """
    operators = set(json.loads(contract['operators']))
    existing = [dict(row) for row in db.execute('''SELECT seq, ticket, operator, success
        FROM contract_trials WHERE contract_id=? ORDER BY seq''', (contract['contract_id'],))]
    known_tickets = {trial['ticket'] for trial in existing}
    seen_operators = {trial['operator'] for trial in existing}
    seq = len(existing)
    candidates = db.execute('''SELECT t.ticket, t.operator, t.issued_at, o.observed_at, o.outcome
        FROM probe_tickets t JOIN probe_outcomes o USING(ticket)
        WHERE t.route=? AND t.epoch=? AND t.kind='recovery'
        ORDER BY o.observed_at, t.ticket''', (contract['route'], contract['epoch']))
    for record in candidates:
        if record['operator'] not in operators or record['ticket'] in known_tickets:
            continue
        if record['operator'] in seen_operators:
            # A retry after the first completed trial is not a new independent
            # experiment: it is excluded from the ledger and never resets risk.
            continue
        seq += 1
        require(seq <= contract['max_trials'], 'trial_cap_exceeded',
                f'the contract admits at most {contract["max_trials"]} trials')
        insert(db, 'contract_trials', contract_id=contract['contract_id'], seq=seq,
               ticket=record['ticket'], operator=record['operator'],
               issued_at=record['issued_at'], observed_at=record['observed_at'],
               success=1 if record['outcome'] == 'success' else 0)
        known_tickets.add(record['ticket'])
        seen_operators.add(record['operator'])
    return [dict(row) for row in db.execute('''SELECT seq, ticket, operator, issued_at,
                observed_at, success FROM contract_trials
                WHERE contract_id=? ORDER BY seq''', (contract['contract_id'],))]


def ledger_rows(db, contract_id, last_seq=None):
    """Read the append-only trial ledger, optionally capped at a frozen prefix."""
    if last_seq is None:
        sql = '''SELECT seq, ticket, operator, issued_at, observed_at, success
            FROM contract_trials WHERE contract_id=? ORDER BY seq'''
        parameters = (contract_id,)
    else:
        sql = '''SELECT seq, ticket, operator, issued_at, observed_at, success
            FROM contract_trials WHERE contract_id=? AND seq<=? ORDER BY seq'''
        parameters = (contract_id, last_seq)
    return [dict(row) for row in db.execute(sql, parameters)]


def view(db, contract, at):
    """Sync actual observations, evaluate the stopping rule, serialize rationals."""
    trials = sync(db, contract, at)
    outcomes = [bool(trial['success']) for trial in trials]
    state, value = evaluate(contract['mode'], outcomes)
    successes = sum(outcomes)
    risk = FIXED_RISK if contract['mode'] == 'fixed_six' else ALPHA
    return {'contract_id': contract['contract_id'], 'mode': contract['mode'],
            'state': state, 'trials': len(trials), 'successes': successes,
            'evalue': str(value), 'alpha': str(ALPHA), 'risk_at_stop': str(risk),
            'planned_trials': contract['planned_trials'], 'max_trials': contract['max_trials'],
            'contract_digest': contract['contract_digest'], 'ledger': trials}
