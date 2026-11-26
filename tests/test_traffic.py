from probe_recovery.demo import trip
from probe_recovery.policy import DEFAULT
from tests.support import DomainCase


class TrafficTests(DomainCase):
    def define(self, route='payments', **changes):
        return self.act('policy.define', route=route, version=1, config=DEFAULT | changes)

    def sample(self, name, at, outcome, route='payments'):
        self.assertEqual(self.act('traffic.admit', route=route, request=name, at=at)['status'], 'traffic_admitted')
        return self.act('traffic.observe', route=route, request=name, at=at, outcome=outcome)

    def check_window(self, name, at, route='payments'):
        return self.act('traffic.evaluate', route=route, evaluation=name, at=at)

    def test_window_uses_exclusive_floor_and_route_local_outcomes(self):
        self.define()
        self.define('search')
        self.sample('expired', 1, 'error')
        self.sample('inside', 2, 'timeout')
        self.sample('good', 10, 'success')
        self.sample('same-time', 11, 'success')
        self.sample('another-route', 11, 'error', 'search')
        window = self.check_window('check', 11)
        self.assertEqual(window['status'], 'window_healthy')
        self.assertEqual((window['floor_exclusive'], window['total'], window['bad']), (1, 3, 1))
        self.assertEqual([row['request'] for row in window['evidence']], ['inside', 'good', 'same-time'])
        self.assertEqual(self.check_window('check', 11, 'search')['total'], 1)
        self.assert_replayed()

    def test_trip_threshold_is_inclusive_and_needs_minimum_samples(self):
        self.define(bad_percent=50, min_samples=4)
        for name, at, outcome in [('a', 1, 'error'), ('b', 2, 'success'), ('c', 2, 'error')]:
            self.sample(name, at, outcome)
        self.assertEqual(self.check_window('small', 2)['status'], 'insufficient_samples')
        self.sample('d', 3, 'success')
        self.assertEqual(self.check_window('equal', 3)['status'], 'circuit_opened')
        self.assertEqual(self.check_window('already', 3)['status'], 'already_open')
        self.assertEqual(self.db.execute('SELECT count(*) FROM incidents').fetchone()[0], 1)

    def test_admission_and_outcome_identity_are_immutable(self):
        trip(self.act)
        duplicate = self.act('traffic.admit', route='payments', request='p1', at=4)
        self.assertEqual(duplicate['code'], 'request_reused')
        blocked = self.act('traffic.admit', route='payments', request='denied', at=4)
        self.assertEqual(blocked['status'], 'traffic_blocked')
        invalid = self.act('traffic.observe', route='payments', request='denied', outcome='success', at=10)
        self.assertEqual(invalid['code'], 'traffic_was_blocked')
        duplicate_completion = self.act('traffic.observe', route='payments', request='p1', outcome='success', at=5)
        self.assertEqual(duplicate_completion['code'], 'outcome_already_recorded')
        self.assertEqual(self.check_window('after', 5)['total'], 3)
        self.assert_replayed()

    def test_activating_ordered_policy_isolates_late_old_epoch_completion(self):
        self.define()
        self.act('traffic.admit', route='payments', request='in-flight', at=1)
        no_skip = self.act('policy.define', route='payments', version=3, config=DEFAULT)
        self.assertEqual(no_skip['code'], 'policy_gap')
        self.act('policy.define', route='payments', version=2, config=DEFAULT | {'window': 5})
        activated = self.act('policy.activate', route='payments', version=2, at=2)
        self.assertEqual(activated['epoch'], 2)
        late = self.act('traffic.observe', route='payments', request='in-flight', outcome='error', at=3)
        self.assertEqual(late['status'], 'late_outcome_archived')
        check = self.check_window('next', 4)
        self.assertEqual((check['epoch'], check['total']), (2, 0))
        self.assert_replayed()

    def test_invalid_policy_does_not_consume_version_or_create_route(self):
        self.assertEqual(self.define(recovery_votes=2, maintenance_votes=2)['code'], 'weak_recovery')
        self.assertEqual(self.define(evidence_ttl=1)['code'], 'short_evidence')
        self.assertEqual(self.define(window=True)['code'], 'invalid_field')
        self.assertEqual(self.define()['status'], 'policy_registered')
        self.assertEqual(self.db.execute('SELECT count(*) FROM activations').fetchone()[0], 1)

    def test_open_circuit_cannot_activate_and_failed_attempt_rolls_back_clock(self):
        trip(self.act)
        self.act('policy.define', route='payments', version=2, config=DEFAULT)
        blocked = self.act('policy.activate', route='payments', version=2, at=300)
        self.assertEqual(blocked['code'], 'circuit_open')
        self.assertEqual(self.check_window('later', 4)['status'], 'already_open')
        reversed_clock = self.check_window('rewind', 3)
        self.assertEqual(reversed_clock['code'], 'clock_reversal')
        self.assert_replayed()
