from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from probe_recovery.service import HANDLERS, SCHEMA
from probe_recovery.store import Ledger, audit, connect


class DomainCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'case.sqlite'
        database = connect(self.path, SCHEMA)
        self.db = database.__enter__()
        self.addCleanup(database.__exit__, None, None, None)
        self.ledger = Ledger(self.db, HANDLERS)
        self.sequence = 0

    def act(self, operation, **args):
        self.sequence += 1
        return self.ledger.apply({'id': f'command-{self.sequence}', 'op': operation, 'args': args})

    def audit_result(self):
        return audit(self.path, SCHEMA, HANDLERS)

    def assert_replayed(self):
        result = self.audit_result()
        self.assertEqual(result['differences'], [])
        self.assertTrue(result['verified'])
        self.assertEqual(result['commands'], self.sequence)
