"""跨模块API端点测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

from app.main import app

client = TestClient(app)


class TestHealthAndOverview:
    """基础端点。"""

    def test_health(self):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["modules"] == 18

    def test_overview(self):
        resp = client.get("/api/overview")
        assert resp.status_code == 200
        data = resp.json()
        assert "cards" in data
        assert "modules" in data


class TestModuleCRUD:
    """CRUD基本操作。"""

    def test_list_mine_register(self):
        resp = client.get("/api/mine_register")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 5

    def test_get_mine_entry(self):
        resp = client.get("/api/mine_register/1")
        assert resp.status_code == 200
        assert resp.json()["矿山名称"] == "西山煤业一号矿"

    def test_create_entry_missing_fields(self):
        resp = client.post("/api/mine_register", json={"values": {"矿山名称": "测试"}})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False

    def test_create_entry_success(self):
        resp = client.post("/api/mine_register", json={
            "values": {"矿山名称": "测试矿山", "开采矿种": "测试矿", "设计产能": "100吨"}
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_run_action(self):
        resp = client.post("/api/mine_register/3/actions", json={"action": "核定矿山"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["entry"]["status"] == "已确认"


class TestCrossModuleEndpoints:
    """跨模块端点。"""

    def test_mine_to_license(self):
        resp = client.get("/api/cross/mine-to-license/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_license_to_shaft_valid(self):
        resp = client.get("/api/cross/license-to-shaft/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_license_to_shaft_invalid(self):
        resp = client.get("/api/cross/license-to-shaft/999")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False

    def test_gas_thresholds(self):
        resp = client.get("/api/cross/gas-thresholds")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] >= 2

    def test_gas_trigger_inspect(self):
        resp = client.post("/api/cross/gas-trigger-inspect/2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_inspect_to_hazard(self):
        resp = client.post("/api/cross/inspect-to-hazard/2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_hazard_verify(self):
        resp = client.get("/api/cross/hazard-verify/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False  # 已有验收记录

    def test_equip_to_supply(self):
        resp = client.post("/api/cross/equip-to-supply/2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_accident_to_hazard(self):
        resp = client.post("/api/cross/accident-to-hazard/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_closure_prerequisites(self):
        resp = client.get("/api/cross/closure-prerequisites")
        assert resp.status_code == 200
        data = resp.json()
        assert "can_close" in data

    def test_env_for_closure(self):
        resp = client.get("/api/cross/env-for-closure/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True

    def test_foreman_to_inspect(self):
        resp = client.post("/api/cross/foreman-to-inspect/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True


class TestInspectDispatchEndpoints:
    """巡检派单登记边界：锁定、下发、转班、清单端点。"""

    def _reset_store(self):
        import importlib
        import app.seed
        from app.store import store as s
        importlib.reload(app.seed)
        s._tables = {
            name: [dict(row) for row in rows]
            for name, rows in app.seed.SEED_ROWS.items()
        }

    def test_lock_dispatch_rollover_flow(self):
        self._reset_store()
        # 瓦斯 1.62% 紧急工单登记
        gas = client.post("/api/cross/gas-trigger-inspect/3")
        assert gas.json()["ok"] is True
        # 班前会确认 6 人 → 两个编组
        from app.store import store
        store.find("foreman_shift", 1)["出勤人数"] = 6
        foreman = client.post("/api/cross/foreman-to-inspect/1")
        assert len(foreman.json()["plans"]) == 2

        # 锁定当班清单并下发
        locked = client.post("/api/cross/inspect-dispatch/lock-manifest")
        assert locked.status_code == 200
        locked_data = locked.json()
        assert len(locked_data["pending_batches"]) == 2

        dispatched = client.post("/api/cross/inspect-dispatch/dispatch").json()
        assert dispatched["order_count"] == 3  # 班前 2 组 + 瓦斯 1 项
        sources = {o["source"] for o in dispatched["orders"]}
        assert sources == {"foreman", "gas"}

        # 交班后重复下发不重复派出
        again = client.post("/api/cross/inspect-dispatch/dispatch").json()
        assert again["order_count"] == 0

        # 清单视图仍可读取已发工单与来源对应关系
        manifest = client.get("/api/cross/inspect-dispatch/manifest").json()
        assert len(manifest["dispatched_orders"]) == 3
        foreman_orders = [o for o in manifest["dispatched_orders"] if o["source"] == "foreman"]
        assert {o["team_text"] for o in foreman_orders} == {"班次1组", "班次2组"}

    def test_undispatched_batch_rollover_and_requeue(self):
        self._reset_store()
        client.post("/api/cross/gas-trigger-inspect/2")  # 登记但不锁定
        rollover = client.post(
            "/api/cross/inspect-dispatch/rollover?next_shift=夜班"
        ).json()
        assert rollover["ok"] is True
        assert len(rollover["rolled_batches"]) == 1
        assert rollover["rolled_batches"][0]["source"] == "gas"

        # 下一班锁定并续办下发
        client.post("/api/cross/inspect-dispatch/lock-manifest?shift_no=夜班")
        night = client.post("/api/cross/inspect-dispatch/dispatch?shift_no=夜班").json()
        assert night["order_count"] == 1
        assert night["orders"][0]["登记编号"] == "INSP-G2"

    def test_dashboard(self):
        resp = client.get("/api/cross/dashboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "gas_alerts" in data

    def test_license_expiry(self):
        resp = client.get("/api/cross/license-expiry")
        assert resp.status_code == 200
        data = resp.json()
        assert "expiring" in data

    def test_rectify_overdue(self):
        resp = client.get("/api/cross/rectify-overdue")
        assert resp.status_code == 200
        data = resp.json()
        assert "overdue" in data

    def test_rectify_overview(self):
        resp = client.get("/api/cross/rectify-overview")
        assert resp.status_code == 200
        data = resp.json()
        assert "total" in data

    def test_persona_modules(self):
        resp = client.get("/api/cross/persona-modules?persona=安监员")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["modules"]) == 8

    def test_persona_check(self):
        resp = client.get("/api/cross/persona-check?persona=安监员&module=mine_register")
        assert resp.status_code == 200
        data = resp.json()
        assert data["access"] is True

    def test_all_snapshots(self):
        resp = client.get("/api/cross/all-snapshots")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 18


class TestExport:
    """导出功能测试。"""

    def test_export_csv(self):
        resp = client.get("/api/mine_register/export")
        assert resp.status_code == 200
        assert "text/csv" in resp.headers["content-type"]