from collections import Counter
import json

from ..schema import ContractError, encode, key
from .contracts import RepairTrialPolicy, active_policy, verify_policy
from .ranking import apply_control, apply_treatment

STAGE = 'repair_trial'


def apply_patch(previous, changes, revision):
    stored = {row['ref']: row for row in previous}
    failed = []
    refs = Counter(row.get('ref') for row in changes if isinstance(row, dict) and isinstance(row.get('ref'), str))
    for position, change in enumerate(changes, 1):
        try:
            if not isinstance(change, dict):
                raise ContractError('invalid_row', 'expected an object')
            reference = key(change.get('ref'), 'ref')
            if refs[reference] > 1:
                raise ContractError('duplicate_patch_key', reference)
            if change.get('delete') is True:
                if change.keys() != {'ref', 'delete'}:
                    raise ContractError('ambiguous_tombstone', reference)
                if reference not in stored:
                    raise ContractError('missing_tombstone', reference)
                del stored[reference]
                continue
            record = RepairTrialPolicy.parse(change)
            verify_policy(record, stored)
            stored[reference] = json.loads(encode(record.dump()))
        except ContractError as rejected:
            failed.append({'row': position, 'code': rejected.code, 'detail': str(rejected)})
    return [stored[ref] for ref in sorted(stored)], failed


def evaluate(frame, source):
    # 没有工单上下文的查询不进入试验，保持旧接口的原始排序与应答。
    context = frame.internal.get('trial')
    if context is None:
        return
    policy = context['policy']
    if source:
        # 以本次发布的策略行为准再校验一次，上下文里的策略来自同一份台账切片。
        policy = active_policy(source, frame.demand.at)
        frame.internal['trial']['policy'] = policy
    if context['arm'] == 'treatment':
        slots, trace = apply_treatment(frame, list(frame.service_slots), policy, context['bucket'])
    else:
        slots, trace = apply_control(frame, list(frame.service_slots), policy, context['bucket'])
    trace['assignment_reused'] = not context.get('assignment_created', True)
    frame.service_slots = slots
    frame.bench_trace['repair_trial'] = trace
    frame.bench_trace['allocation'] = (policy.experiment, context['arm'], policy.epoch)
    frame.internal['repair_trial_decision'] = {
        'experiment': policy.experiment, 'arm': context['arm'], 'trace': trace}
