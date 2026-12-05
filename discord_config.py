"""Discord 関連の共通処理（標準ライブラリのみ）。discord_bot.py と daily_decide.py が使う。

トークンは本番起動時にだけキーチェーンから読み、ファイルにもログにも書かない。
"""
import datetime
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / 'config.local.json'
LOG_DIR = HERE / 'logs'
KEYCHAIN_SERVICE = 'taneki-ledger-discord'
ID_KEYS = ('hiro_user_id', 'guild_id', 'channel_id')


class ConfigError(Exception):
    """設定かトークンが使えないので起動しない。"""


def load_config(path=CONFIG_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f'{path} を読めません（{type(exc).__name__}）')
    if not isinstance(data, dict):
        raise ConfigError(f'{path} は JSON object で書きます')
    for key in ID_KEYS:
        if type(data.get(key)) is not int or data[key] <= 0:
            raise ConfigError(f'{key} を正の整数で指定してください')
    if not isinstance(data.get('db_path'), str) or not data['db_path'].strip():
        raise ConfigError('db_path を指定してください')
    db_path = HERE / data['db_path']  # 絶対パスならそのまま
    if not db_path.is_file():  # 打ち間違いで空の台帳を作らない
        raise ConfigError(f'db_path のファイルがありません: {db_path}')
    return {**{key: data[key] for key in ID_KEYS}, 'db_path': str(db_path)}


def read_token():
    """キーチェーンからトークンを読む。失敗の理由に出力を含めない。"""
    result = subprocess.run(['security', 'find-generic-password', '-s', KEYCHAIN_SERVICE, '-w'],
                            capture_output=True, text=True)
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        raise ConfigError(f'キーチェーンからトークンを読めません（サービス名 {KEYCHAIN_SERVICE}）')
    return token


def append_log(path, *fields):
    """1行追記する。呼び出し側は要約の本文やトークンを渡さない。"""
    path = Path(path)
    path.parent.mkdir(exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    with path.open('a', encoding='utf-8') as f:
        f.write(' '.join([stamp, *map(str, fields)]) + '\n')
