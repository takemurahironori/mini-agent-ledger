#!/usr/bin/env python3
"""実験台帳 v1a。仮説を「合格条件を先に固定 → 証拠を集める → 事前のルールで判定」で管理する。

制約1〜6（承認済み条件の不変・追記のみ・証拠の段階制限など）は schema.sql のトリガー/CHECKで強制する。
制約7（content_hash の照合）はこのファイルで判定のたびに行う。
status は列を持たず、decisions から導出する VIEW hypothesis_status で読む。
"""
import argparse
import datetime
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import sys
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

from judges import JUDGES, NeedsHuman, OUTCOMES, RuleError, Verdict, split_url

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / 'ledger.sqlite'
DEFAULT_INBOX = HERE / 'inbox'
SCHEMA_VERSION = 5
OVERRIDE_PREFIX = 'override:'
OVERRIDE_MIN_REASON = 20
SUPERSEDE_MIN_REASON = 20
RETRACT_MIN_REASON = 10
DEFAULT_KILL_RULE = '{"on_deadline_without_pass":true}'
DISCORD_SUMMARY_MAX = 500
DISCORD_WRITES_PER_HOUR = 30
SOURCE_TYPES = {'interview': '面談', 'observation': '観察', 'usage_log': '利用ログ', 'payment': '決済',
                'public_web': '公開情報', 'test_result': 'テスト結果'}
STRENGTHS = {1: '公開情報で語られている', 2: '自分から困りごとを話した', 3: '代替手段に時間やお金を使っている',
             4: '試作品を繰り返し使う', 5: '支払い・予約・購入意向'}
CHANNEL_OF = {'hiro': 'tty', 'agent': 'ingest', 'system': None}
TOKYO = ZoneInfo('Asia/Tokyo')


class LedgerError(Exception):
    """利用者に理由を示して拒否する。"""


def connect(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    tables = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # CREATE ... IF NOT EXISTS では古いトリガーとVIEWが残るため、以前の版のDBは開かない
    if 'hypotheses' in tables and conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        conn.close()
        raise LedgerError(f'{path} は古い形式のDBです。この版では使えません')
    conn.executescript((HERE / 'schema.sql').read_text(encoding='utf-8'))
    return conn


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def parse_rule(text, name):
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LedgerError(f'{name} がJSONではありません: {exc}')
    if not isinstance(value, dict):
        raise LedgerError(f'{name} はJSON objectで指定します')
    return value


def content_hash(pass_rule, kill_rule, deadline):
    """pass_rule・kill_rule（JSON文字列）と deadline を正規化したJSONのSHA-256。"""
    body = canonical({'deadline': deadline, 'kill_rule': json.loads(kill_rule), 'pass_rule': json.loads(pass_rule)})
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def today_tokyo():
    return datetime.datetime.now(TOKYO).date().isoformat()


def one(conn, sql, args, what):
    row = conn.execute(sql, args).fetchone()
    if row is None:
        raise LedgerError(f'{what} がありません')
    return row


# ---------- 登録 ----------
def add_goal(conn, statement, constraints=None):
    with conn:
        return conn.execute('INSERT INTO goals(statement, constraints) VALUES(?,?)',
                            (statement, constraints)).lastrowid


def add_hypothesis(conn, goal_id, statement):
    one(conn, 'SELECT id FROM goals WHERE id=?', (goal_id,), f'目標 #{goal_id}')
    with conn:
        return conn.execute('INSERT INTO hypotheses(goal_id, statement) VALUES(?,?)',
                            (goal_id, statement)).lastrowid


def reopen_hypothesis(conn, old_id, statement=None):
    """killed の仮説を新しい仮説として作り直す。目標は引き継ぐ。条件と証拠は引き継がない。"""
    old = one(conn, 'SELECT * FROM hypotheses WHERE id=?', (old_id,), f'仮説 #{old_id}')
    current = hypothesis_status(conn, old_id)
    if current != 'killed':
        raise LedgerError(f'仮説 #{old_id} は killed ではありません（status: {current}）。再開できません')
    with conn:
        return conn.execute('INSERT INTO hypotheses(goal_id, statement, reopens_id) VALUES(?,?,?)',
                            (old['goal_id'], statement or old['statement'], old_id)).lastrowid


def draft_criteria(conn, hyp_id, kind, pass_rule, kill_rule=None, deadline=None, budget_note=None):
    """kill_rule を省略すると、evidence_level には既定の中止ルールを入れる。"""
    one(conn, 'SELECT id FROM hypotheses WHERE id=?', (hyp_id,), f'仮説 #{hyp_id}')
    if kind not in JUDGES:
        raise LedgerError(f'未知の種類: {kind}')
    if kill_rule is None:
        kill_rule = DEFAULT_KILL_RULE if kind == 'evidence_level' else '{}'
    pass_value, kill_value = parse_rule(pass_rule, 'pass'), parse_rule(kill_rule, 'kill')
    if deadline is not None:
        try:
            datetime.date.fromisoformat(deadline)
        except ValueError:
            raise LedgerError('期限は YYYY-MM-DD で指定します')
    try:
        JUDGES[kind].validate(pass_value, kill_value, deadline)
    except RuleError as exc:
        raise LedgerError(str(exc))
    except NotImplementedError as exc:
        raise LedgerError(f'{exc}（条件として登録できません）')
    with conn:
        return conn.execute('''INSERT INTO criteria(hypothesis_id, kind, pass_rule, kill_rule, deadline, budget_note,
                               drafted_after_decision)
                               VALUES(?,?,?,?,?,?,(SELECT coalesce(max(id),0) FROM decisions))''',
                            (hyp_id, kind, canonical(pass_value), canonical(kill_value), deadline, budget_note)).lastrowid


def describe_criteria(row):
    return (f"条件 #{row['id']}（仮説 #{row['hypothesis_id']}）\n"
            f"  種類    : {row['kind']}\n"
            f"  合格ルール: {row['pass_rule']}\n"
            f"  中止ルール: {row['kill_rule']}\n"
            f"  期限    : {row['deadline'] or 'なし'}\n"
            f"  予算メモ : {row['budget_note'] or 'なし'}")


def check_supersede(conn, new, old_id):
    """条件 new で条件 old_id を置き換えられるか確かめる。"""
    old = one(conn, 'SELECT * FROM criteria WHERE id=?', (old_id,), f"条件 #{old_id}")
    hyp_id = new['hypothesis_id']
    if old['id'] == new['id'] or old['hypothesis_id'] != hyp_id:
        raise LedgerError(f"条件 #{old_id} は条件 #{new['id']} と同じ仮説の別の条件ではありません。置き換えを拒否します")
    if old['approved_at'] is None:
        raise LedgerError(f'条件 #{old_id} は未承認です。置き換えを拒否します')
    if conn.execute('SELECT 1 FROM criteria_supersessions WHERE old_criteria_id=?', (old_id,)).fetchone():
        raise LedgerError(f'条件 #{old_id} はすでに置き換え済みです。置き換えを拒否します')
    last = conn.execute('SELECT id, outcome FROM decisions WHERE hypothesis_id=? ORDER BY id DESC LIMIT 1', (hyp_id,)).fetchone()
    if last is None or last['outcome'] != 'revise':
        raise LedgerError(f'仮説 #{hyp_id} の最新判定が revise ではありません。置き換えを拒否します')
    if new['drafted_after_decision'] < last['id']:
        raise LedgerError(f"条件 #{new['id']} は revise より前の下書きです。revise の後に下書きしてください")
    if old['deadline'] and today_tokyo() > old['deadline']:
        raise LedgerError(f"条件 #{old_id} は期限（{old['deadline']}）を過ぎているので置き換えられません。先に decide で判定してください")


def confirmed(read_line, write, question):
    """[y/N] で尋ねる。y だけを同意とし、Enter だけや他の入力は同意にしない。"""
    write(f'{question} [y/N]: ')
    return read_line().strip().lower() == 'y'


def approve_criteria(conn, crit_id, read_line, write, supersedes=None):
    """条件の全文を示し、read_line() の入力が y なら承認を記録する。
    supersedes を指定すると理由も読み、承認と置き換えを同時に記録する。
    入力元は呼出側が渡す。CLIは端末であることを確かめてから標準入力を渡す。"""
    row = one(conn, 'SELECT * FROM criteria WHERE id=?', (crit_id,), f'条件 #{crit_id}')
    if row['approved_at'] is not None:
        raise LedgerError(f'条件 #{crit_id} は承認済みです（変更できません）')
    if supersedes is not None:
        check_supersede(conn, row, supersedes)
        write(f'この条件で条件 #{supersedes} を置き換えます。\n')
    digest = content_hash(row['pass_rule'], row['kill_rule'], row['deadline'])
    write(describe_criteria(row) + '\n')
    if not confirmed(read_line, write, '承認後は変更・削除できません。承認しますか？'):
        raise LedgerError('承認しませんでした')
    reason = None
    if supersedes is not None:
        write(f'置き換えの理由を{SUPERSEDE_MIN_REASON}文字以上で入力してください: ')
        reason = read_line().strip()
        if len(reason) < SUPERSEDE_MIN_REASON:
            raise LedgerError(f'理由が{SUPERSEDE_MIN_REASON}文字未満です。承認も置き換えもしませんでした')
    try:
        with conn:
            conn.execute("UPDATE criteria SET approved_by='hiro', approved_at=?, content_hash=? WHERE id=? AND approved_at IS NULL",
                         (now(), digest, crit_id))
            if supersedes is not None:
                conn.execute('''INSERT INTO criteria_supersessions(old_criteria_id, new_criteria_id, reason, decided_by)
                                VALUES(?,?,?,'hiro')''', (supersedes, crit_id, reason))
    except sqlite3.IntegrityError as exc:
        raise LedgerError(f'DBが承認を拒否しました: {exc}')
    return digest


def insert_evidence(conn, hyp_id, source_type, source_ref, strength, summary, recorded_by, collected_at, channel):
    return conn.execute('''INSERT INTO evidence(hypothesis_id, source_type, source_ref, strength, summary, recorded_by,
                           channel, collected_at) VALUES(?,?,?,?,?,?,?,coalesce(?, strftime('%Y-%m-%dT%H:%M:%SZ','now')))''',
                        (hyp_id, source_type, source_ref, strength, summary, recorded_by, channel, collected_at)).lastrowid


def add_evidence(conn, hyp_id, source_type, source_ref, strength, summary, recorded_by, collected_at=None, channel=None):
    """channel を省略すると記録者の通常の経路（hiro は tty、agent は ingest）にする。"""
    one(conn, 'SELECT id FROM hypotheses WHERE id=?', (hyp_id,), f'仮説 #{hyp_id}')
    try:
        with conn:
            return insert_evidence(conn, hyp_id, source_type, source_ref, strength, summary, recorded_by,
                                   collected_at, channel or CHANNEL_OF[recorded_by])
    except sqlite3.IntegrityError as exc:
        raise LedgerError(f'DBが証拠を拒否しました: {exc}')


def add_system_evidence(conn, hyp_id, source_type, source_ref, strength, summary):
    """将来の取り込み処理専用。CLIからは呼べない。"""
    return add_evidence(conn, hyp_id, source_type, source_ref, strength, summary, 'system')


def has_control_chars(text):
    return any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in text)


def require_plain(name, text):
    """画面に表示される文字列に、端末を操作できる制御文字を入れさせない。"""
    if has_control_chars(text):
        raise LedgerError(f'{name} に制御文字が含まれています')


def is_http_url(ref):
    parts = split_url(ref)
    return parts is not None and ref.startswith(('http://', 'https://')) and bool(parts.hostname)


def require_ref_for_type(source_type, ref):
    if source_type == 'public_web' and not is_http_url(ref or ''):
        raise LedgerError('公開情報の出典はURL（http:// または https://）で指定します')


def retract_evidence(conn, evidence_id, reason, channel):
    """証拠の取り消しを追記する。1件につき1回まで。次の decide から判定の数に反映される。"""
    one(conn, 'SELECT id FROM evidence WHERE id=?', (evidence_id,), f'証拠 #{evidence_id}')
    reason = reason.strip()
    if len(reason) < RETRACT_MIN_REASON:
        raise LedgerError(f'理由は{RETRACT_MIN_REASON}文字以上で指定します')
    require_plain('理由', reason)
    if conn.execute('SELECT 1 FROM evidence_retractions WHERE evidence_id=?', (evidence_id,)).fetchone():
        raise LedgerError(f'証拠 #{evidence_id} はすでに取り消されています')
    try:
        with conn:
            return conn.execute('INSERT INTO evidence_retractions(evidence_id, reason, channel) VALUES(?,?,?)',
                                (evidence_id, reason, channel)).lastrowid
    except sqlite3.IntegrityError as exc:
        raise LedgerError(f'DBが取り消しを拒否しました: {exc}')


# ---------- Discord からの記録（discord_bot.py が呼ぶ） ----------
def add_discord_evidence(conn, interaction_id, hyp_id, source_type, strength, summary, ref=None):
    ref = ref.strip() if ref else None
    require_ref_for_type(source_type, ref)
    if len(summary) > DISCORD_SUMMARY_MAX:
        raise LedgerError(f'要約は{DISCORD_SUMMARY_MAX}文字以内で指定します')
    summary = re.sub(r'\r\n|\r|\n', ' / ', summary)
    require_plain('要約', summary)
    if ref:
        require_plain('出典', ref)
    source_ref = f'discord:{interaction_id}' + (f' | {ref}' if ref else '')
    return add_evidence(conn, hyp_id, source_type, source_ref, strength, summary, 'hiro', channel='discord')


def discord_writes_last_hour(conn, at=None):
    """Discord 経由の証拠と取り消しの、直近1時間の合計件数。"""
    moment = at or datetime.datetime.now(datetime.timezone.utc)
    cutoff = (moment - datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    evidence = conn.execute("SELECT count(*) FROM evidence WHERE channel='discord' AND recorded_at > ?", (cutoff,)).fetchone()[0]
    retractions = conn.execute("SELECT count(*) FROM evidence_retractions WHERE channel='discord' AND created_at > ?",
                               (cutoff,)).fetchone()[0]
    return evidence + retractions


def hypotheses_accepting_evidence(conn):
    """証拠の記録先の候補。[(仮説ID, 仮説文)]"""
    return [(r['id'], r['statement']) for r in conn.execute(
        '''SELECT h.id, h.statement FROM hypotheses h JOIN hypothesis_status s ON s.hypothesis_id=h.id
           WHERE s.status IN ('open','continued','revised') ORDER BY h.id''')]


# ---------- 端末からのまとめて記録 ----------
IMPORT_LINE = re.compile(r'- hyp: ([0-9]+) \| type: ([a-z_]+) \| strength: ([0-9]+) \| ref: (.+?) \| summary: (.+)')


def parse_import(conn, text):
    """ev import のMarkdownを解析する。書式違反が1行でもあれば全行を示して拒否する（一部だけ入れない）。"""
    rows, errors = [], []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        match = IMPORT_LINE.fullmatch(line.strip())
        if match is None:
            errors.append(f'{number}行目: 書式が違います')
            continue
        hyp_id, source_type, strength, ref, summary = int(match[1]), match[2], int(match[3]), match[4].strip(), match[5].strip()
        try:
            if source_type not in SOURCE_TYPES:
                raise LedgerError(f'未知の種類 {source_type}')
            if strength not in STRENGTHS:
                raise LedgerError('strength は 1〜5 で指定します')
            one(conn, 'SELECT id FROM hypotheses WHERE id=?', (hyp_id,), f'仮説 #{hyp_id}')
            require_ref_for_type(source_type, ref)
            require_plain('出典', ref)
            require_plain('要約', summary)
        except LedgerError as exc:
            errors.append(f'{number}行目: {exc}')
            continue
        rows.append((hyp_id, source_type, ref, strength, summary))
    if errors:
        raise LedgerError('書式違反があるので1件も取り込みません\n' + '\n'.join(errors))
    if not rows:
        raise LedgerError('取り込む行がありません')
    return rows


def import_evidence(conn, path, read_line, write):
    """ファイルの全件を一覧で示し、y なら1つのトランザクションで記録する。戻り値は証拠IDのリスト。"""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f'{path} を読めません: {exc}')
    rows = parse_import(conn, text)
    for hyp_id, source_type, ref, strength, summary in rows:
        write(f'仮説 #{hyp_id} | {SOURCE_TYPES[source_type]} | 段階{strength} | {ref} | {summary}\n')
    if not confirmed(read_line, write, f'{len(rows)} 件を記録しますか？'):
        raise LedgerError('取り込みませんでした')
    try:
        with conn:
            return [insert_evidence(conn, hyp_id, source_type, ref, strength, summary, 'hiro', None, 'tty')
                    for hyp_id, source_type, ref, strength, summary in rows]
    except sqlite3.IntegrityError as exc:
        raise LedgerError(f'DBが証拠を拒否したので1件も取り込みませんでした: {exc}')


def choose_number(read_line, write, question, options):
    """options（番号 → 表示）から番号で選ばせる。3回とも不正なら拒否する。"""
    write(question + '\n')
    numbers = {}
    for number, (value, label) in enumerate(options.items(), 1):
        numbers[str(number)] = value
        write(f'  {number}. {label}\n')
    for _ in range(3):
        write('番号: ')
        answer = read_line().strip()
        if answer in numbers:
            return numbers[answer]
        write('番号が選択肢にありません。\n')
    raise LedgerError('入力が3回とも不正だったため、記録しませんでした')


def add_evidence_interactive(conn, read_line, write):
    """仮説番号・種類・段階・要約・出典を順に尋ねて記録する。"""
    hypotheses = {hyp_id: f'#{hyp_id} {statement}' for hyp_id, statement in hypotheses_accepting_evidence(conn)}
    if not hypotheses:
        raise LedgerError('記録先の仮説（open / continued / revised）がありません')
    hyp_id = choose_number(read_line, write, '仮説を選んでください', hypotheses)
    source_type = choose_number(read_line, write, '種類を選んでください', SOURCE_TYPES)
    strength = choose_number(read_line, write, '段階を選んでください', STRENGTHS)
    write('要約: ')
    summary = read_line().strip()
    require_plain('要約', summary)
    if not summary:
        raise LedgerError('要約が空です。記録しませんでした')
    write('出典（公開情報はURL）: ')
    ref = read_line().strip()
    require_plain('出典', ref)
    if not ref:
        raise LedgerError('出典が空です。記録しませんでした')
    require_ref_for_type(source_type, ref)
    return add_evidence(conn, hyp_id, source_type, ref, strength, summary, 'hiro'), hyp_id, strength


# ---------- AI用の取り込み口 ----------
def parse_inbox_file(path):
    """受け取るのは hypothesis_id, source_ref, summary だけ。他のキーは読まない。"""
    if path.is_symlink():
        raise LedgerError('シンボリックリンクは読みません')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerError(f'JSONとして読めません: {exc}')
    if not isinstance(data, dict):
        raise LedgerError('JSON object ではありません')
    hyp_id, source_ref, summary = data.get('hypothesis_id'), data.get('source_ref'), data.get('summary')
    if type(hyp_id) is not int:
        raise LedgerError('hypothesis_id は整数で指定します')
    for name, text in (('source_ref', source_ref), ('summary', summary)):
        if not isinstance(text, str):
            raise LedgerError(f'{name} は文字列で指定します')
        # 人間判断の画面に表示されるため、端末を操作できる制御文字や改行を入れさせない
        require_plain(name, text)
    return hyp_id, source_ref, summary


def ingest(conn, inbox=DEFAULT_INBOX):
    """inbox/*.json を recorded_by=agent, strength=1, source_type=public_web で追記し、inbox/done/ へ移す。
    戻り値: [(ファイル名, 証拠ID または None, 拒否理由 または None)]。拒否されたファイルは inbox に残す。"""
    inbox = Path(inbox)
    done = inbox / 'done'
    done.mkdir(parents=True, exist_ok=True)
    results = []
    for path in sorted(inbox.glob('*.json')):
        try:
            hyp_id, source_ref, summary = parse_inbox_file(path)
            eid = add_evidence(conn, hyp_id, 'public_web', source_ref, 1, summary, 'agent')
        except LedgerError as exc:
            results.append((path.name, None, str(exc)))
            continue
        target = done / path.name
        if target.exists():  # 同名の処理済みファイルを上書きしない
            target = done / f'{path.stem}-evidence{eid}{path.suffix}'
        try:
            path.rename(target)
            results.append((path.name, eid, None))
        except OSError as exc:
            results.append((path.name, eid, f'証拠 #{eid} は記録済みですが移動に失敗しました: {exc}'))
    return results


# ---------- 受信箱（OSユーザー agent が共有フォルダに置く候補。中身は信頼しない） ----------
CONFIG_PATH = HERE / 'config.local.json'
DEFAULT_INBOX_DIR = '/Users/Shared/ledger-inbox'
INBOX_MAX_FILES = 50
INBOX_MAX_BYTES = 64 * 1024
INBOX_MAX_LINES = 100
INBOX_SUMMARY_MAX = 500
INBOX_REF_MAX = 2048
INBOX_FIELDS = {'id', 'hyp', 'type', 'ref', 'summary'}
INBOX_IGNORED = {'strength'}  # 書かれていても読まない（段階は常に1）
INBOX_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
INBOX_FIELD = re.compile(r'([a-z_]{1,32}): (.*)', re.DOTALL)
INBOX_ACCEPTING = ('open', 'continued', 'revised')
# 制御文字・書式文字（文字の向きの上書きなど）・行区切り・単独のサロゲート
UNSAFE_CATEGORIES = {'Cc', 'Cf', 'Zl', 'Zp', 'Cs'}


class InboxBusy(LedgerError):
    """別の取り込みが実行中。"""


def inbox_dir_from_config(path=CONFIG_PATH):
    """config の inbox_dir。ファイルかキーがなければ既定値。"""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return DEFAULT_INBOX_DIR
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f'{path} を読めません（{type(exc).__name__}）')
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise LedgerError(f'{path} がJSONではありません')
    value = data.get('inbox_dir', DEFAULT_INBOX_DIR) if isinstance(data, dict) else None
    if not isinstance(value, str) or not os.path.isabs(value):
        raise LedgerError('inbox_dir は絶対パスで指定します')
    return value


def strip_unsafe(text):
    return ''.join(ch for ch in text if unicodedata.category(ch) not in UNSAFE_CATEGORIES)


def printable(text):
    """端末に出す文字列。制御文字などを ? に置き換える。"""
    return ''.join('?' if unicodedata.category(ch) in UNSAFE_CATEGORIES else ch for ch in text)


def parse_inbox_line(line):
    """1行を検査して {id, hyp, type, ref, summary} を返す。不正なら LedgerError（理由に値は含めない）。"""
    if not line.startswith('- '):
        raise LedgerError('書式が違います')
    fields = {}
    for part in line[2:].split(' | '):
        match = INBOX_FIELD.fullmatch(part)
        if match is None:
            raise LedgerError('書式が違います')
        key = match[1]
        if key not in INBOX_FIELDS | INBOX_IGNORED:
            raise LedgerError(f'未知の項目 {key}')
        if key in fields:
            raise LedgerError(f'項目 {key} が重複しています')
        fields[key] = match[2].strip()
    missing = INBOX_FIELDS - set(fields)
    if missing:
        raise LedgerError('項目が足りません: ' + ', '.join(sorted(missing)))
    fields.pop('strength', None)
    if not INBOX_ID.fullmatch(fields['id']):
        raise LedgerError('id は英数字・ハイフン・アンダースコアの64文字以内で指定します')
    if not re.fullmatch(r'[0-9]{1,9}', fields['hyp']):
        raise LedgerError('hyp は仮説の番号で指定します')
    fields['hyp'] = int(fields['hyp'])
    if fields['type'] not in SOURCE_TYPES:
        raise LedgerError('未知の種類です')
    ref = fields['ref']
    if (len(ref) > INBOX_REF_MAX or not ref.startswith('https://') or not is_http_url(ref)
            or strip_unsafe(ref) != ref or any(ch.isspace() for ch in ref)):
        raise LedgerError('ref は https:// で始まるURLだけを受け付けます')
    if len(fields['summary']) > INBOX_SUMMARY_MAX:
        raise LedgerError(f'summary は{INBOX_SUMMARY_MAX}文字以内で指定します')
    fields['summary'] = strip_unsafe(fields['summary']).strip()
    if not fields['summary']:
        raise LedgerError('summary が空です')
    return fields


def inbox_content_hash(fields):
    """同じ内容の別 id を見分けるためのハッシュ。id は含めない。"""
    body = canonical({k: fields[k] for k in ('hyp', 'type', 'ref', 'summary')})
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def insert_inbox_event(conn, source_id, file_name, digest, status, reason, evidence_id=None):
    return conn.execute('''INSERT INTO inbox_events(source_id, file_name, content_hash, status, reason, evidence_id)
                           VALUES(?,?,?,?,?,?)''', (source_id, file_name, digest, status, reason, evidence_id)).lastrowid


def accept_inbox_line(conn, file_name, fields, digest):
    """証拠と受信の記録を同じトランザクションで追記する。証拠は AI の経路（agent / ingest、段階1固定）。"""
    with conn:
        eid = insert_evidence(conn, fields['hyp'], fields['type'], fields['ref'], 1, fields['summary'],
                              'agent', None, CHANNEL_OF['agent'])
        insert_inbox_event(conn, fields['id'], file_name, digest, 'accepted', None, eid)
    return eid


class InboxRun:
    """1回の取り込みの結果。端末には件数と拒否理由だけを出す。"""

    def __init__(self):
        self.counts = {'accepted': 0, 'rejected': 0, 'duplicate': 0}
        self.rejections = []  # [(ファイル名, 理由)]
        self.undeleted = []   # [(ファイル名, 理由)]

    def record(self, conn, source_id, file_name, digest, status, reason):
        with conn:
            insert_inbox_event(conn, source_id, file_name, digest, status, reason)
        self.counts[status] += 1
        if status == 'rejected':
            self.rejections.append((file_name, reason))


def ingest_inbox_line(conn, run, file_name, number, line):
    try:
        fields = parse_inbox_line(line)
    except LedgerError as exc:
        digest = hashlib.sha256(line.encode('utf-8', 'surrogatepass')).hexdigest()
        return run.record(conn, None, file_name, digest, 'rejected', f'{number}行目: {exc}')
    digest = inbox_content_hash(fields)
    status = conn.execute('SELECT status FROM hypothesis_status WHERE hypothesis_id=?', (fields['hyp'],)).fetchone()
    if status is None:
        return run.record(conn, fields['id'], file_name, digest, 'rejected', f"{number}行目: 仮説 #{fields['hyp']} がありません")
    if status['status'] not in INBOX_ACCEPTING:
        return run.record(conn, fields['id'], file_name, digest, 'rejected',
                          f"{number}行目: 仮説 #{fields['hyp']} は {status['status']} なので受け付けません")
    earlier = conn.execute('''SELECT evidence_id, source_id = ? AS same_id FROM inbox_events
                              WHERE status='accepted' AND (source_id = ? OR content_hash = ?)
                              ORDER BY same_id DESC LIMIT 1''', (fields['id'], fields['id'], digest)).fetchone()
    if earlier is not None:
        what = '同じ id' if earlier['same_id'] else '同じ内容'
        return run.record(conn, fields['id'], file_name, digest, 'duplicate',
                          f"{number}行目: {what}を取り込み済み（証拠 #{earlier['evidence_id']}）")
    try:
        accept_inbox_line(conn, file_name, fields, digest)
    except sqlite3.IntegrityError as exc:
        return run.record(conn, fields['id'], file_name, digest, 'rejected', f'{number}行目: DBが拒否しました: {exc}')
    run.counts['accepted'] += 1


def read_candidate(dir_fd, name):
    """シンボリックリンクをたどらずに開き、開いた後に検査する。戻り値 (内容, fstat)。
    拒否は (理由, 削除してよい lstat の inode) を持つ LedgerError。"""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LedgerError('シンボリックリンクは読みません')
        raise LedgerError(f'開けません（{errno.errorcode.get(exc.errno, exc.errno)}）')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LedgerError('通常のファイルではありません')
        if info.st_nlink >= 2:
            raise LedgerError('ハードリンクのあるファイルは読みません')
        if info.st_size > INBOX_MAX_BYTES:
            raise LedgerError(f'{INBOX_MAX_BYTES // 1024}KBを超えています')
        chunks, size = [], 0
        while size <= INBOX_MAX_BYTES:  # 開いた後に伸びても上限+1バイトで止める
            chunk = os.read(fd, INBOX_MAX_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > INBOX_MAX_BYTES:
            raise LedgerError(f'{INBOX_MAX_BYTES // 1024}KBを超えています')
        return b''.join(chunks), info
    finally:
        os.close(fd)


def archive_copy(archive_dir, shown, data):
    """台帳のディレクトリの inbox-archive/日付/ へ、読んだ内容を書く（受信箱のファイルを開き直さない）。"""
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe = re.sub(r'[^A-Za-z0-9._-]', '_', shown)[:120].lstrip('.') or 'file'
    stem, suffix = (safe[:-3], '.md') if safe.endswith('.md') else (safe, '')
    for n in range(1000):
        target = archive_dir / (f'{stem}{suffix}' if n == 0 else f'{stem}-{n}{suffix}')
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        return target
    raise OSError('保存先の名前が尽きました')


def remove_entry(dir_fd, name, expected):
    """受信箱の名前が、検査したものと同じ実体を指しているときだけ消す。"""
    current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        raise OSError('検査の後に置き換えられました')
    os.unlink(name, dir_fd=dir_fd)


def ingest_inbox_file(conn, run, dir_fd, name, shown, archive_dir):
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    try:
        data, info = read_candidate(dir_fd, name)
    except LedgerError as exc:
        run.record(conn, None, shown, None, 'rejected', str(exc))
        try:  # 中身は読んでいないので保存しない。名前だけを消す（リンク先には触れない）
            remove_entry(dir_fd, name, entry)
        except OSError as err:
            run.undeleted.append((shown, printable(str(err))))
        return
    try:
        text = data.decode('utf-8').removeprefix('﻿')
    except UnicodeDecodeError:
        run.record(conn, None, shown, None, 'rejected', 'UTF-8 として読めません')
    else:
        lines = [(n, line.rstrip('\r').strip()) for n, line in enumerate(text.split('\n'), 1)]
        lines = [(n, line) for n, line in lines if line]
        if not lines:
            run.record(conn, None, shown, None, 'rejected', '取り込む行がありません')
        for number, line in lines[:INBOX_MAX_LINES]:
            ingest_inbox_line(conn, run, shown, number, line)
        if len(lines) > INBOX_MAX_LINES:
            run.record(conn, None, shown, None, 'rejected',
                       f'{lines[INBOX_MAX_LINES][0]}行目以降の{len(lines) - INBOX_MAX_LINES}行は上限（{INBOX_MAX_LINES}行）を超えたため取り込みません')
    try:
        archive_copy(archive_dir, shown, data)
        remove_entry(dir_fd, name, info)
    except OSError as err:
        run.undeleted.append((shown, printable(str(err))))


def inbox_ingest(conn, inbox_dir, ledger_dir, today=None):
    """受信箱の直下の .md を取り込む。同時に動くのは1つだけ（ledger_dir/inbox.lock）。
    判定・承認は呼ばない。戻り値は InboxRun。"""
    ledger_dir = Path(ledger_dir)
    lock_fd = os.open(ledger_dir / 'inbox.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InboxBusy('別の取り込みが実行中です。何もしませんでした')
        try:
            dir_fd = os.open(inbox_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise LedgerError(f'受信箱を開けません（{errno.errorcode.get(exc.errno, exc.errno)}）')
        try:
            archive_dir = ledger_dir / 'inbox-archive' / (today or today_tokyo())
            run = InboxRun()
            names = []
            for name in sorted(os.listdir(dir_fd)):
                if not name.endswith('.md'):
                    continue
                try:
                    if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                        continue  # サブディレクトリには入らない
                except FileNotFoundError:
                    continue
                names.append(name)
            for index, name in enumerate(names):
                shown = printable(name.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace'))
                if index >= INBOX_MAX_FILES:  # 受信箱に残し、次回に処理する
                    run.record(conn, None, shown, None, 'rejected',
                               f'1回の上限（{INBOX_MAX_FILES}ファイル）を超えたため今回は取り込みません')
                    continue
                try:
                    ingest_inbox_file(conn, run, dir_fd, name, shown, archive_dir)
                except FileNotFoundError:
                    continue  # 一覧の後に消えた
            return run
        finally:
            os.close(dir_fd)
    finally:
        os.close(lock_fd)


def inbox_history(conn, limit=10):
    """状態ごとの件数と、直近の拒否。"""
    counts = {s: 0 for s in ('accepted', 'rejected', 'duplicate')}
    for r in conn.execute('SELECT status, count(*) AS n FROM inbox_events GROUP BY status'):
        counts[r['status']] = r['n']
    recent = conn.execute("SELECT * FROM inbox_events WHERE status='rejected' ORDER BY id DESC LIMIT ?",
                          (limit,)).fetchall()
    return counts, recent


# ---------- 判定 ----------
def verify_hash(row):
    try:
        ok = content_hash(row['pass_rule'], row['kill_rule'], row['deadline']) == row['content_hash']
    except (json.JSONDecodeError, TypeError):
        ok = False
    if not ok:
        raise LedgerError(f"条件 #{row['id']} の内容が承認時のハッシュと一致しません（改ざんの疑い）。判定を拒否します")


def refuse_if_killed(conn, hyp_id):
    if hypothesis_status(conn, hyp_id) == 'killed':
        raise LedgerError(f'仮説 #{hyp_id} は killed です。判定を拒否します'
                          f'（証拠の追加は可。再開は hyp add --reopens {hyp_id}）')


def revise_pending(conn, hyp_id):
    """最新の revise の後に下書きして承認した条件がまだないか。"""
    revise = conn.execute("SELECT max(id) FROM decisions WHERE hypothesis_id=? AND outcome='revise'", (hyp_id,)).fetchone()[0]
    return revise is not None and conn.execute(
        'SELECT 1 FROM criteria WHERE hypothesis_id=? AND approved_at IS NOT NULL AND drafted_after_decision >= ?',
        (hyp_id, revise)).fetchone() is None


def is_strong_criteria(row):
    """公開情報だけでは満たせない条件か。段階2以上の evidence_level と、将来の test_pass / metric_threshold。"""
    if row['kind'] == 'evidence_level':
        return json.loads(row['pass_rule']).get('min_level', 0) >= 2
    return row['kind'] in ('test_pass', 'metric_threshold')


def apply_scale_rule(conn, approved, verdicts, reasons, ask_override):
    """scale は、他の条件がすべて continue で、公開情報だけでは満たせない条件が少なくとも1つ continue のときだけ通す。
    満たさなければ理由（20文字以上）で上書きする。"""
    def outcome_of(crit_id):
        if crit_id in verdicts:  # 今回の判定を優先する
            return verdicts[crit_id].outcome
        last = latest_decision(conn, crit_id)
        return last['outcome'] if last else None

    for r in approved:
        verdict = verdicts.get(r['id'])
        if verdict is None or verdict.outcome != 'scale':
            continue
        others = [o for o in approved if o['id'] != r['id']]
        unmet = [o['id'] for o in others if outcome_of(o['id']) != 'continue']
        if not unmet and any(is_strong_criteria(o) for o in others):  # unmet が空なら others はすべて continue
            continue
        reason = ask_override(dict(r), unmet).strip() if ask_override else ''
        if len(reason) < OVERRIDE_MIN_REASON:
            del verdicts[r['id']]
            names = ', '.join(f'#{i}' for i in unmet)
            why = f'未達の条件（{names}）がある' if unmet else '段階2以上または自動判定の条件に continue がない'
            reasons[r['id']] = (f'{why}ため scale を拒否しました。'
                                f'上書きには端末で{OVERRIDE_MIN_REASON}文字以上の理由が必要です')
        else:
            verdict.rule_applied = f'{OVERRIDE_PREFIX} {reason}'


# DBのトリガーが順序に依存するため、この順で挿入する（schema.sql 参照）
INSERT_ORDER = {'continue': 0, 'unmet': 0, 'scale': 1, 'revise': 2, 'kill': 3}


def mark_unmet(conn, approved, verdicts, reasons):
    """合格していた evidence_level 条件が取り消しで未達に戻ったら unmet を記録する。
    合否のどちらでもないとき判定器は何も返さないので、これがないと最新の continue が残り続ける。"""
    if any(v.outcome == 'kill' for v in verdicts.values()):
        return  # kill が出たら残りの条件は判定していない
    for r in approved:
        if r['kind'] == 'evidence_level' and r['id'] not in verdicts and r['id'] not in reasons:
            last = latest_decision(conn, r['id'])
            if last and last['outcome'] == 'continue':
                verdicts[r['id']] = Verdict('unmet', 'evidence_level: 証拠の取り消しで合格ルールを満たさなくなった', [], 'rule')


def decide(conn, hyp_id, ask=None, on_date=None, ask_override=None, skip_unchanged=False):
    """仮説の承認済み条件すべてについて判定器を実行し、decisions に追記する。

    ask は人間判断の入力元（条件, 証拠 → 選択）。None のとき human 条件は拒否として返す。
    ask_override は未達のまま scale するときの理由の入力元（条件, 未達の条件ID → 理由）。None のときは拒否。
    ルールの判定を先に行い、kill が出たら人間には問わない（revise で期限切れの kill を避けられないようにする）。
    revise の後に新しい条件が承認されるまでは continue と scale を記録しない（kill と revise は記録する）。
    置き換え済みの条件は判定しない。
    skip_unchanged は毎日の自動判定用で、最新の判定と同じ結果を記録しない。
    戻り値: 条件ID順の [(条件ID, 種類, Verdict または None, 拒否理由 または None)]
    """
    one(conn, 'SELECT id FROM hypotheses WHERE id=?', (hyp_id,), f'仮説 #{hyp_id}')
    refuse_if_killed(conn, hyp_id)
    rows = conn.execute('SELECT * FROM criteria WHERE hypothesis_id=? ORDER BY id', (hyp_id,)).fetchall()
    approved = [r for r in rows if r['approved_at'] is not None]
    if not approved:
        raise LedgerError(f'仮説 #{hyp_id} に承認済みの条件がありません（未承認 {len(rows)} 件）。判定を拒否します')
    for r in approved:  # 先に全件照合し、1件でも不一致なら何も記録しない
        verify_hash(r)
    superseded = {s[0] for s in conn.execute('SELECT old_criteria_id FROM criteria_supersessions')}
    approved = [r for r in approved if r['id'] not in superseded]
    evidence = [dict(e) for e in conn.execute('SELECT * FROM active_evidence WHERE hypothesis_id=? ORDER BY id', (hyp_id,))]
    day = on_date or today_tokyo()
    verdicts, reasons = {}, {}
    for r in sorted(approved, key=lambda c: c['kind'] == 'human'):
        if any(v.outcome == 'kill' for v in verdicts.values()):
            break
        crit = dict(r, pass_rule=json.loads(r['pass_rule']), kill_rule=json.loads(r['kill_rule']))
        try:
            verdict = JUDGES[r['kind']].evaluate(crit, evidence, day, ask)
            if verdict is not None:
                verdicts[r['id']] = verdict
        except (NeedsHuman, NotImplementedError) as exc:
            reasons[r['id']] = str(exc)
    if revise_pending(conn, hyp_id):
        for crit_id, verdict in list(verdicts.items()):
            if verdict.outcome in ('continue', 'scale'):
                del verdicts[crit_id]
                reasons[crit_id] = f'revise の後です。新しい条件を下書きして承認するまで {verdict.outcome} は記録しません'
    else:
        mark_unmet(conn, approved, verdicts, reasons)
    apply_scale_rule(conn, approved, verdicts, reasons, ask_override)
    if skip_unchanged:
        for crit_id, verdict in list(verdicts.items()):
            last = latest_decision(conn, crit_id)
            if last and last['outcome'] == verdict.outcome:
                del verdicts[crit_id]
    try:
        with conn:
            for crit_id, verdict in sorted(verdicts.items(), key=lambda kv: INSERT_ORDER[kv[1].outcome]):
                conn.execute('''INSERT INTO decisions(hypothesis_id, criteria_id, outcome, rule_applied,
                                decided_by, evidence_ids) VALUES(?,?,?,?,?,?)''',
                             (hyp_id, crit_id, verdict.outcome, verdict.rule_applied, verdict.decided_by,
                              json.dumps(verdict.evidence_ids)))
    except sqlite3.DatabaseError as exc:
        raise LedgerError(f'DBが判定を拒否しました: {exc}')
    return [(r['id'], r['kind'], verdicts.get(r['id']), reasons.get(r['id'])) for r in approved]


def hypothesis_status(conn, hyp_id):
    return one(conn, 'SELECT status FROM hypothesis_status WHERE hypothesis_id=?', (hyp_id,), f'仮説 #{hyp_id}')['status']


def latest_decision(conn, crit_id):
    return conn.execute('SELECT * FROM decisions WHERE criteria_id=? ORDER BY id DESC LIMIT 1', (crit_id,)).fetchone()


def hypotheses_to_judge(conn):
    """自動判定の対象。killed でなく、承認済みの条件がある仮説。[(仮説ID, status)]"""
    return [(r['id'], r['status']) for r in conn.execute(
        '''SELECT h.id, s.status FROM hypotheses h JOIN hypothesis_status s ON s.hypothesis_id=h.id
           WHERE s.status <> 'killed'
             AND EXISTS (SELECT 1 FROM criteria c WHERE c.hypothesis_id=h.id AND c.approved_at IS NOT NULL)
           ORDER BY h.id''')]


# ---------- 表示 ----------
def to_jst(utc_text):
    """保存形式（UTC）を日本時間の表示に変換する。"""
    at = datetime.datetime.strptime(utc_text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    return at.astimezone(TOKYO).strftime('%Y-%m-%d %H:%M JST')


def board(conn):
    lines = ['# 実験台帳ボード', '']
    hyps = conn.execute('''SELECT h.*, g.statement AS goal, s.status, o.statement AS reopens_statement
                           FROM hypotheses h JOIN goals g ON g.id=h.goal_id
                           JOIN hypothesis_status s ON s.hypothesis_id=h.id
                           LEFT JOIN hypotheses o ON o.id=h.reopens_id
                           ORDER BY h.id''').fetchall()
    if not hyps:
        lines.append('（仮説はまだありません）')
    for h in hyps:
        crits = conn.execute('SELECT * FROM criteria WHERE hypothesis_id=? ORDER BY id', (h['id'],)).fetchall()
        approved = [c for c in crits if c['approved_at'] is not None]
        counts = {n: 0 for n in range(1, 6)}
        by_agent = 0
        for e in conn.execute('SELECT strength, recorded_by FROM active_evidence WHERE hypothesis_id=?', (h['id'],)):
            counts[e['strength']] += 1
            by_agent += e['recorded_by'] == 'agent'
        retracted = conn.execute('''SELECT r.evidence_id, r.reason FROM evidence_retractions r
                                    JOIN evidence e ON e.id=r.evidence_id WHERE e.hypothesis_id=? ORDER BY r.id''',
                                 (h['id'],)).fetchall()
        replaced = conn.execute('''SELECT count(*) FROM criteria_supersessions s
                                   JOIN criteria c ON c.id=s.old_criteria_id WHERE c.hypothesis_id=?''',
                                (h['id'],)).fetchone()[0]
        lines += [f"## 仮説 #{h['id']}: {h['statement']}", '',
                  f"- 目標 #{h['goal_id']}: {h['goal']}",
                  *([f"- 再開元: 仮説 #{h['reopens_id']}: {h['reopens_statement']}"] if h['reopens_id'] else []),
                  f"- status: {h['status']}",
                  '- 証拠（段階別件数）: ' + ' / '.join(f'段階{n}: {counts[n]}' for n in range(1, 6))
                  + f'（うちAI記録 {by_agent}）',
                  f'- 取り消し済みの証拠: {len(retracted)} 件',
                  *[f"  - 証拠 #{r['evidence_id']}: {r['reason']}" for r in retracted],
                  f'- 条件の置き換え（期限延長）: {replaced} 回', '']
        if approved:
            lines += ['| 条件 | 種類 | 合格ルール | 中止ルール | 期限 | ハッシュ | 最新の判定 |',
                      '|---|---|---|---|---|---|---|']
            overrides = []
            for c in approved:
                d = latest_decision(conn, c['id'])
                last = f"{d['outcome']}（{d['decided_by']}, {to_jst(d['decided_at'])}）" if d else 'なし'
                moved = conn.execute('SELECT * FROM criteria_supersessions WHERE old_criteria_id=?', (c['id'],)).fetchone()
                if moved:
                    reason = moved['reason'].replace('|', '\\|')
                    last = f"置き換え済み（{reason}）→ #{moved['new_criteria_id']}"
                elif d and d['outcome'] == 'scale' and d['rule_applied'].startswith(OVERRIDE_PREFIX):
                    last += ' 上書き'
                    overrides.append(f"- 上書き（条件 #{c['id']}）: {d['rule_applied'][len(OVERRIDE_PREFIX):].strip()}")
                lines.append(f"| #{c['id']} | {c['kind']} | `{c['pass_rule']}` | `{c['kill_rule']}` | "
                             f"{c['deadline'] or 'なし'} | {c['content_hash'][:8]} | {last} |")
            if overrides:
                lines += ['', *overrides]
        else:
            lines.append('承認済みの条件はありません。')
        drafts = len(crits) - len(approved)
        if drafts:
            lines.append(f'\n未承認の下書き: {drafts} 件（判定には使われません）')
        lines.append('')
    return '\n'.join(lines)


# ---------- 端末での入力 ----------
def require_tty(action):
    if not sys.stdin.isatty():
        raise LedgerError(f'{action} は端末（TTY）からの操作が必要です。標準入力が端末ではないため拒否しました')


def write_out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def ask_on_tty(criteria, evidence):
    write_out(f"\n人間判断：条件 #{criteria['id']}（human）\n")
    prompt = criteria['pass_rule'].get('prompt')
    if prompt:
        write_out(f'  観点: {prompt}\n')
    for e in evidence:
        write_out(f"  証拠 #{e['id']} 段階{e['strength']} {e['source_type']} ({e['recorded_by']}): {e['summary']}\n")
    for _ in range(3):
        write_out('判定を入力してください（continue / kill / scale / revise）: ')
        choice = sys.stdin.readline().strip()
        if choice in OUTCOMES:
            return choice
        write_out('入力が選択肢と一致しません。\n')
    raise LedgerError('人間判断の入力が3回とも不正だったため、記録しませんでした')


def ask_override_on_tty(criteria, unmet):
    names = ', '.join(f'#{i}' for i in unmet)
    why = f'未達の条件（{names}）があります' if unmet else '段階2以上または自動判定の条件に continue がありません'
    write_out(f"条件 #{criteria['id']} の scale：{why}。\n"
              f'上書きする場合は理由を{OVERRIDE_MIN_REASON}文字以上で入力してください（やめる場合は空のままEnter）: ')
    return sys.stdin.readline()


# ---------- CLI ----------
def build_parser():
    p = argparse.ArgumentParser(prog='ledger.py', description='実験台帳 v1a')
    p.add_argument('--db', default=str(DEFAULT_DB), help='SQLiteファイル（既定: ledger.sqlite）')
    sub = p.add_subparsers(dest='group', required=True)

    goal = sub.add_parser('goal').add_subparsers(dest='action', required=True)
    g = goal.add_parser('add')
    g.add_argument('statement')
    g.add_argument('--constraints')
    goal.add_parser('list')

    hyp = sub.add_parser('hyp').add_subparsers(dest='action', required=True)
    h = hyp.add_parser('add')
    origin = h.add_mutually_exclusive_group(required=True)
    origin.add_argument('--goal', type=int)
    origin.add_argument('--reopens', type=int, help='killed の仮説を新しい仮説として作り直す（文を省略すると元の文を使う）')
    h.add_argument('statement', nargs='?')
    hyp.add_parser('list')

    crit = sub.add_parser('crit').add_subparsers(dest='action', required=True)
    c = crit.add_parser('draft')
    c.add_argument('--hyp', type=int, required=True)
    c.add_argument('--kind', required=True, choices=sorted(JUDGES))
    c.add_argument('--pass', dest='pass_rule', required=True)
    c.add_argument('--kill', dest='kill_rule', help='省略すると evidence_level には {"on_deadline_without_pass":true} を入れる')
    c.add_argument('--deadline')
    c.add_argument('--budget-note')
    a = crit.add_parser('approve')
    a.add_argument('id', type=int)
    a.add_argument('--supersedes', type=int, metavar='OLD', help='最新判定が revise のとき、この条件で旧条件を置き換える（理由の入力あり）')

    ev = sub.add_parser('ev').add_subparsers(dest='action')  # 引数なしの ev は対話形式
    e = ev.add_parser('add')
    e.add_argument('--hyp', type=int, required=True)
    e.add_argument('--source-type', required=True,
                   choices=['public_web', 'interview', 'observation', 'usage_log', 'payment', 'test_result'])
    e.add_argument('--ref', required=True)
    e.add_argument('--strength', type=int, required=True, choices=range(1, 6))
    e.add_argument('--summary', required=True)
    e.add_argument('--collected-at')
    im = ev.add_parser('import')
    im.add_argument('file')
    rt = ev.add_parser('retract')
    rt.add_argument('id', type=int)

    d = sub.add_parser('decide')
    d.add_argument('--hyp', type=int, required=True)
    sub.add_parser('board')
    i = sub.add_parser('ingest')
    i.add_argument('--inbox', default=str(DEFAULT_INBOX), help='取り込み元のフォルダ（既定: inbox/）')

    box = sub.add_parser('inbox').add_subparsers(dest='action', required=True)
    bi = box.add_parser('ingest', help='受信箱の候補を段階1・AI記録として取り込む')
    bi.add_argument('--dir', help=f'受信箱（既定: config の inbox_dir、なければ {DEFAULT_INBOX_DIR}）')
    box.add_parser('ls', help='取り込みの履歴')
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        conn = connect(args.db)
    except LedgerError as exc:
        sys.stderr.write(f'拒否: {exc}\n')
        return 2
    try:
        key = (args.group, getattr(args, 'action', None))
        if key == ('goal', 'add'):
            print(f'目標 #{add_goal(conn, args.statement, args.constraints)} を登録しました')
        elif key == ('goal', 'list'):
            for r in conn.execute('SELECT * FROM goals ORDER BY id'):
                print(f"#{r['id']} {r['statement']}" + (f"（制約: {r['constraints']}）" if r['constraints'] else ''))
        elif key == ('hyp', 'add'):
            if args.reopens is not None:
                print(f'仮説 #{reopen_hypothesis(conn, args.reopens, args.statement)} を登録しました（再開元: #{args.reopens}）')
            elif not args.statement:
                raise LedgerError('仮説の文を指定してください')
            else:
                print(f'仮説 #{add_hypothesis(conn, args.goal, args.statement)} を登録しました')
        elif key == ('hyp', 'list'):
            for r in conn.execute('''SELECT h.*, s.status FROM hypotheses h
                                     JOIN hypothesis_status s ON s.hypothesis_id=h.id ORDER BY h.id'''):
                origin = f"（再開元: #{r['reopens_id']}）" if r['reopens_id'] else ''
                print(f"#{r['id']} [目標 #{r['goal_id']}] {r['status']}: {r['statement']}{origin}")
        elif key == ('crit', 'draft'):
            cid = draft_criteria(conn, args.hyp, args.kind, args.pass_rule, args.kill_rule, args.deadline, args.budget_note)
            if args.kind == 'evidence_level' and args.kill_rule is None:
                print(f'kill_rule の指定がないので {DEFAULT_KILL_RULE} を入れました')
            print(f'条件 #{cid} を下書きしました（未承認）。承認: python3 ledger.py --db {shlex.quote(args.db)} crit approve {cid}')
        elif key == ('crit', 'approve'):
            require_tty('条件の承認')
            digest = approve_criteria(conn, args.id, sys.stdin.readline, write_out, args.supersedes)
            print(f'条件 #{args.id} を承認しました（approved_by=hiro, content_hash={digest}）')
            if args.supersedes is not None:
                print(f'条件 #{args.supersedes} を置き換え済みにしました')
        elif key == ('ev', 'add'):
            require_tty('証拠の記録')
            eid = add_evidence(conn, args.hyp, args.source_type, args.ref, args.strength, args.summary, 'hiro',
                               args.collected_at)
            print(f'証拠 #{eid} を記録しました（段階{args.strength}, hiro）')
        elif key == ('ev', None):
            require_tty('証拠の記録')
            eid, hyp_id, strength = add_evidence_interactive(conn, sys.stdin.readline, write_out)
            print(f'証拠 #{eid} を記録しました（仮説 #{hyp_id}、段階{strength}）')
        elif key == ('ev', 'import'):
            require_tty('証拠の取り込み')
            ids = import_evidence(conn, args.file, sys.stdin.readline, write_out)
            print(f'{len(ids)} 件を記録しました（証拠 #{ids[0]}〜#{ids[-1]}）')
        elif key == ('ev', 'retract'):
            require_tty('証拠の取り消し')
            write_out(f'取り消しの理由を{RETRACT_MIN_REASON}文字以上で入力してください: ')
            retract_evidence(conn, args.id, sys.stdin.readline(), 'tty')
            print(f'証拠 #{args.id} を取り消しました')
        elif args.group == 'decide':
            tty = sys.stdin.isatty()
            results = decide(conn, args.hyp, ask_on_tty if tty else None,
                             ask_override=ask_override_on_tty if tty else None)
            refused = False
            for crit_id, kind, verdict, reason in results:
                if reason:
                    refused = True
                    print(f'条件 #{crit_id}（{kind}）: 拒否 — {reason}')
                elif verdict is None and kind == 'human':
                    print(f'条件 #{crit_id}（{kind}）: 判定なし（他の条件の kill で中止が確定したため、問いません。revise も受け付けません）')
                elif verdict is None:
                    print(f'条件 #{crit_id}（{kind}）: 判定なし（合格・中止のどちらにも該当せず、記録しません）')
                else:
                    print(f'条件 #{crit_id}（{kind}）: {verdict.outcome} を記録 — {verdict.rule_applied}')
            print(f'仮説 #{args.hyp} の status: {hypothesis_status(conn, args.hyp)}')
            return 2 if refused else 0
        elif args.group == 'ingest':
            results = ingest(conn, args.inbox)
            for name, eid, reason in results:
                if reason:
                    print(f'{name}: 拒否 — {reason}')
                else:
                    print(f'{name}: 証拠 #{eid} を記録しました（段階1, agent, public_web）')
            if not results:
                print('取り込むファイルはありません')
            return 2 if any(reason for _, _, reason in results) else 0
        elif key == ('inbox', 'ingest'):
            try:
                run = inbox_ingest(conn, args.dir or inbox_dir_from_config(), Path(args.db).resolve().parent)
            except InboxBusy as exc:
                print(exc)
                return 0
            print(' / '.join(f'{status} {n}' for status, n in run.counts.items()))
            for name, reason in run.rejections:
                print(f'拒否: {printable(name)}: {printable(reason)}')
            for name, reason in run.undeleted:
                print(f'受信箱から削除できませんでした: {printable(name)}（{printable(reason)}）')
            return 2 if run.rejections or run.undeleted else 0
        elif key == ('inbox', 'ls'):
            counts, recent = inbox_history(conn)
            print(' / '.join(f'{status} {n}' for status, n in counts.items()))
            if recent:
                print(f'直近の拒否（{len(recent)}件）:')
            for r in recent:
                print(f"  {to_jst(r['received_at'])} {printable(r['file_name'])}: {printable(r['reason'])}")
        elif args.group == 'board':
            print(board(conn))
        return 0
    except LedgerError as exc:
        sys.stderr.write(f'拒否: {exc}\n')
        return 2
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
