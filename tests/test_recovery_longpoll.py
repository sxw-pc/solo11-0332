import json

from probe_recovery.demo import grant, record_vote, trip
from tests.support import DomainCase


class LongPollTests(DomainCase):
    def setUp(self):
        super().setUp()
        trip(self.act)

    def capture(self, case_id, tickets, at):
        return self.act('evidence.capture', route='payments', case_id=case_id, tickets=tickets, at=at)

    def case_a(self):
        record_vote(self.act, 'one', 'north', 6)
        record_vote(self.act, 'two', 'south', 7)
        return self.capture('case-a', ['one', 'two'], 8)

    def subscribe(self, subscription, case_id='case-a', purpose='general', mode='shared', **extra):
        return self.act('recovery.subscribe', subscription=subscription, case_id=case_id,
                        purpose=purpose, mode=mode, **extra)

    def poll(self, ids, budget):
        return self.act('recovery.poll', subscriptions=list(ids), budget=budget)

    def test_subscription_snapshot_and_wait_position_are_atomic(self):
        # Registration takes the business snapshot and the wait position in
        # one command transaction: earlier writes are inside the snapshot,
        # later writes are caught by the next poll, and registration itself
        # is never reported as a change.
        self.case_a()
        initial = self.subscribe('s1')
        self.assertTrue(initial['recomputed'])
        self.assertEqual(initial['evaluated_at'], 8)
        self.assertEqual(initial['valid_until'], 19)
        self.assertEqual(initial['conclusion']['reason'], 'eligible')
        steady = self.poll(['s1'], 1)
        self.assertEqual(steady['recomputes'], 0)
        self.assertEqual(steady['results'][0]['delivery'], 'shared_proof')
        self.assertFalse(steady['results'][0]['changed'])
        record_vote(self.act, 'bad', 'north', 8, outcome='error')
        woke = self.poll(['s1'], 1)
        self.assertEqual(woke['recomputes'], 1)
        self.assertTrue(woke['results'][0]['changed'])
        self.assertEqual(woke['results'][0]['conclusion']['reason'], 'invalidated_vote')
        # A subscription registered after the adverse write starts from a
        # snapshot that already contains it, reusing the proven position.
        later = self.subscribe('s2')
        self.assertFalse(later['recomputed'])
        self.assertEqual(later['conclusion']['reason'], 'invalidated_vote')
        followup = self.poll(['s2'], 1)
        self.assertEqual(followup['recomputes'], 0)
        self.assertFalse(followup['results'][0]['changed'])
        self.assert_replayed()

    def test_adverse_and_lifetime_flips_are_rejudged_not_latched(self):
        self.case_a()
        first = self.subscribe('case-a-sub')
        self.assertEqual(first['conclusion']['reason'], 'eligible')
        record_vote(self.act, 'bad', 'north', 8, outcome='error')
        vetoed = self.poll(['case-a-sub'], 1)
        self.assertEqual(vetoed['recomputes'], 1)
        self.assertEqual(vetoed['results'][0]['conclusion']['reason'], 'invalidated_vote')
        # A newer case whose success tickets were issued after the bad probe
        # is not vetoed by it, even while the bad probe is inside the window.
        record_vote(self.act, 'vb1', 'north', 10)
        record_vote(self.act, 'vb2', 'south', 11)
        self.capture('case-b', ['vb1', 'vb2'], 13)
        second = self.subscribe('case-b-sub', case_id='case-b')
        self.assertEqual(second['conclusion']['reason'], 'eligible')
        self.assertEqual(second['valid_until'], 21)
        # Logical time alone expires the old case's votes at t=19/20.
        self.act('traffic.admit', route='payments', request='tick-20', at=20)
        flipped = self.poll(['case-a-sub', 'case-b-sub'], 2)
        self.assertEqual(flipped['recomputes'], 1)
        old, newer = flipped['results']
        self.assertEqual(old['delivery'], 'recomputed')
        self.assertTrue(old['changed'])
        self.assertEqual(old['conclusion']['reason'], 'stale_vote')
        self.assertEqual(newer['delivery'], 'shared_proof')
        self.assertFalse(newer['changed'])
        # At t=21 the bad probe leaves the evidence lifetime: both positions
        # expire and must be rejudged, never served from a latched flag.
        self.act('traffic.admit', route='payments', request='tick-21', at=21)
        boundary = self.poll(['case-a-sub', 'case-b-sub'], 2)
        self.assertEqual(boundary['recomputes'], 2)
        old, newer = boundary['results']
        self.assertEqual(old['delivery'], 'recomputed')
        self.assertEqual(old['conclusion']['reason'], 'stale_vote')
        self.assertFalse(old['changed'])
        self.assertIsNone(old['valid_until'])
        self.assertEqual(newer['delivery'], 'recomputed')
        self.assertEqual(newer['conclusion']['reason'], 'eligible')
        self.assertFalse(newer['changed'])
        self.assertEqual(newer['valid_until'], 23)
        # At t=23 the newer case's own success tickets expire; the old case's
        # terminal position is covered by its proof with no recompute.
        self.act('traffic.admit', route='payments', request='tick-23', at=23)
        expired = self.poll(['case-a-sub', 'case-b-sub'], 2)
        self.assertEqual(expired['recomputes'], 1)
        old, newer = expired['results']
        self.assertEqual(old['delivery'], 'shared_proof')
        self.assertFalse(old['changed'])
        self.assertEqual(newer['delivery'], 'recomputed')
        self.assertEqual(newer['conclusion']['reason'], 'stale_vote')
        self.assertTrue(newer['changed'])
        self.assert_replayed()

    def test_unrelated_writes_neither_wake_nor_extend_the_position(self):
        self.case_a()
        initial = self.subscribe('watcher')
        position = initial['dependency_digest']
        # Another route runs a full incident cycle of its own.
        trip(self.act, route='search')
        record_vote(self.act, 'x1', 'north', 6, route='search')
        record_vote(self.act, 'x2', 'south', 7, route='search')
        self.act('evidence.capture', route='search', case_id='search-case', tickets=['x1', 'x2'], at=8)
        # Same-route writes that cannot affect the watched case's eligibility.
        self.act('traffic.admit', route='payments', request='blocked-write', at=9)
        self.act('probe.issue', route='payments', ticket='unrelated', operator='north', at=9)
        self.act('probe.complete', ticket='unrelated', operator='north', outcome='success', at=10)
        self.act('probe.sweep', route='payments', at=10)
        self.capture('case-unrelated', ['unrelated'], 10)
        grant(self.act, 'general', 'g-other', 10)
        grant(self.act, 'maintenance', 'gm', 10)
        permit = self.act('recovery.decide', case_id='case-a', grant_id='gm', operator='lead', at=10)
        self.assertEqual(permit['status'], 'maintenance_authorized')
        self.act('probe.issue', route='payments', ticket='mt', operator='lead',
                 window=permit['window'], at=10)
        self.act('probe.complete', ticket='mt', operator='lead', outcome='error', at=11)
        # Even with a zero recompute budget the proven position answers, and
        # none of the unrelated activity extended its validity bound.
        quiet = self.poll(['watcher'], 0)
        self.assertEqual(quiet['recomputes'], 0)
        entry = quiet['results'][0]
        self.assertEqual(entry['delivery'], 'shared_proof')
        self.assertFalse(entry['changed'])
        self.assertEqual(entry['conclusion']['reason'], 'eligible')
        self.assertEqual(entry['dependency_digest'], position)
        self.assertEqual(entry['valid_until'], 19)
        self.assert_replayed()

    def test_grant_revocation_and_expiry_are_tracked_dependencies(self):
        self.case_a()
        grant(self.act, 'general', 'g1', 8)
        bound = self.subscribe('bound', grant_id='g1')
        self.assertEqual(bound['conclusion']['reason'], 'eligible')
        self.assertEqual(bound['valid_until'], 19)
        self.act('recovery.revoke', grant_id='g1', authority='release-controller', at=8)
        revoked = self.poll(['bound'], 1)
        self.assertEqual(revoked['recomputes'], 1)
        self.assertTrue(revoked['results'][0]['changed'])
        self.assertEqual(revoked['results'][0]['conclusion']['reason'], 'grant_closed')
        # Grant expiry flips the conclusion through logical time alone.
        grant(self.act, 'general', 'g2', 8, ttl=3)
        expiring = self.subscribe('expiring', grant_id='g2')
        self.assertEqual(expiring['valid_until'], 11)
        grant(self.act, 'maintenance', 'gm', 8)
        mismatched = self.subscribe('mismatched', grant_id='gm')
        self.assertEqual(mismatched['code'], 'grant_scope')
        self.act('traffic.admit', route='payments', request='tick-11', at=11)
        lapsed = self.poll(['expiring'], 1)
        self.assertEqual(lapsed['recomputes'], 1)
        self.assertTrue(lapsed['results'][0]['changed'])
        self.assertEqual(lapsed['results'][0]['conclusion']['reason'], 'grant_closed')
        self.assert_replayed()

    def test_general_reopening_supersedes_watched_case(self):
        self.case_a()
        self.subscribe('watcher')
        grant(self.act, 'general', 'release', 8)
        opened = self.act('recovery.decide', case_id='case-a', grant_id='release', operator='lead', at=8)
        self.assertEqual(opened['status'], 'general_reopened')
        superseded = self.poll(['watcher'], 1)
        self.assertEqual(superseded['recomputes'], 1)
        self.assertTrue(superseded['results'][0]['changed'])
        self.assertEqual(superseded['results'][0]['conclusion']['reason'], 'incident_superseded')
        self.assertFalse(superseded['results'][0]['conclusion']['eligible'])
        # The superseded position is terminal: later polls need no recompute.
        settled = self.poll(['watcher'], 0)
        self.assertEqual(settled['recomputes'], 0)
        self.assertFalse(settled['results'][0]['changed'])
        self.assert_replayed()

    def test_shared_proof_serves_identical_batch_within_budget(self):
        self.case_a()
        first = self.subscribe('s1')
        self.assertTrue(first['recomputed'])
        for i in range(2, 101):
            self.assertFalse(self.subscribe(f's{i}')['recomputed'])
        ids = [f's{i}' for i in range(1, 101)]
        # Dependencies unchanged: one proof serves the whole batch for free.
        steady = self.poll(ids, 6)
        self.assertEqual(steady['recomputes'], 0)
        self.assertTrue(all(entry['delivery'] == 'shared_proof' for entry in steady['results']))
        self.assertTrue(all(not entry['changed'] for entry in steady['results']))
        # One adverse write invalidates the proof version; a single real
        # recompute rebuilds it and every identical subscription is served.
        record_vote(self.act, 'bad', 'north', 8, outcome='error')
        batch = self.poll(ids, 6)
        self.assertEqual(batch['recomputes'], 1)
        self.assertEqual(batch['results'][0]['delivery'], 'recomputed')
        self.assertTrue(all(entry['delivery'] == 'shared_proof' for entry in batch['results'][1:]))
        self.assertTrue(all(entry['changed'] for entry in batch['results']))
        conclusions = {json.dumps(entry['conclusion'], sort_keys=True) for entry in batch['results']}
        self.assertEqual(len(conclusions), 1)
        self.assertEqual(batch['results'][0]['conclusion']['reason'], 'invalidated_vote')
        self.assertTrue(all(entry['valid_until'] == 19 for entry in batch['results']))
        settled = self.poll(ids, 6)
        self.assertEqual(settled['recomputes'], 0)
        self.assertTrue(all(not entry['changed'] for entry in settled['results']))
        self.assert_replayed()

    def test_exclusive_batch_consumes_budget_and_defers_the_rest(self):
        self.case_a()
        for i in range(1, 101):
            self.assertTrue(self.subscribe(f'e{i}', mode='exclusive')['recomputed'])
        # An exclusive subscriber pays a full recompute on its own read
        # slice even when nothing has changed.
        calm = self.poll(['e1'], 1)
        self.assertEqual(calm['recomputes'], 1)
        self.assertFalse(calm['results'][0]['changed'])
        record_vote(self.act, 'bad', 'north', 8, outcome='error')
        ids = [f'e{i}' for i in range(1, 101)]
        batch = self.poll(ids, 6)
        self.assertEqual(batch['recomputes'], 6)
        served, waiting = batch['results'][:6], batch['results'][6:]
        self.assertTrue(all(entry['delivery'] == 'recomputed' for entry in served))
        self.assertTrue(all(entry['changed'] for entry in served))
        self.assertTrue(all(entry['conclusion']['reason'] == 'invalidated_vote' for entry in served))
        self.assertEqual(len(waiting), 94)
        self.assertTrue(all(entry['delivery'] == 'waiting' for entry in waiting))
        self.assertTrue(all(entry['conclusion'] is None for entry in waiting))
        self.assertTrue(all(entry['changed'] is None for entry in waiting))
        # The next window serves the next slice of the same batch.
        followup = self.poll(ids[6:12], 6)
        self.assertEqual(followup['recomputes'], 6)
        self.assertTrue(all(entry['changed'] for entry in followup['results']))
        self.assert_replayed()

    def test_capacity_purposes_and_validation(self):
        self.case_a()
        self.capture('case-single', ['one'], 8)
        maintenance = self.subscribe('single-maintenance', case_id='case-single', purpose='maintenance')
        self.assertTrue(maintenance['recomputed'])
        self.assertEqual(maintenance['conclusion']['reason'], 'eligible')
        general = self.subscribe('single-general', case_id='case-single', purpose='general')
        self.assertTrue(general['recomputed'])
        self.assertEqual(general['conclusion']['reason'], 'too_few_operators')
        self.assertEqual(general['conclusion']['votes'], 1)
        duplicate = self.subscribe('single-maintenance', case_id='case-single', purpose='maintenance')
        self.assertEqual(duplicate['code'], 'subscription_reused')
        self.assertEqual(self.subscribe('bad-purpose', purpose='bogus')['code'], 'invalid_field')
        self.assertEqual(self.subscribe('bad-mode', mode='bogus')['code'], 'invalid_field')
        self.assertEqual(self.subscribe('ghost', case_id='nope')['code'], 'unknown_record')
        self.assertEqual(self.poll(['single-maintenance', 'single-maintenance'], 1)['code'],
                         'duplicate_subscription')
        self.assertEqual(self.poll(['ghost'], 1)['code'], 'unknown_record')
        self.assertEqual(self.poll(['single-maintenance'], 101)['code'], 'invalid_field')
        for i in range(98):
            self.assertEqual(self.subscribe(f'fill-{i}')['status'], 'subscribed')
        self.assertEqual(self.subscribe('one-too-many')['code'], 'subscription_capacity')
        self.assert_replayed()
