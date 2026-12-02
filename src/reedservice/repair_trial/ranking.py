"""按返修表现重排档期：新排序打分、证据门槛与旧排序借档补位。"""
from __future__ import annotations

from .contracts import (
    ARM_CONTROL, ARM_TREATMENT, GROUPING_RULE,
    ROLE_LEGACY_BORROWED, ROLE_LEGACY_ORDER, ROLE_REPAIR_NATIVE,
)


def repair_basis(facts: dict, policy):
    """返回 (是否够格进入新排序, 返修表现分, 依据, 不足原因)。"""
    observed = facts.get('observed_repairs')
    closed = facts.get('closed_repairs')
    return_ratio = facts.get('return_ratio')
    if observed is None or closed is None or return_ratio is None:
        return False, None, None, 'repair_records_missing'
    if observed < policy.min_observed or closed < policy.min_closed:
        return False, None, {
            'observed_repairs': observed, 'closed_repairs': closed,
            'return_ratio': return_ratio,
            'min_observed': policy.min_observed, 'min_closed': policy.min_closed,
        }, 'repair_records_below_floor'
    closure_rate = (closed / observed) if observed > 0 else 0.0
    score = (policy.closure_weight * closure_rate
             + policy.return_weight * (1.0 - return_ratio)) / (policy.closure_weight + policy.return_weight)
    basis = {'observed_repairs': observed, 'closed_repairs': closed,
             'closure_rate': round(closure_rate, 8), 'return_ratio': return_ratio,
             'repair_score': round(score, 8),
             'min_observed': policy.min_observed, 'min_closed': policy.min_closed}
    return True, round(score, 8), basis, None


def _annotate(slot: dict, role: str, experiment: str, arm: str, repair_score=None, basis=None,
              borrow_reason=None):
    trial = {'experiment': experiment, 'arm': arm, 'role': role}
    if repair_score is not None:
        trial['repair_score'] = repair_score
    if basis is not None:
        trial['repair_basis'] = basis
    if borrow_reason is not None:
        trial['borrow_reason'] = borrow_reason
    slot['trial'] = trial
    return slot


def apply_control(frame, legacy_slots, policy, bucket):
    for slot in legacy_slots:
        _annotate(slot, ROLE_LEGACY_ORDER, policy.experiment, ARM_CONTROL)
    trace = {
        'experiment': policy.experiment, 'arm': ARM_CONTROL, 'assignment_bucket': bucket,
        'policy_ref': policy.ref, 'policy_epoch': policy.epoch,
        'ranking': 'legacy_order', 'legacy_count': len(legacy_slots),
        'displayed_refs': [slot['ref'] for slot in legacy_slots],
        'grouping_rule': GROUPING_RULE,
    }
    return legacy_slots, trace


def apply_treatment(frame, legacy_slots, policy, bucket):
    eligible = []
    short_details = []
    for slot in legacy_slots:
        entry = frame.available_benches.get(slot['ref'])
        facts = entry.repair_facts if entry is not None else slot
        sufficient, score, basis, reason = repair_basis(facts, policy)
        if sufficient:
            eligible.append((score, slot['ref'], slot, basis))
        else:
            short_details.append({'ref': slot['ref'], 'reason': reason,
                                  'observed_repairs': facts.get('observed_repairs'),
                                  'closed_repairs': facts.get('closed_repairs'),
                                  'min_observed': policy.min_observed,
                                  'min_closed': policy.min_closed})
    eligible.sort(key=lambda item: (-item[0], item[1]))
    wanted = min(policy.target_choices, len(legacy_slots))
    native = eligible[:wanted]
    native_refs = {item[1] for item in native}

    ordered = []
    native_trace = []
    for score, ref, slot, basis in native:
        _annotate(slot, ROLE_REPAIR_NATIVE, policy.experiment, ARM_TREATMENT,
                  repair_score=score, basis=basis)
        ordered.append(slot)
        native_trace.append({'ref': ref, 'repair_score': score, 'closure_rate': basis['closure_rate'],
                             'return_ratio': basis['return_ratio']})

    borrowed_trace = []
    borrowed_slots = []
    if len(native) < wanted:
        for slot in legacy_slots:  # 沿用旧排序的交付顺序挑补位档期
            if slot['ref'] in native_refs or len(ordered) >= wanted:
                continue
            detail = next((item for item in short_details if item['ref'] == slot['ref']), None)
            reason = detail['reason'] if detail else 'not_ranked_by_repair'
            _annotate(slot, ROLE_LEGACY_BORROWED, policy.experiment, ARM_TREATMENT,
                      borrow_reason=reason)
            ordered.append(slot)
            borrowed_slots.append(slot)
            borrowed_trace.append({'ref': slot['ref'], 'reason': reason,
                                   'observed_repairs': (detail or {}).get('observed_repairs'),
                                   'min_observed': policy.min_observed})

    fallback_used = bool(borrowed_slots)
    if fallback_used:
        frame.turnaround_issues['repair_evidence_shortfall'] += 1
    trace = {
        'experiment': policy.experiment, 'arm': ARM_TREATMENT, 'assignment_bucket': bucket,
        'policy_ref': policy.ref, 'policy_epoch': policy.epoch,
        'ranking': 'repair_performance', 'wanted': wanted,
        'legacy_count': len(legacy_slots),
        'native_refs': native_trace,
        'borrowed_refs': borrowed_trace,
        'shortfall': max(0, wanted - len(native)),
        'fallback_used': fallback_used,
        'fallback_reason': 'repair_records_insufficient' if fallback_used else None,
        'displayed_refs': [slot['ref'] for slot in ordered],
        'grouping_rule': GROUPING_RULE,
    }
    return ordered, trace
