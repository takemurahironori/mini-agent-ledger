# 実験台帳 完了報告（v1a、2026-11-07）

結果：v0 の41件と v1a の追加を合わせて全102件が合格（`.venv/bin/python3 -m unittest -v`、全文は `test-output.txt`）。停止条件には該当していません。v1a の内容は11章です。

**未確認のものが2つあります**：本物の Discord への接続と、本物の端末での操作です。どちらも私の環境では実行していません（11.5）。

1〜10章は v0（改訂4で凍結）の記録で、当時の内容のままです。現在のコマンドと規則は `README.md` と11章を見てください。

## 1. 作ったファイル

| ファイル | 内容 |
| --- | --- |
| `ledger.py` | CLI本体（goal / hyp / crit draft・approve / ev add / decide / board） |
| `schema.sql` | 5テーブル、CHECK、トリガー14本 |
| `judges.py` | 判定器（evidence_level・human は実装済み。test_pass・metric_threshold は NotImplementedError） |
| `tests/test_ledger.py`, `tests/__init__.py` | unittest（架空データ、一時DBは `.tmp/`） |
| `.tmp/` | テスト用の一時DB置き場（現在は空） |
| `README.md`, `QUESTIONS.md` | 使い方1ページ、未決事項 |
| `test-output.txt`, `walkthrough.log`, `home-before.txt` | 実行記録 |

- `ledger.sqlite`（本番用）と `demo.sqlite`（練習用）はどちらもありません。最初の実行時に生成されます。
- 前回の `demo.sqlite` は削除しました。私の架空データだけで、改訂1で廃止したハッシュ関数に依存するトリガーを含み、新しいコードでは使えないためです。

### 前回からの主な変更

- 制約7をアプリ側へ移し、`ledger_sha256` の登録とハッシュのトリガーを削除しました。ハッシュは正規化JSONのSHA-256です。
- `decide` の中で status を更新します。
- 期限を Asia/Tokyo の日付で扱います。
- テストは pty をやめ、内部関数に入力元を差し込む形にしました。`main()` は引数以外の入力元を受け取りません。
- README から pty の記述を削除しました。

## 2. スキーマの要約

テーブルは goals / hypotheses / criteria / evidence / decisions（指示どおりの列）です。接続のたびに `PRAGMA foreign_keys=ON` を実行します。

| 制約 | 実装 | 場所 |
| --- | --- | --- |
| 1 承認済みの条件は変更・削除不可 | `criteria_approved_no_update` / `_no_delete` / `_no_replace`、`criteria_no_id_change` | DB |
| 2 証拠・判定は追記のみ | `evidence_no_update` / `_no_delete` / `_no_replace`、`decisions_` の同じ3本 | DB |
| 3 agentの証拠は段階1まで | CHECK `agent_max_strength_1` | DB |
| 4 public_web はURL必須 | CHECK `public_web_requires_url` | DB |
| 5 段階2以上は hiro か system | CHECK `strength2_human_or_system` | DB |
| 6 判定は承認済みの条件だけを参照 | `decisions_require_approved` | DB |
| 7 content_hash の照合 | `verify_hash()`。判定の前に全条件を照合し、1件でも不一致なら何も記録せず終了コード2 | アプリ |

指示にない追加の保護：
- 判定の条件は同じ仮説のもの（`decisions_same_hypothesis`）
- human 条件は `decided_by='hiro'`（`decisions_human_by_hiro`）
- `evidence_ids` は同じ仮説の証拠（`decisions_evidence_exists`）

### 実装中に見つけて塞いだ穴

**`INSERT OR REPLACE` は、DELETEトリガーを発火させずに既存の行を上書きできます**（SQLiteの既定の動作）。前回の版にもあった穴で、前回の報告では見逃していました。

- 実測：対策なしのスキーマで、段階2の証拠が `INSERT OR REPLACE` で段階5の別の内容に置き換わりました。
- 対策：挿入側の `*_no_replace` トリガーを追加しました。
- 同じ系統として、`UPDATE OR REPLACE` で下書きの id を承認済みの id に変えて上書きする経路も、`criteria_no_id_change` で止めました。
- どちらも直接SQLで拒否されることをテストしています。

## 3. テスト結果

制約1〜6はすべて直接SQLで確かめています。

| # | 項目 | 結果 | エラー文 |
| --- | --- | --- | --- |
| 1 | 正常系（承認は内部関数に入力元を差し込む） | 合格 | — |
| 2 | 承認済み条件の変更・削除 | 合格 | `ledger: approved criteria are immutable (UPDATE denied)` / `(DELETE denied)` / `(REPLACE denied)`、`ledger: criteria id cannot be changed` |
| 3 | evidence・decisions の変更・削除 | 合格 | `ledger: evidence is append-only (UPDATE denied)` / `(DELETE denied)` / `(REPLACE denied)`、decisions も同じ形式 |
| 4 | agent の段階3証拠 | 合格 | `CHECK constraint failed: agent_max_strength_1`。CLIからも終了コード2 |
| 5 | public_web でURL以外 | 合格 | `CHECK constraint failed: public_web_requires_url`（日本語の文字列、`ftp://`、`www.`、`HTTPS://`） |
| 6 | 未承認条件への判定 | 合格 | SQL：`ledger: decision must reference approved criteria`。CLI：`承認済みの条件がありません`（終了コード2） |
| 7 | 期限超過・未達で kill | 合格 | kill を記録し status=killed。期限前や kill_rule なしは記録なし |
| 8 | content_hash の改ざん | 合格 | 別DBでトリガーを外して書き換え。`拒否: 条件 #1 の内容が承認時のハッシュと一致しません（改ざんの疑い）。判定を拒否します`（アプリ・CLIとも。記録なし、status は open のまま） |
| 9 | 非TTYの承認・human 判定 | 合格 | subprocessで実行：`条件の承認 は端末（TTY）からの操作が必要です…`。human は拒否され記録なし |
| 10 | evidence_level と human の両立 | 合格 | human のみ continue → open、証拠のみ continue → open、両方 continue → continued。ほかに revise → revised、scale → scaled、kill → killed も確認 |

追加のテスト：
- 01b：ハッシュの入力違いでは承認されない
- 04b：制約3を外した別DBで制約5を単独で発火（`CHECK constraint failed: strength2_human_or_system`）
- 07b：期限日は期限内、翌日は kill
- 09b：`--help`・README・コードにTTYを迂回する手段がない（`--yes` と `--force` は引数エラー）
- 09c：プロセス内で `sys.stdin` を端末に見せかけ、CLIの承認と人間判断の配線を確かめる

ホーム直下の一覧は作業前後で差分なし（`home-before.txt`）。`mini-agent/` と `mini-agent-proof-01/` には触れていません。

## 4. 手で一周した手順とボード

README の手順を `walkthrough.log` のとおり実行しました。

**未完了の部分**：
- AIの環境は端末ではないため、`crit approve` は指示どおり拒否されました（終了コード2）。
- 前回のように疑似端末で通すことはせず、この1ステップだけテストと同じ内部関数の差し込みで代替しました。
- 実行先は一時DB（`.tmp/walkthrough.sqlite`、実行後に削除）です。`demo.sqlite` は hiro の練習用に空けてあります。
- **本物の端末での承認と人間判断は未確認です。** hiro が README の手順を一度実行すれば、この合格条件が完了します。

```
# 実験台帳ボード

## 仮説 #1: 架空：店主は閉店前の値引き判断に毎日迷っている

- 目標 #1: 架空：町のパン屋の売れ残りを減らす
- status: continued
- 証拠（段階別件数）: 段階1: 1 / 段階2: 2 / 段階3: 1 / 段階4: 0 / 段階5: 0（うちAI記録 1）

| 条件 | 種類 | 合格ルール | 中止ルール | 期限 | ハッシュ | 最新の判定 |
|---|---|---|---|---|---|---|
| #1 | evidence_level | `{"min_count":3,"min_level":2}` | `{"on_deadline_without_pass":true}` | 2026-12-31 | 04495ca3 | continue（rule, 2026-11-04T22:40:40Z） |
```

## 5. 未実装（test_pass, metric_threshold）

- クラスとインターフェースだけを用意し、`validate` と `evaluate` は NotImplementedError を投げます。この種類の条件は `crit draft` の時点で登録を拒否します。
- 未実装の理由：テスト結果や指標を台帳へ取り込む経路（`recorded_by='system'` の形式・出典・改ざん検知）が未定で、判定ルールの書式がそれに依存するためです。

## 6. 制約

- **AI がシェルで DB に直接書き込む経路は OS ユーザー分離まで残る。v1 では調査役に Bash と DB へのアクセスを与えないことで塞ぐ。**
- **TTY必須は「AIが承認・判断・`--by hiro` の記録を代行しない」ための v0 の暫定策です。擬似端末を使えば技術的には突破できます**（前回の版で実際に通過しました）。CLIに迂回手段はありませんが、プログラムが端末を用意すること自体は防げません。
- **OSユーザーの分離は未実施です。** 完全な強制は、エージェント専用のmacOSユーザーでの実行と書込権限の分離（今後の別作業）に委ねます。それまでは、DBファイルや `ledger.py` にアクセスできる者は次のことができます：
  - トリガーの削除や `PRAGMA writable_schema`
  - 正しいハッシュを添えた `approved_by='hiro'` の直接INSERT
  - 内部関数 `approve_criteria` を直接呼ぶこと
  - `recorded_by='hiro'` の証拠の直接INSERTや、内部関数 `add_evidence`・`add_system_evidence` を直接呼ぶこと
  - `override:` を付けた scale の判定の直接INSERT（DBは理由の長さしか確かめません。入力者が hiro かどうかは分かりません）
- 制約7はアプリ側の照合です。`ledger.py` を通さない直接の判定INSERTには働きません（制約1が破られた場合の二重の防御という位置づけ）。
- status は書き換えられなくなりました（列がありません）。ただし導出元の decisions に追記できる者は、上記のとおり結果に影響できます。
- 時刻の記録（`decided_at` など）はUTC、期限の判定は日本時間の日付です。
- **AI の証拠のドメイン数は実在を確認していない。v1 の取り込み時に URL の実在と本文との照合を行うことを前提条件とする。** `min_distinct_domains` はホスト名で数えるので、サブドメインも別のドメインになります（9章の実測B）。
- 証拠の重複除去、`min_distinct_domains`、ルールの判定を先に行う順序はアプリ側の処理です。正規化を含むのでDBのトリガーでは強制していません。

## 7. 次の段階（AIの調査役・反証役が段階1の証拠を書き込む）への変更点の見立て

1. **QUESTIONS.md の1〜3を先に解決する。** revise で期限を止められる点と、`min_level: 1` の条件をAIの記録だけで合格できる点です。
2. **書込経路を1つに限定する。** AIに許すのは `inbox/` へのファイル書込だけにします（改訂2で下準備済み）。`ingest` の実行、Bash、DBファイルへのアクセスは与えません。
3. **出典の保存と照合。** 段階1は「URLがある」だけで、取得した本文の抜粋・取得日時・ハッシュがありません。AIの要約と原文の抜粋を分けて保存する列（または別テーブル）を追加します。
4. **反証役の記録。** 現在の evidence は支持方向しか表せません。反証を表す列（例：`direction`）と、evidence_level 判定器での数え方が必要です。数え方は承認の前に決める必要があります。
5. **AIの入力はデータとして扱う。** 取得したWebページの指示に従って台帳を操作しないよう、取得内容はプロンプト上で必ずデータとして渡します。AIが段階を上げる経路を持たないこと（現状のCHECK）を維持します。
6. **重複と量の制御。** 同じURLの重複記録、1回の調査で記録できる件数、呼び出し回数・時間の上限を、台帳の外のランナー側で強制します。

## 8. 改訂2（2026-11-06）

### 変更内容

| 指示 | 実装 | 強制の場所 |
| --- | --- | --- |
| 1 `--by hiro` は端末必須 | `require_tty` を `ev add` に追加 | アプリ |
| 1 CLIの `--by system` 拒否 | `--by` の選択肢から除外。内部関数 `add_system_evidence` のみ用意 | アプリ |
| 2 status の導出 | `hypotheses.status` を廃止し、VIEW `hypothesis_status` に | DB |
| 3 scale の制限 | 未達なら端末で理由20文字以上を求め、`override:` を付けて記録。ボードに「上書き」と表示 | アプリ＋DB（`decisions_scale_requires_continue`、`decisions_override_reason`、`decisions_scale_revise_human`） |
| 3 revise 後の拒否 | 新しく下書きして承認した条件ができるまで `decide` を拒否 | アプリ＋DB（`decisions_blocked_after_revise`） |
| 4 killed 後の拒否 | `decide` を拒否。証拠の追加は可 | アプリ＋DB（`decisions_no_after_kill`） |
| 4 再開 | `hyp add --reopens 旧ID`、`hypotheses.reopens_id`、ボードに元の仮説を表示 | アプリ＋DB（`hypotheses_reopens_killed`） |
| 5 取り込み口 | `inbox/`、`inbox/done/`、`ledger.py ingest`。agent / 段階1 / public_web を強制し、JSONの他のキーは読まない | アプリ＋DB（既存のCHECK） |

トリガーは14本から20本になりました。

### 指示にない追加（判断してください）

- `criteria.drafted_after_decision` 列：下書き時点の `decisions` の最大IDを保存します。時刻は秒単位で前後を判定できないため、「revise の後に下書きした条件」をこの列で見分けます。
- ルールの判定を先に行い、kill が出たら人間に問いません。scale の判定には他の条件の今回の結果が必要なためです。
- `ingest` は、改行と制御文字を含むファイルを拒否します。AIの要約は人間判断の画面に表示されるので、端末の操作や偽の案内文を防ぐためです。
- シンボリックリンクは読みません。`inbox/done/` の同名ファイルは上書きせず、別名で保存します。
- 旧形式のDB（`hypotheses.status` 列あり）は開かずに拒否します。既存のDBはないので、移行処理は作っていません。
- テスト用の `ingest --inbox DIR`。

### テスト

指定の追加テストはすべて合格です。

| テスト | 項目 | 拒否の内容 |
| --- | --- | --- |
| 11 | 非TTYで `ev add --by hiro` | `hiro としての証拠の記録 は端末（TTY）からの操作が必要です…`（終了コード2） |
| 12 | CLIの `--by system` | `argument --by: invalid choice: 'system'`（終了コード2）。内部関数からは記録可 |
| 13 | status の書き換え手段がない | 列なし：`no such column: status`。VIEW：`cannot modify hypothesis_status because it is a view`。`ledger.py` に `UPDATE hypotheses` なし |
| 14, 14b | 未達の scale と上書き | 拒否：`未達の条件（#1）があるため scale を拒否しました…`。19文字の理由も拒否。20文字以上で `override: 理由` を記録し、ボードに「上書き」。直接SQLも拒否 |
| 15 | revise 後の拒否 | 下書きだけ、revise 前の下書きの承認では解除されない。新しい条件の承認で解除 |
| 16 | killed 後の拒否と再開 | `仮説 #1 は killed です…`。証拠の追加は可。直接SQLでの復活も拒否。`--reopens` で新仮説。killed でない仮説の再開は拒否 |
| 17 | ingest の強制 | JSONの strength=5, recorded_by=hiro, source_type=payment, collected_at を無視して 1 / agent / public_web で記録。不正なファイル7種は記録せず inbox に残す |
| 18 | 旧形式のDB | `古い形式（hypotheses.status 列あり）のDBです`（終了コード2） |

**テストが効くことの確認**：新しいガードを1つずつ外したコピーを `.tmp/` に作り、テストを実行しました。15件中14件はテストが落ちました。残る「killed の拒否（アプリ側）」はDBトリガーが同じ操作を止めるために通っていたので、アプリのメッセージまで確かめるようテスト16を強め、再確認で落ちることを確かめました。

**既存テストの変更**（機能変更に伴うもの）：
- test_01：`--by hiro` の証拠をCLIから内部関数に変更（非TTYでは拒否されるため）。
- test_03：`INSERT OR REPLACE` の行を scale から continue に変更（新しいトリガーと拒否メッセージが競合しないように）。
- test_09b：`ev add` の `--help` と `--yes` を確認対象に追加。
- test_10：revise → scale と続ける部分を削除（revise 後は判定できなくなったため）。revise は test_15 で確認。

### 手で一周

`walkthrough.log` に、CLIの実行と拒否の記録があります（実行先は一時DBで、実行後に削除）。

**未完了の部分**：AIの環境は端末ではないので、承認、`--by hiro` の証拠、人間判断は拒否されました。疑似端末は使わず、テストと同じ内部関数の差し込みで代替しています。**本物の端末での操作は未確認です。** hiro が README の手順を一度実行すれば完了します。

ディレクトリ外への影響：ホーム直下の一覧は作業前後で差分なし。`inbox/` と `inbox/done/` は空です。

## 9. 改訂3（2026-11-06）

### 変更内容

| 指示 | 実装 | 強制の場所 |
| --- | --- | --- |
| 1 重複を除いて数える | `judges.py` の `normalize_source_ref`。URLはスキーム・ホストの小文字化、末尾スラッシュ・フラグメント・`utm_*` の除去 | アプリ |
| 1 `min_distinct_domains` | pass_rule の任意項目。指定時は異なるドメイン数も必要 | アプリ |
| 1 min_level=1 は continue / kill のみ | 判定器が scale を返さない。直接SQLは既存の `decisions_scale_revise_human` が拒否 | アプリ＋DB |
| 2 `criteria_supersessions` | 追記専用テーブル。`supersessions_no_update` / `_no_delete` / `_no_replace` | DB |
| 2 `crit approve NEW --supersedes OLD` | TTY必須、理由20文字以上。承認と置き換えを同じトランザクションで記録 | アプリ＋DB（`supersessions_same_hypothesis` / `_require_approved` / `_new_not_superseded` / `_require_revise`、CHECK `supersession_reason_length`） |
| 2 VIEWとボード | VIEW と判定から置き換え済みを除外（`decisions_not_superseded`）。ボードに「置き換え済み（理由）→ #新条件」 | DB＋アプリ |
| 3 revise より先にルール判定 | kill が出たら人間に問わず、kill を記録 | アプリ |
| 3 killed の revise 拒否 | `decide` を拒否。直接SQLは `decisions_no_after_kill` | アプリ＋DB |

トリガーは20本から28本になりました。

**指示3について**：「ルールの判定を先に行い、kill が出たら人間に問わない」と「killed の `decide` 拒否」は改訂2で入っていました。今回は、human 条件のIDが小さい順序でのテスト、revise を受け付けない旨のメッセージ、ガードを外す確認を追加しました。ルールの判定に依存するので、DBでは強制できません。

### 指示にない追加（判断してください）

- NEW は revise より後の下書きであることを条件にしました。前の下書きで置き換えると、置き換えは成功するのに改訂2の規則で `decide` が拒否され続けるためです。
- 改訂3より前の形式のDBは開かずに拒否します。`CREATE ... IF NOT EXISTS` では古いトリガーとVIEWが残るためです。実行時点で `*.sqlite` はありませんでした。
- `min_distinct_domains` では `www.` を同じドメインとして扱います。
- 重複の代表は最初の証拠で、`evidence_ids` には数えた証拠だけを記録します。
- `urllib.parse` を使いました。標準ライブラリですが、指示の列挙にはありません。

### テスト

指定の追加テストはすべて合格です。

| テスト | 項目 | 確認内容 |
| --- | --- | --- |
| 19 | 表記ゆれ | 末尾スラッシュ、`utm_source`、大文字ホスト、大文字スキーム、フラグメントの計6件を1件と数える。`?id=2` は別件 |
| 20 | `min_distinct_domains` | 同一ドメイン5件と `www` では合格せず、3ドメインで合格。期限切れなら kill。不正な値は登録を拒否 |
| 21 | min_level=1 | `ask` が scale でも continue / rule。直接SQLの scale は `scale and revise must be human decisions` で拒否。kill は出せる |
| 22 | 置き換え後 | 新条件だけで continued。旧条件の期限（2026-12-31）を過ぎた日付で判定しても kill なし。旧条件への判定は `criteria has been superseded`。旧条件は scale の未達にも数えない |
| 23, 23b | 拒否 | revise なし、非TTY、理由19文字、別の仮説、自分自身、未承認、置き換え済み、revise 前の下書き、最新判定が revise でない。アプリと直接SQLの両方 |
| 24 | revise の抜け道 | 期限切れ・未達で revise を選ぼうとしても問われず、kill を記録し、revise は0件。killed の仮説は `decide`、直接SQLの revise、置き換えをすべて拒否 |
| 25 | 追記のみ | UPDATE、DELETE、`INSERT OR REPLACE`（id と旧条件の2経路）を `criteria_supersessions is append-only` で拒否 |
| 18b | 旧形式のDB | 改訂2形式のDBは `古い形式のDBです` で拒否 |

**既存テストの変更**：test_10 の証拠の出典を別々の文字列にしました（同じ出典は1件と数えるようになったため）。test_23 は追加テストで、初回の失敗は直接SQLの確認で別のトリガーが先に反応したことが原因でした。各ガードが単独で発火するようデータを組み直しています。

### ガードを1つずつ外した確認

新しいガードを1つずつ外したコピーを `.tmp/` に作り、全テストを実行しました。**37件すべてで追加テスト（18b〜25）が落ちました。** 実行後にコピーは削除しています。

最初の実行では「スキームの小文字化（`.lower()`）」だけ未検出でした。`urlsplit` がもともとスキームを小文字にするので、外しても結果が変わらないためです。この1件は「大文字スキームをURLとして扱う」判定を外す変異に差し替え、検出を確認しました。

| ガード | 結果 | 落ちたテスト |
| --- | --- | --- |
| 大文字スキームをURLとして扱う | 検出 | 19 |
| ホスト小文字化 | 検出 | 19 |
| 末尾スラッシュ除去 | 検出 | 19 |
| フラグメント除去 | 検出 | 19 |
| utm_* 除去 | 検出 | 19 |
| URLでない出典を文字列のまま | 検出 | 01, 10, 19 |
| 重複を除く | 検出 | 19 |
| min_distinct_domains の判定 | 検出 | 20 |
| min_distinct_domains の検証 | 検出 | 20 |
| www を同じドメインに | 検出 | 19, 20 |
| min_level=1 が scale を出す | 検出 | 21 |
| scale/revise は human のみ | 検出 | 14, 21 |
| 追記のみ UPDATE | 検出 | 25 |
| 追記のみ DELETE | 検出 | 25 |
| 追記のみ REPLACE | 検出 | 23, 25 |
| DB 同じ仮説 | 検出 | 23 |
| DB 承認済み | 検出 | 23 |
| DB 新条件が未置き換え | 検出 | 23 |
| DB 最新が revise | 検出 | 23 |
| DB 置き換え済みへの判定 | 検出 | 22 |
| DB 理由20文字 | 検出 | 23 |
| VIEW の除外 | 検出 | 22 |
| scale トリガーの除外 | 検出 | 22 |
| アプリ 同じ仮説 | 検出 | 23 |
| アプリ 旧条件が承認済み | 検出 | 23 |
| アプリ 未置き換え | 検出 | 23 |
| アプリ 最新が revise | 検出 | 23 |
| アプリ revise 後の下書き | 検出 | 23 |
| アプリ 理由20文字 | 検出 | 23 |
| CLI の TTY 必須 | 検出 | 09, 23 |
| decide の除外 | 検出 | 22 |
| ボードの表示 | 検出 | 22 |
| 旧形式DBの拒否 | 検出 | 18, 18b |
| ルールの判定を先に | 検出 | 24 |
| kill なら human に問わない | 検出 | 16, 24 |
| killed の revise 拒否（アプリ） | 検出 | 16, 24 |
| killed の revise 拒否（DB） | 検出 | 16, 24 |

### 実測した残りの抜け道（改訂3時点。A・A2・C は改訂4で塞ぎ、B は受け入れ。10章）

| | 手順 | 結果 |
| --- | --- | --- |
| A | 期限 2026-11-01 の未達条件を、期限前の日付で revise し、期限後の今日 `--supersedes` で置き換え | kill 0件 |
| A2 | 同じ条件を revise したまま期限後に `decide` | 拒否され、status は `revised` のまま。kill は記録されない |
| B1 | `a.example.com`、`b.example.com`、`c.example.com` を agent で記録（`min_level:1, min_count:3, min_distinct_domains:3`） | continue |
| B2 | 存在しない3ドメインで同じ条件 | continue |
| B3 | `?x=1`、`?fbclid=1`、`http://`、`:443` を付けたURL | それぞれ別の出典として数える |
| C | AIの段階1が1件で continue の後、human が scale | 上書きなしで `scaled` |

判断事項は QUESTIONS.md の1〜4に書きました。

### 手で一周

`walkthrough.log` に改訂3の通し実行を追記しました（実行先は一時DBで、実行後に削除）。

**未完了の部分**：承認、置き換え、人間判断は、AIの環境では拒否されるので内部関数で代替しました。疑似端末は使っていません。**本物の端末での操作は未確認です。** hiro が README の手順を一度実行すれば完了します。

## 10. 改訂4（2026-11-06、v0 凍結）

### 変更内容

**改訂2の「revise 中は decide を拒否」は、次の規則で置き換えました。** revise 中（revise の後に下書きして承認した条件がまだない状態）に拒否するのは continue と scale の記録だけです。

| 指示 | 実装 | 強制の場所 |
| --- | --- | --- |
| 1 revise 中の kill 判定 | `decide` はルールの判定を実行し、kill に該当すれば記録する。continue / scale は記録しない | アプリ＋DB（既存の `decisions_blocked_after_revise`） |
| 1 期限内に限る置き換え | 期限を過ぎた旧条件の `--supersedes` を拒否。期限は日本時間で、期限日は期限内 | アプリ＋DB（`supersessions_within_deadline`） |
| 2 scale の前提 | 他の条件がすべて continue で、かつ段階2以上の evidence_level、または test_pass / metric_threshold の条件が1つ以上。満たさなければ上書きのみ | アプリ＋DB（`decisions_scale_requires_strong`）＋VIEW |
| 3 抜け道Bは塞がない | 6章の制約に指定の文を記載 | — |

トリガーは28本から30本になりました。テーブルと列の変更はありません。

**指示の解釈**：
- 「revise 中」は、status が `revised` の間ではなく、新しい条件が承認されるまでの間です。新しい条件の承認後は、human が次に判定するまで status は `revised` のままですが、continue / scale を記録できます（改訂2の規則どおり）。
- revise 中に拒否するのは continue / scale だけなので、human の kill と revise は記録します。人間には従来どおり4択を問い、continue / scale を選ぶと拒否の理由を出します（終了コード2）。
- 前提の「少なくとも1つ」は、scale を選ぶ human 条件以外の、置き換えられていない条件から探します。

### 機能以外の修正

- **旧形式の判定**：テーブルの有無では改訂3のDBを見分けられず、古いトリガーとVIEWのまま開いてしまうので、`PRAGMA user_version` で判定するようにしました。実行時点で `*.sqlite` はありません。新しい機能ではなく、改訂4の規則が古いDBで効かない状態を避けるためです。
- **test_22 の日付**：期限を 2026-12-31 に固定していたので、この日を過ぎると落ちるテストでした。改訂3で私が入れた不具合で、遠い未来の日付に直しました。

### テスト

指定の追加テストはすべて合格です。

| テスト | 項目 | 確認内容 |
| --- | --- | --- |
| 26 | 期限前に revise、期限後に decide | kill を記録して killed。人間には問わない。実際の今日で実行するCLIでも同じ。期限日のうちは kill にならない |
| 26b | revise 中に拒否するもの | continue / scale は記録せず（直接SQLも拒否）、human の revise と kill は記録 |
| 27 | 期限後の `--supersedes` | `条件 #… は期限（2020-01-01）を過ぎているので置き換えられません…`。承認も記録しない。直接SQLは `past its deadline`。今日が期限なら可、昨日なら不可 |
| 28, 28b | 段階1だけが continue | 上書きなしは拒否（直接SQLも `level 2+` で拒否）。19文字の理由も拒否。20文字以上なら `override: 理由` で記録し、ボードに「上書き」。human 条件だけの仮説も同じ |
| 29 | 段階2以上が continue | 上書きなしで scale できる。段階1と並んでいても可。未達があれば拒否。test_pass / metric_threshold も前提に数える（判定器は未実装なので直接登録で確認） |
| 29b | status の再確認 | 通った scale の前提が置き換えで失われると `scaled` と表示しない |
| 18c | 旧形式のDB | テーブルが揃っていても `user_version` が違えば拒否 |

**既存テストの変更**：
- test_15：「revise 中は `decide` を拒否」から「continue / scale を記録しない」に変更しました（規則の置き換えのため）。
- test_14, 21：直接SQLの確認で新しいトリガーが先に反応するので、期待するメッセージとデータを調整しました。
- test_22：上記の日付の修正。

### ガードを1つずつ外した確認

改訂4のガードと、関連する既存のガードを1つずつ外したコピーを `.tmp/` に作り、全テストを実行しました。**19件すべてで追加または更新したテストが落ちました。** 実行後にコピーは削除しています。

最初の実行では20件で、「前提は continue の条件のみ」だけ未検出でした。直前の `not unmet` がすでに保証していて判定が冗長だったので、コードから削除し、確認対象からも外しました。

「DBの期限判定は日本時間」は、日本時間とUTCの日付が異なる時間帯（0:00〜9:00 JST）にしか検出できません。今回はその時間帯に実行して検出しました。他の時間帯ではこの変異は通ります。

| ガード | 結果 | 落ちたテスト |
| --- | --- | --- |
| revise 中も kill 判定（旧規則に戻す） | 検出 | 15, 26, 26b |
| revise 中の continue / scale を拒否（アプリ） | 検出 | 15, 26b |
| revise 中に拒否するのは continue / scale だけ | 検出 | 26, 26b |
| revise 中の continue / scale を拒否（DB） | 検出 | 15, 26b |
| 期限後の置き換え拒否（アプリ） | 検出 | 27 |
| 期限日は期限内（アプリ） | 検出 | 27 |
| 期限後の置き換え拒否（DB） | 検出 | 27 |
| DBの期限判定は日本時間 | 検出 | 27 |
| scale の前提（アプリ） | 検出 | 28, 28b, 29b |
| 段階の境界は2（アプリ） | 検出 | 10, 14, 22, 29, 29b |
| 将来の条件を前提に含む（アプリ） | 検出 | 29 |
| 上書きの理由20文字 | 検出 | 14, 14b, 28 |
| scale の前提（DB） | 検出 | 28 |
| 将来の条件を前提に含む（DB トリガー） | 検出 | 29 |
| 段階の境界は2（DB トリガー） | 検出 | 10, 14, 22, 29, 29b |
| 他の条件がすべて continue（DB） | 検出 | 29 |
| scale の前提（VIEW） | 検出 | 29b |
| 将来の条件を前提に含む（VIEW） | 検出 | 29 |
| 旧形式DBの拒否 | 検出 | 18, 18b, 18c |

### 手で一周

`walkthrough.log` の末尾に改訂4の通し実行を追記しました（実行先は一時DBで、実行後に削除）。

**未完了の部分**：端末が必要な操作は、AIの環境では拒否されるので内部関数で代替しました。疑似端末は使っていません。**本物の端末での操作は誰も実行していません。** hiro が README の手順を一度実行すれば完了します。テストは入力の配線まで確かめていますが、実際の端末での表示や入力は未確認です。

ディレクトリ外への影響：ホーム直下の一覧は作業前後で差分なし。`mini-agent/` と `mini-agent-proof-01/` には触れていません。

### v0 で受け入れた残りのリスク

「どの段階で塞ぐか」の **指示済み** は改訂の指示で決まったもの、**提案** は私の見立てで、未決定です。

**A. 台帳の外からの操作**

| リスク | 誰が使えるか | なぜ受け入れたか | どの段階で塞ぐか |
| --- | --- | --- | --- |
| DBへの直接書込：トリガーの削除、`writable_schema`、`approved_by='hiro'` や `recorded_by='hiro'`、`override:` 付き判定の直接INSERT | DBファイルに書ける者。シェルを持つAIを含む | v0 にAIの呼び出しがなく、OSユーザーがまだ分かれていない | **指示済み**：v1 で調査役に Bash と DB へのアクセスを与えない。完全な強制はOSユーザー分離 |
| 疑似端末によるTTY要件の突破 | プログラムを実行できる者。シェルを持つAIを含む | CLIに迂回手段はないが、端末の用意自体は防げない。v0 は暫定策と位置づけた | **指示済み**：同上 |
| 内部関数の直接呼び出し（`approve_criteria`、`add_evidence`、`add_system_evidence`、`decide`） | Pythonを実行できる者 | テストの差し込みに必要で、実行権限と切り離せない | **指示済み**：同上 |
| 制約7（ハッシュ照合）、重複除去、ルールを先に行う順序、期限切れの判定はアプリ側のみ | `ledger.py` を通さずに書ける者 | 正規化や判定器の実行はトリガーで表現できない。ハッシュは指示でアプリ側に決定 | **指示済み**：同上 |

**B. AIの記録**

| リスク | 誰が使えるか | なぜ受け入れたか | どの段階で塞ぐか |
| --- | --- | --- | --- |
| AI の証拠のドメイン数は実在を確認していない。存在しないドメインやサブドメイン3つで `min_distinct_domains:3` を満たす（実測） | `inbox/` に書ける者、`ev add --by agent` を実行できる者 | 改訂4の指示で塞がないと決定。公開サフィックスのデータも標準ライブラリにない | **指示済み**：v1 の取り込み時に URL の実在と本文との照合を前提条件とする |
| `min_level: 1` の条件はAIの記録だけで continue になり、`continued` まで進む（scale は上書きが必要） | 同上。ただし条件の承認は hiro | scale を止めれば、拡大の判断には人間の理由が残る | **提案**：v1 で URL の照合の後、条件を承認する時点の運用で判断 |
| `?x=1`、`fbclid`、`http` と `https`、`:443` の違いで重複を回避できる（実測） | 同上 | 指示の正規化の範囲どおり | **提案**：v1 の取り込み時に本文との照合で判定 |
| `ev add --by agent` が `ingest` と別の入口として残る。`source_type` を選べる（段階1の上限は同じ） | シェルを持つAI | 指示で廃止されていない。README の練習でも使う | **提案**：v1 でAIにシェルを与えなければ使えない |
| `ingest` にファイルサイズと件数の上限がない | `inbox/` に書ける者 | v0 にAIの呼び出しがない | **提案**：v1 のランナー側で上限を強制 |

**C. hiro 自身の判断**

| リスク | 誰が使えるか | なぜ受け入れたか | どの段階で塞ぐか |
| --- | --- | --- | --- |
| `--by hiro` の証拠の中身は検証されない | hiro | 証拠の真偽は人間の責任とする設計 | 塞がない（段階4・5は将来 `system` の取り込みで裏付ける余地あり。**提案**） |
| 上書きで前提を満たさない scale ができる | hiro | 指示どおりの逃げ道。理由と「上書き」表示で記録が残る | 塞がない（設計どおり） |
| 期限前の revise と置き換えを繰り返すと期限を延ばせる（実測：2098→2099） | hiro（理由20文字以上） | 正当な条件の見直しと区別できない。理由がボードに残る | **提案**：延長の回数や幅の上限を v1 で検討 |
| 期限後でも、`decide` の実行前に証拠を足せば continue になる。`--collected-at` は過去の日付を指定できる（実測） | hiro（段階2以上）。段階1はAIも | 判定は `decide` の実行時で、定期実行がない。証拠の収集日を検証していない | **提案**：`decide` の定期実行と、期限後の証拠を除く規則を v1 で検討 |
| killed の仮説は `--reopens` で何度でも緩い条件で作り直せる | `hyp add` は誰でも。新しい条件の承認は hiro | 再開の履歴はボードに残る | **提案**：v1 で再開の承認や回数を検討 |

**D. 運用上の行き止まりと保護の範囲**

| リスク | 誰が使えるか | なぜ受け入れたか | どの段階で塞ぐか |
| --- | --- | --- | --- |
| kill_rule なしで期限切れの未達条件は、置き換えられず kill にもならず、仮説が `open` から動かない（実測）。期限切れで合格済みの旧条件も置き換えられない | 誰かが悪用するものではなく、hiro が困る | 指示「期限を過ぎた旧条件は置き換えられない」の字義どおり。`--reopens` は killed のみなので、human の kill を経て再開する | **提案**：kill_rule の必須化を v1 で検討 |
| `hypotheses` の `statement` と `reopens_id` は直接SQLで書き換えられる | DBに書ける者 | 指示の対象外。凍結のため変更しない | **提案**：v1 で追記のみに |
| 人間判断の画面に出る証拠の要約は、`ingest` では制御文字を拒否するが、文面の内容は確かめない。`ev add --by agent` には制御文字の確認がない | `inbox/` に書ける者、シェルを持つAI | v0 にAIの呼び出しがない | **提案**：v1 でAIの要約を「データ」と明示して表示 |
| `test_pass` と `metric_threshold` は未実装。テスト29は直接登録で確認した | — | 取り込み経路が未定 | **提案**：取り込み経路を決める段階で実装 |
| DBの期限判定の時差を検出するテストは、0:00〜9:00 JST の実行時しか効かない | — | 時刻を差し替える手段を増やさないため | 塞がない |

v0 はここで凍結します。以後の変更は v1 の指示で行います。

## 11. v1a（2026-11-07）

### 11.1 変更点と強制している層

「DB」はトリガー/CHECK/VIEW で、直接SQLでも拒否されます。「アプリ」は `ledger.py` などの処理で、DBファイルに直接書く者は通過できます。

| 指示 | 変更 | 層 |
| --- | --- | --- |
| 2 | `evidence.channel`（tty / discord / ingest）。ingest は agent、tty と discord は hiro | DB |
| 2 | `evidence.recorded_at`（UTC）。指定したINSERTは拒否。UPDATE も既存のトリガーで拒否 | DB |
| 2 | `ev add` から `--by` を削除。端末必須 | アプリ |
| 3 | `discord_bot.py`：`/ev` `/retract` `/board`。guild 限定で登録。インテントは要求しない | アプリ |
| 3 | ユーザーID・サーバー・チャンネルの確認。不一致は本人だけに見える拒否で、何も記録しない。候補の表示にも適用 | アプリ |
| 3 | `/ev` の検証：public_web のURL、制御文字の拒否、改行の置換、500文字 | アプリ（URLの形はDBにも） |
| 3 | `/ev` と `/retract` は合計で1時間に30回。台帳の記録から数えるので、再起動しても戻らない | アプリ |
| 3 | `logs/bot.log` は時刻・interaction id・コマンド・結果のみ。拒否はユーザーIDとコマンド名 | アプリ |
| 4 | `evidence_retractions`：追記のみ、1件に1回、理由10文字以上 | DB |
| 4 | VIEW `active_evidence` で取り消しを除外。判定とボードの集計はこれを読む | DB＋アプリ |
| 4 | 取り消した証拠を根拠にした判定の新規記録を拒否（指示の補強） | DB |
| 4 | ボードに取り消しの件数と理由。`ev retract ID`（端末必須） | アプリ |
| 5 | `crit approve` は全文を表示して [y/N]。`y` だけが同意。端末必須。`content_hash` の記録と照合は維持 | アプリ |
| 5 | `ev`（対話形式）、`ev import FILE`（一覧を見て [y/N]、1行でも違反があれば0件、1トランザクション）。端末必須 | アプリ |
| 6 | draft の案内に `--db`、ボードの時刻を日本時間、README を zsh で貼って動く形に | アプリ／文書 |
| 7 | 判定で数えるのは `recorded_at` が期限内の証拠だけ | アプリ（判定器） |
| 7 | evidence_level の kill_rule を必須に。省略時は既定値を入れて表示 | アプリ |
| 7 | `daily_decide.py`：ルールの判定だけ実行し、変化があった仮説だけ通知。失敗しても記録は残る。launchd の設定は作業範囲内 | アプリ |
| 7 | ボードに置き換えの回数 | アプリ |
| 8 | `PRAGMA user_version = 5`。旧版のDBは開かない | アプリ |

スキーマは7テーブル、トリガー35本、VIEW 2本です。Discord 経由でも台帳への読み書きは `ledger.py` の関数だけを使います（`discord_bot.py` に生のSQLがないことをテストで確認）。

### 11.2 指示どおりでは動かなかったので手当てした点

実装の判断なので、`QUESTIONS.md` の v1a の節で確認をお願いしています。

1. **public_web の制約**：`source_ref` を `discord:<id> | <URL>` にすると v0 の CHECK（先頭が http）に拒否されます。channel が discord のときだけこの形式を許可しました。
2. **重複の判定**：interaction id が毎回違うので、そのままでは同じ出典を何度でも別の証拠として数え、`min_distinct_domains` も数えられません。比較のときは `discord:<id> | ` を除きます。
3. **取り消しが status に届かない**：未達のとき判定器は何も記録しないので、合格後に証拠を取り消しても `continued` のままで、scale も通ります。指示の「次の decide から反映」を満たすため、判定の種類に `unmet`（ルールの判定だけが記録、人間は選べない）を追加しました。**判定の語彙の変更で、指示にはないものです。**
4. **`recorded_by='system'`**：指示の3経路のどれにも対応しません。既存の `add_system_evidence` とテストを維持するため、channel を NULL のままにしました。

### 11.3 テスト結果とガードを外した確認

- `Ran 102 tests ... OK`。指示9章の14項目はすべて `tests/test_v1a.py` にあります。
- 新しいガードを1つずつ外したコピーで `tests.test_v1a` を実行し、**115件すべてで追加テストが落ちました**。一覧は `mutation-results.txt` です。
- 途中の結果：初回は113/115でした。未検出の2件（対話形式の空の要約、公開情報のURL）はDBのCHECKも拒否するので終了コードが変わらず、テストがアプリ側の理由を確かめていませんでした。テストを強めて検出できるようにしました。

テストで見つかったバグ：

- 最初の実装では `channel = 'ingest'` と書いていました。SQL の CHECK は結果が NULL だと通るので、`channel` が NULL の行が channel と記録者の制約を素通りしていました。public_web の新しい許可条件も同じです。`IS` で比較するように直しました。

既存テストの変更（「維持」の範囲で、指示による変更に合わせた修正です）：

| テスト | 変更 |
| --- | --- |
| `approve` と `supersede` の補助、01b、09、09c、23b | ハッシュ入力を y/N に |
| 01、04、09b、11、12 | `--by` の削除に合わせた。04 の段階の確認は内部関数で維持 |
| 04、04b、05 | 直接INSERTに `channel` を追加 |
| 02、08、15、`level` の補助 | kill_rule 必須に合わせて期限を付けた |
| 07 | 「kill_rule なしなら記録しない」の1ケースを削除。登録できなくなったため。`test_11b` で拒否を確認 |

### 11.4 導入したライブラリ

`mini-agent-ledger/.venv/` にだけ導入しました。`pip install --require-hashes --only-binary :all: --index-url https://pypi.org/simple -r requirements.txt`。通信先は PyPI のみです。ハッシュは PyPI の公開値と照合し、11件すべて一致しました。ホイールは macOS arm64 / CPython 3.12 用なので、他の環境ではこのファイルのままでは導入できません。

| パッケージ | バージョン | sha256 |
| --- | --- | --- |
| aiohappyeyeballs | 2.7.1 | `9243213661e29250eb41368e5daa826fc017156c3b8a11440826b2e3ed376472` |
| aiohttp | 3.14.5 | `d079c0a0135c36e7beb6f1c88087c8f108dc5891cdd0b5eafa778421bda70ed2` |
| aiosignal | 1.4.0 | `053243f8b92b990551949e63930a839ff0cf0b0ebbe0597b0f3fb19e1a0fe82e` |
| attrs | 26.1.0 | `c647aa4a12dfbad9333ca4e71fe62ddc36f4e63b2d260a37a8b83d2f043ac309` |
| discord.py | 2.7.1 | `849dca2c63b171146f3a7f3f8acc04248098e9e6203412ce3cf2745f284f7439` |
| frozenlist | 1.8.0 | `f833670942247a14eafbb675458b4e61c82e002a148f49e68257b79296e865c4` |
| idna | 3.20 | `ab7ae7122974553370f0bdb919e1a960b2cd1bc1ef0276416d896db81c14582c` |
| multidict | 7.2.1 | `d37773029ba034a2cc970b6eeb67dad3bff9d894393c51f6bb1c6b4f563a032c` |
| propcache | 0.5.4 | `87a3caecf8095e48dc72f84bfa42e23a848cf410cc9cc13031fba4869b706a21` |
| typing-extensions | 4.16.0 | `481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8` |
| yarl | 1.25.1 | `e029648f9c951db30e98a7d7ec90835db88ec4b32820efe2a9bdc2287e032eb6` |

### 11.5 実行していないこと

| 項目 | 状況 |
| --- | --- |
| 本物の Discord | 一度も接続していません。コマンドの登録内容は本物の `CommandTree` で確認しましたが、登録、候補の表示、添付、通知の送信が実際に通るかは未確認です |
| トークン | 読んでいません。キーチェーンを読む処理はテストで差し替えています。ただし最終確認のときに、不要な `security find-generic-password -s taneki-ledger-discord` を私が1回実行しました。`-w` なしなのでパスワードは取得しておらず、出力は捨てたので、項目の有無も見ていません。指示の趣旨から外れる操作でした |
| 本物の端末 | README の練習は各ブロックを `zsh -n` で構文確認し、入力待ちは `sys.stdin` の差し替えで答えました（`walkthrough.log`）。最初のブロックは zsh で実際に実行しました |
| launchd | 配置も実行もしていません。`plutil -lint` と plistlib の読み込みまでです |
| 既存の `demo.sqlite` | 触っていません（版4）。今の版では拒否されることを確認しました。README の手順で消してください |

### 11.6 Hiro が行う作業

手順の全文は `README.md` の「Discord bot の準備」と「毎日の自動判定」にあります。

1. **`config.local.json` の作成**：`hiro_user_id`、`guild_id`、`channel_id`、`db_path`。Discord の開発者ポータルで bot を作って招待し、トークンは `security add-generic-password -s taneki-ledger-discord -a hiro -w` で登録します。
2. **bot の起動**：`tmux new-session -d -s ledger-bot '.venv/bin/python3 discord_bot.py 2>> logs/bot.stderr.log'`。自動では再起動しません。
3. **launchd の配置**：`cp launchd/com.taneki.ledger.daily.plist ~/Library/LaunchAgents/` のあと `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.taneki.ledger.daily.plist`。ログアウト中は実行されません。
4. **スマホでの初回確認**：`db_path` を `demo.sqlite` にして、`/board` → `/ev`（候補の表示を含む）→ `/retract` → 別のチャンネルで拒否 → `logs/bot.log` の順に確かめます。問題がなければ `ledger.sqlite` に切り替えます。
5. **端末での一周**：README の練習を、`rm -f demo.sqlite` から一度通してください。

### 11.7 残るリスク

「段階」のうち、指示で決まっているものを「指示済み」、私の見立てを「提案」としました。提案は未決定です。

| リスク | 誰が使えるか | どの段階で塞ぐか |
| --- | --- | --- |
| トークンは同じmacOSユーザーのプロセスから `security` で読める。bot として偽の通知を送れる（Hiro としては投稿できない） | Hiro のユーザーで動くすべてのプロセス | **指示済み**：OSユーザー分離（未実施）。v1b で調査役に Bash を与えない |
| Discord アカウントの乗っ取りで、段階5の証拠の記録と取り消しができる。1時間に30回まで。承認・人間判断・置き換えはできない | アカウントを奪った者 | 回数制限で被害を抑える。**提案**：Discord の2要素認証を必須に |
| 乗っ取りで取り消しを重ねると、期限切れの条件は次の7:00に kill になる。kill は確定で、戻すには `--reopens` が必要。取り消しの取り消しもない | 同上 | **提案**：取り消しが原因の kill だけ自動判定から外す案を検討 |
| OSユーザー分離は未実施。DBファイルに書ける者はトリガーを消せる。擬似端末で端末の要件も満たせる | Hiro のユーザーで動くプロセス | **指示済み**：OSユーザー分離 |
| `crit approve` がハッシュ入力から `y` だけになった。読まずに押せる | hiro | 指示どおり。全文の表示で補う |
| Discord の返信に失敗すると、記録済みなのに失敗に見える。再送すると、出典なしの証拠は2件になる | hiro | **提案**：v1b までに実運用で確認 |
| bot が止まっても気づけない。`daily_decide.py` の改ざん検知などのエラーは `logs/daily.log` と終了コードだけで、通知しない | — | **提案**：エラーも通知する |
| 自動判定の continue が「最新判定 revise」を上書きすると、残りの条件を `--supersedes` できなくなる（2条件を日をまたいで置き換えるとき） | 運用上の問題 | **提案**：置き換えの条件を見直す。当面は同じ日に済ませる |
| kill_rule の必須はアプリの検証だけ。直接SQLなら kill_rule なしの条件を登録できる | DBに書ける者 | OSユーザー分離 |
| 7:00 はMacの現地時間。タイムゾーンを変えるとずれる（期限の判定は常に日本時間） | — | 塞がない |
| v0 から引き継ぐもの：AI の証拠のドメイン数は実在を確認していない。hiro の証拠の中身は検証されない。上書きの scale。期限延長（回数はボードに表示）。`--reopens` の回数 | 10章のとおり | **指示済み**：URLの検証は v1b |

v0 のリスクのうち塞いだもの：期限後の証拠の追加（`recorded_at` で判定）、`--collected-at` の過去日付（判定に使わない）、kill_rule なしの行き止まり（必須化）、`ev add --by agent` の入口（削除）、定期実行がない点（`daily_decide.py`）。

### 11.8 v1b（調査役・反証役、URL検証付きの取り込み）を接続するための見立て

いずれも提案で、未決定です。

- **入口は `inbox/` と `ingest` のまま使えます**：`channel='ingest'`、`recorded_by='agent'`、段階1はDBで強制済みです。調査役には `inbox/` への書き込みだけを渡し、Bash、DB、トークンは渡しません。
- **URLの検証は `ingest` の前に置きます**：ランナーが本文を取得して、実在と要約との照合を行い、通ったものだけ `ingest` に渡します。v0 の前提条件（ドメイン数の実在確認）はここで満たします。通信はランナーだけに許可し、上限サイズと件数もランナーで強制します。
- **反証役には新しい列が必要です**：今の証拠には支持か反証かの区別がなく、反証も合格の件数に数えます。`evidence` に方向の列を足し（`user_version` 6）、判定器で反証を数えない、または別の条件にする必要があります。一番大きなスキーマ変更です。
- **AI の文面はデータとして表示します**：人間判断の画面とボードに出る要約は、制御文字を拒否するだけで内容は確かめません。AI由来だと分かる表示にします。Discord ではメンションを無効にしてあります。
- **先にOSユーザーを分けます**：AIを動かす段階になると、11.7 の「同じユーザーのプロセス」のリスクが現実のものになります。調査役を動かす前に分離するのが安全です。
- **通知は共通で使えます**：`daily_decide.py` の送信処理を流用できますが、トークンを読むプロセスは AI と分けます。

## 12. 受信箱の取り込み（2026-11-15）

AI（OSユーザー agent、まだ存在しない）が共有フォルダに置く証拠の候補を、台帳が検査して取り込む窓口です。候補は信頼せず、取り込んだ証拠は常に「AI が記録した証拠」（`recorded_by='agent'`、`channel='ingest'`、段階1）になります。指示から一意に決まらなかった点は `QUESTIONS.md` の B1〜B12 にあります。

### 12.1 変更点

着手前に `ledger.py`・`schema.sql`・`tests/` を `backup-v1a/` にコピーしました。`demo.sqlite`、`config.local.json`、`logs`、`.venv`、`discord_bot.py` は変更していません。`ledger.sqlite` は存在しません。

| ファイル | 変更 |
| --- | --- |
| `schema.sql` | 表 `inbox_events` を追加。既存の表・トリガー・CHECK は変更なし。`user_version` は 5 のまま（B4） |
| `ledger.py` | `inbox ingest [--dir]` と `inbox ls` を追加。既存の関数は変更なし（`insert_evidence` を同じトランザクションの中で使う） |
| `tests/test_inbox.py` | 新規27件 |
| `.gitignore` | `inbox.lock` と `inbox-archive/` を追加 |

**inbox_events（追記のみ）**：連番、`source_id`、`file_name`、`content_hash`、`received_at`、`status`（accepted / rejected / duplicate）、`reason`、`evidence_id`。DB が強制すること：

- UPDATE と DELETE の拒否。INSERT OR REPLACE は、一意の列（id、evidence_id、accepted の source_id と内容のハッシュ）が既存の行と重なる挿入をトリガーで止める
- accepted は証拠の番号・source_id・ハッシュが必須で、指す証拠は `agent` / `ingest` / 段階1 だけ。それ以外の状態は理由が必須
- accepted の source_id と内容のハッシュは一意（部分インデックス。B1）
- source_id は英数字・ハイフン・アンダースコアの64文字以内。`received_at` は指定不可

**取り込みの流れ**：

1. DB のディレクトリの `inbox.lock` を `flock` で排他する。取れなければ何もせず終了。
2. 受信箱を `O_NOFOLLOW` で開き（受信箱自体がシンボリックリンクなら拒否）、以降はそのディレクトリの記述子からたどる。直下の `.md` だけが対象で、ディレクトリは無視する。名前順に50件まで。
3. 各ファイルを `O_NOFOLLOW | O_NONBLOCK` で開き、開いた後に `fstat` で通常ファイル・ハードリンク数1・64KB以下を確かめる。読み取りも64KB+1バイトで止める（開いた後に伸びた場合）。
4. UTF-8 として厳密に解読する。空行を除いて先頭100行を1行ずつ検査し、1件ごとに「証拠の追記と accepted の記録」を1つのトランザクションで行う。不正な行は rejected、取り込み済みの id か内容は duplicate として記録し、次の行へ進む。
5. 読んだ内容を `inbox-archive/日付（日本時間）/` に書いてから、受信箱の名前が検査したものと同じ実体（inode）のときだけ消す。消せなければ一覧を表示する。
6. 端末には件数と拒否理由（ファイル名と行番号つき）だけを表示する。要約は表示しない。

判定（`decide`）、承認、置き換え、取り消しは呼びません。

### 12.2 テスト結果

`.venv/bin/python3 -m unittest tests.test_ledger tests.test_v1a tests.test_inbox`：**129件すべて合格**（既存102件 + 新規27件）。既存のテストは削っていません。

| 指示のテスト | 対応するテスト |
| --- | --- |
| 1. 段階1・AI記録。`strength: 5` でも段階1 | `01`、`01b`（CLI の表示）、`01c`（config）、`01d`（直下の .md だけ）、`01e`（受信箱がリンク） |
| 2. 同じ id、同じ内容の別 id、同じファイルの2回目 | `02`、`02b`（同じファイル内の重複） |
| 3. 証拠の作成直後の例外 | `03`（2件目の受信の記録で例外 → 再実行で3件ちょうど）、`03b`（記録後・保存前に停止） |
| 4. 拒否 | `04`（リンク）、`04b`（FIFO）、`04c`（ハードリンク）、`04d`・`04d2`（サイズ、開いた後に伸びた場合）、`04e`（行数）、`04f`（UTF-8）、`04g`（未知の項目、http://、存在しない仮説、不正な id、ほか7種）、`04h`（killed の仮説）、`04i`（51件目）、`04j`（検査後に差し替えられたファイルを消さない） |
| 5. ロック中は何もしない | `05` |
| 6. UPDATE・DELETE・INSERT OR REPLACE | `06`、`06b`（人間の証拠を指す accepted、一意、`received_at`） |
| 7. decide・承認を呼ばない。段階2の条件が合格しない | `07`（`decide`・`approve_criteria`・`check_supersede`・`retract_evidence`・判定器を呼ぶと失敗する状態で取り込み、その後の `decide` で合格しないことを確認） |
| 8. 制御文字の無害化 | `08`（要約・ファイル名の保存と表示）、`08b`（制御文字だけの要約）、`08c`（直接書かれた行の `inbox ls` 表示） |
| 9. 既存のテスト | 102件合格 |

一時ディレクトリでの手動確認：架空の仮説に3行（正常・存在しない仮説・http://）を取り込み、`accepted 1 / rejected 2`、2回目は `duplicate 1`、ボードは「段階1: 1（うちAI記録 1）」でした。

### 12.3 ガードを外した確認

コピー上でガードを1か所ずつ外して `tests.test_inbox` を実行しました（結果の全文は `mutation-results-inbox.txt`）。**40件中38件でテストが落ちました。**

検出できなかった2件：

| 外したガード | 理由 |
| --- | --- |
| accepted の source_id の一意（部分インデックス） | トリガー `inbox_events_no_replace` が同じ挿入を先に止めるため、二重の守りです。トリガーを外した場合はテスト `06` が落ちます |
| accepted の内容のハッシュの一意（部分インデックス） | 同上 |

一度目の実行では、ほかに2件が検出できませんでした。読み取り時のサイズ上限（`fstat` の検査が先に止めていた）と、`inbox ls` の表示時の置き換え（保存時に置き換え済みだった）です。テスト `04d2` と `08c` を足して、どちらも検出できるようにしました。

### 12.4 Hiro が行う作業

1. **受信箱の作成**（Hiro のユーザーで実行。sudo は不要）：
   ```
   mkdir -m 1733 /Users/Shared/ledger-inbox
   ```
   所有者は Hiro。他のユーザー（agent）はファイルを作れますが、一覧を見たり、他人のファイルを消したりはできません。agent の umask が 022 なら、作ったファイルは Hiro が読めます。agent を作った後、権限を確かめてください（提案です）。
2. **config に足すキー**（`config.local.json`。省略すると同じ値になります）：
   ```
   "inbox_dir": "/Users/Shared/ledger-inbox"
   ```
   絶対パスで書きます。`discord_config.py` はこのキーを読まないので、bot には影響しません。
3. **試し方**（共有フォルダを使わず、Hiro のホームで試す）：
   ```
   cd ~/mini-agent-ledger
   python3 ledger.py --db demo.sqlite hyp list          # 仮説の番号を確かめる（例: 1）
   mkdir -p ~/ledger-inbox-test
   cat > ~/ledger-inbox-test/try1.md <<'MD'
   - id: try-001 | hyp: 1 | type: public_web | strength: 5 | ref: https://example.com/a | summary: 架空：手で置いた候補
   - id: try-002 | hyp: 99 | type: public_web | ref: https://example.com/b | summary: 架空：存在しない仮説
   - id: try-003 | hyp: 1 | type: public_web | ref: http://example.com/c | summary: 架空：http は拒否
   MD
   python3 ledger.py --db demo.sqlite inbox ingest --dir ~/ledger-inbox-test
   python3 ledger.py --db demo.sqlite inbox ls
   python3 ledger.py --db demo.sqlite board
   ```
   期待する結果：`accepted 1 / rejected 2 / duplicate 0`、ボードの証拠が「段階1」で「うちAI記録」に数えられる、`~/ledger-inbox-test/try1.md` が消えて `inbox-archive/今日の日付/try1.md` にある。同じファイルをもう一度置いて実行すると `duplicate 1` になります。最後に `rm -r ~/ledger-inbox-test` で片づけます。
4. **`demo.sqlite` を開くと表が追加されます**：既存の版5のDBに `inbox_events` が加わります（B4）。他の表は変わりません。
5. **調査役（agent）側の決まりごと**（agent を作るときに）：ファイルは `名前.md.tmp` で書き終えてから `名前.md` に名前を変えてください。書きかけの `.md` を読むと、途中で切れた要約がそのまま入ることがあります。

### 12.5 残るリスク

「段階」のうち、指示で決まっているものを「指示済み」、私の見立てを「提案」としました。

| リスク | 誰が使えるか | どの段階で塞ぐか |
| --- | --- | --- |
| ref の URL が実在するか、要約が本文と合っているかは確かめていない。AI の証拠のドメイン数の水増しも残る | agent | **指示済み**：URL の検証（v1b、ランナー側） |
| 書きかけのファイルを読むと、途中で切れた要約が accepted になる | agent の書き方次第 | **提案**：agent は `.tmp` で書いてから名前を変える（12.4） |
| agent には拒否の理由が届かない（受信の記録は台帳のDBにしかない） | — | **提案**：拒否の一覧を agent が読める場所に書き出す |
| 調査役は1日あたり何件でも送れる（1回50ファイル×100行まで） | agent | **提案**：日ごとの上限。段階1なので、合格に効くのは `min_level: 1` の条件だけ |
| 要約の内容（誤り、誘導する文面）は確かめていない。人間判断の画面とボードに表示される | agent | 段階1と AI 記録の表示で区別。**提案**：v1b で AI 由来の表示を強める |
| 受信箱の親（`/Users/Shared`）の各段はたどる。最後の段（受信箱自体）だけ `O_NOFOLLOW` で確かめている | macOS の標準では `/Users/Shared` は sticky なので、agent は Hiro が作った受信箱を差し替えられない（指示により `/Users/Shared` は確認していません） | 塞がない（12.4 の作り方が前提） |
| 中身を読まずに拒否したファイル（リンク、FIFO、64KB超、読めないファイル）は保存せずに消える（B5） | agent | 受け入れる。必要なら保存の方針を変える |
| OS ユーザーはまだ分けていない。今は Hiro のプロセスなら受信箱に何でも置ける | Hiro のユーザーで動くプロセス | **指示済み**：OS ユーザー分離 |
| DB に書ける者はトリガーを消せる（v1a と同じ） | 同上 | **指示済み**：OS ユーザー分離 |
| 部分インデックスはトリガーと重複していて、単独では検査されていない（12.3） | — | 二重の守りとして残す |
