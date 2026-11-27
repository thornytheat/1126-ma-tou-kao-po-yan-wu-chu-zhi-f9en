from collections import defaultdict
from dataclasses import dataclass
from .contracts import Notice, check_manifest

SOURCE_WEIGHT = {"船代": 10, "港调": 20, "值班复核": 30}

@dataclass(frozen=True, slots=True)
class Inbox:
    active: tuple[Notice, ...]
    events: tuple[dict, ...]

    def counts(self) -> dict[str, int]:
        summary = defaultdict(int)
        for event in self.events:
            summary[event["status"]] += 1
        return dict(summary)

def content_key(row):
    return (row.imo,row.line,row.eta,row.draft,row.boxes,row.perishable,row.length,row.cancelled)

def settle(rows):
    """在给定记录集中按版次与审签级别取得唯一定版。

    返回 (启用记录, 状态, 版次, 定版行)；记录集为空时状态为「尚无有效报港」。
    """
    if not rows:
        return None, "尚无有效报港", 0, None
    version = max(row.revision for row in rows)
    highest = max(SOURCE_WEIGHT.get(row.origin,0) for row in rows if row.revision == version)
    candidates = [row for row in rows if row.revision == version and SOURCE_WEIGHT.get(row.origin,0) == highest]
    if len({content_key(row) for row in candidates}) > 1:
        return None, "同权信息冲突", version, None
    chosen = max(candidates,key=lambda row:(row.sent,row.origin))
    if chosen.cancelled:
        return None, "已撤港", version, chosen
    return chosen, "启用", version, chosen

def choose(rows):
    current,status,version,_ = settle(rows)
    return current,status,version

def snapshot(raw_rows, cutoff):
    groups = defaultdict(list)
    events = []
    for row in raw_rows:
        try:
            record = Notice.parse(row)
            check_manifest(record)
        except (TypeError,ValueError) as error:
            events.append({"call":row.get("call","?"),"status":"隔离","message":str(error)})
            continue
        if record.sent > cutoff:
            events.append({"call":record.call,"status":"到达晚于本次截面","minute":record.sent})
            continue
        groups[record.call].append(record)
    active = []
    for key, items in sorted(groups.items()):
        current,status,rev = choose(items)
        events.append({"call":key,"status":status,"revision":rev,"reports":len(items)})
        if current is not None:
            active.append(current)
    events.sort(key=lambda row:(row["call"],row["status"],str(row)))
    return Inbox(tuple(active),tuple(events))

@dataclass(frozen=True, slots=True)
class CallCase:
    call: str
    chosen: Notice | None
    status: str
    revision: int
    incoming: Notice | None
    late_revision: int | None
    cancelled_late: bool = False

    @property
    def late(self) -> bool:
        return self.late_revision is not None

def casefile(raw_rows, cutoff):
    """按航次保留截面可用版本与最新到达版本，供名单裁决使用。

    `chosen` 是本截面（发布时点不晚于 `cutoff`）可用的有效版本，与 `snapshot`
    的边界一致；`incoming` 是整份轨迹里晚于截面到达且生效的新版。`late` 表示
    存在晚于截面的修订，`cancelled_late` 表示该晚到修订是撤港。晚到修订只能在
    人工复核中体现，不能改写已发布结果。
    """
    groups = defaultdict(list)
    for row in raw_rows:
        try:
            record = Notice.parse(row)
            check_manifest(record)
        except (TypeError,ValueError):
            continue
        groups[record.call].append(record)
    cases = {}
    for call, items in sorted(groups.items()):
        available = [record for record in items if record.sent <= cutoff]
        chosen, status, revision, _ = settle(available)
        incoming, incoming_status, incoming_revision, incoming_row = settle(items)
        later = incoming_row is not None and incoming_row.sent > cutoff
        governs = status != "启用" or incoming_revision >= revision
        conflict = incoming_status == "同权信息冲突" and governs
        cancelled_late = incoming_status == "已撤港" and later and governs
        late_revision = incoming_revision if (later and governs) else None
        active = incoming if (later and governs and incoming_status == "启用") else None
        if conflict:
            status = "同权信息冲突"
        cases[call] = CallCase(
            call=call,
            chosen=chosen,
            status=status,
            revision=revision,
            incoming=active,
            late_revision=late_revision,
            cancelled_late=cancelled_late,
        )
    return cases
