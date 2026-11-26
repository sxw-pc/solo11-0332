import copy
import json

from probe_recovery.demo import scenario
from probe_recovery.store import RuleError, tables
from tests.support import DomainCase


class JournalTests(DomainCase):
    def setUp(self):
        super().setUp()
        scenario(self.ledger)

    def test_all_projections_rebuild_from_raw(self):
        audit = self.audit_result()
        self.assertTrue(audit['verified'])
        self.assertGreater(audit['commands'], 15)
        self.assertEqual(audit['differences'], [])

    def test_deleted_business_record_detected(self):
        self.db.execute('PRAGMA foreign_keys = OFF')
        target = tables(self.db)[0]
        self.assertGreater(self.db.execute(f'DELETE FROM "{target}"').rowcount, 0)
        report = self.audit_result()
        self.assertFalse(report['verified'])
        self.assertTrue(any(item['kind'] == 'projection' and item['table'] == target
                            for item in report['differences']))

    def test_missing_command_detected_with_gap(self):
        self.db.execute('DELETE FROM command_journal WHERE seq=1')
        report = self.audit_result()
        self.assertFalse(report['verified'])
        self.assertTrue(any(item['kind'] == 'journal_gap' for item in report['differences']))

    def test_altered_archive_detected_by_recomputation(self):
        self.db.execute("UPDATE command_journal SET result='{}' WHERE seq=1")
        report = self.audit_result()
        self.assertFalse(report['verified'])
        self.assertIn({'kind': 'archived_result', 'seq': 1}, report['differences'])

    def test_missing_tail_rejection_is_detectable_without_a_projection_change(self):
        self.ledger.apply({'id': 'rejected-tail', 'op': sorted(self.ledger.handlers)[0], 'args': {}})
        previous = self.db.execute('SELECT seq FROM journal_head').fetchone()[0]
        self.db.execute('DELETE FROM command_journal WHERE seq=?', (previous,))
        report = self.audit_result()
        self.assertEqual(report['differences'], [{'kind': 'journal_head', 'entries': previous - 1}])

    def test_exact_command_retry_and_conflicting_input(self):
        entry = self.db.execute('SELECT raw, result FROM command_journal WHERE seq=1').fetchone()
        payload = json.loads(entry['raw'])
        previous = self.db.execute('SELECT count(*) FROM command_journal').fetchone()[0]
        self.assertEqual(self.ledger.apply(payload), json.loads(entry['result']))
        changed = copy.deepcopy(payload)
        changed['args']['unexpected'] = 'new input'
        with self.assertRaisesRegex(RuleError, 'different input'):
            self.ledger.apply(changed)
        self.assertEqual(self.db.execute('SELECT count(*) FROM command_journal').fetchone()[0], previous)
        self.assertTrue(self.audit_result()['verified'])
