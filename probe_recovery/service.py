from . import capability, evidence, policy, recovery, tickets, traffic


_SCHEMA_MODULES = (policy, traffic, tickets, evidence, capability, recovery)
SCHEMA = '\n'.join(module.SCHEMA.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ')
                   .replace('CREATE INDEX ', 'CREATE INDEX IF NOT EXISTS ')
                   for module in _SCHEMA_MODULES)
HANDLERS = {
    'policy.define': policy.define,
    'policy.activate': policy.activate,
    'traffic.admit': traffic.admit,
    'traffic.observe': traffic.observe,
    'traffic.evaluate': traffic.evaluate,
    'traffic.adjudicate': traffic.adjudicate,
    'probe.issue': tickets.issue,
    'probe.complete': tickets.complete,
    'probe.sweep': tickets.sweep,
    'evidence.capture': evidence.capture,
    'recovery.grant': recovery.grant,
    'recovery.revoke': recovery.revoke,
    'recovery.decide': recovery.decide,
    'recovery.joint_decide': recovery.joint_decide,
    'recovery.isolation_permit': recovery.isolation_permit,
    'recovery.isolation_verify': recovery.isolation_verify,
    'recovery.isolation_open': recovery.isolation_open,
    'dependency.define': capability.define_contract,
    'seed.register': capability.register_seed,
    'seed.verify': capability.verify_seed,
}
