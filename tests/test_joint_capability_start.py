"""Joint dependency capability contracts: grounding, isolated startup and substitution.

The fixtures never call a real service. External seeds are judged from
independent synthetic verification records and isolated groups from bounded
synthetic calls; ordinary requests are admitted only while every dependency
slot has a currently serviceable supplier.
"""
from tests.support import DomainCase


POLICY = {
    'window': 10, 'min_samples': 3, 'bad_percent': 60, 'cooldown': 3,
    'ticket_ttl': 5, 'concurrent_probes': 4, 'maintenance_votes': 1,
    'recovery_votes': 2, 'evidence_ttl': 40, 'maintenance_ttl': 5,
    'maintenance_limit': 2,
}
AUTHORITY = 'isolation-controller'


class JointCapabilityCase(DomainCase):
    def trip(self, route):
        self.act('policy.define', route=route, version=1, config=POLICY)
        for request, at, outcome in [('r1', 1, 'error'), ('r2', 2, 'error'), ('r3', 3, 'timeout')]:
            self.act('traffic.admit', route=route, request=f'{route}-{request}', at=at)
            self.act('traffic.observe', route=route, request=f'{route}-{request}',
                     outcome=outcome, at=at)
        result = self.act('traffic.evaluate', route=route, evaluation=f'{route}-fail', at=3)
        self.assertEqual(result['status'], 'circuit_opened')

    def seed(self, name, *, outcome=None, at=1):
        self.assertEqual(self.act('seed.register', seed=name, at=0)['status'], 'seed_registered')
        if outcome is not None:
            self.act('seed.verify', seed=name, at=at, outcome=outcome)

    def contract(self, route, slots, at=4):
        return self.act('dependency.define', route=route, at=at, slots=slots)

    def recovery_votes(self, route):
        for ticket, operator, at in [('north-ticket', 'north', 6), ('south-ticket', 'south', 7)]:
            self.assertEqual(self.act('probe.issue', route=route, ticket=f'{route}-{ticket}',
                                      operator=operator, at=at)['status'], 'recovery_probe_issued')
            self.assertEqual(self.act('probe.complete', ticket=f'{route}-{ticket}',
                                      operator=operator, outcome='success', at=at + 1)['status'],
                             'probe_completed')

    def capture(self, route, case_id, at=9):
        return self.act('evidence.capture', route=route, case_id=case_id, at=at,
                        tickets=[f'{route}-north-ticket', f'{route}-south-ticket'])

    def general_grant(self, route, grant_id, at=9, ttl=40):
        return self.act('recovery.grant', route=route, grant_id=grant_id, operator='lead',
                        kind='general', authority='release-controller', at=at, ttl=ttl)

    def joint_decide(self, route, case_id, grant_id, at):
        return self.act('recovery.joint_decide', case_id=case_id, grant_id=grant_id,
                        operator='lead', at=at)

    def slice_rows(self, slice_id):
        return self.db.execute('SELECT slot, supplier_kind, supplier, basis FROM slice_supplies '
                               'WHERE slice_id=? ORDER BY slot', (slice_id,)).fetchall()


class RingWithoutSeedTests(JointCapabilityCase):
    """A depends on B, B depends on A, with no external seed anywhere."""

    def setUp(self):
        super().setUp()
        self.trip('svc-a')
        self.trip('svc-b')
        self.contract('svc-a', [{'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-b'}]}])
        self.contract('svc-b', [{'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.recovery_votes('svc-a')
        self.recovery_votes('svc-b')
        self.capture('svc-a', 'case-a')
        self.capture('svc-b', 'case-b')
        self.general_grant('svc-a', 'grant-a')
        self.general_grant('svc-b', 'grant-b')

    def test_successful_route_tickets_cannot_self_prove_an_unseeded_ring(self):
        first = self.joint_decide('svc-a', 'case-a', 'grant-a', 10)
        self.assertEqual(first['code'], 'ungrounded_dependency')
        second = self.joint_decide('svc-b', 'case-b', 'grant-b', 10)
        self.assertEqual(second['code'], 'ungrounded_dependency')
        # A graph cycle is not itself the rejection reason: no capability row,
        # no slice and no epoch change was manufactured from the tickets.
        self.assertEqual(self.db.execute('SELECT count(*) FROM joint_slices').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM route_capabilities').fetchone()[0], 0)
        self.assertEqual(tuple(self.db.execute(
            "SELECT mode, epoch FROM routes WHERE route='svc-a'").fetchone()), ('open', 1))
        # The rejected decision does not consume the grant.
        self.assertEqual(self.db.execute('SELECT closed_at FROM recovery_grants WHERE grant_id=?',
                                          ('grant-a',)).fetchone()[0], None)
        blocked = self.act('traffic.admit', route='svc-a', request='ordinary', at=11)
        self.assertEqual(blocked['status'], 'traffic_blocked')
        self.assertEqual(blocked['reason'], 'circuit_open')
        self.assert_replayed()

    def test_isolated_window_proves_the_same_ring_and_opens_it_together(self):
        wrong_authority = self.act('recovery.isolation_permit', permit_id='iso-bad',
                                   routes=['svc-a', 'svc-b'], authority='someone-else', at=10, ttl=10)
        self.assertEqual(wrong_authority['code'], 'authority_mismatch')
        permit = self.act('recovery.isolation_permit', permit_id='iso-1',
                          routes=['svc-a', 'svc-b'], authority=AUTHORITY, at=10, ttl=10)
        self.assertEqual(permit['status'], 'isolation_permit_issued')
        # The permit alone never substitutes for capability verification.
        in_window = self.act('traffic.admit', route='svc-a', request='ordinary-in-window', at=11)
        self.assertEqual(in_window['status'], 'traffic_blocked')
        self.act('recovery.isolation_verify', permit_id='iso-1', route='svc-a',
                 call_id='syn-a', operator='synthetic-bot', at=11, outcome='success')
        unproven = self.act('recovery.isolation_open', permit_id='iso-1', at=12, cases=[
            {'route': 'svc-a', 'case_id': 'case-a'}, {'route': 'svc-b', 'case_id': 'case-b'}])
        self.assertEqual(unproven['code'], 'isolation_unproven')
        self.act('recovery.isolation_verify', permit_id='iso-1', route='svc-b',
                 call_id='syn-b', operator='synthetic-bot', at=12, outcome='success')
        opened = self.act('recovery.isolation_open', permit_id='iso-1', at=13, cases=[
            {'route': 'svc-a', 'case_id': 'case-a'}, {'route': 'svc-b', 'case_id': 'case-b'}])
        self.assertEqual(opened['status'], 'isolation_group_opened')
        self.assertEqual(opened['routes'], ['svc-a', 'svc-b'])
        for member in opened['openings']:
            self.assertEqual(member['new_epoch'], 2)
            self.assertTrue(member['supplies'])
        # The frozen aspect names the same isolated permit for every supply.
        for slice_id in ('isolation:iso-1:svc-a', 'isolation:iso-1:svc-b'):
            rows = self.slice_rows(slice_id)
            self.assertTrue(rows)
            self.assertTrue(all(row['basis'] == f'isolation:iso-1:{row["supplier"]}' for row in rows))
        admitted = self.act('traffic.admit', route='svc-a', request='after-window', at=14)
        self.assertEqual(admitted['status'], 'traffic_admitted')
        reused = self.act('recovery.isolation_verify', permit_id='iso-1', route='svc-a',
                          call_id='syn-a-again', operator='synthetic-bot', at=14, outcome='success')
        self.assertEqual(reused['code'], 'isolation_window_closed')
        self.assert_replayed()

    def test_synthetic_failure_and_window_expiry_keep_the_group_closed(self):
        self.act('recovery.isolation_permit', permit_id='iso-2', routes=['svc-a', 'svc-b'],
                 authority=AUTHORITY, at=10, ttl=4)
        self.act('recovery.isolation_verify', permit_id='iso-2', route='svc-a',
                 call_id='fail-a', operator='synthetic-bot', at=11, outcome='failure')
        self.act('recovery.isolation_verify', permit_id='iso-2', route='svc-b',
                 call_id='ok-b', operator='synthetic-bot', at=11, outcome='success')
        missing = self.act('recovery.isolation_open', permit_id='iso-2', at=12, cases=[
            {'route': 'svc-a', 'case_id': 'case-a'}, {'route': 'svc-b', 'case_id': 'case-b'}])
        self.assertEqual(missing['code'], 'isolation_unproven')
        expired = self.act('recovery.isolation_open', permit_id='iso-2', at=15, cases=[
            {'route': 'svc-a', 'case_id': 'case-a'}, {'route': 'svc-b', 'case_id': 'case-b'}])
        self.assertEqual(expired['code'], 'isolation_window_closed')
        self.assertEqual(self.db.execute('SELECT count(*) FROM joint_slices').fetchone()[0], 0)
        self.assert_replayed()

    def test_isolation_cannot_borrow_a_capability_from_outside_the_group(self):
        # Fresh routes keep their contracts untouched by the shared setUp fixture.
        self.trip('svc-d')
        self.trip('svc-e')
        self.trip('svc-x')  # open incident, never part of any isolation permit
        self.contract('svc-d', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-e'}]},
            {'slot': 2, 'suppliers': [{'kind': 'route', 'ref': 'svc-x'}]}], at=5)
        self.contract('svc-e', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-d'}]}], at=5)
        self.recovery_votes('svc-d')
        self.recovery_votes('svc-e')
        self.capture('svc-d', 'case-d')
        self.capture('svc-e', 'case-e')
        self.act('recovery.isolation_permit', permit_id='iso-3', routes=['svc-d', 'svc-e'],
                 authority=AUTHORITY, at=10, ttl=10)
        for member, call in [('svc-d', 'syn-d'), ('svc-e', 'syn-e')]:
            self.act('recovery.isolation_verify', permit_id='iso-3', route=member,
                     call_id=call, operator='synthetic-bot', at=11, outcome='success')
        refused = self.act('recovery.isolation_open', permit_id='iso-3', at=12, cases=[
            {'route': 'svc-d', 'case_id': 'case-d'}, {'route': 'svc-e', 'case_id': 'case-e'}])
        self.assertEqual(refused['code'], 'ungrounded_dependency')
        self.assertEqual(self.db.execute("SELECT mode FROM routes WHERE route='svc-d'").fetchone()[0],
                         'open')
        self.assert_replayed()


class ExternalSeedTests(JointCapabilityCase):
    """A depends on external seed C or B; B depends on A."""

    def setUp(self):
        super().setUp()
        self.seed('ext-c', outcome='open')
        self.trip('svc-a')
        self.trip('svc-b')
        self.contract('svc-a', [{'slot': 1, 'suppliers': [
            {'kind': 'seed', 'ref': 'ext-c'}, {'kind': 'route', 'ref': 'svc-b'}]}])
        self.contract('svc-b', [{'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.recovery_votes('svc-a')
        self.recovery_votes('svc-b')
        self.capture('svc-a', 'case-a')
        self.capture('svc-b', 'case-b')
        self.general_grant('svc-a', 'grant-a')
        self.general_grant('svc-b', 'grant-b')

    def test_seed_grounds_a_then_b_one_member_at_a_time(self):
        # While C is open the ring has no first capability.
        self.assertEqual(self.joint_decide('svc-a', 'case-a', 'grant-a', 10)['code'],
                         'ungrounded_dependency')
        self.act('seed.verify', seed='ext-c', at=11, outcome='available')
        a_open = self.joint_decide('svc-a', 'case-a', 'grant-a', 12)
        self.assertEqual(a_open['status'], 'joint_reopened')
        self.assertEqual(a_open['supplies'], [
            {'slot': 1, 'supplier_kind': 'seed', 'supplier': 'ext-c', 'basis': 'seed:ext-c'}])
        rows = self.slice_rows(a_open['slice_id'])
        self.assertEqual([(row['supplier_kind'], row['supplier']) for row in rows],
                         [('seed', 'ext-c')])
        b_open = self.joint_decide('svc-b', 'case-b', 'grant-b', 13)
        self.assertEqual(b_open['status'], 'joint_reopened')
        self.assertEqual(b_open['supplies'], [
            {'slot': 1, 'supplier_kind': 'route', 'supplier': 'svc-a', 'basis': 'route:svc-a'}])
        # Once established, opening C does not mechanically revoke the ring:
        # A falls back onto B using capabilities that already hold.
        self.act('seed.verify', seed='ext-c', at=15, outcome='open')
        judgement = self.act('traffic.adjudicate', route='svc-a', at=16)
        self.assertEqual(judgement['status'], 'capability_admitted')
        self.assertEqual(judgement['events'], [
            {'slot': 1, 'event': 'substituted',
             'supplier': {'kind': 'route', 'ref': 'svc-b'}, 'basis': 'route:svc-b'}])
        self.assertEqual(self.act('traffic.admit', route='svc-a', request='later', at=17)['status'],
                         'traffic_admitted')
        self.assert_replayed()

    def test_general_reopening_is_refused_for_a_contracted_route(self):
        self.act('seed.verify', seed='ext-c', at=11, outcome='available')
        refused = self.act('recovery.decide', case_id='case-a', grant_id='grant-a',
                           operator='lead', at=12)
        self.assertEqual(refused['code'], 'joint_contract_required')
        self.assert_replayed()

    def test_maintenance_grant_cannot_drive_a_joint_recovery(self):
        self.act('seed.verify', seed='ext-c', at=11, outcome='available')
        self.act('recovery.grant', route='svc-a', grant_id='maint-a', operator='lead',
                 kind='maintenance', authority='maintenance-controller', at=11, ttl=20)
        refused = self.joint_decide('svc-a', 'case-a', 'maint-a', 12)
        self.assertEqual(refused['code'], 'grant_purpose')
        self.assert_replayed()


class SubstitutionFailureTests(JointCapabilityCase):
    """Already established capabilities are re-judged as suppliers open."""

    def setUp(self):
        super().setUp()
        self.seed('ext-c', outcome='available')
        self.seed('ext-d', outcome='available')
        self.trip('svc-a')
        self.trip('svc-b')
        # A has two real alternatives for its only dependency.
        self.contract('svc-a', [{'slot': 1, 'suppliers': [
            {'kind': 'seed', 'ref': 'ext-c'}, {'kind': 'seed', 'ref': 'ext-d'},
            {'kind': 'route', 'ref': 'svc-b'}]}])
        self.contract('svc-b', [{'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.recovery_votes('svc-a')
        self.recovery_votes('svc-b')
        self.capture('svc-a', 'case-a')
        self.capture('svc-b', 'case-b')
        self.general_grant('svc-a', 'grant-a')
        self.general_grant('svc-b', 'grant-b')
        self.joint_decide('svc-a', 'case-a', 'grant-a', 10)
        self.joint_decide('svc-b', 'case-b', 'grant-b', 11)

    def test_adopted_supplier_opening_rejudges_new_admissions_but_keeps_history(self):
        before = self.act('traffic.admit', route='svc-a', request='before-failure', at=12)
        self.assertEqual(before['status'], 'traffic_admitted')
        self.act('seed.verify', seed='ext-c', at=13, outcome='open')
        switched = self.act('traffic.adjudicate', route='svc-a', at=14)
        self.assertEqual(switched['status'], 'capability_admitted')
        self.assertEqual(switched['events'], [
            {'slot': 1, 'event': 'substituted',
             'supplier': {'kind': 'seed', 'ref': 'ext-d'}, 'basis': 'seed:ext-d'}])
        # New request rides the alternative; the old verdict is immutable.
        new_request = self.act('traffic.admit', route='svc-a', request='after-failure', at=15)
        self.assertEqual(new_request['status'], 'traffic_admitted')
        self.assertEqual(self.db.execute(
            "SELECT verdict FROM traffic_admissions WHERE request='before-failure'").fetchone()[0],
            'admitted')

        self.act('seed.verify', seed='ext-d', at=16, outcome='open')
        # B is still general, so the ring fallback keeps A serviceable.
        ring_fallback = self.act('traffic.adjudicate', route='svc-a', at=17)
        self.assertEqual(ring_fallback['status'], 'capability_admitted')
        self.assertEqual(ring_fallback['events'][0]['event'], 'substituted')
        self.assertEqual(ring_fallback['events'][0]['supplier'], {'kind': 'route', 'ref': 'svc-b'})

        # Re-open B's breaker: the last alternative is withdrawn and A loses all supply.
        for request, at in [('b-x', 18), ('b-y', 18), ('b-z', 19)]:
            self.act('traffic.admit', route='svc-b', request=request, at=at)
            self.act('traffic.observe', route='svc-b', request=request, outcome='error', at=at)
        self.assertEqual(self.act('traffic.evaluate', route='svc-b',
                                  evaluation='second-incident', at=20)['status'], 'circuit_opened')
        lost = self.act('traffic.adjudicate', route='svc-a', at=21)
        self.assertEqual(lost['status'], 'capability_blocked')
        self.assertEqual(lost['events'], [
            {'slot': 1, 'event': 'lost',
             'supplier': {'kind': 'route', 'ref': 'svc-b'}}])
        blocked = self.act('traffic.admit', route='svc-a', request='new-after-loss', at=22)
        self.assertEqual(blocked['status'], 'traffic_blocked')
        self.assertEqual(blocked['reason'], 'dependency_open')
        # Historical admissions are never rewritten.
        self.assertEqual(self.db.execute(
            "SELECT verdict FROM traffic_admissions WHERE request='before-failure'").fetchone()[0],
            'admitted')

        # A real seed returning restores admission without re-running recovery.
        self.act('seed.verify', seed='ext-c', at=23, outcome='available')
        restored = self.act('traffic.adjudicate', route='svc-a', at=24)
        self.assertEqual(restored['status'], 'capability_admitted')
        self.assertEqual(restored['events'], [
            {'slot': 1, 'event': 'adopted',
             'supplier': {'kind': 'seed', 'ref': 'ext-c'}, 'basis': 'seed:ext-c'}])
        self.assertEqual(self.act('traffic.admit', route='svc-a', request='recovered', at=25)['status'],
                         'traffic_admitted')
        self.assert_replayed()


class ContractValidationTests(JointCapabilityCase):
    def test_contract_limits_slots_suppliers_and_routes(self):
        self.trip('svc-a')
        too_many_slots = self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]},
            {'slot': 2, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]},
            {'slot': 3, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.assertEqual(too_many_slots['code'], 'invalid_field')
        duplicate_slot = self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]},
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.assertEqual(duplicate_slot['code'], 'invalid_field')
        duplicate_supplier = self.contract('svc-a', [
            {'slot': 1, 'suppliers': [
                {'kind': 'route', 'ref': 'svc-a'}, {'kind': 'route', 'ref': 'svc-a'}]}])
        self.assertEqual(duplicate_supplier['code'], 'invalid_field')
        unknown = self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'seed', 'ref': 'missing'}]}])
        self.assertEqual(unknown['code'], 'unknown_supplier')
        valid = self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])
        self.assertEqual(valid['status'], 'dependency_contract_defined')
        # Contracts are immutable per route.
        self.assertEqual(self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-a'}]}])['code'],
                         'contract_reused')
        self.assert_replayed()

    def test_at_most_four_routes_carry_contracts(self):
        for index in range(4):
            route = f'svc-{index}'
            self.trip(route)
            result = self.contract(route, [
                {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': route}]}])
            self.assertEqual(result['status'], 'dependency_contract_defined')
        self.trip('svc-4')
        fifth = self.contract('svc-4', [
            {'slot': 1, 'suppliers': [{'kind': 'route', 'ref': 'svc-0'}]}])
        self.assertEqual(fifth['code'], 'contract_limit')
        self.assert_replayed()

    def test_seed_verifications_are_immutable_and_latest_one_rules(self):
        self.seed('ext-c')
        self.act('seed.verify', seed='ext-c', at=5, outcome='available')
        duplicate = self.act('seed.verify', seed='ext-c', at=5, outcome='open')
        self.assertEqual(duplicate['code'], 'verification_reused')
        self.act('seed.verify', seed='ext-c', at=8, outcome='open')
        unknown = self.act('seed.verify', seed='ghost', at=9, outcome='available')
        self.assertEqual(unknown['code'], 'unknown_record')
        self.trip('svc-a')
        self.contract('svc-a', [
            {'slot': 1, 'suppliers': [{'kind': 'seed', 'ref': 'ext-c'}]}])
        blocked = self.act('traffic.adjudicate', route='svc-a', at=10)
        self.assertEqual(blocked['status'], 'capability_blocked')
        self.assert_replayed()

    def test_uncontracted_route_keeps_its_original_admission_contract(self):
        self.trip('plain')
        # No dependency rows and the admission answer stays the original shape.
        self.assertEqual(self.act('traffic.admit', route='plain', request='probe', at=4)['status'],
                         'traffic_blocked')
        self.assertNotIn('slots', self.act('traffic.adjudicate', route='plain', at=5))
        self.assert_replayed()
