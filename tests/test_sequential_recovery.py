"""Statistical recovery contract: frozen risk budgets and valid stopping rules.

The contract treats the probe trials as a synthetic sampling model.  The null
hypothesis (each eligible trial has conditional success probability at most
1/2 given the known history) is the object under test; nothing here claims
that real-world operators are independent.  All risk arithmetic uses exact
rationals.
"""
import unittest
from fractions import Fraction
from itertools import product

from probe_recovery.contracts import (ALPHA, FIXED_RISK, FIXED_SAMPLES, MAX_TRIALS,
                                      NULL_BOUND, SEQUENTIAL_BOUNDARY, evaluate,
                                      sequential_evalue)
from probe_recovery.demo import grant, record_vote, trip
from tests.support import DomainCase


def crossing_probability(depth, conditional_p):
    """Exact probability that the e-process reaches the boundary under H0.

    conditional_p(k, value) is the conditional success probability of trial
    k+1 given history (represented by the current e-process value); it may
    depend on the path but stays at or below the H0 cap 1/2.
    """
    memo = {}

    def recurse(k, value):
        if value >= SEQUENTIAL_BOUNDARY:
            return Fraction(1)
        if k == depth:
            return Fraction(0)
        key = (k, value)
        if key not in memo:
            p = conditional_p(k, value)
            memo[key] = p * recurse(k + 1, value * 2) + (1 - p) * recurse(k + 1, 0)
        return memo[key]

    return recurse(0, Fraction(1))


class StatisticalProofTests(unittest.TestCase):
    def test_sequential_crossing_is_identically_the_alpha_budget(self):
        fair = lambda k, value: NULL_BOUND  # noqa: E731 - iid fair trials, H0 boundary
        for depth in range(3, MAX_TRIALS + 1):
            probability = crossing_probability(depth, fair)
            self.assertEqual(probability, NULL_BOUND ** 3)
            self.assertEqual(probability, Fraction(1, 8))
            self.assertLessEqual(probability, ALPHA)

    def test_ville_bound_holds_for_non_identical_adaptive_conditional_laws(self):
        # Any history-dependent law whose conditional success stays <= 1/2
        # must never consume more than the single alpha budget.
        laws = (
            lambda k, value: Fraction(1, 2),
            lambda k, value: Fraction(1, 3 + (k % 2)),
            lambda k, value: Fraction(0) if value == 0 else Fraction(1, 2),
            lambda k, value: Fraction(k + 1, 2 * (k + 2)),  # 1/4, 2/6, 3/8 ...
        )
        for depth in range(1, MAX_TRIALS + 1):
            for law in laws:
                self.assertLessEqual(crossing_probability(depth, law), ALPHA)

    def test_e_process_moves_and_failure_is_an_absorbing_rejection_boundary(self):
        self.assertEqual(sequential_evalue([]), Fraction(1))
        self.assertEqual(sequential_evalue([True, True]), Fraction(4))
        self.assertEqual(sequential_evalue([True, True, True]), Fraction(8))
        self.assertEqual(sequential_evalue([True, False, True, True, True]), Fraction(0))
        self.assertEqual(evaluate('sequential', [True, True])[0], 'collecting')
        self.assertEqual(evaluate('sequential', [True, True, True])[0], 'proved')
        self.assertEqual(evaluate('sequential', [True, False, True, True, True])[0], 'refuted')
        self.assertEqual(evaluate('sequential', [False] * MAX_TRIALS)[0], 'refuted')

    def test_fixed_sample_contract_only_decides_at_the_terminal_size(self):
        self.assertEqual(evaluate('fixed_six', [True, True, True])[0], 'waiting')
        self.assertEqual(evaluate('fixed_six', [True] * 5)[0], 'waiting')
        state, value = evaluate('fixed_six', [True] * FIXED_SAMPLES)
        self.assertEqual(state, 'proved')
        self.assertEqual(FIXED_RISK, NULL_BOUND ** FIXED_SAMPLES)
        self.assertEqual(FIXED_RISK, Fraction(1, 64))
        self.assertLessEqual(FIXED_RISK, ALPHA)
        for pattern in product((True, False), repeat=FIXED_SAMPLES):
            expected = 'proved' if all(pattern) else 'refuted'
            self.assertEqual(evaluate('fixed_six', list(pattern))[0], expected)

    def test_three_successes_diverge_between_the_two_committable_stopping_rules(self):
        first_three = [True, True, True]
        self.assertEqual(evaluate('sequential', first_three)[0], 'proved')
        self.assertEqual(evaluate('fixed_six', first_three)[0], 'waiting')
        # The fixed tail probability is never presented as an anytime guarantee.
        self.assertEqual(evaluate('sequential', [True, True])[0], 'collecting')
        self.assertGreater(evaluate('sequential', [True, True])[1], Fraction(0))


class SequentialRecoveryDomainTests(DomainCase):
    def setUp(self):
        super().setUp()
        trip(self.act)
        self.operators = ['alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot']

    def freeze(self, contract_id, mode, at=4, operators=None):
        return self.act('contract.freeze', route='payments', contract_id=contract_id, mode=mode,
                        operators=self.operators if operators is None else operators, at=at)

    def probe(self, ticket, operator, at, outcome='success'):
        self.assertEqual(self.act('probe.issue', route='payments', ticket=ticket,
                                  operator=operator, at=at)['status'], 'recovery_probe_issued')
        result = self.act('probe.complete', ticket=ticket, operator=operator,
                          outcome=outcome, at=at + 1)
        self.assertEqual(result['status'], 'probe_completed')
        return result

    def capture(self, case_id, tickets, at, contract_id):
        return self.act('evidence.capture', route='payments', case_id=case_id, tickets=tickets,
                        at=at, contract_id=contract_id)

    def decide(self, case_id, grant_id, at, operator='lead'):
        return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                        operator=operator, at=at)

    # --- 1. pre-freezing and inclusion of every scheduled adverse result ---

    def test_contract_must_be_frozen_before_the_first_probe_result(self):
        # With no probe yet, a clean pre-result freeze succeeds and is unique.
        self.assertEqual(self.freeze('first', 'sequential')['status'], 'contract_frozen')
        self.assertEqual(self.freeze('second', 'sequential', at=5)['code'], 'contract_exists')
        self.assertEqual(self.act('contract.freeze', route='payments', contract_id='short-fixed',
                                  mode='fixed_six', operators=['a', 'b'], at=4)['code'],
                         'too_few_operators')
        self.assertEqual(self.act('contract.freeze', route='payments', contract_id='dup',
                                  mode='sequential', operators=['a', 'a', 'b'], at=4)['code'],
                         'duplicate_operator')
        self.assert_replayed()

    def test_freeze_on_a_fresh_incident_is_rejected_after_any_recovery_probe(self):
        self.probe('probe-one', 'alpha', 6)
        self.assertEqual(self.freeze('late', 'sequential', at=8)['code'], 'contract_too_late')
        self.assert_replayed()

    def test_adverse_result_of_a_frozen_operator_is_forced_into_the_evidence(self):
        self.freeze('c', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        self.probe('a-ticket', 'alpha', 6)
        self.probe('b-ticket', 'bravo', 7, outcome='error')
        self.probe('c-ticket', 'charlie', 8)
        # Naming only successes cannot hide bravo's failed eligible trial.
        captured = self.capture('case', ['a-ticket', 'c-ticket'], 10, 'c')
        self.assertEqual(captured['status'], 'case_captured')
        stored = [row['operator'] for row in self.db.execute(
            'SELECT operator FROM contract_trials WHERE contract_id=? ORDER BY seq', ('c',))]
        self.assertEqual(stored, ['alpha', 'bravo', 'charlie'])
        self.assertEqual(captured['contract_state'], 'refuted')
        grant(self.act, 'general', 'release', 10)
        self.assertEqual(self.decide('case', 'release', 10)['code'], 'contract_refuted')
        self.assert_replayed()

    def test_operator_retry_or_cherry_picked_ticket_is_not_a_new_independent_trial(self):
        self.freeze('c', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        self.probe('first', 'alpha', 6, outcome='timeout')
        # alpha's later success is a retry, not a replacement independent trial.
        self.probe('retry', 'alpha', 8)
        self.probe('b', 'bravo', 9)
        # Asking to count only the cherry-picked retry is rejected outright.
        self.assertEqual(self.capture('picked', ['retry', 'b'], 11, 'c')['code'],
                         'trial_not_independent')
        # Ledger membership still contains the first (failed) alpha trial only.
        captured = self.capture('case', ['first', 'b'], 11, 'c')
        self.assertEqual([row['ticket'] for row in self.db.execute(
            'SELECT ticket FROM contract_trials WHERE contract_id=? ORDER BY seq', ('c',))],
                         ['first', 'b'])
        self.assertEqual(captured['contract_state'], 'refuted')
        grant(self.act, 'general', 'release', 11)
        self.assertEqual(self.decide('case', 'release', 11)['code'], 'contract_refuted')
        # A fresh case id over the same account cannot reset the guarantee.
        grant(self.act, 'general', 'release-2', 12)
        self.capture('fresh-case', ['first', 'b'], 12, 'c')
        self.assertEqual(self.decide('fresh-case', 'release-2', 12)['code'], 'contract_refuted')
        self.assert_replayed()

    # --- 2. repeated peeking never resets or spends the risk budget ---

    def test_fixed_six_waits_past_three_successes_and_repeated_decisions_are_free(self):
        self.freeze('fixed', 'fixed_six')
        for index, name in enumerate(self.operators[:3]):
            self.probe(f't{index}', name, 6 + index)
        grant(self.act, 'general', 'release', 9, ttl=60)
        partial = self.capture('partial', ['t0', 't1', 't2'], 10, 'fixed')
        self.assertEqual(partial['contract_state'], 'waiting')
        for at in (11, 12, 13):
            self.assertEqual(self.decide('partial', 'release', at)['code'], 'contract_not_terminal')
        self.assertEqual(self.db.execute('SELECT state FROM stat_contracts WHERE contract_id=?',
                                         ('fixed',)).fetchone()[0], 'open_account')
        for index, name in enumerate(self.operators[3:]):
            self.probe(f'u{index}', name, 14 + index)
        full = self.capture('full', [f't{i}' for i in range(3)] + [f'u{i}' for i in range(3)],
                            18, 'fixed')
        self.assertEqual(full['contract_state'], 'proved')
        self.assertEqual(full['evalue'], '64')
        opened = self.decide('full', 'release', 19)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(opened['statistical_proof']['risk_at_stop'], '1/64')
        self.assertEqual(opened['independent_operators'], 6)
        self.assert_replayed()

    def test_sequential_anytime_proof_opens_on_three_distinct_operators(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        self.probe('p1', 'alpha', 6)
        first = self.capture('c1', ['p1'], 8, 'seq')
        self.assertEqual((first['contract_state'], first['evalue']), ('collecting', '2'))
        grant(self.act, 'general', 'release', 8, ttl=40)
        self.assertEqual(self.decide('c1', 'release', 8)['code'], 'evidence_below_boundary')
        self.probe('p2', 'bravo', 9)
        second = self.capture('c2', ['p1', 'p2'], 11, 'seq')
        self.assertEqual((second['contract_state'], second['evalue']), ('collecting', '4'))
        self.assertEqual(self.decide('c2', 'release', 11)['code'], 'evidence_below_boundary')
        self.probe('p3', 'charlie', 12)
        third = self.capture('c3', ['p1', 'p2', 'p3'], 14, 'seq')
        self.assertEqual((third['contract_state'], third['evalue']), ('proved', '8'))
        opened = self.decide('c3', 'release', 14)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(opened['new_epoch'], 2)
        self.assertEqual(opened['statistical_proof']['mode'], 'sequential')
        self.assertEqual(opened['statistical_proof']['alpha'], '1/8')
        self.assert_replayed()

    # --- 3. a legal stop genuinely opens; capture/grant reuse cannot renew budget ---

    def test_consumed_account_cannot_be_spent_by_another_grant_or_case(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        for index, name in enumerate(['alpha', 'bravo', 'charlie']):
            self.probe(f'ok{index}', name, 6 + index)
        self.capture('case', ['ok0', 'ok1', 'ok2'], 10, 'seq')
        grant(self.act, 'general', 'first', 10)
        opened = self.decide('case', 'first', 10)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(self.db.execute('SELECT state FROM stat_contracts WHERE contract_id=?',
                                         ('seq',)).fetchone()[0], 'consumed')
        # The incident is now closed: a new grant cannot be scoped to it at all.
        self.assertEqual(grant(self.act, 'general', 'second', 11)['code'], 'no_open_incident')
        # Re-presenting the spent grant cannot reopen anything; the incident is gone first.
        self.assertEqual(self.act('recovery.decide', case_id='case', grant_id='first',
                                  operator='lead', at=11)['code'], 'incident_superseded')
        self.assert_replayed()

    def test_contract_only_supports_general_grants(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        for index, name in enumerate(['alpha', 'bravo', 'charlie']):
            self.probe(f'ok{index}', name, 6 + index)
        self.capture('case', ['ok0', 'ok1', 'ok2'], 10, 'seq')
        grant(self.act, 'maintenance', 'maint', 10)
        self.assertEqual(self.decide('case', 'maint', 10)['code'], 'contract_general_only')
        self.assertEqual(self.act('evidence.capture', route='payments', case_id='other',
                                  tickets=['ok0'], at=10, contract_id='missing')['code'],
                         'unknown_record')
        self.assert_replayed()

    # --- 4. a later real trip opens a brand-new isolated sampling account ---

    def _trip_again(self, at):
        for name, result in [('n1', 'error'), ('n2', 'timeout'), ('n3', 'error')]:
            self.assertEqual(self.act('traffic.admit', route='payments', request=name,
                                      at=at)['status'], 'traffic_admitted')
            self.act('traffic.observe', route='payments', request=name, outcome=result, at=at)
        return self.act('traffic.evaluate', route='payments', evaluation='second-trip', at=at)

    def test_new_incident_gets_fresh_budget_while_the_old_proof_replays_independently(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        for index, name in enumerate(['alpha', 'bravo', 'charlie']):
            self.probe(f'old{index}', name, 6 + index)
        self.capture('old-case', ['old0', 'old1', 'old2'], 10, 'seq')
        grant(self.act, 'general', 'release', 10)
        opened = self.decide('old-case', 'release', 10)
        self.assertEqual(opened['status'], 'general_reopened')
        old_digest = self.db.execute(
            'SELECT evidence_digest FROM general_openings ORDER BY at LIMIT 1').fetchone()[0]

        second = self._trip_again(20)
        self.assertEqual(second['status'], 'circuit_opened')
        self.assertEqual(second['epoch'], 2)
        # Reusing the old identity is rejected; the consumed account cannot renew.
        self.assertEqual(self.freeze('seq', 'sequential', at=24,
                                     operators=['alpha', 'bravo', 'charlie'])['code'],
                         'contract_reused')
        fresh = self.freeze('seq-2', 'sequential', at=24,
                            operators=['alpha', 'bravo', 'charlie'])
        self.assertEqual((fresh['epoch'], fresh['alpha']), (2, '1/8'))
        self.probe('new0', 'alpha', 25, outcome='error')
        self.capture('bad-new-case', ['new0'], 27, 'seq-2')
        grant(self.act, 'general', 'release-2', 27)
        self.assertEqual(self.decide('bad-new-case', 'release-2', 27)['code'], 'contract_refuted')
        # The original proof and its opening artifact remain intact and replayable.
        self.assertEqual(self.db.execute(
            'SELECT evidence_digest FROM general_openings ORDER BY at LIMIT 1').fetchone()[0],
            old_digest)
        self.assertEqual(self.db.execute('SELECT count(*) FROM stat_contracts').fetchone()[0], 2)
        self.assert_replayed()

    def test_refuted_account_cannot_be_revived_by_later_successes_or_new_cases(self):
        self.freeze('c', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        self.probe('bad', 'alpha', 6, outcome='error')
        self.probe('good-b', 'bravo', 7)
        self.probe('good-c', 'charlie', 8)
        first = self.capture('case-one', ['bad', 'good-b', 'good-c'], 10, 'c')
        self.assertEqual(first['contract_state'], 'refuted')
        # Even a later run of clean successes cannot change the sealed verdict.
        later = self.capture('case-two', ['bad', 'good-b', 'good-c'], 12, 'c')
        self.assertEqual(later['contract_state'], 'refuted')
        self.assertEqual(self.db.execute('SELECT count(*) FROM contract_trials WHERE contract_id=?',
                                         ('c',)).fetchone()[0], 3)
        grant(self.act, 'general', 'release', 12)
        self.assertEqual(self.decide('case-two', 'release', 12)['code'], 'contract_refuted')
        self.assert_replayed()

    def test_decision_rejects_a_contract_id_that_was_not_sealed_into_the_case(self):
        self.freeze('a', 'sequential', operators=['alpha', 'bravo', 'charlie'])
        for index, name in enumerate(['alpha', 'bravo', 'charlie']):
            self.probe(f'ok{index}', name, 6 + index)
        self.capture('case', ['ok0', 'ok1', 'ok2'], 10, 'a')
        grant(self.act, 'general', 'release', 10)
        mismatch = self.act('recovery.decide', case_id='case', grant_id='release',
                            operator='lead', at=10, contract_id='a-other')
        self.assertEqual(mismatch['code'], 'contract_scope')
        # The unmodified decision still opens under the case's own contract.
        self.assertEqual(self.decide('case', 'release', 10)['status'], 'general_reopened')
        self.assert_replayed()

    def test_fixed_six_with_a_single_failure_refutes_at_the_terminal_test(self):
        self.freeze('fixed', 'fixed_six')
        outcomes = ['success', 'success', 'success', 'timeout', 'success', 'success']
        tickets = []
        for index, (name, result) in enumerate(zip(self.operators, outcomes)):
            ticket = f'f{index}'
            tickets.append(ticket)
            self.probe(ticket, name, 6 + 2 * index, outcome=result)
        grant(self.act, 'general', 'release', 20, ttl=40)
        captured = self.capture('case', tickets, 21, 'fixed')
        self.assertEqual(captured['contract_state'], 'refuted')
        self.assertEqual(self.decide('case', 'release', 21)['code'], 'contract_refuted')
        # The single risk budget is not spent by a rejection but the proof is dead.
        self.assertEqual(self.db.execute('SELECT state FROM stat_contracts WHERE contract_id=?',
                                         ('fixed',)).fetchone()[0], 'open_account')
        self.assert_replayed()

    def test_ticket_completed_after_capture_cannot_change_the_frozen_proof(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie', 'delta'])
        self.probe('p1', 'alpha', 6)
        self.probe('p2', 'bravo', 7)
        self.capture('early', ['p1', 'p2'], 9, 'seq')
        grant(self.act, 'general', 'release', 9, ttl=40)
        self.assertEqual(self.decide('early', 'release', 9)['code'], 'evidence_below_boundary')
        # A third success lands after the case was sealed; it is not in its bound.
        self.probe('p3', 'charlie', 10)
        # The early case still evaluates on its two frozen trials and cannot open.
        self.assertEqual(self.decide('early', 'release', 12)['code'], 'evidence_below_boundary')
        # A fresh capture folds p3 in and reaches the boundary legitimately.
        later = self.capture('later', ['p1', 'p2', 'p3'], 12, 'seq')
        self.assertEqual(later['contract_state'], 'proved')
        # The early case kept its two-trial snapshot even after the ledger grew.
        early_seq = self.db.execute('SELECT last_seq FROM contract_case_snapshots WHERE case_id=?',
                                    ('early',)).fetchone()[0]
        self.assertEqual(early_seq, 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM contract_trials WHERE contract_id=?',
                                         ('seq',)).fetchone()[0], 3)
        self.assertEqual(self.decide('later', 'release', 12)['status'], 'general_reopened')
        self.assert_replayed()

    def test_sequential_failure_at_the_second_trial_closes_the_anytime_window(self):
        self.freeze('seq', 'sequential', operators=['alpha', 'bravo', 'charlie', 'delta'])
        self.probe('p1', 'alpha', 6)
        self.probe('p2', 'bravo', 7, outcome='error')
        self.probe('p3', 'charlie', 8)
        self.probe('p4', 'delta', 9)
        captured = self.capture('case', ['p1', 'p2', 'p3', 'p4'], 11, 'seq')
        self.assertEqual((captured['contract_state'], captured['evalue']), ('refuted', '0'))
        grant(self.act, 'general', 'release', 11)
        self.assertEqual(self.decide('case', 'release', 11)['code'], 'contract_refuted')
        self.assert_replayed()

    # --- backward compatibility: the operator-vote route is unchanged ---

    def test_legacy_vote_route_still_recovers_without_any_contract(self):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        captured = self.act('evidence.capture', route='payments', case_id='legacy',
                            tickets=['two', 'one'], at=8)
        self.assertIsNone(self.db.execute(
            'SELECT contract_id FROM evidence_cases WHERE case_id=?', ('legacy',)).fetchone()[0])
        self.assertEqual(captured['status'], 'case_captured')
        grant(self.act, 'general', 'release', 8)
        opened = self.decide('legacy', 'release', 8)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertNotIn('statistical_proof', opened)
        self.assertEqual(opened['independent_operators'], 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM stat_contracts').fetchone()[0], 0)
        self.assert_replayed()


if __name__ == '__main__':
    unittest.main()
