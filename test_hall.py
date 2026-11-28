"""HallEngine 规则测试：班次回放与合成分支场景。"""

import json
import unittest
from pathlib import Path

from device_feed import load_messages
from hall import (DISCARDED, EXITED, FED, HANDED, HELD, JAMMED, LOADED, QUARANTINED,
                  RETAINED, RETRIEVED, HallEngine, segment_of)


def msg(cursor, device, event, **payload):
    return {"cursor": cursor, "device": device, "event": event, "payload": payload}


def synthetic_site():
    return {
        "cases": {
            "C1": {"revision": 1, "paper": "fold",
                   "faces": {"front": "fa", "back": "ba"}, "holder": "H1"},
            "C2": {"revision": 1, "paper": "card",
                   "faces": {"front": "ca"}, "holder": "H2"},
            "C3": {"revision": 7, "paper": "card",
                   "faces": {"front": "cc"}, "holder": "H3"},
        },
        "cassettes": {
            "N1": {"room": "north", "papers": ["F1", "F2"], "kind": "fold"},
            "N2": {"room": "north", "papers": ["G1"], "kind": "fold"},
            "S1": {"room": "south", "papers": ["K1", "K2"], "kind": "card"},
            "S2c": {"room": "south", "papers": ["F3"], "kind": "fold"},
        },
        "counters": {"north": ["N4"], "south": ["S2", "S3"]},
        "device_channels": ["desk", "optical", "printer"],
    }


def make_engine():
    return HallEngine(synthetic_site())


def open_case(engine, cur, case_id, room, ticket=None):
    spec = engine.site["cases"][case_id]
    engine.handle(msg(cur, "desk", "approved", case=case_id, revision=spec["revision"],
                      room=room))
    engine.handle(msg(cur + 1, "desk", "authorization", case=case_id, holder=spec["holder"],
                      ticket=ticket or f"T-{case_id}"))


def print_sheet(engine, cur, job, case_id, paper, cassette, room, faces, machine="p-n",
                boot=1):
    """完整走一遍 accepted/送纸/面读，返回下一个可用游标。"""
    engine.handle(msg(cur, "printer", "accepted", job=job, case=case_id, machine=machine))
    engine.handle(msg(cur + 1, "printer", "feed", job=job, paper=paper,
                      cassette=cassette, boot=boot))
    step = 2
    for face, code in faces.items():
        engine.handle(msg(cur + step, "optical", "sheet_face", job=job, paper=paper,
                          face=face, code=code))
        step += 1
    return cur + step


class FixtureReplayTests(unittest.TestCase):
    def setUp(self):
        self.messages = load_messages("fixtures/shift.ndjson")
        self.engine = HallEngine(json.loads(
            Path("fixtures/site.json").read_text(encoding="utf-8")))
        self.engine.run(self.messages)

    def test_replay_has_no_violations(self):
        self.assertEqual(self.engine.violations, [])

    def test_final_sheet_states(self):
        sheets = self.engine.sheets
        self.assertEqual(sheets["F001"].state, DISCARDED)
        self.assertEqual(sheets["F002"].state, QUARANTINED)
        self.assertEqual(sheets["F003"].state, HANDED)
        self.assertEqual(sheets["F003"].handed["counter"], "S2")
        self.assertEqual(sheets["C024"].state, HANDED)
        self.assertEqual(sheets["C024"].handed["counter"], "S3")

    def test_post_handover_correction_keeps_handed_and_opens_exchange(self):
        case = self.engine.cases["D11"]
        self.assertIsNotNone(case.exchange)
        self.assertEqual(case.exchange["status"], "open")
        exchange = next(r for r in case.requests if r.kind == "exchange")
        self.assertEqual(exchange.status, "blocked")
        self.assertIn("号段无可用装匣纸", exchange.blocker)
        # 已签领状态保留
        self.assertEqual(self.engine.sheets["F003"].state, HANDED)
        self.assertFalse(self.engine.sheets["F003"].reads["back"]["matched"])

    def test_quarantine_scope_only_segment_and_kind(self):
        # F 号段未签领的 F002 被隔离；不同纸型的 C024 不受影响
        self.assertEqual(self.engine.sheets["F002"].state, QUARANTINED)
        self.assertEqual(self.engine.sheets["C024"].state, HANDED)

    def test_windows_and_stuck_at_end(self):
        catalog = self.engine.window_catalog()
        self.assertEqual(catalog["N4"]["handover"], [])
        self.assertEqual(catalog["S2"]["handover"], [])
        exchange_entries = catalog["S2"]["exchange"]
        self.assertEqual([e["case"] for e in exchange_entries], ["D11"])
        self.assertEqual(self.engine.stuck_retrievals(), [])

    def test_promises_at_end(self):
        promises = {p["room"]: p for p in self.engine.promises("D11")}
        self.assertEqual(promises["north"]["status"], "extinguished")
        self.assertEqual(promises["south"]["status"], "redeemed")
        self.assertEqual(promises["south"]["paper"], "F003")

    def test_mid_shift_snapshots(self):
        engine = HallEngine(json.loads(
            Path("fixtures/site.json").read_text(encoding="utf-8")))
        engine.run(self.messages[:10])
        stuck = engine.stuck_retrievals()
        self.assertEqual([s["paper"] for s in stuck], ["F001"])
        self.assertEqual(stuck[0]["kind"], "jam")
        promises = {p["room"]: p for p in engine.promises("D11")}
        self.assertEqual(promises["north"]["status"], "suspended")
        self.assertEqual(promises["south"]["status"], "awaiting")
        # 出纸口实物具备交付资格的时刻：南厅两张成品都在可签领清单
        engine.run(self.messages[10:22])
        self.assertEqual(engine.sheets["F003"].deliverable, True)
        catalog = engine.window_catalog()
        self.assertEqual([h["paper"] for h in catalog["S2"]["handover"]],
                         ["F003", "C024"])
        self.assertEqual([h["paper"] for h in catalog["S3"]["handover"]],
                         ["F003", "C024"])


class FaceQualificationTests(unittest.TestCase):
    def test_done_bit_does_not_qualify_missing_face(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa"})  # 故意不读背面
        engine.handle(msg(cur, "printer", "done", job="P1"))
        engine.handle(msg(cur + 1, "printer", "exit", job="P1", paper="F1",
                          room="north"))
        sheet = engine.sheets["F1"]
        self.assertTrue(engine.jobs["P1"].done)
        self.assertEqual(sheet.state, HELD)
        self.assertFalse(sheet.deliverable)
        self.assertIn("unreadable:back", sheet.flags)
        self.assertEqual(engine.violations, [])
        self.assertEqual(engine.stuck_retrievals()[0]["paper"], "F1")
        # 补读背面且指纹相符后恢复出纸候选
        engine.handle(msg(cur + 2, "optical", "sheet_face", job="P1", paper="F1",
                          face="back", code="ba"))
        self.assertEqual(sheet.state, EXITED)
        self.assertTrue(sheet.deliverable)

    def test_mismatched_face_is_held(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "WRONG"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        sheet = engine.sheets["F1"]
        self.assertEqual(sheet.state, HELD)
        self.assertFalse(sheet.deliverable)


class ReprintGateTests(unittest.TestCase):
    def _jammed_case(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa"})
        engine.handle(msg(cur, "printer", "jam", job="P1", position="turn"))
        engine.handle(msg(cur + 1, "desk", "reprint", case="C1", room="north"))
        return engine, cur + 2

    def test_reprint_blocked_until_voided(self):
        engine, cur = self._jammed_case()
        request = next(r for r in engine.cases["C1"].requests if r.kind == "reprint")
        self.assertEqual(request.status, "blocked")
        self.assertIn("未明确作废", request.blocker)
        engine.handle(msg(cur, "printer", "retrieve", job="P1", paper="F1",
                          position="turn"))
        self.assertEqual(engine.sheets["F1"].state, RETRIEVED)
        # 保留检查：已隔离但未作废，补打仍不能接替
        engine.handle(msg(cur + 1, "desk", "retain", case="C1", paper="F1",
                          reason="inspection"))
        self.assertEqual(engine.sheets["F1"].state, RETAINED)
        self.assertEqual(request.status, "blocked")
        # 明确作废后门禁解除
        engine.handle(msg(cur + 2, "desk", "discard", case="C1", paper="F1",
                          reason="unreadable_back"))
        self.assertEqual(engine.sheets["F1"].state, DISCARDED)
        self.assertEqual(request.status, "open")

    def test_early_reprint_feed_flagged_until_void(self):
        engine, cur = self._jammed_case()
        # 设备在原件尚未作废时抢先补打
        cur = print_sheet(engine, cur, "P2", "C1", "F2", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P2", paper="F2", room="north"))
        replacement = engine.sheets["F2"]
        self.assertIn("replacement_unauthorized", replacement.flags)
        self.assertFalse(replacement.deliverable)
        # 原件作废后，补打实物恢复候选资格
        engine.handle(msg(cur + 1, "printer", "retrieve", job="P1", paper="F1",
                          position="turn"))
        engine.handle(msg(cur + 2, "desk", "discard", case="C1", paper="F1",
                          reason="unreadable_back"))
        self.assertTrue(replacement.deliverable)


class ConflictTests(unittest.TestCase):
    def test_two_sheets_cannot_both_be_handable(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        cur += 1
        cur = print_sheet(engine, cur, "P2", "C1", "F2", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P2", paper="F2", room="north"))
        case = engine.cases["C1"]
        self.assertTrue(case.conflict)
        self.assertFalse(engine.sheets["F1"].deliverable)
        self.assertFalse(engine.sheets["F2"].deliverable)
        self.assertEqual(engine.violations, [])
        # 第一张作废退出交付后，第二张才具备交付资格
        engine.handle(msg(cur + 1, "desk", "discard", case="C1", paper="F1",
                          reason="duplicate"))
        self.assertFalse(case.conflict)
        self.assertFalse(engine.sheets["F1"].deliverable)
        self.assertTrue(engine.sheets["F2"].deliverable)


class TransferAndOfflineTests(unittest.TestCase):
    def test_offline_hall_transfer_gate_and_independent_case(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        open_case(engine, 3, "C2", "south")
        cur = print_sheet(engine, 5, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa"}, machine="p-n", boot=1)
        engine.handle(msg(cur, "printer", "done", job="P1"))
        engine.handle(msg(cur + 1, "printer", "jam", job="P1", position="turn"))
        engine.handle(msg(cur + 2, "printer", "offline", machine="p-n", boot=1))
        engine.handle(msg(cur + 3, "desk", "relocate", case="C1", **{"from": "north"},
                          to="south"))
        engine.handle(msg(cur + 4, "desk", "reprint", case="C1", room="south"))
        case = engine.cases["C1"]
        self.assertEqual(case.transfer["status"], "pending")
        reprint = next(r for r in case.requests if r.kind == "reprint")
        self.assertEqual(reprint.status, "blocked")
        # 不依赖该号段的卡式办件不受卡纸影响
        c2_issue = engine.cases["C2"].requests[0]
        self.assertEqual(c2_issue.status, "open")
        # 掉线厅的实物取回并隔离后移交收口
        engine.handle(msg(cur + 5, "printer", "retrieve", job="P1", paper="F1",
                          position="turn"))
        self.assertEqual(case.transfer["status"], "completed")
        self.assertEqual(case.transfer["basis"], "isolated")
        # 但未作废前补打仍不可接替
        self.assertEqual(reprint.status, "blocked")
        engine.handle(msg(cur + 6, "desk", "discard", case="C1", paper="F1",
                          reason="unreadable_back"))
        self.assertEqual(reprint.status, "open")
        # 南厅有折页装匣纸 F3，可完成补打出纸
        cur += 7
        cur = print_sheet(engine, cur, "P3", "C1", "F3", "S2c", "south",
                          {"front": "fa", "back": "ba"}, machine="p-s", boot=2)
        engine.handle(msg(cur, "printer", "exit", job="P3", paper="F3", room="south"))
        self.assertTrue(engine.sheets["F3"].deliverable)
        promises = {p["room"]: p for p in engine.promises("C1")}
        self.assertEqual(promises["north"]["status"], "extinguished")
        self.assertEqual(promises["south"]["status"], "active")

    def test_origin_delivery_closes_pending_transfer(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        engine.handle(msg(cur + 1, "desk", "relocate", case="C1", **{"from": "north"},
                          to="south"))
        case = engine.cases["C1"]
        # 旧厅出的纸在移交未决时仍允许旧厅兑付
        self.assertTrue(engine.sheets["F1"].deliverable)
        engine.handle(msg(cur + 2, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        self.assertEqual(case.transfer["status"], "completed")
        self.assertEqual(case.transfer["basis"], "origin_delivery")
        self.assertEqual(case.room, "north")
        self.assertEqual(engine.sheets["F1"].state, HANDED)


class AllocationTests(unittest.TestCase):
    def test_physical_sheet_never_reused_as_blank(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        engine.handle(msg(3, "printer", "accepted", job="P1", case="C1", machine="p-n"))
        engine.handle(msg(4, "printer", "feed", job="P1", paper="F1", cassette="N1",
                          boot=1))
        self.assertEqual(engine.sheets["F1"].state, FED)
        engine.handle(msg(5, "printer", "feed", job="P9", paper="F1", cassette="N1",
                          boot=1))
        self.assertEqual(engine.sheets["F1"].state, FED)
        self.assertTrue(any("禁止重复装用" in v["reason"] for v in engine.violations))

    def test_feed_against_cassette_mirror_is_checked(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        engine.handle(msg(3, "printer", "feed", job="P1", paper="K1", cassette="N1",
                          boot=1))
        self.assertTrue(any("纸号与纸匣实装镜像不符" in v["reason"]
                            for v in engine.violations))

    def test_segment_helper(self):
        self.assertEqual(segment_of("F003"), "F")
        self.assertEqual(segment_of("C024"), "C")

    def test_local_shortage_does_not_block_other_segments(self):
        engine = make_engine()
        # 北厅折页号段打空，新折页办件受阻；卡式办件照常
        open_case(engine, 1, "C1", "north")
        open_case(engine, 3, "C2", "south")
        cur = print_sheet(engine, 5, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        engine.handle(msg(cur + 1, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        cur += 2
        cur = print_sheet(engine, cur, "P2", "C1", "G1", "N2", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P2", paper="G1", room="north"))
        engine.handle(msg(cur + 1, "desk", "handed", case="C1", paper="G1",
                          counter="N4", ticket="T-C1"))
        # 北厅再无折页纸：新的折页受理被阻，南厅卡式受理仍开放
        engine.handle(msg(cur + 2, "desk", "approved", case="C1X", revision=1,
                          room="north"))
        # C1X 不在核准版，改用重新核准的 C3（卡式）验证不依赖折页号段
        open_case(engine, cur + 3, "C3", "south")
        c3 = engine.cases["C3"].requests[0]
        self.assertEqual(c3.status, "open")
        c2 = engine.cases["C2"].requests[0]
        self.assertEqual(c2.status, "open")


class HandoverTests(unittest.TestCase):
    def _deliverable(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        return engine, cur + 1

    def test_authorization_counter_and_serial_checks(self):
        engine, cur = self._deliverable()
        # 授权票不符
        engine.handle(msg(cur, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="BOGUS"))
        self.assertEqual(engine.sheets["F1"].state, EXITED)
        self.assertTrue(any("授权票核验不通过" in v["reason"] for v in engine.violations))
        # 柜台不在岗
        engine.handle(msg(cur + 1, "desk", "duty", counter="N4", status="off"))
        engine.handle(msg(cur + 2, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        self.assertTrue(any("柜台不在岗" in v["reason"] for v in engine.violations))
        engine.handle(msg(cur + 3, "desk", "duty", counter="N4", status="on"))
        # 跨厅柜台
        engine.handle(msg(cur + 4, "desk", "handed", case="C1", paper="F1",
                          counter="S2", ticket="T-C1"))
        self.assertTrue(any("不属于受理件当前所在厅" in v["reason"]
                            for v in engine.violations))
        # 全部核验通过
        engine.handle(msg(cur + 5, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        self.assertEqual(engine.sheets["F1"].state, HANDED)
        self.assertEqual(engine.sheets["F1"].handed["ticket"], "T-C1")
        # 已签领后不能再签第二次
        engine.handle(msg(cur + 6, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        self.assertTrue(any("不具备交付资格" in v["reason"] for v in engine.violations))

    def test_wrong_serial_rejected(self):
        engine, cur = self._deliverable()
        engine.handle(msg(cur, "desk", "handed", case="C1", paper="F2",
                          counter="N4", ticket="T-C1"))
        self.assertTrue(any("实物序列不属于该受理件" in v["reason"]
                            for v in engine.violations))
        self.assertEqual(engine.sheets["F2"].state, LOADED)


class CorrectionScopeTests(unittest.TestCase):
    def test_unhanded_correction_quarantines_segment_and_apparatus(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        # F1 与 G1 同器具、不同号段；F2 同号段尚未送纸
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        cur += 1
        cur = print_sheet(engine, cur, "P2", "C1", "G1", "N2", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P2", paper="G1", room="north"))
        cur += 1
        # F1 未签领即补报读错
        engine.handle(msg(cur, "optical", "correction", job="P1", paper="F1",
                          face="back", prior="ba", actual="bx"))
        self.assertEqual(engine.sheets["F1"].state, QUARANTINED)
        self.assertEqual(engine.sheets["G1"].state, QUARANTINED)  # 同器具
        self.assertEqual(engine.sheets["F2"].state, QUARANTINED)  # 同号段
        self.assertEqual(engine.sheets["K1"].state, LOADED)       # 不同纸型不动
        self.assertIsNone(engine.cases["C1"].exchange)

    def test_bad_correction_prior_is_rejected(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "optical", "correction", job="P1", paper="F1",
                          face="back", prior="OTHER", actual="bx"))
        self.assertTrue(any("补报前值与原识别值不一致" in v["reason"]
                            for v in engine.violations))

    def test_handed_correction_allows_only_exchange_replacement(self):
        engine = make_engine()
        # 南厅折页仅有 F3 一张，签领后补报读错即可验证缺纸门禁与补装放行
        open_case(engine, 1, "C1", "south")
        cur = print_sheet(engine, 3, "P1", "C1", "F3", "S2c", "south",
                          {"front": "fa", "back": "ba"}, machine="p-s", boot=2)
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F3", room="south"))
        engine.handle(msg(cur + 1, "desk", "handed", case="C1", paper="F3",
                          counter="S2", ticket="T-C1"))
        engine.handle(msg(cur + 2, "optical", "correction", job="P1", paper="F3",
                          face="back", prior="ba", actual="bx"))
        # 旧纸保持已签领，核换开立且无库存时受阻
        self.assertEqual(engine.sheets["F3"].state, HANDED)
        exchange = next(r for r in engine.cases["C1"].requests if r.kind == "exchange")
        self.assertEqual(exchange.status, "blocked")
        self.assertIn("号段无可用装匣纸", exchange.blocker)
        # 补装新折页后核换开放，替换纸出纸具备交付资格
        engine.sheets["F9"] = type(engine.sheets["F3"])(
            paper="F9", kind="fold", cassette="S9", home_room="south")
        engine.cassettes["S9"] = {"room": "south", "papers": ["F9"], "kind": "fold"}
        engine._refresh_case(engine.cases["C1"])
        self.assertEqual(exchange.status, "open")
        cur2 = print_sheet(engine, cur + 3, "P2", "C1", "F9", "S9", "south",
                           {"front": "fa", "back": "ba"}, machine="p-s", boot=3)
        engine.handle(msg(cur2, "printer", "exit", job="P2", paper="F9",
                          room="south"))
        self.assertTrue(engine.sheets["F9"].deliverable)
        self.assertEqual(engine.sheets["F3"].state, HANDED)
        engine.handle(msg(cur2 + 1, "desk", "handed", case="C1", paper="F9",
                          counter="S2", ticket="T-C1"))
        self.assertEqual(exchange.status, "closed")
        self.assertEqual(engine.cases["C1"].exchange["status"], "closed")
        self.assertEqual(engine.violations, [])


class IntakeValidationTests(unittest.TestCase):
    def test_stale_revision_and_unknown_case_rejected(self):
        engine = make_engine()
        engine.handle(msg(1, "desk", "approved", case="C1", revision=99,
                          room="north"))
        self.assertNotIn("C1", engine.cases)
        self.assertTrue(any("版本不一致" in v["reason"] for v in engine.violations))
        engine.handle(msg(2, "desk", "authorization", case="GHOST", holder="X",
                          ticket="T"))
        self.assertTrue(any("未受理件" in v["reason"] for v in engine.violations))

    def test_wrong_holder_rejected(self):
        engine = make_engine()
        engine.handle(msg(1, "desk", "approved", case="C1", revision=1,
                          room="north"))
        engine.handle(msg(2, "desk", "authorization", case="C1", holder="IMPOSTOR",
                          ticket="T"))
        self.assertIsNone(engine.cases["C1"].ticket)
        self.assertTrue(any("持证人与核准版不符" in v["reason"]
                            for v in engine.violations))

    def test_unknown_event_records_violation(self):
        engine = make_engine()
        engine.handle(msg(1, "printer", "explode", payload={}))
        self.assertEqual(len(engine.violations), 1)

    def test_next_round_intake_after_handover(self):
        engine = make_engine()
        open_case(engine, 1, "C1", "north")
        cur = print_sheet(engine, 3, "P1", "C1", "F1", "N1", "north",
                          {"front": "fa", "back": "ba"})
        engine.handle(msg(cur, "printer", "exit", job="P1", paper="F1", room="north"))
        engine.handle(msg(cur + 1, "desk", "handed", case="C1", paper="F1",
                          counter="N4", ticket="T-C1"))
        # 下一轮签发：同一受理件不能重复受理，新受理件可正常进入
        engine.handle(msg(cur + 2, "desk", "approved", case="C1", revision=1,
                          room="north"))
        self.assertTrue(any("重复受理" in v["reason"] for v in engine.violations))
        open_case(engine, cur + 3, "C2", "south")
        self.assertIn("C2", engine.cases)
        self.assertEqual(engine.cases["C2"].requests[0].status, "open")


if __name__ == "__main__":
    unittest.main()
