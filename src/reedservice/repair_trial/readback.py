"""从预约台账汇总新旧两组曝光与到店数。

三个口径同时给出，避免把“工单所属试验组”和“档期由哪套排序产出”混为一谈：

- ``groups[arm]``：以工单首次分配为准的试验组口径（改期不换组），
  到店率 = 有到店回报的不同工单 / 有曝光的不同工单。
- ``sources``：按逐档 ``ranking_role`` 的排序出处口径，借档到店单列
  ``legacy_borrowed``，不并入新排序原生成绩。
- ``reconciliation``：被拒收的回报与幂等事实，供对账。
"""
from __future__ import annotations

from .contracts import (
    ARM_CONTROL, ARM_TREATMENT, GROUPING_RULE,
    ROLE_LEGACY_BORROWED, ROLE_LEGACY_ORDER, ROLE_REPAIR_NATIVE,
)

ARMS = (ARM_CONTROL, ARM_TREATMENT)
ROLES = (ROLE_LEGACY_ORDER, ROLE_REPAIR_NATIVE, ROLE_LEGACY_BORROWED)


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def _blank_arm():
    return {'exposure_rows': 0, 'exposed_work_orders': 0, 'exposed_slot_pairs': 0,
            'accepted_reports': 0, 'arrived_work_orders': 0, 'arrived_slot_pairs': 0,
            'arrival_rate_by_work_order': None, 'arrival_rate_by_slot': None,
            'by_role': {role: {'exposure_rows': 0, 'exposed_slot_pairs': 0,
                               'accepted_reports': 0, 'arrived_slot_pairs': 0,
                               'slot_arrival_rate': None} for role in ROLES}}


def summarize(ledger, experiment):
    groups = {arm: _blank_arm() for arm in ARMS}
    for row in ledger['exposure_arms']:
        arm = row['arm']
        if arm not in groups:
            continue
        groups[arm].update({
            'exposure_rows': row['exposure_rows'],
            'exposed_work_orders': row['exposed_work_orders'],
            'exposed_slot_pairs': row['exposed_slot_pairs']})
    for row in ledger['exposure_roles']:
        arm, role = row['arm'], row['ranking_role']
        if arm in groups and role in groups[arm]['by_role']:
            groups[arm]['by_role'][role].update(
                {'exposure_rows': row['exposure_rows'], 'exposed_slot_pairs': row['slot_pairs']})

    for row in ledger['arrival_arms']:
        arm, status = row['arm'], row['status']
        if arm not in groups:
            continue
        if status == 'accepted':
            groups[arm]['accepted_reports'] = row['reports']
            groups[arm]['arrived_work_orders'] = row['work_orders']
            groups[arm]['arrived_slot_pairs'] = row['slot_pairs']

    for row in ledger['arrival_roles']:
        arm, role = row['arm'], row['ranking_role']
        if arm in groups and role in groups[arm]['by_role']:
            cell = groups[arm]['by_role'][role]
            cell['accepted_reports'] = row['reports']
            cell['arrived_slot_pairs'] = row['slot_pairs']

    sources = {role: {'exposure_rows': 0, 'exposed_slot_pairs': 0,
                      'accepted_reports': 0, 'arrived_slot_pairs': 0,
                      'slot_arrival_rate': None} for role in ROLES}
    for arm in groups.values():
        for role, cell in arm['by_role'].items():
            bucket = sources[role]
            bucket['exposure_rows'] += cell['exposure_rows']
            bucket['exposed_slot_pairs'] += cell['exposed_slot_pairs']
            bucket['accepted_reports'] += cell['accepted_reports']
            bucket['arrived_slot_pairs'] += cell['arrived_slot_pairs']

    for arm, group in groups.items():
        group['arrival_rate_by_work_order'] = _rate(group['arrived_work_orders'],
                                                    group['exposed_work_orders'])
        group['arrival_rate_by_slot'] = _rate(group['arrived_slot_pairs'],
                                              group['exposed_slot_pairs'])
        for role, cell in group['by_role'].items():
            cell['slot_arrival_rate'] = _rate(cell['arrived_slot_pairs'], cell['exposed_slot_pairs'])
    for role, bucket in sources.items():
        bucket['slot_arrival_rate'] = _rate(bucket['arrived_slot_pairs'], bucket['exposed_slot_pairs'])

    assignments = {'control': 0, 'treatment': 0}
    assignment_details = []
    for item in ledger['assignments']:
        assignments[item['arm']] = assignments.get(item['arm'], 0) + 1
        assignment_details.append({'work_order': item['work_order'], 'arm': item['arm'],
                                   'bucket': item['bucket'], 'policy_ref': item['policy_ref'],
                                   'assigned_at': item['assigned_at'], 'first_lookup': item['first_lookup'],
                                   'revision': item['revision']})

    rejected = [{'report_id': row['report_id'], 'work_order': row['work_order'],
                 'slot_ref': row['slot_ref'], 'status': row['status'], 'arm': row['arm']}
                for row in ledger['rejected']]
    return {
        'experiment': experiment,
        'grouping_rule': GROUPING_RULE,
        'assigned_work_orders': assignments,
        'assignment_details': assignment_details,
        'groups': groups,
        'ranking_sources': sources,
        'rejected_reports': rejected,
        'rejected_count': len(rejected),
    }
