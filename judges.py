"""判定器。条件の種類（criteria.kind）ごとに、ルールの検証と判定を担う差し替え可能な部品。

判定器は台帳に書き込まない。結果（Verdict）を返すだけで、記録は ledger.py が行う。
"""
import datetime
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

OUTCOMES = ('continue', 'kill', 'scale', 'revise')  # 人間が選べる判定
TOKYO = ZoneInfo('Asia/Tokyo')


class RuleError(ValueError):
    """条件の書式が判定器の想定と合わない。"""


class NeedsHuman(RuntimeError):
    """人間の判断が必要だが、端末（TTY）から入力できない。"""


@dataclass
class Verdict:
    outcome: str
    rule_applied: str
    evidence_ids: list
    decided_by: str  # 'rule' | 'hiro'


def underlying_ref(ref):
    """Discord 経由の出典 'discord:<interaction id> | <ref>' から <ref> を取り出す。
    interaction id は毎回違うので、そのまま比べると同じ出典の重複を見逃す。"""
    match = re.fullmatch(r'discord:[0-9]+ \| (.+)', ref, re.DOTALL)
    return match.group(1) if match else ref


def split_url(ref):
    """http(s) のURLなら分解して返す。それ以外は None（面談メモなどの出典は '#' も含めて文字列のまま扱う）。"""
    text = underlying_ref(ref).strip()
    if not text.lower().startswith(('http://', 'https://')):
        return None
    try:
        return urlsplit(text)
    except ValueError:
        return None


def normalize_source_ref(ref):
    """重複判定用の出典。スキーム・ホストの小文字化、末尾スラッシュ・フラグメント・utm_* の除去。"""
    parts = split_url(ref)
    if parts is None:
        return underlying_ref(ref).strip()
    userinfo, at, host = parts.netloc.rpartition('@')
    query = '&'.join(q for q in parts.query.split('&') if q and not q.split('=', 1)[0].lower().startswith('utm_'))
    return urlunsplit((parts.scheme.lower(), userinfo + at + host.lower(), parts.path.rstrip('/'), query, ''))


def source_domain(ref):
    """異なるドメインの数え方に使うホスト名。URLでない出典は None。"""
    parts = split_url(ref)
    if parts is None or not parts.hostname:
        return None
    return parts.hostname.lower().removeprefix('www.')


def recorded_within_deadline(evidence, deadline):
    """台帳が記録した時刻（UTC）が、日本時間で期限日の終わりまでか。自己申告の collected_at は見ない。"""
    if not deadline:
        return True
    at = datetime.datetime.strptime(evidence['recorded_at'], '%Y-%m-%dT%H:%M:%SZ')
    return at.replace(tzinfo=datetime.timezone.utc).astimezone(TOKYO).date().isoformat() <= deadline


class Judge:
    kind = None

    def validate(self, pass_rule, kill_rule, deadline):
        raise NotImplementedError

    def evaluate(self, criteria, evidence, today, ask=None):
        """criteria: dict（pass_rule/kill_rule は解析済み）、evidence: 証拠dictのリスト、
        today: 'YYYY-MM-DD'、ask: 人間に選ばせる関数（TTYがないときNone）。
        判定できなければ None を返す（記録しない）。"""
        raise NotImplementedError


class EvidenceLevelJudge(Judge):
    """期限内に記録された strength >= min_level の証拠を出典の重複を除いて数え、min_count 件以上なら continue。
    min_distinct_domains があれば、それらの異なるドメイン数も必要。
    期限を過ぎて未達で、kill_rule.on_deadline_without_pass が真なら kill。どちらでもなければ None。"""
    kind = 'evidence_level'

    def validate(self, pass_rule, kill_rule, deadline):
        if not {'min_level', 'min_count'} <= set(pass_rule) <= {'min_level', 'min_count', 'min_distinct_domains'}:
            raise RuleError('evidence_level の pass は {"min_level":1〜5, "min_count":1以上} と、'
                            '任意の "min_distinct_domains":1以上 だけを指定します')
        for key, low, high in (('min_level', 1, 5), ('min_count', 1, None), ('min_distinct_domains', 1, None)):
            if key not in pass_rule:
                continue
            value = pass_rule[key]
            if type(value) is not int or value < low or (high is not None and value > high):
                raise RuleError(f'pass.{key} が範囲外です: {value!r}')
        if set(kill_rule) - {'on_deadline_without_pass'}:
            raise RuleError('evidence_level の kill に指定できるのは on_deadline_without_pass だけです')
        if 'on_deadline_without_pass' in kill_rule and type(kill_rule['on_deadline_without_pass']) is not bool:
            raise RuleError('kill.on_deadline_without_pass は true/false です')
        if kill_rule.get('on_deadline_without_pass') is not True:  # 中止できない条件は仮説を止めたままにする
            raise RuleError('evidence_level の kill_rule は必須です（{"on_deadline_without_pass":true}）')
        if not deadline:
            raise RuleError('期限切れでの中止には --deadline が必要です')

    def evaluate(self, criteria, evidence, today, ask=None):
        rule = criteria['pass_rule']
        deadline = criteria['deadline']
        usable = [e for e in evidence if recorded_within_deadline(e, deadline)]
        late = len(evidence) - len(usable)
        distinct = {}
        for e in usable:
            if e['strength'] >= rule['min_level']:
                distinct.setdefault(normalize_source_ref(e['source_ref']), e)
        domains = {source_domain(e['source_ref']) for e in distinct.values()} - {None}
        need_domains = rule.get('min_distinct_domains', 0)
        counted = (f"段階{rule['min_level']}以上が重複を除いて{len(distinct)}件（必要{rule['min_count']}件）"
                   + (f"、{len(domains)}ドメイン（必要{need_domains}）" if need_domains else '')
                   + (f"。期限後に記録された{late}件は数えない" if late else ''))
        if len(distinct) >= rule['min_count'] and len(domains) >= need_domains:
            return Verdict('continue', f'evidence_level: {counted}で合格',
                           [e['id'] for e in distinct.values()], 'rule')
        if deadline and today > deadline and criteria['kill_rule'].get('on_deadline_without_pass'):
            return Verdict('kill',
                           f'evidence_level: 期限{deadline}を過ぎて{counted}。kill_rule.on_deadline_without_pass',
                           [e['id'] for e in usable], 'rule')
        return None


class HumanJudge(Judge):
    """hiro が端末で continue / kill / scale / revise を選ぶ。"""
    kind = 'human'

    def validate(self, pass_rule, kill_rule, deadline):
        for name, rule in (('pass', pass_rule), ('kill', kill_rule)):
            if set(rule) - {'prompt'} or not isinstance(rule.get('prompt', ''), str):
                raise RuleError(f'human の {name} に指定できるのは {{"prompt":"判断の観点"}} だけです')

    def evaluate(self, criteria, evidence, today, ask=None):
        if ask is None:
            raise NeedsHuman('human 判定は端末（TTY）からの入力が必要です')
        outcome = ask(criteria, evidence)
        if outcome not in OUTCOMES:
            raise RuleError(f'不正な選択: {outcome!r}')
        return Verdict(outcome, f'human: hiro が端末で {outcome} を選択',
                       [e['id'] for e in evidence], 'hiro')


class TestPassJudge(Judge):
    """自動テストの合否で判定する（v0は未実装。テスト結果の取り込み経路が未定のため）。"""
    kind = 'test_pass'

    def validate(self, pass_rule, kill_rule, deadline):
        raise NotImplementedError('test_pass 判定器は v0 では未実装です')

    def evaluate(self, criteria, evidence, today, ask=None):
        raise NotImplementedError('test_pass 判定器は v0 では未実装です')


class MetricThresholdJudge(Judge):
    """指標が閾値を満たすかで判定する（v0は未実装。指標の取り込み経路が未定のため）。"""
    kind = 'metric_threshold'

    def validate(self, pass_rule, kill_rule, deadline):
        raise NotImplementedError('metric_threshold 判定器は v0 では未実装です')

    def evaluate(self, criteria, evidence, today, ask=None):
        raise NotImplementedError('metric_threshold 判定器は v0 では未実装です')


JUDGES = {j.kind: j for j in (EvidenceLevelJudge(), HumanJudge(), TestPassJudge(), MetricThresholdJudge())}
