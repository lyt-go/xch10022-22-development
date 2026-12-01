"""遗物登记领域服务：借还器物时核对是否还有未交接的处理。

保管状态与借出状态是本模块对同一器物「真实处理结果」的权威记录：

* ``入库归档`` 只能从可入库状态执行，已归还入库的器物不得未经借用直接开工；
* ``借出`` 写入借用人、借出凭据和借出时间，工序凭据据此核对来源；
* ``归还`` 在同一事务里核对修复档案上是否还有未交接（计划中）的工序回执，
  有则拒绝归还，并把回执里的未交接工序一并回读给仓管。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

RESTORATION = "restoration_record"
PENDING_RECEIPT_STATES = ("计划中",)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class ArtifactRegisterService(BaseModuleService):
    MODULE = "artifact_register"
    ENTITY = "遗物档案"
    OPERATION_TERM = "确认遗物"
    ACTION_HOLD = None
    LIST_FIELDS = ["遗物编号", "出土地点", "出土层位", "遗物类型", "器物名称", "完整程度",
                   "登记人", "保管状态", "借出状态", "借用人", "备注说明"]
    REQUIRED_FIELDS = ["遗物编号", "出土地点", "出土层位"]
    STATUS_ORDER = ["待登记", "已登记", "已清洗", "已入库"]
    ACTION_RULES = {"确认遗物": "已登记", "清洗登记": "已清洗"}
    ACTION_HANDLERS = {
        "借出": "_borrow",
        "归还": "_return",
        "入库归档": "_archive",
        "继续开工": "_continue_work",
        "开始修复": "_continue_work",
    }
    # 借还动作与修复回执必须在同一事务里核对。
    WRITE_MODULES = ("artifact_register", RESTORATION)
    NEGATIVE_ACTIONS = []

    # ---------------------------------------------------------------- 登记补字段

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            entry.setdefault("保管状态", "在库")
            entry.setdefault("借出状态", "未借出")
            entry.setdefault("借用人", "")
            entry.setdefault("借出凭据", "")
            entry.setdefault("借出时间", None)
        return entry, missing

    # ---------------------------------------------------------------- 回读视图

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return self._readback(entry)

    @staticmethod
    def _readback(entry: dict[str, Any]) -> dict[str, Any]:
        view = dict(entry)
        view["在库"] = entry.get("借出状态", "未借出") == "未借出"
        view["未交接工序"] = ArtifactRegisterService._pending_steps(entry)
        return view

    @staticmethod
    def _pending_steps(artifact: dict[str, Any]) -> list[dict[str, Any]]:
        """从修复档案回读该器物仍在计划中（未交接）的工序回执。"""
        steps: list[dict[str, Any]] = []
        for record in store.rows(RESTORATION):
            if not ArtifactRegisterService._matches(record, artifact):
                continue
            for receipt in record.get("工序回执", []):
                if receipt.get("状态") in PENDING_RECEIPT_STATES:
                    steps.append({
                        "修复档案": record.get("id"),
                        "工序": receipt.get("工序"),
                        "请求号": receipt.get("请求号"),
                        "接班人": receipt.get("接班人"),
                        "状态": receipt.get("状态"),
                    })
        return steps

    @staticmethod
    def _matches(record: dict[str, Any], artifact: dict[str, Any]) -> bool:
        """同一器物的判定：优先用遗物编号，编号缺失时才退回器物名称。"""
        code = artifact.get("遗物编号")
        object_keys = [record.get("遗物编号"), record.get("修复对象")]
        if code:
            return code in object_keys
        name = artifact.get("器物名称")
        return bool(name) and name in object_keys

    # ---------------------------------------------------------------- 借出

    def _borrow(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("借出状态") == "借出中":
            request_no = str(values.get("请求号") or "").strip()
            if request_no and request_no == entry.get("借出凭据"):
                return entry, (
                    f"遗物 {entry.get('遗物编号')} 已按凭据 {request_no} 借出给"
                    f"{entry.get('借用人') or '借用人'}；本次为原号重放，未重复登记借用"
                )
            return None, (
                f"遗物 {entry.get('遗物编号')} 已借出给{entry.get('借用人') or '借用人'}，"
                "请先归还再重新借用"
            )
        borrower = str(values.get("借用人") or values.get("接班人") or "").strip()
        if not borrower:
            return None, "借出缺少借用人，无法确定交接对象"
        if entry.get("status") != "已入库" and not values.get("允许未入库借用"):
            return None, (
                f"遗物 {entry.get('遗物编号')} 当前状态为「{entry.get('status')}」，"
                "只有已入库器物才进入借还保管流程；请先入库归档"
            )
        proof = str(values.get("来源凭据") or values.get("请求号") or "").strip()
        if not proof:
            return None, "借出缺少来源凭据/请求号，无法让后续工序追溯来源"
        entry["借出状态"] = "借出中"
        entry["保管状态"] = "借出"
        entry["借用人"] = borrower
        entry["借出凭据"] = proof
        entry["借出时间"] = _now()
        entry["pending"] = True
        return entry, f"遗物 {entry.get('遗物编号')} 已借出给{borrower}，凭据 {proof}"

    # ---------------------------------------------------------------- 归还

    def _return(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("借出状态", "未借出") != "借出中":
            return None, f"遗物 {entry.get('遗物编号')} 当前没有借出，无需归还"

        # 同一事务里从修复档案读写真实状态：仓管与接班人不各按旧快照成功。
        pending = self._pending_steps(entry)
        if pending:
            names = "、".join(
                f"「{row['工序']}」(请求号 {row['请求号']}，接班人 {row['接班人']}，{row['状态']})"
                for row in pending
            )
            return None, (
                f"遗物 {entry.get('遗物编号')} 还有未交接的处理：{names}；"
                "须由接班人执行完成或作废回执后才能确认归还"
            )

        entry["借出状态"] = "未借出"
        entry["保管状态"] = "在库"
        entry["归还时间"] = _now()
        entry["pending"] = False
        return entry, f"遗物 {entry.get('遗物编号')} 已由{entry.get('借用人') or '借用人'}归还确认，保管状态在库"

    # ---------------------------------------------------------------- 入库

    def _archive(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("借出状态", "未借出") == "借出中":
            return None, (
                f"遗物 {entry.get('遗物编号')} 仍借出中给{entry.get('借用人') or '借用人'}，"
                "须先确认归还再入库归档"
            )
        if entry.get("status") == "已入库":
            return None, f"遗物 {entry.get('遗物编号')} 已经入库归档，不能重复入库"
        pending = self._pending_steps(entry)
        if pending:
            names = "、".join(f"「{row['工序']}」({row['请求号']})" for row in pending)
            return None, f"遗物 {entry.get('遗物编号')} 还有未交接的处理：{names}，不能入库归档"
        entry["status"] = "已入库"
        entry["pending"] = False
        entry["保管状态"] = "在库"
        return entry, f"遗物 {entry.get('遗物编号')} 已入库归档"

    # ---------------------------------------------------------------- 继续开工

    def _continue_work(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """已归还入库的器物，不经重新借用不能继续开工。"""
        if entry.get("status") == "已入库" and entry.get("借出状态", "未借出") != "借出中":
            return None, (
                f"遗物 {entry.get('遗物编号')} 已归还入库，必须重新借用后才能继续开工"
            )
        if entry.get("借出状态", "未借出") != "借出中":
            return None, f"遗物 {entry.get('遗物编号')} 不在借出中，没有可继续的交接"
        return entry, f"遗物 {entry.get('遗物编号')} 仍在借出中，可继续处理"
