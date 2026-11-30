"""Bounded ramp obligations: quotas, outstanding accountability, halts and generation isolation."""
from probe_recovery.demo import grant, plan_ramp, record_vote, trip
from tests.support import DomainCase


ROUTE = 'payments'


class RampObligationTests(DomainCase):
    def setUp(self):
        super().setUp()
        trip(self.act)

    # -- helpers -----------------------------------------------------------
    def plan(self, commitment_id='ramp', at=8, mode='full_batch', loss_budget=0, stages=((4, 2, 6),)):
        return plan_ramp(self.act, commitment_id, at, mode=mode, loss_budget=loss_budget, stages=stages)

    def reopen(self, case_id='case', commitment_id='ramp', at=8, **plan_kwargs):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        self.assertEqual(self.act('evidence.capture', route=ROUTE, case_id=case_id,
                                  tickets=['two', 'one'], at=8)['status'], 'case_captured')
        grant(self.act, 'general', 'release', at)
        self.plan(commitment_id, at, **plan_kwargs)
        return self.act('recovery.decide', case_id=case_id, grant_id='release', operator='lead',
                        at=at, commitment_id=commitment_id)

    def admit(self, request, at):
        return self.act('traffic.admit', route=ROUTE, request=request, at=at)

    def observe(self, request, at, outcome='success'):
        return self.act('traffic.observe', route=ROUTE, request=request, at=at, outcome=outcome)

    def advance(self, commitment_id='ramp', operator='lead', at=12):
        return self.act('ramp.advance', commitment_id=commitment_id, operator=operator, at=at)

    def status(self):
        return self.act('ramp.status', route=ROUTE)

    def stage(self, index=1):
        return self.status()['stages'][index - 1]

    def commitment(self):
        return self.status()['commitment']

    def assert_open_circuit(self, epoch):
        row = self.db.execute('SELECT mode, epoch, opened_at FROM routes WHERE route=?', (ROUTE,)).fetchone()
        self.assertEqual(tuple(row), ('open', epoch, row['opened_at']))

    # -- 1. quota exhaustion / non-refundable quota ------------------------
    def test_quota_is_cumulative_and_consumed_quota_is_never_refunded(self):
        opened = self.reopen(stages=((4, 2, 6), (4, 4, 6)))
        self.assertEqual(opened['new_epoch'], 2)
        self.assertEqual(self.admit('r1', 9)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('r2', 9)['status'], 'traffic_admitted')
        # Independent in-flight cap, checked before the cumulative quota.
        third = self.admit('r3', 10)
        self.assertEqual((third['status'], third['reason']), ('traffic_blocked', 'ramp_inflight_cap'))
        self.observe('r1', 10)
        self.observe('r2', 10)
        # Completions free in-flight slots but do not return quota: r3's durable
        # blocked decision stands, so its identity cannot be reused either.
        self.assertEqual(self.admit('r3', 11)['code'], 'request_reused')
        self.assertEqual(self.admit('r4', 11)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('r5', 11)['status'], 'traffic_admitted')
        exhausted = self.admit('r6', 11)
        self.assertEqual((exhausted['status'], exhausted['reason']),
                         ('traffic_blocked', 'ramp_quota_exhausted'))
        self.observe('r4', 12)
        self.observe('r5', 12)
        still_blocked = self.admit('r7', 12)
        self.assertEqual((still_blocked['status'], still_blocked['reason']),
                         ('traffic_blocked', 'ramp_quota_exhausted'))
        self.assertEqual(self.stage()['admitted'], 4)
        # The next stage carries its own independently issued quota.
        stepped = self.advance(at=13)
        self.assertEqual(stepped['status'], 'stage_activated')
        self.assertEqual(self.admit('r8', 13)['status'], 'traffic_admitted')
        self.assert_replayed()

    # -- 2a. full-batch: outstanding requests block step-up ----------------
    def test_full_batch_cannot_step_up_while_outstanding_and_failure_halts_stage(self):
        self.reopen(stages=((4, 4, 6), (4, 4, 6)))
        for request in ('r1', 'r2', 'r3', 'r4'):
            self.assertEqual(self.admit(request, 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        self.observe('r2', 11)
        # Two successes with two still undecided cannot be declared stage health.
        self.assertEqual(self.advance(at=12)['code'], 'stage_unsettled')
        bad = self.observe('r3', 14, 'timeout')
        # A bad outcome changes subsequent admission: new traffic stops, the
        # in-flight request keeps its attribution to this stage.
        self.assertEqual(bad['ramp'], 'ramp_failed')
        self.assert_open_circuit(3)
        halted = self.admit('r9', 14)
        self.assertEqual((halted['status'], halted['reason']), ('traffic_blocked', 'circuit_open'))
        # The late fourth success cannot mask the stage failure or advance it.
        late = self.observe('r4', 15)
        self.assertEqual(late['status'], 'late_outcome_archived')
        self.assertEqual(self.commitment()['state'], 'failed')
        self.assertEqual((self.stage()['succeeded'], self.stage()['failed']), (3, 1))
        self.assertEqual(self.advance(at=15)['code'], 'ramp_not_active')
        self.assert_replayed()

    # -- 2b. loss-budget: reserved coverage enables early step-up ----------
    def test_loss_budget_early_step_up_counts_every_eventual_failure_against_commitment(self):
        self.reopen(mode='loss_budget', loss_budget=2, stages=((4, 4, 6), (4, 4, 6)))
        for request in ('r1', 'r2', 'r3', 'r4'):
            self.assertEqual(self.admit(request, 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        self.observe('r2', 10)
        # Same 2-success/2-outstanding input: the full remaining quota must cover
        # every outstanding request before the owner may step up early.
        stepped = self.advance(at=11)
        self.assertEqual((stepped['status'], stepped['early'], stepped['stage']),
                         ('stage_activated', True, 2))
        stage_one = self.stage(1)
        self.assertEqual((stage_one['state'], stage_one['reserved'], stage_one['pending']),
                         ('settled', 2, 2))
        self.assertEqual(self.admit('r5', 11)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('r6', 11)['status'], 'traffic_admitted')
        self.observe('r5', 12)
        # An eventual failure of an outstanding request is booked on the original
        # commitment, not removed from the denominator.
        self.observe('r3', 13, 'error')
        stage_one = self.stage(1)
        self.assertEqual((stage_one['state'], stage_one['failed'], stage_one['pending']),
                         ('settled', 1, 1))
        self.assertEqual(self.commitment()['state'], 'active')
        self.observe('r4', 14)
        stage_one = self.stage(1)
        self.assertEqual((stage_one['state'], stage_one['failed']), ('failed', 1))
        # A bad result in the live stage still halts everything, even within budget.
        halted = self.observe('r6', 15, 'timeout')
        self.assertEqual(halted['ramp'], 'ramp_failed')
        self.assert_open_circuit(3)
        self.assert_replayed()

    def test_loss_budget_rejects_early_step_up_when_coverage_is_short_then_honours_coverage(self):
        self.reopen(mode='loss_budget', loss_budget=1, stages=((4, 4, 6), (4, 4, 6)))
        for request in ('r1', 'r2', 'r3', 'r4'):
            self.assertEqual(self.admit(request, 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        self.observe('r2', 10)
        # Budget 1 cannot cover the two outstanding requests: no early step-up,
        # and the stage remains live instead of being silently declared healthy.
        self.assertEqual(self.advance(at=11)['code'], 'ramp_budget_insufficient')
        self.assertEqual(self.stage()['state'], 'active')
        self.observe('r3', 12, 'timeout')
        self.assertEqual(self.commitment()['state'], 'failed')
        # Re-recovery on fresh evidence, this time with enough reserved coverage.
        record_vote(self.act, 'cov-one', 'north', 17)
        record_vote(self.act, 'cov-two', 'south', 18)
        self.act('evidence.capture', route=ROUTE, case_id='cov',
                 tickets=['cov-one', 'cov-two'], at=19)
        grant(self.act, 'general', 'grant-2', 19)
        self.plan('ramp-2', 19, mode='loss_budget', loss_budget=2,
                  stages=((2, 2, 6), (2, 2, 6)))
        again = self.act('recovery.decide', case_id='cov', grant_id='grant-2',
                         operator='lead', at=19, commitment_id='ramp-2')
        self.assertEqual((again['status'], again['new_epoch']), ('general_reopened', 4))
        self.assertEqual(self.admit('c1', 20)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('c2', 20)['status'], 'traffic_admitted')
        self.observe('c1', 21)
        # One outstanding request is fully covered by the remaining budget.
        self.assertEqual(self.advance('ramp-2', at=22)['status'], 'stage_activated')
        covered = self.observe('c2', 23, 'error')
        self.assertNotIn('ramp', covered)
        settled_stage = self.stage(1)
        self.assertEqual((settled_stage['state'], settled_stage['failed']), ('failed', 1))
        self.assertEqual((self.commitment()['state'], self.status()['total_failed']),
                         ('active', 1))
        self.assert_replayed()

    def test_total_loss_ceiling_trips_when_covered_failures_exceed_budget(self):
        # Budget of one: one outstanding request may be reserved; its failure stays
        # inside the ceiling. A second uncovered failure then crosses it.
        self.reopen(mode='loss_budget', loss_budget=1, stages=((2, 2, 6), (3, 3, 6)))
        self.assertEqual(self.admit('r1', 9)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('r2', 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        # The single outstanding request fits the budget of one: early step-up.
        self.assertEqual(self.advance(at=11)['status'], 'stage_activated')
        # The covered failure is absorbed (cumulative failures 1 == budget 1).
        covered = self.observe('r2', 12, 'error')
        self.assertNotIn('ramp', covered)
        settled = self.stage(1)
        self.assertEqual((settled['state'], settled['failed'], settled['reserved']),
                         ('failed', 1, 0))
        # The next stage admits fresh traffic; a bad result there is an uncovered
        # failure that also pushes cumulative failures (2) past the total ceiling (1).
        self.assertEqual(self.admit('r5', 13)['status'], 'traffic_admitted')
        breach = self.observe('r5', 14, 'error')
        self.assertEqual(breach['ramp'], 'ramp_failed')
        self.assertEqual(self.commitment()['fail_reason'], 'bad_outcome')
        self.assert_open_circuit(3)
        self.assertEqual(self.status()['total_failed'], 2)
        self.assert_replayed()

    def test_reservation_guarantees_covered_failures_never_breach_the_ceiling(self):
        # Budget two fully reserves two outstanding failures in stage one. Because
        # every early step-up requires failed + reserved <= budget as an invariant,
        # the covered failures can never push the commitment-wide total past the
        # ceiling; later uncovered work is refused up front rather than over-committed.
        self.reopen(mode='loss_budget', loss_budget=2,
                    stages=((3, 3, 6), (3, 3, 6), (2, 2, 6)))
        for request in ('a1', 'a2', 'a3'):
            self.assertEqual(self.admit(request, 9)['status'], 'traffic_admitted')
        self.observe('a1', 10)
        self.assertEqual(self.advance(at=11)['status'], 'stage_activated')
        self.observe('a2', 12, 'error')
        settled = self.observe('a3', 13, 'error')
        self.assertNotIn('ramp', settled)
        self.assertEqual((self.stage(1)['state'], self.stage(1)['failed']), ('failed', 2))
        self.assertEqual(self.commitment()['state'], 'active')
        # Stage two still admits its independently issued quota, but no further
        # loss budget remains to reserve outstanding requests for an early step-up.
        for request in ('b1', 'b2', 'b3'):
            self.assertEqual(self.admit(request, 14)['status'], 'traffic_admitted')
        self.observe('b1', 15)
        self.observe('b2', 15)
        self.assertEqual(self.advance(at=16)['code'], 'ramp_budget_insufficient')
        # Any new failure lands in the live stage and halts before it can overrun.
        breach = self.observe('b3', 17, 'timeout')
        self.assertEqual(breach['ramp'], 'ramp_failed')
        self.assertEqual(self.commitment()['fail_reason'], 'bad_outcome')
        self.assert_open_circuit(3)
        self.assertEqual(self.status()['total_failed'], 3)
        self.assert_replayed()
    # -- 3. deadline expiry stops new admission ----------------------------
    def test_stage_deadline_expiry_halts_and_in_flight_keeps_attribution(self):
        self.reopen(stages=((2, 2, 3), (2, 2, 3)))
        self.assertEqual(self.admit('r1', 8)['status'], 'traffic_admitted')
        # An explicit sweep at the deadline records the stage expiry even before
        # another request reaches the admission gate.
        swept = self.act('ramp.sweep', route=ROUTE, at=11)
        self.assertEqual((swept['status'], swept['reason'], swept['new_epoch']),
                         ('ramp_failed', 'deadline_expired', 3))
        expired = self.admit('r2', 11)
        self.assertEqual((expired['status'], expired['reason']),
                         ('traffic_blocked', 'circuit_open'))
        self.assertEqual(self.commitment()['state'], 'failed')
        self.assertEqual(self.commitment()['fail_reason'], 'deadline_expired')
        self.assert_open_circuit(3)
        # The in-flight request still completes and is attributed to the dead stage.
        late = self.observe('r1', 12, 'timeout')
        self.assertEqual(late['status'], 'late_outcome_archived')
        self.assertEqual((self.stage()['admitted'], self.stage()['failed']), (1, 1))
        self.assert_replayed()

    # -- completion restores unrestricted admission ------------------------
    def test_completed_ramp_returns_to_unrestricted_admission(self):
        self.reopen(stages=((2, 2, 6),))
        self.assertEqual(self.admit('r1', 9)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('r2', 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        self.observe('r2', 10)
        done = self.advance(at=11)
        self.assertEqual(done['status'], 'ramp_completed')
        self.assertEqual(self.commitment()['state'], 'completed')
        self.assertEqual(self.admit('free-1', 11)['status'], 'traffic_admitted')
        self.assertEqual(self.admit('free-2', 12)['status'], 'traffic_admitted')
        self.assert_replayed()

    # -- authority and shape ----------------------------------------------
    def test_plan_requires_release_authority_open_incident_and_at_most_three_stages(self):
        wrong = self.act('ramp.plan', route=ROUTE, commitment_id='bad', operator='lead',
                         authority='maintenance-controller', at=8, mode='full_batch',
                         loss_budget=0, stages=[{'quota': 4, 'inflight_cap': 2, 'ttl': 6}])
        self.assertEqual(wrong['code'], 'authority_mismatch')
        oversized = self.act('ramp.plan', route=ROUTE, commitment_id='big', operator='lead',
                             authority='release-controller', at=8, mode='full_batch',
                             loss_budget=0,
                             stages=[{'quota': 2, 'inflight_cap': 1, 'ttl': 6}] * 4)
        self.assertEqual(oversized['code'], 'invalid_field')
        cap = self.act('ramp.plan', route=ROUTE, commitment_id='cap', operator='lead',
                       authority='release-controller', at=8, mode='full_batch', loss_budget=0,
                       stages=[{'quota': 2, 'inflight_cap': 3, 'ttl': 6}])
        self.assertEqual(cap['code'], 'invalid_field')
        self.reopen(stages=((2, 1, 6),))
        self.assertEqual(self.admit('ramp-bound', 9)['status'], 'traffic_admitted')
        self.assert_replayed()

    def test_general_decision_without_commitment_is_rejected(self):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        self.act('evidence.capture', route=ROUTE, case_id='case', tickets=['two', 'one'], at=8)
        grant(self.act, 'general', 'release', 8)
        rejected = self.act('recovery.decide', case_id='case', grant_id='release',
                            operator='lead', at=8)
        self.assertEqual(rejected['code'], 'ramp_required')
        self.assertEqual(self.admit('during-incident', 9)['status'], 'traffic_blocked')
        self.assert_replayed()

    # -- 4. failed stage stops admission; re-recovery needs fresh evidence --
    # -- and old-generation completions stay isolated ----------------------
    def test_failure_halts_admission_and_re_recovery_needs_new_evidence_with_fresh_quota(self):
        self.reopen(stages=((4, 4, 6), (4, 4, 6)))
        for request in ('r1', 'r2', 'r3', 'r4'):
            self.assertEqual(self.admit(request, 9)['status'], 'traffic_admitted')
        self.observe('r1', 10)
        self.observe('r2', 10)
        self.observe('r3', 14, 'timeout')
        self.assert_open_circuit(3)
        # An old-generation request still in flight keeps its original attribution.
        self.assertEqual((self.stage()['succeeded'], self.stage()['failed']), (2, 1))
        # The original authorization and quota cannot be reset or reused: the old
        # case belongs to the superseded incident, and the grant is consumed.
        old = self.act('recovery.decide', case_id='case', grant_id='release',
                       operator='lead', at=16, commitment_id='ramp')
        self.assertEqual(old['code'], 'incident_superseded')
        self.assertEqual(self.admit('while-open', 16)['status'], 'traffic_blocked')
        # Fresh evidence of the *current* incident plus a new independently issued
        # grant and commitment backs the next recovery.
        record_vote(self.act, 'new-one', 'north', 17)
        record_vote(self.act, 'new-two', 'south', 18)
        self.assertEqual(self.act('evidence.capture', route=ROUTE, case_id='case-2',
                                  tickets=['new-one', 'new-two'], at=19)['status'], 'case_captured')
        grant(self.act, 'general', 'release-2', 19)
        self.plan('ramp-2', 19, stages=((2, 1, 6),))
        reuse = self.act('recovery.decide', case_id='case-2', grant_id='release-2',
                         operator='lead', at=19, commitment_id='ramp')
        self.assertEqual(reuse['code'], 'ramp_scope')
        again = self.act('recovery.decide', case_id='case-2', grant_id='release-2',
                         operator='lead', at=19, commitment_id='ramp-2')
        self.assertEqual(again['status'], 'general_reopened')
        self.assertEqual(again['new_epoch'], 4)
        # Fresh generation starts from a zeroed, independently issued quota.
        self.assertEqual(self.admit('n1', 20)['status'], 'traffic_admitted')
        cap = self.admit('n2', 20)
        self.assertEqual((cap['status'], cap['reason']), ('traffic_blocked', 'ramp_inflight_cap'))
        # The old-generation completion lands after the new ramp started: archived,
        # never counted in any stage of the fresh commitment.
        straggler = self.observe('r4', 21)
        self.assertEqual(straggler['status'], 'late_outcome_archived')
        self.assertEqual(straggler['epoch'], 2)
        self.assertEqual(self.stage()['admitted'], 1)
        self.assert_replayed()
