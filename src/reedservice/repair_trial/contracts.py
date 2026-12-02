"""返修表现排序试验（M8）。

试验以工单为单位分桶：同一工单首次经过预约接口时确定性分配到
``control``（旧排序）或 ``treatment``（按返修表现重排），之后改期只
复用原分组。处理组新排序只接纳返修记录达标的档期；凑不齐目标档数时，
用旧排序中尚未入列的可约档期补位，并逐档标注来源。

到店回报以 ``report_id`` 幂等，且必须能与该工单实际展示过的档期对账；
台账侧的曝光明细（``slot_exposures``）是对账依据。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from ..schema import ContractError, integer, key, number, temporal

STAGE = 'repair_trial'
EXPERIMENT = 'repair-ranking-v1'
EPOCH = '2026-12'

ARM_CONTROL = 'control'
ARM_TREATMENT = 'treatment'
ARMS = (ARM_CONTROL, ARM_TREATMENT)

ROLE_LEGACY_ORDER = 'legacy_order'
ROLE_REPAIR_NATIVE = 'repair_native'
ROLE_LEGACY_BORROWED = 'legacy_borrowed'

GROUPING_RULE = (
    '试验组按工单首次分配结果固定，改期不换组：借用旧排序补位的档期仍属于该工单所在的'
    '处理组，其到店计入处理组到店率（意向性归组）。同时每档带 ranking_role 来源标记：'
    'repair_native 为新排序原生档期，legacy_borrowed 为借用旧排序补位档期；按排序出处'
    '回读时，借档到店单独归入 legacy_borrowed 来源桶，不记作新排序原生成绩。'
    '到店回报只接受该工单在 slot_exposures 中实际展示过的档期，同一 report_id 重试不重复入账。'
)


def assignment_bucket(work_order: str, experiment: str = EXPERIMENT) -> int:
    digest = hashlib.sha256(f'{experiment}\x1f{work_order}'.encode('utf-8')).hexdigest()
    return int(digest, 16) % 100


def assign_arm(work_order: str, arm_ratio: float = 0.5, experiment: str = EXPERIMENT) -> tuple[str, int]:
    bucket = assignment_bucket(work_order, experiment)
    return (ARM_TREATMENT if bucket < round(arm_ratio * 100) else ARM_CONTROL), bucket


@dataclass(frozen=True, slots=True)
class RepairTrialPolicy:
    ref: str
    experiment: str
    starts: int
    ends: int | None
    arm_ratio: float
    min_observed: int
    min_closed: int
    closure_weight: float
    return_weight: float
    target_choices: int

    @classmethod
    def parse(cls, row):
        unknown = row.keys() - {'ref', 'experiment', 'starts', 'ends', 'arm_ratio', 'min_observed',
                               'min_closed', 'closure_weight', 'return_weight', 'target_choices'}
        if unknown:
            raise ContractError('unknown_trial_field', min(unknown))
        begin, end = temporal(row)
        closure_weight = number(row.get('closure_weight', 0.6), 'closure_weight', 0, 1)
        return_weight = number(row.get('return_weight', 0.4), 'return_weight', 0, 1)
        if closure_weight + return_weight <= 0:
            raise ContractError('invalid_trial_weights', 'repair score needs a positive weight')
        return cls(
            key(row.get('ref', 'repair-ranking-policy'), 'ref'),
            key(row.get('experiment', EXPERIMENT), 'experiment'),
            begin, end,
            number(row.get('arm_ratio', 0.5), 'arm_ratio', 0, 1),
            integer(row.get('min_observed', 10), 'min_observed', 0, 10_000),
            integer(row.get('min_closed', 1), 'min_closed', 0, 10_000),
            closure_weight, return_weight,
            integer(row.get('target_choices', 2), 'target_choices', 1, 20),
        )

    def dump(self):
        return {'ref': self.ref, 'experiment': self.experiment, 'starts': self.starts,
                'ends': self.ends, 'arm_ratio': self.arm_ratio, 'min_observed': self.min_observed,
                'min_closed': self.min_closed, 'closure_weight': self.closure_weight,
                'return_weight': self.return_weight, 'target_choices': self.target_choices}

    @property
    def epoch(self):
        return f'{self.experiment}@{self.ref}'


def default_policy(at: int = 0) -> RepairTrialPolicy:
    return RepairTrialPolicy('repair-ranking-default', EXPERIMENT, 0, None, 0.5, 10, 1, 0.6, 0.4, 2)


def active_policy(rows, at: int) -> RepairTrialPolicy:
    editions = [RepairTrialPolicy.parse(row) if isinstance(row, dict) else row for row in rows]
    enabled = [edition for edition in editions if edition.starts <= at and (edition.ends is None or at < edition.ends)]
    if not enabled:
        return default_policy(at)
    return min(enabled, key=lambda edition: (-edition.starts, edition.ref))


@dataclass(frozen=True, slots=True)
class ArrivalReport:
    report_id: str
    work_order: str
    slot_ref: str
    arrived_at: int
    actor: str | None

    @classmethod
    def parse(cls, raw, actor=None):
        if not isinstance(raw, dict):
            raise ContractError('invalid_body', 'arrival report must be a JSON object')
        unknown = raw.keys() - {'report_id', 'work_order', 'slot_ref', 'arrived_at', 'actor'}
        if unknown:
            raise ContractError('unknown_report_field', min(unknown))
        claimed_actor = raw.get('actor', actor)
        if actor is not None and claimed_actor is not None and claimed_actor != actor:
            raise ContractError('actor_mismatch', 'the report actor is determined by the gateway')
        return cls(
            key(raw.get('report_id'), 'report_id'),
            key(raw.get('work_order'), 'work_order'),
            key(raw.get('slot_ref'), 'slot_ref'),
            integer(raw.get('arrived_at', 0), 'arrived_at', 0, 32_503_680_000),
            key(claimed_actor, 'actor') if claimed_actor is not None else None,
        )

    def dump(self):
        return {'report_id': self.report_id, 'work_order': self.work_order, 'slot_ref': self.slot_ref,
                'arrived_at': self.arrived_at, 'actor': self.actor or 'operator'}


def verify_policy(row, existing):
    for ref, previous in existing.items():
        if ref == row.ref:
            continue
        if row.starts == previous['starts']:
            raise ContractError('ambiguous_trial_publication', ref)
