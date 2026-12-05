#!/usr/bin/env python3
"""スマホの Discord から証拠を記録・取り消し・閲覧する bot。

「この入力は Hiro のものだ」の根拠は、Discord が認証した投稿者のユーザーID。
承認・人間判断・条件の置き換えのコマンドは持たない（端末でだけ行う）。
台帳への読み書きは ledger.py の関数を経由する。
"""
import io
import sys
from typing import Optional

import discord
from discord import app_commands

import ledger
from discord_config import LOG_DIR, ConfigError, append_log, load_config, read_token

LOG_PATH = LOG_DIR / 'bot.log'
DENIED_MESSAGE = 'この操作はできません'
RATE_LIMIT_MESSAGE = f'回数制限です（/ev と /retract は合計で1時間に{ledger.DISCORD_WRITES_PER_HOUR}回まで）'
ERROR_MESSAGE = '内部エラーで処理できませんでした。何も記録していない可能性があります。/board で確認してください'
DISCORD_MESSAGE_MAX = 2000
EV_TYPES = ('interview', 'observation', 'usage_log', 'payment', 'public_web')
TYPE_CHOICES = [app_commands.Choice(name=ledger.SOURCE_TYPES[t], value=t) for t in EV_TYPES]
STRENGTH_CHOICES = [app_commands.Choice(name=f'{n} {label}', value=n) for n, label in ledger.STRENGTHS.items()]


class LedgerApp:
    """コマンドの中身。Discord への接続なしで、偽のインタラクションからも呼べる。"""

    def __init__(self, config, log_path=LOG_PATH):
        self.config = config
        self.log_path = log_path

    def allowed(self, interaction):
        return (interaction.user.id == self.config['hiro_user_id']
                and interaction.guild_id == self.config['guild_id']
                and interaction.channel_id == self.config['channel_id'])

    async def deny_if_not_allowed(self, interaction, command):
        if self.allowed(interaction):
            return False
        append_log(self.log_path, f'user={interaction.user.id}', command, 'denied')
        await interaction.response.send_message(DENIED_MESSAGE, ephemeral=True)
        return True

    async def run_write(self, interaction, command, write):
        """確認・回数制限のあと write(conn) を実行する。戻り値 (返信文, ログの結果) を受け取って返信する。"""
        if await self.deny_if_not_allowed(interaction, command):
            return
        conn = None
        try:
            conn = ledger.connect(self.config['db_path'])
            if ledger.discord_writes_last_hour(conn) >= ledger.DISCORD_WRITES_PER_HOUR:
                append_log(self.log_path, interaction.id, command, 'rate_limited')
                await interaction.response.send_message(RATE_LIMIT_MESSAGE, ephemeral=True)
                return
            reply, result = write(conn)
        except ledger.LedgerError as exc:
            # 理由の文は本人にだけ返し、ログには入力由来の文字列を残さない
            append_log(self.log_path, interaction.id, command, 'rejected')
            await interaction.response.send_message(f'拒否: {exc}', ephemeral=True)
            return
        except Exception as exc:
            append_log(self.log_path, interaction.id, command, f'error:{type(exc).__name__}')
            await interaction.response.send_message(ERROR_MESSAGE, ephemeral=True)
            return
        finally:
            if conn is not None:
                conn.close()
        append_log(self.log_path, interaction.id, command, result)
        await interaction.response.send_message(reply)

    async def ev(self, interaction, hypothesis, source_type, strength, summary, ref=None):
        def write(conn):
            eid = ledger.add_discord_evidence(conn, interaction.id, hypothesis, source_type, strength, summary, ref)
            return f'証拠 #{eid} を記録しました（仮説 #{hypothesis}、段階{strength}）', f'ok evidence={eid}'
        await self.run_write(interaction, 'ev', write)

    async def retract(self, interaction, evidence_id, reason):
        def write(conn):
            ledger.retract_evidence(conn, evidence_id, reason, 'discord')
            return f'証拠 #{evidence_id} を取り消しました', f'ok retracted={evidence_id}'
        await self.run_write(interaction, 'retract', write)

    async def board(self, interaction):
        if await self.deny_if_not_allowed(interaction, 'board'):
            return
        try:
            conn = ledger.connect(self.config['db_path'])
            try:
                text = ledger.board(conn)
            finally:
                conn.close()
        except Exception as exc:
            append_log(self.log_path, interaction.id, 'board', f'error:{type(exc).__name__}')
            await interaction.response.send_message(ERROR_MESSAGE, ephemeral=True)
            return
        if len(text) > DISCORD_MESSAGE_MAX:
            append_log(self.log_path, interaction.id, 'board', 'ok attachment')
            await interaction.response.send_message(file=discord.File(io.BytesIO(text.encode('utf-8')), filename='board.md'))
        else:
            append_log(self.log_path, interaction.id, 'board', 'ok text')
            await interaction.response.send_message(text)

    def hypothesis_choices(self, interaction, current):
        """/ev の候補。許可された相手にだけ仮説文を見せる。"""
        if not self.allowed(interaction):
            append_log(self.log_path, f'user={interaction.user.id}', 'ev:autocomplete', 'denied')
            return []
        conn = ledger.connect(self.config['db_path'])
        try:
            rows = ledger.hypotheses_accepting_evidence(conn)
        finally:
            conn.close()
        labels = [(hyp_id, f'#{hyp_id} {statement[:30]}') for hyp_id, statement in rows]
        return [app_commands.Choice(name=label, value=hyp_id) for hyp_id, label in labels if current in label][:25]


def build_tree(client, app):
    """スラッシュコマンドを guild 限定で登録する。global には登録しない。"""
    tree = app_commands.CommandTree(client)
    guild = discord.Object(id=app.config['guild_id'])

    @tree.command(name='ev', description='証拠を記録する', guild=guild)
    @app_commands.describe(hypothesis='仮説', type='証拠の種類', strength='段階', summary='要約（500文字まで）',
                           ref='出典（公開情報はURL必須）')
    @app_commands.choices(type=TYPE_CHOICES, strength=STRENGTH_CHOICES)
    async def ev(interaction: discord.Interaction, hypothesis: int, type: app_commands.Choice[str],
                 strength: app_commands.Choice[int],
                 summary: app_commands.Range[str, 1, ledger.DISCORD_SUMMARY_MAX], ref: Optional[str] = None):
        await app.ev(interaction, hypothesis, type.value, strength.value, summary, ref)

    @ev.autocomplete('hypothesis')
    async def ev_hypothesis(interaction: discord.Interaction, current: str):
        return app.hypothesis_choices(interaction, current)

    @tree.command(name='retract', description='証拠を取り消す', guild=guild)
    @app_commands.describe(evidence_id='証拠の番号', reason='理由（10文字以上）')
    async def retract(interaction: discord.Interaction, evidence_id: int,
                      reason: app_commands.Range[str, ledger.RETRACT_MIN_REASON]):
        await app.retract(interaction, evidence_id, reason)

    @tree.command(name='board', description='現在のボードを表示する', guild=guild)
    async def board(interaction: discord.Interaction):
        await app.board(interaction)

    return tree


class LedgerClient(discord.Client):
    def __init__(self, app):
        # メッセージ本文のインテントは要求しない。AI由来の文字列でメンションを飛ばさない
        super().__init__(intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none())
        self.guild_object = discord.Object(id=app.config['guild_id'])
        self.tree = build_tree(self, app)

    async def setup_hook(self):
        await self.tree.sync(guild=self.guild_object)


def main():
    try:
        config = load_config()
        token = read_token()
    except ConfigError as exc:
        sys.stderr.write(f'起動を拒否: {exc}\n')
        return 2
    # log_handler=None：discord.py のログを出力先に流さない
    LedgerClient(LedgerApp(config)).run(token, log_handler=None)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
