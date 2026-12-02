"""用现有台账样例执行一次返修排序试验：改期、补档、回报与对账。"""
from __future__ import annotations

import copy
import json

from ..schema import ContractError
from .contracts import EXPERIMENT


def load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def build_lookup_body(demand_template, event):
    body = copy.deepcopy(demand_template)
    body['work_order'] = event['work_order']
    if 'at' in event:
        body['at'] = event['at']
    if event.get('facts'):
        facts = copy.deepcopy(body.get('facts', {}))
        facts.update(event['facts'])
        body['facts'] = facts
    return body


def build_arrival_body(event):
    return {'report_id': event['report_id'], 'work_order': event['work_order'],
            'slot_ref': event['slot_ref'], 'arrived_at': event['arrived_at']}


def _lookup_receipt(event, result):
    trace = result.get('context', {}).get('repair_trial') or {}
    return {
        'name': event['name'], 'kind': 'lookup', 'work_order': event['work_order'],
        'request_id': result['request'], 'revision': result['revision'],
        'arm': trace.get('arm'), 'assignment_reused': trace.get('assignment_reused'),
        'ranking': trace.get('ranking'), 'wanted': trace.get('wanted'),
        'shortfall': trace.get('shortfall'), 'fallback_used': trace.get('fallback_used'),
        'fallback_reason': trace.get('fallback_reason'),
        'displayed': [{'ref': slot['ref'], 'label': slot.get('label'),
                       'role': (slot.get('trial') or {}).get('role'),
                       'repair_score': (slot.get('trial') or {}).get('repair_score'),
                       'borrow_reason': (slot.get('trial') or {}).get('borrow_reason')}
                      for slot in result['result']],
        'reasons': result.get('reasons', {}),
    }


def run_repair_trial(desk, scenario, ledger_sample):
    seed_receipt = desk.publish(ledger_sample['seed'])
    policy_receipt = desk.publish(scenario['policy_release'])
    demand_template = ledger_sample['demand']

    event_receipts = []
    for event in scenario['events']:
        kind = event['kind']
        if kind == 'lookup':
            result = desk.lookup(build_lookup_body(demand_template, event))
            event_receipts.append(_lookup_receipt(event, result))
        elif kind in ('arrival', 'arrival-retry'):
            receipt = desk.record_arrival(build_arrival_body(event))
            event_receipts.append({'name': event['name'], 'kind': kind, **receipt})
        elif kind == 'arrival-conflict':
            try:
                receipt = desk.record_arrival(build_arrival_body(event))
                event_receipts.append({'name': event['name'], 'kind': kind, 'unexpected': receipt})
            except ContractError as error:
                event_receipts.append({'name': event['name'], 'kind': kind,
                                       'error_code': error.code, 'detail': str(error)})
        else:
            raise ContractError('unknown_scenario_event', kind)

    readback = desk.trial_readback(scenario.get('experiment', EXPERIMENT))
    with desk.journal.transaction() as db:
        ledger_counts = {
            'lookups_with_experiment': db.execute(
                'SELECT COUNT(*) FROM lookups WHERE experiment IS NOT NULL').fetchone()[0],
            'slot_exposures': db.execute('SELECT COUNT(*) FROM slot_exposures').fetchone()[0],
            'arrival_reports': db.execute('SELECT COUNT(*) FROM arrival_reports').fetchone()[0],
            'accepted_arrivals': db.execute(
                "SELECT COUNT(*) FROM arrival_reports WHERE status='accepted'").fetchone()[0],
            'rejected_arrivals': db.execute(
                "SELECT COUNT(*) FROM arrival_reports WHERE status != 'accepted'").fetchone()[0],
        }

    report = {
        'experiment': scenario.get('experiment', EXPERIMENT),
        'seed_revision': seed_receipt.get('revision'),
        'policy_revision': policy_receipt.get('revision'),
        'event_receipts': event_receipts,
        'readback': readback,
        'ledger_counts': ledger_counts,
    }
    report['checks'] = verify_report(report)
    report['checks_passed'] = all(check['ok'] for check in report['checks'])
    return report


def _add(checks, name, expected, actual, *, tolerance=0.0):
    if tolerance:
        ok = isinstance(actual, (int, float)) and abs(actual - expected) <= tolerance
    else:
        ok = actual == expected
    checks.append({'check': name, 'expected': expected, 'actual': actual, 'ok': ok})


def _receipt(report, name):
    return next(item for item in report['event_receipts'] if item['name'] == name)


def verify_report(report):
    checks = []
    rb = report['readback']
    details = {item['work_order']: item for item in rb['assignment_details']}

    _add(checks, 'assign-control-ctl-1', 'control', details['WO-TRIAL-CTL-1']['arm'])
    _add(checks, 'assign-control-trial-001', 'control', details['WO-TRIAL-001']['arm'])
    _add(checks, 'assign-control-trial-003-no-show', 'control', details['WO-TRIAL-003']['arm'])
    _add(checks, 'assign-treatment-new-1', 'treatment', details['WO-TRIAL-NEW-1']['arm'])

    first = _receipt(report, 'treatment-wo-new-1-first-with-borrow-fill')
    _add(checks, 'treatment-first-arm', 'treatment', first['arm'])
    _add(checks, 'treatment-first-order', ['replacement-b', 'replacement-a'],
         [item['ref'] for item in first['displayed']])
    _add(checks, 'treatment-first-roles', ['repair_native', 'legacy_borrowed'],
         [item['role'] for item in first['displayed']])
    _add(checks, 'treatment-native-score-b', 0.656, first['displayed'][0]['repair_score'], tolerance=1e-6)
    _add(checks, 'treatment-borrow-reason', 'repair_records_below_floor',
         first['displayed'][1]['borrow_reason'])
    _add(checks, 'treatment-shortfall', 1, first['shortfall'])
    _add(checks, 'treatment-fallback-used', True, first['fallback_used'])

    reschedule = _receipt(report, 'treatment-wo-new-1-reschedule-same-arm')
    _add(checks, 'reschedule-same-arm', 'treatment', reschedule['arm'])
    _add(checks, 'reschedule-assignment-reused', True, reschedule['assignment_reused'])
    _add(checks, 'reschedule-order-stable', ['replacement-b', 'replacement-a'],
         [item['ref'] for item in reschedule['displayed']])
    _add(checks, 'reschedule-new-lookup-id', True, reschedule['request_id'] > first['request_id'])

    for name, wo in (('control-wo-ctl-1-first', 'WO-TRIAL-CTL-1'),
                     ('control-wo-trial-001-first', 'WO-TRIAL-001'),
                     ('control-wo-trial-003-exposed-but-no-arrival', 'WO-TRIAL-003')):
        item = _receipt(report, name)
        _add(checks, f'{name}-arm', 'control', item['arm'])
        _add(checks, f'{name}-order', ['replacement-a', 'replacement-b'],
             [slot['ref'] for slot in item['displayed']])
        _add(checks, f'{name}-roles', ['legacy_order', 'legacy_order'],
             [slot['role'] for slot in item['displayed']])

    retry1 = _receipt(report, 'ctrl1-same-report-retry')
    _add(checks, 'retry-001-replayed', True, retry1.get('replayed'))
    _add(checks, 'retry-001-still-accepted', True, retry1.get('accepted'))
    retry3 = _receipt(report, 'new1-native-report-retry')
    _add(checks, 'retry-003-replayed', True, retry3.get('replayed'))

    arr1 = _receipt(report, 'ctrl1-arrives-at-legacy-a')
    _add(checks, 'arrival-001-accepted', True, arr1.get('accepted'))
    _add(checks, 'arrival-001-role', 'legacy_order', arr1.get('ranking_role'))
    arr3 = _receipt(report, 'new1-arrives-at-native-repair-b')
    _add(checks, 'arrival-003-role', 'repair_native', arr3.get('ranking_role'))
    arr4 = _receipt(report, 'new1-arrives-at-borrowed-legacy-a')
    _add(checks, 'arrival-004-accepted', True, arr4.get('accepted'))
    _add(checks, 'arrival-004-borrowed-role', 'legacy_borrowed', arr4.get('ranking_role'))
    arr5 = _receipt(report, 'new1-reports-slot-it-never-saw-c')
    _add(checks, 'arrival-005-not-counted', 'rejected_undisplayed', arr5.get('status'))
    arr6 = _receipt(report, 'report-for-unknown-work-order')
    _add(checks, 'arrival-006-unknown-wo', 'rejected_unknown_work_order', arr6.get('status'))
    conflict = _receipt(report, 'same-report-id-different-content-conflicts')
    _add(checks, 'report-conflict-code', 'report_conflict', conflict.get('error_code'))

    ctl = rb['groups']['control']
    trt = rb['groups']['treatment']
    _add(checks, 'control-exposure-rows', 6, ctl['exposure_rows'])
    _add(checks, 'control-exposed-work-orders', 3, ctl['exposed_work_orders'])
    _add(checks, 'control-exposed-slot-pairs', 6, ctl['exposed_slot_pairs'])
    _add(checks, 'control-accepted-arrivals', 2, ctl['accepted_reports'])
    _add(checks, 'control-arrived-work-orders', 2, ctl['arrived_work_orders'])
    _add(checks, 'control-wo-arrival-rate', 2 / 3, ctl['arrival_rate_by_work_order'], tolerance=1e-6)
    _add(checks, 'control-slot-arrival-rate', 1 / 3, ctl['arrival_rate_by_slot'], tolerance=1e-6)

    _add(checks, 'treatment-exposure-rows', 4, trt['exposure_rows'])
    _add(checks, 'treatment-exposed-work-orders', 1, trt['exposed_work_orders'])
    _add(checks, 'treatment-exposed-slot-pairs', 2, trt['exposed_slot_pairs'])
    _add(checks, 'treatment-accepted-arrivals', 2, trt['accepted_reports'])
    _add(checks, 'treatment-arrived-work-orders', 1, trt['arrived_work_orders'])
    _add(checks, 'treatment-wo-arrival-rate', 1.0, trt['arrival_rate_by_work_order'], tolerance=1e-6)
    _add(checks, 'treatment-slot-arrival-rate', 1.0, trt['arrival_rate_by_slot'], tolerance=1e-6)

    native = trt['by_role']['repair_native']
    borrowed = trt['by_role']['legacy_borrowed']
    _add(checks, 'native-exposure-rows', 2, native['exposure_rows'])
    _add(checks, 'native-arrivals', 1, native['accepted_reports'])
    _add(checks, 'borrowed-exposure-rows', 2, borrowed['exposure_rows'])
    _add(checks, 'borrowed-arrivals-grouped-separately', 1, borrowed['accepted_reports'])

    sources = rb['ranking_sources']
    _add(checks, 'source-legacy-order-arrivals', 2, sources['legacy_order']['accepted_reports'])
    _add(checks, 'source-repair-native-arrivals', 1, sources['repair_native']['accepted_reports'])
    _add(checks, 'source-legacy-borrowed-arrivals', 1, sources['legacy_borrowed']['accepted_reports'])
    _add(checks, 'rejected-reports-count', 2, rb['rejected_count'])

    counts = report['ledger_counts']
    _add(checks, 'ledger-lookup-trial-rows', 5, counts['lookups_with_experiment'])
    _add(checks, 'ledger-slot-exposures', 10, counts['slot_exposures'])
    _add(checks, 'ledger-arrival-report-rows', 6, counts['arrival_reports'])
    _add(checks, 'ledger-accepted-arrivals', 4, counts['accepted_arrivals'])
    _add(checks, 'ledger-rejected-arrivals', 2, counts['rejected_arrivals'])
    return checks
