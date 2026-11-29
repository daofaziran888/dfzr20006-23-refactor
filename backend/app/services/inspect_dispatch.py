"""巡检派单登记边界：收拢瓦斯派单与班前分派共用的取号、追加与当班下发。

瓦斯监测（gas_monitor）与班前会（foreman_shift）两个入口都会向同一张
巡检计划表（inspect_plan）登记。本模块在同一把锁内完成：

1. 巡检计划取号与追加（并发提交下每项有效巡检只分配一个编号）；
2. 按来源整组建档（瓦斯单计划单批次；班前会按已确认人数每三人一组，
   一个来源的全部编组落在同一批次，批次不会只派出半组）；
3. 当班派工清单的锁定、整组下发与未发批次转下一班续办。

来源、风险标志、班组文本与原巡检派单回执均随登记保留，旧的登记编号、
计划状态和两个入口的响应形状不在此层改变。

台账使用 store 中以下划线开头的内部表，不计入业务模块统计，
store 重置（测试重载种子数据）时台账随之清空。
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from app.store import store

PLAN_MODULE = "inspect_plan"
DISPATCH_TABLE = "_inspect_dispatch"
BATCH_TABLE = "_inspect_dispatch_batch"

# 登记来源
SOURCE_GAS = "gas"
SOURCE_FOREMAN = "foreman"
SOURCE_LABELS = {SOURCE_GAS: "瓦斯监测", SOURCE_FOREMAN: "班前会"}

# 派工状态（独立于巡检计划自身的 status，旧状态保持可读）
STATUS_PENDING = "待下发"
STATUS_DISPATCHED = "已下发"
STATUS_ROLLOVER = "转下一班"

GROUP_SIZE = 3
DEFAULT_SHIFT = "当班"


class InspectDispatchRegistry:
    """巡检派单登记边界：所有登记/下发变更都在同一把锁内完成。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._current_shift = DEFAULT_SHIFT

    # ------------------------------------------------------------------
    # 内部台账访问
    # ------------------------------------------------------------------
    def _plans(self) -> list[dict[str, Any]]:
        return store.rows(PLAN_MODULE)

    def _registrations(self) -> list[dict[str, Any]]:
        return store.rows(DISPATCH_TABLE)

    def _batches(self) -> list[dict[str, Any]]:
        return store.rows(BATCH_TABLE)

    def _next_plan_id(self) -> int:
        return max((int(row.get("id", 0)) for row in self._plans()), default=0) + 1

    def _next_batch_id(self) -> int:
        return max((int(row.get("id", 0)) for row in self._batches()), default=0) + 1

    def _next_dispatch_no(self) -> str:
        seq = max(
            (
                int(str(row.get("dispatch_no", "DISP-0")).removeprefix("DISP-") or 0)
                for row in self._registrations()
            ),
            default=0,
        ) + 1
        return f"DISP-{seq:04d}"

    def _find_registration(
        self, source: str, source_ref: int, group_no: int | None
    ) -> dict[str, Any] | None:
        for row in self._registrations():
            if (
                row.get("source") == source
                and row.get("source_ref") == source_ref
                and row.get("group_no") == group_no
            ):
                return row
        return None

    def _find_batch(self, batch_id: int) -> dict[str, Any] | None:
        for row in self._batches():
            if int(row.get("id", 0)) == batch_id:
                return row
        return None

    # ------------------------------------------------------------------
    # 登记：取号 + 追加（两个入口共用的边界）
    # ------------------------------------------------------------------
    def register_batch(
        self,
        *,
        source: str,
        source_ref: int,
        entries: list[dict[str, Any]],
        shift_no: str | None = None,
    ) -> dict[str, Any]:
        """把一个来源的一组巡检登记整批写入。

        entries 每项为 ``{"group_no", "plan_fields", "risk_flag", "team_text"}``，
        其中 ``plan_fields`` 保持各入口原有巡检计划字段（含旧登记编号）。

        同一来源同一编组重复提交时幂等返回既有登记，不再取新号，
        保证每项有效巡检只有一个编号。
        """
        if not entries:
            raise ValueError("登记批次至少包含一项巡检")
        shift = shift_no or self._current_shift
        with self._lock:
            existing = [
                self._find_registration(source, source_ref, item["group_no"])
                for item in entries
            ]
            if all(row is not None for row in existing):
                registrations = [row for row in existing if row is not None]
                batch = self._find_batch(int(registrations[0]["batch_id"]))
                plans = [
                    store.find(PLAN_MODULE, int(row["inspect_plan_id"]))
                    for row in registrations
                ]
                return {
                    "duplicated": True,
                    "batch": batch,
                    "registrations": registrations,
                    "plans": plans,
                }

            batch_id = self._next_batch_id()
            batch = {
                "id": batch_id,
                "batch_no": f"BATCH-{batch_id:04d}",
                "source": source,
                "source_label": SOURCE_LABELS.get(source, source),
                "source_ref": source_ref,
                "shift_no": shift,
                "status": STATUS_PENDING,
                "manifest_locked": False,
                "locked_at": None,
                "dispatched_at": None,
                "plan_ids": [],
                "dispatch_nos": [],
                "original_receipt": None,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._batches().append(batch)

            registrations: list[dict[str, Any]] = []
            plans: list[dict[str, Any]] = []
            for item in entries:
                group_no = item["group_no"]
                prior = self._find_registration(source, source_ref, group_no)
                if prior is not None:
                    plan = store.find(PLAN_MODULE, int(prior["inspect_plan_id"]))
                    registrations.append(prior)
                    plans.append(plan)
                    continue

                plan_id = self._next_plan_id()
                plan = {"id": plan_id, **item["plan_fields"]}
                self._plans().append(plan)

                dispatch_no = self._next_dispatch_no()
                registration = {
                    "id": len(self._registrations()) + 1,
                    "inspect_plan_id": plan_id,
                    "batch_id": batch_id,
                    "source": source,
                    "source_label": SOURCE_LABELS.get(source, source),
                    "source_ref": source_ref,
                    "group_no": group_no,
                    "risk_flag": bool(item["risk_flag"]),
                    "team_text": str(item["team_text"]),
                    "dispatch_no": dispatch_no,
                    "dispatch_status": STATUS_PENDING,
                    "shift_no": shift,
                    "registered_at": datetime.now().isoformat(timespec="seconds"),
                }
                self._registrations().append(registration)

                # 在巡检计划上追加派工元数据（附加字段，不动原有字段与状态）
                plan.update(
                    {
                        "dispatch_source": source,
                        "dispatch_source_ref": source_ref,
                        "dispatch_group_no": group_no,
                        "dispatch_risk_flag": bool(item["risk_flag"]),
                        "dispatch_team_text": str(item["team_text"]),
                        "dispatch_no": dispatch_no,
                        "dispatch_status": STATUS_PENDING,
                        "dispatch_batch_id": batch_id,
                        "dispatch_shift": shift,
                    }
                )
                batch["plan_ids"].append(plan_id)
                batch["dispatch_nos"].append(dispatch_no)
                registrations.append(registration)
                plans.append(plan)

            return {
                "duplicated": False,
                "batch": batch,
                "registrations": registrations,
                "plans": plans,
            }

    def save_receipt(self, batch_id: int, receipt: dict[str, Any]) -> None:
        """保存入口原巡检派单回执，供交班清单与后续续办读取。"""
        with self._lock:
            batch = self._find_batch(batch_id)
            if batch is not None:
                batch["original_receipt"] = receipt

    # ------------------------------------------------------------------
    # 当班派工清单：锁定 → 下发 → 转班
    # ------------------------------------------------------------------
    def lock_shift_manifest(self, shift_no: str | None = None) -> dict[str, Any]:
        """锁定当班派工清单：锁定时点已登记的待下发批次进入本班清单。

        登记进行中时本方法等待登记事务完成，因此锁定到的永远是完整批次，
        不会把班前会只写了一半的编组锁入清单。
        """
        shift = shift_no or self._current_shift
        with self._lock:
            # 续办：上一班转入的整组在本班锁定时自动回到待下发，可重新派出
            self.requeue_rollover(shift)
            locked: list[dict[str, Any]] = []
            for batch in self._batches():
                if (
                    batch.get("shift_no") == shift
                    and batch.get("status") == STATUS_PENDING
                    and not batch.get("manifest_locked")
                ):
                    batch["manifest_locked"] = True
                    batch["locked_at"] = datetime.now().isoformat(timespec="seconds")
                    locked.append(batch)
            return self.shift_manifest(shift)

    def dispatch_shift(self, shift_no: str | None = None) -> dict[str, Any]:
        """下发当班已锁定清单中的整组批次，返回本班实际巡检工单。

        已下发的批次不会重复派出；锁定之后才登记的批次不在清单内，
        保持待下发，留给下一班重派。
        """
        shift = shift_no or self._current_shift
        with self._lock:
            orders: list[dict[str, Any]] = []
            touched_batches: list[dict[str, Any]] = []
            for batch in self._batches():
                if batch.get("shift_no") != shift:
                    continue
                if not (
                    batch.get("status") == STATUS_PENDING
                    and batch.get("manifest_locked")
                ):
                    # 已下发批次保持原状态，不参与重复派出，由清单视图读取
                    continue
                batch["status"] = STATUS_DISPATCHED
                batch["dispatched_at"] = datetime.now().isoformat(timespec="seconds")
                touched_batches.append(batch)

            for batch in touched_batches:
                for reg in self._registrations():
                    if reg.get("batch_id") != batch["id"]:
                        continue
                    reg["dispatch_status"] = STATUS_DISPATCHED
                    plan = store.find(PLAN_MODULE, int(reg["inspect_plan_id"]))
                    if plan is not None:
                        plan["dispatch_status"] = STATUS_DISPATCHED
                    orders.append(self._order_view(reg, batch))

            return {
                "ok": True,
                "shift_no": shift,
                "orders": orders,
                "batch_count": len(touched_batches),
                "order_count": len(orders),
            }

    def rollover_undispatched(
        self, shift_no: str | None = None, next_shift: str | None = None
    ) -> dict[str, Any]:
        """本班未发出的整组批次转下一班，可由下一班重新锁定续办。"""
        shift = shift_no or self._current_shift
        target = next_shift or f"{shift}-续"
        with self._lock:
            rolled: list[dict[str, Any]] = []
            for batch in self._batches():
                if batch.get("shift_no") != shift or batch.get("status") != STATUS_PENDING:
                    continue
                batch["status"] = STATUS_ROLLOVER
                batch["shift_no"] = target
                batch["manifest_locked"] = False
                batch["locked_at"] = None
                rolled.append(batch)
                for reg in self._registrations():
                    if reg.get("batch_id") != batch["id"]:
                        continue
                    reg["dispatch_status"] = STATUS_ROLLOVER
                    reg["shift_no"] = target
                    plan = store.find(PLAN_MODULE, int(reg["inspect_plan_id"]))
                    if plan is not None:
                        plan["dispatch_status"] = STATUS_ROLLOVER
                        plan["dispatch_shift"] = target
            return {
                "ok": True,
                "from_shift": shift,
                "next_shift": target,
                "rolled_batches": [
                    {
                        "batch_id": batch["id"],
                        "batch_no": batch["batch_no"],
                        "source": batch["source"],
                        "source_label": batch["source_label"],
                        "source_ref": batch["source_ref"],
                        "plan_ids": list(batch["plan_ids"]),
                    }
                    for batch in rolled
                ],
            }

    def requeue_rollover(self, next_shift: str) -> str | None:
        """续办：把转班批次重新置为待下发，供下一班锁定下发。"""
        with self._lock:
            shifted = False
            for batch in self._batches():
                if batch.get("shift_no") != next_shift or batch.get("status") != STATUS_ROLLOVER:
                    continue
                batch["status"] = STATUS_PENDING
                shifted = True
                for reg in self._registrations():
                    if reg.get("batch_id") != batch["id"]:
                        continue
                    reg["dispatch_status"] = STATUS_PENDING
                    plan = store.find(PLAN_MODULE, int(reg["inspect_plan_id"]))
                    if plan is not None:
                        plan["dispatch_status"] = STATUS_PENDING
            return next_shift if shifted else None

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _order_view(
        self, reg: dict[str, Any], batch: dict[str, Any]
    ) -> dict[str, Any]:
        plan = store.find(PLAN_MODULE, int(reg["inspect_plan_id"])) or {}
        return {
            "dispatch_no": reg["dispatch_no"],
            "inspect_plan_id": reg["inspect_plan_id"],
            "登记编号": plan.get("登记编号"),
            "source": reg["source"],
            "source_label": reg["source_label"],
            "source_ref": reg["source_ref"],
            "group_no": reg.get("group_no"),
            "risk_flag": reg["risk_flag"],
            "team_text": reg["team_text"],
            "巡检区域": plan.get("巡检区域"),
            "巡检项目": plan.get("巡检项目"),
            "batch_no": batch["batch_no"],
            "shift_no": batch["shift_no"],
            "dispatch_status": reg["dispatch_status"],
        }

    def shift_manifest(self, shift_no: str | None = None) -> dict[str, Any]:
        """当班派工清单视图：已发工单、待发整组、转班整组及来源对应关系。"""
        shift = shift_no or self._current_shift
        with self._lock:
            batches = [b for b in self._batches() if b.get("shift_no") == shift]
            dispatched_orders: list[dict[str, Any]] = []
            pending_batches: list[dict[str, Any]] = []
            for batch in batches:
                regs = [r for r in self._registrations() if r.get("batch_id") == batch["id"]]
                if batch.get("status") == STATUS_DISPATCHED:
                    dispatched_orders.extend(self._order_view(r, batch) for r in regs)
                else:
                    pending_batches.append(
                        {
                            "batch_id": batch["id"],
                            "batch_no": batch["batch_no"],
                            "source": batch["source"],
                            "source_label": batch["source_label"],
                            "source_ref": batch["source_ref"],
                            "status": batch["status"],
                            "manifest_locked": batch.get("manifest_locked", False),
                            "plan_ids": list(batch["plan_ids"]),
                            "team_texts": [r["team_text"] for r in regs],
                            "risk_flags": [r["risk_flag"] for r in regs],
                        }
                    )
            return {
                "shift_no": shift,
                "dispatched_orders": dispatched_orders,
                "pending_batches": pending_batches,
            }

    def registration_view(self, inspect_plan_id: int) -> dict[str, Any] | None:
        """按巡检计划读取派工登记（来源、风险标志、班组文本、编号）。"""
        with self._lock:
            for reg in self._registrations():
                if int(reg.get("inspect_plan_id", 0)) == inspect_plan_id:
                    return dict(reg)
            return None


registry = InspectDispatchRegistry()
