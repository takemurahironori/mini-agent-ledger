"""v1a のテスト（架空データのみ）。Discord には接続せず、キーチェーンも読まない。

コマンドは本物の CommandTree に登録したものを、偽のインタラクションで呼ぶ。
"""
import asyncio
import datetime
import io
import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import daily_decide  # noqa: E402
import discord  # noqa: E402
import discord_bot  # noqa: E402
import discord_config  # noqa: E402
import judges  # noqa: E402
import ledger  # noqa: E402
from discord import app_commands  # noqa: E402

LEDGER = str(ROOT / 'ledger.py')
TMP = ROOT / '.tmp'
FUTURE = '2099-12-31'
PAST = '2020-01-01'
KILL = '{"on_deadline_without_pass":true}'
HIRO, GUILD, CHANNEL = 1001, 2002, 3003
TOKEN = 'FAKEtokenFAKEtokenFAKEtok.FAKEto.FAKEtokenFAKEtokenFAKEtokenFAK'  # 架空。形だけ本物に似せる
TOKEN_SHAPE = re.compile(r'[\w-]{20,}\.[\w-]{5,}\.[\w-]{20,}')
INTERVIEW = app_commands.Choice(name='面談', value='interview')
WEB = app_commands.Choice(name='公開情報', value='public_web')
LEVEL2 = app_commands.Choice(name='2', value=2)
SECRET_SUMMARY = '架空の本文ログに出してはいけない文字列'
RETRACT_REASON = '架空：聞き間違いが分かったため'


def setUpModule():
    TMP.mkdir(exist_ok=True)


def tearDownModule():
    for p in TMP.iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()


class FakeTty(io.StringIO):
    def isatty(self):
        return True


class FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, content=None, *, ephemeral=False, file=None):
        self.sent.append(types.SimpleNamespace(content=content, ephemeral=ephemeral, file=file))


class Base(unittest.TestCase):
    next_interaction = 900000

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=TMP)
        self.addCleanup(shutil.rmtree, self.tmp)
        self.db = os.path.join(self.tmp, 'test.sqlite')
        self.conn = ledger.connect(self.db)
        self.addCleanup(self.conn.close)
        self.log = Path(self.tmp) / 'logs' / 'bot.log'
        self.config = {'hiro_user_id': HIRO, 'guild_id': GUILD, 'channel_id': CHANNEL, 'db_path': self.db}
        self.app = discord_bot.LedgerApp(self.config, log_path=self.log)
        self.client = discord_bot.LedgerClient(self.app)
        self.tree = self.client.tree
        self.guild = discord.Object(id=GUILD)
        goal = ledger.add_goal(self.conn, '架空の目標')
        self.goal = goal
        self.hyp = ledger.add_hypothesis(self.conn, goal, '架空の仮説：花屋の店主は廃棄の記録に毎週時間をかけている')

    # ---- 偽のインタラクション ----
    def interaction(self, user=HIRO, guild=GUILD, channel=CHANNEL):
        Base.next_interaction += 1
        return types.SimpleNamespace(id=Base.next_interaction, user=types.SimpleNamespace(id=user), guild_id=guild,
                                     channel_id=channel, response=FakeResponse())

    def call(self, name, interaction, **kwargs):
        command = self.tree.get_command(name, guild=self.guild)
        asyncio.run(command.callback(interaction, **kwargs))
        return interaction.response.sent[-1]

    def slash_ev(self, summary='架空の発言', type=INTERVIEW, strength=LEVEL2, ref=None, hyp=None, **who):
        interaction = self.interaction(**who)
        return self.call('ev', interaction, hypothesis=hyp or self.hyp, type=type, strength=strength,
                         summary=summary, ref=ref), interaction

    def slash_retract(self, evidence_id, reason=RETRACT_REASON, **who):
        return self.call('retract', self.interaction(**who), evidence_id=evidence_id, reason=reason)

    # ---- 台帳 ----
    def count(self, table='evidence'):
        return self.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def raw(self, sql, args=()):
        with self.conn:
            return self.conn.execute(sql, args)

    def criteria(self, hyp=None, min_level=2, min_count=1, deadline=FUTURE):
        crit = ledger.draft_criteria(self.conn, hyp or self.hyp, 'evidence_level',
                                     json.dumps({'min_level': min_level, 'min_count': min_count}), None, deadline)
        ledger.approve_criteria(self.conn, crit, lambda: 'y\n', lambda _: None)
        return crit

    def human(self, hyp=None):
        crit = ledger.draft_criteria(self.conn, hyp or self.hyp, 'human', '{"prompt":"架空"}')
        ledger.approve_criteria(self.conn, crit, lambda: 'y\n', lambda _: None)
        return crit

    def ev(self, hyp=None, ref='架空面談#1', strength=2):
        return ledger.add_evidence(self.conn, hyp or self.hyp, 'interview', ref, strength, '架空', 'hiro')

    def main(self, *argv, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('sys.stdin', FakeTty(stdin)), mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
            code = ledger.main(['--db', self.db, *argv])
        return code, out.getvalue(), err.getvalue()

    def run_cli(self, *argv, stdin=''):
        return subprocess.run([sys.executable, LEDGER, '--db', self.db, *argv], input=stdin,
                              capture_output=True, text=True, timeout=60)


class DiscordGuardTests(Base):
    OUTSIDERS = (dict(user=9), dict(guild=9), dict(channel=9), dict(guild=None))

    # 1 ---------------------------------------------------------------
    def test_01_outsiders_are_denied_and_nothing_is_recorded(self):
        eid = self.ev()
        for who in self.OUTSIDERS:
            with self.subTest(who=who):
                calls = (self.slash_ev(**who)[0], self.slash_retract(eid, **who),
                         self.call('board', self.interaction(**who)))
                for sent in calls:
                    self.assertEqual((sent.content, sent.ephemeral), ('この操作はできません', True))
                    self.assertIsNone(sent.file)
                self.assertEqual(self.count('evidence'), 1)
                self.assertEqual(self.count('evidence_retractions'), 0)

    def test_01b_autocomplete_hides_hypotheses_from_outsiders(self):
        for who in self.OUTSIDERS:
            self.assertEqual(self.app.hypothesis_choices(self.interaction(**who), ''), [])
        command = self.tree.get_command('ev', guild=self.guild)
        self.assertIsNotNone(command._params['hypothesis'].autocomplete)
        wired = asyncio.run(command._params['hypothesis'].autocomplete(self.interaction(), ''))
        self.assertEqual([c.value for c in wired], [self.hyp])

    def test_01c_denials_are_logged_with_user_and_command_only(self):
        self.slash_ev(summary=SECRET_SUMMARY, user=777)
        line = self.log.read_text(encoding='utf-8').strip()
        self.assertRegex(line, r'^\S+ user=777 ev denied$')

    def test_01d_autocomplete_lists_only_open_continued_revised(self):
        long = '架' * 40
        hyp = ledger.add_hypothesis(self.conn, self.goal, long)
        killed = ledger.add_hypothesis(self.conn, self.goal, '架空：中止済み')
        self.criteria(killed, min_count=9, deadline=PAST)
        ledger.decide(self.conn, killed)
        self.assertEqual(ledger.hypothesis_status(self.conn, killed), 'killed')
        choices = self.app.hypothesis_choices(self.interaction(), '')
        self.assertEqual([c.value for c in choices], [self.hyp, hyp])
        self.assertEqual(choices[1].name, f'#{hyp} ' + '架' * 30)
        self.assertEqual([c.value for c in self.app.hypothesis_choices(self.interaction(), f'#{hyp}')], [hyp])

    # 2 ---------------------------------------------------------------
    def test_02_ev_records_hiro_discord_and_recorded_at(self):
        sent, interaction = self.slash_ev(ref='架空面談A')
        row = self.conn.execute('SELECT * FROM evidence').fetchone()
        self.assertEqual((row['recorded_by'], row['channel'], row['strength'], row['source_type']),
                         ('hiro', 'discord', 2, 'interview'))
        self.assertEqual(row['source_ref'], f'discord:{interaction.id} | 架空面談A')
        at = datetime.datetime.strptime(row['recorded_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
        self.assertLess(abs(datetime.datetime.now(datetime.timezone.utc) - at), datetime.timedelta(seconds=60))
        self.assertEqual(sent.content, f"証拠 #{row['id']} を記録しました（仮説 #{self.hyp}、段階2）")
        self.assertFalse(sent.ephemeral)
        # ref なし
        _, second = self.slash_ev()
        row = self.conn.execute('SELECT source_ref FROM evidence ORDER BY id DESC').fetchone()
        self.assertEqual(row['source_ref'], f'discord:{second.id}')
        self.assertIn('拒否', self.slash_ev(hyp=999)[0].content)

    def test_02b_same_source_through_discord_counts_once(self):
        crit = self.criteria(min_count=2)
        self.slash_ev(ref='架空面談A')
        self.slash_ev(ref='架空面談A')  # interaction id が違っても同じ出典
        self.ev(ref='架空面談A')  # 端末から記録しても同じ出典
        self.assertIsNone(ledger.decide(self.conn, self.hyp)[0][2])
        self.slash_ev(ref='架空面談B')
        verdict = ledger.decide(self.conn, self.hyp)[0][2]
        self.assertEqual(verdict.outcome, 'continue')
        self.assertIn('重複を除いて2件', verdict.rule_applied)
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'continue')
        # 出典なしは投稿ごとに別の証拠、URLはドメインを数える
        self.assertEqual(judges.normalize_source_ref('discord:1'), 'discord:1')
        self.assertEqual(judges.normalize_source_ref('discord:1 | https://EXAMPLE.com/a/'), 'https://example.com/a')
        self.assertEqual(judges.source_domain('discord:1 | https://www.example.com/a'), 'example.com')

    # 3 ---------------------------------------------------------------
    def test_03_db_enforces_channel_and_recorded_by(self):
        insert = '''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                    VALUES(1,'interview','架空',1,'架空',?,?)'''
        for by, channel in (('hiro', 'ingest'), ('agent', 'tty'), ('agent', 'discord'), ('agent', None), ('hiro', None),
                            ('system', 'tty'), ('system', 'ingest')):
            with self.subTest(by=by, channel=channel):
                with self.assertRaises(sqlite3.IntegrityError) as cm:
                    self.raw(insert, (by, channel))
                self.assertIn('channel_matches_recorded_by', str(cm.exception))
        with self.assertRaises(sqlite3.IntegrityError):
            self.raw(insert, ('hiro', 'mail'))
        for by, channel in (('hiro', 'tty'), ('hiro', 'discord'), ('agent', 'ingest'), ('system', None)):
            self.raw(insert, (by, channel))
        self.assertEqual(self.count(), 4)

    def test_03b_recorded_at_cannot_be_specified(self):
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel,recorded_at)
                        VALUES(1,'interview','架空',2,'架空','hiro','tty','2020-01-01T00:00:00Z')''')
        self.assertIn('recorded_at cannot be specified', str(cm.exception))
        self.assertEqual(self.count(), 0)
        eid = self.ev()
        with self.assertRaises(sqlite3.IntegrityError):  # 後から書き換えることもできない
            self.raw("UPDATE evidence SET recorded_at='2020-01-01T00:00:00Z' WHERE id=?", (eid,))
        r = self.run_cli('ev', 'add', '--hyp', '1', '--source-type', 'interview', '--ref', 'x', '--strength', '2',
                         '--summary', 'x', '--recorded-at', '2020-01-01T00:00:00Z')  # CLIにも引数がない
        self.assertEqual(r.returncode, 2)
        self.assertIn('unrecognized arguments', r.stderr)

    def test_03c_cli_ev_add_has_no_by_and_records_tty(self):
        args = ('ev', 'add', '--hyp', str(self.hyp), '--source-type', 'interview', '--ref', '架空', '--strength', '3',
                '--summary', '架空')
        r = self.run_cli(*args, '--by', 'hiro')
        self.assertEqual(r.returncode, 2)
        self.assertIn('unrecognized arguments', r.stderr)
        r = self.run_cli(*args)  # 非TTY
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.main(*args)[0], 0)
        row = self.conn.execute('SELECT recorded_by, channel FROM evidence').fetchone()
        self.assertEqual(tuple(row), ('hiro', 'tty'))

    def test_03d_ingest_channel(self):
        inbox = Path(self.tmp) / 'inbox'
        inbox.mkdir()
        (inbox / 'a.json').write_text(json.dumps({'hypothesis_id': self.hyp, 'source_ref': 'https://example.com/a',
                                                  'summary': '架空'}), encoding='utf-8')
        self.assertEqual(self.run_cli('ingest', '--inbox', str(inbox)).returncode, 0)
        row = self.conn.execute('SELECT recorded_by, channel, strength FROM evidence').fetchone()
        self.assertEqual(tuple(row), ('agent', 'ingest', 1))

    # 4 ---------------------------------------------------------------
    def test_04_public_web_requires_url(self):
        for ref in (None, '', '架空のブログ', 'ftp://example.com/x', 'www.example.com', 'HTTPS://example.com', 'https://'):
            with self.subTest(ref=ref):
                sent = self.slash_ev(type=WEB, ref=ref)[0]
                self.assertIn('URL', sent.content)
                self.assertTrue(sent.ephemeral)
        self.assertEqual(self.count(), 0)
        for ref in ('http://example.com/a', 'https://example.com/b'):
            self.assertFalse(self.slash_ev(type=WEB, ref=ref)[0].ephemeral)
        self.assertEqual(self.count(), 2)
        # DBのCHECK：Discord の形式以外は通らない
        for by, channel, ref in (('hiro', 'discord', 'discord:1 | 架空'), ('hiro', 'tty', 'discord:1 | https://example.com'),
                                 ('hiro', 'discord', 'discord:x | https://example.com'), ('system', None, '架空の記事')):
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                self.raw('''INSERT INTO evidence(hypothesis_id,source_type,source_ref,strength,summary,recorded_by,channel)
                            VALUES(1,'public_web',?,2,'架空',?,?)''', (ref, by, channel))
            self.assertIn('public_web_requires_url', str(cm.exception))

    def test_04b_summary_control_chars_and_newlines(self):
        for text in ('架空\x1b[2J', '架空\x00', '架空\t', '架空\x7f', '架空\x85'):
            sent = self.slash_ev(summary=text)[0]
            self.assertIn('制御文字', sent.content)
            self.assertTrue(sent.ephemeral)
        self.assertIn('制御文字', self.slash_ev(ref='架空\x1b[2J')[0].content)
        self.assertEqual(self.count(), 0)
        self.slash_ev(summary='一行目\n二行目\r\n三行目\r四行目')
        self.assertEqual(self.conn.execute('SELECT summary FROM evidence').fetchone()[0], '一行目 / 二行目 / 三行目 / 四行目')

    def test_04c_summary_length(self):
        self.assertIn('500文字以内', self.slash_ev(summary='あ' * 501)[0].content)
        self.assertEqual(self.count(), 0)
        self.slash_ev(summary='あ' * 500)
        self.assertEqual(self.count(), 1)
        params = self.tree.get_command('ev', guild=self.guild)._params
        self.assertEqual(params['summary'].max_value, 500)  # Discord 側の入力欄でも止める
        self.assertEqual([c.value for c in params['type'].choices],
                         ['interview', 'observation', 'usage_log', 'payment', 'public_web'])
        self.assertEqual([c.value for c in params['strength'].choices], [1, 2, 3, 4, 5])
        self.assertFalse(params['ref'].required)

    # 5 ---------------------------------------------------------------
    def test_05_retracted_evidence_leaves_the_count(self):
        self.criteria(min_count=2)
        first, second = self.ev(ref='架空面談A'), self.ev(ref='架空面談B')
        self.assertEqual(ledger.decide(self.conn, self.hyp)[0][2].evidence_ids, [first, second])
        decided = self.conn.execute('SELECT * FROM decisions').fetchone()
        sent = self.slash_retract(first)
        self.assertEqual(sent.content, f'証拠 #{first} を取り消しました')
        # 過去の判定は変わらず、status は次の decide まで変わらない
        self.assertEqual(tuple(self.conn.execute('SELECT * FROM decisions').fetchone()), tuple(decided))
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'continued')
        self.assertEqual([r['id'] for r in self.conn.execute('SELECT id FROM active_evidence')], [second])
        verdict = ledger.decide(self.conn, self.hyp)[0][2]
        self.assertEqual(verdict.outcome, 'unmet')
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'open')
        self.assertEqual(self.count('decisions'), 2)
        self.assertIsNone(ledger.decide(self.conn, self.hyp)[0][2])  # 同じ状態で unmet を繰り返さない
        self.assertEqual(self.count('decisions'), 2)
        third = self.ev(ref='架空面談C')
        self.assertEqual(ledger.decide(self.conn, self.hyp)[0][2].evidence_ids, [second, third])
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'continued')

    def test_05b_retraction_blocks_scale_until_met_again(self):
        self.criteria()
        human = self.human()
        eid = self.ev()
        ledger.decide(self.conn, self.hyp, ask=lambda c, e: 'continue')
        ledger.retract_evidence(self.conn, eid, RETRACT_REASON, 'tty')
        results = ledger.decide(self.conn, self.hyp, ask=lambda c, e: 'scale')
        self.assertEqual(results[0][2].outcome, 'unmet')
        self.assertIn('未達の条件', results[1][3])
        self.assertEqual(ledger.latest_decision(self.conn, human)['outcome'], 'continue')
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'open')

    def test_05c_retraction_counts_toward_kill_and_human_view(self):
        crit = self.criteria(deadline=PAST)
        eid = self.ev()
        ledger.retract_evidence(self.conn, eid, RETRACT_REASON, 'tty')
        seen = []
        other = ledger.add_hypothesis(self.conn, self.goal, '架空の別の仮説')
        self.human(other)
        kept, gone = self.ev(other, ref='架空A'), self.ev(other, ref='架空B')
        ledger.retract_evidence(self.conn, gone, RETRACT_REASON, 'tty')
        ledger.decide(self.conn, other, ask=lambda c, e: seen.extend(x['id'] for x in e) or 'continue')
        self.assertEqual(seen, [kept])
        self.assertEqual(ledger.decide(self.conn, self.hyp)[0][2].outcome, 'kill')
        self.assertEqual(json.loads(ledger.latest_decision(self.conn, crit)['evidence_ids']), [])

    def test_05c2_unmet_is_not_recorded_with_kill_or_during_revise(self):
        # 同じ decide で kill が出たら、判定しなかった条件を unmet にしない
        hyp = ledger.add_hypothesis(self.conn, self.goal, '架空：期限切れと合格済みが並ぶ仮説')
        doomed = self.criteria(hyp, min_level=5, deadline=PAST)
        passed = self.criteria(hyp, min_level=2)
        self.ev(hyp)
        self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                    VALUES(?,?,'continue','架空の過去の合格','rule','[]')''', (hyp, passed))
        results = ledger.decide(self.conn, hyp)
        self.assertEqual(results[0][2].outcome, 'kill')
        self.assertIsNone(results[1][2])
        self.assertEqual(ledger.latest_decision(self.conn, doomed)['outcome'], 'kill')
        self.assertEqual(ledger.latest_decision(self.conn, passed)['outcome'], 'continue')
        # revise 中は unmet を記録しない（最新判定が revise のままで、置き換えができる）
        crit = self.criteria()
        self.human()
        eid = self.ev()
        ledger.decide(self.conn, self.hyp, ask=lambda c, e: 'revise')
        ledger.retract_evidence(self.conn, eid, RETRACT_REASON, 'tty')
        before = self.count('decisions')
        ledger.decide(self.conn, self.hyp, ask=lambda c, e: 'revise')
        self.assertEqual(self.count('decisions'), before + 1)  # human の revise だけ
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'continue')

    def test_05d_second_retraction_refused(self):
        eid = self.ev()
        self.assertFalse(self.slash_retract(eid).ephemeral)
        sent = self.slash_retract(eid, reason='二回目の取り消しの理由です')
        self.assertIn('すでに取り消されています', sent.content)
        self.assertTrue(sent.ephemeral)
        self.assertEqual(self.count('evidence_retractions'), 1)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw("INSERT INTO evidence_retractions(evidence_id,reason,channel) VALUES(?,?,'tty')", (eid, RETRACT_REASON))
        self.assertIn('already retracted', str(cm.exception))
        self.assertIn('拒否', self.slash_retract(999).content)  # 存在しない証拠

    def test_05e_retractions_are_append_only(self):
        eid = self.ev()
        ledger.retract_evidence(self.conn, eid, RETRACT_REASON, 'tty')
        rid = self.conn.execute('SELECT id FROM evidence_retractions').fetchone()[0]
        other = self.ev(ref='架空B')
        for label, sql, args in (
                ('UPDATE', "UPDATE evidence_retractions SET reason='書き換えようとした理由です' WHERE id=?", (rid,)),
                ('DELETE', 'DELETE FROM evidence_retractions WHERE id=?', (rid,)),
                ('REPLACE id', "INSERT OR REPLACE INTO evidence_retractions(id,evidence_id,reason,channel) VALUES(?,?,'置き換えようとした理由','tty')", (rid, other)),
                ('REPLACE evidence', "INSERT OR REPLACE INTO evidence_retractions(evidence_id,reason,channel) VALUES(?,'置き換えようとした理由','tty')", (eid,))):
            with self.subTest(label):
                with self.assertRaises(sqlite3.IntegrityError) as cm:
                    self.raw(sql, args)
                self.assertIn('evidence_retractions is append-only', str(cm.exception))
        self.assertEqual(self.conn.execute('SELECT reason FROM evidence_retractions').fetchone()[0], RETRACT_REASON)

    def test_05f_reason_length_and_control_chars(self):
        eid = self.ev()
        self.assertIn('10文字以上', self.slash_retract(eid, reason='あ' * 9).content)
        self.assertIn('10文字以上', self.slash_retract(eid, reason=' ' * 12).content)
        self.assertIn('制御文字', self.slash_retract(eid, reason='架空の理由です\x1b[2J十文字以上').content)
        self.assertEqual(self.count('evidence_retractions'), 0)
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw("INSERT INTO evidence_retractions(evidence_id,reason,channel) VALUES(?,?,'tty')", (eid, 'あ' * 9))
        self.assertIn('retraction_reason_length', str(cm.exception))
        with self.assertRaises(sqlite3.IntegrityError):
            self.raw("INSERT INTO evidence_retractions(evidence_id,reason,channel) VALUES(?,?,'ingest')", (eid, RETRACT_REASON))
        with self.assertRaises(sqlite3.IntegrityError):  # 存在しない証拠は外部キーで拒否
            self.raw("INSERT INTO evidence_retractions(evidence_id,reason,channel) VALUES(999,?,'tty')", (RETRACT_REASON,))

    def test_05g_decision_cannot_cite_retracted_evidence(self):
        crit = self.criteria()
        eid = self.ev()
        ledger.retract_evidence(self.conn, eid, RETRACT_REASON, 'tty')
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            self.raw('''INSERT INTO decisions(hypothesis_id,criteria_id,outcome,rule_applied,decided_by,evidence_ids)
                        VALUES(?,?,'continue','直接挿入','rule',?)''', (self.hyp, crit, f'[{eid}]'))
        self.assertIn('retracted evidence', str(cm.exception))

    def test_05h_cli_retract_needs_terminal(self):
        eid = self.ev()
        r = self.run_cli('ev', 'retract', str(eid), stdin=RETRACT_REASON + '\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.count('evidence_retractions'), 0)
        code, _, err = self.main('ev', 'retract', str(eid), stdin='短い\n')
        self.assertEqual(code, 2)
        self.assertIn('10文字以上', err)
        code, out, _ = self.main('ev', 'retract', str(eid), stdin=RETRACT_REASON + '\n')
        self.assertEqual(code, 0, out)
        row = self.conn.execute('SELECT evidence_id, reason, channel FROM evidence_retractions').fetchone()
        self.assertEqual(tuple(row), (eid, RETRACT_REASON, 'tty'))

    def test_05i_board_shows_retractions_and_excludes_them(self):
        keep, gone = self.ev(ref='架空A'), self.ev(ref='架空B', strength=3)
        ledger.retract_evidence(self.conn, gone, RETRACT_REASON, 'tty')
        text = ledger.board(self.conn)
        self.assertIn('段階1: 0 / 段階2: 1 / 段階3: 0', text)
        self.assertIn('- 取り消し済みの証拠: 1 件', text)
        self.assertIn(f'証拠 #{gone}: {RETRACT_REASON}', text)
        self.assertNotIn(f'証拠 #{keep}:', text)

    # 6 ---------------------------------------------------------------
    def test_06_rate_limit_31st_is_refused(self):
        evidence = [self.slash_ev(ref=f'架空{i}')[0] for i in range(29)]
        self.assertTrue(all(not s.ephemeral for s in evidence))
        self.assertEqual(self.count(), 29)
        self.assertFalse(self.slash_retract(1).ephemeral)  # 取り消しも同じ枠で数える。30回目
        self.assertEqual(ledger.discord_writes_last_hour(self.conn), 30)
        for sent in (self.slash_ev()[0], self.slash_retract(2)):
            self.assertIn('回数制限', sent.content)
            self.assertTrue(sent.ephemeral)
        self.assertEqual((self.count(), self.count('evidence_retractions')), (29, 1))
        self.assertFalse(self.call('board', self.interaction()).ephemeral)  # 閲覧は制限しない
        self.assertIn('rate_limited', self.log.read_text(encoding='utf-8'))

    def test_06b_rate_limit_counts_only_discord_in_the_last_hour(self):
        self.ev()  # 端末の記録は数えない
        self.assertEqual(ledger.discord_writes_last_hour(self.conn), 0)
        ledger.retract_evidence(self.conn, 1, RETRACT_REASON, 'tty')
        self.assertEqual(ledger.discord_writes_last_hour(self.conn), 0)
        self.slash_ev()
        self.assertEqual(ledger.discord_writes_last_hour(self.conn), 1)
        later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1, minutes=1)
        self.assertEqual(ledger.discord_writes_last_hour(self.conn, at=later), 0)

    # 7 ---------------------------------------------------------------
    def test_07_board_over_2000_chars_is_attached(self):
        sent = self.call('board', self.interaction())
        self.assertIsNone(sent.file)
        self.assertIn('実験台帳ボード', sent.content)
        with mock.patch.object(ledger, 'board', return_value='あ' * 2000):
            sent = self.call('board', self.interaction())
            self.assertEqual((len(sent.content), sent.file), (2000, None))
        with mock.patch.object(ledger, 'board', return_value='あ' * 2001):
            sent = self.call('board', self.interaction())
        self.assertIsNone(sent.content)
        self.assertEqual(sent.file.filename, 'board.md')
        self.assertEqual(sent.file.fp.read().decode('utf-8'), 'あ' * 2001)

    # 13 --------------------------------------------------------------
    def test_13_no_commands_for_approve_human_or_supersede(self):
        names = {c.name for c in self.tree.get_commands(guild=self.guild)}
        self.assertEqual(names, {'ev', 'retract', 'board'})
        self.assertEqual(self.tree.get_commands(), [])  # global には登録しない
        self.assertEqual(self.tree.get_commands(guild=discord.Object(id=9)), [])
        source = (ROOT / 'discord_bot.py').read_text(encoding='utf-8')
        code = source.split('"""', 2)[2]
        for word in ('approve', 'decide', 'supersede', 'draft_criteria', 'ask_on_tty'):
            self.assertNotIn(word, code)
        self.assertIsNone(re.search(r'\b(SELECT|INSERT|UPDATE|DELETE)\b|\.execute\(', code))

    def test_13b_intents_and_sync(self):
        self.assertFalse(self.client.intents.message_content)
        self.assertFalse(self.client.intents.messages)
        self.assertFalse(self.client.allowed_mentions.everyone)
        with mock.patch.object(self.tree, 'sync', new=mock.AsyncMock()) as sync:
            asyncio.run(self.client.setup_hook())
        sync.assert_awaited_once()
        self.assertEqual(sync.await_args.kwargs['guild'].id, GUILD)

    # 14 --------------------------------------------------------------
    def assert_clean_logs(self, *texts):
        for text in texts:
            self.assertNotIn(SECRET_SUMMARY, text)
            self.assertNotIn(TOKEN, text)
            self.assertIsNone(TOKEN_SHAPE.search(text), text)

    def test_14_logs_have_no_token_or_summary(self):
        self.slash_ev(summary=SECRET_SUMMARY)
        self.slash_ev(summary=SECRET_SUMMARY + '\x1b')  # 拒否の経路
        self.slash_ev(summary=SECRET_SUMMARY, type=WEB, ref=SECRET_SUMMARY)
        self.slash_ev(summary=SECRET_SUMMARY, user=9)
        self.slash_retract(1, reason=SECRET_SUMMARY)
        self.slash_retract(1, reason=SECRET_SUMMARY)  # 2回目は拒否
        with mock.patch.object(ledger, 'add_discord_evidence', side_effect=RuntimeError(SECRET_SUMMARY + TOKEN)):
            sent = self.slash_ev(summary=SECRET_SUMMARY)[0]
        self.assertNotIn(SECRET_SUMMARY, sent.content)
        self.call('board', self.interaction())
        text = self.log.read_text(encoding='utf-8')
        self.assertEqual(len(text.splitlines()), 8)
        self.assert_clean_logs(text)
        self.assertRegex(text, r'\S+ \d+ ev ok evidence=1\n')
        self.assertRegex(text, r'\S+ \d+ ev rejected\n')
        self.assertRegex(text, r'\S+ \d+ ev error:RuntimeError\n')
        self.assertRegex(text, r'\S+ \d+ retract ok retracted=1\n')
        self.assertRegex(text, r'\S+ \d+ board ok text\n')

    def test_14b_daily_logs_have_no_token(self):
        self.criteria()
        self.ev()
        log = Path(self.tmp) / 'logs' / 'daily.log'
        def fail(text):
            raise RuntimeError(TOKEN)
        self.assertFalse(daily_decide.run(self.conn, lambda: fail, log))
        self.assert_clean_logs(log.read_text(encoding='utf-8'))
        self.assertIn('notify_failed:RuntimeError', log.read_text(encoding='utf-8'))

    def test_14c_sender_uses_token_only_in_header(self):
        requests = []
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
        def fake_urlopen(request, timeout):
            requests.append(request)
            return Response()
        with mock.patch.object(daily_decide, 'read_token', return_value=TOKEN), \
                mock.patch('urllib.request.urlopen', fake_urlopen):
            daily_decide.discord_sender(CHANNEL)('架空の通知')
        request = requests[0]
        self.assertEqual(request.full_url, f'https://discord.com/api/v10/channels/{CHANNEL}/messages')
        self.assertEqual(request.get_header('Authorization'), f'Bot {TOKEN}')
        body = json.loads(request.data)
        self.assertEqual(body, {'content': '架空の通知', 'allowed_mentions': {'parse': []}})


class TerminalTests(Base):
    # 8 ---------------------------------------------------------------
    def draft(self):
        return ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', '{"min_level":2,"min_count":1}', None, FUTURE)

    def approved_at(self, crit):
        return self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (crit,)).fetchone()[0]

    def test_08_approve_only_with_y(self):
        crit = self.draft()
        for answer in ('n\n', '\n', '', 'yes\n', 'はい\n', ' \n', 'N\n'):
            with self.subTest(answer=answer):
                code, _, err = self.main('crit', 'approve', str(crit), stdin=answer)
                self.assertEqual(code, 2)
                self.assertIn('承認しませんでした', err)
                self.assertIsNone(self.approved_at(crit))
        code, out, _ = self.main('crit', 'approve', str(crit), stdin='y\n')
        self.assertEqual(code, 0)
        for text in ('min_level', 'on_deadline_without_pass', FUTURE, '承認後は変更・削除できません', '[y/N]'):
            self.assertIn(text, out)
        row = self.conn.execute('SELECT * FROM criteria WHERE id=?', (crit,)).fetchone()
        self.assertEqual(row['approved_by'], 'hiro')
        self.assertEqual(row['content_hash'], ledger.content_hash(row['pass_rule'], row['kill_rule'], row['deadline']))

    def test_08b_approve_non_tty_refused(self):
        crit = self.draft()
        r = self.run_cli('crit', 'approve', str(crit), stdin='y\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertIsNone(self.approved_at(crit))

    def test_08c_supersede_still_asks_reason(self):
        old = self.criteria(min_count=3)
        self.human()
        ledger.decide(self.conn, self.hyp, ask=lambda c, e: 'revise')
        new = self.draft()
        self.assertEqual(self.main('crit', 'approve', str(new), '--supersedes', str(old), stdin='n\n')[0], 2)
        self.assertEqual(self.main('crit', 'approve', str(new), '--supersedes', str(old), stdin='y\n短い\n')[0], 2)
        self.assertIsNone(self.approved_at(new))
        reason = '架空：検証の前提が変わったので条件を置き換える'
        self.assertEqual(self.main('crit', 'approve', str(new), '--supersedes', str(old), stdin=f'y\n{reason}\n')[0], 0)
        self.assertEqual(self.conn.execute('SELECT reason FROM criteria_supersessions').fetchone()[0], reason)
        self.assertIn('- 条件の置き換え（期限延長）: 1 回', ledger.board(self.conn))

    # ev（対話） --------------------------------------------------------
    def test_08d_interactive_ev(self):
        r = self.run_cli('ev', stdin='1\n1\n2\n架空\n架空\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.count(), 0)
        code, out, _ = self.main('ev', stdin='1\n1\n2\n架空の要約\n架空面談A\n')
        self.assertEqual(code, 0, out)
        row = self.conn.execute('SELECT * FROM evidence').fetchone()
        self.assertEqual((row['hypothesis_id'], row['source_type'], row['strength'], row['summary'], row['source_ref'],
                          row['recorded_by'], row['channel']),
                         (self.hyp, 'interview', 2, '架空の要約', '架空面談A', 'hiro', 'tty'))
        self.assertIn('1. 面談', out)
        self.assertIn('自分から困りごとを話した', out)
        self.assertIn('証拠 #1 を記録しました', out)
        # 不正な番号は聞き直す。3回とも不正なら記録しない
        self.assertEqual(self.main('ev', stdin='9\n1\n1\n2\n架空\n架空面談B\n')[0], 0)
        self.assertEqual(self.main('ev', stdin='9\n9\n9\n')[0], 2)
        # 公開情報はURL必須、要約の制御文字と空は拒否
        self.assertEqual(self.count(), 2)
        web = list(ledger.SOURCE_TYPES).index('public_web') + 1
        code, _, err = self.main('ev', stdin=f'1\n{web}\n1\n架空\n架空の記事\n')
        self.assertEqual(code, 2)
        self.assertIn('URL（http://', err)  # DBのCHECKより先に、分かる理由で拒否する
        self.assertEqual(self.main('ev', stdin=f'1\n{web}\n1\n架空\nhttps://example.com/a\n')[0], 0)
        self.assertEqual(self.main('ev', stdin='1\n1\n2\n架空\x1b[2J\n架空\n')[0], 2)
        code, _, err = self.main('ev', stdin='1\n1\n2\n\n架空\n')
        self.assertEqual(code, 2)
        self.assertIn('要約が空', err)
        self.assertEqual(self.main('ev', stdin='1\n1\n2\n架空\n\n')[0], 2)
        self.assertEqual(self.count(), 3)

    # 9 ---------------------------------------------------------------
    GOOD = ('- hyp: 1 | type: interview | strength: 2 | ref: 面談A | summary: 架空の発言\n'
            '\n'
            '- hyp: 1 | type: public_web | strength: 1 | ref: https://example.com/a | summary: 架空 | 区切りを含む要約\n')

    def write(self, text):
        path = Path(self.tmp) / 'import.md'
        path.write_text(text, encoding='utf-8')
        return str(path)

    def test_09_import_all(self):
        code, out, _ = self.main('ev', 'import', self.write(self.GOOD), stdin='y\n')
        self.assertEqual(code, 0, out)
        rows = self.conn.execute('SELECT * FROM evidence ORDER BY id').fetchall()
        self.assertEqual([(r['source_type'], r['strength'], r['source_ref'], r['summary'], r['recorded_by'], r['channel']) for r in rows],
                         [('interview', 2, '面談A', '架空の発言', 'hiro', 'tty'),
                          ('public_web', 1, 'https://example.com/a', '架空 | 区切りを含む要約', 'hiro', 'tty')])
        self.assertIn('面談A', out)  # 取り込む前の一覧
        self.assertLess(out.index('面談A'), out.index('[y/N]'))
        self.assertIn('2 件を記録しました', out)

    def test_09b_any_bad_line_records_nothing(self):
        bad_lines = ('これは書式違反の行です',
                     '- hyp: x | type: interview | strength: 2 | ref: 面談 | summary: 架空',
                     '- hyp: 1 | type: mail | strength: 2 | ref: 面談 | summary: 架空',
                     '- hyp: 1 | type: interview | strength: 6 | ref: 面談 | summary: 架空',
                     '- hyp: 1 | type: interview | strength: 0 | ref: 面談 | summary: 架空',
                     '- hyp: 999 | type: interview | strength: 2 | ref: 面談 | summary: 架空',
                     '- hyp: 1 | type: public_web | strength: 1 | ref: 架空の記事 | summary: 架空',
                     '- hyp: 1 | type: interview | strength: 2 | summary: 架空',
                     '- hyp: 1 | type: interview | strength: 2 | ref: 面談 | summary: 架空\x1b[2J',
                     '- type: interview | hyp: 1 | strength: 2 | ref: 面談 | summary: 架空')
        for bad in bad_lines:
            with self.subTest(bad=bad):
                code, _, err = self.main('ev', 'import', self.write(self.GOOD + bad + '\n'), stdin='y\n')
                self.assertEqual(code, 2)
                self.assertIn('1件も取り込みません', err)
                self.assertIn('4行目', err)
                self.assertEqual(self.count(), 0)

    def test_09c_import_confirm_and_terminal(self):
        path = self.write(self.GOOD)
        for answer in ('n\n', '\n'):
            self.assertEqual(self.main('ev', 'import', path, stdin=answer)[0], 2)
        r = self.run_cli('ev', 'import', path, stdin='y\n')
        self.assertEqual(r.returncode, 2)
        self.assertIn('端末（TTY）', r.stderr)
        self.assertEqual(self.main('ev', 'import', self.write('\n\n'), stdin='y\n')[0], 2)
        self.assertEqual(self.main('ev', 'import', str(Path(self.tmp) / 'none.md'), stdin='y\n')[0], 2)
        self.assertEqual(self.count(), 0)

    def test_09d_import_is_one_transaction(self):
        real = ledger.insert_evidence
        calls = []
        def fail_second(*args):
            calls.append(args)
            if len(calls) == 2:
                raise sqlite3.IntegrityError('架空のDB拒否')
            return real(*args)
        with mock.patch.object(ledger, 'insert_evidence', fail_second):
            code, _, err = self.main('ev', 'import', self.write(self.GOOD), stdin='y\n')
        self.assertEqual(code, 2)
        self.assertIn('1件も取り込みませんでした', err)
        self.assertEqual(self.count(), 0)

    # 10 --------------------------------------------------------------
    def test_10_evidence_recorded_after_deadline_is_not_counted(self):
        today = ledger.today_tokyo()
        yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
        crit = self.criteria(deadline=yesterday)
        # collected_at を期限内の日付にしても、台帳の記録時刻で判断する
        ledger.add_evidence(self.conn, self.hyp, 'interview', '架空面談', 2, '架空', 'hiro', collected_at='2020-01-01T00:00:00Z')
        self.assertEqual(self.count(), 1)  # 記録はできる
        verdict = ledger.decide(self.conn, self.hyp)[0][2]
        self.assertEqual(verdict.outcome, 'kill')
        self.assertIn('期限後に記録された1件は数えない', verdict.rule_applied)
        self.assertEqual(json.loads(ledger.latest_decision(self.conn, crit)['evidence_ids']), [])
        # 期限日当日の記録は数える
        hyp = ledger.add_hypothesis(self.conn, self.goal, '架空の別の仮説')
        self.criteria(hyp, deadline=today)
        self.ev(hyp)
        self.assertEqual(ledger.decide(self.conn, hyp)[0][2].outcome, 'continue')

    def test_10b_deadline_boundary_is_tokyo_end_of_day(self):
        within = judges.recorded_within_deadline
        self.assertTrue(within({'recorded_at': '2026-12-31T14:59:59Z'}, '2026-12-31'))  # 23:59:59 JST
        self.assertFalse(within({'recorded_at': '2026-12-31T15:00:00Z'}, '2026-12-31'))  # 翌日 0:00 JST
        self.assertTrue(within({'recorded_at': '2030-01-01T00:00:00Z'}, None))

    def test_10c_judge_filters_by_recorded_at_with_given_rows(self):
        judge = judges.JUDGES['evidence_level']
        crit = {'pass_rule': {'min_level': 2, 'min_count': 1}, 'kill_rule': {'on_deadline_without_pass': True},
                'deadline': '2026-12-31'}
        row = {'id': 1, 'strength': 2, 'source_ref': '架空', 'recorded_at': '2026-12-31T15:00:00Z'}
        self.assertIsNone(judge.evaluate(crit, [row], '2026-12-31'))
        self.assertEqual(judge.evaluate(crit, [row], '2027-01-01').outcome, 'kill')
        ok = dict(row, recorded_at='2026-12-31T14:59:59Z')
        self.assertEqual(judge.evaluate(crit, [ok], '2027-01-01').outcome, 'continue')  # 期限内の記録で合格

    # 11 --------------------------------------------------------------
    def test_11_kill_rule_default(self):
        crit = ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', '{"min_level":2,"min_count":1}', deadline=FUTURE)
        row = self.conn.execute('SELECT kill_rule FROM criteria WHERE id=?', (crit,)).fetchone()
        self.assertEqual(json.loads(row[0]), {'on_deadline_without_pass': True})
        r = self.run_cli('crit', 'draft', '--hyp', str(self.hyp), '--kind', 'evidence_level',
                         '--pass', '{"min_level":2,"min_count":1}', '--deadline', FUTURE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('kill_rule の指定がないので', r.stdout)
        self.assertIn('on_deadline_without_pass', r.stdout)
        r = self.run_cli('crit', 'draft', '--hyp', str(self.hyp), '--kind', 'evidence_level',
                         '--pass', '{"min_level":2,"min_count":1}', '--kill', KILL, '--deadline', FUTURE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('kill_rule の指定がないので', r.stdout)

    def test_11b_kill_rule_is_required(self):
        passing = '{"min_level":2,"min_count":1}'
        for kill in ('{}', '{"on_deadline_without_pass":false}'):
            with self.assertRaises(ledger.LedgerError) as cm:
                ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', passing, kill, FUTURE)
            self.assertIn('kill_rule は必須', str(cm.exception))
        with self.assertRaises(ledger.LedgerError) as cm:  # 既定の中止ルールには期限が要る
            ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', passing)
        self.assertIn('--deadline が必要', str(cm.exception))
        crit = ledger.draft_criteria(self.conn, self.hyp, 'human', '{"prompt":"架空"}')  # human は期限なしのまま
        row = self.conn.execute('SELECT kill_rule, deadline FROM criteria WHERE id=?', (crit,)).fetchone()
        self.assertEqual(tuple(row), ('{}', None))

    # 6章 ---------------------------------------------------------------
    def test_11c_draft_message_includes_db(self):
        r = self.run_cli('crit', 'draft', '--hyp', str(self.hyp), '--kind', 'human', '--pass', '{"prompt":"架空"}')
        self.assertIn(f'python3 ledger.py --db {self.db} crit approve 1', r.stdout)

    def test_11d_board_times_are_tokyo(self):
        self.assertEqual(ledger.to_jst('2026-12-31T15:30:00Z'), '2027-01-01 00:30 JST')
        crit = self.criteria()
        self.ev()
        ledger.decide(self.conn, self.hyp)
        stored = ledger.latest_decision(self.conn, crit)['decided_at']
        self.assertTrue(stored.endswith('Z'))  # 保存はUTCのまま
        text = ledger.board(self.conn)
        self.assertIn(f'continue（rule, {ledger.to_jst(stored)}）', text)
        self.assertNotIn(stored, text)
        self.assertIn('- 条件の置き換え（期限延長）: 0 回', text)

    def test_11e_previous_schema_is_refused(self):
        with self.conn:
            self.conn.execute('PRAGMA user_version = 4')
        r = self.run_cli('board')
        self.assertEqual(r.returncode, 2)
        self.assertIn('古い形式', r.stderr)
        self.assertEqual(ledger.SCHEMA_VERSION, 5)
        with self.conn:
            self.conn.execute('PRAGMA user_version = 5')
        self.assertEqual(self.run_cli('board').returncode, 0)


class DailyTests(Base):
    def run_daily(self):
        sent = []
        log = Path(self.tmp) / 'logs' / 'daily.log'
        ok = daily_decide.run(self.conn, lambda: sent.append, log)
        return ok, sent

    # 12 --------------------------------------------------------------
    def test_12_only_changed_hypotheses_are_notified(self):
        self.criteria()
        quiet = ledger.add_hypothesis(self.conn, self.goal, '架空：証拠のない仮説')
        self.criteria(quiet)
        doomed = ledger.add_hypothesis(self.conn, self.goal, '架空：期限切れの仮説')
        self.criteria(doomed, min_count=9, deadline=PAST)
        no_criteria = ledger.add_hypothesis(self.conn, self.goal, '架空：条件のない仮説')
        self.ev()
        ok, sent = self.run_daily()
        self.assertTrue(ok)
        self.assertEqual(len(sent), 2)
        self.assertIn(f'仮説 #{self.hyp}: open → continued', sent[0])
        self.assertIn(f'仮説 #{doomed}: open → killed', sent[1])
        self.assertFalse(any(f'#{quiet}:' in s or f'#{no_criteria}:' in s for s in sent))
        # 変化がなければ通知も記録もしない
        before = self.count('decisions')
        self.assertEqual(self.run_daily(), (True, []))
        self.assertEqual(self.count('decisions'), before)
        # 取り消しで未達になれば通知する
        ledger.retract_evidence(self.conn, 1, RETRACT_REASON, 'tty')
        _, sent = self.run_daily()
        self.assertEqual(len(sent), 1)
        self.assertIn(f'仮説 #{self.hyp}: continued → open', sent[0])
        self.assertIn('unmet', sent[0])

    def test_12b_human_is_not_asked(self):
        human = self.human()
        crit = self.criteria()
        self.ev()
        with mock.patch.object(ledger, 'ask_on_tty', side_effect=AssertionError):
            _, sent = self.run_daily()
        self.assertIsNone(ledger.latest_decision(self.conn, human))
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'continue')
        self.assertEqual(len(sent), 1)
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'open')

    def test_12c_send_failure_keeps_decision(self):
        crit = self.criteria()
        self.ev()
        log = Path(self.tmp) / 'logs' / 'daily.log'
        def boom(text):
            raise OSError('架空の通信エラー')
        self.assertFalse(daily_decide.run(self.conn, lambda: boom, log))
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'continue')
        self.assertNotIn('架空の通信エラー', log.read_text(encoding='utf-8'))

    def test_12d_keychain_failure_keeps_decision(self):
        crit = self.criteria()
        self.ev()
        log = Path(self.tmp) / 'logs' / 'daily.log'
        def no_token():
            raise discord_config.ConfigError('架空')
        self.assertFalse(daily_decide.run(self.conn, no_token, log))
        self.assertEqual(ledger.latest_decision(self.conn, crit)['outcome'], 'continue')

    def test_12e_token_is_not_read_without_changes(self):
        self.criteria()
        log = Path(self.tmp) / 'logs' / 'daily.log'
        make_sender = mock.Mock()
        self.assertTrue(daily_decide.run(self.conn, make_sender, log))
        make_sender.assert_not_called()

    def test_12f_one_failure_does_not_stop_others(self):
        self.criteria()
        other = ledger.add_hypothesis(self.conn, self.goal, '架空の別の仮説')
        self.criteria(other)
        self.ev(other)
        real = ledger.decide
        def decide(conn, hyp, **kwargs):
            if hyp == self.hyp:
                raise ledger.LedgerError('架空の改ざん検知')
            return real(conn, hyp, **kwargs)
        with mock.patch.object(ledger, 'decide', decide):
            ok, sent = self.run_daily()
        self.assertFalse(ok)  # 終了コードで気づけるようにする
        self.assertEqual(len(sent), 1)
        self.assertIn(f'仮説 #{other}', sent[0])

    def test_12g_decide_records_repeats_unless_skipped(self):
        self.criteria()
        self.ev()
        ledger.decide(self.conn, self.hyp)
        ledger.decide(self.conn, self.hyp)  # 手動の decide は従来どおり追記する
        self.assertEqual(self.count('decisions'), 2)
        self.assertIsNone(ledger.decide(self.conn, self.hyp, skip_unchanged=True)[0][2])
        self.assertEqual(self.count('decisions'), 2)

    def test_12h_plist(self):
        with (ROOT / 'launchd' / 'com.taneki.ledger.daily.plist').open('rb') as f:
            plist = plistlib.load(f)
        self.assertEqual(plist['Label'], 'com.taneki.ledger.daily')
        self.assertEqual(plist['StartCalendarInterval'], {'Hour': 7, 'Minute': 0})
        self.assertTrue(plist['ProgramArguments'][1].endswith('mini-agent-ledger/daily_decide.py'))
        self.assertTrue(plist['ProgramArguments'][0].endswith('mini-agent-ledger/.venv/bin/python3'))


class ConfigTests(Base):
    def write(self, data):
        path = Path(self.tmp) / 'config.local.json'
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
        return path

    def test_config_missing_values_refused(self):
        good = {'hiro_user_id': HIRO, 'guild_id': GUILD, 'channel_id': CHANNEL, 'db_path': self.db}
        self.assertEqual(discord_config.load_config(self.write(good))['hiro_user_id'], HIRO)
        for key in good:
            with self.subTest(missing=key), self.assertRaises(discord_config.ConfigError):
                discord_config.load_config(self.write({k: v for k, v in good.items() if k != key}))
        for bad in ({**good, 'guild_id': '2002'}, {**good, 'channel_id': 0}, {**good, 'hiro_user_id': True},
                    {**good, 'db_path': ''}, {**good, 'db_path': os.path.join(self.tmp, 'none.sqlite')}):
            with self.subTest(bad=bad), self.assertRaises(discord_config.ConfigError):
                discord_config.load_config(self.write(bad))
        for text in ('{壊れた', '[1]'):
            with self.assertRaises(discord_config.ConfigError):
                discord_config.load_config(self.write(text))
        with self.assertRaises(discord_config.ConfigError):
            discord_config.load_config(Path(self.tmp) / 'none.json')

    def test_main_refuses_without_config_and_reads_no_token(self):
        for module in (discord_bot, daily_decide):
            with mock.patch.object(module, 'load_config', side_effect=discord_config.ConfigError('架空')), \
                    mock.patch.object(module, 'read_token') as token, mock.patch('sys.stderr', io.StringIO()):
                self.assertEqual(module.main(), 2)
            token.assert_not_called()

    def test_read_token_calls_keychain_and_hides_output(self):
        done = types.SimpleNamespace(returncode=0, stdout=TOKEN + '\n')
        with mock.patch('subprocess.run', return_value=done) as run:
            self.assertEqual(discord_config.read_token(), TOKEN)
        self.assertEqual(run.call_args.args[0], ['security', 'find-generic-password', '-s', 'taneki-ledger-discord', '-w'])
        self.assertNotIn('shell', run.call_args.kwargs)
        for failed in (types.SimpleNamespace(returncode=44, stdout=TOKEN), types.SimpleNamespace(returncode=0, stdout='\n')):
            with mock.patch('subprocess.run', return_value=failed), self.assertRaises(discord_config.ConfigError) as cm:
                discord_config.read_token()
            self.assertNotIn(TOKEN, str(cm.exception))

    def test_requirements_are_pinned_with_hashes(self):
        lines = [l for l in (ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines() if l and not l.startswith('#')]
        self.assertEqual(len(lines), 11)
        for line in lines:
            self.assertRegex(line, r'^[\w.-]+==[\w.]+ --hash=sha256:[0-9a-f]{64}$')
        self.assertTrue(any(l.startswith('discord.py==2.7.1 ') for l in lines))

    def test_no_token_in_source_or_config_template(self):
        for name in ('discord_bot.py', 'discord_config.py', 'daily_decide.py', 'README.md', 'REPORT.md'):
            self.assertIsNone(TOKEN_SHAPE.search((ROOT / name).read_text(encoding='utf-8')), name)

    def test_readme_can_be_pasted_into_zsh(self):
        text = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn("alias L='python3 ledger.py --db demo.sqlite'", text)
        self.assertIn('rm -f demo.sqlite', text)
        self.assertNotIn('$L', text)
        blocks = re.findall(r'```(?:bash|zsh)\n(.*?)```', text, re.DOTALL)
        self.assertGreater(len(blocks), 3)
        prompting = re.compile(r'^L (crit approve|ev$|ev import|ev retract|decide)')
        for block in blocks:
            lines = block.strip().splitlines()
            for i, line in enumerate(lines):
                self.assertFalse(line.lstrip().startswith('#'), line)
                # 入力を待つコマンドの後ろに行があると、貼り付けた次の行を答えとして読んでしまう
                if prompting.match(line):
                    self.assertEqual(i, len(lines) - 1, line)


if __name__ == '__main__':
    unittest.main()
