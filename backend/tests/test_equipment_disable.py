# -*- coding: utf-8 -*-
"""设备停用与归还的收拢测试。

覆盖：
* 两个停用入口各自保留原有字段与原因；
* 校准发起仍回传原校准状态与设备原因字段，重复提交沿用原失败答复；
* 设备清单接管实际停用写入，并为仪器校准/交接提供待补处置；
* 一次领用至多结束一次，归还先办结后不能被停用流程恢复成可领用；
* 三笔原设备状态与接口返回一致；
* 归还与停用在第一笔写入后“失联”时的下一班交接。
"""
from __future__ import annotations

import concurrent.futures

import pytest

from app.routers.resource import module_snapshot
from app.services.equipment_manifest import CALIB_SOURCE, EQUIP_SOURCE, EquipmentManifestService
from app.services.instrument_calib import InstrumentCalibService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _bind(name: str, *, status: str = "已启用", calib_status: str = "已校准") -> None:
    equip = store.find("equipment_manifest", 1)
    equip["设备名称"] = name
    equip["status"] = status
    calib = store.find("instrument_calib", 1)
    calib["仪器名称"] = name
    calib["status"] = calib_status


def _equip(name: str) -> dict:
    row = store.find_one_by("equipment_manifest", "设备名称", name)
    assert row is not None
    return row


# ============================================================
# 校准入口：回传原有校准状态与设备原因字段
# ============================================================
def test_calibration_disable_returns_original_fields():
    _bind("CAL-001")
    calib_svc = InstrumentCalibService()

    entry, msg = calib_svc.run_action(1, "停用仪器")

    assert entry is not None, msg
    assert entry["status"] == "不合格"
    assert entry["previous_status"] == "已校准"
    assert entry["calib_failed"] is True
    assert "校准不合格" in entry["calib_reason"]

    equip = _equip("CAL-001")
    assert equip["status"] == "已归还"
    assert equip["calib_failed"] is True
    assert "校准不合格" in equip["calib_reason"]
    assert equip["closure_source"] == CALIB_SOURCE
    assert equip["closure_action"] == "停用仪器"
    assert not equip.get("calib_pending")


def test_duplicate_calibration_request_keeps_original_reply():
    _bind("CAL-002")
    calib_svc = InstrumentCalibService()

    first, msg = calib_svc.run_action(1, "停用仪器")
    assert first is not None, msg

    second, dup_msg = calib_svc.run_action(1, "停用仪器")
    assert second is None
    assert dup_msg == "动作「停用仪器」已执行，请勿重复操作"


# ============================================================
# 设备入口：保留该入口原来的停用说明
# ============================================================
def test_equipment_entry_keeps_its_disable_reason():
    _bind("EQ-001")
    equip_svc = EquipmentManifestService()

    entry, msg = equip_svc.run_action(1, "停用设备")

    assert entry is not None, msg
    equip = _equip("EQ-001")
    assert equip["disable_reason"] == "仪器校准不合格"
    assert equip["closure_source"] == EQUIP_SOURCE
    assert equip["closure_action"] == "停用设备"
    assert not equip.get("calib_failed")

    # 随后的校准联动不得覆盖设备入口留下的说明。
    InstrumentCalibService().run_action(1, "停用仪器")
    equip = _equip("EQ-001")
    assert equip["disable_reason"] == "仪器校准不合格"
    assert equip["closure_reason"] == "仪器校准不合格"
    assert not equip.get("calib_pending")


# ============================================================
# 归还先办结：停用不写入，交接信息可读
# ============================================================
def test_return_then_calibration_leaves_pending_handover():
    _bind("RET-001")
    equip_svc = EquipmentManifestService()

    entry, msg = equip_svc.run_action(1, "归还设备")
    assert entry is not None, msg

    calib_entry, msg = InstrumentCalibService().run_action(1, "停用仪器")
    assert calib_entry is not None, msg
    assert calib_entry["calib_pending"] is True

    equip = _equip("RET-001")
    assert equip["status"] == "已归还"
    assert equip["closure_action"] == "归还设备"
    assert equip["closure_reason"] == "设备已归还"
    assert equip["calib_pending"] is True
    assert equip["handover_owner"] == CALIB_SOURCE
    assert equip["reason_backfill_by"] == CALIB_SOURCE

    handover = equip_svc.handover_summary()
    assert handover["pending_calibration"] == 1
    assert handover["pending_equipment"][0]["handover_owner"] == CALIB_SOURCE
    assert handover["closed_by_return"] == 1

    equip_snap = module_snapshot("equipment_manifest")["cross_reference"]
    assert equip_snap["pending_calibration"] == 1
    assert equip_snap["handover_owner"] == CALIB_SOURCE

    calib_snap = module_snapshot("instrument_calib")["cross_reference"]
    assert calib_snap["pending_calibration"] == 1
    assert calib_snap["pending_equipment"] == ["RET-001"]


# ============================================================
# 已归还设备不能被停用/归还流程恢复成可领用
# ============================================================
def test_returned_equipment_stays_closed():
    _bind("RET-002")
    equip_svc = EquipmentManifestService()
    equip_svc.run_action(1, "归还设备")

    entry, msg = equip_svc.run_action(1, "启用设备")
    assert entry is None, msg

    entry, msg = equip_svc.run_action(1, "归还设备")
    assert entry is None, msg
    assert _equip("RET-002")["status"] == "已归还"


# ============================================================
# 三个原设备状态与接口返回一致
# ============================================================
@pytest.mark.parametrize("original", ["待校验", "已校验", "已启用"])
def test_three_original_states_match_interface(original):
    _bind(f"VIEW-{original}", status=original)
    equip_svc = EquipmentManifestService()

    entry, msg = equip_svc.run_action(1, "停用设备")
    stored = _equip(f"VIEW-{original}")

    assert entry is not None, msg
    # 动作回执、记录本身、快照三者一致。
    assert entry["status"] == stored["status"] == "已归还"
    assert entry["closure_action"] == stored["closure_action"] == "停用设备"
    assert entry["closure_reason"] == stored["closure_reason"] == stored["disable_reason"]

    snapshot_row = next(
        row for row in module_snapshot("equipment_manifest")["rows"]
        if row["设备名称"] == f"VIEW-{original}"
    )
    assert snapshot_row["status"] == stored["status"]
    assert snapshot_row["closure_action"] == stored["closure_action"]
    assert snapshot_row["closure_reason"] == stored["closure_reason"]
    assert bool(snapshot_row["pending"]) == bool(stored["pending"])


# ============================================================
# 第一笔写入后失联：另一入口不得改写，交接能对上
# ============================================================
def test_lost_reply_after_first_write_next_shift_handover():
    _bind("LOST-001")
    equip_svc = EquipmentManifestService()

    # 第一笔：归还已写入，但调用方没收到回执（这里直接丢弃返回值）。
    equip_svc.run_action(1, "归还设备")

    # 下一班继续办理设备停用：不得改写已办结的归还结果。
    entry, msg = equip_svc.run_action(1, "停用设备")
    stored = _equip("LOST-001")

    assert stored["status"] == "已归还"
    assert stored["closure_action"] == "归还设备"
    assert stored["closure_reason"] == "设备已归还"
    assert "disable_reason" not in stored
    assert entry is not None and "已归还" in msg

    handover = equip_svc.handover_summary()
    assert handover["closed_by_return"] == 1
    assert handover["pending_calibration"] == 0
    blocked = next(
        item for item in handover["blocked_requests"] if item["设备名称"] == "LOST-001"
    )
    assert blocked["blocked_action"] == "停用设备"
    # 归还已办结，停用这一笔没有待补处置，不留悬空续办责任。
    assert blocked["resume_entry"] is None
    assert blocked["closure_action"] == "归还设备"
    assert blocked["closure_reason"] == "设备已归还"


def test_lost_reply_then_calibration_points_to_continuation_entry():
    """归还已写入、停用未写入，随后校准不合格到达：交接应指向仪器校准续办。"""
    _bind("LOST-003")
    equip_svc = EquipmentManifestService()

    equip_svc.run_action(1, "归还设备")           # 第一笔写入，回执丢失
    equip_svc.run_action(1, "停用设备")           # 下一班补办的设备停用被拒
    entry, msg = InstrumentCalibService().run_action(1, "停用仪器")

    handover = equip_svc.handover_summary()
    assert handover["needs_continuation"] is True
    assert handover["handover_owner"] == CALIB_SOURCE
    assert handover["pending_calibration"] == 1

    stored = _equip("LOST-003")
    # 设备端原有原因仍是归还，校准停用没有改成设备状态。
    assert stored["status"] == "已归还"
    assert stored["closure_action"] == "归还设备"
    assert stored["closure_reason"] == "设备已归还"
    assert stored["calib_reason"]
    assert "仪器校准" in stored["handover_note"]
    # 被拒的设备停用仍可追溯到“需续办的是校准入口”。
    blocked = next(
        item for item in handover["blocked_requests"] if item["设备名称"] == "LOST-003"
    )
    assert blocked["blocked_action"] == "停用设备"
    assert blocked["resume_entry"] == CALIB_SOURCE

# ============================================================
# 第一笔写入后失联：校准停用已落库，调用方没收到回执
# ============================================================
def test_lost_reply_after_calibration_disable_next_shift():
    _bind("LOST-002")
    calib_svc = InstrumentCalibService()
    equip_svc = EquipmentManifestService()

    # 第一笔：校准停用已写入设备端，回执丢失。
    calib_svc.run_action(1, "停用仪器")

    # 下一班凭原记录复核：设备状态与原因为校准入口办结。
    stored = _equip("LOST-002")
    assert stored["status"] == "已归还"
    assert stored["closure_source"] == CALIB_SOURCE
    assert stored["closure_action"] == "停用仪器"
    assert "校准不合格" in stored["closure_reason"]

    # 设备入口再提交归还：不得把设备恢复成可领用，也不能改写原因。
    entry, msg = equip_svc.run_action(1, "归还设备")
    assert entry is None
    assert "校准" in msg
    stored = _equip("LOST-002")
    assert stored["status"] == "已归还"
    assert stored["closure_source"] == CALIB_SOURCE
    assert not stored.get("handover_pending")

    handover = equip_svc.handover_summary()
    assert handover["pending_calibration"] == 0
    assert handover["closed_by_calibration"] == 1


# ============================================================
# 并发：归还与停用同时提交，至多一次办结
# ============================================================
def test_concurrent_return_and_disable_close_once():
    _bind("RACE-001")
    equip_svc = EquipmentManifestService()

    actions = ["归还设备", "停用设备"]

    def run(action: str):
        return equip_svc.run_action(1, action)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(run, actions))

    stored = _equip("RACE-001")
    assert stored["status"] == "已归还"
    assert stored["closure_source"] in (EQUIP_SOURCE, CALIB_SOURCE)
    # 无论谁先办结，原因字段只能来自一个入口。
    if stored["closure_action"] == "归还设备":
        assert stored["closure_reason"] == "设备已归还"
        assert "disable_reason" not in stored
    else:
        assert stored["disable_reason"] == "仪器校准不合格"
    assert any(entry is not None for entry, _ in results)
