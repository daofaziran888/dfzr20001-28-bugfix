"""不合格处置领域服务：记录缺陷、触发冻结、关联发现节点与处置方式。

冻结范围规则（修复点）：
- 严格按发现节点记录的真实下游血缘冻结，见 pipeline.get_branch_downstream；
- 不冻结上游记录（如采摘）、同工序的其他支路、缺陷单自身；
- 冻结原因与关联清单回写到同一项处置，重复关闭仍可查回。
"""
from __future__ import annotations
from typing import Any
from app.services.base import BaseModuleService
from app.store import store

class DefectService(BaseModuleService):
    MODULE = "defect"
    ENTITY = "缺陷记录"
    OPERATION_TERM = "关闭缺陷"
    LIST_FIELDS = ["缺陷类型", "发现节点", "处置方式", "责任人", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["缺陷类型", "发现节点", "处置方式", "责任人"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"关闭缺陷": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    VALID_DEFECT_TYPES = ["农残超标", "含水率不合格", "外形缺陷", "异味污染", "包装破损",
                          "标签错误", "重量不足", "霉菌污染", "异物混入", "仓储条件不达标"]

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        dtype = values.get("缺陷类型", "")
        if dtype not in self.VALID_DEFECT_TYPES:
            pass  # 允许自定义缺陷类型
        # 校验发现节点对应的工序记录存在
        process_module = values.get("process_module")
        process_entry_id = values.get("process_entry_id")
        if process_module and process_entry_id is not None:
            process_entry = store.find(process_module, int(process_entry_id))
            if process_entry is None:
                errors.append(f"发现节点工序记录 {process_module}/{process_entry_id} 不存在")
        return errors

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """关闭缺陷允许重复点击：已关闭时直接回查同一项处置的冻结回执。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "关闭缺陷" and entry.get("status") == "已确认":
            return entry, self._close_receipt_message(entry, repeated=True)
        return super().run_action(entry_id, action)

    def on_confirm(self, entry: dict[str, Any], action: str) -> tuple[bool, str | None]:
        """不合格处置确认时，按发现节点的真实下游支路冻结。"""
        if action == "关闭缺陷":
            batch_no = entry.get("批次号", "")
            reason = entry.get("缺陷类型", "不合格")
            if not batch_no:
                entry["冻结记录数"] = 0
                entry["冻结记录清单"] = []
                entry["冻结原因"] = reason
                return True, None
            from app.services.pipeline import pipeline as pl
            count, keys = pl.freeze_batch_downstream(batch_no, int(entry["id"]), reason)
            entry["冻结记录数"] = count
            entry["冻结记录清单"] = keys
            entry["冻结原因"] = f"不合格处置#{int(entry['id'])}: {reason}"
            store.log_event("defect", int(entry["id"]), "freeze",
                            {"batch_no": batch_no, "frozen_count": count, "frozen_keys": keys})
        return True, None

    def _close_receipt_message(self, entry: dict[str, Any], repeated: bool = False) -> str:
        prefix = "缺陷记录已处于「已确认」状态" if repeated else "缺陷记录已关闭缺陷"
        count = entry.get("冻结记录数", 0)
        return f"{prefix}，冻结记录 {count} 条，清单可从本处置查回"

    # ── 班组长/品控查询 ──

    def get_disposal_receipt(self, defect_entry_id: int) -> dict[str, Any] | None:
        """返回某一项处置的完整回执：冻结原因、关联清单与每条记录现状。"""
        from app.services.pipeline import pipeline as pl
        entry = store.find(self.MODULE, defect_entry_id)
        if entry is None:
            return None
        batch_no = entry.get("批次号", "")
        return {
            "defect_id": defect_entry_id,
            "批次号": batch_no,
            "缺陷类型": entry.get("缺陷类型", ""),
            "发现节点": entry.get("发现节点", ""),
            "处置方式": entry.get("处置方式", ""),
            "status": entry.get("status", ""),
            "冻结原因": entry.get("冻结原因"),
            "冻结记录数": entry.get("冻结记录数", 0),
            "冻结记录清单": list(entry.get("冻结记录清单", [])),
            "冻结范围明细": pl.get_freeze_scope(batch_no, defect_entry_id),
        }

    def get_node_capabilities(self, process_module: str, process_entry_id: int) -> dict[str, Any]:
        """班组长视角：某工序记录是否生成过、当前能否操作。

        用于回答「甲的推进是否生成过草稿、该草稿还能做什么」。
        """
        row = store.find(process_module, process_entry_id)
        if row is None:
            return {"exists": False}
        frozen = store.is_frozen(process_module, process_entry_id)
        reason = store.get_frozen_reason(process_module, process_entry_id)
        source = store.get_freeze_source(process_module, process_entry_id)
        capabilities = self._available_operations(row, frozen)
        return {
            "exists": True,
            "module": process_module,
            "entry_id": process_entry_id,
            "登记编号": row.get("登记编号", ""),
            "status": row.get("status", ""),
            "is_draft": row.get("status") == "草稿",
            "frozen": frozen,
            "freeze_reason": reason,
            "source_defect_id": source,
            "capabilities": capabilities,
            "说明": ("记录已冻结，仅可查看，不能确认/推进/撤回"
                    if frozen else "记录可按状态正常办理"),
        }

    def _available_operations(self, row: dict[str, Any], frozen: bool) -> list[str]:
        if frozen:
            return ["查看"]
        status = row.get("status", "")
        if status == "草稿":
            return ["提交确认", "撤回记录", "查看"]
        if status == "待确认":
            return ["确认", "撤回记录", "查看"]
        if status == "已确认":
            return ["推进下一工序", "查看"]
        if status == "已撤回":
            return ["重新编辑", "查看"]
        return ["查看"]

    def get_defects_by_batch(self, batch_no: str) -> list[dict[str, Any]]:
        """获取指定批次的不合格处置记录。"""
        rows = store.rows(self.MODULE)
        return [r for r in rows if r.get("批次号") == batch_no]

    def get_open_defects(self) -> list[dict[str, Any]]:
        """获取所有未关闭的缺陷记录。"""
        return [r for r in store.rows(self.MODULE) if r.get("status") != "已确认"]

    def get_defects_by_node(self, process_module: str, process_entry_id: int) -> list[dict[str, Any]]:
        """获取关联到指定工序的不合格处置记录。"""
        rows = store.rows(self.MODULE)
        node_str = str(process_entry_id)
        return [r for r in rows
                if process_module in str(r.get("发现节点", ""))
                and node_str in str(r.get("发现节点", ""))]

    def get_frozen_records(self, batch_no: str) -> list[dict[str, Any]]:
        """获取批次中被冻结的记录（仅限本批次血缘内）。"""
        lineage = store.get_batch_lineage_nodes(batch_no)
        frozen = []
        for node in lineage:
            if store.is_frozen(node["module"], node["entry_id"]):
                row = store.find(node["module"], node["entry_id"])
                if row:
                    frozen.append(row)
        return frozen
