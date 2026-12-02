from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import time

from .schema import ContractError, checksum, encode


DDL = '''
CREATE TABLE IF NOT EXISTS heads (id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS releases (
    revision INTEGER PRIMARY KEY, parent INTEGER NOT NULL, restored_from INTEGER,
    reason TEXT NOT NULL, published INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS profiles (
    stage TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL, rows TEXT NOT NULL,
    PRIMARY KEY (stage, revision));
CREATE TABLE IF NOT EXISTS bindings (
    release INTEGER NOT NULL REFERENCES releases(revision), stage TEXT NOT NULL, profile INTEGER NOT NULL,
    PRIMARY KEY (release, stage), FOREIGN KEY (stage, profile) REFERENCES profiles(stage, revision));
CREATE TABLE IF NOT EXISTS postings (
    stage TEXT NOT NULL, profile INTEGER NOT NULL, token TEXT NOT NULL, ref TEXT NOT NULL,
    PRIMARY KEY(stage, profile, token, ref), FOREIGN KEY (stage, profile) REFERENCES profiles(stage, revision));
CREATE TABLE IF NOT EXISTS withdrawals (
    ref TEXT PRIMARY KEY, blocked INTEGER NOT NULL CHECK (blocked IN (0, 1)), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS commands (command_id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lookups (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, revision INTEGER NOT NULL, thread TEXT,
    clue TEXT, scope TEXT NOT NULL, search_at INTEGER NOT NULL, count INTEGER NOT NULL,
    experiment TEXT, arm TEXT, outcome_epoch TEXT);
CREATE INDEX IF NOT EXISTS conversation_latest ON lookups(actor, thread, id DESC);
CREATE TABLE IF NOT EXISTS trial_assignments (
    work_order TEXT PRIMARY KEY, experiment TEXT NOT NULL, arm TEXT NOT NULL CHECK (arm IN ('control','treatment')),
    bucket INTEGER NOT NULL, policy_ref TEXT, assigned_at INTEGER NOT NULL,
    first_lookup INTEGER REFERENCES lookups(id), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS slot_exposures (
    id INTEGER PRIMARY KEY, lookup_id INTEGER NOT NULL REFERENCES lookups(id),
    work_order TEXT NOT NULL, actor TEXT NOT NULL, experiment TEXT NOT NULL, arm TEXT NOT NULL,
    revision INTEGER NOT NULL, search_at INTEGER NOT NULL, slot_ref TEXT NOT NULL,
    position INTEGER NOT NULL, ranking_role TEXT NOT NULL CHECK (ranking_role IN ('legacy_order','repair_native','legacy_borrowed')),
    repair_score REAL, UNIQUE (lookup_id, slot_ref));
CREATE INDEX IF NOT EXISTS exposure_work_order_slot ON slot_exposures(work_order, slot_ref);
CREATE INDEX IF NOT EXISTS exposure_arm_role ON slot_exposures(experiment, arm, ranking_role);
CREATE TABLE IF NOT EXISTS arrival_reports (
    report_id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT NOT NULL,
    work_order TEXT NOT NULL, slot_ref TEXT NOT NULL, arrived_at INTEGER NOT NULL,
    actor TEXT NOT NULL, received_at INTEGER NOT NULL,
    experiment TEXT, arm TEXT, ranking_role TEXT, lookup_id INTEGER REFERENCES lookups(id),
    status TEXT NOT NULL CHECK (status IN ('accepted','rejected_undisplayed','rejected_unknown_work_order')));
CREATE INDEX IF NOT EXISTS arrival_work_order ON arrival_reports(work_order);
CREATE INDEX IF NOT EXISTS arrival_arm ON arrival_reports(experiment, arm, status);



INSERT OR IGNORE INTO heads VALUES (1, 0);
INSERT OR IGNORE INTO releases VALUES (0, 0, NULL, 'initial', 0);
'''


class WorkshopRegister:
    def __init__(self, filename):
        self.filename = Path(filename)
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(DDL)

    def connect(self):
        db = sqlite3.connect(self.filename, timeout=6, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    @contextmanager
    def transaction(self, *, change=False):
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE' if change else 'BEGIN')
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    @staticmethod
    def head(db):
        return db.execute('SELECT revision FROM heads WHERE id=1').fetchone()[0]

    @staticmethod
    def read_profiles(db, release):
        return {row['stage']: (row['revision'], row['digest'], json.loads(row['rows']))
                for row in db.execute('''SELECT b.stage, p.revision, p.digest, p.rows
                                         FROM bindings b JOIN profiles p
                                           ON p.stage=b.stage AND p.revision=b.profile
                                         WHERE b.release=?''', (release,))}

    @staticmethod
    def find_refs(db, stage, profile, instrument_terms):
        if not instrument_terms:
            return set()
        markers = ','.join('?' for _ in instrument_terms)
        return {row['ref'] for row in db.execute(
            f'SELECT DISTINCT ref FROM postings WHERE stage=? AND profile=? AND token IN ({markers})',
            (stage, profile, *instrument_terms))}

    @staticmethod
    def withdrawal_refs(db):
        return {row['ref'] for row in db.execute('SELECT ref FROM withdrawals WHERE blocked=1')}

    @staticmethod
    def load_replay(db, command_id, digest):
        row = db.execute('SELECT digest, receipt FROM commands WHERE command_id=?', (command_id,)).fetchone()
        if row is None:
            return None
        if row['digest'] != digest:
            raise ContractError('command_conflict', command_id)
        return json.loads(row['receipt'])

    @staticmethod
    def build_profile(db, stage, revision, before, rows, index):
        fingerprint = checksum(rows)
        db.execute('INSERT INTO profiles VALUES (?,?,?,?)', (stage, revision, fingerprint, encode(rows)))
        if index is None:
            return fingerprint
        old_profile, prior_rows = before
        previous = {row['ref']: row for row in prior_rows}
        updated = {row['ref']: row for row in rows}
        removed = {ref for ref in previous if previous[ref] != updated.get(ref)}
        insertion = [row for ref, row in updated.items() if row != previous.get(ref)]
        if old_profile:
            db.execute('''INSERT INTO postings SELECT stage, ?, token, ref FROM postings
                          WHERE stage=? AND profile=?''', (revision, stage, old_profile))
            db.executemany('DELETE FROM postings WHERE stage=? AND profile=? AND ref=?',
                           ((stage, revision, ref) for ref in sorted(removed)))
        db.executemany('INSERT INTO postings VALUES (?,?,?,?)',
                       ((stage, revision, token, ref) for ref, token in index(insertion)))
        return fingerprint

    @staticmethod
    def commit_release(db, revision, previous_service, base, reason, bindings, withdrawals):
        created = int(time.time())
        db.execute('INSERT INTO releases VALUES (?,?,?,?,?)', (revision, previous_service, base, reason, created))
        db.executemany('INSERT INTO bindings VALUES (?,?,?)',
                       ((revision, stage, profile) for stage, profile in bindings.items()))
        db.executemany('''INSERT INTO withdrawals VALUES (?,?,?)
                          ON CONFLICT(ref) DO UPDATE SET blocked=excluded.blocked, revision=excluded.revision''',
                       ((ref, blocked, revision) for ref, blocked in withdrawals.items()))
        db.execute('UPDATE heads SET revision=? WHERE id=1', (revision,))

    @staticmethod
    def remembered(db, demand):
        if not demand.thread:
            return {}
        row = db.execute('''SELECT clue, scope, search_at FROM lookups
                            WHERE actor=? AND thread=? AND scope=? AND search_at <= ?
                            ORDER BY search_at DESC, id DESC LIMIT 1''',
                         (demand.actor, demand.thread, demand.scope, demand.at)).fetchone()
        return dict(row) if row else {}



    @staticmethod
    def record_lookup(db, demand, revision, clue, results, allocation):
        experiment, arm, epoch = allocation or (None, None, None)
        cursor = db.execute('''INSERT INTO lookups(actor, revision, thread, clue, scope, search_at, count,
                                                   experiment, arm, outcome_epoch) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                            (demand.actor, revision, demand.thread, clue if demand.thread else None, demand.scope,
                             demand.at, results, experiment, arm, epoch))
        return cursor.lastrowid

    @staticmethod
    def ensure_assignment(db, work_order, experiment, arm, bucket, policy_ref, at, revision):
        cursor = db.execute('''INSERT INTO trial_assignments
                        (work_order, experiment, arm, bucket, policy_ref, assigned_at, revision)
                      VALUES (?,?,?,?,?,?,?) ON CONFLICT(work_order) DO NOTHING''',
                   (work_order, experiment, arm, bucket, policy_ref, at, revision))
        row = db.execute('SELECT arm, bucket FROM trial_assignments WHERE work_order=?', (work_order,)).fetchone()
        return row['arm'], row['bucket'], cursor.rowcount == 1

    @staticmethod
    def set_assignment_lookup(db, work_order, lookup_id):
        db.execute('UPDATE trial_assignments SET first_lookup=? WHERE work_order=? AND first_lookup IS NULL',
                   (lookup_id, work_order))

    @staticmethod
    def assignment(db, work_order):
        row = db.execute('SELECT * FROM trial_assignments WHERE work_order=?', (work_order,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def insert_slot_exposures(db, *, lookup_id, demand, revision, experiment, arm, slots):
        rows = []
        for position, slot in enumerate(slots, 1):
            trial = slot.get('trial') or {}
            rows.append((lookup_id, demand.work_order, demand.actor, experiment, arm, revision,
                         demand.at, slot['ref'], position,
                         trial.get('role', 'legacy_order'), trial.get('repair_score')))
        db.executemany('''INSERT INTO slot_exposures
                (lookup_id, work_order, actor, experiment, arm, revision, search_at, slot_ref,
                 position, ranking_role, repair_score)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''', rows)
        return len(rows)

    @staticmethod
    def latest_exposure(db, work_order, slot_ref):
        return db.execute('''SELECT * FROM slot_exposures
                              WHERE work_order=? AND slot_ref=?
                              ORDER BY search_at DESC, id DESC LIMIT 1''',
                          (work_order, slot_ref)).fetchone()

    @staticmethod
    def load_arrival(db, report_id):
        return db.execute('SELECT digest, receipt FROM arrival_reports WHERE report_id=?',
                          (report_id,)).fetchone()

    @staticmethod
    def insert_arrival(db, *, report_id, digest, receipt, report, experiment, arm, role, lookup_id, status):
        db.execute('''INSERT INTO arrival_reports
                (report_id, digest, receipt, work_order, slot_ref, arrived_at, actor, received_at,
                 experiment, arm, ranking_role, lookup_id, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (report_id, digest, encode(receipt), report['work_order'], report['slot_ref'],
                    report['arrived_at'], report.get('actor', 'operator'), int(time.time()),
                    experiment, arm, role, lookup_id, status))

    @staticmethod
    def trial_ledger(db, experiment):
        assignments = [dict(row) for row in db.execute(
            'SELECT * FROM trial_assignments WHERE experiment=? ORDER BY assigned_at, work_order', (experiment,))]
        exposure_arms = [dict(row) for row in db.execute('''
            SELECT arm, COUNT(*) AS exposure_rows, COUNT(DISTINCT work_order) AS exposed_work_orders,
                   COUNT(DISTINCT work_order || char(1) || slot_ref) AS exposed_slot_pairs
            FROM slot_exposures WHERE experiment=? GROUP BY arm''', (experiment,))]
        exposure_roles = [dict(row) for row in db.execute('''
            SELECT arm, ranking_role, COUNT(*) AS exposure_rows,
                   COUNT(DISTINCT work_order) AS work_orders,
                   COUNT(DISTINCT work_order || char(1) || slot_ref) AS slot_pairs
            FROM slot_exposures WHERE experiment=? GROUP BY arm, ranking_role ORDER BY arm, ranking_role''',
            (experiment,))]
        arrival_arms = [dict(row) for row in db.execute('''
            SELECT arm, status, COUNT(*) AS reports, COUNT(DISTINCT work_order) AS work_orders,
                   COUNT(DISTINCT work_order || char(1) || slot_ref) AS slot_pairs
            FROM arrival_reports WHERE experiment=? GROUP BY arm, status''', (experiment,))]
        arrival_roles = [dict(row) for row in db.execute('''
            SELECT arm, ranking_role, COUNT(*) AS reports,
                   COUNT(DISTINCT work_order || char(1) || slot_ref) AS slot_pairs
            FROM arrival_reports WHERE experiment=? AND status='accepted'
            GROUP BY arm, ranking_role ORDER BY arm, ranking_role''', (experiment,))]
        rejected = [dict(row) for row in db.execute('''
            SELECT report_id, work_order, slot_ref, status, arm, ranking_role, arrived_at
            FROM arrival_reports WHERE experiment=? AND status != 'accepted'
            ORDER BY received_at, report_id''', (experiment,))]
        return {'assignments': assignments, 'exposure_arms': exposure_arms, 'exposure_roles': exposure_roles,
                'arrival_arms': arrival_arms, 'arrival_roles': arrival_roles, 'rejected': rejected}
