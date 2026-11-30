from . import evidence, policy, ramp, recovery, tickets, traffic


SCHEMA = '\n'.join(module.SCHEMA.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ')
                   .replace('CREATE INDEX ', 'CREATE INDEX IF NOT EXISTS ')
                   for module in (policy, traffic, tickets, evidence, ramp, recovery))
HANDLERS = {
    'policy.define': policy.define,
    'policy.activate': policy.activate,
    'traffic.admit': traffic.admit,
    'traffic.observe': traffic.observe,
    'traffic.evaluate': traffic.evaluate,
    'probe.issue': tickets.issue,
    'probe.complete': tickets.complete,
    'probe.sweep': tickets.sweep,
    'evidence.capture': evidence.capture,
    'recovery.grant': recovery.grant,
    'recovery.revoke': recovery.revoke,
    'recovery.decide': recovery.decide,
    'ramp.plan': ramp.plan,
    'ramp.advance': ramp.advance,
    'ramp.sweep': ramp.sweep,
    'ramp.status': ramp.status,
}
