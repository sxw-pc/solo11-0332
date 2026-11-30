"""Bounded policy handoff while one incident stays open.

Old policy: 2 operators, evidence lifetime 12s.  New policy: 3 operators, 8s.
The old grant and two complete success tickets exist; one old ticket is never completed.
"""
from probe_recovery.demo import grant, record_vote, trip
from probe_recovery.policy import DEFAULT
from tests.support import DomainCase

OLD = DEFAULT
NEW = DEFAULT | {'recovery_votes': 3, 'evidence_ttl': 8, 'concurrent_probes': 4}


class OpenPolicyTransitionTests(DomainCase):
    def setUp(self):
        super().setUp()
        trip(self.act)
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        self.act('evidence.capture', route='payments', case_id='case',
                 tickets=['two', 'one'], at=8)
        grant(self.act, 'general', 'old-grant', 8)
        # An old ticket that never reaches a completed observation.
        self.act('probe.issue', route='payments', ticket='unfinished', operator='east', at=8)
        self.act('policy.define', route='payments', version=2, config=NEW)

    def transition(self, transition_id='handoff', at=9, **extra):
        return self.act('policy.transition', route='payments', transition_id=transition_id,
                        version=2, at=at, **extra)

    def carryover(self, **overrides):
        block = {'grant_id': 'old-grant', 'operator': 'lead',
                 'authority': 'release-controller', 'case_id': 'case'}
        block.update(overrides)
        return block

    def activate(self, at=9):
        return self.act('policy.activate', route='payments', version=2, at=at)

    def decide(self, grant_id='old-grant', case_id='case', at=10, operator='lead'):
        return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                        operator=operator, at=at)

    def mode(self):
        return tuple(self.db.execute('SELECT mode, epoch, active_policy FROM routes').fetchone())

    def test_handoff_keeps_the_same_incident_and_all_bad_outcomes(self):
        before = [tuple(row) for row in self.db.execute('SELECT * FROM incidents')]
        sealed = self.transition(carryover=self.carryover())
        self.assertEqual(sealed['status'], 'policy_handoff_sealed')
        self.assertEqual(self.activate()['status'], 'policy_activated')
        # Still the same open incident, same epoch, with no healthy generation in between.
        self.assertEqual(self.mode(), ('open', 1, 2))
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT * FROM incidents')], before)
        opened = self.decide(at=10)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(opened['new_epoch'], 2)
        # Every bad result that already happened survives the switch, in its original epoch.
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM traffic_outcomes WHERE outcome!='success' AND epoch=1").fetchone()[0], 2)
        self.assertEqual(self.db.execute(
            'SELECT trigger_evaluation FROM incidents WHERE epoch=1').fetchone()[0], 'failed-window')
        self.assert_replayed()

    def test_old_version_and_incident_identity_are_tracked_separately(self):
        sealed = self.transition(carryover=self.carryover())
        self.assertEqual((sealed['from_version'], sealed['incident_epoch']), (1, 1))
        self.assertEqual(self.mode(), ('open', 1, 1))
        self.activate()
        self.assertEqual(self.mode(), ('open', 1, 2))
        # The switch is recorded against incident epoch 1 without fabricating a new epoch.
        self.assertEqual(tuple(self.db.execute(
            'SELECT incident_epoch, to_version FROM policy_transitions').fetchone()), (1, 2))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM transition_receipts WHERE receipt='activate:handoff'").fetchone()[0], 1)
        # The version moved; the incident identity did not.
        self.assertEqual(self.db.execute(
            'SELECT count(*) FROM incidents WHERE epoch=1 AND resolved_at IS NULL').fetchone()[0], 1)
        self.assert_replayed()

    def test_complete_old_commitment_and_unfinished_ticket_are_distinct(self):
        sealed = self.transition(carryover=self.carryover())
        self.assertEqual([vote['ticket'] for vote in sealed['carryover']['votes']], ['one', 'two'])
        self.activate()
        # The unfinished ticket names no vote and cannot be spliced into a new case.
        self.assertEqual(self.act('evidence.capture', route='payments', case_id='splice',
                                  tickets=['unfinished'], at=10)['code'], 'unknown_record')
        self.act('probe.complete', ticket='unfinished', operator='east', at=10, outcome='success')
        self.assertEqual(self.act('evidence.capture', route='payments', case_id='splice',
                                  tickets=['unfinished'], at=10)['code'], 'old_contract_ticket')
        self.assertEqual(self.act('evidence.capture', route='payments', case_id='splice',
                                  tickets=['one', 'two'], at=10)['code'], 'old_contract_ticket')
        # Only the frozen commitment may reopen on the old evidence, once.
        self.assertEqual(self.decide(at=10)['status'], 'general_reopened')
        self.assertEqual(self.decide(at=10)['status'], 'rejected')
        self.assert_replayed()

    def test_new_bad_ticket_vetoes_carried_evidence_after_activation(self):
        self.transition(carryover=self.carryover())
        self.activate()
        record_vote(self.act, 'new-bad', 'west', 10, outcome='timeout')
        vetoed = self.decide(at=11)
        self.assertEqual(vetoed['code'], 'invalidated_vote')
        self.assertEqual(self.mode()[0], 'open')
        # Nothing was consumed by the rejected attempt; it stays bound until a clean moment.
        self.assertIsNone(self.db.execute(
            'SELECT closed_at FROM carryover_grants').fetchone()[0])
        self.assert_replayed()

    def test_old_authorization_cannot_open_the_incident_twice(self):
        self.transition(carryover=self.carryover())
        self.activate()
        self.assertEqual(self.decide(at=10)['status'], 'general_reopened')
        self.assertEqual(self.mode()[0], 'general')
        again = self.decide(at=11)
        self.assertEqual(again['code'], 'incident_superseded')
        self.assertEqual(self.db.execute('SELECT count(*) FROM general_openings').fetchone()[0], 1)
        self.assert_replayed()

    def test_reevidence_default_rejects_old_grant_and_requires_a_new_contract_decision(self):
        sealed = self.transition()
        self.assertEqual(sealed['continuation'], 'reevidence')
        self.assertEqual(sealed['defaults'], 'reevidence')
        # Without a new-contract approval the handoff is not activated.
        self.assertEqual(self.activate()['code'], 'handoff_unattributed')
        grant(self.act, 'general', 'new-grant', 9)
        self.assertEqual(self.activate()['status'], 'policy_activated')
        self.assertEqual(self.decide(at=10)['code'], 'old_contract_superseded')
        # The old case is two operators; the arriving contract demands three.
        self.assertEqual(self.decide(grant_id='new-grant', at=10)['code'], 'too_few_operators')
        self.assertEqual(self.mode(), ('open', 1, 2))
        self.assert_replayed()

    def test_reevidence_route_reopens_only_with_three_fresh_operators(self):
        self.transition()
        grant(self.act, 'general', 'new-grant', 9)
        self.activate()
        self.act('probe.issue', route='payments', ticket='fresh-a', operator='a', at=10)
        self.act('probe.issue', route='payments', ticket='fresh-b', operator='b', at=10)
        self.act('probe.issue', route='payments', ticket='fresh-c', operator='c', at=10)
        for operator in 'abc':
            self.act('probe.complete', ticket=f'fresh-{operator}', operator=operator,
                     at=10, outcome='success')
        self.act('evidence.capture', route='payments', case_id='fresh',
                 tickets=['fresh-a', 'fresh-b', 'fresh-c'], at=10)
        opened = self.decide(grant_id='new-grant', case_id='fresh', at=10)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(opened['contract'], 'issued')
        self.assert_replayed()

    def test_carryover_requires_release_owner_and_live_old_grant(self):
        sealed = self.transition(carryover=self.carryover(grant_id='missing'))
        self.assertEqual(sealed['code'], 'unknown_record')
        self.assertEqual(self.transition(carryover=self.carryover(
            authority='maintenance-controller'))['code'], 'authority_mismatch')
        grant(self.act, 'general', 'expiring', 8, ttl=2)
        self.assertEqual(self.transition(carryover=self.carryover(
            grant_id='expiring'))['status'], 'policy_handoff_sealed')
        self.assert_replayed()

    def test_carryover_lifetime_is_frozen_and_bounded_before_the_switch(self):
        sealed = self.transition(carryover=self.carryover(ttl=100))
        # Votes observed at 7 under a 12s old lifetime end at 19; ttl=100 cannot extend that.
        self.assertEqual(sealed['carryover']['expires_at'], 19)
        self.activate()
        self.assertEqual(self.decide(at=19)['code'], 'grant_closed')
        self.assertEqual(self.mode()[0], 'open')
        self.assertEqual(self.decide(at=12)['status'], 'general_reopened')
        self.assert_replayed()

    def test_incomplete_case_cannot_be_frozen_as_a_promise(self):
        # A single-ticket case never met the old two-operator contract.
        self.act('evidence.capture', route='payments', case_id='thin', tickets=['one'], at=8)
        self.assertEqual(self.transition(carryover=self.carryover(case_id='thin'))['code'],
                         'incomplete_carryover')
        self.assert_replayed()

    def test_never_activated_handoff_does_not_unlock_and_cannot_repeat(self):
        self.transition(carryover=self.carryover())
        self.assertEqual(self.transition(transition_id='again',
                                         carryover=self.carryover())['code'],
                         'policy_transition_reused')
        # Still open on the old version until the handoff is actually activated, but the
        # pre-handoff tickets are already outside the arriving contract.
        self.assertEqual(self.mode(), ('open', 1, 1))
        self.assertEqual(self.act('evidence.capture', route='payments', case_id='late',
                                  tickets=['one'], at=9)['code'], 'old_contract_ticket')
        self.assert_replayed()

    def test_carried_evidence_cannot_open_before_the_switch_takes_effect(self):
        self.transition(carryover=self.carryover())
        early = self.decide(at=10)
        self.assertEqual(early['code'], 'handoff_inactive')
        self.assertEqual(self.mode(), ('open', 1, 1))
        self.activate()
        self.assertEqual(self.decide(at=10)['status'], 'general_reopened')
        self.assert_replayed()

    def test_activation_must_target_the_sealed_adjacent_version(self):
        self.transition(carryover=self.carryover())
        self.act('policy.define', route='payments', version=3, config=NEW)
        self.assertEqual(self.act('policy.activate', route='payments', version=3, at=9)['code'],
                         'policy_skip')
        self.assertEqual(self.activate()['status'], 'policy_activated')
        self.assert_replayed()
