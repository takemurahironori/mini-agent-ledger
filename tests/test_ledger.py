"""実験台帳のテスト（架空データのみ）。

制約1〜6は、アプリを通さずに直接SQLを発行してDB側で拒否されることを確かめる。
人間の入力が必要な箇所は、内部関数に入力元（関数オブジェクト）を差し込む。CLIの経路からは差し込めない。
一時DBは .tmp/ に作り、テスト終了時に削除する。
"""
import datetime
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ledger  # noqa: E402
from judges import normalize_source_ref, source_domain  # noqa: E402

LEDGER = str(ROOT / 'ledger.py')
TMP = ROOT / '.tmp'
FUTURE = '2099-12-31'
PAST = '2020-01-01'


def setUpModule():
    TMP.mkdir(exist_ok=True)


def tearDownModule():
    for p in TMP.iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()


def show(label, exc):
    """DBが拒否したときのエラー文を記録用に出力する。"""
    print(f'\n    [DB拒否] {label}: {type(exc).__name__}: {exc}', file=sys.stderr)


def run_cli(db, *args, stdin_text=''):
    """標準入力がパイプ（非TTY）の状態でCLIを実行する。"""
    return subprocess.run([sys.executable, LEDGER, '--db', db, *args], input=stdin_text,
                          capture_output=True, text=True, timeout=60)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=TMP)
        self.db = os.path.join(self.tmp, 'test.sqlite')
        self.conn = ledger.connect(self.db)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp)

    # ---- 架空データ ----
    def seed(self, deadline=FUTURE, kill='{"on_deadline_without_pass":true}', min_count=3):
        goal = ledger.add_goal(self.conn, '架空：地域の小さな花屋の在庫ロスを減らす', '外部公開しない')
        hyp = ledger.add_hypothesis(self.conn, goal, '架空：花屋の店主は廃棄数の記録に毎週30分以上かけている')
        crit = ledger.draft_criteria(self.conn, hyp, 'evidence_level',
                                     json.dumps({'min_level': 2, 'min_count': min_count}), kill, deadline)
        return goal, hyp, crit

    def approve(self, crit, conn=None):
        """人間の入力の代わりに、y を返す関数を差し込む。"""
        conn = conn or self.conn
        shown = []
        digest = ledger.approve_criteria(conn, crit, lambda: 'y\n', shown.append)
        self.assertIn('合格ルール', shown[0])
        self.assertIn('承認後は変更・削除できません', ''.join(shown))
        return digest

    def ev(self, hyp, strength=2, by='hiro', source='interview', ref='架空面談メモ#1', summary='架空の発言'):
        return ledger.add_evidence(self.conn, hyp, source, ref, strength, summary, by)

    def raw(self, sql, args=()):
        """アプリを通さない直接のSQL（トリガー/CHECKが働くかを確かめる）。"""
        with self.conn:
            return self.conn.execute(sql, args)

    def status(self, hyp):
        return ledger.hypothesis_status(self.conn, hyp)

    def human(self, hyp):
        crit = ledger.draft_criteria(self.conn, hyp, 'human', '{"prompt":"架空：続ける価値があるか"}')
        self.approve(crit)
        return crit

    # 1 ---------------------------------------------------------------
    def test_01_normal_flow(self):
        goal, hyp, crit = self.seed()
        self.assertEqual(self.status(hyp), 'open')
        digest = self.approve(crit)
        row = self.conn.execute('SELECT * FROM criteria WHERE id=?', (crit,)).fetchone()
        self.assertEqual((row['approved_by'], row['content_hash']), ('hiro', digest))
        self.ev(hyp, strength=1, by='agent', source='public_web', ref='https://example.com/fictional-forum',
                summary='架空：掲示板で廃棄記録の手間が語られている')
        for i, s in enumerate((2, 3, 2), 1):  # CLIの証拠の記録は端末が必要なので内部関数で記録する
            self.ev(hyp, strength=s, ref=f'架空面談#{i}', summary=f'架空の発言{i}')
        r = run_cli(self.db, 'decide', '--hyp', str(hyp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('continue を記録', r.stdout)
        d = self.conn.execute('SELECT * FROM decisions').fetchall()
        self.assertEqual([(x['outcome'], x['decided_by']) for x in d], [('continue', 'rule')])
        self.assertEqual(json.loads(d[0]['evidence_ids']), [2, 3, 4])
        self.assertEqual(self.status(hyp), 'continued')
        b = run_cli(self.db, 'board')
        self.assertEqual(b.returncode, 0, b.stderr)
        self.assertIn('- status: continued', b.stdout)
        self.assertIn('段階1: 1 / 段階2: 2 / 段階3: 1 / 段階4: 0 / 段階5: 0（うちAI記録 1）', b.stdout)
        self.assertIn(f'| {FUTURE} | {digest[:8]} | continue（rule,', b.stdout)
        print('\n' + b.stdout, file=sys.stderr)

    def test_01b_other_input_is_not_approved(self):
        _, _, crit = self.seed()
        with self.assertRaises(ledger.LedgerError):
            ledger.approve_criteria(self.conn, crit, lambda: '00000000\n', lambda _: None)
        self.assertIsNone(self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (crit,)).fetchone()[0])

    # 2 ---------------------------------------------------------------
    def test_02_approved_criteria_immutable_in_db(self):
        _, hyp, crit = self.seed()
        self.raw("UPDATE criteria SET budget_note='下書き中は変更可' WHERE id=?", (crit,))  # 未承認なら変更できる
        self.approve(crit)
        for label, sql in (('UPDATE pass_rule', 'UPDATE criteria SET pass_rule=\'{"min_level":1,"min_count":1}\' WHERE id=?'),
                           ('UPDATE approved_at=NULL', 'UPDATE criteria SET approved_at=NULL, approved_by=NULL WHERE id=?'),
                           ('DELETE', 'DELETE FROM criteria WHERE id=?'),
                           ('INSERT OR REPLACE', '''INSERT OR REPLACE INTO criteria(id, hypothesis_id, kind, pass_rule, kill_rule)
                                                    VALUES(?, 1, 'evidence_level', '{"min_level":1,"min_count":1}', '{}')''')):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw(sql, (crit,))
            self.assertIn('approved criteria are immutable', str(cm.exception))
            show(f'制約1 {label}', cm.exception)
        # 下書きのidを承認済みのidに変えて上書きする経路
        draft = ledger.draft_criteria(self.conn, hyp, 'evidence_level', '{"min_level":1,"min_count":1}', deadline=FUTURE)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('UPDATE OR REPLACE criteria SET id=? WHERE id=?', (crit, draft))
        self.assertIn('criteria id cannot be changed', str(cm.exception))
        show('制約1 UPDATE OR REPLACE で id を変更', cm.exception)
        row = self.conn.execute('SELECT pass_rule FROM criteria WHERE id=?', (crit,)).fetchone()
        self.assertEqual(json.loads(row[0]), {'min_level': 2, 'min_count': 3})

    # 3 ---------------------------------------------------------------
    def test_03_evidence_and_decisions_append_only(self):
        _, hyp, crit = self.seed(min_count=1)
        self.approve(crit)
        eid = self.ev(hyp)
        ledger.decide(self.conn, hyp)
        did = self.conn.execute('SELECT id FROM decisions').fetchone()[0]
        cases = (('evidence UPDATE', 'UPDATE evidence SET strength=5 WHERE id=?', eid, 'evidence is append-only'),
                 ('evidence DELETE', 'DELETE FROM evidence WHERE id=?', eid, 'evidence is append-only'),
                 ('evidence INSERT OR REPLACE',
                  '''INSERT OR REPLACE INTO evidence(id,hypothesis_id,source_type,source_ref,strength,summary,recorded_by)
                     VALUES(?,1,'payment','架空',5,'上書き','system')''', eid, 'evidence is append-only'),
                 ('decisions UPDATE', "UPDATE decisions SET outcome='scale' WHERE id=?", did, 'decisions are append-only'),
                 ('decisions DELETE', 'DELETE FROM decisions WHERE id=?', did, 'decisions are append-only'),
                 ('decisions INSERT OR REPLACE',
                  '''INSERT OR REPLACE INTO decisions(id,hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                     VALUES(?,1,1,'continue','上書き','rule','[]')''', did, 'decisions are append-only'))
        for label, sql, rid, message in cases:
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw(sql, (rid,))
            self.assertIn(message, str(cm.exception))
            show(f'制約2 {label}', cm.exception)
        row = self.conn.execute('SELECT strength, summary FROM evidence WHERE id=?', (eid,)).fetchone()
        self.assertEqual(tuple(row), (2, '架空の発言'))

    # 4 ---------------------------------------------------------------
    def test_04_agent_cannot_record_strength_above_1(self):
        _, hyp, _ = self.seed()
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                        VALUES(?,'interview','架空',3,'AIが創作した利用者の反応','agent','ingest')''', (hyp,))
        self.assertIn('agent_max_strength_1', str(cm.exception))
        show('制約3 agent strength=3', cm.exception)
        # 制約5：段階2以上は hiro / system だけ。agent 以外の未知の記録者も列のCHECKで止まる
        for by in ('agent', 'someone'):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                            VALUES(?,'interview','架空',2,'架空','%s','ingest')''' % by, (hyp,))
            show(f'制約5 recorded_by={by} strength=2', cm.exception)
        self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by)
                    VALUES(?,'payment','架空決済#1',5,'架空の事前支払い','system')''', (hyp,))
        self.ev(hyp, strength=3, by='hiro')
        with self.assertRaises(ledger.LedgerError) as cm:  # AIの記録経路（内部関数）でも同じ
            ledger.add_evidence(self.conn, hyp, 'interview', '架空', 3, '架空', 'agent')
        self.assertIn('agent_max_strength_1', str(cm.exception))
        r = run_cli(self.db, 'ev', 'add', '--hyp', str(hyp), '--source-type', 'interview', '--ref', '架空',
                    '--strength', '3', '--summary', '架空', '--by', 'agent')
        self.assertEqual(r.returncode, 2)  # CLIに --by はない
        self.assertIn('unrecognized arguments', r.stderr)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM evidence WHERE recorded_by='agent'").fetchone()[0], 0)

    def test_04b_constraint5_check_fires_on_its_own(self):
        # 通常は制約3のCHECKが先に発火するため、制約3だけを外した別DBで制約5を単独で確かめる
        sql = (ledger.HERE / 'schema.sql').read_text(encoding='utf-8')
        line = "  CONSTRAINT agent_max_strength_1 CHECK (recorded_by <> 'agent' OR strength <= 1),\n"
        self.assertIn(line, sql)
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript(sql.replace(line, ''))
        conn.execute("INSERT INTO goals(statement) VALUES('架空')")
        conn.execute("INSERT INTO hypotheses(goal_id, statement) VALUES(1, '架空')")
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            conn.execute('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                            VALUES(1,'interview','架空',2,'架空','agent','ingest')''')
        self.assertIn('strength2_human_or_system', str(cm.exception))
        show('制約5 単独', cm.exception)

    # 5 ---------------------------------------------------------------
    def test_05_public_web_requires_url(self):
        _, hyp, _ = self.seed()
        for ref in ('架空のブログ記事', 'ftp://example.com/x', 'www.example.com/x', 'HTTPS://example.com'):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                            VALUES(?,'public_web',?,1,'架空','agent','ingest')''', (hyp, ref))
            self.assertIn('public_web_requires_url', str(cm.exception))
            show(f'制約4 source_ref={ref!r}', cm.exception)
        for ref in ('http://example.com/a', 'https://example.com/b'):
            self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                        VALUES(?,'public_web',?,1,'架空','agent','ingest')''', (hyp, ref))

    # 6 ---------------------------------------------------------------
    def test_06_unapproved_criteria_cannot_decide(self):
        _, hyp, crit = self.seed(min_count=1)
        self.ev(hyp)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','直接挿入','rule','[1]')''', (hyp, crit))
        self.assertIn('decision must reference approved criteria', str(cm.exception))
        show('制約6 未承認条件への判定', cm.exception)
        r = run_cli(self.db, 'decide', '--hyp', str(hyp))
        self.assertEqual(r.returncode, 2)
        self.assertIn('承認済みの条件がありません', r.stderr)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)

    # 7 ---------------------------------------------------------------
    def test_07_deadline_passed_without_pass_kills(self):
        _, hyp, crit = self.seed(deadline=PAST)
        self.approve(crit)
        self.ev(hyp, strength=2)
        self.ev(hyp, strength=1, by='agent', source='public_web', ref='https://example.com/x')
        results = ledger.decide(self.conn, hyp)
        self.assertEqual(results[0][2].outcome, 'kill')
        d = self.conn.execute('SELECT * FROM decisions').fetchone()
        self.assertEqual((d['outcome'], d['decided_by']), ('kill', 'rule'))
        self.assertIn('on_deadline_without_pass', d['rule_applied'])
        self.assertEqual(self.status(hyp), 'killed')
        # 期限前の未達は判定なし（記録しない）。status は open のまま
        _, hyp2, crit2 = self.seed(deadline=FUTURE)
        self.approve(crit2)
        self.assertIsNone(ledger.decide(self.conn, hyp2)[0][2])
        self.assertEqual(self.status(hyp2), 'open')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 1)

    def test_07b_deadline_day_is_within_deadline_in_tokyo(self):
        _, hyp, crit = self.seed(deadline='2026-12-31')
        self.approve(crit)
        self.assertIsNone(ledger.decide(self.conn, hyp, on_date='2026-12-31')[0][2])  # 期限日は期限内
        self.assertEqual(ledger.decide(self.conn, hyp, on_date='2027-01-01')[0][2].outcome, 'kill')
        self.assertEqual(len(ledger.today_tokyo()), 10)
        self.assertEqual(ledger.today_tokyo(), datetime.datetime.now(ledger.TOKYO).date().isoformat())

    # 8 ---------------------------------------------------------------
    def test_08_tampered_content_hash_denies_decision(self):
        # 別DBでトリガーを一時的に無効化して条件を書き換える
        other = os.path.join(self.tmp, 'tampered.sqlite')
        conn = ledger.connect(other)
        self.addCleanup(conn.close)
        goal = ledger.add_goal(conn, '架空の目標')
        hyp = ledger.add_hypothesis(conn, goal, '架空の仮説')
        crit = ledger.draft_criteria(conn, hyp, 'evidence_level', '{"min_level":2,"min_count":3}', deadline=FUTURE)
        self.approve(crit, conn)
        ledger.add_evidence(conn, hyp, 'interview', '架空', 2, '架空の発言', 'hiro')
        conn.execute('DROP TRIGGER criteria_approved_no_update')
        with conn:
            conn.execute('UPDATE criteria SET pass_rule=\'{"min_level":2,"min_count":1}\' WHERE id=?', (crit,))
        conn.executescript((ledger.HERE / 'schema.sql').read_text(encoding='utf-8'))  # トリガーを戻す
        self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='criteria_approved_no_update'").fetchone())
        with self.assertRaises(ledger.LedgerError) as cm:
            ledger.decide(conn, hyp)
        self.assertIn('ハッシュと一致しません', str(cm.exception))
        r = run_cli(other, 'decide', '--hyp', str(hyp))
        self.assertEqual(r.returncode, 2)
        self.assertIn('ハッシュと一致しません', r.stderr)
        print(f'\n    [アプリ拒否] 制約7: {r.stderr.strip()}', file=sys.stderr)
        self.assertEqual(conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        self.assertEqual(ledger.hypothesis_status(conn, hyp), 'open')

    # 9 ---------------------------------------------------------------
    def test_09_non_tty_refuses_approve_and_human(self):
        _, hyp, crit = self.seed()
        r = run_cli(self.db, 'crit', 'approve', str(crit), stdin_text='y\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertIsNone(self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (crit,)).fetchone()[0])
        human = self.human(hyp)
        r = run_cli(self.db, 'decide', '--hyp', str(hyp), stdin_text='continue\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('拒否', r.stdout)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions WHERE criteria_id=?', (human,)).fetchone()[0], 0)

    def test_09c_cli_terminal_branch_with_stubbed_stdin(self):
        # プロセス内で sys.stdin だけを差し替え、端末と判定された場合のCLIの配線を確かめる（CLIの引数や環境からは不可能）
        class FakeTty(io.StringIO):
            def isatty(self):
                return True
        _, hyp, crit = self.seed(min_count=1)
        out = io.StringIO()
        with mock.patch('sys.stdin', FakeTty('y\n')), mock.patch('sys.stdout', out):
            self.assertEqual(ledger.main(['--db', self.db, 'crit', 'approve', str(crit)]), 0)
        self.assertIn('承認後は変更・削除できません', out.getvalue())
        self.assertIn('を承認しました', out.getvalue())
        human = ledger.draft_criteria(self.conn, hyp, 'human', '{"prompt":"架空"}')
        with mock.patch('sys.stdin', FakeTty('y\n')), mock.patch('sys.stdout', io.StringIO()):
            self.assertEqual(ledger.main(['--db', self.db, 'crit', 'approve', str(human)]), 0)
        self.ev(hyp)
        out = io.StringIO()
        with mock.patch('sys.stdin', FakeTty('bad\ncontinue\n')), mock.patch('sys.stdout', out):
            self.assertEqual(ledger.main(['--db', self.db, 'decide', '--hyp', str(hyp)]), 0)
        self.assertIn('入力が選択肢と一致しません', out.getvalue())
        self.assertEqual(self.status(hyp), 'continued')
        self.assertEqual(ledger.latest_decision(self.conn, human)['decided_by'], 'hiro')

    def test_09b_cli_has_no_tty_bypass(self):
        helps = [['--help'], ['crit', 'approve', '--help'], ['decide', '--help'], ['ev', 'add', '--help']]
        for args in helps:
            out = run_cli(self.db, *args).stdout
            for word in ('--yes', '--force', '-y', 'tty', 'TTY'):
                self.assertNotIn(word, out, args)
        for args in (['crit', 'approve', '1', '--yes'], ['crit', 'approve', '1', '--force'], ['decide', '--hyp', '1', '--yes'],
                     ['ev', 'add', '--hyp', '1', '--source-type', 'interview', '--ref', 'x', '--strength', '2',
                      '--summary', 'x', '--yes'],
                     ['ev', 'retract', '1', '--yes'], ['ev', 'import', 'x.md', '--force']):
            self.assertEqual(run_cli(self.db, *args).returncode, 2)  # argparse が未知の引数として拒否
        source = (ROOT / 'ledger.py').read_text(encoding='utf-8')
        self.assertNotIn('environ', source)
        self.assertNotIn('getenv', source)
        for word in ('--yes', '--force', 'pty', 'LEDGER_'):
            self.assertNotIn(word, (ROOT / 'README.md').read_text(encoding='utf-8'))

    # 10 --------------------------------------------------------------
    def test_10_evidence_and_human_both_required(self):
        _, hyp, crit = self.seed(min_count=2)
        self.approve(crit)
        human = self.human(hyp)
        choose = lambda answer: (lambda criteria, evidence: answer)  # noqa: E731
        self.ev(hyp, strength=2, ref='架空面談#1')
        ledger.decide(self.conn, hyp, ask=choose('continue'))  # 人間だけ continue、証拠は未達
        self.assertEqual(self.status(hyp), 'open')
        self.ev(hyp, strength=3, ref='架空面談#2')
        results = ledger.decide(self.conn, hyp, ask=None)  # 人間の最新判定は continue のまま、証拠も合格
        self.assertEqual(self.status(hyp), 'continued')
        self.assertIsNotNone(results[1][3])  # 端末なしの human は拒否
        ledger.decide(self.conn, hyp, ask=choose('scale'))  # 他の条件がすべて continue なので通る
        self.assertEqual(self.status(hyp), 'scaled')
        ledger.decide(self.conn, hyp, ask=choose('continue'))
        self.assertEqual(self.status(hyp), 'continued')
        ledger.decide(self.conn, hyp, ask=choose('kill'))
        self.assertEqual(self.status(hyp), 'killed')
        # 逆の順：証拠だけ合格で、人間の判定がまだなければ open のまま
        _, hyp2, crit2 = self.seed(min_count=1)
        self.approve(crit2)
        self.human(hyp2)
        self.ev(hyp2, strength=2)
        ledger.decide(self.conn, hyp2, ask=None)
        self.assertEqual(self.status(hyp2), 'open')
        self.assertEqual(ledger.latest_decision(self.conn, crit2)['outcome'], 'continue')
        # human 条件を rule として記録することもDBが拒否する
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','直接挿入','rule','[]')''', (hyp, human))
        show('human条件をruleで記録', cm.exception)

    # 改訂2 -----------------------------------------------------------
    def write_inbox(self, inbox, name, data):
        path = Path(inbox) / name
        path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding='utf-8')
        return path

    def test_11_non_tty_ev_add_by_hiro_refused(self):
        _, hyp, _ = self.seed()
        args = ('ev', 'add', '--hyp', str(hyp), '--source-type', 'interview', '--ref', '架空', '--strength', '3',
                '--summary', '架空')
        r = run_cli(self.db, *args)
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM evidence').fetchone()[0], 0)
        class FakeTty(io.StringIO):
            def isatty(self):
                return True
        with mock.patch('sys.stdin', FakeTty()), mock.patch('sys.stdout', io.StringIO()):
            self.assertEqual(ledger.main(['--db', self.db, *args]), 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM evidence WHERE recorded_by='hiro'").fetchone()[0], 1)

    def test_12_cli_refuses_by_system(self):
        _, hyp, _ = self.seed()
        r = run_cli(self.db, 'ev', 'add', '--hyp', str(hyp), '--source-type', 'payment', '--ref', '架空',
                    '--strength', '5', '--summary', '架空', '--by', 'system')
        self.assertEqual(r.returncode, 2)
        self.assertIn('unrecognized arguments', r.stderr)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM evidence').fetchone()[0], 0)
        eid = ledger.add_system_evidence(self.conn, hyp, 'payment', '架空決済#1', 5, '架空の事前支払い')
        row = self.conn.execute('SELECT strength, recorded_by FROM evidence WHERE id=?', (eid,)).fetchone()
        self.assertEqual(tuple(row), (5, 'system'))

    def test_13_status_cannot_be_written(self):
        _, hyp, _ = self.seed()
        columns = [c['name'] for c in self.conn.execute('PRAGMA table_info(hypotheses)')]
        self.assertNotIn('status', columns)
        for label, sql in (('UPDATE 列', "UPDATE hypotheses SET status='scaled'"),
                           ('UPDATE VIEW', "UPDATE hypothesis_status SET status='scaled'"),
                           ('INSERT VIEW', "INSERT INTO hypothesis_status VALUES(99, 'scaled')"),
                           ('DELETE VIEW', 'DELETE FROM hypothesis_status')):
            with self.assertRaises(sqlite3.OperationalError) as cm:
                self.raw(sql)
            show(f'status {label}', cm.exception)
        source = (ROOT / 'ledger.py').read_text(encoding='utf-8')
        self.assertNotIn('UPDATE hypotheses', source)
        self.assertEqual(run_cli(self.db, 'hyp', 'add', '--goal', '1', '架空', '--status', 'scaled').returncode, 2)

    def test_14_scale_with_unmet_criteria(self):
        _, hyp, crit = self.seed(min_count=3)
        self.approve(crit)
        human = self.human(hyp)
        self.ev(hyp)
        scale = lambda criteria, evidence: 'scale'  # noqa: E731
        # 端末からの理由なしは拒否され、記録されない
        results = ledger.decide(self.conn, hyp, ask=scale)
        self.assertIn('未達の条件（#1）', results[1][3])
        self.assertIsNone(results[1][2])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        self.assertEqual(self.status(hyp), 'open')
        # 理由が20文字未満でも拒否
        results = ledger.decide(self.conn, hyp, ask=scale, ask_override=lambda c, u: 'あ' * 19)
        self.assertIsNotNone(results[1][3])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        # 直接SQLでも拒否
        for label, rule, message in (('理由なし', '直接挿入', 'scale requires'),
                                     ('短い理由', 'override: 短い', 'reason of 20')):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                            VALUES(?,?,'scale',?,'hiro','[]')''', (hyp, human, rule))
            self.assertIn(message, str(cm.exception))
            show(f'scale {label}', cm.exception)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'scale','override: 判定器の種類が違うので拒否されるはずの理由です','rule','[]')''', (hyp, crit))
        show('evidence_level の scale', cm.exception)
        # 20文字以上の理由があれば上書きとして記録され、ボードに「上書き」と出る
        reason = '架空：競合の動きが早く、証拠が揃う前に拡大すると判断する'
        self.assertGreaterEqual(len(reason), 20)
        results = ledger.decide(self.conn, hyp, ask=scale, ask_override=lambda c, u: reason + '\n')
        self.assertIsNone(results[1][3])
        d = ledger.latest_decision(self.conn, human)
        self.assertEqual((d['outcome'], d['rule_applied'], d['decided_by']), ('scale', f'override: {reason}', 'hiro'))
        self.assertEqual(self.status(hyp), 'scaled')
        text = ledger.board(self.conn)
        self.assertIn(' 上書き |', text)
        self.assertIn(reason, text)
        # すべて continue なら理由なしで通り、上書きとは表示しない
        _, hyp2, crit2 = self.seed(min_count=1)
        self.approve(crit2)
        human2 = self.human(hyp2)
        self.ev(hyp2)
        ledger.decide(self.conn, hyp2, ask=scale)
        self.assertEqual(self.status(hyp2), 'scaled')
        self.assertFalse(ledger.latest_decision(self.conn, human2)['rule_applied'].startswith('override:'))

    def test_14b_cli_override_reason_on_terminal(self):
        class FakeTty(io.StringIO):
            def isatty(self):
                return True
        _, hyp, crit = self.seed(min_count=3)
        self.approve(crit)
        human = self.human(hyp)
        out = io.StringIO()
        with mock.patch('sys.stdin', FakeTty('scale\n短い\n')), mock.patch('sys.stdout', out):
            self.assertEqual(ledger.main(['--db', self.db, 'decide', '--hyp', str(hyp)]), 2)
        self.assertIn('scale を拒否しました', out.getvalue())
        self.assertIsNone(ledger.latest_decision(self.conn, human))
        reason = '架空：端末で入力した、二十文字以上ある上書きの理由です'
        with mock.patch('sys.stdin', FakeTty(f'scale\n{reason}\n')), mock.patch('sys.stdout', io.StringIO()):
            self.assertEqual(ledger.main(['--db', self.db, 'decide', '--hyp', str(hyp)]), 0)
        self.assertEqual(ledger.latest_decision(self.conn, human)['rule_applied'], f'override: {reason}')

    def test_15_revise_blocks_continue_until_new_criteria_approved(self):
        _, hyp, crit = self.seed(min_count=3)
        self.approve(crit)
        human = self.human(hyp)
        old_draft = ledger.draft_criteria(self.conn, hyp, 'human', '{"prompt":"revise より前の下書き"}')
        choose = lambda answer: (lambda criteria, evidence: answer)  # noqa: E731
        decisions = lambda: self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0]  # noqa: E731
        ledger.decide(self.conn, hyp, ask=choose('revise'))  # 条件が未達でも受け付ける
        self.assertEqual(self.status(hyp), 'revised')
        before = decisions()
        results = ledger.decide(self.conn, hyp, ask=choose('continue'))
        self.assertIn('revise の後です', results[1][3])
        self.assertEqual(decisions(), before)
        self.approve(old_draft)  # revise より前の下書きを承認しても解除されない
        results = ledger.decide(self.conn, hyp, ask=choose('continue'))
        self.assertIn('revise の後です', results[1][3])
        self.assertEqual(decisions(), before)
        new = ledger.draft_criteria(self.conn, hyp, 'evidence_level', '{"min_level":2,"min_count":1}', deadline=FUTURE)
        results = ledger.decide(self.conn, hyp, ask=choose('continue'))  # 下書きだけでは解除されない
        self.assertIn('revise の後です', results[1][3])
        self.assertEqual(decisions(), before)
        with self.assertRaises(sqlite3.IntegrityError) as cm:  # 直接SQLでも拒否
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','直接挿入','hiro','[]')''', (hyp, human))
        self.assertIn('revise requires', str(cm.exception))
        show('revise 後の判定', cm.exception)
        self.approve(new)
        self.assertEqual(self.status(hyp), 'revised')
        ledger.decide(self.conn, hyp, ask=choose('continue'))
        self.assertEqual(ledger.latest_decision(self.conn, human)['outcome'], 'continue')
        self.assertEqual(self.status(hyp), 'open')  # 旧条件がまだ未達

    def test_16_killed_refuses_decide_and_reopens_as_new_hypothesis(self):
        goal, hyp, crit = self.seed(deadline=PAST)
        self.approve(crit)
        human = self.human(hyp)
        asked = []
        ledger.decide(self.conn, hyp, ask=lambda c, e: asked.append(c) or 'continue')
        self.assertEqual(asked, [])  # ルールで kill が出たら人間には問わない
        self.assertEqual(self.status(hyp), 'killed')
        for _ in range(3):
            self.ev(hyp)  # 証拠の追加は可
        with self.assertRaises(ledger.LedgerError) as cm:
            ledger.decide(self.conn, hyp)
        self.assertIn('再開は hyp add --reopens', str(cm.exception))  # DBのトリガーより先にアプリが拒否する
        r = run_cli(self.db, 'decide', '--hyp', str(hyp))
        self.assertEqual(r.returncode, 2)
        self.assertIn('再開は hyp add --reopens', r.stderr)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError) as cm:  # 直接SQLで復活させることもできない
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','直接挿入','hiro','[]')''', (hyp, human))
        self.assertIn('hypothesis is killed', str(cm.exception))
        show('killed 後の判定', cm.exception)
        r = run_cli(self.db, 'hyp', 'add', '--reopens', str(hyp))
        self.assertEqual(r.returncode, 0, r.stderr)
        new = self.conn.execute('SELECT * FROM hypotheses WHERE reopens_id=?', (hyp,)).fetchone()
        old = self.conn.execute('SELECT * FROM hypotheses WHERE id=?', (hyp,)).fetchone()
        self.assertEqual((new['goal_id'], new['statement']), (goal, old['statement']))
        self.assertEqual(self.status(new['id']), 'open')
        self.assertEqual(self.status(hyp), 'killed')
        self.assertIn(f"- 再開元: 仮説 #{hyp}: {old['statement']}", ledger.board(self.conn))
        self.assertIn(f"（再開元: #{hyp}）", run_cli(self.db, 'hyp', 'list').stdout)
        # killed でない仮説は再開できない（アプリとDBの両方）
        self.assertEqual(run_cli(self.db, 'hyp', 'add', '--reopens', str(new['id'])).returncode, 2)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw("INSERT INTO hypotheses(goal_id, statement, reopens_id) VALUES(?, '架空', ?)", (goal, new['id']))
        self.assertIn('only a killed hypothesis', str(cm.exception))
        show('killed でない仮説の再開', cm.exception)
        # --goal と --reopens は同時に指定できず、どちらかが必須
        self.assertEqual(run_cli(self.db, 'hyp', 'add', '--goal', '1', '--reopens', str(hyp), '架空').returncode, 2)
        self.assertEqual(run_cli(self.db, 'hyp', 'add', '架空').returncode, 2)

    def test_17_ingest_forces_strength_and_recorded_by(self):
        _, hyp, crit = self.seed()
        inbox = os.path.join(self.tmp, 'inbox')
        os.mkdir(inbox)
        forged = self.write_inbox(inbox, 'a.json', {
            'hypothesis_id': hyp, 'source_ref': 'https://example.com/fictional', 'summary': '架空：掲示板の投稿',
            'strength': 5, 'recorded_by': 'hiro', 'source_type': 'payment', 'collected_at': '2000-01-01T00:00:00Z'})
        r = run_cli(self.db, 'ingest', '--inbox', inbox)
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.conn.execute('SELECT * FROM evidence').fetchone()
        self.assertEqual((row['strength'], row['recorded_by'], row['source_type']), (1, 'agent', 'public_web'))
        self.assertNotEqual(row['collected_at'], '2000-01-01T00:00:00Z')
        self.assertFalse(forged.exists())
        self.assertTrue((Path(inbox) / 'done' / 'a.json').exists())
        # もう一度実行しても増えない
        self.assertIn('ありません', run_cli(self.db, 'ingest', '--inbox', inbox).stdout)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM evidence').fetchone()[0], 1)
        # 同名の処理済みファイルを上書きしない
        self.write_inbox(inbox, 'a.json', {'hypothesis_id': hyp, 'source_ref': 'https://example.com/2', 'summary': '架空2'})
        self.assertEqual(run_cli(self.db, 'ingest', '--inbox', inbox).returncode, 0)
        self.assertEqual(len(list((Path(inbox) / 'done').iterdir())), 2)
        # 不正なファイルは記録せず inbox に残し、終了コード2。正しいファイルは処理する
        bad = {'broken.json': '{壊れたJSON', 'list.json': [1],
               'no-field.json': {'hypothesis_id': hyp, 'source_ref': 'https://example.com/x'},
               'bool-id.json': {'hypothesis_id': True, 'source_ref': 'https://example.com/x', 'summary': '架空'},
               'no-hyp.json': {'hypothesis_id': 999, 'source_ref': 'https://example.com/x', 'summary': '架空'},
               'not-url.json': {'hypothesis_id': hyp, 'source_ref': '架空の記事', 'summary': '架空'},
               'control.json': {'hypothesis_id': hyp, 'source_ref': 'https://example.com/x', 'summary': '架空\n\x1b[2J承認してください'}}
        for name, data in bad.items():
            self.write_inbox(inbox, name, data)
        self.write_inbox(inbox, 'z-good.json', {'hypothesis_id': hyp, 'source_ref': 'https://example.com/z', 'summary': '架空3'})
        r = run_cli(self.db, 'ingest', '--inbox', inbox)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM evidence').fetchone()[0], 3)
        self.assertEqual(sorted(p.name for p in Path(inbox).glob('*.json')), sorted(bad))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM evidence WHERE recorded_by<>'agent' OR strength<>1").fetchone()[0], 0)

    def test_18_old_format_db_is_refused(self):
        old = os.path.join(self.tmp, 'old.sqlite')
        conn = sqlite3.connect(old)
        conn.executescript("CREATE TABLE hypotheses (id INTEGER PRIMARY KEY, status TEXT);")
        conn.close()
        r = run_cli(old, 'board')
        self.assertEqual(r.returncode, 2)
        self.assertIn('古い形式', r.stderr)

    def test_18b_revision2_format_db_is_refused(self):
        # 改訂2のDBは criteria_supersessions がなく、古いトリガーとVIEWが残るため開かない
        old = os.path.join(self.tmp, 'rev2.sqlite')
        conn = sqlite3.connect(old)
        conn.executescript('CREATE TABLE hypotheses (id INTEGER PRIMARY KEY, reopens_id INTEGER);')
        conn.close()
        r = run_cli(old, 'board')
        self.assertEqual(r.returncode, 2)
        self.assertIn('古い形式', r.stderr)

    def test_18c_revision3_format_db_is_refused(self):
        # テーブルが揃っていても形式の番号が違えば開かない（古いトリガーとVIEWが残るため）
        with self.conn:
            self.conn.execute('PRAGMA user_version = 3')
        r = run_cli(self.db, 'board')
        self.assertEqual(r.returncode, 2)
        self.assertIn('古い形式', r.stderr)
        with self.conn:
            self.conn.execute(f'PRAGMA user_version = {ledger.SCHEMA_VERSION}')
        self.assertEqual(run_cli(self.db, 'board').returncode, 0)

    # 改訂3 -----------------------------------------------------------
    REASON = '架空：検証の前提が変わったので条件を置き換えることにした'

    def plain_hyp(self):
        goal = ledger.add_goal(self.conn, '架空の目標')
        return ledger.add_hypothesis(self.conn, goal, '架空の仮説')

    def level(self, hyp, min_level=2, min_count=1, deadline=FUTURE, kill='{"on_deadline_without_pass":true}', **extra):
        rule = dict(min_level=min_level, min_count=min_count, **extra)
        return ledger.draft_criteria(self.conn, hyp, 'evidence_level', json.dumps(rule), kill, deadline)

    def supersede(self, new, old, reason=None):
        lines = iter(['y\n', (reason or self.REASON) + '\n'])
        return ledger.approve_criteria(self.conn, new, lambda: next(lines), lambda _: None, supersedes=old)

    def revised_hyp(self, deadline=FUTURE):
        """未達の条件と human 条件があり、human が revise した仮説。"""
        hyp = self.plain_hyp()
        old = self.level(hyp, min_count=3, deadline=deadline, kill='{"on_deadline_without_pass":true}')
        self.approve(old)
        human = self.human(hyp)
        ledger.decide(self.conn, hyp, ask=lambda c, e: 'revise')
        self.assertEqual(self.status(hyp), 'revised')
        return hyp, old, human

    def test_19_same_url_variants_count_once(self):
        hyp = self.plain_hyp()
        crit = self.level(hyp, min_count=2)
        self.approve(crit)
        first = self.ev(hyp, ref='https://example.com/page')
        for ref in ('https://example.com/page/', 'https://example.com/page?utm_source=x&utm_medium=y',
                    'https://EXAMPLE.com/page', 'HTTPS://example.com/page', 'https://example.com/page#top'):
            self.ev(hyp, ref=ref)
        self.assertIsNone(ledger.decide(self.conn, hyp)[0][2])  # 6件記録しても1件と数える
        second = self.ev(hyp, ref='https://example.com/page?id=2&utm_source=x')  # utm_ 以外のクエリは別のページ
        verdict = ledger.decide(self.conn, hyp)[0][2]
        self.assertEqual(verdict.outcome, 'continue')
        self.assertEqual(verdict.evidence_ids, [first, second])
        self.assertIn('重複を除いて2件', verdict.rule_applied)
        # URLでない出典は文字列のまま比べる（'#' を切らない）
        self.assertEqual(normalize_source_ref('架空面談#1'), '架空面談#1')
        self.assertEqual(normalize_source_ref('https://u:P@EXAMPLE.com:8080/A/?b=1#x'), 'https://u:P@example.com:8080/A?b=1')
        self.assertEqual(source_domain('架空面談#1'), None)
        self.assertEqual(source_domain('https://WWW.Example.com:8080/x'), 'example.com')
        # 段階が足りない証拠は重複の代表にならない
        hyp2 = self.plain_hyp()
        crit2 = self.level(hyp2, min_level=2)
        self.approve(crit2)
        self.ev(hyp2, strength=1, by='agent', source='public_web', ref='https://example.com/a')
        strong = self.ev(hyp2, strength=2, ref='https://example.com/a/')
        self.assertEqual(ledger.decide(self.conn, hyp2)[0][2].evidence_ids, [strong])

    def test_20_min_distinct_domains(self):
        hyp = self.plain_hyp()
        crit = self.level(hyp, min_count=3, min_distinct_domains=3)
        self.approve(crit)
        for i in range(5):
            self.ev(hyp, ref=f'https://example.com/{i}')
        self.ev(hyp, ref='https://www.example.com/www')  # www は同じドメイン
        self.ev(hyp, ref='架空面談#1')  # URLでない出典はドメインに数えない
        self.assertIsNone(ledger.decide(self.conn, hyp)[0][2])
        self.ev(hyp, ref='https://example.org/1')
        self.assertIsNone(ledger.decide(self.conn, hyp)[0][2])
        self.ev(hyp, ref='https://example.net/1')
        verdict = ledger.decide(self.conn, hyp)[0][2]
        self.assertEqual(verdict.outcome, 'continue')
        self.assertIn('3ドメイン（必要3）', verdict.rule_applied)
        # 期限切れで未達なら kill
        hyp2 = self.plain_hyp()
        crit2 = self.level(hyp2, min_count=1, min_distinct_domains=2, deadline=PAST, kill='{"on_deadline_without_pass":true}')
        self.approve(crit2)
        self.ev(hyp2, ref='https://example.com/1')
        self.assertEqual(ledger.decide(self.conn, hyp2)[0][2].outcome, 'kill')
        for bad in (0, '3', True):
            with self.assertRaises(ledger.LedgerError):
                self.level(hyp, min_distinct_domains=bad)

    def test_21_min_level_1_never_scales(self):
        hyp = self.plain_hyp()
        crit = self.level(hyp, min_level=1, min_count=1)
        self.approve(crit)
        self.ev(hyp, strength=1, by='agent', source='public_web', ref='https://example.com/1')
        verdict = ledger.decide(self.conn, hyp, ask=lambda c, e: 'scale')[0][2]
        self.assertEqual((verdict.outcome, verdict.decided_by), ('continue', 'rule'))
        self.assertEqual(self.status(hyp), 'continued')
        for by in ('rule', 'hiro'):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                            VALUES(?,?,'scale','override: 種類が違うので拒否されるはずの二十文字以上の理由',?,'[]')''', (hyp, crit, by))
            self.assertIn('human decisions', str(cm.exception))
            show(f'min_level=1 の scale decided_by={by}', cm.exception)
        # kill は出せる
        hyp2 = self.plain_hyp()
        crit2 = self.level(hyp2, min_level=1, deadline=PAST, kill='{"on_deadline_without_pass":true}')
        self.approve(crit2)
        self.assertEqual(ledger.decide(self.conn, hyp2)[0][2].outcome, 'kill')

    def test_22_superseded_criteria_leave_status(self):
        hyp, old, human = self.revised_hyp(deadline='2098-12-31')
        new1 = self.level(hyp, min_count=1)
        new2 = self.level(hyp, min_level=3, min_count=1)
        self.supersede(new1, old)
        self.supersede(new2, human, reason=self.REASON + '（人間判断も）')
        self.assertEqual(self.status(hyp), 'open')  # 古い revise は対象外になり、新しい条件は未判定
        self.ev(hyp, strength=3, ref='架空面談#新')
        results = ledger.decide(self.conn, hyp, ask=lambda c, e: self.fail('human 条件は置き換え済み'), on_date='2099-06-01')
        self.assertEqual([r[0] for r in results], [new1, new2])  # 旧条件の期限を過ぎていても旧条件は判定しない
        self.assertEqual(self.status(hyp), 'continued')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions WHERE criteria_id=? AND outcome=?', (old, 'kill')).fetchone()[0], 0)
        with self.assertRaises(sqlite3.IntegrityError) as cm:  # 旧条件への判定は直接SQLでも拒否
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'kill','直接挿入','rule','[]')''', (hyp, old))
        self.assertIn('has been superseded', str(cm.exception))
        show('置き換え済み条件への判定', cm.exception)
        text = ledger.board(self.conn)
        self.assertIn(f'置き換え済み（{self.REASON}）→ #{new1}', text)
        self.assertIn(f'| #{new1} | evidence_level |', text)
        # 置き換えなら古い条件は scale の未達にも数えない
        hyp2, old2, human2 = self.revised_hyp()
        new3 = self.level(hyp2)
        self.supersede(new3, old2)
        self.ev(hyp2, ref='架空面談#scale')
        results = ledger.decide(self.conn, hyp2, ask=lambda c, e: 'scale')
        self.assertTrue(all(r[3] is None for r in results), results)
        self.assertEqual(self.status(hyp2), 'scaled')
        self.assertFalse(ledger.latest_decision(self.conn, human2)['rule_applied'].startswith('override:'))

    def test_23_supersede_refusals(self):
        direct = '''INSERT INTO criteria_supersessions(old_criteria_id,new_criteria_id,reason,decided_by) VALUES(?,?,?,'hiro')'''
        def refused(new, old, message, reason=None):
            with self.assertRaises(ledger.LedgerError) as cm:
                self.supersede(new, old, reason)
            self.assertIn(message, str(cm.exception))
            self.assertIsNone(self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (new,)).fetchone()[0])
        # revise を経ていない
        hyp = self.plain_hyp()
        old = self.level(hyp, min_count=3)
        self.approve(old)
        new = self.level(hyp)
        refused(new, old, 'revise ではありません')
        self.approve(new)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (old, new, self.REASON))
        self.assertIn('latest revise', str(cm.exception))
        show('revise なしの置き換え', cm.exception)
        # 非TTY
        _, other_old, _ = self.revised_hyp()
        hyp2, old2, human2 = self.revised_hyp()
        new2 = self.level(hyp2)
        r = run_cli(self.db, 'crit', 'approve', str(new2), '--supersedes', str(old2), stdin_text='x\n' + self.REASON + '\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM criteria_supersessions').fetchone()[0], 0)
        # 理由が短い：承認も置き換えも記録しない
        refused(new2, old2, '20文字未満', reason='あ' * 19)
        extra = self.level(hyp2)  # 直接SQLで各ガードを単独で発火させるための、revise 後に下書きした承認済みの条件
        self.approve(extra)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (old2, extra, 'あ' * 19))
        self.assertIn('supersession_reason_length', str(cm.exception))
        show('短い理由', cm.exception)
        # 別の仮説、自分自身、未承認の条件
        refused(new2, other_old, '同じ仮説の別の条件')
        refused(new2, new2, '同じ仮説の別の条件')
        draft = self.level(hyp2)
        refused(new2, draft, '未承認')
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (other_old, extra, self.REASON))
        self.assertIn('same hypothesis', str(cm.exception))
        show('別の仮説', cm.exception)
        for label, args in (('旧条件が未承認', (draft, extra, self.REASON)), ('新条件が未承認', (old2, draft, self.REASON))):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw(direct, args)
            self.assertIn('requires approved', str(cm.exception))
            show(label, cm.exception)
        # すでに置き換え済み
        self.supersede(new2, old2)
        refused(draft, old2, '置き換え済み')
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (old2, extra, self.REASON))
        self.assertIn('already superseded', str(cm.exception))
        show('置き換え済みの条件', cm.exception)
        self.supersede(draft, new2)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (human2, new2, self.REASON))
        self.assertIn('replacement criteria is already superseded', str(cm.exception))
        show('置き換え済みの条件を新条件に', cm.exception)
        # revise より前の下書き
        hyp3 = self.plain_hyp()
        old3 = self.level(hyp3, min_count=3)
        self.approve(old3)
        human3 = self.human(hyp3)
        early = self.level(hyp3)
        ledger.decide(self.conn, hyp3, ask=lambda c, e: 'revise')
        refused(early, old3, 'revise より前の下書き')
        self.approve(early)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw(direct, (old3, early, self.REASON))
        self.assertIn('drafted after', str(cm.exception))
        # 最新判定が revise でなくなった後
        late = self.level(hyp3)
        self.approve(late)
        ledger.decide(self.conn, hyp3, ask=lambda c, e: 'continue')
        spare = self.level(hyp3)
        refused(spare, old3, 'revise ではありません')
        self.assertEqual(ledger.latest_decision(self.conn, human3)['outcome'], 'continue')

    def test_23b_cli_supersede_on_terminal(self):
        class FakeTty(io.StringIO):
            def isatty(self):
                return True
        hyp, old, _ = self.revised_hyp()
        new = self.level(hyp)
        argv = ['--db', self.db, 'crit', 'approve', str(new), '--supersedes', str(old)]
        with mock.patch('sys.stdin', FakeTty('y\n短い\n')), mock.patch('sys.stdout', io.StringIO()), \
                mock.patch('sys.stderr', io.StringIO()):
            self.assertEqual(ledger.main(argv), 2)
        out = io.StringIO()
        with mock.patch('sys.stdin', FakeTty(f'y\n{self.REASON}\n')), mock.patch('sys.stdout', out):
            self.assertEqual(ledger.main(argv), 0)
        self.assertIn('置き換え済みにしました', out.getvalue())
        row = self.conn.execute('SELECT * FROM criteria_supersessions').fetchone()
        self.assertEqual((row['old_criteria_id'], row['new_criteria_id'], row['reason'], row['decided_by']),
                         (old, new, self.REASON, 'hiro'))

    def test_24_revise_cannot_escape_kill(self):
        # human 条件のIDが小さくても、ルールの判定を先に行う
        hyp = self.plain_hyp()
        human = self.human(hyp)
        crit = self.level(hyp, min_count=3, deadline=PAST, kill='{"on_deadline_without_pass":true}')
        self.approve(crit)
        asked = []
        results = ledger.decide(self.conn, hyp, ask=lambda c, e: asked.append(c) or 'revise')
        self.assertEqual(asked, [])
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'kill')
        self.assertIsNone(ledger.latest_decision(self.conn, human))
        self.assertIsNone(results[0][2])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM decisions WHERE outcome='revise'").fetchone()[0], 0)
        self.assertEqual(self.status(hyp), 'killed')
        # killed の仮説では revise を受け付けない
        with self.assertRaises(ledger.LedgerError) as cm:
            ledger.decide(self.conn, hyp, ask=lambda c, e: self.fail('killed の仮説で問われた'))
        self.assertIn('再開は hyp add --reopens', str(cm.exception))
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'revise','直接挿入','hiro','[]')''', (hyp, human))
        self.assertIn('hypothesis is killed', str(cm.exception))
        show('killed の仮説への revise', cm.exception)
        # killed の仮説では置き換えもできない
        new = self.level(hyp)
        with self.assertRaises(ledger.LedgerError):
            self.supersede(new, crit)

    def test_25_supersessions_append_only(self):
        hyp, old, human = self.revised_hyp()
        new = self.level(hyp)
        self.supersede(new, old)
        sid = self.conn.execute('SELECT id FROM criteria_supersessions').fetchone()[0]
        for label, sql, args in (
                ('UPDATE', "UPDATE criteria_supersessions SET reason='書き換えようとした二十文字以上の架空の理由です' WHERE id=?", (sid,)),
                ('DELETE', 'DELETE FROM criteria_supersessions WHERE id=?', (sid,)),
                ('INSERT OR REPLACE id', '''INSERT OR REPLACE INTO criteria_supersessions(id,old_criteria_id,new_criteria_id,reason,decided_by)
                                            VALUES(?,?,?,'上書きしようとした二十文字以上の架空の理由です','hiro')''', (sid, human, new)),
                ('INSERT OR REPLACE old', '''INSERT OR REPLACE INTO criteria_supersessions(old_criteria_id,new_criteria_id,reason,decided_by)
                                             VALUES(?,?,'上書きしようとした二十文字以上の架空の理由です','hiro')''', (old, new))):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw(sql, args)
            self.assertIn('criteria_supersessions is append-only', str(cm.exception))
            show(f'置き換え {label}', cm.exception)
        self.assertEqual(self.conn.execute('SELECT reason FROM criteria_supersessions').fetchone()[0], self.REASON)

    # 改訂4 -----------------------------------------------------------
    def test_26_deadline_passes_during_revise(self):
        # 期限前に revise し、期限後に decide すると kill が記録される
        hyp, crit, human = self.revised_hyp_on_date()
        results = ledger.decide(self.conn, hyp, ask=lambda c, e: self.fail('kill なら人間に問わない'), on_date='2020-01-02')
        self.assertEqual(results[0][2].outcome, 'kill')
        self.assertEqual(self.status(hyp), 'killed')
        d = ledger.latest_decision(self.conn, crit)
        self.assertEqual((d['outcome'], d['decided_by']), ('kill', 'rule'))
        # CLI（実際の今日。端末なし）でも同じ
        hyp2, crit2, _ = self.revised_hyp_on_date()
        r = run_cli(self.db, 'decide', '--hyp', str(hyp2))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('kill を記録', r.stdout)
        self.assertIn('status: killed', r.stdout)
        # 期限日のうちは kill にならない
        hyp3, crit3, _ = self.revised_hyp_on_date()
        results = ledger.decide(self.conn, hyp3, ask=lambda c, e: 'revise', on_date='2020-01-01')
        self.assertIsNone(results[0][2])
        self.assertEqual(self.status(hyp3), 'revised')

    def test_26b_revise_refuses_only_continue_and_scale(self):
        # 期限内で証拠は合格：continue は記録しない
        hyp, crit, human = self.revised_hyp(deadline=FUTURE)
        for i in range(3):
            self.ev(hyp, ref=f'架空面談#{i}')
        decisions = lambda: self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0]  # noqa: E731
        before = decisions()
        for answer in ('continue', 'scale'):
            results = ledger.decide(self.conn, hyp, ask=lambda c, e: answer,
                                    ask_override=lambda c, u: self.fail('revise 中は上書きの理由を問わない'))
            self.assertIn('continue は記録しません', results[0][3])
            self.assertIn(f'{answer} は記録しません', results[1][3])
            self.assertEqual(decisions(), before)
        r = run_cli(self.db, 'decide', '--hyp', str(hyp))
        self.assertEqual(r.returncode, 2)
        self.assertIn('continue は記録しません', r.stdout)
        for outcome, message in (('continue', 'revise requires'), ('scale', 'revise requires')):
            rule = 'override: 直接挿入で上書きしようとした二十文字以上の架空の理由' if outcome == 'scale' else '直接挿入'
            cid = human if outcome == 'scale' else crit
            by = 'hiro' if outcome == 'scale' else 'rule'
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                            VALUES(?,?,?,?,?,'[]')''', (hyp, cid, outcome, rule, by))
            self.assertIn(message, str(cm.exception))
            show(f'revise 中の {outcome}', cm.exception)
        # revise 中でも human の revise と kill は記録する
        ledger.decide(self.conn, hyp, ask=lambda c, e: 'revise')
        self.assertEqual(self.conn.execute("SELECT count(*) FROM decisions WHERE outcome='revise'").fetchone()[0], 2)
        ledger.decide(self.conn, hyp, ask=lambda c, e: 'kill')
        self.assertEqual(self.status(hyp), 'killed')

    def revised_hyp_on_date(self):
        """期限 2020-01-01 で未達の条件と human 条件があり、期限前の日付で revise した仮説。"""
        hyp = self.plain_hyp()
        crit = self.level(hyp, min_count=3, deadline=PAST, kill='{"on_deadline_without_pass":true}')
        self.approve(crit)
        human = self.human(hyp)
        ledger.decide(self.conn, hyp, ask=lambda c, e: 'revise', on_date='2019-12-01')
        self.assertEqual(self.status(hyp), 'revised')
        return hyp, crit, human

    def test_27_supersede_only_within_deadline(self):
        hyp, old, _ = self.revised_hyp_on_date()
        new = self.level(hyp)
        with self.assertRaises(ledger.LedgerError) as cm:
            self.supersede(new, old)
        self.assertIn('期限（2020-01-01）を過ぎている', str(cm.exception))
        self.assertIsNone(self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (new,)).fetchone()[0])
        self.approve(new)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO criteria_supersessions(old_criteria_id,new_criteria_id,reason,decided_by)
                        VALUES(?,?,?,'hiro')''', (old, new, self.REASON))
        self.assertIn('past its deadline', str(cm.exception))
        show('期限後の置き換え', cm.exception)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM criteria_supersessions').fetchone()[0], 0)
        ledger.decide(self.conn, hyp, ask=lambda c, e: self.fail('kill なら人間に問わない'))  # 先に decide で kill 判定
        self.assertEqual(self.status(hyp), 'killed')
        # 期限日（日本時間）は期限内。前日は期限切れ（DBも日本時間で判定）
        today = ledger.today_tokyo()
        yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
        for deadline, allowed in ((today, True), (yesterday, False)):
            hyp2 = self.plain_hyp()
            old2 = self.level(hyp2, min_count=3, deadline=deadline, kill='{"on_deadline_without_pass":true}')
            self.approve(old2)
            self.human(hyp2)
            ledger.decide(self.conn, hyp2, ask=lambda c, e: 'revise', on_date=deadline)
            new2 = self.level(hyp2)
            if allowed:
                self.supersede(new2, old2)
            else:
                with self.assertRaises(ledger.LedgerError):
                    self.supersede(new2, old2)
                self.approve(new2)
                with self.assertRaises(sqlite3.IntegrityError) as cm:
                    self.raw('''INSERT INTO criteria_supersessions(old_criteria_id,new_criteria_id,reason,decided_by)
                                VALUES(?,?,?,'hiro')''', (old2, new2, self.REASON))
                self.assertIn('past its deadline', str(cm.exception))

    def test_28_scale_needs_strong_criteria_or_override(self):
        scale = lambda c, e: 'scale'  # noqa: E731
        # 段階1の条件だけが continue：上書きなしは拒否
        hyp = self.plain_hyp()
        weak = self.level(hyp, min_level=1, min_count=1)
        self.approve(weak)
        human = self.human(hyp)
        self.ev(hyp, strength=1, by='agent', source='public_web', ref='https://example.com/1')
        results = ledger.decide(self.conn, hyp, ask=scale)
        self.assertIn('continue がない', results[1][3])
        self.assertIsNone(ledger.latest_decision(self.conn, human))
        self.assertEqual(ledger.latest_decision(self.conn, weak)['outcome'], 'continue')
        self.assertEqual(self.status(hyp), 'open')
        results = ledger.decide(self.conn, hyp, ask=scale, ask_override=lambda c, u: 'あ' * 19)
        self.assertIsNone(ledger.latest_decision(self.conn, human))
        # 直接SQLでも拒否
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'scale','直接挿入','hiro','[]')''', (hyp, human))
        self.assertIn('level 2+', str(cm.exception))
        show('段階1だけで scale', cm.exception)
        # 上書きなら理由付きで記録される
        reason = '架空：公開情報しかないが、機会を逃さないよう拡大を判断する'
        seen = []
        results = ledger.decide(self.conn, hyp, ask=scale, ask_override=lambda c, u: seen.append(u) or reason)
        self.assertEqual(seen, [[]])  # 未達はないが、前提が足りない
        d = ledger.latest_decision(self.conn, human)
        self.assertEqual((d['outcome'], d['rule_applied']), ('scale', f'override: {reason}'))
        self.assertEqual(self.status(hyp), 'scaled')
        self.assertIn(' 上書き |', ledger.board(self.conn))
        # human 条件だけの仮説も同じ
        hyp2 = self.plain_hyp()
        human2 = self.human(hyp2)
        self.assertIsNotNone(ledger.decide(self.conn, hyp2, ask=scale)[0][3])
        self.assertIsNone(ledger.latest_decision(self.conn, human2))

    def test_28b_cli_override_prompt_without_unmet(self):
        class FakeTty(io.StringIO):
            def isatty(self):
                return True
        hyp = self.plain_hyp()
        self.approve(self.level(hyp, min_level=1, min_count=1))
        human = self.human(hyp)
        self.ev(hyp, strength=1, by='agent', source='public_web', ref='https://example.com/1')
        reason = '架空：端末で入力した、二十文字以上ある上書きの理由です'
        out = io.StringIO()
        with mock.patch('sys.stdin', FakeTty(f'scale\n{reason}\n')), mock.patch('sys.stdout', out):
            self.assertEqual(ledger.main(['--db', self.db, 'decide', '--hyp', str(hyp)]), 0)
        self.assertIn('段階2以上または自動判定の条件に continue がありません', out.getvalue())
        self.assertEqual(ledger.latest_decision(self.conn, human)['rule_applied'], f'override: {reason}')

    def test_29_strong_criteria_allow_scale(self):
        scale = lambda c, e: 'scale'  # noqa: E731
        # 段階2以上の条件が continue なら上書きなし（段階1の条件が並んでいてもよい）
        hyp = self.plain_hyp()
        self.approve(self.level(hyp, min_level=1, min_count=1))
        self.approve(self.level(hyp, min_level=2, min_count=1))
        human = self.human(hyp)
        self.ev(hyp, strength=2, ref='架空面談#1')
        results = ledger.decide(self.conn, hyp, ask=scale, ask_override=lambda c, u: self.fail('上書きは不要'))
        self.assertIsNone(results[2][3])
        self.assertFalse(ledger.latest_decision(self.conn, human)['rule_applied'].startswith('override:'))
        self.assertEqual(self.status(hyp), 'scaled')
        # 段階2以上の条件はあっても continue でなければ、未達として上書きが必要
        hyp2 = self.plain_hyp()
        self.approve(self.level(hyp2, min_level=2, min_count=9))
        self.human(hyp2)
        self.assertIn('未達の条件', ledger.decide(self.conn, hyp2, ask=scale)[1][3])
        # 段階2以上が continue でも、他に未達があれば直接SQLで拒否
        hyp4 = self.plain_hyp()
        self.approve(self.level(hyp4, min_level=2, min_count=1))
        self.approve(self.level(hyp4, min_level=3, min_count=1))
        human4 = self.human(hyp4)
        self.ev(hyp4, strength=2, ref='架空面談#4')
        ledger.decide(self.conn, hyp4)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'scale','直接挿入','hiro','[]')''', (hyp4, human4))
        self.assertIn('scale requires all other', str(cm.exception))
        show('未達ありの scale', cm.exception)
        # 将来の条件（直接登録。判定器は未実装）が continue でも通る
        for kind in ('test_pass', 'metric_threshold'):
            hyp3 = self.plain_hyp()
            digest = ledger.content_hash('{}', '{}', None)
            auto = self.raw('''INSERT INTO criteria(hypothesis_id,kind,pass_rule,kill_rule,approved_by,approved_at,content_hash)
                               VALUES(?,?,'{}','{}','hiro','2026-01-01T00:00:00Z',?)''', (hyp3, kind, digest)).lastrowid
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','架空の自動判定','rule','[]')''', (hyp3, auto))
            human3 = self.human(hyp3)
            ledger.decide(self.conn, hyp3, ask=scale)
            self.assertEqual(ledger.latest_decision(self.conn, human3)['outcome'], 'scale')
            self.assertEqual(self.status(hyp3), 'scaled')

    def test_29b_status_rechecks_strong_criteria(self):
        # 過去に通った scale の前提が置き換えで失われたら scaled と表示しない
        hyp = self.plain_hyp()
        strong = self.level(hyp, min_level=2, min_count=1)
        self.approve(strong)
        h1 = self.human(hyp)
        h2 = self.human(hyp)
        self.ev(hyp, ref='架空面談#1')
        answers = lambda a, b: (lambda c, e: a if c['id'] == h1 else b)  # noqa: E731
        ledger.decide(self.conn, hyp, ask=answers('continue', 'continue'))
        ledger.decide(self.conn, hyp, ask=answers('scale', 'continue'))
        self.assertEqual(self.status(hyp), 'scaled')
        ledger.decide(self.conn, hyp, ask=answers('scale', 'revise'))  # h1 の scale は未達で拒否され、最新は scale のまま
        self.assertEqual(ledger.latest_decision(self.conn, h1)['outcome'], 'scale')
        weak = self.level(hyp, min_level=1, min_count=1)
        self.supersede(weak, strong)
        ledger.decide(self.conn, hyp, ask=answers('scale', 'continue'))  # h1 の scale は前提不足で拒否、h2 と weak は continue
        self.assertEqual(ledger.latest_decision(self.conn, h1)['outcome'], 'scale')
        self.assertEqual(self.status(hyp), 'open')


if __name__ == '__main__':
    unittest.main()
