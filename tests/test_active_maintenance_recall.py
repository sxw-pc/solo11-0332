"""Recall of an active maintenance window without confusing administration with backend work."""
from probe_recovery.demo import grant, record_vote
from probe_recovery.policy import DEFAULT
from tests.support import DomainCase


class ActiveMaintenanceRecallTests(DomainCase):
    def setUp(self):
        super().setUp()
        self.act('policy.define', route='payments', version=1,
                 config=DEFAULT | {'ticket_ttl': 8})
        for request, at, outcome in [('p1', 1, 'error'), ('p2', 2, 'success'), ('p3', 3, 'timeout')]:
            self.act('traffic.admit', route='payments', request=request, at=at)
            self.act('traffic.observe', route='payments', request=request, outcome=outcome, at=at)
        self.assertEqual(self.act('traffic.evaluate', route='payments', evaluation='failed',
                                  at=3)['status'], 'circuit_opened')
        self.votes('case-1', 6, 7)
        self.assertEqual(self.case('case-1', 8)['status'], 'case_captured')

    def votes(self, case_id, first_at, second_at):
        record_vote(self.act, f'{case_id}-north', 'north', first_at)
        record_vote(self.act, f'{case_id}-south', 'south', second_at)

    def case(self, case_id, at):
        return self.act('evidence.capture', route='payments', case_id=case_id,
                        tickets=[f'{case_id}-north', f'{case_id}-south'], at=at)

    def permit(self, grant_id, case_id, at, ttl=12):
        self.assertEqual(grant(self.act, 'maintenance', grant_id, at, ttl=ttl)['status'],
                         'grant_issued')
        return self.act('recovery.decide', case_id=case_id, grant_id=grant_id,
                        operator='lead', at=at)

    def issue(self, ticket, at, window, operator='lead'):
        return self.act('probe.issue', route='payments', ticket=ticket, operator=operator,
                        at=at, window=window)

    def complete(self, ticket, at, operator='lead', outcome='success'):
        return self.act('probe.complete', ticket=ticket, operator=operator, at=at,
                        outcome=outcome)

    def recall(self, window, at, authority='maintenance-controller'):
        return self.act('maintenance.recall', window=window, authority=authority, at=at)

    def fence(self, ticket, token, receipt, at, authority='trusted-backend'):
        return self.act('backend.fence', ticket=ticket, fence=token, receipt=receipt,
                        authority=authority, at=at)

    def stop(self, ticket, token, at):
        return self.act('probe.stop', ticket=ticket, fence=token, at=at)

    def lease(self, ticket):
        return [tuple(row) for row in self.db.execute(
            '''SELECT slot, released_at, release_kind FROM execution_leases
               WHERE ticket=? ORDER BY slot''', (ticket,))]

    def held_slots(self):
        return [row[0] for row in self.db.execute('''SELECT slot FROM execution_leases
            WHERE route='payments' AND epoch=1 AND released_at IS NULL ORDER BY slot''')]

    def state(self, ticket):
        return self.db.execute('SELECT state FROM probe_tickets WHERE ticket=?',
                               (ticket,)).fetchone()[0]

    # Acceptance 1: an issued permission can be withdrawn without rewriting its history.
    def test_recall_only_stops_the_issuer_and_keeps_the_original_grant(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.assertEqual(permit['ticket_limit'], 2)
        self.issue('held', 8, window)
        self.issue('held-2', 8, window)
        self.assertEqual(self.recall(window, 9, authority='release-controller')['code'],
                         'authority_mismatch')
        recalled = self.recall(window, 9)
        self.assertEqual(recalled['status'], 'maintenance_recalled')
        self.assertEqual(recalled['used_count'], 2)
        self.assertEqual(recalled['pending_tickets'], ['held', 'held-2'])
        # The grant keeps its issue time and the window keeps its used quota and tickets.
        grant_row = self.db.execute('SELECT * FROM recovery_grants WHERE grant_id=?',
                                    ('maint',)).fetchone()
        window_row = self.db.execute('SELECT * FROM maintenance_windows WHERE window=?',
                                     (window,)).fetchone()
        self.assertEqual(grant_row['issued_at'], 8)
        self.assertEqual(window_row['used_count'], 2)
        self.assertEqual(window_row['limit_count'], 2)
        self.assertEqual(window_row['revoked_at'], 9)
        self.assertEqual({row['ticket'] for row in self.db.execute(
            'SELECT ticket FROM probe_tickets WHERE window=?', (window,))}, {'held', 'held-2'})
        self.assertEqual([self.state(ticket) for ticket in ('held', 'held-2')],
                         ['pending', 'pending'])
        # A recalled window cannot be recalled twice, and the count is never refunded.
        self.assertEqual(self.recall(window, 10)['code'], 'window_recalled')
        self.assertEqual(self.recall(window, 13)['code'], 'window_recalled')
        # The original grant is not rewritten as never-used.
        self.assertEqual(self.act('recovery.decide', case_id='case-1', grant_id='maint',
                                  operator='lead', at=9)['code'], 'grant_closed')
        self.assert_replayed()

    def test_recall_blocks_new_issue_but_old_ticket_still_completes(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.issue('in-flight', 8, window)
        self.recall(window, 9)
        self.assertEqual(self.issue('late', 9, window)['code'], 'window_recalled')
        self.assertEqual(self.complete('in-flight', 10)['status'], 'probe_completed')
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM probe_outcomes WHERE ticket=?',
                                             ('in-flight',)).fetchone())
        self.assertEqual(self.state('in-flight'), 'completed')
        self.assertEqual(self.lease('in-flight')[0][:2], (1, 10))
        self.assertEqual(self.lease('in-flight')[0][2], 'completed')
        self.assert_replayed()

    # Acceptance 3: an administrative recall releases no slot; a real endpoint does.
    def test_recall_alone_never_moves_a_slot_and_real_endpoint_does(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.issue('held', 8, window)
        self.issue('held-2', 8, window)
        self.assertEqual(self.held_slots(), [1, 2])
        self.recall(window, 9)
        self.assertEqual(self.held_slots(), [1, 2])
        self.assertEqual([row[0] for row in self.lease('held')], [1])
        # Only a trusted backend receipt clears the endpoint; the lead cannot mint one.
        self.assertEqual(self.fence('held', 'f1', 'r1', 9, authority='lead')['code'],
                         'authority_mismatch')
        self.assertEqual(self.stop('held', 'f1', 9)['code'], 'unknown_record')
        self.fence('held', 'f1', 'r1', 9)
        stopped = self.stop('held', 'f1', 10)
        self.assertEqual((stopped['status'], stopped['slot_released']),
                         ('probe_backend_stopped', 1))
        self.assertEqual(self.complete('held', 10)['status'], 'probe_backend_stopped')
        self.assertIsNone(self.db.execute('SELECT 1 FROM probe_outcomes WHERE ticket=?',
                                          ('held',)).fetchone())
        self.assertEqual(self.held_slots(), [2])
        self.assertEqual(self.lease('held')[0][2], 'backend_stopped')
        self.assertEqual(self.stop('held', 'f1', 10)['status'], 'stop_already_applied')
        self.assertEqual(self.held_slots(), [2])
        self.assert_replayed()

    # Acceptance 4: late receipts from an old window never consume a new window's capacity.
    def test_two_windows_share_two_slots_and_old_receipts_do_not_pollute_the_new_window(self):
        first = self.permit('maint-a', 'case-1', 8)
        self.issue('a1', 9, first['window'])
        self.issue('a2', 9, first['window'])
        self.recall(first['window'], 10)
        # Case-2 evidence and permit arrive while both old tickets still execute.
        self.votes('case-2', 10, 11)
        self.case('case-2', 12)
        second = self.permit('maint-b', 'case-2', 12)
        self.assertNotEqual(second['window'], first['window'])
        self.assertEqual(self.issue('b1', 12, second['window'])['code'], 'execution_capacity')
        self.assertEqual(self.issue('b2', 12, second['window'])['code'], 'execution_capacity')
        # A fence for a1 arrives, but a1's real completion arrives too: one slot, no double take.
        self.fence('a1', 'fa1', 'r1', 12)
        self.assertEqual(self.complete('a1', 12)['status'], 'probe_completed')
        self.assertEqual(self.issue('b1', 12, second['window'])['slots'], [1])
        self.assertEqual(self.issue('b2', 12, second['window'])['code'], 'execution_capacity')
        # The now-late receipt for the completed ticket releases nothing and consumes nothing.
        self.assertEqual(self.stop('a1', 'fa1', 12)['status'], 'stale_stop')
        self.assertEqual(self.complete('a1', 12)['code'], 'probe_already_completed')
        self.assertEqual(self.lease('a1')[0][2], 'completed')
        self.assertEqual(self.held_slots(), [1, 2])
        self.assertEqual(self.issue('late-old', 12, first['window'])['code'], 'window_recalled')
        # The other old ticket is genuinely stopped at the backend: its slot changes hands.
        self.fence('a2', 'fa2', 'r2', 12)
        self.assertEqual(self.stop('a2', 'fa2', 12)['slot_released'], 2)
        self.assertEqual(self.issue('b2', 12, second['window'])['slots'], [2])
        self.assertEqual(self.issue('b3', 12, second['window'])['code'], 'maintenance_exhausted')
        self.assertEqual(self.complete('b1', 13)['status'], 'probe_completed')
        self.assertEqual(self.held_slots(), [2])
        self.assert_replayed()

    def test_local_expiry_does_not_claim_the_backend_stopped_or_frees_the_slot(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.issue('short', 8, window)
        self.issue('short-2', 8, window)
        self.recall(window, 9)
        self.assertEqual(self.act('probe.sweep', route='payments', at=13)['expired'],
                         ['short', 'short-2'])
        self.votes('case-2', 13, 14)
        self.case('case-2', 15)
        second = self.permit('maint-b', 'case-2', 15)
        # Their deadlines passed locally, but nobody proved the backend work ended.
        self.assertEqual(self.issue('b1', 15, second['window'])['code'], 'execution_capacity')
        self.assertEqual([self.state(ticket) for ticket in ('short', 'short-2')],
                         ['expired', 'expired'])
        self.assertEqual(self.complete('short', 15)['status'], 'probe_expired')
        self.assertEqual(self.lease('short')[0][2], None)
        self.assertEqual(self.held_slots(), [1, 2])
        # A trusted stop receipt for expired-but-still-running work does free it.
        self.fence('short', 'fs', 'rs', 15)
        self.assertEqual(self.stop('short', 'fs', 15)['slot_released'], 1)
        self.assertEqual(self.issue('b1', 15, second['window'])['slots'], [1])
        self.assertEqual(self.issue('b2', 15, second['window'])['code'], 'execution_capacity')
        # A window that simply ran out can no longer be recalled.
        self.assertEqual(self.recall(second['window'], 20)['code'], 'maintenance_expired')
        self.assert_replayed()

    def test_stopped_old_window_hands_slots_to_the_new_window_and_keeps_results(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.issue('a1', 9, window)
        self.issue('a2', 9, window)
        self.recall(window, 10)
        self.fence('a1', 'fa1', 'r1', 10)
        self.fence('a2', 'fa2', 'r2', 10)
        self.assertEqual(self.stop('a1', 'fa1', 10)['slot_released'], 1)
        self.assertEqual(self.stop('a2', 'fa2', 10)['slot_released'], 2)
        self.votes('case-2', 10, 11)
        self.case('case-2', 12)
        second = self.permit('maint-b', 'case-2', 12)
        self.assertEqual(self.issue('b1', 12, second['window'])['slots'], [1])
        self.assertEqual(self.issue('b2', 12, second['window'])['slots'], [2])
        # The stopped work stays archived; it never becomes a completed outcome or vote.
        self.assertEqual(self.complete('a1', 12)['status'], 'probe_backend_stopped')
        self.assertEqual(self.complete('a2', 12)['status'], 'probe_backend_stopped')
        self.assertEqual(self.db.execute('SELECT count(*) FROM probe_outcomes').fetchone()[0], 4)
        self.assertEqual(self.held_slots(), [1, 2])
        self.assert_replayed()

    def test_old_stop_receipt_cannot_touch_work_after_the_incident_is_closed(self):
        permit = self.permit('maint', 'case-1', 8)
        window = permit['window']
        self.issue('a1', 9, window)
        self.recall(window, 10)
        self.assertEqual(self.stop('not-a-ticket', 'f', 10)['code'], 'unknown_record')
        self.fence('a1', 'fa1', 'r1', 10)
        self.assertEqual(self.stop('a1', 'other', 10)['code'], 'unknown_record')
        self.votes('case-2', 10, 11)
        self.case('case-2', 12)
        grant(self.act, 'general', 'release', 12)
        self.assertEqual(self.act('recovery.decide', case_id='case-2', grant_id='release',
                                  operator='lead', at=12)['status'], 'general_reopened')
        # The superseded old ticket cannot be locally cancelled into a backend stop.
        self.assertEqual(self.stop('a1', 'fa1', 12)['code'], 'stale_stop')
        self.assertEqual(self.state('a1'), 'superseded')
        self.assertEqual(self.db.execute('SELECT count(*) FROM execution_leases',
                                         ).fetchone()[0], 1)
        # Reopening is administrative too: the still-running work keeps its physical slot.
        self.assertEqual(self.held_slots(), [1])
        self.assert_replayed()


if __name__ == '__main__':
    import unittest
    unittest.main()
