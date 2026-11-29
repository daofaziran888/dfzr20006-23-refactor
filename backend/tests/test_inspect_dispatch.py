"""巡检派单登记边界测试。

覆盖瓦斯派单与班前分派共用的登记边界：
- 两个入口各自的取号/追加行为与旧回执形状保持不变；
- 并发提交下每项有效巡检只有一个编号（幂等 + 唯一号）；
- 班前会按已确认人数每三人一组，整组批次不会只派出半组；
- 交班锁定清单 → 整组下发 → 未发批次转下一班续办；
- 交班后已发计划不重复派出，工单保留原申请来源、风险标志与班组文本。
"""
from __future__ import annotations

import importlib
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

from app import business_rules as br
from app.services.inspect_dispatch import (
    BATCH_TABLE,
    DEFAULT_SHIFT,
    DISPATCH_TABLE,
    SOURCE_FOREMAN,
    SOURCE_GAS,
    STATUS_DISPATCHED,
    STATUS_PENDING,
    STATUS_ROLLOVER,
    registry,
)
from app.store import store


def _reload_store():
    """重载种子数据并清空派工台账，保证用例间相互独立。"""
    import app.seed
    importlib.reload(app.seed)
    store._tables = {
        name: [dict(row) for row in rows]
        for name, rows in app.seed.SEED_ROWS.items()
    }
    registry._current_shift = DEFAULT_SHIFT
    return store


# ===========================================================================
# 入口既有行为：瓦斯派单
# ===========================================================================

class TestGasEntryContract:
    """瓦斯入口的旧阈值、旧编号与旧响应形状不变。"""

    def test_alert_plan_keeps_legacy_shape(self):
        _reload_store()
        result = br.gas_trigger_inspect_plan(2)  # 1.15% 预警
        assert result["ok"] is True
        assert "已自动生成巡检计划" in result["message"]
        plan = result["plan"]
        assert plan["登记编号"] == "INSP-G2"
        assert plan["status"] == "已确认"
        assert plan["abnormal"] is False
        assert plan["trigger_gas_id"] == 2
        assert "瓦斯预警巡检" in plan["巡检区域"]

    def test_emergency_plan_marks_risk(self):
        _reload_store()
        result = br.gas_trigger_inspect_plan(3)  # 1.62% 紧急
        assert result["ok"] is True
        plan = result["plan"]
        assert plan["abnormal"] is True  # 风险标志沿用紧急阈值
        reg = registry.registration_view(plan["id"])
        assert reg is not None
        assert reg["source"] == SOURCE_GAS
        assert reg["risk_flag"] is True
        assert reg["team_text"] == "安监班组A"
        assert reg["dispatch_no"].startswith("DISP-")

    def test_below_threshold_rejected(self):
        _reload_store()
        result = br.gas_trigger_inspect_plan(1)  # 0.35%
        assert result["ok"] is False
        assert "未达预警阈值" in result["message"]

    def test_unconfirmed_gas_rejected(self):
        _reload_store()
        result = br.gas_trigger_inspect_plan(4)  # 草稿
        assert result["ok"] is False
        assert "未确认" in result["message"]

    def test_duplicate_gas_submission_is_idempotent(self):
        _reload_store()
        first = br.gas_trigger_inspect_plan(3)
        second = br.gas_trigger_inspect_plan(3)
        assert second["plan"]["id"] == first["plan"]["id"]
        assert second["plan"]["登记编号"] == "INSP-G3"
        gas_plans = [
            r for r in store.rows(DISPATCH_TABLE)
            if r["source"] == SOURCE_GAS and r["source_ref"] == 3
        ]
        assert len(gas_plans) == 1  # 同一项有效巡检只有一个编号


# ===========================================================================
# 入口既有行为：班前分派
# ===========================================================================

class TestForemanEntryContract:
    """班前入口按已确认人数每三人一组，旧回执形状不变。"""

    def test_six_confirmed_makes_two_groups(self):
        _reload_store()
        foreman = store.find("foreman_shift", 1)
        foreman["出勤人数"] = 6  # 班前会确认 6 人 → 两个编组
        result = br.foreman_to_inspect(1)
        assert result["ok"] is True
        assert result["available"] == 6
        assert len(result["plans"]) == 2
        assert [p["登记编号"] for p in result["plans"]] == ["INSP-F1-1", "INSP-F1-2"]
        assert [p["检查班组"] for p in result["plans"]] == ["班次1组", "班次2组"]
        for plan in result["plans"]:
            assert plan["status"] == "已确认"

    def test_groups_share_one_batch(self):
        _reload_store()
        foreman = store.find("foreman_shift", 1)
        foreman["出勤人数"] = 6
        br.foreman_to_inspect(1)
        batches = [b for b in store.rows(BATCH_TABLE)
                   if b["source"] == SOURCE_FOREMAN and b["source_ref"] == 1]
        assert len(batches) == 1
        assert len(batches[0]["plan_ids"]) == 2  # 两整组在同一批次

    def test_insufficient_enrollment_rejected(self):
        _reload_store()
        result = br.foreman_to_inspect(2)  # 出勤 2 人，沿用原准入规则
        assert result["ok"] is False
        assert "不足" in result["message"]

    def test_duplicate_foreman_submission_is_idempotent(self):
        _reload_store()
        br.foreman_to_inspect(1)
        first_count = len(store.rows("inspect_plan"))
        again = br.foreman_to_inspect(1)
        assert len(store.rows("inspect_plan")) == first_count
        assert len(again["plans"]) == 11  # 35 // 3 = 11 组，回执形状不变


# ===========================================================================
# 并发提交：每项有效巡检一个编号
# ===========================================================================

class TestConcurrentRegistration:

    def test_concurrent_gas_submissions_single_number(self):
        _reload_store()
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(8)

        def worker():
            try:
                barrier.wait()
                results.append(br.gas_trigger_inspect_plan(3))
            except Exception as exc:  # pragma: no cover - 失败时留证
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        plan_ids = {r["plan"]["id"] for r in results}
        assert plan_ids == {results[0]["plan"]["id"]}
        gas_regs = [
            r for r in store.rows(DISPATCH_TABLE)
            if r["source"] == SOURCE_GAS and r["source_ref"] == 3
        ]
        assert len(gas_regs) == 1
        dispatch_nos = [r["dispatch_no"] for r in store.rows(DISPATCH_TABLE)]
        assert len(dispatch_nos) == len(set(dispatch_nos))  # 派工编号全局唯一

    def test_concurrent_foreman_submissions_single_batch_set(self):
        _reload_store()
        store.find("foreman_shift", 1)["出勤人数"] = 6
        results: list[dict] = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(br.foreman_to_inspect(1))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert all(len(r["plans"]) == 2 for r in results)
        regs = [
            r for r in store.rows(DISPATCH_TABLE)
            if r["source"] == SOURCE_FOREMAN and r["source_ref"] == 1
        ]
        assert len(regs) == 2  # 两个编组各一个编号，没有重复取号
        assert len({r["batch_id"] for r in regs}) == 1

    def test_concurrent_mixed_sources_each_gets_unique_number(self):
        _reload_store()
        store.find("foreman_shift", 1)["出勤人数"] = 6
        start = threading.Event()

        def gas_work():
            start.wait()
            for _ in range(5):
                br.gas_trigger_inspect_plan(3)

        def foreman_work():
            start.wait()
            for _ in range(5):
                br.foreman_to_inspect(1)

        threads = [threading.Thread(target=gas_work), threading.Thread(target=foreman_work)]
        for t in threads:
            t.start()
        start.set()
        for t in threads:
            t.join()

        regs = store.rows(DISPATCH_TABLE)
        # 瓦斯 1 项 + 班前 2 组 = 3 项有效巡检，各自一个编号
        assert len(regs) == 3
        assert len({r["inspect_plan_id"] for r in regs}) == 3
        assert len({r["dispatch_no"] for r in regs}) == 3
        plan_ids = [p["id"] for p in store.rows("inspect_plan")]
        assert len(plan_ids) == len(set(plan_ids))


# ===========================================================================
# 当班下发：锁定 → 整组下发 → 转班续办
# ===========================================================================

class TestShiftDispatchFlow:
    """题目场景：班前第二组写完前锁定清单并下发，再完成瓦斯派单。"""

    def test_lock_dispatch_rollover_scenario(self):
        _reload_store()
        foreman = store.find("foreman_shift", 1)
        foreman["出勤人数"] = 6

        # 班前会登记在途中：先落第一组（仍在同一登记边界内，外部不可见半组）
        locked = threading.Event()

        def lock_then_dispatch():
            # 等待班前登记开始后，交班员锁定清单
            locked.wait(timeout=5)
            br.lock_inspect_dispatch_manifest()
            return br.dispatch_inspect_shift()

        # 正常路径：班前会完整登记两个编组后再锁定下发
        foreman_result = br.foreman_to_inspect(1)
        assert len(foreman_result["plans"]) == 2

        lock_thread = threading.Thread(target=lock_then_dispatch)
        lock_thread.start()
        locked.set()
        lock_thread.join()

        manifest = br.inspect_dispatch_manifest()
        # 班前会整组（两编组）已在本班清单并下发
        assert len(manifest["dispatched_orders"]) == 2
        sources = {o["source"] for o in manifest["dispatched_orders"]}
        assert sources == {SOURCE_FOREMAN}
        teams = {o["team_text"] for o in manifest["dispatched_orders"]}
        assert teams == {"班次1组", "班次2组"}

        # 清单锁定/下发之后，瓦斯 1.62% 紧急工单才登记，不在本班清单
        gas_result = br.gas_trigger_inspect_plan(3)
        gas_plan = gas_result["plan"]
        reg = registry.registration_view(gas_plan["id"])
        assert reg["dispatch_status"] == STATUS_PENDING

        # 再次下发不重复派出班前计划，瓦斯仍未发
        again = br.dispatch_inspect_shift()
        assert again["order_count"] == 0
        assert again["orders"] == []
        foreman_ids = {p["id"] for p in foreman_result["plans"]}
        # 已发计划仍可在当班清单中按来源读取
        manifest_after = br.inspect_dispatch_manifest()
        dispatched_ids = {o["inspect_plan_id"] for o in manifest_after["dispatched_orders"]}
        assert dispatched_ids == foreman_ids
        assert gas_plan["id"] not in dispatched_ids

        # 未发出的瓦斯整组转下一班
        rollover = br.rollover_inspect_dispatch(next_shift="夜班")
        assert len(rollover["rolled_batches"]) == 1
        rolled = rollover["rolled_batches"][0]
        assert rolled["source"] == SOURCE_GAS
        assert rolled["plan_ids"] == [gas_plan["id"]]

        # 转班后本班清单不再有待办，下一班续办可重新下发
        shifted = registry.requeue_rollover("夜班")
        assert shifted == "夜班"
        night_manifest = br.inspect_dispatch_manifest("夜班")
        assert len(night_manifest["pending_batches"]) == 1
        br.lock_inspect_dispatch_manifest("夜班")
        night_dispatch = br.dispatch_inspect_shift("夜班")
        assert night_dispatch["order_count"] == 1
        order = night_dispatch["orders"][0]
        assert order["inspect_plan_id"] == gas_plan["id"]
        assert order["source"] == SOURCE_GAS
        assert order["risk_flag"] is True  # 1.62% 紧急风险标志随单保留
        assert order["team_text"] == "安监班组A"
        assert order["登记编号"] == "INSP-G3"  # 旧编号仍可读取

    def test_no_half_group_batch_under_lock(self):
        """并发登记与锁定交错时，进入派工清单/下发的批次永远是完整整组。"""
        _reload_store()
        for foreman_id, enrollment in ((1, 9), (3, 6)):
            store.find("foreman_shift", foreman_id)["出勤人数"] = enrollment
        # 瓦斯 1.62% 同时登记，混合两种来源
        start = threading.Barrier(5)
        errors: list[Exception] = []

        def safe(fn, *args):
            try:
                start.wait()
                fn(*args)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        jobs = [
            threading.Thread(target=safe, args=(br.foreman_to_inspect, 1)),
            threading.Thread(target=safe, args=(br.foreman_to_inspect, 3)),
            threading.Thread(target=safe, args=(br.gas_trigger_inspect_plan, 3)),
            threading.Thread(target=safe, args=(br.lock_inspect_dispatch_manifest,)),
            threading.Thread(target=safe, args=(br.lock_inspect_dispatch_manifest,)),
        ]
        for t in jobs:
            t.start()
        for t in jobs:
            t.join()
        assert errors == []

        # 登记侧：9 人 → 3 编组；6 人 → 2 编组，整组建档且计划号不重号
        batches = store.rows(BATCH_TABLE)
        sizes = sorted(len(b["plan_ids"]) for b in batches)
        assert sizes == [1, 2, 3]
        for batch in batches:
            regs = [
                r for r in store.rows(DISPATCH_TABLE)
                if r["batch_id"] == batch["id"]
            ]
            assert len(regs) == len(batch["plan_ids"])  # 不存在半组批次

        # 下发侧：能被下发的批次计划数与登记数完全一致
        dispatch = br.dispatch_inspect_shift()
        for order in dispatch["orders"]:
            assert order["dispatch_no"]
        dispatched_batch_ids = {
            r["batch_id"] for r in store.rows(DISPATCH_TABLE)
            if r["dispatch_status"] == STATUS_DISPATCHED
        }
        for batch_id in dispatched_batch_ids:
            batch = next(b for b in batches if b["id"] == batch_id)
            regs = [r for r in store.rows(DISPATCH_TABLE) if r["batch_id"] == batch_id]
            assert len(regs) == len(batch["plan_ids"])

    def test_lock_waits_for_inflight_registration(self):
        """登记事务持锁在途时，锁定清单等待其完成，拿到的是完整批次。"""
        _reload_store()
        store.find("foreman_shift", 1)["出勤人数"] = 6
        inside = threading.Event()
        release = threading.Event()
        lock_result: dict = {}

        def register_inflight():
            with registry._lock:
                inside.set()
                release.wait(timeout=5)
                br.foreman_to_inspect(1)  # RLock 同线程可重入

        def locker():
            inside.wait(timeout=5)
            lock_result.update(br.lock_inspect_dispatch_manifest())

        t = threading.Thread(target=register_inflight)
        lt = threading.Thread(target=locker)
        t.start()
        lt.start()
        # 登记在途、尚未释放锁：锁定线程阻塞等待，拿不到任何半组
        assert inside.wait(timeout=5)
        assert lt.is_alive()
        release.set()
        t.join()
        lt.join()

        # 登记完成后锁定拿到的是完整两编组批次，没有半组进入清单
        assert len(lock_result["pending_batches"]) == 1
        assert len(lock_result["pending_batches"][0]["plan_ids"]) == 2

    def test_dispatch_requires_locked_manifest(self):
        """未锁定清单的批次不能直接下发，保持待下发留给下一班。"""
        _reload_store()
        br.gas_trigger_inspect_plan(2)
        dispatch = br.dispatch_inspect_shift()
        assert dispatch["order_count"] == 0
        manifest = br.inspect_dispatch_manifest()
        assert len(manifest["pending_batches"]) == 1
        assert manifest["pending_batches"][0]["manifest_locked"] is False

    def test_dispatched_plans_never_resent(self):
        """交班后重复下发不会重复派出已发计划。"""
        _reload_store()
        result = br.gas_trigger_inspect_plan(3)
        br.lock_inspect_dispatch_manifest()
        first = br.dispatch_inspect_shift()
        assert first["order_count"] == 1
        second = br.dispatch_inspect_shift()
        assert second["order_count"] == 0  # 重复下发不再派出已发计划
        reg = registry.registration_view(result["plan"]["id"])
        assert reg["dispatch_status"] == STATUS_DISPATCHED
        # 转班只处理待下发批次，已发批次不参与
        rollover = br.rollover_inspect_dispatch()
        assert rollover["rolled_batches"] == []
