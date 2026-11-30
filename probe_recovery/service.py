from . import evidence, policy, recovery, tickets, traffic


SCHEMA = '\n'.join(module.SCHEMA.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ')
                   .replace('CREATE INDEX ', 'CREATE INDEX IF NOT EXISTS ')
                   for module in (policy, traffic, tickets, evidence, recovery))
HANDLERS = {
    'policy.define': policy.define,
    'policy.activate': policy.activate,
    'traffic.admit': traffic.admit,
    'traffic.observe': traffic.observe,
    'traffic.evaluate': traffic.evaluate,
    'probe.issue': tickets.issue,
    'probe.complete': tickets.complete,
    'probe.sweep': tickets.sweep,
    'maintenance.recall': tickets.recall,
    'backend.fence': tickets.fence,
    'probe.stop': tickets.stop,
    'evidence.capture': evidence.capture,
    'recovery.grant': recovery.grant,
    'recovery.revoke': recovery.revoke,
    'recovery.decide': recovery.decide,
}
