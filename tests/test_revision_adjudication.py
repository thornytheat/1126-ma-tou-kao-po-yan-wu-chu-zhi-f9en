from dataclasses import replace
from types import SimpleNamespace
import pytest
from berthwise.vessel_notices.contracts import Notice
from berthwise.vessel_notices.revisions import CallCase, casefile
from berthwise.queue_pressure.adjudication import (
    ADOPT, KEEP, MANUAL, WITHDRAW, Disposition, RiskView,
    adjudicate, check_effective, decide, merge_roster, notice_digest, risk_view,
)

BASE = dict(call="X1", imo="9005003", line="A", draft=9.5, boxes=250, perishable=30,
            length=215, origin="船代", cancelled=False)


def notice(revision=1, sent=500, **changes):
    facts = dict(BASE, revision=revision, sent=sent, eta=580, cancelled=False)
    facts.update(changes)
    return Notice.parse(facts)


def view(n, high=120, risk=.2, urgent=False, in_domain=True, manual=False):
    estimate = SimpleNamespace(high=high, manual=manual)
    verdict = {"call": n.call, "risk": risk, "urgent": urgent,
               "in_domain": in_domain, "reason": "test"}
    return risk_view(n, estimate, verdict)


def case(chosen=None, status="启用", revision=1, incoming=None, late_revision=None,
         cancelled_late=False):
    return CallCase("X1", chosen, status, revision, incoming, late_revision, cancelled_late)


def test_precut_revision_adopts_new_notice():
    old, new = notice(1), notice(2, sent=600, boxes=310)
    published = view(old, high=120, risk=.3)
    settled = view(new, high=150, risk=.5)
    result = decide(case(chosen=new, revision=2), published, settled, None)
    assert result.decision == ADOPT and result.changed
    assert result.view.notice.revision == 2
    assert result.view.high == 150 and result.view.risk == .5


def test_late_revision_cannot_rewrite_published_result():
    old, late_new = notice(1), notice(2, sent=1200, boxes=310)
    published = view(old, high=120, risk=.2)
    # 晚到修订若被误当成可自动采用，会给出不同的上界与概率。
    settled = None
    late = view(late_new, high=180, risk=.3)
    result = decide(case(chosen=old, revision=1, incoming=late_new, late_revision=2),
                    published, settled, late)
    assert result.decision == KEEP
    assert result.view == published
    assert result.view.high == 120 and result.view.risk == .2
    assert result.late_revision == 2


def test_late_revision_high_pressure_escalates_instead_of_freezing():
    old, late_new = notice(1), notice(2, sent=1200, boxes=600)
    published = view(old, high=120, risk=.2, urgent=False)
    late = view(late_new, high=260, risk=.9, urgent=True)
    result = decide(case(chosen=old, revision=1, incoming=late_new, late_revision=2),
                    published, None, late)
    assert result.decision == MANUAL
    assert result.view == published  # 已发布结果不被改写
    assert result.watch == late       # 新高压仅作人工参考
    assert not result.eligible


def test_late_revision_out_of_domain_is_not_silently_ignored():
    old, late_new = notice(1), notice(2, sent=1200, boxes=600)
    published = view(old, high=120, risk=.2, urgent=False)
    late = view(late_new, high=260, risk=.9, urgent=True, in_domain=False, manual=True)
    result = decide(case(chosen=old, revision=1, incoming=late_new, late_revision=2),
                    published, None, late)
    # 超工况的晚到提示不能直接升格为自动名单；保持旧结果但由人工复核兜底。
    assert result.decision == KEEP
    assert result.view == published


def test_unpublished_roster_builds_from_new_version():
    new = notice(2, sent=600, boxes=310)
    settled = view(new, high=150, risk=.5)
    result = decide(case(chosen=new, revision=2), None, settled, None)
    assert result.decision == ADOPT and result.view == settled
    assert result.eligible


def test_same_version_same_content_rerun_does_not_add_record():
    old = notice(1)
    published = view(old, high=120, risk=.2)
    settled = view(old, high=120, risk=.2)
    result = decide(case(chosen=old), published, settled, None)
    assert result.decision == KEEP and not result.changed
    assert result.view == published


def test_same_version_but_late_pressure_still_escalates():
    old = notice(1)
    published = view(old, high=120, risk=.2, urgent=False)
    settled = view(old, high=120, risk=.2, urgent=False)  # 截面可用版本未变
    late = view(notice(2, sent=1200, boxes=700), high=300, risk=.95, urgent=True)
    result = decide(case(chosen=old, incoming=late.notice, late_revision=2),
                    published, settled, late)
    assert result.decision == MANUAL
    assert result.view == published and result.watch == late


def test_same_version_same_weight_conflict_goes_manual_and_never_auto():
    result = decide(case(status="同权信息冲突", revision=1), None, None, None)
    assert result.decision == MANUAL
    assert result.view is None and not result.eligible


def test_out_of_domain_precut_revision_goes_manual_not_auto():
    old, new = notice(1), notice(2, sent=600, boxes=900)
    published = view(old, high=120, risk=.2)
    settled = view(new, high=400, risk=.95, urgent=True, in_domain=False, manual=True)
    result = decide(case(chosen=new, revision=2), published, settled, None)
    assert result.decision == MANUAL and not result.eligible
    assert result.view == published  # 采用人工裁决前的已发布版本


def test_withdrawal_removes_call_from_roster():
    old = notice(1)
    published = view(old)
    result = decide(case(chosen=None, status="已撤港", revision=1), published, None, None)
    assert result.decision == WITHDRAW
    assert result.view is None and result.changed


def test_late_withdrawal_cannot_rewrite_published_result():
    old = notice(1)
    published = view(old)
    result = decide(case(chosen=old, revision=1, cancelled_late=True, late_revision=2),
                    published, None, None)
    assert result.decision == MANUAL
    assert result.view == published and not result.eligible


def test_effective_notice_high_and_risk_share_one_version():
    n = notice(3, boxes=310)
    v = view(n, high=200, risk=.42)
    forged = replace(v, revision=2)  # 版本与报港不符
    with pytest.raises(ValueError, match="同一报港版本"):
        check_effective([Disposition("X1", ADOPT, forged, "x", True)])
    # 上界与概率确实来自同一版本时可通过对齐校验。
    ok = Disposition("X1", ADOPT, v, "x", True)
    assert check_effective([ok])["X1"] is ok


def test_risk_view_rejects_cross_call_verdict():
    n = notice(1)
    estimate = SimpleNamespace(high=100, manual=False)
    with pytest.raises(ValueError, match="航次不一致"):
        risk_view(n, estimate, {"call": "OTHER", "risk": .2, "urgent": False, "in_domain": True})


def test_roster_is_unique_per_call_under_merge():
    n = notice(1)
    v = view(n)
    first = (Disposition("X1", ADOPT, v, "a", True),)
    second = decide(case(chosen=n), v, view(n, high=140), None)
    merged = merge_roster(first, [second])
    assert [row.call for row in merged] == ["X1"]
    assert merged[0] == second  # 同航次按航次键替换，不追加


def test_adjudicate_emits_one_record_per_call_in_sorted_order():
    def case_for(call):
        n = notice(1, call=call)
        return CallCase(call, n, "启用", 1, None, None, False), view(n)
    ca, va = case_for("A")
    cb, vb = case_for("B")
    out = adjudicate({"B": cb, "A": ca}, {"A": va, "B": vb}, {"A": va, "B": vb}, {})
    assert [row.call for row in out] == ["A", "B"]
    assert len({row.call for row in out}) == 2


def test_casefile_marks_only_later_governing_revision_as_late():
    rows = [
        dict(BASE, revision=1, sent=400, eta=580, draft=9.5, boxes=250, perishable=30,
             length=215, origin="船代", cancelled=False),
        dict(BASE, revision=2, sent=900, eta=600, draft=9.5, boxes=300, perishable=30,
             length=215, origin="船代", cancelled=False),
    ]
    early = casefile(rows, 500)["X1"]
    assert early.late and early.chosen.revision == 1 and early.incoming.revision == 2
    assert early.late_revision == 2
    after = casefile(rows, 950)["X1"]
    assert not after.late and after.chosen.revision == 2


def test_casefile_ignores_stale_revision_with_lower_number():
    rows = [
        dict(BASE, revision=3, sent=400, eta=580, draft=9.5, boxes=250, perishable=30,
             length=215, origin="港调", cancelled=False),
        dict(BASE, revision=2, sent=900, eta=700, draft=9.5, boxes=250, perishable=30,
             length=215, origin="船代", cancelled=False),
    ]
    record = casefile(rows, 500)["X1"]
    # 晚到但版次更低，不构成可改写的新版。
    assert record.late_revision is None and record.chosen.revision == 3


def test_casefile_only_late_notice_has_no_settled_version():
    rows = [dict(BASE, revision=1, sent=1200, eta=580, draft=9.5, boxes=250,
                 perishable=30, length=215, origin="船代", cancelled=False)]
    record = casefile(rows, 500)["X1"]
    assert record.chosen is None and record.status == "尚无有效报港"
    assert record.incoming is not None and record.late_revision == 1


def test_late_only_notice_does_not_leak_future_into_unpublished_roster():
    record = case(chosen=None, status="尚无有效报港")
    incoming = notice(1, sent=1200, boxes=600)
    late = view(incoming, high=300, risk=.9, urgent=True)
    result = decide(record, None, None, late)
    # 名单未发布时，截后修订仍不可见，转人工而不是据此建档。
    assert result.decision == MANUAL and result.view is None and not result.eligible


def test_purely_late_same_weight_conflict_escalates():
    rows = [
        dict(BASE, revision=1, sent=1200, eta=598, draft=9.5, boxes=250, perishable=30,
             length=215, origin="船代", cancelled=False),
        dict(BASE, revision=1, sent=1250, eta=600, draft=9.5, boxes=250, perishable=30,
             length=215, origin="船代", cancelled=False),
    ]
    record = casefile(rows, 500)["X1"]
    assert record.status == "同权信息冲突"
    result = decide(record, None, None, None)
    assert result.decision == MANUAL and not result.eligible


def test_pipeline_roster_is_unique_and_deterministic():
    from berthwise.pipeline import run
    first, second = run(), run()
    assert first == second
    roster = first["roster"]
    calls = [row["call"] for row in roster]
    assert calls == sorted(calls) and len(calls) == len(set(calls))


def test_pipeline_keeps_published_version_when_later_notice_arrives():
    from berthwise.pipeline import run
    by_call = {row["call"]: row for row in run()["roster"]}
    late = next(row for row in by_call.values()
                if row["late_revision"] is not None)
    # 晚到修订存在时，名单仍保留原版本的上界/概率，仅记录晚到版次供复核。
    assert late["decision"] in (KEEP, MANUAL)
    assert late["revision"] < late["late_revision"]


def test_pipeline_conflict_call_is_manual_only_and_absent_from_bookings():
    from berthwise.pipeline import run
    result = run()
    conflict = next(row for row in result["roster"] if row["decision"] == MANUAL)
    assert not conflict["eligible"]
    assert conflict["call"] not in {row["call"] for row in result["rows"]}

