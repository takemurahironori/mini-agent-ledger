"""受信箱の取り込み（inbox ingest）のテスト。一時DBと一時ディレクトリだけを使う（架空データのみ）。

/Users/Shared と本物の台帳には触れない。受信箱は毎回 --dir か引数で一時ディレクトリを渡す。
"""
import fcntl
import io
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
import ledger  # noqa: E402

TMP = ROOT / '.tmp'
FUTURE = '2099-12-31'
PAST = '2020-01-01'
DAY = '2026-11-15'


def line(id='c-1', hyp=1, type='public_web', ref='https://example.com/a', summary='架空の要約', extra=''):
    return f'- id: {id} | hyp: {hyp} | type: {type}{extra} | ref: {ref} | summary: {summary}'


class InboxBase(unittest.TestCase):
    def setUp(self):
        TMP.mkdir(exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=TMP))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ledger_dir = self.tmp / 'ledger'
        self.inbox = self.tmp / 'inbox'
        self.ledger_dir.mkdir()
        self.inbox.mkdir()
        self.db = self.ledger_dir / 'test.sqlite'
        self.conn = ledger.connect(self.db)
        self.addCleanup(self.conn.close)
        goal = ledger.add_goal(self.conn, '架空の目標')
        self.hyp = ledger.add_hypothesis(self.conn, goal, '架空の仮説')

    def put(self, name, *lines, raw=None):
        path = self.inbox / name
        path.write_bytes(raw if raw is not None else ('\n'.join(lines) + '\n').encode('utf-8'))
        return path

    def ingest(self):
        return ledger.inbox_ingest(self.conn, self.inbox, self.ledger_dir, today=DAY)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
            code = ledger.main(['--db', str(self.db), *argv])
        return code, out.getvalue(), err.getvalue()

    def count(self, table='evidence', where='1'):
        return self.conn.execute(f'SELECT count(*) FROM {table} WHERE {where}').fetchone()[0]

    def events(self):
        return [dict(r) for r in self.conn.execute('SELECT * FROM inbox_events ORDER BY id')]

    def reasons(self):
        return [e['reason'] for e in self.events() if e['status'] == 'rejected']

    def raw(self, sql, args=()):
        with self.conn:
            return self.conn.execute(sql, args)

    def archived(self):
        root = self.ledger_dir / 'inbox-archive' / DAY
        return sorted(p.name for p in root.iterdir()) if root.exists() else []


class AcceptTests(InboxBase):
    def test_01_line_becomes_level1_agent_evidence(self):
        self.put('a.md', line(id='c-1', hyp=self.hyp),
                 line(id='c-2', hyp=self.hyp, ref='https://example.com/b', extra=' | strength: 5'))
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': 2, 'rejected': 0, 'duplicate': 0})
        rows = self.conn.execute('SELECT * FROM evidence ORDER BY id').fetchall()
        self.assertEqual([(r['strength'], r['recorded_by'], r['channel']) for r in rows], [(1, 'agent', 'ingest')] * 2)
        self.assertEqual([e['evidence_id'] for e in self.events()], [r['id'] for r in rows])
        self.assertEqual([e['source_id'] for e in self.events()], ['c-1', 'c-2'])
        self.assertFalse((self.inbox / 'a.md').exists())
        self.assertEqual(self.archived(), ['a.md'])

    def test_01b_cli_shows_counts_and_reads_dir(self):
        self.put('a.md', line(hyp=self.hyp), line(id='bad id', hyp=self.hyp))
        code, out, _ = self.main('inbox', 'ingest', '--dir', str(self.inbox))
        self.assertEqual(code, 2)
        self.assertIn('accepted 1 / rejected 1 / duplicate 0', out)
        self.assertIn('拒否: a.md: 2行目: id は', out)
        self.assertNotIn('架空の要約', out)  # 要約は表示しない
        code, out, _ = self.main('inbox', 'ls')
        self.assertEqual(code, 0)
        self.assertIn('accepted 1 / rejected 1 / duplicate 0', out)
        self.assertIn('a.md: 2行目: id は', out)

    def test_01c_inbox_dir_from_config(self):
        config = self.tmp / 'config.json'
        self.assertEqual(ledger.inbox_dir_from_config(config), '/Users/Shared/ledger-inbox')  # ファイルがない
        config.write_text(json.dumps({'db_path': 'x'}))
        self.assertEqual(ledger.inbox_dir_from_config(config), '/Users/Shared/ledger-inbox')
        config.write_text(json.dumps({'inbox_dir': str(self.inbox)}))
        self.assertEqual(ledger.inbox_dir_from_config(config), str(self.inbox))
        config.write_text(json.dumps({'inbox_dir': 'relative/path'}))
        with self.assertRaises(ledger.LedgerError):
            ledger.inbox_dir_from_config(config)

    def test_01d_only_md_directly_under_inbox(self):
        (self.inbox / 'sub').mkdir()
        (self.inbox / 'sub' / 'x.md').write_text(line(hyp=self.hyp) + '\n')
        (self.inbox / 'dir.md').mkdir()
        self.put('note.txt', line(hyp=self.hyp))
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': 0, 'rejected': 0, 'duplicate': 0})
        self.assertTrue((self.inbox / 'sub' / 'x.md').exists())
        self.assertTrue((self.inbox / 'note.txt').exists())
        self.assertEqual(self.count(), 0)

    def test_01e_inbox_that_is_a_symlink_is_refused(self):
        link = self.tmp / 'link-inbox'
        link.symlink_to(self.inbox)
        self.put('a.md', line(hyp=self.hyp))
        with self.assertRaises(ledger.LedgerError):
            ledger.inbox_ingest(self.conn, link, self.ledger_dir, today=DAY)
        self.assertTrue((self.inbox / 'a.md').exists())


class DuplicateTests(InboxBase):
    def test_02_same_id_same_content_same_file(self):
        self.put('a.md', line(id='c-1', hyp=self.hyp))
        self.ingest()
        self.put('b.md', line(id='c-1', hyp=self.hyp, ref='https://example.com/other'))  # 同じ id の再送
        self.put('c.md', line(id='c-2', hyp=self.hyp))  # 同じ内容の別 id
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': 0, 'rejected': 0, 'duplicate': 2})
        self.put('a.md', line(id='c-1', hyp=self.hyp))  # 同じファイルの2回目
        run = self.ingest()
        self.assertEqual(run.counts['duplicate'], 1)
        self.assertEqual(self.count(), 1)
        self.assertEqual([e['status'] for e in self.events()], ['accepted', 'duplicate', 'duplicate', 'duplicate'])
        self.assertIn('同じ id', self.events()[1]['reason'])
        self.assertIn('同じ内容', self.events()[2]['reason'])

    def test_02b_duplicates_inside_one_file(self):
        self.put('a.md', line(id='c-1', hyp=self.hyp), line(id='c-1', hyp=self.hyp))
        self.assertEqual(self.ingest().counts, {'accepted': 1, 'rejected': 0, 'duplicate': 1})

    def test_03_crash_right_after_evidence_is_rolled_back(self):
        self.put('a.md', *[line(id=f'c-{n}', hyp=self.hyp, ref=f'https://example.com/{n}') for n in range(3)])
        original, calls = ledger.insert_inbox_event, []

        def crash_on_second_accept(conn, source_id, *args):
            if args[2] == 'accepted':
                calls.append(source_id)
                if len(calls) == 2:
                    raise RuntimeError('架空の停止')
            return original(conn, source_id, *args)

        with mock.patch.object(ledger, 'insert_inbox_event', crash_on_second_accept):
            with self.assertRaises(RuntimeError):
                self.ingest()
        self.assertEqual(self.count(), 1)  # 2件目の証拠は記録の失敗と一緒に取り消された
        self.assertTrue((self.inbox / 'a.md').exists())
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': 2, 'rejected': 0, 'duplicate': 1})
        refs = sorted(r[0] for r in self.conn.execute('SELECT source_ref FROM evidence'))
        self.assertEqual(refs, [f'https://example.com/{n}' for n in range(3)])
        self.assertEqual(self.count('inbox_events', "status='accepted'"), 3)

    def test_03b_crash_after_commit_before_archive(self):
        self.put('a.md', line(id='c-1', hyp=self.hyp))
        with mock.patch.object(ledger, 'archive_copy', side_effect=OSError('架空')):
            run = self.ingest()
        self.assertEqual(len(run.undeleted), 1)
        self.assertTrue((self.inbox / 'a.md').exists())  # 保存できなければ消さない
        self.assertEqual(self.ingest().counts['duplicate'], 1)
        self.assertEqual(self.count(), 1)


class RejectTests(InboxBase):
    def assert_file_rejected(self, name, reason):
        run = self.ingest()
        self.assertEqual(run.counts['accepted'], 0, run.rejections)
        self.assertIn(reason, ' '.join(r for n, r in run.rejections if n == name))
        self.assertEqual(self.count(), 0)

    def test_04_symlink(self):
        target = self.tmp / 'secret.md'
        target.write_text(line(hyp=self.hyp) + '\n')
        (self.inbox / 'a.md').symlink_to(target)
        self.assert_file_rejected('a.md', 'シンボリックリンク')
        self.assertTrue(target.exists())  # リンク先は消さない
        self.assertFalse(os.path.lexists(self.inbox / 'a.md'))
        self.assertEqual(self.archived(), [])

    def test_04b_fifo(self):
        os.mkfifo(self.inbox / 'a.md')
        self.assert_file_rejected('a.md', '通常のファイルではありません')

    def test_04c_hardlink(self):
        target = self.tmp / 'secret.md'
        target.write_text(line(hyp=self.hyp) + '\n')
        os.link(target, self.inbox / 'a.md')
        self.assert_file_rejected('a.md', 'ハードリンク')
        self.assertTrue(target.exists())
        self.assertEqual(self.archived(), [])

    def test_04d_size(self):
        body = (line(hyp=self.hyp) + '\n').encode('utf-8')
        self.put('a.md', raw=body + b' ' * (ledger.INBOX_MAX_BYTES + 1 - len(body)))
        self.assert_file_rejected('a.md', 'KBを超えています')
        self.put('b.md', raw=body + b' ' * (ledger.INBOX_MAX_BYTES - len(body)))  # ちょうど上限は通る
        self.assertEqual(self.ingest().counts['accepted'], 1)

    def test_04d2_file_growing_after_open(self):
        body = (line(hyp=self.hyp) + '\n').encode('utf-8')
        self.put('a.md', raw=body + b' ' * ledger.INBOX_MAX_BYTES)
        real = os.fstat

        def small_fstat(fd):  # 開いた時点では小さく見えた、という状況を作る
            info = real(fd)
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid, info.st_gid,
                                   10, int(info.st_atime), int(info.st_mtime), int(info.st_ctime)))

        with mock.patch.object(ledger.os, 'fstat', small_fstat):
            self.assert_file_rejected('a.md', 'KBを超えています')

    def test_04e_lines(self):
        self.put('a.md', *[line(id=f'c-{n}', hyp=self.hyp, ref=f'https://example.com/{n}')
                           for n in range(ledger.INBOX_MAX_LINES + 2)])
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': ledger.INBOX_MAX_LINES, 'rejected': 1, 'duplicate': 0})
        self.assertIn('101行目以降の2行は上限', run.rejections[0][1])

    def test_04f_not_utf8(self):
        self.put('a.md', raw=line(hyp=self.hyp).encode('utf-8') + b'\xff\xfe\n')
        self.assert_file_rejected('a.md', 'UTF-8')
        self.assertEqual(self.archived(), ['a.md'])

    def test_04g_bad_lines_are_rejected_and_others_continue(self):
        cases = {
            '未知の項目 note': line(id='u', hyp=self.hyp, extra=' | note: x'),
            'https://': line(id='h', hyp=self.hyp, ref='http://example.com/a'),
            '仮説 #999 がありません': line(id='m', hyp=999),
            'id は': line(id='bad.id', hyp=self.hyp),
            'id は ': line(id='x' * 65, hyp=self.hyp),
            '書式が違います': '* hyp: 1',
            '未知の種類': line(id='t', hyp=self.hyp, type='rumor'),
            '項目が足りません': f'- id: q | hyp: {self.hyp} | type: public_web | ref: https://example.com/q',
            '500文字以内': line(id='s', hyp=self.hyp, summary='あ' * 501),
            'ref は ': line(id='j', hyp=self.hyp, ref='javascript:alert(1)'),
            'ref は  ': line(id='sp', hyp=self.hyp, ref='https://example.com/a b'),
            'ref は   ': line(id='rc', hyp=self.hyp, ref='https://example.com/\x1b[2J'),
        }
        self.put('a.md', *cases.values(), line(id='ok', hyp=self.hyp))
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': 1, 'rejected': len(cases), 'duplicate': 0})
        reasons = self.reasons()
        for expected, reason in zip(cases, reasons):
            self.assertIn(expected.strip(), reason)
        self.assertEqual(self.conn.execute('SELECT recorded_by FROM evidence').fetchall()[0][0], 'agent')

    def test_04h_hypothesis_not_accepting(self):
        crit = ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', '{"min_level":2,"min_count":1}', None, PAST)
        ledger.approve_criteria(self.conn, crit, lambda: 'y\n', lambda _: None)
        ledger.decide(self.conn, self.hyp)
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'killed')
        self.put('a.md', line(hyp=self.hyp))
        run = self.ingest()
        self.assertEqual(run.counts['rejected'], 1)
        self.assertIn('killed なので受け付けません', run.rejections[0][1])

    def test_04i_files_over_the_limit_wait_for_next_run(self):
        for n in range(ledger.INBOX_MAX_FILES + 1):
            self.put(f'f{n:03}.md', line(id=f'c-{n}', hyp=self.hyp, ref=f'https://example.com/{n}'))
        run = self.ingest()
        self.assertEqual(run.counts, {'accepted': ledger.INBOX_MAX_FILES, 'rejected': 1, 'duplicate': 0})
        self.assertTrue((self.inbox / f'f{ledger.INBOX_MAX_FILES:03}.md').exists())
        self.assertEqual(self.ingest().counts['accepted'], 1)

    def test_04j_replaced_after_check_is_not_deleted(self):
        self.put('a.md', line(hyp=self.hyp))
        original = ledger.archive_copy

        def swap(archive_dir, shown, data):
            os.unlink(self.inbox / 'a.md')
            self.put('a.md', line(id='c-later', hyp=self.hyp, ref='https://example.com/later'))
            return original(archive_dir, shown, data)

        with mock.patch.object(ledger, 'archive_copy', swap):
            run = self.ingest()
        self.assertEqual(len(run.undeleted), 1)
        self.assertTrue((self.inbox / 'a.md').exists())  # 検査していない新しいファイルは消さない
        self.assertEqual(self.ingest().counts['accepted'], 1)


class LockTests(InboxBase):
    def test_05_second_ingest_does_nothing_while_locked(self):
        self.put('a.md', line(hyp=self.hyp))
        fd = os.open(self.ledger_dir / 'inbox.lock', os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(ledger.InboxBusy):
            self.ingest()
        code, out, _ = self.main('inbox', 'ingest', '--dir', str(self.inbox))
        self.assertEqual(code, 0)
        self.assertIn('別の取り込みが実行中', out)
        self.assertEqual((self.count(), self.count('inbox_events')), (0, 0))
        self.assertTrue((self.inbox / 'a.md').exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.ingest().counts['accepted'], 1)


class AppendOnlyTests(InboxBase):
    def setUp(self):
        super().setUp()
        self.put('a.md', line(id='c-1', hyp=self.hyp), line(id='bad.id', hyp=self.hyp))
        self.ingest()
        self.before = self.events()

    def test_06_update_delete_replace_are_denied(self):
        for sql in ("UPDATE inbox_events SET status='rejected', reason='x'",
                    "UPDATE inbox_events SET file_name='x' WHERE id=2",
                    'DELETE FROM inbox_events',
                    'DELETE FROM inbox_events WHERE id=2',
                    "INSERT OR REPLACE INTO inbox_events(id, file_name, status, reason) VALUES(1, 'x', 'rejected', 'x')",
                    "REPLACE INTO inbox_events(file_name, source_id, content_hash, status, evidence_id) "
                    "SELECT 'x', 'c-1', 'h', 'accepted', evidence_id FROM inbox_events WHERE id=1",
                    "INSERT OR REPLACE INTO inbox_events(file_name, source_id, content_hash, status, evidence_id) "
                    "SELECT 'x', 'c-1', 'other', 'accepted', ?"):
            with self.subTest(sql=sql):
                eid = ledger.add_evidence(self.conn, self.hyp, 'public_web', 'https://example.com/z', 1, '架空', 'agent')
                args = (eid,) if '?' in sql else ()
                with self.assertRaises(sqlite3.DatabaseError):
                    self.raw(sql, args)
                self.assertEqual(self.events(), self.before)

    def test_06b_db_requires_level1_agent_evidence_and_unique_accepted(self):
        hiro = ledger.add_evidence(self.conn, self.hyp, 'interview', '架空面談', 1, '架空', 'hiro')
        agent = ledger.add_evidence(self.conn, self.hyp, 'public_web', 'https://example.com/y', 1, '架空', 'agent')
        insert = 'INSERT INTO inbox_events(file_name, source_id, content_hash, status, evidence_id) VALUES(?,?,?,?,?)'
        for args in (('x', 'n-1', 'h1', 'accepted', hiro),       # 人間の証拠
                     ('x', 'c-1', 'h2', 'accepted', agent),      # 同じ source_id
                     ('x', 'n-2', self.before[0]['content_hash'], 'accepted', agent),  # 同じ内容
                     ('x', 'n-3', 'h3', 'accepted', self.before[0]['evidence_id']),    # 同じ証拠
                     ('x', 'a b', 'h4', 'accepted', agent),      # 不正な id
                     ('x', 'n-4', 'h5', 'rejected', None)):      # 理由のない拒否
            with self.subTest(args=args), self.assertRaises(sqlite3.IntegrityError):
                self.raw(insert, args)
        with self.assertRaises(sqlite3.IntegrityError):
            self.raw("INSERT INTO inbox_events(file_name, status, reason, received_at) VALUES('x','rejected','x','2020-01-01T00:00:00Z')")
        self.raw(insert, ('x', 'n-5', 'h6', 'accepted', agent))  # 正しい行は入る
        self.raw("INSERT INTO inbox_events(file_name, source_id, content_hash, status, reason) VALUES('x','c-1','h2','duplicate','再送')")
        with self.assertRaises(sqlite3.IntegrityError):  # AI の証拠は段階1まで（既存の制約）
            ledger.insert_evidence(self.conn, self.hyp, 'public_web', 'https://example.com/w', 2, '架空', 'agent', None, 'ingest')


class NoDecisionTests(InboxBase):
    def test_07_ingest_never_decides_or_approves(self):
        crit = ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', '{"min_level":2,"min_count":1}', None, FUTURE)
        ledger.approve_criteria(self.conn, crit, lambda: 'y\n', lambda _: None)
        draft = ledger.draft_criteria(self.conn, self.hyp, 'evidence_level', '{"min_level":1,"min_count":1}', None, FUTURE)
        self.put('a.md', *[line(id=f'c-{n}', hyp=self.hyp, ref=f'https://site{n}.example.com/', extra=' | strength: 5')
                           for n in range(5)])
        forbidden = AssertionError('取り込みから呼んではいけない')
        with mock.patch.object(ledger, 'decide', side_effect=forbidden), \
                mock.patch.object(ledger, 'approve_criteria', side_effect=forbidden), \
                mock.patch.object(ledger, 'check_supersede', side_effect=forbidden), \
                mock.patch.object(ledger, 'retract_evidence', side_effect=forbidden), \
                mock.patch.dict(ledger.JUDGES, {k: None for k in ledger.JUDGES}):
            code, _, _ = self.main('inbox', 'ingest', '--dir', str(self.inbox))
        self.assertEqual(code, 0)
        self.assertEqual(self.count(where="recorded_by='agent' AND strength=1"), 5)
        self.assertEqual((self.count('decisions'), self.count('criteria_supersessions')), (0, 0))
        self.assertIsNone(self.conn.execute('SELECT approved_at FROM criteria WHERE id=?', (draft,)).fetchone()[0])
        results = ledger.decide(self.conn, self.hyp)
        self.assertEqual([(c, v) for c, _, v, _ in results], [(crit, None)])  # 段階2以上の条件は合格しない
        self.assertEqual(ledger.hypothesis_status(self.conn, self.hyp), 'open')


class SanitizeTests(InboxBase):
    def test_08_control_chars_in_summary_and_file_name(self):
        name = 'ev\x1b[31mil‮.md'
        self.put(name, line(hyp=self.hyp, summary='前\x1b[2J\x07中‮ 後\x85'),
                 line(id='bad', hyp=self.hyp, extra=' | x\x1b: y'))
        code, out, err = self.main('inbox', 'ingest', '--dir', str(self.inbox))
        summary = self.conn.execute('SELECT summary FROM evidence').fetchone()[0]
        self.assertEqual(summary, '前[2J中後')
        stored = {e['file_name'] for e in self.events()}
        self.assertEqual(stored, {'ev?[31mil?.md'})
        _, ls, _ = self.main('inbox', 'ls')
        for text in (out, err, ls):
            self.assertFalse(any(ord(ch) < 32 and ch != '\n' for ch in text), repr(text))
            self.assertNotIn('‮', text)
        self.assertIn('ev?[31mil?.md', out)
        self.assertEqual(self.archived(), ['ev__31mil_.md'])

    def test_08c_ls_sanitizes_rows_written_directly(self):
        self.raw("INSERT INTO inbox_events(file_name, status, reason) VALUES('a\x1b[2J.md', 'rejected', '理由\x07‮')")
        _, out, _ = self.main('inbox', 'ls')
        self.assertIn('a?[2J.md: 理由??', out)
        self.assertNotIn('\x1b', out)

    def test_08b_summary_only_control_chars_is_rejected(self):
        self.put('a.md', line(hyp=self.hyp, summary='\x1b\x07'))
        run = self.ingest()
        self.assertEqual(run.counts['rejected'], 1)
        self.assertIn('summary が空', run.rejections[0][1])


if __name__ == '__main__':
    unittest.main()
