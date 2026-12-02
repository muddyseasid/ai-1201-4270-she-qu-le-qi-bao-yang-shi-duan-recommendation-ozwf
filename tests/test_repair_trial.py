import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from reedservice.desk import BenchDesk
from reedservice.gateway import RequestHandler, Gateway
from reedservice.repair_trial import service as trial_service
from reedservice.repair_trial.contracts import EXPERIMENT, RepairTrialPolicy, assign_arm
from reedservice.repair_trial.ranking import repair_basis
from reedservice.repair_trial.scenario import load_json, run_repair_trial
from reedservice.schema import ContractError

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = load_json(ROOT / 'sample_data' / 'reed_bench_availability.json')
SCENARIO = load_json(ROOT / 'sample_data' / 'repair_trial.json')
TOKEN = 'reedservice-replay-local'


class TestRepairTrialRules(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.desk = BenchDesk(Path(root.name) / 'trial.sqlite3')
        self.desk.publish(SAMPLE['seed'])
        self.desk.publish(SCENARIO['policy_release'])
        self.policy = RepairTrialPolicy.parse(SCENARIO['policy_release']['operations']['repair_trial'][0])

    def demand(self, work_order=None, **overrides):
        body = json.loads(json.dumps(SAMPLE['demand']))
        if work_order is not None:
            body['work_order'] = work_order
        body.update(overrides)
        return body

    def test_assignment_is_deterministic_and_ratio_bounds(self):
        self.assertEqual(assign_arm('WO-TRIAL-NEW-1', 0.5, EXPERIMENT), ('treatment', 26))
        self.assertEqual(assign_arm('WO-TRIAL-CTL-1', 0.5), ('control', 73))
        self.assertEqual(assign_arm('WO-TRIAL-NEW-1', 0.5), assign_arm('WO-TRIAL-NEW-1', 0.5))
        self.assertEqual(assign_arm('WO-ANY', 0.0)[0], 'control')
        self.assertEqual(assign_arm('WO-ANY', 1.0)[0], 'treatment')

    def test_repair_basis_requires_record_depth_and_scores_closure(self):
        weak = {'observed_repairs': 8, 'closed_repairs': 6, 'return_ratio': 0.51}
        sufficient, score, basis, reason = repair_basis(weak, self.policy)
        self.assertFalse(sufficient)
        self.assertEqual(reason, 'repair_records_below_floor')
        strong = {'observed_repairs': 10, 'closed_repairs': 7, 'return_ratio': 0.41}
        sufficient, score, basis, reason = repair_basis(strong, self.policy)
        self.assertTrue(sufficient)
        self.assertIsNone(reason)
        self.assertAlmostEqual(score, 0.656, places=6)
        missing = {'observed_repairs': 12}
        self.assertEqual(repair_basis(missing, self.policy)[3], 'repair_records_missing')

    def test_control_keeps_legacy_order_and_marks_each_slot(self):
        result = self.desk.lookup(self.demand('WO-TRIAL-CTL-1'))
        trace = result['context']['repair_trial']
        self.assertEqual(trace['arm'], 'control')
        self.assertEqual([slot['ref'] for slot in result['result']], ['replacement-a', 'replacement-b'])
        self.assertEqual([slot['trial']['role'] for slot in result['result']],
                         ['legacy_order', 'legacy_order'])
        with self.desk.journal.transaction() as db:
            row = db.execute("SELECT arm, experiment FROM lookups WHERE id=?", (result['request'],)).fetchone()
        self.assertEqual(tuple(row), ('control', EXPERIMENT))

    def test_treatment_reorders_and_borrows_legacy_slots_when_records_short(self):
        result = self.desk.lookup(self.demand('WO-TRIAL-NEW-1'))
        trace = result['context']['repair_trial']
        self.assertEqual(trace['arm'], 'treatment')
        self.assertTrue(trace['fallback_used'])
        self.assertEqual(trace['shortfall'], 1)
        self.assertEqual([slot['ref'] for slot in result['result']],
                         ['replacement-b', 'replacement-a'])
        roles = [slot['trial']['role'] for slot in result['result']]
        self.assertEqual(roles, ['repair_native', 'legacy_borrowed'])
        native = result['result'][0]['trial']
        self.assertAlmostEqual(native['repair_score'], 0.656, places=6)
        borrowed = result['result'][1]['trial']
        self.assertEqual(borrowed['borrow_reason'], 'repair_records_below_floor')
        self.assertIn('grouping_rule', trace)
        self.assertEqual(result['reasons'].get('repair_evidence_shortfall'), 1)

    def test_reschedule_same_work_order_keeps_arm_and_records_new_exposure(self):
        first = self.desk.lookup(self.demand('WO-TRIAL-NEW-1'))
        reschedule = self.desk.lookup(self.demand('WO-TRIAL-NEW-1', at=20010,
                                                  facts={**SAMPLE['demand']['facts'],
                                                         'appointment_at': 20024}))
        self.assertEqual(first['context']['repair_trial']['arm'], 'treatment')
        self.assertEqual(reschedule['context']['repair_trial']['arm'], 'treatment')
        self.assertTrue(reschedule['context']['repair_trial']['assignment_reused'])
        self.assertGreater(reschedule['request'], first['request'])
        with self.desk.journal.transaction() as db:
            assignment = db.execute(
                'SELECT arm, first_lookup FROM trial_assignments WHERE work_order=?',
                ('WO-TRIAL-NEW-1',)).fetchone()
            exposures = db.execute(
                'SELECT COUNT(*) FROM slot_exposures WHERE work_order=?', ('WO-TRIAL-NEW-1',)).fetchone()[0]
        self.assertEqual(tuple(assignment), ('treatment', first['request']))
        self.assertEqual(exposures, 4)  # 两次展示 × 两个档期

    def test_request_without_work_order_bypasses_experiment(self):
        result = self.desk.lookup(json.loads(json.dumps(SAMPLE['demand'])))
        self.assertNotIn('repair_trial', result['context'])
        self.assertEqual([slot['ref'] for slot in result['result']], ['replacement-a', 'replacement-b'])
        with self.desk.journal.transaction() as db:
            row = db.execute('SELECT experiment, arm FROM lookups WHERE id=?',
                             (result['request'],)).fetchone()
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM slot_exposures').fetchone()[0], 0)

    def test_arrival_reconciles_displayed_slots_and_is_idempotent(self):
        lookup = self.desk.lookup(self.demand('WO-TRIAL-NEW-1'))
        body = {'report_id': 'RPT-1', 'work_order': 'WO-TRIAL-NEW-1',
                'slot_ref': 'replacement-b', 'arrived_at': 20030}
        accepted = self.desk.record_arrival(body)
        self.assertTrue(accepted['accepted'])
        self.assertEqual(accepted['ranking_role'], 'repair_native')
        retry = self.desk.record_arrival(dict(body))
        self.assertTrue(retry['replayed'])
        self.assertTrue(retry['accepted'])
        with self.desk.journal.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM arrival_reports').fetchone()[0], 1)

        unseen = self.desk.record_arrival({'report_id': 'RPT-2', 'work_order': 'WO-TRIAL-NEW-1',
                                           'slot_ref': 'replacement-c', 'arrived_at': 20031})
        self.assertEqual(unseen['status'], 'rejected_undisplayed')
        unknown_wo = self.desk.record_arrival({'report_id': 'RPT-3', 'work_order': 'WO-NOPE',
                                               'slot_ref': 'replacement-a', 'arrived_at': 20031})
        self.assertEqual(unknown_wo['status'], 'rejected_unknown_work_order')
        with self.assertRaises(ContractError) as caught:
            self.desk.record_arrival({'report_id': 'RPT-1', 'work_order': 'WO-TRIAL-NEW-1',
                                      'slot_ref': 'replacement-a', 'arrived_at': 20099})
        self.assertEqual(caught.exception.code, 'report_conflict')
        readback = self.desk.trial_readback()
        treatment = readback['groups']['treatment']
        self.assertEqual(treatment['accepted_reports'], 1)
        self.assertEqual(readback['rejected_count'], 2)

    def test_policy_patch_round_trip_and_duplicate_rejection(self):
        rows = SCENARIO['policy_release']['operations']['repair_trial']
        packed, refused = trial_service.apply_patch([], rows, 2)
        self.assertEqual(refused, [])
        self.assertEqual(len(packed), 1)
        _, refused = trial_service.apply_patch([], [rows[0], rows[0]], 2)
        self.assertEqual([item['code'] for item in refused], ['duplicate_patch_key'] * 2)
        packed, refused = trial_service.apply_patch(packed, [{'ref': rows[0]['ref'], 'delete': True}], 3)
        self.assertEqual(refused, [])
        self.assertEqual(packed, [])


class TestRepairTrialScenarioRun(TestCase):
    def test_curated_scenario_reconciles_both_arms_from_ledger(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        desk = BenchDesk(Path(root.name) / 'scenario.sqlite3')
        report = run_repair_trial(desk, SCENARIO, SAMPLE)
        failed = [check for check in report['checks'] if not check['ok']]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False, indent=2))
        self.assertTrue(report['checks_passed'])
        rb = report['readback']
        self.assertEqual(rb['assigned_work_orders'], {'control': 3, 'treatment': 1})
        self.assertEqual(rb['groups']['control']['exposure_rows'], 6)
        self.assertEqual(rb['groups']['control']['exposed_work_orders'], 3)
        self.assertAlmostEqual(rb['groups']['control']['arrival_rate_by_work_order'], 2 / 3, places=6)
        self.assertEqual(rb['groups']['control']['accepted_reports'], 2)
        self.assertEqual(rb['groups']['treatment']['exposure_rows'], 4)
        self.assertEqual(rb['groups']['treatment']['accepted_reports'], 2)
        self.assertEqual(rb['ranking_sources']['legacy_borrowed']['accepted_reports'], 1)
        self.assertEqual(report['ledger_counts'], {
            'lookups_with_experiment': 5, 'slot_exposures': 10,
            'arrival_reports': 6, 'accepted_arrivals': 4, 'rejected_arrivals': 2})


class TestRepairTrialHttpRoute(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = Path(root.name) / 'http.sqlite3'
        self.desk = BenchDesk(self.db)
        self.desk.publish(SAMPLE['seed'])
        self.desk.publish(SCENARIO['policy_release'])
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), RequestHandler)
        self.server.desk = self.desk
        self.server.gateway = Gateway(ROOT / 'configs' / 'demo-access.json')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode('utf-8'), method='POST',
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {TOKEN}'})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))

    def get(self, path):
        request = urllib.request.Request(self.base + path,
                                         headers={'Authorization': f'Bearer {TOKEN}'})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))

    def test_routes_advertise_outcomes_and_http_reconciliation(self):
        routes = {item['path'] for item in self.get('/routes')['routes']}
        self.assertIn('/api/outcomes', routes)
        body = json.loads(json.dumps(SAMPLE['demand']))
        body['work_order'] = 'WO-TRIAL-NEW-1'
        lookup = self.post('/api/book-bench', body)
        self.assertEqual(lookup['context']['repair_trial']['arm'], 'treatment')
        arrival = self.post('/api/outcomes', {
            'report_id': 'HTTP-RPT-1', 'work_order': 'WO-TRIAL-NEW-1',
            'slot_ref': 'replacement-b', 'arrived_at': 20030})
        self.assertTrue(arrival['accepted'])
        retry = self.post('/api/outcomes', {
            'report_id': 'HTTP-RPT-1', 'work_order': 'WO-TRIAL-NEW-1',
            'slot_ref': 'replacement-b', 'arrived_at': 20030})
        self.assertTrue(retry['replayed'])
        unseen = self.post('/api/outcomes', {
            'report_id': 'HTTP-RPT-2', 'work_order': 'WO-TRIAL-NEW-1',
            'slot_ref': 'replacement-c', 'arrived_at': 20031})
        self.assertEqual(unseen['status'], 'rejected_undisplayed')
        readback = self.desk.trial_readback()
        self.assertEqual(readback['groups']['treatment']['accepted_reports'], 1)
