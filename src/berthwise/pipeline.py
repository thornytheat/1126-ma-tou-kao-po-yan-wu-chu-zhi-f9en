import json
from dataclasses import asdict
from pathlib import Path
from .tide_slices.wind_windows import adjust_weather
from .dwell_estimator.backtesting import compare_k, readable
from .queue_pressure.calibration_review import replay_outcomes
from .queue_pressure.adjudication import (adjudicate, risk_view, view_record,
                                          check_effective, MANUAL)
from .berth_assignment.switching import try_exceptions
from .turnaround_review.handover_log import audit_actual
from .vessel_notices.revisions import casefile, snapshot
from .vessel_notices.service import register_notices, line_workload
from .tide_slices.service import plan_from_hydro, summarize_windows
from .dwell_estimator.service import learn, estimate_all, duration_evidence
from .queue_pressure.service import train_pressure, flag_queue
from .berth_assignment.service import request_for, book, committed_blocks
from .turnaround_review.service import finalize, check_records, outcome_groups

SAMPLE = Path(__file__).resolve().parents[2] / "sample_data"

def load(name):
    return json.loads((SAMPLE / name).read_text(encoding="utf-8"))

def _windows(ships, forecasts, controls, moment, constraints):
    planned=plan_from_hydro(ships,forecasts,controls["berths"],moment,controls["horizon"])
    return adjust_weather(planned,constraints["reports"],constraints["policy"],moment)

def _views(ships, forecasts, controls, moment, constraints, yard, model, pressure):
    slots,notes=_windows(ships,forecasts,controls,moment,constraints)
    stay=estimate_all(model,ships,slots,yard)
    flags=flag_queue(pressure,ships,stay,slots,moment,yard)
    views={ship.call:risk_view(ship,stay[ship.call],flags[ship.call]) for ship in ships}
    return slots,stay,flags,views,notes

def run(capacity: int | None=None) -> dict:
    cap = 7 if capacity is None else capacity
    if type(cap) is not int or not 1<=cap<=100:
        raise ValueError("排靠航次数应在 1 至 100")
    controls=load("sector_controls.json")
    controls["capacity"]=cap
    moment=controls["at"]
    published_at=controls.get("published_at",moment)
    past=load("completed_calls.json")
    forecasts=load("harbor_tidal_bulletin.json")
    constraints=load("pilot_wind_forecasts.json")
    raw_notices=load("pilot_notices.json")

    inbox=register_notices(raw_notices,moment)
    fleet=inbox.active
    windows,weather_notes=_windows(fleet,forecasts,controls,moment,constraints)
    prior_error=readable(compare_k(past,[(620,755),(755,890)]))
    model=learn(past,moment)
    queue_labels=load("anchorage_outcomes.json")
    pressure=train_pressure(queue_labels,controls["training_cutoff"],moment)
    replay=train_pressure(queue_labels,controls["training_cutoff"]-110,controls["training_cutoff"])
    queue_accuracy=replay_outcomes(replay,queue_labels,controls["training_cutoff"],moment)

    # 三个同源世界，各自成批计算，绝不跨版本拼装上界与概率：
    #   published —— 发布截面可行版本，冻结为已发布名单的风险结果；
    #   settled   —— 本截面可行的新版，供早于截面的修订重算；
    #   late      —— 把晚到修订代入后的参考世界，仅供比对真实高压。
    published_fleet=snapshot(raw_notices,published_at).active
    _,published_est,_,published,_=_views(published_fleet,forecasts,controls,published_at,
                                         constraints,controls["yard"],model,pressure)

    cases=casefile(raw_notices,moment)
    moment_ships=[case.chosen for case in cases.values() if case.chosen is not None]
    _,_,_,settled,_=_views(moment_ships,forecasts,controls,moment,
                           constraints,controls["yard"],model,pressure)

    late_ships=[]
    for case in cases.values():
        if case.late and case.incoming is not None:
            late_ships.append(case.incoming)
        elif case.chosen is not None:
            late_ships.append(case.chosen)
    if any(case.late for case in cases.values()):
        _,_,_,late_views,late_notes=_views(late_ships,forecasts,controls,moment,
                                           constraints,controls["yard"],model,pressure)
    else:
        late_views,late_notes={},[]

    dispositions=adjudicate(cases,published,settled,late_views)
    effective=check_effective(dispositions)

    # 单一处置名单：每条航次只带一个有效版本，人工与冲突不进自动派工。
    # 潮位安全统一按本截面重验，占泊上界与候泊概率仍取自该版本的风险结果。
    effective_notices=[row.view.notice for row in dispositions if row.view is not None]
    booking_windows,_=_windows(effective_notices,forecasts,controls,moment,constraints)
    bookings_in=[]
    chosen_views={}
    for row in dispositions:
        if row.view is None:
            continue
        chosen_views[row.call]=row
        bookings_in.append(request_for(row.view.notice,booking_windows,row.view.high,row.view.risk,
                                       row.view.urgent,not row.eligible))
    assignments=book(tuple(bookings_in),cap)
    audit,bills=finalize(assignments,booking_windows,effective_notices,controls)
    downtime=try_exceptions(tuple(bookings_in),assignments,load("quay_incidents.json"),controls["reefer_fee"])
    transfer=audit_actual(assignments,load("signed_outturn_logs.json"),controls["horizon"]+120)
    groups=outcome_groups(assignments)
    rows=[]
    for booking in assignments:
        chosen=chosen_views[booking.call].view
        line=asdict(booking)
        line.update(route=chosen.notice.line, boxes=chosen.notice.boxes, reefers=chosen.notice.perishable,
                    high=chosen.high,risk=chosen.risk,
                    reason=booking.reason+" · "+effective[booking.call].reason)
        rows.append(line)
    series=[{"label":"接收申报","value":len(inbox.events)},
            {"label":"正式航次","value":len(fleet)},
            {"label":"有潮窗","value":sum(bool(parts) for parts in windows.values())},
            {"label":"可自动评估","value":sum(not app.manual for app in bookings_in)},
            {"label":"已排靠泊","value":sum(bool(x.berth) for x in assignments)}]
    roster=[row.as_record() for row in dispositions]
    auto=sum(row.eligible for row in dispositions)
    manual=sum(row.decision==MANUAL for row in dispositions)
    return {
        "metrics":{"开放航次":len(fleet),"已排靠泊":groups.get("安排靠泊",0),
                   "待处理航次":audit.waiting,"等泊总分钟":audit.wait_minutes,
                   "自动处置":auto,"人工转办":manual},
        "columns":{"call":"航次","route":"航线","boxes":"箱量","reefers":"冷藏箱",
                   "high":"占泊上界分","risk":"候泊概率","berth":"泊位","moor":"靠泊分钟",
                   "wait":"候泊分钟","state":"处置","reason":"证据"},
        "rows":rows,
        "roster":roster,
        "series":series,
        "stages":[
            {"title":"报港去重","summary":f"有效航次 {len(fleet)} 个，保留撤港及同权冲突证据",
             "records":[*inbox.events,*line_workload(inbox)]},
            {"title":"潮汐切片","summary":f"共 {sum(map(len,windows.values()))} 段安全泊位窗口",
             "records":summarize_windows(windows)+weather_notes},
            {"title":"滞港估计","summary":f"参考 {len(model.references)} 个结案航次",
             "records":duration_evidence(published_est,model)+prior_error},
            {"title":"候泊风险","summary":f"本班裁决 {len(dispositions)} 航次，自动 {auto}，人工 {manual}",
             "records":roster+[view_record(view) for view in published.values()]+late_notes+queue_accuracy},
            {"title":"靠泊调配","summary":f"本截面配额 {cap}，泊位已登记 {len(committed_blocks(assignments))} 个",
             "records":[asdict(row) for row in assignments]+downtime},
            {"title":"滞港复核","summary":"安全窗与泊位占用检查通过" if audit.cleared else "发现靠泊安全冲突",
             "records":check_records(audit,bills)+transfer},
        ],
    }
