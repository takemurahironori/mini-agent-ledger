-- 実験台帳 v1a スキーマ。制約1〜6はトリガー/CHECKでDB側に置く。
-- 制約7（content_hash の照合）はアプリ側（ledger.py）の処理。
-- PRAGMA foreign_keys=ON は接続ごとに ledger.connect() が実行する。
-- CREATE ... IF NOT EXISTS では古いトリガーとVIEWが残るので、形式の違うDBは ledger.connect() が開かない。

PRAGMA user_version = 5;

CREATE TABLE IF NOT EXISTS goals (
  id          INTEGER PRIMARY KEY,
  statement   TEXT NOT NULL CHECK (length(trim(statement)) > 0),
  constraints TEXT,
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS hypotheses (
  id         INTEGER PRIMARY KEY,
  goal_id    INTEGER NOT NULL REFERENCES goals(id),
  statement  TEXT NOT NULL CHECK (length(trim(statement)) > 0),
  reopens_id INTEGER REFERENCES hypotheses(id),  -- killed になった元の仮説
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS criteria (
  id            INTEGER PRIMARY KEY,
  hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
  kind          TEXT NOT NULL CHECK (kind IN ('evidence_level','human','test_pass','metric_threshold')),
  pass_rule     TEXT NOT NULL CHECK (json_valid(pass_rule) AND json_type(pass_rule) = 'object'),
  kill_rule     TEXT NOT NULL CHECK (json_valid(kill_rule) AND json_type(kill_rule) = 'object'),
  deadline      TEXT CHECK (deadline IS NULL OR
                  (deadline GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(deadline) = deadline)),
  budget_note   TEXT,
  approved_by   TEXT CHECK (approved_by IS NULL OR approved_by = 'hiro'),
  approved_at   TEXT,
  content_hash  TEXT,
  -- 下書き時点の decisions.id の最大値。revise より後に下書きされた条件かを見分ける
  drafted_after_decision INTEGER NOT NULL DEFAULT 0,
  CHECK ((approved_by IS NULL) = (approved_at IS NULL)),
  CHECK (approved_at IS NULL OR content_hash IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS evidence (
  id            INTEGER PRIMARY KEY,
  hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
  source_type   TEXT NOT NULL
                CHECK (source_type IN ('public_web','interview','observation','usage_log','payment','test_result')),
  source_ref    TEXT NOT NULL,
  strength      INTEGER NOT NULL CHECK (strength BETWEEN 1 AND 5),
  summary       TEXT NOT NULL CHECK (length(trim(summary)) > 0),
  recorded_by   TEXT NOT NULL CHECK (recorded_by IN ('hiro','agent','system')),
  collected_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),  -- 自己申告
  channel       TEXT CHECK (channel IN ('tty','discord','ingest')),
  recorded_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),  -- 台帳が記録した時刻。指定不可（下のトリガー）
  -- 記録経路と記録者の対応。system は将来の取り込み処理用で、経路を持たない
  -- CHECK は結果が NULL だと通るので、channel は = ではなく IS で比べる
  CONSTRAINT channel_matches_recorded_by CHECK ((channel IS NULL AND recorded_by = 'system')
      OR (channel IS 'ingest' AND recorded_by = 'agent')
      OR ((channel IS 'tty' OR channel IS 'discord') AND recorded_by = 'hiro')),
  -- 制約3：AIの記録は段階1まで
  CONSTRAINT agent_max_strength_1 CHECK (recorded_by <> 'agent' OR strength <= 1),
  -- 制約4：公開情報はURL必須（Discord 経由は 'discord:<interaction id> | <URL>'）
  CONSTRAINT public_web_requires_url CHECK (source_type <> 'public_web'
      OR substr(source_ref,1,7) = 'http://' OR substr(source_ref,1,8) = 'https://'
      OR (channel IS 'discord' AND (source_ref GLOB 'discord:[0-9]* | http://*'
                                    OR source_ref GLOB 'discord:[0-9]* | https://*'))),
  -- 制約5：段階2以上は人間かシステムだけ
  CONSTRAINT strength2_human_or_system CHECK (strength < 2 OR recorded_by IN ('hiro','system'))
);

CREATE TABLE IF NOT EXISTS decisions (
  id            INTEGER PRIMARY KEY,
  hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
  criteria_id   INTEGER NOT NULL REFERENCES criteria(id),
  -- unmet：合格していた条件が証拠の取り消しで未達に戻った（ルールの判定だけが記録する）
  outcome       TEXT NOT NULL CHECK (outcome IN ('continue','kill','scale','revise','unmet')),
  rule_applied  TEXT NOT NULL,
  decided_by    TEXT NOT NULL CHECK (decided_by IN ('rule','hiro')),
  evidence_ids  TEXT NOT NULL CHECK (json_valid(evidence_ids) AND json_type(evidence_ids) = 'array'),
  decided_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- 条件の置き換えの記録。旧条件は判定の対象から外れる（承認済みの行自体は変更しない）
CREATE TABLE IF NOT EXISTS criteria_supersessions (
  id              INTEGER PRIMARY KEY,
  old_criteria_id INTEGER NOT NULL UNIQUE REFERENCES criteria(id),
  new_criteria_id INTEGER NOT NULL REFERENCES criteria(id),
  reason          TEXT NOT NULL,
  decided_by      TEXT NOT NULL CHECK (decided_by = 'hiro'),
  created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CONSTRAINT supersession_reason_length CHECK (length(trim(reason)) >= 20)
);

-- 証拠の取り消しの記録。証拠の行自体は変更しない
CREATE TABLE IF NOT EXISTS evidence_retractions (
  id          INTEGER PRIMARY KEY,
  evidence_id INTEGER NOT NULL UNIQUE REFERENCES evidence(id),
  reason      TEXT NOT NULL,
  channel     TEXT NOT NULL CHECK (channel IN ('tty','discord')),
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CONSTRAINT retraction_reason_length CHECK (length(trim(reason)) >= 10)
);

-- 判定と集計が読む証拠。取り消された証拠を除く
CREATE VIEW IF NOT EXISTS active_evidence AS
SELECT e.* FROM evidence e
WHERE NOT EXISTS (SELECT 1 FROM evidence_retractions r WHERE r.evidence_id = e.id);

-- ---------- 制約1：承認済みの条件は変更・削除不可 ----------
CREATE TRIGGER IF NOT EXISTS criteria_approved_no_update
BEFORE UPDATE ON criteria WHEN OLD.approved_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'ledger: approved criteria are immutable (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS criteria_approved_no_delete
BEFORE DELETE ON criteria WHEN OLD.approved_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'ledger: approved criteria are immutable (DELETE denied)'); END;

-- INSERT OR REPLACE は既定でDELETEトリガーを発火させずに行を消すため、挿入側でも止める
CREATE TRIGGER IF NOT EXISTS criteria_approved_no_replace
BEFORE INSERT ON criteria
WHEN EXISTS (SELECT 1 FROM criteria WHERE id = NEW.id AND approved_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'ledger: approved criteria are immutable (REPLACE denied)'); END;

-- UPDATE OR REPLACE で下書きのidを承認済みのidに変えて上書きする経路を止める
CREATE TRIGGER IF NOT EXISTS criteria_no_id_change
BEFORE UPDATE OF id ON criteria WHEN NEW.id IS NOT OLD.id
BEGIN SELECT RAISE(ABORT, 'ledger: criteria id cannot be changed'); END;

-- ---------- 制約2：証拠と判定は追記のみ ----------
CREATE TRIGGER IF NOT EXISTS evidence_no_update
BEFORE UPDATE ON evidence
BEGIN SELECT RAISE(ABORT, 'ledger: evidence is append-only (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS evidence_no_delete
BEFORE DELETE ON evidence
BEGIN SELECT RAISE(ABORT, 'ledger: evidence is append-only (DELETE denied)'); END;

CREATE TRIGGER IF NOT EXISTS evidence_no_replace
BEFORE INSERT ON evidence WHEN EXISTS (SELECT 1 FROM evidence WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'ledger: evidence is append-only (REPLACE denied)'); END;

CREATE TRIGGER IF NOT EXISTS decisions_no_update
BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'ledger: decisions are append-only (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS decisions_no_delete
BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'ledger: decisions are append-only (DELETE denied)'); END;

CREATE TRIGGER IF NOT EXISTS decisions_no_replace
BEFORE INSERT ON decisions WHEN EXISTS (SELECT 1 FROM decisions WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'ledger: decisions are append-only (REPLACE denied)'); END;

-- recorded_at はDBの既定値だけ。'now' は1文の実行中は同じ値なので、既定値なら必ず一致する
CREATE TRIGGER IF NOT EXISTS evidence_recorded_at_auto
BEFORE INSERT ON evidence
WHEN NEW.recorded_at IS NOT strftime('%Y-%m-%dT%H:%M:%SZ','now')
BEGIN SELECT RAISE(ABORT, 'ledger: recorded_at cannot be specified'); END;

-- ---------- 証拠の取り消し：追記のみ ----------
CREATE TRIGGER IF NOT EXISTS retractions_no_update
BEFORE UPDATE ON evidence_retractions
BEGIN SELECT RAISE(ABORT, 'ledger: evidence_retractions is append-only (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS retractions_no_delete
BEFORE DELETE ON evidence_retractions
BEGIN SELECT RAISE(ABORT, 'ledger: evidence_retractions is append-only (DELETE denied)'); END;

-- INSERT OR REPLACE の経路を止める。証拠が同じ行も UNIQUE で置き換わるので合わせて止める
CREATE TRIGGER IF NOT EXISTS retractions_no_replace
BEFORE INSERT ON evidence_retractions
WHEN EXISTS (SELECT 1 FROM evidence_retractions WHERE id = NEW.id OR evidence_id = NEW.evidence_id)
BEGIN SELECT RAISE(ABORT, 'ledger: evidence_retractions is append-only (already retracted or REPLACE denied)'); END;

-- ---------- 制約6：判定は承認済みの条件だけを参照できる ----------
CREATE TRIGGER IF NOT EXISTS decisions_require_approved
BEFORE INSERT ON decisions
WHEN (SELECT approved_at FROM criteria WHERE id = NEW.criteria_id) IS NULL
BEGIN SELECT RAISE(ABORT, 'ledger: decision must reference approved criteria'); END;

-- ---------- 判定の整合（指示の制約1〜6に加えた保護） ----------
CREATE TRIGGER IF NOT EXISTS decisions_same_hypothesis
BEFORE INSERT ON decisions
WHEN (SELECT hypothesis_id FROM criteria WHERE id = NEW.criteria_id) IS NOT NEW.hypothesis_id
BEGIN SELECT RAISE(ABORT, 'ledger: criteria belongs to another hypothesis'); END;

CREATE TRIGGER IF NOT EXISTS decisions_human_by_hiro
BEFORE INSERT ON decisions
WHEN (SELECT kind FROM criteria WHERE id = NEW.criteria_id) = 'human' AND NEW.decided_by <> 'hiro'
BEGIN SELECT RAISE(ABORT, 'ledger: human criteria must be decided by hiro'); END;

CREATE TRIGGER IF NOT EXISTS decisions_evidence_exists
BEFORE INSERT ON decisions
WHEN EXISTS (SELECT 1 FROM json_each(NEW.evidence_ids) j
             WHERE NOT EXISTS (SELECT 1 FROM evidence e WHERE e.id = j.value AND e.hypothesis_id = NEW.hypothesis_id))
BEGIN SELECT RAISE(ABORT, 'ledger: evidence_ids must reference evidence of the same hypothesis'); END;

-- 取り消された証拠を根拠にした判定は新しく記録できない（過去の判定はそのまま）
CREATE TRIGGER IF NOT EXISTS decisions_evidence_not_retracted
BEFORE INSERT ON decisions
WHEN EXISTS (SELECT 1 FROM json_each(NEW.evidence_ids) j
             JOIN evidence_retractions r ON r.evidence_id = j.value)
BEGIN SELECT RAISE(ABORT, 'ledger: evidence_ids must not reference retracted evidence'); END;

-- ---------- status は decisions から導出する（列を持たないので書き換えられない） ----------
CREATE VIEW IF NOT EXISTS hypothesis_status AS
WITH latest AS (
  SELECT c.id AS criteria_id, c.hypothesis_id, c.kind, c.pass_rule, d.outcome, d.rule_applied
  FROM criteria c
  LEFT JOIN decisions d ON d.id = (SELECT max(id) FROM decisions WHERE criteria_id = c.id)
  WHERE c.approved_at IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM criteria_supersessions s WHERE s.old_criteria_id = c.id)
)
SELECT h.id AS hypothesis_id,
  CASE
    WHEN EXISTS (SELECT 1 FROM latest l WHERE l.hypothesis_id = h.id AND l.outcome = 'kill') THEN 'killed'
    WHEN EXISTS (SELECT 1 FROM latest l WHERE l.hypothesis_id = h.id AND l.kind = 'human' AND l.outcome = 'revise') THEN 'revised'
    WHEN EXISTS (SELECT 1 FROM latest l WHERE l.hypothesis_id = h.id AND l.kind = 'human' AND l.outcome = 'scale'
                 AND (substr(l.rule_applied,1,9) = 'override:'
                      OR (NOT EXISTS (SELECT 1 FROM latest o WHERE o.hypothesis_id = h.id AND o.criteria_id <> l.criteria_id
                                      AND o.outcome IS NOT 'continue')
                          AND EXISTS (SELECT 1 FROM latest s WHERE s.hypothesis_id = h.id AND s.outcome = 'continue'
                                      AND (s.kind IN ('test_pass','metric_threshold')
                                           OR (s.kind = 'evidence_level' AND json_extract(s.pass_rule,'$.min_level') >= 2)))))) THEN 'scaled'
    WHEN EXISTS (SELECT 1 FROM latest l WHERE l.hypothesis_id = h.id)
         AND NOT EXISTS (SELECT 1 FROM latest l WHERE l.hypothesis_id = h.id AND l.outcome IS NOT 'continue') THEN 'continued'
    ELSE 'open'
  END AS status
FROM hypotheses h;

-- ---------- killed は確定。再開は別の仮説として作る ----------
-- 同じ decide の中で複数の kill を記録できるよう、kill 自体は止めない（kill を最後に挿入する）
CREATE TRIGGER IF NOT EXISTS decisions_no_after_kill
BEFORE INSERT ON decisions
WHEN NEW.outcome <> 'kill'
 AND EXISTS (SELECT 1 FROM decisions WHERE hypothesis_id = NEW.hypothesis_id AND outcome = 'kill')
BEGIN SELECT RAISE(ABORT, 'ledger: hypothesis is killed (no further decisions)'); END;

CREATE TRIGGER IF NOT EXISTS hypotheses_reopens_killed
BEFORE INSERT ON hypotheses
WHEN NEW.reopens_id IS NOT NULL
 AND (SELECT status FROM hypothesis_status WHERE hypothesis_id = NEW.reopens_id) IS NOT 'killed'
BEGIN SELECT RAISE(ABORT, 'ledger: only a killed hypothesis can be reopened'); END;

-- ---------- scale / revise は human 判定だけ ----------
CREATE TRIGGER IF NOT EXISTS decisions_scale_revise_human
BEFORE INSERT ON decisions
WHEN NEW.outcome IN ('scale','revise')
 AND ((SELECT kind FROM criteria WHERE id = NEW.criteria_id) IS NOT 'human' OR NEW.decided_by <> 'hiro')
BEGIN SELECT RAISE(ABORT, 'ledger: scale and revise must be human decisions by hiro'); END;

-- ---------- scale は他の承認済み条件がすべて continue のときだけ。上書きは理由20文字以上 ----------
CREATE TRIGGER IF NOT EXISTS decisions_override_reason
BEFORE INSERT ON decisions
WHEN substr(NEW.rule_applied,1,9) = 'override:'
 AND (NEW.outcome <> 'scale' OR length(trim(substr(NEW.rule_applied,10))) < 20)
BEGIN SELECT RAISE(ABORT, 'ledger: override must be a scale with a reason of 20 or more characters'); END;

CREATE TRIGGER IF NOT EXISTS decisions_scale_requires_continue
BEFORE INSERT ON decisions
WHEN NEW.outcome = 'scale' AND substr(NEW.rule_applied,1,9) <> 'override:'
 AND EXISTS (SELECT 1 FROM criteria c
             WHERE c.hypothesis_id = NEW.hypothesis_id AND c.approved_at IS NOT NULL AND c.id <> NEW.criteria_id
               AND NOT EXISTS (SELECT 1 FROM criteria_supersessions s WHERE s.old_criteria_id = c.id)
               AND (SELECT outcome FROM decisions d WHERE d.criteria_id = c.id ORDER BY d.id DESC LIMIT 1) IS NOT 'continue')
BEGIN SELECT RAISE(ABORT, 'ledger: scale requires all other approved criteria to be continue (or an override)'); END;

-- 段階2以上の evidence_level、または test_pass / metric_threshold の条件が少なくとも1つ continue であること
CREATE TRIGGER IF NOT EXISTS decisions_scale_requires_strong
BEFORE INSERT ON decisions
WHEN NEW.outcome = 'scale' AND substr(NEW.rule_applied,1,9) <> 'override:'
 AND NOT EXISTS (SELECT 1 FROM criteria c
                 WHERE c.hypothesis_id = NEW.hypothesis_id AND c.approved_at IS NOT NULL AND c.id <> NEW.criteria_id
                   AND NOT EXISTS (SELECT 1 FROM criteria_supersessions s WHERE s.old_criteria_id = c.id)
                   AND (c.kind IN ('test_pass','metric_threshold')
                        OR (c.kind = 'evidence_level' AND json_extract(c.pass_rule,'$.min_level') >= 2))
                   AND (SELECT outcome FROM decisions d WHERE d.criteria_id = c.id ORDER BY d.id DESC LIMIT 1) = 'continue')
BEGIN SELECT RAISE(ABORT, 'ledger: scale requires a continue on a level 2+ or automated criteria (or an override)'); END;

-- ---------- revise の後は、その後に下書きして承認した条件がなければ continue / scale を記録できない ----------
-- 同じ decide の中では revise と kill を continue / scale より後に挿入する
CREATE TRIGGER IF NOT EXISTS decisions_blocked_after_revise
BEFORE INSERT ON decisions
WHEN NEW.outcome IN ('continue','scale')
 AND EXISTS (SELECT 1 FROM decisions WHERE hypothesis_id = NEW.hypothesis_id AND outcome = 'revise')
 AND NOT EXISTS (SELECT 1 FROM criteria c
                 WHERE c.hypothesis_id = NEW.hypothesis_id AND c.approved_at IS NOT NULL
                   AND c.drafted_after_decision >= (SELECT max(id) FROM decisions
                                                    WHERE hypothesis_id = NEW.hypothesis_id AND outcome = 'revise'))
BEGIN SELECT RAISE(ABORT, 'ledger: revise requires newly drafted and approved criteria before further decisions'); END;

-- ---------- 条件の置き換え（supersede）：追記のみ ----------
CREATE TRIGGER IF NOT EXISTS supersessions_no_update
BEFORE UPDATE ON criteria_supersessions
BEGIN SELECT RAISE(ABORT, 'ledger: criteria_supersessions is append-only (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS supersessions_no_delete
BEFORE DELETE ON criteria_supersessions
BEGIN SELECT RAISE(ABORT, 'ledger: criteria_supersessions is append-only (DELETE denied)'); END;

-- INSERT OR REPLACE の経路を止める。旧条件が同じ行も UNIQUE で置き換わるので合わせて止める
CREATE TRIGGER IF NOT EXISTS supersessions_no_replace
BEFORE INSERT ON criteria_supersessions
WHEN EXISTS (SELECT 1 FROM criteria_supersessions WHERE id = NEW.id OR old_criteria_id = NEW.old_criteria_id)
BEGIN SELECT RAISE(ABORT, 'ledger: criteria_supersessions is append-only (already superseded or REPLACE denied)'); END;

CREATE TRIGGER IF NOT EXISTS supersessions_same_hypothesis
BEFORE INSERT ON criteria_supersessions
WHEN NEW.old_criteria_id = NEW.new_criteria_id
  OR (SELECT hypothesis_id FROM criteria WHERE id = NEW.old_criteria_id)
     IS NOT (SELECT hypothesis_id FROM criteria WHERE id = NEW.new_criteria_id)
BEGIN SELECT RAISE(ABORT, 'ledger: supersession requires two different criteria of the same hypothesis'); END;

CREATE TRIGGER IF NOT EXISTS supersessions_require_approved
BEFORE INSERT ON criteria_supersessions
WHEN (SELECT approved_at FROM criteria WHERE id = NEW.old_criteria_id) IS NULL
  OR (SELECT approved_at FROM criteria WHERE id = NEW.new_criteria_id) IS NULL
BEGIN SELECT RAISE(ABORT, 'ledger: supersession requires approved criteria'); END;

CREATE TRIGGER IF NOT EXISTS supersessions_new_not_superseded
BEFORE INSERT ON criteria_supersessions
WHEN EXISTS (SELECT 1 FROM criteria_supersessions WHERE old_criteria_id = NEW.new_criteria_id)
BEGIN SELECT RAISE(ABORT, 'ledger: replacement criteria is already superseded'); END;

-- その仮説の最新判定が revise で、新条件がその revise より後に下書きされていること
CREATE TRIGGER IF NOT EXISTS supersessions_require_revise
BEFORE INSERT ON criteria_supersessions
WHEN (SELECT outcome FROM decisions
      WHERE hypothesis_id = (SELECT hypothesis_id FROM criteria WHERE id = NEW.old_criteria_id)
      ORDER BY id DESC LIMIT 1) IS NOT 'revise'
  OR (SELECT drafted_after_decision FROM criteria WHERE id = NEW.new_criteria_id)
     < (SELECT max(id) FROM decisions WHERE outcome = 'revise'
        AND hypothesis_id = (SELECT hypothesis_id FROM criteria WHERE id = NEW.old_criteria_id))
BEGIN SELECT RAISE(ABORT, 'ledger: supersession requires a latest revise and criteria drafted after it'); END;

-- 期限を過ぎた旧条件は置き換えられない（期限は日本時間の日付。期限日は期限内）
CREATE TRIGGER IF NOT EXISTS supersessions_within_deadline
BEFORE INSERT ON criteria_supersessions
WHEN (SELECT deadline FROM criteria WHERE id = NEW.old_criteria_id) < date('now','+9 hours')
BEGIN SELECT RAISE(ABORT, 'ledger: criteria past its deadline cannot be superseded'); END;

-- 置き換え済みの条件には判定を記録できない
CREATE TRIGGER IF NOT EXISTS decisions_not_superseded
BEFORE INSERT ON decisions
WHEN EXISTS (SELECT 1 FROM criteria_supersessions WHERE old_criteria_id = NEW.criteria_id)
BEGIN SELECT RAISE(ABORT, 'ledger: criteria has been superseded'); END;

-- ---------- 受信箱の取り込みの記録（inbox ingest）：追記のみ ----------
-- 既存の表は変えずに追加だけ。既存の版5のDBにも CREATE ... IF NOT EXISTS で入る。
-- source_id と content_hash の一意性は accepted の行だけに課す（再送や拒否も同じ表に記録するため）
CREATE TABLE IF NOT EXISTS inbox_events (
  id           INTEGER PRIMARY KEY,
  source_id    TEXT CHECK (source_id IS NULL OR (length(source_id) BETWEEN 1 AND 64
                                                 AND source_id NOT GLOB '*[^A-Za-z0-9_-]*')),
  file_name    TEXT NOT NULL,
  content_hash TEXT,  -- 解析できた行は正規化した内容、できなかった行は行そのもののSHA-256。ファイル単位の拒否は NULL
  received_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  status       TEXT NOT NULL CHECK (status IN ('accepted','rejected','duplicate')),
  reason       TEXT,
  evidence_id  INTEGER UNIQUE REFERENCES evidence(id),
  CHECK ((status = 'accepted') = (evidence_id IS NOT NULL)),
  CHECK (status <> 'accepted' OR (source_id IS NOT NULL AND content_hash IS NOT NULL)),
  CHECK (status = 'accepted' OR reason IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS inbox_events_accepted_source
  ON inbox_events(source_id) WHERE status = 'accepted';
CREATE UNIQUE INDEX IF NOT EXISTS inbox_events_accepted_content
  ON inbox_events(content_hash) WHERE status = 'accepted';

CREATE TRIGGER IF NOT EXISTS inbox_events_no_update
BEFORE UPDATE ON inbox_events
BEGIN SELECT RAISE(ABORT, 'ledger: inbox_events is append-only (UPDATE denied)'); END;

CREATE TRIGGER IF NOT EXISTS inbox_events_no_delete
BEFORE DELETE ON inbox_events
BEGIN SELECT RAISE(ABORT, 'ledger: inbox_events is append-only (DELETE denied)'); END;

-- INSERT OR REPLACE は一意制約に当たった行を消して入れ替えるので、一意の列が重なる挿入をすべて止める
CREATE TRIGGER IF NOT EXISTS inbox_events_no_replace
BEFORE INSERT ON inbox_events
WHEN EXISTS (SELECT 1 FROM inbox_events
             WHERE id = NEW.id OR evidence_id = NEW.evidence_id
                OR (NEW.status = 'accepted' AND status = 'accepted'
                    AND (source_id = NEW.source_id OR content_hash = NEW.content_hash)))
BEGIN SELECT RAISE(ABORT, 'ledger: inbox_events is append-only (duplicate or REPLACE denied)'); END;

CREATE TRIGGER IF NOT EXISTS inbox_events_received_at_auto
BEFORE INSERT ON inbox_events
WHEN NEW.received_at IS NOT strftime('%Y-%m-%dT%H:%M:%SZ','now')
BEGIN SELECT RAISE(ABORT, 'ledger: received_at cannot be specified'); END;

-- 受信箱から作る証拠は AI の記録（agent / ingest、段階1）だけ
CREATE TRIGGER IF NOT EXISTS inbox_events_accepted_is_agent
BEFORE INSERT ON inbox_events
WHEN NEW.status = 'accepted'
 AND NOT EXISTS (SELECT 1 FROM evidence WHERE id = NEW.evidence_id
                 AND recorded_by = 'agent' AND channel IS 'ingest' AND strength = 1)
BEGIN SELECT RAISE(ABORT, 'ledger: inbox evidence must be agent evidence at level 1'); END;
