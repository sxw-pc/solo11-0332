"""The payments fixture loses its breaker, gathers probes and resumes safely."""
from .policy import DEFAULT


def trip(act, route='payments'):
    act('policy.define', route=route, version=1, config=DEFAULT)
    for request, at, outcome in [('p1', 1, 'error'), ('p2', 2, 'success'), ('p3', 3, 'timeout')]:
        act('traffic.admit', route=route, request=request, at=at)
        act('traffic.observe', route=route, request=request, outcome=outcome, at=at)
    return act('traffic.evaluate', route=route, evaluation='failed-window', at=3)


def record_vote(act, ticket, operator, at, *, route='payments', outcome='success'):
    act('probe.issue', route=route, ticket=ticket, operator=operator, at=at)
    return act('probe.complete', ticket=ticket, operator=operator, outcome=outcome, at=at + 1)


def grant(act, kind, grant_id, at, *, route='payments', operator='lead', ttl=12):
    authority = {'general': 'release-controller', 'maintenance': 'maintenance-controller'}[kind]
    return act('recovery.grant', route=route, kind=kind, grant_id=grant_id,
               operator=operator, authority=authority, at=at, ttl=ttl)


def plan_ramp(act, commitment_id, at, *, route='payments', operator='lead', mode='full_batch',
              loss_budget=0, stages=((4, 2, 6), (8, 4, 8), (16, 8, 10))):
    return act('ramp.plan', route=route, commitment_id=commitment_id, operator=operator,
               authority='release-controller', at=at, mode=mode, loss_budget=loss_budget,
               stages=[{'quota': quota, 'inflight_cap': cap, 'ttl': ttl}
                       for quota, cap, ttl in stages])


def scenario(ledger):
    trace = []

    def act(op, **args):
        result = ledger.apply({'id': f'demo-{len(trace) + 1}', 'op': op, 'args': args})
        trace.append({'op': op, **result})
        return result

    trip(act)
    act('probe.issue', route='payments', ticket='too-soon', operator='north', at=5)
    act('traffic.admit', route='payments', request='regular-during-incident', at=5)
    act('probe.issue', route='payments', ticket='lost-probe', operator='north', at=6)
    act('probe.complete', ticket='lost-probe', operator='north', outcome='success', at=9)
    record_vote(act, 'check-north', 'north', 9)
    record_vote(act, 'check-south', 'south', 10)
    act('evidence.capture', route='payments', case_id='payments-recovery',
        tickets=['check-south', 'check-north'], at=11)
    grant(act, 'maintenance', 'maintenance-approval', 11)
    grant(act, 'general', 'general-approval', 11)
    plan_ramp(act, 'payments-ramp', 11)
    permit = act('recovery.decide', case_id='payments-recovery', grant_id='maintenance-approval',
                 operator='lead', at=11)
    act('probe.issue', route='payments', ticket='maintenance-1', operator='lead',
        window=permit['window'], at=11)
    act('probe.complete', ticket='maintenance-1', operator='lead', outcome='success', at=12)
    act('traffic.admit', route='payments', request='regular-during-maintenance', at=12)
    opening = act('recovery.decide', case_id='payments-recovery', grant_id='general-approval',
                  operator='lead', at=12, commitment_id='payments-ramp')
    act('traffic.admit', route='payments', request='regular-back', at=12)
    act('traffic.evaluate', route='payments', evaluation='first-new-epoch', at=12)
    return {'scenario': 'payments_recovery', 'trace': trace, 'opening': opening}
