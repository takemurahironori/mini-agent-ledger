#!/usr/bin/env python3
"""毎日の自動判定。ルールの判定器だけを実行し（human は問わない）、結果が変わった仮説だけを Discord へ通知する。

通知は送信のみ。失敗しても判定の記録は残す。トークンは通知する内容があるときだけ読む。
"""
import json
import sys
import urllib.request

import ledger
from discord_config import LOG_DIR, ConfigError, append_log, load_config, read_token

LOG_PATH = LOG_DIR / 'daily.log'
API_URL = 'https://discord.com/api/v10/channels/{}/messages'
DISCORD_MESSAGE_MAX = 2000


def judge_all(conn, log_path=LOG_PATH):
    """全仮説を判定する。戻り値は (変化のあった仮説の通知文のリスト, エラーがあったか)。"""
    changes, failed = [], False
    for hyp_id, before in ledger.hypotheses_to_judge(conn):
        try:
            results = ledger.decide(conn, hyp_id, skip_unchanged=True)
        except ledger.LedgerError as exc:  # 改ざんの疑いなど。他の仮説の判定は続ける
            append_log(log_path, f'hyp={hyp_id}', f'error:{type(exc).__name__}')
            failed = True
            continue
        recorded = [(crit_id, verdict) for crit_id, _, verdict, _ in results if verdict is not None]
        if not recorded:
            continue
        after = ledger.hypothesis_status(conn, hyp_id)
        append_log(log_path, f'hyp={hyp_id}', f'{before}->{after}',
                   ','.join(f'{crit_id}:{verdict.outcome}' for crit_id, verdict in recorded))
        lines = [f'仮説 #{hyp_id}: {before} → {after}']
        lines += [f'- 条件 #{crit_id}: {verdict.outcome}（{verdict.rule_applied}）' for crit_id, verdict in recorded]
        changes.append('\n'.join(lines)[:DISCORD_MESSAGE_MAX])
    return changes, failed


def notify_all(changes, send, log_path=LOG_PATH):
    """1件ずつ送る。失敗しても記録済みの判定には影響しない。戻り値は全件送れたか。"""
    ok = True
    for text in changes:
        try:
            send(text)
        except Exception as exc:  # 例外の本文は書かない
            append_log(log_path, f'notify_failed:{type(exc).__name__}')
            ok = False
    return ok


def run(conn, make_sender, log_path=LOG_PATH):
    """make_sender() は通知があるときだけ呼ばれ、送信関数を返す。"""
    changes, failed = judge_all(conn, log_path)
    if not changes:
        return not failed
    try:
        send = make_sender()
    except ConfigError as exc:
        append_log(log_path, f'notify_failed:{type(exc).__name__}')
        return False
    return notify_all(changes, send, log_path) and not failed


def discord_sender(channel_id):
    token = read_token()

    def send(text):
        body = json.dumps({'content': text, 'allowed_mentions': {'parse': []}}).encode('utf-8')
        request = urllib.request.Request(API_URL.format(channel_id), data=body, method='POST', headers={
            'Authorization': f'Bot {token}', 'Content-Type': 'application/json',
            'User-Agent': 'DiscordBot (https://example.invalid/taneki-ledger, 1.0)'})
        with urllib.request.urlopen(request, timeout=30):
            pass
    return send


def main():
    try:
        config = load_config()
    except ConfigError as exc:
        sys.stderr.write(f'起動を拒否: {exc}\n')
        return 2
    try:
        conn = ledger.connect(config['db_path'])
    except ledger.LedgerError as exc:
        sys.stderr.write(f'拒否: {exc}\n')
        return 2
    try:
        return 0 if run(conn, lambda: discord_sender(config['channel_id'])) else 1
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
