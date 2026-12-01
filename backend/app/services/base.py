"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。

动作分两类：

* ``ACTION_RULES`` —— 简单的状态流转，动作即目标状态；
* ``ACTION_HANDLERS`` —— 需要跨模块核对、幂等重放或携带凭据的复杂动作，
  由各模块实现同名方法（签名 ``(entry, values) -> (entry | None, message)``）。

``WRITE_MODULES`` 声明一次动作要在一个事务里读写的模块集合。跨模块规则
（修复工序与遗物借还）必须在同一事务内读到真实状态，否则两边会各按旧快照
成功，产生互相冲突的保管状态。
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    ACTION_HANDLERS: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None
    WRITE_MODULES: tuple[str, ...] | None = None

    # ------------------------------------------------------------------ 查询

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    # ------------------------------------------------------------------ 登记

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    # ------------------------------------------------------------------ 动作

    def transaction_modules(self) -> tuple[str, ...]:
        return self.WRITE_MODULES or (self.MODULE,)

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """所有动作在一个跨模块事务里执行：读到的都是已提交的真实状态。

        校验失败时不留下任何半成品（例如只登记了计划回执却没核销），整份快照
        还原到事务开始时的状态，重试才有干净的依据。
        """
        with store.transaction(*self.transaction_modules()) as records:
            snapshot = {module: copy.deepcopy(rows) for module, rows in records.items()}
            entry, message = self._run_action(entry_id, action, values or {})
            if entry is None:
                for module, rows in snapshot.items():
                    records[module][:] = rows
            return entry, message

    def _run_action(
        self, entry_id: int, action: str, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        handler: Callable[[dict[str, Any], dict[str, Any]], tuple[dict[str, Any] | None, str]] | None
        handler = getattr(self, self.ACTION_HANDLERS[action], None) if action in self.ACTION_HANDLERS else None
        if handler is not None:
            return handler(entry, values)
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold["action"]:
            field = hold["match_field"]
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row["status"] == hold["source_status"]
                   for row in store.rows(hold["source"])):
                return None, hold["message"]
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    # ------------------------------------------------------------------ 统计

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
