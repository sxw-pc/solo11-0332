from probe_recovery.demo import grant, plan_ramp, record_vote, trip
from tests.support import DomainCase


class RecoveryTests(DomainCase):
    def setUp(self):
        super().setUp()
        trip(self.act)

    def issue(self, ticket, at, operator='north', **extra):
        return self.act('probe.issue', route='payments', ticket=ticket, operator=operator, at=at, **extra)

    def complete(self, ticket, at, operator='north', outcome='success'):
        return self.act('probe.complete', ticket=ticket, operator=operator, at=at, outcome=outcome)

    def capture(self, case_id, tickets, at):
        return self.act('evidence.capture', route='payments', case_id=case_id, tickets=tickets, at=at)

    def plan(self, commitment_id='ramp', at=8, **extra):
        return plan_ramp(self.act, commitment_id, at, **extra)

    def decide(self, case_id, grant_id, at, operator='lead', commitment_id=None):
        if commitment_id is None:
            return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                            operator=operator, at=at)
        return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                        operator=operator, at=at, commitment_id=commitment_id)

    def reopen(self, case_id, grant_id='release', commitment_id='ramp', at=8):
        self.plan(commitment_id, at)
        return self.decide(case_id, grant_id, at, commitment_id=commitment_id)

    def healthy_case(self):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        return self.capture('case', ['two', 'one'], 8)

    def test_capacity_expiry_recovers_evidence_and_reopens_a_new_epoch(self):
        self.assertEqual(self.issue('premature', 5)['code'], 'cooldown_active')
        self.issue('lost', 6)
        self.issue('kept', 6, operator='south')
        self.assertEqual(self.issue('excess', 7)['code'], 'probe_capacity')
        self.assertEqual(self.complete('kept', 7)['code'], 'operator_mismatch')
        self.assertEqual(self.complete('kept', 7, 'south')['status'], 'probe_completed')
        self.assertEqual(self.complete('lost', 9)['status'], 'probe_expired')
        self.assertEqual(self.capture('invalid', ['lost'], 9)['code'], 'unknown_record')
        record_vote(self.act, 'replacement', 'north', 9)
        self.assertEqual(self.capture('recovered', ['kept', 'replacement'], 10)['status'], 'case_captured')
        self.issue('pending', 10)
        grant(self.act, 'general', 'release', 10)
        opened = self.reopen('recovered', 'release', 'ramp', 10)
        self.assertEqual(opened['status'], 'general_reopened')
        self.assertEqual(opened['superseded_tickets'], ['pending'])
        self.assertEqual(self.complete('pending', 11)['status'], 'probe_superseded')
        after = self.act('traffic.evaluate', route='payments', evaluation='reset', at=11)
        self.assertEqual((after['epoch'], after['total']), (2, 0))
        self.assert_replayed()

    def test_same_case_independent_grants_create_distinct_admission_outcomes(self):
        case = self.healthy_case()
        self.assertEqual(self.act('recovery.grant', route='payments', grant_id='wrong', operator='lead',
                                  kind='general', authority='maintenance-controller', at=8, ttl=8)['code'],
                         'authority_mismatch')
        grant(self.act, 'maintenance', 'maint', 8)
        grant(self.act, 'general', 'release', 8)
        maintenance = self.decide('case', 'maint', 8)
        self.assertEqual(maintenance['status'], 'maintenance_authorized')
        self.assertEqual(self.act('traffic.admit', route='payments', request='during', at=8)['status'],
                         'traffic_blocked')
        self.assertEqual(self.issue('wrong-operator', 8, window=maintenance['window'])['code'], 'maintenance_scope')
        self.assertEqual(self.issue('legit', 8, 'lead', window=maintenance['window'])['status'],
                         'maintenance_probe_issued')
        self.plan('ramp', 8)
        opening = self.decide('case', 'release', 8, commitment_id='ramp')
        self.assertEqual(opening['status'], 'general_reopened')
        self.assertEqual(opening['evidence_digest'], case['evidence_digest'])
        self.assertEqual(maintenance['evidence_digest'], case['evidence_digest'])
        self.assertEqual(self.act('traffic.admit', route='payments', request='after', at=8)['status'],
                         'traffic_admitted')
        self.assert_replayed()

    def test_adverse_probe_invalidates_captured_votes_recovery_requires_new_issues(self):
        self.healthy_case()
        grant(self.act, 'general', 'release', 8)
        record_vote(self.act, 'bad', 'north', 8, outcome='error')
        self.assertEqual(self.decide('case', 'release', 9)['code'], 'invalidated_vote')
        self.assertEqual(self.capture('old', ['one'], 9)['code'], 'invalidated_vote')
        record_vote(self.act, 'new-one', 'north', 10)
        record_vote(self.act, 'new-two', 'south', 11)
        self.assertEqual(self.capture('clean', ['new-one', 'new-two'], 12)['status'], 'case_captured')
        self.assertEqual(self.reopen('clean', 'release', 'ramp', 12)['status'], 'general_reopened')
        self.assert_replayed()

    def test_maintenance_respects_cap_expiry_and_cannot_vote(self):
        self.healthy_case()
        grant(self.act, 'maintenance', 'maint', 8, ttl=3)
        maintenance = self.decide('case', 'maint', 8)
        self.assertEqual(maintenance['expires_at'], 11)
        window = maintenance['window']
        first = self.issue('one-maint', 8, 'lead', window=window)
        self.assertEqual(first['expires_at'], 11)
        self.complete('one-maint', 9, 'lead')
        self.assertEqual(self.capture('bad-case', ['one-maint'], 9)['code'], 'vote_scope')
        self.issue('two-maint', 10, 'lead', window=window)
        self.assertEqual(self.issue('three-maint', 10, 'lead', window=window)['code'], 'maintenance_exhausted')
        self.assertEqual(self.complete('two-maint', 11, 'lead')['status'], 'probe_expired')
        self.assertEqual(self.issue('four-maint', 11, 'lead', window=window)['code'], 'maintenance_expired')
        self.assert_replayed()

    def test_distinct_operators_and_evidence_age_change_general_decision(self):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'north', 7)
        self.assertEqual(self.capture('duplicate', ['one', 'one'], 8)['code'], 'duplicate_vote')
        self.capture('single', ['one', 'two'], 8)
        grant(self.act, 'general', 'release', 8, ttl=30)
        self.plan('ramp', 8)
        self.assertEqual(self.decide('single', 'release', 8, commitment_id='ramp')['code'],
                         'too_few_operators')
        record_vote(self.act, 'three', 'south', 9)
        self.capture('later', ['one', 'three'], 10)
        self.assertEqual(self.decide('later', 'release', 19, commitment_id='ramp')['code'], 'stale_vote')
        self.assert_replayed()

    def test_revocation_and_scope_do_not_consume_valid_grant(self):
        self.healthy_case()
        grant(self.act, 'general', 'closed', 8)
        grant(self.act, 'general', 'usable', 8)
        wrong = self.act('recovery.revoke', grant_id='closed', authority='maintenance-controller', at=8)
        self.assertEqual(wrong['code'], 'authority_mismatch')
        self.assertEqual(self.act('recovery.revoke', grant_id='closed', authority='release-controller', at=8)['status'],
                         'grant_revoked')
        self.assertEqual(self.decide('case', 'closed', 8)['code'], 'grant_closed')
        self.assertEqual(self.decide('case', 'usable', 8, 'other')['code'], 'grant_scope')
        self.assertEqual(self.reopen('case', 'usable', 'ramp', 8)['status'], 'general_reopened')
        self.assert_replayed()
