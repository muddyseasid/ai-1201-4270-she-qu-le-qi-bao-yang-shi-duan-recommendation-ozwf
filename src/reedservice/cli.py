import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .desk import BenchDesk
from .gateway import serve
from .schema import ContractError
from .repair_trial.scenario import load_json, run_repair_trial


ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / 'sample_data' / 'reed_bench_availability.json'
TRIAL_SCENARIO = ROOT / 'sample_data' / 'repair_trial.json'
LOOKUP = 'book-bench'
EXPERIMENT = False


def read_input(path):
    if path == '-':
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding='utf-8'))


def deliver(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))


def trace_case(desk, sample):
    first = desk.publish(sample['seed'])
    normal = desk.lookup(sample['demand'])
    damaged = desk.publish(sample['change'])
    degraded = desk.lookup(sample['degraded'])
    if EXPERIMENT:
        observation = sample['feedback'] | {'exposure': degraded['request']}
        outcome = desk.feedback(observation)
    else:
        outcome = None
    receipt = desk.publish(sample['restore'])
    restored = desk.lookup(sample['recheck'])
    return {'installation': first, 'normal': normal, 'change': damaged, 'degraded': degraded,
            'feedback': outcome, 'restore': receipt, 'recheck': restored, 'journal': desk.status()}


class Console:
    def __init__(self, options):
        self.options = options

    def show(self):
        return BenchDesk(self.options.db).status()

    def sample(self):
        return BenchDesk(self.options.db).publish(read_input(self.options.sample)['seed'])

    def transact(self):
        request = read_input(self.options.input)
        store = BenchDesk(self.options.db)
        operations = {'publish':store.publish, 'lookup':store.lookup, 'arrival':store.record_arrival}
        if EXPERIMENT:
            operations['feedback'] = store.feedback
        return operations[self.options.action](request)

    def launch(self):
        server = self.options
        serve(server.host, server.port, server.db, server.gateway)

    def replay(self):
        scenario = read_input(self.options.sample)
        with TemporaryDirectory(prefix='reedservice-memory-') as directory:
            desk = BenchDesk(Path(directory,'interactive.db'))
            return trace_case(desk, scenario)

    def run_trial(self):
        scenario = load_json(Path(self.options.scenario))
        ledger_sample = load_json(ROOT / scenario['ledger_sample'])
        db_path = Path(self.options.trial_db)
        for suffix in ('', '-wal', '-shm'):
            leftover = Path(str(db_path) + suffix)
            if leftover.exists():
                leftover.unlink()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        desk = BenchDesk(db_path)
        report = run_repair_trial(desk, scenario, ledger_sample)
        report_path = Path(self.options.report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True,
                                           indent=2, allow_nan=False), encoding='utf-8')
        if not report['checks_passed']:
            failed = [check['check'] for check in report['checks'] if not check['ok']]
            raise ContractError('trial_reconciliation_failed', '; '.join(failed))
        return report

    def trial_readback(self):
        return BenchDesk(self.options.db).trial_readback()

    @classmethod
    def open(cls, args):
        index = argparse.ArgumentParser(prog='reedservice', description='社区乐器保养时段推荐')
        index.add_argument('--db', default=os.getenv('DESK_DATABASE') or 'state/reedservice.sqlite3')
        choices = index.add_subparsers(dest='command', required=True)
        shutdown = choices.add_parser('serve')
        shutdown.set_defaults(operation=cls.launch)
        shutdown.add_argument('--port', type=int, default=8000)
        shutdown.add_argument('--host', default='127.0.0.1')
        shutdown.add_argument('--gateway', default=ROOT/'configs'/'demo-access.json')
        for name, callback in [('demo',cls.replay),('seed',cls.sample),('status',cls.show),
                               ('trial-readback', cls.trial_readback)]:
            action = choices.add_parser(name)
            action.set_defaults(operation=callback)
            if name not in ('status', 'trial-readback'):
                action.add_argument('--sample', default=SAMPLES)
        trial = choices.add_parser('repair-trial', help='跑返修表现排序试验：改期、补档、回报与台账核对')
        trial.set_defaults(operation=cls.run_trial)
        trial.add_argument('--scenario', default=str(TRIAL_SCENARIO))
        trial.add_argument('--trial-db', dest='trial_db', default='state/repair-trial.sqlite3')
        trial.add_argument('--report', dest='report_path', default='state/repair-trial-report.json')
        # feedback 为脚手架时期的命令名，与 arrival 同走到店回报入口。
        commands = {'publish':'publish', LOOKUP:'lookup', 'arrival':'arrival', 'feedback':'arrival'}
        for command, code in commands.items():
            terminal = choices.add_parser(command)
            terminal.add_argument('input')
            terminal.set_defaults(operation=cls.transact, action=code)
        return cls(index.parse_args(args))


def main(argv=None):
    console = Console.open(argv)
    try:
        output = console.options.operation(console)
        if output is not None:
            deliver(output)
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as bad:
        print(json.dumps({'error': {'code': getattr(bad,'code','input_or_storage'),
                                   'detail': str(bad)}}, ensure_ascii=False), file=sys.stderr)
        return 2
