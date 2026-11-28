"""设备清单领域服务：管理科考设备全生命周期。

设备停用统一由本服务落库（仪器校准模块只发起，不再直接改设备记录），
但两条入口各自原有的字段和原因必须保留：

* 设备入口停用：``disable_reason``（该入口原来的停用说明）
* 校准入口停用：``calib_failed`` / ``calib_reason``（校准不合格原因）

一次领用（已启用）至多结束一次。归还、设备停用、校准停用三者谁先办结，
就由谁写入 ``closure_source`` / ``closure_action`` / ``closure_reason``，
后来的入口不得改写状态和原因，也不能把设备恢复成可领用状态。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

EQUIP_SOURCE = "equipment_manifest"
CALIB_SOURCE = "instrument_calib"


class EquipmentManifestService(BaseModuleService):
    MODULE = "equipment_manifest"
    ENTITY = "设备记录"
    OPERATION_TERM = "校验设备"
    LIST_FIELDS = ["设备名称", "设备类型", "出厂编号", "校准日期", "当前状态", "保管人", "所在位置", "备注说明"]
    REQUIRED_FIELDS = ["设备名称", "设备类型", "出厂编号"]
    STATUS_ORDER = ["待校验", "已校验", "已启用", "已归还"]
    ACTION_RULES = {"校验设备": "已校验", "启用设备": "已启用", "归还设备": "已归还", "停用设备": "已归还"}
    NEGATIVE_ACTIONS = ["停用设备"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 设备入口停用走与校准入口共享的停用写入，保留 disable_reason。
        if action == "停用设备":
            return self.disable_equipment(entry.get("设备名称", ""), entry=entry)

        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        with store.entry_lock(self.MODULE, entry_id):
            if store.is_idempotent(idempotent_key):
                return None, f"动作「{action}」已执行，请勿重复操作"

            # 归还与停用互斥：一次领用只能结束一次，先办结的入口保有原因字段。
            # 归还前复核设备端已有的校准停用结果。
            if action == "归还设备":
                if self._is_closed(entry):
                    message = self._already_closed_message(entry, "归还")
                    self._record_blocked(entry, "归还设备", EQUIP_SOURCE, message)
                    return None, message
                if entry.get("calib_failed"):
                    message = f"设备已被校准停用（{entry.get('calib_reason', '')}），不能重复归还"
                    self._record_blocked(entry, "归还设备", EQUIP_SOURCE, message)
                    return None, message

            # 启用设备前需确认已校验。
            if action == "启用设备" and entry.get("status") != "已校验":
                return None, "只能启用已校验的设备"
            if action == "校验设备" and entry.get("calib_pending"):
                return None, "设备校准停用待补登记，不能重新校验"

            entry["status"] = target
            entry["pending"] = target in ("待校验", "已校验")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS

            if action == "归还设备":
                self._mark_closed(entry, action="归还设备", reason="设备已归还", source=EQUIP_SOURCE)

            store.mark_idempotent(idempotent_key)

        return entry, f"{self.ENTITY}已{action}"

    # ------------------------------------------------------------------
    # 停用写入：两个入口共用，字段与原因各自保留
    # ------------------------------------------------------------------
    def disable_equipment(
        self,
        equipment_name: str,
        *,
        entry: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """设备入口停用：保留该入口原有的 ``disable_reason`` 说明。"""
        equipment = entry if entry is not None else self.find_by_name(equipment_name)
        if equipment is None:
            return None, f"设备「{equipment_name}」不在清单中"

        with store.entry_lock(self.MODULE, int(equipment.get("id", 0))):
            if self._is_closed(equipment):
                # 已归还设备沿用已有判断：不改状态、不覆盖已办结的原因。
                # 停用这一笔没有写入，若校准处置仍待补，由交接信息继续跟进。
                if equipment.get("calib_pending"):
                    message = "设备已归还，校准处置仍待补登记"
                    self._record_blocked(equipment, "停用设备", EQUIP_SOURCE, message)
                    return equipment, message
                message = "设备已归还，无需停用"
                self._record_blocked(equipment, "停用设备", EQUIP_SOURCE, message)
                return equipment, message

            disable_reason = reason or "仪器校准不合格"
            equipment["status"] = "已归还"
            equipment["pending"] = False
            equipment["abnormal"] = True
            equipment["disable_reason"] = disable_reason
            self._mark_closed(equipment, action="停用设备", reason=disable_reason, source=EQUIP_SOURCE)
            equipment["calib_pending"] = False
            equipment["calib_handover_note"] = ""
            self._refresh_handover(equipment)

        return equipment, f"设备「{equipment_name}」因校准不合格已自动停用"

    def disable_by_calibration(
        self, equipment_name: str, instrument_name: str
    ) -> tuple[dict[str, Any] | None, str]:
        """校准入口停用：保留 ``calib_failed`` / ``calib_reason``。

        校准模块不再直接写设备记录；若设备已被归还或已被设备入口停用，
        这里只补记校准联动，不改变已办结的状态。归还先办结时，把
        “仍待补的校准处置”和补登记责任人留给下一班交接。
        """
        equipment = self.find_by_name(equipment_name)
        if equipment is None:
            return None, f"设备「{equipment_name}」不在清单中"

        calib_reason = f"校准不合格，仪器「{instrument_name}」已自动停用"

        with store.entry_lock(self.MODULE, int(equipment.get("id", 0))):
            equipment["calib_failed"] = True
            equipment["calib_reason"] = calib_reason

            if self._is_closed(equipment):
                equipment["abnormal"] = True
                if equipment.get("closure_action") == "归还设备":
                    # 归还先办结：实际停用没有写入，校准处置仍需补登记。
                    equipment["calib_pending"] = True
                    equipment["pending_calib_reason"] = calib_reason
                    equipment["calib_handover_note"] = (
                        f"设备已归还，校准停用未写入，需由仪器校准补登记结束原因：{calib_reason}"
                    )
                    self._refresh_handover(equipment)
                    return equipment, f"设备「{equipment_name}」已归还，校准停用待补登记"

                # 设备入口已经停用并留下 disable_reason，无需再补登记。
                equipment["calib_pending"] = False
                equipment["calib_handover_note"] = "设备已由设备清单停用，校准不合格已联动"
                if equipment.get("closure_action") == "停用设备":
                    equipment["blocked_action"] = "停用仪器"
                    equipment["blocked_source"] = CALIB_SOURCE
                    equipment["blocked_reason"] = "设备已由设备清单停用办结，校准停用不再写入"
                    equipment["blocked_handover_owner"] = EQUIP_SOURCE
                self._refresh_handover(equipment)
                return equipment, f"设备「{equipment_name}」已由设备清单停用，校准不合格已联动"

            # 校准入口办结：状态、办结来源和原因都由本次写入。
            equipment["status"] = "已归还"
            equipment["pending"] = False
            equipment["abnormal"] = True
            equipment["calib_pending"] = False
            equipment["calib_handover_note"] = ""
            self._mark_closed(
                equipment, action="停用仪器", reason=calib_reason, source=CALIB_SOURCE
            )
            self._refresh_handover(equipment)

        return equipment, f"设备「{equipment_name}」因校准不合格已自动停用"

    # ------------------------------------------------------------------
    # 办结标记
    # ------------------------------------------------------------------
    @staticmethod
    def _is_closed(entry: dict[str, Any]) -> bool:
        return bool(entry.get("closed")) or entry.get("status") == "已归还"

    @staticmethod
    def _mark_closed(entry: dict[str, Any], *, action: str, reason: str, source: str) -> None:
        entry["closed"] = True
        entry["closure_source"] = source
        entry["closure_action"] = action
        entry["closure_reason"] = reason

    @staticmethod
    def _record_blocked(entry: dict[str, Any], action: str, source: str, message: str) -> None:
        """记下被冲突拒掉的这一笔，交接时能看出设备端原因和谁还需要续办。"""
        entry["blocked_action"] = action
        entry["blocked_source"] = source
        entry["blocked_reason"] = message
        # 只有确实还有待补处置时才指向续办入口；已完成的不留悬空责任。
        entry["blocked_handover_owner"] = entry.get("handover_owner") or None

    @staticmethod
    def _refresh_handover(entry: dict[str, Any]) -> None:
        """根据仍待补的校准处置，重算下一班交接的责任入口。

        归还先办结时，校准停用的实际写入没有发生；这条处置仍要有人补登记，
        交接信息必须能指出由哪个入口补。
        """
        pending_owner = CALIB_SOURCE if entry.get("calib_pending") else None
        entry["handover_pending"] = pending_owner is not None
        entry["handover_owner"] = pending_owner
        entry["reason_backfill_by"] = pending_owner
        entry["handover_note"] = (
            entry.get("calib_handover_note")
            or (f"校准停用待补登记：{entry.get('calib_reason', '')}" if pending_owner else "")
        )
        if entry.get("blocked_action"):
            entry["blocked_handover_owner"] = pending_owner

    @staticmethod
    def _already_closed_message(entry: dict[str, Any], attempted: str) -> str:
        source = entry.get("closure_source")
        reason = entry.get("closure_reason") or entry.get("calib_reason") or entry.get("disable_reason") or ""
        if source == CALIB_SOURCE:
            return (
                f"设备已由仪器校准停用办结（原因：{reason}），不能重复{attempted}"
            )
        if entry.get("closure_action") == "停用设备":
            return (
                f"设备已由设备清单停用办结（原因：{reason}），不能重复{attempted}"
            )
        return "设备已归还办结，一次领用只能结束一次"

    # ------------------------------------------------------------------
    # 交接查询
    # ------------------------------------------------------------------
    def handover_summary(self) -> dict[str, Any]:
        """下一班交接需要的信息：是否仍有待补的校准处置、由谁补登记。

        同时列出被冲突拒掉的请求（``blocked_requests``），交接时既能复查设备端
        原有原因，也能看出是哪一笔没办成、需不需要续办。
        """
        rows = store.rows(self.MODULE)
        pending = [row for row in rows if row.get("handover_pending")]
        blocked = [row for row in rows if row.get("blocked_action")]
        return {
            "pending_calibration": len(pending),
            "needs_continuation": bool(pending),
            "handover_owner": pending[0].get("handover_owner") if pending else None,
            "pending_equipment": [
                {
                    "设备名称": row.get("设备名称", ""),
                    "status": row.get("status"),
                    "closure_source": row.get("closure_source"),
                    "closure_action": row.get("closure_action"),
                    "closure_reason": row.get("closure_reason"),
                    "calib_reason": row.get("calib_reason"),
                    "handover_owner": row.get("handover_owner"),
                    "handover_note": row.get("handover_note"),
                }
                for row in pending
            ],
            "blocked_requests": [
                {
                    "设备名称": row.get("设备名称", ""),
                    "status": row.get("status"),
                    "closure_source": row.get("closure_source"),
                    "closure_action": row.get("closure_action"),
                    "closure_reason": row.get("closure_reason"),
                    "blocked_action": row.get("blocked_action"),
                    "blocked_source": row.get("blocked_source"),
                    "blocked_reason": row.get("blocked_reason"),
                    "resume_entry": row.get("blocked_handover_owner"),
                }
                for row in blocked
            ],
            "closed_by_calibration": sum(
                1 for row in rows if row.get("closure_source") == CALIB_SOURCE
            ),
            "closed_by_equipment": sum(
                1 for row in rows if row.get("closure_source") == EQUIP_SOURCE
            ),
            "closed_by_return": sum(
                1 for row in rows if row.get("closure_action") == "归还设备"
            ),
        }

    def find_by_name(self, name: str) -> dict[str, Any] | None:
        """按设备名称查找。"""
        return store.find_one_by(self.MODULE, "设备名称", name)
