"""跨服务厅证照出纸核验与实体签领引擎。

把合成打印控制器（printer）、光学读出（optical）和签领柜台（desk）三类
设备消息，按实物纸号关联到同一条办理链路。场地与核准约定来自 site.json，
消息信封与 device_feed 的回放格式一致，仅使用 Python 标准库。

核心约定：
- 打印控制器的 done 只表示控制器完成，不作为双面合格依据；任一面缺失或
  不符时纸张转入 held，先查明实物去向。
- 卡纸取回后只能处置为 discarded（作废）或 retained（保留检查）；只有
  明确作废并退出交付范围的纸，补打请求才解除门禁。
- 同一受理件两张实物同时出现时进入 conflict，任何一张都不可签领。
- 改点时旧厅在制纸张未隔离或未由旧厅交付前，移交保持 pending。
- 补报读错发生在签领后：保留 handed 并开立核换；未签领同类纸只按号段
  或器具（同一打印器具）所及范围隔离。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# -- 实物纸状态 ---------------------------------------------------------------
LOADED = "loaded"            # 仍在纸匣，保持空白装匣状态
FED = "fed"                  # 已送纸，实物已离开纸匣，不再是空白纸
JAMMED = "jammed"            # 卡纸，等待实体取纸
EXITED = "exited"            # 到达出纸口，等待签领核验
HELD = "held"                # 已出纸但面读不全/不符，暂扣等待处置
RETRIEVED = "retrieved"      # 卡纸后取回，实物已隔离待明确处置
QUARANTINED = "quarantined"  # 疑点隔离，暂停交付与分配
DISCARDED = "discarded"      # 明确作废，退出交付范围
RETAINED = "retained"        # 保留检查：已隔离但未作废，补打仍不可接替
HANDED = "handed"            # 已实际签领给持证人

# 已查明去向、处于受控隔离或终态的实物
ISOLATED_STATES = {RETRIEVED, QUARANTINED, DISCARDED, RETAINED, HANDED}
# 出现在交付侧、可能互相构成重复交付的实物
DELIVERY_SIDE_STATES = {EXITED, HELD}

_SEGMENT_RE = re.compile(r"^[A-Za-z]+")


def segment_of(paper: str) -> str:
    """编号纸号段取字母前缀，例如 F003 -> F、C024 -> C。"""
    match = _SEGMENT_RE.match(paper)
    return match.group(0) if match else paper


@dataclass
class SheetState:
    """一张编号实物纸的全生命周期状态。"""

    paper: str
    kind: str
    cassette: str
    home_room: str
    state: str = LOADED
    case_id: Optional[str] = None
    job: Optional[str] = None
    boot: Optional[int] = None
    apparatus: Optional[str] = None
    reads: dict[str, dict[str, Any]] = field(default_factory=dict)
    jam_position: Optional[str] = None
    exited_room: Optional[str] = None
    exit_cursor: Optional[int] = None
    retrieved_cursor: Optional[int] = None
    disposition: Optional[str] = None
    handed: Optional[dict[str, Any]] = None
    flags: list[str] = field(default_factory=list)
    deliverable: bool = False


@dataclass
class Request:
    """签发 / 补打 / 核换请求及其门禁状态。"""

    kind: str  # issue | reprint | exchange
    room: str
    cursor: int
    status: str = "blocked"  # blocked | open | satisfied | closed
    job: Optional[str] = None
    paper: Optional[str] = None
    blocker: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class CaseState:
    case_id: str
    revision: int
    kind: str
    faces: dict[str, str]
    holder: str
    room: str
    ticket: Optional[str] = None
    requests: list[Request] = field(default_factory=list)
    sheets: list[str] = field(default_factory=list)
    transfer: Optional[dict[str, Any]] = None
    exchange: Optional[dict[str, Any]] = None
    conflict: bool = False


@dataclass
class JobState:
    job: str
    case_id: Optional[str] = None
    machine: Optional[str] = None
    done: bool = False


class HallEngine:
    """按消息顺序消费设备信封，维护实物、办件与柜台的一致性状态。"""

    def __init__(self, site: dict[str, Any]):
        self.site = site
        self.cases: dict[str, CaseState] = {}
        self.sheets: dict[str, SheetState] = {}
        self.jobs: dict[str, JobState] = {}
        self.machines: dict[str, dict[str, Any]] = {}
        self.violations: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.duty: dict[str, bool] = {}

        self.cassettes: dict[str, dict[str, Any]] = site["cassettes"]
        self.counters: dict[str, list[str]] = site["counters"]
        for room, counters in self.counters.items():
            for counter in counters:
                self.duty[counter] = True

        seen: set[str] = set()
        for cassette_id, cassette in self.cassettes.items():
            for paper in cassette["papers"]:
                if paper in seen:
                    raise ValueError(f"纸号 {paper} 在多个纸匣重复登记")
                seen.add(paper)
                self.sheets[paper] = SheetState(
                    paper=paper,
                    kind=cassette["kind"],
                    cassette=cassette_id,
                    home_room=cassette["room"],
                )

    # -- 公共入口 -------------------------------------------------------------

    def handle(self, message: dict[str, Any]) -> None:
        cursor = message.get("cursor")
        device = message.get("device")
        event = message.get("event")
        payload = message.get("payload")
        if not isinstance(payload, dict):
            self._violation(cursor, event, "载荷不是对象")
            return
        handler = getattr(self, f"_on_{device}_{event}", None)
        if handler is None:
            self._violation(cursor, f"{device}.{event}", "未登记的设备事件")
            return
        handler(cursor, payload)

    def run(self, messages: list[dict[str, Any]]) -> None:
        for message in messages:
            self.handle(message)

    # -- 柜台（desk）事件 -----------------------------------------------------

    def _on_desk_approved(self, cursor: int, payload: dict[str, Any]) -> None:
        case_id = payload.get("case")
        spec = self.site["cases"].get(case_id)
        if spec is None:
            self._violation(cursor, "desk.approved", "受理件不在核准版清单", case=case_id)
            return
        if payload.get("revision") != spec["revision"]:
            self._violation(cursor, "desk.approved", "核准版版本不一致", case=case_id)
            return
        if case_id in self.cases:
            self._violation(cursor, "desk.approved", "同一核准版重复受理", case=case_id)
            return
        case = CaseState(
            case_id=case_id,
            revision=spec["revision"],
            kind=spec["paper"],
            faces=dict(spec["faces"]),
            holder=spec["holder"],
            room=payload["room"],
        )
        case.requests.append(Request(kind="issue", room=case.room, cursor=cursor))
        self.cases[case_id] = case
        self._refresh_case(case)

    def _on_desk_authorization(self, cursor: int, payload: dict[str, Any]) -> None:
        case = self.cases.get(payload.get("case"))
        if case is None:
            self._violation(cursor, "desk.authorization", "授权票挂在未受理件上", **payload)
            return
        if payload.get("holder") != case.holder:
            self._violation(cursor, "desk.authorization", "授权持证人与核准版不符", case=case.case_id)
            return
        case.ticket = payload["ticket"]
        self._refresh_case(case)

    def _on_desk_relocate(self, cursor: int, payload: dict[str, Any]) -> None:
        case = self.cases.get(payload.get("case"))
        if case is None:
            self._violation(cursor, "desk.relocate", "改点挂在未受理件上", **payload)
            return
        if payload.get("from") != case.room:
            self._violation(cursor, "desk.relocate", "改点来源厅与当前所在厅不符", case=case.case_id)
            return
        if payload.get("to") not in self.counters:
            self._violation(cursor, "desk.relocate", "目标厅未登记", **payload)
            return
        case.room = payload["to"]
        case.transfer = {
            "from": payload["from"],
            "to": payload["to"],
            "status": "pending",
            "basis": None,
            "cursor": cursor,
        }
        self._try_complete_transfer(case)
        self._refresh_case(case)

    def _on_desk_reprint(self, cursor: int, payload: dict[str, Any]) -> None:
        case = self.cases.get(payload.get("case"))
        if case is None:
            self._violation(cursor, "desk.reprint", "补打挂在未受理件上", **payload)
            return
        if not case.sheets:
            self._violation(cursor, "desk.reprint", "尚无首次签发实物，不适用补打", case=case.case_id)
            return
        request = Request(kind="reprint", room=payload.get("room", case.room), cursor=cursor)
        case.requests.append(request)
        self._refresh_case(case)
        if request.status == "blocked":
            self._decision("desk", "block_request", cursor=cursor, case=case.case_id,
                           request="reprint", reason=request.blocker)

    def _on_desk_retain(self, cursor: int, payload: dict[str, Any]) -> None:
        """卡纸取回后明确保留检查（隔离但不作废）。"""
        sheet = self.sheets.get(payload.get("paper"))
        if sheet is None or sheet.case_id != payload.get("case"):
            self._violation(cursor, "desk.retain", "保留检查的实物与受理件对不上", **payload)
            return
        if sheet.state != RETRIEVED:
            self._violation(cursor, "desk.retain", "只能处置已取回的卡纸", paper=sheet.paper,
                            state=sheet.state)
            return
        sheet.state = RETAINED
        sheet.disposition = payload.get("reason", "retained_for_inspection")
        case = self.cases[sheet.case_id]
        self._try_complete_transfer(case)
        self._refresh_case(case)

    def _on_desk_discard(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self.sheets.get(payload.get("paper"))
        if sheet is None or sheet.case_id != payload.get("case"):
            self._violation(cursor, "desk.discard", "作废实物与受理件对不上", **payload)
            return
        if sheet.state == HANDED:
            self._violation(cursor, "desk.discard", "已签领实物不能直接作废，须走核换", paper=sheet.paper)
            return
        sheet.state = DISCARDED
        sheet.disposition = payload.get("reason", "discarded")
        sheet.flags = [flag for flag in sheet.flags if flag != "replacement_unauthorized"]
        case = self.cases[sheet.case_id]
        # 前序作废后，先前被拦下的补打实物恢复候选资格
        for other in self._case_sheets(case):
            if "replacement_unauthorized" in other.flags:
                other.flags.remove("replacement_unauthorized")
        self._try_complete_transfer(case)
        self._refresh_case(case)

    def _on_desk_duty(self, cursor: int, payload: dict[str, Any]) -> None:
        counter = payload.get("counter")
        if counter not in self.duty:
            self._violation(cursor, "desk.duty", "柜台未登记", counter=counter)
            return
        self.duty[counter] = payload.get("status", "on") == "on"
        for case in self.cases.values():
            self._refresh_case(case)

    def _on_desk_handed(self, cursor: int, payload: dict[str, Any]) -> None:
        case = self.cases.get(payload.get("case"))
        sheet = self.sheets.get(payload.get("paper"))
        counter = payload.get("counter")
        ticket = payload.get("ticket")
        if case is None or sheet is None:
            self._violation(cursor, "desk.handed", "签领受理件或实物不存在", **payload)
            return
        reason = self._handover_rejection(case, sheet, counter, ticket)
        if reason is not None:
            self._violation(cursor, "desk.handed", reason, case=case.case_id, paper=sheet.paper,
                            counter=counter)
            self._decision("desk", "block_handover", cursor=cursor, case=case.case_id,
                           paper=sheet.paper, reason=reason)
            return
        sheet.state = HANDED
        sheet.handed = {"counter": counter, "ticket": ticket, "cursor": cursor}
        sheet.deliverable = False
        for request in case.requests:
            if request.status in {"open", "blocked", "satisfied"}:
                request.status = "closed"
        if case.transfer and case.transfer["status"] == "pending":
            # 旧厅仍完成交付：移交以原厅兑付收口，新厅请求随之失效
            case.transfer.update(status="completed", basis="origin_delivery")
            case.room = case.transfer["from"]
        if case.exchange and case.exchange.get("status") != "closed":
            # 核换替换纸签领：收口核换（保留原瑕疵纸的已签领记录）
            case.exchange["status"] = "closed"
            case.exchange["replacement_paper"] = sheet.paper
        self._decision("desk", "handover_recorded", cursor=cursor, case=case.case_id,
                       paper=sheet.paper, counter=counter, ticket=ticket)
        self._refresh_case(case)

    # -- 打印控制器（printer）事件 --------------------------------------------

    def _on_printer_accepted(self, cursor: int, payload: dict[str, Any]) -> None:
        job = payload["job"]
        if job in self.jobs:
            self._violation(cursor, "printer.accepted", "任务号重复", job=job)
            return
        case_id = payload.get("case")
        if case_id is not None and case_id not in self.cases:
            self._violation(cursor, "printer.accepted", "任务挂在未受理件上", job=job, case=case_id)
            case_id = None
        self.jobs[job] = JobState(job=job, case_id=case_id, machine=payload.get("machine"))
        if payload.get("machine"):
            self.machines.setdefault(payload["machine"],
                                     {"online": True, "boot": payload.get("boot")})

    def _on_printer_feed(self, cursor: int, payload: dict[str, Any]) -> None:
        job_id = payload.get("job")
        paper = payload.get("paper")
        cassette_id = payload.get("cassette")
        boot = payload.get("boot")
        sheet = self.sheets.get(paper)
        cassette = self.cassettes.get(cassette_id)
        if cassette is None:
            self._violation(cursor, "printer.feed", "纸匣未登记", cassette=cassette_id)
            return
        if sheet is None:
            self._violation(cursor, "printer.feed", "纸号不在装匣镜像内", paper=paper)
            return
        if paper not in cassette["papers"]:
            self._violation(cursor, "printer.feed", "纸号与纸匣实装镜像不符", paper=paper,
                            cassette=cassette_id)
            return
        if sheet.state != LOADED:
            # 实物已离开过纸匣：可能仍在翻面器里，绝不能当空白纸再次分配
            self._violation(cursor, "printer.feed", "该实物已离开纸匣，禁止重复装用",
                            paper=paper, state=sheet.state)
            return
        if cassette["kind"] != sheet.kind:
            self._violation(cursor, "printer.feed", "纸型与纸匣登记不一致", paper=paper)
            return

        job = self.jobs.get(job_id)
        if job is None:
            job = JobState(job=job_id)
            self.jobs[job_id] = job
        case = self._resolve_case(job, cassette, cursor)
        if case is None:
            self._violation(cursor, "printer.feed", "无法把送纸关联到受理件", job=job_id,
                            paper=paper)
            sheet.state = FED
            sheet.job = job_id
            sheet.boot = boot
            return
        if cassette["kind"] != case.kind:
            self._violation(cursor, "printer.feed", "纸型与受理件核准纸型不符", case=case.case_id,
                            paper=paper)
        if cassette["room"] != case.room:
            self._violation(cursor, "printer.feed", "送纸厅与受理件当前所在厅不符",
                            case=case.case_id, room=cassette["room"], case_room=case.room)

        apparatus = job.machine or f"boot-{boot}"
        sheet.state = FED
        sheet.case_id = case.case_id
        sheet.job = job_id
        sheet.boot = boot
        sheet.apparatus = apparatus
        if sheet.paper not in case.sheets:
            case.sheets.append(sheet.paper)
        job.case_id = case.case_id
        if boot is not None and job.machine:
            self.machines.setdefault(job.machine, {"online": True, "boot": boot})

        request = self._match_request(case, cassette["room"], cursor)
        unauthorized = False
        if request is not None:
            if request.kind == "reprint" and self._prior_not_voided(case, cursor,
                                                                    exclude=paper):
                # 设备抢先补打，但旧实物尚未明确作废：记下越权，暂不允许交付
                sheet.flags.append("replacement_unauthorized")
                unauthorized = True
            request.status = "satisfied"
            request.job = job_id
            request.paper = paper
            request.blocker = None
        self._decision("printer", "assign_paper", cursor=cursor, case=case.case_id, job=job_id,
                       paper=paper, cassette=cassette_id, room=cassette["room"],
                       unauthorized=unauthorized)
        self._try_complete_transfer(case)
        self._refresh_case(case)

    def _on_printer_done(self, cursor: int, payload: dict[str, Any]) -> None:
        job = self.jobs.get(payload.get("job"))
        if job is None:
            self._violation(cursor, "printer.done", "任务未登记", **payload)
            return
        job.done = True  # 仅记录控制器完成位，合格判定以光学面读为准

    def _on_printer_jam(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self._sheet_by_job(payload.get("job"), cursor, "printer.jam")
        if sheet is None:
            return
        sheet.state = JAMMED
        sheet.jam_position = payload.get("position")
        case = self.cases.get(sheet.case_id)
        if case:
            self._refresh_case(case)

    def _on_printer_offline(self, cursor: int, payload: dict[str, Any]) -> None:
        machine = payload.get("machine")
        self.machines[machine] = {"online": False, "boot": payload.get("boot")}

    def _on_printer_online(self, cursor: int, payload: dict[str, Any]) -> None:
        machine = payload.get("machine")
        self.machines[machine] = {"online": True, "boot": payload.get("boot")}

    def _on_printer_exit(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self._sheet_by_job(payload.get("job"), cursor, "printer.exit",
                                   paper=payload.get("paper"))
        if sheet is None:
            return
        room = payload.get("room")
        sheet.state = EXITED
        sheet.exited_room = room
        sheet.exit_cursor = cursor
        case = self.cases.get(sheet.case_id)
        if case is None:
            self._violation(cursor, "printer.exit", "出纸实物没有关联受理件", paper=sheet.paper)
            return
        missing, mismatched = self._face_gaps(sheet, case)
        if missing:
            sheet.state = HELD
            sheet.flags.append("unreadable:" + ",".join(sorted(missing)))
            self._decision("desk", "hold_sheet", cursor=cursor, case=case.case_id,
                           paper=sheet.paper, reason="面读缺失，须先查明实物去向", faces=missing)
        elif mismatched:
            sheet.state = HELD
            sheet.flags.append("defective:" + ",".join(sorted(mismatched)))
            self._decision("desk", "hold_sheet", cursor=cursor, case=case.case_id,
                           paper=sheet.paper, reason="面读与核准指纹不符", faces=mismatched)
        self._refresh_case(case)
        if sheet.deliverable:
            self._decision("desk", "release_handover", cursor=cursor, case=case.case_id,
                           paper=sheet.paper, room=room)

    def _on_printer_retrieve(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self._sheet_by_job(payload.get("job"), cursor, "printer.retrieve",
                                   paper=payload.get("paper"))
        if sheet is None:
            return
        if sheet.state != JAMMED:
            self._violation(cursor, "printer.retrieve", "取回事件对应纸张并未卡纸",
                            paper=sheet.paper, state=sheet.state)
            return
        sheet.state = RETRIEVED
        sheet.retrieved_cursor = cursor
        sheet.jam_position = payload.get("position", sheet.jam_position)
        case = self.cases.get(sheet.case_id)
        if case:
            self._try_complete_transfer(case)
            self._refresh_case(case)

    # -- 光学读出（optical）事件 ----------------------------------------------

    def _on_optical_sheet_face(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self.sheets.get(payload.get("paper"))
        if sheet is None or sheet.state == LOADED:
            self._violation(cursor, "optical.sheet_face", "面读对应实物尚未送纸", **payload)
            return
        case = self.cases.get(sheet.case_id) if sheet.case_id else None
        if case is None:
            self._violation(cursor, "optical.sheet_face", "面读实物没有关联受理件", paper=sheet.paper)
            return
        face = payload.get("face")
        if face not in case.faces:
            self._violation(cursor, "optical.sheet_face", "该纸型没有这一面", paper=sheet.paper,
                            face=face)
            return
        code = payload.get("code")
        sheet.reads[face] = {
            "code": code,
            "expected": case.faces[face],
            "matched": code == case.faces[face],
            "history": [(cursor, code)],
        }
        # 暂扣的纸张若补齐且全部面读合格，恢复出纸候选
        if sheet.state == HELD:
            missing, mismatched = self._face_gaps(sheet, case)
            if not missing and not mismatched:
                sheet.state = EXITED
                sheet.flags = [f for f in sheet.flags if not (f.startswith("unreadable:")
                                                               or f.startswith("defective:"))]
        self._refresh_case(case)

    def _on_optical_correction(self, cursor: int, payload: dict[str, Any]) -> None:
        sheet = self.sheets.get(payload.get("paper"))
        if sheet is None:
            self._violation(cursor, "optical.correction", "补报对应实物不存在", **payload)
            return
        case = self.cases.get(sheet.case_id) if sheet.case_id else None
        if case is None:
            self._violation(cursor, "optical.correction", "补报实物没有关联受理件", paper=sheet.paper)
            return
        face = payload.get("face")
        read = sheet.reads.get(face)
        if read is None:
            self._violation(cursor, "optical.correction", "补报的面从无识别记录", paper=sheet.paper,
                            face=face)
            return
        if payload.get("prior") != read["code"]:
            self._violation(cursor, "optical.correction", "补报前值与原识别值不一致",
                            paper=sheet.paper, face=face)
        actual = payload.get("actual")
        read["history"].append((cursor, actual))
        read["code"] = actual
        read["matched"] = actual == read["expected"]

        if sheet.state == HANDED:
            # 已实际签领：保留签领状态，开立核换
            case.exchange = {
                "paper": sheet.paper,
                "face": face,
                "expected": read["expected"],
                "actual": actual,
                "status": "open",
                "cursor": cursor,
            }
            request = Request(kind="exchange", room=case.room, cursor=cursor)
            request.detail = {"for_paper": sheet.paper, "face": face}
            case.requests.append(request)
            self._decision("desk", "open_exchange", cursor=cursor, case=case.case_id,
                           paper=sheet.paper, face=face, actual=actual)
        else:
            sheet.flags = [f for f in sheet.flags if not f.startswith("defective:")]
            sheet.flags.append(f"defective:{face}")
            if sheet.state not in ISOLATED_STATES:
                sheet.state = QUARANTINED
        quarantined = self._apply_quarantine_scope(case, sheet, cursor)
        self._refresh_case(case)
        if quarantined:
            self._decision("desk", "quarantine", cursor=cursor, scope_papers=quarantined,
                           reason="签领后读错疑点的号段/器具范围隔离",
                           segment=segment_of(sheet.paper), apparatus=sheet.apparatus)

    # -- 判定与查询 -----------------------------------------------------------

    def window_catalog(self) -> dict[str, dict[str, Any]]:
        """每个柜台此刻可办理的证照：签领、签发/补打、核换三类。"""
        catalog: dict[str, dict[str, Any]] = {}
        for room, counters in self.counters.items():
            for counter in counters:
                entry = {"room": room, "on_duty": self.duty.get(counter, False),
                         "handover": [], "issue": [], "exchange": []}
                if not entry["on_duty"]:
                    catalog[counter] = entry
                    continue
                for case_id, case in self.cases.items():
                    if case.room != room:
                        continue
                    for paper in case.sheets:
                        sheet = self.sheets[paper]
                        if sheet.deliverable:
                            entry["handover"].append({
                                "case": case_id, "paper": paper, "holder": case.holder,
                                "ticket": case.ticket,
                            })
                    for request in case.requests:
                        if request.room != room or request.status in {"satisfied", "closed"}:
                            continue
                        item = {"case": case_id, "kind": request.kind,
                                "available": request.status == "open", "blocker": request.blocker}
                        if request.kind == "exchange":
                            entry["exchange"].append(item)
                        else:
                            entry["issue"].append(item)
                catalog[counter] = entry
        return catalog

    def stuck_retrievals(self) -> list[dict[str, Any]]:
        """卡住的实体取纸：未取回的卡纸，以及出纸后读不全被暂扣的实物。"""
        stuck: list[dict[str, Any]] = []
        for sheet in self.sheets.values():
            if sheet.state == JAMMED:
                blockers = []
                case = self.cases.get(sheet.case_id) if sheet.case_id else None
                if case:
                    blockers = [r.blocker for r in case.requests
                                if r.status == "blocked" and r.blocker]
                stuck.append({
                    "kind": "jam", "case": sheet.case_id, "job": sheet.job, "paper": sheet.paper,
                    "position": sheet.jam_position, "apparatus": sheet.apparatus,
                    "blocking": blockers,
                })
            elif sheet.state == HELD:
                stuck.append({
                    "kind": "unreadable", "case": sheet.case_id, "job": sheet.job,
                    "paper": sheet.paper, "room": sheet.exited_room, "flags": list(sheet.flags),
                })
        return stuck

    def promises(self, case_id: str) -> list[dict[str, Any]]:
        """持证人在各服务厅尚能兑付的领证承诺状态。"""
        case = self.cases[case_id]
        rooms = set(self.counters)
        for sheet in self._case_sheets(case):
            if sheet.home_room:
                rooms.add(sheet.home_room)
            if sheet.exited_room:
                rooms.add(sheet.exited_room)
        result = []
        for room in sorted(rooms):
            entry = {"room": room, "status": "none", "paper": None, "reason": None}
            room_sheets = [s for s in self._case_sheets(case)
                           if s.exited_room == room or s.home_room == room]
            handed = next((s for s in room_sheets if s.state == HANDED), None)
            if handed:
                entry.update(status="redeemed", paper=handed.paper)
                result.append(entry)
                continue
            active = next((s for s in room_sheets if s.deliverable), None)
            if active:
                entry.update(status="active", paper=active.paper)
                result.append(entry)
                continue
            if any(s.state in DELIVERY_SIDE_STATES for s in room_sheets):
                entry.update(status="suspended",
                             paper=next(s.paper for s in room_sheets
                                        if s.state in DELIVERY_SIDE_STATES),
                             reason="实物在厅但面读或冲突未解除")
                result.append(entry)
                continue
            if any(s.state == JAMMED for s in room_sheets):
                entry.update(status="suspended",
                             paper=next(s.paper for s in room_sheets if s.state == JAMMED),
                             reason="卡纸且实体取纸未完成")
                result.append(entry)
                continue
            if any(s.state in {RETRIEVED, RETAINED, QUARANTINED} for s in room_sheets):
                entry.update(status="isolated",
                             paper=next(s.paper for s in room_sheets
                                        if s.state in {RETRIEVED, RETAINED, QUARANTINED}),
                             reason="实物已隔离，等待作废等终局处置")
                result.append(entry)
                continue
            if any(s.state == DISCARDED for s in room_sheets):
                entry.update(status="extinguished",
                             paper=next(s.paper for s in room_sheets if s.state == DISCARDED),
                             reason="原件已作废退出交付范围")
                result.append(entry)
                continue
            request = next((r for r in case.requests if r.room == room
                            and r.status in {"open", "blocked"}), None)
            if request:
                entry.update(status="awaiting",
                             reason=request.blocker or "等待排纸出纸")
            result.append(entry)
        return result

    def report(self) -> dict[str, Any]:
        return {
            "cases": {cid: self._case_summary(case) for cid, case in self.cases.items()},
            "sheets": [self._sheet_summary(sheet) for sheet in self.sheets.values()],
            "windows": self.window_catalog(),
            "stuck": self.stuck_retrievals(),
            "violations": self.violations,
            "decisions": self.decisions,
        }

    # -- 内部辅助 -------------------------------------------------------------

    def _resolve_case(self, job: JobState, cassette: dict[str, Any],
                      cursor: int) -> Optional[CaseState]:
        if job.case_id and job.case_id in self.cases:
            return self.cases[job.case_id]
        candidates = []
        for case in self.cases.values():
            if case.kind != cassette["kind"] or case.room != cassette["room"]:
                continue
            if any(r.room == cassette["room"] and r.status not in {"satisfied", "closed"}
                   for r in case.requests):
                candidates.append(case)
        if len(candidates) > 1:
            self._violation(cursor, "printer.feed", "送纸关联受理件存在歧义",
                            jobs=job.job, cases=[c.case_id for c in candidates])
            return None
        return candidates[0] if candidates else None

    def _match_request(self, case: CaseState, room: str,
                       cursor: int) -> Optional[Request]:
        pending = [r for r in case.requests
                   if r.room == room and r.status in {"open", "blocked"}]
        return pending[0] if pending else None

    def _prior_not_voided(self, case: CaseState, cursor: int,
                         exclude: Optional[str] = None) -> bool:
        return any(self.sheets[p].state != DISCARDED
                   for p in case.sheets
                   if p != exclude and self.sheets[p].state != LOADED)

    def _available_stock(self, room: str, kind: str) -> list[str]:
        return [s.paper for s in self.sheets.values()
                if s.state == LOADED and s.home_room == room and s.kind == kind]

    def _case_sheets(self, case: CaseState) -> list[SheetState]:
        return [self.sheets[p] for p in case.sheets]

    def _face_gaps(self, sheet: SheetState, case: CaseState):
        missing = [face for face in case.faces if face not in sheet.reads]
        mismatched = [face for face, read in sheet.reads.items() if not read["matched"]]
        return missing, mismatched

    def _handover_rejection(self, case: CaseState, sheet: SheetState,
                            counter: Any, ticket: Any) -> Optional[str]:
        if case.ticket is None:
            return "受理件尚无交付授权票"
        if ticket != case.ticket:
            return "授权票核验不通过"
        if counter not in self.duty:
            return "柜台未登记"
        if not self.duty.get(counter):
            return "柜台不在岗"
        room = next((room for room, counters in self.counters.items() if counter in counters), None)
        allowed_rooms = {case.room}
        if case.transfer and case.transfer["status"] == "pending":
            # 移交未决期间，来源厅仍可兑付本厅出的实物
            allowed_rooms.add(case.transfer["from"])
        if room not in allowed_rooms:
            return "柜台不属于受理件当前所在厅"
        if sheet.case_id != case.case_id:
            return "实物序列不属于该受理件"
        if not sheet.deliverable:
            return "实物不具备交付资格"
        return None

    def _apply_quarantine_scope(self, case: CaseState, source: SheetState,
                                cursor: int) -> list[str]:
        """未签领同类纸：仅隔离同号段或同器具所及范围。"""
        quarantined = []
        source_segment = segment_of(source.paper)
        for sheet in self.sheets.values():
            if sheet.kind != source.kind:
                continue
            if sheet.state in {HANDED, DISCARDED, RETAINED, QUARANTINED}:
                continue
            in_segment = segment_of(sheet.paper) == source_segment
            in_apparatus = (source.apparatus is not None
                            and sheet.apparatus == source.apparatus)
            if in_segment or in_apparatus:
                sheet.state = QUARANTINED
                sheet.deliverable = False
                quarantined.append(sheet.paper)
        return quarantined

    def _try_complete_transfer(self, case: CaseState) -> None:
        transfer = case.transfer
        if not transfer or transfer["status"] != "pending":
            return
        origin = [s for s in self._case_sheets(case) if s.home_room == transfer["from"]]
        if origin and all(s.state in ISOLATED_STATES for s in origin):
            transfer.update(status="completed", basis="isolated")

    def _refresh_case(self, case: CaseState) -> None:
        """重新计算冲突标记、每张纸的交付资格与各请求门禁。"""
        sheets = self._case_sheets(case)
        outstanding = [s for s in sheets if s.state in DELIVERY_SIDE_STATES and not s.handed]
        case.conflict = len(outstanding) >= 2
        already_handed = any(s.state == HANDED for s in sheets)
        for sheet in sheets:
            sheet.deliverable = False
            if sheet.state != EXITED:
                continue
            if sheet.flags or case.conflict:
                continue
            missing, mismatched = self._face_gaps(sheet, case)
            if missing or mismatched:
                continue
            if not case.ticket:
                continue
            # 已签领后仅核换替换纸可重新进入交付，普通重复件一律拦下
            if already_handed and not self._is_exchange_replacement(case, sheet):
                continue
            if case.transfer and case.transfer["status"] == "pending":
                # 移交未决时，仅旧厅（来源厅）出的纸允许由旧厅兑付
                if sheet.exited_room != case.transfer["from"]:
                    continue
            elif sheet.exited_room != case.room:
                continue
            sheet.deliverable = True

        for request in case.requests:
            if request.status in {"satisfied", "closed"}:
                continue
            blocker = self._request_blocker(case, request)
            request.blocker = blocker
            request.status = "blocked" if blocker else "open"

    def _is_exchange_replacement(self, case: CaseState, sheet: SheetState) -> bool:
        return any(r.kind == "exchange" and r.paper == sheet.paper
                   and r.status in {"open", "blocked", "satisfied"}
                   for r in case.requests)

    def _request_blocker(self, case: CaseState, request: Request) -> Optional[str]:
        if request.kind == "reprint" and self._prior_not_voided(case, request.cursor):
            return "前序实物未明确作废，补打不得接替"
        if case.transfer and case.transfer["status"] == "pending":
            return "改点移交未决，旧厅实物去向尚未查明"
        if not any(self.duty.get(c) for c in self.counters.get(request.room, [])):
            return "该服务厅无在岗柜台"
        if not self._available_stock(request.room, case.kind):
            return f"{case.kind} 纸型在本厅号段无可用装匣纸"
        return None

    def _sheet_by_job(self, job_id: Any, cursor: int, where: str,
                      paper: Any = None) -> Optional[SheetState]:
        if paper is not None and paper in self.sheets:
            return self.sheets[paper]
        job = self.jobs.get(job_id)
        if job is None:
            self._violation(cursor, where, "任务未登记", job=job_id)
            return None
        found = next((s for s in self.sheets.values() if s.job == job_id), None)
        if found is None:
            self._violation(cursor, where, "任务没有关联实物", job=job_id)
        return found

    def _case_summary(self, case: CaseState) -> dict[str, Any]:
        return {
            "revision": case.revision,
            "kind": case.kind,
            "holder": case.holder,
            "room": case.room,
            "ticket": case.ticket,
            "conflict": case.conflict,
            "transfer": case.transfer,
            "exchange": case.exchange,
            "requests": [
                {"kind": r.kind, "room": r.room, "status": r.status, "paper": r.paper,
                 "blocker": r.blocker, "detail": r.detail}
                for r in case.requests
            ],
            "sheets": [self._sheet_summary(self.sheets[p]) for p in case.sheets],
            "promises": self.promises(case.case_id),
        }

    def _sheet_summary(self, sheet: SheetState) -> dict[str, Any]:
        return {
            "paper": sheet.paper,
            "kind": sheet.kind,
            "state": sheet.state,
            "case": sheet.case_id,
            "job": sheet.job,
            "cassette": sheet.cassette,
            "home_room": sheet.home_room,
            "apparatus": sheet.apparatus,
            "exited_room": sheet.exited_room,
            "deliverable": sheet.deliverable,
            "flags": list(sheet.flags),
            "faces": {
                face: {"code": read["code"], "expected": read["expected"],
                       "matched": read["matched"]}
                for face, read in sheet.reads.items()
            },
            "handed": sheet.handed,
            "disposition": sheet.disposition,
        }

    def _violation(self, cursor: Any, where: str, reason: str, **context: Any) -> None:
        record = {"cursor": cursor, "at": where, "reason": reason}
        record.update(context)
        self.violations.append(record)

    def _decision(self, channel: str, action: str, **context: Any) -> None:
        self.decisions.append({"channel": channel, "action": action, **context})
