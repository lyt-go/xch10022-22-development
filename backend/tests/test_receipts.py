"""工序回执与遗物借还的跨模块核对。

覆盖任务给出的顺序：工序已实际执行但应答未送达 → 接班/归还 → 再按原号申请处理。
"""

from __future__ import annotations

import json
import threading

from app.services import SERVICES
from app.store import store


def _receipts(entry_id=2):
    return SERVICES["restoration_record"].get_entry(entry_id)


def _ledger(entry_id=2):
    return store.find("restoration_record", entry_id).get("用料核销", [])


def _borrow(run, request_no="BORROW-01", borrower="第一班修复师"):
    return run("artifact_register", 3, "借出", 借用人=borrower, 请求号=request_no)


def test_borrow_requires_borrower_and_proof(run):
    ok, message, _ = run("artifact_register", 3, "借出")
    assert not ok and "借用人" in message
    ok, message, _ = _borrow(run)
    assert ok and "BORROW-01" in message


def test_executed_receipt_replays_without_reconsuming_materials(run):
    assert _borrow(run)[0]
    ok, message, entry = run(
        "restoration_record", 2, "接班确认",
        请求号="RQ-浸洗-001", 工序="耗材浸洗", 班次="第二班", 接班人="第二班修复师",
        实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01",
    )
    assert ok and entry["回报状态"] == "已回报"
    assert "已于" in message and "已按此凭据核销用料" in message
    assert len(_ledger()) == 1
    ledger_before = json.dumps(_ledger(), sort_keys=True, ensure_ascii=False)

    # 应答丢失后的重试：同号同料，只回读，不再核销。
    ok, message, entry = run(
        "restoration_record", 2, "接班确认",
        请求号="RQ-浸洗-001", 工序="耗材浸洗", 接班人="第二班修复师",
        实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01",
    )
    assert ok and "重放已完成回执" in message and "未再次核销" in message
    assert json.dumps(_ledger(), sort_keys=True, ensure_ascii=False) == ledger_before
    assert len(_ledger()) == 1


def test_readback_separates_executed_from_planned(run):
    assert _borrow(run)[0]
    run("restoration_record", 2, "接班确认",
        请求号="RQ-浸洗-001", 工序="耗材浸洗", 接班人="第二班修复师",
        实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01")
    run("restoration_record", 2, "接班确认",
        请求号="RQ-加固-002", 工序="加固", 接班人="第二班修复师", 执行=False,
        实际用料=[{"名称": "树脂", "数量": 100}], 来源凭据="BORROW-01")

    view = _receipts()
    assert [row["请求号"] for row in view["已执行工序"]] == ["RQ-浸洗-001"]
    assert [row["请求号"] for row in view["计划工序"]] == ["RQ-加固-002"]
    assert view["已核销用料"][0]["用料"] == [{"名称": "丙酮", "数量": 500}]


def test_return_blocked_while_pending_handover(run):
    assert _borrow(run)[0]
    run("restoration_record", 2, "接班确认",
        请求号="RQ-浸洗-001", 工序="耗材浸洗", 接班人="第二班修复师", 执行=False,
        实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01")
    ok, message, _ = run("artifact_register", 3, "归还")
    assert not ok
    assert "未交接" in message and "RQ-浸洗-001" in message


def test_two_handovers_must_both_be_cleared_before_return(run):
    assert _borrow(run)[0]
    run("restoration_record", 2, "接班确认", 请求号="RQ-A", 工序="耗材浸洗",
        接班人="第二班修复师", 执行=False, 实际用料=[{"名称": "丙酮", "数量": 500}],
        来源凭据="BORROW-01")
    run("restoration_record", 2, "接班确认", 请求号="RQ-B", 工序="加固",
        接班人="第二班修复师", 执行=False, 实际用料=[{"名称": "树脂", "数量": 100}],
        来源凭据="BORROW-01")

    assert not run("artifact_register", 3, "归还")[0]
    assert run("restoration_record", 2, "接班确认", 请求号="RQ-A", 工序="耗材浸洗",
               接班人="第二班修复师", 实际用料=[{"名称": "丙酮", "数量": 500}],
               来源凭据="BORROW-01")[0]
    # 只清了一项，归还仍被另一项未交接处理拦住。
    ok, message, _ = run("artifact_register", 3, "归还")
    assert not ok and "RQ-B" in message
    assert run("restoration_record", 2, "恢复工序", 请求号="RQ-B",
               接班人="第二班修复师", 实际用料=[{"名称": "树脂", "数量": 100}])[0]
    assert run("artifact_register", 3, "归还")[0]


def test_resume_after_return_reads_back_executed_result(run):
    assert _borrow(run)[0]
    run("restoration_record", 2, "接班确认", 请求号="RQ-浸洗-001", 工序="耗材浸洗",
        接班人="第二班修复师", 实际用料=[{"名称": "丙酮", "数量": 500}],
        来源凭据="BORROW-01")
    assert run("artifact_register", 3, "归还")[0]
    ok, message, _ = run("restoration_record", 2, "恢复工序", 请求号="RQ-浸洗-001")
    assert ok and "已于" in message and "未再次核销" in message
    assert len(_ledger()) == 1


def test_returned_artifact_cannot_restart_without_borrowing(run):
    assert _borrow(run)[0]
    # 归还前必须先清掉未交接工序：有在办交接时归还就不成立。
    assert run("restoration_record", 2, "接班确认", 请求号="RQ-X", 工序="耗材浸洗",
               接班人="第二班修复师", 执行=False,
               实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01")[0]
    assert not run("artifact_register", 3, "归还")[0]
    assert run("restoration_record", 2, "恢复工序", 请求号="RQ-X",
               接班人="第二班修复师", 实际用料=[{"名称": "丙酮", "数量": 500}])[0]
    assert run("artifact_register", 3, "归还")[0]
    assert not run("artifact_register", 3, "继续开工")[0]

    # 已归还入库后，新的接班申请本身就被拒绝：必须先重新借用。
    ok, message, _ = run("restoration_record", 2, "接班确认", 请求号="RQ-Y", 工序="补配",
                         接班人="第三班修复师", 执行=False,
                         实际用料=[{"名称": "石膏", "数量": 200}], 来源凭据="BORROW-01")
    assert not ok and "重新借用" in message
    assert store.find("restoration_record", 2)["工序回执"] == [
        r for r in store.find("restoration_record", 2)["工序回执"]
        if r["请求号"] == "RQ-X"
    ]
    assert run("artifact_register", 3, "借出", 借用人="第三班修复师", 请求号="BORROW-02")[0]
    assert run("restoration_record", 2, "接班确认", 请求号="RQ-Y", 工序="补配",
               接班人="第三班修复师", 实际用料=[{"名称": "石膏", "数量": 200}],
               来源凭据="BORROW-02")[0]


def test_materials_and_source_travel_with_receipt(run):
    assert _borrow(run)[0]
    run("restoration_record", 2, "接班确认", 请求号="RQ-M", 工序="耗材浸洗",
        接班人="第二班修复师", 实际用料=[{"名称": "丙酮", "数量": 500}],
        来源凭据="BORROW-01")
    view = _receipts()
    receipt = next(r for r in view["已执行工序"] if r["请求号"] == "RQ-M")
    assert receipt["来源凭据"] == "BORROW-01"
    assert receipt["实际用料"] == [{"名称": "丙酮", "数量": 500}]
    ledger = _ledger()
    assert ledger[0]["来源凭据"] == "BORROW-01"
    assert ledger[0]["用料"] == [{"名称": "丙酮", "数量": 500}]


def test_reusing_request_no_for_another_step_is_rejected(run):
    assert _borrow(run)[0]
    assert run("restoration_record", 2, "接班确认", 请求号="RQ-1", 工序="耗材浸洗",
               接班人="第二班修复师", 实际用料=[{"名称": "丙酮", "数量": 500}],
               来源凭据="BORROW-01")[0]
    ok, message, _ = run("restoration_record", 2, "接班确认", 请求号="RQ-1", 工序="加固",
                         接班人="第二班修复师", 实际用料=[{"名称": "树脂", "数量": 100}])
    assert not ok and "不能改用于" in message


def test_parallel_return_and_resume_only_one_wins(run, app_env):
    """仓管归还与接班人恢复并发：二者在同一事务里核对，只有一个按真实状态成功。"""
    assert _borrow(run)[0]
    assert run("restoration_record", 2, "接班确认", 请求号="RQ-RACE", 工序="耗材浸洗",
               接班人="第二班修复师", 执行=False,
               实际用料=[{"名称": "丙酮", "数量": 500}], 来源凭据="BORROW-01")[0]

    results = {}

    def do_return():
        results["return"] = run("artifact_register", 3, "归还")[0]

    def do_resume():
        results["resume"] = run("restoration_record", 2, "接班确认",
                               请求号="RQ-RACE", 工序="耗材浸洗",
                               接班人="第二班修复师",
                               实际用料=[{"名称": "丙酮", "数量": 500}],
                               来源凭据="BORROW-01")[0]

    threads = [threading.Thread(target=do_return), threading.Thread(target=do_resume)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results.values()) == [False, True]
    artifact = SERVICES["artifact_register"].get_entry(3)
    view = _receipts()
    if results["return"]:
        # 归还是按“无未交接”成功的：器物在库，工序未执行。
        assert artifact["借出状态"] == "未借出"
        assert not view["已执行工序"]
    else:
        # 恢复先执行：器物仍借出中，用料只核销一次。
        assert artifact["借出状态"] == "借出中"
        assert [r["请求号"] for r in view["已执行工序"]] == ["RQ-RACE"]
        assert len(view["已核销用料"]) == 1
