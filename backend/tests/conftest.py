"""测试夹具：每个用例一份独立 SQLite，互不污染示例数据。

直接调用领域服务与路由函数，不依赖 HTTP 客户端；路由层的参数解析用
``ActionPayload`` 原样构造，保证与线上请求走同一条代码路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.store as store_module


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "workbench.sqlite3"))
    # store 是模块级单例；就地切到临时库，服务模块持有的引用因此始终有效。
    store_module.store.reset()
    from app.services import SERVICES

    art = SERVICES["artifact_register"]
    res = SERVICES["restoration_record"]
    with store_module.store.edit("artifact_register") as rows:
        rows[0].update({"遗物编号": "ARTI-0001"})
        rows[1].update({"遗物编号": "ARTI-0002"})
        rows[2].update({
            "遗物编号": "ARTI-0003", "器物名称": "铜件", "status": "已入库",
            "保管状态": "在库", "借出状态": "未借出", "借用人": "", "借出凭据": "",
            "借出时间": None,
        })
    with store_module.store.edit("restoration_record") as rows:
        rows[1].update({
            "遗物编号": "ARTI-0003", "修复对象": "铜件", "status": "修复中",
            "工序回执": [], "用料核销": [],
        })
    return SERVICES


@pytest.fixture()
def run(app_env):
    """按模块 key + 记录 id + 动作 + 参数执行，返回 (ok, message, entry)。"""
    from app.schemas import ActionPayload
    from app.routers.resource import run_action as route_action

    def _run(module: str, entry_id: int, action: str, **values):
        payload = ActionPayload(action=action, values=values)
        result = route_action(module, entry_id, payload)
        return result.ok, result.message, result.entry

    return _run
