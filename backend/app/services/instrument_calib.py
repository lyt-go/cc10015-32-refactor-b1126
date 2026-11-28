"""仪器校准领域服务：校准不合格时联动设备清单停用对应设备。

设备记录的实际停用写入由设备清单服务接管（``disable_by_calibration``），
本模块不再直接改设备状态。校准发起时仍回传原有的校准状态与设备原因字段：
``calib_failed`` / ``calib_reason`` 由设备清单写入后随返回结果一并回传。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.equipment_manifest import EquipmentManifestService
from app.store import store


class InstrumentCalibService(BaseModuleService):
    MODULE = "instrument_calib"
    ENTITY = "校准记录"
    OPERATION_TERM = "执行校准"
    LIST_FIELDS = ["仪器名称", "校准项目", "标准参数", "实测参数", "偏差值", "校准人", "校准日期", "备注说明"]
    REQUIRED_FIELDS = ["仪器名称", "校准项目", "标准参数"]
    STATUS_ORDER = ["待校准", "已校准", "已签署", "不合格"]
    ACTION_RULES = {"执行校准": "已校准", "签署报告": "已签署", "停用仪器": "不合格"}
    NEGATIVE_ACTIONS = ["停用仪器"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 同一份校准请求重复提交按失败处理，沿用原有已执行答复。
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        with store.entry_lock(self.MODULE, entry_id):
            if store.is_idempotent(idempotent_key):
                return None, f"动作「{action}」已执行，请勿重复操作"

            existing_status = entry.get("status")
            entry["status"] = target
            entry["pending"] = target in ("待校准", "已校准")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS

            store.mark_idempotent(idempotent_key)

        # 停用仪器（不合格）时联动设备清单停用对应设备；设备记录由设备清单写入。
        equipment_effect: dict[str, Any] | None = None
        if action == "停用仪器":
            equipment_effect = self._disable_equipment(entry.get("仪器名称", ""))

        # 校准发起时仍回传原有校准状态和设备原因字段。
        entry["previous_status"] = existing_status
        if equipment_effect is not None:
            entry["calib_failed"] = bool(equipment_effect.get("calib_failed"))
            entry["calib_reason"] = equipment_effect.get("calib_reason", "")
            if equipment_effect.get("calib_pending"):
                entry["calib_pending"] = True
                entry["handover_note"] = equipment_effect.get("handover_note", "")

        return entry, f"{self.ENTITY}已{action}"

    def _disable_equipment(self, instrument_name: str) -> dict[str, Any] | None:
        """把停用交给设备清单落库，并取回实际写入后的设备记录。"""
        service = EquipmentManifestService()
        equipment, _ = service.disable_by_calibration(instrument_name, instrument_name)
        return equipment

    def is_instrument_calibrated(self, instrument_name: str) -> bool:
        """检查仪器是否已校准且合格。"""
        rows = store.find_by(self.MODULE, "仪器名称", instrument_name)
        return any(
            r.get("status") in ("已校准", "已签署") and not r.get("abnormal")
            for r in rows
        )
