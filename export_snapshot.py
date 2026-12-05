#!/usr/bin/env python3
"""台帳の読み取り専用の写し（JSON）を書き出す。Hiro のユーザーで実行し、agent 側の判定役が読む。

- DB は sqlite の URI（mode=ro）で開く。ledger.connect() はスキーマを流し込む（書き込む）ので使わない。
- 写しに入れないもの：Discord のトークン・チャンネル ID・ユーザー ID・interaction id（出典の 'discord:<id>'）、
  受信箱の記録（inbox_events）。設定ファイル（config.local.json）とキーチェーンは読まない。
- 書き出し先と同じフォルダーに一時ファイルを書き、書き終えてから os.replace で置き換える。権限は 644。
- 失敗したときは前の写しを残し、0 以外で終わる。ログに例外の本文は書かない。
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path

import ledger
from discord_config import LOG_DIR, append_log
from judges import underlying_ref

LOG_PATH = LOG_DIR / 'export.log'
DEFAULT_OUT = '/Users/Shared/ledger-export/snapshot.json'
SNAPSHOT_FORMAT = 1
REQUIRED_TABLES = {'goals', 'hypotheses', 'criteria', 'evidence', 'decisions',
                   'criteria_supersessions', 'evidence_retractions'}
DISCORD_ONLY_REF = re.compile(r'discord:[0-9]+')


class ExportError(Exception):
    """写しを作れない。理由は利用者向けの短い文で、DB の中身や例外の本文を含めない。"""


def open_readonly(db_path):
    """読み取り専用で開く。ファイルがない・形式が違うときは ExportError。"""
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        tables = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = conn.execute('PRAGMA user_version').fetchone()[0]
    except sqlite3.Error:
        raise ExportError('DB を開けません')
    if not REQUIRED_TABLES <= tables or version != ledger.SCHEMA_VERSION:
        conn.close()
        raise ExportError('DB の形式が違います')
    return conn


def public_ref(source_ref):
    """出典から Discord の interaction id を除く。出典なしの Discord の記録は None。"""
    if DISCORD_ONLY_REF.fullmatch(source_ref):
        return None
    return underlying_ref(source_ref)


def rule(text):
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return text  # 壊れていても写しは作る（判定役が気付けるよう原文のまま）


def collect(conn):
    """DB の中身を辞書にまとめる。1つの読み取りトランザクションの中で読む。"""
    goals = [{'id': r['id'], 'statement': r['statement'], 'constraints': r['constraints'],
              'created_at': r['created_at']}
             for r in conn.execute('SELECT * FROM goals ORDER BY id')]
    hypotheses = [{'id': r['id'], 'goal_id': r['goal_id'], 'statement': r['statement'],
                   'reopens_id': r['reopens_id'], 'created_at': r['created_at'],
                   'status': ledger.hypothesis_status(conn, r['id'])}
                  for r in conn.execute('SELECT * FROM hypotheses ORDER BY id')]
    superseded = {r['old_criteria_id']: r for r in conn.execute('SELECT * FROM criteria_supersessions')}
    criteria, verdicts = [], []
    for r in conn.execute('SELECT * FROM criteria ORDER BY id').fetchall():
        moved = superseded.get(r['id'])
        criteria.append({
            'id': r['id'], 'hypothesis_id': r['hypothesis_id'], 'kind': r['kind'],
            'pass_rule': rule(r['pass_rule']), 'kill_rule': rule(r['kill_rule']),
            'deadline': r['deadline'], 'budget_note': r['budget_note'],
            'approved': r['approved_at'] is not None, 'approved_at': r['approved_at'],
            'content_hash': r['content_hash'][:8] if r['content_hash'] else None,
            'superseded_by': moved['new_criteria_id'] if moved else None,
            'superseded_reason': moved['reason'] if moved else None,
        })
        d = ledger.latest_decision(conn, r['id'])
        if d is not None:
            verdicts.append({'criteria_id': r['id'], 'hypothesis_id': d['hypothesis_id'],
                             'decision_id': d['id'], 'outcome': d['outcome'],
                             'rule_applied': d['rule_applied'], 'decided_by': d['decided_by'],
                             'evidence_ids': rule(d['evidence_ids']), 'decided_at': d['decided_at']})
    retractions = {r['evidence_id']: r for r in conn.execute('SELECT * FROM evidence_retractions')}
    evidence = []
    for r in conn.execute('SELECT * FROM evidence ORDER BY id'):
        retracted = retractions.get(r['id'])
        evidence.append({
            'id': r['id'], 'hypothesis_id': r['hypothesis_id'], 'source_type': r['source_type'],
            'source_ref': public_ref(r['source_ref']), 'strength': r['strength'], 'summary': r['summary'],
            'recorded_by': r['recorded_by'], 'channel': r['channel'],
            'collected_at': r['collected_at'], 'recorded_at': r['recorded_at'],
            'retracted': retracted is not None,
            'retracted_at': retracted['created_at'] if retracted else None,
            'retraction_reason': retracted['reason'] if retracted else None,
        })
    return {'goals': goals, 'hypotheses': hypotheses, 'criteria': criteria,
            'evidence': evidence, 'verdicts': verdicts}


def build_snapshot(conn, at=None):
    moment = (at or datetime.datetime.now(datetime.timezone.utc)).astimezone(ledger.TOKYO)
    conn.execute('BEGIN')  # 読み取りの途中で書き込まれても、全体が同じ時点の内容になる
    try:
        body = collect(conn)
    finally:
        conn.execute('ROLLBACK')
    return {'format': SNAPSHOT_FORMAT, 'generated_at': moment.isoformat(timespec='seconds'), **body}


def check_out_dir(directory):
    """書き出し先のフォルダーは実行ユーザーの持ち物で、他人が書き込めないこと（写しの差し替えを防ぐ）。"""
    try:
        info = os.stat(directory, follow_symlinks=False)
    except OSError:
        raise ExportError('書き出し先のフォルダーがありません')
    if not stat.S_ISDIR(info.st_mode):
        raise ExportError('書き出し先がフォルダーではありません')
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ExportError('書き出し先のフォルダーの持ち主か権限が想定と違います')


def write_atomic(out_path, data):
    """同じフォルダーの一時ファイルに書いてから置き換える。失敗したら一時ファイルを消し、前の写しは残る。"""
    out_path = Path(out_path)
    check_out_dir(out_path.parent)
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix='.' + out_path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def export(db_path, out_path, log_path=LOG_PATH, at=None):
    """戻り値は終了コード。0 成功、2 DB を開けない、1 書き出しに失敗。"""
    try:
        conn = open_readonly(db_path)
    except ExportError as exc:
        append_log(log_path, 'export_failed', 'db', f'error:{type(exc).__name__}')
        sys.stderr.write(f'拒否: {exc}\n')
        return 2
    try:
        snapshot = build_snapshot(conn, at)
    except sqlite3.Error as exc:
        append_log(log_path, 'export_failed', 'read', f'error:{type(exc).__name__}')
        sys.stderr.write('拒否: DB を読めません\n')
        return 2
    finally:
        conn.close()
    data = (json.dumps(snapshot, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    try:
        write_atomic(out_path, data)
    except ExportError as exc:
        append_log(log_path, 'export_failed', 'write', f'error:{type(exc).__name__}')
        sys.stderr.write(f'失敗: {exc}\n')
        return 1
    except OSError as exc:
        append_log(log_path, 'export_failed', 'write', f'error:{type(exc).__name__}')
        sys.stderr.write('失敗: 写しを書き出せません（前の写しは残っています）\n')
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='台帳の読み取り専用の写し（JSON）を書き出す')
    parser.add_argument('--db', default=str(ledger.DEFAULT_DB), help='台帳の DB（既定: ledger.sqlite）')
    parser.add_argument('--out', default=DEFAULT_OUT, help=f'書き出し先（既定: {DEFAULT_OUT}）')
    args = parser.parse_args(argv)
    return export(args.db, args.out)


if __name__ == '__main__':
    raise SystemExit(main())
