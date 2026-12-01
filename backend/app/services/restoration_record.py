"""文物修复领域服务：可继续处理的工序回执 + 与遗物借还的跨模块核对。

工序回执是修复档案上的一条持久记录，以「请求号」幂等：同一个请求号无论
重放多少次都只对应一次实际执行、一次用料核销。回执状态区分：

* ``计划中`` —— 已登记接班安排，尚未实际执行；属于“未交接的处理”；
* ``已执行`` —— 工序真的做过，用料已核销，回读/重放都以这份凭据为准。

动作：

* ``接班确认`` —— 第二班修复师接管工序并写回回执。请求号重复时按原结果
  重放，不再次核销用料；请求号首次出现时才真正执行。
* ``恢复工序`` —— 按原请求号找回实际执行依据：已执行则重放凭据，计划中则在
  器物仍处于借出状态时继续执行。器物已归还入库且没有重新借用时，未执行的
  工序不得继续开工。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

RECEIPT_PLANNED = "计划中"
RECEIPT_EXECUTED = "已执行"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _normalise_materials(values: dict[str, Any]) -> list[dict[str, Any]]:
    """把前端可能给出的各种用料写法归一成 [{名称, 数量}]，便于逐条核销与回读。"""
    raw = values.get("实际用料")
    if raw in (None, "", []):
        raw = values.get("用料清单")
    if raw in (None, "", []):
        raw = values.get("材质用量")
    default_name = (
        str(values.get("材质") or values.get("耗材名称") or values.get("工序") or "耗材")
    )
    if raw is None or raw == "":
        return []
    if isinstance(raw, (int, float)):
        return [{"名称": default_name, "数量": raw}]
    if isinstance(raw, str):
        text = raw.strip()
        try:
            return [{"名称": default_name, "数量": float(text)}]
        except ValueError:
            return [{"名称": text, "数量": 1}]
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, list):
        rows: list[dict[str, Any]] = []
        for item in raw:
            if isinstance(item, dict):
                rows.append({
                    "名称": item.get("名称") or item.get("name") or default_name,
                    "数量": item.get("数量", item.get("qty", 1)),
                })
            elif isinstance(item, (int, float)):
                rows.append({"名称": default_name, "数量": item})
            else:
                rows.append({"名称": str(item), "数量": 1})
        return rows
    return []


def _materials_key(rows: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(row["名称"], row["数量"]) for row in rows]


class RestorationRecordService(BaseModuleService):
    MODULE = "restoration_record"
    ENTITY = "修复档案"
    OPERATION_TERM = "开始修复"
    ACTION_HOLD = None
    LIST_FIELDS = ["遗物编号", "修复对象", "病害类型", "修复方法", "修复材料", "修复周期",
                   "修复师", "修复状态", "备注说明"]
    REQUIRED_FIELDS = ["修复对象", "病害类型", "修复方法"]
    STATUS_ORDER = ["待修复", "修复中", "已修复", "需重做"]
    ACTION_RULES = {"开始修复": "修复中", "申请重做": "需重做"}
    ACTION_HANDLERS = {
        "接班确认": "_confirm_handover",
        "恢复工序": "_resume_step",
        "完成修复": "_complete",
    }
    # 一回动作同时读写修复档案与遗物档案，借还状态与工序回执在同一事务里核对。
    WRITE_MODULES = ("restoration_record", "artifact_register")
    NEGATIVE_ACTIONS = []

    # ---------------------------------------------------------------- 回读视图

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return self._readback(entry)

    @staticmethod
    def _readback(entry: dict[str, Any]) -> dict[str, Any]:
        view = dict(entry)
        receipts = entry.get("工序回执", [])
        view["已执行工序"] = [row for row in receipts if row.get("状态") == RECEIPT_EXECUTED]
        view["计划工序"] = [row for row in receipts if row.get("状态") == RECEIPT_PLANNED]
        view["已核销用料"] = [
            {"请求号": row["请求号"], "工序": row["工序"], "用料": row.get("实际用料", [])}
            for row in receipts
            if row.get("状态") == RECEIPT_EXECUTED
        ]
        return view

    # ---------------------------------------------------------------- 工具方法

    @staticmethod
    def _receipts(entry: dict[str, Any]) -> list[dict[str, Any]]:
        return entry.setdefault("工序回执", [])

    @staticmethod
    def _find_receipt(entry: dict[str, Any], request_no: str) -> dict[str, Any] | None:
        return next(
            (row for row in entry.get("工序回执", []) if row.get("请求号") == request_no),
            None,
        )

    def _artifact_for(self, entry: dict[str, Any], values: dict[str, Any]) -> dict[str, Any] | None:
        """按遗物编号或修复对象找回同器物档案；两条模块靠它核对同一器物。"""
        keys = [
            values.get("遗物编号"),
            entry.get("遗物编号"),
            entry.get("修复对象"),
            values.get("修复对象"),
        ]
        for key in [k for k in keys if k]:
            found = store.find_by("artifact_register", "遗物编号", key)
            if found is not None:
                return found
        for key in [k for k in keys if k]:
            found = store.find_by("artifact_register", "器物名称", key)
            if found is not None:
                return found
        return None

    @staticmethod
    def _artifact_borrowed(artifact: dict[str, Any]) -> bool:
        return (
            artifact.get("借出状态") == "借出中"
            and artifact.get("保管状态", "在库") in ("借出", "借出中")
        )

    def _reply(
        self, receipt: dict[str, Any], prefix: str, *, replayed: bool = False
    ) -> tuple[dict[str, Any] | None, str]:
        """回读凭据本身，明确区分已执行和计划中，并带上用料与来源。"""
        status = receipt.get("状态")
        if status == RECEIPT_EXECUTED:
            materials = "、".join(
                f"{row['名称']}×{row['数量']}" for row in receipt.get("实际用料", [])
            ) or "无"
            tail = (
                "本次为回执回读，未再次核销用料"
                if replayed
                else "已按此凭据核销用料，重复提交只会回读该凭据"
            )
            return receipt, (
                f"{prefix}：请求号 {receipt['请求号']} 的「{receipt['工序']}」已于"
                f"{receipt.get('执行时间')}实际执行，用料 {materials}，"
                f"来源凭据 {receipt.get('来源凭据') or '未记录'}；{tail}"
            )
        return receipt, (
            f"{prefix}：请求号 {receipt['请求号']} 的「{receipt['工序']}」仍为计划中，尚未实际执行"
        )

    # ---------------------------------------------------------------- 接班确认

    def _confirm_handover(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        request_no = str(values.get("请求号") or "").strip()
        step = str(values.get("工序") or values.get("工序名称") or "").strip()
        if not request_no:
            return None, "接班确认缺少请求号，无法按原号找回或幂等重放"
        if not step:
            return None, "接班确认缺工序名称"

        existing = self._find_receipt(entry, request_no)
        if existing is not None:
            return self._replay(entry, existing, request_no, step, values)

        # 新申请的工序同样要看器物当前是否在借出中：已归还入库的器物不能
        # 不经重新借用就登记“在办交接”，否则归还状态会被计划回执暗中复活。
        artifact = self._artifact_for(entry, values)
        if artifact is None:
            return None, (
                f"找不到与修复对象「{entry.get('修复对象')}」对应的遗物档案，"
                "无法核对借用与保管状态"
            )
        if not self._artifact_borrowed(artifact):
            return None, (
                f"遗物 {artifact.get('遗物编号')} 当前保管状态为「{artifact.get('保管状态', '在库')}」"
                f"、借出状态为「{artifact.get('借出状态', '未借出')}」；"
                "已归还入库的器物必须重新借用后才能申请接班"
            )
        borrower = str(artifact.get("借用人") or "")
        materials = _normalise_materials(values)
        handler = str(values.get("接班人") or values.get("修复师") or "").strip() or borrower
        execute = values.get("执行", True)
        if isinstance(execute, str):
            execute = execute.strip().lower() not in ("false", "0", "否", "no")

        receipt = {
            "回执编号": f"工序-{entry['id']}-{len(self._receipts(entry)) + 1}",
            "请求号": request_no,
            "工序": step,
            "状态": RECEIPT_PLANNED,
            "计划用料": materials,
            "实际用料": [],
            "来源凭据": str(values.get("来源凭据") or "").strip(),
            "接班人": handler,
            "计划班次": str(values.get("班次") or values.get("接班班次") or ""),
            "执行班次": "",
            "受理时间": _now(),
            "执行时间": None,
            "回报状态": "未回报",
            "上次响应": "",
        }
        self._receipts(entry).append(receipt)

        if not execute:
            return receipt, (
                f"已登记接班计划：请求号 {request_no} 的「{step}」处于计划中，"
                "尚未交接执行，用料未核销"
            )

        return self._execute(
            entry, receipt, values, handler, prefix="接班确认"
        )

    def _replay(
        self,
        entry: dict[str, Any],
        receipt: dict[str, Any],
        request_no: str,
        step: str,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        if step and step != receipt.get("工序"):
            return None, (
                f"请求号 {request_no} 已用于工序「{receipt['工序']}」，"
                f"不能改用于「{step}」；请使用新的请求号"
            )
        materials = _normalise_materials(values)
        if materials and _materials_key(materials) != _materials_key(receipt.get("实际用料") or receipt.get("计划用料") or []):
            return None, (
                f"请求号 {request_no} 已登记用料 "
                f"{receipt.get('实际用料') or receipt.get('计划用料')}，"
                "与原号重放的用料不一致；重放不会再次核销，请核对凭据"
            )
        if receipt.get("状态") == RECEIPT_EXECUTED:
            return self._reply(receipt, "重放已完成回执", replayed=True)
        # 计划中的回执按原号继续处理，仍受同一器物的借出状态约束。
        handler = str(values.get("接班人") or receipt.get("接班人") or entry.get("修复师") or "")
        return self._execute(
            entry, receipt, values, handler, prefix="恢复工序"
        )

    # ---------------------------------------------------------------- 恢复工序

    def _resume_step(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        request_no = str(values.get("请求号") or "").strip()
        step = str(values.get("工序") or values.get("工序名称") or "").strip()
        receipt = self._find_receipt(entry, request_no) if request_no else None
        if request_no and receipt is None:
            return None, f"修复档案上没有请求号 {request_no} 的工序回执，无法按原号恢复"
        if receipt is None and not step:
            return None, "恢复工序需要提供原请求号或工序名称"

        if receipt is None:
            # 无原号可依时，只允许找回唯一同名的计划中工序。
            candidates = [
                row for row in entry.get("工序回执", [])
                if row.get("工序") == step and row.get("状态") == RECEIPT_PLANNED
            ]
            if not candidates:
                return None, f"没有可继续处理的「{step}」工序回执，请先申请接班"
            if len(candidates) > 1:
                return None, f"「{step}」存在多项在办交接，请提供原请求号"
            receipt = candidates[0]

        request_no = receipt["请求号"]
        if receipt.get("状态") == RECEIPT_EXECUTED:
            return self._reply(receipt, "恢复工序", replayed=True)
        if receipt.get("状态") != RECEIPT_PLANNED:
            return None, f"请求号 {request_no} 的工序回执状态为 {receipt.get('状态')}，不能恢复"

        materials = _normalise_materials(values)
        if materials and _materials_key(materials) != _materials_key(receipt.get("计划用料") or []):
            return None, f"请求号 {request_no} 的计划用料与本次恢复用料不一致，不能核销"
        handler = str(values.get("接班人") or receipt.get("接班人") or entry.get("修复师") or "")
        return self._execute(
            entry, receipt, values, handler, prefix="恢复工序"
        )

    # ---------------------------------------------------------------- 执行内核

    def _execute(
        self,
        entry: dict[str, Any],
        receipt: dict[str, Any],
        values: dict[str, Any],
        handler: str,
        *,
        prefix: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        artifact = self._artifact_for(entry, values)
        if artifact is None:
            return None, (
                f"找不到与修复对象「{entry.get('修复对象')}」对应的遗物档案，"
                "无法核对借用与保管状态"
            )
        if not self._artifact_borrowed(artifact):
            return None, (
                f"遗物 {artifact.get('遗物编号')} 当前保管状态为「{artifact.get('保管状态', '在库')}」"
                f"、借出状态为「{artifact.get('借出状态', '未借出')}」；"
                "已归还入库的器物必须重新借用后才能继续开工"
            )
        borrower = str(artifact.get("借用人") or "")
        designee = str(receipt.get("接班人") or "")
        if not handler:
            handler = designee or borrower
        # 允许的接管人：当前借用人，或回执上已指派的接班人（接班即交接）。
        allowed = {name for name in (borrower, designee) if name}
        if handler and allowed and handler not in allowed:
            return None, (
                f"遗物 {artifact.get('遗物编号')} 的借用人是「{borrower or '无'}」、"
                f"回执指派的接班人是「{designee or '无'}」；"
                f"「{handler}」未接管该器物，不能执行这道工序"
            )

        source = str(values.get("来源凭据") or "").strip()
        if not source:
            source = str(artifact.get("借出凭据") or "").strip()
        if not source:
            return None, "缺少来源凭据，无法记录原处理所用料的来源"

        materials = _normalise_materials(values) or list(receipt.get("计划用料") or [])
        receipt["实际用料"] = materials
        receipt["来源凭据"] = source
        receipt["接班人"] = handler or receipt.get("接班人", "")
        receipt["执行班次"] = str(values.get("班次") or values.get("接班班次") or receipt.get("计划班次") or "")
        receipt["执行时间"] = _now()
        receipt["状态"] = RECEIPT_EXECUTED
        receipt["回报状态"] = "已回报"
        receipt["上次响应"] = "执行完成"
        self._consume(entry, receipt)
        # 接班完成后，器物在当前借用内的实际保管人转为接班修复师。
        if handler:
            artifact["借用人"] = handler
            artifact["接管班次"] = receipt["执行班次"]
        return self._reply(
            receipt, prefix or "接班确认", replayed=False
        )

    @staticmethod
    def _consume(entry: dict[str, Any], receipt: dict[str, Any]) -> None:
        """每个请求号只写一次核销台账，重试走重放分支，绝不二次核销。"""
        ledger = entry.setdefault("用料核销", [])
        if any(row.get("请求号") == receipt["请求号"] for row in ledger):
            return
        ledger.append({
            "请求号": receipt["请求号"],
            "工序": receipt["工序"],
            "用料": list(receipt.get("实际用料") or []),
            "来源凭据": receipt.get("来源凭据"),
            "核销时间": receipt.get("执行时间"),
        })

    # ---------------------------------------------------------------- 完成修复

    def _complete(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        planned = [
            row for row in entry.get("工序回执", [])
            if row.get("状态") == RECEIPT_PLANNED
        ]
        if planned:
            names = "、".join(f"{row['工序']}({row['请求号']})" for row in planned)
            return None, f"仍有未交接的工序：{names}；完成修复前须先执行或作废这些回执"
        entry["status"] = "已修复"
        entry["pending"] = False
        entry["abnormal"] = False
        return entry, f"{self.ENTITY}已完成修复"
