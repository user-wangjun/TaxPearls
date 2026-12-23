"""Version-bound screening reviews. No policy or rule approvals are written here."""
from decimal import Decimal
import hashlib
import json
from pathlib import Path

CATALOG = json.loads((Path(__file__).resolve().parents[2] /
                      'data/policy-expansion/rule_review.json').read_bytes())

ROLES = {'direct': '条款口径', 'conditional': '须确认适用条件', 'background': '背景参考',
         'pending': '原件待复核', 'historical': '历史参考', 'unrelated': '与本指标无关'}


def review_for(rule):
    review = CATALOG['rules'].get(rule.get('rule_code'))
    if review and review['rule_id'] == rule['rule_id']:
        return review
    return None


def active_edge(review, edge):
    # Obsolete background pointers stay in the audit trail, never in the required set.
    return not (review and edge['relation_type'] == 'PROVIDES_CONTEXT'
                and review['links'].get(edge['from_id']) in ('historical', 'unrelated'))


def scope_check(review, clause):
    """Never transfer a mapping to edited text simply because the ID survived."""
    cid = clause['clause_id']
    if not review or cid not in review['links']:
        return None
    ref = CATALOG['clauses'][cid]
    role = review['links'][cid]
    if hashlib.sha256(clause['content'].encode()).hexdigest() != ref['text_sha256']:
        return {'role': 'pending', 'label': '条款版本变化', 'scope': '须重新核对条款内容和关联。'}
    return {'role': role, 'label': ROLES[role], 'scope': ref['scope']}


def business(bundle, supplied):
    fact = bundle['fact_assessment']
    check = bundle['check']
    if fact['status'] != 'FACT_CONFIRMED':
        return ('missing', '缺少核对数据') if fact['status'] == 'FACT_INCOMPLETE' else ('pending', '取数或口径待确认')
    if check['rule_code'] == 'VAT-R01':
        if fact.get('amount') is None:
            return 'pending', '差额待确认'
        return ('equal', '开票与申报金额一致') if Decimal(fact['amount']) == 0 else ('difference', '开票与申报存在差额')
    if check['rule_code'] == 'R-025' and check.get('fact_evaluation') == 'FALSE':
        # Strict 'above' in the internal screen cannot decide equality with a statutory threshold.
        values = {f['name']: Decimal(f['value']) for f in bundle['facts']
                  if f['state'] == 'known' and not f.get('is_calculation')}
        if ('小规模.计税期全部应税销售额' in values and
                values['小规模.计税期全部应税销售额'] == values.get('小规模.适用起征点限额')):
            return 'pending', '销售额恰好达到起征点，需单独核对免税申报'
    outcome = check.get('fact_evaluation')
    if outcome not in ('TRUE', 'FALSE'):
        return 'pending', '核对条件尚不完整'
    if outcome == 'TRUE':
        return 'triggered', '触发业务筛查条件'
    # A comparison within tolerance need not be an exact match. Ratios and
    # compound tests are screens, not equality checks.
    conditions = bundle['conditions']
    if len(conditions) == 1:
        condition = conditions[0]
        logic = json.loads(condition.get('notes') or '{}').get('logic', {})
        measured = supplied.get(condition['left_metric_id'], {}).get('measured')
        if (logic.get('type') in ('amount_mismatch', 'deviation')
                and logic.get('direction', 'absolute') == 'absolute' and measured is not None):
            if Decimal(measured) == 0:
                return 'equal', '核对两侧数值一致'
            return 'within_tolerance', '存在差异，未超过筛查阈值'
    return 'clear', '未触发业务筛查条件'


def assess(bundle, review, supplied):
    state, label = business(bundle, supplied)
    items = bundle['policy_evidence'] + bundle['policy_leads']
    refs = [p for p in items if p.get('link_review')]
    basis = [p for p in refs if p['link_review']['role'] == 'direct'
             and p['applicability'] == 'applicable' and p['required'] and not p.get('retrieval_only')]
    codes = {g['code'] for g in bundle['gaps']}
    approval = not codes.intersection({'rule_unapproved', 'relationship_pending', 'rule_logic_pending'})
    applicable = approval and bool(basis) and not codes.intersection({
        'required_clause_inapplicable', 'policy_review', 'rule_period', 'rule_region', 'entity_pending',
        'rule_source_changed', 'change_pending', 'change_source_missing', 'policy_evidence_missing'})
    taxpayer = bundle['task'].get('taxpayer_type')
    types = review['taxpayer_types']
    if types and taxpayer not in types:
        applicable = False
        policy = '纳税人类型待确认' if not taxpayer else '纳税人类型不适用'
    elif applicable:
        policy = '已核对本期适用依据'
    elif not any(r in ('direct', 'conditional', 'pending') for r in review['links'].values()):
        policy = '仅有背景依据，筛查阈值由项目设定'
    elif not refs:
        policy = '未取得本期及本地区适用的关联条款'
    elif not approval:
        policy = '规则或关联待审核'
    else:
        policy = '条款适用条件或期间待核实'
    counts = {role: sum(p['link_review']['role'] == role for p in refs) for role in ROLES}
    if refs:
        policy += '。' + '、'.join(f'{ROLES[role]} {n} 条' for role, n in counts.items() if n)
    risk = bundle['risk_assessment']['status']
    if types and taxpayer and taxpayer not in types:
        conclusion = '本项不适用'
    elif risk == 'NOT_APPLICABLE':
        conclusion = '本项不适用'
    elif state in ('missing', 'pending'):
        conclusion = '资料或口径待核对，暂不判定'
    elif state in ('difference', 'triggered'):
        conclusion = '发现业务线索，风险仍待核查'
    elif risk == 'RISK_CANDIDATE':
        conclusion = '风险线索待核实'
    elif applicable and risk == 'NO_RISK_SIGNAL' and not codes and bundle['bundle_status'] == 'ready':
        conclusion = '本项未发现风险信号'
    else:
        conclusion = '税务风险待复核'
    return {'fact_state': state, 'business': label, 'policy': policy, 'risk': conclusion,
            'basis_confirmed': applicable, 'review': review['review'], 'references': len(refs),
            'rule_approved': 'rule_unapproved' not in codes,
            'relationships_approved': 'relationship_pending' not in codes,
            'reference_counts': counts}
