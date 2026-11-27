"""报港修订入口的候泊风险裁决。

本模块把「最新报港」与「已发布风险结果」对齐成一份唯一处置名单。每条记录
只保留一个有效版本：占泊上界与候泊概率必须由同一报港版本计算，绝不把新
报港的箱量/到港与旧版本的预测混用。

裁决依据三件事：

* 修订是否早于截面——晚到修订不能改写已发布结果；
* 预测是否在训练工况内——超分布时转为人工，不自动放行；
* 名单是否已发布——尚未发布时按新版建立，已发布时只接受截面前的修订。

同版同权内容冲突的航次没有可信版本，直接转人工且不进入自动名单；同一航次
重跑只会产出唯一一条记录，不会追加重复行。
"""

from dataclasses import dataclass
from hashlib import sha256
from math import ceil

from ..vessel_notices.revisions import content_key

ADOPT = "采用新报港"
KEEP = "保留旧结果"
MANUAL = "转人工"
WITHDRAW = "撤港"

AUTOMATIC = (ADOPT, KEEP)
DECISIONS = (ADOPT, KEEP, MANUAL, WITHDRAW)


@dataclass(frozen=True, slots=True)
class RiskView:
    """同一报港版本内的有效报港、占泊上界与候泊概率。"""

    call: str
    revision: int
    digest: str
    high: int
    risk: float
    urgent: bool
    in_domain: bool
    manual: bool
    notice: object

    @property
    def version(self) -> tuple[int, str]:
        return self.revision, self.digest


@dataclass(frozen=True, slots=True)
class Disposition:
    call: str
    decision: str
    view: RiskView | None
    reason: str
    changed: bool
    late_revision: int | None = None
    watch: RiskView | None = None

    @property
    def eligible(self) -> bool:
        """能否进入自动处置名单。"""
        return self.decision in AUTOMATIC and self.view is not None and not self.view.manual

    def as_record(self) -> dict:
        view = self.view
        return {
            "call": self.call,
            "decision": self.decision,
            "revision": view.revision if view else None,
            "late_revision": self.late_revision,
            "high": view.high if view else None,
            "risk": view.risk if view else None,
            "urgent": view.urgent if view else None,
            "eligible": self.eligible,
            "changed": self.changed,
            "reason": self.reason,
        }


def notice_digest(notice) -> str:
    """报港版本的内容指纹，用于识别同版同内容的重跑。"""
    payload = repr((notice.revision, content_key(notice)))
    return sha256(payload.encode()).hexdigest()[:12]


def risk_view(notice, estimate, verdict) -> RiskView:
    """把单个报港版本、滞港估计与候泊裁决绑定为一个不可拆分的视图。

    `estimate` 与 `verdict` 必须由同一航次、同一版本报港计算；航次不一致时
    直接拒绝，避免跨航次拼装。
    """
    tagged = verdict.get("call") if isinstance(verdict, dict) else None
    if tagged is not None and tagged != notice.call:
        raise ValueError("候泊概率与报港航次不一致")
    return RiskView(
        call=notice.call,
        revision=notice.revision,
        digest=notice_digest(notice),
        high=ceil(estimate.high),
        risk=float(verdict["risk"]),
        urgent=bool(verdict["urgent"]),
        in_domain=bool(verdict["in_domain"]),
        manual=bool(estimate.manual or not verdict["in_domain"]),
        notice=notice,
    )


def view_record(view: RiskView) -> dict:
    return {"call": view.call, "revision": view.revision, "digest": view.digest,
            "high": view.high, "risk": view.risk, "urgent": view.urgent,
            "in_domain": view.in_domain, "manual": view.manual}


def _row(call, decision, view, reason, *, changed=False, late=None, watch=None) -> Disposition:
    return Disposition(call, decision, view, reason, changed, late, watch)


def _late_pressure(published: RiskView | None, late: RiskView | None) -> bool:
    """晚到修订是否提示已发布结果未覆盖的真实高压（在域且新近转为紧急）。"""
    return (
        published is not None
        and late is not None
        and not late.manual
        and late.urgent
        and not published.urgent
    )


def decide(case, published: RiskView | None, settled: RiskView | None,
           late: RiskView | None) -> Disposition:
    """裁决单个航次采用新报港还是保留旧结果。

    三个输入分别对应三条裁决依据：

    * `settled`——修订早于截面，按本截面可用版本重算的风险视图；
    * `late`——修订晚于截面到达后重算的风险视图，只能提示不能改写；
    * `published`——已发布名单里的风险视图，`None` 表示该航次尚未发布。

    训练域由视图的 `manual` 体现（超出工况或缺乏近邻）；同版同权冲突的航次
    没有可信定版，直接转人工。任何「保留旧结果」的裁决在晚到修订提示真实高压
    时都会转人工，绝不静默冻结。
    """
    call = case.call
    late_revision = case.late_revision
    if case.status == "同权信息冲突":
        return _row(call, MANUAL, published, "同版同权内容冲突，隔离后人工裁决", late=late_revision)
    if case.cancelled_late:
        if published is None:
            return _row(call, MANUAL, None, "晚到撤港且名单未发布，交人工建档", late=late_revision)
        return _row(call, MANUAL, published, "晚到撤港不得改写已发布风险结果", late=late_revision)
    if case.status == "已撤港":
        return _row(call, WITHDRAW, None, "截面前撤港，移出处置名单",
                    changed=published is not None)
    if published is None:
        # 名单尚未发布：只能用截面可用的定版建立，晚到（截后）修订不可见。
        if settled is None:
            return _row(call, MANUAL, None, "本截面无可用报港")
        if settled.manual:
            return _row(call, MANUAL, settled, "名单未发布且预测超出训练工况，需人工复核",
                        late=late_revision)
        return _row(call, ADOPT, settled, "名单尚未发布，按新版建立候泊风险",
                    changed=True, late=late_revision)

    # 已发布名单存在。先判定是否应保留旧结果，再让晚到高压统一升格为人工。
    if settled is None or (settled.revision == published.revision
                           and settled.digest == published.digest):
        keep_reason = ("晚到修订不改写已发布风险结果" if case.late
                       else "与已发布结果同版同内容，重跑不新增记录")
        if not case.late and settled is None:
            keep_reason = "本截面无有效报港，保留已发布结果"
        outcome = _row(call, KEEP, published, keep_reason, late=late_revision)
    elif settled.manual:
        outcome = _row(call, MANUAL, published,
                       "修订早于截面但预测超出训练工况，转人工", late=late_revision)
    else:
        outcome = _row(call, ADOPT, settled, "修订早于截面，按新版重发候泊风险",
                       changed=True, late=late_revision)

    if outcome.decision == KEEP and _late_pressure(published, late):
        return _row(call, MANUAL, published,
                    "晚到修订提示真实高压，不得静默冻结，转人工",
                    late=late_revision, watch=late)
    return outcome


def adjudicate(cases, published: dict[str, RiskView], settled: dict[str, RiskView],
               late: dict[str, RiskView]) -> tuple[Disposition, ...]:
    """逐航次裁决，产出唯一的处置名单（每个航次一条记录）。

    `settled` 为修订早于截面的可自动采用版本，`late` 为晚到修订的参考版本，两者
    均以航次为键；同航次只会形成一条处置记录，重复执行不追加。
    """
    return tuple(
        decide(case, published.get(call), settled.get(call), late.get(call))
        for call, case in sorted(cases.items())
    )


def check_effective(dispositions) -> dict[str, Disposition]:
    """校验名单版本一致性与航次唯一性。"""
    seen: dict[str, Disposition] = {}
    for row in dispositions:
        if row.decision not in DECISIONS:
            raise ValueError(f"未知的处置裁决 {row.decision}")
        if row.view is None:
            continue
        if row.view.notice.call != row.call:
            raise ValueError("有效报港与处置航次不一致")
        if row.view.revision != row.view.notice.revision or row.view.digest != notice_digest(row.view.notice):
            raise ValueError("占泊上界与候泊概率须来自同一报港版本")
        if row.call in seen:
            raise ValueError("同航次处置记录重复")
        seen[row.call] = row
    return seen


def merge_roster(existing, additions) -> tuple[Disposition, ...]:
    """把新裁决并入既有名单；同航次按航次键替换而非追加。"""
    merged = {row.call: row for row in existing}
    for row in additions:
        merged[row.call] = row
    return tuple(merged[call] for call in sorted(merged))
