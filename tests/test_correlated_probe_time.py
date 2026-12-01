"""Correlated occurrence time vs. ingest time across clock domains.

The workbench separates when a probe truly happened (a trusted collector's
attested reading inside a calibrated clock domain) from when a node handed the
record to the ledger (the route monotonic ingest clock). These tests use a
temporary SQLite database and the standard library only.
"""
from probe_recovery.demo import grant
from probe_recovery.policy import DEFAULT
from probe_recovery.store import canonical
from probe_recovery.tickets import (
    INFERENCES,
    MAX_ATTESTED_TICKETS,
    MAX_DOMAINS,
    ROUTE_DOMAIN,
    TRUSTED_CALIBRATOR,
    order_events,
)
from tests.support import DomainCase


# Long ticket/evidence life so occurrence gates, not TTL expiry, drive the cases.
# Enough concurrent slots to issue a second probe while the first is pending.
POLICY = DEFAULT | {'ticket_ttl': 40, 'evidence_ttl': 120, 'concurrent_probes': 8}


class CorrelatedTimeTests(DomainCase):
    def open_incident(self):
        self.act('policy.define', route='payments', version=1, config=POLICY)
        for request, at, outcome in [('p1', 1, 'error'), ('p2', 2, 'success'), ('p3', 3, 'timeout')]:
            self.act('traffic.admit', route='payments', request=request, at=at)
            self.act('traffic.observe', route='payments', request=request, outcome=outcome, at=at)
        self.act('traffic.evaluate', route='payments', evaluation='failed-window', at=3)

    def setUp(self):
        super().setUp()
        self.open_incident()

    def calibrate(self, domain, low, high, at, authority=TRUSTED_CALIBRATOR):
        return self.act('probe.calibrate', route='payments', domain=domain, authority=authority,
                        at=at, offset_low=low, offset_high=high)

    def issue(self, ticket, at, operator='north', *, occurrence=None, **extra):
        args = {'route': 'payments', 'ticket': ticket, 'operator': operator, 'at': at}
        if occurrence is not None:
            args['occurrence'] = {'domain': occurrence[0], 'reading': occurrence[1]}
        args.update(extra)
        return self.act('probe.issue', **args)

    def complete(self, ticket, at, operator='north', outcome='success', *, occurrence=None):
        args = {'ticket': ticket, 'operator': operator, 'at': at, 'outcome': outcome}
        if occurrence is not None:
            args['occurrence'] = {'domain': occurrence[0], 'reading': occurrence[1]}
        return self.act('probe.complete', **args)

    def capture(self, case_id, tickets, at, *, inference=None):
        args = {'route': 'payments', 'case_id': case_id, 'tickets': tickets, 'at': at}
        if inference is not None:
            args['inference'] = inference
        return self.act('evidence.capture', **args)

    def decide(self, case_id, grant_id, at, operator='lead'):
        return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                        operator=operator, at=at)

    # --- the headline 10/11 scenarios -------------------------------------

    def test_shared_domain_bias_cannot_reverse_order_joint_contract_proves_it(self):
        # Bad result attested at reading 10, success ticket issued at 11, both
        # in one domain whose single unknown offset lies in [0, 2].
        self.assertEqual(self.calibrate('node-a', 0, 2, 5)['status'], 'clock_calibrated')
        self.issue('bad-1', 6)
        bad = self.complete('bad-1', 12, outcome='error', occurrence=('node-a', 10))
        self.assertEqual(bad['occurrence'], {'domain': 'node-a', 'reading': 10, 'low': 10, 'high': 12})
        issued = self.issue('good-1', 13, occurrence=('node-a', 11))
        self.assertEqual(issued['occurrence']['low'], 11)  # absolute ranges overlap: [11,13] vs [10,12]
        self.complete('good-1', 15, occurrence=('node-a', 13))

        # The conservative contract makes no joint inference and must refuse.
        refusal = self.capture('strict', ['good-1'], 16, inference='conservative')
        self.assertEqual(refusal['code'], 'uncorrelated_vote')
        self.assertIsNone(self.db.execute('SELECT 1 FROM evidence_cases WHERE case_id=?',
                                          ('strict',)).fetchone())

        # The joint contract proves the order under EVERY feasible offset.
        sealed = self.capture('joint', ['good-1'], 16, inference='joint')
        self.assertEqual(sealed['status'], 'case_captured')
        vote, = sealed['votes']
        self.assertEqual(vote['ordering'], 'after')
        self.assertEqual((vote['occ_low'], vote['occ_high']), (11, 13))
        self.assertEqual(sealed['clock_cut'], [
            {'domain': 'node-a', 'offset_low': 0, 'offset_high': 2},
            {'domain': ROUTE_DOMAIN, 'offset_low': 0, 'offset_high': 0},
        ])
        grant(self.act, 'maintenance', 'maint', 16)
        decision = self.decide('joint', 'maint', 16)
        self.assertEqual(decision['status'], 'maintenance_authorized')
        self.assert_replayed()

    def test_independent_domains_break_the_proof_endpoint_sorting_is_not_a_proof(self):
        self.calibrate('node-a', 0, 2, 5)
        self.calibrate('node-b', 0, 2, 5)
        self.issue('bad-1', 6)
        self.complete('bad-1', 12, outcome='error', occurrence=('node-a', 10))  # true range [10, 12]
        self.issue('good-1', 13, occurrence=('node-b', 11))                       # true range [11, 13]
        self.complete('good-1', 15, occurrence=('node-b', 13))

        # Same numbers as the shared-domain case, but each ticket may no longer
        # pick its own favorable endpoint: the order is genuinely unknown.
        sealed = self.capture('split', ['good-1'], 16, inference='joint')
        vote, = sealed['votes']
        self.assertEqual(vote['ordering'], 'unknown')
        grant(self.act, 'maintenance', 'maint', 16)
        self.assertEqual(self.decide('split', 'maint', 16)['code'], 'too_few_operators')
        self.assertEqual(self.capture('strict', ['good-1'], 16,
                                      inference='conservative')['code'], 'uncorrelated_vote')

        # Even collapsing one domain to certainty is insufficient while ranges
        # still overlap: [11, 11] still sits inside [10, 12].
        self.calibrate('node-b', 0, 0, 17)
        self.assertEqual(self.decide('split', 'maint', 17)['code'], 'too_few_operators')
        # Both domains pinned turns the unknown into a proven after at decide.
        self.calibrate('node-a', 0, 0, 18)
        self.assertEqual(self.decide('split', 'maint', 18)['status'], 'maintenance_authorized')
        self.assert_replayed()

    def test_ordering_primitive_never_returns_a_wrong_direction(self):
        cut = {'node-a': (0, 2), 'node-b': (0, 2), ROUTE_DOMAIN: (0, 0)}
        # Shared offset: the one-unit reading gap survives every bias.
        self.assertEqual(order_events(('node-a', 11), ('node-a', 10), cut, 'joint'), 'after')
        self.assertEqual(order_events(('node-a', 10), ('node-a', 11), cut, 'joint'), 'before')
        self.assertEqual(order_events(('node-a', 10), ('node-a', 10), cut, 'joint'), 'unknown')
        # Conservative never borrows the shared variable, even in one domain.
        self.assertEqual(order_events(('node-a', 11), ('node-a', 10), cut, 'conservative'), 'unknown')
        # Independent domains: overlapping intervals stay unknown in either mode.
        self.assertEqual(order_events(('node-b', 11), ('node-a', 10), cut, 'joint'), 'unknown')
        self.assertEqual(order_events(('node-b', 11), ('node-a', 10), cut, 'conservative'), 'unknown')
        # Disjoint whole intervals prove direction for both contracts.
        self.assertEqual(order_events(('node-b', 13), ('node-a', 10), cut, 'joint'), 'after')
        self.assertEqual(order_events(('node-b', 7), ('node-a', 10), cut, 'conservative'), 'before')
        # Ranges that merely touch at an endpoint cannot be separated.
        self.assertEqual(order_events(('node-b', 8), ('node-a', 10), cut, 'conservative'), 'unknown')
        # Legacy precise events are points on the route domain in both modes.
        self.assertEqual(order_events((ROUTE_DOMAIN, 11), (ROUTE_DOMAIN, 10), cut, 'conservative'), 'after')
        self.assertEqual(INFERENCES, ('joint', 'conservative'))

    # --- sealing, tightening, backfill -------------------------------------

    def test_tightening_after_sealing_affects_later_decisions_but_not_the_record(self):
        self.calibrate('node-a', 0, 2, 5)
        self.calibrate('node-b', 0, 2, 5)
        self.issue('bad-1', 6)
        self.complete('bad-1', 12, outcome='error', occurrence=('node-a', 10))
        self.issue('good-1', 13, occurrence=('node-b', 11))
        self.complete('good-1', 15, occurrence=('node-b', 13))
        sealed = self.capture('frozen', ['good-1'], 16, inference='joint')
        grant(self.act, 'maintenance', 'maint', 16, ttl=60)
        self.assertEqual(self.decide('frozen', 'maint', 16)['code'], 'too_few_operators')

        self.calibrate('node-a', 0, 0, 17)
        self.calibrate('node-b', 0, 0, 17)
        decision = self.decide('frozen', 'maint', 18)
        self.assertEqual(decision['status'], 'maintenance_authorized')

        # The sealed summary keeps the calibration cut and verdict it was born
        # with; later knowledge is never written back into old records.
        cuts = [dict(row) for row in self.db.execute(
            'SELECT domain, offset_low, offset_high FROM case_clock_cuts ORDER BY domain')]
        self.assertEqual(cuts, [
            {'domain': 'node-a', 'offset_low': 0, 'offset_high': 2},
            {'domain': 'node-b', 'offset_low': 0, 'offset_high': 2},
            {'domain': ROUTE_DOMAIN, 'offset_low': 0, 'offset_high': 0},
        ])
        vote = dict(self.db.execute('SELECT ordering, occ_low, occ_high FROM evidence_votes').fetchone())
        self.assertEqual(vote, {'ordering': 'unknown', 'occ_low': 11, 'occ_high': 13})
        case = dict(self.db.execute('SELECT evidence_digest FROM evidence_cases').fetchone())
        self.assertEqual(case['evidence_digest'], sealed['evidence_digest'])
        self.assert_replayed()

    def test_backfilled_bad_result_invalidates_later_decisions_while_old_rows_stand(self):
        self.calibrate('node-a', 0, 2, 5)
        self.issue('bad-1', 6)
        self.complete('bad-1', 12, outcome='error', occurrence=('node-a', 10))
        self.issue('good-1', 13, occurrence=('node-a', 11))
        self.complete('good-1', 15, occurrence=('node-a', 13))
        sealed = self.capture('case', ['good-1'], 16, inference='joint')
        self.assertEqual(sealed['votes'][0]['ordering'], 'after')
        grant(self.act, 'maintenance', 'first', 16)
        self.assertEqual(self.decide('case', 'first', 16)['status'], 'maintenance_authorized')

        # A real adverse result arrives late; its true occurrence is after the
        # success issuance, which the shared-domain reading gap proves.
        self.issue('bad-2', 17, occurrence=('node-a', 12))
        self.complete('bad-2', 18, outcome='error', occurrence=('node-a', 15))
        grant(self.act, 'maintenance', 'second', 19, ttl=60)
        self.assertEqual(self.decide('case', 'second', 19)['code'], 'invalidated_vote')

        vote = dict(self.db.execute('SELECT ordering FROM evidence_votes').fetchone())
        self.assertEqual(vote['ordering'], 'after')  # sealing-time verdict untouched
        self.assertEqual(
            self.db.execute('SELECT evidence_digest FROM evidence_cases').fetchone()[0],
            sealed['evidence_digest'])
        self.assert_replayed()

    # --- whole-range gates --------------------------------------------------

    def test_validity_and_incident_gates_examine_the_whole_attested_range(self):
        self.calibrate('node-a', 0, 2, 5)

        # One endpoint before the incident opened: the whole range must belong.
        self.assertEqual(self.issue('early', 7, occurrence=('node-a', 2))['code'],
                         'occurrence_outside_incident')

        # A legitimate attested issuance: range [5, 7] inside incident and past.
        self.assertEqual(self.issue('good', 7, occurrence=('node-a', 5))['status'],
                         'recovery_probe_issued')

        # Upper endpoint beyond ingest time cannot be claimed as already seen.
        self.assertEqual(self.complete('good', 9, occurrence=('node-a', 8))['code'],
                         'occurrence_after_ingest')
        # The valid completion keeps the attested range distinct from ingest.
        accepted = self.complete('good', 15, occurrence=('node-a', 13))
        self.assertEqual(accepted['status'], 'probe_completed')
        self.assertEqual(accepted['ingested_at'], 15)
        self.assertEqual(accepted['occurrence'], {'domain': 'node-a', 'reading': 13, 'low': 13, 'high': 15})

        # A whole range whose low end precedes the issuance is outside validity,
        # even though its high end looks plausible.
        self.issue('late', 20, operator='south')
        self.assertEqual(self.complete('late', 22, operator='south',
                                       occurrence=('node-a', 17))['code'],
                         'occurrence_outside_validity')

        # Incident scope is re-checked at completion with the full range too.
        self.issue('wide', 23, operator='east')
        self.assertEqual(self.complete('wide', 24, operator='east',
                                       occurrence=('node-a', 2))['code'],
                         'occurrence_outside_incident')
        self.assert_replayed()

    def test_attested_ticket_cap_and_calibration_roles_are_enforced(self):
        self.calibrate('node-a', 0, 2, 5)
        self.calibrate('node-b', 0, 2, 5)
        # Only two external domains per route.
        self.assertEqual(self.calibrate('node-c', 0, 1, 5)['code'], 'domain_capacity')
        # Only the independent calibration role speaks for a domain.
        self.assertEqual(self.calibrate('node-a', 0, 1, 5, authority='north')['code'],
                         'authority_mismatch')
        # The route clock is built in and cannot be recalibrated.
        self.assertEqual(self.calibrate(ROUTE_DOMAIN, 0, 0, 5)['code'], 'reserved_domain')
        # Bounds may only tighten.
        self.assertEqual(self.calibrate('node-a', -1, 2, 6)['code'], 'calibration_tightening')
        self.assertEqual(self.calibrate('node-a', 0, 3, 6)['code'], 'calibration_tightening')
        tightened = self.calibrate('node-a', 1, 1, 6)
        self.assertEqual((tightened['offset_low'], tightened['offset_high']), (1, 1))

        for index in range(MAX_ATTESTED_TICKETS):
            ticket = f'att-{index}'
            self.assertEqual(self.issue(ticket, 10 + index, occurrence=('node-a', 8))['status'],
                             'recovery_probe_issued')
            self.complete(ticket, 11 + index, occurrence=('node-a', 9))
        self.assertEqual(self.issue('att-ninth', 20, occurrence=('node-a', 8))['code'],
                         'attestation_capacity')
        # Attesting only at completion still spends the shared cap.
        self.issue('legacy-now-attested', 21)
        self.assertEqual(self.complete('legacy-now-attested', 22,
                                       occurrence=('node-b', 20))['code'], 'attestation_capacity')
        # Pure legacy precise tickets remain unlimited.
        self.assertEqual(self.issue('plain', 21)['status'], 'recovery_probe_issued')
        self.assertEqual(self.complete('plain', 22)['status'], 'probe_completed')
        # Unknown domains cannot attest anything.
        self.assertEqual(self.issue('stranger', 23, occurrence=('node-x', 5))['code'],
                         'unknown_clock_domain')
        self.assertEqual(MAX_DOMAINS, 2)
        self.assert_replayed()

    def test_same_domain_reading_order_and_cross_domain_validity_and_negative_offsets(self):
        self.calibrate('node-a', -2, 2, 5)
        self.calibrate('node-b', -1, 1, 5)
        self.issue('same', 10, occurrence=('node-a', 8))  # true range [6, 10]
        # A completion reading behind the issuance reading in one shared domain
        # is impossible under every feasible offset.
        self.assertEqual(self.complete('same', 16, occurrence=('node-a', 7))['code'],
                         'occurrence_before_issuance')
        accepted = self.complete('same', 17, occurrence=('node-a', 14))  # range [12, 16]
        self.assertEqual(accepted['status'], 'probe_completed')

        # Independent domains: the whole completion range must clear the whole
        # issuance range; overlapping ranges are refused even when one endpoint
        # looks favorable.
        self.issue('split', 18, operator='south', occurrence=('node-a', 15))  # [13, 17]
        crossing = self.complete('split', 20, operator='south',
                                 occurrence=('node-b', 17))  # [16, 18], overlaps [13, 17]
        self.assertEqual(crossing['code'], 'occurrence_outside_validity')
        cleared = self.complete('split', 21, operator='south',
                                occurrence=('node-b', 19))  # [18, 20] clears [13, 17]
        self.assertEqual(cleared['status'], 'probe_completed')
        self.assert_replayed()

    def test_legacy_precise_inputs_keep_exact_semantics_and_route_domain(self):
        # No calibration, no occurrence fields: the original precise path.
        self.issue('one', 6, operator='north')
        self.issue('two', 7, operator='south')
        self.complete('one', 8, operator='north')
        self.complete('two', 9, operator='south')
        sealed = self.capture('legacy', ['one', 'two'], 10)
        self.assertEqual(sealed['clock_cut'], [
            {'domain': ROUTE_DOMAIN, 'offset_low': 0, 'offset_high': 0}])
        self.assertEqual({vote['ordering'] for vote in sealed['votes']}, {'after'})
        self.assertEqual({vote['occ_domain'] for vote in sealed['votes']}, {ROUTE_DOMAIN})
        grant(self.act, 'general', 'release', 10)
        decision = self.decide('legacy', 'release', 10)
        self.assertEqual(decision['status'], 'general_reopened')
        self.assert_replayed()

    def test_ingest_order_does_not_decide_occurrence_order(self):
        # The success ticket is ingested FIRST but truly happens after the bad
        # result, which only reaches the ledger later. Ingest time is monotonic;
        # the attested readings are allowed to arrive in a different order.
        self.calibrate('node-a', 0, 2, 5)
        self.issue('good', 14, operator='north', occurrence=('node-a', 11))
        self.complete('good', 15, operator='north', occurrence=('node-a', 13))
        self.issue('bad', 16, operator='south', occurrence=('node-a', 9))
        self.complete('bad', 17, operator='south', outcome='error', occurrence=('node-a', 10))
        sealed = self.capture('late-bad', ['good'], 18, inference='joint')
        self.assertEqual(sealed['votes'][0]['ordering'], 'after')
        grant(self.act, 'maintenance', 'maint', 18)
        self.assertEqual(self.decide('late-bad', 'maint', 18)['status'], 'maintenance_authorized')

        # And the inverse: an early-ingested success that truly predates a later
        # true adverse event must not be rescued by its small ingest timestamp.
        self.issue('good-2', 19, operator='north', occurrence=('node-a', 11))
        self.complete('good-2', 20, operator='north', occurrence=('node-a', 13))
        self.issue('bad-2', 21, operator='south', occurrence=('node-a', 14))
        self.complete('bad-2', 22, operator='south', outcome='error', occurrence=('node-a', 15))
        self.assertEqual(self.capture('wrong', ['good-2'], 23)['code'], 'invalidated_vote')
        self.assert_replayed()

    def test_sealed_summary_replays_byte_identically_through_the_ledger(self):
        self.calibrate('node-a', 0, 2, 5)
        self.calibrate('node-b', 0, 2, 5)
        self.issue('bad-1', 6)
        self.complete('bad-1', 12, outcome='error', occurrence=('node-a', 10))
        self.issue('good-1', 13, occurrence=('node-b', 11))
        self.complete('good-1', 15, occurrence=('node-b', 13))
        sealed = self.capture('replay-me', ['good-1'], 16, inference='joint')
        self.calibrate('node-a', 0, 0, 17)
        self.calibrate('node-b', 0, 0, 17)

        audit = self.audit_result()
        self.assertTrue(audit['verified'])
        self.assertEqual(audit['differences'], [])
        # The journaled capture result is exactly what the tables still say,
        # including the original [0, 2] ranges and the unknown verdict.
        entry = self.db.execute(
            "SELECT result FROM command_journal WHERE raw LIKE '%replay-me%'").fetchone()
        self.assertIn(canonical(sealed), entry['result'])
        self.assertIn('"ordering":"unknown"', entry['result'])
        self.assertNotIn('"ordering":"after"', entry['result'])
