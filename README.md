# 実験台帳 v1a

事業の仮説を「合格条件を先に固定 → 証拠を集める → 事前に決めたルールで判定」で管理する台帳です。
本体（`ledger.py`）はPython 3の標準ライブラリとSQLiteだけで動きます。Discord bot だけ `.venv/` の discord.py を使います。AIの呼び出しはしません。

- 承認済みの合格条件は変更・削除できません（DBのトリガー）。
- 証拠と判定は追記だけです。証拠をなかったことにするときは取り消しを追記します（行は残ります）。
- AI（`ingest`）が記録できる証拠は段階1までです（DBのCHECK）。
- 条件の承認、人間判断、条件の置き換えは端末からだけ行えます。Discord からはできません。
- status は保存しません。判定の記録から毎回導き出します（VIEW `hypothesis_status`）。

証拠の段階：1 公開情報で語られている／2 自分から困りごとを話した／3 代替手段に時間やお金を使っている／4 試作品を繰り返し使う／5 支払い・予約・購入意向

## 練習：架空の仮説を1件、一周する

本番の台帳（`ledger.sqlite`）は記録を消せません。練習は `demo.sqlite` で行います。古い版の `demo.sqlite` は開けないので、最初に消します。

ブロックごとに貼り付けてください。入力を待つコマンドはブロックの最後に置いてあります。

```bash
cd ~/mini-agent-ledger
rm -f demo.sqlite
alias L='python3 ledger.py --db demo.sqlite'
L goal add "架空：町のパン屋の売れ残りを減らす" --constraints "外部公開しない"
L hyp add --goal 1 "架空：店主は閉店前の値引き判断に毎日迷っている"
L crit draft --hyp 1 --kind evidence_level --pass '{"min_level":2,"min_count":3}' --deadline 2099-12-31
```

条件を承認します。全文を確認して `y` を入力してください。

```bash
L crit approve 1
```

証拠を3件記録し、AIの証拠も1件取り込みます。

```bash
L ev add --hyp 1 --source-type interview --ref "架空面談A" --strength 2 --summary "架空：自分から迷いを話した"
L ev add --hyp 1 --source-type interview --ref "架空面談B" --strength 3 --summary "架空：値引き表を自作して使っている"
L ev add --hyp 1 --source-type observation --ref "架空観察C" --strength 2 --summary "架空：閉店前に何度も棚を見直していた"
echo '{"hypothesis_id":1,"source_ref":"https://example.com/fictional","summary":"架空：掲示板で値引きの迷いが語られている"}' > inbox/demo.json
L ingest
```

判定します。status が continued になります。

```bash
L decide --hyp 1
```

```bash
L board
```

### 対話形式で記録する

番号を選び、要約と出典を入力します。

```bash
L ev
```

### まとめて記録する

1件を1行で書きます。空行は無視します。書式違反の行が1つでもあれば1件も記録しません。要約の中には ` | ` を書けますが、出典の中には書けません。

```bash
cat > demo-import.md <<'END'
- hyp: 1 | type: interview | strength: 2 | ref: 架空面談D | summary: 架空：自分から廃棄の話をした
- hyp: 1 | type: public_web | strength: 1 | ref: https://example.com/fictional2 | summary: 架空：別の掲示板の投稿
END
```

一覧を確認して `y` を入力してください。

```bash
L ev import demo-import.md
```

### 取り消す

理由を10文字以上で入力します。過去の判定は変わらず、次の `decide` から数えなくなります。

```bash
L ev retract 1
```

### 人間判断の条件を足す

```bash
L crit draft --hyp 1 --kind human --pass '{"prompt":"続ける価値があるか"}'
```

```bash
L crit approve 2
```

continue / kill / scale / revise から選びます。

```bash
L decide --hyp 1
```

## コマンド

| コマンド | 内容 |
| --- | --- |
| `goal add "文" [--constraints "..."]` / `goal list` | 目標 |
| `hyp add --goal ID "文"` / `hyp list` | 仮説 |
| `hyp add --reopens 旧ID ["文"]` | killed の仮説を新しい仮説として作り直す。目標は引き継ぎ、条件と証拠は引き継がない。文を省略すると元の文を使う |
| `crit draft --hyp ID --kind evidence_level\|human --pass JSON [--kill JSON] [--deadline YYYY-MM-DD] [--budget-note "..."]` | 条件の下書き（未承認）。evidence_level は kill_rule と期限が必須。`--kill` を省略すると `{"on_deadline_without_pass":true}` が入る |
| `crit approve ID` | 承認（端末で実行。全文を見て `y`） |
| `crit approve NEW --supersedes OLD` | 承認と同時に旧条件を置き換える（端末で実行。`y` と理由20文字以上の入力） |
| `ev` | 対話形式で証拠を記録（端末で実行） |
| `ev add --hyp ID --source-type 種類 --ref 出典 --strength 1-5 --summary "..." [--collected-at 日時]` | 証拠（追記のみ。端末で実行）。記録者は常に hiro |
| `ev import FILE` | Markdownからまとめて記録（端末で実行。一覧を見て `y`） |
| `ev retract ID` | 証拠の取り消し（端末で実行。理由10文字以上。1件につき1回） |
| `decide --hyp ID` | 承認済みの条件すべてを判定して追記 |
| `board` | 仮説ごとの状況をMarkdownで出力（時刻は日本時間） |
| `ingest` | `inbox/*.json` を段階1の証拠として取り込む（下記） |

## 判定の規則

- evidence_level：合格すると continue、期限切れで kill_rule に該当すると kill、どちらでもなければ記録しません。scale は出しません。
  - 数えるのは `min_level` 以上の証拠を、出典の重複を除いた件数です。URLはスキームとホストの小文字化、末尾スラッシュ、フラグメント、`utm_*` の除去をして比べます。URLでない出典は文字列のまま比べます。Discord の記録は `discord:<id> | ` を除いた出典で比べます。出典なしの Discord の記録は投稿ごとに別の証拠です。
  - 数えるのは、台帳が記録した時刻（`recorded_at`）が期限内（日本時間で期限日の終わりまで）の証拠だけです。期限後の証拠は記録できますが、その条件の判定には使いません。自己申告の `collected_at` は判定に使いません。
  - 取り消された証拠は数えません。合格していた条件が取り消しで未達になると、次の `decide` で `unmet` を記録します（期限切れなら kill）。
  - `--pass` に任意で `"min_distinct_domains":N` を指定すると、数えた証拠の異なるドメインもN以上必要です。`www.` は同じドメインとして扱い、URLでない出典は数えません。
- human：端末で選んだ結果を記録します。ルールの判定で kill が出たときは問わず、revise も受け付けません。
- 期限は日本時間の日付で扱い、期限日の終わりまでは期限内です。
- 判定のたびに条件の内容を承認時のハッシュと照合し、不一致なら拒否します。
- 拒否されたときは終了コード2で理由を出します。

status（上から順に判定）：

| status | 条件 |
| --- | --- |
| `killed` | 承認済み条件の最新の判定に kill がある |
| `revised` | human 条件の最新の判定に revise がある |
| `scaled` | human 条件の最新の判定が scale で、上書きの記録がある。または他の条件がすべて continue で、段階2以上の evidence_level 条件（将来は test_pass / metric_threshold も）が1つ以上ある |
| `continued` | 承認済み条件の最新の判定がすべて continue |
| `open` | それ以外（`unmet` を含む） |

- **scale**：置き換えられていない他の条件がすべて continue で、そのうち少なくとも1つが段階2以上の evidence_level 条件（将来は test_pass / metric_threshold も）のときだけ通ります。満たさないときは端末で理由（20文字以上）を求め、`rule_applied` に `override:` を付けて記録します。ボードには「上書き」と出ます。
- **revise**：ルールの判定で kill が出ていなければ受け付けます。その後は、新しく下書きして承認した条件ができるまで continue と scale を記録しません。kill と revise は記録します。期限切れの kill はこの間も判定します。revise より前に作った下書きを承認しても解除されません。
- **killed**：`decide` を拒否します（証拠の追加はできます）。revise も受け付けません。再開は `hyp add --reopens` です。
- **置き換え（`--supersedes`）**：OLD と NEW が同じ仮説で、OLD が承認済みかつ未置き換えで期限内（期限日を含む）、仮説の最新判定が revise、NEW が revise の後の下書きであることが条件です。期限を過ぎた OLD は置き換えられないので、先に `decide` で判定します。置き換え済みの条件は判定も status の計算もされず、ボードに「置き換え済み（理由）」と出ます。回数は仮説ごとにボードに出ます。記録は追記のみです。

## AI用の取り込み口（`ingest`）

`inbox/` に次の形式のJSONファイルを置いて `python3 ledger.py ingest` を実行します。

```json
{"hypothesis_id": 1, "source_ref": "https://example.com/fictional", "summary": "架空：掲示板の投稿"}
```

- `recorded_by='agent'`、`channel='ingest'`、`strength=1`、`source_type='public_web'` を強制します。JSONに他のキーがあっても読みません。
- 処理したファイルは `inbox/done/` に移します。
- 不正なファイル（URLでない、仮説がない、制御文字を含むなど）は記録せず `inbox/` に残し、終了コード2を返します。

## Discord bot の準備

スマホから `/ev`（記録）、`/retract`（取り消し）、`/board`（閲覧）を使えるようにします。Hiro のユーザーID、指定のサーバー、指定のチャンネルからの操作だけを受け付けます。

### 1. ライブラリの導入

```bash
cd ~/mini-agent-ledger
python3 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary :all: --index-url https://pypi.org/simple -r requirements.txt
```

### 2. Discord 側の準備

1. Discord の開発者ポータルでアプリケーションと bot を作ります。Privileged Gateway Intents はすべて OFF のままにします。
2. OAuth2 の URL Generator で、スコープ `bot` と `applications.commands`、権限 View Channels / Send Messages / Attach Files を選び、自分のサーバーに招待します。
3. 非公開のチャンネルを作ります（返信は同じチャンネルの全員に見えます）。
4. 開発者モードをONにして、自分のユーザーID、サーバーID、チャンネルIDをコピーします。

### 3. トークンをキーチェーンに登録する

次のコマンドはトークンの入力を求めます。コマンドの引数やファイルには書かないでください。

```bash
security add-generic-password -s taneki-ledger-discord -a hiro -w
```

### 4. 設定ファイル

`config.local.json` を作ります（git管理外）。値が1つでも欠けていれば起動しません。`db_path` のファイルがないときも起動しません。最初の確認は `demo.sqlite` で行ってください。

```json
{
  "hiro_user_id": 123456789012345678,
  "guild_id": 123456789012345678,
  "channel_id": 123456789012345678,
  "db_path": "demo.sqlite"
}
```

### 5. 起動（tmux）

Macにログインしている端末で実行します（キーチェーンのロックが解除されている必要があります）。

```bash
tmux new-session -d -s ledger-bot '.venv/bin/python3 discord_bot.py 2>> logs/bot.stderr.log'
```

止めるとき：

```bash
tmux kill-session -t ledger-bot
```

### 6. スマホでの初回確認

1. `/board` がボードを返す。
2. `/ev` の hypothesis に候補が出る。架空の内容で1件記録し、「証拠 #N を記録しました」と返る。
3. `/retract` でその証拠を取り消し、`/board` に取り消しの理由が出る。
4. 別のチャンネルで `/board` を実行して「この操作はできません」と本人だけに見える。
5. `logs/bot.log` に時刻・interaction id・コマンド・結果だけが出ている。

確認できたら、`db_path` を本番の `ledger.sqlite` に変えて bot を起動し直します。`ledger.sqlite` は `python3 ledger.py goal add ...` で作られます。

### コマンドの内容

| コマンド | 内容 |
| --- | --- |
| `/ev hypothesis type strength summary [ref]` | 証拠を記録。`recorded_by=hiro`、`channel=discord`、`source_ref` は `discord:<interaction id>`（ref があれば ` \| <ref>` を付ける）。公開情報はURL必須。要約は500文字まで、改行は ` / ` に置き換え、制御文字は拒否 |
| `/retract evidence_id reason` | 証拠の取り消し。理由10文字以上。1件につき1回 |
| `/board` | ボードを返す。2000文字を超えるときは `board.md` の添付 |

`/ev` と `/retract` は合計で1時間に30回までです。Discord からの承認、人間判断、条件の置き換えはできません。

## 毎日の自動判定

`daily_decide.py` がルールの判定器だけを実行します。人間判断は問いません。最新の判定と同じ結果は記録せず、新しく記録した仮説だけをチャンネルへ通知します。通知に失敗しても判定の記録は残り、`logs/daily.log` に失敗が残ります。

launchd の設定は `launchd/com.taneki.ledger.daily.plist` です（毎日7:00、Macの現地時間）。次のコマンドで配置します。

```bash
cp launchd/com.taneki.ledger.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.taneki.ledger.daily.plist
```

すぐに1回試す場合（結果は `logs/daily.log` と `logs/daily.launchd.log`）：

```bash
launchctl kickstart gui/$(id -u)/com.taneki.ledger.daily
```

外す場合：

```bash
launchctl bootout gui/$(id -u)/com.taneki.ledger.daily
rm ~/Library/LaunchAgents/com.taneki.ledger.daily.plist
```

ログアウト中は実行されません。スリープ中だった場合は復帰後に実行されます。

## 台帳の写し（agent 側の判定役が読む）

`export_snapshot.py` が台帳を読み取り専用（sqlite の `mode=ro`）で開き、JSON の写しを書き出します。agent 側から台帳を書き換える道はありません。写しは読むためだけのものです。

- 中身：`generated_at`（日本時間）、`goals`、`hypotheses`（status 付き）、`criteria`（承認済みかどうか、`content_hash` の先頭8文字、置き換え先）、`evidence`（取り消し済みかどうかと理由）、`verdicts`（条件ごとの最新の判定）。DB に保存された時刻（`created_at` など）は UTC のままです。
- 入れないもの：Discord のトークン・チャンネル ID・ユーザー ID・interaction id（Discord の証拠の出典は `discord:<id> | ` を除いたもの、出典なしなら `null`）、受信箱の記録（`inbox_events`）。`config.local.json` とキーチェーンは読みません。
- 同じフォルダーに一時ファイルを書いてから置き換えます。権限は 644 です。
- DB を開けない（終了コード2）・書き出せない（終了コード1）ときは前の写しを残します。理由は `logs/export.log` に例外の種類だけを書きます。
- 書き出し先のフォルダーが実行ユーザーの持ち物でない、またはグループや他人が書き込めるときは書き出しません（写しの差し替えを防ぐため）。

```bash
python3 export_snapshot.py --db ledger.sqlite --out /Users/Shared/ledger-export/snapshot.json
```

`--db` の既定は `ledger.sqlite`、`--out` の既定は `/Users/Shared/ledger-export/snapshot.json` です。

### 配置（mini で、Hiro のユーザーで実行）

1. 書き出し先のフォルダーを作ります。agent が先に同じ名前のフォルダーを作っていないことを、持ち主の表示で確かめます（持ち主が Hiro でなければ止めて調べてください）。

   ```bash
   mkdir -p /Users/Shared/ledger-export
   chmod 755 /Users/Shared/ledger-export
   ls -ld /Users/Shared/ledger-export
   ```

2. 1回手で実行し、写しができることを確かめます。

   ```bash
   cd ~/mini-agent-ledger
   .venv/bin/python3 export_snapshot.py
   ls -l /Users/Shared/ledger-export/snapshot.json
   ```

   `-rw-r--r--` で、持ち主が Hiro であることを確かめます。

3. launchd に登録します（起動時と15分ごと）。

   ```bash
   cp launchd/com.taneki.ledger.export.plist ~/Library/LaunchAgents/
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.taneki.ledger.export.plist
   ```

   すぐに1回試す場合（結果は `logs/export.log` と `logs/export.launchd.log`）：

   ```bash
   launchctl kickstart gui/$(id -u)/com.taneki.ledger.export
   ```

   外す場合：

   ```bash
   launchctl bootout gui/$(id -u)/com.taneki.ledger.export
   rm ~/Library/LaunchAgents/com.taneki.ledger.export.plist
   ```

### 読めることの確認（mini で、agent のユーザーで実行）

```bash
python3 -c "import json; d=json.load(open('/Users/Shared/ledger-export/snapshot.json')); print(d['generated_at'], len(d['hypotheses']))"
```

ログアウト中は実行されません。`generated_at` が古いときは写しが更新されていません。

## テスト

```bash
.venv/bin/python3 -m unittest
```

Discord には接続せず、キーチェーンも読みません。一時DBは `.tmp/` に作り、終了時に削除します。

## 制約（v1a）

- 端末からの操作という要件は暫定策です。完全な強制は、エージェント専用のmacOSユーザーでの実行（今後の別作業）で行う予定です。
- DBファイルに書き込める者はトリガーを削除できます。
- `test_pass`・`metric_threshold` の判定器は未実装です（条件として登録できません）。
- 以前の形式のDB（`PRAGMA user_version` が5でないもの）は開けません。移行処理はありません。
- 残るリスクの一覧は `REPORT.md` の11章にあります。
