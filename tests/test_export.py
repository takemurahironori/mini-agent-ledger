"""台帳の写し（export_snapshot.py）のテスト。一時DBと一時ディレクトリだけを使う（架空データのみ）。

DB は ledger.connect()（schema.sql を流し込む）で .tmp/ の下に作る。/Users/Shared と本物の台帳には触れない。
"""
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import export_snapshot  # noqa: E402
import ledger  # noqa: E402

TMP = ROOT / '.tmp'
FUTURE = '2099-12-31'
INTERACTION_ID = '998877665544332211'  # 架空の Discord interaction id
INTERACTION_ID_NO_REF = '112233445566778899'
INBOX_SOURCE_ID = 'fictional-inbox-source-7f3a'
INBOX_FILE_NAME = 'fictional-inbox-file-q9z.md'
AT = datetime.datetime(2026, 12, 5, 3, 4, 5, tzinfo=datetime.timezone.utc)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ExportBase(unittest.TestCase):
    def setUp(self):
        TMP.mkdir(exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=TMP))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.db = self.tmp / 'test.sqlite'
        self.out_dir = self.tmp / 'export'
        self.out_dir.mkdir(mode=0o755)
        os.chmod(self.out_dir, 0o755)
        self.out = self.out_dir / 'snapshot.json'
        self.log = self.tmp / 'logs' / 'export.log'
        self.fill()

    def fill(self):
        conn = ledger.connect(self.db)
        try:
            self.goal = ledger.add_goal(conn, '架空：町のパン屋の売れ残りを減らす', '外部公開しない')
            self.hyp = ledger.add_hypothesis(conn, self.goal, '架空：店主は値引き判断に迷っている')
            self.hyp2 = ledger.add_hypothesis(conn, self.goal, '架空：常連は予約したい')
            self.crit = ledger.draft_criteria(conn, self.hyp, 'evidence_level',
                                              '{"min_level":2,"min_count":2}', deadline=FUTURE)
            self.digest = ledger.approve_criteria(conn, self.crit, lambda: 'y\n', lambda _: None)
            self.draft = ledger.draft_criteria(conn, self.hyp2, 'human', '{"prompt":"続けるか"}')
            self.ev1 = ledger.add_evidence(conn, self.hyp, 'interview', '架空面談A', 2, '架空：自分から迷いを話した', 'hiro')
            self.ev2 = ledger.add_discord_evidence(conn, INTERACTION_ID, self.hyp, 'interview', 3,
                                                   '架空：値引き表を自作している', ref='架空面談B')
            self.ev3 = ledger.add_discord_evidence(conn, INTERACTION_ID_NO_REF, self.hyp, 'observation', 2,
                                                   '架空：棚を見直していた')
            self.ev4 = ledger.add_evidence(conn, self.hyp, 'public_web', 'https://example.com/fictional', 1,
                                           '架空：掲示板の投稿', 'agent')
            with conn:
                conn.execute("INSERT INTO inbox_events(source_id, file_name, status, reason) VALUES(?,?,'rejected',?)",
                             (INBOX_SOURCE_ID, INBOX_FILE_NAME, 'fictional-inbox-reason'))
            ledger.decide(conn, self.hyp)  # continue（段階2以上が2件）
            ledger.retract_evidence(conn, self.ev3, '架空：記録の誤りのため取り消す', 'tty')
            ledger.decide(conn, self.hyp)  # 取り消し後も2件あるので変化なし（continue が再び記録される）
        finally:
            conn.close()

    def export(self, **kw):
        return export_snapshot.export(self.db, self.out, log_path=self.log, at=AT, **kw)

    def load(self):
        return json.loads(self.out.read_text(encoding='utf-8'))


class ContentTests(ExportBase):
    def test_01_snapshot_contents(self):
        self.assertEqual(self.export(), 0)
        snap = self.load()
        self.assertEqual(snap['generated_at'], '2026-12-05T12:04:05+09:00')
        self.assertEqual([g['statement'] for g in snap['goals']], ['架空：町のパン屋の売れ残りを減らす'])
        self.assertEqual(snap['goals'][0]['constraints'], '外部公開しない')
        hyps = {h['id']: h for h in snap['hypotheses']}
        self.assertEqual(hyps[self.hyp]['status'], 'continued')
        self.assertEqual(hyps[self.hyp2]['status'], 'open')
        self.assertEqual(hyps[self.hyp]['goal_id'], self.goal)

        crits = {c['id']: c for c in snap['criteria']}
        self.assertTrue(crits[self.crit]['approved'])
        self.assertEqual(crits[self.crit]['content_hash'], self.digest[:8])
        self.assertEqual(crits[self.crit]['pass_rule'], {'min_level': 2, 'min_count': 2})
        self.assertEqual(crits[self.crit]['deadline'], FUTURE)
        self.assertFalse(crits[self.draft]['approved'])
        self.assertIsNone(crits[self.draft]['content_hash'])

        ev = {e['id']: e for e in snap['evidence']}
        self.assertEqual(len(ev), 4)
        self.assertTrue(ev[self.ev3]['retracted'])
        self.assertEqual(ev[self.ev3]['retraction_reason'], '架空：記録の誤りのため取り消す')
        self.assertFalse(ev[self.ev1]['retracted'])
        self.assertEqual(ev[self.ev1]['source_ref'], '架空面談A')
        self.assertEqual(ev[self.ev2]['source_ref'], '架空面談B')  # interaction id を除いた出典
        self.assertIsNone(ev[self.ev3]['source_ref'])  # 出典なしの Discord の記録
        self.assertEqual((ev[self.ev4]['recorded_by'], ev[self.ev4]['strength']), ('agent', 1))

        self.assertEqual(len(snap['verdicts']), 1)  # 条件ごとに最新の1件だけ
        verdict = snap['verdicts'][0]
        self.assertEqual((verdict['criteria_id'], verdict['outcome'], verdict['decided_by']),
                         (self.crit, 'continue', 'rule'))
        self.assertNotIn(self.ev3, verdict['evidence_ids'])  # 取り消し後の判定が最新
        conn = ledger.connect(self.db)
        try:
            self.assertEqual(verdict['decision_id'], ledger.latest_decision(conn, self.crit)['id'])
        finally:
            conn.close()

    def test_02_excluded_information(self):
        self.assertEqual(self.export(), 0)
        text = self.out.read_text(encoding='utf-8')
        for secret in (INTERACTION_ID, INTERACTION_ID_NO_REF, 'discord:', INBOX_SOURCE_ID, INBOX_FILE_NAME,
                       'fictional-inbox-reason', 'inbox', 'hiro_user_id', 'guild_id', 'channel_id', 'token'):
            self.assertNotIn(secret, text)
        snap = self.load()
        self.assertEqual(set(snap), {'format', 'generated_at', 'goals', 'hypotheses', 'criteria', 'evidence', 'verdicts'})

    def test_03_file_mode_644_and_no_temp_left(self):
        self.assertEqual(self.export(), 0)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o644)
        self.assertEqual(os.listdir(self.out_dir), ['snapshot.json'])

    def test_04_overwrites_previous_snapshot(self):
        self.out.write_text('{"old": true}\n', encoding='utf-8')
        self.assertEqual(self.export(), 0)
        self.assertIn('hypotheses', self.load())

    def test_05_main_uses_arguments(self):
        with mock.patch.object(export_snapshot, 'LOG_PATH', self.log):
            code = export_snapshot.main(['--db', str(self.db), '--out', str(self.out)])
        self.assertEqual(code, 0)
        self.assertIn('generated_at', self.load())

    def test_06_default_out(self):
        self.assertEqual(export_snapshot.DEFAULT_OUT, '/Users/Shared/ledger-export/snapshot.json')


class ReadOnlyTests(ExportBase):
    def test_10_db_unchanged(self):
        before = sha256(self.db)
        mtime = self.db.stat().st_mtime_ns
        self.assertEqual(self.export(), 0)
        self.assertEqual(sha256(self.db), before)
        self.assertEqual(self.db.stat().st_mtime_ns, mtime)
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith('test.sqlite')],
                         ['test.sqlite'])  # -journal や -wal も作らない

    def test_11_connection_refuses_writes(self):
        conn = export_snapshot.open_readonly(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                conn.execute("INSERT INTO goals(statement) VALUES('架空：書き込めてはいけない')")
            self.assertIn('readonly', str(ctx.exception))
        finally:
            conn.close()

    def test_12_missing_db_is_not_created(self):
        missing = self.tmp / 'missing.sqlite'
        code = export_snapshot.export(missing, self.out, log_path=self.log, at=AT)
        self.assertEqual(code, 2)
        self.assertFalse(missing.exists())

    def test_13_old_format_db_refused(self):
        old = self.tmp / 'old.sqlite'
        conn = sqlite3.connect(old)
        conn.executescript((ROOT / 'schema.sql').read_text(encoding='utf-8'))
        conn.execute('PRAGMA user_version = 4')
        conn.close()
        self.assertEqual(export_snapshot.export(old, self.out, log_path=self.log, at=AT), 2)
        self.assertFalse(self.out.exists())


class FailureTests(ExportBase):
    def setUp(self):
        super().setUp()
        self.out.write_text('{"previous": true}\n', encoding='utf-8')
        self.previous = sha256(self.out)

    def assertPreviousKept(self):
        self.assertEqual(sha256(self.out), self.previous)
        self.assertEqual(os.listdir(self.out_dir), ['snapshot.json'])  # 一時ファイルも残らない

    def test_20_db_cannot_be_opened(self):
        code = export_snapshot.export(self.tmp / 'missing.sqlite', self.out, log_path=self.log, at=AT)
        self.assertEqual(code, 2)
        self.assertPreviousKept()
        self.assertIn('export_failed db error:ExportError', self.log.read_text(encoding='utf-8'))

    def test_21_replace_fails(self):
        with mock.patch.object(export_snapshot.os, 'replace', side_effect=OSError('架空の例外本文-秘密')):
            self.assertEqual(self.export(), 1)
        self.assertPreviousKept()
        log = self.log.read_text(encoding='utf-8')
        self.assertIn('export_failed write error:OSError', log)
        self.assertNotIn('架空の例外本文-秘密', log)

    def test_22_write_fails_midway(self):
        def broken(fd):
            raise OSError('架空：ディスクがいっぱい')
        with mock.patch.object(export_snapshot.os, 'fsync', side_effect=broken):
            self.assertEqual(self.export(), 1)
        self.assertPreviousKept()
        self.assertNotIn('ディスク', self.log.read_text(encoding='utf-8'))

    def test_23_out_dir_missing(self):
        code = export_snapshot.export(self.db, self.tmp / 'nowhere' / 'snapshot.json', log_path=self.log, at=AT)
        self.assertEqual(code, 1)
        self.assertFalse((self.tmp / 'nowhere').exists())
        self.assertPreviousKept()

    def test_24_out_dir_writable_by_others_refused(self):
        os.chmod(self.out_dir, 0o777)
        self.addCleanup(os.chmod, self.out_dir, 0o755)
        self.assertEqual(self.export(), 1)
        self.assertPreviousKept()

    def test_25_db_read_error(self):
        with mock.patch.object(export_snapshot, 'collect', side_effect=sqlite3.OperationalError('架空の本文')):
            self.assertEqual(self.export(), 2)
        self.assertPreviousKept()
        log = self.log.read_text(encoding='utf-8')
        self.assertIn('export_failed read error:OperationalError', log)
        self.assertNotIn('架空の本文', log)


if __name__ == '__main__':
    unittest.main()
